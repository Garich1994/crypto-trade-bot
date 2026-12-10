"""Движок портфельного бэктеста (strategy_lab/portfolio.py): дрейф весов, исполнение на следующей сессии актива,
издержки, финансирование, снятие с торгов, отсутствие заглядывания вперёд (инвариантность префикса), метрики,
бутстреп и случайные контроли."""
import math
import unittest

import numpy as np

from strategy_lab import portfolio as P


def _panel(close, days=None, cost=None, **kw):
    close = np.asarray(close, float)
    t, n = close.shape
    days = np.arange(t) + 20000 if days is None else np.asarray(days)
    c = {"base": np.full((t, n), cost or 0.0)}
    return P.Panel(days, [f"A{i}" for i in range(n)], close, c, **kw)


class FfillTest(unittest.TestCase):
    def test_ffill_and_last_index(self):
        a = np.array([[np.nan, 1.0], [2.0, np.nan], [np.nan, np.nan], [3.0, 4.0]])
        f = P.ffill(a)
        self.assertTrue(np.isnan(f[0, 0]))
        self.assertEqual(f[2].tolist(), [2.0, 1.0])
        li = P.last_own_index(np.isfinite(a))
        self.assertEqual(li[:, 0].tolist(), [-1, 1, 1, 3])
        self.assertEqual(li[:, 1].tolist(), [0, 0, 0, 3])

    def test_returns_zero_without_bar(self):
        p = _panel([[100, 10], [110, np.nan], [121, 12]])
        self.assertAlmostEqual(p.ret[1, 0], 0.10)
        self.assertEqual(p.ret[1, 1], 0.0)
        self.assertAlmostEqual(p.ret[2, 1], 0.2)          # от последнего собственного закрытия


class ScheduleTest(unittest.TestCase):
    def test_month_boundaries(self):
        d0 = int(np.datetime64("2024-01-29", "D").astype(np.int64))
        days = np.arange(d0, d0 + 40)
        t = P.decision_indices(days, "M", 0)
        self.assertEqual([P._iso_day(days[i]) for i in t], ["2024-01-31", "2024-02-29"])

    def test_week_boundaries(self):
        d0 = int(np.datetime64("2024-01-01", "D").astype(np.int64))  # понедельник
        days = np.arange(d0, d0 + 15)
        t = P.decision_indices(days, "W", 0)
        self.assertEqual([P._iso_day(days[i]) for i in t], ["2024-01-07", "2024-01-14"])

    def test_split_day(self):
        d0 = int(np.datetime64("2004-01-01", "D").astype(np.int64))
        d1 = int(np.datetime64("2026-12-08", "D").astype(np.int64))
        self.assertEqual(P._iso_day(P.split_day(d0, d1, 0.7)), "2020-01-01")


