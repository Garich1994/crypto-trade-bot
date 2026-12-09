"""Перепроверка допущенных правил и выходы (brokers/mt5/research/recheck.py): причинность, исполнение, метрики."""
from __future__ import annotations

import calendar
import hashlib
import inspect
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path

import numpy as np

from brokers.mt5 import desk
from brokers.mt5.history import MT5History
from brokers.mt5.research import families as FAM
from brokers.mt5.research import features as F
from brokers.mt5.research import recheck as RC
from brokers.mt5.research.costs import BASE, SymbolCosts

ROOT = Path(__file__).resolve().parent.parent
CRLF, LF = bytes([13, 10]), bytes([10])
ADMITTED = {"volatility_breakout": "7b14c79e57e1d719", "supply_demand": "ded264596f1a26a6"}
SPEC = {"name": "EURUSD", "point": 1e-5, "trade_contract_size": 100000.0, "currency_profit": "USD", "swap_mode": 1,
        "swap_long": -1.0, "swap_short": -1.0, "swap_rollover3days": 3, "volume_min": 0.01,
        "server": "MetaQuotes-Demo"}
#: воскресенье 2024-01-07 22:00 UTC = полночь сервера (UTC+2) понедельника
T0 = calendar.timegm((2024, 1, 7, 22, 0, 0))


