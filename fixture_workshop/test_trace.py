# -*- coding: utf-8 -*-
"""可追溯展品交付的后台规则测试（python3 -I test_trace.py）。

复用 test_backend 的内存假台端与 HTTP Harness，覆盖：
- 夹具使用期：登记首期、检修核实成功一次性更替、旧期保留可查可引用、
  重复回执不重复更替；
- 接触入账：取用/换夹/工序确认分别登记，归属正确使用期与票/工序，
  重送与重复回执不产生重复接触，归还/换下/放行不删接触；
- 通知：按使用期持续覆盖、同展品一行、接触依据齐全、未决票待核实原因
  随结清成功补实/随 void 撤销；
- 复检：只解除所列接触在该通知下的原因，未决原因须先结清，晚到接触
  仍阻断交付；
- 交付：工序完成+退齐+无未决票+无开放原因方可登记一次，记录接收方，
  交付后通知可查原交付；
- 升级前旧组迁移为不在追溯范围、不补造接触，旧办理方式继续可用；
- 重启持久化；并发受理顺序下台账一致。
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import backend  # noqa: E402
import trace as tracemod  # noqa: E402
import test_backend as tb  # noqa: E402  导入即把 station_call 换成假台端


class RawServer:
    """围绕给定 Backend（可能是手工构造的旧目录）起 HTTP 服务。"""

    def __init__(self, be):
        self.be = be
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0),
                                         backend.make_handler(be))
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever,
                                       daemon=True)
        self.thread.start()
        self.url = "http://127.0.0.1:%d" % self.port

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

    def stop(self):
        self.httpd.shutdown()


def one_step_x():
    return [[{"name": "s1", "need": {"X": 1}, "clamp": []}]]


def two_step_x():
    return [
        [{"name": "s1", "need": {"X": 1}, "clamp": []}],
        [{"name": "s2", "need": {"X": 1}, "clamp": []}],
    ]


def finish_group(h, gid, fid, station="A", release=None):
    """取 fid -> 确认全部工序（单/双步由调用方控制时用不到）-> 归还。"""
    h.call("/tickets", {"gid": gid, "station": station, "take_ids": [fid],
                        "take_release": {fid: release or 1}})
    h.call("/confirm", {"gid": gid, "method_index": 0, "use_fids": [fid]})
    h.call("/tickets", {"gid": gid, "station": station,
                        "return_ids": [fid]})


# ---------------------------------------------------------------- 使用期/接触

def test_tenure_lifecycle_and_contact_attribution():
    h = tb.Harness()
    try:
        tb.setup_x(h, ("F1:A", "F2:B"))
        c, r = h.call("/groups", {"gid": "G1", "exhibit_id": "E1",
                                  "exhibit_name": "甲", "steps": one_step_x()})
        assert c == 200, r
        _, st = h.call("/state", method="GET")
        tn_f1 = next(t["id"] for t in st["tenures"].values()
                     if t["fixture"] == "F1" and t["ordinal"] == 1)
        assert st["tenures"][tn_f1]["started_by"] == "registration"
        assert st["tenures"][tn_f1]["current"] is True

        c, r = h.call("/tickets", {"gid": "G1", "station": "A",
                                   "take_ids": ["F1"],
                                   "take_release": {"F1": 1}})
        assert r["ticket"]["status"] == "success"
        c, r = h.call("/confirm", {"gid": "G1", "method_index": 0,
                                  "use_fids": ["F1"]})
        assert c == 200 and len(r["contact_ids"]) == 1
        proc_cid = r["contact_ids"][0]
        h.call("/tickets", {"gid": "G1", "station": "A",
                            "return_ids": ["F1"]})

        _, st = h.call("/state", method="GET")
        contacts = list(st["contacts"].values())
        take_c = next(c for c in contacts if c["kind"] == "take")
        proc_c = st["contacts"][proc_cid]
        assert take_c["tenure_id"] == tn_f1
        assert take_c["ref_type"] == "ticket" and take_c["ref_id"] == "T-1"
        assert proc_c["tenure_id"] == tn_f1 and proc_c["kind"] == "process"
        assert proc_c["ref_type"] == "confirm"
        assert st["confirms"][proc_c["ref_id"]]["use_fids"] == ["F1"]
        # 归还不删接触
        assert len(st["contacts"]) == 2

        # 报障 -> 隔离 -> 检修核实成功：使用期更替与故障清除同一落账
        c, r = h.call("/faults", {"fixture": "F1"})
        rid = r["repair_id"]
        c, r = h.call("/repairs/confirm", {"repair_id": rid, "station": "A"})
        assert c == 200 and r["repair"]["status"] == "success"
        _, st = h.call("/state", method="GET")
        tns_f1 = [t for t in st["tenures"].values() if t["fixture"] == "F1"]
        assert len(tns_f1) == 2
        old, new = sorted(tns_f1, key=lambda t: t["ordinal"])
        assert old["id"] == tn_f1 and old["current"] is False
        assert old["ended_by"] == "repair_verified:%s" % rid
        assert new["ordinal"] == 2 and new["current"] is True
        assert new["started_by"] == "repair_verified:%s" % rid
        # 旧接触仍归属旧期，且检修本身不产生接触
        assert st["contacts"][take_c["id"]]["tenure_id"] == tn_f1
        assert st["contacts"][proc_cid]["tenure_id"] == tn_f1
        assert len(st["contacts"]) == 2

        # 重复检修回执：重放，使用期与接触原样
        c, r = h.call("/repairs/receipt", {"repair_id": rid, "receipt": {
            "repair_id": rid, "station": "A", "fixture": "F1",
            "decision": "success", "reason": {}, "seq": 7}})
        assert c == 200 and r.get("replayed") is True
        _, st = h.call("/state", method="GET")
        assert len([t for t in st["tenures"].values()
                    if t["fixture"] == "F1"]) == 2
        assert len(st["contacts"]) == 2

        # 新期内再借到 G2/E2：新接触归属新期
        h.call("/groups", {"gid": "G2", "exhibit_id": "E2",
                           "steps": one_step_x()})
        h.call("/tickets", {"gid": "G2", "station": "A", "take_ids": ["F1"],
                            "take_release": {"F1": 1}})
        h.call("/confirm", {"gid": "G2", "method_index": 0,
                            "use_fids": ["F1"]})
        h.call("/tickets", {"gid": "G2", "station": "A",
                            "return_ids": ["F1"]})
        c, oldq = h.call("/trace/contacts?tenure_id=%s" % tn_f1, method="GET")
        assert c == 200 and {x["gid"] for x in oldq["contacts"]} == {"G1"}
        c, newq = h.call("/trace/contacts?fixture=F1&tenure_id=%s"
                         % new["id"], method="GET")
        assert {x["gid"] for x in newq["contacts"]} == {"G2"}
        c, td = h.call("/tenures/%s" % tn_f1, method="GET")
        assert c == 200 and td["tenure"]["contact_count"] == 2
        print("追溯：使用期登记/更替/保留/引用，接触归属期与票工序，"
              "重复回执不改账 ✓")
    finally:
        h.stop()


def test_swap_contact_and_replay_dedup():
    h = tb.Harness()
    try:
        tb.setup_x(h, ("X1:A", "X2:B", "X3:B"))
        steps = [[{"name": "s1", "need": {"X": 2},
                   "clamp": [{"category": "X", "qty": 2, "until_step": 2}]}],
                 [{"name": "s2", "need": {"X": 2}, "clamp": []}]]
        h.call("/groups", {"gid": "G1", "exhibit_id": "E1", "steps": steps})
        h.call("/tickets", {"gid": "G1", "station": "A", "take_ids": ["X1"],
                            "take_release": {"X1": 2}})
        h.call("/tickets", {"gid": "G1", "station": "B", "take_ids": ["X2"],
                            "take_release": {"X2": 2}})
        h.call("/confirm", {"gid": "G1", "method_index": 0,
                            "use_fids": ["X1", "X2"],
                            "clamp_extend": [{"fixture": "X1", "until_step": 2},
                                             {"fixture": "X2", "until_step": 2}]})
        h.call("/faults", {"fixture": "X1"})
        c, sw = h.call("/swaps", {"gid": "G1", "station": "B",
                                 "old_fixture": "X1", "new_fixture": "X3",
                                 "request_id": "swap-req-1"})
        assert c == 200 and sw["ticket"]["status"] == "success"
        tid = sw["ticket"]["id"]
        # 同 request_id 重送：同一票据、接触不重复
        c, sw2 = h.call("/swaps", {"gid": "G1", "station": "B",
                                   "old_fixture": "X1", "new_fixture": "X3",
                                   "request_id": "swap-req-1"})
        assert c == 200 and sw2["ticket"]["id"] == tid
        _, st = h.call("/state", method="GET")
        swap_contacts = [c for c in st["contacts"].values()
                         if c["kind"] == "swap_install"]
        assert len(swap_contacts) == 1
        assert swap_contacts[0]["fixture"] == "X3"
        assert swap_contacts[0]["ref_id"] == tid
        # 旧件 X1 的取用/工序接触仍在（换下保留历史）
        x1 = [c for c in st["contacts"].values() if c["fixture"] == "X1"]
        assert {c["kind"] for c in x1} == {"take", "process"}
        # 同票成功回执晚到重放不重复入账
        c, rr = h.call("/receipt", {"ticket_id": tid, "receipt": {
            "ticket_id": tid, "station": "B", "kind": "swap",
            "decision": "success", "reason": {}, "seq": 3}})
        assert c == 200 and rr.get("replayed") is True
        _, st = h.call("/state", method="GET")
        assert len([c for c in st["contacts"].values()
                    if c["kind"] == "swap_install"]) == 1
        print("追溯：换夹给新件登记一次接触，重送/重复回执不重复，"
              "旧件历史接触保留 ✓")
    finally:
        h.stop()


# ---------------------------------------------------------------- 通知区分两期

def test_notice_two_tenures_delivery_distinction():
    h = tb.Harness()
    try:
        tb.setup_x(h, ("F1:A",))
        # 第一使用期：E1 办完并交付给展方
        h.call("/groups", {"gid": "G1", "exhibit_id": "E-001",
                           "exhibit_name": "青铜鼎", "steps": one_step_x()})
        finish_group(h, "G1", "F1")
        c, d1 = h.call("/deliveries", {"gid": "G1",
                                       "receiver": "市博物馆·展陈部 王老师",
                                       "receiver_org": "市博物馆"})
        assert c == 200 and d1["delivery"]["receiver"].startswith("市博物馆")
        did1 = d1["delivery"]["id"]
        # 检修放行 -> 第二使用期
        h.call("/faults", {"fixture": "F1"})
        _, st = h.call("/state", method="GET")
        rid = st["fixtures"]["F1"]["repair_id"]
        h.call("/repairs/confirm", {"repair_id": rid, "station": "A"})
        # 第二使用期：E2 办完并交付给另一接收方
        h.call("/groups", {"gid": "G2", "exhibit_id": "E-002",
                           "exhibit_name": "玉璧", "steps": one_step_x()})
        finish_group(h, "G2", "F1")
        c, d2 = h.call("/deliveries", {"exhibit_id": "E-002",
                                       "receiver": "青少年宫展厅 李经理"})
        assert c == 200
        did2 = d2["delivery"]["id"]
        _, st = h.call("/state", method="GET")
        tn1 = next(t["id"] for t in st["tenures"].values()
                    if t["fixture"] == "F1" and t["ordinal"] == 1)
        tn2 = next(t["id"] for t in st["tenures"].values()
                    if t["fixture"] == "F1" and t["ordinal"] == 2)
        # 事后才针对旧期 TN1 发通知
        c, n1 = h.call("/notices", {"tenure_id": tn1,
                                    "title": "F1 上一使用期压歪风险排查",
                                    "inspector": "质检员 周岚"})
        assert c == 200
        view1 = n1["detail"]
        assert view1["counts"]["exhibits"] == 1
        row = view1["exhibits"][0]
        assert row["gid"] == "G1" and row["classification"] == "recall"
        assert row["delivery"]["id"] == did1
        assert row["delivery"]["receiver"] == "市博物馆·展陈部 王老师"
        assert len(row["contacts"]) == 2  # 一次取用 + 一次工序
        assert all(c["tenure_id"] == tn1 for c in row["contacts"])
        # TN2 的 E2 绝不出现在 TN1 通知里
        assert all(r["gid"] != "G2" for r in view1["exhibits"])
        # 针对新期的通知只命中 E2，且同样带交付接收方
        c, n2 = h.call("/notices", {"tenure_id": tn2})
        assert c == 200
        rows2 = n2["detail"]["exhibits"]
        assert len(rows2) == 1 and rows2[0]["gid"] == "G2"
        assert rows2[0]["classification"] == "recall"
        assert rows2[0]["delivery"]["id"] == did2
        # 通知不改变夹具借用/故障/检修状态
        _, st = h.call("/state", method="GET")
        assert st["fixtures"]["F1"]["faulty"] is False
        assert st["fixtures"]["F1"]["usable"] is True
        assert st["repairs"][rid]["status"] == "success"
        assert st["fixtures"]["F1"]["location"] == ["station", "A"]
        # 通知列表与详情查询一致
        c, lst = h.call("/notices", method="GET")
        assert c == 200 and len(lst["notices"]) == 2
        c, got = h.call("/notices/%s" % n1["notice"]["id"], method="GET")
        assert c == 200 and got["notice"]["id"] == n1["notice"]["id"]
        print("追溯：同一夹具两使用期的交付被通知精确区分，"
              "交付后通知可查原交付与接收方 ✓")
    finally:
        h.stop()


# ---------------------------------------------------------------- 未决原因

def test_pending_reason_await_settle_and_void_withdraw():
    h = tb.Harness()
    try:
        tb.setup_x(h, ("F1:A",))
        h.call("/groups", {"gid": "G3", "exhibit_id": "E-003",
                           "steps": two_step_x()})
        tn1 = h.call("/tenures", method="GET")[1]["tenures"][0]["id"]
        # 第一次取用并完成第 1 步、归还（F1 第 1 步拆卸步=1）
        h.call("/tickets", {"gid": "G3", "station": "A", "take_ids": ["F1"],
                            "take_release": {"F1": 1}})
        h.call("/confirm", {"gid": "G3", "method_index": 0,
                            "use_fids": ["F1"]})
        h.call("/tickets", {"gid": "G3", "station": "A",
                            "return_ids": ["F1"]})
        _, st = h.call("/state", method="GET")
        proven = sorted(st["contacts"])
        assert len(proven) == 2

        # 第 2 步前再次取用，台端离线：票挂 pending
        tb.FAKE["A"].mode = "offline"
        c, tpend = h.call("/tickets", {"gid": "G3", "station": "A",
                                       "take_ids": ["F1"],
                                       "take_release": {"F1": 2}})
        tid = tpend["ticket"]["id"]
        assert tpend["ticket"]["status"] == "pending"
        # 发布通知：已有 2 条证实接触 + 1 条待核实票原因
        c, n = h.call("/notices", {"tenure_id": tn1})
        nid = n["notice"]["id"]
        row = next(r for r in n["detail"]["exhibits"] if r["gid"] == "G3")
        assert row["pending_ticket_ids"] == [tid]
        assert len(row["contacts"]) == 2
        assert row["open_reason_count"] == 3
        # 有开放接触原因时分类为 withhold（未交付须扣留），同时票原因可见
        assert row["classification"] == "withhold"
        # 有待核实原因时复检被拒：须先结清
        c, err = h.call("/reinspections", {
            "notice_id": nid, "gid": "G3", "contact_ids": proven})
        assert c == 409 and err["error"] == "pending_reasons_must_settle_first"
        assert err["pending_ticket_ids"] == [tid]

        # 恢复链路并立即查回：票 success -> 补实一条取用接触（与结清同生效）
        tb.FAKE["A"].mode = "normal"
        backend.reconcile(h.be)
        _, st = h.call("/state", method="GET")
        assert st["tickets"][tid]["status"] == "success"
        c, nv = h.call("/notices/%s" % nid, method="GET")
        row = next(r for r in nv["exhibits"] if r["gid"] == "G3")
        assert row["pending_ticket_ids"] == []
        assert len(row["contacts"]) == 3  # 晚核实的取用接触已入依据
        new_take = [x for x in row["contacts"] if x["kind"] == "take"
                    and x["ref_id"] == tid][0]
        assert new_take["tenure_id"] == tn1
        # 待核实原因已随结清消失；此时组还在第 2 步作业中（交付门禁另测）
        assert row["pending_ticket_ids"] == []
        print("追溯：未决票列为待核实原因；success 结清即补实接触并从待核实"
              "移除；待核实未结前禁复检 ✓")
    finally:
        h.stop()


def test_pending_reason_void_withdraws():
    """未决取用票整笔 void：待核实原因撤去，不产生接触，通知不再列该展品。"""
    h = tb.Harness()
    try:
        tb.setup_x(h, ("F1:A",))
        h.call("/groups", {"gid": "GV", "exhibit_id": "EV",
                           "steps": one_step_x()})
        tn1 = h.call("/tenures", method="GET")[1]["tenures"][0]["id"]
        tb.FAKE["A"].mode = "offline"
        c, t = h.call("/tickets", {"gid": "GV", "station": "A",
                                   "take_ids": ["F1"],
                                   "take_release": {"F1": 1}})
        tid = t["ticket"]["id"]
        assert t["ticket"]["status"] == "pending"
        c, n = h.call("/notices", {"tenure_id": tn1})
        nid = n["notice"]["id"]
        assert n["detail"]["exhibits"][0]["classification"] == "awaiting_ticket"
        assert len(h.call("/state", method="GET")[1]["contacts"]) == 0

        # 台端恢复但柜上实际没有 F1（人工差异）：查回 404 -> 原票补投递 ->
        # 台端整笔判 void；后台按 void 结清，台账不动、无接触
        tb.FAKE["A"].cabinet.discard("F1")
        tb.FAKE["A"].mode = "normal"
        backend.reconcile(h.be)
        _, st = h.call("/state", method="GET")
        assert st["tickets"][tid]["status"] == "void"
        assert st["fixtures"]["F1"]["location"] == ["station", "A"]
        assert st["contacts"] == {}
        c, nv = h.call("/notices/%s" % nid, method="GET")
        assert nv["exhibits"] == []
        assert nv["counts"]["exhibits"] == 0
        # 同票 void 回执重放不改判、不造接触
        c, rr = h.call("/receipt", {"ticket_id": tid, "receipt": {
            "ticket_id": tid, "station": "A", "decision": "void",
            "reason": {}, "seq": 1}})
        assert c == 200 and rr.get("replayed") is True
        assert h.call("/state", method="GET")[1]["contacts"] == {}
        print("追溯：未决票整笔 void 后撤去待核实原因、不补接触，通知行消失 ✓")
    finally:
        h.stop()


def test_awaiting_ticket_only_label():
    """通知发布时该期尚无任何接触、只有一张可能安装 F 的未决票：
    展品行应明确显示“仅剩待核实原因·等待票据结果”。"""
    h = tb.Harness()
    try:
        tb.setup_x(h, ("F1:A",))
        h.call("/groups", {"gid": "G9", "exhibit_id": "E-009",
                           "steps": one_step_x()})
        tn1 = h.call("/tenures", method="GET")[1]["tenures"][0]["id"]
        tb.FAKE["A"].mode = "offline"
        c, t = h.call("/tickets", {"gid": "G9", "station": "A",
                                   "take_ids": ["F1"],
                                   "take_release": {"F1": 1}})
        tid = t["ticket"]["id"]
        c, n = h.call("/notices", {"tenure_id": tn1})
        row = n["detail"]["exhibits"][0]
        assert row["gid"] == "G9"
        assert row["classification"] == "awaiting_ticket"
        assert row["classification_label"].startswith("仅剩待核实")
        assert row["contacts"] == [] and row["pending_ticket_ids"] == [tid]
        assert row["delivery"] is None
        print("追溯：只剩待核实原因时分类为 awaiting_ticket 并提示等票 ✓")
    finally:
        h.stop()


# ---------------------------------------------------------------- 复检晚到

def test_reinspection_cannot_cover_late_contact_and_delivery_gate():
    h = tb.Harness()
    try:
        tb.setup_x(h, ("F1:A",))
        h.call("/groups", {"gid": "G3", "exhibit_id": "E-003",
                           "exhibit_name": "陶俑", "steps": two_step_x()})
        tn1 = h.call("/tenures", method="GET")[1]["tenures"][0]["id"]

        # 未决取用票 -> 通知先挂待核实原因
        tb.FAKE["A"].mode = "offline"
        _, t = h.call("/tickets", {"gid": "G3", "station": "A",
                                   "take_ids": ["F1"],
                                   "take_release": {"F1": 1}})
        tid = t["ticket"]["id"]
        c, n = h.call("/notices", {"tenure_id": tn1, "inspector": "周岚"})
        nid = n["notice"]["id"]
        assert n["detail"]["exhibits"][0]["classification"] == "awaiting_ticket"

        # 票结清成功：取用接触补实
        tb.FAKE["A"].mode = "normal"
        backend.reconcile(h.be)
        # 第 1 步确认：工序接触
        c, cf1 = h.call("/confirm", {"gid": "G3", "method_index": 0,
                                     "use_fids": ["F1"]})
        assert c == 200
        # 复检覆盖目前两条已证实接触（取用 + 第 1 步工序）
        c, nv = h.call("/notices/%s" % nid, method="GET")
        row = next(r for r in nv["exhibits"] if r["gid"] == "G3")
        covered = [x["id"] for x in row["contacts"]]
        assert len(covered) == 2
        c, ri = h.call("/reinspections", {
            "notice_id": nid, "gid": "G3", "contact_ids": covered,
            "inspector": "质检员 周岚", "note": "首检合格"})
        assert c == 200 and ri["classification"] == "no_action"
        assert ri["remaining_open_contact_ids"] == []
        ri1 = ri["reinspection"]["id"]
        # 复检记录可查
        c, ris = h.call("/reinspections?notice_id=%s" % nid, method="GET")
        assert any(r["id"] == ri1 for r in ris["reinspections"])

        # 晚到的新增接触：第 2 步确认使用同一 F1（发生在复检之后）
        c, cf2 = h.call("/confirm", {"gid": "G3", "method_index": 0,
                                     "use_fids": ["F1"]})
        assert c == 200
        late_cid = cf2["contact_ids"][0]
        # 归还 F1，组已全部完成且退齐
        h.call("/tickets", {"gid": "G3", "station": "A",
                            "return_ids": ["F1"]})

        # 第一次交付被门禁拦截：晚到接触未被任何复检覆盖
        c, err = h.call("/deliveries", {"gid": "G3",
                                        "receiver": "展方代表 陈老师"})
        assert c == 409 and err["error"] == "trace_reasons_open"
        reason = err["reasons"][0]
        assert reason["type"] == "contact" and reason["contact_id"] == late_cid
        assert reason["notice_id"] == nid
        # 通知视图：行回到 withhold，旧两条显示已清除（带复检号），晚到条开放
        c, nv = h.call("/notices/%s" % nid, method="GET")
        row = next(r for r in nv["exhibits"] if r["gid"] == "G3")
        assert row["classification"] == "withhold"
        open_ids = row["open_contact_ids"]
        assert open_ids == [late_cid]
        by_id = {x["id"]: x for x in row["contacts"]}
        assert by_id[covered[0]]["cleared_under_notice"] is True
        assert by_id[covered[0]]["reinspection_id"] == ri1
        assert by_id[late_cid]["cleared_under_notice"] is False

        # 对晚到接触补一次复检 -> 原因解除 -> 交付成功并记录接收方
        c, ri2 = h.call("/reinspections", {"notice_id": nid, "gid": "G3",
                                          "contact_ids": [late_cid]})
        assert c == 200 and ri2["classification"] == "no_action"
        c, d = h.call("/deliveries", {"gid": "G3",
                                      "receiver": "展方代表 陈老师",
                                      "request_id": "dl-g3-1"})
        assert c == 200 and d["delivery"]["receiver"] == "展方代表 陈老师"
        did = d["delivery"]["id"]

        # 交付后另发一张同使用期新通知：覆盖按通知独立，三条接触在新通知
        # 下均未复检 -> 已交付须追回，且能查到原交付与接收方
        c, n2 = h.call("/notices", {"tenure_id": tn1})
        n2id = n2["notice"]["id"]
        row2 = n2["detail"]["exhibits"][0]
        assert row2["classification"] == "recall"
        assert row2["delivery"]["id"] == did
        assert row2["delivery"]["receiver"] == "展方代表 陈老师"
        assert len(row2["open_contact_ids"]) == 3
        # 展陈档案接口同样给出交付与各通知状态
        c, ex = h.call("/trace/exhibits/G3", method="GET")
        assert c == 200
        assert ex["delivery"]["id"] == did
        states = {s["notice_id"]: s["classification"]
                  for s in ex["notice_states"]}
        assert states[nid] == "no_action"
        assert states[n2id] == "recall"
        print("追溯：复检只覆盖列明接触，晚到工序接触仍阻断交付；"
              "补复检后可交付；交付后新通知命中可查接收方 ✓")
    finally:
        h.stop()


def test_delivery_gates_and_single_delivery():
    h = tb.Harness()
    try:
        tb.setup_x(h, ("F1:A",))
        h.call("/groups", {"gid": "G1", "exhibit_id": "E1",
                           "steps": two_step_x()})
        # 工序未完成
        c, err = h.call("/deliveries", {"gid": "G1", "receiver": "R"})
        assert c == 409 and err["error"] == "group_steps_incomplete"
        # 借走并完成第 1 步但夹具仍持有
        h.call("/tickets", {"gid": "G1", "station": "A", "take_ids": ["F1"],
                            "take_release": {"F1": 2}})
        h.call("/confirm", {"gid": "G1", "method_index": 0,
                           "use_fids": ["F1"]})
        c, err = h.call("/deliveries", {"gid": "G1", "receiver": "R"})
        assert c == 409 and err["error"] == "group_steps_incomplete"
        # 完成第 2 步但未归还：夹具未退齐
        h.call("/confirm", {"gid": "G1", "method_index": 0,
                             "use_fids": ["F1"]})
        c, err = h.call("/deliveries", {"gid": "G1", "receiver": "R"})
        assert c == 409 and err["error"] == "fixtures_not_returned"
        assert err["holds"] == ["F1"]
        # 还 F1
        h.call("/tickets", {"gid": "G1", "station": "A",
                            "return_ids": ["F1"]})
        # 缺接收方
        c, err = h.call("/deliveries", {"gid": "G1"})
        assert c == 400 and err["error"] == "need_receiver"
        # 成功交付（带 request_id）
        body = {"gid": "G1", "receiver": "库管签收方", "request_id": "dl-rid-1"}
        c, d1 = h.call("/deliveries", body)
        assert c == 200
        # 同 request_id 重送：同一交付
        c, d2 = h.call("/deliveries", body)
        assert c == 200 and d2["delivery"]["id"] == d1["delivery"]["id"]
        # 无 request_id 再次登记：一件展品只交付一次
        c, err = h.call("/deliveries", {"gid": "G1", "receiver": "另一个人"})
        assert c == 409 and err["error"] == "already_delivered"
        assert err["delivery"]["receiver"] == "库管签收方"
        # 路径别名 /groups/G1/deliver 同样识别
        c, err = h.call("/groups/G1/deliver", {"receiver": "x"})
        assert c == 409 and err["error"] == "already_delivered"
        # 展品列表视图
        c, lst = h.call("/trace/exhibits", method="GET")
        e1 = next(e for e in lst["exhibits"] if e["gid"] == "G1")
        assert e1["delivered"] is True and e1["open_reason_count"] == 0
        print("追溯：交付四前提门禁、接收方必填、单件一次、request_id 幂等、"
              "路径别名 ✓")
    finally:
        h.stop()


# ---------------------------------------------------------------- 升级兼容

def test_legacy_groups_out_of_trace_scope_after_upgrade():
    tmp = tempfile.mkdtemp(prefix="fw_trace_upgrade_")
    srv = None
    try:
        # 手工写一份升级前（无 trace 结构）的旧台账
        old_state = {
            "initialized": True,
            "fixtures": {"OLD1": {"category": "X", "home": "A"}},
            "stations": {"A": {"port": 1}, "B": {"port": 2}},
            "groups": {"GOLD": {
                "steps": [[{"name": "s1", "need": {"X": 1}, "clamp": []}]],
                "progress": 1, "status": "active"}},
            "location": {"OLD1": ["group", "GOLD"]},
            "release": {"OLD1": 1},
            "tickets": {}, "faults": {}, "repairs": {}, "isolation": {},
            "idempotency": {}, "seq": 5}
        with open(os.path.join(tmp, "backend.json"), "w",
                  encoding="utf-8") as f:
            json.dump(old_state, f, ensure_ascii=False)
        tb.FAKE["A"].reset([])
        tb.FAKE["B"].reset([])
        be = backend.Backend(tmp)  # 触发迁移并落盘
        assert be.state["trace_schema"] == 2
        assert be.state["groups"]["GOLD"]["traceable"] is False
        assert set(be.state["tenure_current"]) == {"OLD1"}
        assert be.state["contacts"] == {}
        base_tn = be.state["tenure_current"]["OLD1"]

        srv = RawServer(be)
        # 查询标明旧组不在追溯范围
        c, ex = srv.call("/trace/exhibits/GOLD", method="GET")
        assert c == 200 and ex["traceable"] is False and ex["open_reasons"] == []
        c, lst = srv.call("/trace/exhibits", method="GET")
        gold = next(e for e in lst["exhibits"] if e["gid"] == "GOLD")
        assert gold["traceable"] is False and gold["contact_count"] == 0
        # 旧组不能走新的追溯交付
        c, err = srv.call("/deliveries", {"gid": "GOLD", "receiver": "R"})
        assert c == 409 and err["error"] == "legacy_group_out_of_trace_scope"
        # 旧办理方式照旧：归还 OLD1（台端假柜为空，整笔成功），不补造接触
        c, r = srv.call("/tickets", {"gid": "GOLD", "station": "A",
                                      "return_ids": ["OLD1"]})
        assert c == 200 and r["ticket"]["status"] == "success", r
        assert be.state["contacts"] == {}
        assert be.state["location"]["OLD1"] == ["station", "A"]

        # 升级后新受理的组是追溯展品，借用基线期 OLD1 即产生接触
        c, r = srv.call("/groups", {"gid": "GNEW", "exhibit_id": "ENEW",
                                    "steps": one_step_x()})
        assert c == 200, r
        c, r = srv.call("/tickets", {"gid": "GNEW", "station": "A",
                                      "take_ids": ["OLD1"],
                                      "take_release": {"OLD1": 1}})
        assert c == 200 and r["ticket"]["status"] == "success", r
        c, r = srv.call("/confirm", {"gid": "GNEW", "method_index": 0,
                                      "use_fids": ["OLD1"]})
        assert c == 200
        assert len(be.state["contacts"]) == 2
        for cid, ct in be.state["contacts"].items():
            assert ct["gid"] == "GNEW"
            assert ct["tenure_id"] == base_tn
        # 迁移结果已持久化：再开一个 Backend 不重复迁移、不丢接触
        be2 = backend.Backend(tmp)
        assert be2.state["groups"]["GOLD"]["traceable"] is False
        assert len(be2.state["contacts"]) == 2
        assert be2.state["tenure_current"]["OLD1"] == base_tn
        print("追溯：升级前旧组标记不在范围、不补造接触且原流程可用；"
              "升级后新组正常追溯、迁移持久化 ✓")
    finally:
        if srv is not None:
            srv.stop()
        shutil.rmtree(tmp, ignore_errors=True)


# ---------------------------------------------------------------- 重启持久

def test_trace_state_persists_across_restart():
    h = tb.Harness()
    try:
        tb.setup_x(h, ("F1:A",))
        h.call("/groups", {"gid": "G1", "exhibit_id": "E1",
                           "steps": one_step_x()})
        finish_group(h, "G1", "F1")
        c, d = h.call("/deliveries", {"gid": "G1", "receiver": "接收方甲"})
        did = d["delivery"]["id"]
        tn = h.call("/tenures", method="GET")[1]["tenures"][0]["id"]
        c, n = h.call("/notices", {"tenure_id": tn})
        nid = n["notice"]["id"]
        c, nv = h.call("/notices/%s" % nid, method="GET")
        cids = [x["id"] for x in nv["exhibits"][0]["contacts"]]
        h.call("/reinspections", {"notice_id": nid, "gid": "G1",
                                  "contact_ids": cids})
        h.httpd.shutdown()
        be2 = backend.Backend(h.tmp)  # 模拟重启
        assert len(be2.state["deliveries"]) == 1
        assert be2.state["deliveries"][did]["receiver"] == "接收方甲"
        assert len(be2.state["notices"]) == 1
        assert len(be2.state["reinspections"]) == 1
        assert len(be2.state["contacts"]) == 2
        srv = RawServer(be2)
        try:
            c, view = srv.call("/notices/%s" % nid, method="GET")
            assert c == 200
            row = view["exhibits"][0]
            assert row["classification"] == "no_action"
            assert row["delivery"]["id"] == did
            c, ex = srv.call("/trace/exhibits/G1", method="GET")
            assert c == 200 and ex["delivery"]["receiver"] == "接收方甲"
        finally:
            srv.stop()
        print("追溯：交付/通知/复检/接触重启后原样可查，判定一致 ✓")
    finally:
        shutil.rmtree(h.tmp, ignore_errors=True)


# ---------------------------------------------------------------- 并发顺序

def test_concurrent_trace_writes_keep_consistent_order():
    h = tb.Harness()
    try:
        tb.setup_x(h, ("F1:A", "F2:A", "F3:A", "F4:A"))
        for i in range(1, 5):
            c, r = h.call("/groups", {"gid": "G%d" % i,
                                      "exhibit_id": "E%d" % i,
                                      "steps": one_step_x()})
            assert c == 200, r
        errors = []

        def worker(i):
            g, fid = "G%d" % i, "F%d" % i
            try:
                c, r = h.call("/tickets", {
                    "gid": g, "station": "A", "take_ids": [fid],
                    "take_release": {fid: 1}, "request_id": "take-%s" % g})
                if c != 200 or r["ticket"]["status"] != "success":
                    errors.append(("%s take" % g, c, r)); return
                c, r = h.call("/confirm", {"gid": g, "method_index": 0,
                                           "use_fids": [fid]})
                if c != 200:
                    errors.append(("%s confirm" % g, c, r)); return
                c, r = h.call("/tickets", {
                    "gid": g, "station": "A", "return_ids": [fid],
                    "request_id": "ret-%s" % g})
                if c != 200 or r["ticket"]["status"] != "success":
                    errors.append(("%s return" % g, c, r)); return
                for attempt in range(40):
                    c, r = h.call("/deliveries", {
                        "gid": g, "receiver": "接收方%s" % g,
                        "request_id": "del-%s-%d" % (g, attempt)})
                    if c == 200:
                        break
                    if c != 409 or r.get("error") != "trace_reasons_open":
                        errors.append(("%s delivery" % g, c, r)); return
                    by_notice: dict[str, list[str]] = {}
                    for reason in r["reasons"]:
                        if reason["type"] == "contact":
                            by_notice.setdefault(reason["notice_id"], []) \
                                .append(reason["contact_id"])
                        else:
                            time.sleep(0.02)
                    for nid, cids in by_notice.items():
                        c, rr = h.call("/reinspections", {
                            "notice_id": nid, "gid": g,
                            "contact_ids": sorted(set(cids)),
                            "request_id": "ri-%s-%s-%d" % (g, nid, attempt)})
                        if c != 200:
                            errors.append(("%s ri" % g, c, rr)); return
                else:
                    errors.append(("%s delivery timeout" % g,))
            except Exception as e:  # noqa: BLE001
                errors.append((g, "exc", repr(e)))

        def qc():
            try:
                tns = h.call("/tenures", method="GET")[1]["tenures"]
                for t in tns:
                    if t["fixture"] in ("F1", "F2", "F3", "F4") \
                            and t["ordinal"] == 1:
                        time.sleep(0.01)
                        c, r = h.call("/notices",
                                      {"tenure_id": t["id"],
                                       "inspector": "并发质检员"})
                        if c != 200:
                            errors.append(("qc notice", c, r))
            except Exception as e:  # noqa: BLE001
                errors.append(("qc", "exc", repr(e)))

        workers = [threading.Thread(target=worker, args=(i,))
                   for i in range(1, 5)]
        qthread = threading.Thread(target=qc)
        for t in workers:
            t.start()
        qthread.start()
        for t in workers:
            t.join(timeout=30)
            assert not t.is_alive()
        qthread.join(timeout=10)
        assert not qthread.is_alive()
        assert not errors, errors

        _, st = h.call("/state", method="GET")
        assert len(st["deliveries"]) == 4
        assert len(st["contacts"]) == 8  # 每组 take + process
        assert len(st["notices"]) == 4
        recv = {d["gid"]: d["receiver"] for d in st["deliveries"].values()}
        assert recv == {"G1": "接收方G1", "G2": "接收方G2",
                        "G3": "接收方G3", "G4": "接收方G4"}
        # 所有接触的使用期都存在且夹具一致；通知视图自洽（同展品一行、
        # 四类计数之和=行数）
        for c in st["contacts"].values():
            assert c["tenure_id"] in st["tenures"]
            assert st["tenures"][c["tenure_id"]]["fixture"] == c["fixture"]
        for nid in st["notices"]:
            c, view = h.call("/notices/%s" % nid, method="GET")
            assert c == 200
            gids = [r["gid"] for r in view["exhibits"]]
            assert len(gids) == len(set(gids))
            cnt = view["counts"]
            assert cnt["exhibits"] == len(gids)
            assert sum(cnt[k] for k in ("withhold", "recall",
                                        "awaiting_ticket",
                                        "no_action")) == len(gids)
            for row in view["exhibits"]:
                assert row["open_reason_count"] == len(row["open_contact_ids"]) \
                    + len(row["pending_ticket_ids"])
        print("追溯：交付/通知/复检/接触 1+4 线程并发后四件展品全部交付，"
              "台账与通知视图在统一受理顺序下自洽 ✓")
    finally:
        h.stop()


# ---------------------------------------------------------------- 别名与校验

def test_http_aliases_and_validation():
    h = tb.Harness()
    try:
        tb.setup_x(h, ("F1:A",))
        h.call("/groups", {"gid": "G1", "exhibit_id": "E1",
                           "steps": one_step_x()})
        finish_group(h, "G1", "F1")
        c, d = h.call("/deliver", {"gid": "G1", "receiver": "别名接收方"})
        assert c == 200 and d["delivery"]["receiver"] == "别名接收方"
        tn = h.call("/tenures?fixture=F1", method="GET")[1]["tenures"][0]["id"]
        # 未知使用期
        c, err = h.call("/notices", {"tenure_id": "TN-NOPE"})
        assert c == 404 and err["error"] == "unknown_tenure"
        # 别名路径发布通知
        c, n = h.call("/trace/notices", {"tenure_id": tn})
        assert c == 200 and n["notice"]["id"]
        nid = n["notice"]["id"]
        c, contacts = h.call("/contacts?gid=G1", method="GET")
        assert c == 200 and len(contacts["contacts"]) == 2
        # 夹具作用域查询别名
        c, fx = h.call("/fixtures/F1/tenures", method="GET")
        assert c == 200 and all(t["fixture"] == "F1" for t in fx["tenures"])
        c, fxc = h.call("/fixtures/F1/contacts", method="GET")
        assert c == 200 and all(x["fixture"] == "F1" for x in fxc["contacts"])
        # 单数交付路径别名 -> 已交付
        c, err = h.call("/groups/G1/delivery", {"receiver_name": "x"})
        assert c == 409 and err["error"] == "already_delivered"
        c, r = h.call("/rechecks", {"notice_id": nid, "exhibit_id": "E1",
                                    "contact_ids": [x["id"] for x in
                                                    contacts["contacts"]]})
        assert c == 200 and r["classification"] == "no_action"
        # 复检别名查询
        c, ris = h.call("/rechecks?notice_id=%s" % nid, method="GET")
        assert c == 200 and len(ris["reinspections"]) == 1
        # 矛盾：把别的使用期接触放进本通知复检
        h.call("/faults", {"fixture": "F1"})
        _, st = h.call("/state", method="GET")
        rid = st["fixtures"]["F1"]["repair_id"]
        h.call("/repairs/confirm", {"repair_id": rid, "station": "A"})
        tn2 = [t for t in h.call("/tenures?fixture=F1", method="GET")[1]
               ["tenures"] if t["ordinal"] == 2][0]["id"]
        # period_id 字段别名 + 标准 /notices 路径
        c, n2 = h.call("/notices", {"period_id": tn2})
        assert c == 200 and n2["notice"]["tenure_id"] == tn2
        n2id = n2["notice"]["id"]
        # G1 的接触都在 TN1，拿去 TN2 通知复检 -> 期不匹配
        c, err = h.call("/reinspections", {
            "notice_id": n2id, "gid": "G1",
            "contact_ids": [contacts["contacts"][0]["id"]]})
        assert c == 409 and err["error"] == "contact_tenure_mismatch"
        print("追溯：/deliver、/trace/notices、/contacts、/rechecks 别名与"
              "参数校验（未知期 404、跨期复检 409）✓")
    finally:
        h.stop()


if __name__ == "__main__":
    test_tenure_lifecycle_and_contact_attribution()
    test_swap_contact_and_replay_dedup()
    test_notice_two_tenures_delivery_distinction()
    test_pending_reason_await_settle_and_void_withdraw()
    test_pending_reason_void_withdraws()
    test_awaiting_ticket_only_label()
    test_reinspection_cannot_cover_late_contact_and_delivery_gate()
    test_delivery_gates_and_single_delivery()
    test_legacy_groups_out_of_trace_scope_after_upgrade()
    test_trace_state_persists_across_restart()
    test_concurrent_trace_writes_keep_consistent_order()
    test_http_aliases_and_validation()
    print("\n全部追溯交付测试通过。")
