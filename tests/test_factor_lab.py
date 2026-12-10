"""Тесты factor lab на синтетике с известным ответом: операторы причинны, известный IC восстанавливается,
перекрытие горизонтов расширяет ошибку Ньюи–Уэста, бюджет испытаний останавливает оценку, бутстреп-интервалы
накрывают истину, всё записывается во временный реестр; форматы CSV определяются явно или отклоняются с причиной."""
from __future__ import annotations

import json
import math
import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path

import numpy as np
import pandas as pd

from strategy_lab import factor_lab as FL
from strategy_lab import factors as F
from strategy_lab import portfolio_control as PC
from strategy_lab import validation as V
from strategy_lab.registry import Registry
from strategy_lab.research_io import FormatError, read_panel, read_series, scan_series_dir

FORBIDDEN = ("покупай", "продавай", "входи", "сигнал")
ROOT = Path(__file__).resolve().parent.parent


def panel(T=300, N=40, rho=0.15, seed=0, start="2018-01-01", vol=0.01):
    """Фактор f_t и доходности: ret_{t+1} = vol·(ρ·f_t + √(1−ρ²)·e). Истинный Rank IC = (6/π)·asin(ρ/2)."""
    rng = np.random.default_rng(seed)
    dates = pd.bdate_range(start, periods=T)
    cols = [f"A{i:03d}" for i in range(N)]
    f = rng.normal(size=(T, N))
    r = np.empty((T, N))
    r[0] = vol * rng.normal(size=N)
    r[1:] = vol * (rho * f[:-1] + math.sqrt(1 - rho ** 2) * rng.normal(size=(T - 1, N)))
    return pd.DataFrame(f, index=dates, columns=cols), pd.DataFrame(r, index=dates, columns=cols)


def write_long(path: Path, wide: pd.DataFrame, col: str) -> None:
    lg = F.to_long(wide, col)
    lg["date"] = pd.DatetimeIndex(lg["date"]).strftime("%Y-%m-%d")
    lg.to_csv(path, index=False)


def ar1(n, phi, rng, mu=0.0, sd=0.01):
    e = rng.normal(0, sd, n)
    x = np.empty(n)
    x[0] = e[0]
    for i in range(1, n):
        x[i] = phi * x[i - 1] + e[i]
    return x + mu


# ============================================================================================ операторы
class Operators(unittest.TestCase):
    def setUp(self):
        _, self.r = panel(T=120, N=8, seed=1)

    def test_values(self):
        x = pd.DataFrame({"a": [1.0, 2.0, 3.0], "b": [3.0, 2.0, 1.0], "c": [2.0, 2.0, np.nan]},
                         index=pd.bdate_range("2020-01-01", periods=3))
        rk = F.cs_rank(x)
        self.assertEqual(rk.iloc[0].tolist(), [1 / 3, 1.0, 2 / 3])
        self.assertEqual(rk.iloc[1].tolist(), [2 / 3, 2 / 3, 2 / 3])           # равные — средний ранг
        self.assertTrue(np.isnan(rk.iloc[2]["c"]))
        self.assertAlmostEqual(F.cs_rank(x, centered=True).iloc[0].sum(), 0.0)
        self.assertEqual(F.rolling_mean(x, 2)["a"].tolist()[1:], [1.5, 2.5])
        z = F.ts_zscore(x, 3)
        self.assertAlmostEqual(z["a"].iloc[2], 1.0)                            # (3 − 2)/1
        self.assertTrue(np.isnan(z["a"].iloc[1]))                              # окно не заполнено
        rt = F.ratio(x, x - 2)
        self.assertTrue(np.isnan(rt["a"].iloc[1]))                             # деление на 0 → NaN
        self.assertAlmostEqual(rt["a"].iloc[2], 3.0)
        r = pd.DataFrame({"a": [0.1, -0.1, 0.2, 0.0]}, index=pd.bdate_range("2020-01-01", periods=4))
        rs = F.relative_strength(r, 2, skip=1, relative=False)
        self.assertAlmostEqual(rs["a"].iloc[3], 1.2 * 0.9 - 1)                 # периоды t−2, t−1 (t пропущен)
        v = F.volatility(r, 3, ann_factor=252)
        self.assertAlmostEqual(v["a"].iloc[2], np.std([0.1, -0.1, 0.2], ddof=1) * math.sqrt(252))
        rel = F.relative_strength(self.r, 20)
        self.assertLess(abs(rel.iloc[-1].mean()), 1e-12)                       # относительно среднего даты

    def test_all_operators_causal_and_cheat_detected(self):
        r, a = self.r, self.r.abs() + 0.01
        ops = {"cs_rank": lambda p: F.cs_rank(p), "ts_zscore": lambda p: F.ts_zscore(p, 20),
               "rolling_mean": lambda p: F.rolling_mean(p, 10), "volatility": lambda p: F.volatility(p, 20),
               "relative_strength": lambda p: F.relative_strength(p, 20, skip=5),
               "ratio": lambda p: F.ratio(p, a), "composite": lambda p: F.cs_rank(F.ts_zscore(F.rolling_mean(p, 5), 30))}
        for name, op in ops.items():
            for at in (40, 80):
                self.assertTrue(F.check_causal(op, r, at=at), name)
        self.assertFalse(F.check_causal(lambda p: p.shift(-1), r))                # заглядывание на 1 период
        self.assertFalse(F.check_causal(lambda p: p.rolling(5, center=True).mean(), r))

    def test_unsorted_or_duplicate_index_rejected(self):
        with self.assertRaises(F.PanelError):
            F.rolling_mean(self.r.iloc[::-1], 5)                                # окно захватило бы будущее
        with self.assertRaises(F.PanelError):
            F.cs_rank(pd.concat([self.r.iloc[:3], self.r.iloc[2:4]]))
        with self.assertRaises(F.PanelError):
            F.relative_strength(self.r - 2, 5)                                  # доходность ≤ −100 %
        back = F.to_wide(F.to_long(self.r), "value")
        np.testing.assert_allclose(back.to_numpy(), self.r.to_numpy())


