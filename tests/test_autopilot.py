"""Автопилот владельца и защитные уровни виртуальных позиций. Сеть не используется (подставной рынок)."""
from __future__ import annotations

import asyncio
import os
import shutil
import sqlite3
import tempfile
import unittest
from unittest import mock

from tests.helpers import fresh_env  # noqa: F401

import urllib.error

from corp import autopilot
from corp.http import Fetcher
from corp.market_desk import MarketDesk
from corp.runtime import Runtime
from corp.service import CorpService
from corp.trading_desk import TradingDesk
from private_paper import PrivatePaper
from private_paper.simulator import PaperError
from tests.test_market_desk import NOW, OWNER, FakeProvider
from tests.test_private_paper import FakeMarket
from tests.test_trading_desk import SyntheticDaily


class _NoNetwork:
    """Адаптер-заглушка для задания signal_desk: тесты автопилота не ходят в сеть Gemini."""
    class _T:
        async def aclose(self):
            return None

    t = _T()

    async def candles(self, *a, **k):
        raise ConnectionError("тест: сеть отключена")

    async def quote(self, *a, **k):
        raise ConnectionError("тест: сеть отключена")


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self._env = mock.patch.dict(os.environ, {"OWNER_TELEGRAM_IDS": str(OWNER), "SAFETY_MAX_DATA_AGE_SEC": "60",
                                                 "PRIVATE_PAPER_DB_PATH": os.path.join(self.dir, "paper.db"),
                                                 "SIGNAL_DESK_DB_PATH": os.path.join(self.dir, "signal_desk.db"),
                                                 "LAB_DB_PATH": os.path.join(self.dir, "lab.db")})
        self._env.start()
        self._nonet = mock.patch("signal_desk.data.adapter", lambda: _NoNetwork())
        self._nonet.start()
        self.addCleanup(self._nonet.stop)
        self.market = FakeMarket(bid=100.0, ask=100.05, depth=1000.0)

    def tearDown(self):
        self._env.stop()
        shutil.rmtree(self.dir, ignore_errors=True)

    def paper(self):
        return PrivatePaper(market=self.market, path=os.path.join(self.dir, "paper.db"))


class StopsAndTakes(Base):
    def run_(self, coro):
        return asyncio.run(coro)

    def test_stop_and_take_trigger_on_bid(self):
        pp = self.paper()
        a = self.run_(pp.open(OWNER, book="experimental", strategy="s", version="1", symbol="BTCUSD", usd=500,
                              stop_pct=0.05, take_pct=0.10))
        b = self.run_(pp.open(OWNER, book="experimental", strategy="s", version="1", symbol="ETHUSD", usd=500,
                              stop_pct=0.05))
        self.assertAlmostEqual(a["stop_price"], a["fill"]["avg_price"] * 0.95)
        held = self.run_(pp.check_exits(OWNER, "experimental"))
        self.assertEqual((held["checked"], held["held"], held["closed"]), (2, 2, []))
        self.market.bid, self.market.ask = 112.0, 112.05            # выше тейка BTC; ETH держится
        r = self.run_(pp.check_exits(OWNER, "experimental"))
        self.assertEqual([c["trigger"] for c in r["closed"]], ["тейк-профит", "тейк-профит"][:1])
        self.assertEqual(r["held"], 1)
        self.market.bid, self.market.ask = 90.0, 90.05              # ниже стопа ETH
        r = self.run_(pp.check_exits(OWNER, "experimental"))
        self.assertEqual([c["trigger"] for c in r["closed"]], ["стоп-лосс"])
        self.assertLess(r["closed"][0]["pnl_usd"], 0)
        led = pp.ledger(OWNER, "experimental")
        self.assertEqual(led["open_positions"], [])
        self.assertEqual(pp.reconcile(OWNER, "experimental")["diff_usd"], 0)   # учёт сходится после выходов
        self.assertEqual({b["position_id"], a["position_id"]}, {p["position_id"] for p in led["closed_recent"]})
        pp.close()

    def test_no_quote_no_action(self):
        pp = self.paper()
        self.run_(pp.open(OWNER, book="experimental", strategy="s", version="1", symbol="BTCUSD", usd=300,
                          stop_pct=0.5))
        self.market.fail = True
        r = self.run_(pp.check_exits(OWNER, "experimental"))
        self.assertEqual(r["closed"], [])
        self.assertEqual(len(r["skipped"]), 1)
        pp.close()

    def test_bad_levels_and_non_owner(self):
        pp = self.paper()
        for bad in (0, 1, -0.1, float("nan"), 2):
            with self.assertRaises(PaperError):
                self.run_(pp.open(OWNER, book="experimental", strategy="s", version="1", symbol="BTCUSD", usd=100,
                                  stop_pct=bad))
        with self.assertRaises(PaperError):
            self.run_(pp.check_exits(555, "experimental"))
        pp.close()

    def test_old_database_is_migrated(self):
        path = os.path.join(self.dir, "old.db")
        con = sqlite3.connect(path)
        con.executescript("CREATE TABLE positions (position_id TEXT PRIMARY KEY, book TEXT NOT NULL, strategy TEXT "
                          "NOT NULL, version TEXT NOT NULL, symbol TEXT NOT NULL, qty REAL NOT NULL, entry_price REAL "
                          "NOT NULL, entry_fee REAL NOT NULL, cost_usd REAL NOT NULL, opened_at REAL NOT NULL, status "
                          "TEXT NOT NULL, closed_at REAL, exit_price REAL, exit_fee REAL, pnl_usd REAL, reason TEXT, "
                          "label TEXT NOT NULL);")
        con.close()
        pp = PrivatePaper(market=self.market, path=path)
        r = self.run_(pp.open(OWNER, book="experimental", strategy="s", version="1", symbol="BTCUSD", usd=100,
                              stop_pct=0.1))
        self.assertIsNotNone(r["stop_price"])
        pp.close()


