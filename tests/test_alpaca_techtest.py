"""Техническая проверка Alpaca Paper на подменном API: полный проход, закрытый рынок, чужая позиция, сбой с очисткой."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from brokers.alpaca import techtest
from brokers.alpaca.http import AlpacaHTTP, RateLimiter
from tests.fake_alpaca import FakeAlpaca

NOW = 1796742060.0
ENV = {"ALPACA_PAPER_EXECUTION": "1"}


class TechTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.f = FakeAlpaca()
        self.http = AlpacaHTTP("PKTEST", "SECRETTEST", transport=self.f, limiter=RateLimiter(per_min=10_000))

    def tearDown(self):
        self.tmp.cleanup()

    def run_it(self):
        return techtest.run(self.http, Path(self.tmp.name), symbol="SPY", env=dict(ENV), clock=lambda: NOW,
                            sleep=lambda s: None)

    def test_full_pass_seven_checks_and_no_leftovers(self):
        r = self.run_it()
        self.assertTrue(r["passed"], r)
        self.assertEqual([c["name"] for c in r["checks"]],
                         ["preflight", "open_with_stops", "duplicate_blocked", "restart_recovery", "close_reconciled",
                          "emergency_stop", "no_leftovers"])
        self.assertTrue(all(c["ok"] for c in r["checks"]))
        self.assertFalse(r["real_money"])
        self.assertEqual(self.f.positions, {})
        self.assertEqual(sum(1 for m, u in self.f.calls if m == "POST" and u.endswith("/v2/orders")), 4)   # 2 входа + 2 закрытия
        self.assertNotIn("SECRETTEST", repr(r))
        self.assertFalse(any("//api.alpaca.markets" in u for _, u in self.f.calls))

    def test_closed_market_sends_no_order(self):
        self.f.market_open = False
        r = self.run_it()
        self.assertFalse(r["passed"])
        self.assertEqual(r["failed_at"], "MARKET_CLOSED")
        self.assertEqual(sum(1 for m, u in self.f.calls if m == "POST"), 0)

    def test_foreign_position_blocks_start(self):
        self.f.positions["SPY"] = {"symbol": "SPY", "qty": "3", "unrealized_pl": "0"}
        r = self.run_it()
        self.assertFalse(r["passed"])
        self.assertEqual(r["failed_at"], "PREFLIGHT")
        self.assertEqual(sum(1 for m, u in self.f.calls if m == "POST"), 0)
        self.assertEqual(len(self.f.positions), 1)                     # чужая позиция не тронута

    def test_symbol_must_be_liquid_etf(self):
        with self.assertRaises(ValueError):
            techtest.run(self.http, Path(self.tmp.name), symbol="NVDA", env=dict(ENV))


if __name__ == "__main__":
    unittest.main()
