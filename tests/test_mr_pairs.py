"""Пакет C/E/F (brokers/mt5/research/mrpairs.py): закреплённая предрегистрация, причинность условий, разнесение
сделок по дням, совпадение решений пар с simulator.simulate_pair, ADF, бутстреп, случайный контроль, разложение
ночь/день с поправкой на дивиденды, проверка данных Alpaca, хранилище MT5 только на чтение, правило решения."""
from __future__ import annotations

import calendar
import contextlib
import io
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

import numpy as np

from brokers.mt5.history import MT5History
from brokers.mt5.research import families as FAM
from brokers.mt5.research import features as F
from brokers.mt5.research import mrpairs as M
from brokers.mt5.research import xinst2 as X2
from brokers.mt5.research.costs import SymbolCosts
from brokers.mt5.research.simulator import simulate_pair

DAY = 86400
FORBIDDEN = ("покупай", "продавай", "входи", "сигнал")
ROOT = Path(__file__).resolve().parent.parent


def ts(*a):
    return calendar.timegm(a + (0,) * (6 - len(a)))


def walk(n, seed=1, p0=100.0, sigma=0.01, start=None):
    rng = np.random.default_rng(seed)
    t0 = start or ts(2010, 1, 4)
    c = p0 * np.exp(np.cumsum(rng.normal(0, sigma, n)))
    o = np.r_[p0, c[:-1]] * np.exp(rng.normal(0, sigma / 3, n))
    return M.Asset("X", t0 + DAY * np.arange(n), o, c)


class Pinned(unittest.TestCase):
    def test_definition_and_trial_count(self):
        self.assertEqual(M.n_trials_planned(), 36)
        for g in (M.PKG_C["grid"], M.PKG_F["grid"]):
            self.assertLessEqual(len(g), 3)
            self.assertLessEqual(len(M.grid(g)), 8)
        self.assertEqual(len(M.definition_sha()), 16)
        self.assertEqual(M.PKG_F["sets"]["mt5"]["pairs"], dict(FAM.PAIRS))
        etf = set(X2.UNIVERSES["us_etf"]["symbols"])
        self.assertTrue(set(M.PKG_C["symbols"]) <= etf)
        self.assertTrue({s for ab in M.PKG_F["sets"]["etf"]["pairs"].values() for s in ab} <= etf)
        self.assertTrue({"BTCUSDT", "ETHUSDT"} <= set(X2.UNIVERSES["crypto"]["symbols"]))
        self.assertEqual(M.PKG_E["universes"]["us_stocks"], X2.UNIVERSES["us_stocks"]["symbols"])
        self.assertEqual(len(M.EXT_DATA["manifest_sha256"]), 64)
        self.assertEqual(M.PKG_F["exit"], {**FAM.PAIR_EXIT, "max_bars": FAM.PAIR_MAX_BARS["1d"]})

    def test_texts_have_no_forbidden_words(self):
        text = json.dumps(M.definition(), ensure_ascii=False).lower()
        doc = ROOT / "docs" / "RESEARCH_MR_PAIRS.md"
        if doc.exists():
            text += doc.read_text(encoding="utf-8").lower()
        for w in FORBIDDEN:
            self.assertNotIn(w, text)

    def test_prereg_files_exist(self):
        for f in ("brokers/mt5/research/mrpairs.py", "scripts/research_mr_pairs.py"):
            self.assertTrue((ROOT / f).exists())

    def test_split_point_month_floor(self):
        s = M.split_point(ts(2010, 1, 1), ts(2020, 1, 1))
        self.assertEqual(M.iso(s), "2016-12-01")   # 0.7 × 3652 дня → 2016-12-31


