# -*- coding: utf-8 -*-
"""模拟发放台（两台各自独立运行、独立持久化）。

职责：
- 凭整笔票据当场决定“成功(success)”或“整笔未办(void)”，绝不拆开执行；
- 成功则把 take 编号从柜上移除、把 return 编号收入柜上；
- 换夹票（kind=swap）成功后把替换件留在原组、把故障旧件收进本台隔离区，
  隔离区不属于可用柜存，只有经本台后续检修合格才会离开；
- 检修合格凭维修单原地记录（POST /repairs），同一维修单只给一个持久结果；
- 决定落盘后即可在完全离线的情况下，凭票据号或维修单号被后台重新查回；
- 同票重送返回同一回执；后来送达的旧回执在后台侧不会改变既成结果。

链路模式（仅用于演示，POST /mode 切换）：
  normal     正常受理并回包
  offline    拒绝新票/新维修单（HTTP 503），模拟断链；已落盘的仍可查
  drop_reply 照常受理并落盘，但对“新的”请求丢弃回包（HTTP 503），
             模拟台端已执行而回包丢失；查票/查维修单接口不受影响
"""
from __future__ import annotations

import argparse
import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class StationState:
    def __init__(self, data_dir: str, station_id: str, initial_cabinet: list[str]):
        self.path = os.path.join(data_dir, "station_%s.json" % station_id)
        self.lock = threading.RLock()
        self.station_id = station_id
        self.mode = "normal"
        self.cabinet = set(initial_cabinet)
        self.isolation: set[str] = set()
        self.tickets: dict[str, dict] = {}
        self.repairs: dict[str, dict] = {}
        self.isolations: dict[str, dict] = {}
        self.seq = 0
        if os.path.exists(self.path):
            with open(self.path, "r", encoding="utf-8") as f:
                data = json.load(f)
            self.mode = data["mode"]
            self.cabinet = set(data["cabinet"])
            self.isolation = set(data.get("isolation", []))
            self.tickets = data["tickets"]
            self.repairs = data.get("repairs", {})
            self.isolations = data.get("isolations", {})
            self.seq = data["seq"]

    def save(self):
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"station": self.station_id, "mode": self.mode,
                       "cabinet": sorted(self.cabinet),
                       "isolation": sorted(self.isolation),
                       "tickets": self.tickets, "repairs": self.repairs,
                       "isolations": self.isolations,
                       "seq": self.seq}, f, ensure_ascii=False, indent=1)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.path)

    def sync_cabinet(self, fixture_ids: list[str]) -> dict:
        """后台 /setup 时推送本台初始柜存。仅在尚无票据/维修记录时允许，
        避免与已发生的交接历史相矛盾。"""
        if self.tickets or self.repairs or self.isolations:
            raise ValueError("cabinet_locked_after_tickets")
        self.cabinet = set(fixture_ids)
        self.save()
        return {"station": self.station_id,
                "cabinet": sorted(self.cabinet)}

    def decide(self, ticket: dict) -> dict:
        """对票据做整笔决定。调用方持锁。"""
        tid = ticket["id"]
        if tid in self.tickets:
            # 幂等：同票重送（即使内容不同）也只返回首次回执
            return self.tickets[tid]["receipt"]

        self.seq += 1
        take = list(ticket.get("take_ids", []))
        ret = list(ticket.get("return_ids", []))
        kind = ticket.get("kind", "transfer")

        if kind == "swap":
            # 换夹：替换件必须在本台可用柜存；旧件不得同时也在本台柜上或隔离区
            old, new = ticket.get("old_fixture"), ticket.get("new_fixture")
            bad = []
            if new not in self.cabinet:
                bad.append("replacement_not_at_cabinet")
            if old is None or old == new or old in self.cabinet \
                    or old in self.isolation:
                bad.append("old_fixture_not_exchangeable")
            if bad:
                decision = "void"
                reason = {"swap_invalid": bad}
            else:
                decision = "success"
                reason = {}
                self.cabinet.discard(new)
                self.cabinet.discard(old)
                self.isolation.add(old)
                take, ret = [], []
            receipt = {"ticket_id": tid, "station": self.station_id,
                       "kind": "swap", "decision": decision,
                       "reason": reason, "seq": self.seq,
                       "old_fixture": old, "new_fixture": new}
            self.tickets[tid] = {"ticket": ticket, "receipt": receipt}
            self.save()
            return receipt

        missing = [fid for fid in take if fid not in self.cabinet]
        already_in = [fid for fid in ret if fid in self.cabinet
                      or fid in self.isolation]
        if missing or already_in:
            decision = "void"
            reason = {"missing_at_cabinet": sorted(missing),
                      "already_in_cabinet": sorted(already_in)}
        else:
            decision = "success"
            reason = {}
            isolate_ids = set(ticket.get("isolate_ids", []))
            for fid in take:
                self.cabinet.discard(fid)
            for fid in ret:
                if fid in isolate_ids:
                    # 纯退还故障件：直接进隔离区，不放回可用柜存
                    self.cabinet.discard(fid)
                    self.isolation.add(fid)
                else:
                    self.cabinet.add(fid)

        receipt = {"ticket_id": tid, "station": self.station_id,
                   "kind": "transfer", "decision": decision,
                   "reason": reason, "seq": self.seq,
                   "isolated": sorted(ticket.get("isolate_ids", []))
                   if decision == "success" else []}
        self.tickets[tid] = {"ticket": ticket, "receipt": receipt}
        self.save()
        return receipt

    def decide_repair(self, order_id: str, fixture: str) -> dict:
        """检修合格确认。调用方持锁。

        只有该件确实在本台隔离区时才可能合格放行；void 时隔离区完全不动。
        同一维修单只给一个持久结果，重送返回首次结果。
        """
        if order_id in self.repairs:
            return self.repairs[order_id]["receipt"]
        self.seq += 1
        if fixture not in self.isolation:
            decision, reason = "void", {"not_isolated_at_station": fixture}
        else:
            decision, reason = "success", {}
            self.isolation.discard(fixture)
            self.cabinet.add(fixture)
        receipt = {"repair_id": order_id, "station": self.station_id,
                   "fixture": fixture, "decision": decision,
                   "reason": reason, "seq": self.seq}
        self.repairs[order_id] = {"fixture": fixture, "receipt": receipt}
        self.save()
        return receipt

    def isolate(self, req_id: str, fixtures: list[str]) -> dict:
        """把仍在柜上的故障件就地收进隔离区（幂等，可查回）。

        只动“在本台可用柜存里”的件；已经隔离过的重复通知幂等返回。若件
        不在本台柜上，整笔 void，隔离区不变。
        """
        if req_id in self.isolations:
            return self.isolations[req_id]
        self.seq += 1
        absent = [fid for fid in fixtures if fid not in self.cabinet
                  and fid not in self.isolation]
        if absent:
            receipt = {"isolation_id": req_id,
                       "station": self.station_id,
                       "fixtures": list(fixtures), "decision": "void",
                       "reason": {"not_at_station": sorted(absent)},
                       "seq": self.seq}
        else:
            for fid in fixtures:
                self.cabinet.discard(fid)
                self.isolation.add(fid)
            receipt = {"isolation_id": req_id,
                       "station": self.station_id,
                       "fixtures": list(fixtures), "decision": "success",
                       "reason": {}, "seq": self.seq}
        self.isolations[req_id] = receipt
        self.save()
        return receipt


