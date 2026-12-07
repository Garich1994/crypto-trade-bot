"""Мониторинг стабильности: снимки метрик, сводка за неделю, замечания, API для владельца."""
from __future__ import annotations

import json
import time
import unittest

from aiohttp.test_utils import TestClient, TestServer

from core import metrics
from core.db import CORE_DB
from miniapp import server
from tests.helpers import fresh_env, sign_init_data

server.AUTO_REFRESH = False
W = {"X-CP-Request": "1"}


def _put(ts, **kw):
    base = {"started_at": 1000.0, "rss_mb": 120.0, "cpu_pct": 3.0, "db_mb": 5.0,
            "disk_free_mb": 50000, "req": 10, "req_5xx": 0, "lat_p95_ms": 200.0,
            "scan_age_sec": 60.0, "alerts_failed": 0, "alerts_pending": 0,
            "backup_age_h": 3.0, "backup_ok": True}
    base.update(kw)
    with CORE_DB.connect() as con:
        con.executescript(metrics._SCHEMA)
        con.execute("INSERT OR REPLACE INTO metrics (ts, data) VALUES (?,?)", (ts, json.dumps(base)))


class MetricsTests(unittest.TestCase):
    def setUp(self):
        fresh_env()
        metrics._OBS.clear()
        metrics._last.update({"wall": None, "cpu": None})

    def test_record_stores_snapshot_with_request_stats(self):
        for st, ms in ((200, 10), (200, 30), (500, 900), (401, 5)):
            metrics.observe(st, ms)
        snap = metrics.record("2026-12-06T12:00:00+00:00")
        self.assertEqual(snap["req"], 4)
        self.assertEqual(snap["req_5xx"], 1)
        self.assertEqual(snap["lat_p95_ms"], 900.0)
        self.assertGreaterEqual(snap["db_mb"], 0)
        self.assertIsNotNone(snap["scan_age_sec"])
        self.assertEqual(metrics.summary(1)["samples"], 1)
        again = metrics.collect()                      # интервал сброшен
        self.assertEqual(again["req"], 0)

    def test_record_never_raises(self):
        orig = CORE_DB.connect
        CORE_DB.connect = lambda: (_ for _ in ()).throw(RuntimeError("db down"))
        try:
            self.assertIsNone(metrics.record())
        finally:
            CORE_DB.connect = orig

    def test_summary_healthy_week(self):
        now = time.time()
        for i in range(0, 7 * 288):
            _put(now - i * 300)
        s = metrics.summary(7, now)
        self.assertEqual(s["restarts"], 0)
        self.assertGreater(s["coverage_pct"], 99.9)
        self.assertEqual(s["errors_5xx"], 0)
        self.assertEqual(metrics.verdict(s), [])

    def test_summary_detects_restart_gap_errors_and_failures(self):
        now = time.time()
        for i in range(0, 288):
            ts = now - i * 300
            if 100 <= i <= 130:                         # 2.5 часа без снимков
                continue
            _put(ts, started_at=1000.0 if i > 130 else 2000.0,
                 req_5xx=2 if i % 10 == 0 else 0, lat_p95_ms=4000.0, backup_ok=False,
                 alerts_failed=3, scan_age_sec=1200.0, disk_free_mb=500)
        s = metrics.summary(1, now)
        self.assertEqual(s["restarts"], 1)
        self.assertTrue(s["gaps"])
        self.assertLess(s["coverage_pct"], 99.5)
        notes = " | ".join(metrics.verdict(s))
        for frag in ("покрытие", "перезапусков: 1", "5xx", "p95", "устаревали", "свободного места",
                     "копии БД", "недоставленных"):
            self.assertIn(frag, notes)

    def test_old_samples_pruned_on_record(self):
        _put(time.time() - 20 * 86400)
        metrics.record()
        with CORE_DB.connect() as con:
            n = con.execute("SELECT COUNT(*) FROM metrics WHERE ts < ?",
                            (time.time() - 15 * 86400,)).fetchone()[0]
        self.assertEqual(n, 0)

    def test_no_data_note(self):
        self.assertEqual(metrics.verdict(metrics.summary(7)), ["нет данных мониторинга"])


class MetricsHttpTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        fresh_env(OWNER_TELEGRAM_IDS="7100")
        metrics._OBS.clear()
        self.client = TestClient(TestServer(server.create_app()))
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()

    async def _tok(self, uid):
        r = await self.client.post("/api/auth/webapp", json={"init_data": sign_init_data(uid)}, headers=W)
        return (await r.json())["token"]

    async def test_middleware_counts_api_requests_not_healthz(self):
        await self.client.get("/healthz")
        await self.client.get("/api/me")
        snap = metrics.collect()
        self.assertGreaterEqual(snap["req"], 1)
        n = snap["req"]
        await self.client.get("/healthz")
        self.assertEqual(metrics.collect()["req"], 0, n)

    async def test_admin_metrics_requires_role_and_has_no_personal_data(self):
        user, owner = await self._tok(1), await self._tok(7100)
        self.client.session.cookie_jar.clear()
        self.assertEqual((await self.client.get("/api/admin/metrics")).status, 401)
        r = await self.client.get("/api/admin/metrics", headers={"Authorization": f"Bearer {user}"})
        self.assertEqual(r.status, 403)
        metrics.record()
        r = await self.client.get("/api/admin/metrics?days=7", headers={"Authorization": f"Bearer {owner}"})
        self.assertEqual(r.status, 200)
        body = await r.json()
        self.assertEqual(body["metrics"]["samples"], 1)
        self.assertIn("notes", body)
        blob = json.dumps(body).lower()
        for bad in ("token", "user_id", "init_data"):
            self.assertNotIn(bad, blob)
        r = await self.client.get("/api/admin/metrics?days=99", headers={"Authorization": f"Bearer {owner}"})
        self.assertEqual(r.status, 200)
        self.assertLessEqual((await r.json())["metrics"]["days"], 14)     # диапазон ограничен, не 99


class UptimeProbeTests(unittest.IsolatedAsyncioTestCase):
    """scripts/uptime_check.py против настоящего приложения и против «дырявого» стенда."""

    @staticmethod
    def _load():
        import importlib.util
        from pathlib import Path
        spec = importlib.util.spec_from_file_location(
            "uptime_check", Path(__file__).resolve().parent.parent / "scripts" / "uptime_check.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    async def test_probe_passes_security_checks_on_current_app(self):
        import asyncio
        fresh_env()
        srv = TestServer(server.create_app())
        await srv.start_server()
        try:
            mod = self._load()
            base = f"http://127.0.0.1:{srv.port}"
            r = await asyncio.get_running_loop().run_in_executor(None, mod.run, base, None)
        finally:
            await srv.close()
        by = {c["name"]: c for c in r["checks"]}
        self.assertEqual(by["healthz"]["status"], "ok")
        self.assertEqual(by["private /api/paper/1"]["status"], "ok")
        self.assertEqual(by["private /api/journal/1"]["status"], "ok")
        self.assertEqual(by["CSP"]["status"], "ok")
        # Боевая Source Policy: показ рыночных данных отключён — это ожидаемое состояние, а не сбой.
        self.assertEqual(by["scan"]["status"], "ok")
        self.assertIn("Source Policy", by["scan"]["detail"])

    async def test_probe_fails_on_missing_data_when_display_allowed(self):
        import asyncio
        from core import data_policy
        fresh_env()
        with data_policy.override(data_policy.permissive_for_tests()):
            srv = TestServer(server.create_app())
            await srv.start_server()
            try:
                mod = self._load()
                r = await asyncio.get_running_loop().run_in_executor(
                    None, mod.run, f"http://127.0.0.1:{srv.port}", None)
            finally:
                await srv.close()
        by = {c["name"]: c for c in r["checks"]}
        self.assertEqual(by["scan"]["status"], "fail")           # данных нет — честный провал, не «ок»
        self.assertFalse(r["ok"])

    async def test_probe_flags_open_personal_data_and_wrong_version(self):
        import asyncio
        from aiohttp import web

        async def ok(_r):
            return web.json_response({"ok": True, "version": "abc1234", "findings": [1], "updated_at": None})
        app = web.Application()
        for path in ("/healthz", "/api/config", "/api/scan", "/api/paper/1", "/api/journal/1",
                     "/api/alerts/1", "/"):
            app.router.add_get(path, ok)
        srv = TestServer(app)
        await srv.start_server()
        try:
            mod = self._load()
            r = await asyncio.get_running_loop().run_in_executor(
                None, mod.run, f"http://127.0.0.1:{srv.port}", "deadbee")
        finally:
            await srv.close()
        by = {c["name"]: c for c in r["checks"]}
        self.assertEqual(by["private /api/paper/1"]["status"], "fail")
        self.assertIn("БЕЗ ВХОДА", by["private /api/paper/1"]["detail"])
        self.assertEqual(by["version"]["status"], "fail")
        self.assertEqual(by["CSP"]["status"], "fail")
        self.assertFalse(r["ok"])


if __name__ == "__main__":
    unittest.main()
