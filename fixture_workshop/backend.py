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
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# -I 隔离模式隐含 -P，不自动把脚本目录加入 sys.path，这里显式补上
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import planner  # noqa: E402
import trace as tracemod  # noqa: E402  可追溯展品交付（使用期/接触/通知/复检/交付）
import deposit as depositmod  # noqa: E402  赞助方押金担保与结算（本地台账）


# ---------------------------------------------------------------- 台账状态

class Backend:
    def __init__(self, data_dir: str):
        self.data_dir = data_dir
        os.makedirs(data_dir, exist_ok=True)
        self.path = os.path.join(data_dir, "backend.json")
        self.lock = threading.RLock()
        self.state = self._blank()
        migrated = False
        if os.path.exists(self.path):
            with open(self.path, "r", encoding="utf-8") as f:
                self.state = json.load(f)
            # 升级前旧台账：补追溯结构，旧组标记不在追溯范围（不补造接触）
            migrated = tracemod.migrate_if_needed(self.state)
            # 押金担保结构同样只增不造：旧组无 guarantee_account，照旧办理
            if depositmod.migrate_if_needed(self.state):
                migrated = True
        if migrated:
            self.save()

    @staticmethod
    def _blank():
        return {"initialized": False, "fixtures": {}, "stations": {},
                "groups": {}, "location": {}, "release": {}, "tickets": {},
                "faults": {}, "repairs": {}, "isolation": {},
                "idempotency": {}, "seq": 0,
                # 可追溯展品交付：使用期 / 展品档案 / 接触 / 工序记录 /
                # 追溯通知 / 复检 / 实际交付
                "trace_schema": tracemod.TRACE_SCHEMA,
                "trace_seq": 0,
                "tenures": {}, "tenure_current": {}, "exhibits": {},
                "contacts": {}, "confirms": {}, "notices": {},
                "reinspections": {}, "deliveries": {},
                # 赞助方押金担保：担保账户 / 担保笔 / 赔款结论 / 面额变更日志
                "deposit_schema": depositmod.DEPOSIT_SCHEMA,
                "deposit_seq": 0,
                "deposit_accounts": {}, "deposit_bonds": {},
                "deposit_claims": {}, "deposit_face_log": []}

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
        involved = set(t.get("take_ids", [])) | set(t.get("return_ids", []))
        for k in ("old_fixture", "new_fixture"):
            if t.get(k):
                involved.add(t[k])
        if fid in involved:
            return t["id"]
    return None


def _group_pending(st, gid: str) -> str | None:
    for t in _pending_tickets(st):
        if t["group"] == gid:
            return t["id"]
    return None


def _swap_replacement_ids(st) -> set:
    return {t["new_fixture"] for t in _pending_tickets(st)
            if t.get("kind") == "swap"}


def _open_order_for(st, fid: str) -> str | None:
    for oid in sorted(st.get("repairs", {})):
        o = st["repairs"][oid]
        if o["fixture"] == fid and o["status"] == "open":
            return oid
    return None


def _isolated_fixtures(st) -> dict:
    return {fid: v for fid, v in st.get("isolation", {}).items()
            if v.get("state") == "isolated"}


def _faulty_fixtures(st) -> set:
    """未结故障集合（含检修 pending）：检修放行经台端核实后才清除。

    可行路径不得依赖尚未核实的检修，因此 pending 维修单在这里一律视为
    仍停用，不参与组合分支。
    """
    return {fid for fid, o in st.get("faults", {}).items()
            if o.get("status") == "open"}


def build_world(st, pending: list[dict], outcomes: dict[str, str]) -> dict:
    """把未决票按给定结果落到夹具去向/ confiscation 上，得到 planner 的确定世界。

    这里同时是“票面结果落到台账”的唯一实现，结清（settle_ticket）复用同一
    套去向规则，保证准入判定与实际入账一致。
    """
    location = {fid: list(where) for fid, where in st["location"].items()}
    release = dict(st["release"])
    isolated = {fid: True for fid in _isolated_fixtures(st)}
    faulty_set = _faulty_fixtures(st)
    for t in pending:
        if outcomes.get(t["id"], "void") != "success":
            continue  # 整笔未办：台账不动
        sid = t["station"]
        if t.get("kind") == "swap":
            old, new = t["old_fixture"], t["new_fixture"]
            location[new] = ["group", t["group"]]
            # 替换件即使在票未决期间被报障，成功后仍接续旧件的拆卸步；
            # 停用状态由 faulty 集合决定，换夹规则可继续适用
            release[new] = t["new_release"]
            release.pop(old, None)
            location[old] = ["station", sid]
            isolated[old] = True
            isolated.pop(new, None)  # 替换件由原组持有（故障状态另记）
            continue
        for fid in t["return_ids"]:
            location[fid] = ["station", sid]
            release.pop(fid, None)
            if fid in t.get("isolate_ids", []) or fid in _faulty_fixtures(st):
                isolated[fid] = True  # 纯退还故障件：进台端隔离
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
        "faulty": {fid: True for fid in faulty_set},
        "isolated": isolated,
    }


