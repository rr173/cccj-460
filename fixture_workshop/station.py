# -*- coding: utf-8 -*-
"""模拟发放台（两台各自独立运行、独立持久化）。

职责：
- 凭整笔票据当场决定“成功(success)”或“整笔未办(void)”，绝不拆开执行；
- 成功则把 take 编号从柜上移除、把 return 编号收入柜上；
- 决定落盘后即可在完全离线的情况下，凭票据号被后台重新查回；
- 同票重送返回同一回执；后来送达的旧回执在后台侧不会改变既成结果。

链路模式（仅用于演示，POST /mode 切换）：
  normal     正常受理并回包
  offline    拒绝新票（HTTP 503），模拟断链；已落盘的票据仍可查
  drop_reply 照常受理并落盘，但对“新票”丢弃回包（HTTP 503），
             模拟台端已执行而回包丢失；查票接口不受影响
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
        self.tickets: dict[str, dict] = {}
        self.seq = 0
        if os.path.exists(self.path):
            with open(self.path, "r", encoding="utf-8") as f:
                data = json.load(f)
            self.mode = data["mode"]
            self.cabinet = set(data["cabinet"])
            self.tickets = data["tickets"]
            self.seq = data["seq"]

    def save(self):
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"station": self.station_id, "mode": self.mode,
                       "cabinet": sorted(self.cabinet), "tickets": self.tickets,
                       "seq": self.seq}, f, ensure_ascii=False, indent=1)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.path)

    def sync_cabinet(self, fixture_ids: list[str]) -> dict:
        """后台 /setup 时推送本台初始柜存。仅在尚无票据记录时允许，
        避免与已发生的交接历史相矛盾。"""
        if self.tickets:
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

        missing = [fid for fid in take if fid not in self.cabinet]
        already_in = [fid for fid in ret if fid in self.cabinet]
        if missing or already_in:
            decision = "void"
            reason = {"missing_at_cabinet": sorted(missing),
                      "already_in_cabinet": sorted(already_in)}
        else:
            decision = "success"
            reason = {}
            for fid in take:
                self.cabinet.discard(fid)
            for fid in ret:
                self.cabinet.add(fid)

        receipt = {"ticket_id": tid, "station": self.station_id,
                   "decision": decision, "reason": reason, "seq": self.seq}
        self.tickets[tid] = {"ticket": ticket, "receipt": receipt}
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
                                     "tickets": state.tickets})
                elif self.path.startswith("/tickets/"):
                    tid = self.path[len("/tickets/"):]
                    if tid in state.tickets:
                        self._send(200, state.tickets[tid]["receipt"])
                    else:
                        self._send(404, {"error": "unknown_ticket",
                                         "ticket_id": tid})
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
