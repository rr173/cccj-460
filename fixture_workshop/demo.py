# -*- coding: utf-8 -*-
"""可复跑示例。

场景一（互相等夹具）：
  两台；类别 X 两只（X1 在 A、X2 在 B），类别 Y 一只（Y1 在 B）。
  两组各两道工序，每步都要同时用到 X、Y 各一只，且第 1 步的做法要求两只
  一直夹到第 2 步完成（未完成第 1 步前谁也退不出手里的夹具）。
  G1 先从 A 台借走 X1，G2 从 B 台借走 Y1，两组各持一只、谁也凑不齐第 1 步。
  此时 G1 申请再借 B 台柜上的 X2：单看这张票，X2 确在 B 台、未被任何未决票
  占用，票本身毫无冲突；但它一旦成功，柜上空空：G1 持两只 X 缺 Y，G2 持 Y
  缺 X，所有夹具都夹着退不掉，也没有任何柜存可取，两组永久互相等待。
  后台在出票前把这张新票的 success/void 两种结果都计入，success 组合下
  规划无解，于是拒绝并在 409 中说明失败的现场结果与等待关系；void 组合下
  仍有解（G2 取 X2 先做完再释放），这也是随后演示的正常办完路径。

场景二（另一台未决票回包丢失）：
  开启 B 台 drop_reply：台端照常把票执行落盘，但回包丢失，后台挂 pending。
  演示 ① 守护查回自动结清；② 后台重启后凭原票号向台端查回；
  ③ 台端离线时出票保持 pending、恢复后自动结清；
  ④ 同票重送查回首次结果、旧回执晚到不能改写既成结果；⑤ 写请求幂等。

运行：python3 -I demo.py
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
        raise AssertionError("unexpected HTTP %d: %s" % (e.code, payload))


def banner(title):
    print("\n" + "=" * 72)
    print(" " + title)
    print("=" * 72)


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
            p.wait(timeout=5)
        self.procs.remove(p)

    def cleanup(self):
        for p in list(self.procs):
            if p.poll() is None:
                p.terminate()
        for p in list(self.procs):
            p.wait(timeout=5)


def wait_ready(url, timeout=8):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            http("GET", url)
            return
        except Exception:
            time.sleep(0.15)
    raise RuntimeError("service not ready: %s" % url)


def wait_ticket(burl, tid, want, timeout=12):
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        _, st = http("GET", burl + "/state")
        last = st["tickets"][tid]["status"]
        if last == want:
            return st["tickets"][tid]
        time.sleep(0.2)
    raise AssertionError("ticket %s 未在时限内变为 %s（最后状态 %s）"
                         % (tid, want, last))


def steps_xy():
    """两道工序：每步需 X、Y 各一只；第 1 步两只都夹到第 2 步完成。"""
    return [
        [{"name": "assemble", "need": {"X": 1, "Y": 1},
          "clamp": [{"category": "X", "qty": 1, "until_step": 2},
                    {"category": "Y", "qty": 1, "until_step": 2}]}],
        [{"name": "finish", "need": {"X": 1, "Y": 1}, "clamp": []}],
    ]


def steps_c():
    return [
        [{"name": "step1", "need": {"C": 1}, "clamp": []}],
        [{"name": "step2", "need": {"C": 1}, "clamp": []}],
    ]


# ---------------------------------------------------------------- 场景一

def scenario_one(procs: Processes):
    banner("场景一：单票无冲突却会让两组互相等夹具 -> 出票被拒")
    work = tempfile.mkdtemp(prefix="fw_demo1_")
    bport, aport, bstation_port = free_port(), free_port(), free_port()
    procs.start("station.py", "--id", "A", "--port", str(aport),
                "--data", work)
    procs.start("station.py", "--id", "B", "--port", str(bstation_port),
                "--data", work)
    procs.start("backend.py", "--port", str(bport), "--data", work)
    burl = "http://127.0.0.1:%d" % bport
    wait_ready(burl + "/health")
    time.sleep(0.3)

    http("POST", burl + "/setup", {
        "stations": {"A": {"port": aport}, "B": {"port": bstation_port}},
        "fixtures": [
            {"id": "X1", "category": "X", "home": "A"},
            {"id": "X2", "category": "X", "home": "B"},
            {"id": "Y1", "category": "Y", "home": "B"},
        ]})
    http("POST", burl + "/groups", {"gid": "G1", "steps": steps_xy()})
    http("POST", burl + "/groups", {"gid": "G2", "steps": steps_xy()})

    print("\n-- G1 从 A 台取 X1；G2 从 B 台取 Y1（各自只拿到一种类别）")
    _, r1 = http("POST", burl + "/tickets", {
        "gid": "G1", "station": "A", "take_ids": ["X1"],
        "take_release": {"X1": 1}})
    _, r2 = http("POST", burl + "/tickets", {
        "gid": "G2", "station": "B", "take_ids": ["Y1"],
        "take_release": {"Y1": 1}})
    t1, t2 = r1["ticket"]["id"], r2["ticket"]["id"]
    print("   票据", t1, "->", r1["ticket"]["status"], "|",
          t2, "->", r2["ticket"]["status"])
    assert r1["ticket"]["status"] == "success"
    assert r2["ticket"]["status"] == "success"

    print("\n-- G1 再申请取 B 台柜上的 X2：票据本身无任何冲突")
    code, err = http("POST", burl + "/tickets", {
        "gid": "G1", "station": "B", "take_ids": ["X2"],
        "take_release": {"X2": 1}}, expect_error=True)
    assert code == 409, err
    print("   后台拒绝：HTTP 409", err["error"])
    print("   失败的现场结果组合:",
          json.dumps(err["failing_outcomes"], ensure_ascii=False))
    wa = err["wait_analysis"]
    print("   被卡住的组:", wa["blocked_groups"])
    for w in wa["waits"]:
        holders = ", ".join("%s 持 %s(可拆=%s)"
                            % (h["group"], h["fixture"], h["removable"])
                            for h in w["held_by_groups"])
        print("   - 组 %s 缺类别 %s ×%d；柜上余量 %d；持有方：%s"
              % (w["group"], w["category"], w["short"],
                 len(w["at_stations"]), holders or "无"))
    _, st = http("GET", burl + "/state")
    assert all(t["id"] != "T-3" for t in st["tickets"].values()), "被拒票不得落账"
    print("   被拒票据未生成，台账保持原状（余量计数从未参与决策）")

    print("\n-- 正常路径：改由 G2 取 X2（void 组合下的可行顺序）")
    _, tk = http("POST", burl + "/tickets", {
        "gid": "G2", "station": "B", "take_ids": ["X2"],
        "take_release": {"X2": 1}})
    assert tk["ticket"]["status"] == "success"
    print("   G2 持有 Y1、X2，确认第 1 步（两只按做法夹到第 2 步）")
    http("POST", burl + "/confirm", {
        "gid": "G2", "method_index": 0, "use_fids": ["X2", "Y1"],
        "clamp_extend": [{"fixture": "X2", "until_step": 2},
                         {"fixture": "Y1", "until_step": 2}]})
    print("   G2 确认第 2 步，夹具到步可拆，整笔还回 B 台")
    http("POST", burl + "/confirm", {
        "gid": "G2", "method_index": 0, "use_fids": ["X2", "Y1"],
        "clamp_extend": []})
    _, rr = http("POST", burl + "/tickets", {
        "gid": "G2", "station": "B", "return_ids": ["X2", "Y1"]})
    assert rr["ticket"]["status"] == "success"

    print("-- G1 取 Y1，与手持的 X1 配套做完两道工序并归还")
    _, ty = http("POST", burl + "/tickets", {
        "gid": "G1", "station": "B", "take_ids": ["Y1"],
        "take_release": {"Y1": 1}})
    assert ty["ticket"]["status"] == "success"
    http("POST", burl + "/confirm", {
        "gid": "G1", "method_index": 0, "use_fids": ["X1", "Y1"],
        "clamp_extend": [{"fixture": "X1", "until_step": 2},
                         {"fixture": "Y1", "until_step": 2}]})
    http("POST", burl + "/confirm", {
        "gid": "G1", "method_index": 0, "use_fids": ["X1", "Y1"],
        "clamp_extend": []})
    http("POST", burl + "/tickets", {
        "gid": "G1", "station": "A", "return_ids": ["X1"]})
    http("POST", burl + "/tickets", {
        "gid": "G1", "station": "B", "return_ids": ["Y1"]})

    _, st = http("GET", burl + "/state")
    assert all(v["status"] == "done" for v in st["groups"].values())
    assert all(v["location"][0] == "station"
               for v in st["fixtures"].values())
    print("   最终：两组均 done；X1 在 A，X2/Y1 在 B，全部归还完毕")

    print("\n-- /plan 演示：给定一种未决票结果时可如何办完（当前无未决票）")
    _, plan = http("POST", burl + "/plan", {})
    print("   feasible =", plan["feasible"],
          "（已全部办完，动作序列", plan["actions"], "）")

    shutil.rmtree(work, ignore_errors=True)
    for p in list(procs.procs):
        procs.stop(p)


# ---------------------------------------------------------------- 场景二

def _replay_body(ticket_view: dict) -> dict:
    return {"id": ticket_view["id"], "group": ticket_view["group"],
            "station": ticket_view["station"],
            "take_ids": ticket_view["take_ids"],
            "return_ids": ticket_view["return_ids"],
            "take_release": ticket_view["take_release"]}


def scenario_two(procs: Processes):
    banner("场景二：另一台未决票回包丢失后的查回与继续办理")
    work = tempfile.mkdtemp(prefix="fw_demo2_")
    aport_p, bport_p, backend_port = free_port(), free_port(), free_port()

    def start_all():
        procs.start("station.py", "--id", "A", "--port", str(aport_p),
                    "--data", work)
        procs.start("station.py", "--id", "B", "--port", str(bport_p),
                    "--data", work)
        be = procs.start("backend.py", "--port", str(backend_port),
                         "--data", work)
        wait_ready("http://127.0.0.1:%d/health" % backend_port)
        time.sleep(0.3)
        return be

    be = start_all()
    burl = "http://127.0.0.1:%d" % backend_port
    ast = "http://127.0.0.1:%d" % aport_p
    bst = "http://127.0.0.1:%d" % bport_p

    http("POST", burl + "/setup", {
        "stations": {"A": {"port": aport_p}, "B": {"port": bport_p}},
        "fixtures": [
            {"id": "F1", "category": "C", "home": "A"},
            {"id": "F2", "category": "C", "home": "A"},
            {"id": "F3", "category": "C", "home": "B"},
            {"id": "F4", "category": "C", "home": "B"},
        ]})
    http("POST", burl + "/groups", {"gid": "G1", "steps": steps_c()})
    http("POST", burl + "/groups", {"gid": "G2", "steps": steps_c()})

    print("\n-- (1) B 台切到 drop_reply：执行落盘但丢失回包")
    http("POST", bst + "/mode", {"mode": "drop_reply"})
    _, r = http("POST", burl + "/tickets", {
        "gid": "G1", "station": "B", "take_ids": ["F3"],
        "take_release": {"F3": 1}})
    tid = r["ticket"]["id"]
    print("   后台出票", tid, "投递返回:", r.get("delivery"),
          "-> 台账状态", r["ticket"]["status"])
    assert r["ticket"]["status"] == "pending"
    code, rec = http("GET", bst + "/tickets/%s" % tid)
    print("   直接查 B 台：台端其实已决定", rec["decision"])
    assert rec["decision"] == "success"

    print("-- 守护线程持原票号自动查回（约 1 秒一轮）")
    settled = wait_ticket(burl, tid, "success")
    print("   后台结清:", settled["status"],
          "| F3 已记入 G1 持有")
    http("POST", burl + "/confirm", {
        "gid": "G1", "method_index": 0, "use_fids": ["F3"],
        "clamp_extend": []})
    print("   G1 凭 F3 确认第 1 步完成，F3 到步可拆")

    print("\n-- (2) 重启后台：重启前再造一张丢回包的票，重启后查回")
    _, r2b = http("POST", burl + "/tickets", {
        "gid": "G2", "station": "B", "take_ids": ["F4"],
        "take_release": {"F4": 1}})
    tid2 = r2b["ticket"]["id"]
    assert r2b["ticket"]["status"] == "pending"
    procs.stop(be)
    be = start_all()
    settled2 = wait_ticket(burl, tid2, "success")
    print("   重启后票", tid2, "凭原票号自动查回并结清:", settled2["status"])
    http("POST", burl + "/confirm", {
        "gid": "G2", "method_index": 0, "use_fids": ["F4"],
        "clamp_extend": []})

    print("\n-- (3) B 台完全离线：新票保持 pending，恢复后自动结清")
    http("POST", bst + "/mode", {"mode": "offline"})
    _, r3 = http("POST", burl + "/tickets", {
        "gid": "G1", "station": "B", "return_ids": ["F3"]})
    tid3 = r3["ticket"]["id"]
    print("   离线期出票", tid3, "->", r3["ticket"]["status"],
          "（delivery =", r3.get("delivery"), "）")
    assert r3["ticket"]["status"] == "pending"
    http("POST", bst + "/mode", {"mode": "normal"})
    settled3 = wait_ticket(burl, tid3, "success")
    print("   链路恢复后结清:", settled3["status"])

    print("\n-- (4) 同票重送与旧回执晚到的幂等/冲突处理")
    code, rep = http("POST", bst + "/tickets", _replay_body(settled3))
    print("   台端同票重送 ->", rep["decision"], "seq =", rep["seq"],
          "（与首次回执相同）")
    assert rep["decision"] == "success"
    _, rr = http("POST", burl + "/receipt", {
        "ticket_id": tid3,
        "receipt": {"ticket_id": tid3, "station": "B",
                    "decision": "success", "reason": {}, "seq": 999}})
    print("   后台重收成功回执 ->", rr)
    assert rr.get("replayed")
    code, conflict = http("POST", burl + "/receipt", {
        "ticket_id": tid3,
        "receipt": {"ticket_id": tid3, "station": "B",
                    "decision": "void", "reason": {}, "seq": 998}},
        expect_error=True)
    print("   矛盾回执试图改判 void -> HTTP", code, conflict["error"])
    assert code == 409
    _, st = http("GET", burl + "/state")
    assert st["tickets"][tid3]["status"] == "success"

    print("\n-- (5) 写请求幂等：同一 request_id 重送查回首次结果，改报文 409")
    body = {"gid": "G1", "station": "A", "take_ids": ["F1"],
            "take_release": {"F1": 2}, "request_id": "req-777"}
    _, ok1 = http("POST", burl + "/tickets", body)
    _, ok2 = http("POST", burl + "/tickets", body)
    assert ok1["ticket"]["id"] == ok2["ticket"]["id"]
    print("   重送同报文 -> 同一票据号", ok1["ticket"]["id"])
    code, dup = http("POST", burl + "/tickets",
                     dict(body, take_ids=["F2"]), expect_error=True)
    print("   同 request_id 不同报文 -> HTTP", code, dup["error"])
    assert code == 409

    _, st = http("GET", burl + "/state")
    print("\n当前台账：G1 持", st["groups"]["G1"]["holds"],
          "G2 持", st["groups"]["G2"]["holds"],
          "未决票", [t["id"] for t in st["pending_tickets"]])
    assert not st["pending_tickets"]

    shutil.rmtree(work, ignore_errors=True)
    for p in list(procs.procs):
        procs.stop(p)


def main():
    procs = Processes()
    try:
        scenario_one(procs)
        scenario_two(procs)
    finally:
        procs.cleanup()
    banner("全部断言通过")
    print(" 场景一：互相等夹具的出票在准入判定中被拒，正常路径可全部办完归还。")
    print(" 场景二：丢回包/离线/重启均凭原票号查回；重送幂等、矛盾回执不改判。")


if __name__ == "__main__":
    main()
