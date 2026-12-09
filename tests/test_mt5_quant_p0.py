"""P0 директивы QUANT INTELLIGENCE: отсутствие заглядывания вперёд во ВСЕХ семействах и сочетаниях параметров,
симулятор и пары по усечённой истории; проверки качества данных (OHLC, замёрзшие котировки, время сервера,
сверка таймфреймов, спред ролловера)."""
from __future__ import annotations

import calendar
import unittest

import numpy as np

from brokers.mt5.research import dataaudit as DA
from brokers.mt5.research import families as FAM
from brokers.mt5.research import features as F
from brokers.mt5.research import lookahead as LA
from brokers.mt5.research.costs import SymbolCosts
from brokers.mt5.servertime import ServerTZ

ts = lambda *a: calendar.timegm(a + (0,) * (6 - len(a)))  # noqa: E731
SPEC = {"name": "EURUSD", "point": 1e-05, "trade_contract_size": 100000.0, "currency_profit": "USD",
        "volume_min": 0.01, "volume_step": 0.01, "volume_max": 500.0, "swap_mode": 1, "swap_long": -0.7,
        "swap_short": -1.0, "swap_rollover3days": 3, "spread": 3, "server": "MetaQuotes-Demo"}
TZ = ServerTZ("MetaQuotes-Demo")


