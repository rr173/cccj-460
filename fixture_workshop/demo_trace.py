# -*- coding: utf-8 -*-
"""可追溯展品交付 · 可复跑端到端示例（python3 -I demo_trace.py）。

自动起两台模拟发放台与一个后台（随机空闲端口、临时数据目录、结束清理），
用真实 HTTP 跑通题目要求的两个关键区分：

场景一（同一夹具两个使用期的展品交付如何区分）：
  夹具 F 在登记后的第 1 使用期装到展品 E-001（G1）上，完成工序、退齐后
  库管登记实际交付给“市博物馆”；随后 F 报障、检修经后台核实合格 ->
  第 1 使用期封口、第 2 使用期开启。F 在第 2 期装到展品 E-002（G2），
  办完并交付给“青少年宫”。工坊事后才针对【第 1 使用期】发布追溯通知：
  通知只命中 E-001，分类“已交付·须追回”，并带出原交付与接收方；
  E-002 的接触全部属于第 2 期，不在该通知内。针对第 2 期的通知则只
  命中 E-002。

场景二（复检无法覆盖晚到的接触）：
  展品 E-003（G3）两道工序都用 F。第 1 步正常办完、归还后，第 2 步前
  的取用票在台端离线期挂 pending；通知发布时同时列出已证实接触与这条
  “可能装上 F”的待核实票原因。有待核实原因时复检被 409 拒绝；链路恢复、
  票结清成功后新取用接触补实。质检员对当时全部三条已证实接触登记复检
  合格、原因解除；随后第 2 步确认产生一条复检之后才出现的新工序接触：
  它不在上次复检覆盖范围内，交付被门禁 409 拦截，通知把该件重新判为
  “尚未交付·须扣留”；对晚到接触补复检后才允许交付。交付后再发同期间
  新通知，仍能查到原交付与接收方并判“须追回”（复检覆盖按通知独立）。

所有断言失败会以非零码退出；正常结束打印“全部追溯示例断言通过”。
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


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def http(method: str, url: str, body=None, expect_error=False):
    data = None
    headers = {}
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        payload = json.loads(e.read().decode("utf-8"))
        if expect_error:
            return e.code, payload
        raise AssertionError("unexpected HTTP %d on %s %s: %s"
                             % (e.code, method, url, payload))


def banner(title):
    print("\n" + "=" * 78)
    print(" " + title)
    print("=" * 78)


def step(line=""):
    print(line)


class ProcGroup:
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


def wait_ready(url, timeout=8):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            http("GET", url)
            return
        except Exception:
            time.sleep(0.15)
    raise RuntimeError("service not ready: %s" % url)


def wait_ticket(burl, tid, want="success", timeout=12):
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        _, st = http("GET", burl + "/state")
        last = st["tickets"][tid]["status"]
        if last == want:
            return st["tickets"][tid]
        time.sleep(0.2)
    raise AssertionError("ticket %s 未到 %s（最后 %s）" % (tid, want, last))


def one_step_x():
    return [[{"name": "assemble", "need": {"X": 1}, "clamp": []}]]


def two_step_x():
    return [
        [{"name": "step1", "need": {"X": 1}, "clamp": []}],
        [{"name": "step2", "need": {"X": 1}, "clamp": []}],
    ]


def start_workshop(procs: ProcGroup, work):
    bport, aport, bport_s = free_port(), free_port(), free_port()
    procs.start("station.py", "--id", "A", "--port", str(aport),
                "--data", work)
    procs.start("station.py", "--id", "B", "--port", str(bport_s),
                "--data", work)
    procs.start("backend.py", "--port", str(bport), "--data", work)
    burl = "http://127.0.0.1:%d" % bport
    wait_ready(burl + "/health")
    time.sleep(0.3)
    http("POST", burl + "/setup", {
        "stations": {"A": {"port": aport}, "B": {"port": bport_s}},
        "fixtures": [{"id": "F", "category": "X", "home": "A"}]})
    return burl, "http://127.0.0.1:%d" % aport, \
        "http://127.0.0.1:%d" % bport_s


def get_notice(burl, nid):
    _, view = http("GET", burl + "/notices/%s" % nid)
    return view


def row_of(view, gid):
    return next(r for r in view["exhibits"] if r["gid"] == gid)


# ------------------------------------------------------------- 场景一

def scenario_two_tenures(procs: ProcGroup):
    banner("场景一：同一夹具 F 在两个使用期的展品交付如何区分")
    work = tempfile.mkdtemp(prefix="fw_trace_a_")
    try:
        burl, ast, bst = start_workshop(procs, work)
        step("服务已起：后台 %s；A 台 %s；B 台 %s" % (burl, ast, bst))
        step("夹具清单仅一只 F（类别 X，登记在 A 台）；setup 自动建立使用期 TN-1。")

        # ---- 第 1 使用期：E-001 ----
        http("POST", burl + "/groups", {
            "gid": "G1", "exhibit_id": "E-2026-001",
            "exhibit_name": "铜樽（甲）", "steps": one_step_x()})
        step("\n[E-001 / G1] 第 1 使用期：从 A 台成功取用 F")
        _, tk1 = http("POST", burl + "/tickets", {
            "gid": "G1", "station": "A", "take_ids": ["F"],
            "take_release": {"F": 1}})
        t_take1 = tk1["ticket"]["id"]
        step("  POST /tickets -> %s status=%s"
             % (t_take1, tk1["ticket"]["status"]))
        _, cf1 = http("POST", burl + "/confirm", {
            "gid": "G1", "method_index": 0, "use_fids": ["F"]})
        step("  POST /confirm -> progress=%s confirm=%s 接触=%s"
             % (cf1["progress"], cf1["confirm_id"], cf1["contact_ids"]))
        _, rt1 = http("POST", burl + "/tickets", {
            "gid": "G1", "station": "A", "return_ids": ["F"]})
        step("  工序完成、F 实际退齐：归还票 %s status=%s"
             % (rt1["ticket"]["id"], rt1["ticket"]["status"]))

        step("\n[E-001] 库管登记一次实际交付，记录接收方")
        _, d1 = http("POST", burl + "/deliveries", {
            "gid": "G1", "receiver": "市博物馆展陈部 · 林展",
            "receiver_org": "市博物馆"})
        did1 = d1["delivery"]["id"]
        step("  POST /deliveries -> %s receiver=%s"
             % (did1, d1["delivery"]["receiver"]))

        # ---- 检修核实：使用期更替 ----
        _, fz = http("POST", burl + "/faults", {"fixture": "F"})
        rid = fz["repair_id"]
        _, rc = http("POST", burl + "/repairs/confirm",
                     {"repair_id": rid, "station": "A"})
        step("\nF 报障开维修单 %s；A 台按单确认检修合格 -> 后台核实：%s"
             % (rid, rc["repair"]["status"]))
        _, tns = http("GET", burl + "/tenures?fixture=F")
        for t in tns["tenures"]:
            step("  使用期 %s ordinal=%s current=%s started_by=%s "
                 "contact_count=%s exhibit_gids=%s"
                 % (t["id"], t["ordinal"], t["current"], t["started_by"],
                    t["contact_count"], t["exhibit_gids"]))
        tn1 = next(t["id"] for t in tns["tenures"] if t["ordinal"] == 1)
        tn2 = next(t["id"] for t in tns["tenures"] if t["ordinal"] == 2)
        assert not next(t for t in tns["tenures"] if t["id"] == tn1)["current"]
        assert next(t for t in tns["tenures"] if t["id"] == tn2)["current"]

        # ---- 第 2 使用期：E-002 ----
        http("POST", burl + "/groups", {
            "gid": "G2", "exhibit_id": "E-2026-002",
            "exhibit_name": "玉璧（乙）", "steps": one_step_x()})
        _, tk2 = http("POST", burl + "/tickets", {
            "gid": "G2", "station": "A", "take_ids": ["F"],
            "take_release": {"F": 1}})
        step("\n[E-002 / G2] 第 2 使用期重新借出 F：取件票 %s"
             % tk2["ticket"]["id"])
        http("POST", burl + "/confirm", {
            "gid": "G2", "method_index": 0, "use_fids": ["F"]})
        http("POST", burl + "/tickets", {
            "gid": "G2", "station": "A", "return_ids": ["F"]})
        _, d2 = http("POST", burl + "/deliveries", {
            "exhibit_id": "E-2026-002",
            "receiver": "江滨青少年宫 · 陈老师"})
        did2 = d2["delivery"]["id"]
        step("  E-002 办完并交付：%s receiver=%s（用 exhibit_id 定位）"
             % (did2, d2["delivery"]["receiver"]))

        _, cs1 = http("GET", burl + "/trace/contacts?tenure_id=%s" % tn1)
        _, cs2 = http("GET", burl + "/trace/contacts?tenure_id=%s" % tn2)
        step("\n接触归属核对：")
        for c in cs1["contacts"]:
            step("  %s F -> %s/%s kind=%s 依据=%s/%s 期=%s"
                 % (c["id"], c["gid"], c["exhibit_id"], c["kind"],
                    c["ref_type"], c["ref_id"], c["tenure_id"]))
        for c in cs2["contacts"]:
            step("  %s F -> %s/%s kind=%s 依据=%s/%s 期=%s"
                 % (c["id"], c["gid"], c["exhibit_id"], c["kind"],
                    c["ref_type"], c["ref_id"], c["tenure_id"]))
        assert {c["gid"] for c in cs1["contacts"]} == {"G1"}
        assert {c["gid"] for c in cs2["contacts"]} == {"G2"}

        # ---- 事后针对旧期 TN1 发通知 ----
        step("\n工坊发现 F 可能在上一使用期压歪展品 -> 质检员针对 %s "
             "（第 1 使用期）发布通知" % tn1)
        _, n1 = http("POST", burl + "/notices", {
            "tenure_id": tn1,
            "title": "F 第1使用期压歪风险追溯",
            "inspector": "质检科 · 周岚"})
        n1id = n1["notice"]["id"]
        v1 = get_notice(burl, n1id)
        step("  通知 %s 计数：%s" % (n1id, json.dumps(v1["counts"],
                                                     ensure_ascii=False)))
        r1 = row_of(v1, "G1")
        step("  行：%s %s（%s）" % (r1["exhibit_id"], r1["classification"],
                                   r1["classification_label"]))
        step("    原交付：%s 接收方=%s（%s）"
             % (r1["delivery"]["id"], r1["delivery"]["receiver"],
                r1["delivery"]["receiver_org"]))
        step("    接触依据：%s"
             % ", ".join("%s(%s/%s)" % (c["id"], c["kind"], c["ref_id"])
                          for c in r1["contacts"]))
        assert r1["classification"] == "recall"
        assert r1["delivery"]["id"] == did1
        assert "市博物馆" in r1["delivery"]["receiver"]
        assert {c["tenure_id"] for c in r1["contacts"]} == {tn1}
        assert all(r["gid"] != "G2" for r in v1["exhibits"])

        _, n2 = http("POST", burl + "/notices", {"tenure_id": tn2})
        v2 = get_notice(burl, n2["notice"]["id"])
        r2 = row_of(v2, "G2")
        step("\n对照：针对第 2 使用期 %s 的通知 %s 只命中 %s -> %s，"
             "接收方=%s"
             % (tn2, n2["notice"]["id"], r2["exhibit_id"],
                r2["classification"], r2["delivery"]["receiver"]))
        assert len(v2["exhibits"]) == 1 and r2["gid"] == "G2"
        assert r2["classification"] == "recall"
        assert r2["delivery"]["id"] == did2

        # 通知不改变业务状态
        _, st = http("GET", burl + "/state")
        assert st["fixtures"]["F"]["faulty"] is False
        assert st["fixtures"]["F"]["usable"] is True
        step("\n通知仅追加追溯记录：F 仍 usable=%s、维修单 %s 状态=%s，"
             "借用/故障/检修状态未变。"
             % (st["fixtures"]["F"]["usable"], rid,
                st["repairs"][rid]["status"]))
        step("\n场景一断言通过：旧期通知追回 E-001（查得到市博物馆接收方），"
             "新期 E-002 不受旧期通知影响。")
    finally:
        shutil.rmtree(work, ignore_errors=True)
        for p in list(procs.procs):
            procs.stop(p)


# ------------------------------------------------------------- 场景二

def scenario_reinspection_late(procs: ProcGroup):
    banner("场景二：复检只覆盖列明接触，晚到的接触仍须复检")
    work = tempfile.mkdtemp(prefix="fw_trace_b_")
    try:
        burl, ast, bst = start_workshop(procs, work)
        step("起服完成；展品 E-2026-003（G3 陶俑）为两道工序，每步都用 F。")
        http("POST", burl + "/groups", {
            "gid": "G3", "exhibit_id": "E-2026-003",
            "exhibit_name": "陶俑（丙）", "steps": two_step_x()})
        tn1 = http("GET", burl + "/tenures?fixture=F")[1]["tenures"][0]["id"]

        # 第 1 步正常办完并归还：留下“取用 + 工序”两条已证实接触
        _, ta = http("POST", burl + "/tickets", {
            "gid": "G3", "station": "A", "take_ids": ["F"],
            "take_release": {"F": 1}})
        http("POST", burl + "/confirm", {
            "gid": "G3", "method_index": 0, "use_fids": ["F"]})
        http("POST", burl + "/tickets", {
            "gid": "G3", "station": "A", "return_ids": ["F"]})
        step("\n第 1 步已完成并归还 F（票 %s）；现有两条 TN-%s 接触。"
             % (ta["ticket"]["id"], tn1.split("-")[1]))

        # 第 2 步前再取用：A 台离线，票挂 pending（台端没收到）
        http("POST", ast + "/mode", {"mode": "offline"})
        _, tp = http("POST", burl + "/tickets", {
            "gid": "G3", "station": "A", "take_ids": ["F"],
            "take_release": {"F": 2}})
        tid = tp["ticket"]["id"]
        step("A 台 offline 期为第 2 步出票 %s -> 后台状态 %s（delivery=%s）"
             % (tid, tp["ticket"]["status"], tp.get("delivery")))
        assert tp["ticket"]["status"] == "pending"

        # 通知发布：已有 2 条证实接触 + 1 条待核实票原因
        _, n = http("POST", burl + "/notices", {
            "tenure_id": tn1, "inspector": "质检科 · 周岚"})
        nid = n["notice"]["id"]
        v = get_notice(burl, nid)
        r = row_of(v, "G3")
        step("发布通知 %s：G3 分类=%s（%s）"
             % (nid, r["classification"], r["classification_label"]))
        step("  已证实接触依据：%s"
             % [(c["id"], c["kind"], c["ref_id"]) for c in r["contacts"]])
        step("  待核实原因（可能在该期装上 F 的未决票）：%s"
             % r["pending_ticket_ids"])
        assert r["pending_ticket_ids"] == [tid]
        assert len(r["contacts"]) == 2

        # 有待核实原因时，即便列明真实接触，复检也被拒
        existing = [c["id"] for c in r["contacts"]]
        code, err = http("POST", burl + "/reinspections", {
            "notice_id": nid, "gid": "G3", "contact_ids": existing},
            expect_error=True)
        step("  此时登记复检 -> HTTP %d %s；要求先结清 %s"
             % (code, err["error"], err.get("pending_ticket_ids")))
        assert code == 409
        assert err["error"] == "pending_reasons_must_settle_first"
        assert err["pending_ticket_ids"] == [tid]

        # 恢复链路并查回/补投递：票 success，第 2 次取用接触补实
        http("POST", ast + "/mode", {"mode": "normal"})
        http("POST", burl + "/reconcile", {})
        wait_ticket(burl, tid, "success")
        v = get_notice(burl, nid)
        r = row_of(v, "G3")
        assert r["pending_ticket_ids"] == []
        assert len(r["contacts"]) == 3
        c_take2 = next(c["id"] for c in r["contacts"]
                        if c["ref_id"] == tid and c["kind"] == "take")
        step("\n链路恢复、原票 %s 结清 success：补实取用接触 %s；"
             "待核实原因撤除，通知持续覆盖该期、新接触自动入列。"
             % (tid, c_take2))

        # 质检员对当时全部三条已证实接触登记复检合格
        covered = [c["id"] for c in r["contacts"]]
        _, ri1 = http("POST", burl + "/reinspections", {
            "notice_id": nid, "gid": "G3", "contact_ids": covered,
            "inspector": "质检员 周岚",
            "note": "首检：两次取用与第1工序接触合格"})
        ri1id = ri1["reinspection"]["id"]
        step("\n登记复检 %s，覆盖 %s -> 通知下分类=%s，剩余开放=%s"
             % (ri1id, covered, ri1["classification"],
                ri1["remaining_open_contact_ids"]))
        assert ri1["classification"] == "no_action"
        assert ri1["remaining_open_contact_ids"] == []

        # 晚到接触：复检之后才确认第 2 步
        _, cf2 = http("POST", burl + "/confirm", {
            "gid": "G3", "method_index": 0, "use_fids": ["F"]})
        late_cid = cf2["contact_ids"][0]
        step("\n★ 复检 %s 之后确认第 2 步，新增工序接触 %s"
             "（不在该次复检覆盖集内）" % (ri1id, late_cid))
        _, rt = http("POST", burl + "/tickets", {
            "gid": "G3", "station": "A", "return_ids": ["F"]})
        step("F 已归还 A 台（%s）；组工序全完成、夹具退齐、组无未决票。"
             % rt["ticket"]["id"])

        # 交付被门禁拦截
        code, err = http("POST", burl + "/deliveries", {
            "gid": "G3", "receiver": "省博物院 · 赵馆长"}, expect_error=True)
        step("\n库管登记交付 -> HTTP %d %s" % (code, err["error"]))
        step("  开放原因：%s" % json.dumps(err["reasons"],
                                           ensure_ascii=False))
        assert code == 409 and err["error"] == "trace_reasons_open"
        assert err["reasons"][0]["contact_id"] == late_cid

        v = get_notice(burl, nid)
        r = row_of(v, "G3")
        by_id = {c["id"]: c for c in r["contacts"]}
        cp1 = next(c["id"] for c in r["contacts"]
                   if c["kind"] == "process" and c["step"] == 1)
        step("通知 %s 实时重算：分类=%s；开放接触=%s"
             % (nid, r["classification"], r["open_contact_ids"]))
        step("  已覆盖接触 %s cleared=%s by=%s；晚到 %s cleared=%s"
             % (cp1, by_id[cp1]["cleared_under_notice"],
                by_id[cp1]["reinspection_id"], late_cid,
                by_id[late_cid]["cleared_under_notice"]))
        assert r["classification"] == "withhold"
        assert r["open_contact_ids"] == [late_cid]
        assert by_id[cp1]["cleared_under_notice"] is True
        assert by_id[cp1]["reinspection_id"] == ri1id
        assert by_id[late_cid]["cleared_under_notice"] is False

        # 对晚到接触补复检
        _, ri2 = http("POST", burl + "/reinspections", {
            "notice_id": nid, "gid": "G3", "contact_ids": [late_cid],
            "inspector": "质检员 周岚", "note": "第2工序晚到接触补检合格"})
        step("\n对晚到接触 %s 补登记复检 %s -> 分类=%s"
             % (late_cid, ri2["reinspection"]["id"], ri2["classification"]))
        assert ri2["classification"] == "no_action"

        # 交付成功
        _, d3 = http("POST", burl + "/deliveries", {
            "gid": "G3", "receiver": "省博物院 · 赵馆长"})
        did3 = d3["delivery"]["id"]
        step("交付成功：%s receiver=%s"
             % (did3, d3["delivery"]["receiver"]))

        # 交付后发布同期间新通知：覆盖按通知独立，四条接触在新通知下都开放
        _, n2 = http("POST", burl + "/notices", {"tenure_id": tn1})
        n2id = n2["notice"]["id"]
        v2 = get_notice(burl, n2id)
        r2 = row_of(v2, "G3")
        step("\n交付后发布新通知 %s（同一使用期）：G3 分类=%s，"
             "开放接触 %d 条；原交付 %s 接收方=%s 可查"
             % (n2id, r2["classification"], len(r2["open_contact_ids"]),
                r2["delivery"]["id"], r2["delivery"]["receiver"]))
        assert r2["classification"] == "recall"
        assert r2["delivery"]["id"] == did3
        assert len(r2["open_contact_ids"]) == 4
        # 对新通知补一次覆盖全部接触的复检 -> 无需处置
        all_cids = [c["id"] for c in r2["contacts"]]
        http("POST", burl + "/reinspections", {
            "notice_id": n2id, "gid": "G3", "contact_ids": all_cids})
        v2 = get_notice(burl, n2id)
        assert row_of(v2, "G3")["classification"] == "no_action"
        step("对新通知复检覆盖全部 %d 条接触后分类回到 no_action；"
             "前两次复检的清除只对通知 %s 生效，不自动覆盖新通知 %s。"
             % (len(all_cids), nid, n2id))

        _, ex = http("GET", burl + "/trace/exhibits/G3")
        step("\n展品档案 GET /trace/exhibits/G3：交付=%s；通知状态=%s"
             % (ex["delivery"]["id"],
                [(s["notice_id"], s["classification"])
                 for s in ex["notice_states"]]))
        assert ex["delivery"]["receiver"] == "省博物院 · 赵馆长"
        step("\n场景二断言通过：复检的解除以“通知+列明接触”为界，"
             "复检后新增的接触必须再次复检，交付门禁据此拦截与放行。")
    finally:
        shutil.rmtree(work, ignore_errors=True)
        for p in list(procs.procs):
            procs.stop(p)


def main():
    procs = ProcGroup()
    try:
        scenario_two_tenures(procs)
        scenario_reinspection_late(procs)
    finally:
        procs.cleanup()
    banner("全部追溯示例断言通过")
    print(" 场景一：同一夹具两个使用期的接触分属 TN-1/TN-2；旧期通知只追回")
    print("         已交付的 E-001 并带出接收方，新期 E-002 不受影响。")
    print(" 场景二：未决票先列为待核实原因、未结清禁复检；票成功补实接触；")
    print("         复检只覆盖当时列明的接触，复检后晚到的工序接触重新阻断")
    print("         交付，补复检后才交付；交付后新通知仍可查原交付与接收方。")


if __name__ == "__main__":
    main()
