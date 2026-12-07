"""Strategy Laboratory, Phase 04.1: методология v2, журнал периодов, жизненный цикл, скептик, очередь, доступ."""
from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest
from unittest import mock

import numpy as np

from market_data import source_policy
from market_data.history import HistoryStore
from strategy_lab import Costs, Registry, RegistryError, run_study, simulate
from strategy_lab import benchmarks, skeptic
from strategy_lab import stats as st
from strategy_lab import strategies as sx
from strategy_lab.jobs import JobQueue, QueueError
from strategy_lab.simulator import decomposition
from tests.test_strategy_lab import STEP, T0, bars, walk

P = {"stop_atr": 1.0, "rr": 2.0, "max_bars": 5}


def one(rows, costs, setup_at=0, params=None, **kw):
    f = bars(rows)
    m = np.zeros(len(rows), bool)
    m[setup_at] = True
    return simulate(f, m, params or P, costs, **kw)


def raw_sql(path, sql):
    con = sqlite3.connect(path)
    try:
        with con:
            con.execute(sql)
    finally:
        con.close()


class MethodologyV2Tests(unittest.TestCase):
    def test_decomposition_sums_to_net(self):
        rows = [(100, 100, 100, 100), (101, 101, 100.5, 101), (101, 101.2, 99.0, 100.2)]
        tr, _ = one(rows, Costs(0.001, 10, 4))
        t = tr[0]
        self.assertEqual(t.reason, "stop")
        self.assertAlmostEqual(t.r_theory + t.r_spread + t.r_slippage + t.r_fee, t.r_net, places=12)
        self.assertAlmostEqual(t.r_theory, -1.0, places=12)       # теория: ровно уровень стопа
        self.assertLess(t.r_spread, 0)
        self.assertLess(t.r_slippage, 0)
        self.assertLess(t.r_fee, 0)
        self.assertEqual(t.r_gross, t.r_theory)                     # v2: gross = без издержек

    def test_take_is_limit_without_exit_spread_or_slippage(self):
        rows = [(100, 100, 100, 100), (101, 101, 100.5, 101), (101, 110, 100.9, 105)]
        tr, _ = one(rows, Costs(0.0, 10, 4))
        t = tr[0]
        self.assertEqual(t.reason, "take")
        self.assertEqual(t.exit, t.take)
        entry_ref = 101.0
        self.assertAlmostEqual(t.r_slippage, -entry_ref * 0.001 / (entry_ref - t.stop))   # только вход
        self.assertAlmostEqual(t.r_spread, -entry_ref * 0.0002 / (entry_ref - t.stop))

    def test_open_trade_closed_at_segment_end(self):
        flat = [(100, 100.4, 99.6, 100)] * 4
        tr, s = one(flat, Costs(0, 0))
        self.assertEqual(s["open_at_end"], 1)
        self.assertEqual((tr[0].reason, tr[0].exit_bar), ("segment_end", 3))
        tr_v1, _ = one(flat, Costs(0, 0), close_at_end=False)       # поведение v1 доступно явно
        self.assertEqual(tr_v1, [])

    def test_exit_time_bounds(self):
        rows = [(100, 100, 100, 100), (101, 101, 100.5, 101), (101, 103.5, 100.5, 103)]
        t = one(rows, Costs(0, 0))[0][0]
        self.assertEqual(t.exit_time_lo, t.exit_time)
        self.assertEqual(t.exit_time_hi - t.exit_time_lo, STEP)

    def test_decomposition_report(self):
        rows = [(100, 100.4, 99.6, 100)] * 12
        f = bars(rows)
        tr, _ = simulate(f, np.ones(12, bool), P, Costs(0.001, 5, 2))
        d = decomposition(tr)
        self.assertAlmostEqual(d["r_theory"] + d["r_spread"] + d["r_slippage"] + d["r_fee"], d["r_net"], places=12)


