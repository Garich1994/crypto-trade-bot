"""Единая платформа CryptoPilot AI (главный интерфейс владельца) и совместимый режим Telegram Mini App.

Проверяется: «/» отдаёт платформу, «/tg» — прежний интерфейс Mini App (без изменений поведения); файлы платформы
отдаются только из её каталога и только известных типов; CSP одинаково защищает обе страницы; дизайн-система —
байт-в-байт копия Phase 12 команды CryptoPilot 3D (никакой второй дизайн-системы); фронтенд обращается только к
существующим маршрутам сервера; запрещённых формулировок, внешних хостов и торговых вызовов нет.
"""
from __future__ import annotations

import hashlib
import json
import re
import unittest
from pathlib import Path

from tests.test_corp_api import CorpApiBase
from tests.test_http import OWNER, A, bearer

ROOT = Path(__file__).resolve().parent.parent
PLATFORM = ROOT / "miniapp" / "platform"
SECTIONS = ("command", "hq", "terminal", "markets", "desk", "lab", "finance", "corp", "risk", "control")


def _platform_text() -> dict[str, str]:
    return {str(p.relative_to(PLATFORM)): p.read_text(encoding="utf-8")
            for p in PLATFORM.rglob("*") if p.is_file() and p.suffix in (".js", ".css", ".html", ".json")}


class PlatformStatic(unittest.TestCase):
    def test_design_system_is_the_unchanged_phase12_copy(self):
        prov = json.loads((PLATFORM / "ds" / "PROVENANCE.json").read_text(encoding="utf-8"))
        self.assertEqual(prov["source_build"], "cp3d-db232a3e6b69")
        for name, sha in prov["files"].items():
            self.assertEqual(hashlib.sha256((PLATFORM / "ds" / name).read_bytes()).hexdigest(), sha, name)

    def test_platform_css_adds_no_new_colours(self):
        """Своя вёрстка — только раскладка: цвета берутся из токенов DS (никакой второй палитры)."""
        css = (PLATFORM / "platform.css").read_text(encoding="utf-8")
        self.assertEqual(re.findall(r"#[0-9a-fA-F]{3,8}\b", css), [])
        self.assertEqual(re.findall(r"rgba?\(", css), [])

    def test_ten_sections_each_with_a_module(self):
        app = (PLATFORM / "js" / "app.js").read_text(encoding="utf-8")
        ids = re.findall(r'\{ id: "([a-z]+)", title:', app)
        self.assertEqual(tuple(ids), SECTIONS)
        for s in SECTIONS:
            src = (PLATFORM / "js" / "sections" / f"{s}.js").read_text(encoding="utf-8")
            self.assertIn("export async function render(", src, s)
        for title in ("Executive Command Center", "3D Headquarters", "Trading Terminal", "Global Markets", "Trading Desk",
                      "Alpha Discovery Lab", "Portfolio & Finance", "Corporate Intelligence", "Risk Management", "Control Center"):
            self.assertIn(f'title: "{title}"', app)

    def test_no_forbidden_wording_trading_calls_or_foreign_hosts(self):
        banned = ("покупай", "продавай", "входи", "сигнал", "testnet", "place_order", "order_send", "BROKER_MODE")
        for name, text in _platform_text().items():
            low = text.lower()
            for w in banned:
                self.assertNotIn(w.lower(), low, f"{name}: «{w}»")
            hosts = set(re.findall(r"(?:https?|wss?)://([a-zA-Z0-9.-]+)", text))
            self.assertLessEqual(hosts, {"telegram.org", "www.w3.org"}, f"{name}: внешние хосты {hosts}")

    def test_no_invented_numbers_no_demo_data(self):
        """Платформа не содержит выдуманных данных: нет демо-сценариев, случайных чисел и «заглушек»."""
        for name, text in _platform_text().items():
            self.assertNotIn("Math.random", text, name)
            self.assertNotRegex(text, r"(?i)lorem|placeholder data|fake_|mock", name)

    def test_missing_values_are_not_turned_into_zero(self):
        """Отсутствие данных не превращается в ноль: в разделах нет «?? 0» и «|| 0» (кроме счётчиков событий)."""
        allowed = {"server_seq", "byCode[r.code]", "by_status.active"}   # счётчики: нет ключа = 0 по построению сервера
        for f in sorted((PLATFORM / "js").rglob("*.js")):
            for i, line in enumerate(f.read_text(encoding="utf-8").splitlines(), 1):
                if re.search(r"(\?\?|\|\|) ?0\b", line) and not any(a in line for a in allowed):
                    self.fail(f"{f.name}:{i}: ноль вместо «нет данных»: {line.strip()[:120]}")

    def test_contour_states_are_distinct(self):
        st = (PLATFORM / "js" / "state.js").read_text(encoding="utf-8")
        for label in ("подключён", "работает", "исполнение разрешено", "данные устарели", "недоступен", "остановлен"):
            self.assertIn(f'"{label}"', st)
        for sec in ("command", "desk"):
            self.assertIn("contourState", (PLATFORM / "js" / "sections" / f"{sec}.js").read_text(encoding="utf-8"))
        # MT5 «работает» только при живом цикле (свежий статус / выгрузка из работающего цикла), не по последнему режиму
        self.assertIn("live && d.mode", st)
        self.assertIn("цикл не запущен", st)

    def test_job_buttons_come_from_server_and_mt5_stop_is_not_faked(self):
        ctl = (PLATFORM / "js" / "sections" / "control.js").read_text(encoding="utf-8")
        self.assertIn("owner_commands", ctl)
        self.assertNotIn("const JOBS", ctl)
        risk = (PLATFORM / "js" / "sections" / "risk.js").read_text(encoding="utf-8")
        self.assertIn("остановить отдел MT5 сейчас нельзя", risk)
        # единственная кнопка остановки — внутренний контур сервера (реальный killswitch); MT5 она не трогает
        posts = re.findall(r"post\(\s*[\"'`]([^\"'`]+)", risk)
        self.assertEqual([x for x in posts if re.search(r"kill|stop", x)], ["/api/owner/killswitch"])
        self.assertFalse(any("mt5" in x for x in posts))
        self.assertIn("Торговый отдел MT5 этой кнопкой не останавливается", risk)

    def test_windows_paths_keep_backslashes(self):
        # «C:\Users» в обычной строке JS превращается в «C:Users» — команды для PowerShell должны быть в String.raw
        bs = chr(92)
        for f in (PLATFORM / "js").rglob("*.js"):
            for line in f.read_text(encoding="utf-8").splitlines():
                for q in ('"', "'"):
                    self.assertNotIn(q + "C:" + bs, line, f"{f.name}: путь Windows в обычной строке")
        risk = (PLATFORM / "js" / "sections" / "risk.js").read_text(encoding="utf-8")
        self.assertIn("String.raw`C:" + bs + "Users", risk)

    def test_telegram_inside_goes_to_compat_mode(self):
        boot = (PLATFORM / "js" / "boot.js").read_text(encoding="utf-8")
        self.assertIn('location.replace("/tg"', boot)
        self.assertIn("tgWebApp", boot)

    def test_3d_links_use_the_3d_team_client(self):
        core = (PLATFORM / "js" / "core.js").read_text(encoding="utf-8")
        self.assertIn('"/3d/app.html?mode="', core)


