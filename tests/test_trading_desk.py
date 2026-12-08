"""Торговая команда (workflow trading_research): полная цепочка агентов, повтор без новой регистрации, повтор
задачи после временной ошибки, восстановление после сбоя исполнителя, пустой портфель, исполнение только при
выполнении условий, сверка учёта, отказ не-владельцу. Данные синтетические (без сети, без лицензированных цен)."""
from __future__ import annotations

import asyncio
import math
import os
import shutil
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest import mock

import numpy as np

from tests.helpers import fresh_env  # noqa: F401

from corp import trading_desk as td
from corp.market_desk import MarketDesk
from corp.orchestrator import RetryableError
from corp.runtime import Runtime
from market_data.models import Candle
from strategy_lab.lowfreq import panel_from_candles
from tests.test_market_desk import NOW, OWNER, FakeProvider
from tests.test_private_paper import FakeMarket

DAY = 86_400_000


class SyntheticDaily:
    source = "synthetic_test"

    def __init__(self, drift=0.0005, seed=3):
        self.drift, self.seed, self.calls = drift, seed, 0

    def available(self):
        return True

    def panel(self, owner, start_ms, end_ms):
        self.calls += 1
        rng = np.random.default_rng(self.seed)
        by = {}
        for k, sym in enumerate(("BTCUSDT", "ETHUSDT", "SOLUSDT", "AAAUSDT", "BBBUSDT")):
            p, rows = 100.0 * (k + 1), []
            t0 = start_ms + (500 * DAY if sym == "SOLUSDT" else 0)            # SOL появляется позже
            for t in range(t0, end_ms, DAY):
                r = rng.normal(self.drift, 0.03)
                o, c = p, p * math.exp(r)
                rows.append(Candle("synthetic_test", "spot", sym, "1d", t, o, max(o, c) * 1.01, min(o, c) * 0.99, c,
                                   1e6, 1e6 * c, True))
                p = c
            by[sym] = rows
        return panel_from_candles(by, source="synthetic_test")


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self._env = mock.patch.dict(os.environ, {"OWNER_TELEGRAM_IDS": str(OWNER), "SAFETY_MAX_DATA_AGE_SEC": "60",
                                                 "PRIVATE_PAPER_DB_PATH": os.path.join(self.dir, "paper.db"),
                                                 "LAB_DB_PATH": os.path.join(self.dir, "lab.db")})
        self._env.start()

    def tearDown(self):
        self._env.stop()
        shutil.rmtree(self.dir, ignore_errors=True)

    def rt(self, *, daily=None, paper_factory=None, data_dir=None, clock=None):
        clock = clock or (lambda: NOW)
        desk = MarketDesk(store_path=os.path.join(self.dir, "m.db"), provider=FakeProvider(), clock=clock)
        trading = td.TradingDesk(market_desk=desk, daily=daily or SyntheticDaily(),
                                 lab_path=os.path.join(self.dir, "lab.db"), paper_factory=paper_factory, clock=clock)
        if data_dir:
            return Runtime(data_dir, clock=clock, market_desk=desk, trading_desk=trading)
        return Runtime(memory=True, clock=clock, market_desk=desk, trading_desk=trading)

    def run_wf(self, rt, owner=OWNER):
        sub = rt.start("trading_research", owner_user_id=owner)
        rt.drain(sleep=lambda s: None)
        return rt.orch.workflow(sub["workflow_id"])