class SimulateTest(unittest.TestCase):
    def test_cost_and_turnover_on_execution(self):
        p = _panel([[100.0], [100.0], [100.0], [100.0]], cost=0.001)
        res = P.simulate(p, [(0, np.array([1.0])), (2, np.array([0.0]))], start=1)
        self.assertAlmostEqual(res.cost[0, 0], 0.001)
        self.assertAlmostEqual(res.net[0, 0], -0.001)
        self.assertAlmostEqual(res.turnover[0, 0], 1.0)
        self.assertAlmostEqual(res.turnover[0, 2], 1.0)      # решение в t=2 исполняется в t=3
        self.assertAlmostEqual(res.net_exp[0, 2], 0.0)
        self.assertAlmostEqual(res.gross.sum(), 0.0)

    def test_gross_minus_cost_equals_net(self):
        rng = np.random.default_rng(1)
        close = 100 * np.cumprod(1 + rng.normal(0, 0.01, (60, 3)), axis=0)
        p = _panel(close, cost=0.0005)
        dec = [(t, rng.normal(0, 0.5, 3)) for t in range(5, 59, 5)]
        res = P.simulate(p, dec, start=6)
        np.testing.assert_allclose(res.net, res.gross - res.cost + res.fin)
        self.assertTrue(np.all(res.cost >= 0))

    def test_weights_drift_between_rebalances(self):
        p = _panel([[100, 100], [100, 100], [200, 100], [200, 110]])
        res = P.simulate(p, [(0, np.array([0.5, 0.5]))], start=1)
        self.assertAlmostEqual(res.gross[0, 1], 0.5)          # 0.5 × 100 %
        self.assertAlmostEqual(res.gross[0, 2], 0.1 / 3)      # вес B после дрейфа = 1/3
        self.assertAlmostEqual(res.net_exp[0, 2], 1.0)

    def test_execution_on_next_own_bar_of_each_asset(self):
        close = np.array([[100, 100], [101, np.nan], [102, 103], [103, np.nan]], float)
        p = _panel(close, cost=0.01)
        res = P.simulate(p, [(0, np.array([1.0, 1.0]))], start=1)
        self.assertAlmostEqual(res.turnover[0, 0], 1.0)       # A — следующая сессия (t=1)
        self.assertAlmostEqual(res.turnover[0, 1], 1.0)       # B — первый собственный бар после решения (t=2)
        self.assertAlmostEqual(res.gross[0, 1], 102 / 101 - 1)   # рост B в t=2 не получен: B ещё не держали

    def test_new_decision_replaces_unexecuted(self):
        close = np.array([[100, 100], [100, np.nan], [100, np.nan], [100, 100]], float)
        p = _panel(close)
        res = P.simulate(p, [(0, np.array([0.0, 1.0])), (1, np.array([0.0, 0.5]))], start=1)
        self.assertAlmostEqual(res.net_exp[0, -1], 0.5)

    def test_financing_and_margin(self):
        close = np.full((4, 2), 100.0)
        days = np.array([20000, 20001, 20002, 20005])
        fs = np.full((4, 2), -0.0002)
        p = P.Panel(days, ["L", "S"], close, {"base": np.zeros((4, 2))}, {"base": np.zeros((4, 2))}, {"base": fs},
                    np.array([True, True]), {"base": 0.0365})
        res = P.simulate(p, [(0, np.array([1.5, -0.5]))], start=1)
        # t=2: держим L 1.5 (за деньги, превышение 0.5) и S −0.5
        self.assertAlmostEqual(res.fin[0, 1], -0.5 * 0.0002 - 0.5 * 0.0365 / 365)
        # 3 календарных дня; веса чуть выросли после расхода предыдущего дня (доля от меньшего капитала)
        self.assertAlmostEqual(res.fin[0, 2], -0.5 * 0.0002 - 0.5 * 0.0365 * 3 / 365, delta=1e-6)

    def test_stale_asset_is_liquidated(self):
        close = np.array([[100.0], [100.0], [90.0]] + [[np.nan]] * 10, float)
        p = _panel(close, cost=0.001)
        res = P.simulate(p, [(0, np.array([1.0]))], start=1)
        self.assertEqual(res.stale_events, 1)
        i = int(np.flatnonzero(res.turnover[0, 1:])[0]) + 1
        self.assertEqual(i, 9)                                # день 10 (последний бар — день 2, > 7 дней)
        self.assertAlmostEqual(res.cost[0, i], 0.003)         # издержки × 3
        self.assertAlmostEqual(res.net_exp[0, -1], 0.0)

    def test_batch_equals_single(self):
        rng = np.random.default_rng(3)
        close = 100 * np.cumprod(1 + rng.normal(0, 0.01, (80, 4)), axis=0)
        close[rng.random((80, 4)) < 0.1] = np.nan
        close[0] = 100
        p = _panel(close, cost=0.0007)
        ts = list(range(4, 79, 7))
        tg = [rng.normal(0, 0.4, (3, 4)) for _ in ts]
        batch = P.simulate(p, list(zip(ts, tg)), start=5)
        for r in range(3):
            one = P.simulate(p, [(t, g[r]) for t, g in zip(ts, tg)], start=5)
            np.testing.assert_allclose(batch.net[r], one.net[0], atol=1e-14)
            np.testing.assert_allclose(batch.turnover[r], one.turnover[0], atol=1e-14)


class NoLookAheadTest(unittest.TestCase):
    """Результат на обрезанной панели совпадает с началом результата на полной (префикс)."""

    @staticmethod
    def _synthetic():
        rng = np.random.default_rng(11)
        t, n = 700, 6
        close = 50 * np.cumprod(1 + rng.normal(0.0003, 0.015, (t, n)), axis=0)
        close[rng.random((t, n)) < 0.15] = np.nan
        close[:30, 5] = np.nan                                  # актив появляется позже
        d0 = int(np.datetime64("2020-01-01", "D").astype(np.int64))
        cost = {"base": np.full((t, n), 0.0008)}
        return P.Panel(np.arange(d0, d0 + t), [f"X{i}" for i in range(n)], close, cost)

    @staticmethod
    def _mom(panel, t):
        px = panel.px                                           # строки ≤ t (протяжка — только прошлое)
        j = max(0, t - 60)
        sc = px[t] / px[j] - 1
        ok = np.isfinite(sc)
        w = np.zeros(panel.N)
        w[ok] = np.sign(sc[ok]) / max(1, ok.sum())
        return w

    @staticmethod
    def _peek(panel, t):
        px = panel.px
        nxt = min(t + 1, panel.T - 1)                           # ЗАГЛЯДЫВАЕТ в завтрашнюю цену
        sc = px[nxt] / px[t] - 1
        return np.where(np.isfinite(sc), np.sign(sc), 0.0) / panel.N

    def _compare(self, fn):
        full = self._synthetic()
        r_full, _ = P.run(full, fn, "W", 80)
        diffs = []
        for cut in (200, 333, 501, 650):
            part = full.slice(0, cut)
            r_part, _ = P.run(part, fn, "W", 80)
            n = len(r_part.days)
            diffs.append(float(np.max(np.abs(r_full.net[0, :n] - r_part.net[0]))))
        return diffs

    def test_prefix_invariance(self):
        self.assertEqual(max(self._compare(self._mom)), 0.0)

    def test_decision_level_check(self):
        full = self._synthetic()
        ok = P.check_no_lookahead(full, self._mom, "W", 80, n_sample=25, seed=1)
        self.assertTrue(ok["ok"], ok)
        bad = P.check_no_lookahead(full, self._peek, "W", 80, n_sample=25, seed=1)
        self.assertFalse(bad["ok"])                              # правило, читающее завтрашнюю цену, ловится
        self.assertGreater(bad["mismatches"], 0)


