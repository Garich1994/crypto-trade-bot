"""Пакет crypto_mtf: причинность, старший ТФ, издержки, правило «стоп и цель в одном баре → стоп» (без сети)."""
from __future__ import annotations

import math
import unittest

import numpy as np

from strategy_lab import crypto_mtf as C
from strategy_lab import crypto_mtf_def as D


def synth(days: int = 420, seed: int = 3, drift: float = 0.00004, name: str = "BTCUSDT") -> C.Sym:
    """Синтетика: 15-минутное блуждание с дрейфом и всплесками объёма → 1h агрегацией (как у Binance)."""
    rng = np.random.default_rng(seed)
    n = days * 96
    t = (C.ms("2020-01-01") + np.arange(n) * C.M15_MS).astype(np.int64)
    vol = 0.004 * (1 + 0.8 * np.sin(np.arange(n) / 3000.0) ** 2)
    r = drift + vol * rng.standard_normal(n)
    c = 100 * np.exp(np.cumsum(r))
    o = np.concatenate([[100.0], c[:-1]])
    h = np.maximum(o, c) * (1 + np.abs(rng.normal(0, 0.0015, n)))
    lo = np.minimum(o, c) * (1 - np.abs(rng.normal(0, 0.0015, n)))
    v = rng.lognormal(0, 0.6, n) * (1 + 3 * (rng.random(n) < 0.02))
    m15 = C.Bars(t, o, h, lo, c, v, C.M15_MS)
    h1 = C.aggregate(m15, C.H_MS)
    return C.build_sym(name, h1, m15)


class Indicators(unittest.TestCase):
    def test_ema_seed_and_recursion(self):
        x = np.arange(1, 11, dtype=float)
        e = C.ema(x, 3)
        self.assertTrue(np.isnan(e[:2]).all())
        self.assertAlmostEqual(e[2], 2.0)
        self.assertAlmostEqual(e[3], 2.0 + 0.5 * (4 - 2.0))

    def test_atr_wilder(self):
        b = C.Bars(np.arange(4, dtype=np.int64), np.array([10., 10, 10, 10]), np.array([11., 12, 11, 13]),
                   np.array([9., 9, 10, 9]), np.array([10., 11, 10, 12]), np.ones(4), 1)
        a = C.atr(b, 2)
        # TR: 2, 3, max(1, 0, 1)=1, max(4, 3, 1)=4
        self.assertAlmostEqual(a[1], 2.5)
        self.assertAlmostEqual(a[2], (2.5 + 1) / 2)
        self.assertAlmostEqual(a[3], (1.75 + 4) / 2)

    def test_rolling_prev_excludes_current(self):
        x = np.array([1., 5, 2, 9, 3])
        r = C.rolling_prev(x, 2, np.max)
        self.assertTrue(np.isnan(r[:2]).all())
        self.assertEqual(r[2], 5)      # max(x[0], x[1])
        self.assertEqual(r[3], 5)      # max(x[1], x[2]) — текущий 9 не входит
        self.assertEqual(r[4], 9)

    def test_parse_microseconds(self):
        rows = C.parse_kline_csv("1735689600000000,1,2,0.5,1.5,10,1735693199999999,0,0,0,0,0\n"
                                 "open_time,open\n1735693200000,1,2,0.5,1.5,10,1,0,0,0,0,0\n")
        self.assertEqual([r[0] for r in rows], [1735689600000, 1735693200000])


class HigherTimeframe(unittest.TestCase):
    def test_htf_index_only_closed(self):
        d1 = C.Bars(np.array([0, C.D_MS], np.int64), np.ones(2), np.ones(2), np.ones(2), np.ones(2), np.ones(2),
                    C.D_MS)
        self.assertEqual(C.htf_index(d1, np.array([C.D_MS - 1]))[0], -1)    # первый день ещё не закрыт
        self.assertEqual(C.htf_index(d1, np.array([C.D_MS]))[0], 0)         # закрыт ровно в момент решения
        self.assertEqual(C.htf_index(d1, np.array([2 * C.D_MS - 1]))[0], 0)

    def test_unclosed_d1_and_h4_do_not_affect_regime(self):
        sy = synth(days=300)
        h = sy.h1
        i = len(h) - 30                                  # бар внутри суток (не последний час дня)
        T = h.tc[i:i + 1]
        base = {k: C.regime_mask(k, sy, T)[0] for k in ("H1", "H2", "H3")}
        # меняем все будущие часы (после бара i) — незакрытые D1/H4 меняются, решения на T — нет
        h2 = C.Bars(h.t.copy(), h.o.copy(), h.h.copy(), h.l.copy(), h.c.copy(), h.v.copy(), h.dur)
        h2.c[i + 1:] *= 0.5
        h2.l[i + 1:] *= 0.5
        h2.o[i + 1:] *= 0.5
        sy2 = C.build_sym(sy.name, h2, sy.m15)
        self.assertNotEqual(sy2.d1.c[-1], sy.d1.c[-1])
        for k in base:
            self.assertEqual(C.regime_mask(k, sy2, T)[0], base[k], k)