def check_all_outcomes(st, extra_ticket: dict | None = None) -> dict:
    """对所有未决票结果组合做可行性判定。

    未决维修单不参与组合分支：其合格结果尚未核实，所有组合里故障件都保持
    停用，可行路径不得依赖它。检修核实只影响后续台账落账，不影响当前判定。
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


def apply_ticket_success(st, t: dict):
    """把一张票的 success 结果落到台账（与 build_world 的规则一致）。"""
    sid = t["station"]
    if t.get("kind") == "swap":
        old, new = t["old_fixture"], t["new_fixture"]
        st["location"][new] = ["group", t["group"]]
        # 替换件（即使在票未决期间被报障）仍接续旧件的拆卸步；停用状态由
        # 故障台账决定，不靠省略 release 来体现，保住“可继续按同样规则替换”。
        st["release"][new] = t["new_release"]
        st["release"].pop(old, None)
        st["location"][old] = ["station", sid]
        st["isolation"][old] = {"station": sid, "state": "isolated",
                                "via": "swap", "ticket": t["id"]}
        _clear_deferred_fault_iso(st, old, sid)
        # 换夹成功：给新装上展品的替换件登记一次接触（旧件历史接触保留）
        tracemod.record_ticket_contacts(st, t)
        return
    for fid in t["return_ids"]:
        st["location"][fid] = ["station", sid]
        st["release"].pop(fid, None)
        if fid in t.get("isolate_ids", []) or fid in _faulty_fixtures(st):
            st["isolation"][fid] = {"station": sid, "state": "isolated",
                                    "via": "return", "ticket": t["id"]}
            _clear_deferred_fault_iso(st, fid, sid)
    for fid in t["take_ids"]:
        st["location"][fid] = ["group", t["group"]]
        st["release"][fid] = t["take_release"][fid]
    # 取用成功：给每只新装到展品上的夹具登记一次接触（与结清同一变更生效）
    tracemod.record_ticket_contacts(st, t)


def _clear_deferred_fault_iso(st, fid: str, sid: str):
    """故障件经换夹/退还真正进入某台隔离区后，更新其维修单的隔离通知状态。"""
    oid = _open_order_for(st, fid)
    if oid is None:
        return
    rep = st["repairs"][oid]
    iso = rep.get("isolation", {})
    if iso.get("status") == "deferred":
        iso["status"] = "success"
        iso["receipt"] = {"isolation_id": oid, "station": sid,
                          "fixtures": [fid], "decision": "success",
                          "via": "ticket"}


def settle_ticket(st, t: dict, receipt: dict):
    """按台端回执结清一张未决票（仅 pending 时有效）。"""
    if t["status"] != "pending":
        return
    decision = receipt["decision"]
    if decision == "success":
        apply_ticket_success(st, t)
        # 押金担保与票 success 同一变更：核实旧担保归还/换下并按条件结算、
        # 为本次取用/换入按出票面额快照成立新担保（void 不动押金台账）
        depositmod.on_ticket_success(st, t)
    # void：整笔未办，台账不变
    t["status"] = decision
    t["receipt"] = receipt
    _resolve_after_ticket(st, t, decision)


def _resolve_after_ticket(st, t: dict, decision: str):
    """票结清后，处理未决期间被报障件在真实去向下的隔离。

    - 换夹成功：旧件隔离已随票成功落地；替换件若带故障则仍归原组持有，不在
      此隔离。
    - 换夹 void：替换件仍在柜上（票未动），就地隔离该台。
    - 其他票（void 时）未取走的故障件、成功时已退还的故障件：已在柜上但尚未
      隔离的，一律就地隔离，保证“仍在柜的故障件就地隔离”落实。
    """
    sid = t["station"]
    involved = set(t.get("take_ids", [])) | set(t.get("return_ids", []))
    for k in ("old_fixture", "new_fixture"):
        if t.get(k):
            involved.add(t[k])
    # 换夹成功：替换件按持有状态处理，不在此处隔离；旧件已隔离
    if t.get("kind") == "swap" and decision == "success":
        involved.discard(t["new_fixture"])
    for fid in sorted(involved):
        if fid not in _faulty_fixtures(st):
            continue
        if st["location"].get(fid) != ["station", sid]:
            continue  # 已被取走（归组）或已在他台隔离，无需就地隔离
        iso = st["isolation"].get(fid)
        if iso is not None and iso.get("state") == "isolated":
            continue
        st["isolation"][fid] = {"station": sid, "state": "isolated",
                                "via": "report", "ticket": None}
        oid = _open_order_for(st, fid)
        if oid and st["repairs"][oid]["isolation"].get("status") == "deferred":
            st["repairs"][oid]["isolation"] = {"status": "pending",
                                               "receipt": None}
            _deliver_isolation(st, st["repairs"][oid])


def settle_repair(st, o: dict, receipt: dict):
    """按台端回执结清一张未决维修单（仅 pending 时有效）。

    只有台端确认合格（success）才撤销故障、恢复该件借用资格；void 时故障
    与隔离状态原样保留，可重试。
    """
    if o["status"] != "pending":
        return
    decision = receipt["decision"]
    o["status"] = decision
    o["receipt"] = receipt
    if decision == "success":
        fid = o["fixture"]
        f = st["faults"][fid]
        f["status"] = "cleared"
        f["cleared_by"] = o["id"]
        iso = st["isolation"].get(fid)
        if iso is not None and iso.get("state") == "isolated":
            iso["state"] = "cleared"
            iso["repair"] = o["id"]
        # 后台核实检修合格与使用期更替在同一变更内一致完成：旧期封口、
        # 新期开启；重复回执在上方 status 守卫处即返回，不会再次更替。
        tracemod.rollover_tenure(st, o)


def _pending_repairs(st):
    return [st["repairs"][oid] for oid in sorted(st["repairs"])
            if st["repairs"][oid]["status"] == "pending"]


def reconcile(be: Backend):
    """结清所有未决票与未决维修单，两种情况都覆盖：
    - 台端已执行而回包丢失：GET 即查回原回执；
    - 台端当初离线、根本没收到：GET 得到 404，则持原号重新 POST 投递，
      编号不变；台端若已落盘则走幂等分支返回首次回执。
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
                code, obj = station_call(st, sid, "POST", "/tickets",
                                         _ticket_wire(t))
            except Exception:
                continue
            if code == 200:
                settle_ticket(st, t, obj)
                changed = True
            # 503（仍离线/丢回包）：保持 pending，下轮再试
        for o in _pending_repairs(st):
            sid = o["station"]
            try:
                code, obj = station_call(st, sid, "GET",
                                         "/repairs/%s" % o["id"])
            except Exception:
                continue
            if code == 200 and obj.get("repair_id") == o["id"]:
                settle_repair(st, o, obj)
                changed = True
                continue
            if code != 404:
                continue
            try:
                code, obj = station_call(st, sid, "POST", "/repairs",
                                         _repair_wire(o))
            except Exception:
                continue
            if code == 200:
                settle_repair(st, o, obj)
                changed = True
        # 就地隔离通知同样要核实：台端已执行而回包丢失时凭原单查回
        for oid in sorted(st["repairs"]):
            o = st["repairs"][oid]
            iso = o.get("isolation", {})
            if iso.get("status") != "pending":
                continue
            fiso = st["isolation"].get(o["fixture"])
            if fiso is None or fiso.get("state") != "isolated":
                continue
            sid = fiso["station"]
            try:
                code, obj = station_call(st, sid, "GET",
                                         "/isolations/%s" % oid)
            except Exception:
                continue
            if code == 200 and obj.get("isolation_id") == oid:
                iso["status"] = "success"
                iso["receipt"] = obj
                changed = True
                continue
            if code != 404:
                continue
            try:
                code, obj = station_call(st, sid, "POST", "/isolate",
                                         _isolate_wire(o, sid))
            except Exception:
                continue
            if code == 200:
                iso["status"] = "success"
                iso["receipt"] = obj
                changed = True
        if changed:
            be.save()


def _ticket_wire(t: dict) -> dict:
    """票据投递报文（新票与重投共用，保证原票原号同内容）。"""
    keys = ("id", "group", "station", "take_ids", "return_ids",
            "take_release", "kind", "isolate_ids", "old_fixture",
            "new_fixture", "new_release")
    return {k: t[k] for k in keys if k in t}


def _repair_wire(o: dict) -> dict:
    return {k: o[k] for k in ("id", "fixture", "station")}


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
        info = {"category": cat, "home": home}
        # 兼容在登记时直接给出押金面额（整数分 >0）；财务事后仍可用
        # POST /deposit/fixtures 调整，调整只影响之后出票的快照
        face = item.get("deposit_cents", item.get("deposit_face_cents"))
        if face is not None:
            if not depositmod.valid_face(face):
                raise HttpError(400, "bad_deposit_amount", fixture=fid,
                                detail="夹具押金面额必须是大于零的整数分")
            info["deposit_cents"] = int(face)
        st["fixtures"][fid] = info
        st["location"][fid] = ["station", home]
    st["initialized"] = True
    # 每只夹具自登记起拥有第 1 个使用期（旧期保留、检修核实后更替）
    tracemod.init_registration_tenures(st)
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
    # 新受理的每组对应一件展品：展品号缺省沿用组号，保证旧调用方式仍可用。
    # 升级前已落盘的旧组在迁移时标记 traceable=False，不会走到这里。
    ex_in = body.get("exhibit")
    ex_in = ex_in if isinstance(ex_in, dict) else {}
    exhibit_id = body.get("exhibit_id") or ex_in.get("id") or gid
    exhibit_name = body.get("exhibit_name") or ex_in.get("name") or exhibit_id
    if not isinstance(exhibit_id, str) or not exhibit_id.strip():
        raise HttpError(400, "bad_exhibit_id")
    exhibit_id = exhibit_id.strip()
    if not isinstance(exhibit_name, str):
        exhibit_name = str(exhibit_name)
    for other_gid, ex in st.get("exhibits", {}).items():
        if ex.get("exhibit_id") == exhibit_id and other_gid != gid:
            raise HttpError(409, "exhibit_exists", exhibit_id=exhibit_id,
                            gid=other_gid)
    # 新组可选用一个赞助方担保账户（多组共用同一账户）；不选则按原方式办理。
    # 账户必须已由财务建立（入款/面额均由财务随后或事先登记）。
    guarantee_account = body.get("guarantee_account") or body.get("deposit_account")
    if guarantee_account is not None:
        if not isinstance(guarantee_account, str) or not guarantee_account.strip():
            raise HttpError(400, "bad_guarantee_account")
        guarantee_account = guarantee_account.strip()
        if guarantee_account not in st.get("deposit_accounts", {}):
            raise HttpError(404, "unknown_deposit_account",
                            account_id=guarantee_account)
    st["groups"][gid] = {"steps": steps, "progress": 0, "status": "active",
                         "traceable": True, "exhibit_id": exhibit_id,
                         "guarantee_account": guarantee_account}
    st["exhibits"][gid] = {"gid": gid, "exhibit_id": exhibit_id,
                           "name": exhibit_name.strip() or exhibit_id,
                           "traceable": True, "legacy": False,
                           "created_at": time.time()}
    require_combo_ok(st)  # 受理后所有已受理组仍须能全部做完并退齐；拒绝由 HTTP 层回滚
    be.save()
    return {"ok": True, "gid": gid, "exhibit_id": exhibit_id,
            "exhibit_name": st["exhibits"][gid]["name"], "steps": len(steps),
            "guarantee_account": guarantee_account}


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
        if fid in _faulty_fixtures(st):
            # 故障件（未放行）不能作为工序确认所用的夹具
            raise HttpError(409, "fixture_faulty", fixture=fid,
                            repair_id=_open_order_for(st, fid))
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
    # 工序确认生效：落工序记录，并按实际使用编号各登记一次接触（同一变更）
    op = tracemod.record_confirm(st, gid, mi, use_fids, p + 1)
    _refresh_group_status(st, gid)
    be.save()
    return {"ok": True, "gid": gid, "progress": g["progress"],
            "status": g["status"],
            "confirm_id": op["id"] if op else None,
            "contact_ids": op["contact_ids"] if op else []}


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
    # 担保账户在受理组时确定，此后该组所有票的担保都归此账户
    acct_id = g.get("guarantee_account")
    if acct_id is not None and acct_id not in st.get("deposit_accounts", {}):
        raise HttpError(409, "unknown_deposit_account", account_id=acct_id)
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
    deposit_faces: dict[str, int] = {}
    for fid in take:
        if fid not in st["fixtures"]:
            raise HttpError(400, "unknown_fixture", fixture=fid)
        if st["location"][fid] != ["station", sid]:
            raise HttpError(409, "fixture_not_at_station", fixture=fid,
                            station=sid, at=st["location"][fid])
        if fid in _faulty_fixtures(st):
            # 故障件不能再借给任何组
            raise HttpError(409, "fixture_faulty", fixture=fid,
                            repair_id=_open_order_for(st, fid))
        if fid in _isolated_fixtures(st):
            raise HttpError(409, "fixture_isolated", fixture=fid,
                            station=_isolated_fixtures(st)[fid]["station"])
        busy = _fixture_busy_in_pending(st, fid)
        if busy:
            raise HttpError(409, "fixture_in_pending_ticket", fixture=fid,
                            ticket_id=busy)
        k = take_release.get(fid)
        if not isinstance(k, int) or not (p + 1 <= k <= nsteps):
            raise HttpError(400, "bad_take_release_step", fixture=fid)
        if acct_id is not None:
            # 选用担保的组只能取用已设置正整数押金面额的夹具；面额在出票时
            # 快照进票，担保按此金额成立，事后改额不影响本笔。
            face = st["fixtures"][fid].get("deposit_cents")
            if not depositmod.valid_face(face):
                raise HttpError(409, "deposit_face_not_set", fixture=fid,
                                detail="担保组只能取用已设置正整数押金面额的夹具")
            deposit_faces[fid] = int(face)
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
    # 故障件只能退还到某台隔离区，普通件不得虚报隔离
    isolate_ids = sorted(fid for fid in ret if fid in _faulty_fixtures(st))

    tid = be.next_id("T")
    ticket = {"id": tid, "group": gid, "station": sid, "kind": "transfer",
              "take_ids": sorted(take), "return_ids": sorted(ret),
              "take_release": take_release,
              "isolate_ids": isolate_ids,
              "status": "pending", "receipt": None, "created_at": time.time()}
    if acct_id is not None:
        ticket["guarantee_account"] = acct_id
        ticket["deposit_faces"] = deposit_faces
    # 纯退还故障件：票面本身不依赖后续完工，不因“当前无法完工”而拒绝
    pure_fault_return = (not take and ret and len(isolate_ids) == len(ret))
    if not pure_fault_return:
        require_combo_ok(st, extra_ticket=ticket)
    # 押金全组合资金准入：任一结果组合下账户都须覆盖应扣赔款+仍留担保；
    # 资金不足在此拒绝，票不落账、不投递台端。
    deposit_guard = depositmod.check_ticket_funds(st, ticket)
    st["tickets"][tid] = ticket
    be.save()  # 投递前先落盘，保证重启后仍持原票查回

    delivery_error = None
    try:
        code, obj = station_call(st, sid, "POST", "/tickets",
                                 _ticket_wire(ticket))
    except Exception as e:
        code, obj, delivery_error = 0, {}, str(e)
    if code == 200:
        settle_ticket(st, ticket, obj)
    else:
        # offline / reply_lost / 连接失败：保持 pending，交查回机制处理
        delivery_error = obj.get("error") if obj else delivery_error
    be.save()
    out = {"ok": True, "ticket": _public_ticket(st, tid)}
    if deposit_guard is not None:
        out["deposit_guard"] = {
            "account_id": acct_id,
            "worst_obligation_cents": deposit_guard["worst_obligation_cents"],
            "worst_outcomes": deposit_guard["worst_outcomes"],
            "safe_refundable_cents": deposit_guard["safe_refundable_cents"],
            "scenarios": depositmod._combo_summary(deposit_guard["combos"])}
    if ticket["status"] == "pending":
        out["delivery"] = delivery_error or "pending_reconcile"
    return out


