"""Тесты проверки достоверности (strategy_lab/validation.py) на синтетических данных с известным ответом:
нулевая гипотеза → DSR низкий, PBO ≈ 0.5; настоящее преимущество → обнаруживается."""
from __future__ import annotations

import csv
import json
import math
import sqlite3
import tempfile
import unittest
from pathlib import Path

import numpy as np

from strategy_lab import overfit as O
from strategy_lab import validation as V

FORBIDDEN = ("покупай", "продавай", "входи", "сигнал")


def ar1(n, phi, seed, mu=0.0):
    rng = np.random.default_rng(seed)
    e = rng.normal(0, 1, n)
    x = np.empty(n)
    x[0] = e[0]
    for i in range(1, n):
        x[i] = phi * x[i - 1] + e[i]
    return x + mu


class BlocksAndBootstrap(unittest.TestCase):
    def test_block_length_grows_with_autocorrelation(self):
        iid = V.optimal_block_length(np.random.default_rng(1).normal(size=2000))["stationary"]
        dep = V.optimal_block_length(ar1(2000, 0.8, 2))["stationary"]
        self.assertLess(iid, 4)
        self.assertGreater(dep, 3 * iid)
        self.assertEqual(V.optimal_block_length([1.0, 2.0])["stationary"], 1.0)

    def test_block_indices_shapes_and_block_lengths(self):
        idx = V.block_indices(500, 200, block=10, method="stationary", seed=3)
        self.assertEqual(idx.shape, (200, 500))
        self.assertTrue((idx >= 0).all() and (idx < 500).all())
        breaks = np.mean(np.diff(idx, axis=1) % 500 != 1)          # доля начал новых блоков ≈ 1/10
        self.assertAlmostEqual(breaks, 0.1, delta=0.02)
        c = V.block_indices(100, 5, block=7, method="circular", seed=1)
        self.assertEqual(c.shape, (5, 100))
        self.assertTrue(np.all(np.diff(c[:, :7], axis=1) % 100 == 1))  # первый блок — 7 подряд
        with self.assertRaises(ValueError):
            V.block_indices(10, 2, block=2, method="xx")

    def test_ci_covers_truth_under_dependence_better_than_iid(self):
        """AR(1) φ=0.6: интервал блочного бутстрепа накрывает истинное среднее 0 почти в 95 % случаев,
        наивный (без блоков) — заметно реже."""
        hit_b = hit_iid = 0
        reps = 60
        for k in range(reps):
            x = ar1(300, 0.6, 100 + k)
            b = V.bootstrap_ci(x, n_boot=400, seed=k)["ci_mean"]
            i = V.bootstrap_ci(x, n_boot=400, seed=k, block=1.0)["ci_mean"]
            hit_b += b[0] <= 0 <= b[1]
            hit_iid += i[0] <= 0 <= i[1]
        self.assertGreaterEqual(hit_b / reps, 0.83)
        self.assertLess(hit_iid / reps, hit_b / reps)

    def test_known_edge_detected_and_pf_sharpe_reported(self):
        rng = np.random.default_rng(9)
        x = rng.normal(0.3, 1.0, 800)
        r = V.bootstrap_ci(x, n_boot=800, ann_factor=252)
        self.assertGreater(r["ci_mean"][0], 0)
        self.assertLess(r["p_value"], 0.01)
        self.assertGreater(r["ci_pf"][0], 1.0)
        self.assertAlmostEqual(r["sharpe_annual"], r["point"]["sharpe"] * math.sqrt(252), places=12)
        null = V.bootstrap_ci(rng.normal(0, 1, 800), n_boot=800)
        self.assertGreater(null["p_value"], 0.01)

    def test_clustered_bootstrap_widens_for_duplicated_trades(self):
        rng = np.random.default_rng(4)
        base = rng.normal(0.05, 1, 200)
        dup = np.repeat(base, 5)                      # одна и та же ставка на 5 коррелированных инструментах
        day = np.repeat(np.arange(200), 5)
        naive = V.bootstrap_ci(dup, n_boot=500, block=1.0)["ci_mean"]
        clus = V.bootstrap_ci(dup, clusters=day, n_boot=500)["ci_mean"]
        self.assertGreater((clus[1] - clus[0]) / (naive[1] - naive[0]), 1.6)

    def test_short_series_no_interval(self):
        self.assertIsNone(V.bootstrap_ci([1.0, 2.0])["ci_mean"])

    def test_one_cluster_gives_no_interval(self):
        """Все сделки в один день — одна независимая единица: интервал не строится, «отрицательно» не ставится."""
        x = np.random.default_rng(3).normal(-0.5, 1, 200)
        self.assertIsNone(V.bootstrap_ci(x, clusters=np.zeros(200, int))["ci_mean"])
        rep = V.validate_trades("один день", np.full(200, 1_700_000_000) + np.arange(200), x, n_boot=200)
        self.assertEqual(rep["verdict"]["code"], "not_proven")
        self.assertEqual(rep["neff"]["n_eff"], 1.0)


