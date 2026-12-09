"""Эталонные тесты статистики переобучения (strategy_lab/overfit.py)."""
from __future__ import annotations

import math
import unittest
from itertools import combinations

import numpy as np

from strategy_lab import overfit as O


class NormalAndPSR(unittest.TestCase):
    def test_ndtri_reference_values(self):
        for p, z in ((0.975, 1.959963984540054), (0.5, 0.0), (0.001, -3.090232306167813), (0.9999, 3.719016485455709)):
            self.assertAlmostEqual(O._ndtri(p), z, places=7)
            self.assertAlmostEqual(O.norm_cdf(z), p, places=9)

    def test_psr_normal_case_closed_form(self):
        sr, t = 0.1, 252
        expect = O.norm_cdf(sr * math.sqrt(t - 1) / math.sqrt(1 + sr * sr / 2))
        self.assertAlmostEqual(O.psr(sr, t), expect, places=12)
        self.assertAlmostEqual(O.psr(0.0, 100), 0.5, places=12)
        # отрицательная асимметрия и толстые хвосты уменьшают уверенность
        self.assertLess(O.psr(sr, t, skew=-2, kurt=10), O.psr(sr, t))

    def test_expected_max_sr_matches_monte_carlo(self):
        rng = np.random.default_rng(5)
        for n in (10, 100, 1000):
            sims = rng.normal(0, 1, (4000, n)).max(axis=1).mean()
            self.assertAlmostEqual(O.expected_max_sr(n, 1.0) / sims, 1.0, delta=0.03, msg=n)
        self.assertEqual(O.expected_max_sr(1, 1.0), 0.0)
        self.assertAlmostEqual(O.expected_max_sr(100, 4.0), 2 * O.expected_max_sr(100, 1.0), places=12)

    def test_dsr_penalizes_many_trials(self):
        rng = np.random.default_rng(1)
        x = rng.normal(0.15, 1, 500)
        one = O.dsr(x, 1, 0.0)["dsr"]
        many = O.dsr(x, 1000, 1 / 500)["dsr"]
        self.assertGreater(one, 0.9)
        self.assertLess(many, one)

    def test_n_effective(self):
        rng = np.random.default_rng(2)
        base = rng.normal(size=(400, 1))
        same = np.hstack([base + 1e-6 * rng.normal(size=(400, 1)) for _ in range(10)])
        indep = rng.normal(size=(400, 10))
        self.assertLess(O.n_effective(same), 1.1)
        self.assertGreater(O.n_effective(indep), 8.5)


class CSCV(unittest.TestCase):
    def test_noise_configs_pbo_near_half(self):
        rng = np.random.default_rng(3)
        m = rng.normal(0, 1, (400, 30))
        r = O.cscv_pbo(m, s=10)
        self.assertEqual(r["splits"], 252)
        self.assertTrue(0.3 < r["pbo"] < 0.75, r["pbo"])

    def test_real_edge_pbo_near_zero(self):
        rng = np.random.default_rng(4)
        m = rng.normal(0, 1, (400, 30))
        m[:, 7] += 0.6
        self.assertLess(O.cscv_pbo(m, s=10)["pbo"], 0.05)

    def test_hand_example(self):
        # 4 наблюдения на блок, S=2 → 2 разбиения; конфигурация 0 лучше в блоке A, 1 — в блоке B
        a = np.array([[1.0, 0.1], [1.1, 0.0], [0.9, 0.2], [1.2, 0.1]])
        b = np.array([[0.0, 1.0], [0.1, 1.1], [0.2, 0.9], [0.1, 1.2]])
        r = O.cscv_pbo(np.vstack([a, b]), s=2)
        self.assertEqual(r["splits"], 2)
        self.assertEqual(r["pbo"], 1.0)                 # выбранная на обучении всегда худшая на проверке

    def test_needs_enough_data(self):
        self.assertIsNone(O.cscv_pbo(np.zeros((10, 3)), s=10)["pbo"])


