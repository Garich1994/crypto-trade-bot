"""research4 (R4): без заглядывания вперёд (мутация будущего), зона нечувствительности и её издержки, пропуски
архива, деление 4H, контроль 50/50, метрики баров, Deflated Sharpe на 33 испытания.

Все данные синтетические (никаких сетевых запросов и цен из архива)."""
import copy
import math
import unittest

import numpy as np

from signal_desk import research3 as R3
from signal_desk import research4 as R

H4 = R.H4_MS
DAY = R.DAY_MS


def synth(T=1500, seed=1, start=R.C_START_MS, step=H4, drop=(), vol=0.01):
    """Случайное блуждание BTC и ETH на сетке step; drop — номера баров без свечи (простой биржи)."""
    rng = np.random.default_rng(seed)
    raw = {}
    for k, sym in enumerate(R.SYMBOLS):
        px = (100 if k == 0 else 10) * np.exp(np.cumsum(rng.normal(0.0002, vol, T)))
        rows, prev = [], px[0]
        for i, c in enumerate(px):
            o = prev * (1 + rng.normal(0, 0.0005))
            h = max(o, c) * (1 + abs(rng.normal(0, 0.003)))
            lo = min(o, c) * (1 - abs(rng.normal(0, 0.003)))
            if i not in drop:
                rows.append([start + i * step, o, h, lo, c, float(rng.lognormal(15, 1))])
            prev = c
        raw[sym] = rows
    return raw


def grid(raw, T, start=R.C_START_MS, step=H4):
    return R.build_grid(raw, start, start + T * step, step)


def mutate_raw(raw, start, step, t0, seed=5):
    """Будущее (бары > t0): другие цены, часть свечей будущего удалена (станут пропусками)."""
    rng = np.random.default_rng(seed)
    out = {}
    for sym, rows in raw.items():
        new = []
        for r in rows:
            if r[0] > start + t0 * step:
                if rng.random() < 0.05:
                    continue
                f = float(np.exp(rng.normal(0, 0.3)))
                o, h, lo, c = r[1] * f, r[2] * f, r[3] * f, r[4] * f
                new.append([r[0], o, max(h, o, c), min(lo, o, c), c, r[5] * float(np.exp(rng.normal(0, 2)))])
            else:
                new.append(list(r))
        out[sym] = new
    return out


ALL_C = R.variants_c() + list(R.CONTROLS)
ALL_A = R.variants_a() + list(R.CONTROLS)