def cmd_report_fault(be: Backend, body: dict) -> dict:
    """凭夹具编号开维修单；报障立即生效，不做可行性准入。"""
    st = be.state
    if not st["initialized"]:
        raise HttpError(400, "not_initialized")
    fid = body.get("fixture")
    if fid not in st["fixtures"]:
        raise HttpError(404, "unknown_fixture", fixture=fid)
    if fid in _faulty_fixtures(st):
        raise HttpError(409, "fixture_already_faulty", fixture=fid,
                        repair_id=_open_order_for(st, fid))
    oid = be.next_id("R")
    # 维修单先为 open；故障立即生效，合格确认后才恢复借用资格
    st["repairs"][oid] = {
        "id": oid, "fixture": fid, "station": None, "status": "open",
        "receipt": None, "created_at": time.time(),
        "reported_at_location": list(st["location"][fid]),
        "isolation": {"status": "n/a", "receipt": None},
    }
    st["faults"][fid] = {"repair_id": oid, "status": "open",
                         "reported_at": time.time()}
    # 报障不改变实物去向：仍在柜的故障件就地隔离（由该台执行），
    # 仍在组手里的保持持有，等待换夹或到拆卸步后退还隔离。
    # 该件若已被某张未决票承诺（换夹的旧件/替换件等），success 结果会改变
    # 其实际位置，故隔离处置等票结清后按真实结果再定（见 _resolve_after_ticket）。
    loc = st["location"][fid]
    committed = _fixture_busy_in_pending(st, fid)
    if loc[0] == "station" and committed is None:
        sid = loc[1]
        st["isolation"][fid] = {"station": sid, "state": "isolated",
                                "via": "report", "ticket": None}
        st["repairs"][oid]["isolation"] = {"status": "pending",
                                           "receipt": None}
        be.save()
        _deliver_isolation(st, st["repairs"][oid])
    else:
        note = ("held by %s" % loc[1] if loc[0] == "group"
                else "committed to pending %s" % committed)
        st["repairs"][oid]["isolation"] = {
            "status": "deferred",
            "note": note + "; isolate via swap or return"}
    be.save()
    out = {"ok": True, "repair_id": oid, "fixture": fid,
           "faulty": True, "location": _loc_view(st, fid),
           "pending_ticket": _fixture_busy_in_pending(st, fid),
           "note": "fault latched immediately; repair must be confirmed "
                   "at the station where this fixture is isolated"}
    iso = st["repairs"][oid]["isolation"]
    if iso.get("status") == "pending":
        out["isolation_delivery"] = "pending_reconcile"
    return out


def _deliver_isolation(st, o: dict) -> str:
    """把“就地隔离”通知实际持有该件的台端（幂等、可查回）。"""
    iso = st["repairs"][o["id"]]["isolation"]
    if iso["status"] == "success":
        return "success"
    fiso = st["isolation"].get(o["fixture"])
    if fiso is None or fiso.get("state") != "isolated":
        return iso["status"]
    sid = fiso["station"]
    try:
        code, obj = station_call(st, sid, "POST", "/isolate",
                                 _isolate_wire(o, sid))
    except Exception:
        iso["status"] = "pending"
        return "pending_reconcile"
    if code == 200:
        iso["status"] = "success"
        iso["receipt"] = obj
        return "success"
    iso["status"] = "pending"
    return "pending_reconcile"


def _isolate_wire(o: dict, sid: str) -> dict:
    return {"id": o["id"], "fixture": o["fixture"],
            "fixtures": [o["fixture"]], "station": sid}


def _deliver_pending_isolations(st):
    """把已报障、仍在柜上就地隔离的件通知台端（幂等、可重试）。"""
    for oid in sorted(st["repairs"]):
        o = st["repairs"][oid]
        iso = o.get("isolation", {})
        if iso.get("status") == "pending":
            _deliver_isolation(st, o)