def market(n_days: int = 640, seed: int = 3, alt_from: int | None = None, alt_seed: int = 99,
           spread: float = 10.0) -> tuple[F.Bars, RC.H1]:
    """Синтетический рынок: бары H1 по рабочим дням (5 серверных суток в неделю), D1 — агрегат H1.
    alt_from — с этого номера дня будущее заменяется другим случайным рядом (проверка причинности)."""
    rng, rng2 = np.random.default_rng(seed), np.random.default_rng(alt_seed)
    ht, ho, hh, hl, hc, hs = [], [], [], [], [], []
    dt, do, dh, dl, dc, ds = [], [], [], [], [], []
    px = 1.1
    day, d = 0, T0
    while day < n_days:
        wd = ((d + 2 * 3600) // 86400 + 4) % 7          # день недели сервера, 0 = воскресенье
        if wd in (0, 6):
            d += 86400
            continue
        r = rng2 if (alt_from is not None and day >= alt_from) else rng
        vol = 0.0015 * (3.0 if r.random() < 0.08 else 1.0)
        o0 = px
        hi, lo = px, px
        for k in range(24):
            o = px
            c = o + r.normal(0, vol)
            h, l_ = max(o, c) + abs(r.normal(0, vol / 3)), min(o, c) - abs(r.normal(0, vol / 3))
            ht.append(d + 3600 * k); ho.append(o); hh.append(h); hl.append(l_); hc.append(c)  # noqa: E702
            hs.append(spread * (8 if k == 0 and r.random() < 0.3 else 1))
            hi, lo, px = max(hi, h), min(lo, l_), c
        dt.append(d); do.append(o0); dh.append(hi); dl.append(lo); dc.append(px); ds.append(0.0)  # noqa: E702
        day += 1
        d += 86400
    sp = np.array(hs, float)
    h1 = RC.H1(np.array(ht, np.int64), np.array(ho), np.array(hh), np.array(hl), np.array(hc), sp, RC.h1_ref(sp))
    b = F.Bars("EURUSD", "1d", np.array(dt, np.int64), np.array(do), np.array(dh), np.array(dl), np.array(dc),
               np.array(ds))
    return b, h1


def sym_of(b: F.Bars, h1: RC.H1) -> RC.Sym:
    return RC.Sym("EURUSD", b.tf, b, h1, dict(SPEC), SymbolCosts(SPEC, np.zeros(1), BASE), {})


COND = {"family": "volatility_breakout", "tf": "1d", "params": {"k": 1.2}, "stop_atr": 1.5, "rr": 2.5,
        "cls": "trend", "admitted": False}


def h1_flat(prices: list[tuple], start: int = T0, spread: float = 10.0) -> RC.H1:
    """H1 из (open, high, low, close) подряд по часам; опора спреда — константа spread."""
    n = len(prices)
    a = np.array(prices, float)
    return RC.H1(start + 3600 * np.arange(n, dtype=np.int64), a[:, 0], a[:, 1], a[:, 2], a[:, 3],
                 np.full(n, spread), np.full(n, spread))


class Causality(unittest.TestCase):
    def test_ref_spread_uses_only_past(self):
        sp = np.r_[np.full(600, 10.0), np.full(400, 50.0)]
        ref = RC.h1_ref(sp)
        sp2 = sp.copy()
        sp2[700:] = 1000.0
        ref2 = RC.h1_ref(sp2)
        np.testing.assert_array_equal(ref[:701], ref2[:701])          # бар 700 и будущие на ref[≤700] не влияют
        self.assertTrue(np.isnan(ref[RC.REF_MIN - 1]))
        self.assertEqual(ref[650], 10.0)

    def test_future_bars_do_not_change_closed_trades(self):
        """Усечённая история против изменённого будущего: сделки, закрытые до точки изменения, совпадают."""
        cut_day = 560
        full = sym_of(*market())
        alt = sym_of(*market(alt_from=cut_day))
        cut_t = int(full.sig.t[cut_day])
        self.assertEqual(int(alt.sig.t[cut_day]), cut_t)
        for ex in ("rr2", "rr0.5", "trail", "reversal", "time", "vol"):
            a = [t for t in RC.run(full, COND, ex) if t["exit_t"] < cut_t]
            b = [t for t in RC.run(alt, COND, ex) if t["exit_t"] < cut_t]
            self.assertGreater(len(a), 3, ex)
            self.assertEqual([(t["sig_t"], t["entry_t"], t["exit_t"], round(t["r"], 9)) for t in a],
                             [(t["sig_t"], t["entry_t"], t["exit_t"], round(t["r"], 9)) for t in b], ex)

    def test_conditions_on_cut_history_match(self):
        full = sym_of(*market())
        lo, sh, _ = RC.conditions(full, COND)
        for k in (300, 360, 400):
            cut = sym_of(full.sig.cut(k), full.h1)
            lo2, sh2, _ = RC.conditions(cut, COND)
            np.testing.assert_array_equal(lo[:k], lo2)
            np.testing.assert_array_equal(sh[:k], sh2)


class Cleaning(unittest.TestCase):
    def test_broken_spread_and_price_removed_causally(self):
        def row(i, lo=1500.0, sp=300):
            return {"open_time_ms": 1000 * (T0 + 3600 * i), "open": 1530.0, "high": 1540.0, "low": lo,
                    "close": 1535.0, "spread_points": sp}
        rows = [row(0), row(1, lo=0.001), row(2), row(3, sp=1791602332), row(4)]
        keep, drop = RC.clean(rows, 0.01)
        self.assertEqual([r["open_time_ms"] for r in drop], [rows[1]["open_time_ms"], rows[3]["open_time_ms"]])
        self.assertEqual(len(keep), 3)
        # будущие бары не влияют на решение по прошлым
        keep2, _ = RC.clean(rows[:3], 0.01)
        self.assertEqual(keep[:2], keep2)


class Entry(unittest.TestCase):
    def _sym(self, h1: RC.H1, sig_t0: int = T0 - 86400) -> RC.Sym:
        b = F.Bars("EURUSD", "1d", np.array([sig_t0], np.int64), *(np.ones(1),) * 4, np.zeros(1))
        return sym_of(b, h1)

    def test_spread_spike_defers_to_next_hour(self):
        h1 = h1_flat([(1.1, 1.1, 1.1, 1.1)] * 5)
        h1.sp[0] = 40.0                                             # ролловер: 4× опоры > 3×
        k, why = RC.find_entry(self._sym(h1), 0)
        self.assertEqual((k, why), (1, "ok"))

    def test_no_normal_spread_in_window(self):
        h1 = h1_flat([(1.1, 1.1, 1.1, 1.1)] * 5)
        h1.sp[0] = h1.sp[1] = 40.0
        k, why = RC.find_entry(self._sym(h1), 0)
        self.assertIsNone(k)
        self.assertEqual(why, "spread_window")

    def test_friday_bar_lost_in_desk_mode_only(self):
        """Бар пятницы закрывается при закрытом рынке: отдел (окно от закрытия бара) не успевает, исследование
        (окно от следующей сессии) — на открытии недели."""
        fri = T0 + 4 * 86400                                        # пятница сервера
        mon = T0 + 7 * 86400
        h1 = h1_flat([(1.1, 1.1, 1.1, 1.1)] * 5, start=mon)
        s = self._sym(h1, sig_t0=fri)
        self.assertEqual(RC.find_entry(s, 0, entry_mode="session"), (0, "ok"))
        self.assertEqual(RC.find_entry(s, 0, entry_mode="desk"), (None, "weekend_or_gap"))

    def test_no_h1_far_ahead(self):
        h1 = h1_flat([(1.1, 1.1, 1.1, 1.1)] * 5, start=T0 + 30 * 86400)
        self.assertEqual(RC.find_entry(self._sym(h1), 0), (None, "no_h1"))


class Execution(unittest.TestCase):
    def _sym(self, h1: RC.H1, atr: float = 0.001) -> RC.Sym:
        """Бар условия i = 20 (вчера) и бары D1 по суткам; ATR задаётся через кэш признаков."""
        n = 60
        t = T0 - 21 * 86400 + 86400 * np.arange(n, dtype=np.int64)
        b = F.Bars("EURUSD", "1d", t, np.full(n, 1.1), np.full(n, 1.101), np.full(n, 1.099), np.full(n, 1.1),
                   np.zeros(n))
        b.cache["atr14"] = np.full(n, atr)
        return sym_of(b, h1)

    def test_stop_first_when_both_in_same_hour_with_slippage(self):
        cond = {**COND, "stop_atr": 1.0}
        h1 = h1_flat([(1.1, 1.1, 1.1, 1.1), (1.1, 1.104, 1.098, 1.1)] + [(1.1, 1.1, 1.1, 1.1)] * 30)
        s = self._sym(h1)
        tr = RC.trade(s, cond, 20, 1, 0, "rr2")
        self.assertEqual(tr["reason"], "stop")
        entry = 1.1 + 10 * 1e-5 + RC.SLIP_MKT * 10 * 1e-5
        stop = entry - 0.001
        px = stop - RC.SLIP_STOP * 10 * 1e-5
        self.assertAlmostEqual(tr["gross_usd"], (px - entry) * 100000, places=6)
        self.assertLess(tr["r"], -1.0)                               # проскальзывание и комиссия ухудшают −1R

    def test_gap_through_stop_fills_at_open(self):
        cond = {**COND, "stop_atr": 1.0}
        h1 = h1_flat([(1.1, 1.1, 1.1, 1.1), (1.095, 1.096, 1.094, 1.095)] + [(1.1, 1.1, 1.1, 1.1)] * 30)
        tr = RC.trade(self._sym(h1), cond, 20, 1, 0, "rr2")
        entry = 1.1 + 10e-5 + RC.SLIP_MKT * 10e-5
        self.assertAlmostEqual(tr["gross_usd"], (1.095 - RC.SLIP_STOP * 10e-5 - entry) * 100000, places=6)

    def test_short_target_on_ask(self):
        cond = {**COND, "stop_atr": 1.0}
        # шорт: вход по bid 1.1; цель R:R 1 = 1.099 по ask: low + спред ≤ цели → нужен low ≤ 1.099 − 0.0001
        h1 = h1_flat([(1.1, 1.1, 1.1, 1.1), (1.1, 1.1, 1.0990, 1.0995), (1.0995, 1.0995, 1.0985, 1.099)]
                     + [(1.099, 1.099, 1.099, 1.099)] * 30)
        tr = RC.trade(self._sym(h1), cond, 20, -1, 0, "rr1")
        self.assertEqual(tr["reason"], "target")
        self.assertEqual(tr["exit_t"], int(h1.t[2]))                 # в часе 1 ask не дошёл до цели

    def test_time_exit_after_max_bars_on_next_open(self):
        h1 = h1_flat([(1.1, 1.1, 1.1, 1.1)] * (24 * 40))
        s = self._sym(h1)
        tr = RC.trade(s, COND, 20, 1, 0, "rr2")
        self.assertEqual(tr["reason"], "time")
        self.assertEqual(tr["bars"], FAM.MAX_BARS["1d"])
        self.assertEqual(tr["exit_t"], int(s.sig.t[21 + FAM.MAX_BARS["1d"]]))
        self.assertLess(tr["swap_usd"], 0)
        self.assertEqual(tr["comm_usd"], RC.COMMISSION_USD)

    def test_cost_multiplier_scales_costs_not_risk(self):
        h1 = h1_flat([(1.1, 1.1, 1.1, 1.1)] * (24 * 40))
        s = self._sym(h1)
        a, b = RC.trade(s, COND, 20, 1, 0, "rr2"), RC.trade(s, COND, 20, 1, 0, "rr2", cm=2.0)
        self.assertEqual(a["risk_usd"], b["risk_usd"])
        self.assertAlmostEqual(b["comm_usd"], 2 * a["comm_usd"])
        self.assertLess(b["r"], a["r"])

    def test_trailing_stop_moves_only_in_favour(self):
        cond = {**COND, "stop_atr": 1.0}
        up = [(1.1 + 0.0005 * j, 1.1 + 0.0005 * j + 0.0001, 1.1 + 0.0005 * j - 0.0001, 1.1 + 0.0005 * j)
              for j in range(48)]
        top = up[-1][3]
        down = [(top - 0.0002 * j, top - 0.0002 * j, top - 0.0002 * j - 0.0001, top - 0.0002 * j)
                for j in range(1, 40)]
        tr = RC.trade(self._sym(h1_flat(up + down)), cond, 20, 1, 0, "trail")
        self.assertEqual(tr["reason"], "stop")
        self.assertGreater(tr["r"], 0)                               # стоп подтянут выше входа


class Metrics(unittest.TestCase):
    def test_block_ci_contains_mean_and_is_reproducible(self):
        rng = np.random.default_rng(1)
        ts = np.sort(rng.integers(T0, T0 + 3 * 365 * 86400, 300))
        v = rng.normal(0.1, 1.0, 300)
        a, b = RC.block_ci(ts, v), RC.block_ci(ts, v)
        self.assertEqual(a, b)
        self.assertLess(a[0], v.mean())
        self.assertGreater(a[1], v.mean())

    def test_summary_drawdown_pf_clusters(self):
        tr = [{"r": r, "entry_t": T0 + i * 86400, "exit_t": T0 + i * 86400 + 1, "symbol": s, "cluster": T0 + (i // 2),
               "executable_25": True, "gross_r": r, "reason": "stop"}
              for i, (r, s) in enumerate([(1.0, "A"), (-1.0, "B"), (-1.0, "A"), (2.0, "B")])]
        s = RC.summary(tr)
        self.assertEqual((s["trades"], s["clusters"], s["max_dd_r"], s["pf"]), (4, 2, 2.0, 1.5))

    def test_paired_difference(self):
        a = [{"symbol": "A", "sig_t": i, "entry_t": T0 + i * 86400, "r": 1.0} for i in range(5)]
        b = [{"symbol": "A", "sig_t": i, "entry_t": T0 + i * 86400, "r": 0.5} for i in range(5)]
        p = RC.paired(a, b)
        self.assertEqual((p["pairs"], p["mean_diff_r"]), (5, 0.5))


class ReadOnlyHistory(unittest.TestCase):
    def test_reads_like_history_and_never_writes(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "h.db"
            h = MT5History(path)
            h.write("EURUSD", "1d", [{"open_time_ms": 1000 * (T0 + i * 86400), "open": 1.1, "high": 1.2, "low": 1.0,
                                      "close": 1.15, "tick_volume": 1, "spread_points": 3, "real_volume": 0,
                                      "closed": True} for i in range(3)])
            h.save_spec(dict(SPEC))
            before = os.path.getmtime(path)
            ro = RC.ROHistory(path)
            self.assertEqual(ro.bars("EURUSD", "1d"), h.bars("EURUSD", "1d"))
            self.assertEqual(ro.spec("EURUSD")["point"], 1e-5)
            with self.assertRaises(sqlite3.OperationalError):
                ro._q("INSERT INTO specs VALUES ('X', '{}', 0)", ())
            self.assertEqual(os.path.getmtime(path), before)


class RuleIdentity(unittest.TestCase):
    def test_admitted_rule_hashes_unchanged(self):
        for name, want in ADMITTED.items():
            fn = FAM.FAMILIES[name][1]
            h = hashlib.sha256(inspect.getsource(fn).encode())
            for f in ("features.py", "simulator.py", "costs.py"):
                h.update((desk._RESEARCH_DIR / f).read_bytes().replace(CRLF, LF).replace(LF, CRLF))
            self.assertEqual(h.hexdigest()[:16], want, name)

    def test_registered_parameters(self):
        c = RC.CONDITIONS
        self.assertEqual((c["volatility_breakout_1d"]["params"], c["volatility_breakout_1d"]["stop_atr"],
                          c["volatility_breakout_1d"]["rr"]), ({"k": 2.0}, 1.5, 2.5))
        self.assertEqual((c["supply_demand_1d"]["params"], c["supply_demand_1d"]["stop_atr"],
                          c["supply_demand_1d"]["rr"]), ({"k": 2.0, "life": 60}, 2.5, 2.5))
        self.assertEqual(sum(len(RC.CLASS_EXITS["trend"]) for n, x in c.items() if x["cls"] in ("trend", "split"))
                         + sum(len(RC.CLASS_EXITS["mr"]) for n, x in c.items() if x["cls"] in ("mr", "split")), 30)


class Wording(unittest.TestCase):
    def test_no_banned_words(self):
        banned = ("покупай", "продавай", "входи", "сигнал")
        for f in ("brokers/mt5/research/recheck.py", "scripts/mt5_recheck_exits.py", "docs/MT5_RECHECK_EXITS.md"):
            text = (ROOT / f).read_text(encoding="utf-8").lower()
            for w in banned:
                self.assertNotIn(w, text, f"{f}: {w}")


if __name__ == "__main__":
    unittest.main()