class PackageC(unittest.TestCase):
    def test_rz_is_causal(self):
        a = walk(400, seed=3)
        full = M.rz(a.c, 3, 60)
        for cut in (100, 250, 399):
            part = M.rz(a.c[:cut], 3, 60)
            np.testing.assert_allclose(full[:cut], part, equal_nan=True)

    def test_trades_and_daily_attribution(self):
        a = walk(600, seed=5, sigma=0.015)
        for ex in ("recover", "time5"):
            spans = M.mr_trades(a, {"k": 3, "z_in": 1.5, "exit": ex}, start_i=70)
            self.assertTrue(spans)
            prev_x = -1
            for e, x, why, at_close in spans:
                self.assertGreater(e, prev_x)          # без пересечений, вход после выхода
                self.assertGreaterEqual(e, 70)
                if ex == "time5" and not at_close:
                    self.assertEqual(x - e, 5)
                if ex == "recover" and not at_close:
                    self.assertLessEqual(x - e, 10)
                prev_x = x
            sl, tr = M.long_trades_to_slot(a, spans, 0.0005, 2.0)
            for r in tr:
                if r["reason"] != "end":
                    self.assertAlmostEqual(r["gross"], a.o[r["x"]] / a.o[r["e"]] - 1, places=12)
                self.assertAlmostEqual(r["net"], r["gross"] - 0.001, places=12)
                self.assertAlmostEqual(r["stress"], r["gross"] - 0.002, places=12)
            self.assertAlmostEqual(sl.gross.sum(), sum(r["gross"] for r in tr), places=10)
            self.assertAlmostEqual(sl.net.sum(), sum(r["net"] for r in tr), places=10)

    def test_condition_on_close_entry_next_open(self):
        n = 120
        c = np.full(n, 100.0)
        c[:] = 100 * np.exp(np.random.default_rng(1).normal(0, 0.003, n).cumsum())
        c[100] = c[99] * 0.90                    # резкое падение на закрытии 100
        a = M.Asset("X", ts(2010, 1, 4) + DAY * np.arange(n), c.copy(), c)
        spans = M.mr_trades(a, {"k": 3, "z_in": 2.0, "exit": "time5"}, start_i=70)
        self.assertIn(101, [e for e, *_ in spans])

    def test_leg_days(self):
        o, c = np.array([10.0, 11, 12, 13]), np.array([10.5, 11.5, 12.5, 13.5])
        np.testing.assert_allclose(M.leg_days(o, c, 0, 2, False), [0.5, 1.0, 0.5])
        np.testing.assert_allclose(M.leg_days(o, c, 1, 3, True), [0.5, 1.0, 1.0])
        np.testing.assert_allclose(M.leg_days(o, c, 2, 2, False), [0.0])

    def test_random_entries(self):
        rng = np.random.default_rng(0)
        durs = [5, 3, 10, 1, 7]
        for _ in range(50):
            pl = M.random_entries(durs, 10, 100, rng)
            self.assertEqual(sorted(x - e for e, x in pl), sorted(durs))
            pl = sorted(pl)
            self.assertGreaterEqual(pl[0][0], 10)
            self.assertLessEqual(pl[-1][1], 100)
            for (e1, x1), (e2, x2) in zip(pl, pl[1:]):
                self.assertGreater(e2, x1)
        self.assertIsNone(M.random_entries([50, 50], 0, 90, rng))

    def test_clusters(self):
        tr = [{"entry_t": 0, "exit_t": 5}, {"entry_t": 3, "exit_t": 8}, {"entry_t": 8, "exit_t": 9},
              {"entry_t": 20, "exit_t": 21}, {"entry_t": 20, "exit_t": 25}]
        self.assertEqual(M.clusters(tr), 3)
        self.assertEqual(M.clusters([]), 0)

    def test_portfolio_equal_shares(self):
        s1, s2 = M.Slot("a", np.array([1, 2, 3])), M.Slot("b", np.array([2, 3, 4]))
        s1.net[:] = [0.01, 0.02, 0.03]
        s2.net[:] = [0.04, 0.05, 0.06]
        tt, ser = M.portfolio({"a": s1, "b": s2})
        np.testing.assert_array_equal(tt, [1, 2, 3, 4])
        np.testing.assert_allclose(ser["net"], [0.005, 0.03, 0.04, 0.03])


