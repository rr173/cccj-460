# -*- coding: utf-8 -*-
"""夹具发放后台（本地 HTTP，单进程、全局锁串行化所有写请求）。

设计要点
========
1. 持久化：整份台账以“临时文件 + os.replace”原子落盘；写请求按到达顺序在
   同一把锁内串行执行，因此并发请求总能按一个一致的先后顺序解释。
2. 幂等：带 request_id 的写请求，重送时查回首次响应；同 id 不同报文按 409
   拒绝。
3. 未决票：出票即把票据写为 pending 并投递给对应发放台。台端离线/丢包时
   票据保持 pending；后台守护线程与启动流程会持原票号向台端 GET 查回，
   一旦拿到回执就按回执一次性结清，同一票不可能再变成另一个最终结果。
4. 准入判定（核心）：每次“受理工单 / 出票 / 确认工序”落账前，把全部未决票
   （含拟出的新票）按 success/void 展开成 2^N 种现场结果组合，在每一种组合
   构造出的确定世界上跑 planner.solve；任一组合无解即拒绝，并在 409 中说明
   是哪一种现场结果、卡在哪些等待关系上。
5. 计数直觉（如“柜上余量不足”）不参与决策，全部以规划器搜索结果为准。
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import http.client
import itertools
import json
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# -I 隔离模式隐含 -P，不自动把脚本目录加入 sys.path，这里显式补上
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import planner  # noqa: E402


# ---------------------------------------------------------------- 台账状态

class Backend:
    def __init__(self, data_dir: str):
        self.data_dir = data_dir
        os.makedirs(data_dir, exist_ok=True)
        self.path = os.path.join(data_dir, "backend.json")
        self.lock = threading.RLock()
        self.state = self._blank()
        if os.path.exists(self.path):
            with open(self.path, "r", encoding="utf-8") as f:
                self.state = json.load(f)

    @staticmethod
    def _blank():
        return {"initialized": False, "fixtures": {}, "stations": {},
                "groups": {}, "location": {}, "release": {}, "tickets": {},
                "idempotency": {}, "seq": 0}

    def save(self):
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.state, f, ensure_ascii=False, indent=1)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.path)

    def next_id(self, prefix: str) -> str:
        self.state["seq"] += 1
        return "%s-%d" % (prefix, self.state["seq"])


# ---------------------------------------------------------------- 异常

class HttpError(Exception):
    def __init__(self, code: int, error: str, **extra):
        self.code = code
        self.payload = {"error": error}
        self.payload.update(extra)


# ---------------------------------------------------------------- 工具函数

def _pending_tickets(st):
    return [st["tickets"][tid] for tid in sorted(st["tickets"])
            if st["tickets"][tid]["status"] == "pending"]


def _fixture_busy_in_pending(st, fid: str) -> str | None:
    for t in _pending_tickets(st):
        if fid in t["take_ids"] or fid in t["return_ids"]:
            return t["id"]
    return None


def _group_pending(st, gid: str) -> str | None:
    for t in _pending_tickets(st):
        if t["group"] == gid:
            return t["id"]
    return None


def build_world(st, pending: list[dict], outcomes: dict[str, str]) -> dict:
    """把未决票按给定结果落到夹具去向上，得到 planner 的确定世界。"""
    location = {fid: list(where) for fid, where in st["location"].items()}
    release = dict(st["release"])
    for t in pending:
        if outcomes.get(t["id"], "void") != "success":
            continue  # 整笔未办：台账不动
        sid = t["station"]
        for fid in t["return_ids"]:
            location[fid] = ["station", sid]
            release.pop(fid, None)
        for fid in t["take_ids"]:
            location[fid] = ["group", t["group"]]
            release[fid] = t["take_release"][fid]
    return {
        "fixtures": st["fixtures"],
        "stations": sorted(st["stations"]),
        "groups": {g: {"steps": d["steps"], "progress": d["progress"]}
                   for g, d in st["groups"].items()},
        "holding": {fid: tuple(where) for fid, where in location.items()},
        "release": release,
    }


def check_all_outcomes(st, extra_ticket: dict | None = None) -> dict:
    """对所有未决票结果组合做可行性判定。

    返回 {"ok": True} 或
    {"ok": False, "outcomes": {...}, "reason": <planner 解释>}
    """
    pending = _pending_tickets(st)
    if extra_ticket is not None:
        pending = pending + [extra_ticket]
    for bits in itertools.product(("success", "void"), repeat=len(pending)):
        outcomes = {t["id"]: bits[i] for i, t in enumerate(pending)}
        world = build_world(st, pending, outcomes)
        try:
            res = planner.solve(world)
        except planner.PlannerLimit as e:
            raise HttpError(500, "planner_limit", detail=str(e))
        if not res["feasible"]:
            return {"ok": False, "outcomes": outcomes, "reason": res["reason"]}
    return {"ok": True}


def require_combo_ok(st, extra_ticket=None):
    chk = check_all_outcomes(st, extra_ticket)
    if not chk["ok"]:
        raise HttpError(409, "infeasible_outcome",
                        failing_outcomes=chk["outcomes"],
                        wait_analysis=chk["reason"])


# ---------------------------------------------------------------- 台端通信

def station_call(st, sid: str, method: str, path: str, body=None):
    port = st["stations"][sid]["port"]
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=2.5)
    try:
        if body is None:
            conn.request(method, path)
        else:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            conn.request(method, path, data,
                         {"Content-Type": "application/json; charset=utf-8"})
        resp = conn.getresponse()
        raw = resp.read().decode("utf-8")
        return resp.status, json.loads(raw) if raw else {}
    finally:
        conn.close()


def settle_ticket(st, t: dict, receipt: dict):
    """按台端回执结清一张未决票（仅 pending 时有效）。"""
    if t["status"] != "pending":
        return
    decision = receipt["decision"]
    if decision == "success":
        sid = t["station"]
        for fid in t["return_ids"]:
            st["location"][fid] = ["station", sid]
            st["release"].pop(fid, None)
        for fid in t["take_ids"]:
            st["location"][fid] = ["group", t["group"]]
            st["release"][fid] = t["take_release"][fid]
    # void：整笔未办，台账不变
    t["status"] = decision
    t["receipt"] = receipt


def reconcile(be: Backend):
    """结清所有未决票，两种情况都覆盖：
    - 台端已执行而回包丢失：GET 即查回原回执；
    - 台端当初离线、根本没收到票：GET 得到 404，则持原票重新 POST 投递，
      票据号不变；台端若已落盘则走幂等分支返回首次回执。
    台端仍不可达时跳过，下一轮再试。
    """
    with be.lock:
        st = be.state
        changed = False
        for t in _pending_tickets(st):
            sid = t["station"]
            try:
                code, obj = station_call(st, sid, "GET",
                                         "/tickets/%s" % t["id"])
            except Exception:
                continue  # 台端不可达，下轮再查
            if code == 200 and obj.get("ticket_id") == t["id"]:
                settle_ticket(st, t, obj)
                changed = True
                continue
            if code != 404:
                continue
            # 台端无记录：原票重新投递
            try:
                code, obj = station_call(
                    st, sid, "POST", "/tickets",
                    {k: t[k] for k in ("id", "group", "station", "take_ids",
                                       "return_ids", "take_release")})
            except Exception:
                continue
            if code == 200:
                settle_ticket(st, t, obj)
                changed = True
            # 503（仍离线/丢回包）：保持 pending，下轮再试
        if changed:
            be.save()


def reconcile_loop(be: Backend):
    while True:
        time.sleep(1.0)
        try:
            reconcile(be)
        except Exception:
            pass


# ---------------------------------------------------------------- 校验与业务

def validate_method(method, nsteps: int, step_no: int):
    if not isinstance(method, dict):
        raise HttpError(400, "bad_method", step=step_no)
    need = method.get("need", {})
    if not isinstance(need, dict) or not need:
        raise HttpError(400, "bad_need", step=step_no)
    for c, q in need.items():
        if not isinstance(c, str) or not isinstance(q, int) or q <= 0:
            raise HttpError(400, "bad_need_qty", step=step_no, category=c)
    clamps = method.get("clamp", [])
    for sp in clamps:
        c, q, until = sp.get("category"), sp.get("qty"), sp.get("until_step")
        if c not in need or not isinstance(q, int) or q <= 0 or q > need[c]:
            raise HttpError(400, "bad_clamp", step=step_no, category=c)
        if not isinstance(until, int) or not (step_no + 1 <= until <= nsteps):
            raise HttpError(400, "bad_clamp_until", step=step_no,
                            category=c, until_step=until)
    return {"name": method.get("name"), "need": need, "clamp": clamps}


def cmd_setup(be: Backend, body: dict) -> dict:
    fixtures_in = body.get("fixtures")
    stations_in = body.get("stations")
    if not isinstance(stations_in, dict) or len(stations_in) != 2:
        raise HttpError(400, "need_two_stations")
    if not isinstance(fixtures_in, list) or not (1 <= len(fixtures_in) <= 12):
        raise HttpError(400, "need_1_to_12_fixtures")
    st = be._blank()
    st["stations"] = {}
    seen_f, seen_s = set(), set()
    for sid, cfg in stations_in.items():
        if sid in seen_s or not isinstance(cfg, dict) or "port" not in cfg:
            raise HttpError(400, "bad_station", station=sid)
        seen_s.add(sid)
        st["stations"][sid] = {"port": int(cfg["port"])}
    for item in fixtures_in:
        fid, cat, home = item.get("id"), item.get("category"), item.get("home")
        if not fid or fid in seen_f:
            raise HttpError(400, "bad_or_dup_fixture", fixture=item)
        if not cat or home not in st["stations"]:
            raise HttpError(400, "bad_fixture_registration", fixture=item)
        seen_f.add(fid)
        st["fixtures"][fid] = {"category": cat, "home": home}
        st["location"][fid] = ["station", home]
    st["initialized"] = True
    be.state = st
    be.save()
    # 把各台初始柜存推送到模拟台端（仅初始化时）
    for sid in st["stations"]:
        cabinet = [fid for fid, info in st["fixtures"].items()
                   if info["home"] == sid]
        try:
            code, obj = station_call(st, sid, "POST", "/sync",
                                     {"cabinet": cabinet})
        except Exception as e:
            raise HttpError(502, "station_unreachable", station=sid,
                            detail=str(e))
        if code != 200:
            raise HttpError(502, "station_sync_failed", station=sid,
                            detail=obj)
    return {"ok": True, "fixtures": len(st["fixtures"]),
            "stations": sorted(st["stations"])}


def cmd_add_group(be: Backend, body: dict) -> dict:
    st = be.state
    if not st["initialized"]:
        raise HttpError(400, "not_initialized")
    gid = body.get("gid")
    if not gid:
        raise HttpError(400, "need_gid")
    if gid in st["groups"]:
        raise HttpError(409, "group_exists", gid=gid)
    if len(st["groups"]) >= 6:
        raise HttpError(409, "too_many_groups", limit=6)
    steps_in = body.get("steps")
    if not isinstance(steps_in, list) or not (1 <= len(steps_in) <= 4):
        raise HttpError(400, "need_1_to_4_steps")
    steps = []
    for i, methods in enumerate(steps_in):
        if not isinstance(methods, list) or not methods:
            raise HttpError(400, "need_methods", step=i + 1)
        steps.append([validate_method(m, len(steps_in), i + 1) for m in methods])
    st["groups"][gid] = {"steps": steps, "progress": 0, "status": "active"}
    require_combo_ok(st)  # 受理后所有已受理组仍须能全部做完并退齐；拒绝由 HTTP 层回滚
    be.save()
    return {"ok": True, "gid": gid, "steps": len(steps)}


def _refresh_group_status(st, gid):
    g = st["groups"][gid]
    holds = [fid for fid, w in st["location"].items()
             if w == ["group", gid]]
    if g["progress"] == len(g["steps"]) and not holds:
        g["status"] = "done"
    else:
        g["status"] = "active"


def cmd_confirm(be: Backend, body: dict) -> dict:
    st = be.state
    gid = body.get("gid")
    if gid not in st["groups"]:
        raise HttpError(404, "unknown_group", gid=gid)
    g = st["groups"][gid]
    block = _group_pending(st, gid)
    if block:
        raise HttpError(409, "group_has_pending_ticket", ticket_id=block)
    p = g["progress"]
    if p >= len(g["steps"]):
        raise HttpError(409, "group_all_steps_done", gid=gid)
    mi = body.get("method_index")
    if not isinstance(mi, int) or not (0 <= mi < len(g["steps"][p])):
        raise HttpError(400, "bad_method_index")
    method = g["steps"][p][mi]
    use_fids = body.get("use_fids")
    if not isinstance(use_fids, list) or not use_fids:
        raise HttpError(400, "need_use_fids")
    if len(set(use_fids)) != len(use_fids):
        raise HttpError(400, "dup_use_fids")
    for fid in use_fids:
        if fid not in st["fixtures"]:
            raise HttpError(400, "unknown_fixture", fixture=fid)
        if st["location"][fid] != ["group", gid]:
            raise HttpError(409, "fixture_not_held", fixture=fid, group=gid)
    # 数量按类别必须与所选做法完全一致
    used_cat: dict[str, int] = {}
    for fid in use_fids:
        c = st["fixtures"][fid]["category"]
        used_cat[c] = used_cat.get(c, 0) + 1
    if used_cat != method["need"]:
        raise HttpError(409, "use_does_not_match_need",
                       used=used_cat, need=method["need"])
    # 夹持规则校验 + 应用延后拆卸步
    extends = body.get("clamp_extend", [])
    if not isinstance(extends, list):
        raise HttpError(400, "bad_clamp_extend")
    ext_map: dict[str, int] = {}
    for e in extends:
        fid, until = e.get("fixture"), e.get("until_step")
        if fid not in use_fids or not isinstance(until, int) \
                or not (p + 1 <= until <= len(g["steps"])):
            raise HttpError(400, "bad_clamp_extend_item", item=e)
        ext_map[fid] = until
    for sp in method["clamp"]:
        c, q, until = sp["category"], sp["qty"], sp["until_step"]
        covered = 0
        for fid in use_fids:
            if st["fixtures"][fid]["category"] != c:
                continue
            effective = max(st["release"].get(fid, 0), ext_map.get(fid, 0))
            if effective >= until:
                covered += 1
        if covered < q:
            raise HttpError(409, "clamp_not_covered", category=c, need_qty=q,
                            until_step=until, covered=covered)
    for fid, until in ext_map.items():
        st["release"][fid] = max(st["release"].get(fid, 0), until)
    g["progress"] = p + 1
    require_combo_ok(st)
    _refresh_group_status(st, gid)
    be.save()
    return {"ok": True, "gid": gid, "progress": g["progress"],
            "status": g["status"]}


def cmd_issue_ticket(be: Backend, body: dict) -> dict:
    st = be.state
    gid = body.get("gid")
    sid = body.get("station")
    if gid not in st["groups"]:
        raise HttpError(404, "unknown_group", gid=gid)
    if sid not in st["stations"]:
        raise HttpError(404, "unknown_station", station=sid)
    g = st["groups"][gid]
    if g["status"] == "done":
        raise HttpError(409, "group_already_done", gid=gid)
    block = _group_pending(st, gid)
    if block:
        raise HttpError(409, "group_has_pending_ticket", ticket_id=block)
    take = list(body.get("take_ids", []))
    ret = list(body.get("return_ids", []))
    if not take and not ret:
        raise HttpError(400, "empty_ticket")
    if len(set(take) | set(ret)) != len(take) + len(ret):
        raise HttpError(400, "take_return_overlap")
    p = g["progress"]
    nsteps = len(g["steps"])
    take_release = body.get("take_release", {})
    if not isinstance(take_release, dict):
        raise HttpError(400, "bad_take_release")
    for fid in take:
        if fid not in st["fixtures"]:
            raise HttpError(400, "unknown_fixture", fixture=fid)
        if st["location"][fid] != ["station", sid]:
            raise HttpError(409, "fixture_not_at_station", fixture=fid,
                            station=sid, at=st["location"][fid])
        busy = _fixture_busy_in_pending(st, fid)
        if busy:
            raise HttpError(409, "fixture_in_pending_ticket", fixture=fid,
                            ticket_id=busy)
        k = take_release.get(fid)
        if not isinstance(k, int) or not (p + 1 <= k <= nsteps):
            raise HttpError(400, "bad_take_release_step", fixture=fid)
    for fid in ret:
        if fid not in st["fixtures"]:
            raise HttpError(400, "unknown_fixture", fixture=fid)
        if st["location"][fid] != ["group", gid]:
            raise HttpError(409, "fixture_not_held", fixture=fid, group=gid)
        r = st["release"].get(fid)
        if r is None or r > p:
            raise HttpError(409, "fixture_still_clamped", fixture=fid,
                            release_step=r, progress=p)
        busy = _fixture_busy_in_pending(st, fid)
        if busy:
            raise HttpError(409, "fixture_in_pending_ticket", fixture=fid,
                            ticket_id=busy)

    tid = be.next_id("T")
    ticket = {"id": tid, "group": gid, "station": sid,
              "take_ids": sorted(take), "return_ids": sorted(ret),
              "take_release": take_release, "status": "pending",
              "receipt": None, "created_at": time.time()}
    # 先把新票的两种结果计入，做全组合准入判定
    require_combo_ok(st, extra_ticket=ticket)
    st["tickets"][tid] = ticket
    be.save()  # 投递前先落盘，保证重启后仍持原票查回

    delivery_error = None
    try:
        code, obj = station_call(st, sid, "POST", "/tickets", ticket)
    except Exception as e:
        code, obj, delivery_error = 0, {}, str(e)
    if code == 200:
        settle_ticket(st, ticket, obj)
    else:
        # offline / reply_lost / 连接失败：保持 pending，交查回机制处理
        delivery_error = obj.get("error") if obj else delivery_error
    be.save()
    out = {"ok": True, "ticket": _public_ticket(st, tid)}
    if ticket["status"] == "pending":
        out["delivery"] = delivery_error or "pending_reconcile"
    return out


def cmd_receipt(be: Backend, body: dict) -> dict:
    """台端回执晚到/重送的入口。"""
    st = be.state
    tid = body.get("ticket_id")
    if tid not in st["tickets"]:
        raise HttpError(404, "unknown_ticket", ticket_id=tid)
    t = st["tickets"][tid]
    receipt = body.get("receipt")
    if not isinstance(receipt, dict) or receipt.get("ticket_id") != tid \
            or receipt.get("decision") not in ("success", "void"):
        raise HttpError(400, "bad_receipt")
    if t["status"] == "pending":
        settle_ticket(st, t, receipt)
        be.save()
        return {"ok": True, "settled": t["status"]}
    if t["status"] == receipt["decision"]:
        return {"ok": True, "settled": t["status"], "replayed": True}
    # 同一票不能改成另一个最终结果
    raise HttpError(409, "ticket_finalized_conflict",
                    current=t["status"], received=receipt["decision"])


def cmd_plan(be: Backend, body: dict | None) -> dict:
    st = be.state
    body = body or {}
    outcomes = body.get("outcomes", {})
    pending = _pending_tickets(st)
    for tid in outcomes:
        if tid not in st["tickets"] or st["tickets"][tid]["status"] != "pending":
            raise HttpError(404, "not_pending_ticket", ticket_id=tid)
        if outcomes[tid] not in ("success", "void"):
            raise HttpError(400, "bad_outcome", ticket_id=tid)
    world = build_world(st, pending, outcomes)
    res = planner.solve(world)
    return {"outcomes": {t["id"]: outcomes.get(t["id"], "void")
                         for t in pending}, **res}


def _public_ticket(st, tid):
    t = st["tickets"][tid]
    return {k: t[k] for k in ("id", "group", "station", "take_ids",
                              "return_ids", "take_release", "status",
                              "receipt")}


def cmd_state(be: Backend) -> dict:
    st = be.state
    fixtures_view = {}
    for fid, info in sorted(st["fixtures"].items()):
        where = st["location"].get(fid)
        fixtures_view[fid] = {
            "category": info["category"], "home": info["home"],
            "location": where,
            "release_step": st["release"].get(fid),
            "removable": (where is not None and where[0] == "group"
                          and st["release"].get(fid) is not None
                          and st["release"][fid]
                          <= st["groups"][where[1]]["progress"]),
        }
    groups_view = {}
    for gid, g in sorted(st["groups"].items()):
        _refresh_group_status(st, gid)
        groups_view[gid] = {
            "progress": g["progress"], "total_steps": len(g["steps"]),
            "status": g["status"],
            "holds": sorted(fid for fid, w in st["location"].items()
                            if w == ["group", gid]),
            "pending_ticket": _group_pending(st, gid),
        }
    return {
        "initialized": st["initialized"],
        "stations": {sid: {"port": cfg["port"]}
                     for sid, cfg in st["stations"].items()},
        "fixtures": fixtures_view,
        "groups": groups_view,
        "pending_tickets": [_public_ticket(st, t["id"])
                            for t in _pending_tickets(st)],
        "tickets": {tid: _public_ticket(st, tid)
                    for tid in sorted(st["tickets"])},
    }


# ---------------------------------------------------------------- HTTP 层

ROUTES = {
    ("POST", "/setup"): lambda be, b: cmd_setup(be, b),
    ("POST", "/groups"): lambda be, b: cmd_add_group(be, b),
    ("POST", "/confirm"): lambda be, b: cmd_confirm(be, b),
    ("POST", "/tickets"): lambda be, b: cmd_issue_ticket(be, b),
    ("POST", "/receipt"): lambda be, b: cmd_receipt(be, b),
    ("POST", "/reconcile"): lambda be, b: (reconcile(be), {"ok": True})[1],
    ("POST", "/plan"): lambda be, b: cmd_plan(be, b),
}


def make_handler(be: Backend):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            return

        def _send(self, code, obj):
            data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            with be.lock:
                try:
                    if self.path == "/health":
                        self._send(200, {"ok": True})
                    elif self.path == "/state":
                        self._send(200, cmd_state(be))
                    elif self.path.startswith("/idempotency/"):
                        rid = self.path[len("/idempotency/"):]
                        rec = be.state["idempotency"].get(rid)
                        if not rec:
                            self._send(404, {"error": "unknown_request_id"})
                        else:
                            self._send(rec["code"], rec["body"])
                    else:
                        self._send(404, {"error": "not_found"})
                except HttpError as e:
                    self._send(e.code, e.payload)

        def do_POST(self):
            try:
                n = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(n).decode("utf-8")) if n else {}
            except Exception as e:
                self._send(400, {"error": "bad_json", "detail": str(e)})
                return
            route = ROUTES.get((self.command, self.path))
            if route is None:
                self._send(404, {"error": "not_found"})
                return
            rid = body.get("request_id") if isinstance(body, dict) else None
            with be.lock:
                if rid:
                    key = "%s|%s" % (self.path, rid)
                    digest = hashlib.sha256(
                        json.dumps(body, sort_keys=True, ensure_ascii=False)
                        .encode("utf-8")).hexdigest()
                    rec = be.state["idempotency"].get(key)
                    if rec is not None:
                        if rec["digest"] != digest:
                            self._send(409, {"error": "request_id_conflict",
                                             "request_id": rid})
                            return
                        self._send(rec["code"], rec["body"])
                        return
                snapshot = copy.deepcopy(be.state)
                try:
                    result = route(be, body)
                    code = 200
                except HttpError as e:
                    # 业务拒绝：整份台账回滚到请求前，杜绝半截写入
                    be.state = snapshot
                    result, code = e.payload, e.code
                if rid:
                    be.state["idempotency"][key] = {
                        "digest": digest, "code": code, "body": result}
                    be.save()
                self._send(code, result)

    return Handler


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8080)
    ap.add_argument("--data", required=True)
    args = ap.parse_args()
    be = Backend(args.data)
    t = threading.Thread(target=reconcile_loop, args=(be,), daemon=True)
    t.start()
    httpd = ThreadingHTTPServer(("127.0.0.1", args.port), make_handler(be))
    print("backend listening on %d, data=%s, initialized=%s"
          % (args.port, args.data, be.state["initialized"]))
    httpd.serve_forever()


if __name__ == "__main__":
    main()
