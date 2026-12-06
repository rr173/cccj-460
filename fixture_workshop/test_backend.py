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
        self.tickets = {}
        self.mode = "normal"

    def reset(self, cabinet):
        self.cabinet = set(cabinet)
        self.tickets = {}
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
    if method == "POST" and path == "/tickets":
        t = body
        if t["id"] in fs.tickets:
            return 200, fs.tickets[t["id"]]
        if fs.mode == "offline":
            return 503, {"error": "station_offline"}
        missing = [f for f in t["take_ids"] if f not in fs.cabinet]
        already = [f for f in t["return_ids"] if f in fs.cabinet]
        if missing or already:
            rec = {"ticket_id": t["id"], "station": sid, "decision": "void",
                   "reason": {"missing_at_cabinet": missing,
                              "already_in_cabinet": already},
                   "seq": len(fs.tickets) + 1}
        else:
            for f in t["take_ids"]:
                fs.cabinet.discard(f)
            for f in t["return_ids"]:
                fs.cabinet.add(f)
            rec = {"ticket_id": t["id"], "station": sid, "decision": "success",
                   "reason": {}, "seq": len(fs.tickets) + 1}
        fs.tickets[t["id"]] = rec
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


if __name__ == "__main__":
    test_deadlock_ticket_rejected()
    test_pending_blocks_group_and_fixture()
    test_two_stations_pending_combinations()
    test_void_leaves_ledger_untouched()
    test_clamp_and_late_release()
    test_idempotency_and_conflicting_receipt()
    test_restart_reconcile_redelivers()
    test_group_admission_guard()
    print("\n全部后台集成测试通过。")