class PackageF(unittest.TestCase):
    def _pair(self, n=900, seed=7):
        rng = np.random.default_rng(seed)
        common = np.cumsum(rng.normal(0, 0.01, n))
        spread = np.zeros(n)
        for i in range(1, n):
            spread[i] = 0.9 * spread[i - 1] + rng.normal(0, 0.01)
        ca = 100 * np.exp(common + spread)
        cb = 50 * np.exp(common)
        oa = np.r_[ca[0], ca[:-1]] * np.exp(rng.normal(0, 0.002, n))
        ob = np.r_[cb[0], cb[:-1]] * np.exp(rng.normal(0, 0.002, n))
        t = ts(2012, 1, 2) + DAY * np.arange(n)
        return M.Asset("AAA", t, oa, ca), M.Asset("BBB", t, ob, cb)

    def _bars(self, a):
        rows = [{"open_time_ms": int(t) * 1000, "open": o, "high": max(o, c) * 1.001, "low": min(o, c) * 0.999,
                 "close": c, "spread_points": 2} for t, o, c in zip(a.t, a.o, a.c)]
        return F.from_rows(a.sym, "1d", rows)

    def test_same_decisions_as_simulate_pair(self):
        a, b = self._pair()
        spec = {"name": "AAA", "point": 0.01, "trade_contract_size": 1.0, "currency_profit": "USD", "swap_mode": 0}
        ba, bb = self._bars(a), self._bars(b)
        ca, cb = SymbolCosts(spec, ba.spread), SymbolCosts({**spec, "name": "BBB"}, bb.spread)
        for n, z_in in ((20, 1.5), (60, 2.0)):
            ref = simulate_pair(ba, bb, ca, cb, n=n, z_in=z_in, z_out=0.0, z_stop=4.0, max_bars=30)
            mine = M.pair_spans(a.c, b.c, n=n, z_in=z_in, z_out=0.0, z_stop=4.0, max_bars=30, start_k=n)
            self.assertGreater(len(ref), 5)
            self.assertEqual([(r["entry_t"], r["exit_t"], r["side_a"], r["reason"]) for r in ref],
                             [(int(a.t[e]), int(a.t[x]), s, w) for e, x, s, w, _ in mine])

    def test_filter_blocks_and_breakdown_exits(self):
        a, b = self._pair()
        allow = np.zeros(len(a), bool)
        none = M.pair_spans(a.c, b.c, n=20, z_in=1.5, z_out=0.0, z_stop=4.0, max_bars=30, start_k=250, allow=allow)
        self.assertEqual(none, [])
        brk = np.ones(len(a), bool)
        sp = M.pair_spans(a.c, b.c, n=20, z_in=1.5, z_out=0.0, z_stop=4.0, max_bars=30, start_k=250, brk=brk)
        self.assertTrue(sp)
        self.assertTrue(all(w in ("breakdown", "revert", "stop") and x - e == 1 for e, x, _, w, _ in sp))

    def test_pair_costs_both_legs(self):
        a, b = self._pair()
        sp = M.pair_spans(a.c, b.c, n=20, z_in=1.5, z_out=0.0, z_stop=4.0, max_bars=30, start_k=250)
        c0 = M.PctCost(0.0, short_annual=0.0)
        cc = M.PctCost(0.001, short_annual=0.0)
        sl0, tr0 = M.pair_slot("p", a, b, sp, c0, c0, c0, c0)
        sl1, tr1 = M.pair_slot("p", a, b, sp, cc, cc, cc, cc)
        for r0, r1 in zip(tr0, tr1):
            self.assertAlmostEqual(r0["gross"], r1["gross"], places=12)
            e, x = r1["e"], r1["x"]
            want = 0.001 * (2 + a.o[x] / a.o[e] + b.o[x] / b.o[e])
            self.assertAlmostEqual(r1["gross"] - r1["net"], want, places=10)
        # финансирование шорт-ноги — расход пропорционально календарным дням
        cf = M.PctCost(0.0, short_annual=0.365)
        _, trf = M.pair_slot("p", a, b, sp, cf, cf, cf, cf)
        r = trf[0]
        self.assertAlmostEqual(r["gross"] - r["net"], 0.365 * (a.t[r["x"]] - a.t[r["e"]]) / DAY / 365, places=10)
        self.assertAlmostEqual(sl1.net.sum(), sum(r["net"] for r in tr1), places=9)

    def test_mt5_cost_matches_simulator_prices(self):
        a, b = self._pair()
        spec = {"name": "AAA", "point": 0.01, "trade_contract_size": 100.0, "currency_profit": "USD", "swap_mode": 1,
                "swap_long": -5.0, "swap_short": 1.0, "swap_rollover3days": 3}
        ba = self._bars(a)
        sc = SymbolCosts(spec, ba.spread)
        mc = M.MT5Cost(sc, sc.spread_pts)
        e = 300
        self.assertAlmostEqual(mc.entry(a, 1, e), sc.spread_pts[e] * sc.pt + sc.slip)
        self.assertAlmostEqual(mc.entry(a, -1, e), sc.slip)
        self.assertAlmostEqual(mc.exit(a, -1, e), sc.spread_pts[e] * sc.pt + sc.slip)
        self.assertLess(mc.carry(a, 1, e, e + 10, a.o[e]), 0)
        with self.assertRaises(ValueError):
            M.MT5Cost(SymbolCosts({**spec, "currency_profit": "JPY"}, ba.spread), sc.spread_pts)

    def test_adf_separates_stationary_from_random_walk(self):
        rng = np.random.default_rng(11)
        stat, rw = [], []
        for _ in range(40):
            e = rng.normal(0, 1, 250)
            y = np.zeros(250)
            for i in range(1, 250):
                y[i] = 0.7 * y[i - 1] + e[i]
            stat.append(M.adf_t(y))
            rw.append(M.adf_t(np.cumsum(rng.normal(0, 1, 250))))
        self.assertGreater(np.mean(np.array(stat) <= -2.57), 0.9)
        self.assertLess(np.mean(np.array(rw) <= -2.57), 0.3)
        r = M.roll_adf_t(np.cumsum(rng.normal(0, 1, 300)), 250)
        self.assertTrue(np.isnan(r[:249]).all() and np.isfinite(r[249:]).all())


