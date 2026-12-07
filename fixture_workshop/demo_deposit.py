# -*- coding: utf-8 -*-
"""押金担保与结算 · 可复跑对账示例（python3 -I demo_deposit.py）。

起真实的两台发放台 + 一个后台（每分支独立临时目录与端口），全程只走 HTTP。
用同一套前置业务，分别核对**一张混合取还票（还 OLD + 取 NEW）**在台端
整笔 success 与整笔 void 之后的押金留款：

  账户入款 80000 分；OLD 面额 30000、NEW 面额 50000；
  G1 先取 OLD（担保 BG-OLD=30000），财务在混合票之前对 BG-OLD 登记
  8000 分最终赔款（先定损、等归还）；G1 确认第 1 步后 OLD 到可拆步。

  混合票出票前的全组合资金情景（响应 deposit_guard 原样打印）：
    - 混合票 success：旧件 OLD 同票收回 -> BG-OLD 两条件齐备，扣赔 8000、
      解除 30000 留款；新件 NEW 交出 -> 新担保 BG-NEW 留 50000；
      义务合计 8000+50000 = 58000。
    - 混合票 void：整笔未办，OLD 仍归 G1，8000 赔款未核实归还不扣，
      BG-OLD 全额 30000 留住；NEW 不出担保；义务合计 30000。

  出票时账户登记资金 80000，两个组合都足额，票才发到台端。

  混合票结清后的对账（恒等式：入款 = 已退款 + 已扣赔款 + 当前留款 + 可退款）：
    success 分支：80000 = 0 + 8000 + 50000 + 22000
    void    分支：80000 = 0 + 0    + 30000 + 50000

void 分支用“台端 A 离线 -> 混合票挂 pending（台端无记录）-> 经后台
POST /receipt 送整笔 void 回执”确定性地制造未办结果，同时演示断线期资金
约束仍在、回执只结算一次。两个分支末尾都重启后台并重新查账，证明押金台账
随 backend.json 持久化。

另演示：success 分支把 22000 可退余额退清（同 request_id 重放只入一笔），
再退 1 分被 409 拒绝；void 分支随后用一张新的归还票归还 OLD，已登记的
8000 赔款在该票成功时才扣除，重复赔款登记 409。
"""
from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
PY = sys.executable

TWO_STEP_X = [
    [{"name": "assemble", "need": {"X": 1}, "clamp": []}],
    [{"name": "finish", "need": {"X": 1}, "clamp": []}],
]


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def http(method, url, body=None, expect_error=False):
    data = None
    headers = {}
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        payload = json.loads(e.read().decode("utf-8"))
        if expect_error:
            return e.code, payload
        raise AssertionError("unexpected HTTP %d on %s: %s"
                             % (e.code, url, payload))


def wait_ready(url, timeout=10):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            http("GET", url)
            return
        except Exception:
            time.sleep(0.15)
    raise RuntimeError("service not ready: %s" % url)


def banner(title):
    print("\n" + "=" * 78)
    print(" " + title)
    print("=" * 78)


def yuan(cents) -> str:
    return "¥%.2f（%d 分）" % (cents / 100.0, cents)


class Processes:
    def __init__(self):
        self.procs = []

    def start(self, script, *args):
        p = subprocess.Popen([PY, "-I", os.path.join(HERE, script), *args],
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                             text=True)
        self.procs.append(p)
        return p

    def stop(self, p):
        if p.poll() is None:
            p.terminate()
            try:
                p.wait(timeout=5)
            except subprocess.TimeoutExpired:
                p.kill()
                p.wait(timeout=5)
        if p in self.procs:
            self.procs.remove(p)

    def cleanup(self):
        for p in list(self.procs):
            if p.poll() is None:
                p.terminate()
        for p in list(self.procs):
            try:
                p.wait(timeout=5)
            except subprocess.TimeoutExpired:
                p.kill()


def start_stack(procs, work, bport, aport, bstation_port):
    procs.start("station.py", "--id", "A", "--port", str(aport), "--data", work)
    procs.start("station.py", "--id", "B", "--port", str(bstation_port),
                "--data", work)
    be = procs.start("backend.py", "--port", str(bport), "--data", work)
    burl = "http://127.0.0.1:%d" % bport
    wait_ready(burl + "/health")
    time.sleep(0.3)
    return be, burl, "http://127.0.0.1:%d" % aport, \
        "http://127.0.0.1:%d" % bstation_port


