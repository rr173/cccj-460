# -*- coding: utf-8 -*-
"""押金担保与结算规则测试（python3 -I test_deposit.py）。

复用 test_backend 的内存假台端与 HTTP Harness，覆盖题面关键规则：
- 担保账户入款/退款/夹具面额/担保组成立与出票快照；
- 一张混合取还票（还 OLD + 取 NEW）在 success / void 两种结果下的
  留款、已扣赔款、可退款对账（整数分恒等式）；
- 全组合资金准入：同票“旧件收回 + 新件交出”净额抵用，资金不足拒绝且
  票不落账、不投递台端；退款按情景安全可退额封顶；
- 赔款唯一、金额 0..面额；先定损等归还 / 先归还等定损；
- 夹具再借出产生新担保，旧赔款只结旧笔；检修放行不构成定损；
- 未决票资金约束跨重启持久化，恢复后原票结清、担保补建；
- request_id 重放与重复回执只结算一次；别名与参数校验。
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import backend  # noqa: E402
import test_backend as tb  # noqa: E402  导入即把 station_call 换成假台端


TWO_STEP_X = [
    [{"name": "s1", "need": {"X": 1}, "clamp": []}],
    [{"name": "s2", "need": {"X": 1}, "clamp": []}],
]

CLAMPED_TWO_STEP_X = [
    [{"name": "s1", "need": {"X": 1},
      "clamp": [{"category": "X", "qty": 1, "until_step": 2}]}],
    [{"name": "s2", "need": {"X": 1}, "clamp": []}],
]


def setup_mixed_workshop(h, funding=80000, claim=8000):
    """构造混合票前置状态：OLD 面额 30000 已被 G1 取用（BG-OLD），
    财务已对 BG-OLD 登记 claim 分赔款，G1 已确认第 1 步使 OLD 可拆；
    NEW 面额 50000 在 A 台柜上，待混合票换入。返回 (aid, bg_old)。"""
    c, r = h.call("/setup", {
        "stations": {"A": {"port": 1}, "B": {"port": 2}},
        "fixtures": [
            {"id": "OLD", "category": "X", "home": "A"},
            {"id": "NEW", "category": "X", "home": "A"},
        ]})
    assert c == 200, r
    c, r = h.call("/deposit/accounts",
                  {"name": "赞助方押金池", "amount_cents": funding})
    assert c == 200, r
    aid = r["account"]["id"]
    c, r = h.call("/deposit/fixtures", {"fixtures": [
        {"id": "OLD", "amount_cents": 30000},
        {"id": "NEW", "amount_cents": 50000}]})
    assert c == 200, r
    c, r = h.call("/groups", {"gid": "G1", "guarantee_account": aid,
                              "steps": TWO_STEP_X})
    assert c == 200, r
    c, r = h.call("/tickets", {"gid": "G1", "station": "A",
                                "take_ids": ["OLD"],
                                "take_release": {"OLD": 1},
                                "request_id": "take-old-rid"})
    assert c == 200 and r["ticket"]["status"] == "success", r
    c, bl = h.call("/deposit/bonds?fixture=OLD", method="GET")
    assert c == 200 and len(bl["bonds"]) == 1, bl
    bg_old = bl["bonds"][0]["id"]
    c, r = h.call("/deposit/claims",
                  {"guarantee_id": bg_old, "amount_cents": claim,
                   "note": "外观压伤定损"})
    assert c == 200 and r["settled_now"] is False, r
    c, r = h.call("/confirm", {"gid": "G1", "method_index": 0,
                               "use_fids": ["OLD"]})
    assert c == 200 and r["progress"] == 1, r
    return aid, bg_old


def scenario_map(guard):
    return {list(s["outcomes"].values())[0]: s for s in guard["scenarios"]}


# ---------------------------------------------------------------- 核心对账

def test_mixed_ticket_success_reconciliation():
    h = tb.Harness()
    try:
        aid, bg_old = setup_mixed_workshop(h)
        body = {"gid": "G1", "station": "A",
                "return_ids": ["OLD"], "take_ids": ["NEW"],
                "take_release": {"NEW": 2}, "request_id": "mix-success-1"}
        c, r = h.call("/tickets", body)
        assert c == 200, r
        assert r["ticket"]["status"] == "success", r
        mid = r["ticket"]["id"]
        sm = scenario_map(r["deposit_guard"])
        assert sm["success"]["obligation_cents"] == 58000, sm
        assert sm["void"]["obligation_cents"] == 30000, sm
        assert r["deposit_guard"]["worst_obligation_cents"] == 58000
        # 同一 request_id 重送指向首次业务：同一票号、不新增担保
        c, r2 = h.call("/tickets", body)
        assert c == 200 and r2["ticket"]["id"] == mid
        _, ds = h.call("/deposit/state", method="GET")
        assert len(ds["bonds"]) == 2, ds["bonds"]
        bg_new = next(b for b in ds["bonds"] if b["fixture"] == "NEW")
        c, av = h.call("/deposit/accounts/%s" % aid, method="GET")
        a = av["account"]
        assert (a["funded_cents"], a["refunded_cents"], a["claimed_cents"],
                a["retained_cents"], a["refundable_cents"]) == (
            80000, 0, 8000, 50000, 22000), a
        assert a["funded_cents"] == (a["refunded_cents"] + a["claimed_cents"]
                                     + a["retained_cents"]
                                     + a["refundable_cents"])
        old = next(b for b in a["bonds"] if b["id"] == bg_old)
        assert old["status"] == "settled"
        assert old["deducted_cents"] == 8000
        assert old["return_verified"] is True
        assert old["return_ticket_id"] == mid and old["return_kind"] == "returned"
        assert old["issue_ticket_id"] == "T-1"
        assert old["issue_ticket"]["status"] == "success"
        assert old["return_ticket"]["id"] == mid
        assert old["return_ticket"]["status"] == "success"
        assert old["claim"]["amount_cents"] == 8000
        assert str(old["claim"]["id"]).startswith("CL-")
        assert bg_new["status"] == "open"
        assert bg_new["face_cents"] == 50000
        assert bg_new["issue_ticket_id"] == mid
        assert bg_new["return_verified"] is False
        # 走完 G1 第 2 步并归还 NEW：已核实归还但无定损结论，留款照旧
        c, r = h.call("/confirm", {"gid": "G1", "method_index": 0,
                                    "use_fids": ["NEW"]})
        assert c == 200 and r["progress"] == 2, r
        c, r = h.call("/tickets", {"gid": "G1", "station": "A",
                                     "return_ids": ["NEW"]})
        assert r["ticket"]["status"] == "success", r
        c, av = h.call("/deposit/accounts/%s" % aid, method="GET")
        a = av["account"]
        assert (a["claimed_cents"], a["retained_cents"],
                a["refundable_cents"]) == (8000, 50000, 22000), a
        # 情景安全可退额此时就是 22000；同 request_id 退款重放只入一笔
        c, r = h.call("/deposit/refunds",
                       {"account_id": aid, "amount_cents": 22000,
                        "request_id": "rf-s-1"})
        assert c == 200, r
        rf_id = r["refund"]["id"]
        c, r2 = h.call("/deposit/refunds",
                       {"account_id": aid, "amount_cents": 22000,
                        "request_id": "rf-s-1"})
        assert c == 200 and r2["refund"]["id"] == rf_id
        c, av = h.call("/deposit/accounts/%s" % aid, method="GET")
        assert av["account"]["refunded_cents"] == 22000
        assert av["account"]["refundable_cents"] == 0
        c, err = h.call("/deposit/refunds",
                        {"account_id": aid, "amount_cents": 1})
        assert c == 409
        assert err["error"] == "deposit_refund_exceeds_safe_balance", err
        print("押金：混合票 success 对账 80000=0 退+8000 赔+50000 留+22000 可退；"
              "重放幂等、NEW 归还未定损仍留款 ✓")
    finally:
        h.stop()


def test_mixed_ticket_void_reconciliation():
    h = tb.Harness()
    try:
        aid, bg_old = setup_mixed_workshop(h)
        tb.FAKE["A"].mode = "offline"  # 台端断线：票未送达，后台持 pending
        body = {"gid": "G1", "station": "A",
                "return_ids": ["OLD"], "take_ids": ["NEW"],
                "take_release": {"NEW": 2}, "request_id": "mix-void-1"}
        c, r = h.call("/tickets", body)
        assert c == 200 and r["ticket"]["status"] == "pending", r
        mid = r["ticket"]["id"]
        sm = scenario_map(r["deposit_guard"])
        assert sm["success"]["obligation_cents"] == 58000
        assert sm["void"]["obligation_cents"] == 30000
        # 未决期间账户情景视图：最坏组合 58000 -> 安全可退 22000
        c, av = h.call("/deposit/accounts/%s" % aid, method="GET")
        a = av["account"]
        assert a["pending_ticket_ids"] == [mid]
        assert a["safe_refundable_cents"] == 22000, a
        # 恢复后由台端回执入口送整笔未办结论（模拟迟到/人工回执）
        c, r = h.call("/receipt", {"ticket_id": mid, "receipt": {
            "ticket_id": mid, "station": "A", "decision": "void",
            "reason": {"demo": "whole_ticket_void"}, "seq": 1}})
        assert c == 200 and r["settled"] == "void", r
        c, av = h.call("/deposit/accounts/%s" % aid, method="GET")
        a = av["account"]
        assert (a["funded_cents"], a["refunded_cents"], a["claimed_cents"],
                a["retained_cents"], a["refundable_cents"]) == (
            80000, 0, 0, 30000, 50000), a
        old = next(b for b in a["bonds"] if b["id"] == bg_old)
        assert old["status"] == "open"
        assert old["return_verified"] is False
        assert old["claim"]["amount_cents"] == 8000  # 定损结论保留但不扣
        assert all(b["fixture"] != "NEW" for b in a["bonds"])  # 未办不建新担保
        # 相同 void 回执重放只结算一次
        c, r = h.call("/receipt", {"ticket_id": mid, "receipt": {
            "ticket_id": mid, "station": "A", "decision": "void",
            "reason": {}, "seq": 2}})
        assert c == 200 and r.get("replayed") is True, r
        # 票未办旧担保照旧；之后 G1 用 OLD 完成第 2 步并经**新票**归还，
        # 已登记的 8000 赔款在该票 success 同一变更里扣除并解除 BG-OLD
        tb.FAKE["A"].mode = "normal"
        c, r = h.call("/confirm", {"gid": "G1", "method_index": 0,
                                   "use_fids": ["OLD"]})
        assert c == 200 and r["progress"] == 2, r
        c, r = h.call("/tickets", {"gid": "G1", "station": "A",
                                   "return_ids": ["OLD"]})
        assert r["ticket"]["status"] == "success", r
        ret_tid = r["ticket"]["id"]
        assert ret_tid != mid
        c, av = h.call("/deposit/accounts/%s" % aid, method="GET")
        a = av["account"]
        assert (a["claimed_cents"], a["retained_cents"],
                a["refundable_cents"]) == (8000, 0, 72000), a
        old = next(b for b in a["bonds"] if b["id"] == bg_old)
        assert old["status"] == "settled"
        assert old["return_ticket_id"] == ret_tid
        print("押金：混合票 void 对账 80000=0 退+0 赔+30000 留(BG-OLD)+50000 可退；"
              "旧担保照旧，事后新票归还才扣赔 ✓")
    finally:
        h.stop()


def test_insufficient_funds_rejects_before_dispatch():
    h = tb.Harness()
    try:
        aid, bg_old = setup_mixed_workshop(h, funding=40000)
        # 40000 < 成功组合义务 58000（旧赔 8000 + 新担保 50000；
        # 若按满额冻结旧 30000+新 50000+赔 8000=88000 更是错误口径）
        body = {"gid": "G1", "station": "A",
                "return_ids": ["OLD"], "take_ids": ["NEW"],
                "take_release": {"NEW": 2}}
        c, err = h.call("/tickets", body)
        assert c == 409, err
        assert err["error"] == "deposit_funds_insufficient", err
        assert err["account_id"] == aid
        assert err["required_cents"] == 58000
        assert err["failing_outcomes"] == {"T-2": "success"}, err
        assert err["worst_obligation_cents"] == 58000
        assert {s["outcomes"]["T-2"]: s["obligation_cents"]
                for s in err["scenarios"]} == {"success": 58000, "void": 30000}
        # 被拒票不落账、不投递台端
        _, st = h.call("/state", method="GET")
        assert all(t["id"] != "T-2" for t in st["tickets"].values())
        assert "T-2" not in tb.FAKE["A"].tickets
        assert len(st["deposit"]["accounts"]) == 1
        # 补款到 80000 后同内容请求可办理（净额抵用口径下足额）
        c, r = h.call("/deposit/funds",
                      {"account_id": aid, "amount_cents": 40000})
        assert c == 200, r
        c, r = h.call("/tickets", body)
        assert c == 200 and r["ticket"]["status"] == "success", r
        print("押金：资金不足组合 409 且票不落账不投递；补款后按净额口径足额办理 ✓")
    finally:
        h.stop()


# ---------------------------------------------------------------- 赔款与旧笔隔离

def test_claim_rules_and_old_bond_money_isolation_after_relend():
    h = tb.Harness()
    try:
        h.call("/setup", {
            "stations": {"A": {"port": 1}, "B": {"port": 2}},
            "fixtures": [{"id": "F1", "category": "X", "home": "A"}]})
        c, r = h.call("/deposit/accounts",
                      {"name": "共用押金池", "amount_cents": 100000})
        aid = r["account"]["id"]
        h.call("/deposit/fixtures", {"fixtures": [
            {"id": "F1", "amount_cents": 40000}]})
        h.call("/groups", {"gid": "G1", "guarantee_account": aid,
                           "steps": tb_stone_one()})
        h.call("/groups", {"gid": "G2", "guarantee_account": aid,
                           "steps": tb_stone_one()})
        # G1 取 F1 -> BG-1；完工归还 -> BG-1 已核实归还但未定损，仍留 40000
        c, r = h.call("/tickets", {"gid": "G1", "station": "A",
                                   "take_ids": ["F1"],
                                   "take_release": {"F1": 1}})
        assert r["ticket"]["status"] == "success"
        c, bl = h.call("/deposit/bonds?fixture=F1&gid=G1", method="GET")
        bg1 = bl["bonds"][0]["id"]
        h.call("/confirm", {"gid": "G1", "method_index": 0, "use_fids": ["F1"]})
        c, r = h.call("/tickets", {"gid": "G1", "station": "A",
                                    "return_ids": ["F1"]})
        assert r["ticket"]["status"] == "success"
        # 赔款超面额 / 非法金额
        c, err = h.call("/deposit/claims",
                        {"guarantee_id": bg1, "amount_cents": 50000})
        assert c == 409 and err["error"] == "claim_amount_exceeds_face"
        c, err = h.call("/deposit/claims",
                        {"guarantee_id": bg1, "amount_cents": -1})
        assert c == 400 and err["error"] == "bad_deposit_amount"
        c, err = h.call("/deposit/claims",
                        {"guarantee_id": bg1, "amount_cents": 1.5})
        assert c == 400 and err["error"] == "bad_deposit_amount"
        # F1 再次借出给同账户的 G2 -> 新担保 BG-2；两笔留款并存
        c, r = h.call("/tickets", {"gid": "G2", "station": "A",
                                    "take_ids": ["F1"],
                                    "take_release": {"F1": 1}})
        assert r["ticket"]["status"] == "success", r
        c, bl = h.call("/deposit/bonds?fixture=F1&gid=G2", method="GET")
        bg2 = bl["bonds"][0]["id"]
        assert bg2 != bg1
        c, av = h.call("/deposit/accounts/%s" % aid, method="GET")
        a = av["account"]
        assert (a["claimed_cents"], a["retained_cents"],
                a["refundable_cents"]) == (0, 80000, 20000), a
        # 补录旧担保 BG-1 的满额赔款：只结旧笔，BG-2 的钱不动
        c, r = h.call("/deposit/claims",
                      {"guarantee_id": bg1, "amount_cents": 40000,
                       "note": "旧件定损（新借期之后补录）"})
        assert c == 200 and r["settled_now"] is True, r
        c, av = h.call("/deposit/accounts/%s" % aid, method="GET")
        a = av["account"]
        assert (a["claimed_cents"], a["retained_cents"],
                a["refundable_cents"]) == (40000, 40000, 20000), a
        b1 = next(b for b in a["bonds"] if b["id"] == bg1)
        b2 = next(b for b in a["bonds"] if b["id"] == bg2)
        assert b1["status"] == "settled" and b1["deducted_cents"] == 40000
        assert b2["status"] == "open" and b2["face_cents"] == 40000
        assert b2["claim"] is None
        # 旧笔赔款只能登记一次
        c, err = h.call("/deposit/claims",
                        {"guarantee_id": bg1, "amount_cents": 0})
        assert c == 409 and err["error"] == "claim_already_registered"
        # G2 办完归还 F1，对新笔登记零赔款 -> 新笔解除，总扣款仍只有旧笔 40000
        h.call("/confirm", {"gid": "G2", "method_index": 0, "use_fids": ["F1"]})
        c, r = h.call("/tickets", {"gid": "G2", "station": "A",
                                    "return_ids": ["F1"]})
        assert r["ticket"]["status"] == "success"
        c, r = h.call("/deposit/claims",
                      {"guarantee_id": bg2, "amount_cents": 0,
                       "note": "新件无赔"})
        assert c == 200 and r["settled_now"] is True
        c, av = h.call("/deposit/accounts/%s" % aid, method="GET")
        a = av["account"]
        assert (a["claimed_cents"], a["retained_cents"],
                a["refundable_cents"]) == (40000, 0, 60000), a
        c, cl = h.call("/deposit/claims", method="GET")
        assert [c["bond_id"] for c in cl["claims"]] == [bg1, bg2]
        print("押金：赔款唯一且不超面额；再借出后旧赔款只结旧笔、新担保独立 ✓")
    finally:
        h.stop()


def tb_stone_one():
    return [[{"name": "s1", "need": {"X": 1}, "clamp": []}]]


def test_repair_release_is_not_claim_conclusion():
    h = tb.Harness()
    try:
        h.call("/setup", {
            "stations": {"A": {"port": 1}, "B": {"port": 2}},
            "fixtures": [
                {"id": "OLD", "category": "X", "home": "A"},
                {"id": "NEW", "category": "X", "home": "B"}]})
        c, r = h.call("/deposit/accounts",
                      {"name": "换夹押金池", "amount_cents": 200000})
        aid = r["account"]["id"]
        h.call("/deposit/fixtures", {"fixtures": [
            {"id": "OLD", "amount_cents": 30000},
            {"id": "NEW", "amount_cents": 50000}]})
        h.call("/groups", {"gid": "G1", "guarantee_account": aid,
                           "steps": CLAMPED_TWO_STEP_X})
        # OLD 以拆卸步 2 取出，确认第 1 步后仍夹持
        c, r = h.call("/tickets", {"gid": "G1", "station": "A",
                                    "take_ids": ["OLD"],
                                    "take_release": {"OLD": 2}})
        assert r["ticket"]["status"] == "success"
        c, bl = h.call("/deposit/bonds?fixture=OLD", method="GET")
        bg_old = bl["bonds"][0]["id"]
        c, r = h.call("/confirm", {"gid": "G1", "method_index": 0,
                                    "use_fids": ["OLD"],
                                    "clamp_extend": [
                                        {"fixture": "OLD", "until_step": 2}]})
        assert c == 200 and r["progress"] == 1
        c, r = h.call("/faults", {"fixture": "OLD"})
        rid = r["repair_id"]
        # 换夹 OLD -> B 台 NEW：success 后旧担保核实“换下”但无定损，
        # 新担保 BG-NEW 按 50000 成立
        c, r = h.call("/swaps", {"gid": "G1", "station": "B",
                                  "old_fixture": "OLD", "new_fixture": "NEW"})
        assert c == 200 and r["ticket"]["status"] == "success", r
        sw_tid = r["ticket"]["id"]
        c, av = h.call("/deposit/accounts/%s" % aid, method="GET")
        a = av["account"]
        assert (a["claimed_cents"], a["retained_cents"]) == (0, 80000), a
        old = next(b for b in a["bonds"] if b["id"] == bg_old)
        assert old["return_verified"] is True
        assert old["return_kind"] == "swapped_out"
        assert old["return_ticket_id"] == sw_tid
        assert old["status"] == "open" and old["claim"] is None
        assert any(b["fixture"] == "NEW" and b["face_cents"] == 50000
                   and b["issue_kind"] == "swap_install" for b in a["bonds"])
        # 检修合格放行（台端 B 核实）只恢复夹具可用性，不构成定损结论
        c, r = h.call("/repairs/confirm", {"repair_id": rid, "station": "B"})
        assert c == 200 and r["repair"]["status"] == "success", r
        _, st = h.call("/state", method="GET")
        assert st["fixtures"]["OLD"]["faulty"] is False
        c, av = h.call("/deposit/accounts/%s" % aid, method="GET")
        a = av["account"]
        assert (a["claimed_cents"], a["retained_cents"]) == (0, 80000), a
        old = next(b for b in a["bonds"] if b["id"] == bg_old)
        assert old["status"] == "open" and old["claim"] is None
        # 财务随后登记零赔款（真正的定损结论）才结算旧笔
        c, r = h.call("/deposit/claims",
                      {"guarantee_id": bg_old, "amount_cents": 0})
        assert c == 200 and r["settled_now"] is True
        c, av = h.call("/deposit/accounts/%s" % aid, method="GET")
        a = av["account"]
        assert (a["claimed_cents"], a["retained_cents"],
                a["refundable_cents"]) == (0, 50000, 150000), a
        print("押金：换夹核实换下但检修放行不定损；登记零赔款后旧笔才解除 ✓")
    finally:
        h.stop()


# ---------------------------------------------------------------- 退款情景/重启/校验

def test_refund_scenario_cap_and_pending_persists_across_restart():
    h = tb.Harness()
    try:
        h.call("/setup", {
            "stations": {"A": {"port": 1}, "B": {"port": 2}},
            "fixtures": [{"id": "F1", "category": "X", "home": "A"}]})
        c, r = h.call("/deposit/accounts",
                      {"name": "断线测试池", "amount_cents": 80000})
        aid = r["account"]["id"]
        h.call("/deposit/fixtures", {"fixtures": [
            {"id": "F1", "amount_cents": 50000}]})
        h.call("/groups", {"gid": "G1", "guarantee_account": aid,
                           "steps": tb_stone_one()})
        # A 台离线：取件票挂 pending，台端无记录；出票 guard 已按两组合算
        tb.FAKE["A"].mode = "offline"
        c, r = h.call("/tickets", {"gid": "G1", "station": "A",
                                    "take_ids": ["F1"],
                                    "take_release": {"F1": 1}})
        assert r["ticket"]["status"] == "pending", r
        tid = r["ticket"]["id"]
        assert r["deposit_guard"]["safe_refundable_cents"] == 30000
        c, err = h.call("/deposit/refunds",
                        {"account_id": aid, "amount_cents": 30001})
        assert c == 409
        assert err["error"] == "deposit_refund_exceeds_safe_balance"
        assert err["safe_refundable_cents"] == 30000
        # 退到情景安全上限 30000 成功；退款后因未决取件成功将留 50000，
        # 安全可退额变为 0，再退 1 也被拒
        c, r = h.call("/deposit/refunds",
                      {"account_id": aid, "amount_cents": 30000})
        assert c == 200, r
        c, err = h.call("/deposit/refunds",
                        {"account_id": aid, "amount_cents": 1})
        assert c == 409 and err["safe_refundable_cents"] == 0
        # 重启后台：押金台账与未决票（含面额快照）都在 backend.json
        h.httpd.shutdown()
        be2 = backend.Backend(h.tmp)
        assert be2.state["deposit_accounts"][aid]["refunds"][0]["amount_cents"] == 30000
        assert be2.state["tickets"][tid]["guarantee_account"] == aid
        assert be2.state["tickets"][tid]["deposit_faces"] == {"F1": 50000}
        tb.FAKE["A"].mode = "normal"
        backend.reconcile(be2)  # 台端无记录 -> 原票补投递 -> success
        t2 = be2.state["tickets"][tid]
        assert t2["status"] == "success"
        bonds = [b for b in be2.state["deposit_bonds"].values()]
        assert len(bonds) == 1 and bonds[0]["face_cents"] == 50000
        totals = deposit_account_totals(be2.state, aid)
        assert totals["retained_cents"] == 50000
        assert totals["refundable_cents"] == 0  # 80000-30000-50000
        print("押金：未决资金约束跨重启保住，恢复后原票结清、担保按快照补建 ✓")
    finally:
        h.stop()


def deposit_account_totals(st, aid):
    import deposit as depositmod
    return depositmod.account_totals(st, aid)


def test_endpoints_validation_aliases_and_legacy_groups_unaffected():
    h = tb.Harness()
    try:
        h.call("/setup", {
            "stations": {"A": {"port": 1}, "B": {"port": 2}},
            "fixtures": [
                {"id": "PRICED", "category": "X", "home": "A"},
                {"id": "FREE", "category": "Y", "home": "A"}]})
        # 别名建账户 + 非法金额
        c, r = h.call("/guarantee/accounts", {"name": "别名账户"})
        assert c == 200 and r["account"]["id"].startswith("DA-"), r
        aid = r["account"]["id"]
        c, err = h.call("/deposit/accounts", {"amount_cents": -1})
        assert c == 400 and err["error"] == "bad_deposit_amount"
        c, err = h.call("/deposit/fund",
                        {"account_id": "DA-999", "amount_cents": 100})
        assert c == 404 and err["error"] == "unknown_deposit_account"
        c, err = h.call("/deposit/fixtures",
                        {"fixture_id": "NOPE", "amount_cents": 100})
        assert c == 404 and err["error"] == "unknown_fixture"
        c, err = h.call("/deposit/fixtures",
                        {"fixture_id": "PRICED", "amount_cents": 0})
        assert c == 400 and err["error"] == "bad_deposit_amount"
        c, err = h.call("/deposit/claims",
                        {"guarantee_id": "BG-999", "amount_cents": 0})
        assert c == 404 and err["error"] == "unknown_deposit_bond"
        # 未知账户受理组被拒
        c, err = h.call("/groups", {"gid": "G-BAD",
                                    "guarantee_account": "DA-404",
                                    "steps": tb_stone_one()})
        assert c == 404 and err["error"] == "unknown_deposit_account"
        # 担保组取无面额夹具 -> 409 且无票
        h.call("/deposit/fixtures",
               {"fixture_id": "PRICED", "amount_cents": 10000})
        c, r = h.call("/groups", {"gid": "G-GUAR", "guarantee_account": aid,
                                  "steps": [[{"name": "s",
                                              "need": {"Y": 1}, "clamp": []}]]})
        assert c == 200, r
        c, err = h.call("/tickets", {"gid": "G-GUAR", "station": "A",
                                      "take_ids": ["FREE"],
                                      "take_release": {"FREE": 1}})
        assert c == 409 and err["error"] == "deposit_face_not_set", err
        _, st = h.call("/state", method="GET")
        assert all(t["group"] != "G-GUAR" for t in st["tickets"].values())
        # 未选担保的组取无面额夹具照旧办理，不产生担保
        c, r = h.call("/groups", {"gid": "G-LEG",
                                  "steps": [[{"name": "s",
                                              "need": {"Y": 1}, "clamp": []}]]})
        assert c == 200, r
        c, r = h.call("/tickets", {"gid": "G-LEG", "station": "A",
                                    "take_ids": ["FREE"],
                                    "take_release": {"FREE": 1}})
        assert c == 200 and r["ticket"]["status"] == "success", r
        _, ds = h.call("/deposit/state", method="GET")
        assert ds["bonds"] == []
        # 查询别名与总览
        c, lst = h.call("/guarantee/accounts", method="GET")
        assert c == 200 and len(lst["accounts"]) == 1
        c, one = h.call("/deposit/accounts/%s" % aid, method="GET")
        assert c == 200 and one["account"]["id"] == aid
        c, st2 = h.call("/deposit/state", method="GET")
        assert c == 200 and st2["schema"] == 1
        c, an = h.call("/deposit/analyze",
                       {"account_id": aid})
        assert c == 200
        assert an["analysis"]["combos"]
        assert all(isinstance(x["ok"], bool)
                   for x in an["analysis"]["combos"])
        print("押金：校验/别名/查询齐全；担保组无面额拒票，未选担保组照旧 ✓")
    finally:
        h.stop()


def test_setup_deposit_face_snapshot_used_by_first_ticket():
    h = tb.Harness()
    try:
        c, r = h.call("/setup", {
            "stations": {"A": {"port": 1}, "B": {"port": 2}},
            "fixtures": [{"id": "F", "category": "X", "home": "A",
                          "deposit_cents": 12345}]})
        assert c == 200, r
        _, st = h.call("/state", method="GET")
        assert st["fixtures"]["F"]["deposit_cents"] == 12345
        c, r = h.call("/deposit/accounts", {"amount_cents": 12345})
        assert c == 200, r
        aid = r["account"]["id"]
        c, r = h.call("/groups", {"gid": "G1", "guarantee_account": aid,
                                  "steps": tb_stone_one()})
        assert c == 200, r
        c, r = h.call("/tickets", {"gid": "G1", "station": "A",
                                    "take_ids": ["F"],
                                    "take_release": {"F": 1}})
        assert c == 200 and r["ticket"]["status"] == "success", r
        c, bl = h.call("/deposit/bonds?fixture=F", method="GET")
        assert bl["bonds"][0]["face_cents"] == 12345, bl
        print("押金：/setup 可直接带面额，首笔担保按该出票快照成立 ✓")
    finally:
        h.stop()
    # 非法面额在 setup 即被拒（整份回滚）
    h2 = tb.Harness()
    try:
        c, err = h2.call("/setup", {
            "stations": {"A": {"port": 1}, "B": {"port": 2}},
            "fixtures": [{"id": "F", "category": "X", "home": "A",
                          "deposit_cents": 0}]})
        assert c == 400 and err["error"] == "bad_deposit_amount", err
        _, st = h2.call("/state", method="GET")
        assert st["initialized"] is False
        print("押金：setup 非法面额 400 且台账回滚未初始化 ✓")
    finally:
        h2.stop()


def test_swap_with_pre_registered_claim_netting():
    """换夹票与混合取还同理：旧件换下 + 新件换入是同一结果，
    先登记的旧赔款在 success 组合内与新担保净额计算（资金恰好卡在净额边界）。"""
    h = tb.Harness()
    try:
        h.call("/setup", {
            "stations": {"A": {"port": 1}, "B": {"port": 2}},
            "fixtures": [
                {"id": "OLD", "category": "X", "home": "A"},
                {"id": "NEW", "category": "X", "home": "B"}]})
        # 60000 = success 净额义务（旧赔 10000 + 新担保 50000）；
        # 若按满额叠加（旧留 30000 + 新留 50000 + 赔 10000 = 90000）会误拒
        c, r = h.call("/deposit/accounts",
                      {"name": "换夹净额池", "amount_cents": 60000})
        assert c == 200, r
        aid = r["account"]["id"]
        h.call("/deposit/fixtures", {"fixtures": [
            {"id": "OLD", "amount_cents": 30000},
            {"id": "NEW", "amount_cents": 50000}]})
        h.call("/groups", {"gid": "G1", "guarantee_account": aid,
                           "steps": CLAMPED_TWO_STEP_X})
        c, r = h.call("/tickets", {"gid": "G1", "station": "A",
                                    "take_ids": ["OLD"],
                                    "take_release": {"OLD": 2}})
        assert r["ticket"]["status"] == "success", r
        c, bl = h.call("/deposit/bonds?fixture=OLD", method="GET")
        bg_old = bl["bonds"][0]["id"]
        h.call("/confirm", {"gid": "G1", "method_index": 0,
                             "use_fids": ["OLD"],
                             "clamp_extend": [
                                 {"fixture": "OLD", "until_step": 2}]})
        h.call("/faults", {"fixture": "OLD"})
        # 换夹前先定损 10000（OLD 仍夹持、未换下）
        c, r = h.call("/deposit/claims",
                      {"guarantee_id": bg_old, "amount_cents": 10000})
        assert c == 200 and r["settled_now"] is False, r
        c, r = h.call("/swaps", {"gid": "G1", "station": "B",
                                  "old_fixture": "OLD", "new_fixture": "NEW"})
        assert c == 200 and r["ticket"]["status"] == "success", r
        sw_tid = r["ticket"]["id"]
        sm = scenario_map(r["deposit_guard"])
        assert sm["success"]["obligation_cents"] == 60000, sm
        assert sm["void"]["obligation_cents"] == 30000, sm
        c, av = h.call("/deposit/accounts/%s" % aid, method="GET")
        a = av["account"]
        assert (a["funded_cents"], a["claimed_cents"], a["retained_cents"],
                a["refundable_cents"]) == (60000, 10000, 50000, 0), a
        old = next(b for b in a["bonds"] if b["id"] == bg_old)
        new = next(b for b in a["bonds"] if b["fixture"] == "NEW")
        assert old["status"] == "settled"
        assert old["return_kind"] == "swapped_out"
        assert old["return_ticket_id"] == sw_tid
        assert old["deducted_cents"] == 10000
        assert new["status"] == "open" and new["face_cents"] == 50000
        assert new["issue_kind"] == "swap_install"
        assert new["issue_ticket_id"] == sw_tid
        print("押金：换夹票成功时旧赔 10000 扣结、旧 30000 解除，新担保 50000 "
              "成立；净额边界 60000 足额放行 ✓")
    finally:
        h.stop()


if __name__ == "__main__":
    test_mixed_ticket_success_reconciliation()
    test_mixed_ticket_void_reconciliation()
    test_insufficient_funds_rejects_before_dispatch()
    test_claim_rules_and_old_bond_money_isolation_after_relend()
    test_repair_release_is_not_claim_conclusion()
    test_swap_with_pre_registered_claim_netting()
    test_refund_scenario_cap_and_pending_persists_across_restart()
    test_endpoints_validation_aliases_and_legacy_groups_unaffected()
    test_setup_deposit_face_snapshot_used_by_first_ticket()
    print("\n全部押金担保测试通过。")