class Stats(unittest.TestCase):
    def test_boot_idx_blocks(self):
        rng = np.random.default_rng(1)
        idx = M.boot_idx(500, 50, 20, rng)
        self.assertEqual(idx.shape, (50, 500))
        self.assertTrue((idx >= 0).all() and (idx < 500).all())
        cont = np.mean((np.diff(idx, axis=1) % 500) == 1)
        self.assertGreater(cont, 0.9)                     # блоки ~20: ≈ 95 % соседних шагов подряд

    def test_daily_stats_ci_and_p(self):
        rng = np.random.default_rng(2)
        x = rng.normal(0.001, 0.01, 3000)
        s = M.daily_stats(x, 252)
        self.assertLess(s["ci_mean_daily"][0], 0.001)
        self.assertGreater(s["ci_mean_daily"][1], 0.001)
        self.assertLess(s["p_value"], 0.01)
        y = rng.normal(0, 0.01, 3000)
        z = M.daily_stats(y - y.mean() + 1e-6, 252)
        self.assertGreater(z["p_value"], 0.3)
        self.assertNotIn("ci_mean_daily", M.daily_stats(x, 252, n_boot=0))

    def test_verdict_rules(self):
        def seg(mean, ci_lo=None, clusters=50, stress=None):
            return {"net": {"mean_daily": mean, "ci_mean_daily": [ci_lo if ci_lo is not None else mean, 1]},
                    "stress": {"mean_daily": stress if stress is not None else mean},
                    "trades": {"clusters": clusters, "mean_net": mean * 5}}
        good = {"dev": seg(0.001), "holdout": seg(0.001), "full": seg(0.001, ci_lo=0.0002)}
        self.assertEqual(M.verdict(good, control_p95=0.0, dsr=0.97)["status"], "shadow_candidate")
        self.assertEqual(M.verdict(good, control_p95=0.0, dsr=0.5)["status"], "inconclusive")
        self.assertEqual(M.verdict(good, control_p95=0.1, dsr=0.97)["status"], "rejected")
        bad = {"dev": seg(0.001), "holdout": seg(-0.001), "full": seg(0.0005, ci_lo=-0.001)}
        self.assertEqual(M.verdict(bad, control_p95=None, dsr=0.1)["status"], "rejected")
        thin = {"dev": seg(0.001, clusters=5), "holdout": seg(0.001), "full": seg(0.001, ci_lo=0.0002)}
        self.assertEqual(M.verdict(thin, control_p95=None, dsr=0.99)["status"], "inconclusive")

    def test_select_needs_30_trades(self):
        mk = lambda sh, n: {"dev": {"net": {"sharpe": sh}, "trades": {"trades": n}}}  # noqa: E731
        self.assertEqual(M.select({"a": mk(1.0, 10), "b": mk(0.2, 40), "c": mk(0.1, 50)}), "b")
        self.assertIsNone(M.select({"a": mk(1.0, 10)}))