class NoLookAhead(unittest.TestCase):
    T = 1500

    @classmethod
    def setUpClass(cls):
        cls.raw = synth(cls.T, drop=(300, 301, 900))
        cls.g = grid(cls.raw, cls.T)
        cls.ind = R.make_ind(cls.g.panel)
        cls.rawd = synth(502, seed=2, start=R.A_START_MS, step=DAY, vol=0.04)
        cls.gd = grid(cls.rawd, 502, R.A_START_MS, DAY)
        cls.indd = R.make_ind(cls.gd.panel)

    def _mut(self, raw, T, start, step, t0):
        g2 = grid(mutate_raw(raw, start, step, t0), T, start, step)
        return g2, R.make_ind(g2.panel)

    def test_4h_decisions_identical_when_future_changes(self):
        for t0 in (250, 777, 1203):
            g2, ind2 = self._mut(self.raw, self.T, R.C_START_MS, H4, t0)
            self.assertFalse(np.array_equal(g2.panel.C[t0 + 1:], self.g.panel.C[t0 + 1:]))
            for v in ALL_C:
                d1 = R.decisions(v, self.ind, 1, t0 + 1)        # решения на закрытиях баров 0..t0
                d2 = R.decisions(v, ind2, 1, t0 + 1)
                self.assertEqual(d1, d2, f"{v['code']} t0={t0}: решение зависит от будущих свечей")

    def test_daily_m5_decisions_identical_when_future_changes(self):
        for t0 in (120, 260, 400):
            g2, ind2 = self._mut(self.rawd, 502, R.A_START_MS, DAY, t0)
            for v in ALL_A:
                self.assertEqual(R.decisions(v, self.indd, 1, t0 + 1), R.decisions(v, ind2, 1, t0 + 1), v["code"])

    def test_portfolio_path_identical_until_change(self):
        t0, a, b = 1100, 200, self.T - 1
        g2, ind2 = self._mut(self.raw, self.T, R.C_START_MS, H4, t0)
        for v in ALL_C:
            r1 = R3.simulate(self.g.panel, self.ind, R.decisions(v, self.ind, a, b, R.halted(self.g, a, b)),
                             a, b, 0.0025, False)
            r2 = R3.simulate(g2.panel, ind2, R.decisions(v, ind2, a, b, R.halted(g2, a, b)), a, b, 0.0025, False)
            np.testing.assert_array_equal(r1.values[: t0 - a + 1], r2.values[: t0 - a + 1], v["code"])
        t0, a, b = 300, 40, 501
        g2, ind2 = self._mut(self.rawd, 502, R.A_START_MS, DAY, t0)
        for v in ALL_A:
            r1 = R3.simulate(self.gd.panel, self.indd, R.decisions(v, self.indd, a, b, R.halted(self.gd, a, b)),
                             a, b, 0.0025, True)
            r2 = R3.simulate(g2.panel, ind2, R.decisions(v, ind2, a, b, R.halted(g2, a, b)), a, b, 0.0025, True)
            np.testing.assert_array_equal(r1.values[: t0 - a + 1], r2.values[: t0 - a + 1], v["code"])

    def test_execution_bar_change_does_not_change_its_decision(self):
        """Решение, исполняемое на баре d, принято на закрытии d−1: изменение свечи d его не меняет."""
        for d in (601, 1001, 1333):
            for f in (np.array([1.5, 0.6]), np.array([0.6, 1.5])):
                q = copy.deepcopy(self.g)
                for arr in (q.panel.O, q.panel.H, q.panel.L, q.panel.C):
                    arr[d] *= f
                ind2 = R.make_ind(q.panel)
                for v in ALL_C:
                    self.assertEqual(R.decisions(v, self.ind, d, d), R.decisions(v, ind2, d, d), v["code"])

    def test_trend_signal_uses_closed_bars_only(self):
        C = self.g.panel.C
        for v in R.variants_c():
            if v["band"]:
                continue
            dec = R.make_decider(v, self.ind)
            for t in (500, 800, 1400):
                w, mode = dec(t)
                self.assertEqual(mode, "set")
                for j in (0, 1):
                    want = C[t, j] / C[t - v["L"], j] - 1 > 0
                    self.assertEqual(j in w, want)
                    if j in w:
                        self.assertEqual(w[j], 0.5)

    def test_defer_is_causal(self):
        rng = np.random.default_rng(4)
        dec = [({0: 0.5}, "set") if rng.random() < 0.5 else None for _ in range(200)]
        stop = rng.random(200) < 0.2
        full = R.defer(dec, stop)
        for k in (10, 77, 150):
            self.assertEqual(full[:k], R.defer(dec[:k], stop[:k]))


def crafted(closes_btc, eth=50.0):
    """BTC с заданными закрытиями (open = предыдущее закрытие), ETH — постоянная цена (доходность 0)."""
    raw = {"BTCUSDT": [], "ETHUSDT": []}
    prev = closes_btc[0]
    for i, c in enumerate(closes_btc):
        t = R.C_START_MS + i * H4
        raw["BTCUSDT"].append([t, prev, max(prev, c), min(prev, c), c, 1e9])
        raw["ETHUSDT"].append([t, eth, eth, eth, eth, 1e8])
        prev = c
    return grid(raw, len(closes_btc))


CL = [100.0] * 10 + [100.5, 101.5, 102.0, 102.5, 102.0, 101.4, 100.9, 100.5, 100.5, 100.5] + [100.5] * 10