class CPCV(unittest.TestCase):
    def test_split_and_path_counts(self):
        n, k = 6, 2
        e = np.arange(0, 600, 5)
        x = e + 3
        sp = O.cpcv_splits(e, x, n, k, t0=0, t1=600)
        self.assertEqual(len(sp), 15)
        paths = O.cpcv_paths(n, k)
        self.assertEqual(len(paths), k * 15 // n)               # φ = k·C(N,k)/N = 5
        combs = list(combinations(range(n), k))
        for path in paths:                                     # каждая группа в своём разбиении — в проверке
            for g, si in enumerate(path):
                self.assertIn(g, combs[si])
        for g in range(n):                                     # каждая группа в проверке C(N−1,k−1) раз
            self.assertEqual(sum(g in c for c in combs), math.comb(n - 1, k - 1))

    def test_purge_and_embargo(self):
        e = np.array([0, 90, 100, 150, 195, 205, 230, 300])
        x = np.array([10, 110, 120, 160, 210, 215, 240, 310])
        sp = O.cpcv_splits(e, x, 4, 1, embargo_s=30, t0=0, t1=400)
        s1 = sp[1]                                             # проверка — группа 1: [100, 200)
        self.assertTrue(s1["test"][2] and s1["test"][3] and s1["test"][4])
        self.assertFalse(s1["train"][1])                       # 90→110 пересекает проверку — purge
        self.assertFalse(s1["train"][5])                       # 205 в embargo [200, 230)
        self.assertTrue(s1["train"][6])                        # 230 — уже после embargo
        self.assertTrue(s1["train"][0])
        self.assertFalse(np.any(s1["train"] & s1["test"]))

    def test_cpcv_select_finds_true_edge(self):
        rng = np.random.default_rng(8)
        e = np.sort(rng.integers(0, 10_000_000, 600))
        cfgs = []
        for j in range(4):
            r = rng.normal(0.25 if j == 2 else 0.0, 1, 600)
            cfgs.append({"params": {"j": j}, "entry_t": e, "exit_t": e + 1000, "r": r})
        res = O.cpcv_select(cfgs, 6, 2)
        self.assertEqual(res["paths"], 5)
        self.assertGreaterEqual(res["share_paths_positive"], 0.8)
        self.assertTrue(all(p == {"j": 2} for p in res["selected_per_split"]))


class BootstrapTests(unittest.TestCase):
    def test_stationary_indices_shape_and_continuity(self):
        idx = O.stationary_indices(200, 50, 1, mean_block=10)
        self.assertEqual(idx.shape, (50, 200))
        cont = np.mean(np.diff(idx, axis=1) % 200 == 1)
        self.assertGreater(cont, 0.85)                         # средний блок 10 → ~90 % переходов внутри блока

    def test_romano_wolf_null_and_edge(self):
        rng = np.random.default_rng(10)
        x = rng.normal(0, 1, (300, 8))
        x[:, 0] += 0.35
        r = O.romano_wolf(x, n_boot=500, seed=3)
        self.assertLess(r["p_adjusted"][0], 0.01)
        self.assertTrue(all(p > 0.05 for p in r["p_adjusted"][1:]))
        for pr, pa in zip(r["p_raw"], r["p_adjusted"]):
            self.assertGreaterEqual(pa + 1e-12, pr)            # поправка не уменьшает p

    def test_hansen_spa(self):
        rng = np.random.default_rng(12)
        null = rng.normal(0, 1, (300, 10))
        r0 = O.hansen_spa(null, n_boot=500, seed=1)
        self.assertGreater(r0["p_consistent"], 0.05)
        self.assertLessEqual(r0["p_lower"], r0["p_consistent"] + 1e-12)
        self.assertLessEqual(r0["p_consistent"], r0["p_upper"] + 1e-12)
        edge = null.copy()
        edge[:, 3] += 0.4
        self.assertLess(O.hansen_spa(edge, n_boot=500, seed=1)["p_consistent"], 0.01)

    def test_weekly_matrix(self):
        w = 7 * 86400
        m = O.weekly_matrix([(np.array([w * 10 + 5, w * 10 + 9, w * 12]), np.array([1.0, -0.5, 2.0])),
                             (np.array([]), np.array([]))], w * 10, w * 12 + 1)
        self.assertEqual(m.shape, (3, 2))
        self.assertEqual(m[0, 0], 0.5)
        self.assertEqual(m[2, 0], 2.0)
        self.assertEqual(m[:, 1].sum(), 0)


class RegistryP1(unittest.TestCase):
    def test_series_trials_catalog(self):
        import tempfile
        from pathlib import Path
        from strategy_lab.registry import Registry, RegistryError
        with tempfile.TemporaryDirectory() as d:
            reg = Registry(Path(d) / "r.db")
            se = reg.create_series("trend", "тренды на разных горизонтах")
            reg.link_study("st_1", se)
            self.assertEqual(reg.series()[0]["studies"], ["st_1"])
            reg.record_trials("scratch", 28, "временный реестр 30m, OOS не открывался")
            reg.record_trials("unknown_history", 1, "ранние ручные прогоны без журнала — нижняя граница")
            tt = reg.total_trials()
            self.assertEqual(tt["outside_registry_lower_bound"], 29)
            self.assertEqual(tt["total_trials_lower_bound"], 29)
            import sqlite3
            con = sqlite3.connect(Path(d) / "r.db")
            with self.assertRaises(sqlite3.DatabaseError):
                con.execute("DELETE FROM trial_ledger")
            con.close()
            reg.catalog_upsert("tsmom|1d", family="tsmom", tf="1d", rationale="r", status="proposed", source="t",
                               actor="test")
            reg.catalog_upsert("tsmom|1d", family="tsmom", tf="1d", rationale="r", status="rejected", source="t",
                               actor="test", reason="OOS ≤ 0")
            self.assertEqual(reg.catalog_item("tsmom|1d")["status"], "rejected")
            with self.assertRaises(RegistryError):
                reg.catalog_upsert("x", family="x", tf="1d", rationale="r", status="bogus", source="t", actor="t")


if __name__ == "__main__":
    unittest.main()