class PooledStatsTests(unittest.TestCase):
    def test_correlated_coins_have_low_n_eff_and_wider_ci(self):
        rng = np.random.default_rng(1)
        weeks = 60
        common = rng.normal(0.05, 1.0, weeks)
        times, rs, syms = [], [], []
        for s in ("A", "B", "C", "D", "E"):
            for w in range(weeks):
                times.append(w * 7 * 86_400_000 + 1000)
                rs.append(common[w] + rng.normal(0, 0.05))
                syms.append(s)
        pooled = st.calendar_block_summary(times, rs, syms, block_ms=7 * 86_400_000, seed=3, n_boot=800)
        naive = st.summarize(rs, seed=3, n_boot=800)
        self.assertGreater(pooled["mean_pair_corr"], 0.9)
        self.assertLess(pooled["n_eff"], 1.5)
        w_pooled = pooled["ci_expectancy"][1] - pooled["ci_expectancy"][0]
        w_naive = naive["ci_expectancy"][1] - naive["ci_expectancy"][0]
        self.assertGreater(w_pooled, 1.5 * w_naive)                 # независимость монет занижала интервал

    def test_bonferroni_global(self):
        self.assertEqual(st.bonferroni_global(0.01, 30), 0.3)
        self.assertEqual(st.bonferroni_global(0.2, 30), 1.0)
        self.assertIsNone(st.bonferroni_global(None, 3))


class RegistryV2Tests(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.d.name, "lab.db")
        self.reg = Registry(self.path)

    def tearDown(self):
        self.d.cleanup()

    def test_usage_journal_overlap_and_immutable(self):
        self.reg.record_usage(source="binance", market="spot", symbol="btcusdt", tf="1h", segment="oos",
                              start_ms=100, end_ms=200, note="Phase 04")
        self.assertEqual(len(self.reg.overlaps(source="binance", market="spot", symbols=["BTCUSDT"],
                                               start_ms=150, end_ms=300)), 1)
        self.assertEqual(self.reg.overlaps(source="binance", market="spot", symbols=["BTCUSDT"],
                                           start_ms=200, end_ms=300), [])
        self.assertEqual(self.reg.overlaps(source="binance", market="spot", symbols=["ETHUSDT"],
                                           start_ms=0, end_ms=300), [])
        for sql in ("DELETE FROM period_usage", "UPDATE period_usage SET end_ms=1"):
            with self.assertRaises(sqlite3.DatabaseError):
                raw_sql(self.path, sql)

    def test_global_family_includes_external(self):
        self.reg.record_external_tests(12, "Phase 04: 6 стратегий × 1h и 4h")
        self.assertEqual(self.reg.global_family_size(), 12)

    def test_lifecycle_program_cannot_approve_or_grant(self):
        r = self.reg
        r.transition("breakout", "1.0.0", "research", actor="strategy_lab")
        r.transition("breakout", "1.0.0", "backtesting", actor="strategy_lab")
        r.transition("breakout", "1.0.0", "validation", actor="strategy_lab")
        with self.assertRaises(RegistryError):
            r.transition("breakout", "1.0.0", "paper_trading", actor="strategy_lab")
        with self.assertRaises(RegistryError):
            r.transition("breakout", "1.0.0", "approved", actor="owner")         # нельзя перепрыгнуть этапы
        with self.assertRaises(RegistryError):
            r.set_trading_permission("breakout", "1.0.0", "paper", actor="strategy_lab")
        with self.assertRaises(RegistryError):
            r.set_trading_permission("breakout", "1.0.0", "paper", actor="owner")  # статус ещё validation
        with self.assertRaises(RegistryError):
            r.set_trading_permission("breakout", "1.0.0", "live", actor="owner")
        self.assertEqual(r.trading_permission("breakout", "1.0.0"), "none")
        r.transition("breakout", "1.0.0", "paper_trading", actor="owner", reason="ручное решение")
        r.set_trading_permission("breakout", "1.0.0", "paper", actor="owner")
        self.assertEqual(r.trading_permission("breakout", "1.0.0"), "paper")
        log = r.lifecycle_log("breakout")
        self.assertEqual([x["to_status"] for x in log], ["research", "backtesting", "validation", "paper_trading"])
        with self.assertRaises(sqlite3.DatabaseError):
            raw_sql(self.path, "DELETE FROM lifecycle_log")

    def test_negative_results_never_deleted(self):
        sid = self.reg.create_study(title="t", tf="1h", source="binance", market="spot", symbols=["A"],
                                    split={}, config={}, datasets=[], code_version=None, methodology_version="2")
        self.reg.register(sid, "breakout", "1.0.0", "x", {"a": 1}, status="insufficient_is")
        for sql in ("DELETE FROM hypotheses", "DELETE FROM studies"):
            with self.assertRaises(sqlite3.DatabaseError):
                raw_sql(self.path, sql)
        self.assertEqual(self.reg.study(sid)["methodology_version"], "2")


