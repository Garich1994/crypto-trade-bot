"""Исследовательский контур MT5: причинность признаков, издержки, свопы, профили капитала, протокол."""
from __future__ import annotations

import calendar
import json
import tempfile
import unittest
from pathlib import Path

import numpy as np

from brokers.mt5.history import MT5History
from brokers.mt5.research import families as FAM
from brokers.mt5.research import features as F
from brokers.mt5.research import portfolio as P
from brokers.mt5.research import protocol as PR
from brokers.mt5.research.costs import FX, STRESS, SymbolCosts
from brokers.mt5.research.pipeline import Journal
from brokers.mt5.research.report import markdown
from brokers.mt5.research.simulator import simulate
from strategy_lab.registry import Registry

ts = lambda *a: calendar.timegm(a + (0,) * (6 - len(a)))  # noqa: E731
SPEC = {"name": "EURUSD", "point": 1e-05, "trade_contract_size": 100000.0, "currency_profit": "USD",
        "volume_min": 0.01, "volume_step": 0.01, "volume_max": 500.0, "swap_mode": 1, "swap_long": -0.7,
        "swap_short": -1.0, "swap_rollover3days": 3, "spread": 3, "server": "MetaQuotes-Demo", "tradable": True,
        "trade_mode_label": "full"}


def walk(n, seed=1, start=None, step=3600, sigma=0.0015, weekdays_only=True):
    rng = np.random.default_rng(seed)
    t0 = start or ts(2015, 1, 5)
    rows, t, p = [], t0, 1.10
    while len(rows) < n:
        if not weekdays_only or (t // 86400 + 3) % 7 < 5:
            o = p
            c = o * float(np.exp(rng.normal(0, sigma)))
            h = max(o, c) * (1 + abs(rng.normal(0, sigma / 2)))
            lo = min(o, c) * (1 - abs(rng.normal(0, sigma / 2)))
            rows.append({"open_time_ms": t * 1000, "open": o, "high": h, "low": lo, "close": c, "tick_volume": 1,
                         "spread_points": 3, "real_volume": 0, "closed": True, "tz_uncertain": False})
            p = c
        t += step
    return rows


class Causality(unittest.TestCase):
    def test_features_and_rules_do_not_look_ahead(self):
        b = F.from_rows("EURUSD", "1h", walk(1500, seed=3))
        cut = 1200
        for name, (fam, fn) in FAM.FAMILIES.items():
            p = {k: v[0] for k, v in fam.grid.items()}
            lf, sf = fn(b, p)
            lc, sc = fn(b.cut(cut), p)
            np.testing.assert_array_equal(lf[:cut], lc, err_msg=name)
            np.testing.assert_array_equal(sf[:cut], sc, err_msg=name)
        for fn in (lambda x: F.atr(x), lambda x: F.rsi(x, 2), lambda x: F.efficiency(x, 50),
                   lambda x: F.swings(x, 3)[0], lambda x: F.daily_close_ema(x, 20)[0]):
            np.testing.assert_allclose(fn(b)[:cut], fn(b.cut(cut)), equal_nan=True)


class NewFamilies(unittest.TestCase):
    """Scalping M5 и Correlation: часы, сосед, причинность, ограничение таймфреймов."""

    def test_scalping_only_in_liquid_hours(self):
        b = F.from_rows("EURUSD", "5m", walk(6000, seed=5, step=300, sigma=0.0008))
        for hours, (lo_h, hi_h) in (("london", (7, 16)), ("overlap", (12, 16))):
            lo, sh = FAM.scalping_m5(b, {"level": 20, "hours": hours})
            hr = (b.t // 3600) % 24
            fired = lo | sh
            self.assertTrue(fired.any(), hours)
            self.assertTrue(np.all((hr[fired] >= lo_h) & (hr[fired] < hi_h)), hours)
        self.assertEqual(FAM.FAMILIES["scalping_m5"][0].tfs, ("5m",))

    def _pair(self, n=1500, cut=None):
        rng = np.random.default_rng(11)
        common = np.cumsum(rng.normal(0, 0.002, n))
        a = 1.10 * np.exp(common + np.cumsum(rng.normal(0, 0.0005, n)))
        g = 1.25 * np.exp(common + np.cumsum(rng.normal(0, 0.0005, n)))
        a[1300:1306] *= np.exp(-np.linspace(0.002, 0.012, 6))           # EURUSD отстаёт от GBPUSD вниз
        rows = lambda px: [{"open_time_ms": (ts(2020, 1, 6) + i * 3600) * 1000, "open": p, "high": p * 1.0005,  # noqa: E731
                            "low": p * 0.9995, "close": p, "spread_points": 2} for i, p in enumerate(px)]
        ea, ga = F.from_rows("EURUSD", "1h", rows(a)), F.from_rows("GBPUSD", "1h", rows(g))
        if cut:
            ea, ga = ea.cut(cut), ga.cut(cut)
        uni = {"EURUSD": ea, "GBPUSD": ga}
        ea.cache["universe"] = uni
        ga.cache["universe"] = uni
        return ea, ga

    def test_correlation_laggard_long_and_no_peer_no_signal(self):
        ea, _ = self._pair()
        lo, sh = FAM.correlation_divergence(ea, {"n": 5, "z_in": 1.5, "corr": 0.6})
        self.assertTrue(lo[1300:1310].any())                            # отставший — в сторону соседа (вверх)
        solo = F.from_rows("USDJPY", "1h", walk(1500, seed=2))
        lo2, sh2 = FAM.correlation_divergence(solo, {"n": 5, "z_in": 1.5, "corr": 0.6})
        self.assertFalse(lo2.any() or sh2.any())                        # нет соседа — нет условий

    def test_correlation_is_causal(self):
        full, _ = self._pair()
        part, _ = self._pair(cut=1250)
        p = {"n": 5, "z_in": 1.5, "corr": 0.6}
        lf, sf = FAM.correlation_divergence(full, p)
        lc, sc = FAM.correlation_divergence(part, p)
        np.testing.assert_array_equal(lf[:1250], lc)
        np.testing.assert_array_equal(sf[:1250], sc)


def bars_from(prices, spread=2, start=ts(2026, 3, 2)):
    rows = [{"open_time_ms": (start + i * 3600) * 1000, "open": o, "high": h, "low": lo, "close": c,
             "spread_points": spread} for i, (o, h, lo, c) in enumerate(prices)]
    return F.from_rows("EURUSD", "1h", rows)


class Simulator(unittest.TestCase):
    def setUp(self):
        self.prices = [(1.1000, 1.1010, 1.0990, 1.1000)] * 30 + [(1.1000, 1.1005, 1.0995, 1.1000)] + \
                      [(1.1000, 1.1100, 1.0900, 1.1000)] + [(1.1000, 1.1001, 1.0999, 1.1000)] * 5

    def test_long_enters_at_next_open_plus_spread_and_both_touched_is_stop(self):
        b = bars_from(self.prices)
        c = SymbolCosts(SPEC, b.spread)
        c.slip = 0.0
        lo = np.zeros(len(b), bool)
        lo[30] = True
        tr = simulate(b, lo, np.zeros(len(b), bool), c, stop_atr=1.0, rr=1.5, max_bars=10)
        self.assertEqual(len(tr), 1)
        t = tr[0]
        self.assertEqual(t.entry_i, 31)
        self.assertAlmostEqual(t.entry_px, 1.1000 + 2e-05, places=9)   # ask = bid-открытие + спред 2 пункта
        self.assertEqual(t.reason, "stop")                               # бар 31 задел и стоп, и цель
        self.assertAlmostEqual(t.r, -1.0, places=6)                      # спред уже в цене входа: стоп = ровно −1R

    def test_short_closes_at_ask(self):
        b = bars_from(self.prices)
        c = SymbolCosts(SPEC, b.spread)
        c.slip = 0.0
        sh = np.zeros(len(b), bool)
        sh[31] = True
        tr = simulate(b, np.zeros(len(b), bool), sh, c, stop_atr=50.0, rr=1.5, max_bars=3)
        t = tr[0]
        self.assertEqual(t.reason, "time")
        self.assertAlmostEqual(t.exit_px, 1.1000 + c.spread_pts[34] * 1e-05, places=9)
        self.assertLess(t.gross_usd, 0)                                  # без движения шорт теряет спред

    def test_stress_costs_are_worse(self):
        b = F.from_rows("EURUSD", "1h", walk(3000, seed=5))
        lo, sh = FAM.donchian_breakout(b, {"n": 20})
        base = simulate(b, lo, sh, SymbolCosts(SPEC, b.spread), stop_atr=1.5, rr=1.5, max_bars=48)
        st = simulate(b, lo, sh, SymbolCosts(SPEC, b.spread, STRESS), stop_atr=1.5, rr=1.5, max_bars=48)
        self.assertGreater(len(base), 10)
        self.assertLess(sum(t.pnl_usd for t in st), sum(t.pnl_usd for t in base))


class Swaps(unittest.TestCase):
    def test_triple_wednesday_and_no_weekend(self):
        c = SymbolCosts(SPEC, np.array([3.0]))
        # пн 12:00 UTC → следующий пн 12:00 UTC: 5 полуночей пн–пт, среда тройная → 7
        self.assertEqual(c.rollovers(ts(2026, 3, 2, 12), ts(2026, 3, 9, 12)), 7)
        self.assertEqual(c.rollovers(ts(2026, 3, 4, 12), ts(2026, 3, 5, 12)), 3)      # ночь на четверг
        self.assertEqual(c.rollovers(ts(2026, 3, 7, 12), ts(2026, 3, 8, 12)), 0)      # выходные
        self.assertAlmostEqual(c.swap_per_lot_usd(1, ts(2026, 3, 4, 12), ts(2026, 3, 5, 12)), -0.7 * 3, places=6)

    def test_profit_currency_conversion(self):
        fx = FX({"USDJPY": (np.array([ts(2026, 1, 1)]), np.array([150.0]))})
        c = SymbolCosts({**SPEC, "name": "USDJPY", "currency_profit": "JPY", "point": 0.001}, np.array([5.0]), fx=fx)
        self.assertAlmostEqual(c.usd(1500.0, ts(2026, 2, 1)), 10.0)
        self.assertTrue(c.convertible())
        self.assertFalse(SymbolCosts({**SPEC, "currency_profit": "SEK"}, np.array([5.0])).convertible())


class Profiles(unittest.TestCase):
    def trade(self, **kw):
        d = {"symbol": "EURUSD", "entry_t": ts(2026, 3, 2, 10), "exit_t": ts(2026, 3, 2, 14), "risk_usd": 300.0,
             "pnl_usd": -300.0, "notional_usd": 110000.0, "mae_usd": 300.0}
        d.update(kw)
        return d

    def test_owner_caps_block_min_lot_above_1000_notional(self):
        m = P.run([self.trade()], {"EURUSD": SPEC}, P.PROFILES["owner_caps"])
        self.assertEqual(m["trades"], 0)
        self.assertEqual(m["skipped"], {"min_lot": 1})
        m = P.run([self.trade(notional_usd=60000.0)], {"EURUSD": SPEC}, P.PROFILES["owner_caps"])
        self.assertEqual(m["trades"], 1)                   # 0.01 лота = $600 ≤ $1000

    def test_daily_risk_budget_and_lot_step(self):
        lots, why = P.size(self.trade(), SPEC, P.PROFILES["conservative"], 25.0)
        self.assertEqual((lots, why), (0.08, None))        # 25/300 = 0.083 → вниз до шага 0.01
        tr = [self.trade(symbol=s, entry_t=ts(2026, 3, 2, 10 + i), exit_t=ts(2026, 3, 2, 11 + i))
              for i, s in enumerate(["EURUSD", "GBPUSD", "AUDUSD", "NZDUSD", "USDCAD", "XAUUSD"])]
        specs = {t["symbol"]: SPEC for t in tr}
        m = P.run(tr, specs, P.PROFILES["conservative"])  # дневной лимит 1 % = $100, риск 0.25 % = $25
        self.assertLessEqual(-m["net_profit"], 100.0 + 1e-6)
        self.assertLess(m["trades"], 6)                    # остаток дневного бюджета не даёт открыть все
        self.assertTrue(set(m["skipped"]) & {"risk_budget", "min_lot"})


def make_hist(n=9000, symbols=("EURUSD", "GBPUSD"), tf="4h"):
    rows = {s: walk(n, seed=i + 11, step=4 * 3600) for i, s in enumerate(symbols)}
    last = max(r[-1]["open_time_ms"] for r in rows.values()) // 1000
    h = MT5History(":memory:", clock=lambda: last + 10 * 86400)
    for s in symbols:
        h.save_spec({**SPEC, "name": s})
        h.write(s, tf, rows[s])
    return h


class Protocol(unittest.TestCase):
    def test_random_walk_is_not_confirmed_and_oos_is_single_use(self):
        h = make_hist()
        with tempfile.TemporaryDirectory() as d:
            reg = Registry(Path(d) / "lab.db")
            data = PR.Data(h, "4h", ["EURUSD", "GBPUSD", "XXXUSD"], fx=FX({}))
            self.assertIn("XXXUSD", data.excluded)
            j = Journal()
            res = [PR.study(reg, data, "donchian_breakout", j), PR.study(reg, data, "mean_reversion_rsi", j)]
            res = PR.finalize(reg, res, j)
            self.assertFalse(any(r.get("status") == "confirmed_oos" for r in res))   # на случайном блуждании
            for r in res:
                self.assertIn(r["status"], ("rejected_in_sample", "not_confirmed", "insufficient_sample"))
            tested = [r for r in res if r.get("oos")]
            for r in tested:
                self.assertIn("owner_caps", r["profiles"])
                self.assertIn("random_control", r)
                h_ = reg.hypothesis(r["hypothesis_id"])
                self.assertEqual(h_["status"], r["status"])
            # повторное исследование того же семейства: OOS уже использован → новая гипотеза не создаётся
            if tested:
                again = PR.study(reg, data, tested[0]["family"], Journal())
                self.assertEqual(again["decision"], "oos_reused")
            self.assertTrue(all(x["kind"] == "program" for x in j.to_list()))
            text = markdown({"generated_at": "t", "source": PR.SOURCE, "methodology": PR.METHODOLOGY,
                             "code_hash": "x", "datasets": {"4h": {"symbols": ["EURUSD"], "dev": None, "oos": None,
                                                                   "excluded": {}}},
                             "agents_note": "program", "journal": j.to_list(), "results": res})
            for w in ("покупай", "продавай", "входи", "сигнал"):
                self.assertNotIn(w, text.lower())
            json.dumps(res, default=str)

    def test_used_oos_period_blocks_new_hypothesis(self):
        h = make_hist(n=4000)
        with tempfile.TemporaryDirectory() as d:
            reg = Registry(Path(d) / "lab.db")
            data = PR.Data(h, "4h", ["EURUSD", "GBPUSD"], fx=FX({}))
            reg.record_usage(source=PR.SOURCE, market=PR.MARKET, symbol="EURUSD", tf="4h", segment="oos",
                             start_ms=data.oos_start * 1000, end_ms=(data.end + 1) * 1000,
                             note="momentum|4h")
            r = PR.study(reg, data, "momentum", Journal())
            self.assertEqual(r["decision"], "oos_reused")
            self.assertEqual(reg.hypotheses(), [])
            r2 = PR.study(reg, data, "trend_ema", Journal())             # другое семейство — не затронуто
            self.assertNotEqual(r2.get("decision"), "oos_reused")

    def test_mt5_2_independence_overfit_and_global_block(self):
        h = make_hist(n=4000)
        with tempfile.TemporaryDirectory() as d:
            reg = Registry(Path(d) / "lab.db")
            data = PR.Data(h, "4h", ["EURUSD", "GBPUSD"], fx=FX({}))
            reg.record_usage(source=PR.SOURCE, market=PR.MARKET, symbol="EURUSD", tf="1h", segment="oos",
                             start_ms=data.oos_start * 1000, end_ms=(data.end + 1) * 1000,
                             study_id="st_x", hypothesis_id="hy_other", note="trend_ema|1h")
            r = PR.study(reg, data, "donchian_breakout", Journal())
            self.assertEqual(r["oos_independence"]["class"], "shared_holdout")   # другое семейство/ТФ видело окно
            self.assertEqual(r["oos_independence"]["prior_oos_tests_on_window"], 1)
            ov = r["overfit"]
            self.assertIn("cscv", ov)
            self.assertEqual(ov["n_configs"], len(FAM.combos(FAM.FAMILIES["donchian_breakout"][0])))
            self.assertIn("cpcv", ov)
            st_ = reg.study(r["study_id"])
            self.assertEqual(st_["methodology_version"], "mt5-2")
            self.assertTrue(all(len(x["sha256"]) == 24 for x in st_["datasets"]))
            self.assertIn("git_commit", st_["config"])
        # глобальная поправка блокирует подтверждение
        res = {"oos": {"trades": 200, "expectancy_r": 0.3, "profit_factor": 1.6}, "in_sample": {"expectancy_r": 0.3}}
        flags = PR.skeptic(res, 0.001, 0.2)
        self.assertIn(("not_significant_global", "block"), [(f["code"], f["severity"]) for f in flags])
        self.assertNotIn("not_significant_global", [f["code"] for f in PR.skeptic(res, 0.001, 0.01)])

    def test_dataset_hash_is_reproducible(self):
        b = F.from_rows("EURUSD", "1h", walk(400, seed=3))
        b2 = F.from_rows("EURUSD", "1h", walk(400, seed=3))
        self.assertEqual(PR.data_sha(b), PR.data_sha(b2))
        b2.c[10] += 1e-5
        self.assertNotEqual(PR.data_sha(b), PR.data_sha(b2))

    def test_journal_rejects_unknown_role(self):
        with self.assertRaises(KeyError):
            Journal().add("trading.super_agent", "x")


if __name__ == "__main__":
    unittest.main()


class ForwardAndSummary(unittest.TestCase):
    def test_forward_registers_in_future_and_counts_only_new_bars(self):
        from brokers.mt5.research.forward import ForwardError, ForwardJournal
        h = make_hist(n=3000, symbols=("EURUSD",))
        last = h.span("EURUSD", "4h")[1] // 1000
        with tempfile.TemporaryDirectory() as d:
            now = [last - 200 * 4 * 3600 + 5]
            fj = ForwardJournal(Path(d) / "fw.db", clock=lambda: now[0])
            hyp = {"hypothesis_id": "hy_1", "status": "confirmed_oos", "strategy": "donchian_breakout",
                   "params": {"n": 20, "stop_atr": 1.5, "rr": 1.5}, "code_hash": PR.code_hash()}
            with self.assertRaises(ForwardError):
                fj.register({**hyp, "status": "not_confirmed"}, {"source": PR.SOURCE, "tf": "4h", "symbols": ["EURUSD"]})
            reg = fj.register(hyp, {"source": PR.SOURCE, "tf": "4h", "symbols": ["EURUSD"]})
            self.assertGreater(reg["start_t"], now[0])                    # начало строго в будущем
            self.assertEqual(reg["start_t"] % (4 * 3600), 0)
            with self.assertRaises(ForwardError):
                fj.register(hyp, {"source": PR.SOURCE, "tf": "4h", "symbols": ["EURUSD"]})
            now[0] = last + 4 * 3600
            ev = fj.evaluate(h, fx=FX({}))[0]
            self.assertEqual(ev["status"], "observing")                   # 90 дней не прошли
            self.assertLess(ev["days"], 90)
            ev2 = fj.evaluate(h, fx=FX({}))[0]
            self.assertEqual(ev["trades"], ev2["trades"])                 # пересчёт воспроизводим

    def test_summary_has_no_prices_or_login(self):
        from brokers.mt5.research import summary
        rep = {"generated_at": "t", "results": [{"family": "x", "status": "not_confirmed", "label": "Breakout",
               "tf": "1h", "oos": {"trades": 40, "expectancy_r": -0.1}, "passive": {"buy_and_hold_by_symbol": {"A": 1}},
               "skeptic": [{"severity": "block", "detail": "плохо"}],
               "profiles": {"standard": {"label": "S", "net_profit": -5.0, "trades": 3, "offered": 3}}}]}
        s = summary.build(rep, {"mode": "observe", "account": {"login": 123, "balance": 1}}, [],
                          {"status": "connected_demo", "login": 5551986})
        txt = json.dumps(s, ensure_ascii=False)
        for k in ('"login"', '"bid"', '"ask"', '"price"', "buy_and_hold_by_symbol", "5551986"):
            self.assertNotIn(k, txt)
        self.assertEqual(s["results"][0]["reasons"], ["плохо"])
        c3 = summary.counts_3d(s)
        # отдел не запускался: число заявок неизвестно — None («нет данных»), а не ноль
        self.assertIsNone(c3["external_orders"])
        self.assertIsNone(c3["desk"]["trades"]["experimental"])
        self.assertIsNone(c3["desk"]["admitted"])
        self.assertEqual(c3["connection"], "connected_demo")
        self.assertNotIn("5551986", json.dumps(c3))
        self.assertEqual(summary.counts_3d(None), {"status": "not_connected"})

    def test_summary_carries_trials_and_known_combos_without_registry_path(self):
        from brokers.mt5.research import summary
        rep = {"generated_at": "t", "methodology": "mt5-2", "registry": "C:\\private\\strategy_lab_mt5.db",
               "trials": {"studies": 75, "total_trials_lower_bound": 976},
               "skipped_known": [{"key": "momentum|1d", "prior": 1, "last": "rejected_in_sample", "extra": "x"}],
               "results": []}
        s = summary.build(rep)
        self.assertEqual(s["methodology"], "mt5-2")
        self.assertEqual(s["trials"]["total_trials_lower_bound"], 976)
        self.assertEqual(s["skipped_known"], [{"key": "momentum|1d", "prior": 1, "last": "rejected_in_sample"}])
        self.assertNotIn("strategy_lab_mt5.db", json.dumps(s, ensure_ascii=False))   # локальный путь реестра не уходит
        self.assertIsNone(summary.build(None)["trials"])                                # нет отчёта — нет данных, не ноль

    def test_exec_test_refuses_without_fresh_owner_decision(self):
        import datetime as dt
        import importlib.util
        spec = importlib.util.spec_from_file_location("et", Path(__file__).resolve().parent.parent / "scripts" /
                                                      "mt5_exec_test.py")
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
        today = dt.date(2026, 12, 8)
        self.assertIsNotNone(m.approval_ok({}, today))
        self.assertIsNotNone(m.approval_ok({"MT5_EXEC_TEST_APPROVED": "2026-11-01", "MT5_DEMO_ALLOWED_LOGIN": "1"}, today))
        self.assertIsNotNone(m.approval_ok({"MT5_EXEC_TEST_APPROVED": "2026-12-08"}, today))
        self.assertIsNone(m.approval_ok({"MT5_EXEC_TEST_APPROVED": "2026-12-07", "MT5_DEMO_ALLOWED_LOGIN": "986"}, today))


class NoOOSMode(unittest.TestCase):
    def test_code_check_mode_never_opens_final_sample(self):
        h = make_hist(n=4000)
        with tempfile.TemporaryDirectory() as d:
            reg = Registry(Path(d) / "lab.db")
            data = PR.Data(h, "4h", ["EURUSD", "GBPUSD"], fx=FX({}))
            for fam in ("donchian_breakout", "trend_ema", "mean_reversion_rsi"):
                r = PR.study(reg, data, fam, Journal(), allow_oos=False)
                self.assertNotIn("oos", r)
            self.assertEqual(reg.usage(source=PR.SOURCE), [])               # период OOS не тронут
            self.assertEqual(reg.global_family_size(), 0)


class TimeframeSelection(unittest.TestCase):
    def test_tf_allowed(self):
        f = lambda n: PR._family(n)  # noqa: E731
        self.assertTrue(PR.tf_allowed(f("scalping_m5"), "5m"))
        self.assertFalse(PR.tf_allowed(f("scalping_m5"), "1h"))
        self.assertFalse(PR.tf_allowed(f("trend_ema"), "5m"))
        self.assertTrue(PR.tf_allowed(f("trend_ema"), "1d"))
        for tf in ("15m", "30m"):                                        # внутридневные — для общих семейств
            self.assertTrue(PR.tf_allowed(f("trend_ema"), tf))
            self.assertTrue(PR.tf_allowed(f("volatility_breakout"), tf))
        self.assertFalse(PR.tf_allowed(f("stat_arb_pairs"), "15m"))      # пары — только 1h/4h/1d
        self.assertTrue(PR.tf_allowed(f("session_orb"), "15m"))
        self.assertFalse(PR.tf_allowed(f("session_orb"), "1d"))
        self.assertTrue(PR.tf_allowed(f("stat_arb_pairs"), "4h"))
        self.assertFalse(PR.tf_allowed(f("correlation_divergence"), "5m"))
