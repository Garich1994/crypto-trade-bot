"""Локальный повтор DEMO-событий в формате cp-events/1 — для разработки 3D-клиента без сервера CryptoPilot.

    python replay_sse.py ../demo/macro_brief_approval.jsonl [--port 8765] [--delay 0.5]

Только стандартная библиотека Python 3.9+. Слушает ТОЛЬКО 127.0.0.1. Отдаёт:
- GET /api/events/stream          → hello, snapshot (все сотрудники в начальном состоянии), затем события с паузой
                                    --delay, heartbeat каждые 15 с, в конце — reconnect;
- GET /api/events/stream?since=N  или заголовок Last-Event-ID: N → hello и события с server_seq > N (без снимка);
- GET /api/agents                 → тот же начальный снимок.
Данные — только из файла DEMO (условный пользователь 1, без секретов). Это инструмент отладки, а не сервер production:
он не проверяет вход, не пишет журнал и не вычисляет состояние — состояние считает сам клиент (адаптер).
"""
from __future__ import annotations

import argparse
import json
import os
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

HERE = os.path.dirname(os.path.abspath(__file__))


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def frame(event: str, data: dict, eid: int | None = None) -> bytes:
    head = f"id: {eid}\n" if eid is not None else ""
    return (head + f"event: {event}\ndata: " + json.dumps(data, ensure_ascii=False) + "\n\n").encode("utf-8")


def initial_snapshot(employees: list[dict]) -> dict:
    agents = []
    for e in employees:
        st = e["operational_status"] if e["operational_status"] in ("planned", "unavailable") else (
            "idle" if e.get("enabled", True) else "disabled")
        agents.append({**e, "operational_state": st, "current_task": None, "last_task": None,
                       "last_event_ts": None, "pending_handoffs": [],
                       "visual_state": {"planned": "not_hired", "unavailable": "not_hired", "disabled": "away"}.get(
                           st, "resting")})
    return {"scope": "user", "server_seq": 0, "ts": now_iso(), "agents": agents,
            "state_basis": "DEMO: начальное состояние; дальше состояние считает клиент по событиям"}


def make_handler(events: list[dict], employees: list[dict], delay: float, heartbeat_s: float):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):            # тихо
            pass

        def _json(self, obj):
            body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):  # noqa: N802
            u = urlparse(self.path)
            if u.path == "/api/agents":
                return self._json({"ok": True, **initial_snapshot(employees)})
            if u.path != "/api/events/stream":
                self.send_error(404)
                return
            raw = self.headers.get("Last-Event-ID") or (parse_qs(u.query).get("since") or [None])[0]
            since = int(raw) if raw not in (None, "") and str(raw).isdigit() else None
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache, no-store")
            self.end_headers()
            try:
                self.wfile.write(b"retry: 5000\n\n")
                self.wfile.write(frame("hello", {"protocol": "cp-events/1", "scope": "user", "since": since,
                                                 "heartbeat_s": heartbeat_s, "max_stream_s": 1800, "ts": now_iso()}))
                if since is None:
                    self.wfile.write(frame("snapshot", initial_snapshot(employees), 0))
                    since = 0
                last_beat = time.monotonic()
                cursor = since
                for e in events:
                    if e["server_seq"] <= since:
                        continue
                    time.sleep(delay)
                    self.wfile.write(frame("agent_event", e, e["server_seq"]))
                    self.wfile.flush()
                    cursor = e["server_seq"]
                    if time.monotonic() - last_beat >= heartbeat_s:
                        self.wfile.write(frame("heartbeat", {"server_seq": events[-1]["server_seq"], "cursor": cursor,
                                                             "scope": "user", "ts": now_iso()}))
                        last_beat = time.monotonic()
                self.wfile.write(frame("heartbeat", {"server_seq": events[-1]["server_seq"] if events else 0,
                                                     "cursor": cursor, "scope": "user", "ts": now_iso()}))
                self.wfile.write(frame("reconnect", {"cursor": cursor}))
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                pass
    return H


def serve(jsonl: str, port: int = 8765, delay: float = 0.5, heartbeat_s: float = 15.0):
    with open(jsonl, encoding="utf-8") as fh:
        events = [json.loads(line) for line in fh if line.strip()]
    with open(os.path.join(HERE, "..", "employees.json"), encoding="utf-8") as fh:
        employees = json.load(fh)["employees"]
    srv = ThreadingHTTPServer(("127.0.0.1", port), make_handler(events, employees, delay, heartbeat_s))
    srv.daemon_threads = True
    return srv


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("jsonl")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--delay", type=float, default=0.5, help="пауза между событиями, с (только для отладки анимаций)")
    a = ap.parse_args()
    srv = serve(a.jsonl, a.port, a.delay)
    print(f"DEMO cp-events/1: http://127.0.0.1:{a.port}/api/events/stream (Ctrl+C — остановить)")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