class Chain(Base):
    def test_full_chain_every_agent_hands_off_and_reports(self):
        rt = self.rt()
        wf = self.run_wf(rt)
        self.assertEqual(wf["status"], "succeeded", [(t["name"], t["status"], t.get("error")) for t in wf["tasks"]])
        names = {t["name"] for t in wf["tasks"]}
        self.assertTrue(set(td.CHAIN) <= names)
        for t in wf["tasks"]:
            self.assertIn("trading_research", rt.registry.get(t["agent_id"]).supported_workflows)
        rep = rt.orch.result(wf["workflow_id"], "trading_report")
        self.assertEqual(rep["trading_permission"], "none")
        self.assertIn("не прогноз и не рекомендация", rep["text"])
        for w in ("покупай", "продавай", "входи", "сигнал"):
            self.assertNotIn(w, rep["text"].lower())
        bt = rt.orch.result(wf["workflow_id"], "backtest")
        self.assertEqual(bt["status"], "ok")
        self.assertEqual(len(bt["results"]), 4)
        sk = rt.orch.result(wf["workflow_id"], "skeptic_review")
        self.assertTrue(all(any("пересчёт OOS" in c["check"] and c["ok"] for c in v["checks"])
                            for v in sk["verdicts"] if v["checks"]))           # независимый пересчёт сходится
        fin = rt.orch.result(wf["workflow_id"], "financial_control")
        self.assertEqual(fin["status"], "ok")
        self.assertEqual(fin["project_costs"]["usd"], 0.0)
        pe = rt.orch.result(wf["workflow_id"], "paper_execution")
        self.assertIn(pe["status"], ("nothing_to_execute", "not_executed"))   # без живой котировки — не исполняется

    def test_rerun_does_not_register_new_hypotheses(self):
        rt = self.rt()
        self.run_wf(rt)
        from strategy_lab.registry import Registry
        n1 = len(Registry(os.path.join(self.dir, "lab.db")).hypotheses())
        wf2 = self.run_wf(rt)
        bt = rt.orch.result(wf2["workflow_id"], "backtest")
        self.assertTrue(bt["study_reused"])
        self.assertEqual(len(Registry(os.path.join(self.dir, "lab.db")).hypotheses()), n1)

    def test_non_owner_refused_before_any_task(self):
        rt = self.rt()
        for uid in (123, None):
            with self.assertRaises(PermissionError):
                rt.start("trading_research", owner_user_id=uid)
        self.assertEqual(rt.orch.workflows(is_owner=True), [])

    def test_mode_off_blocks(self):
        rt = self.rt()
        from market_data.rights import ModeDenied
        with mock.patch.dict(os.environ, {"PRIVATE_MODES_DENY": "private_paper_trading"}):
            with self.assertRaises(ModeDenied):
                rt.start("trading_research", owner_user_id=OWNER)

    def test_temporary_error_is_retried(self):
        t = {"now": NOW}
        rt = self.rt(clock=lambda: t["now"])
        orig, calls = rt.trading.h_develop, {"n": 0}

        def flaky(ctx):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RetryableError("временный сбой")
            return orig(ctx)
        rt.orch.handlers["strategy_lab.strategy_developer"] = flaky
        wid = rt.start("trading_research", owner_user_id=OWNER)["workflow_id"]
        rt.drain(sleep=lambda s: t.update(now=t["now"] + 30))     # пауза повтора проходит по часам теста
        wf = rt.orch.workflow(wid)
        self.assertEqual(wf["status"], "succeeded")
        self.assertEqual(calls["n"], 2)
        t = next(x for x in wf["tasks"] if x["name"] == "strategy_develop")
        self.assertEqual(t["attempts"], 2)

    def test_no_data_is_reported_not_failed(self):
        d = SyntheticDaily()
        d.available = lambda: False
        rt = self.rt(daily=d)
        wf = self.run_wf(rt)
        self.assertEqual(wf["status"], "succeeded")
        self.assertEqual(rt.orch.result(wf["workflow_id"], "backtest")["status"], "insufficient_data")
        self.assertEqual(rt.orch.result(wf["workflow_id"], "portfolio_plan")["status"], "no_positions")


class Recovery(Base):
    def test_crash_mid_workflow_then_restart_completes(self):
        t = {"now": NOW}
        clock = lambda: t["now"]                                     # noqa: E731
        data = os.path.join(self.dir, "corp")
        rt = self.rt(data_dir=data, clock=clock)
        wid = rt.start("trading_research", owner_user_id=OWNER)["workflow_id"]
        for _ in range(12):                                          # часть цепочки выполнена
            c = rt.orch.claim()
            if c:
                rt.orch.execute(c)
        crashed = rt.orch.claim()                                    # задача взята и «исполнитель упал»
        self.assertIsNotNone(crashed)
        rt2 = self.rt(data_dir=data, clock=clock)                    # перезапуск процесса
        t["now"] += crashed[0]["timeout_s"] + 1          # аренда истекла (срок workflow — нет)
        rt2.orch.recover()
        rt2.drain(sleep=lambda s: None)
        wf = rt2.orch.workflow(wid)
        self.assertEqual(wf["status"], "succeeded", [(x["name"], x["status"], x.get("error")) for x in wf["tasks"]])
        self.assertIsNotNone(rt2.orch.result(wid, "trading_report"))