class PackageE(unittest.TestCase):
    def _days(self):
        return {
            "2020-03-02": {"o": [{"c": "O", "p": 100.0, "s": 1000, "x": "P"}, {"c": "O", "p": 100.2, "s": 5, "x": "T"}],
                           "c": [{"c": "6", "p": 101.0, "s": 9000, "x": "P"}, {"c": "6", "p": 101.1, "s": 50, "x": "T"}]},
            "2020-03-03": {"o": [{"c": "O", "p": 99.0, "s": 800, "x": "P"}],
                           "c": [{"c": "6", "p": 98.0, "s": 7000, "x": "P"}]},
            "2020-03-04": {"o": [{"c": "O", "p": 99.5, "s": 700, "x": "P"}],
                           "c": [{"c": "6", "p": 100.5, "s": 6000, "x": "P"}]},
        }

    def test_official_prices_primary_exchange(self):
        d = self._days()
        self.assertEqual(M.primary_exchange(d), "P")
        off = M.official_prices(d)
        self.assertEqual(off["2020-03-02"], (100.0, 101.0))
        self.assertEqual(off["2020-03-03"], (99.0, 98.0))
        # смена биржи листинга: с 03-04 крупнейшие записи — на Q
        d["2020-03-04"] = {"o": [{"c": "O", "p": 99.5, "s": 700, "x": "Q"}],
                           "c": [{"c": "6", "p": 100.5, "s": 6000, "x": "Q"}, {"c": "6", "p": 100.4, "s": 9, "x": "P"}]}
        self.assertEqual(M.official_prices(d)["2020-03-04"], (99.5, 100.5))
        self.assertEqual(M.chosen_exchanges(d)["close"], {"P": 2, "Q": 1})

    def test_dividend_goes_to_overnight(self):
        d = self._days()
        raw = {k: {"o": 0, "h": 1e9, "l": 0, "c": 50.0} for k in d}
        adj = {"2020-03-02": {"c": 49.5}, "2020-03-03": {"c": 50.0}, "2020-03-04": {"c": 50.0}}  # экс-дата 03-03
        a = M.e_asset("S", d, raw, adj)
        cal, on, idr = M.e_panel({"S": a})
        f2 = 49.5 / 50
        self.assertAlmostEqual(on[1, 0], 99.0 / (101.0 * f2) - 1, places=12)
        self.assertAlmostEqual(idr[1, 0], 98.0 / 99.0 - 1, places=12)
        cc = a.c[1] / a.c[0] - 1
        self.assertAlmostEqual((1 + on[1, 0]) * (1 + idr[1, 0]) - 1, cc, places=12)
        self.assertTrue(np.isnan(on[0, 0]))

    def test_missing_day_breaks_overnight(self):
        a = M.Asset("A", [ts(2020, 1, 1), ts(2020, 1, 2), ts(2020, 1, 3)], [1, 1, 1], [1, 1, 1])
        b = M.Asset("B", [ts(2020, 1, 1), ts(2020, 1, 3)], [1, 1.1], [1, 1])
        cal, on, idr = M.e_panel({"A": a, "B": b})
        self.assertTrue(np.isnan(on[2, 1]))                 # у B нет 01-02 — ночь 01-03 не считается
        self.assertAlmostEqual(on[2, 0], 0.0)
        ser, n = M.e_series(cal, on, 0.0001, 0.0003)
        self.assertEqual(n, 2)
        self.assertAlmostEqual(ser["net"][2], -0.0002)
        self.assertEqual(ser["net"][0], 0.0)

    def _ydoc(self, div_date_ts, ratio):
        t = [ts(2020, 3, 2, 14, 30), ts(2020, 3, 3, 14, 30), ts(2020, 3, 4, 14, 30)]
        close = [101.0, 98.0, 100.5]
        adj = [101.0 * ratio, 98.0, 100.5]
        return {"chart": {"result": [{"timestamp": t, "indicators": {
            "quote": [{"open": [100.0, 99.0, 99.5], "close": close}], "adjclose": [{"adjclose": adj}]},
            "events": {"dividends": {str(div_date_ts): {"amount": 0.5, "date": div_date_ts}}}}]}}

    def test_check_symbol_pass_and_fail(self):
        d = self._days()
        raw = {k: {"o": 0, "h": 200, "l": 1, "c": v} for k, v in
               (("2020-03-02", 101.0), ("2020-03-03", 98.0), ("2020-03-04", 100.5))}
        adj = {"2020-03-02": {"c": 101.0 * 0.995}, "2020-03-03": {"c": 98.0}, "2020-03-04": {"c": 100.5}}
        ok = M.check_symbol(d, raw, adj, self._ydoc(ts(2020, 3, 3, 14, 30), 0.995))
        self.assertTrue(ok["ok"], ok["reasons"])
        self.assertEqual(ok["dividend_match"], 1.0)
        bad = M.check_symbol(d, raw, adj, self._ydoc(ts(2020, 3, 3, 14, 30), 0.98))
        self.assertFalse(bad["ok"])
        raw_out = {**raw, "2020-03-03": {"o": 0, "h": 90, "l": 80, "c": 98.0}}
        r = M.check_symbol(d, raw_out, adj, self._ydoc(ts(2020, 3, 3, 14, 30), 0.995))
        self.assertFalse(r["ok"])                             # официальные цены вне свечи SIP
        self.assertFalse(M.check_symbol({}, {}, {}, None)["ok"])