class MetricsTest(unittest.TestCase):
    def test_drawdown_and_monthly(self):
        self.assertAlmostEqual(P.max_drawdown(np.array([0.1, -0.5, 0.2])), -0.5)
        d0 = int(np.datetime64("2024-01-30", "D").astype(np.int64))
        k, m = P.monthly(np.arange(d0, d0 + 3), np.array([0.1, 0.1, 0.1]))
        self.assertEqual(len(m), 2)
        self.assertAlmostEqual(m[0], 1.1 * 1.1 - 1)

    def test_metrics_fields(self):
        rng = np.random.default_rng(5)
        d0 = int(np.datetime64("2010-01-01", "D").astype(np.int64))
        days = np.arange(d0, d0 + 3000)
        x = rng.normal(0.0004, 0.01, 3000)
        m = P.metrics(days, x, gross=x + 0.0001, cost=np.full(3000, 0.0001), turnover=np.zeros(3000),
                      boot={"reps": 300, "seed": 1, "mean_block": 3})
        self.assertGreater(m["months"], 90)
        self.assertLess(m["max_dd"], 0)
        lo, hi = m["bootstrap"]["sharpe_ci"]
        self.assertLess(lo, m["sharpe"])
        self.assertGreater(hi, m["sharpe"])
        self.assertAlmostEqual(m["ann_vol"], 0.01 * math.sqrt(365.25), delta=0.02)

    def test_boot_ci_deterministic(self):
        m = np.random.default_rng(2).normal(0.01, 0.03, 120)
        a = P.boot_ci(m, reps=200, seed=4)
        b = P.boot_ci(m, reps=200, seed=4)
        self.assertEqual(a, b)
        self.assertLess(a["mean_ci"][0], 0.12)
        self.assertGreater(a["mean_ci"][1], 0.12 * 0.5)


class ControlsTest(unittest.TestCase):
    def test_random_topk_matches_positions_and_eligibility(self):
        rng = np.random.default_rng(0)
        held, elig = [], []
        for i in range(30):
            e = np.sort(rng.choice(20, 12, replace=False))
            elig.append(e)
            held.append(e[: rng.integers(0, 6)])
        out = P.random_topk(held, elig, 5, 50, 9, 20)
        for i, W in enumerate(out):
            cnt = (W > 0).sum(axis=1)
            self.assertTrue(np.all(cnt == len(held[i])))
            self.assertTrue(np.all(np.isin(np.flatnonzero(W.any(axis=0)), elig[i])))
            self.assertTrue(np.allclose(W[W > 0], 0.2))

    def test_random_long_short_disjoint(self):
        elig = [np.arange(15)] * 10
        lo = [np.arange(5)] * 10
        sh = [np.arange(10, 15)] * 10
        out = P.random_long_short(lo, sh, elig, 5, 20, 3, 15)
        for W in out:
            self.assertTrue(np.all((W > 0).sum(axis=1) == 5))
            self.assertTrue(np.all((W < 0).sum(axis=1) == 5))
            self.assertTrue(np.allclose(W.sum(axis=1), 0.0))

    def test_random_signs_match_flip_rate_and_long_share(self):
        mags = np.ones((4000, 3))
        out = P.random_signs(mags, {"p_flip": 0.2, "q_long": 0.7}, 2, 5)
        prm = P.sign_chain_params(out[:, 0, :])
        self.assertAlmostEqual(prm["p_flip"], 0.2, delta=0.03)
        self.assertAlmostEqual(prm["q_long"], 0.7, delta=0.05)
        np.testing.assert_allclose(np.abs(out), 1.0)


if __name__ == "__main__":
    unittest.main()