class PlatformHttp(CorpApiBase):
    async def test_root_is_platform_and_tg_is_the_old_mini_app(self):
        r = await self.client.get("/")
        html = await r.text()
        self.assertEqual(r.status, 200)
        self.assertIn("/app/js/app.js", html)
        self.assertIn("/app/ds/ds.css", html)
        self.assertIn("Content-Security-Policy", r.headers)
        r2 = await self.client.get("/tg")
        old = await r2.read()
        self.assertEqual(r2.status, 200)
        self.assertEqual(old, (ROOT / "miniapp" / "index.html").read_bytes())       # прежний интерфейс байт-в-байт
        self.assertIn(b"telegram-web-app.js", old)
        self.assertIn("Content-Security-Policy", r2.headers)
        self.assertEqual(r.headers["Content-Security-Policy"], r2.headers["Content-Security-Policy"])
        self.assertIn("no-store", r2.headers["Cache-Control"])

    async def test_platform_files_served_with_types_and_nothing_else(self):
        for path, ctype in (("/app/js/app.js", "application/javascript"), ("/app/ds/ds.css", "text/css"),
                            ("/app/ds/tokens.css", "text/css"), ("/app/ds/icons.js", "application/javascript"),
                            ("/app/platform.css", "text/css"), ("/app/ds/PROVENANCE.json", "application/json")):
            r = await self.client.get(path)
            self.assertEqual(r.status, 200, path)
            self.assertTrue(r.headers["Content-Type"].startswith(ctype), (path, r.headers["Content-Type"]))
            self.assertEqual(r.headers["X-Content-Type-Options"], "nosniff")
        for bad in ("/app/index.html", "/app/../server.py", "/app/%2e%2e/server.py", "/app/js/../../server.py",
                    "/app/nope.js", "/app/js", "/app/..%2Fsecurity.py"):
            r = await self.client.get(bad)
            self.assertEqual(r.status, 404, bad)

    async def test_frontend_calls_only_existing_routes(self):
        """Каждый путь /api/… и /owner/… во фронтенде существует на сервере (никаких выдуманных источников)."""
        app = self.client.server.app
        routes = [r.resource.canonical for r in app.router.routes() if r.resource is not None]
        pats = [re.compile("^" + re.sub(r"\\{[^}]+\\}", "[^/]+", re.escape(c)) + "$") for c in routes]
        used = set()
        for text in _platform_text().values():
            for m in re.finditer(r'(?<!invalidate\()["`](/(?:api|owner)/[^"`\s]+)["`]', text):   # invalidate — префикс кэша
                p = re.sub(r"\$\{.*?\}", "x", m.group(1)).split("?")[0].rstrip("/")
                used.add(p)
        self.assertGreater(len(used), 15)
        for p in sorted(used):
            self.assertTrue(any(x.match(p) for x in pats), f"фронтенд обращается к несуществующему маршруту {p}")

    async def test_owner_apis_used_by_platform_stay_owner_only(self):
        tok = await self.login(A)
        for path in ("/api/3d/finance", "/api/corp/overview", "/api/owner/global", "/api/owner/intel", "/api/admin/health"):
            r = await self.client.get(path, headers=bearer(tok))
            self.assertIn(r.status, (401, 403), path)
        otok = await self.login(OWNER)
        r = await self.client.get("/api/me", headers=bearer(otok))
        self.assertEqual((await r.json())["role"], "owner")
        r = await self.client.get("/api/3d/finance", headers=bearer(otok))
        self.assertEqual(r.status, 200)
        body = await r.json()
        self.assertIn("contours", body)
        self.assertEqual(body["trading_permission"], "none")


if __name__ == "__main__":
    unittest.main()
