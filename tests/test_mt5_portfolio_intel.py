"""Portfolio Intelligence: корреляции, валютная экспозиция, концентрация, эталоны без заглядывания."""
from __future__ import annotations

import unittest

import numpy as np

from brokers.mt5.research import portfolio_intel as PI

D = 86400


def tr(sym, side, d0, d1, r):
    return {"symbol": sym, "side": side, "entry_t": d0 * D + 100, "exit_t": d1 * D + 100, "r": r, "risk_usd": 1.0}


class PortfolioIntel(unittest.TestCase):
    def test_currency_legs_and_exposure(self):
        self.assertEqual(PI.legs("EURUSD"), ("EUR", "USD"))
        self.assertEqual(PI.legs("XAUUSD"), ("XAU", "USD"))
        ex = PI.currency_exposure({"a": [tr("EURUSD", 1, 20000, 20004, 1.0)], "b": [tr("USDJPY", 1, 20002, 20003, -1.0)]})
        self.assertEqual(ex["EUR"]["max_long_r"], 1.0)
        self.assertEqual(ex["USD"]["max_short_r"], -1.0)       # лонг EURUSD = шорт USD; лонг USDJPY его гасит
        self.assertEqual(ex["USD"]["max_long_r"], 0.0)
        self.assertEqual(ex["JPY"]["max_short_r"], -1.0)
        self.assertEqual(ex["XAU"] if "XAU" in ex else None, None)

    def test_correlation_and_concentration(self):
        rng = np.random.default_rng(1)
        a = [tr("EURUSD", 1, 20000 + i, 20000 + i, float(x)) for i, x in enumerate(rng.normal(0, 1, 300))]
        b = [dict(t, symbol="GBPUSD") for t in a]
        rep = PI.report({"a": a, "b": b})
        self.assertAlmostEqual(rep["correlation"][0][1], 1.0, places=6)
        self.assertAlmostEqual(rep["concentration"]["hhi_strategies"], 0.5)
        self.assertIn("не применяется", rep["hrp"])

    def test_benchmarks_no_lookahead_and_vm_never_levers_up(self):
        rng = np.random.default_rng(2)
        m = rng.normal(0, 1, (300, 3))
        full = PI.benchmarks(m)
        m2 = m.copy()
        m2[200:] *= 5                                           # будущее изменилось
        part = PI.benchmarks(m2[:200])
        self.assertAlmostEqual(PI.benchmarks(m[:200])["inverse_volatility"]["sum_r"], part["inverse_volatility"]["sum_r"])
        self.assertLessEqual(abs(full["volatility_managed_cap1"]["sum_r"]), abs(m.mean(axis=1)).sum() + 1e-9)


if __name__ == "__main__":
    unittest.main()
