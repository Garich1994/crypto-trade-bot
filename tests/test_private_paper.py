"""Private Paper Trading: лимиты, допуск, исполнение по стакану, комиссии, частичные исполнения, изоляция."""
from __future__ import annotations

import asyncio
import os
import shutil
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest import mock

from tests.helpers import fresh_env  # noqa: F401

from private_paper import ExecModel, FeeModel, Limits, PaperError, PrivatePaper, simulate_market_fill

OWNER = 9002


def run(c):
    return asyncio.run(c)


class FakeMarket:
    def __init__(self, bid=100.0, ask=100.1, depth=100.0, levels=20, step=0.01, fail=False):
        self.bid, self.ask, self.depth, self.levels, self.step, self.fail = bid, ask, depth, levels, step, fail
        self.calls = 0

    async def reference_quote(self, user_id, symbol, max_age=None):
        self.calls += 1
        if self.fail:
            raise RuntimeError("stale")
        return {"bid": self.bid, "ask": self.ask, "event_ts": time.time(), "price": (self.bid + self.ask) / 2}

    async def orderbook(self, user_id, symbol, depth=50):
        asks = [(self.ask + i * self.step, self.depth) for i in range(self.levels)]
        bids = [(self.bid - i * self.step, self.depth) for i in range(self.levels)]
        return SimpleNamespace(asks=asks, bids=bids)


class Reg:
    def __init__(self, status="research", perm="none"):
        self.status, self.perm = status, perm

    def lifecycle_status(self, s, v):
        return self.status

    def trading_permission(self, s, v):
        return self.perm


class FillModelTests(unittest.TestCase):
    def ref(self, bid=100.0, ask=100.1):
        return {"bid": bid, "ask": ask, "event_ts": time.time()}

    def test_buy_walks_book_with_visible_fraction_and_taker_fee(self):
        book = SimpleNamespace(asks=[(100.1, 2.0), (100.2, 2.0), (100.3, 100.0)], bids=[(100.0, 1.0)])
        f = simulate_market_fill("buy", usd=500, ref=self.ref(), book=book, fees=FeeModel(),
                                 ex=ExecModel(latency_bps=0))
        self.assertEqual(f.levels_used, 3)                                  # 1 ед. + 1 ед. видимых, остальное — 3-й
        self.assertGreater(f.avg_price, 100.1)                               # не по лучшей цене целиком
        self.assertAlmostEqual(f.notional, 500, places=6)
        self.assertAlmostEqual(f.fee, 500 * 0.012, places=6)                 # Gemini taker базового уровня 1.20 %
        self.assertFalse(f.partial)

    def test_never_better_than_ws_reference_and_latency_adverse(self):
        book = SimpleNamespace(asks=[(100.05, 100.0)], bids=[(100.0, 100.0)])   # REST лучше, чем WS ask 100.1
        f = simulate_market_fill("buy", usd=100, ref=self.ref(), book=book, fees=FeeModel(), ex=ExecModel())
        self.assertAlmostEqual(f.avg_price, 100.1 * (1 + 2 / 1e4))
        f = simulate_market_fill("sell", qty=0.5, ref=self.ref(), book=book, fees=FeeModel(), ex=ExecModel())
        self.assertAlmostEqual(f.avg_price, 100.0 * (1 - 2 / 1e4))

    def test_partial_fill_at_slippage_cap(self):
        book = SimpleNamespace(asks=[(100.1, 1.0), (101.0, 100.0)], bids=[(100.0, 1.0)])
        f = simulate_market_fill("buy", usd=1000, ref=self.ref(), book=book, fees=FeeModel(),
                                 ex=ExecModel(latency_bps=0))
        self.assertTrue(f.partial)
        self.assertEqual(f.levels_used, 1)
        self.assertLess(f.notional, 1000)

    def test_divergent_or_empty_book_refused(self):
        with self.assertRaises(PaperError) as c:
            simulate_market_fill("buy", usd=100, ref=self.ref(), book=SimpleNamespace(asks=[(101.0, 9)], bids=[]),
                                 fees=FeeModel(), ex=ExecModel())
        self.assertEqual(c.exception.code, "BOOK_DIVERGENCE")
        with self.assertRaises(PaperError):
            simulate_market_fill("buy", usd=100, ref=self.ref(), book=SimpleNamespace(asks=[], bids=[]),
                                 fees=FeeModel(), ex=ExecModel())