def print_account_recon(burl, aid, title):
    _, av = http("GET", "%s/deposit/accounts/%s" % (burl, aid))
    a = av["account"]
    print("\n-- 对账视图：%s" % title)
    print("   账户 %s（%s）" % (a["id"], a.get("name")))
    print("   入款 funded        : %10s" % yuan(a["funded_cents"]))
    print("   已退款 refunded     : %10s" % yuan(a["refunded_cents"]))
    print("   已扣赔款 claimed    : %10s" % yuan(a["claimed_cents"]))
    print("   当前留款 retained   : %10s（%d 笔未结担保）"
          % (yuan(a["retained_cents"]), a["open_bond_count"]))
    print("   当前可退款 refundable: %9s" % yuan(a["refundable_cents"]))
    assert a["funded_cents"] == (a["refunded_cents"] + a["claimed_cents"]
                                 + a["retained_cents"]
                                 + a["refundable_cents"]), "资金恒等式不平"
    for b in a["bonds"]:
        claim = ("赔款 %s" % yuan(b["claim"]["amount_cents"])
                 if b.get("claim") else "无定损结论")
        ret = ("已核实%s（票 %s）"
               % ("归还" if b["return_kind"] == "returned" else "换下",
                  b["return_ticket_id"])
               if b["return_verified"] else "原件未核实归还/换下")
        print("   担保 %s 夹具 %-4s 面额 %-9s 状态 %-7s | %s | %s | 出票 %s"
              % (b["id"], b["fixture"], yuan(b["face_cents"]), b["status"],
                 claim, ret, b["issue_ticket_id"]))
    return a


def prepare_common(burl, aport, bstation_port):
    """setup -> 建账户入款 80000 -> 设面额 -> 受理 G1 -> 取 OLD ->
    对 OLD 担保登记 8000 赔款 -> 确认第 1 步。返回 aid, bg_old。"""
    http("POST", burl + "/setup", {
        "stations": {"A": {"port": aport}, "B": {"port": bstation_port}},
        "fixtures": [
            {"id": "OLD", "category": "X", "home": "A"},
            {"id": "NEW", "category": "X", "home": "A"}]})
    _, ac = http("POST", burl + "/deposit/accounts", {
        "name": "社区模型工坊 · 赞助方夹具押金池",
        "sponsor": "赞助方（本地台账模拟）",
        "amount_cents": 80000,
        "note": "混合票对账示例本金"})
    aid = ac["account"]["id"]
    http("POST", burl + "/deposit/fixtures", {"fixtures": [
        {"id": "OLD", "amount_cents": 30000, "note": "旧件面额"},
        {"id": "NEW", "amount_cents": 50000, "note": "新件面额"}]})
    code, gr = http("POST", burl + "/groups", {
        "gid": "G1", "guarantee_account": aid, "steps": TWO_STEP_X})
    assert code == 200 and gr["guarantee_account"] == aid, gr
    _, tk = http("POST", burl + "/tickets", {
        "gid": "G1", "station": "A", "take_ids": ["OLD"],
        "take_release": {"OLD": 1}, "request_id": "demo-take-old"})
    assert tk["ticket"]["status"] == "success", tk
    _, bl = http("GET", burl + "/deposit/bonds?fixture=OLD")
    bg_old = bl["bonds"][0]["id"]
    _, cl = http("POST", burl + "/deposit/claims", {
        "guarantee_id": bg_old, "amount_cents": 8000,
        "note": "OLD 表面压伤，先定损 8000 分，等待归还核实"})
    assert cl["settled_now"] is False, cl  # 归还未核实，赔款不扣、留款不解
    _, cf = http("POST", burl + "/confirm", {
        "gid": "G1", "method_index": 0, "use_fids": ["OLD"]})
    assert cf["progress"] == 1, cf
    return aid, bg_old


def print_guard(guard, mid):
    print("\n-- 混合票 %s 出票前的全组合资金情景（整数分）" % mid)
    for s in guard["scenarios"]:
        outcome = list(s["outcomes"].values())[0]
        print("   混合票=%-7s -> 应扣赔款 %6d + 仍留担保 %6d = 义务 %6d；"
              "该组合后可退款 %6d（%s）"
              % (outcome, s["claims_due_cents"], s["retained_cents"],
                 s["obligation_cents"], s["projected_refundable_cents"],
                 "足额" if s["ok"] else "不足"))
    print("   最坏组合义务 = %d；情景安全可退额 = %d（账户登记资金 80000）"
          % (guard["worst_obligation_cents"],
             guard["safe_refundable_cents"]))
    assert guard["scenarios"][0]["obligation_cents"] == 58000
    assert guard["scenarios"][1]["obligation_cents"] == 30000