def cmd_swap(be: Backend, body: dict) -> dict:
    """签发换夹票：故障旧件（仍夹持）与该台一只同类可用替换件整笔换夹。"""
    st = be.state
    gid = body.get("gid")
    sid = body.get("station")
    old = body.get("old_fixture")
    new = body.get("new_fixture")
    if gid not in st["groups"]:
        raise HttpError(404, "unknown_group", gid=gid)
    if sid not in st["stations"]:
        raise HttpError(404, "unknown_station", station=sid)
    if old not in st["fixtures"]:
        raise HttpError(404, "unknown_fixture", fixture=old)
    if new not in st["fixtures"]:
        raise HttpError(404, "unknown_fixture", fixture=new)
    if old == new:
        raise HttpError(400, "swap_same_fixture")
    g = st["groups"][gid]
    if g["status"] == "done":
        raise HttpError(409, "group_already_done", gid=gid)
    block = _group_pending(st, gid)
    if block:
        raise HttpError(409, "group_has_pending_ticket", ticket_id=block)
    if st["location"][old] != ["group", gid]:
        raise HttpError(409, "old_fixture_not_held", fixture=old, group=gid)
    if old not in _faulty_fixtures(st):
        raise HttpError(409, "old_fixture_not_faulty", fixture=old,
                        repair_id=_open_order_for(st, old))
    p = g["progress"]
    nsteps = len(g["steps"])
    r = st["release"].get(old)
    if old in _swap_replacement_ids(st) and r is None:
        # 替换件在票未决期间即被报障：按票面 success 它会接续旧件拆卸步
        pending_swap = next(t for t in _pending_tickets(st)
                            if t.get("kind") == "swap"
                            and t.get("new_fixture") == old)
        r = pending_swap["new_release"]
    elif r is None:
        # 已换夹的故障件不接续拆卸（保持停用），直接退还隔离即可
        raise HttpError(409, "bad_release_state", fixture=old)
    if r <= p:
        # 已到拆卸步：直接纯退还隔离即可，不必换夹
        raise HttpError(409, "fault_fixture_not_clamped", fixture=old,
                        release_step=r, progress=p)
    if st["fixtures"][new]["category"] != st["fixtures"][old]["category"]:
        raise HttpError(409, "swap_category_mismatch", fixture=new,
                        expected=st["fixtures"][old]["category"],
                        actual=st["fixtures"][new]["category"])
    if st["location"][new] != ["station", sid]:
        raise HttpError(409, "replacement_not_at_station", fixture=new,
                        station=sid, at=st["location"][new])
    if new in _faulty_fixtures(st):
        raise HttpError(409, "replacement_faulty", fixture=new,
                        repair_id=_open_order_for(st, new))
    if new in _isolated_fixtures(st):
        raise HttpError(409, "replacement_isolated", fixture=new,
                        station=_isolated_fixtures(st)[new]["station"])
    busy = _fixture_busy_in_pending(st, old) or _fixture_busy_in_pending(st, new)
    if busy:
        raise HttpError(409, "fixture_in_pending_ticket", fixture=old
                        if _fixture_busy_in_pending(st, old) else new,
                        ticket_id=busy)
    # 担保组换夹：换入件同样只能是有面额夹具（出票快照）；故障旧件必须对应
    # 一笔尚未核实换下的原担保，换夹成功时由该票核实其“换下”。
    acct_id = g.get("guarantee_account")
    deposit_face_new = None
    if acct_id is not None:
        if acct_id not in st.get("deposit_accounts", {}):
            raise HttpError(409, "unknown_deposit_account", account_id=acct_id)
        face = st["fixtures"][new].get("deposit_cents")
        if not depositmod.valid_face(face):
            raise HttpError(409, "deposit_face_not_set", fixture=new,
                            detail="担保组换入的夹具也必须已设置正整数押金面额")
        deposit_face_new = int(face)
        if depositmod.find_open_bond(st, old, gid=gid,
                                     account_id=acct_id) is None:
            raise HttpError(409, "deposit_bond_missing_for_old", fixture=old,
                            gid=gid, account_id=acct_id)
    tid = be.next_id("T")
    ticket = {"id": tid, "group": gid, "station": sid, "kind": "swap",
              "take_ids": [], "return_ids": [],
              "take_release": {}, "isolate_ids": [],
              "old_fixture": old, "new_fixture": new, "new_release": r,
              "status": "pending", "receipt": None, "created_at": time.time()}
    if acct_id is not None:
        ticket["guarantee_account"] = acct_id
        ticket["deposit_face_new"] = deposit_face_new
        ticket["deposit_faces"] = {new: deposit_face_new}
    require_combo_ok(st, extra_ticket=ticket)
    deposit_guard = depositmod.check_ticket_funds(st, ticket)
    st["tickets"][tid] = ticket
    be.save()
    try:
        code, obj = station_call(st, sid, "POST", "/tickets", ticket)
    except Exception as e:
        code, obj = 0, {"error": str(e)}
    if code == 200:
        settle_ticket(st, ticket, obj)
    delivery_error = None if code == 200 else (obj or {}).get("error")
    be.save()
    out = {"ok": True, "ticket": _public_ticket(st, tid)}
    if deposit_guard is not None:
        out["deposit_guard"] = {
            "account_id": acct_id,
            "worst_obligation_cents": deposit_guard["worst_obligation_cents"],
            "worst_outcomes": deposit_guard["worst_outcomes"],
            "safe_refundable_cents": deposit_guard["safe_refundable_cents"],
            "scenarios": depositmod._combo_summary(deposit_guard["combos"])}
    if ticket["status"] == "pending":
        out["delivery"] = delivery_error or "pending_reconcile"
    return out


def cmd_confirm_repair(be: Backend, body: dict) -> dict:
    """检修合格由故障件实际已隔离的发放台按维修单确认。

    确认落账为 pending 并持久化，后台守护线程核实台端结果（或原单重投递）
    后才恢复借用资格；掉线/丢回包时凭原维修单查回。
    """
    st = be.state
    oid = body.get("repair_id") or body.get("id")
    if oid not in st["repairs"]:
        raise HttpError(404, "unknown_repair", repair_id=oid)
    o = st["repairs"][oid]
    if o["status"] == "success":
        return {"ok": True, "repair": _public_repair(st, oid),
                "replayed": True}
    if o["status"] == "pending":
        raise HttpError(409, "repair_pending", repair_id=oid)
    if o["status"] != "open":
        raise HttpError(409, "repair_not_open", repair_id=oid,
                        status=o["status"])
    sid = body.get("station")
    if sid not in st["stations"]:
        raise HttpError(404, "unknown_station", station=sid)
    fid = o["fixture"]
    busy = _fixture_busy_in_pending(st, fid)
    if busy:
        raise HttpError(409, "fixture_in_pending_ticket", fixture=fid,
                        ticket_id=busy)
    iso = st["isolation"].get(fid)
    if iso is None or iso.get("state") != "isolated":
        raise HttpError(409, "fixture_not_isolated", fixture=fid,
                        repair_id=oid)
    if iso["station"] != sid:
        raise HttpError(409, "fixture_isolated_elsewhere", fixture=fid,
                        isolated_at=iso["station"], station=sid)
    o["station"] = sid
    o["status"] = "pending"
    be.save()
    # 先补齐就地隔离通知，保证台端确实在隔离区、检修确认能够成立
    iso_rep = o.get("isolation", {})
    if iso_rep.get("status") == "pending":
        _deliver_isolation(st, o)
    if iso_rep.get("status") == "deferred":
        iso_rep["status"] = "success"  # 件经票面进隔离区，无需再发通知
    be.save()
    try:
        code, obj = station_call(st, sid, "POST", "/repairs",
                                 _repair_wire(o))
    except Exception as e:
        code, obj = 0, {"error": str(e)}
    if code == 200:
        settle_repair(st, o, obj)
    delivery_error = None if code == 200 else (obj or {}).get("error")
    be.save()
    out = {"ok": True, "repair": _public_repair(st, oid)}
    if o["status"] == "pending":
        out["delivery"] = delivery_error or "pending_reconcile"
    return out


def cmd_repair_receipt(be: Backend, body: dict) -> dict:
    """台端维修单回执晚到/重送入口；矛盾回执 409。"""
    st = be.state
    oid = body.get("repair_id") or body.get("id")
    if oid not in st["repairs"]:
        raise HttpError(404, "unknown_repair", repair_id=oid)
    o = st["repairs"][oid]
    receipt = body.get("receipt")
    if not isinstance(receipt, dict) \
            or receipt.get("repair_id") != oid \
            or receipt.get("decision") not in ("success", "void"):
        raise HttpError(400, "bad_repair_receipt")
    if o["status"] == "pending":
        settle_repair(st, o, receipt)
        be.save()
        return {"ok": True, "settled": o["status"]}
    if o["status"] == receipt["decision"]:
        return {"ok": True, "settled": o["status"], "replayed": True}
    raise HttpError(409, "repair_finalized_conflict", current=o["status"],
                    received=receipt["decision"])


def _loc_view(st, fid):
    where = st["location"].get(fid)
    if where is None:
        return None
    iso = st.get("isolation", {}).get(fid)
    if where[0] == "station" and iso and iso.get("state") == "isolated":
        return ["isolation", iso["station"]]
    return list(where)


def _public_repair(st, oid):
    o = st["repairs"][oid]
    iso = st.get("isolation", {}).get(o["fixture"])
    return {"id": o["id"], "fixture": o["fixture"], "station": o["station"],
            "status": o["status"], "receipt": o["receipt"],
            "isolated_at": iso["station"] if iso else None,
            "isolation_state": iso["state"] if iso else None,
            "reported_at_location": o["reported_at_location"]}


def _public_isolation(st, fid):
    iso = st.get("isolation", {}).get(fid)
    if not iso:
        return None
    return {k: iso.get(k) for k in ("station", "state", "via", "ticket")}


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
                         for t in pending},
            "faulty": sorted(_faulty_fixtures(st)), **res}


def _public_ticket(st, tid):
    t = st["tickets"][tid]
    out = {"id": t["id"], "group": t["group"], "station": t["station"],
           "kind": t.get("kind", "transfer"),
           "take_ids": t["take_ids"], "return_ids": t["return_ids"],
           "take_release": t["take_release"], "status": t["status"],
           "receipt": t["receipt"]}
    for k in ("isolate_ids", "old_fixture", "new_fixture", "new_release"):
        if t.get(k):
            out[k] = t[k]
    for k in ("guarantee_account", "deposit_faces", "deposit_face_new"):
        if t.get(k) is not None:
            out[k] = t[k]
    return out