def ctx(**inputs):
    return SimpleNamespace(owner_user_id=OWNER, inputs=inputs, workflow_id="wf_test", name="x", limitations=[],
                           emit=lambda *a, **k: None)


class PortfolioAndExecution(Base):
    def desk(self, paper_factory=None):
        return td.TradingDesk(market_desk=None, daily=SyntheticDaily(), lab_path=os.path.join(self.dir, "lab.db"),
                              paper_factory=paper_factory)

    def paper(self):
        from private_paper import PrivatePaper
        return PrivatePaper(market=FakeMarket(bid=100.0, ask=100.05, depth=1000.0), path=os.path.join(self.dir,
                                                                                                         "paper.db"))

    def test_empty_portfolio_is_normal(self):
        d = self.desk()
        out = d.h_portfolio(ctx(strategy_risk={"experimental_approved": []}, backtest={"current_targets": {}},
                                correlation_analysis={"status": "ok", "avg_corr": 0.9}))
        self.assertEqual(out["status"], "no_positions")
        self.assertEqual(out["orders"], [])
        self.assertIn("нет стратегий", out["reason"])

    def test_allocation_respects_limits_and_correlation_cap_then_executes_experimental_only(self):
        d = self.desk(paper_factory=self.paper)
        inputs = dict(strategy_risk={"experimental_approved": [{"hypothesis_id": "hy_1", "family": "lf_trend_sma"}]},
                      backtest={"current_targets": {"hy_1": {"weights": {"BTCUSDT": 0.34, "ETHUSDT": 0.33,
                                                                         "SOLUSDT": 0.33, "AAAUSDT": 0.5}}}},
                      correlation_analysis={"status": "ok", "avg_corr": 0.9})
        plan = d.h_portfolio(ctx(**inputs))
        self.assertEqual(plan["status"], "orders")
        sizes = [o["usd"] for o in plan["orders"]]
        self.assertTrue(all(s <= 1000 for s in sizes))
        self.assertLessEqual(sum(sizes), 2000)                       # высокая корреляция → суммарно ≤ $2000
        self.assertNotIn("AAAUSD", [o["symbol"] for o in plan["orders"]])   # нет на площадке — не исполняется
        ex = d.h_paper(ctx(portfolio_plan=plan))
        self.assertEqual(ex["status"], "executed")
        self.assertIn("ЭКСПЕРИМЕНТАЛЬНЫЙ", ex["label"])
        fin = d.h_finance(ctx())
        self.assertEqual(fin["status"], "ok", fin["checks"])
        perf = d.h_performance(ctx(paper_execution=ex, backtest={"results": []}))
        self.assertEqual(perf["books"]["experimental"]["open"], len(ex["executed"]))
        self.assertEqual(perf["books"]["main"]["open"], 0)            # основной контур не тронут
        again = d.h_portfolio(ctx(**inputs))                          # повтор: уже открытые не дублируются
        self.assertFalse([o for o in again["orders"] if o["action"] == "open"
                          and o["symbol"] in {e["symbol"] for e in ex["executed"]}])

    def test_without_live_quote_nothing_is_executed(self):
        d = self.desk(paper_factory=None)
        plan = {"orders": [{"action": "open", "symbol": "BTCUSD", "usd": 500, "strategy": "s", "version": "1",
                            "book": "experimental"}], "reason": None}
        out = d.h_paper(ctx(portfolio_plan=plan))
        self.assertEqual(out["status"], "not_executed")
        self.assertIn("живой котировки", out["refused"][0]["reason"])

    def test_non_owner_handlers_refuse(self):
        d = self.desk()
        c = ctx()
        c.owner_user_id = 555
        for h in (d.h_quant, d.h_develop, d.h_backtest, d.h_skeptic, d.h_portfolio, d.h_paper, d.h_performance,
                  d.h_finance):
            with self.assertRaises(Exception):
                h(c)


