"""Owner Intelligence Center и изоляция личного режима (§10–§11): только владелец видит данные Gemini, отчёты,
виртуальный счёт и исследования; гость, обычный пользователь и администратор получают отказ на каждом канале
(API, поток событий, workflow, запуск обзора, виртуальная торговля, сборщик), контекст владельца не протекает в
другие задачи и потоки, лицензированные данные не уходят сторонним AI. Свечи синтетические, сети нет."""
from __future__ import annotations

import ast
import asyncio
import os
import shutil
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from corp import market_desk as md
from corp import owner_intel
from corp.http import Fetcher
from corp.runtime import Runtime
from market_data import rights, source_policy
from tests import test_corp_api as tca
from tests.corp_fixtures import FakeNet
from tests.test_http import A, ADMIN, OWNER, bearer
from tests.test_market_desk import NOW, FakeProvider

ROOT = Path(__file__).resolve().parent.parent
FORBIDDEN_UI = ("покупай", "продавай", "входи", "сигнал")


class OwnerIntelHttp(tca.CorpApiBase):
    async def asyncSetUp(self):
        self.dir = tempfile.mkdtemp()
        self.extra_env = {"CORP_API_ENABLED": "1", "SAFETY_MAX_DATA_AGE_SEC": "60",
                          "PRIVATE_PAPER_DB_PATH": os.path.join(self.dir, "paper.db"),
                          "LAB_DB_PATH": os.path.join(self.dir, "lab.db"),
                          "BACKTEST_DB_PATH": os.path.join(self.dir, "bt.db"),
                          "PRIVATE_FORWARD_DB_PATH": os.path.join(self.dir, "fw", "forward_journal.db"),
                          "PRIVATE_MDE_DB_PATH": os.path.join(self.dir, "mde.db")}
        self.provider = FakeProvider()

        def factory():
            desk = md.MarketDesk(store_path=os.path.join(self.dir, "mde.db"), provider=self.provider,
                                 clock=lambda: NOW)
            return Runtime(memory=True, fetcher=Fetcher(sleep=lambda s: None, opener=FakeNet()), market_desk=desk)
        self._p = mock.patch.object(tca, "_runtime", factory)
        self._p.start()
        await super().asyncSetUp()

    async def asyncTearDown(self):
        await super().asyncTearDown()
        self._p.stop()
        for k in self.extra_env:
            os.environ.pop(k, None)
        shutil.rmtree(self.dir, ignore_errors=True)

    async def run_review(self, to) -> str:
        r = await self.client.post("/api/corp/research", headers={**bearer(to, write=True), "X-Idempotency-Key": "mr"},
                                   json={"kind": "market_review"})
        body = await r.json()
        self.assertEqual(r.status, 200, body)
        wf = body["workflow_id"]
        for _ in range(200):
            w = (await (await self.client.get(f"/api/corp/workflows/{wf}", headers=bearer(to))).json())["workflow"]
            if w["status"] != "running":
                break
            await asyncio.sleep(0.05)
        self.assertEqual(w["status"], "succeeded", [(t["name"], t.get("error")) for t in w["tasks"]])
        return wf

    async def test_panel_only_for_owner(self):
        self.assertEqual((await self.client.get("/api/owner/intel")).status, 401)          # гость
        for uid in (A, ADMIN):                                                              # пользователь, админ
            t = await self.login(uid)
            self.assertEqual((await self.client.get("/api/owner/intel", headers=bearer(t))).status, 403, uid)
        to = await self.login(OWNER)
        r = await self.client.get("/api/owner/intel", headers=bearer(to))
        d = await r.json()
        self.assertEqual(r.status, 200, d)
        self.assertIn("no-store", r.headers.get("Cache-Control", ""))
        self.assertEqual(d["quotes"]["status"], "not_running")          # поток не запущен — честно, без подмены
        self.assertEqual(d["charts"]["status"], "no_data")
        self.assertIsNone(d["market_report"])
        self.assertEqual(d["collector"]["status"], "not_installed")
        self.assertEqual(d["forward"]["protocols"], [])                 # раздел работает, а не «unavailable»
        self.assertIn("summary", d["lab"])
        self.assertEqual(d["paper"]["main"]["capital_usd"], 10000.0)
        self.assertEqual(d["paper"]["main"]["open_positions"], [])
        self.assertEqual(d["costs"]["usd"], 0.0)
        self.assertEqual({m["mode"] for m in d["rights"] if m["status"] == "OFF"},
                         {"third_party_ai", "future_proprietary_trading", "commercial_display", "benchmark_or_index"})
        self.assertTrue(d["agents"])

    async def test_after_review_owner_sees_data_others_see_nothing(self):
        to = await self.login(OWNER)
        wf = await self.run_review(to)
        d = await (await self.client.get("/api/owner/intel", headers=bearer(to))).json()
        self.assertEqual(d["charts"]["status"], "ok")
        self.assertEqual(set(d["charts"]["series"]), {"BTCUSD", "ETHUSD", "SOLUSD"})
        self.assertEqual(len(d["charts"]["series"]["BTCUSD"]), owner_intel.CHART_BARS)
        self.assertEqual(d["market_report"]["workflow_id"], wf)
        self.assertIn("не прогноз и не рекомендация", d["market_report"]["text"])
        self.assertEqual(d["market_report"]["risk"]["trading_permission"], "none")
        calls = len(self.provider.calls)
        ta = await self.login(A)
        ha = bearer(ta)
        self.assertEqual((await self.client.get("/api/owner/intel", headers=ha)).status, 403)
        self.assertEqual((await self.client.get(f"/api/corp/workflows/{wf}", headers=ha)).status, 404)
        self.assertEqual((await self.client.get("/api/corp/overview", headers=ha)).status, 403)
        r = await self.client.post("/api/corp/research", headers=bearer(ta, write=True), json={"kind": "market_review"})
        self.assertEqual(r.status, 403)
        evs = (await (await self.client.get("/api/events?since=0", headers=ha)).json())["events"]
        self.assertFalse([e for e in evs if e.get("workflow_id") == wf])                    # REST-история
        got = await self.read_sse("/api/events/stream", ha, until=lambda o: len(o) >= 2, timeout=1.0)
        self.assertFalse([e for e in got if (e.get("data") or {}).get("workflow_id") == wf])   # SSE
        self.assertNotIn(wf, repr(got))
        agents = (await (await self.client.get("/api/agents", headers=ha)).json())["agents"]
        self.assertNotIn(wf, repr(agents))                                                  # результаты агентов
        self.client.session.cookie_jar.clear()
        self.assertNotIn(wf, await (await self.client.get("/api/agents")).text())          # гость
        self.assertEqual(len(self.provider.calls), calls)               # чужие запросы не трогали источник

    async def test_mode_off_closes_panel(self):
        to = await self.login(OWNER)
        with mock.patch.dict(os.environ, {"PRIVATE_MODES_DENY": "owner_display"}):
            self.assertEqual((await self.client.get("/api/owner/intel", headers=bearer(to))).status, 403)

    async def test_page_is_static_and_clean(self):
        r = await self.client.get("/owner/intel")
        self.assertEqual(r.status, 200)
        html = await r.text()
        self.assertIn("/api/owner/intel", html)
        import re
        self.assertEqual(re.findall(r'<script[^>]*src="([^"]+)"', html), ["/owner/vendor/lightweight-charts.js"])
        bare = html.replace('href="https://www.tradingview.com/"', "").replace(">https://www.tradingview.com/<", "")
        self.assertNotIn("https://", bare)            # ни CDN, ни внешних скриптов; единственная ссылка — атрибуция
        self.assertNotIn("http://", bare)
        self.assertIn("TradingView Lightweight Charts", html)              # атрибуция по лицензии (NOTICE)
        for w in FORBIDDEN_UI:
            self.assertNotIn(w, html.lower())
        self.assertIn("/owner/intel", await (await self.client.get("/owner/command")).text())


    async def test_timeframes_volume_and_last_update(self):
        to = await self.login(OWNER)
        await self.run_review(to)
        for tf, n in (("1h", owner_intel.CHART_BARS), ("4h", None), ("1d", None)):
            r = await self.client.get(f"/api/owner/intel?tf={tf}", headers=bearer(to))
            c = (await r.json())["charts"]
            self.assertEqual(c["status"], "ok", c)
            self.assertEqual(c["tf"], tf)
            self.assertIsNotNone(c["last_closed_ms"])
            rows = c["series"]["BTCUSD"]
            self.assertTrue(rows)
            self.assertTrue(all(len(x) == 6 for x in rows))                   # время, OHLC, объём
            step = owner_intel.TIMEFRAMES[tf]
            self.assertTrue(all(x[0] % step == 0 for x in rows))
            if n:
                self.assertEqual(len(rows), n)
        self.assertEqual((await self.client.get("/api/owner/intel?tf=5m", headers=bearer(to))).status, 400)

    async def test_vendor_library_is_local_and_pinned(self):
        import hashlib
        import json as _json
        prov = _json.loads((ROOT / "corp" / "static" / "vendor" / "lightweight-charts-5.3.0" /
                            "PROVENANCE.json").read_text(encoding="utf-8"))
        r = await self.client.get("/owner/vendor/lightweight-charts.js")
        self.assertEqual(r.status, 200)
        body = await r.read()
        self.assertEqual(hashlib.sha256(body).hexdigest(), prov["file_sha256"])
        self.assertIn(b"Lightweight Charts", body[:300])
        for name in ("lightweight-charts.LICENSE", "lightweight-charts.NOTICE"):
            self.assertEqual((await self.client.get(f"/owner/vendor/{name}")).status, 200)
        for bad in ("x.js", "..%2Fapi.py", "lightweight-charts-5.3.0%2FLICENSE"):
            self.assertEqual((await self.client.get(f"/owner/vendor/{bad}")).status, 404, bad)