class EffectiveN(unittest.TestCase):
    def test_series_iid_vs_ar1(self):
        self.assertGreater(V.neff_series(np.random.default_rng(5).normal(size=3000))["ratio"], 0.7)
        r = V.neff_series(ar1(5000, 0.8, 6))["ratio"]     # теория (1−φ)/(1+φ) ≈ 0.11
        self.assertGreater(r, 0.05)
        self.assertLess(r, 0.25)

    def test_trades_duplicates_count_once(self):
        rng = np.random.default_rng(7)
        n = 400
        t = np.arange(n) * 86400 * 2
        r = rng.normal(0, 1, n)
        ind = V.neff_trades(t, r)
        self.assertGreater(ind["ratio"], 0.7)
        dup = V.neff_trades(np.repeat(t, 4), np.repeat(r, 4), exit_t=np.repeat(t + 3600, 4))
        self.assertAlmostEqual(dup["design_effect"], 4.0, places=6)
        self.assertLess(dup["n_eff"], 0.35 * dup["n"])
        self.assertEqual(dup["overlap_groups"], n)

    def test_kish_and_assets(self):
        self.assertAlmostEqual(V.kish_neff(np.ones(50)), 50.0)
        self.assertLess(V.kish_neff([100.0] + [1.0] * 20), 2.0)
        rng = np.random.default_rng(8)
        f = rng.normal(size=(500, 1))
        same = f + 0.05 * rng.normal(size=(500, 6))
        a = V.neff_assets(same)
        self.assertGreater(a["mean_pair_corr"], 0.9)
        self.assertLess(a["n_eff_kish"], 1.3)
        b = V.neff_assets(rng.normal(size=(500, 6)))
        self.assertGreater(b["n_eff_kish"], 5.0)
        self.assertIsNone(V.neff_assets(np.ones((10, 1))))


class MinimumSample(unittest.TestCase):
    def test_min_trl_normal_closed_form(self):
        sr = 0.1
        z = O._ndtri(0.95)
        self.assertAlmostEqual(V.min_trl(sr), 1 + (1 + sr * sr / 2) * (z / sr) ** 2, places=9)
        self.assertIsNone(V.min_trl(-0.1))
        self.assertGreater(V.min_trl(0.1, skew=-1, kurt=8), V.min_trl(0.1))

    def test_min_sample_formula_and_dependence(self):
        m = V.min_sample(0.1, 1.0, per_year=250, neff_ratio=0.5, have=100)
        self.assertEqual(m["n_independent_ci"], math.ceil((1.959963984540054 * 10) ** 2))
        self.assertEqual(m["n_raw_ci"], math.ceil((1.959963984540054 * 10) ** 2 / 0.5))
        self.assertGreater(m["n_raw_power"], m["n_raw_ci"])
        self.assertAlmostEqual(m["years_ci"], m["n_raw_ci"] / 250)
        self.assertFalse(V.min_sample(-0.01, 1.0)["applicable"])
        self.assertFalse(V.min_sample(None, 1.0)["applicable"])

    def test_min_sample_is_consistent_with_detection(self):
        """С n_power наблюдений настоящее среднее 0.1σ обнаруживается в ≥ 70 % повторов (мощность 80 %)."""
        need = V.min_sample(0.1, 1.0)["n_independent_power"]
        rng = np.random.default_rng(10)
        hits = sum(V.bootstrap_ci(rng.normal(0.1, 1, need), n_boot=300, seed=k, block=1.0)["ci_mean"][0] > 0
                   for k in range(60))
        self.assertGreaterEqual(hits / 60, 0.68)