class DeadBand(unittest.TestCase):
    def setUp(self):
        self.g = crafted(CL)
        self.ind = R.make_ind(self.g.panel)
        self.nb = {"code": "nb", "method": "C4H", "L": 3, "band": 0.0}
        self.db = {"code": "db", "method": "C4H", "L": 3, "band": R.BAND}

    def _held(self, v):
        dec = R.make_decider(v, self.ind)
        return [0 in dec(t)[0] for t in range(len(CL))]

    def test_hysteresis_rule(self):
        # доходность за 3 бара: t10 +0,5%, t11 +1,5%, t12 +2,0%, t13 +2,0%, t14 +0,5%, t15 −0,6%, t16 −1,6%
        nb, db = self._held(self.nb), self._held(self.db)
        self.assertEqual([t for t, h in enumerate(nb) if h], [10, 11, 12, 13, 14])
        self.assertEqual([t for t, h in enumerate(db) if h], [11, 12, 13, 14, 15])   # вход ≥ +1%, выход ≤ −1%
        eth = R.make_decider(self.db, self.ind)
        self.assertFalse(any(1 in eth(t)[0] for t in range(len(CL))))               # ETH: доходность 0

    def test_band_blocks_small_oscillations(self):
        osc = [100.0] * 5 + [100.0 * (1.004 if i % 2 else 0.996) for i in range(60)]
        g = crafted(osc)
        ind = R.make_ind(g.panel)
        a, b = 5, len(osc) - 1
        rn = R3.simulate(g.panel, ind, R.decisions({**self.nb, "L": 1}, ind, a, b), a, b, 0.0025, False)
        rd = R3.simulate(g.panel, ind, R.decisions({**self.db, "L": 1}, ind, a, b), a, b, 0.0025, False)
        self.assertGreater(rn.entries + rn.exits, 20)
        self.assertEqual(rd.entries + rd.exits, 0)
        self.assertEqual(rd.costs, 0.0)
        self.assertEqual(float(rd.values[-1]), 1.0)

    def _expected(self, fee, p_in, p_out):
        c = fee + R.SLIP
        vp = 1 / (1 + 0.5 * c)                       # V' = V − c·0,5·V'
        h_exit = 0.5 * vp * p_out / p_in
        final = 0.5 * vp + h_exit * (1 - c)
        costs = (1 - vp) + c * h_exit
        turnover = 0.5 * vp + h_exit / (0.5 * vp + h_exit)
        return final, costs, turnover

    def test_dead_band_cost_accounting(self):
        a, b = 1, len(CL) - 1
        for fee in (R.PROFILES["P4"], R.PROFILES["P1"], 0.0):
            res = R3.simulate(self.g.panel, self.ind, R.decisions(self.db, self.ind, a, b), a, b, fee, False)
            final, costs, turn = self._expected(fee, CL[11], CL[16])  # вход по open[12]=C[11], выход по open[17]
            self.assertAlmostEqual(float(res.values[-1]), final, places=12)
            self.assertAlmostEqual(res.costs, costs, places=12)
            self.assertAlmostEqual(res.turnover, turn, places=12)
            self.assertEqual((res.entries, res.exits, res.rebalances, res.realigns), (1, 1, 2, 0))
            r = R3.simulate(self.g.panel, self.ind, R.decisions(self.nb, self.ind, a, b), a, b, fee, False)
            final, costs, _ = self._expected(fee, CL[10], CL[15])     # вход по open[11], выход по open[16]
            self.assertAlmostEqual(float(r.values[-1]), final, places=12)
            self.assertAlmostEqual(r.costs, costs, places=12)
        g = R3.simulate(self.g.panel, self.ind, R.decisions(self.db, self.ind, a, b), a, b, 0.0, False, slip=False)
        self.assertEqual(g.costs, 0.0)
        self.assertAlmostEqual(float(g.values[-1]), 0.5 + 0.5 * CL[16] / CL[11], places=12)

    def test_value_path_inside_position(self):
        a, b = 1, len(CL) - 1
        fee = R.PROFILES["P4"]
        res = R3.simulate(self.g.panel, self.ind, R.decisions(self.db, self.ind, a, b), a, b, fee, False)
        c = fee + R.SLIP
        vp = 1 / (1 + 0.5 * c)
        for d in range(12, 17):                      # позиция открыта на open[12], оценка по close[d]
            self.assertAlmostEqual(float(res.values[d - a]), 0.5 * vp + 0.5 * vp * CL[d] / CL[11], places=12)
        np.testing.assert_array_equal(res.values[: 11 - a + 1], np.ones(11 - a + 1))   # до входа — деньги

    def test_dead_band_never_trades_more_on_random_walk(self):
        raw = synth(3000, seed=7)
        g = grid(raw, 3000)
        ind = R.make_ind(g.panel)
        a, b = 200, 2999
        for L in R.L_C:
            rn = R3.simulate(g.panel, ind, R.decisions({**self.nb, "L": L}, ind, a, b), a, b, 0.0025, False)
            rd = R3.simulate(g.panel, ind, R.decisions({**self.db, "L": L}, ind, a, b), a, b, 0.0025, False)
            self.assertLess(rd.entries + rd.exits, rn.entries + rn.exits, L)

    def test_cost_profiles_monotone(self):
        raw = synth(1500, seed=8)
        g = grid(raw, 1500)
        ind = R.make_ind(g.panel)
        a, b = 200, 1499
        for v in ALL_C:
            dec = R.decisions(v, ind, a, b, R.halted(g, a, b))
            ends = [R3.simulate(g.panel, ind, dec, a, b, f, True).values[-1] for f in sorted(R.PROFILES.values())]
            self.assertTrue(all(x >= y - 1e-12 for x, y in zip(ends, ends[1:])), v["code"])


