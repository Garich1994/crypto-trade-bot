"""Пакет macro (strategy_lab/macro.py, scripts/research_macro.py) и клиент ALFRED (market_intel/alfred_client.py):
разбор Treasury и CP, индикаторы «на момент решения» (лаг ≥ 1 рабочий день), веса в стрессе, начисление TBILL,
отсутствие заглядывания вперёд, парный бутстреп, правило решения, ключ FRED не печатается, политика блокирует
запрос до сети. Сеть и реальные данные не используются."""
import importlib.util
import tempfile
import unittest
from pathlib import Path

import numpy as np

from market_intel import alfred_client as A
from strategy_lab import macro as M
from strategy_lab import macro_def as D
from strategy_lab import portfolio as P

ROOT = Path(__file__).resolve().parent.parent
FORBIDDEN = ("покупай", "продавай", "входи", "сигнал")
D0 = M.day_of("2015-01-01")


def _script():
    spec = importlib.util.spec_from_file_location("research_macro", ROOT / "scripts" / "research_macro.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _weekdays(n_days: int, d0: int = D0) -> np.ndarray:
    days = np.arange(d0, d0 + n_days)
    return days[((days + 3) % 7) < 5]                     # 1970-01-01 — четверг; пн..пт


def _ser(days, values) -> dict:
    return {"days": np.asarray(days, np.int64), "value": np.asarray(values, float)}


def _panel(n_days: int = 900, seed: int = 0, vol_tail: float | None = None):
    rng = np.random.default_rng(seed)
    days = _weekdays(n_days)
    etf = {}
    for a in D.ETF:
        r = rng.normal(0.0003, 0.01, len(days))
        if a == "SPY" and vol_tail is not None:
            r[-21:] = rng.normal(0.0, vol_tail, 21)
        etf[a] = {"days": days, "close": 100 * np.cumprod(1 + r)}
    y3m = _ser(days, np.full(len(days), 3.65))
    mi = {"curve": _ser(days, np.full(len(days), 1.0)), "credit": _ser(days, np.full(len(days), 0.2)), "y3m": y3m}
    pan, extra = M.build(etf, mi, start=M.iso(days[0]), end=M.iso(days[-1]))
    return pan, extra, mi


class TestDefinition(unittest.TestCase):
    def test_prereg_hash_pinned(self):
        self.assertEqual(D.definition_sha(), "b1390d39d857e8fa")
        self.assertEqual(_script().PREREG_SHA, D.definition_sha())

    def test_trial_budget(self):
        self.assertEqual(D.N_TRIALS, 6)
        self.assertLessEqual(D.N_TRIALS, 6)

    def test_no_forbidden_words(self):
        for f in ("strategy_lab/macro_def.py", "strategy_lab/macro.py", "scripts/research_macro.py",
                  "market_intel/alfred_client.py", "docs/RESEARCH_MACRO.md", "tests/test_research_macro.py"):
            text = (ROOT / f).read_text(encoding="utf-8").lower()
            for w in FORBIDDEN:
                self.assertNotIn(w, text.replace('"' + w + '"', ""), f"{f}: «{w}»")


class TestParsing(unittest.TestCase):
    def test_treasury(self):
        raw = ('Date,"1 Mo","3 Mo","2 Yr","10 Yr","30 Yr"\n12/09/2026,4.30,4.38,4.78,4.92,5.31\n'
               '12/08/2026,4.29,,4.83,5.01,5.38\n01/02/1990,,7.83,7.87,7.94,8.00\n').encode()
        tr = M.parse_treasury([raw])
        self.assertEqual(M.iso(tr["UST_10Y"]["days"][0]), "1990-01-02")
        self.assertEqual(len(tr["UST_3M"]["days"]), 2)                  # пустая ячейка не превращается в ноль
        mi = M.macro_inputs(tr, {"CP_A2P2_30": _ser([], []), "CP_AA_30": _ser([], [])})
        self.assertAlmostEqual(float(mi["curve"]["value"][-1]), 4.92 - 4.38)

    def test_treasury_conflicting_duplicate(self):
        a = b'Date,"3 Mo","10 Yr"\n12/09/2026,4.38,4.92\n'
        b = b'Date,"3 Mo","10 Yr"\n12/09/2026,4.40,4.92\n'
        with self.assertRaises(ValueError):
            M.parse_treasury([a, b])

    def test_cp(self):
        hdr = ['"Series Description","30-Day A2/P2","30-Day AA"', '"Unit:","Percent","Percent"',
               '"Multiplier:","1","1"', '"Currency:","NA","NA"', '"Unique Identifier: ","CP/x","CP/y"',
               '"Time Period","RIFSPPNA2P2D30_N.B","RIFSPPNAAD30_N.B"', "2026-12-07,4.45,ND", "2026-12-08,4.45,4.18"]
        cp = M.parse_cp(("\n".join(hdr) + "\n").encode())
        self.assertEqual(len(cp["CP_AA_30"]["days"]), 1)
        sp = M.spread(cp["CP_A2P2_30"], cp["CP_AA_30"])
        self.assertEqual(M.iso(sp["days"][0]), "2026-12-08")
        self.assertAlmostEqual(float(sp["value"][0]), 0.27)


class TestPointInTime(unittest.TestCase):
    def test_asof_strictly_before_and_max_age(self):
        s = _ser([D0, D0 + 1, D0 + 2], [1.0, 2.0, 3.0])
        self.assertEqual(M.asof_index(s, D0 + 2), 1)                    # значение даты решения не используется
        self.assertIsNone(M.asof_index(s, D0))
        self.assertIsNone(M.asof_index(s, D0 + 2 + 11))                  # старше 10 дней
        self.assertEqual(M.asof_index(s, D0 + 12), 2)

    def test_curve_inversion_with_lag(self):
        s = _ser([D0, D0 + 1], [0.5, -0.1])
        self.assertFalse(M.curve_state(s, D0 + 1)["stressed"])          # инверсия опубликована только для D0+1
        self.assertTrue(M.curve_state(s, D0 + 2)["stressed"])

    def test_credit_rule(self):
        days = np.arange(D0, D0 + 300)
        v = np.full(300, 0.20)
        s = _ser(days, v)
        st = M.credit_state(s, D0 + 300)
        self.assertTrue(st["available"])
        self.assertFalse(st["stressed"])
        v2 = v.copy()
        v2[-5:] = 0.31                                                    # среднее 5 > 1.5 × 0.20
        self.assertTrue(M.credit_state(_ser(days, v2), D0 + 300)["stressed"])
        self.assertFalse(M.credit_state(_ser(days[:200], v[:200]), D0 + 200)["available"])   # < 252 наблюдений
        low = np.full(300, 0.01)
        low[-5:] = 0.07                                                   # порог 1.5 × max(0.01, 0.05) = 0.075
        self.assertFalse(M.credit_state(_ser(days, low), D0 + 300)["stressed"])

    def test_vol_state(self):
        pan, _, _ = _panel(900, vol_tail=0.04)
        st = M.vol_state(pan, pan.T - 1)
        self.assertTrue(st["available"])
        self.assertTrue(st["stressed"])
        calm, _, _ = _panel(900, seed=1)
        self.assertFalse(M.vol_state(calm, calm.T - 1)["stressed"])
        self.assertFalse(M.vol_state(calm, 200)["available"])          # меньше 273 закрытий

    def test_tbill_accrual_uses_prior_rate(self):
        days = np.array([D0, D0 + 1, D0 + 4], np.int64)
        y = _ser([D0, D0 + 1, D0 + 4], [3.65, 7.30, 100.0])
        idx, r, miss = M.tbill_series(days, y)
        self.assertAlmostEqual(r[1], 0.0365 / 365)
        self.assertAlmostEqual(r[2], 0.0730 * 3 / 365)                  # ставка даты D0+4 не используется
        self.assertEqual(miss, 0)
        self.assertAlmostEqual(idx[-1], (1 + r[1]) * (1 + r[2]))


class TestRules(unittest.TestCase):
    def test_weights(self):
        pan, _, _ = _panel(400)
        w = dict(zip(pan.assets, M.stressed_weights(pan, "6040")))
        self.assertAlmostEqual(w["SPY"], 0.30)
        self.assertAlmostEqual(w["IEF"], 0.40)
        self.assertAlmostEqual(w["TBILL"], 0.30)
        w4 = dict(zip(pan.assets, M.stressed_weights(pan, "EW4")))
        self.assertAlmostEqual(w4["SPY"] + w4["EFA"], 0.25)
        self.assertAlmostEqual(w4["TBILL"], 0.25)
        self.assertAlmostEqual(sum(w4.values()), 1.0)
        self.assertAlmostEqual(sum(M.base_weights(pan, "EW4")), 1.0)

    def test_no_lookahead_panel_and_macro(self):
        pan, _, mi = _panel(900, vol_tail=0.03)
        start = 400
        for f in (None, *D.FILTERS):
            chk = P.check_no_lookahead(pan, M.target_fn("EW4", f, mi), "M", start, n_sample=6)
            self.assertTrue(chk["ok"], f)
        ts = P.decision_indices(pan.days, "M", start)
        for k in D.FILTERS:
            self.assertTrue(M.macro_lookahead_check(pan, mi, k, ts)["ok"], k)

    def test_run_filter_stressed_matches_manual(self):
        pan, _, mi = _panel(900)
        days = mi["curve"]["days"]
        mi["curve"] = _ser(days, np.full(len(days), -0.5))              # всё время инверсия
        start = 400
        sim_f, _ = P.run(pan, M.target_fn("6040", "curve", mi), "M", start)
        ts = P.decision_indices(pan.days, "M", start)
        sim_m = P.simulate(pan, [(int(t), M.stressed_weights(pan, "6040")) for t in ts], start=start)
        np.testing.assert_allclose(sim_f.net, sim_m.net)


class TestStats(unittest.TestCase):
    def test_paired_bootstrap_identical(self):
        rng = np.random.default_rng(3)
        m = rng.normal(0.005, 0.03, 180)
        tb = np.full(180, 0.002)
        b = M.paired_bootstrap(m, m, tb, reps=300)
        self.assertEqual(b["sharpe_excess"]["ci"], [0.0, 0.0])
        self.assertEqual(b["cagr"]["diff"], 0.0)

    def test_paired_bootstrap_detects_shift(self):
        rng = np.random.default_rng(4)
        m = rng.normal(0.005, 0.03, 240)
        tb = np.full(240, 0.001)
        b = M.paired_bootstrap(m + 0.004, m, tb, reps=500)
        self.assertGreater(b["sharpe_excess"]["ci"][0], 0)
        self.assertGreater(b["cagr"]["diff"], 0)

    def test_max_dd_includes_start(self):
        self.assertAlmostEqual(float(M.max_dd(np.array([-0.1, 0.05]))), -0.1)

    def test_decide(self):
        mk = lambda lo, hi: {"sharpe_excess": {"ci": [lo, hi]}}  # noqa: E731
        self.assertEqual(M.decide(mk(0.05, 0.4), 0.1, 0.97)["code"], "helps")
        self.assertEqual(M.decide(mk(0.05, 0.4), 0.1, 0.5)["code"], "not_proven_vs_trials")
        self.assertEqual(M.decide(mk(-0.4, -0.01), -0.2, 0.0)["code"], "hurts")
        self.assertEqual(M.decide(mk(-0.2, 0.3), 0.1, 0.99)["code"], "not_proven")
        self.assertEqual(M.decide(mk(0.05, 0.4), -0.01, 0.99)["code"], "not_proven")

    def test_monthly_csv_format(self):
        mod = _script()
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "x.csv"
            k = np.array([int(np.datetime64("2024-02", "M").astype(np.int64))])
            mod._write_monthly(p, k, np.array([0.0125]))
            self.assertEqual(p.read_text(encoding="utf-8").splitlines(), ["date,ret", "2024-02-29,0.0125"])


class TestAlfredClient(unittest.TestCase):
    KEY = "abcdef0123456789abcdef0123456789"

    def _file(self, d, text):
        p = Path(d) / "fred.env"
        p.write_text(text, encoding="utf-8")
        return p

    def test_load_key_and_masking(self):
        with tempfile.TemporaryDirectory() as d:
            c = A.AlfredClient.from_file(self._file(d, f"# owner\nFRED_API_KEY={self.KEY}\n"))
            self.assertNotIn(self.KEY, repr(c))
            with self.assertRaises(A.FredNotConfigured) as e:
                A.load_key(self._file(d, "FRED_API_KEY=SHORTKEY\n"))
            self.assertNotIn("SHORTKEY", str(e.exception))
            with self.assertRaises(A.FredNotConfigured):
                A.load_key(Path(d) / "missing.env")

    def test_policy_blocks_before_network(self):
        calls = []
        c = A.AlfredClient(self.KEY, transport=lambda url: calls.append(url) or (200, b"{}"))
        with self.assertRaises(A.FredPolicyDenied):
            c.vintages("UNRATE")
        self.assertEqual(calls, [])                                       # политика requires_consent — сети нет

    def test_allowed_policy_parses_and_redacts(self):
        payload = (b'{"observations": [{"date": "2008-01-01", "value": "5.0", "realtime_start": "2008-02-01", '
                   b'"realtime_end": "2008-02-29"}, {"date": "2008-01-01", "value": "4.9", "realtime_start": '
                   b'"2008-03-07", "realtime_end": "9999-12-31"}]}')
        seen, sleeps = [], []
        c = A.AlfredClient(self.KEY, transport=lambda url: seen.append(url) or (200, payload),
                           policy=lambda s, u: True, clock=lambda: 0.0, sleep=sleeps.append)
        obs = c.observations_pit("UNRATE")
        self.assertEqual([o.value for o in obs], [5.0, 4.9])
        self.assertIn("realtime_start=1776-07-04", seen[0])
        c.vintages("UNRATE", output_type=4)
        self.assertEqual(sleeps, [2.0])                                   # пауза между запросами
        bad = A.AlfredClient(self.KEY, transport=lambda url: (400, f"bad {url}".encode()), policy=lambda s, u: True)
        with self.assertRaises(A.FredHTTPError) as e:
            bad.vintages("UNRATE")
        self.assertNotIn(self.KEY, str(e.exception))
        self.assertIn("api_key=***", str(e.exception))


if __name__ == "__main__":
    unittest.main()