def server_walk(n, *, tf_s=3600, seed=1, start=ts(2019, 1, 7), common=None, p0=1.10, sigma=0.0015):
    """Ряд с временем UTC, построенный по СЕРВЕРНОЙ сетке (как отдаёт MT5): перерыв выходных, переходы
    на летнее время ЕС попадают внутрь ряда."""
    rng = np.random.default_rng(seed)
    rows, p, srv = [], p0, TZ.to_server(start)
    srv -= srv % tf_s
    k = 0
    while len(rows) < n:
        dow = ((srv // 86400) + 4) % 7                        # 0 = воскресенье
        if 1 <= dow <= 5:
            t = TZ.to_utc(srv)
            o = p
            shock = (common[k] if common is not None and k < len(common) else 0.0)
            c = o * float(np.exp(rng.normal(0, sigma) + shock))
            h = max(o, c) * (1 + abs(rng.normal(0, sigma / 2)))
            lo = min(o, c) * (1 - abs(rng.normal(0, sigma / 2)))
            rows.append({"open_time_ms": t * 1000, "open": o, "high": h, "low": lo, "close": c,
                         "spread_points": int(rng.integers(1, 6))})
            p = c
            k += 1
        srv += tf_s
    return rows


def universe(tf="1h", n=2600, tf_s=3600):
    rng = np.random.default_rng(99)
    common = rng.normal(0, 0.0012, n + 10)
    syms = ("EURUSD", "GBPUSD", "AUDUSD", "NZDUSD", "XAUUSD", "XAGUSD", "EURJPY", "GBPJPY")
    uni = {s: F.from_rows(s, tf, server_walk(n, tf_s=tf_s, seed=i + 1, common=common if i % 2 == 0 else common * 0.8,
                                             p0=1.0 + i * 0.1))
           for i, s in enumerate(syms)}
    for b in uni.values():
        b.cache["universe"] = uni
    return uni


class LookaheadAllFamilies(unittest.TestCase):
    """Каждое семейство × каждое сочетание параметров условий × несколько отсечений: условия на усечённой
    истории (вместе с усечёнными соседями) совпадают с полной историей."""

    def _run(self, tf, tf_s, n, families):
        uni = universe(tf, n, tf_s)
        cuts = [n // 2, n // 2 + 137, n - 211, n - 3]
        for name in families:
            fam = FAM.FAMILIES[name][0]
            for p in fam.combos():
                r = LA.check_family(uni, name, p, cuts, symbols=["EURUSD", "XAUUSD"])
                self.assertGreater(r["checked"], 0, name)
                self.assertEqual(r["mismatch"], 0, f"{tf} {name} {p}: {r['examples']}")

    def test_hourly_all_general_families(self):
        names = [k for k, (f, _) in FAM.FAMILIES.items() if not f.tfs or "1h" in f.tfs]
        self._run("1h", 3600, 1800, names)

    def test_m15_intraday_families(self):
        self._run("15m", 900, 2400, ["session_orb", "mtf_trend", "regime_switch"])

    def test_m5_scalping(self):
        self._run("5m", 300, 1600, ["scalping_m5"])

    def test_daily_families(self):
        names = [k for k, (f, _) in FAM.FAMILIES.items() if not f.intraday_only and (not f.tfs or "1d" in f.tfs)]
        self._run("1d", 86400, 1400, names)

    def test_future_perturbation_does_not_change_past(self):
        """Эквивалентная формулировка: изменение баров ПОСЛЕ t не меняет условия на 0..t."""
        uni = universe("1h", 1500)
        k = 1100
        alt = {}
        for s, b in uni.items():
            o, h, lo, c = b.o.copy(), b.h.copy(), b.l.copy(), b.c.copy()
            c[k:] *= 1.05
            o[k:] *= 1.05
            h[k:] *= 1.06
            lo[k:] *= 1.04
            alt[s] = F.Bars(s, b.tf, b.t.copy(), o, h, lo, c, b.spread.copy())
        for b in alt.values():
            b.cache["universe"] = alt
        for name, (fam, fn) in FAM.FAMILIES.items():
            p = {kk: v[0] for kk, v in fam.grid.items()}
            a1, s1 = fn(uni["EURUSD"], p)
            a2, s2 = fn(alt["EURUSD"], p)
            np.testing.assert_array_equal(a1[:k], a2[:k], err_msg=name)
            np.testing.assert_array_equal(s1[:k], s2[:k], err_msg=name)

    def test_session_orb_bar_size_from_timeframe_not_future_bars(self):
        uni = universe("15m", 900, 900)
        b = uni["EURUSD"]
        self.assertEqual(FAM.TF_SECONDS[b.tf], 900)
        p = {"session": "london", "range_min": 30, "window_h": 3}
        lo, sh = FAM.session_orb(b, p)
        lo2, sh2 = FAM.session_orb(b.cut(300), p)                    # короткий ряд (< 500 баров) — то же правило
        np.testing.assert_array_equal(lo[:300], lo2)
        np.testing.assert_array_equal(sh[:300], sh2)


class LookaheadSimulatorAndPairs(unittest.TestCase):
    def test_simulator_closed_trades_identical_on_truncated_history(self):
        b = F.from_rows("EURUSD", "1h", server_walk(3000, seed=4))
        costs = SymbolCosts(SPEC, b.spread)
        for name in ("donchian_breakout", "volatility_breakout", "supply_demand", "mean_reversion_rsi"):
            fam, fn = FAM.FAMILIES[name]
            p = {k: v[0] for k, v in fam.grid.items()}
            lo, sh = fn(b, p)
            r = LA.check_simulator(b, lo, sh, costs, stop_atr=1.5, rr=2.5, max_bars=48, cuts=[1500, 2200, 2990])
            self.assertEqual(r["mismatch"], 0, name)

    def test_pairs_closed_trades_identical_on_truncated_history(self):
        uni = universe("1h", 2500)
        a, b = uni["AUDUSD"], uni["NZDUSD"]
        ca, cb = SymbolCosts({**SPEC, "name": "AUDUSD"}, a.spread), SymbolCosts({**SPEC, "name": "NZDUSD"}, b.spread)
        for p in FAM.PAIR_FAMILY.combos():
            r = LA.check_pair(a, b, ca, cb, p, [int(a.t[1400]), int(a.t[2000]), int(a.t[2490])], 120)
            self.assertEqual(r["mismatch"], 0, p)

    def test_check_detects_a_planted_lookahead(self):
        """Контроль самой проверки: правило, читающее следующий бар, должно быть поймано."""
        uni = universe("1h", 1200)

        def cheat(b, p):
            nxt = np.r_[b.c[1:], np.nan]
            return FAM._mask(b, FAM._gt(nxt, b.c), FAM._lt(nxt, b.c))
        FAM.FAMILIES["_cheat"] = (FAM.Family("_cheat", "test", "", {"x": (1,)}), cheat)
        try:
            r = LA.check_family(uni, "_cheat", {"x": 1}, [800, 1000], symbols=["EURUSD"])
        finally:
            del FAM.FAMILIES["_cheat"]
        self.assertEqual(r["mismatch"], 2)


class DataQuality(unittest.TestCase):
    def test_ohlc_and_frozen(self):
        rows = server_walk(300, seed=3)
        rows[10]["high"] = rows[10]["low"] * 0.99                 # high < low
        for i in range(50, 57):                                   # 7 баров без движения
            rows[i].update(open=1.2, high=1.2, low=1.2, close=1.2)
        a = DA.arrays(rows)
        oc = DA.ohlc_consistency(a)
        self.assertGreaterEqual(oc["high_below_low"], 1)
        fr = DA.frozen_runs(a, min_run=5)
        self.assertEqual(fr["runs_ge_min"], 1)
        self.assertEqual(fr["longest_run"], 7)

    def test_server_alignment_detects_wrong_dst(self):
        d1 = DA.arrays(server_walk(400, tf_s=86400, seed=2))
        ok = DA.server_alignment(d1, "1d", TZ)
        self.assertEqual(ok["misaligned"], 0)
        self.assertEqual(ok["saturday_bars"] + ok["sunday_bars"], 0)
        shifted = dict(d1, t=d1["t"] + 3600)                      # ошибка перевода времени на 1 ч
        self.assertEqual(DA.server_alignment(shifted, "1d", TZ)["misaligned"], len(d1["t"]))

    def test_weekly_open_hour_matches_ny_17(self):
        h1 = DA.arrays(server_walk(24 * 5 * 60, seed=5))          # ~60 недель с переходами
        bad = DA.weekly_open_unexpected(DA.weekly_open_hours(h1))
        self.assertTrue(bad)
        self.assertTrue(all(v["unexpected"] == 0 for v in bad.values()), bad)

    def test_cross_tf_h1_vs_d1(self):
        h1 = server_walk(24 * 5 * 30, seed=6)
        a = DA.arrays(h1)
        srv_day = np.array([TZ.to_server(int(x)) for x in a["t"]]) // 86400
        d1 = []
        for d in np.unique(srv_day):
            m = srv_day == d
            idx = np.flatnonzero(m)
            d1.append({"open_time_ms": TZ.to_utc(int(d) * 86400) * 1000, "open": a["o"][idx[0]],
                       "high": a["h"][m].max(), "low": a["l"][m].min(), "close": a["c"][idx[-1]], "spread_points": 1})
        r = DA.cross_tf(a, DA.arrays(d1), TZ)
        self.assertGreater(r["compared"], 20)
        self.assertEqual(r["high_mismatch"] + r["low_mismatch"] + r["close_mismatch"], 0)
        d1[10]["high"] += 0.01
        self.assertEqual(DA.cross_tf(a, DA.arrays(d1), TZ)["high_mismatch"], 1)

    def test_rollover_entry_refusal_measured(self):
        d1 = server_walk(520, tf_s=86400, seed=7)
        for r in d1:
            r["spread_points"] = 2
        m5 = []
        for r in d1[500:]:
            t0 = r["open_time_ms"] // 1000
            for j in range(24):                                   # первые 2 часа дня, M5
                sp = 40 if j < 6 else 2                           # 30 минут широкого спреда
                m5.append({"open_time_ms": (t0 + j * 300) * 1000, "open": 1, "high": 1, "low": 1, "close": 1,
                           "spread_points": sp})
        res = DA.rollover_entry(DA.arrays(d1), DA.arrays(m5), TZ)
        self.assertEqual(res["days"], 20)
        self.assertEqual(res["first_bar_refused_share"], 1.0)
        self.assertEqual(res["delay_min_median"], 30.0)


class DelayedEntryWindowMatchesDesk(unittest.TestCase):
    """Замечание аудита: окно входа модели — как у отдела (2 ч от закрытия бара с условием), не 6 ч."""

    def setUp(self):
        from brokers.mt5.research import tca as T
        self.T = T
        self.d1 = F.from_rows("EURUSD", "1d", server_walk(40, tf_s=86400, seed=3))
        self.h1_rows = server_walk(40 * 24, tf_s=3600, seed=4)
        self.dow = [((TZ.to_server(int(t)) // 86400) + 4) % 7 for t in self.d1.t]   # 0 = воскресенье

    def run_one(self, i, delay, drop_hours=0):
        rows = [r for r in self.h1_rows
                if not (0 <= r["open_time_ms"] // 1000 - int(self.d1.t[i + 1]) < drop_hours * 3600)]
        h1 = F.from_rows("EURUSD", "1h", rows)
        c = SymbolCosts(SPEC, h1.spread.astype(float), tz=TZ)
        lo = np.zeros(len(self.d1), bool)
        lo[i] = True
        return self.T.delayed_entry_d1(self.d1, h1, lo, np.zeros_like(lo), c, stop_atr=1.5, rr=2.0, max_bars=3,
                                       delay_s=delay, start_i=0)

    def test_window_equals_desk(self):
        from brokers.mt5 import desk
        self.assertEqual(self.T.ENTRY_WINDOW_D1_S, desk.ENTRY_WINDOW_S["1d"])
        with self.assertRaises(ValueError):
            self.run_one(self.dow.index(2, 15), 3 * 3600)

    def test_weekday_entry_at_day_open_plus_delay(self):
        i = self.dow.index(2, 15)                                       # вторник → вход в среду
        for delay in (0, 3600, 7200):
            tr = self.run_one(i, delay)
            self.assertEqual(len(tr), 1)
            self.assertEqual(tr[0]["entry_t"], int(self.d1.t[i + 1]) + delay)

    def test_hour_gap_inside_window_enters_late_gap_beyond_window_skips(self):
        i = self.dow.index(2, 15)
        self.assertEqual(self.run_one(i, 0, drop_hours=2)[0]["entry_t"], int(self.d1.t[i + 1]) + 7200)
        self.assertEqual(self.run_one(i, 0, drop_hours=3), [], "прежняя модель входила через 3 ч — отдел отказал бы")

    def test_friday_condition_bar_has_no_monday_entry(self):
        i = self.dow.index(5, 15)                                       # пятница: окно отдела кончается в субботу
        self.assertEqual(self.dow[i + 1], 1)
        self.assertEqual(self.run_one(i, 0), [])


if __name__ == "__main__":
    unittest.main()