def make_handler(state: StationState):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):  # 安静一点
            return

        def _send(self, code, obj):
            body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _read(self):
            n = int(self.headers.get("Content-Length", "0"))
            if n == 0:
                return {}
            return json.loads(self.rfile.read(n).decode("utf-8"))

        def do_GET(self):
            with state.lock:
                if self.path == "/health":
                    self._send(200, {"station": state.station_id,
                                     "mode": state.mode, "ok": True})
                elif self.path == "/state":
                    self._send(200, {"station": state.station_id,
                                     "mode": state.mode,
                                     "cabinet": sorted(state.cabinet),
                                     "isolation": sorted(state.isolation),
                                     "tickets": state.tickets,
                                     "repairs": state.repairs,
                                     "isolations": state.isolations})
                elif self.path.startswith("/tickets/"):
                    tid = self.path[len("/tickets/"):]
                    if tid in state.tickets:
                        self._send(200, state.tickets[tid]["receipt"])
                    else:
                        self._send(404, {"error": "unknown_ticket",
                                         "ticket_id": tid})
                elif self.path.startswith("/repairs/"):
                    oid = self.path[len("/repairs/"):]
                    if oid in state.repairs:
                        self._send(200, state.repairs[oid]["receipt"])
                    else:
                        self._send(404, {"error": "unknown_repair",
                                         "repair_id": oid})
                elif self.path.startswith("/isolations/"):
                    oid = self.path[len("/isolations/"):]
                    if oid in state.isolations:
                        self._send(200, state.isolations[oid])
                    else:
                        self._send(404, {"error": "unknown_isolation",
                                         "isolation_id": oid})
                else:
                    self._send(404, {"error": "not_found"})

        def do_POST(self):
            try:
                body = self._read()
            except Exception as e:
                self._send(400, {"error": "bad_json", "detail": str(e)})
                return
            with state.lock:
                if self.path == "/mode":
                    mode = body.get("mode")
                    if mode not in ("normal", "offline", "drop_reply"):
                        self._send(400, {"error": "bad_mode"})
                        return
                    state.mode = mode
                    state.save()
                    self._send(200, {"station": state.station_id, "mode": mode})
                elif self.path == "/sync":
                    if not isinstance(body.get("cabinet"), list):
                        self._send(400, {"error": "bad_cabinet"})
                        return
                    try:
                        self._send(200, state.sync_cabinet(body["cabinet"]))
                    except ValueError as e:
                        self._send(409, {"error": str(e)})
                elif self.path == "/tickets":
                    ticket = body
                    tid = ticket.get("id")
                    if not tid or ticket.get("station") != state.station_id:
                        self._send(400, {"error": "bad_ticket"})
                        return
                    kind = ticket.get("kind", "transfer")
                    if kind not in ("transfer", "swap"):
                        self._send(400, {"error": "bad_ticket_kind"})
                        return
                    if kind == "swap" and not (
                            ticket.get("old_fixture")
                            and ticket.get("new_fixture")):
                        self._send(400, {"error": "bad_swap_ticket"})
                        return
                    # 已落盘的票始终可查回，不受当前链路模式影响
                    if tid in state.tickets:
                        self._send(200, state.tickets[tid]["receipt"])
                        return
                    if state.mode == "offline":
                        self._send(503, {"error": "station_offline",
                                         "ticket_id": tid})
                        return
                    receipt = state.decide(ticket)
                    if state.mode == "drop_reply":
                        # 决定已落盘，仅丢回包；后台稍后凭 /tickets/<id> 查回
                        self._send(503, {"error": "reply_lost",
                                         "ticket_id": tid})
                        return
                    self._send(200, receipt)
                elif self.path == "/repairs":
                    oid = body.get("id")
                    fixture = body.get("fixture")
                    if not oid or not fixture \
                            or body.get("station") != state.station_id:
                        self._send(400, {"error": "bad_repair"})
                        return
                    if state.mode == "offline":
                        self._send(503, {"error": "station_offline",
                                         "repair_id": oid})
                        return
                    fresh = oid not in state.repairs
                    receipt = state.decide_repair(oid, fixture)
                    if fresh and state.mode == "drop_reply":
                        self._send(503, {"error": "reply_lost",
                                         "repair_id": oid})
                        return
                    self._send(200, receipt)
                elif self.path == "/isolate":
                    rid = body.get("id")
                    fixtures = body.get("fixtures")
                    if fixtures is None and body.get("fixture"):
                        fixtures = [body["fixture"]]
                    if not rid or not isinstance(fixtures, list) \
                            or not fixtures \
                            or body.get("station") != state.station_id:
                        self._send(400, {"error": "bad_isolation"})
                        return
                    if state.mode == "offline":
                        self._send(503, {"error": "station_offline",
                                         "isolation_id": rid})
                        return
                    fresh = rid not in state.isolations
                    receipt = state.isolate(rid, fixtures)
                    if fresh and state.mode == "drop_reply":
                        self._send(503, {"error": "reply_lost",
                                         "isolation_id": rid})
                        return
                    self._send(200, receipt)
                else:
                    self._send(404, {"error": "not_found"})

    return Handler


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--id", required=True)
    ap.add_argument("--port", type=int, required=True)
    ap.add_argument("--data", required=True)
    ap.add_argument("--cabinet", default="",
                    help="逗号分隔的初始柜存编号，供独立启动用")
    args = ap.parse_args()
    os.makedirs(args.data, exist_ok=True)
    initial = [x for x in args.cabinet.split(",") if x]
    state = StationState(args.data, args.id, initial)
    httpd = ThreadingHTTPServer(("127.0.0.1", args.port), make_handler(state))
    print("station %s listening on %d, mode=%s, cabinet=%s"
          % (args.id, args.port, state.mode, sorted(state.cabinet)))
    httpd.serve_forever()


if __name__ == "__main__":
    main()