class HistoryPath(unittest.TestCase):
    def test_research_package_path_preferred_over_mde_store(self):
        with mock.patch.dict(os.environ, {"RESEARCH_DAILY_DB_PATH": "/r.db", "MDE_DB_PATH": "/m.db"}):
            self.assertEqual(td.LocalHistoryDaily().path, "/r.db")
        with mock.patch.dict(os.environ, {"MDE_DB_PATH": "/m.db"}):
            os.environ.pop("RESEARCH_DAILY_DB_PATH", None)
            self.assertEqual(td.LocalHistoryDaily().path, "/m.db")
        self.assertEqual(td.LocalHistoryDaily("/x.db").path, "/x.db")


class Economics(unittest.TestCase):
    def test_owner_gets_base_tier_without_confirmation(self):
        from economics import GEMINI, Venue
        self.assertEqual(Venue.of("gemini").tier, GEMINI.base)
        self.assertEqual(GEMINI.tier_for(2_000_000).taker, 0.012)                    # не подтверждено
        self.assertEqual(GEMINI.tier_for(30_000, confirmed_by_owner=True).taker, 0.005)
        self.assertEqual(GEMINI.tier_for(0, 6_000_000, confirmed_by_owner=True).taker, 0.005)   # по балансу
        for vol, mk, tk in ((0, .006, .012), (10_000, .004, .008), (25_000, .0025, .005), (75_000, .00125, .0025),
                            (250_000, .00075, .0015), (1_000_000, .0005, .001)):
            t = GEMINI.tier_for(vol, confirmed_by_owner=True)
            self.assertAlmostEqual(t.maker, mk)
            self.assertAlmostEqual(t.taker, tk)

    def test_cost_split_and_no_real_kind(self):
        from economics import Venue, round_trip, trade_cost
        v = Venue.of("gemini")
        c = trade_cost(1000, venue=v, spread_bps=10, slippage_bps=5, data_source="binance")
        self.assertAlmostEqual(c.fee_usd, 12.0)
        self.assertAlmostEqual(c.spread_usd, 0.5)
        self.assertAlmostEqual(c.slippage_usd, 0.5)
        self.assertTrue(any("разные" in a for a in c.assumptions))
        with self.assertRaises(ValueError):
            trade_cost(1000, venue=v, data_source="gemini", kind="real")
        with self.assertRaises(ValueError):
            trade_cost(float("nan"), venue=v, data_source="gemini")
        self.assertAlmostEqual(round_trip(1000, venue=v, data_source="gemini")["total_pct"], 2.4)

    def test_unverified_exchange_is_refused(self):
        from economics import compare_exchanges, schedule
        with self.assertRaises(KeyError):
            schedule("coinbase")
        rows = {r["exchange"]: r for r in compare_exchanges(["gemini", "kraken", "binance_us", "bitstamp", "coinbase"])}
        self.assertEqual(rows["coinbase"]["status"], "not_verified")
        self.assertEqual(rows["gemini"]["base_taker_pct"], 1.2)

    def test_maker_not_guaranteed(self):
        from economics import simulate_maker_order
        touch = simulate_maker_order("buy", 100.0, 1.0, [(101, 102, 100.0, 101, 1e6)], maker_fee=0.006)
        self.assertEqual(touch.status, "unfilled")                                    # касание ≠ исполнение
        queue = simulate_maker_order("buy", 100.0, 5.0, [(101, 102, 99.0, 101, 30.0)], maker_fee=0.006,
                                     queue_ahead_qty=8.0)
        self.assertEqual(queue.status, "partial")                                     # 10 прошло, 8 — очередь
        self.assertAlmostEqual(queue.filled_qty, 2.0)
        full = simulate_maker_order("sell", 100.0, 1.0, [(99, 101, 98, 99.5, 1e6), (99.5, 99.6, 95, 96, 1e6)],
                                    maker_fee=0.006, adverse_bars=1)
        self.assertEqual(full.status, "filled")
        self.assertGreater(full.adverse_move_bps, -1e9)
        self.assertAlmostEqual(full.fee_usd, 0.6)


if __name__ == "__main__":
    unittest.main()