# ============================================================================================ IC и выравнивание
class RankIC(unittest.TestCase):
    def test_known_ic_recovered(self):
        rho = 0.15
        f, r = panel(T=500, N=120, rho=rho, seed=2)
        ev = FL.evaluate_factor(f, r, horizon=1, n_boot=200)
        n = 120                                                                  # E[r_s] при конечном n (Moran 1948)
        truth = 6 / (math.pi * (n + 1)) * (math.asin(rho) + (n - 2) * math.asin(rho / 2))
        self.assertTrue(ev["applicable"])
        self.assertAlmostEqual(ev["ic"]["mean"], truth, delta=0.012)
        self.assertGreater(ev["ic"]["nw"]["t"], 10)
        self.assertGreater(ev["quantile"]["monotonicity"], 0.85)
        self.assertGreater(ev["long_only"]["excess_gross_annual"], 0)
        self.assertGreater(ev["long_only"]["excess_gross_annual"], ev["long_only"]["excess_net_annual"])
        neg = FL.evaluate_factor(f, r, horizon=1, direction=-1, n_boot=200)       # знак учитывается
        self.assertAlmostEqual(neg["ic"]["mean"], -ev["ic"]["mean"], places=10)
        null = FL.evaluate_factor(panel(T=500, N=120, rho=0.0, seed=3)[0], r, horizon=1, n_boot=200)
        self.assertLess(abs(null["ic"]["nw"]["t"]), 3.5)

    def test_forward_returns_strictly_future(self):
        _, r = panel(T=30, N=3, seed=4)
        fwd = FL.forward_returns(r, 3)
        manual = (1 + r.iloc[6:9]).prod() - 1                                   # строки t+1…t+3 для t = 5
        np.testing.assert_allclose(fwd.iloc[5].to_numpy(), manual.to_numpy())
        lag = FL.forward_returns(r, 3, lag=1)
        np.testing.assert_allclose(lag.iloc[5].to_numpy(), ((1 + r.iloc[7:10]).prod() - 1).to_numpy())
        self.assertTrue(fwd.iloc[-3:].isna().all().all())                       # будущего нет — нет значения

    def test_lookahead_guard_contemporaneous_vs_future(self):
        _, r = panel(T=400, N=60, rho=0.0, seed=5)
        known = FL.evaluate_factor(r, r, horizon=1, n_boot=100)                 # ret_t известна в t
        self.assertLess(abs(known["ic"]["mean"]), 0.02)
        cheat = FL.evaluate_factor(r.shift(-1), r, horizon=1, n_boot=100)       # ret_{t+1} — заглядывание
        self.assertGreater(cheat["ic"]["mean"], 0.9)

    def test_pit_column_rejects_late_values(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "f.csv"
            p.write_text("date,asset,value,available_at\n2024-01-02,A,1,2024-01-02\n2024-01-02,B,2,2024-01-01\n"
                         "2024-01-03,A,1,2024-01-03\n2024-01-03,B,2,2024-01-05\n", encoding="utf-8")
            with self.assertRaises(FormatError) as e:
                read_panel(p)
            self.assertIn("заглядывание", str(e.exception))
            p.write_text("date,asset,value,available_at\n2024-01-02,A,1,2024-01-02\n2024-01-02,B,2,2024-01-01\n"
                         "2024-01-03,A,1,2024-01-03\n2024-01-03,B,2,2024-01-03T00:00:00Z\n", encoding="utf-8")
            self.assertTrue(read_panel(p)["pit_checked"])

    def test_min_cross_section_guard(self):
        f, r = panel(T=200, N=6, seed=6)
        ev = FL.evaluate_factor(f, r, horizon=1, min_assets=10)
        self.assertFalse(ev["applicable"])
        self.assertIn("срез слишком мал", ev["reason"])
        self.assertNotIn("ic", ev)
        with self.assertRaises(FL.FactorLabError):
            FL.evaluate_factor(f, r, horizon=1, min_assets=3)
        ic = FL.rank_ic(f, FL.forward_returns(r, 1), min_assets=10)
        self.assertTrue(ic["ic"].isna().all())


# ============================================================================================ перекрытие
class Overlap(unittest.TestCase):
    def test_nw_lag_at_least_h_minus_1(self):
        for t in (50, 500, 5000):
            for h in (1, 5, 21, 63):
                self.assertGreaterEqual(FL.nw_lag(t, h), h - 1)

    def test_iid_nw_close_to_naive_and_ma_inflated(self):
        rng = np.random.default_rng(7)
        x = rng.normal(size=3000)
        self.assertLess(abs(FL.newey_west(x)["se_ratio"] - 1), 0.15)
        q = 20
        e = rng.normal(size=3000 + q)
        ma = np.convolve(e, np.ones(q + 1), "valid")                             # перекрывающиеся суммы
        nw = FL.newey_west(ma, horizon=q + 1)
        self.assertGreater(nw["se_ratio"], 0.8 * math.sqrt(q + 1))              # теория √(q+1) ≈ 4.6
        self.assertLess(nw["n_eff"], 0.2 * nw["n"])

    def test_overlapping_horizon_inflates_se_for_persistent_factor(self):
        rng = np.random.default_rng(8)
        _, r = panel(T=600, N=50, rho=0.0, seed=9)
        slow = pd.DataFrame(np.cumsum(rng.normal(size=r.shape), axis=0) * 0.05 + rng.normal(size=(1, r.shape[1])),
                            index=r.index, columns=r.columns)
        h20 = FL.evaluate_factor(slow, r, horizon=20, n_boot=100)
        h1 = FL.evaluate_factor(slow, r, horizon=1, n_boot=100)
        self.assertGreater(h20["ic"]["nw"]["se_ratio"], 2.0)
        self.assertLess(h1["ic"]["nw"]["se_ratio"], 1.6)
        self.assertLess(h20["neff"]["time_neff_ic"], 0.25 * h20["neff"]["dates_with_ic"])

    def test_nw_controls_false_positives_on_overlap(self):
        """Ложные «открытия» на устойчивом пустом факторе с h=10: наивный t > 1.96 часто, Ньюи–Уэст — редко."""
        rng = np.random.default_rng(10)
        naive = nw = 0
        reps = 30
        for k in range(reps):
            _, r = panel(T=300, N=30, rho=0.0, seed=100 + k)
            slow = pd.DataFrame(np.cumsum(rng.normal(size=r.shape), axis=0) * 0.05 + rng.normal(size=(1, 30)),
                                index=r.index, columns=r.columns)
            ic = FL.rank_ic(slow, FL.forward_returns(r, 10), min_assets=10)["ic"].dropna().to_numpy()
            s = FL.newey_west(ic, horizon=10)
            naive += abs(s["naive_t"]) > 1.96
            nw += abs(s["t"]) > 1.96
        self.assertGreater(naive / reps, 0.3)
        self.assertLess(nw / reps, naive / reps)
        self.assertLessEqual(nw / reps, 0.25)


# ============================================================================================ портфельный контроль
class PortfolioControl(unittest.TestCase):
    def test_perf_known_values(self):
        x = np.full(252, 0.001)
        p = PC.perf(x, 252.0)
        self.assertAlmostEqual(p["cagr"], 1.001 ** 252 - 1, places=10)
        self.assertEqual(p["max_drawdown"], 0.0)
        self.assertIsNone(p["sortino_annual"])
        self.assertIsNone(p["calmar"])
        y = np.array([0.1, -0.5, 0.2, 0.1])
        q = PC.perf(y, 4.0, gross=y + 0.01, turnover=np.full(4, 0.5), fee_bps=100)
        self.assertAlmostEqual(q["max_drawdown"], 0.5)                           # 1.1 → 0.55
        self.assertAlmostEqual(q["total_return"], 1.1 * 0.5 * 1.2 * 1.1 - 1)
        self.assertAlmostEqual(q["cost_drag_per_year"], 0.04)
        self.assertAlmostEqual(q["turnover_per_year"], 2.0)
        self.assertAlmostEqual(q["management_cost_per_year"], 0.05)
        self.assertLess(q["cagr_after_fee"], q["cagr"])
        self.assertAlmostEqual(q["calmar"], q["cagr"] / 0.5)

    def test_paired_bootstrap_coverage_and_power(self):
        rng = np.random.default_rng(11)
        hits = 0
        reps = 40
        for k in range(reps):
            c = ar1(500, 0.3, rng)
            m = c + ar1(500, 0.5, rng, sd=0.004)                                  # истинная разница среднего 0
            pb = PC.paired_bootstrap(m, c, 252.0, n_boot=300, seed=k)
            lo, hi = pb["ci_diff_mean_annual"]
            hits += lo <= 0 <= hi
        self.assertGreaterEqual(hits / reps, 0.8)
        c = rng.normal(0, 0.01, 1500)
        m = c + rng.normal(0.0006, 0.002, 1500)                                   # настоящее преимущество
        pb = PC.paired_bootstrap(m, c, 252.0, n_boot=500)
        self.assertGreater(pb["ci_diff_mean_annual"][0], 0)
        self.assertGreater(pb["ci_diff_sharpe_annual"][0], 0)
        self.assertLess(pb["p_mean_le_0"], 0.01)
        self.assertGreater(pb["corr_model_control"], 0.9)
        self.assertFalse(PC.paired_bootstrap(m[:5], c[:5], 252.0)["applicable"])

    def test_mixed_frequency_alignment(self):
        rng = np.random.default_rng(14)
        days = pd.bdate_range("2020-01-01", "2022-12-31")
        x = rng.normal(0.0005, 0.01, len(days))
        months = pd.DatetimeIndex(pd.period_range("2020-01", "2022-12", freq="M").to_timestamp(how="end").normalize())
        cm = rng.normal(0.005, 0.04, len(months))
        mv, cv, py, how, span = PC.align_pair(days, x, months, cm)
        self.assertEqual(py, 12.0)
        self.assertIn("M", how)
        self.assertEqual(len(mv), 36)                                             # дневной ряд сведён к месяцам
        jan = np.prod(1 + x[(days.year == 2020) & (days.month == 1)]) - 1
        self.assertAlmostEqual(mv[0], jan, places=12)
        np.testing.assert_allclose(cv, cm)
        same = PC.align_pair(days, x, days[5:], x[5:] * 0.5)
        self.assertEqual(len(same[0]), len(days) - 5)
        self.assertEqual(same[3], "общие даты")
        self.assertEqual(PC.freq_class(days), "D")
        self.assertEqual(PC.per_year(months), 12.0)

    def test_holdout_flags(self):
        d = pd.DatetimeIndex(["2026-12-08", "2026-12-09", "2026-12-10", "2026-12-11", "2026-12-14"])
        self.assertEqual(PC.holdout_split(d).tolist(), [False, False, False, True, True])
        m = pd.DatetimeIndex(["2026-11-30", "2026-12-31", "2027-01-31"])           # месячные метки
        self.assertEqual(PC.holdout_split(m).tolist(), [False, False, True])

    def test_control_report_end_to_end(self):
        rng = np.random.default_rng(12)
        with tempfile.TemporaryDirectory() as d:
            sd = Path(d) / "core"
            sd.mkdir()
            n = 1300
            days = pd.bdate_range("2021-01-04", periods=n)
            mkt = rng.normal(0.0003, 0.01, n)
            ctrl = mkt
            pd.DataFrame({"date": days.strftime("%Y-%m-%d"), "ret": ctrl}).to_csv(sd / "control_ew.csv", index=False)
            common = rng.normal(0, 0.004, n)
            for k in range(4):                                                    # 4 почти одинаковых варианта
                g = mkt + common + rng.normal(0, 0.0005, n) + 0.0002
                pd.DataFrame({"date": days.strftime("%Y-%m-%d"), "gross_ret": g, "net_ret": g - 0.0001,
                              "turnover": 0.1}).to_csv(sd / f"model_v{k}.csv", index=False)
            months = pd.period_range("2021-01", periods=60, freq="M").strftime("%Y-%m")
            reps = pd.DataFrame(rng.normal(0.005, 0.04, (60, 50)), columns=[f"rep{j}" for j in range(50)])
            reps.insert(0, "month", months)
            reps.to_csv(sd / "random_model_v0__monthly_net.csv", index=False)
            (sd / "broken.csv").write_text("date,ret\n2021-01-04,1.5\n2021-01-05,-2.0\n2021-01-06,3.1\n", encoding="utf-8")
            (sd / "summary.json").write_text("{}", encoding="utf-8")
            reg = Path(d) / "reg.db"
            Registry(reg).record_trials("scratch", 40, "тест")
            out = Path(d) / "out"
            rep = PC.control_report(sd, sd / "control_ew.csv", registry=reg, n_boot=300, out=out)
            self.assertEqual(len(rep["results"]), 4)
            self.assertEqual(rep["n_trials_total"], 44)
            self.assertIn("broken.csv", rep["errors"])
            self.assertIn("проценты", rep["errors"]["broken.csv"])
            self.assertEqual(rep["ignored"], ["summary.json"])
            self.assertLess(rep["cross"]["neff_assets"]["n_eff_kish"], 1.5)           # варианты не независимы
            r0 = next(r for r in rep["results"] if r["name"] == "model_v0")
            self.assertEqual(r0["dsr"]["total"]["n_trials"], 44)
            self.assertEqual(r0["holdout"]["prospective"], 0)
            self.assertAlmostEqual(r0["perf"]["cost_drag_per_year"], 0.0001 * r0["per_year"], places=8)
            self.assertTrue(r0["vs_control"]["applicable"])
            self.assertIn("random_model_v0__monthly_net", rep["replicates"])
            m = rep["replicates"]["random_model_v0__monthly_net"]["model"]
            self.assertEqual(m["name"], "model_v0")
            self.assertEqual(m["common_periods"], 60)
            self.assertTrue(0 <= m["sharpe_percentile"] <= 1)
            md = (out / "validation.md").read_text(encoding="utf-8")
            self.assertIn("не OOS", md)
            self.assertIn("| model_v0 |", md)
            for w in FORBIDDEN:
                self.assertNotIn(w, md.lower())
            js = json.loads((out / "validation.json").read_text(encoding="utf-8"))
            self.assertEqual(js["control"]["name"], "control_ew")
            with self.assertRaises(FormatError):
                PC.control_report(sd, sd / "random_model_v0__monthly_net.csv", write=False)  # матрица не контроль
            only = PC.control_report(sd, "control_ew.csv", include=["model_*"], exclude=["model_v3*"], n_boot=100,
                                     write=False)
            self.assertEqual(sorted(r["name"] for r in only["results"]), ["model_v0", "model_v1", "model_v2"])
            self.assertIn("model_v3", only["filtered_out"])
            self.assertEqual(only["n_trials_total"], 3)                           # без реестра: ряды каталога


# ============================================================================================ форматы
class Formats(unittest.TestCase):
    def _w(self, d, name, text):
        p = Path(d) / name
        p.write_text(text, encoding="utf-8")
        return p

    def test_series_formats_recognized(self):
        with tempfile.TemporaryDirectory() as d:
            a = read_series(self._w(d, "a.csv", "date,ret\n2024-01-02,0.01\n2024-01-01,-0.01\n2024-01-03,\n"
                                                "2024-01-04,0.002\n"))
            self.assertEqual(a["kind"], "series")
            self.assertEqual(a["net"].tolist(), [-0.01, 0.01, 0.002])
            self.assertEqual(a["skipped"], 1)
            self.assertIn("строки отсортированы по дате", a["notes"])
            m = read_series(self._w(d, "random_x__monthly_net.csv",
                                    "month,rep0,rep1,rep2\n2004-01,0.01,0.02,-0.01\n2004-02,0.0,0.01,0.03\n"))
            self.assertEqual(m["kind"], "matrix")
            self.assertEqual(m["matrix"].shape, (2, 3))
            self.assertEqual(str(m["dates"][0].date()), "2004-01-31")
            s = read_series(self._w(d, "s.csv", "﻿Date;Net_Ret\n02.01.2024;0,5%\n03.01.2024;-1,0%\n"
                                                "04.01.2024;0,25%\n"))
            np.testing.assert_allclose(s["net"], [0.005, -0.01, 0.0025])
            self.assertIn("значения с % переведены в доли", s["notes"])
            nav = read_series(self._w(d, "nav.csv", "date,nav\n20240101,100\n20240102,110\n20240103,99\n20240104,99\n"))
            np.testing.assert_allclose(nav["net"], [0.1, -0.1, 0.0])
            ep = read_series(self._w(d, "ep.csv", "timestamp,r\n1704067200000,0.01\n1704153600000,0.02\n"
                                                  "1704240000000,0.0\n"))
            self.assertEqual(str(ep["dates"][1].date()), "2024-01-02")
            one = read_series(self._w(d, "one.csv", "date,pnl\n2024-01-01,0.01\n2024-01-02,0.0\n2024-01-03,-0.01\n"))
            self.assertIn("принят за доходность", one["notes"][0])
            pn = read_series(self._w(d, "p.csv", "date,asset,value\n2024-01-01,A,1\n2024-01-01,B,2\n"))
            self.assertEqual(pn["kind"], "panel")
            tr = read_series(self._w(d, "t.csv", "entry_t,r\n1704067200,0.5\n1704153600,-1\n"))
            self.assertEqual(tr["kind"], "trades")

    def test_bad_formats_fail_with_reason(self):
        cases = {"dup.csv": ("date,ret\n2024-01-01,0.1\n2024-01-01,0.2\n2024-01-02,0.0\n", "повторяющаяся дата"),
                 "pct.csv": ("date,ret\n2024-01-01,1.5\n2024-01-02,-2.0\n2024-01-03,3.1\n", "проценты"),
                 "neg.csv": ("date,ret\n2024-01-01,-1.0\n2024-01-02,0.0\n2024-01-03,0.1\n", "−100 %"),
                 "txt.csv": ("date,ret\n2024-01-01,0.1\n2024-01-02,abc\n2024-01-03,0.1\n", "не число в строке 3"),
                 "baddate.csv": ("date,ret\n2024-01-01,0.1\n2024-13-45,0.2\n2024-01-03,0.1\n", "строке 3"),
                 "nodate.csv": ("foo,bar\nx,1\ny,2\n", "нет столбца даты"),
                 "onecol.csv": ("ret\n0.1\n0.2\n", "один столбец"),
                 "empty.csv": ("", "пустой"),
                 "words.csv": ("date,alpha,beta\n2024-01-01,a,b\n2024-01-02,c,d\n", "не числовой"),
                 "short.csv": ("date,ret\n2024-01-01,0.1\n2024-01-02,0.2\n", "меньше 3")}
        with tempfile.TemporaryDirectory() as d:
            for name, (text, why) in cases.items():
                with self.assertRaises(FormatError, msg=name) as e:
                    read_series(self._w(d, name, text))
                self.assertIn(why, str(e.exception), name)
            scan = scan_series_dir(d)
            self.assertEqual(set(scan["errors"]), set(cases))
            self.assertEqual(scan["loaded"], {})

    def test_panel_wide_and_long(self):
        f, r = panel(T=20, N=4, seed=13)
        with tempfile.TemporaryDirectory() as d:
            write_long(Path(d) / "returns.csv", r, "ret")
            lp = read_panel(Path(d) / "returns.csv", role="ret")
            np.testing.assert_allclose(lp["wide"].to_numpy(), r.to_numpy(), atol=1e-12)
            w = r.copy()
            w.index = w.index.strftime("%Y-%m-%d")
            w.to_csv(Path(d) / "wide.csv", index_label="date")
            wp = read_panel(Path(d) / "wide.csv", role="ret")
            self.assertIn("широкая", wp["format"])
            np.testing.assert_allclose(wp["wide"].to_numpy(), r.to_numpy(), atol=1e-12)
            (Path(d) / "dup.csv").write_text("date,asset,value\n2024-01-01,A,1\n2024-01-01,A,2\n2024-01-02,B,1\n",
                                             encoding="utf-8")
            with self.assertRaises(FormatError):
                read_panel(Path(d) / "dup.csv")


# ============================================================================================ предрегистрация и реестр
def prereg(**kw) -> dict:
    d = {"package": "synth-pkg", "hypothesis": "фактор f1 отражает устойчивую премию за риск в будущей доходности",
         "economic_rationale": "синтетика: доходность следующего периода линейно связана с f1 (известный ответ)",
         "data_source": "синтетические данные теста", "point_in_time_rule": "значение в дату t известно в t",
         "horizons": [1], "universe": "60 синтетических активов", "trial_budget": 2,
         "factors": [{"name": "f1", "definition": "синтетический фактор с IC > 0", "direction": 1},
                     {"name": "f2", "definition": "чистый шум без связи", "direction": 1},
                     {"name": "f3", "definition": "ещё один шум", "direction": -1}],
         "baseline_factors": ["base"], "min_assets": 10,
         "success_criteria": {"min_mean_ic": 0.05, "min_nw_t": 3.0, "min_incremental_nw_t": 2.0}}
    d.update(kw)
    return d


class PreregAndRegistry(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)
        self.reg = self.d / "reg.db"
        Registry(self.reg).record_trials("scratch", 7, "прошлые испытания")
        self.pdir = self.d / "pkg"
        self.pdir.mkdir()
        f1, r = panel(T=260, N=60, rho=0.2, seed=20)
        write_long(self.pdir / "returns.csv", r, "ret")
        write_long(self.pdir / "f1.csv", f1, "value")
        for k, nm in enumerate(("f2", "f3", "base", "extra")):
            write_long(self.pdir / f"{nm}.csv", panel(T=260, N=60, seed=30 + k)[0], "value")
        self.pre = self.d / "prereg.json"
        self.pre.write_text(json.dumps(prereg(), ensure_ascii=False), encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def ledger(self):
        return [e for e in Registry(self.reg).trial_ledger() if e["kind"] == FL.LEDGER_KIND]

    def test_prereg_validation(self):
        good = prereg()
        self.assertEqual(FL.validate_prereg(good)["quantiles"], FL.QUANTILES)
        bad = [({k: v for k, v in good.items() if k != "economic_rationale"}, "economic_rationale"),
               ({**good, "success_criteria": {"min_sharpe_wish": 1}}, "неизвестные критерии"),
               ({**good, "success_criteria": {}}, "success_criteria"),
               ({**good, "factors": [{"name": "f1", "definition": "без знака"}]}, "direction"),
               ({**good, "trial_budget": 0}, "trial_budget"), ({**good, "horizons": [0]}, "horizons"),
               ({**good, "min_assets": 3}, "min_assets"), ({**good, "hypothesis": "коротко"}, "hypothesis"),
               ({**good, "surprise": 1}, "неизвестные поля"),
               ({**good, "baseline_factors": []}, "baseline_factors")]
        for d, why in bad:
            with self.assertRaises(FL.FactorLabError) as e:
                FL.validate_prereg(d)
            self.assertIn(why, str(e.exception))
        one = {**{k: v for k, v in good.items() if k != "horizons"}, "horizon": 5}
        self.assertEqual(FL.validate_prereg(one)["horizons"], [5])

    def test_must_register_before_evaluation(self):
        with self.assertRaises(FL.NotRegistered):
            FL.run_package(self.pdir, self.pre, self.reg, write=False, n_boot=100)
        self.assertEqual(self.ledger(), [])
        with self.assertRaises(FL.FactorLabError):
            FL.register(self.pre, self.d / "missing.db")                          # новый реестр не создаётся
        r = FL.register(self.pre, self.reg)
        self.assertEqual(r["status"], "registered")
        self.assertEqual(FL.register(self.pre, self.reg)["status"], "already_registered")
        self.pre.write_text(json.dumps(prereg(trial_budget=50), ensure_ascii=False), encoding="utf-8")
        with self.assertRaises(FL.NotRegistered):                                 # файл изменён после регистрации
            FL.run_package(self.pdir, self.pre, self.reg, write=False, n_boot=100)
        with self.assertRaises(FL.NotRegistered):
            FL.run_package(self.pdir, self.pre, self.reg, write=False, now=time.time() - 3600)

    def test_budget_refusal_and_recording(self):
        FL.register(self.pre, self.reg)
        before = Registry(self.reg).total_trials()["total_trials_lower_bound"]
        out = self.d / "out"
        rep = FL.run_package(self.pdir, self.pre, self.reg, only=["f1", "f2"], n_boot=200, out=out)
        self.assertEqual(rep["budget"]["new_now"], 2)
        self.assertEqual(len(self.ledger()), 2)
        self.assertEqual(Registry(self.reg).total_trials()["total_trials_lower_bound"], before + 2)
        res = {r["factor"]: r for r in rep["results"]}
        self.assertEqual(res["f1"]["catalog_status"], "promising")
        self.assertEqual(res["f2"]["catalog_status"], "rejected")                 # отрицательный — тоже в реестре
        self.assertEqual(res["f1"]["dsr"]["total"]["n_trials"], before + 2)
        reg = Registry(self.reg)
        self.assertEqual(reg.catalog_item("factor:synth-pkg:f2:h1")["status"], "rejected")
        con = sqlite3.connect(self.reg)
        log = con.execute("SELECT to_status, reason FROM catalog_log WHERE hyp_key='factor:synth-pkg:f2:h1' "
                          "ORDER BY created_at").fetchall()
        con.close()
        self.assertEqual([x[0] for x in log], ["registered", "rejected"])
        self.assertIn("IC", log[1][1])
        self.assertIn("extra", rep["not_in_prereg"])
        md = (out / "validation.md").read_text(encoding="utf-8")
        self.assertIn("не OOS", md)
        for w in FORBIDDEN:
            self.assertNotIn(w, md.lower())
        self.assertNotIn("_excess_net", (out / "validation.json").read_text(encoding="utf-8"))
        with self.assertRaises(FL.BudgetExceeded):                                 # третий фактор — сверх бюджета
            FL.run_package(self.pdir, self.pre, self.reg, only=["f3"], write=False, n_boot=100)
        self.assertEqual(len(self.ledger()), 2)
        again = FL.run_package(self.pdir, self.pre, self.reg, only=["f1"], write=False, n_boot=100)
        self.assertTrue(again["results"][0]["repeat"])                             # тот же расчёт — не новое испытание
        self.assertEqual(len(self.ledger()), 2)
        write_long(self.pdir / "f1.csv", panel(T=260, N=60, rho=0.2, seed=21)[0], "value")
        with self.assertRaises(FL.BudgetExceeded):                                 # новые данные — новое испытание
            FL.run_package(self.pdir, self.pre, self.reg, only=["f1"], write=False, n_boot=100)

    def test_retest_needs_reason_and_budget_is_per_package(self):
        FL.register(self.pre, self.reg)
        FL.run_package(self.pdir, self.pre, self.reg, only=["f2"], write=False, n_boot=100)
        p2 = self.d / "prereg2.json"
        p2.write_text(json.dumps(prereg(trial_budget=3), ensure_ascii=False), encoding="utf-8")
        with self.assertRaises(FL.FactorLabError) as e:
            FL.register(p2, self.reg)
        self.assertIn("retest_reason", str(e.exception))
        p2.write_text(json.dumps(prereg(trial_budget=3, retest_reason="исправлена ошибка в данных панели"),
                                 ensure_ascii=False), encoding="utf-8")
        FL.register(p2, self.reg)
        with self.assertRaises(FL.BudgetExceeded):                     # 1 уже использовано + 3 новых > 3
            FL.run_package(self.pdir, p2, self.reg, write=False, n_boot=100)

    def test_forward_returns_file_matches_period_returns(self):
        """returns_kind=forward_1: файл с доходностью следующего периода в дату t даёт тот же IC, что и панель
        доходностей периода (кроме последней даты, у которой нет продолжения)."""
        r = read_panel(self.pdir / "returns.csv", role="ret")["wide"]
        write_long(self.pdir / "fwd1.csv", r.shift(-1).iloc[:-1], "ret")
        p_per = self.d / "per.json"
        p_fwd = self.d / "fwd.json"
        base = dict(package="fwd-pkg", trial_budget=1, baseline_factors=[], success_criteria={"min_nw_t": 3.0},
                    factors=[{"name": "f1", "definition": "синтетический фактор с IC > 0", "direction": 1}])
        p_per.write_text(json.dumps(prereg(**base), ensure_ascii=False), encoding="utf-8")
        p_fwd.write_text(json.dumps(prereg(**{**base, "package": "fwd-pkg2", "returns_file": "fwd1.csv",
                                              "returns_kind": "forward_1"}), ensure_ascii=False), encoding="utf-8")
        a = FL.register(p_per, self.reg) and FL.run_package(self.pdir, p_per, self.reg, write=False, n_boot=100)
        b = FL.register(p_fwd, self.reg) and FL.run_package(self.pdir, p_fwd, self.reg, write=False, n_boot=100)
        ia, ib = a["results"][0]["ic"], b["results"][0]["ic"]
        self.assertEqual(ib["nw"]["n"], ia["nw"]["n"] - 1)
        self.assertAlmostEqual(ia["mean"], ib["mean"], delta=0.003)
        self.assertIn("forward_1", b["returns"]["format"])
        with self.assertRaises(FL.FactorLabError):
            FL.validate_prereg(prereg(returns_kind="weekly"))

    def test_retry_on_locked_registry(self):
        calls = []

        def flaky():
            calls.append(1)
            if len(calls) < 3:
                raise sqlite3.OperationalError("database is locked")
            return "ok"

        orig = FL.time.sleep
        FL.time.sleep = lambda s: None
        try:
            self.assertEqual(FL.with_retry(flaky), "ok")
            self.assertEqual(len(calls), 3)
            with self.assertRaises(sqlite3.OperationalError):
                FL.with_retry(lambda: (_ for _ in ()).throw(sqlite3.OperationalError("no such table: x")))
        finally:
            FL.time.sleep = orig
        hold = sqlite3.connect(self.reg, timeout=1, check_same_thread=False)     # другой агент держит запись
        hold.execute("BEGIN EXCLUSIVE")
        threading.Timer(0.7, lambda: (hold.commit(), hold.close())).start()
        t0 = time.time()
        Registry(self.reg).record_trials(FL.LEDGER_KIND, 1, "factor_lab|x|y|z|h=1|data=0")
        self.assertGreater(time.time() - t0, 0.5)                                  # дождался, а не упал
        self.assertEqual(len(self.ledger()), 1)


# ============================================================================================ CLI, документация
class CliAndDocs(unittest.TestCase):
    def test_cli_check_and_refusal(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("factor_lab_cli", ROOT / "scripts" / "factor_lab.py")
        cli = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cli)
        with tempfile.TemporaryDirectory() as d:
            f, r = panel(T=40, N=12, seed=40)
            write_long(Path(d) / "returns.csv", r, "ret")
            write_long(Path(d) / "f.csv", f, "value")
            reg = Path(d) / "reg.db"
            Registry(reg)
            self.assertEqual(cli.main(["--registry", str(reg), "check", d]), 0)
            self.assertEqual(cli.main(["--registry", str(reg), "factor", d]), 2)          # нет prereg.json
            self.assertEqual(cli.main(["--registry", str(reg), "portfolio", d, "--control", "nope.csv"]), 2)

    def test_docs_and_sources_wording(self):
        files = [ROOT / "docs" / "FACTOR_LAB.md", ROOT / "strategy_lab" / "factors.py",
                 ROOT / "strategy_lab" / "factor_lab.py", ROOT / "strategy_lab" / "portfolio_control.py",
                 ROOT / "strategy_lab" / "research_io.py", ROOT / "scripts" / "factor_lab.py"]
        for p in files:
            text = p.read_text(encoding="utf-8").lower()
            for w in FORBIDDEN:
                self.assertNotIn(w, text, f"{p.name}: {w}")
        doc = (ROOT / "docs" / "FACTOR_LAB.md").read_text(encoding="utf-8")
        for k in ("date,asset,value", "date,ret", "trial_budget", "2026-12-10"):
            self.assertIn(k, doc)


if __name__ == "__main__":
    unittest.main()