class GapsAndDeferral(unittest.TestCase):
    def test_missing_bar_filled_flat(self):
        raw = synth(400, drop=(100, 250, 251))
        g = grid(raw, 400)
        p = g.panel
        self.assertEqual(sorted(np.flatnonzero(g.filled[:, 0])), [100, 250, 251])
        self.assertFalse(np.isnan(p.C).any())
        for k in (100, 250, 251):
            for arr in (p.O, p.H, p.L, p.C):
                np.testing.assert_array_equal(arr[k], p.C[k - 1])
            np.testing.assert_array_equal(p.QV[k], 0.0)
        self.assertEqual(list(p.cols), ["BTCUSDT", "ETHUSDT"])         # ряд не делится (в отличие от R3)

    def test_trailing_missing_is_not_filled(self):
        raw = synth(300)
        raw["ETHUSDT"] = raw["ETHUSDT"][:-5]
        g = grid(raw, 300)
        self.assertTrue(np.isnan(g.panel.C[-5:, 1]).all())
        self.assertFalse(g.filled[-5:, 1].any())

    def test_defer(self):
        x, y = ({0: 0.5}, "rebalance"), ({1: 0.5}, "set")
        stop = np.array([False, True, True, False, True, False, False])
        self.assertEqual(R.defer([None, x, None, None, x, y, None], stop), [None, None, None, x, None, y, None])
        self.assertEqual(R.defer([x, None, y, None, None, None, None], stop), [x, None, None, y, None, None, None])

    def test_halted_bar_holds_position_with_zero_return(self):
        raw = synth(400, drop=(200,))
        g = grid(raw, 400)
        ind = R.make_ind(g.panel)
        a, b = 150, 260
        dec = R.decisions({"code": "BH50", "method": "BH50"}, ind, a, b, R.halted(g, a, b))
        res = R3.simulate(g.panel, ind, dec, a, b, 0.0025, False)
        self.assertEqual(res.forced_exits, 0)
        self.assertEqual((res.entries, res.exits, res.rebalances), (2, 0, 1))
        self.assertEqual(float(res.returns[200 - a]), 0.0)

    def test_weekly_m5_monday_halt_executes_tuesday(self):
        raw = synth(502, seed=3, start=R.A_START_MS, step=DAY, vol=0.04)
        g0 = grid(raw, 502, R.A_START_MS, DAY)
        mondays = [d for d in range(150, 400) if g0.panel.weekday[d] == 0]
        d = mondays[3]
        g = grid(synth(502, seed=3, start=R.A_START_MS, step=DAY, vol=0.04, drop=(d,)), 502, R.A_START_MS, DAY)
        ind = R.make_ind(g.panel)
        v = {"code": "M5_L28", "method": "M5", "L": 28}
        a, b = 100, 450
        raw_dec = R.decisions(v, ind, a, b)
        dec = R.decisions(v, ind, a, b, R.halted(g, a, b))
        self.assertIsNotNone(raw_dec[d - a])
        self.assertIsNone(dec[d - a])
        self.assertEqual(dec[d + 1 - a], raw_dec[d - a])               # исполнение во вторник