class Causality(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.sy = synth(days=420, seed=5)

    def test_candidates_exist(self):
        for h in ("H1", "H2", "H3"):
            self.assertGreater(len(C.CANDIDATES[h](self.sy)), 0, h)

    def test_truncation_does_not_change_past_decisions(self):
        res = C.causality_audit({"BTCUSDT": self.sy}, n_checks=6, seed=2)
        self.assertTrue(res["ok"], res["mismatches"])

    def test_audit_detects_lookahead(self):
        # «бар старшего ТФ, открытый до T» (в т. ч. незакрытый) — заглядывание вперёд; аудит обязан его поймать
        orig = C.htf_index
        C.htf_index = lambda htf, tc: np.minimum(np.searchsorted(htf.t, tc, side="right") - 1, len(htf.t) - 1)
        try:
            res = C.causality_audit({"BTCUSDT": self.sy}, n_checks=6, seed=2)
        finally:
            C.htf_index = orig
        self.assertFalse(res["ok"])

    def test_candidates_use_only_past(self):
        # вход не раньше закрытия бара решения; у H1 — после M15-подтверждения
        for h in ("H1", "H2", "H3"):
            for c in C.CANDIDATES[h](self.sy):
                self.assertGreaterEqual(c.entry_t, c.signal_t, h)
                self.assertGreater(c.entry, c.stop, h)

    def test_trades_do_not_overlap(self):
        for h in ("H1", "H2", "H3"):
            tr = C.select_trades(h, self.sy, C.CANDIDATES[h](self.sy), 0)
            for a, b in zip(tr, tr[1:]):
                self.assertGreaterEqual(b["entry_t"], a["exit_t"], h)


class Execution(unittest.TestCase):
    def bars(self, o, h, l, c):  # noqa: E741
        n = len(o)
        return C.Bars(np.arange(n, dtype=np.int64) * C.H_MS, np.array(o, float), np.array(h, float),
                      np.array(l, float), np.array(c, float), np.ones(n), C.H_MS)

    def test_costs(self):
        r, p = C.net(100.0, 110.0, 95.0, 0.003)
        self.assertAlmostEqual(p, (10 - 0.003 * 210) / 100)
        self.assertAlmostEqual(r, (10 - 0.003 * 210) / 5)
        r0, _ = C.net(100.0, 100.0, 95.0, 0.006)
        self.assertAlmostEqual(r0, -1.2 / 5)

    def test_stop_and_target_same_bar_is_stop(self):
        b = self.bars([100, 100], [101, 120], [99, 90], [100, 100])
        r = C.sim_path(b, 1, 95.0, 110.0, close_exit_bars=10)
        self.assertEqual((r["exit"], r["reason"]), (95.0, "stop"))

    def test_gap_beyond_stop_fills_at_open(self):
        b = self.bars([100, 90], [101, 92], [99, 88], [100, 91])
        r = C.sim_path(b, 1, 95.0, 110.0, close_exit_bars=10)
        self.assertEqual((r["exit"], r["reason"]), (90.0, "stop_gap"))

    def test_target_and_time_exit(self):
        b = self.bars([100, 100, 105], [101, 104, 112], [99, 98, 104], [100, 103, 111])
        r = C.sim_path(b, 1, 95.0, 110.0, close_exit_bars=10)
        self.assertEqual((r["exit"], r["reason"]), (110.0, "target"))
        r = C.sim_path(b, 1, 95.0, 130.0, close_exit_bars=1)
        self.assertEqual((r["exit"], r["reason"]), (103.0, "time"))
        r = C.sim_path(b, 1, 95.0, math.nan, open_exit_t=2 * C.H_MS)
        self.assertEqual((r["exit"], r["reason"]), (105.0, "open_exit"))

    def test_placebo_shapes(self):
        sy = synth(days=300, seed=9)
        data = {"BTCUSDT": sy}
        tr = C.select_trades("H3", sy, C.CANDIDATES["H3"](sy), 0)
        self.assertTrue(tr)
        for t in tr:
            t["period"] = "IS"
        p = C.placebo("H3", data, tr, "IS", 0.003, 50, 1)
        self.assertEqual(p["reps"], 50)
        self.assertTrue(0 <= p["percentile"] <= 100)


class Definition(unittest.TestCase):
    def test_prereg_hash_and_fixed_params(self):
        self.assertEqual(D.definition_sha(), "b96cb99074b91e25689a532a7b85ba69c40c6ebaafdf940b0fc7375c064dc3c6")
        self.assertEqual(D.N_TRIALS, 3)
        self.assertEqual(D.COSTS["base"], 0.003)
        self.assertEqual(D.COSTS["stress"], 0.006)


if __name__ == "__main__":
    unittest.main()
