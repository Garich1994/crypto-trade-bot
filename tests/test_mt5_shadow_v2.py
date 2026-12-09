"""Shadow Trading, модель p2-shadow-2: причинность (расчёт на префиксе = расчёт на полном ряде), издержки по
шагам на ручных примерах, неизменяемость журнала и поправки, продолжение позиций после перезапуска, версии модели,
выходы по механизму семейства."""
from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

import numpy as np

from brokers.mt5.research import families as FAM
from brokers.mt5.research import features as F
from brokers.mt5.research.costs import FX, SymbolCosts
from brokers.mt5.shadow import analytics as A
from brokers.mt5.shadow import engine as E
from brokers.mt5.shadow.causal import CausalCosts, clean_rows, ref_spread_series
from brokers.mt5.shadow.policies import continue_position, simulate_policy
from brokers.mt5.shadow.store import LIMITATIONS, ShadowStore, trade_id

DAY = 86400
END = 1_767_225_600 + 400 * DAY          # 2026-01-01 + 400 сут
SPEC_EU = {"name": "EURUSD", "point": 1e-5, "trade_contract_size": 100000.0, "currency_profit": "USD",
           "swap_mode": 1, "swap_long": -0.7, "swap_short": 0.5, "swap_rollover3days": 3, "volume_min": 0.01}
SPEC_JPY = {"name": "USDJPY", "point": 0.001, "trade_contract_size": 100000.0, "currency_profit": "JPY",
            "swap_mode": 1, "swap_long": -0.1, "swap_short": -0.6, "swap_rollover3days": 3, "volume_min": 0.01}
SPECS = {"EURUSD": SPEC_EU, "USDJPY": SPEC_JPY}


# ------------------------------------------------------------------------------------------- синтетический рынок
def _walk(n, seed, start, vol):
    rng = np.random.default_rng(seed)
    c = start * np.exp(np.cumsum(rng.normal(0, vol, n)))
    o = np.r_[start, c[:-1]]
    h = np.maximum(o, c) * (1 + np.abs(rng.normal(0, vol / 2, n)))
    lo = np.minimum(o, c) * (1 - np.abs(rng.normal(0, vol / 2, n)))
    return o, h, lo, c


def _rows(t, o, h, lo, c, sp):
    return [{"open_time_ms": int(x) * 1000, "open": float(a), "high": float(b), "low": float(d), "close": float(e),
             "spread_points": int(s)} for x, a, b, d, e, s in zip(t, o, h, lo, c, sp)]