class SegmentsAndControls(unittest.TestCase):
    def test_c_segments(self):
        g = R.build_grid({}, R.C_START_MS, R.C_END_MS, H4)
        self.assertEqual(len(g.panel.days), 2891 * 6)
        segs = R.segs_c(g.panel)
        self.assertEqual(segs, [("DEV", 0, 8765), ("VAL", 8766, 12047), ("HOLD", 12048, 17345)])
        self.assertEqual(R._ts(int(g.panel.days[8765])), "2022-12-31 20:00")
        self.assertEqual(R._ts(int(g.panel.days[8766])), "2023-01-01 00:00")
        self.assertEqual(R._ts(int(g.panel.days[12047])), "2024-06-30 20:00")
        self.assertEqual(R._ts(int(g.panel.days[12048])), "2024-07-01 00:00")
        self.assertEqual(R._ts(int(g.panel.days[17345])), "2026-11-30 20:00")

    def test_a_period(self):
        g = R.build_grid({}, R.A_START_MS, R.A_END_MS, DAY)
        self.assertEqual(len(g.panel.days), 502)
        self.assertEqual(R3._day(int(g.panel.days[0])), "2017-08-17")
        self.assertEqual(R3._day(int(g.panel.days[-1])), "2018-12-31")
        self.assertEqual(int(g.panel.weekday[0]), 3)                    # четверг

    def test_bh50_buys_once_and_drifts(self):
        raw = synth(600, seed=11)
        g = grid(raw, 600)
        p, ind = g.panel, R.make_ind(g.panel)
        a, b = 100, 599
        fee = R.PROFILES["P4"]
        res = R3.simulate(p, ind, R.decisions({"code": "BH50", "method": "BH50"}, ind, a, b), a, b, fee, True)
        c = fee + R.SLIP
        vp = 1 / (1 + c)
        want = 0.5 * vp * (p.C[b, 0] / p.O[a, 0] + p.C[b, 1] / p.O[a, 1]) * (1 - c)
        self.assertAlmostEqual(float(res.values[-1]), want, places=10)
        self.assertEqual((res.entries, res.exits, res.rebalances, res.realigns), (2, 0, 1, 0))

    def test_fixed_slippage_005(self):
        raw = synth(100)
        g = grid(raw, 100)
        ind = R.make_ind(g.panel)
        self.assertTrue(ind.top_slip.all())                            # 0,05% с первого бара (без 20 дней оборота)
        res = R3.simulate(g.panel, ind, [({0: 1.0}, "set")], 1, 1, 0.0025, False)
        self.assertAlmostEqual(res.costs, 1 - 1 / (1 + 0.0025 + 0.0005), places=12)

    def test_each_segment_starts_with_cash(self):
        raw = synth(1500, seed=12)
        g = grid(raw, 1500)
        ind = R.make_ind(g.panel)
        v = R.variants_c()[1]                                           # с зоной: состояние с нуля
        a = 900
        dec = R.decisions(v, ind, a, 1000)
        full = R.decisions(v, ind, 1, 1000)
        r = ind.ret(v["L"])
        for j in dec[0][0]:
            self.assertGreaterEqual(r[a - 1, j], R.BAND)               # в начале — только вход по +1%
        self.assertEqual(len(full), 1000)

    def test_variants_and_trials(self):
        v = R.variants_c()
        self.assertEqual(len(v), 6)
        self.assertEqual(len({x["code"] for x in v}), 6)
        self.assertEqual(sorted({x["L"] for x in v}), [42, 84, 168])
        self.assertEqual(sum(1 for x in v if x["band"]), 3)
        self.assertEqual([x["L"] for x in R.variants_a()], [28, 56, 112])
        self.assertEqual(R.N_TRIALS, 24 + 3 + 6)