def cmd_state(be: Backend) -> dict:
    st = be.state
    faulty = _faulty_fixtures(st)
    isolated = _isolated_fixtures(st)
    fixtures_view = {}
    for fid, info in sorted(st["fixtures"].items()):
        where = st["location"].get(fid)
        grp = where[1] if where and where[0] == "group" else None
        fixtures_view[fid] = {
            "category": info["category"], "home": info["home"],
            "deposit_cents": info.get("deposit_cents"),
            "location": where,
            "verified_location": _loc_view(st, fid),
            "release_step": st["release"].get(fid),
            "removable": (where is not None and where[0] == "group"
                          and st["release"].get(fid) is not None
                          and st["release"][fid]
                          <= st["groups"][where[1]]["progress"]),
            "faulty": fid in faulty,
            "repair_id": st["faults"].get(fid, {}).get("repair_id")
                         if fid in faulty else None,
            "usable": (fid not in faulty and fid not in isolated),
            "isolation": _public_isolation(st, fid),
            # 换夹后替换件接续旧件拆卸步：该组当前适用的拆卸工序
            "group_disassembly": (
                {"group": grp,
                 "release_step": st["release"].get(fid),
                 "clamped": st["release"].get(fid) is not None
                 and st["release"][fid] > st["groups"][grp]["progress"],
                 "progress": st["groups"][grp]["progress"]}
                if grp is not None else None),
        }
    groups_view = {}
    for gid, g in sorted(st["groups"].items()):
        _refresh_group_status(st, gid)
        ex = st.get("exhibits", {}).get(gid, {})
        groups_view[gid] = {
            "progress": g["progress"], "total_steps": len(g["steps"]),
            "status": g["status"],
            "holds": sorted(fid for fid, w in st["location"].items()
                            if w == ["group", gid]),
            "pending_ticket": _group_pending(st, gid),
            "traceable": g.get("traceable", True),
            "guarantee_account": g.get("guarantee_account"),
            "exhibit_id": g.get("exhibit_id", ex.get("exhibit_id", gid)),
            "exhibit_name": ex.get("name"),
            "delivery_id": tracemod.delivery_for_gid(st, gid)["id"]
                           if tracemod.delivery_for_gid(st, gid) else None,
        }
    return {
        "initialized": st["initialized"],
        "trace_schema": st.get("trace_schema"),
        "trace_seq": st.get("trace_seq", 0),
        "stations": {sid: {"port": cfg["port"]}
                     for sid, cfg in st["stations"].items()},
        "fixtures": fixtures_view,
        "groups": groups_view,
        "faults": {fid: dict(rec, usable=False)
                   for fid, rec in sorted(st.get("faults", {}).items())},
        "repairs": {oid: _public_repair(st, oid)
                    for oid in sorted(st.get("repairs", {}))},
        "isolation": {fid: _public_isolation(st, fid)
                      for fid in sorted(isolated)},
        "pending_tickets": [_public_ticket(st, t["id"])
                            for t in _pending_tickets(st)],
        "pending_repairs": [oid for oid in sorted(st["repairs"])
                            if st["repairs"][oid]["status"] == "pending"],
        "tickets": {tid: _public_ticket(st, tid)
                    for tid in sorted(st["tickets"])},
        # ---- 可追溯展品交付台账 ----
        "tenures": {tid: tracemod.tenure_view(st, t)
                    for tid, t in sorted(st.get("tenures", {}).items(),
                                         key=lambda kv: tracemod.id_num(kv[0]))},
        "contacts": {cid: tracemod.contact_view(c)
                     for cid, c in sorted(st.get("contacts", {}).items(),
                                          key=lambda kv: tracemod.id_num(kv[0]))},
        "confirms": {oid: op for oid, op in sorted(
            st.get("confirms", {}).items(),
            key=lambda kv: tracemod.id_num(kv[0]))},
        "notices": {nid: tracemod.notice_public(n)
                    for nid, n in sorted(st.get("notices", {}).items(),
                                         key=lambda kv: tracemod.id_num(kv[0]))},
        "reinspections": {rid: ri for rid, ri in sorted(
            st.get("reinspections", {}).items(),
            key=lambda kv: tracemod.id_num(kv[0]))},
        "deliveries": {did: tracemod.delivery_view(d)
                       for did, d in sorted(st.get("deliveries", {}).items(),
                                            key=lambda kv: tracemod.id_num(kv[0]))},
        "exhibits": {gid: tracemod.exhibit_record_view(st, gid)
                     for gid in sorted(st.get("exhibits", {}))},
        # ---- 赞助方押金担保与结算（明细见 /deposit/*） ----
        "deposit": depositmod.summary_view(st),
    }


# ---------------------------------------------------------------- 追溯交付

def _require_traceable_group(st: dict, gid: str) -> dict:
    if gid not in st.get("groups", {}):
        raise HttpError(404, "unknown_group", gid=gid)
    g = st["groups"][gid]
    if g.get("traceable", True) is False:
        raise HttpError(409, "legacy_group_out_of_trace_scope", gid=gid,
                        detail="升级前已受理的组沿用原办理方式，不在追溯范围，"
                               "不补造接触记录")
    return g


def cmd_publish_notice(be: Backend, body: dict) -> dict:
    """质检员针对指定夹具使用期发布追溯通知（只写通知，不动任何业务状态）。"""
    st = be.state
    tid = (body.get("tenure_id") or body.get("tenure")
           or body.get("period_id") or body.get("period"))
    if not tid or tid not in st.get("tenures", {}):
        raise HttpError(404, "unknown_tenure", tenure_id=tid)
    tenure = st["tenures"][tid]
    title = body.get("title")
    inspector = body.get("inspector")
    note = body.get("note")
    if title is not None and not isinstance(title, str):
        raise HttpError(400, "bad_notice_title")
    if inspector is not None and not isinstance(inspector, str):
        raise HttpError(400, "bad_inspector")
    nid = tracemod.alloc(st, "NT")
    notice = {
        "id": nid, "tenure_id": tid, "fixture": tenure["fixture"],
        "title": (title or ("追溯通知 %s（夹具 %s 第 %d 使用期）"
                            % (nid, tenure["fixture"], tenure["ordinal"]))),
        "inspector": inspector or "质检员",
        "note": note if isinstance(note, str) else None,
        "created_at": time.time(),
    }
    st["notices"][nid] = notice
    be.save()
    return {"ok": True, "notice": tracemod.notice_public(notice),
            "detail": tracemod.build_notice_view(st, nid)}


def cmd_register_reinspection(be: Backend, body: dict) -> dict:
    """质检员登记复检合格，注明通知/展品/本次覆盖的已证实接触。

    复检只解除所列接触在该通知下的原因；该展品在本通知下若还有未决票
    待核实原因，必须先结清（成功补实或整笔撤销）。
    """
    st = be.state
    nid = body.get("notice_id") or body.get("notice")
    if not nid or nid not in st.get("notices", {}):
        raise HttpError(404, "unknown_notice", notice_id=nid)
    notice = st["notices"][nid]
    gid = _resolve_gid(st, body)
    if not gid:
        raise HttpError(400, "need_gid_or_exhibit_id")
    _require_traceable_group(st, gid)
    contact_ids = body.get("contact_ids")
    if contact_ids is None:
        contact_ids = body.get("contacts")
    if isinstance(contact_ids, list):
        norm = []
        for item in contact_ids:
            if isinstance(item, str):
                norm.append(item)
            elif isinstance(item, dict) and item.get("id"):
                norm.append(item["id"])
        contact_ids = norm
    if not isinstance(contact_ids, list) or not contact_ids:
        raise HttpError(400, "need_contact_ids")
    if len(set(contact_ids)) != len(contact_ids):
        raise HttpError(400, "dup_contact_ids")
    tenure_id = notice["tenure_id"]
    for cid in contact_ids:
        c = st.get("contacts", {}).get(cid)
        if c is None:
            raise HttpError(404, "unknown_contact", contact_id=cid)
        if c["tenure_id"] != tenure_id:
            raise HttpError(409, "contact_tenure_mismatch", contact_id=cid,
                            contact_tenure=c["tenure_id"],
                            notice_tenure=tenure_id)
        if c["gid"] != gid:
            raise HttpError(409, "contact_not_for_exhibit", contact_id=cid,
                            contact_group=c["gid"], gid=gid)
    pending = tracemod.pending_install_tickets(st, notice["fixture"], gid)
    if pending:
        raise HttpError(409, "pending_reasons_must_settle_first", gid=gid,
                        pending_ticket_ids=[t["id"] for t in pending],
                        pending_reasons=[tracemod._ticket_reason_view(t)
                                         for t in pending])
    rid = tracemod.alloc(st, "RI")
    ri = {
        "id": rid, "notice_id": nid, "gid": gid,
        "exhibit_id": st["exhibits"][gid]["exhibit_id"],
        "contact_ids": list(contact_ids),
        "inspector": body.get("inspector") or "质检员",
        "note": body.get("note") if isinstance(body.get("note"), str) else None,
        "created_at": time.time(),
    }
    st["reinspections"][rid] = ri
    be.save()
    view = tracemod.build_notice_view(st, nid)
    row = next(r for r in view["exhibits"] if r["gid"] == gid)
    return {"ok": True, "reinspection": ri,
            "notice_id": nid, "gid": gid,
            "remaining_open_contact_ids": row["open_contact_ids"],
            "classification": row["classification"],
            "classification_label": row["classification_label"],
            "notice_detail": view}


