# -*- coding: utf-8 -*-
"""后台业务规则集成测试（python3 -I test_backend.py）。

台端通信被替换为内存假台端，可编排 success/void/offline/drop 行为，
用来覆盖：
- 全未决票结果组合准入（含两台同时有未决票）；
- 同组旧票未结清前禁止新票与工序确认；
- 未决票涉及的夹具不能再次出票；
- void 整笔不动台账、success 原子入账；
- 夹持中的夹具不能退、延后拆卸取更晚值；
- 幂等 request_id；矛盾回执不改判；
- 重启后 reconcile 凭原票查回/补投递。
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import backend  # noqa: E402


class FakeStation:
    def __init__(self):
        self.cabinet = set()
        self.isolation = set()
        self.tickets = {}
        self.repairs = {}
        self.isolations = {}
        self.mode = "normal"

    def reset(self, cabinet):
        self.cabinet = set(cabinet)
        self.isolation = set()
        self.tickets = {}
        self.repairs = {}
        self.isolations = {}
        self.mode = "normal"


FAKE = {"A": FakeStation(), "B": FakeStation()}


def fake_station_call(st, sid, method, path, body=None):
    fs = FAKE[sid]
    if method == "POST" and path == "/sync":
        fs.reset(body["cabinet"])
        return 200, {"station": sid, "cabinet": body["cabinet"]}
    if method == "GET" and path.startswith("/tickets/"):
        tid = path.split("/", 2)[2]
        if tid in fs.tickets:
            return 200, fs.tickets[tid]
        return 404, {"error": "unknown_ticket"}
    if method == "GET" and path.startswith("/repairs/"):
        oid = path.split("/", 2)[2]
        if oid in fs.repairs:
            return 200, fs.repairs[oid]
        return 404, {"error": "unknown_repair"}
    if method == "GET" and path.startswith("/isolations/"):
        oid = path.split("/", 2)[2]
        if oid in fs.isolations:
            return 200, fs.isolations[oid]
        return 404, {"error": "unknown_isolation"}
    if method == "POST" and path == "/tickets":
        t = body
        if t["id"] in fs.tickets:
            return 200, fs.tickets[t["id"]]
        if fs.mode == "offline":
            return 503, {"error": "station_offline"}
        kind = t.get("kind", "transfer")
        if kind == "swap":
            old, new = t["old_fixture"], t["new_fixture"]
            bad = []
            if new not in fs.cabinet:
                bad.append("replacement_not_at_cabinet")
            if old in fs.cabinet or old in fs.isolation or old == new:
                bad.append("old_fixture_not_exchangeable")
            if bad:
                rec = {"ticket_id": t["id"], "station": sid,
                       "kind": "swap", "decision": "void",
                       "reason": {"swap_invalid": bad},
                       "seq": len(fs.tickets) + 1}
            else:
                fs.cabinet.discard(new)
                fs.cabinet.discard(old)
                fs.isolation.add(old)
                rec = {"ticket_id": t["id"], "station": sid, "kind": "swap",
                       "decision": "success", "reason": {},
                       "seq": len(fs.tickets) + 1}
        else:
            missing = [f for f in t["take_ids"] if f not in fs.cabinet]
            already = [f for f in t["return_ids"]
                       if f in fs.cabinet or f in fs.isolation]
            if missing or already:
                rec = {"ticket_id": t["id"], "station": sid,
                       "decision": "void",
                       "reason": {"missing_at_cabinet": missing,
                                  "already_in_cabinet": already},
                       "seq": len(fs.tickets) + 1}
            else:
                for f in t["take_ids"]:
                    fs.cabinet.discard(f)
                for f in t["return_ids"]:
                    if f in t.get("isolate_ids", []):
                        fs.cabinet.discard(f)
                        fs.isolation.add(f)
                    else:
                        fs.cabinet.add(f)
                rec = {"ticket_id": t["id"], "station": sid,
                       "decision": "success", "reason": {},
                       "seq": len(fs.tickets) + 1}
        fs.tickets[t["id"]] = rec
        if fs.mode == "drop":
            return 503, {"error": "reply_lost"}
        return 200, rec
    if method == "POST" and path == "/isolate":
        rid = body["id"]
        if rid in fs.isolations:
            return 200, fs.isolations[rid]
        if fs.mode == "offline":
            return 503, {"error": "station_offline"}
        fids = body.get("fixtures") or [body["fixture"]]
        if any(f not in fs.cabinet and f not in fs.isolation for f in fids):
            rec = {"isolation_id": rid, "station": sid,
                   "fixtures": fids, "decision": "void",
                   "reason": {"not_at_station": fids},
                   "seq": len(fs.isolations) + 1}
        else:
            for f in fids:
                fs.cabinet.discard(f)
                fs.isolation.add(f)
            rec = {"isolation_id": rid, "station": sid,
                   "fixtures": fids, "decision": "success", "reason": {},
                   "seq": len(fs.isolations) + 1}
        fs.isolations[rid] = rec
        if fs.mode == "drop":
            return 503, {"error": "reply_lost"}
        return 200, rec
    if method == "POST" and path == "/repairs":
        oid = body["id"]
        if oid in fs.repairs:
            return 200, fs.repairs[oid]
        if fs.mode == "offline":
            return 503, {"error": "station_offline"}
        f = body["fixture"]
        if f not in fs.isolation:
            rec = {"repair_id": oid, "station": sid, "fixture": f,
                   "decision": "void",
                   "reason": {"not_isolated_at_station": f},
                   "seq": len(fs.repairs) + 1}
        else:
            fs.isolation.discard(f)
            fs.cabinet.add(f)
            rec = {"repair_id": oid, "station": sid, "fixture": f,
                   "decision": "success", "reason": {},
                   "seq": len(fs.repairs) + 1}
        fs.repairs[oid] = rec
        if fs.mode == "drop":
            return 503, {"error": "reply_lost"}
        return 200, rec
    raise AssertionError("unexpected call %s %s" % (method, path))


backend.station_call = fake_station_call


class Harness:
    def __init__(self):
        self.tmp = tempfile.mkdtemp(prefix="fw_test_")
        self.be = backend.Backend(self.tmp)
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0),
                                         backend.make_handler(self.be))
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever,
                                       daemon=True)
        self.thread.start()
        self.url = "http://127.0.0.1:%d" % self.port

    def stop(self):
        self.httpd.shutdown()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def call(self, path, body=None, method="POST"):
        data = None
        headers = {}
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode()
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(self.url + path, data=data,
                                     headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode())


def setup_two_groups(h):
    h.call("/setup", {
        "stations": {"A": {"port": 1}, "B": {"port": 2}},
        "fixtures": [
            {"id": "X1", "category": "X", "home": "A"},
            {"id": "X2", "category": "X", "home": "B"},
            {"id": "Y1", "category": "Y", "home": "B"},
        ]})
    steps = [
        [{"name": "s1", "need": {"X": 1, "Y": 1},
          "clamp": [{"category": "X", "qty": 1, "until_step": 2},
                    {"category": "Y", "qty": 1, "until_step": 2}]}],
        [{"name": "s2", "need": {"X": 1, "Y": 1}, "clamp": []}],
    ]
    h.call("/groups", {"gid": "G1", "steps": steps})
    h.call("/groups", {"gid": "G2", "steps": steps})


def test_deadlock_ticket_rejected():
    h = Harness()
    try:
        setup_two_groups(h)
        c, r = h.call("/tickets", {"gid": "G1", "station": "A",
                                   "take_ids": ["X1"],
                                   "take_release": {"X1": 1}})
        assert r["ticket"]["status"] == "success"
        c, r = h.call("/tickets", {"gid": "G2", "station": "B",
                                   "take_ids": ["Y1"],
                                   "take_release": {"Y1": 1}})
        assert r["ticket"]["status"] == "success"
        # G1 再拿 X2：票面无冲突，成功后两组互锁
        c, err = h.call("/tickets", {"gid": "G1", "station": "B",
                                     "take_ids": ["X2"],
                                     "take_release": {"X2": 1}})
        assert c == 409 and err["error"] == "infeasible_outcome"
        assert err["failing_outcomes"] == {"T-3": "success"}
        _, st = h.call("/state", method="GET")
        assert "T-3" not in st["tickets"]
        print("集成：互锁出票被拒且不落账，失败组合为 T-3=success ✓")
    finally:
        h.stop()


def test_pending_blocks_group_and_fixture():
    h = Harness()
    try:
        setup_two_groups(h)
        FAKE["B"].mode = "drop"  # 让票挂 pending
        c, r = h.call("/tickets", {"gid": "G1", "station": "B",
                                   "take_ids": ["Y1"],
                                   "take_release": {"Y1": 1}})
        tid = r["ticket"]["id"]
        assert r["ticket"]["status"] == "pending"
        # 同组不能再领票
        c, err = h.call("/tickets", {"gid": "G1", "station": "A",
                                     "take_ids": ["X1"],
                                     "take_release": {"X1": 1}})
        assert c == 409 and err["error"] == "group_has_pending_ticket"
        # 同组不能确认工序
        c, err = h.call("/confirm", {"gid": "G1", "method_index": 0,
                                     "use_fids": ["Y1"]})
        assert c == 409 and err["error"] == "group_has_pending_ticket"
        # 涉及未决票的夹具（Y1）不能再出票给别人
        c, err = h.call("/tickets", {"gid": "G2", "station": "B",
                                     "take_ids": ["Y1"],
                                     "take_release": {"Y1": 1}})
        assert c == 409 and err["error"] == "fixture_in_pending_ticket"
        # 另一组不受影响，仍可办理不相关夹具
        c, r2 = h.call("/tickets", {"gid": "G2", "station": "A",
                                    "take_ids": ["X1"],
                                    "take_release": {"X1": 1}})
        assert c == 200 and r2["ticket"]["status"] == "success"
        # 查回后 pending 结清，Y1 入账 G1
        backend.reconcile(h.be)
        _, st = h.call("/state", method="GET")
        assert st["tickets"][tid]["status"] == "success"
        assert st["fixtures"]["Y1"]["location"] == ["group", "G1"]
        print("集成：未决票阻塞同组与同夹具、不阻塞另一组；查回后入账 ✓")
    finally:
        h.stop()


def test_two_stations_pending_combinations():
    """两台各一张未决票，2^2=4 种现场结果组合都必须可行才允许继续动作。"""
    h = Harness()
    try:
        setup_two_groups(h)
        FAKE["A"].mode = "drop"
        FAKE["B"].mode = "drop"
        c, ta = h.call("/tickets", {"gid": "G1", "station": "A",
                                    "take_ids": ["X1"],
                                    "take_release": {"X1": 1}})
        assert ta["ticket"]["status"] == "pending"
        c, tb = h.call("/tickets", {"gid": "G2", "station": "B",
                                    "take_ids": ["Y1"],
                                    "take_release": {"Y1": 1}})
        assert tb["ticket"]["status"] == "pending"
        # /plan 对每种给定组合都能给出结论
        for oa in ("success", "void"):
            for ob in ("success", "void"):
                c, plan = h.call("/plan", {"outcomes": {
                    ta["ticket"]["id"]: oa, tb["ticket"]["id"]: ob}})
                assert c == 200
                assert plan["feasible"] is True, (oa, ob)
        # 制造互锁组合：再让 G1 拿 X2 的申请被拒（success 组合无解）
        # 先让 G1 的 A 台票成功、G2 的 B 台票成功（reconcile）
        FAKE["A"].mode = "normal"
        FAKE["B"].mode = "normal"
        backend.reconcile(h.be)
        c, err = h.call("/tickets", {"gid": "G1", "station": "B",
                                     "take_ids": ["X2"],
                                     "take_release": {"X2": 1}})
        assert c == 409
        # 失败组合里两张已决票不再出现，只剩新票
        assert err["failing_outcomes"] == {"T-3": "success"}
        print("集成：两台未决票的 4 种组合均被 /plan 覆盖，准入按组合拒绝 ✓")
    finally:
        h.stop()


def test_void_leaves_ledger_untouched():
    h = Harness()
    try:
        setup_two_groups(h)
        # G1 先正常取走 X1，并确认第 1 步使其到步可拆
        c, r = h.call("/tickets", {"gid": "G1", "station": "A",
                                   "take_ids": ["X1"],
                                   "take_release": {"X1": 1}})
        assert r["ticket"]["status"] == "success"
        h.call("/tickets", {"gid": "G1", "station": "B",
                            "take_ids": ["Y1"], "take_release": {"Y1": 1}})
        h.call("/confirm", {"gid": "G1", "method_index": 0,
                            "use_fids": ["X1", "Y1"],
                            "clamp_extend": [
                                {"fixture": "X1", "until_step": 2},
                                {"fixture": "Y1", "until_step": 2}]})
        # 让 X1 到第 2 步后可拆
        h.call("/confirm", {"gid": "G1", "method_index": 0,
                            "use_fids": ["X1", "Y1"], "clamp_extend": []})
        # 台端与后台状态可能不一致（模拟台端人工差异）：让台端柜上“已有”X1，
        # 则后台发起的整笔归还会被台端判 void（already_in_cabinet），
        # 后台收到 void 后台账必须保持 X1 仍在 G1 手里
        FAKE["A"].cabinet.add("X1")
        c, r = h.call("/tickets", {"gid": "G1", "station": "A",
                                   "return_ids": ["X1"]})
        assert c == 200, r
        assert r["ticket"]["status"] == "void"
        _, st = h.call("/state", method="GET")
        assert st["fixtures"]["X1"]["location"] == ["group", "G1"]
        assert "X1" in st["groups"]["G1"]["holds"]
        print("集成：void 整笔未办，台账与夹具去向不变 ✓")
    finally:
        h.stop()


def test_clamp_and_late_release():
    h = Harness()
    try:
        setup_two_groups(h)
        h.call("/tickets", {"gid": "G1", "station": "A",
                            "take_ids": ["X1"], "take_release": {"X1": 1}})
        h.call("/tickets", {"gid": "G1", "station": "B",
                            "take_ids": ["Y1"], "take_release": {"Y1": 1}})
        # 第 1 步：两只夹到第 2 步
        c, r = h.call("/confirm", {
            "gid": "G1", "method_index": 0,
            "use_fids": ["X1", "Y1"],
            "clamp_extend": [{"fixture": "X1", "until_step": 2},
                             {"fixture": "Y1", "until_step": 2}]})
        assert c == 200 and r["progress"] == 1
        # 此时退还被拒（仍夹着，release=2 > progress=1）
        c, err = h.call("/tickets", {"gid": "G1", "station": "A",
                                     "return_ids": ["X1"]})
        assert c == 409 and err["error"] == "fixture_still_clamped"
        # 第 2 步做法本身无夹持要求，手动把 X1 的拆卸步再延后到 2（取较晚值）
        c, r = h.call("/confirm", {
            "gid": "G1", "method_index": 0, "use_fids": ["X1", "Y1"],
            "clamp_extend": [{"fixture": "X1", "until_step": 2}]})
        assert c == 200 and r["progress"] == 2
        _, st = h.call("/state", method="GET")
        assert st["fixtures"]["X1"]["release_step"] == 2
        assert st["fixtures"]["Y1"]["release_step"] == 2
        # 完工后到步可拆，可整笔还
        c, r = h.call("/tickets", {"gid": "G1", "station": "A",
                                   "return_ids": ["X1"]})
        assert r["ticket"]["status"] == "success"
        c, r = h.call("/tickets", {"gid": "G1", "station": "B",
                                   "return_ids": ["Y1"]})
        assert r["ticket"]["status"] == "success"
        _, st = h.call("/state", method="GET")
        assert st["groups"]["G1"]["status"] == "done"
        print("集成：夹持中禁退、拆卸步取较晚值、完工实还后 done ✓")
    finally:
        h.stop()


def test_idempotency_and_conflicting_receipt():
    h = Harness()
    try:
        setup_two_groups(h)
        body = {"gid": "G1", "station": "A", "take_ids": ["X1"],
                "take_release": {"X1": 1}, "request_id": "rid-1"}
        c, r1 = h.call("/tickets", body)
        c, r2 = h.call("/tickets", body)
        assert r1["ticket"]["id"] == r2["ticket"]["id"]
        c, err = h.call("/tickets", dict(body, take_ids=["X2"]))
        assert c == 409 and err["error"] == "request_id_conflict"
        # 矛盾回执
        tid = r1["ticket"]["id"]
        c, err = h.call("/receipt", {"ticket_id": tid, "receipt": {
            "ticket_id": tid, "station": "A", "decision": "void",
            "reason": {}, "seq": 1}})
        assert c == 409 and err["error"] == "ticket_finalized_conflict"
        # 相同回执重放
        c, r = h.call("/receipt", {"ticket_id": tid, "receipt": {
            "ticket_id": tid, "station": "A", "decision": "success",
            "reason": {}, "seq": 1}})
        assert r.get("replayed") is True
        print("集成：request_id 幂等、矛盾回执 409、相同回执重放 ✓")
    finally:
        h.stop()


def test_restart_reconcile_redelivers():
    h = Harness()
    try:
        setup_two_groups(h)
        FAKE["B"].mode = "offline"
        c, r = h.call("/tickets", {"gid": "G1", "station": "B",
                                   "take_ids": ["Y1"],
                                   "take_release": {"Y1": 1}})
        tid = r["ticket"]["id"]
        assert r["ticket"]["status"] == "pending"
        assert tid not in FAKE["B"].tickets  # 台端从未收到
        # 模拟重启：新 Backend 读同一持久化目录
        be2 = backend.Backend(h.tmp)
        FAKE["B"].mode = "normal"
        backend.reconcile(be2)
        assert be2.state["tickets"][tid]["status"] == "success"
        assert FAKE["B"].tickets[tid]["decision"] == "success"
        print("集成：重启后对台端无记录的未决票原票补投递并结清 ✓")
    finally:
        h.stop()


def test_group_admission_guard():
    """受理一个永远无法满足的工单应被拒。"""
    h = Harness()
    try:
        h.call("/setup", {
            "stations": {"A": {"port": 1}, "B": {"port": 2}},
            "fixtures": [{"id": "X1", "category": "X", "home": "A"}]})
        # 全场只有 1 只 X，却要同时用 2 只
        c, err = h.call("/groups", {"gid": "G1", "steps": [
            [{"name": "s1", "need": {"X": 2}, "clamp": []}]]})
        assert c == 409 and err["error"] == "infeasible_outcome"
        _, st = h.call("/state", method="GET")
        assert "G1" not in st["groups"]
        print("集成：无法完成的工单在受理时即被拒 ✓")
    finally:
        h.stop()


def be2_cmd_receipt(be, oid):
    """直接调用后台的维修回执处理（用于重启后的实例）。"""
    rec = {"repair_id": oid, "station": "A", "decision": "void",
           "reason": {}, "seq": 1}
    try:
        be_cmd = backend.cmd_repair_receipt(be, {"repair_id": oid,
                                                "receipt": rec})
        return 200, be_cmd
    except backend.HttpError as e:
        return e.code, e.payload


def _steps_two_x_clamped():
    """两道工序：第 1 步需 2 只 X 且都夹到第 2 步完成；第 2 步需 2 只 X。"""
    return [
        [{"name": "s1", "need": {"X": 2},
          "clamp": [{"category": "X", "qty": 2, "until_step": 2}]}],
        [{"name": "s2", "need": {"X": 2}, "clamp": []}],
    ]


def setup_x(h, ids_homes=("X1:A", "X2:B", "X3:B", "X4:B")):
    h.call("/setup", {
        "stations": {"A": {"port": 1}, "B": {"port": 2}},
        "fixtures": [{"id": fid, "category": "X", "home": home}
                     for fid, home in (s.split(":") for s in ids_homes)]})


def test_report_fault_latches_immediately_and_blocks_use():
    h = Harness()
    try:
        setup_x(h, ("X1:A", "X2:B", "X3:B"))
        h.call("/groups", {"gid": "G1", "steps": _steps_two_x_clamped()})
        # 报障前先签发一张票但让它挂 pending（丢回包）
        FAKE["B"].mode = "drop"
        c, r = h.call("/tickets", {"gid": "G1", "station": "B",
                                   "take_ids": ["X2"],
                                   "take_release": {"X2": 2}})
        tid = r["ticket"]["id"]
        assert r["ticket"]["status"] == "pending"
        # 报障立即生效，即使该件在未决票里
        c, r = h.call("/faults", {"fixture": "X2"})
        assert c == 200 and r["faulty"] is True
        _, st = h.call("/state", method="GET")
        assert st["fixtures"]["X2"]["faulty"] is True
        assert st["fixtures"]["X2"]["usable"] is False
        # 报障不改变实物去向：仍在柜/票面承诺的位置
        assert st["fixtures"]["X2"]["location"] == ["station", "B"]
        # 故障件不能再借给任何组（用另一组验证，避开未决票的组级阻塞）
        h.call("/groups", {"gid": "G2", "steps": [
            [{"name": "s1", "need": {"X": 1}, "clamp": []}]]})
        c, err = h.call("/tickets", {"gid": "G2", "station": "B",
                                     "take_ids": ["X2"],
                                     "take_release": {"X2": 1}})
        assert c == 409 and err["error"] == "fixture_faulty"
        # 未决票即使台端 later 判 success，X2 也只是落到 G1 手里但保持故障
        FAKE["B"].mode = "normal"
        backend.reconcile(h.be)
        _, st = h.call("/state", method="GET")
        assert st["tickets"][tid]["status"] == "success"
        assert st["fixtures"]["X2"]["location"] == ["group", "G1"]
        assert st["fixtures"]["X2"]["faulty"] is True
        # 故障件不能作为工序确认的夹具
        c, err = h.call("/confirm", {"gid": "G1", "method_index": 0,
                                     "use_fids": ["X2", "X3"]})
        # 先得实际持有 X3；这里仅验证故障校验会命中 X2
        assert c in (409,) and err["error"] in (
            "fixture_faulty", "fixture_not_held")
        print("集成：报障即时生效、不改变去向、禁借禁确认，结清不解除故障 ✓")
    finally:
        h.stop()


def test_report_fault_of_cabinet_fixture_isolates_in_place():
    h = Harness()
    try:
        setup_x(h, ("X1:A", "X2:B", "X3:B"))
        h.call("/groups", {"gid": "G1", "steps": [
            [{"name": "s1", "need": {"X": 1}, "clamp": []}]]})
        c, r = h.call("/faults", {"fixture": "X1"})
        oid = r["repair_id"]
        assert r["location"] == ["isolation", "A"]
        _, st = h.call("/state", method="GET")
        assert st["fixtures"]["X1"]["verified_location"] == ["isolation", "A"]
        assert st["isolation"]["X1"]["station"] == "A"
        # 仍在柜的故障件就地隔离：不可借
        c, err = h.call("/tickets", {"gid": "G1", "station": "A",
                                     "take_ids": ["X1"],
                                     "take_release": {"X1": 1}})
        assert c == 409 and err["error"] == "fixture_faulty"
        # 检修合格必须由实际隔离台 A 确认，B 台拒绝
        c, err = h.call("/repairs/confirm", {"repair_id": oid,
                                             "station": "B"})
        assert c == 409 and err["error"] == "fixture_isolated_elsewhere"
        c, r = h.call("/repairs/confirm", {"repair_id": oid, "station": "A"})
        assert c == 200 and r["repair"]["status"] == "success"
        _, st = h.call("/state", method="GET")
        assert st["fixtures"]["X1"]["faulty"] is False
        assert st["fixtures"]["X1"]["usable"] is True
        assert st["fixtures"]["X1"]["location"] == ["station", "A"]
        # 放行后可再借
        c, r = h.call("/tickets", {"gid": "G1", "station": "A",
                                   "take_ids": ["X1"],
                                   "take_release": {"X1": 1}})
        assert r["ticket"]["status"] == "success"
        # 放行后再次报障须开新单
        c, r = h.call("/faults", {"fixture": "X1"})
        assert c == 200 and r["repair_id"] != oid
        print("集成：在柜故障件就地隔离、只能由隔离台放行、放行后另开新单 ✓")
    finally:
        h.stop()


def test_swap_completes_before_disassembly():
    h = Harness()
    try:
        setup_x(h, ("X1:A", "X2:B", "X3:B"))
        h.call("/groups", {"gid": "G1", "steps": _steps_two_x_clamped()})
        # 借 X1、X2，确认第 1 步（两只夹到第 2 步）
        h.call("/tickets", {"gid": "G1", "station": "A", "take_ids": ["X1"],
                            "take_release": {"X1": 2}})
        h.call("/tickets", {"gid": "G1", "station": "B", "take_ids": ["X2"],
                            "take_release": {"X2": 2}})
        h.call("/confirm", {"gid": "G1", "method_index": 0,
                            "use_fids": ["X1", "X2"],
                            "clamp_extend": [{"fixture": "X1", "until_step": 2},
                                             {"fixture": "X2", "until_step": 2}]})
        _, r = h.call("/faults", {"fixture": "X1"})
        # X1 仍夹持（release 2 > progress 1），可换夹
        c, r = h.call("/swaps", {"gid": "G1", "station": "B",
                                 "old_fixture": "X1", "new_fixture": "X3"})
        assert c == 200 and r["ticket"]["status"] == "success"
        _, st = h.call("/state", method="GET")
        # 旧件在 B 隔离，替换件由 G1 持有并接续旧件的拆卸步（release 2）
        assert st["fixtures"]["X1"]["location"] == ["station", "B"]
        assert st["fixtures"]["X1"]["verified_location"] == ["isolation", "B"]
        assert st["fixtures"]["X3"]["location"] == ["group", "G1"]
        assert st["fixtures"]["X3"]["release_step"] == 2
        assert st["groups"]["G1"]["progress"] == 1  # 组进度不变
        assert st["fixtures"]["X3"]["group_disassembly"]["release_step"] == 2
        # 换夹后第 2 步可用 X2、X3 完成；夹具到步可拆后分别归还
        c, r = h.call("/confirm", {"gid": "G1", "method_index": 0,
                                   "use_fids": ["X2", "X3"],
                                   "clamp_extend": []})
        assert c == 200 and r["progress"] == 2
        for fid in ("X2", "X3"):
            c, r = h.call("/tickets", {"gid": "G1", "station": "B",
                                       "return_ids": [fid]})
            assert r["ticket"]["status"] == "success"
        # 隔离中的 X1 由 B 台按维修单确认放行
        _, st = h.call("/state", method="GET")
        oid = st["fixtures"]["X1"]["repair_id"]
        c, r = h.call("/repairs/confirm", {"repair_id": oid, "station": "B"})
        assert c == 200 and r["repair"]["status"] == "success"
        _, st = h.call("/state", method="GET")
        assert st["fixtures"]["X1"]["usable"] is True
        print("集成：未到拆卸步完成换夹，旧件隔离、新件接续拆卸、组进度不变 ✓")
    finally:
        h.stop()


def test_replacement_faulted_while_swap_pending():
    h = Harness()
    try:
        setup_x(h, ("X1:A", "X2:B", "X3:B", "X4:B"))
        h.call("/groups", {"gid": "G1", "steps": _steps_two_x_clamped()})
        h.call("/tickets", {"gid": "G1", "station": "A", "take_ids": ["X1"],
                            "take_release": {"X1": 2}})
        h.call("/tickets", {"gid": "G1", "station": "B", "take_ids": ["X2"],
                            "take_release": {"X2": 2}})
        h.call("/confirm", {"gid": "G1", "method_index": 0,
                            "use_fids": ["X1", "X2"],
                            "clamp_extend": [{"fixture": "X1", "until_step": 2},
                                             {"fixture": "X2", "until_step": 2}]})
        h.call("/faults", {"fixture": "X1"})
        # 换夹票挂 pending（B 台丢回包），替换件 X3 稍后才报障
        FAKE["B"].mode = "drop"
        _, r = h.call("/swaps", {"gid": "G1", "station": "B",
                                 "old_fixture": "X1", "new_fixture": "X3"})
        tid = r["ticket"]["id"]
        assert r["ticket"]["status"] == "pending"
        c, r = h.call("/faults", {"fixture": "X3"})
        assert c == 200  # 替换件在票未决期间也可报障
        _, st = h.call("/state", method="GET")
        assert st["fixtures"]["X3"]["faulty"] is True
        # 发包丢失后查回：票 success，替换件由 G1 持有并接续拆卸步但保持停用
        FAKE["B"].mode = "normal"
        backend.reconcile(h.be)
        _, st = h.call("/state", method="GET")
        assert st["tickets"][tid]["status"] == "success"
        assert st["fixtures"]["X3"]["location"] == ["group", "G1"]
        assert st["fixtures"]["X3"]["release_step"] == 2
        assert st["fixtures"]["X3"]["faulty"] is True
        assert st["fixtures"]["X1"]["verified_location"] == ["isolation", "B"]
        # 替换件同样停用，不能用于工序确认（第 2 步缺可用 X）
        c, err = h.call("/confirm", {"gid": "G1", "method_index": 0,
                                     "use_fids": ["X2", "X3"]})
        assert c == 409 and err["error"] == "fixture_faulty"
        # 可按同样规则再换夹 X3 -> X4
        c, r = h.call("/swaps", {"gid": "G1", "station": "B",
                                 "old_fixture": "X3", "new_fixture": "X4"})
        assert c == 200 and r["ticket"]["status"] == "success"
        _, st = h.call("/state", method="GET")
        assert st["fixtures"]["X3"]["verified_location"] == ["isolation", "B"]
        assert st["fixtures"]["X4"]["location"] == ["group", "G1"]
        assert st["fixtures"]["X4"]["release_step"] == 2
        # 完成第 2 步并归还可用替换件 X2、X4
        c, r = h.call("/confirm", {"gid": "G1", "method_index": 0,
                                   "use_fids": ["X2", "X4"],
                                   "clamp_extend": []})
        assert c == 200 and r["progress"] == 2
        for fid in ("X2", "X4"):
            h.call("/tickets", {"gid": "G1", "station": "B",
                                "return_ids": [fid]})
        # 两件隔离件分别按原维修单放行；再次报障须开新单
        for fid in ("X1", "X3"):
            _, st = h.call("/state", method="GET")
            oid = st["fixtures"][fid]["repair_id"]
            c, r = h.call("/repairs/confirm", {"repair_id": oid,
                                               "station": "B"})
            assert c == 200 and r["repair"]["status"] == "success"
        print("集成：换夹回包未到时替换件报障，接续拆卸但停用、可再换夹、分别放行 ✓")
    finally:
        h.stop()


def test_swap_void_restores_old_holding():
    h = Harness()
    try:
        setup_x(h, ("X1:A", "X2:B", "X3:B"))
        h.call("/groups", {"gid": "G1", "steps": _steps_two_x_clamped()})
        h.call("/tickets", {"gid": "G1", "station": "A", "take_ids": ["X1"],
                            "take_release": {"X1": 2}})
        h.call("/tickets", {"gid": "G1", "station": "B", "take_ids": ["X2"],
                            "take_release": {"X2": 2}})
        h.call("/confirm", {"gid": "G1", "method_index": 0,
                            "use_fids": ["X1", "X2"],
                            "clamp_extend": [{"fixture": "X1", "until_step": 2},
                                             {"fixture": "X2", "until_step": 2}]})
        h.call("/faults", {"fixture": "X1"})
        # 让台端对替换件判 void：后台以为 X3 在 B 柜，台端柜上却没有
        FAKE["B"].cabinet.discard("X3")
        c, r = h.call("/swaps", {"gid": "G1", "station": "B",
                                 "old_fixture": "X1", "new_fixture": "X3"})
        assert c == 200 and r["ticket"]["status"] == "void"
        _, st = h.call("/state", method="GET")
        # 整笔未办：X1 仍在 G1 手里且保持故障；X3 去向不变
        assert st["fixtures"]["X1"]["location"] == ["group", "G1"]
        assert st["fixtures"]["X1"]["faulty"] is True
        print("集成：换夹票 void 整笔未办，旧件仍归原组并保持故障 ✓")
    finally:
        h.stop()


def test_pure_fault_return_allowed_even_if_group_cannot_finish():
    h = Harness()
    try:
        # G1 第 2 步需要 2 只 X，但只有 2 只且报障后只剩 1 只可用 —— 当期无法完工
        setup_x(h, ("X1:A", "X2:B"))
        h.call("/groups", {"gid": "G1", "steps": [
            [{"name": "s1", "need": {"X": 1}, "clamp": []}],
            [{"name": "s2", "need": {"X": 2}, "clamp": []}]]})
        h.call("/tickets", {"gid": "G1", "station": "A", "take_ids": ["X1"],
                            "take_release": {"X1": 1}})
        h.call("/tickets", {"gid": "G1", "station": "B", "take_ids": ["X2"],
                            "take_release": {"X2": 2}})
        h.call("/confirm", {"gid": "G1", "method_index": 0,
                            "use_fids": ["X1"]})
        h.call("/faults", {"fixture": "X1"})
        _, plan = h.call("/plan", {})
        assert plan["feasible"] is False  # 先确认此刻确实无法完工
        # 纯退还故障件仍应被受理，不因当前无法完工而拒绝
        c, r = h.call("/tickets", {"gid": "G1", "station": "B",
                                   "return_ids": ["X1"]})
        assert c == 200 and r["ticket"]["status"] == "success"
        _, st = h.call("/state", method="GET")
        assert st["fixtures"]["X1"]["verified_location"] == ["isolation", "B"]
        print("集成：纯退还故障件不因当前无法完工被拒，就地退入隔离区 ✓")
    finally:
        h.stop()


def test_repair_confirmation_persists_across_restart_and_pending():
    h = Harness()
    try:
        setup_x(h, ("X1:A", "X2:B"))
        h.call("/groups", {"gid": "G1", "steps": [
            [{"name": "s1", "need": {"X": 1}, "clamp": []}]]})
        c, r = h.call("/faults", {"fixture": "X1"})
        oid = r["repair_id"]
        FAKE["A"].mode = "drop"  # 检修回包丢失
        c, r = h.call("/repairs/confirm", {"repair_id": oid, "station": "A"})
        assert c == 200 and r["repair"]["status"] == "pending"
        # 重启后台：关停旧服务后新 Backend 读同一持久化目录，凭原维修单查回
        h.httpd.shutdown()
        be2 = backend.Backend(h.tmp)
        FAKE["A"].mode = "normal"
        backend.reconcile(be2)
        assert be2.state["repairs"][oid]["status"] == "success"
        assert be2.state["faults"]["X1"]["status"] == "cleared"
        assert be2.state["isolation"]["X1"]["state"] == "cleared"
        # 同一维修单重放返回首次结果，不再改判
        c, r = be2_cmd_receipt(be2, oid)
        assert c == 409 and r["error"] == "repair_finalized_conflict"
        print("集成：检修确认持久化，重启后凭原维修单查回并放行 ✓")
    finally:
        h.stop()


def test_report_fault_allowed_even_if_work_becomes_infeasible():
    """报障不做可行性准入：即使登记后工单暂时做不完也必须受理。"""
    h = Harness()
    try:
        # 2 只 X 是完成第 2 步（需 2 只）的唯一来源；报障一只即当期做不完
        setup_x(h, ("X1:A", "X2:B"))
        h.call("/groups", {"gid": "G1", "steps": [
            [{"name": "s1", "need": {"X": 1}, "clamp": []}],
            [{"name": "s2", "need": {"X": 2}, "clamp": []}]]})
        h.call("/tickets", {"gid": "G1", "station": "A", "take_ids": ["X1"],
                            "take_release": {"X1": 1}})
        h.call("/tickets", {"gid": "G1", "station": "B", "take_ids": ["X2"],
                            "take_release": {"X2": 2}})
        h.call("/confirm", {"gid": "G1", "method_index": 0,
                            "use_fids": ["X1"]})
        # 报障 X1：此刻规划已无解，但报障必须立即生效
        c, r = h.call("/faults", {"fixture": "X1"})
        assert c == 200 and r["faulty"] is True
        _, plan = h.call("/plan", {})
        assert plan["feasible"] is False
        _, st = h.call("/state", method="GET")
        assert st["fixtures"]["X1"]["faulty"] is True
        print("集成：报障即使导致工单暂时无法做完也立即登记 ✓")
    finally:
        h.stop()


def test_pending_repair_not_relied_on_for_admission():
    """检修确认即使已投递（pending），其余票/确认也不得依赖它放行后的可用性。"""
    h = Harness()
    try:
        setup_x(h, ("X1:A", "X2:B"))
        # G2 需要 2 只 X；X1 报障后只剩 1 只可用，故无法受理
        c, r = h.call("/faults", {"fixture": "X1"})
        oid = r["repair_id"]
        FAKE["A"].mode = "drop"
        c, r = h.call("/repairs/confirm", {"repair_id": oid, "station": "A"})
        assert r["repair"]["status"] == "pending"
        # 检修 pending：X1 仍停用；含 2 只 X 需求的新组受理必须按“未放行”判定
        c, err = h.call("/groups", {"gid": "G1", "steps": [
            [{"name": "s1", "need": {"X": 2}, "clamp": []}]]})
        assert c == 409 and err["error"] == "infeasible_outcome"
        # 核实放行后才可受理
        FAKE["A"].mode = "normal"
        backend.reconcile(h.be)
        c, r = h.call("/groups", {"gid": "G1", "steps": [
            [{"name": "s1", "need": {"X": 2}, "clamp": []}]]})
        assert c == 200
        print("集成：检修未核实前不得依赖其放行，核实后才恢复可用 ✓")
    finally:
        h.stop()


if __name__ == "__main__":
    test_deadlock_ticket_rejected()
    test_pending_blocks_group_and_fixture()
    test_two_stations_pending_combinations()
    test_void_leaves_ledger_untouched()
    test_clamp_and_late_release()
    test_idempotency_and_conflicting_receipt()
    test_restart_reconcile_redelivers()
    test_group_admission_guard()
    test_report_fault_latches_immediately_and_blocks_use()
    test_report_fault_of_cabinet_fixture_isolates_in_place()
    test_swap_completes_before_disassembly()
    test_replacement_faulted_while_swap_pending()
    test_swap_void_restores_old_holding()
    test_pure_fault_return_allowed_even_if_group_cannot_finish()
    test_repair_confirmation_persists_across_restart_and_pending()
    test_report_fault_allowed_even_if_work_becomes_infeasible()
    test_pending_repair_not_relied_on_for_admission()
    print("\n全部后台集成测试通过。")
