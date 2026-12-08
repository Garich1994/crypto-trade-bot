"""Монте-Карло и консервативное ранжирование: воспроизводимость, парность с эталоном, честная сортировка."""
from __future__ import annotations

import unittest

import numpy as np

from strategy_lab.montecarlo import block_indices, log_returns, mc_summary, rank


def walk(seed, n=400, drift=0.0, vol=0.02):
    rng = np.random.default_rng(seed)
    return 10_000 * np.exp(np.cumsum(rng.normal(drift, vol, n)))


class MonteCarlo(unittest.TestCase):
    def test_reproducible_with_seed(self):
        eq = walk(1)
        self.assertEqual(mc_summary(eq, seed=5), mc_summary(eq, seed=5))
        self.assertNotEqual(mc_summary(eq, seed=5)["total_return"], mc_summary(eq, seed=6)["total_return"])

    def test_block_indices_are_contiguous_blocks(self):
        idx = block_indices(100, 3, seed=1, b=5)
        self.assertEqual(idx.shape, (3, 100))
        self.assertTrue(np.all(np.diff(idx[:, :5], axis=1) == 1))          # первый блок — подряд идущие дни
        self.assertTrue(idx.min() >= 0 and idx.max() < 100)

    def test_constant_growth_has_no_spread(self):
        eq = 100 * 1.001 ** np.arange(200)
        s = mc_summary(eq, n_paths=200)
        self.assertEqual(s["total_return"]["p05"], s["total_return"]["p95"])
        self.assertEqual(s["max_drawdown"]["p95"], 0.0)

    def test_identical_to_benchmark_is_never_better(self):
        eq = walk(2)
        s = mc_summary(eq, eq, n_paths=300)
        self.assertEqual(s["excess_vs_benchmark"]["p50"], 0.0)
        self.assertEqual(s["share_not_better"], 1.0)

    def test_pairing_removes_common_market_factor(self):
        market = walk(3, vol=0.04)
        strat = market * 1.0002 ** np.arange(len(market))                     # рынок + малая постоянная добавка
        s = mc_summary(strat, market, n_paths=500)
        self.assertGreater(s["excess_vs_benchmark"]["p05"], 0)                 # без парности шум рынка скрыл бы
        self.assertEqual(s["share_not_better"], 0.0)

    def test_bad_input(self):
        with self.assertRaises(ValueError):
            log_returns([100])
        with self.assertRaises(ValueError):
            mc_summary(walk(1, n=50), walk(2, n=60))


class Ranking(unittest.TestCase):
    def test_conservative_order_and_family_size(self):
        market = walk(4)
        good = market * 1.0003 ** np.arange(len(market))
        noisy = market * np.exp(np.cumsum(np.random.default_rng(9).normal(0.0004, 0.03, len(market))))
        res = [{"id": "same", "mc": mc_summary(market, market)},
               {"id": "good", "mc": mc_summary(good, market)},
               {"id": "noisy", "mc": mc_summary(noisy, market)},
               {"id": "broken", "mc": {}}]
        r = rank(res)
        self.assertEqual(r["tested"], 4)
        self.assertEqual(r["ranked"], 3)
        self.assertEqual(r["rows"][0]["id"], "good")                           # устойчивая добавка выше шума
        self.assertTrue(r["rows"][0]["robust"])
        self.assertFalse(next(x for x in r["rows"] if x["id"] == "same")["robust"])
        self.assertIn("проверено конфигураций: 4", r["note"])


if __name__ == "__main__":
    unittest.main()