def _resolve_gid(st: dict, body: dict) -> str | None:
    gid = body.get("gid")
    if gid:
        return gid
    ex_id = body.get("exhibit_id") or body.get("artifact_id")
    if ex_id:
        for g, ex in st.get("exhibits", {}).items():
            if ex.get("exhibit_id") == ex_id:
                return g
    return None


def cmd_register_delivery(be: Backend, body: dict) -> dict:
    """库管登记一件展品的一次实际交付，记录接收方。

    前提：工序全部完成、夹具实际退齐、该组没有未决票，且跨所有通知没有
    待核实 / 待复检的开放原因。每件（每组）只能登记一次交付。
    可用 ``gid`` 或 ``exhibit_id`` 定位展品。
    """
    st = be.state
    gid = _resolve_gid(st, body)
    if not gid:
        raise HttpError(400, "need_gid_or_exhibit_id")
    g = _require_traceable_group(st, gid)
    existing = tracemod.delivery_for_gid(st, gid)
    if existing is not None:
        raise HttpError(409, "already_delivered", gid=gid,
                        delivery=tracemod.delivery_view(existing))
    receiver = body.get("receiver") or body.get("receiver_name") \
        or body.get("recipient")
    if not isinstance(receiver, str) or not receiver.strip():
        raise HttpError(400, "need_receiver")
    receiver = receiver.strip()
    if len(receiver) > 200:
        raise HttpError(400, "receiver_too_long")
    receiver_org = body.get("receiver_org")
    if receiver_org is not None and not isinstance(receiver_org, str):
        raise HttpError(400, "bad_receiver_org")
    note = body.get("note")
    if note is not None and not isinstance(note, str):
        raise HttpError(400, "bad_delivery_note")
    # 1) 工序全部完成
    p = g["progress"]
    nsteps = len(g["steps"])
    if p < nsteps:
        raise HttpError(409, "group_steps_incomplete", gid=gid,
                        progress=p, total_steps=nsteps)
    # 2) 夹具实际退齐（台账去向里不再有该组持有）
    holds = sorted(fid for fid, where in st["location"].items()
                   if where == ["group", gid])
    if holds:
        raise HttpError(409, "fixtures_not_returned", gid=gid, holds=holds)
    # 3) 该组没有未决票
    block = _group_pending(st, gid)
    if block:
        raise HttpError(409, "group_has_pending_ticket", gid=gid,
                        ticket_id=block)
    # 4) 跨所有追溯通知没有待核实 / 待复检的开放原因
    reasons = tracemod.open_trace_reasons(st, gid)
    if reasons:
        raise HttpError(409, "trace_reasons_open", gid=gid, reasons=reasons)
    did = tracemod.alloc(st, "DL")
    ex = st["exhibits"][gid]
    d = {
        "id": did, "gid": gid, "exhibit_id": ex["exhibit_id"],
        "exhibit_name": ex.get("name"),
        "receiver": receiver,
        "receiver_org": (receiver_org.strip() if isinstance(receiver_org, str)
                         and receiver_org.strip() else None),
        "note": note if isinstance(note, str) and note.strip() else None,
        "delivered_at": time.time(),
    }
    st["deliveries"][did] = d
    g["delivery_id"] = did
    _refresh_group_status(st, gid)
    be.save()
    return {"ok": True, "delivery": tracemod.delivery_view(d),
            "exhibit": tracemod.exhibit_record_view(st, gid)}


# ---------------------------------------------------------------- 追溯查询

def cmd_list_tenures(be: Backend, q: dict) -> dict:
    st = be.state
    fids = q.get("fixture") or []
    only_current = q.get("current", [None])[0] in ("1", "true", "True")
    out = []
    for t in sorted(st.get("tenures", {}).values(),
                    key=lambda t: tracemod.id_num(t["id"])):
        if fids and t["fixture"] not in fids:
            continue
        if only_current and not t.get("current"):
            continue
        out.append(tracemod.tenure_view(st, t))
    return {"tenures": out}


def cmd_get_tenure(be: Backend, tid: str) -> dict:
    st = be.state
    t = st.get("tenures", {}).get(tid)
    if t is None:
        raise HttpError(404, "unknown_tenure", tenure_id=tid)
    return {"tenure": tracemod.tenure_view(st, t, with_contacts=True)}


def cmd_list_contacts(be: Backend, q: dict) -> dict:
    st = be.state
    tenure_id = (q.get("tenure_id") or [None])[0]
    fid = (q.get("fixture") or [None])[0]
    gid = (q.get("gid") or [None])[0]
    notice_id = (q.get("notice_id") or [None])[0]
    notice_tenure = None
    covered: set[str] = set()
    if notice_id:
        n = st.get("notices", {}).get(notice_id)
        if n is None:
            raise HttpError(404, "unknown_notice", notice_id=notice_id)
        notice_tenure = n["tenure_id"]
        covered = tracemod.covered_contact_ids(st, notice_id)
    out = []
    for c in sorted(st.get("contacts", {}).values(),
                    key=lambda c: (c.get("at", 0), c["id"])):
        if tenure_id and c["tenure_id"] != tenure_id:
            continue
        if notice_tenure and c["tenure_id"] != notice_tenure:
            continue
        if fid and c["fixture"] != fid:
            continue
        if gid and c["gid"] != gid:
            continue
        out.append(tracemod.contact_view(
            c, covered=c["id"] in covered))
    return {"contacts": out, "count": len(out)}


def cmd_list_notices(be: Backend) -> dict:
    st = be.state
    out = []
    for nid in sorted(st.get("notices", {}), key=tracemod.id_num):
        view = tracemod.build_notice_view(st, nid)
        out.append({"notice": view["notice"], "counts": view["counts"]})
    return {"notices": out}


def cmd_get_notice(be: Backend, nid: str) -> dict:
    st = be.state
    if nid not in st.get("notices", {}):
        raise HttpError(404, "unknown_notice", notice_id=nid)
    return tracemod.build_notice_view(st, nid)


def cmd_list_reinspections(be: Backend, q: dict) -> dict:
    st = be.state
    notice_id = (q.get("notice_id") or [None])[0]
    gid = (q.get("gid") or [None])[0]
    out = []
    for ri in sorted(st.get("reinspections", {}).values(),
                     key=lambda r: tracemod.id_num(r["id"])):
        if notice_id and ri["notice_id"] != notice_id:
            continue
        if gid and ri["gid"] != gid:
            continue
        out.append(dict(ri))
    return {"reinspections": out}


def cmd_list_deliveries(be: Backend) -> dict:
    st = be.state
    return {"deliveries": [tracemod.delivery_view(d)
                           for d in sorted(st.get("deliveries", {}).values(),
                                           key=lambda d: tracemod.id_num(d["id"]))]}


def cmd_get_delivery(be: Backend, did: str) -> dict:
    st = be.state
    d = st.get("deliveries", {}).get(did)
    if d is None:
        raise HttpError(404, "unknown_delivery", delivery_id=did)
    return {"delivery": tracemod.delivery_view(d)}


def cmd_list_exhibits(be: Backend) -> dict:
    return {"exhibits": tracemod.list_exhibits(be.state)}


def cmd_get_exhibit(be: Backend, gid: str) -> dict:
    st = be.state
    if gid not in st.get("groups", {}):
        raise HttpError(404, "unknown_group", gid=gid)
    return tracemod.build_exhibit_view(st, gid)


# ---------------------------------------------------------------- 押金担保
#
# 全部金额为整数分；款项只在本地台账登记。资金情景规则与视图计算在
# deposit.py，这里只做 HTTP 入参校验、落账与响应组装。

def _deposit_note(body: dict) -> str | None:
    note = body.get("note")
    return note if isinstance(note, str) and note.strip() else None