class MetricsAndStats(unittest.TestCase):
    def test_metrics_bars_daily_equals_r3(self):
        raw = synth(502, seed=2, start=R.A_START_MS, step=DAY, vol=0.04)
        g = grid(raw, 502, R.A_START_MS, DAY)
        ind = R.make_ind(g.panel)
        a, b = 50, 501
        res = R3.simulate(g.panel, ind, R.decisions(R.variants_a()[0], ind, a, b), a, b, 0.0025, True)
        m3 = R3.metrics(res, np.arange(a, b + 1), g.panel)
        m4 = R.metrics_bars(res, np.arange(a, b + 1), g.panel, 1)
        for k, x in m3.items():
            self.assertAlmostEqual(float(m4[k]), float(x), places=12, msg=k)

    def test_metrics_bars_4h_annualisation(self):
        raw = synth(2190, seed=3)
        g = grid(raw, 2190)
        ind = R.make_ind(g.panel)
        res = R3.simulate(g.panel, ind, R.decisions({"code": "B2", "method": "B2"}, ind, 0, 2189), 0, 2189,
                          0.0, False, slip=False)
        m = R.metrics_bars(res, np.arange(0, 2190), g.panel, 6)
        self.assertAlmostEqual(m["days"], 365.0)
        self.assertAlmostEqual(m["ann_return"], float(res.values[-1] - 1), places=12)   # ровно год
        self.assertAlmostEqual(m["sharpe"], R3.sharpe_d(res.returns) * math.sqrt(2190), places=12)

    def test_deflated_sharpe_r4(self):
        rng = np.random.default_rng(1)
        series = {f"v{i}": rng.normal(0.0002, 0.01, 5000) for i in range(6)}
        other = list(rng.normal(0.0, 1.0, 27))
        bpy = 2190
        d = R.deflated_sharpe_r4(series, other, bpy, 33)
        srs = [R3.sharpe_d(x) for x in series.values()]
        pooled = [s * math.sqrt(bpy) for s in srs] + other
        sr0_p = R3.expected_max_sr(float(np.var(pooled, ddof=1)) / bpy, 33)
        sr0_f = R3.expected_max_sr(float(np.var(srs, ddof=1)), 33)
        for k, x in d.items():
            self.assertAlmostEqual(x["sr0_pooled_ann"], sr0_p * math.sqrt(bpy), places=12)
            self.assertAlmostEqual(x["sr0_family_ann"], sr0_f * math.sqrt(bpy), places=12)
            self.assertEqual(x["dsr"], min(x["dsr_family"], x["dsr_pooled"]))
            self.assertGreater(x["psr0"], x["dsr"] - 1e-12)
        with self.assertRaises(ValueError):
            R.deflated_sharpe_r4(series, other[:-1], bpy, 33)
        # больше испытаний — выше порог — ниже DSR
        d40 = R.deflated_sharpe_r4(series, other + [0.0] * 7, bpy, 40)
        best = max(d, key=lambda k: d[k]["sr_bar"])
        self.assertLess(d40[best]["dsr_family"], d[best]["dsr_family"])

    def test_r3_trial_sharpes_from_aggregates(self):
        r3 = R.r3_trial_sharpes()
        self.assertEqual(sorted(r3), sorted(R.PROFILES))
        for pk, x in r3.items():
            self.assertEqual(len(x), 24)
        self.assertAlmostEqual(r3["P4"]["M5_L28"], 1.2, delta=0.6)        # ≈ Sharpe M5_L28 на VAL+HOLD


class PartAStudy(unittest.TestCase):
    def test_run_a_criteria_consistent(self):
        raw = synth(502, seed=21, start=R.A_START_MS, step=DAY, vol=0.04)
        g = grid(raw, 502, R.A_START_MS, DAY)
        res = R.run_a(g, {"P4": R.PROFILES["P4"], "P1": R.PROFILES["P1"]}, gross=False)
        idx = {(r["variant"], r["profile"], r["seg"]): r for r in res["rows"]}
        for pk in ("P4", "P1"):
            c = res["criteria"][pk]
            for w in ("A", "A_post28"):
                m, b = idx[("M5_L28", pk, w)], idx[("BH50", pk, w)]
                self.assertEqual(c[w]["sharpe"], m["sharpe"] > b["sharpe"])
                self.assertEqual(c[w]["mdd"], m["mdd"] > b["mdd"])
            self.assertEqual(c["all"], all(c[w]["sharpe"] and c[w]["mdd"] for w in ("A", "A_post28")))
        self.assertEqual(res["windows"]["A"]["days"], 502)
        # окно после разогрева начинается в понедельник после первого полного решения L = 28
        start = res["windows"]["A_post28"]["start"]
        self.assertEqual(int(((R3._ms(start) // DAY) + 3) % 7), 0)
        self.assertGreaterEqual(R3._ms(start), R.A_START_MS + 29 * DAY)
        # B2 и 50/50: одна покупка; издержки выхода в конце периода
        self.assertEqual(idx[("BH50", "P4", "A")]["rebalances"], 1)
        self.assertEqual(idx[("B2", "P4", "A")]["trades"], 1)


if __name__ == "__main__":
    unittest.main()
