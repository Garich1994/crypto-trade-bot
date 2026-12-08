"""Сводка контуров: раздельный учёт, без символов и цен; нет журнала — «не подключён», а не ноль."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from brokers.alpaca.paper import PaperDecision, PaperLedger
from brokers.contours import assert_same_contour
from brokers.summary import contours_summary


class Summary(unittest.TestCase):
    def test_not_connected_then_ledger_counts_without_symbols(self):
        with tempfile.TemporaryDirectory() as d:
            env = {"BROKERS_DATA_DIR": d, "ALPACA_PAPER_EXECUTION": "1"}
            rows = {r["contour"]: r for r in contours_summary(env)}
            self.assertEqual(rows["mt5_demo"]["status"], "not_connected")
            self.assertFalse(rows["mt5_demo"]["execution_enabled"])
            self.assertEqual(rows["internal_paper"]["accounting"], "virtual_accounts")
            led = PaperLedger(Path(d) / "alpaca_paper.db", clock=lambda: 1796742000.0)
            led.insert(PaperDecision("a", "NVDA", "buy", 1, 137.0, 146.0, "s", "r"), {})
            led.update("a", state="open")
            led.snapshot({"cash": 99860.0, "equity": 100012.5, "last_equity": 100000.0})
            led._con.close()
            rows = {r["contour"]: r for r in contours_summary(env)}
            a = rows["alpaca_paper"]
            self.assertEqual((a["status"], a["open_positions"], a["equity_usd"]), ("ledger", 1, 100012.5))
            self.assertTrue(a["execution_enabled"])
            raw = json.dumps(list(rows.values()))
            for banned in ("NVDA", "\"symbol\"", "price", "quote"):
                self.assertNotIn(banned, raw)

    def test_contours_never_summed(self):
        with self.assertRaises(ValueError):
            assert_same_contour("mt5_demo", "alpaca_paper")


if __name__ == "__main__":
    unittest.main()