class Aggregation(unittest.TestCase):
    def test_full_buckets_only(self):
        H = 3_600_000
        rows = [[i * H, 10 + i, 11 + i, 9 + i, 10.5 + i, 1.0] for i in range(0, 10)]     # 0..9 ч
        out, partial = owner_intel.aggregate(rows, "4h")
        self.assertEqual([r[0] for r in out], [0, 4 * H])                   # 8–9 ч — неполная корзина
        self.assertEqual(partial, 1)
        self.assertEqual(out[0], [0, 10, 14, 9, 13.5, 4.0])
        gap = [r for r in rows if r[0] != 5 * H]
        out2, partial2 = owner_intel.aggregate(gap, "4h")
        self.assertEqual([r[0] for r in out2], [0])                          # пропуск часа — корзина не рисуется
        self.assertEqual(partial2, 2)


class IsolationUnit(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self._env = mock.patch.dict(os.environ, {"OWNER_TELEGRAM_IDS": str(OWNER), "SAFETY_MAX_DATA_AGE_SEC": "60",
                                                 "PRIVATE_PAPER_DB_PATH": os.path.join(self.dir, "p.db")})
        self._env.start()

    def tearDown(self):
        self._env.stop()
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_build_refuses_non_owner(self):
        rt = Runtime(memory=True, market_desk=md.MarketDesk(store_path=os.path.join(self.dir, "m.db"),
                                                            provider=FakeProvider(), clock=lambda: NOW))
        for uid in (A, ADMIN, None, "x"):
            with self.assertRaises(PermissionError):
                owner_intel.build(rt, uid)

    def test_paper_refuses_non_owner(self):
        from private_paper import PrivatePaper
        from private_paper.simulator import PaperError
        pp = PrivatePaper(market=None)
        try:
            for uid in (A, ADMIN, None):
                with self.assertRaises(PaperError):
                    pp.ledger(uid, "main")
            self.assertEqual(pp.ledger(OWNER, "experimental")["capital_usd"], 10000.0)
        finally:
            pp.close()

    def test_owner_context_does_not_leak(self):
        seen = {}

        def other_thread():
            seen["thread"] = source_policy.in_owner_scope()

        async def scenario():
            async def probe(name):
                await asyncio.sleep(0)
                seen[name] = source_policy.in_owner_scope()
            outside = asyncio.ensure_future(probe("task_before"))       # задача создана вне личного режима
            with source_policy.owner_scope(OWNER):
                seen["inside"] = source_policy.in_owner_scope()
                th = threading.Thread(target=other_thread)              # новый поток не наследует контекст
                th.start()
                th.join()
                await outside
            seen["after"] = source_policy.in_owner_scope()
            await probe("task_after")
        asyncio.run(scenario())
        self.assertEqual(seen, {"inside": True, "thread": False, "task_before": False, "after": False,
                                "task_after": False})

    def test_licensed_data_never_goes_to_third_party_ai(self):
        for src in ("gemini", "chainlink"):
            with self.assertRaises(rights.ModeDenied):
                rights.guard_third_party_ai([src])

    def test_public_channels_do_not_import_private_modules(self):
        """Telegram-бот, Mini App и публичные сервисы не подключают личные модули (кроме owner-only corp API)."""
        private = ("market_data.private", "private_paper", "corp.market_desk", "corp.owner_intel",
                   "scripts.private_collector")
        bad = []
        for folder in ("bot", "miniapp", "agents", "core"):
            for f in (ROOT / folder).rglob("*.py"):
                tree = ast.parse(f.read_text(encoding="utf-8"))
                for n in ast.walk(tree):
                    mods = ([a.name for a in n.names] if isinstance(n, ast.Import) else
                            [n.module or ""] if isinstance(n, ast.ImportFrom) else [])
                    bad += [f"{f.relative_to(ROOT)}: {m}" for m in mods if m.startswith(private)]
        self.assertEqual(bad, [])

    def test_collector_refuses_non_owner(self):
        import subprocess
        import sys
        env = {**os.environ, "PRIVATE_FORWARD_DB_PATH": os.path.join(self.dir, "fw", "j.db")}
        r = subprocess.run([sys.executable, str(ROOT / "scripts" / "private_collector.py"), "--owner", str(A),
                            "--once"], cwd=ROOT, env=env, capture_output=True, timeout=60)
        self.assertEqual(r.returncode, 2)
        self.assertFalse((Path(self.dir) / "fw").exists())                # ни файлов, ни сети


if __name__ == "__main__":
    unittest.main()
