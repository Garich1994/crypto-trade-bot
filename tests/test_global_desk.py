"""Workflow global_markets: официальные сборщики → межрыночный анализ; недоступный источник не роняет цепочку."""
from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest
import urllib.error

from corp.global_desk import GlobalDesk
from corp.http import Fetcher
from corp.runtime import Runtime
from tests.corp_fixtures import Clock
from tests.test_multiasset_sources import default_routes

DAY = 86_400_000


class Net:
    """Ответ по подстроке URL; всё остальное — сетевой сбой (как недоступный источник)."""

    def __init__(self, routes):
        self.routes, self.calls = dict(routes), []

    def __call__(self, req, timeout):
        url = req.full_url
        self.calls.append(url)
        for key, body in self.routes.items():
            if key in url:
                return 200, {}, body() if callable(body) else body
        raise urllib.error.URLError("сеть недоступна")


def runtime(routes):
    clock = Clock()
    net = Net(routes)
    rt = Runtime(memory=True, clock=clock, fetcher=Fetcher(clock=clock, sleep=lambda s: None, opener=net))
    return rt, net


def results(rt, wf):
    return {t["name"]: (t["status"], t.get("result")) for t in rt.orch.workflow(wf)["tasks"]}


class Workflow(unittest.TestCase):
    def test_partial_sources_still_reach_report(self):
        routes = {k: v for k, v in default_routes().items() if not k.endswith(".xls")}      # EIA недоступна
        rt, net = runtime(routes)
        wf = rt.start("global_markets", owner_user_id=1)["workflow_id"]
        rt.drain(sleep=lambda s: None)
        self.assertEqual(rt.orch.workflow(wf)["status"], "succeeded")
        res = results(rt, wf)
        for name in ("collect_treasury", "collect_h10", "collect_ecb", "collect_worldbank"):
            self.assertEqual(res[name][1]["status"], "ok", name)
        self.assertEqual(res["collect_eia"][1]["status"], "unavailable")
        self.assertTrue(res["collect_eia"][1]["reason"])
        rep = res["intermarket_analysis"][1]
        self.assertEqual(rep["collectors"]["collect_eia"]["status"], "unavailable")
        self.assertIn("описательный режим", rep["mode_note"])
        self.assertIn("нет", rep["btc_source"])                                    # журнала сборщика в тесте нет
        # рыночные ряды — в отдельном хранилище, макро-хранилище не затронуто
        self.assertTrue(rt.multi_store.series_list())
        self.assertFalse(rt.store.series_list())

    def test_first_run_backfills_then_incremental_and_empty_body_retried(self):
        routes = default_routes()
        idx_key = "122e3bcb627e8e53f1bf72a1a09cfb81"
        body, calls = routes[idx_key], {"n": 0}

        def flaky():                                   # первый ответ ФРС — 200 с пустым телом
            calls["n"] += 1
            return b"" if calls["n"] == 1 else body
        routes[idx_key] = flaky
        rt, net = runtime(routes)
        rt.start("global_markets", owner_user_id=1, idempotency_key="a")
        rt.drain(sleep=lambda s: None)
        h10_calls = [u for u in net.calls if "rel=H10" in u]
        self.assertTrue(all("lastobs=260" in u for u in h10_calls))       # первый прогон — глубина истории
        self.assertEqual(calls["n"], 2)                                    # пустой ответ повторён один раз
        self.assertEqual(sum("daily_treasury_yield_curve" in u and "real" not in u for u in net.calls), 2)  # 2 года
        net.calls.clear()
        wf = rt.start("global_markets", owner_user_id=1, idempotency_key="b")["workflow_id"]
        rt.drain(sleep=lambda s: None)
        self.assertTrue(all("lastobs=30" in u for u in net.calls if "rel=H10" in u))
        self.assertEqual(results(rt, wf)["collect_h10"][1]["status"], "ok")

    def test_all_sources_down_is_honest(self):
        rt, net = runtime({})
        wf = rt.start("global_markets", owner_user_id=1)["workflow_id"]
        rt.drain(sleep=lambda s: None)
        res = results(rt, wf)
        self.assertTrue(all(res[n][1]["status"] == "unavailable" for n in res if n.startswith("collect_")))
        self.assertEqual(res["intermarket_analysis"][0], "succeeded")

    def test_correlation_analyst_still_serves_market_review(self):
        rt, _ = runtime({})
        h = rt.orch.handlers["intelligence.correlation_analyst"]
        called = {}

        class Ctx:
            name = "correlation"
        rt.market.h_correlation = lambda ctx: called.setdefault("market", ctx.name)
        # обёртка вызывает обработчик рыночного отдела для всех задач, кроме intermarket_analysis
        rt2_handlers = rt.global_desk.handlers({"intelligence.correlation_analyst": rt.market.h_correlation})
        rt2_handlers["intelligence.correlation_analyst"](Ctx())
        self.assertEqual(called["market"], "correlation")
        self.assertTrue(callable(h))


class CollectorJournal(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.path = os.path.join(self.dir, "forward_journal.db")
        con = sqlite3.connect(self.path)
        con.execute("CREATE TABLE fw_candles (source TEXT, market TEXT, symbol TEXT, tf TEXT, open_time INTEGER, "
                    "o REAL, h REAL, l REAL, c REAL, v REAL)")
        for i in range(5):
            con.execute("INSERT INTO fw_candles VALUES ('gemini','spot','BTCUSD','1d',?,1,1,1,?,1)",
                        (1_764_000_000_000 // DAY * DAY + i * DAY, 100.0 + i))
        con.execute("INSERT INTO fw_candles VALUES ('gemini','spot','BTCUSD','1h',?,1,1,1,999,1)", (1_764_000_000_000,))
        con.commit()
        con.close()

    def test_only_closed_daily_candles_read_only(self):
        gd = GlobalDesk(runtime=None, journal_path=self.path)
        start = 1_764_000_000_000 // DAY * DAY
        before = os.path.getsize(self.path)
        s = gd.btc_daily(start + 3 * DAY + 1)          # закрыты только первые 3 дня
        self.assertEqual([p[1] for p in s["points"]], [100.0, 101.0, 102.0])
        self.assertTrue(all(p[2] == int(start + (i + 1) * DAY) for i, p in enumerate(s["points"])))
        self.assertEqual(os.path.getsize(self.path), before)
        self.assertIsNone(GlobalDesk(runtime=None, journal_path=os.path.join(self.dir, "нет.db")).btc_daily(start))
        self.assertFalse(os.path.exists(os.path.join(self.dir, "нет.db")))


if __name__ == "__main__":
    unittest.main()