class DeflatedSharpeAndPBO(unittest.TestCase):
    def test_null_best_of_many_has_low_dsr(self):
        rng = np.random.default_rng(11)
        m = rng.normal(0, 1, (500, 200))                 # 200 стратегий без преимущества
        sr = m.mean(0) / m.std(0, ddof=1)
        best = m[:, int(np.argmax(sr))]
        rep = V.dsr_report(best, n_trials=200, var_sr=float(np.var(sr, ddof=1)))
        self.assertGreater(rep["total"]["psr0"], 0.95)     # без поправки «лучшая» выглядит значимой
        self.assertLess(rep["total"]["dsr"], 0.5)          # с поправкой на 200 испытаний — нет

    def test_real_edge_survives_deflation(self):
        x = np.random.default_rng(12).normal(0.2, 1, 1000)
        rep = V.dsr_report(x, n_trials=100, n_grid=5, extra_n={"oos_family": 18})
        self.assertGreater(rep["total"]["dsr"], 0.95)
        self.assertGreaterEqual(rep["grid"]["dsr"], rep["total"]["dsr"])
        self.assertIn("oos_family", rep)
        self.assertEqual(rep["var_sr_source"], "нулевая гипотеза 1/(T−1)")
        eff = V.dsr_report(x, n_trials=100, t_eff=200)          # зависимые наблюдения: уверенность ниже
        self.assertLess(eff["total"]["dsr"], rep["total"]["dsr"])
        self.assertEqual(eff["t_used"], 200.0)
        self.assertAlmostEqual(eff["total_raw"]["t"], 1000.0)
        small = V.dsr_report(x, n_trials=100, var_sr=1e-9)
        self.assertIn("берётся больший", small["var_sr_source"])
        self.assertFalse(V.dsr_report([1.0], n_trials=5)["applicable"])

    def test_pbo_null_about_half_and_edge_low(self):
        rng = np.random.default_rng(13)
        m = rng.normal(0, 1, (600, 40))
        p = V.pbo(m)
        self.assertTrue(p["applicable"])
        self.assertGreater(p["pbo"], 0.25)
        self.assertLess(p["pbo"], 0.75)
        m[:, 7] += 0.4                                    # один вариант с настоящим преимуществом
        self.assertLess(V.pbo(m)["pbo"], 0.1)

    def test_pbo_not_applicable(self):
        self.assertFalse(V.pbo(np.zeros((100, 1)))["applicable"])
        self.assertFalse(V.pbo(np.random.default_rng(1).normal(size=(10, 5)))["applicable"])
        z = np.zeros((100, 3))
        self.assertFalse(V.pbo(z)["applicable"])


def _write_returns(path: Path, t0: str, net, gross=None, turnover=None):
    days = np.datetime64(t0) + np.arange(len(net))
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["date", "gross_ret", "net_ret"] + (["turnover"] if turnover is not None else []))
        for i, d in enumerate(days):
            row = [str(d), f"{(gross if gross is not None else net)[i]:.8f}", f"{net[i]:.8f}"]
            if turnover is not None:
                row.append(f"{turnover[i]:.4f}")
            w.writerow(row)