def branch_success(procs: Processes):
    banner("分支一：混合取还票整笔 SUCCESS —— 旧赔抵用、新担保成立后的留款")
    work = tempfile.mkdtemp(prefix="fw_deposit_ok_")
    bport, aport, bport_s = free_port(), free_port(), free_port()
    be, burl, ast, _bst = start_stack(procs, work, bport, aport, bport_s)
    try:
        aid, bg_old = prepare_common(burl, aport, bport_s)
        body = {"gid": "G1", "station": "A",
                "return_ids": ["OLD"], "take_ids": ["NEW"],
                "take_release": {"NEW": 2}, "request_id": "demo-mix-ok"}
        code, r = http("POST", burl + "/tickets", body)
        assert code == 200 and r["ticket"]["status"] == "success", r
        mid = r["ticket"]["id"]
        print_guard(r["deposit_guard"], mid)
        # 同一 request_id 重送：仍指向首次业务，同一票号、不重复建担保
        _, replay = http("POST", burl + "/tickets", body)
        assert replay["ticket"]["id"] == mid
        print("\n-- 同 request_id 重送 -> 同一票据号 %s（首次办理的业务）" % mid)

        a = print_account_recon(burl, aid, "混合票 success 结清后即刻")
        assert (a["funded_cents"], a["refunded_cents"], a["claimed_cents"],
                a["retained_cents"], a["refundable_cents"]) == (
            80000, 0, 8000, 50000, 22000), a
        old = next(b for b in a["bonds"] if b["id"] == bg_old)
        new = next(b for b in a["bonds"] if b["fixture"] == "NEW")
        assert old["status"] == "settled" and old["deducted_cents"] == 8000
        assert old["return_ticket_id"] == mid
        assert new["status"] == "open" and new["face_cents"] == 50000
        assert new["issue_ticket_id"] == mid

        print("\n-- 继续办完 G1 第 2 步并用新票归还 NEW（归还已核实但无定损结论，"
              "50000 留款照旧）")
        _, cf = http("POST", burl + "/confirm", {
            "gid": "G1", "method_index": 0, "use_fids": ["NEW"]})
        assert cf["progress"] == 2
        _, rt = http("POST", burl + "/tickets", {
            "gid": "G1", "station": "A", "return_ids": ["NEW"]})
        assert rt["ticket"]["status"] == "success"
        a = print_account_recon(burl, aid, "NEW 也归还后（未定损）")
        assert (a["claimed_cents"], a["retained_cents"],
                a["refundable_cents"]) == (8000, 50000, 22000)

        print("\n-- 财务退还全部可退余额 22000（带 request_id；重放只入一笔）")
        rf_body = {"account_id": aid, "amount_cents": 22000,
                   "note": "赞助方本次可退余额", "request_id": "demo-rf-ok"}
        _, rf = http("POST", burl + "/deposit/refunds", rf_body)
        rf_id = rf["refund"]["id"]
        _, rf2 = http("POST", burl + "/deposit/refunds", dict(rf_body))
        assert rf2["refund"]["id"] == rf_id
        code, err = http("POST", burl + "/deposit/refunds",
                        {"account_id": aid, "amount_cents": 1},
                        expect_error=True)
        assert code == 409 and err["error"] == "deposit_refund_exceeds_safe_balance"
        print("   退款 %s 落账；同号重放仍为 %s；再退 1 分 -> HTTP 409 %s"
              % (rf_id, rf_id, err["error"]))

        print("\n-- 重启后台（同数据目录、同端口）后重新查账")
        procs.stop(be)
        be = procs.start("backend.py", "--port", str(bport), "--data", work)
        wait_ready(burl + "/health")
        time.sleep(0.2)
        a = print_account_recon(burl, aid, "后台重启后")
        assert a["refunded_cents"] == 22000 and a["refundable_cents"] == 0
        assert a["claimed_cents"] == 8000 and a["retained_cents"] == 50000
        print("   押金台账与逐笔担保（出票/实还/定损）重启后原样可查 ✓")
    finally:
        procs.stop(be)
        shutil.rmtree(work, ignore_errors=True)


