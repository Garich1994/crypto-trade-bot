#!/usr/bin/env python3
"""Локальный сервер PoC TradingView (Phase 06 §6). Только 127.0.0.1, не для production.

  python poc/tradingview/serve.py [порт]      → http://127.0.0.1:8098/host.html

CSP задаётся заголовками:
- host.html (имитация приложения): собственные ресурсы и iframe только со своего origin, никаких сторонних скриптов;
- widgets.html (песочница): скрипты только с s3.tradingview.com, фреймы — только с доменов TradingView, без
  собственного JS, без форм, без плагинов; встраивание — только в свой origin (frame-ancestors 'self').
Сервер отдаёт только два файла (никаких других путей и листинга каталога).
"""
from __future__ import annotations

import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
TV_SCRIPT = "https://s3.tradingview.com"
TV_FRAMES = "https://www.tradingview-widget.com"      # проверено в браузере 2026-12-07: все 6 виджетов — только этот хост
CSP = {
    "/host.html": ("default-src 'none'; style-src 'unsafe-inline'; frame-src 'self'; img-src 'self'; "
                   "base-uri 'none'; form-action 'none'; frame-ancestors 'none'"),
    "/widgets.html": (f"default-src 'none'; script-src {TV_SCRIPT}; frame-src {TV_FRAMES}; "
                      "style-src 'unsafe-inline'; img-src 'self' data:; connect-src 'none'; object-src 'none'; "
                      "base-uri 'none'; form-action 'none'; frame-ancestors 'self'"),
}
FILES = {"/host.html": HERE / "host.html", "/widgets.html": HERE / "widgets.html"}


class H(BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        path = self.path.split("?", 1)[0]
        if path == "/":
            path = "/host.html"
        f = FILES.get(path)
        if f is None:
            self.send_error(404)
            return
        body = f.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Security-Policy", CSP[path])
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "strict-origin-when-cross-origin")
        self.send_header("Permissions-Policy", "camera=(), microphone=(), geolocation=(), payment=(), usb=()")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):
        sys.stderr.write("poc: " + fmt % args + "\n")


if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8098
    ThreadingHTTPServer(("127.0.0.1", port), H).serve_forever()
