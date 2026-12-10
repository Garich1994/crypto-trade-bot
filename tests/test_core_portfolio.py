"""CORE Portfolio Research: веса моделей A–F и HRP, стыковка данных, индекс денег, предрегистрация, отсутствие
заглядывания вперёд. Синтетические ряды, без сети и без личных файлов."""
from __future__ import annotations

import math
import unittest

import numpy as np

from strategy_lab import core as C
from strategy_lab import core_def as D
from strategy_lab import core_models as CM
from strategy_lab import portfolio as P


def bdays(start: str, n: int) -> np.ndarray:
    d, out = np.datetime64(start, "D"), []
    while len(out) < n:
        if d.astype("datetime64[D]").astype(object).weekday() < 5:
            out.append(int(d.astype(np.int64)))
        d += np.timedelta64(1, "D")
    return np.array(out, np.int64)


def synth(n=700, seed=1, names=CM.RISKY + (CM.CASH,)):
    rng = np.random.default_rng(seed)
    days = bdays("2010-01-04", n)
    vols = {"SPY": 0.012, "EFA": 0.013, "IEF": 0.004, "TLT": 0.009, "GLD": 0.010, "VNQ": 0.016, "CASH": 0.0}
    cols = []
    for s in names:
        r = rng.normal(0.0003, vols.get(s, 0.01), n) if s != CM.CASH else np.full(n, 0.0001)
        cols.append(100 * np.cumprod(1 + r))
    return days, np.array(cols).T, list(names)


class Models(unittest.TestCase):
    def test_controls(self):
        self.assertEqual(CM.target("A", [], np.zeros((1, 7)), list(CM.RISKY) + ["CASH"]),
                         {s: 1 / 6 for s in CM.RISKY})
        self.assertEqual(CM.target("B", [], None, None), {"SPY": 0.6, "IEF": 0.4})

    def test_month_end_rows_include_decision_row(self):
        days = bdays("2020-01-27", 30)
        me = CM.month_end_rows(days)
        self.assertEqual(me[-1], len(days) - 1)
        months = [str(np.datetime64(int(days[i]), "D"))[:7] for i in me]
        self.assertEqual(months[:2], ["2020-01", "2020-02"])

    def test_gtaa_holds_only_assets_above_sma(self):
        days = bdays("2020-01-01", 260)
        n = len(days)
        names = list(CM.GTAA)
        up = np.linspace(100, 150, n)
        down = np.linspace(150, 100, n)
        closes = np.array([up, down, up, down, up]).T
        w = CM.gtaa(days, closes, names)
        self.assertEqual(w, {"SPY": 0.2, "IEF": 0.2, "GLD": 0.2})
        with self.assertRaises(CM.NotEnoughHistory):
            CM.gtaa(days[:100], closes[:100], names)

    def test_gem_branches(self):
        days = bdays("2019-01-01", 300)
        n = len(days)
        names = ["SPY", "EFA", "IEF", "CASH"]
        cash = np.linspace(100, 102, n)
        def run(spy_end, efa_end):
            c = np.array([np.linspace(100, spy_end, n), np.linspace(100, efa_end, n), np.full(n, 100.0), cash]).T
            return CM.gem(days, c, names)
        self.assertEqual(run(130, 120), {"SPY": 1.0})
        self.assertEqual(run(130, 140), {"EFA": 1.0})
        self.assertEqual(run(100.5, 140), {"IEF": 1.0}, "SPY ниже денег — облигации, даже если EFA растёт")

    def test_inverse_vol_proportional_and_sums_to_one(self):
        days, closes, names = synth()
        w = CM.inverse_vol(closes, names)
        self.assertAlmostEqual(sum(w.values()), 1.0)
        self.assertGreater(w["IEF"], w["VNQ"], "низкая волатильность — больший вес")
        lr = np.diff(np.log(closes[-64:, names.index("IEF")]))
        lv = np.diff(np.log(closes[-64:, names.index("VNQ")]))
        self.assertAlmostEqual(w["IEF"] / w["VNQ"], np.std(lv, ddof=1) / np.std(lr, ddof=1), places=9)

    def test_vol_target_caps_exposure_and_scales_down(self):
        days, closes, names = synth()
        w = CM.vol_target(closes, names)
        self.assertLessEqual(sum(w.values()), 1.0 + 1e-12)
        self.assertEqual(len(set(round(v, 12) for v in w.values())), 1, "равные доли внутри базы")
        hot = closes.copy()
        rng = np.random.default_rng(5)
        for j in range(6):
            hot[:, j] = 100 * np.cumprod(1 + rng.normal(0, 0.04, len(hot)))
        expect = 0.10 / (0.04 / math.sqrt(6) * math.sqrt(252))         # 6 независимых фондов по 4 % в день
        self.assertAlmostEqual(sum(CM.vol_target(hot, names).values()), expect, delta=0.06)
        self.assertAlmostEqual(CM.ewma_vol(np.full(300, 0.01)), 0.01 * math.sqrt(252), places=6)

    def test_hrp_weights_valid_and_two_cluster_split(self):
        days, closes, names = synth(seed=3)
        w = CM.hrp(closes, names)
        self.assertAlmostEqual(sum(w.values()), 1.0)
        self.assertTrue(all(v > 0 for v in w.values()))
        # два независимых блока одинаковых активов: каждый блок получает долю обратно пропорционально дисперсии
        rng = np.random.default_rng(9)
        n = 400
        f1, f2 = rng.normal(0, 0.01, n), rng.normal(0, 0.02, n)
        cols = []
        for i, f in enumerate((f1, f1, f1, f2, f2, f2)):
            cols.append(100 * np.cumprod(1 + f + rng.normal(0, 1e-5, n)))
        m = np.array(cols).T
        w2 = CM.hrp(m, list(CM.RISKY))
        low = sum(w2[s] for s in CM.RISKY[:3])
        cov = np.cov(m[-253:][1:] / m[-253:][:-1] - 1, rowvar=False)
        v0, v1 = CM._cluster_var(cov, [0, 1, 2]), CM._cluster_var(cov, [3, 4, 5])
        self.assertAlmostEqual(low, 1 - v0 / (v0 + v1), places=9, msg="первое деление — между блоками")
        self.assertAlmostEqual(low, 0.8, delta=0.06, msg="дисперсии блоков ≈ 1:4 → доли ≈ 0.8 / 0.2")

    def test_single_linkage_deterministic(self):
        d = np.array([[0, 1, 5, 6], [1, 0, 5, 6], [5, 5, 0, 2], [6, 6, 2, 0]], float)
        self.assertEqual(CM._single_linkage(d), [(0, 1), (2, 3), (4, 5)])
        self.assertEqual(CM._quasi_diag(CM._single_linkage(d), 4), [0, 1, 2, 3])