class Pilot(Base):
    def rt(self):
        desk = MarketDesk(store_path=os.path.join(self.dir, "m.db"), provider=FakeProvider(), clock=lambda: NOW)
        td = TradingDesk(market_desk=desk, daily=SyntheticDaily(), lab_path=os.path.join(self.dir, "lab.db"),
                         clock=lambda: NOW)
        def offline(req, timeout):                       # официальные источники в тесте «недоступны»
            raise urllib.error.URLError("нет сети в тесте")
        rt = Runtime(os.path.join(self.dir, "corp"), clock=lambda: NOW, market_desk=desk, trading_desk=td,
                     fetcher=Fetcher(clock=lambda: NOW, sleep=lambda s: None, opener=offline))

        def no_rpc(params):
            raise ValueError("нет сети в тесте")
        rt.onchain.collector_factory = no_rpc
        return rt

    def test_jobs_run_as_owner_and_survive_restart(self):
        rt = self.rt()
        pilot = autopilot.OwnerAutopilot(rt, OWNER, paper_factory=self.paper)
        svc = CorpService(rt, jobs={})
        svc.add_functions(pilot.functions(), autopilot.JOBS)
        res = svc.tick()
        self.assertEqual(set(res), set(autopilot.JOBS))                     # каждое задание расписания исполняется
        self.assertEqual(res["market_review"], "ok")
        self.assertEqual(res["signal_desk"], "ok")                          # анализ графиков: без сети -> только WAIT
        from signal_desk.store import Journal
        j = Journal(os.path.join(self.dir, "signal_desk.db"))
        self.assertEqual(j.counts()["by_action"], {"LONG": 0, "WAIT": 5})
        j.close()
        self.assertEqual(res["trading_research"], "ok")
        self.assertEqual(res["paper_exits"], "ok")
        kinds = {w["kind"]: w["status"] for w in rt.orch.workflows(owner_user_id=OWNER, is_owner=True, limit=20)}
        self.assertEqual(kinds["market_review"], "succeeded")
        self.assertEqual(kinds["trading_research"], "succeeded")
        self.assertEqual(kinds["global_markets"], "succeeded")              # источники недоступны — отчёт всё равно
        self.assertEqual(kinds["onchain_review"], "succeeded")              # сеть недоступна — честное unavailable
        self.assertIs(rt.trading.paper_factory, pilot.paper_factory)        # исполнение — по живой котировке
        self.assertEqual(svc.tick(), {})                                     # слот уже выполнен — повтора нет
        rt2 = self.rt()                                                      # перезапуск процесса
        svc2 = CorpService(rt2, jobs={})
        svc2.add_functions(autopilot.OwnerAutopilot(rt2, OWNER, paper_factory=self.paper).functions(),
                           autopilot.JOBS)
        self.assertEqual(svc2.tick(), {})                                    # расписание пережило перезапуск

    def test_refuses_non_owner_and_off_by_default(self):
        with self.assertRaises(PermissionError):
            autopilot.OwnerAutopilot(self.rt(), 555)
        os.environ.pop("CORP_OWNER_AUTOPILOT", None)
        self.assertFalse(autopilot.enabled())

    def test_exits_without_stream_are_skipped(self):
        pilot = autopilot.OwnerAutopilot(self.rt(), OWNER)
        self.assertEqual(pilot.check_exits()["status"], "skipped")


if __name__ == "__main__":
    unittest.main()