class SkepticTests(unittest.TestCase):
    class T:
        def __init__(self, r, s="AUSDT"):
            self.r_net, self.symbol = r, s

    def review(self, rs, syms=None, **kw):
        trades = [self.T(r, (syms or ["AUSDT"] * len(rs))[i]) for i, r in enumerate(rs)]
        oos = st.summarize(rs, n_boot=0)
        per = {}
        for t in trades:
            per.setdefault(t.symbol, {"trades": 0})
            per[t.symbol]["trades"] += 1
        args = dict(oos=oos, in_sample=None, trades=trades, per_symbol=per, regimes=None, grid_metrics=[],
                    benchmark=None, pooled=None, reuse=[])
        args.update(kw)
        return skeptic.review(**args)

    def codes(self, res):
        return {f["code"] for f in res["flags"]}

    def test_flags(self):
        self.assertIn("insufficient_sample", self.codes(self.review([1.0] * 10)))
        self.assertIn("negative_expectancy", self.codes(self.review([-0.1] * 40)))
        one_big = [-0.2] * 39 + [20.0]
        self.assertIn("single_trade_dependence", self.codes(self.review(one_big)))
        coins = [0.5] * 40 + [-0.3] * 40
        res = self.review(coins, syms=["AUSDT"] * 40 + ["BUSDT"] * 40)
        self.assertIn("single_coin_dependence", self.codes(res))
        ok = self.review([0.3, -0.1] * 60, syms=["AUSDT", "AUSDT", "BUSDT", "BUSDT"] * 30)
        self.assertTrue(ok["passed"], ok)
        reused = self.review([0.3, -0.1] * 60, syms=["AUSDT", "AUSDT", "BUSDT", "BUSDT"] * 30,
                             reuse=[{"study_id": "st_x"}])
        self.assertFalse(reused["passed"])
        self.assertIn("oos_reused", self.codes(reused))

    def test_overfit_and_instability(self):
        res = self.review([0.1, -0.05] * 60, in_sample={"expectancy_r": 0.8},
                          grid_metrics=[{"trades": 50, "expectancy_r": v} for v in (0.8, -0.1, -0.2, -0.3)])
        c = self.codes(res)
        self.assertIn("overfit_degradation", c)
        self.assertIn("parameter_instability", c)


class LabV2Tests(unittest.TestCase):
    N = 4200

    def setUp(self):
        self.d = tempfile.TemporaryDirectory()
        self.store = HistoryStore(os.path.join(self.d.name, "md.db"))
        self.reg = Registry(os.path.join(self.d.name, "lab.db"))

    def tearDown(self):
        self.d.cleanup()

    def study(self, symbols, **kw):
        return run_study(self.store, symbols=symbols, tf="1h", start_ms=T0, end_ms=T0 + self.N * STEP,
                         as_of_ms=T0 + (self.N + 1) * STEP, registry=self.reg, warmup=300, n_boot=200, bus=None,
                         **kw)

    def test_report_has_v2_sections_and_reuse_is_detected(self):
        for i, s in enumerate(("AAAUSDT", "BBBUSDT")):
            self.store.write(walk(self.N, seed=20 + i, sym=s), "test#1")
        r1 = self.study(["AAAUSDT", "BBBUSDT"], strategies=["breakout", "donchian", "atr_expansion"],
                        costs=Costs(0.001, 5, 2))
        self.assertEqual(r1["methodology_version"], "2")
        tested = [r for r in r1["results"] if r.get("oos")]
        self.assertTrue(tested)
        for r in tested:
            o = r["oos"]
            for k in ("pooled", "costs_decomposition", "benchmark", "regimes"):
                self.assertIn(k, o)
            self.assertIn("skeptic", r)
            self.assertEqual(r["trading_permission"], "none")
            self.assertEqual(r["family_size_global"], len(tested))
        self.assertTrue(all(r["lifecycle"] in ("validation", "rejected") for r in r1["results"]))
        # повтор на тех же данных → отложенный период уже «увиден»
        r2 = self.study(["AAAUSDT", "BBBUSDT"], strategies=["breakout", "bollinger_mr"], costs=Costs(0.001, 5, 2))
        self.assertTrue(r2["oos_reuse"])
        self.assertTrue(all(r["verdict"] in ("oos_reused", "insufficient_sample", "insufficient_is")
                            for r in r2["results"]), r2["results"])
        # разведка на использованном периоде не меняет жизненный цикл: новая стратегия остаётся draft,
        # уже исследованная — в прежнем статусе (при любом вердикте разведки)
        before = {r["strategy"]: r["lifecycle"] for r in r1["results"]}
        for r in r2["results"]:
            self.assertEqual(r["lifecycle"], before.get(r["strategy"], "draft"), r["strategy"])
        self.assertGreater(r2["family_size_global"], r1["family_size_global"])

    def test_research_requires_policy(self):
        self.store.write(walk(self.N, seed=30, sym="AAAUSDT"), "test#1")
        with mock.patch.dict(os.environ, {"MDE_POLICY_DENY": "binance:research"}):
            with self.assertRaises(source_policy.PolicyDenied):
                self.study(["AAAUSDT"], strategies=["breakout"])

    def test_benchmarks(self):
        f = bars([(100, 101, 99, 100)] * 3 + [(100, 111, 99, 110)])
        self.assertAlmostEqual(benchmarks.buy_and_hold(f, 0, 4, Costs(0, 0)), 0.10)
        self.assertLess(benchmarks.buy_and_hold(f, 0, 4, Costs(0.001, 5, 2)), 0.10)