def cmd_deposit_create_account(be: Backend, body: dict) -> dict:
    """财务建立担保账户，可同时入一笔款（amount_cents）。"""
    st = be.state
    name = body.get("name") or body.get("sponsor_name") or body.get("account_name")
    if name is not None and not isinstance(name, str):
        raise HttpError(400, "bad_account_name")
    sponsor = body.get("sponsor")
    if sponsor is not None and not isinstance(sponsor, str):
        raise HttpError(400, "bad_sponsor")
    aid = depositmod.alloc(st, "DA")
    acct = {"id": aid,
            "name": (name.strip() if isinstance(name, str) and name.strip()
                     else "赞助方担保账户 %s" % aid),
            "sponsor": sponsor.strip() if isinstance(sponsor, str) and sponsor.strip()
                       else None,
            "created_at": time.time(), "fundings": [], "refunds": []}
    st["deposit_accounts"][aid] = acct
    initial = body.get("amount_cents", body.get("funding_cents"))
    if initial is not None:
        amount = depositmod.parse_cents(initial, field="amount_cents")
        fid = depositmod.alloc(st, "FD")
        acct["fundings"].append({"id": fid, "amount_cents": amount,
                                 "at": time.time(), "note": _deposit_note(body),
                                 "request_id": body.get("request_id")})
    be.save()
    return {"ok": True, "account": depositmod.account_view(st, aid)}


def cmd_deposit_fund(be: Backend, body: dict) -> dict:
    """财务为担保账户入款（整数分，大于零）。"""
    st = be.state
    aid = body.get("account_id") or body.get("account")
    acct = st.get("deposit_accounts", {}).get(aid) if isinstance(aid, str) else None
    if acct is None:
        raise HttpError(404, "unknown_deposit_account", account_id=aid)
    amount = depositmod.parse_cents(body.get("amount_cents"),
                                    field="amount_cents")
    fid = depositmod.alloc(st, "FD")
    entry = {"id": fid, "amount_cents": amount, "at": time.time(),
             "note": _deposit_note(body), "request_id": body.get("request_id")}
    acct["fundings"].append(entry)
    be.save()
    return {"ok": True, "funding": entry,
            "account": depositmod.account_view(st, aid)}


def cmd_deposit_refund(be: Backend, body: dict) -> dict:
    """财务退还可退余额；按全部未决票结果组合算足情景安全可退额后落账。"""
    st = be.state
    aid = body.get("account_id") or body.get("account")
    acct = st.get("deposit_accounts", {}).get(aid) if isinstance(aid, str) else None
    if acct is None:
        raise HttpError(404, "unknown_deposit_account", account_id=aid)
    amount = depositmod.parse_cents(body.get("amount_cents"),
                                    field="amount_cents")
    # 资金不足（含任一未决组合）在此抛 409，退款不落账
    depositmod.check_refund(st, aid, amount)
    rid = depositmod.alloc(st, "RF")
    entry = {"id": rid, "amount_cents": amount, "at": time.time(),
             "note": _deposit_note(body), "request_id": body.get("request_id")}
    acct["refunds"].append(entry)
    be.save()
    return {"ok": True, "refund": entry,
            "account": depositmod.account_view(st, aid)}


def cmd_deposit_set_faces(be: Backend, body: dict) -> dict:
    """给已登记夹具设置/更新押金面额（整数分，>0）；可批量 fixtures=[{id,amount_cents}]。"""
    st = be.state
    items = body.get("fixtures")
    if items is None:
        fid = body.get("fixture_id") or body.get("fixture")
        amount = body.get("amount_cents", body.get("face_cents"))
        items = [{"id": fid, "amount_cents": amount}]
    if not isinstance(items, list) or not items:
        raise HttpError(400, "need_fixtures")
    updated = []
    for item in items:
        if not isinstance(item, dict):
            raise HttpError(400, "bad_fixture_face_item", item=item)
        fid = item.get("id") or item.get("fixture_id") or item.get("fixture")
        amount = item.get("amount_cents", item.get("face_cents"))
        if fid not in st.get("fixtures", {}):
            raise HttpError(404, "unknown_fixture", fixture=fid)
        amount = depositmod.parse_cents(amount, field="amount_cents")
        st["fixtures"][fid]["deposit_cents"] = amount
        log_id = depositmod.alloc(st, "DF")
        log = {"id": log_id, "fixture": fid, "amount_cents": amount,
               "at": time.time(), "note": _deposit_note(body)}
        st.setdefault("deposit_face_log", []).append(log)
        updated.append({"fixture": fid, "deposit_cents": amount, "log_id": log_id})
    be.save()
    return {"ok": True, "fixtures": updated}


def cmd_deposit_register_claim(be: Backend, body: dict) -> dict:
    """对一笔已成立担保登记唯一一次最终赔款（0 ≤ amount ≤ 出票面额）。

    若原件归还/换下已核实，登记即完成结算（扣赔款、解留款）；否则先挂赔款
    结论等归还，票结清核实的同一变更里自动结算。
    """
    st = be.state
    bid = body.get("guarantee_id") or body.get("bond_id")
    b = st.get("deposit_bonds", {}).get(bid) if isinstance(bid, str) else None
    if b is None:
        raise HttpError(404, "unknown_deposit_bond", guarantee_id=bid)
    amount = depositmod.parse_cents(body.get("amount_cents"), allow_zero=True,
                                    field="amount_cents")
    if amount > int(b["face_cents"]):
        raise HttpError(409, "claim_amount_exceeds_face", guarantee_id=bid,
                        amount_cents=amount, max_cents=b["face_cents"])
    if b.get("status") == "settled" or b.get("claim") is not None:
        raise HttpError(409, "claim_already_registered", guarantee_id=bid,
                        claim=b.get("claim"), status=b.get("status"))
    cid = depositmod.alloc(st, "CL")
    claim = {"id": cid, "amount_cents": amount, "at": time.time(),
             "note": _deposit_note(body),
             "finance": (body.get("finance") if isinstance(body.get("finance"), str)
                         else "finance")}
    b["claim"] = claim
    rec = {"id": cid, "bond_id": bid, "account_id": b["account_id"],
           "gid": b["gid"], "fixture": b["fixture"],
           "amount_cents": amount, "at": claim["at"], "note": claim["note"]}
    st["deposit_claims"][cid] = rec
    settled_now = depositmod.settle_if_ready(st, b)
    be.save()
    return {"ok": True, "claim": rec, "settled_now": settled_now,
            "guarantee": depositmod.bond_view(st, b),
            "account": depositmod.account_view(st, b["account_id"])}


def cmd_deposit_analyze(be: Backend, body: dict) -> dict:
    """返回某账户当前全部未决票的资金情景组合（不写账）。"""
    st = be.state
    aid = body.get("account_id") or body.get("account")
    if aid not in st.get("deposit_accounts", {}):
        raise HttpError(404, "unknown_deposit_account", account_id=aid)
    return {"analysis": depositmod.scenario_analysis(st, aid)}


def cmd_deposit_state(be: Backend) -> dict:
    return depositmod.state_view(be.state)


def cmd_deposit_list_accounts(be: Backend) -> dict:
    st = be.state
    return {"accounts": [depositmod.account_view(st, aid)
                         for aid in sorted(st.get("deposit_accounts", {}),
                                           key=depositmod.id_num)]}


def cmd_deposit_get_account(be: Backend, aid: str) -> dict:
    st = be.state
    if aid not in st.get("deposit_accounts", {}):
        raise HttpError(404, "unknown_deposit_account", account_id=aid)
    return {"account": depositmod.account_view(st, aid)}


def cmd_deposit_list_bonds(be: Backend, q: dict) -> dict:
    st = be.state
    aid = (q.get("account_id") or q.get("account") or [None])[0]
    fid = (q.get("fixture") or [None])[0]
    gid = (q.get("gid") or [None])[0]
    status = (q.get("status") or [None])[0]
    out = []
    for b in sorted(st.get("deposit_bonds", {}).values(),
                    key=lambda b: depositmod.id_num(b["id"])):
        if aid and b.get("account_id") != aid:
            continue
        if fid and b.get("fixture") != fid:
            continue
        if gid and b.get("gid") != gid:
            continue
        if status and b.get("status") != status:
            continue
        out.append(depositmod.bond_view(st, b))
    return {"bonds": out, "count": len(out)}


def cmd_deposit_get_bond(be: Backend, bid: str) -> dict:
    st = be.state
    b = st.get("deposit_bonds", {}).get(bid)
    if b is None:
        raise HttpError(404, "unknown_deposit_bond", guarantee_id=bid)
    return {"guarantee": depositmod.bond_view(st, b)}


def cmd_deposit_list_claims(be: Backend) -> dict:
    st = be.state
    return {"claims": [dict(c) for c in sorted(
        st.get("deposit_claims", {}).values(),
        key=lambda c: depositmod.id_num(c["id"]))]}


# ---------------------------------------------------------------- HTTP 层

