"""Пакет HTF2 (сжатие, шок, выход R:R 3): причинность правил, защита данных, отпечатки правил, предрегистрация
и прогон цикла на синтетической истории."""
from __future__ import annotations

import hashlib
import inspect
import tempfile
import unittest
from pathlib import Path

import numpy as np

from brokers.mt5 import desk
from brokers.mt5.research import discovery as D
from brokers.mt5.research import families as FAM
from brokers.mt5.research import features as F
from brokers.mt5.research import htf2_batch as HB
from brokers.mt5.research import htf2_families as H2
from brokers.mt5.research import lookahead as LA
from strategy_lab.registry import Registry
from tests.test_mt5_quant_p0 import server_walk, ts, universe

NEW = tuple(H2.SPECS)
ADMITTED = {"volatility_breakout": "7b14c79e57e1d719", "supply_demand": "ded264596f1a26a6"}
CRLF, LF = bytes([13, 10]), bytes([10])


def _bars(rows):
    return F.from_rows("EURUSD", "1d", rows)


class Causality(unittest.TestCase):
    def _run(self, tf, tf_s, n):
        uni = universe(tf, n, tf_s)
        cuts = [n // 2, n // 2 + 37, n - 120, n - 1]
        fired = {}
        for name in NEW:
            fam = FAM.FAMILIES[name][0]
            if tf not in fam.tfs and not (tf == "1h" and name in ("compression_breakout", "squeeze_breakout",
                                                                    "shock_reversion")):
                continue
            for p in fam.combos():
                r = LA.check_family(uni, name, p, cuts, symbols=["EURUSD", "XAUUSD", "GBPJPY"])
                self.assertGreater(r["checked"], 0, name)
                self.assertEqual(r["mismatch"], 0, f"{tf} {name} {p}: {r['examples']}")
                lo, sh = FAM.FAMILIES[name][1](uni["EURUSD"], p)
                fired[name] = fired.get(name, 0) + int(lo.sum() + sh.sum())
        for name, k in fired.items():
            if name != "shock_reversion":                 # гауссовы ряды почти без шоков ≥ 2.5 ATR — см. Rules
                self.assertGreater(k, 0, f"{name}: проверка без условий была бы пустой")

    def test_truncated_history_h4(self):
        self._run("4h", 14400, 1800)

    def test_truncated_history_d1(self):
        self._run("1d", 86400, 1400)

    def test_future_perturbation(self):
        uni = universe("4h", 1500, 14400)
        k = 1100
        b = uni["EURUSD"]
        c = b.c.copy()
        h = b.h.copy()
        lo_ = b.l.copy()
        o = b.o.copy()
        c[k:] *= 1.07
        h[k:] *= 1.09
        lo_[k:] *= 1.03
        o[k:] *= 1.05
        alt = F.Bars("EURUSD", "4h", b.t.copy(), o, h, lo_, c, b.spread.copy())
        for name in NEW:
            for p in FAM.FAMILIES[name][0].combos():
                a1, s1 = FAM.FAMILIES[name][1](F.Bars("EURUSD", "4h", b.t, b.o, b.h, b.l, b.c, b.spread), p)
                a2, s2 = FAM.FAMILIES[name][1](alt, p)
                np.testing.assert_array_equal(a1[:k], a2[:k], err_msg=name)
                np.testing.assert_array_equal(s1[:k], s2[:k], err_msg=name)


class Rules(unittest.TestCase):
    def setUp(self):
        self.b = F.from_rows("EURUSD", "1d", server_walk(900, tf_s=86400, seed=11, start=ts(2015, 1, 5)))

    def test_compression_nr7_definition(self):
        b = self.b
        lo, sh = H2.compression_breakout(b, {"kind": "nr7"})
        rng = b.h - b.l
        for t in np.flatnonzero(lo | sh):
            self.assertLessEqual(rng[t - 1], rng[t - 7:t].min() + 1e-15)
            self.assertTrue(b.c[t] > b.h[t - 1] if lo[t] else b.c[t] < b.l[t - 1])
        self.assertGreater(int((lo | sh).sum()), 0)

    def test_compression_inside_definition(self):
        b = self.b
        lo, sh = H2.compression_breakout(b, {"kind": "inside"})
        for t in np.flatnonzero(lo | sh):
            self.assertTrue(b.h[t - 1] < b.h[t - 2] and b.l[t - 1] > b.l[t - 2])
            self.assertTrue(b.c[t] > b.h[t - 2] if lo[t] else b.c[t] < b.l[t - 2])

    def test_shock_reversion_direction(self):
        b0 = self.b
        o, h, lo_, c = b0.o.copy(), b0.h.copy(), b0.l.copy(), b0.c.copy()
        for i, jump in ((500, 0.012), (700, -0.012)):            # шоки ≫ 2.5 ATR, но < 20 медиан диапазона
            c[i:] += jump
            h[i:] += jump
            lo_[i + 1:] += jump
            o[i + 1:] += jump
            h[i] = max(h[i], c[i])
            lo_[i] = min(lo_[i], c[i])
        b = F.Bars("EURUSD", "1d", b0.t, o, h, lo_, c, b0.spread)
        lo, sh = H2.shock_reversion(b, {"k": 2.5})
        self.assertTrue(sh[500] and lo[700])
        for k in (520, 720, len(b)):                             # причинность на рядах с шоками
            l2, s2 = H2.shock_reversion(b.cut(k), {"k": 2.5})
            np.testing.assert_array_equal(lo[:k], l2)
            np.testing.assert_array_equal(sh[:k], s2)
        a = F.atr(b)
        for t in np.flatnonzero(lo):
            self.assertLessEqual(b.c[t] - b.c[t - 1], -2.5 * a[t - 1])
        for t in np.flatnonzero(sh):
            self.assertGreaterEqual(b.c[t] - b.c[t - 1], 2.5 * a[t - 1])

    def test_wrappers_are_base_rules_outside_anomalies(self):
        b = self.b
        g = H2.anomaly_guard(b)
        for name, base, p in (("regime_switch_rr3", "regime_switch", {"er_n": 20, "er_thr": 0.3}),
                              ("donchian_rr3", "donchian_breakout", {"n": 20})):
            l1, s1 = FAM.FAMILIES[name][1](b, p)
            l0, s0 = FAM.FAMILIES[base][1](b, p)
            np.testing.assert_array_equal(l1, l0 & ~g)
            np.testing.assert_array_equal(s1, s0 & ~g)


class DataGuards(unittest.TestCase):
    def test_clean_rows_drops_only_impossible_bars(self):
        rows = server_walk(400, tf_s=86400, seed=2, start=ts(2016, 1, 4), p0=1000.0, sigma=0.01)
        rows[300] = {**rows[300], "high": 48307.0, "low": 0.001}          # как XPDUSD 2026-10-26
        rows[200] = {**rows[200], "high": rows[200]["high"] * 1.15}        # сильный, но возможный бар
        keep, drop = H2.clean_rows(rows)
        self.assertEqual([r["open_time_ms"] for r in drop], [rows[300]["open_time_ms"]])
        self.assertEqual(len(keep), 399)

    def test_guard_masks_atr_window_after_spike(self):
        rows = server_walk(600, tf_s=86400, seed=4, start=ts(2016, 1, 4), p0=1.1, sigma=0.004)
        r = rows[400]
        rows[400] = {**r, "high": r["high"] + 0.5, "close": r["close"]}    # диапазон ≫ 20 медиан
        b = F.from_rows("EURUSD", "1d", rows)
        g = H2.anomaly_guard(b)
        self.assertFalse(g[399])
        self.assertTrue(g[400:400 + H2.ANOM_LOOKBACK].all())
        self.assertFalse(g[400 + H2.ANOM_LOOKBACK + 5])
        for name in NEW:
            for p in FAM.FAMILIES[name][0].combos():
                lo, sh = FAM.FAMILIES[name][1](b, p)
                self.assertFalse((lo | sh)[400:400 + H2.ANOM_LOOKBACK].any(), name)

    def test_clean_history_wrapper(self):
        class Hist:
            def bars(self, s, tf):
                rows = server_walk(50, tf_s=86400, seed=1, start=ts(2016, 1, 4))
                rows[10] = {**rows[10], "low": 0.0}
                return rows

            def spec(self, s):
                return {"x": 1}
        h = H2.CleanHistory(Hist())
        self.assertEqual(len(h.bars("XPDUSD", "1d")), 49)
        self.assertEqual(list(h.dropped), ["XPDUSD 1d"])
        self.assertEqual(h.spec("XPDUSD"), {"x": 1})


class RuleIdentity(unittest.TestCase):
    def test_admitted_rule_hashes_unchanged(self):
        """Отпечатки допущенных правил — как на ПК владельца (рабочая копия Windows, окончания строк CRLF); в CI
        (LF) те же байты получаются заменой окончаний строк."""
        for name, want in ADMITTED.items():
            fn = FAM.FAMILIES[name][1]
            self.assertFalse(hasattr(fn, "rule_deps"), name)
            h = hashlib.sha256(inspect.getsource(fn).encode())
            for f in ("features.py", "simulator.py", "costs.py"):
                raw = (desk._RESEARCH_DIR / f).read_bytes().replace(CRLF, LF).replace(LF, CRLF)
                h.update(raw)
            self.assertEqual(h.hexdigest()[:16], want, name)

    def test_new_rule_hash_covers_guard_and_base(self):
        for name in NEW:
            fn = FAM.FAMILIES[name][1]
            self.assertTrue(fn.__module__.endswith("htf2_families"))
            h = hashlib.sha256(inspect.getsource(fn).encode()).hexdigest()[:16]
            self.assertNotEqual(desk.rule_hash(name), h)                      # зависимости учтены
        self.assertIn("brokers.mt5.research.families:regime_switch",
                      FAM.FAMILIES["regime_switch_rr3"][1].rule_deps)


class Batch(unittest.TestCase):
    def test_preregistration(self):
        self.assertLessEqual(len(HB.BATCH), 16)
        self.assertEqual(len({h.key for h in HB.BATCH}), len(HB.BATCH))
        self.assertEqual(HB.grid_points(), 62)
        for h in HB.BATCH:
            fam = FAM.FAMILIES[h.family][0]
            self.assertIn(h.tf, ("4h", "1d"))
            self.assertIn(h.tf, fam.tfs)
            self.assertLessEqual(len(FAM.combos(fam)), 8)
            self.assertTrue(all(c["rr"] >= 2.0 for c in FAM.combos(fam)))
            self.assertGreater(len(h.rationale), 40)
        self.assertTrue(HB.OOS_CLOSED <= {h.key for h in HB.BATCH})
        self.assertTrue(HB.LEADS <= {h.key for h in HB.BATCH})

    def test_cycle_on_synthetic_history(self):
        uni = universe("4h", 2400, 14400)

        class Hist:
            def spec(self, s):
                return {"name": s, "tradable": True, "point": 0.00001, "trade_contract_size": 100000.0,
                        "currency_profit": "USD", "volume_min": 0.01, "volume_step": 0.01, "swap_mode": 1,
                        "swap_long": -1.0, "swap_short": -1.0}

            def bars(self, s, tf, *a, **kw):
                b = uni[s]
                return [{"open_time_ms": int(t) * 1000, "open": o, "high": h, "low": lo, "close": c,
                         "spread_points": 8} for t, o, h, lo, c in zip(b.t, b.o, b.h, b.l, b.c)]
        from brokers.mt5.research import protocol as PR
        from brokers.mt5.research.costs import FX
        from unittest import mock
        with tempfile.TemporaryDirectory() as d, mock.patch.object(PR, "UNIVERSE", ("EURUSD", "GBPUSD")), \
                mock.patch.object(FX, "from_history", classmethod(lambda cls, hist, pairs=None, tf="1h": FX({}))):
            reg = Registry(Path(d) / "lab.db")
            cat = tuple(h for h in HB.BATCH if h.tf == "4h")
            out = D.run_cycle(reg, H2.CleanHistory(Hist()), catalog=cat,
                              budget=D.Budget(max_studies=len(cat), nice=False), allow_oos=False)
            self.assertEqual(len(out["results"]), len(cat))
            for r in out["results"]:
                self.assertIn(r["decision"], ("rejected_in_sample", "passed_gate_no_oos"))
                self.assertIsNone(r.get("oos"))


if __name__ == "__main__":
    unittest.main()