def branch_void(procs: Processes):
    banner("分支二：混合取还票整笔 VOID —— 票未办旧担保照旧全额留住")
    work = tempfile.mkdtemp(prefix="fw_dep_void_")
    bport, aport, bport_s = free_port(), free_port(), free_port()
    be, burl, ast, _bst = start_stack(procs, work, bport, aport, bport_s)
    try:
        aid, bg_old = prepare_common(burl, aport, bport_s)

        print("\n-- 把 A 台切到 offline：混合票投递失败、后台持 pending，"
              "台端并无该票记录")
        http("POST", ast + "/mode", {"mode": "offline"})
        body = {"gid": "G1", "station": "A",
                "return_ids": ["OLD"], "take_ids": ["NEW"],
                "take_release": {"NEW": 2}, "request_id": "demo-mix-void"}
        code, r = http("POST", burl + "/tickets", body)
        assert code == 200 and r["ticket"]["status"] == "pending", r
        mid = r["ticket"]["id"]
        print_guard(r["deposit_guard"], mid)
        _, av = http("GET", "%s/deposit/accounts/%s" % (burl, aid))
        assert av["account"]["pending_ticket_ids"] == [mid]
        print("   未决期间账户情景安全可退额 = %d 分（= 80000 − 最坏义务 58000）"
              % av["account"]["safe_refundable_cents"])

        print("\n-- 经后台回执入口送达台端整笔 void 结论（断线恢复后的迟到回执）")
        _, rc = http("POST", burl + "/receipt", {"ticket_id": mid, "receipt": {
            "ticket_id": mid, "station": "A", "decision": "void",
            "reason": {"demo": "station whole-ticket void"}, "seq": 1}})
        assert rc["settled"] == "void", rc
        _, replay = http("POST", burl + "/receipt", {"ticket_id": mid, "receipt": {
            "ticket_id": mid, "station": "A", "decision": "void",
            "reason": {}, "seq": 2}})
        assert replay.get("replayed") is True
        print("   %s 结清为 void；相同回执重放 -> replayed=True（只结算一次）" % mid)
        http("POST", ast + "/mode", {"mode": "normal"})

        a = print_account_recon(burl, aid, "混合票 void 结清后即刻")
        assert (a["funded_cents"], a["refunded_cents"], a["claimed_cents"],
                a["retained_cents"], a["refundable_cents"]) == (
            80000, 0, 0, 30000, 50000), a
        old = next(b for b in a["bonds"] if b["id"] == bg_old)
        assert old["status"] == "open" and old["return_verified"] is False
        assert old["claim"]["amount_cents"] == 8000
        assert all(b["fixture"] != "NEW" for b in a["bonds"])

        print("\n-- 票未办旧担保照旧：G1 改用仍在手里的 OLD 完成第 2 步，"
              "并凭一张**新的归还票**实还 OLD")
        _, cf = http("POST", burl + "/confirm", {
            "gid": "G1", "method_index": 0, "use_fids": ["OLD"]})
        assert cf["progress"] == 2
        _, rt = http("POST", burl + "/tickets", {
            "gid": "G1", "station": "A", "return_ids": ["OLD"],
            "request_id": "demo-return-old-after-void"})
        assert rt["ticket"]["status"] == "success", rt
        ret_tid = rt["ticket"]["id"]
        assert ret_tid != mid
        a = print_account_recon(burl, aid, "OLD 经新票归还、旧赔款随即结算")
        assert (a["claimed_cents"], a["retained_cents"],
                a["refundable_cents"]) == (8000, 0, 72000), a
        old = next(b for b in a["bonds"] if b["id"] == bg_old)
        assert old["status"] == "settled"
        assert old["return_ticket_id"] == ret_tid
        code, err = http("POST", burl + "/deposit/claims", {
            "guarantee_id": bg_old, "amount_cents": 0}, expect_error=True)
        assert code == 409 and err["error"] == "claim_already_registered"
        print("   旧担保 %s 由新票 %s 核实归还后扣除 8000；重复赔款登记 -> 409 %s"
              % (bg_old, ret_tid, err["error"]))

        print("\n-- 重启后台后查账（void 分支持久化）")
        procs.stop(be)
        be = procs.start("backend.py", "--port", str(bport), "--data", work)
        wait_ready(burl + "/health")
        time.sleep(0.2)
        a = print_account_recon(burl, aid, "后台重启后")
        assert (a["claimed_cents"], a["retained_cents"],
                a["refundable_cents"]) == (8000, 0, 72000)
        print("   两分支留款对比已由断言锁定，台账重启后一致 ✓")
    finally:
        procs.stop(be)
        shutil.rmtree(work, ignore_errors=True)


def main():
    procs = Processes()
    try:
        branch_success(procs)
        branch_void(procs)
    finally:
        procs.cleanup()
    banner("全部对账断言通过")
    print("  混合取还票 SUCCESS 后：入款 80000 = 已退 0 + 已扣赔 8000 + 留款 50000 + 可退 22000")
    print("  混合取还票 VOID    后：入款 80000 = 已退 0 + 已扣赔 0    + 留款 30000 + 可退 50000")
    print("  出票/退款前均按全部未决票 success/void 组合算足义务；资金不足的票不投递台端。")


if __name__ == "__main__":
    main()
