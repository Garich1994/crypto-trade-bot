"""Intermarket Intelligence Engine: синтетические данные с известной истиной.

Проверяется: обнаружение построенного опережения на 2 дня (и только на нём), незначимость независимых рядов после
поправки, доходности как разности в б.п., отсутствие заглядывания вперёд для месячных рядов и версий, разбиение по
режимам, отсутствующие ряды → unavailable, детерминизм при фиксированном seed, сборщики входной структуры.
"""
from __future__ import annotations

import json
import math
import unittest
from pathlib import Path

import numpy as np

from corp import intermarket as im
from corp.macro_store import MacroStore
from market_data.models import Candle

DAY = im.DAY_MS
LAST = 20_000                 # последний день сетки (2024-10-04, пятница)
AS_OF = (LAST + 1) * DAY      # конец последнего дня
FAST = {"bootstrap_B": 300}


def bdays(lookback: int, last: int = LAST) -> list[int]:
    return [d for d in range(last - lookback, last + 1) if im._weekday(d) < 5]


def price_series(days, rets, start=100.0, calendar="us_equity", kind="price") -> dict:
    lv = start * np.exp(np.cumsum(np.nan_to_num(rets)))
    return {"kind": kind, "calendar": calendar,
            "points": [(im._day_str(d), float(v), (d + 1) * DAY) for d, v in zip(days, lv)]}


def pair(rep: dict, pid: str) -> dict:
    return next(p for p in rep["pairs"] if p["id"] == pid)