class Data(unittest.TestCase):
    def test_splice_chains_alpaca_returns_after_splice_day(self):
        yd = np.array([C.day_of(x) for x in ("2015-12-30", "2015-12-31", "2016-01-04", "2016-01-05")])
        ad = np.array([C.day_of(x) for x in ("2016-01-04", "2016-01-05", "2016-01-06")])
        sp = C.splice({"SPY": {"days": yd, "close": np.array([10.0, 11.0, 12.0, 99.0])}},
                      {"SPY": {"days": ad, "close": np.array([200.0, 210.0, 189.0])}})["SPY"]
        self.assertEqual([C.iso(x) for x in sp["days"]], ["2015-12-30", "2015-12-31", "2016-01-04", "2016-01-05",
                                                          "2016-01-06"])
        np.testing.assert_allclose(sp["close"], [10, 11, 12, 12 * 1.05, 12 * 1.05 * 0.9])

    def test_cash_index_uses_previous_day_rate(self):
        days = np.array([C.day_of(x) for x in ("2020-01-02", "2020-01-03", "2020-01-06")])
        tb = {"by_day": {C.day_of("2020-01-02"): 3.65, C.day_of("2020-01-03"): 0.0}}
        idx = C.cash_index(days, tb)
        self.assertAlmostEqual(idx[1], 1.0365 ** (1 / 365))
        self.assertAlmostEqual(idx[2], idx[1], msg="ставка 0 на 01-03 → рост за выходные 0")

    def test_no_lookahead_on_synthetic_panel(self):
        days, closes, names = synth(n=900)
        panel = P.build_panel({s: (days, closes[:, j]) for j, s in enumerate(names)})
        st = int(np.searchsorted(panel.days, days[400]))
        for m in ("A", "B", "C", "D", "E", "F", "HRP", "EW5"):
            self.assertTrue(P.check_no_lookahead(panel, C.target_fn(m), "M", st)["ok"], m)

    def test_weights_long_only_no_leverage_cash_explicit(self):
        days, closes, names = synth(n=900)
        panel = P.build_panel({s: (days, closes[:, j]) for j, s in enumerate(names)})
        for m in ("A", "B", "C", "D", "E", "F", "HRP"):
            w = C.target_fn(m)(panel, 800)
            self.assertTrue(np.all(w >= 0), m)
            self.assertAlmostEqual(float(w.sum()), 1.0, msg=m)


class Prereg(unittest.TestCase):
    def test_definition_frozen(self):
        self.assertEqual(D.definition_sha(), "09a8f6d807a9ea07", "предрегистрация CORE после коммита не меняется")
        self.assertEqual(D.N_TRIALS, 7)
        self.assertEqual(set(D.PRIMARY_CONTROL), {"C", "D", "E", "F", "HRP"})

    def test_models_match_definition_parameters(self):
        self.assertEqual(CM.GTAA_SMA_MONTHS, D.MODELS["C"]["params"]["sma_months"])
        self.assertEqual(CM.GEM_LOOKBACK_MONTHS, D.MODELS["D"]["params"]["lookback_months"])
        self.assertEqual(CM.INVVOL_SESSIONS, D.MODELS["E"]["params"]["vol_sessions"])
        f = D.MODELS["F"]["params"]
        self.assertEqual((CM.VT_LAMBDA, CM.VT_WINDOW, CM.VT_INIT, CM.VT_TARGET, CM.VT_CAP),
                         (f["lambda"], f["window"], f["init"], f["target_vol"], f["cap"]))
        self.assertEqual(CM.HRP_SESSIONS, D.MODELS["HRP"]["params"]["cov_sessions"])
        self.assertEqual(CM.RISKY, D.RISKY)
        self.assertEqual(CM.GTAA, D.MODELS["C"]["params"]["assets"])

    def test_docs_have_no_call_to_action_words(self):
        from pathlib import Path
        root = Path(__file__).resolve().parent.parent
        for rel in ("docs/CORE_PORTFOLIO.md", "strategy_lab/core_def.py", "strategy_lab/core_models.py"):
            txt = (root / rel).read_text(encoding="utf-8").lower()
            for w in ("покупай", "продавай", "входи", "сигнал"):
                self.assertNotIn(w, txt, rel)


if __name__ == "__main__":
    unittest.main()