def _agg(rows, step):
    out, cur = [], None
    for r in rows:
        k = (r["open_time_ms"] // 1000) // step * step
        if cur is None or cur["open_time_ms"] != k * 1000:
            cur = {"open_time_ms": k * 1000, "open": r["open"], "high": r["high"], "low": r["low"],
                   "close": r["close"], "spread_points": r["spread_points"]}
            out.append(cur)
        else:
            cur["high"], cur["low"] = max(cur["high"], r["high"]), min(cur["low"], r["low"])
            cur["close"], cur["spread_points"] = r["close"], min(cur["spread_points"], r["spread_points"])
    return out


def synthetic(seed=1) -> dict[tuple[str, str], list[dict]]:
    """M15 за 60 суток (H1/H4 из них), D1 за 400 суток; спред меняется во времени (медиана окна ≠ медиана прошлого)."""
    out = {}
    for k, (sym, px, pt_sp) in enumerate((("EURUSD", 1.08, (4, 18)), ("USDJPY", 150.0, (9, 30)))):
        n = 60 * 96
        t = END - n * 900 + np.arange(n) * 900
        o, h, lo, c = _walk(n, seed + k, px, 0.0009)
        sp = np.where(np.arange(n) < n // 2, pt_sp[0], pt_sp[1]) + (np.arange(n) % 7 == 0) * 3
        m15 = _rows(t, o, h, lo, c, sp)
        out[(sym, "15m")] = m15
        out[(sym, "1h")] = _agg(m15, 3600)
        out[(sym, "4h")] = _agg(m15, 14400)
        nd = 400
        td = END - nd * DAY + np.arange(nd) * DAY
        o, h, lo, c = _walk(nd, seed + 10 + k, px, 0.006)
        out[(sym, "1d")] = _rows(td, o, h, lo, c, np.full(nd, 1))
    return out


def cut_rows(rows, now_s):
    from brokers.mt5 import mtf
    return {k: mtf.closed_rows(v, k[1], now_s) for k, v in rows.items()}


TEST_SPECS = [s for s in E.specs() if (s["family"], s["tf"], s["policy"]) in {
    ("donchian_breakout", "1h", "fixed_rr2"), ("donchian_breakout", "1h", "atr_trail"),
    ("donchian_breakout", "4h", "fixed_rr3"), ("donchian_breakout", "1d", "fixed_rr2"),
    ("mean_reversion_rsi", "1h", "time_exit"), ("mean_reversion_rsi", "15m", "fixed_rr1"),
    ("trend_ema", "1h", "reversal"), ("volatility_breakout", "15m", "vol_regime"),
    ("donchian_breakout", "15m", "be1r_rr2"), ("momentum", "30m", "ladder_rr3")}]
START = END - 40 * DAY


def _closed_equal(tc, x, a, b):
    for f in ("side", "entry_t", "entry_px", "stop", "target", "risk_usd", "exit_t", "exit_px", "reason", "r",
              "pnl_usd", "swap_usd", "commission_usd", "cost_r", "mfe_r", "mae_r", "regime", "w1", "cluster"):
        if f not in a or f not in b:                         # журнал хранит не все поля расчёта
            continue
        va, vb = a.get(f), b.get(f)
        if isinstance(va, float) or isinstance(vb, float):
            tc.assertAlmostEqual(va, vb, places=9, msg=f"{x}: {f}")
        else:
            tc.assertEqual(va, vb, f"{x}: {f}")


# ------------------------------------------------------------------------------------------------ причинность
class PrefixInvariance(unittest.TestCase):
    """Расчёт на барах до k и на барах до k+m: одинаковые очистка, издержки, условия и закрытые сделки до k."""

    @classmethod
    def setUpClass(cls):
        cls.rows = synthetic()
        cls.cut = END - 12 * DAY + 5 * 900
        cls.full = E.market_from_rows(cut_rows(cls.rows, END), SPECS)
        cls.part = E.market_from_rows(cut_rows(cls.rows, cls.cut), SPECS)

    def test_specs_present(self):
        self.assertEqual(len(TEST_SPECS), 10)
        self.assertEqual(set(self.full.bars), {"15m", "30m", "1h", "4h", "1d"} - {"30m"})

    def test_costs_are_prefix_invariant(self):
        for tf in ("15m", "1h", "4h", "1d"):
            for s in ("EURUSD", "USDJPY"):
                cf, cp = self.full.costs(s, tf), self.part.costs(s, tf)
                n = len(self.part.bars[tf][s])
                np.testing.assert_array_equal(cp.spread_pts, cf.spread_pts[:n], err_msg=f"{s} {tf}")
                np.testing.assert_array_equal(np.asarray(cp.slip_arr), np.asarray(cf.slip_arr)[:n])

    def test_conditions_are_prefix_invariant(self):
        for sp in TEST_SPECS:
            if sp["tf"] not in self.part.bars:
                continue
            for s in ("EURUSD", "USDJPY"):
                n = len(self.part.bars[sp["tf"]][s])
                lf, sf = self.full.cond(sp, s)
                lp, spp = self.part.cond(sp, s)
                np.testing.assert_array_equal(lp, lf[:n])
                np.testing.assert_array_equal(spp, sf[:n])

    def test_closed_trades_and_entries_are_prefix_invariant(self):
        checked = 0
        for sp in TEST_SPECS:
            if sp["tf"] not in self.part.bars:
                continue
            full = {(t["symbol"], t["signal_t"]): t for t in E.run_variant(self.full, sp, "replay", start_s=START).trades}
            part = E.run_variant(self.part, sp, "replay", start_s=START).trades
            for t in part:
                key = (t["symbol"], t["signal_t"])
                self.assertIn(key, full, f"{sp['policy']}: сделка префикса исчезла на полном ряде")
                f = full[key]
                if t["status"] == "closed":
                    _closed_equal(self, sp["policy"], t, f)
                    checked += 1
                else:
                    for k in ("side", "entry_t", "entry_px", "stop", "target", "risk_usd"):
                        self.assertEqual(t[k], f[k], k)
            # и наоборот: всё, что на полном ряде решено до среза, есть на префиксе
            keys = {(t["symbol"], t["signal_t"]) for t in part}
            tf_s = E.mtf.TF_SECONDS[sp["tf"]]
            for key, f in full.items():
                if f["entry_t"] + tf_s <= self.cut:
                    self.assertIn(key, keys)
        self.assertGreater(checked, 50)


class CausalCleaning(unittest.TestCase):
    def test_decision_ignores_future_bars(self):
        closes = [100.0] * 11 + [300.0] * 4                    # бар 10 — до настоящего сдвига уровня
        rows = [{"open_time_ms": i * 60000, "open": c, "high": c * 1.001, "low": c * 0.999, "close": c}
                for i, c in enumerate(closes)]
        for k in range(1, len(rows) + 1):
            part, _ = clean_rows(rows[:k])
            full, _ = clean_rows(rows)
            kept_full = [r for r in full if r["open_time_ms"] < rows[k - 1]["open_time_ms"] + 1]
            self.assertEqual(part, kept_full, f"k={k}")
        full, bad = clean_rows(rows)
        self.assertIn(rows[10], full)                          # бар до сдвига не отбрасывается из-за будущих
        self.assertEqual(bad, 2)                               # после сдвига — не больше window − 1 баров
        self.assertIn(rows[13], full)

    def test_random_rows_prefix_invariant_with_spikes(self):
        rng = np.random.default_rng(5)
        c = 50 * np.exp(np.cumsum(rng.normal(0, 0.01, 300)))
        rows = [{"open_time_ms": i * 60000, "open": x, "high": x * 1.002, "low": x * 0.998, "close": x,
                 "spread_points": 20} for i, x in enumerate(c)]
        rows[100] = {**rows[100], "close": rows[100]["close"] * 3, "high": rows[100]["close"] * 3.01}
        rows[200] = {**rows[200], "low": 0.0}
        rows[250] = {**rows[250], "spread_points": 10 ** 9}
        full, _ = clean_rows(rows, point=0.001)
        for k in (50, 101, 102, 201, 251, 300):
            part, _ = clean_rows(rows[:k], point=0.001)
            self.assertEqual(part, [r for r in full if r["open_time_ms"] < k * 60000])
        self.assertNotIn(rows[100], full)
        self.assertNotIn(rows[200], full)
        self.assertNotIn(rows[250], full)

    def test_real_crash_bar_is_kept(self):
        closes = [116.8, 116.7, 115.7, 84.7, 79.2, 77.8, 77.4]       # серебро D1, январь 2026
        rows = [{"open_time_ms": i * 86_400_000, "open": c0, "high": max(c0, c1) * 1.02, "low": min(c0, c1) * 0.87,
                 "close": c1} for i, (c0, c1) in enumerate(zip([117.0] + closes[:-1], closes))]
        self.assertEqual(clean_rows(rows)[1], 0)


class CausalSpread(unittest.TestCase):
    def _series(self):
        n = 60 * 96
        t15 = END - n * 900 + np.arange(n) * 900
        sp15 = np.where(t15 < END - 30 * DAY, 10, 50)
        m15 = F.from_rows("EURUSD", "15m", [{"open_time_ms": int(x) * 1000, "open": 1.0, "high": 1.001, "low": 0.999,
                                             "close": 1.0, "spread_points": int(s)} for x, s in zip(t15, sp15)])
        td = END - 300 * DAY + np.arange(300) * DAY
        d1 = F.from_rows("EURUSD", "1d", [{"open_time_ms": int(x) * 1000, "open": 1.0, "high": 1.01, "low": 0.99,
                                           "close": 1.0, "spread_points": 2} for x in td])
        return m15, d1

    def test_d1_reference_uses_only_m15_before_the_bar(self):
        m15, d1 = self._series()
        m = E.Market({"15m": {"EURUSD": m15}, "1d": {"EURUSD": d1}}, {}, {"EURUSD": SPEC_EU}, None)
        c = m.costs("EURUSD", "1d")
        i_early = int(np.searchsorted(d1.t, END - 40 * DAY))      # M15 уже есть, спред 10
        i_late = int(np.searchsorted(d1.t, END - 20 * DAY))       # больше 500 баров M15 со спредом 50
        i_none = int(np.searchsorted(d1.t, END - 100 * DAY))      # M15 ещё нет — собственные прошлые бары D1
        self.assertEqual(c.spread_pts[i_early], 10)
        self.assertEqual(c.spread_pts[i_late], 50)
        self.assertEqual(c.spread_pts[i_none], 2)
        self.assertAlmostEqual(c.slip_arr[i_early], 0.25 * 10 * 1e-5)
        self.assertAlmostEqual(c.slip_arr[i_late], 0.25 * 50 * 1e-5)

    def test_reference_is_a_series_from_closed_bars_only(self):
        t = np.arange(10) * 900
        sp = np.array([0, 4, 4, 100, 4, 4, 4, 4, 4, 4], float)
        ref = ref_spread_series(t, sp, "15m", window=3)
        self.assertEqual(ref[0], 0.0)                 # наблюдений нет — спред самого бара
        self.assertEqual(ref[1], 4.0)                 # бар 0 — нулевой спред, не учитывается: спред самого бара
        self.assertEqual(ref[2], 4.0)                 # только бар 1
        self.assertEqual(ref[3], 4.0)                 # бары 1–2, не сам бар 3
        self.assertEqual(ref[4], 4.0)                 # медиана (4, 4, 100)
        np.testing.assert_array_equal(ref_spread_series(t[:5], sp[:5], "15m", window=3), ref[:5])


# --------------------------------------------------------------------------------- время условия и исполнение
def _flat(n=400, px=1.10, spread=10, tf="1h", t0=1_768_291_200):
    rows = [{"open_time_ms": (t0 + i * 3600) * 1000, "open": px, "high": px + 0.0005, "low": px - 0.0005, "close": px,
             "spread_points": spread} for i in range(n)]
    return rows


def _bars(rows, tf="1h", symbol="EURUSD"):
    return F.from_rows(symbol, tf, rows)


def _costs(b, spec=SPEC_EU, fx=None):
    return E.costs_for(spec, b, fx=fx)


class SignalTimingAndBidAsk(unittest.TestCase):
    SP = 10 * 1e-5
    SLIP = 0.25 * 10 * 1e-5
    D = 1.5 * 0.001

    def _one(self, rows, side=1, t=300, **kw):
        b = _bars(rows)
        lo, sh = np.zeros(len(b), bool), np.zeros(len(b), bool)
        (lo if side > 0 else sh)[t] = True
        return simulate_policy(b, lo, sh, _costs(b), stop_atr=1.5, rr=kw.pop("rr", 2.0), max_bars=kw.pop("mb", 48),
                               stop_slip_spreads=E.STOP_SLIP_SPREADS, **kw), b

    def test_entry_on_next_bar_open_at_ask_and_stop_at_bid(self):
        rows = _flat()
        rows[303] = {**rows[303], "low": 1.09}
        tr, b = self._one(rows)
        t = tr[0]
        self.assertEqual((t["signal_i"], t["entry_i"], t["entry_t"]), (300, 301, int(b.t[301])))
        entry = 1.10 + self.SP + self.SLIP                     # лонг: ask = bid + спред, плюс проскальзывание
        self.assertAlmostEqual(t["entry_px"], entry, places=12)
        self.assertAlmostEqual(t["stop"], entry - self.D, places=12)
        self.assertEqual((t["reason"], t["exit_i"]), ("stop", 303))
        self.assertAlmostEqual(t["exit_px"], entry - self.D - self.SP, places=12)   # bid, хуже на 1 спред
        self.assertEqual(t["exit_t"], int(b.t[303]) + 3600)                         # закрытие бара выхода

    def test_long_target_at_bid_without_slippage(self):
        rows = _flat()
        rows[302] = {**rows[302], "high": 1.11}
        t = self._one(rows)[0][0]
        entry = 1.10 + self.SP + self.SLIP
        self.assertEqual(t["reason"], "target")
        self.assertAlmostEqual(t["exit_px"], entry + 2 * self.D, places=12)

    def test_short_entry_at_bid_exits_at_ask(self):
        rows = _flat()
        rows[302] = {**rows[302], "low": 1.0960}
        t = self._one(rows, side=-1)[0][0]
        entry = 1.10 - self.SLIP                                # шорт: bid минус проскальзывание
        self.assertAlmostEqual(t["entry_px"], entry, places=12)
        self.assertEqual(t["reason"], "target")                 # ask low = 1.0960 + спред ≤ цели
        self.assertAlmostEqual(t["exit_px"], entry - 2 * self.D, places=12)
        rows = _flat()
        rows[302] = {**rows[302], "high": 1.1020}
        t = self._one(rows, side=-1)[0][0]
        self.assertEqual(t["reason"], "stop")
        self.assertAlmostEqual(t["exit_px"], entry + self.D + self.SP, places=12)   # ask + 1 спред

    def test_gap_through_stop_fills_at_open(self):
        rows = _flat()
        rows[302] = {**rows[302], "open": 1.0950, "low": 1.0940, "high": 1.0955, "close": 1.0950}
        t = self._one(rows)[0][0]
        self.assertAlmostEqual(t["exit_px"], 1.0950 - self.SP, places=12)

    def test_stop_and_target_in_one_bar_is_stop(self):
        rows = _flat()
        rows[302] = {**rows[302], "high": 1.12, "low": 1.08}
        self.assertEqual(self._one(rows)[0][0]["reason"], "stop")

    def test_condition_on_last_closed_bar_waits_for_next_bar(self):
        rows = _flat(n=302)
        tr, b = self._one(rows, t=301, last_closed_i=301)
        self.assertEqual(tr, [])
        tr, b = self._one(_flat(n=303), t=301, last_closed_i=302)
        self.assertEqual((tr[0]["entry_i"], tr[0]["status"]), (302, "open"))

    def test_exit_time_does_not_depend_on_later_bars(self):
        rows = _flat(n=320)
        rows[303] = {**rows[303], "low": 1.09}
        a, _ = self._one(rows[:304], last_closed_i=303)       # стоп на ПОСЛЕДНЕМ баре префикса
        b, _ = self._one(rows, last_closed_i=319)
        self.assertEqual(a[0]["exit_i"], 303)
        self.assertEqual(a[0]["exit_t"], b[0]["exit_t"])
        self.assertAlmostEqual(a[0]["r"], b[0]["r"], places=12)


class CostsByHand(unittest.TestCase):
    def test_commission_seven_per_lot_round_turn(self):
        rows = _flat()
        rows[303] = {**rows[303], "low": 1.09}
        b = _bars(rows)
        lo = np.zeros(len(b), bool)
        lo[300] = True
        t = simulate_policy(b, lo, np.zeros(len(b), bool), _costs(b), stop_atr=1.5, rr=2.0, max_bars=48,
                            stop_slip_spreads=1.0)[0]
        self.assertEqual(t["commission_usd"], 7.0)            # 1 лот EURUSD ≈ $110k ≥ $50k — полные $7
        self.assertAlmostEqual(t["pnl_usd"], t["gross_usd"] + t["swap_usd"] - 7.0, places=9)
        gross = (t["exit_px"] - t["entry_px"]) * 100000
        self.assertAlmostEqual(t["gross_usd"], gross, places=6)
        self.assertAlmostEqual(t["risk_usd"], (1.5 * 0.001 + 0.25 * 10 * 1e-5) * 100000, places=6)

    def test_commission_scaled_for_one_ounce_lot(self):
        spec = {**SPEC_EU, "name": "XPTUSD", "point": 0.001, "trade_contract_size": 1.0}
        c = CausalCosts(spec, np.full(5, 300.0), np.full(5, 300.0), E.SHADOW)
        self.assertAlmostEqual(c.commission_usd(1000.0, 0), 7.0 * 1000.0 / 50_000)   # $0.14 за лот в 1 унцию
        self.assertEqual(CausalCosts(SPEC_EU, np.full(5, 10.0), np.full(5, 10.0), E.SHADOW)
                         .commission_usd(1.10, 0), 7.0)

    def test_swap_sign_triple_wednesday_and_sides(self):
        c = CausalCosts(SPEC_EU, np.full(5, 10.0), np.full(5, 10.0), E.SHADOW)
        tue = 1_768_291_200                                    # вт 13.01.2026 08:00 UTC = 10:00 сервера (UTC+2)
        thu = tue + 2 * DAY
        self.assertEqual(c.rollovers(tue, thu), 4.0)          # ночь вт (1) + ночь ср (тройная, 3)
        self.assertAlmostEqual(c.swap_per_lot_usd(1, tue, thu), -0.7 * 1e-5 * 1e5 * 4)   # −$2.80
        self.assertAlmostEqual(c.swap_per_lot_usd(-1, tue, thu), 0.5 * 1e-5 * 1e5 * 4)   # +$2.00
        fri = tue + 3 * DAY
        mon = tue + 6 * DAY
        self.assertEqual(c.rollovers(fri, mon), 1.0)          # ночь пт; сб и вс — нет (покрыты тройной средой)

    def test_swap_through_simulation_counts_nights_before_exit(self):
        t0 = 1_768_291_200 - 301 * 3600                       # бар 301 открывается во вт 08:00 UTC
        rows = _flat(n=400, t0=t0)
        b = _bars(rows)
        lo = np.zeros(len(b), bool)
        lo[300] = True
        t = simulate_policy(b, lo, np.zeros(len(b), bool), _costs(b), stop_atr=1.5, rr=2.0, max_bars=48,
                            stop_slip_spreads=1.0)[0]
        self.assertEqual(t["reason"], "time")
        self.assertEqual(t["exit_t"] - t["entry_t"], 48 * 3600)   # закрытие 48-го бара = чт 08:00 UTC
        self.assertAlmostEqual(t["swap_usd"], -2.8, places=9)
        self.assertAlmostEqual(t["pnl_usd"], t["gross_usd"] - 2.8 - 7.0, places=9)

    def test_fx_conversion_for_jpy_quote(self):
        t0 = 1_768_291_200
        fx = FX({"USDJPY": (np.array([t0, t0 + 3600 * 400]), np.array([150.0, 150.0]))})
        rows = _flat(n=400, px=150.0, t0=t0)
        rows = [{**r, "high": 150.5, "low": 149.5} for r in rows]
        rows[302] = {**rows[302], "high": 160.0}
        b = _bars(rows, symbol="USDJPY")
        c = E.costs_for(SPEC_JPY, b, fx=fx)
        lo = np.zeros(len(b), bool)
        lo[300] = True
        t = simulate_policy(b, lo, np.zeros(len(b), bool), c, stop_atr=1.5, rr=2.0, max_bars=48,
                            stop_slip_spreads=1.0)[0]
        self.assertEqual(t["reason"], "target")
        move = t["exit_px"] - t["entry_px"]                    # 2R в иенах за единицу
        self.assertAlmostEqual(t["gross_usd"], move * 100000 / 150.0, places=6)   # иены → USD по USDJPY
        self.assertAlmostEqual(t["commission_usd"], 7.0)       # 1 лот = $100k


# ------------------------------------------------------------------------------------------ журнал и перезапуск
def _store(d) -> ShadowStore:
    return ShadowStore(Path(d) / "s.db", clock=lambda: END)


def _trade(**kw):
    t = {"symbol": "EURUSD", "side": 1, "signal_t": 1000, "entry_t": 1900, "entry_px": 1.1, "stop": 1.09,
         "target": 1.12, "risk_usd": 100.0, "cluster": "c1", "regime": "trend/high_vol", "w1": "flat",
         "status": "closed", "exit_t": 5000, "reason": "target", "exit_px": 1.12, "r": 1.9, "pnl_usd": 190.0,
         "cost_r": 0.05, "mfe_r": 2.0, "mae_r": 0.3, "stop_last": 1.09, "contour": "shadow"}
    t.update(kw)
    return t


class Journal(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.st = _store(self.tmp.name)
        self.v = self.st.register(E.specs()[0], "shadow", 0)

    def tearDown(self):
        self.tmp.cleanup()

    def _row(self, signal_t=1000):
        tid = trade_id(self.v["variant_id"], "EURUSD", signal_t)
        with closing(sqlite3.connect(self.st.path)) as c:
            c.row_factory = sqlite3.Row
            return dict(c.execute("SELECT * FROM trades WHERE trade_id=?", (tid,)).fetchone())

    def test_closed_trade_is_frozen_and_difference_goes_to_corrections(self):
        self.assertEqual(self.st.record(self.v, [_trade()])["inserted"], 1)
        before = self._row()
        res = self.st.record(self.v, [_trade(exit_px=1.115, r=1.4, pnl_usd=140.0)], model_version="p2-shadow-2")
        self.assertEqual(res["corrections"], 1)
        self.assertEqual(self._row(), before)                  # запись не изменилась
        corr = self.st.corrections()
        self.assertEqual(len(corr), 1)
        d = json.loads(corr[0]["diffs"])
        self.assertEqual(d["exit_px"], [1.12, 1.115])
        self.assertEqual(d["r"], [1.9, 1.4])
        self.assertEqual((corr[0]["model_version"], corr[0]["kind"]), ("p2-shadow-2", "recompute_closed"))
        self.st.record(self.v, [_trade(exit_px=1.115, r=1.4, pnl_usd=140.0)])
        self.assertEqual(len(self.st.corrections()), 1)        # та же поправка не дублируется
        self.assertEqual(self.st.record(self.v, [_trade()])["unchanged"], 1)

    def test_open_position_gets_exit_fields_entry_stays_frozen(self):
        self.st.record(self.v, [_trade(status="open", exit_t=None, reason=None, exit_px=None, r=None,
                                       pnl_usd=None, cost_r=None, mfe_r=0.4)])
        res = self.st.record(self.v, [_trade(entry_px=1.1003)])     # пересчёт с другой ценой входа + закрытие
        self.assertEqual((res["updated"], res["corrections"]), (1, 1))
        row = self._row()
        self.assertEqual(row["entry_px"], 1.1)
        self.assertEqual((row["status"], row["exit_px"], row["r"]), ("closed", 1.12, 1.9))
        self.assertEqual(json.loads(self.st.corrections()[0]["diffs"]), {"entry_px": [1.1, 1.1003]})

    def test_database_triggers_block_overwrite_and_delete(self):
        self.st.record(self.v, [_trade()])
        with closing(sqlite3.connect(self.st.path)) as c:
            with self.assertRaises(sqlite3.DatabaseError):
                c.execute("UPDATE trades SET r=0")
            with self.assertRaises(sqlite3.DatabaseError):
                c.execute("DELETE FROM trades")
        self.st.record(self.v, [_trade(r=0.5)])
        with closing(sqlite3.connect(self.st.path)) as c:
            with self.assertRaises(sqlite3.DatabaseError):
                c.execute("DELETE FROM trade_corrections")
            with self.assertRaises(sqlite3.DatabaseError):
                c.execute("UPDATE trade_corrections SET reason='x'")
        with self.assertRaises(ValueError):
            self.st.reset("replay")

    def test_marks_only_grow(self):
        self.st.record(self.v, [], marks={"EURUSD": 500})
        self.st.record(self.v, [], marks={"EURUSD": 300})
        self.assertEqual(self.st.state(self.v["variant_id"])["EURUSD"]["decided_t"], 500)


class RestartRecovery(unittest.TestCase):
    """Проходы --once с перезапуском процесса (новый объект журнала каждый раз) = один непрерывный расчёт."""

    @classmethod
    def setUpClass(cls):
        cls.rows = synthetic(seed=3)
        cls._m = {}

    def _market(self, now, tamper=None):
        if tamper is not None:
            return E.market_from_rows(tamper(cut_rows(self.rows, now)), SPECS)
        if now not in self._m:
            self._m[now] = E.market_from_rows(cut_rows(self.rows, now), SPECS)
        return self._m[now]

    def _passes(self, specs, cuts, tamper=None):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        db = Path(tmp.name) / "s.db"
        for i, now in enumerate(cuts):
            st = ShadowStore(db, clock=lambda: now)            # «новый процесс»
            m = self._market(now, tamper if i == len(cuts) - 1 else None)
            for sp in specs:
                v = st.register(sp, "shadow", START)
                run = E.run_variant(m, sp, "shadow", start_s=v["start_t"], state=st.state(v["variant_id"]),
                                    audit=True)
                st.record(v, run.trades, marks=run.marks)
                st.audit(v, run.fresh, run.audited)
        return st, m

    def test_multi_pass_journal_equals_single_run(self):
        cuts = [START + 3 * DAY + k * (7 * 3600 + 900) for k in range(12)] + [END - 20 * DAY, END - 10 * DAY]
        specs = [sp for sp in TEST_SPECS if sp["tf"] in ("15m", "1h", "4h")]
        st, m = self._passes(specs, cuts)
        self.assertEqual(st.corrections(), [])
        for sp in specs:
            vid = st.register(sp, "shadow", START)["variant_id"]
            single = {(t["symbol"], t["signal_t"]): t for t in E.run_variant(m, sp, "shadow", start_s=START).trades}
            journal = [t for t in st.trades("shadow", status=None) if t["variant_id"] == vid]
            self.assertEqual({(t["symbol"], t["signal_t"]) for t in journal}, set(single), sp["policy"])
            for t in journal:
                s = single[(t["symbol"], t["signal_t"])]
                self.assertEqual(t["status"], s["status"])
                if t["status"] == "closed":
                    _closed_equal(self, sp["policy"], t, s)
            by = {}
            for t in sorted(journal, key=lambda x: x["entry_t"]):
                prev = by.get(t["symbol"])
                if prev is not None:
                    self.assertIsNotNone(prev["exit_t"])               # одна позиция одновременно
                    self.assertGreaterEqual(t["entry_t"], prev["exit_t"])
                by[t["symbol"]] = t

    def test_open_position_continues_from_record_when_history_changes(self):
        sp = next(s for s in TEST_SPECS if s["policy"] == "atr_trail")
        full = E.run_variant(self._market(END), sp, "shadow", start_s=START).trades
        tr = next(t for t in full if t["status"] == "closed" and t["exit_i"] - t["entry_i"] >= 4
                  and t["entry_t"] > START + DAY)
        cut = tr["entry_t"] + 2 * 3600                          # позиция открыта на этом проходе
        st, _ = self._passes([sp], [START + DAY, cut])
        op = next(t for t in st.trades("shadow", status="open") if t["signal_t"] == tr["signal_t"])

        def tamper(rows):                                      # «терминал переписал историю»: бар условия изменён
            out = dict(rows)
            k = (op["symbol"], "1h")
            prev = None
            fixed = []
            for r in rows[k]:
                if r["open_time_ms"] // 1000 == op["signal_t"]:
                    x = prev["close"]
                    r = {**r, "open": x, "high": x, "low": x, "close": x}
                fixed.append(r)
                prev = r
            out[k] = fixed
            return out
        st, _ = self._passes([sp], [START + DAY, cut, END], tamper=tamper)
        row = next(t for t in st.trades("shadow", status=None) if t["trade_id"] == op["trade_id"])
        for f in ("side", "entry_t", "entry_px", "stop", "target", "risk_usd"):
            self.assertEqual(row[f], op[f], f)                 # вход заморожен
        self.assertEqual(row["status"], "closed")              # позиция доведена до выхода по своей записи
        self.assertEqual(row["exit_t"], tr["exit_t"])          # выход тот же, что у непрерывного расчёта
        kinds = {c["kind"] for c in st.corrections()}
        self.assertIn("not_reproduced", kinds)                 # пересчёт с начала этой сделки уже не находит

    def test_second_pass_with_altered_data_appends_correction(self):
        sp = next(s for s in TEST_SPECS if s["policy"] == "fixed_rr2" and s["tf"] == "1h")
        c1 = END - 20 * DAY
        st, _ = self._passes([sp], [START + DAY, c1])
        closed = st.trades("shadow")
        self.assertTrue(closed)
        tgt = closed[0]
        before = {k: tgt[k] for k in ("entry_px", "exit_px", "r", "exit_t", "status")}

        def tamper(rows):                                      # изменён бар входа уже закрытой сделки
            out = dict(rows)
            k = (tgt["symbol"], "1h")
            out[k] = [({**r, "open": r["open"] * 1.0002, "high": max(r["high"], r["open"] * 1.0002)}
                       if r["open_time_ms"] // 1000 == tgt["entry_t"] else r) for r in rows[k]]
            return out
        st, _ = self._passes([sp], [START + DAY, c1, c1 + 3600], tamper=tamper)
        row = next(t for t in st.trades("shadow") if t["trade_id"] == tgt["trade_id"])
        self.assertEqual({k: row[k] for k in before}, before)  # исходная запись не изменилась
        corr = st.corrections(tgt["trade_id"])
        self.assertTrue(corr)
        self.assertIn("entry_px", json.loads(corr[0]["diffs"]))


# ----------------------------------------------------------------------------------------- версии и отчёт
V1_SCHEMA = """
CREATE TABLE variants (variant_id TEXT PRIMARY KEY, contour TEXT NOT NULL, family TEXT NOT NULL, tf TEXT NOT NULL,
  policy TEXT NOT NULL, params TEXT NOT NULL, version TEXT NOT NULL, registered_at INTEGER NOT NULL,
  start_t INTEGER NOT NULL);
CREATE TABLE trades (trade_id TEXT PRIMARY KEY, variant_id TEXT NOT NULL, contour TEXT NOT NULL, cluster TEXT NOT NULL,
  family TEXT NOT NULL, tf TEXT NOT NULL, policy TEXT NOT NULL, symbol TEXT NOT NULL, side INTEGER NOT NULL,
  signal_t INTEGER NOT NULL, entry_t INTEGER NOT NULL, exit_t INTEGER, status TEXT NOT NULL, reason TEXT,
  entry_px REAL, exit_px REAL, stop REAL, target REAL, r REAL, pnl_usd REAL, risk_usd REAL, cost_r REAL,
  mfe_r REAL, mae_r REAL, regime TEXT, w1 TEXT, updated_at INTEGER NOT NULL, UNIQUE (variant_id, symbol, signal_t));
CREATE TABLE runs (run_id TEXT PRIMARY KEY, contour TEXT NOT NULL, started_at INTEGER NOT NULL, finished_at INTEGER,
  note TEXT);
"""
V1_FIELDS = ("trade_id", "variant_id", "contour", "cluster", "family", "tf", "policy", "symbol", "side", "signal_t",
             "entry_t", "exit_t", "status", "reason", "entry_px", "exit_px", "stop", "target", "r", "pnl_usd",
             "risk_usd", "cost_r", "mfe_r", "mae_r", "regime", "w1", "updated_at")


class ModelVersions(unittest.TestCase):
    def test_version_bumped_and_variant_ids_new(self):
        self.assertEqual(E.VERSION, "p2-shadow-2")
        self.assertIn("будущие бары", LIMITATIONS["p2-shadow-1"])
        with tempfile.TemporaryDirectory() as d:
            st = _store(d)
            sp = E.specs()[0]
            v2 = st.register(sp, "shadow", 0)
            v1 = st.register({**sp, "version": "p2-shadow-1"}, "shadow", 0)
            self.assertNotEqual(v1["variant_id"], v2["variant_id"])

    def test_migration_keeps_v1_rows_and_old_writer_still_works(self):
        with tempfile.TemporaryDirectory() as d:
            db = Path(d) / "shadow.db"
            c = sqlite3.connect(db)
            c.executescript(V1_SCHEMA)
            c.execute("INSERT INTO variants VALUES ('sv_old','shadow','trend_ema','1h','fixed_rr2','{}','p2-shadow-1',"
                      "100,100)")
            row = ("st_old", "sv_old", "shadow", "c", "trend_ema", "1h", "fixed_rr2", "EURUSD", 1, 1000, 1900, 5000,
                   "closed", "target", 1.1, 1.12, 1.09, 1.12, 1.9, 190.0, 100.0, 0.05, 2.0, 0.3, "x", "flat", 7)
            c.execute(f"INSERT INTO trades VALUES ({','.join('?' * len(row))})", row)
            c.commit()
            c.close()
            st = ShadowStore(db, clock=lambda: END)
            vers = {v["version"]: v for v in st.ensure_versions(E.VERSION)}
            self.assertEqual(vers["p2-shadow-1"]["status"], "superseded")
            self.assertEqual(vers["p2-shadow-1"]["introduced_at"], 100)
            self.assertEqual(vers["p2-shadow-2"]["status"], "current")
            old = st.trades("shadow", version="p2-shadow-1")
            self.assertEqual((len(old), old[0]["r"], old[0]["created_at"]), (1, 1.9, None))
            self.assertEqual(st.trades("shadow", version="p2-shadow-2"), [])
            c = sqlite3.connect(db)                            # прежний код (откат) пишет как раньше
            c.execute(f"INSERT INTO trades ({','.join(V1_FIELDS)}) VALUES ({','.join('?' * 27)}) ON CONFLICT("
                      "variant_id, symbol, signal_t) DO UPDATE SET r=excluded.r", row)
            c.execute("INSERT INTO variants VALUES (?,?,?,?,?,?,?,?,?)",
                      ("sv_old2", "shadow", "f", "1h", "p", "{}", "p2-shadow-1", 1, 1))
            c.commit()
            c.close()

    def test_report_never_mixes_versions(self):
        t1 = _trade(version="p2-shadow-1", policy="fixed_rr2", tf="1h", family="f")
        t2 = _trade(version="p2-shadow-2", policy="fixed_rr2", tf="1h", family="f", cluster="c2")
        with self.assertRaises(ValueError):
            A.report([t1, t2], "shadow")
        rep = A.report([t1, t2], "shadow", version="p2-shadow-2")
        self.assertEqual((rep["version"], rep["closed_trades"]), ("p2-shadow-2", 1))


class Analytics(unittest.TestCase):
    def test_blocks_report_effective_observations(self):
        tr = [_trade(policy=p, cluster=f"c{i}", tf="1h", family="f", r=1.0 if i % 2 else -1.0, entry_t=i * DAY)
              for i in range(6) for p in ("fixed_rr2", "fixed_rr3")]
        tr += [_trade(policy="fixed_rr2", cluster="other", tf="1h", family="g", r=0.5, entry_t=0)]
        rep = A.report(tr, "shadow")
        self.assertEqual(rep["effective"]["effective_n"], 7)
        self.assertEqual(rep["effective"]["effective_n_symbol_day"], 6)   # тот же инструмент в тот же день
        self.assertEqual(rep["by_tf"]["1h"]["by_variant"]["fixed_rr2"]["effective_n"], 7)


# ----------------------------------------------------------------------------------- выходы по механизму
class ExitPolicies(unittest.TestCase):
    def _run(self, rows, policy, *, side=1, t=300, rr=2.0, mb=48, lo=None, sh=None, last=None):
        b = _bars(rows)
        n = len(b)
        lo = np.zeros(n, bool) if lo is None else lo
        sh = np.zeros(n, bool) if sh is None else sh
        if side > 0:
            lo[t] = True
        else:
            sh[t] = True
        return simulate_policy(b, lo, sh, _costs(b), stop_atr=1.5, rr=rr, max_bars=mb, policy=policy,
                               stop_slip_spreads=1.0, last_closed_i=last), b

    def test_fixed_rr_any_ratio(self):
        for rr in (0.5, 1.0, 1.5, 2.0, 3.0):
            t = self._run(_flat(), "fixed", rr=rr)[0][0]
            self.assertAlmostEqual(t["target"] - t["entry_px"], rr * 1.5 * 0.001, places=12)

    def test_time_exit_closes_on_nth_bar(self):
        tr, b = self._run(_flat(), "time_exit", mb=12)
        t = tr[0]
        self.assertIsNone(t["target"])
        self.assertEqual((t["reason"], t["exit_i"], t["exit_t"]), ("time", 312, int(b.t[312]) + 3600))
        self.assertAlmostEqual(t["exit_px"], 1.10 - 0.25 * 10 * 1e-5, places=12)    # bid закрытия − проскальзывание

    def test_reversal_exits_on_next_open(self):
        rows = _flat()
        rows[306] = {**rows[306], "open": 1.1010, "high": 1.1015}
        sh = np.zeros(len(rows), bool)
        sh[305] = True                                         # противоположное правило на закрытии бара 305
        tr, b = self._run(rows, "reversal", sh=sh)
        t = tr[0]
        self.assertEqual((t["reason"], t["exit_i"], t["exit_t"]), ("reversal", 306, int(b.t[306])))
        self.assertAlmostEqual(t["exit_px"], 1.1010 - 0.25 * 10 * 1e-5, places=12)   # bid открытия − проскальзывание
        tr2, _ = self._run(rows[:306], "reversal", sh=sh[:306].copy(), last=305)
        self.assertEqual(tr2[0]["status"], "open")             # решение принято, бара исполнения ещё нет
        self.assertEqual((tr[1]["side"], tr[1]["entry_i"]), (-1, 306))   # одна позиция: новая — после выхода

    def test_vol_regime_exits_when_volatility_calms(self):
        rows = _flat(n=400)
        for i in range(150, 303):                              # бурный период, затем спокойствие
            rows[i] = {**rows[i], "high": 1.1050, "low": 1.0950}
        tr, b = self._run(rows, "vol_regime")
        t = tr[0]
        self.assertEqual(t["reason"], "vol_calm")
        calm = __import__("brokers.mt5.shadow.policies", fromlist=["vol_calm"]).vol_calm(b)
        k = int(np.flatnonzero(calm[301:])[0]) + 301
        self.assertEqual(t["exit_i"], k + 1)

    def test_continue_position_reproduces_single_run(self):
        rows = _flat(n=400)
        for i in range(301, 360):
            rows[i] = {**rows[i], "open": 1.10 + 0.0004 * (i - 300), "close": 1.10 + 0.0004 * (i - 299),
                       "high": 1.10 + 0.0004 * (i - 299) + 0.0003, "low": 1.10 + 0.0004 * (i - 300) - 0.0003}
        rows[361] = {**rows[361], "low": 1.0}
        full, b = self._run(rows, "atr_trail", mb=200)
        part, bp = self._run(rows[:330], "atr_trail", mb=200, last=329)
        self.assertEqual(part[0]["status"], "open")
        lo = np.zeros(len(b), bool)
        lo[300] = True
        cont = continue_position(b, lo, np.zeros(len(b), bool), _costs(b), part[0], stop_atr=1.5, rr=2.0,
                                 max_bars=200, policy="atr_trail", last_closed_i=len(b) - 1, stop_slip_spreads=1.0)
        for f in ("exit_i", "exit_t", "exit_px", "reason", "r", "pnl_usd", "stop_last"):
            self.assertEqual(cont[f], full[0][f], f)

    def test_mapping_is_small_and_mechanism_matched(self):
        sp = E.specs()
        self.assertEqual(len(sp), 525)                          # было 426: +56 возвратные, +38 трендовые, +5
        by = {}
        for s in sp:
            by.setdefault((s["family"], s["tf"]), set()).add(s["policy"])
        base = {"fixed_rr2", "fixed_rr3", "be1r_rr2", "be1r_rr3", "ladder_rr3", "atr_trail"}
        self.assertEqual(by[("mean_reversion_rsi", "1h")], base | {"fixed_rr1", "time_exit"})
        self.assertEqual(by[("donchian_breakout", "4h")], base | {"reversal"})
        self.assertEqual(by[("volatility_breakout", "1d")], base | {"reversal", "vol_regime"})
        self.assertEqual(by[("regime_switch", "1h")], base)
        hb = {s["tf"]: s["params"]["hold_bars"] for s in sp if s["policy"] == "time_exit"}
        self.assertEqual(hb, {"15m": 8, "30m": 6, "1h": 12, "4h": 7, "1d": 5})
        with self.assertRaises(ValueError):
            simulate_policy(_bars(_flat()), np.zeros(400, bool), np.zeros(400, bool), _costs(_bars(_flat())),
                            stop_atr=1.5, rr=2.0, max_bars=48, policy="dyn_tp")

    def test_research_cost_model_still_matches_simulator_for_fixed(self):
        from brokers.mt5.research.costs import BASE
        from brokers.mt5.research.simulator import simulate
        b = _bars(_flat())
        rng = np.random.default_rng(1)
        lo, sh = rng.random(400) < 0.03, rng.random(400) < 0.03
        lo[:20] = sh[:20] = False
        c = SymbolCosts(SPEC_EU, b.spread, BASE)
        ref = simulate(b, lo, sh, c, stop_atr=1.5, rr=2.0, max_bars=48)
        got = simulate_policy(b, lo, sh, c, stop_atr=1.5, rr=2.0, max_bars=48)
        self.assertEqual([(x.entry_i, x.exit_i, x.reason) for x in ref], [(y["entry_i"], y["exit_i"], y["reason"])
                                                                          for y in got])


if __name__ == "__main__":
    unittest.main()