class ValidateDir(unittest.TestCase):
    def test_dir_end_to_end(self):
        rng = np.random.default_rng(21)
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "series"
            p.mkdir()
            n = 1500
            edge_g = rng.normal(0.0025, 0.01, n)
            _write_returns(p / "edge.csv", "2019-01-01", edge_g - 0.0002, edge_g, np.full(n, 0.2))
            for k in range(9):
                g = rng.normal(0, 0.01, n)
                _write_returns(p / f"null{k}.csv", "2019-01-01", g - 0.0002, g, np.full(n, 0.2))
            with open(p / "trades.csv", "w", newline="", encoding="utf-8") as f:
                w = csv.writer(f)
                w.writerow(["entry_t", "exit_t", "symbol", "r", "r_gross"])
                for i in range(300):
                    r = float(rng.normal(0, 1.2))
                    w.writerow([1600000000 + i * 86400, 1600000000 + i * 86400 + 7200, "EURUSD", r, r + 0.05])
            (p / "broken.csv").write_text("a,b\n1,2\n", encoding="utf-8")
            out = Path(d) / "out"
            rep = V.validate_dir(p, n_trials=20, out=out, n_boot=300)
            self.assertEqual(rep["series"], 11)
            self.assertIn("broken.csv", rep["errors"])
            res = {r["name"]: r for r in rep["results"]}
            self.assertEqual(res["edge"]["verdict"]["code"], "supported")
            self.assertAlmostEqual(res["edge"]["cost"]["implied_cost_bps_per_turnover"], 10.0, places=3)
            for k in range(9):
                self.assertNotEqual(res[f"null{k}"]["verdict"]["code"], "supported")
            self.assertEqual(res["trades"]["kind"], "trades")
            self.assertNotEqual(res["trades"]["verdict"]["code"], "supported")
            self.assertTrue(rep["cross"]["pbo"]["applicable"])
            self.assertEqual(rep["n_trials_used"], 20)
            js = json.loads((out / "validation.json").read_text(encoding="utf-8"))
            self.assertEqual(len(js["results"]), 11)
            md = (out / "validation.md").read_text(encoding="utf-8")
            self.assertIn("| edge |", md)
            for w in FORBIDDEN:
                self.assertNotIn(w, md.lower())

    def test_read_csv_formats(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "x.csv"
            p.write_text("date,net_ret\n2024-01-02,0.01\n2024-01-01,-0.01\n2024-01-03,nan\n", encoding="utf-8")
            r = V.read_csv(p)
            self.assertEqual(r["kind"], "returns")
            self.assertEqual(r["skipped"], 1)
            self.assertEqual(r["net"].tolist(), [-0.01, 0.01])
            self.assertNotIn("gross", r)
            q = Path(d) / "y.csv"
            q.write_text("entry_time,r_net\n2024-01-01T10:00:00Z,0.5\n1704189600000,-1\n", encoding="utf-8")
            t = V.read_csv(q)
            self.assertEqual(t["kind"], "trades")
            self.assertEqual(t["entry_t"].tolist(), [1704103200, 1704189600])
            z = Path(d) / "z.csv"
            z.write_text("date,net_ret\n2024-01-01,0.1\n2024-01-01,0.2\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                V.read_csv(z)


class UsageAndHoldout(unittest.TestCase):
    def test_usage_map_untouched_intervals(self):
        d = 86400
        y = 365 * d
        inv = [{"symbol": "EURUSD", "tf": "1d", "first_s": 0, "last_s": 10 * y},
               {"symbol": "EURUSD", "tf": "1h", "first_s": 5 * y, "last_s": 10 * y}]
        studies = [{"study_id": "a", "tf": "1d", "symbols": ["EURUSD"], "dev": [6 * y, 8 * y], "oos": [8 * y, 10 * y],
                    "oos_opened": False, "family": "f1"},
                   {"study_id": "b", "tf": "1h", "symbols": ["EURUSD"], "dev": [5 * y, 7 * y], "oos": [7 * y, 10 * y],
                    "oos_opened": True, "family": "f2"}]
        usage = [{"symbol": "EURCHF", "tf": "1d", "segment": "oos", "start_s": 0, "end_s": 10 * y, "note": "x|1d"}]
        m = V.usage_map(inv, studies, usage)
        r = {(x["symbol"], x["tf"]): x for x in m["rows"]}
        d1 = r[("EURUSD", "1d")]
        # D1: свободны [0, 6y) и OOS [8y, 10y], которую исследование «a» не открывало
        self.assertEqual([(a, b) for a, b in d1["_free_tf_s"]], [(0, 6 * y), (8 * y, 10 * y + 1)])
        # на любом таймфрейме: H1-исследование использовало [5y, 10y]
        self.assertEqual([(a, b) for a, b in d1["_free_any_s"]], [(0, 5 * y)])
        self.assertEqual(r[("EURUSD", "1h")]["untouched_this_tf"], [])
        self.assertEqual(V.shared_leg_usage("EURUSD", (0, 5 * y), usage), ["EURCHF (x)"])
        self.assertEqual(V.shared_leg_usage("USDJPY", (0, 5 * y), usage), [])
        h = V.prospective_holdout(m["rows"])
        self.assertTrue(h["holdout_start_utc"].endswith("T00:00:00Z"))
        self.assertGreater(h["holdout_start_s"], 10 * y)
        self.assertLessEqual(h["holdout_start_s"] - 10 * y, 2 * d)

    def test_merge_and_subtract(self):
        self.assertEqual(V._merge([(5, 7), (1, 3), (2, 4), (9, 9)]), [(1, 4), (5, 7)])
        self.assertEqual(V._subtract((0, 10), [(2, 3), (5, 12)]), [(0, 2), (3, 5)])


class ReadOnlyRegistry(unittest.TestCase):
    def test_registry_trials_matches_and_is_read_only(self):
        from strategy_lab.registry import Registry
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "reg.db"
            reg = Registry(path)
            sid = reg.create_study(title="t", tf="1d", source="s", market="m", symbols=["A"], split={}, config={},
                                   datasets=[], code_version="test")
            for k in range(7):
                reg.record_grid(sid, "f", "v", {"k": k}, {"trades": 1})
            reg.record_trials("scratch", 5, "note")
            got = V.registry_trials(path)
            self.assertEqual(got["total_trials_lower_bound"], reg.total_trials()["total_trials_lower_bound"])
            self.assertEqual(got["total_trials_lower_bound"], 12)
            con = V.ro_connect(path)
            with self.assertRaises(sqlite3.OperationalError):
                con.execute("INSERT INTO trial_ledger VALUES ('x','k',1,0,'n',0)")
            con.close()
            with self.assertRaises(FileNotFoundError):
                V.ro_connect(Path(d) / "missing.db")
            sd = Path(d) / "s"
            sd.mkdir()
            _write_returns(sd / "a.csv", "2020-01-01", np.random.default_rng(2).normal(0.001, 0.01, 400))
            rep = V.validate_dir(sd, registry=path, write=False, n_boot=200)
            self.assertEqual(rep["results"][0]["dsr_lab"]["n_trials"], 13)       # 12 реестра + 1 ряд каталога
            self.assertEqual(rep["lab_trials"]["total_trials_lower_bound"], 12)


if __name__ == "__main__":
    unittest.main()