ROUTES = {
    ("POST", "/setup"): lambda be, b: cmd_setup(be, b),
    ("POST", "/groups"): lambda be, b: cmd_add_group(be, b),
    ("POST", "/confirm"): lambda be, b: cmd_confirm(be, b),
    ("POST", "/tickets"): lambda be, b: cmd_issue_ticket(be, b),
    ("POST", "/swaps"): lambda be, b: cmd_swap(be, b),
    ("POST", "/faults"): lambda be, b: cmd_report_fault(be, b),
    ("POST", "/repairs/confirm"): lambda be, b: cmd_confirm_repair(be, b),
    ("POST", "/repairs/receipt"): lambda be, b: cmd_repair_receipt(be, b),
    ("POST", "/receipt"): lambda be, b: cmd_receipt(be, b),
    ("POST", "/reconcile"): lambda be, b: (reconcile(be), {"ok": True})[1],
    ("POST", "/plan"): lambda be, b: cmd_plan(be, b),
    ("POST", "/notices"): lambda be, b: cmd_publish_notice(be, b),
    ("POST", "/trace/notices"): lambda be, b: cmd_publish_notice(be, b),
    ("POST", "/reinspections"): lambda be, b: cmd_register_reinspection(be, b),
    ("POST", "/trace/reinspections"): lambda be, b: cmd_register_reinspection(be, b),
    ("POST", "/rechecks"): lambda be, b: cmd_register_reinspection(be, b),
    ("POST", "/deliveries"): lambda be, b: cmd_register_delivery(be, b),
    ("POST", "/deliver"): lambda be, b: cmd_register_delivery(be, b),
    ("POST", "/delivery"): lambda be, b: cmd_register_delivery(be, b),
    # ---- 赞助方押金担保与结算（/deposit 为规范路径，/guarantee 为别名） ----
    ("POST", "/deposit/accounts"): lambda be, b: cmd_deposit_create_account(be, b),
    ("POST", "/deposit/fund"): lambda be, b: cmd_deposit_fund(be, b),
    ("POST", "/deposit/funds"): lambda be, b: cmd_deposit_fund(be, b),
    ("POST", "/deposit/refund"): lambda be, b: cmd_deposit_refund(be, b),
    ("POST", "/deposit/refunds"): lambda be, b: cmd_deposit_refund(be, b),
    ("POST", "/deposit/fixtures"): lambda be, b: cmd_deposit_set_faces(be, b),
    ("POST", "/deposit/face"): lambda be, b: cmd_deposit_set_faces(be, b),
    ("POST", "/deposit/claims"): lambda be, b: cmd_deposit_register_claim(be, b),
    ("POST", "/deposit/claim"): lambda be, b: cmd_deposit_register_claim(be, b),
    ("POST", "/deposit/analyze"): lambda be, b: cmd_deposit_analyze(be, b),
    ("POST", "/guarantee/accounts"): lambda be, b: cmd_deposit_create_account(be, b),
    ("POST", "/guarantee/fund"): lambda be, b: cmd_deposit_fund(be, b),
    ("POST", "/guarantee/funds"): lambda be, b: cmd_deposit_fund(be, b),
    ("POST", "/guarantee/refund"): lambda be, b: cmd_deposit_refund(be, b),
    ("POST", "/guarantee/refunds"): lambda be, b: cmd_deposit_refund(be, b),
    ("POST", "/guarantee/fixtures"): lambda be, b: cmd_deposit_set_faces(be, b),
    ("POST", "/guarantee/claims"): lambda be, b: cmd_deposit_register_claim(be, b),
    ("POST", "/guarantee/claim"): lambda be, b: cmd_deposit_register_claim(be, b),
    ("POST", "/guarantee/analyze"): lambda be, b: cmd_deposit_analyze(be, b),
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
                    parsed = urllib.parse.urlsplit(self.path)
                    path = parsed.path
                    query = urllib.parse.parse_qs(parsed.query)
                    if path == "/health":
                        self._send(200, {"ok": True})
                    elif path == "/state":
                        self._send(200, cmd_state(be))
                    elif path == "/tenures":
                        self._send(200, cmd_list_tenures(be, query))
                    elif path.startswith("/tenures/"):
                        self._send(200, cmd_get_tenure(
                            be, urllib.parse.unquote(path[len("/tenures/"):])))
                    elif path.startswith("/fixtures/") and path.endswith("/tenures"):
                        fid = urllib.parse.unquote(
                            path[len("/fixtures/"):-len("/tenures")])
                        q2 = dict(query)
                        q2["fixture"] = [fid]
                        self._send(200, cmd_list_tenures(be, q2))
                    elif path.startswith("/fixtures/") and path.endswith("/contacts"):
                        fid = urllib.parse.unquote(
                            path[len("/fixtures/"):-len("/contacts")])
                        q2 = dict(query)
                        q2["fixture"] = [fid]
                        self._send(200, cmd_list_contacts(be, q2))
                    elif path in ("/trace/contacts", "/contacts"):
                        self._send(200, cmd_list_contacts(be, query))
                    elif path in ("/notices", "/trace/notices"):
                        self._send(200, cmd_list_notices(be))
                    elif path.startswith("/notices/") or path.startswith("/trace/notices/"):
                        prefix = "/trace/notices/" if path.startswith("/trace/notices/") else "/notices/"
                        self._send(200, cmd_get_notice(
                            be, urllib.parse.unquote(path[len(prefix):])))
                    elif path in ("/reinspections", "/rechecks",
                                  "/trace/reinspections"):
                        self._send(200, cmd_list_reinspections(be, query))
                    elif path == "/deliveries":
                        self._send(200, cmd_list_deliveries(be))
                    elif path.startswith("/deliveries/"):
                        self._send(200, cmd_get_delivery(
                            be, urllib.parse.unquote(path[len("/deliveries/"):])))
                    elif path == "/trace/exhibits":
                        self._send(200, cmd_list_exhibits(be))
                    elif path.startswith("/trace/exhibits/"):
                        self._send(200, cmd_get_exhibit(
                            be, urllib.parse.unquote(
                                path[len("/trace/exhibits/"):])))
                    # ---- 押金担保查询（/deposit 与 /guarantee 同构） ----
                    elif path in ("/deposit/state", "/guarantee/state"):
                        self._send(200, cmd_deposit_state(be))
                    elif path in ("/deposit/accounts", "/guarantee/accounts"):
                        self._send(200, cmd_deposit_list_accounts(be))
                    elif path.startswith(("/deposit/accounts/",
                                         "/guarantee/accounts/")):
                        prefix = ("/guarantee/accounts/"
                                  if path.startswith("/guarantee/accounts/")
                                  else "/deposit/accounts/")
                        self._send(200, cmd_deposit_get_account(
                            be, urllib.parse.unquote(path[len(prefix):])))
                    elif path in ("/deposit/bonds", "/guarantee/bonds"):
                        self._send(200, cmd_deposit_list_bonds(be, query))
                    elif path.startswith(("/deposit/bonds/",
                                         "/guarantee/bonds/")):
                        prefix = ("/guarantee/bonds/"
                                  if path.startswith("/guarantee/bonds/")
                                  else "/deposit/bonds/")
                        self._send(200, cmd_deposit_get_bond(
                            be, urllib.parse.unquote(path[len(prefix):])))
                    elif path in ("/deposit/claims", "/guarantee/claims"):
                        self._send(200, cmd_deposit_list_claims(be))
                    elif path.startswith("/idempotency/"):
                        rid = urllib.parse.unquote(
                            path[len("/idempotency/"):])
                        rec = be.state["idempotency"].get(rid)
                        if not rec:
                            self._send(404, {"error": "unknown_request_id"})
                        else:
                            self._send(rec["code"], rec["body"])
                    else:
                        self._send(404, {"error": "not_found"})
                except (HttpError, depositmod.DepositRuleError) as e:
                    self._send(e.code, e.payload)

        def do_POST(self):
            try:
                n = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(n).decode("utf-8")) if n else {}
            except Exception as e:
                self._send(400, {"error": "bad_json", "detail": str(e)})
                return
            if not isinstance(body, dict):
                body = {}
            parsed = urllib.parse.urlsplit(self.path)
            path = parsed.path
            # RESTful 交付别名：/groups/<gid>/deliver( y)、
            # /exhibits/<exhibit_id>/deliver(y)（路径参数并入请求体）
            for prefix, field in (("/groups/", "gid"),
                                  ("/exhibits/", "exhibit_id")):
                for suffix in ("/deliveries", "/delivery", "/deliver"):
                    if path.startswith(prefix) and path.endswith(suffix) \
                            and len(path) > len(prefix) + len(suffix):
                        ident = urllib.parse.unquote(
                            path[len(prefix):len(path) - len(suffix)])
                        body.setdefault(field, ident)
                        path = "/deliveries"
                        break
                if path == "/deliveries":
                    break
            route = ROUTES.get((self.command, path))
            if route is None:
                self._send(404, {"error": "not_found"})
                return
            rid = body.get("request_id") if isinstance(body, dict) else None
            with be.lock:
                if rid:
                    key = "%s|%s" % (path, rid)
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
                except (HttpError, depositmod.DepositRuleError) as e:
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
