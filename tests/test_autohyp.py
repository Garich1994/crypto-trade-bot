"""Автогипотезы Strategy Lab: ограниченный выбор, без повторов, предрегистрация, бюджет, эталон «без сделок»."""
from __future__ import annotations

import os
import shutil
import tempfile
import unittest

import numpy as np

from economics import Venue
from strategy_lab.autohyp import (CATALOG, MAX_NEW_PER_RUN, run, select, weights_inverse_vol, weights_risk_onoff,
                                  weights_vol_target)
from strategy_lab.lowfreq import DAY_MS, LowFreqConfig, Panel
from strategy_lab.registry import Registry


def panel(n=1100, seed=5):
    rng = np.random.default_rng(seed)
    syms = ["BTCUSDT", "ETHUSDT", "SOLUSDT"]
    c = 100 * np.exp(np.cumsum(rng.normal(0.0004, [0.03, 0.04, 0.05], size=(n, 3)), axis=0))
    days = np.arange(n, dtype=np.int64) * DAY_MS + 1_546_300_800_000            # с 2019-01-01
    return Panel(days, syms, c, c * 1.01, c * 0.99, c, np.full_like(c, 1e6), "synthetic_test")


class Weights(unittest.TestCase):
    def test_vol_target_bounds_and_scaling(self):
        p = panel()
        lo, hi = weights_vol_target(p, target=0.2), weights_vol_target(p, target=0.6)
        self.assertTrue(np.all((lo >= 0) & (lo <= 1)))
        self.assertTrue(np.all(lo[:, 1:] == 0))                                    # только якорь BTC
        self.assertGreaterEqual(hi[200:, 0].mean(), lo[200:, 0].mean())
        # σ BTC в панели 3%/день ≈ 57% годовых → при цели 40% доля ≈ 0,7 (ловит двойной перевод в годовые)
        self.assertAlmostEqual(float(np.median(weights_vol_target(p, target=0.4)[200:, 0])), 0.4 / (0.03 * 365 ** 0.5),
                               delta=0.08)

    def test_inverse_vol_sums_to_one(self):
        w = weights_inverse_vol(panel(), lookback=30)
        s = w[100:].sum(axis=1)
        self.assertTrue(np.allclose(s, 1.0))
        self.assertGreater(w[100:, 0].mean(), w[100:, 2].mean())                  # менее волатильный — больше доля

    def test_risk_onoff_has_no_lookahead(self):
        p = panel()
        w1 = weights_risk_onoff(p, lookback=28)
        p2 = Panel(p.days, p.symbols, p.open, p.high, p.low, p.close.copy(), p.volume, p.source)
        p2.close[800:] *= 3.0                                                       # меняем только «будущее»
        w2 = weights_risk_onoff(p2, lookback=28)
        self.assertTrue(np.array_equal(w1[:800], w2[:800]))


class Selection(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.reg = Registry(os.path.join(self.dir, "lab.db"))

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_cap_and_no_repeat(self):
        chosen, skipped = select(self.reg, cap=2)
        self.assertEqual(len(chosen), 2)
        self.assertTrue(any("лимит" in s["reason"] for s in skipped))
        cfg = LowFreqConfig(is_range=(1_546_300_800_000, 1_546_300_800_000 + 700 * DAY_MS),
                            oos_range=(1_546_300_800_000 + 700 * DAY_MS, 1_546_300_800_000 + 1100 * DAY_MS))
        rep = run(panel(), cfg, venue=Venue.of("gemini"), registry=self.reg, data_source="synthetic_test",
                  cap=MAX_NEW_PER_RUN)
        self.assertEqual(len(rep["results"]), len(CATALOG))
        self.assertEqual(len(rep["auto_plan"]["templates"]), len(CATALOG))
        self.assertTrue(all(t["rationale"] for t in rep["auto_plan"]["templates"]))
        self.assertIn("within", rep["budget"])
        self.assertEqual(rep["benchmark_no_trade"]["total_return"], 0.0)
        again = run(panel(), cfg, venue=Venue.of("gemini"), registry=self.reg, data_source="synthetic_test")
        self.assertEqual(again["status"], "nothing_new")                           # повтор не исследуется
        self.assertEqual(len(again["plan"]["skipped"]), len(CATALOG))


if __name__ == "__main__":
    unittest.main()