class PrivatePaperTests(unittest.TestCase):
    def setUp(self):
        self._env = mock.patch.dict(os.environ, {"OWNER_TELEGRAM_IDS": str(OWNER)})
        self._env.start()
        self.dir = tempfile.mkdtemp()

    def tearDown(self):
        self._env.stop()
        shutil.rmtree(self.dir, ignore_errors=True)

    def pp(self, market=None, reg=None, **kw):
        p = PrivatePaper(market or FakeMarket(), path=os.path.join(self.dir, "pp.db"), registry=reg or Reg(), **kw)
        self.addCleanup(p.close)
        return p

    def test_limits_are_approved_and_env_only_narrows(self):
        self.assertEqual(Limits.approved(), Limits(10_000, 100, 1_000, 3, 60))
        with mock.patch.dict(os.environ, {"SAFETY_MAX_POSITION_USDT": "5000", "SAFETY_MAX_OPEN_POSITIONS": "10",
                                          "SAFETY_MAX_DATA_AGE_SEC": "nan", "SAFETY_MAX_DAILY_LOSS_USDT": "50"}):
            lim = Limits.approved()
        self.assertEqual((lim.max_position_usd, lim.max_open, lim.max_quote_age_sec, lim.daily_loss_usd),
                         (1000, 3, 60, 50))

    def test_unconfirmed_strategy_only_in_experimental(self):
        p = self.pp()
        with self.assertRaises(PaperError) as c:
            run(p.open(OWNER, book="main", strategy="rsi_mr", version="1", symbol="BTCUSD", usd=500))
        self.assertEqual(c.exception.code, "NO_ADMISSION")
        r = run(p.open(OWNER, book="experimental", strategy="rsi_mr", version="1", symbol="BTCUSD", usd=500))
        self.assertIn("ЭКСПЕРИМЕНТАЛЬНЫЙ", r["label"])
        p2 = self.pp(reg=Reg("paper_trading", "none"))
        with self.assertRaises(PaperError):
            run(p2.open(OWNER, book="main", strategy="x", version="1", symbol="BTCUSD", usd=100))
        p3 = self.pp(reg=Reg("paper_trading", "paper"))
        self.assertEqual(run(p3.open(OWNER, book="main", strategy="x", version="1", symbol="BTCUSD", usd=100))["book"],
                         "main")

    def test_position_open_count_and_size_limits(self):
        p = self.pp()
        for bad in (1000.01, 0, -1, float("nan"), float("inf"), "x"):
            with self.subTest(usd=bad), self.assertRaises(PaperError):
                run(p.open(OWNER, book="experimental", strategy="s", version="1", symbol="BTCUSD", usd=bad))
        for _ in range(3):
            run(p.open(OWNER, book="experimental", strategy="s", version="1", symbol="ETHUSD", usd=300))
        with self.assertRaises(PaperError) as c:
            run(p.open(OWNER, book="experimental", strategy="s", version="1", symbol="ETHUSD", usd=300))
        self.assertEqual(c.exception.code, "LIMIT_OPEN")
        with self.assertRaises(PaperError):
            run(p.open(OWNER, book="experimental", strategy="s", version="1", symbol="DOGEUSD", usd=10))

    def test_daily_loss_limit_blocks_new_positions(self):
        m = FakeMarket()
        p = self.pp(m)
        for _ in range(2):
            r = run(p.open(OWNER, book="experimental", strategy="s", version="1", symbol="BTCUSD", usd=1000))
            m.bid, m.ask = 95.0, 95.1
            run(p.close_position(OWNER, r["position_id"]))
            m.bid, m.ask = 100.0, 100.1
        st = run(p.mark(OWNER, "experimental"))
        self.assertLess(st["today_realized_usd"], -100)
        with self.assertRaises(PaperError) as c:
            run(p.open(OWNER, book="experimental", strategy="s", version="1", symbol="BTCUSD", usd=10))
        self.assertEqual(c.exception.code, "LIMIT_DAILY_LOSS")

    def test_round_trip_costs_fees_and_drawdown_reported(self):
        p = self.pp()
        r = run(p.open(OWNER, book="experimental", strategy="s", version="1", symbol="BTCUSD", usd=1000))
        c = run(p.close_position(OWNER, r["position_id"]))
        self.assertLess(c["pnl_usd"], -20)                                  # 2 × 1.2 % комиссии + спред
        st = run(p.mark(OWNER, "experimental"))
        self.assertGreater(st["fees_paid_usd"], 23)
        self.assertGreater(st["max_drawdown_pct"], 0)
        self.assertEqual(st["open_positions"], [])
        self.assertIn("Реальных сделок нет", st["note"])

    def test_no_data_means_no_trade(self):
        m = FakeMarket(fail=True)
        p = self.pp(m)
        with self.assertRaises(PaperError) as c:
            run(p.open(OWNER, book="experimental", strategy="s", version="1", symbol="BTCUSD", usd=100))
        self.assertEqual(c.exception.code, "DATA_UNAVAILABLE")
        self.assertEqual(run(p.mark(OWNER, "experimental"))["cash_usd"], 10_000)

    def test_non_owner_denied_before_any_data_access(self):
        m = FakeMarket()
        p = self.pp(m)
        for uid in (123, None, "9002x"):
            with self.subTest(uid=uid), self.assertRaises(PaperError) as c:
                run(p.open(uid, book="experimental", strategy="s", version="1", symbol="BTCUSD", usd=100))
            self.assertEqual(c.exception.code, "NOT_OWNER")
            with self.assertRaises(PaperError):
                run(p.mark(uid, "experimental"))
        self.assertEqual(m.calls, 0)

    def test_mode_switch_off_blocks(self):
        with mock.patch.dict(os.environ, {"PRIVATE_MODES_DENY": "private_paper_trading"}):
            from market_data.rights import ModeDenied
            with self.assertRaises(ModeDenied):
                run(self.pp().open(OWNER, book="experimental", strategy="s", version="1", symbol="BTCUSD", usd=100))

    def test_journal_is_append_only(self):
        import sqlite3
        p = self.pp()
        run(p.open(OWNER, book="experimental", strategy="s", version="1", symbol="BTCUSD", usd=100))
        with p._db() as con:
            for sql in ("DELETE FROM fills", "UPDATE events SET kind='x'", "DELETE FROM positions"):
                with self.subTest(sql=sql), self.assertRaises(sqlite3.DatabaseError):
                    con.execute(sql)


if __name__ == "__main__":
    unittest.main()