class ReadOnly(unittest.TestCase):
    def test_history_read_only(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "h.db"
            h = MT5History(p)
            h.write("EURUSD", "1d", [{"open_time_ms": ts(2020, 1, 1) * 1000, "open": 1.1, "high": 1.2, "low": 1.0,
                                      "close": 1.15, "tick_volume": 1, "spread_points": 5, "real_volume": 0,
                                      "closed": True}])
            h.save_spec({"name": "EURUSD", "point": 1e-5})
            ro = M.ReadOnlyHistory(p)
            self.assertEqual(len(ro.bars("EURUSD", "1d")), 1)
            self.assertEqual(ro.spec("EURUSD")["point"], 1e-5)
            with self.assertRaises(sqlite3.OperationalError):
                with ro._db() as con:
                    con.execute("DELETE FROM bars")
            self.assertEqual(len(ro.bars("EURUSD", "1d")), 1)
            with self.assertRaises(FileNotFoundError):
                M.ReadOnlyHistory(Path(td) / "missing.db")


if __name__ == "__main__":
    unittest.main()


class Pipeline(unittest.TestCase):
    """Сквозной прогон скрипта на синтетических данных во временном реестре (реальные данные не читаются)."""

    @staticmethod
    def _rows(n, seed, p0=100.0, sigma=0.012, start=None, common=None):
        rng = np.random.default_rng(seed)
        z = rng.normal(0, sigma, n) + (common if common is not None else 0)
        c = p0 * np.exp(np.cumsum(z))
        o = np.r_[p0, c[:-1]] * np.exp(rng.normal(0, sigma / 4, n))
        t0 = start or ts(2004, 1, 5)
        return [{"open_time_ms": (t0 + i * DAY) * 1000, "open": float(o[i]), "high": float(max(o[i], c[i]) * 1.002),
                 "low": float(min(o[i], c[i]) * 0.998), "close": float(c[i]), "spread_points": 3} for i in range(n)]

    def test_end_to_end_synthetic(self):
        import importlib
        from strategy_lab.registry import Registry
        S = importlib.import_module("scripts.research_mr_pairs")
        n = 1400
        rng = np.random.default_rng(0)
        common = rng.normal(0, 0.01, n)
        etf = {s: self._rows(n, i + 1, common=common) for i, s in
               enumerate(("SPY", "QQQ", "DIA", "IWM", "EFA", "EEM", "XLK", "GLD", "SLV", "LQD", "IEF"))}
        crypto = {s: self._rows(n, 50 + i, common=common * 2, start=ts(2018, 1, 1)) for i, s in
                  enumerate(("BTCUSDT", "ETHUSDT"))}
        rows = {"us_etf": etf, "crypto": crypto}

        def fake_mt5():
            mt = {s: M.asset_from_rows(s, self._rows(n, 90 + i, common=common)) for i, s in
                  enumerate(("AUDUSD", "NZDUSD"))}
            cost = M.PctCost(0.0002)
            return ({"pair_audnzd": (mt["AUDUSD"], mt["NZDUSD"])},
                    {"pair_audnzd": (cost, cost, M.PctCost(0.0002, mult=2), M.PctCost(0.0002, mult=2))}, [], {})

        al = {"auctions": {}, "raw": {}, "adj": {}}
        for s in ("SPY", "QQQ"):
            days, raw, adj = {}, {}, {}
            for r in etf[s][:600]:
                d = M.iso(r["open_time_ms"] // 1000)
                days[d] = {"o": [{"c": "O", "p": r["open"], "s": 100, "x": "P"}],
                           "c": [{"c": "6", "p": r["close"], "s": 900, "x": "P"}]}
                raw[d] = {"o": r["open"], "h": r["high"], "l": r["low"], "c": r["close"]}
                adj[d] = {"c": r["close"]}
            al["auctions"][s], al["raw"][s], al["adj"][s] = days, raw, adj
        dc = {"universes": {"us_etf": {"proceed": True, "passed": ["SPY", "QQQ"], "pass_share": 1.0},
                            "us_stocks": {"proceed": False, "passed": [], "pass_share": 0.0}}}
        old_reps, old_mt5 = M.RANDOM_REPS, S._pairs_mt5
        M.RANDOM_REPS, S._pairs_mt5 = 3, fake_mt5
        try:
            with tempfile.TemporaryDirectory() as td:
                reg = Registry(Path(td) / "lab.db")
                sd = Path(td) / "series"
                sd.mkdir()
                rep = {"definition_sha": M.definition_sha()}
                with contextlib.redirect_stdout(io.StringIO()):
                    rep["C"] = S.run_package_c(rows, reg, sd)
                    rep["E"] = S.run_package_e(al, dc, reg, sd)
                    rep["F"] = S.run_package_f(rows, reg, sd)
                rec = S.record(reg, rep, "deadbeef")
                self.assertEqual(rec["after"]["total_trials_lower_bound"] - rec["before"]["total_trials_lower_bound"],
                                 8 + 2 + 3 * 8)                  # E us_stocks остановлен на проверке данных
                dec = S.decide(rep, rec["after"]["total_trials_lower_bound"])
                S.finish(reg, rep, rec)
                self.assertEqual(dec["E_us_stocks"]["none"]["status"], "stopped_at_data_check")
                for key in ("C", "E_us_etf", "F_mt5", "F_etf", "F_crypto"):
                    for v in dec[key].values():
                        self.assertIn(v["status"], ("shadow_candidate", "rejected", "inconclusive"))
                self.assertTrue(any(s["title"] == M.TITLE and s["studies"] for s in reg.series()))
                self.assertEqual(len(list(sd.glob("*.csv"))), 2 * 8 + 1 + 2 + 1 + 3 * 2 * 8)
                head = (sd / "C__control_passive_ew.csv").read_text(encoding="utf-8").splitlines()[0]
                self.assertEqual(head, "date,gross_ret,net_ret")
                self.assertTrue(reg.usage(source="yahoo:chart"))
                self.assertEqual(len(reg.catalog()), 5)
        finally:
            M.RANDOM_REPS, S._pairs_mt5 = old_reps, old_mt5