class LeadLag(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        rng = np.random.default_rng(11)
        cls.days = bdays(900)
        n = len(cls.days)
        ra = rng.normal(0, 0.02, n)
        rb = rng.normal(0, 0.015, n)
        rb[2:] += 0.6 * ra[:-2]                     # b_t зависит от a_{t-2}: a опережает b на 2 рабочих дня
        cls.series = {"A": price_series(cls.days, ra), "B": price_series(cls.days, rb, 50.0)}
        cls.rep = im.run(cls.series, AS_OF, [{"id": "ab", "a": "A", "b": "B"}],
                         params=dict(FAST, vol_ref="A", max_lag={"daily": 6}))

    def test_lead_detected_at_lag_two_only(self):
        p = pair(self.rep, "ab")
        self.assertEqual(p["status"], "ok")
        ll = p["lead_lag"]
        self.assertEqual(ll["null"]["method"], "circular_shift")
        self.assertEqual(ll["best_lag"]["lag"], 2)
        self.assertEqual(ll["significant_lags"], [2])
        lag2 = next(L for L in ll["lags"] if L["lag"] == 2)
        self.assertGreater(lag2["r"], 0.5)
        self.assertLess(lag2["p_holm"], 1e-6)
        for L in ll["lags"]:
            if L["lag"] != 2:
                self.assertFalse(L["significant"], L)
                self.assertGreater(L["p_holm"], 0.05, L)
        self.assertEqual(self.rep["multiple_testing"]["families"]["lead_lag"]["family_size"], 13)

    def test_contemporaneous_correlation_not_claimed(self):
        c = pair(self.rep, "ab")["correlation"]
        self.assertLess(abs(c["pearson"]), 0.1)
        self.assertFalse(c["significant"])
        self.assertIsNotNone(c["mbb"]["ci"][0])

    def test_wording_and_json(self):
        s = json.dumps(self.rep, ensure_ascii=False, allow_nan=False)
        self.assertIn("не означает причинность", self.rep["disclaimer"])
        self.assertIn("не доказательство причинности", pair(self.rep, "ab")["lead_lag"]["observation"])
        for w in ("покупай", "продавай", "входи", "сигнал"):
            self.assertNotIn(w, s.lower())


class Independent(unittest.TestCase):
    def test_independent_series_not_significant_after_correction(self):
        rng = np.random.default_rng(5)
        days = bdays(900)
        S = {k: price_series(days, rng.normal(0, 0.02, len(days))) for k in ("A", "B", "C")}
        pairs = [{"id": "ab", "a": "A", "b": "B"}, {"id": "ac", "a": "A", "b": "C"}, {"id": "bc", "a": "B", "b": "C"}]
        rep = im.run(S, AS_OF, pairs, params=dict(FAST, vol_ref="A"))
        fam = rep["multiple_testing"]["families"]
        self.assertEqual(fam["lead_lag"]["family_size"], 3 * 21)
        self.assertEqual(fam["lead_lag"]["n_significant"], 0)
        self.assertEqual(fam["correlation"]["n_significant"], 0)
        for p in rep["pairs"]:
            self.assertEqual(p["status"], "ok")
            self.assertEqual(p["lead_lag"]["significant_lags"], [])
            self.assertFalse(p["correlation"]["significant"])
            lo, hi = p["correlation"]["mbb"]["ci"]
            self.assertLess(lo, 0)
            self.assertGreater(hi, 0)
        # BH тоже ничего не находит
        rep_bh = im.run(S, AS_OF, pairs, params=dict(FAST, vol_ref="A", correction="bh"))
        self.assertEqual(rep_bh["multiple_testing"]["families"]["lead_lag"]["n_significant"], 0)


class Yields(unittest.TestCase):
    def test_transform_bp_and_log(self):
        r, info = im.transform_levels([4.00, 4.05, 3.95, np.nan, 4.0], "yield_pct")
        self.assertEqual(info["transform"], "diff_bp")
        self.assertTrue(math.isnan(r[0]))
        self.assertAlmostEqual(r[1], 5.0)
        self.assertAlmostEqual(r[2], -10.0)
        self.assertTrue(math.isnan(r[3]) and math.isnan(r[4]))
        neg, _ = im.transform_levels([-0.50, -0.40, 0.0, 0.10], "rate_pct")   # отрицательные и нулевые ставки
        np.testing.assert_allclose(neg[1:], [10.0, 40.0, 10.0])
        lr, li = im.transform_levels([100.0, 110.0, -1.0], "price")
        self.assertEqual(li["transform"], "log_return")
        self.assertAlmostEqual(lr[1], math.log(1.1))
        self.assertEqual(li["nonpositive_levels"], 1)
        with self.assertRaises(ValueError):
            im.transform_levels([1.0, 2.0], "percent")

    def test_yield_pair_uses_bp_changes_and_spreads(self):
        rng = np.random.default_rng(3)
        days = bdays(700)
        n = len(days)
        bp10 = rng.normal(0, 6, n)
        bp2 = 0.7 * bp10 + rng.normal(0, 3, n)
        y10 = 4.0 + np.cumsum(bp10) / 100
        y2 = 4.5 + np.cumsum(bp2) / 100
        rbtc = -0.002 * bp10 + rng.normal(0, 0.005, n)          # связь с изменением доходности в б.п.
        S = {"UST_10Y": {"kind": "yield_pct", "calendar": "us_treasury",
                         "points": [(im._day_str(d), float(v), (d + 1) * DAY) for d, v in zip(days, y10)]},
             "UST_2Y": {"kind": "yield_pct", "calendar": "us_treasury",
                        "points": [(im._day_str(d), float(v), (d + 1) * DAY) for d, v in zip(days, y2)]},
             "BTC": price_series(days, rbtc, 60000.0, "crypto_24x7")}
        pairs = [p for p in im.DEFAULT_PAIRS if p["id"] in ("ust10y_btc", "curve_2s10s_btc")]
        rep = im.run(S, AS_OF, pairs, params=FAST)
        p = pair(rep, "ust10y_btc")
        self.assertEqual(p["status"], "ok")
        self.assertEqual(p["transforms"], {"UST_10Y": "diff_bp", "BTC": "log_return"})
        self.assertLess(p["correlation"]["pearson"], -0.8)
        self.assertEqual(p["levels"]["UST_10Y"]["unit"], "%")
        c = pair(rep, "curve_2s10s_btc")
        self.assertEqual(c["status"], "ok")
        self.assertEqual(c["transforms"]["UST_2S10S"], "diff_bp")
        self.assertAlmostEqual(c["levels"]["UST_2S10S"]["last"], y10[-1] - y2[-1], places=4)
        self.assertEqual(rep["series"]["UST_2S10S"]["status"], "ok")


class NoLookAhead(unittest.TestCase):
    def monthly(self, known_day=5):
        pts = []
        for m in range(1, 13):
            y2, m2 = (2024, m + 1) if m < 12 else (2025, 1)
            from datetime import datetime, timezone
            kb = int(datetime(y2, m2, known_day, 12, tzinfo=timezone.utc).timestamp() * 1000)
            pts.append((f"2024-{m:02d}", 2000.0 + 10 * m, kb))
        return {"kind": "price", "calendar": "monthly", "points": pts}

    def test_monthly_never_before_known_by(self):
        spec = self.monthly()
        kb_of = {im.obs_last_day(p[0], True): p[2] for p in spec["points"]}
        as_of = (LAST + 1) * DAY        # 2024-10-04: известны значения по август включительно (сентябрь — 5 окт.)
        grid = im.make_grid("daily", as_of, 400)
        res = im.align_series(spec, grid, as_of, mode="availability", max_gap_days=60)
        used = 0
        for g, d in enumerate(grid):
            od = int(res["obs"][g])
            if od < 0:
                continue
            used += 1
            self.assertLessEqual(kb_of[od], (int(d) + 1) * DAY, im._day_str(d))   # известно к концу дня d
            self.assertGreater(int(d), od)                                       # никогда внутри своего месяца
        self.assertGreater(used, 100)
        self.assertEqual(res["stats"]["future_vintages_ignored"], 4)            # сентябрь–декабрь ещё не известны
        last = int(res["obs"][-1])
        self.assertEqual(im._day_str(last), "2024-08-31")
        # observation: значение ставится на конец месяца, но лишь если версия известна к as_of
        ob = im.align_series(spec, grid, as_of, mode="observation", max_gap_days=60)
        for g, d in enumerate(grid):
            if ob["obs"][g] >= 0:
                self.assertGreaterEqual(int(d), int(ob["obs"][g]))
        self.assertEqual(im._day_str(int(ob["obs"][-1])), "2024-08-31")

    def test_revision_visible_only_after_its_known_by(self):
        jan_end = im.obs_last_day("2024-01", True)
        kb1, kb2 = (jan_end + 5) * DAY + 3600_000, (jan_end + 20) * DAY + 3600_000
        spec = {"kind": "price", "calendar": "monthly",
                "points": [("2024-01", 100.0, kb1), ("2024-01", 105.0, kb2)]}
        as_of = (jan_end + 40) * DAY
        grid = im.make_grid("daily", as_of, 60)
        res = im.align_series(spec, grid, as_of, max_gap_days=60)
        for g, d in enumerate(grid):
            end = (int(d) + 1) * DAY
            v = res["levels"][g]
            if end < kb1:
                self.assertTrue(math.isnan(v))
            elif end < kb2:
                self.assertEqual(v, 100.0)
            else:
                self.assertEqual(v, 105.0)
        early = im.align_series(spec, grid, kb2 - 1, max_gap_days=60)        # as_of раньше пересмотра
        self.assertEqual(early["stats"]["future_vintages_ignored"], 1)
        self.assertNotIn(105.0, [x for x in early["levels"] if not math.isnan(x)])

    def test_run_ignores_points_known_after_as_of(self):
        rng = np.random.default_rng(8)
        days = bdays(600)
        S = {"A": price_series(days, rng.normal(0, 0.02, len(days))),
             "B": price_series(days, rng.normal(0, 0.02, len(days)))}
        cut = days[-100]
        as_of = (cut + 1) * DAY
        trimmed = {k: dict(v, points=[p for p in v["points"] if p[2] <= as_of]) for k, v in S.items()}
        pr = [{"id": "ab", "a": "A", "b": "B"}]
        full = im.run(S, as_of, pr, params=dict(FAST, vol_ref="A"))
        clean = im.run(trimmed, as_of, pr, params=dict(FAST, vol_ref="A"))
        self.assertEqual(pair(full, "ab")["correlation"], pair(clean, "ab")["correlation"])
        self.assertEqual(pair(full, "ab")["alignment"]["A"]["future_vintages_ignored"], 99)

    def test_gap_limit_filled_and_stale(self):
        days = bdays(200)
        holiday = days[50]
        gap = set(days[100:110])                                   # 10 рабочих дней без данных
        pts = [(im._day_str(d), 100.0 + i, (d + 1) * DAY) for i, d in enumerate(days)
               if d != holiday and d not in gap]
        grid = im.make_grid("daily", AS_OF, 200)
        res = im.align_series({"kind": "price", "calendar": "us_equity", "points": pts}, grid, AS_OF, max_gap_days=5)
        st = res["stats"]
        self.assertEqual(st["fresh"], len(pts))
        self.assertEqual(st["filled"], 1 + 3)                      # праздник + 3 дня внутри предела 5 календарных дней
        self.assertEqual(st["stale"], 10 - 3)
        self.assertEqual(st["missing"], 0)


class Regimes(unittest.TestCase):
    def test_volatility_regime_split(self):
        L = 1000
        days = bdays(L)
        n = len(days)
        rng = np.random.default_rng(21)
        sd = np.where((np.arange(n) // 110) % 2 == 0, 0.01, 0.03)
        ra_raw = rng.normal(0, 1, n) * sd
        ra = ra_raw.copy()
        ra[0] = np.nan                                            # как в движке: первое изменение не определено
        labels, _ = im.vol_regime_labels(ra, 30, 60)
        rb = np.where(labels == 1, ra_raw + rng.normal(0, 0.01, n), rng.normal(0, 0.02, n))
        rb[0] = 0.0
        S = {"A": price_series(days, np.r_[0.0, ra_raw[1:]]), "B": price_series(days, rb)}
        rep = im.run(S, AS_OF, [{"id": "ab", "a": "A", "b": "B"}],
                     params=dict(FAST, vol_ref="A", lookback_days={"daily": L}))
        vol = pair(rep, "ab")["regimes"]["volatility"]
        self.assertEqual(vol["reference"], "A")
        hi, lo = vol["regimes"]["high_vol"], vol["regimes"]["low_vol"]
        self.assertGreater(hi["r"], 0.8)
        self.assertLess(abs(lo["r"]), 0.2)
        self.assertGreater(hi["ci"][0], lo["ci"][1])
        self.assertTrue(vol["difference"]["distinguishable"])
        self.assertEqual(pair(rep, "ab")["regimes"]["risk"]["status"], "unavailable")

    def test_regime_labels_have_no_look_ahead(self):
        rng = np.random.default_rng(4)
        r = rng.normal(0, 1, 600) * np.where(np.arange(600) % 200 < 100, 1, 3)
        full, _ = im.vol_regime_labels(r, 20, 40)
        part, _ = im.vol_regime_labels(r[:350], 20, 40)
        np.testing.assert_array_equal(full[:350], part)
        r2 = r.copy()
        r2[350:] = r2[350:] * 100                                 # будущее изменили — прошлые метки те же
        np.testing.assert_array_equal(im.vol_regime_labels(r2, 20, 40)[0][:351], full[:351])

    def test_risk_proxy_split(self):
        days = bdays(900)
        n = len(days)
        rng = np.random.default_rng(9)
        rspx = rng.normal(0, 0.01, n)
        S = {"SP500": price_series(days, rspx, 5000.0, kind="index"),
             "BTC": price_series(days, rng.normal(0, 0.03, n), 60000.0, "crypto_24x7"),
             "PAXG": price_series(days, rng.normal(0, 0.01, n), 2400.0, "crypto_24x7")}
        rep = im.run(S, AS_OF, [p for p in im.DEFAULT_PAIRS if p["id"] in ("btc_paxg", "btc_sp500")], params=FAST)
        risk = pair(rep, "btc_paxg")["regimes"]["risk"]
        self.assertEqual(risk["proxy"], "SP500")
        self.assertEqual(set(risk["regimes"]), {"risk_on", "risk_off"})
        self.assertIn("p_value", risk["difference"])
        self.assertIn("note", pair(rep, "btc_sp500")["regimes"]["risk"])     # прокси — часть пары
        rs = pair(rep, "btc_paxg")["relative_strength"]
        self.assertEqual(rs["status"], "ok")
        self.assertIn("не прогноз", rs["note"])
        self.assertEqual(pair(rep, "btc_paxg")["divergence"]["status"], "ok")


class Availability(unittest.TestCase):
    def test_missing_series_are_unavailable_not_exceptions(self):
        days = bdays(400)
        rng = np.random.default_rng(1)
        S = {"BTC": price_series(days, rng.normal(0, 0.03, len(days)), 60000.0, "crypto_24x7"),
             "UST_10Y": {"kind": "yield_pct", "calendar": "us_treasury", "points": []},
             "PAXG": {"kind": "weird", "calendar": "crypto_24x7", "points": [("2024-01-02", 1.0, 0)]}}
        rep = im.run(S, AS_OF)
        json.dumps(rep, allow_nan=False)
        self.assertEqual(len(rep["pairs"]), len(im.DEFAULT_PAIRS))
        self.assertEqual(rep["status_counts"]["unavailable"], len(im.DEFAULT_PAIRS))
        for p in rep["pairs"]:
            self.assertEqual(p["status"], "unavailable")
            self.assertTrue(p["missing"])
        self.assertEqual(pair(rep, "btc_nasdaq")["missing"][0]["series"], "NASDAQ")
        self.assertIn("пуст", pair(rep, "ust10y_btc")["missing"][0]["reason"])
        self.assertIn("kind", pair(rep, "btc_paxg")["missing"][0]["reason"])
        self.assertEqual({m["series"] for m in pair(rep, "eurusd_rate_diff")["missing"]},
                         {"EURUSD", "UST_2Y", "EUR_SHORT_RATE"})
        self.assertEqual(rep["series"]["BREAKEVEN_5Y"]["status"], "unavailable")
        self.assertTrue(rep["disclaimer"])

    def test_insufficient_data(self):
        days = bdays(40)
        rng = np.random.default_rng(2)
        S = {"A": price_series(days, rng.normal(0, 0.02, len(days))),
             "B": price_series(days, rng.normal(0, 0.02, len(days)))}
        rep = im.run(S, AS_OF, [{"id": "ab", "a": "A", "b": "B"}], params=FAST)
        p = pair(rep, "ab")
        self.assertEqual(p["status"], "insufficient_data")
        self.assertLess(p["n"], p["min_obs"])
        self.assertNotIn("correlation", p)

    def test_backfill_note_in_availability_mode(self):
        days = bdays(500)
        rng = np.random.default_rng(6)
        late = AS_OF - DAY // 2                                   # вся история загружена за полдня до as_of
        S = {k: {"kind": "price", "calendar": "us_equity",
                 "points": [(im._day_str(d), float(v), late) for d, v in
                            zip(days, 100 * np.exp(np.cumsum(rng.normal(0, 0.02, len(days)))))]}
             for k in ("A", "B")}
        pr = [{"id": "ab", "a": "A", "b": "B"}]
        rep = im.run(S, AS_OF, pr, params=dict(FAST, vol_ref="A"))
        p = pair(rep, "ab")
        self.assertEqual(p["status"], "insufficient_data")
        self.assertTrue(any("observation" in n for n in p["notes"]))
        obs = im.run(S, AS_OF, pr, params=dict(FAST, vol_ref="A", alignment="observation"))
        self.assertEqual(pair(obs, "ab")["status"], "ok")
        self.assertEqual(obs["alignment"]["mode"], "observation")


class Determinism(unittest.TestCase):
    def test_same_seed_same_report(self):
        days = bdays(500)
        rng = np.random.default_rng(13)
        S = {"A": price_series(days, rng.normal(0, 0.02, len(days))),
             "B": price_series(days, rng.normal(0, 0.02, len(days)))}
        pr = [{"id": "ab", "a": "A", "b": "B"}]
        r1 = im.run(S, AS_OF, pr, params=dict(FAST, vol_ref="A"))
        r2 = im.run(S, AS_OF, pr, params=dict(FAST, vol_ref="A"))
        self.assertEqual(json.dumps(r1, sort_keys=True), json.dumps(r2, sort_keys=True))
        self.assertEqual(r1["params"]["seed"], im.DEFAULT_PARAMS["seed"])
        mbb = pair(r1, "ab")["correlation"]["mbb"]
        self.assertEqual(mbb["B"], 300)
        r3 = im.run(S, AS_OF, pr, params=dict(FAST, vol_ref="A", seed=1))
        self.assertNotEqual(pair(r3, "ab")["correlation"]["mbb"]["seed"], mbb["seed"])


class FakeHistory:
    def __init__(self, candles):
        self.candles = candles
        self.calls = []

    def query(self, source, market, symbol, tf, start_ms=None, end_ms=None, as_of_ms=None):
        self.calls.append((source, market, symbol, tf, as_of_ms))
        return [c for c in self.candles if c.symbol == symbol and (as_of_ms is None or c.close_time <= as_of_ms)]


class Builders(unittest.TestCase):
    def test_from_macro_store_as_of(self):
        st = MacroStore()
        self.addCleanup(st._con.close)
        t0 = (LAST - 30) * DAY
        fid = st.begin_fetch("treasury", "https://example.invalid", t0)
        for i in range(5):
            st.record(series="UST_YLD_NOM_10Y", period=im._day_str(LAST - 40 + i), value=4.0 + i / 100,
                      source="treasury", fetch_id=fid, known_by_ms=t0, attribution="test")
        st.record(series="UST_YLD_NOM_10Y", period=im._day_str(LAST - 40), value=4.5, source="treasury",
                  fetch_id=fid, known_by_ms=t0 + 10 * DAY, attribution="test")         # пересмотр позже
        st.record(series="UST_YLD_NOM_10Y", period=im._day_str(LAST - 20), value=4.2, source="treasury",
                  fetch_id=fid, known_by_ms=t0 + 20 * DAY, attribution="test")         # будущий период
        before = im.series_from_macro_store(st, t0 + 5 * DAY, names=["UST_10Y", "UST_2Y", "BTC"])
        self.assertEqual(set(before), {"UST_10Y", "UST_2Y"})                         # BTC — из HistoryStore
        self.assertEqual(before["UST_2Y"]["points"], [])
        pts = before["UST_10Y"]["points"]
        self.assertEqual(len(pts), 5)
        self.assertTrue(all(p[2] <= t0 + 5 * DAY for p in pts))
        self.assertNotIn(4.5, [p[1] for p in pts])
        after = im.series_from_macro_store(st, t0 + 15 * DAY, names=["UST_10Y"])
        vals = [p[1] for p in after["UST_10Y"]["points"]]
        self.assertIn(4.0, vals)                                     # старая версия сохранена для дней до пересмотра
        self.assertIn(4.5, vals)
        self.assertNotIn(4.2, vals)
        self.assertEqual(after["UST_10Y"]["kind"], "yield_pct")
        latest = im.series_from_macro_store(st, t0 + 15 * DAY, names=["UST_10Y"], all_vintages=False)
        self.assertEqual(len(latest["UST_10Y"]["points"]), 5)

    def test_from_history_known_at_close(self):
        cs = [Candle("gemini", "spot", "BTCUSD", "1d", d * DAY, 1, 1, 1, 100.0 + d - LAST, 1, None, True)
              for d in range(LAST - 10, LAST + 1)]
        fake = FakeHistory(cs)
        s = im.series_from_history(fake, source="gemini", market="spot", symbol="BTCUSD", as_of_ms=AS_OF - 1)
        self.assertEqual(len(s["points"]), 10)                       # последняя свеча закроется ровно в AS_OF
        for obs, _, kb in s["points"]:
            self.assertEqual(kb, obs + DAY)
        built = im.build_series(AS_OF, history_store=fake)
        self.assertEqual(set(built), {"BTC", "PAXG"})
        self.assertEqual(built["PAXG"]["points"], [])
        self.assertEqual(len(built["BTC"]["points"]), 11)
        with self.assertRaises(ValueError):
            im.series_from_history(fake, source="gemini", market="spot", symbol="BTCUSD", as_of_ms=AS_OF, tf="1h")


class Hygiene(unittest.TestCase):
    def test_no_forbidden_words_or_sqlite(self):
        text = (Path(__file__).resolve().parent.parent / "corp" / "intermarket.py").read_text(encoding="utf-8")
        for bad in ("place_order", "create_order", "testnet", "broker_agent", "paper_agent", "BINANCE_API",
                    "sqlite", "urllib", "requests", "socket"):
            self.assertNotIn(bad, text)
        for w in ("покупай", "продавай", "входи", "сигнал"):
            self.assertNotIn(w, text.lower())

    def test_default_pairs_reference_known_series(self):
        known = set(im.DEFAULT_CATALOG) | set(im.DEFAULT_DERIVED)
        for p in im.DEFAULT_PAIRS:
            self.assertIn(p["a"], known)
            self.assertIn(p["b"], known)
        for d in im.DEFAULT_DERIVED.values():
            self.assertIn(d["a"], im.DEFAULT_CATALOG)
            self.assertIn(d["b"], im.DEFAULT_CATALOG)


if __name__ == "__main__":
    unittest.main()
