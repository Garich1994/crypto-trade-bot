"""research3 (R3): без заглядывания вперёд, учёт издержек, границы выборок, вселенная, исключения, статистика.

Все данные синтетические (никаких сетевых запросов и цен из архива)."""
import copy
import math
import unittest

import numpy as np

from signal_desk import research3 as R

DAY = R.DAY_MS


def synth(T=420, N=72, seed=1, start=R.START_MS):
    """Случайные блуждания: часть монет с начала, часть листингуется позже, часть снимается; одна — с пропуском."""
    rng = np.random.default_rng(seed)
    raw = {}
    for j in range(N):
        sym = "BTCUSDT" if j == 0 else "ETHUSDT" if j == 1 else f"C{j:02d}USDT"
        a = 0 if j < 30 else int(rng.integers(0, T // 2))
        b = T if j < 50 else int(rng.integers(a + 40, T + 1))
        px = 100 * np.exp(np.cumsum(rng.normal(0.0005, 0.04, b - a)))
        rows, prev = [], px[0]
        for k, c in enumerate(px):
            o = prev * (1 + rng.normal(0, 0.002))
            h = max(o, c) * (1 + abs(rng.normal(0, 0.01)))
            lo = min(o, c) * (1 - abs(rng.normal(0, 0.01)))
            qv = float(rng.lognormal(15, 1)) * (50 if j == 0 else 1)      # BTC — самая оборотная
            rows.append([start + (a + k) * DAY, o, h, lo, c, qv])
            prev = c
        raw[sym] = rows
    # пропуск 6 дней у C40 (как повторное использование тикера): ряд должен разделиться
    raw["C40USDT"] = [r for r in raw["C40USDT"] if not (start + 200 * DAY <= r[0] < start + 206 * DAY)]
    return raw


def panel(raw, T=420):
    return R.build_panel(raw, None, R.START_MS, R.START_MS + T * DAY)


def mutate_future(p: R.Panel, t0: int, seed=5) -> R.Panel:
    """Будущее (дни > t0) заменяется другими значениями, часть свечей будущего удаляется."""
    q = copy.deepcopy(p)
    rng = np.random.default_rng(seed)
    T, N = q.C.shape
    f = np.exp(rng.normal(0, 0.3, (T - t0 - 1, N)))
    for arr in (q.O, q.H, q.L, q.C):
        arr[t0 + 1:] *= f
    q.H[t0 + 1:] = np.fmax(q.H[t0 + 1:], np.fmax(q.O[t0 + 1:], q.C[t0 + 1:]))
    q.QV[t0 + 1:] *= np.exp(rng.normal(0, 2, (T - t0 - 1, N)))
    drop = rng.random((T - t0 - 1, N)) < 0.05
    for arr in (q.O, q.H, q.L, q.C, q.QV):
        arr[t0 + 1:][drop] = np.nan
    return q


ALL = R.variants() + list(R.CONTROLS)


class NoLookAhead(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.p = panel(synth())
        cls.ind = R.Ind(cls.p, np.ones(len(cls.p.cols), bool))

    def test_decisions_identical_when_future_changes(self):
        for t0 in (150, 260, 333):
            q = mutate_future(self.p, t0)
            ind2 = R.Ind(q, np.ones(len(q.cols), bool))
            for v in ALL:
                d1 = R.decisions(v, self.ind, 1, t0 + 1)     # решения на закрытиях дней 0..t0
                d2 = R.decisions(v, ind2, 1, t0 + 1)
                self.assertEqual(d1, d2, f"{v['code']} t0={t0}: решение зависит от будущих свечей")

    def test_universe_and_indicators_identical_when_future_changes(self):
        t0 = 222
        q = mutate_future(self.p, t0)
        ind2 = R.Ind(q, np.ones(len(q.cols), bool))
        for t in range(t0 + 1):
            np.testing.assert_array_equal(self.ind.universe[t], ind2.universe[t])
            np.testing.assert_array_equal(self.ind.top_slip[t], ind2.top_slip[t])
        for n in (20, 50, 100):
            np.testing.assert_array_equal(self.ind.ema(n)[: t0 + 1], ind2.ema(n)[: t0 + 1])
        for n in (1, 3, 28):
            np.testing.assert_array_equal(self.ind.ret(n)[: t0 + 1], ind2.ret(n)[: t0 + 1])
        np.testing.assert_array_equal(self.ind.hh(55)[: t0 + 1], ind2.hh(55)[: t0 + 1])
        np.testing.assert_array_equal(self.ind.ll(27)[: t0 + 1], ind2.ll(27)[: t0 + 1])

    def test_portfolio_path_identical_until_change(self):
        t0, a, b = 300, 120, 419
        q = mutate_future(self.p, t0)
        ind2 = R.Ind(q, np.ones(len(q.cols), bool))
        for v in ALL:
            r1 = R.simulate(self.p, self.ind, R.decisions(v, self.ind, a, b), a, b, 0.0025, False)
            r2 = R.simulate(q, ind2, R.decisions(v, ind2, a, b), a, b, 0.0025, False)
            np.testing.assert_array_equal(r1.values[: t0 - a + 1], r2.values[: t0 - a + 1], v["code"])

    def test_day_t_close_change_does_not_change_decision_executed_on_day_t(self):
        """Решение, исполняемое в день d, принято на закрытии d−1: изменение свечи d его не меняет."""
        q = copy.deepcopy(self.p)
        d = 251                                            # понедельник: исполняются и недельные методы
        self.assertEqual(int(q.weekday[d]), 0)
        f = np.exp(np.random.default_rng(9).normal(0, 0.4, len(q.cols)))
        for arr in (q.O, q.H, q.L, q.C):
            arr[d] *= f
        q.QV[d] *= f ** 3
        ind2 = R.Ind(q, np.ones(len(q.cols), bool))
        for v in ALL:
            self.assertEqual(R.decisions(v, self.ind, d, d), R.decisions(v, ind2, d, d), v["code"])

    def test_momentum_skips_last_day(self):
        m = self.ind.mom_skip(28)
        t, j = 200, 3
        self.assertAlmostEqual(m[t, j], self.p.C[t - 1, j] / self.p.C[t - 29, j] - 1)
        h = self.ind.hh(20)
        self.assertAlmostEqual(h[t, j], np.max(self.p.H[t - 20:t, j]))      # день t не входит
        lo = self.ind.ll(10)
        self.assertAlmostEqual(lo[t, j], np.min(self.p.L[t - 10:t, j]))


class Universe(unittest.TestCase):
    def setUp(self):
        self.p = panel(synth())
        self.ind = R.Ind(self.p, np.ones(len(self.p.cols), bool))

    def test_top50_by_trailing_30d_median_with_20_days(self):
        p, ind = self.p, self.ind
        for t in (10, 18, 19, 25, 100, 300, 419):
            liq = {}
            for j in range(len(p.cols)):
                if np.isnan(p.C[t, j]):
                    continue
                w = p.QV[max(0, t - 29): t + 1, j]
                w = w[~np.isnan(w)]
                if len(w) >= 20:
                    liq[j] = float(np.median(w))
            want = sorted(sorted(liq, key=lambda j: (-liq[j], j))[:50])
            self.assertEqual(list(ind.universe[t]), want, t)
            self.assertLessEqual(len(ind.universe[t]), 50)
        self.assertEqual(len(ind.universe[18]), 0)          # меньше 20 дней истории — вселенная пуста
        self.assertGreater(len(ind.universe[19]), 0)

    def test_slippage_tier_top20(self):
        t = 300
        self.assertEqual(int(self.ind.top_slip[t].sum()), 20)
        self.assertTrue(self.ind.top_slip[t, self.p.col_index["BTCUSDT"]])

    def test_gap_splits_series(self):
        p = self.p
        self.assertIn("C40USDT", p.cols)
        self.assertIn("C40USDT#2", p.cols)
        j1, j2 = p.col_index["C40USDT"], p.col_index["C40USDT#2"]
        last1 = np.flatnonzero(~np.isnan(p.C[:, j1]))[-1]
        first2 = np.flatnonzero(~np.isnan(p.C[:, j2]))[0]
        self.assertEqual(first2 - last1, 7)
        # новый участок попадает во вселенную только после 20 своих дней
        for t in range(first2, first2 + 19):
            self.assertNotIn(j2, self.ind.universe[t])
        self.assertTrue(np.isnan(self.ind.ret(28)[first2 + 10, j2]))

    def test_restricted_universe_uses_full_slippage_rank(self):
        restrict = np.zeros(len(self.p.cols), bool)
        restrict[:10] = True
        g = R.Ind(self.p, np.ones(len(self.p.cols), bool), restrict=restrict)
        for t in (100, 300):
            self.assertTrue(set(g.universe[t]) <= set(range(10)))
            np.testing.assert_array_equal(g.top_slip[t], self.ind.top_slip[t])


class Costs(unittest.TestCase):
    def setUp(self):
        self.p = panel(synth())
        self.ind = R.Ind(self.p, np.ones(len(self.p.cols), bool))
        self.btc = self.p.col_index["BTCUSDT"]

    def _illiquid(self, t):
        for j in self.ind.universe[t]:
            if not self.ind.top_slip[t, j] and not np.isnan(self.p.O[t + 1, j]) and not np.isnan(self.p.O[t + 2, j]):
                return int(j)
        self.fail("нет монеты вне 20 самых оборотных")

    def test_buy_from_cash_at_next_open(self):
        a = 200
        fee = 0.0025
        c = fee + R.SLIP_TOP
        dec = [({self.btc: 1.0}, "set")]
        res = R.simulate(self.p, self.ind, dec, a, a, fee, False)
        want = (1 / (1 + c)) * self.p.C[a, self.btc] / self.p.O[a, self.btc]
        self.assertAlmostEqual(res.values[0], want, places=12)
        self.assertAlmostEqual(res.costs, 1 - 1 / (1 + c), places=12)
        self.assertEqual((res.entries, res.exits, res.rebalances), (1, 0, 1))

    def test_round_trip_and_slippage_tier(self):
        a = 200
        j = self._illiquid(a - 1)
        fee = 0.012
        dec = [({j: 1.0}, "rebalance"), ({}, "rebalance")]
        res = R.simulate(self.p, self.ind, dec, a, a + 1, fee, False)
        c_in = fee + R.SLIP_REST
        top_next = bool(self.ind.top_slip[a, j])
        c_out = fee + (R.SLIP_TOP if top_next else R.SLIP_REST)
        v0 = (1 / (1 + c_in)) * self.p.C[a, j] / self.p.O[a, j]
        self.assertAlmostEqual(res.values[0], v0, places=12)
        v1 = v0 * self.p.O[a + 1, j] / self.p.C[a, j] * (1 - c_out)
        self.assertAlmostEqual(res.values[1], v1, places=12)
        self.assertAlmostEqual(res.turnover, 1 / (1 + c_in) + 1, places=12)   # покупка V' / 1 + продажа h / h

    def test_partial_rebalance_fixed_point(self):
        a = 200
        j = self._illiquid(a - 1)
        fee = 0.0025
        dec = [({self.btc: 0.5, j: 0.5}, "rebalance"), ({self.btc: 1.0}, "rebalance")]
        res = R.simulate(self.p, self.ind, dec, a, a + 1, fee, False)
        O, C = self.p.O, self.p.C
        v0 = res.values[0]
        # стоимость позиций к открытию дня a+1 (до сделок)
        h0 = 0.5 * (1 / (1 + fee + R.SLIP_TOP * 0.5 + R.SLIP_REST * 0.5))
        hb = h0 * C[a, self.btc] / O[a, self.btc] * O[a + 1, self.btc] / C[a, self.btc]
        hj = h0 * C[a, j] / O[a, j] * O[a + 1, j] / C[a, j]
        self.assertAlmostEqual(v0, h0 * C[a, self.btc] / O[a, self.btc] + h0 * C[a, j] / O[a, j], places=12)
        V = hb + hj
        cb = fee + (R.SLIP_TOP if self.ind.top_slip[a, self.btc] else R.SLIP_REST)
        cj = fee + (R.SLIP_TOP if self.ind.top_slip[a, j] else R.SLIP_REST)
        Vp = V
        for _ in range(50):
            Vp = V - cb * abs(Vp - hb) - cj * hj
        self.assertAlmostEqual(res.values[1], Vp * C[a + 1, self.btc] / O[a + 1, self.btc], places=10)
        self.assertEqual((res.entries, res.exits, res.rebalances), (2, 1, 2))

    def test_set_mode_does_not_trade_unchanged_set(self):
        a = 200
        dec = [({self.btc: 1.0}, "set")] * 5
        res = R.simulate(self.p, self.ind, dec, a, a + 4, 0.012, False)
        self.assertEqual(res.rebalances, 1)
        self.assertEqual(res.realigns, 0)
        dec2 = [({self.btc: 1.0}, "rebalance")] * 5
        res2 = R.simulate(self.p, self.ind, dec2, a, a + 4, 0.012, False)
        self.assertEqual(res2.rebalances, 1)               # тот же набор: только 1 вход, без выравниваний (одна монета)
        np.testing.assert_allclose(res.values, res2.values)

    def test_forced_exit_when_series_ends(self):
        p = self.p
        ends = [(int(np.flatnonzero(~np.isnan(p.C[:, j]))[-1]), j) for j in range(len(p.cols))]
        last, j = next((e, j) for e, j in ends if 150 < e < 400)
        a = last - 2
        dec = [({j: 1.0}, "set")] * 5
        res = R.simulate(p, self.ind, dec, a, a + 4, 0.0025, False)
        self.assertEqual(res.forced_exits, 1)
        c = 0.0025 + R.SLIP_REST
        self.assertAlmostEqual(res.values[3], res.values[2] * (1 - c), places=12)
        self.assertAlmostEqual(res.values[4], res.values[3], places=12)      # дальше — деньги, доход 0

    def test_gross_run_has_no_costs(self):
        a = 200
        dec = [({self.btc: 1.0}, "set")]
        res = R.simulate(self.p, self.ind, dec, a, a, 0.0, True, slip=False)
        self.assertAlmostEqual(res.values[0], self.p.C[a, self.btc] / self.p.O[a, self.btc], places=12)
        self.assertEqual(res.costs, 0.0)

    def test_cost_profiles_monotone(self):
        a, b = 100, 419
        for v in ALL:
            dec = R.decisions(v, self.ind, a, b)
            ends = [R.simulate(self.p, self.ind, dec, a, b, f, False).values[-1] for f in sorted(R.PROFILES.values())]
            self.assertTrue(all(x >= y - 1e-12 for x, y in zip(ends, ends[1:])), v["code"])


class Boundaries(unittest.TestCase):
    def test_segment_days(self):
        days = np.arange(R.START_MS, R.END_MS, DAY, dtype=np.int64)
        p = R.Panel(days, [], [], [], *(np.zeros((len(days), 0)) for _ in range(5)))
        segs = R._segs(p)
        self.assertEqual(len(days), 2891)
        self.assertEqual(segs, [("DEV", 0, 1460), ("VAL", 1461, 2007), ("HOLD", 2008, 2890)])
        self.assertEqual(R._day(int(days[1460])), "2022-12-31")
        self.assertEqual(R._day(int(days[1461])), "2023-01-01")
        self.assertEqual(R._day(int(days[2007])), "2024-06-30")
        self.assertEqual(R._day(int(days[2008])), "2024-07-01")
        self.assertEqual(R._day(int(days[2890])), "2026-11-30")
        self.assertEqual(int(p.weekday[2008]), 0)            # HOLD начинается в понедельник

    def setUp(self):
        self.p = panel(synth())
        self.ind = R.Ind(self.p, np.ones(len(self.p.cols), bool))

    def test_each_segment_starts_with_cash_and_exit_cost_only_at_end_of_study(self):
        a, b = 200, 260
        btc = self.p.col_index["BTCUSDT"]
        dec = R.decisions({"code": "B2", "method": "B2"}, self.ind, a, b)
        r0 = R.simulate(self.p, self.ind, dec, a, b, 0.0025, False)
        r1 = R.simulate(self.p, self.ind, dec, a, b, 0.0025, True)
        c = 0.0025 + R.SLIP_TOP
        self.assertAlmostEqual(r0.values[0], self.p.C[a, btc] / self.p.O[a, btc] / (1 + c), places=12)
        self.assertAlmostEqual(r1.values[-1], r0.values[-1] * (1 - c), places=12)
        np.testing.assert_array_equal(r0.values[:-1], r1.values[:-1])

    def test_m3_state_resets_at_segment_start(self):
        v = {"code": "M3_N20", "method": "M3", "N": 20}
        full = R.decisions(v, self.ind, 30, 300)
        part = R.decisions(v, self.ind, 200, 300)
        first = part[0][0]
        # в начале выборки — только монеты с пробоем на закрытии дня 199, без унаследованных позиций
        hh, C = self.ind.hh(20), self.p.C
        for j in first:
            self.assertGreater(C[199, j], hh[199, j])
            self.assertIn(j, self.ind.universe[199])
        self.assertLessEqual(len(first), R.MAX_POS)
        self.assertEqual(len(full), 271)

    def test_weekly_methods_trade_only_on_monday(self):
        a, b = 100, 419
        wd = self.p.weekday
        for v in ALL:
            if v["method"] not in ("M1", "M5", "B1"):
                continue
            dec = R.decisions(v, self.ind, a, b)
            for i, x in enumerate(dec):
                if x is not None:
                    self.assertEqual(int(wd[a + i]), 0, v["code"])
                    self.assertEqual(int(wd[a + i - 1]), 6)


class Methods(unittest.TestCase):
    def setUp(self):
        self.p = panel(synth())
        self.ind = R.Ind(self.p, np.ones(len(self.p.cols), bool))

    def test_m2_selects_above_ema_cap10_by_28d(self):
        v = {"code": "M2_N20", "method": "M2", "N": 20}
        dec = R.Decider(v, self.ind)
        e, r28, C = self.ind.ema(20), self.ind.ret(28), self.p.C
        for t in (100, 200, 300):
            w, mode = dec(t)
            U = self.ind.universe[t]
            above = [j for j in U if not np.isnan(e[t, j]) and C[t, j] > e[t, j]]
            self.assertEqual(mode, "set")
            if len(above) <= 10:
                self.assertEqual(sorted(w), sorted(int(j) for j in above))
            else:
                want = sorted(above, key=lambda j: (-(r28[t, j] if not np.isnan(r28[t, j]) else -np.inf), j))[:10]
                self.assertEqual(sorted(w), sorted(int(j) for j in want))
            if w:
                self.assertAlmostEqual(sum(w.values()), 1.0)

    def test_m4_lowest_return(self):
        v = {"code": "M4_L3_k5", "method": "M4", "L": 3, "k": 5}
        dec = R.Decider(v, self.ind)
        r = self.ind.ret(3)
        t = 250
        w, _ = dec(t)
        U = [j for j in self.ind.universe[t] if not np.isnan(r[t, j])]
        want = sorted(U, key=lambda j: (r[t, j], j))[:5]
        self.assertEqual(sorted(w), sorted(int(j) for j in want))

    def test_m1_filter_and_top_k(self):
        dec = R.Decider({"code": "x", "method": "M1", "L": 28, "k": 5, "filter": True}, self.ind)
        e, C, btc = self.ind.ema(100), self.p.C, self.p.col_index["BTCUSDT"]
        mom = self.ind.mom_skip(28)
        sundays = [t for t in range(120, 400) if self.p.weekday[t] == 6]
        for t in sundays:
            w, mode = dec(t)
            self.assertEqual(mode, "rebalance")
            if C[t, btc] > e[t, btc]:
                U = [j for j in self.ind.universe[t] if not np.isnan(mom[t, j])]
                want = sorted(U, key=lambda j: (-mom[t, j], j))[:5]
                self.assertEqual(sorted(w), sorted(int(j) for j in want))
            else:
                self.assertEqual(w, {})
        self.assertIsNone(dec(sundays[0] + 1))

    def test_m3_entry_exit(self):
        T = 200
        raw = {}
        rng = np.random.default_rng(3)
        for k in range(25):                                # постоянная цена: пробоев нет, слоты свободны
            px = np.full(T, 50.0 + k)
            raw[f"Z{k:02d}USDT"] = [[R.START_MS + i * DAY, px[i], px[i] * 1.001, px[i] * 0.999, px[i],
                                     1e6 * (1 + rng.random())] for i in range(T)]
        up = np.r_[np.full(60, 100.0), np.linspace(100, 160, 40), np.linspace(160, 100, 100)]
        raw["BTCUSDT"] = [[R.START_MS + i * DAY, up[i], up[i] * 1.001, up[i] * 0.999, up[i], 1e9] for i in range(T)]
        p = R.build_panel(raw, None, R.START_MS, R.START_MS + T * DAY)
        ind = R.Ind(p, np.ones(len(p.cols), bool))
        dec = R.Decider({"code": "M3_N20", "method": "M3", "N": 20}, ind)
        btc = p.col_index["BTCUSDT"]
        held = []
        for t in range(T):
            w, _ = dec(t)
            held.append(btc in w)
        self.assertFalse(any(held[:60]))
        self.assertTrue(held[61])                          # пробой максимума 20 дней на росте
        first_exit = next(t for t in range(100, T) if not held[t])
        self.assertTrue(p.C[first_exit, btc] < np.min(p.L[first_exit - 10:first_exit, btc]))
        self.assertTrue(all(held[61:first_exit]))

    def test_m5_btc_eth_half(self):
        dec = R.Decider({"code": "M5_L28", "method": "M5", "L": 28}, self.ind)
        r = self.ind.ret(28)
        for t in [t for t in range(60, 400) if self.p.weekday[t] == 6][:10]:
            w, _ = dec(t)
            for name in ("BTCUSDT", "ETHUSDT"):
                j = self.p.col_index[name]
                self.assertEqual(w.get(j, 0.0), 0.5 if r[t, j] > 0 else 0.0)

    def test_variants_grid(self):
        v = R.variants()
        self.assertEqual(len(v), 24)
        self.assertEqual(sum(x["method"] == "M1" for x in v), 12)
        self.assertEqual([sum(x["method"] == m for x in v) for m in ("M2", "M3", "M4", "M5")], [3, 2, 4, 3])
        self.assertEqual(len({x["code"] for x in v}), 24)


class Exclusions(unittest.TestCase):
    def test_rules(self):
        bases = {"BTC", "ETH", "BNB", "XRP", "J", "JUP", "SYRUP", "SUPER", "EOS", "LINK", "1INCH"}
        ex = lambda b: R.exclusion(b, bases)  # noqa: E731
        for b in ("USDC", "FDUSD", "TUSD", "BUSD", "DAI", "USDP", "EUR", "AEUR", "USDE", "PAX", "UST", "U"):
            self.assertEqual(ex(b), "stable_fiat", b)
        for b in ("BTCUP", "BTCDOWN", "ETHBULL", "ETHBEAR", "BNBUP", "EOSBEAR", "BULL", "BEAR", "LINKDOWN",
                  "1INCHUP"):
            self.assertEqual(ex(b), "leveraged", b)
        for b in ("WBTC", "WBETH", "BETH", "BNSOL"):
            self.assertEqual(ex(b), "wrapped", b)
        self.assertEqual(ex("PAXG"), "gold")
        for b in ("BTC", "ETH", "JUP", "SYRUP", "SUPER", "WNXM", "LUNA", "XRP"):
            self.assertIsNone(ex(b), b)
        self.assertEqual(R.exclusion("NVDAB", bases, frozenset({"NVDAB"})), "tokenized_equity")

    def test_tokenized_equity_rule(self):
        d = R._ms("2026-07-01")
        raw = {"NVDABUSDT": [[d, 1, 1, 1, 1, 1]], "BNBUSDT": [[R.START_MS, 1, 1, 1, 1, 1]],
               "USDEBUSDT": [[d, 1, 1, 1, 1, 1]], "BBUSDT": [[R._ms("2024-05-13"), 1, 1, 1, 1, 1]]}
        meta = {"NVDABUSDT": ("NVDAB", "TRADING"), "BNBUSDT": ("BNB", "TRADING"), "USDEBUSDT": ("USDEB", "TRADING"),
                "BBUSDT": ("BB", "TRADING")}
        self.assertEqual(R.tokenized_equity(raw, meta), frozenset({"NVDAB"}))

    def test_gemini_list(self):
        self.assertEqual(len(R.GEMINI_COINS), 71)
        self.assertEqual(len(set(R.GEMINI_COINS)), 71)


class Statistics(unittest.TestCase):
    def test_max_drawdown(self):
        self.assertAlmostEqual(R.max_dd(np.array([1.1, 0.88, 1.0, 1.21, 0.605])), -0.5)
        self.assertAlmostEqual(R.max_dd(np.array([0.9, 0.95])), -0.1)       # от начального капитала 1

    def test_sharpe_zero_variance(self):
        self.assertEqual(R.sharpe_d(np.zeros(100)), 0.0)

    def test_expected_max_sharpe(self):
        self.assertAlmostEqual(R.expected_max_sr(1.0, 24), 1.98, delta=0.01)
        # близко к среднему максимуму 24 нормальных величин (≈ 1,95)
        rng = np.random.default_rng(0)
        mc = rng.standard_normal((20000, 24)).max(axis=1).mean()
        self.assertAlmostEqual(R.expected_max_sr(1.0, 24), mc, delta=0.06)
        self.assertEqual(R.expected_max_sr(0.0, 24), 0.0)

    def test_psr_properties(self):
        self.assertAlmostEqual(R.psr(0.05, 0.05, 1000, 0.0, 3.0), 0.5)
        want = R._ND.cdf(0.05 * math.sqrt(1000) / math.sqrt(1 + 0.5 * 0.0025))
        self.assertAlmostEqual(R.psr(0.05, 0.0, 1001, 0.0, 3.0), want)
        self.assertGreater(R.psr(0.05, 0.0, 2000, 0.0, 3.0), R.psr(0.05, 0.0, 500, 0.0, 3.0))
        self.assertLess(R.psr(0.05, 0.0, 1000, -1.0, 10.0), R.psr(0.05, 0.0, 1000, 0.0, 3.0))

    def test_deflated_sharpe_penalises_selection(self):
        rng = np.random.default_rng(1)
        series = {f"v{i}": rng.normal(0.0, 0.02, 1000) for i in range(24)}
        d = R.deflated_sharpe(series, 24)
        best = max(d, key=lambda k: d[k]["sr_daily"])
        self.assertGreater(d[best]["psr0"], d[best]["dsr"])
        self.assertLess(d[best]["dsr"], 0.9)               # лучший из 24 случайных не проходит порог

    def test_block_bootstrap(self):
        b = R.block_bootstrap(np.full(300, 0.001))
        self.assertAlmostEqual(b["lo"], 0.001)
        self.assertAlmostEqual(b["hi"], 0.001)
        x = np.random.default_rng(2).normal(0.0, 0.01, 800)
        b1, b2 = R.block_bootstrap(x), R.block_bootstrap(x)
        self.assertEqual(b1, b2)                           # воспроизводимо (фиксированное зерно)
        self.assertLess(b1["lo"], b1["mean"])
        self.assertGreater(b1["hi"], b1["mean"])


if __name__ == "__main__":
    unittest.main()