class StrategyLibraryTests(unittest.TestCase):
    def test_library_complete_and_documented(self):
        for n in ("breakout", "breakout_trend", "bull_flag", "ma_reclaim", "oversold_bounce", "scanner_score",
                  "ema_trend", "ma_cross", "rsi_mr", "bollinger_mr", "donchian", "sr_breakout", "momentum",
                  "atr_expansion"):
            self.assertIn(n, sx.STRATEGIES)
            self.assertIn(n, sx.FAMILIES)
        self.assertGreaterEqual(min(sx.get("ma_cross").grid["fast"]), 20)   # fast=1 ≡ ma_reclaim — исключено
        for s in sx.STRATEGIES.values():
            self.assertLessEqual(len(s.param_grid()), 40, s.name)            # небольшая сетка: нет бесконечной оптимизации

    def test_donchian_is_subset_of_breakout(self):
        from strategy_lab import features as fx
        f = fx.compute(walk(1500, seed=11), "AAAUSDT", "1h", warmup=300)
        d, b = fx.donchian(f, 20), fx.breakout(f, 20)
        self.assertTrue(np.all(~d | b))
        self.assertLess(d.sum(), b.sum())


class JobQueueTests(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.TemporaryDirectory()
        self.q = JobQueue(os.path.join(self.d.name, "lab.db"))
        self.p = {"symbols": ["BTCUSDT", "ETHUSDT"], "tf": "4h", "start_ms": 1546300800000,
                  "end_ms": 1732924800000, "strategies": ["breakout"]}

    def tearDown(self):
        self.d.cleanup()

    def test_validate_dedup_priority_cancel(self):
        with self.assertRaises(QueueError):
            self.q.submit({**self.p, "tf": "1m"})
        with self.assertRaises(QueueError):
            self.q.submit({**self.p, "symbols": ["BTC/USD"]})
        with self.assertRaises(QueueError):
            self.q.submit({**self.p, "evil": 1})
        with self.assertRaises(QueueError):
            self.q.submit({**self.p, "n_boot": 10 ** 6})
        a = self.q.submit(self.p, priority=1)
        b = self.q.submit({**self.p, "title": "другое название"})
        self.assertTrue(b["deduplicated"])
        self.assertEqual(a["job_id"], b["job_id"])
        c = self.q.submit({**self.p, "tf": "1d"}, priority=5)
        self.assertEqual(self.q.cancel(a["job_id"]), "cancelled")
        with self.assertRaises(QueueError):
            self.q.cancel(a["job_id"])
        self.assertEqual(self.q.get(c["job_id"])["priority"], 5)

    def test_run_next_success_failure_retry_and_history(self):
        a = self.q.submit(self.p)
        b = self.q.submit({**self.p, "tf": "1d"}, priority=3)
        done = self.q.run_next(lambda p, cancel: {"study_id": "st_1", "summary": {"hypotheses": 1,
                                                                                  "confirmed_oos": 0}})
        self.assertEqual((done["job_id"], done["status"]), (b["job_id"], "succeeded"))   # приоритет выше

        def boom(p, cancel):
            raise RuntimeError("нет данных")
        failed = self.q.run_next(boom)
        self.assertEqual((failed["status"], failed["attempts"]), ("failed", 1))
        self.q.retry(a["job_id"])
        failed2 = self.q.run_next(boom)
        self.assertEqual((failed2["status"], failed2["attempts"]), ("failed", 2))
        with self.assertRaises(QueueError):
            self.q.retry(a["job_id"])                                 # попытки исчерпаны
        self.assertEqual(len(self.q.runs(a["job_id"])), 2)
        self.assertIsNone(self.q.run_next(boom))                      # очередь пуста

    def test_limits(self):
        with mock.patch.dict(os.environ, {"LAB_MAX_QUEUED": "1"}):
            self.q.submit(self.p)
            with self.assertRaises(QueueError):
                self.q.submit({**self.p, "tf": "1d"})
        with mock.patch.dict(os.environ, {"LAB_MAX_SYMBOLS": "1"}):
            with self.assertRaises(QueueError):
                self.q.submit({**self.p, "tf": "1h"})


if __name__ == "__main__":
    unittest.main()


from tests.test_http import ADMIN, OWNER, A, HttpBase, W, bearer  # noqa: E402


class LabHttpTests(HttpBase):
    async def asyncSetUp(self):
        self._lab = tempfile.TemporaryDirectory()
        os.environ["LAB_DB_PATH"] = os.path.join(self._lab.name, "lab.db")
        await super().asyncSetUp()

    async def asyncTearDown(self):
        await super().asyncTearDown()
        os.environ.pop("LAB_DB_PATH", None)
        self._lab.cleanup()

    async def test_owner_only(self):
        tu, ta, to = await self.login(A), await self.login(ADMIN), await self.login(OWNER)
        self.client.session.cookie_jar.clear()
        for path in ("/api/lab/overview", "/api/lab/jobs", "/api/lab/studies", "/api/lab/usage"):
            self.assertEqual((await self.client.get(path)).status, 401, path)
            self.assertEqual((await self.client.get(path, headers=bearer(tu))).status, 403, path)
            self.assertEqual((await self.client.get(path, headers=bearer(ta))).status, 403, path)   # админ — нет
            self.assertEqual((await self.client.get(path, headers=bearer(to))).status, 200, path)
        body = {"symbols": ["BTCUSDT"], "tf": "4h", "start_ms": 1546300800000, "end_ms": 1732924800000,
                "strategies": ["breakout"]}
        r = await self.client.post("/api/lab/jobs", json=body, headers=bearer(tu, write=True))
        self.assertEqual(r.status, 403)
        r = await self.client.post("/api/lab/jobs", json=body, headers=bearer(to))          # без CSRF-заголовка
        self.assertEqual(r.status, 403)
        r = await self.client.post("/api/lab/jobs", json={**body, "tf": "1m"}, headers=bearer(to, write=True))
        self.assertEqual(r.status, 400)
        r = await self.client.post("/api/lab/jobs", json=body, headers=bearer(to, write=True))
        self.assertEqual(r.status, 200, await r.text())
        job = (await r.json())["job"]
        ov = await (await self.client.get("/api/lab/overview", headers=bearer(to))).json()
        self.assertFalse(ov["worker_enabled"])
        self.assertTrue(all(s["trading_permission"] == "none" for s in ov["strategies"]))
        r = await self.client.post(f"/api/lab/jobs/{job['job_id']}/cancel", json={}, headers=bearer(to, write=True))
        self.assertEqual((await r.json())["result"], "cancelled")
        page = await self.client.get("/lab")
        self.assertEqual(page.status, 200)
        self.assertIn("Content-Security-Policy", page.headers)
        html = await page.text()
        for word in ("покупай", "продавай", "входи", "сигнал"):
            self.assertNotIn(word, html.lower())
