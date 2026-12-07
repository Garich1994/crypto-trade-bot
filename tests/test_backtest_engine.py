"""Phase 05 — Backtesting Engine: тесты на синтетике с ЗАРАНЕЕ ИЗВЕСТНЫМ результатом.

Прохождение тестов подтверждает корректность механики (исполнение, учёт, лимиты, метрики, защита данных),
а НЕ прибыльность каких-либо стратегий.
"""
from __future__ import annotations

import math
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import numpy as np

from backtest_engine import benchmarks as bx, metrics as mx, protocol as px, resources, robustness as rb
from backtest_engine import scenarios as sc, skeptic as sk
from backtest_engine.data import Instrument, series_from_candles
from backtest_engine.engine import Cancelled, Engine, EngineConfig, Intent
from backtest_engine.events import ROLES
from backtest_engine.execution import ExecutionConfig, Reject, market_fill, round_price, round_qty
from backtest_engine.risk import RiskConfig
from backtest_engine.runner import run_workflow
from backtest_engine.store import Store
from backtest_engine.strategies import FuncStrategy, LabStrategy

H = 3_600_000
ZERO = ExecutionConfig(fee_rate=0.0, spread_bps=0.0, slippage_bps=0.0, impact_bps_at_full=0.0)
FEE = ExecutionConfig(fee_rate=0.001, spread_bps=0.0, slippage_bps=0.0, impact_bps_at_full=0.0)
EXACT = {"X": Instrument("X", tick_size=0.0, step_size=0.0, min_notional=0.0)}

# Бары (open, high, low, close): спокойный рост без касаний уровней
FLAT_UP = [(100, 100.5, 99.5, 100), (100, 101.4, 99.6, 101), (101, 102.5, 100.6, 102), (102, 103.4, 101.5, 103),
           (103, 104.4, 102.6, 104), (104, 104.5, 103.5, 104)]


def once(at: int = 0, **kw):
    """Стратегия: одно намерение покупки на закрытии бара `at`."""
    def fn(ctx):
        if ctx.index() == at and ctx.position() is None:
            return [Intent(ctx.symbol, "buy", **kw)]
        return []
    return fn


def run(bars, fn=None, *, ex=FEE, risk=None, cfg=None, inst=None, qv=1e7, sym="X", times=None):
    s = sc.bars(sym, bars, quote_volume=qv, times=times)
    eng = Engine([s], [FuncStrategy("s", fn or once(max_bars=2))], instruments=inst or {sym: Instrument(
        sym, tick_size=0.0, step_size=0.0, min_notional=0.0)}, execution=ex, risk=risk or RiskConfig(),
        config=cfg)
    return eng, eng.run()


class ExecutionKnownResults(unittest.TestCase):
    def test_entry_next_open_and_time_exit_with_fees(self):
        """Решение на закрытии бара 0 → покупка по open бара 1 (100); 10 % капитала = 1000 → 10 шт.; комиссия 1.0.
        Выход по времени (2 бара) → продажа по open бара 3 (102), комиссия 1.02. Итог 10000 + 20 − 2.02."""
        _, r = run(FLAT_UP)
        self.assertEqual(len(r["trades"]), 1)
        t = r["trades"][0]
        self.assertAlmostEqual(t["entry_price"], 100.0)
        self.assertAlmostEqual(t["qty"], 10.0)
        self.assertAlmostEqual(t["exit_price"], 102.0)
        self.assertEqual(t["reason"], "time")
        self.assertEqual(t["entry_time"], sc.T0 + H)
        self.assertEqual(t["exit_time"], sc.T0 + 3 * H)
        self.assertAlmostEqual(t["fees"], 2.02)
        self.assertAlmostEqual(t["pnl"], 17.98)
        self.assertAlmostEqual(r["final_equity"], 10017.98)

    def test_spread_slippage_impact_formula(self):
        ex = ExecutionConfig(fee_rate=0.001, spread_bps=20, slippage_bps=10, impact_bps_at_full=100)
        _, r = run(FLAT_UP, ex=ex, qv=1e6)
        t = r["trades"][0]
        part = 10 * 100 / 1e6                               # доля участия по обороту ИЗВЕСТНОГО бара 0
        adj_in = 0.001 + 0.001 + 0.01 * math.sqrt(part)
        self.assertAlmostEqual(t["entry_price"], 100 * (1 + adj_in), places=9)
        qty = t["qty"]
        part_out = qty * 102 / 1e6
        self.assertAlmostEqual(t["exit_price"], 102 * (1 - (0.002 + 0.01 * math.sqrt(part_out))), places=9)
        self.assertAlmostEqual(t["spread_cost"], qty * 100 * 0.001 + qty * 102 * 0.001, places=9)
        self.assertAlmostEqual(t["slippage_cost"], qty * 100 * 0.001 + qty * 102 * 0.001, places=9)
        self.assertGreater(t["impact_cost"], 0)

    def test_latency_shifts_execution_by_one_bar(self):
        _, r = run(FLAT_UP, ex=FEE.with_(latency_ms=H))
        self.assertAlmostEqual(r["trades"][0]["entry_price"], 101.0)       # open бара 2
        self.assertEqual(r["trades"][0]["entry_time"], sc.T0 + 2 * H)

    def test_data_publication_delay(self):
        """Свеча публикуется через полчаса после закрытия: решение позже → исполнение на следующем доступном баре."""
        _, r = run(FLAT_UP, cfg=EngineConfig(data_delay_ms=H // 2))
        self.assertAlmostEqual(r["trades"][0]["entry_price"], 101.0)

    def test_partial_fill_by_participation(self):
        """Оборот бара 10 000, участие 5 % → не больше 500 на бар: вместо 10 шт. — 5 шт."""
        _, r = run(FLAT_UP, qv=10_000.0)
        self.assertAlmostEqual(r["trades"][0]["qty"], 5.0)
        self.assertEqual(r["counters"].get("partial_entry"), 1)

    def test_min_notional_rejected(self):
        _, r = run(FLAT_UP, inst={"X": Instrument("X", tick_size=0, step_size=0, min_notional=2000)})
        self.assertEqual(r["trades"], [])
        self.assertEqual(r["execution_rejections"].get("MIN_NOTIONAL"), 1)

    def test_rounding_against_us(self):
        self.assertAlmostEqual(round_qty(10.0, 0.3), 9.9)
        self.assertAlmostEqual(round_price(100.3, 0.5, "buy"), 100.5)
        self.assertAlmostEqual(round_price(100.3, 0.5, "sell"), 100.0)
        f = market_fill("buy", 100.3, 10, 1e7, Instrument("X", tick_size=0.5, step_size=0.3, min_notional=0), ZERO, 0)
        self.assertAlmostEqual(f.qty, 9.9)
        self.assertAlmostEqual(f.price, 100.5)
        self.assertAlmostEqual(f.slippage_cost, 9.9 * 0.2)               # потеря на округлении учтена

    def test_auto_instrument_rules_follow_price_scale(self):
        ada = Instrument.auto("ADAUSDT", 0.0412)
        btc = Instrument.auto("BTCUSDT", 29_000.0)
        self.assertAlmostEqual(ada.tick_size, 1e-6)
        self.assertAlmostEqual(btc.tick_size, 1.0)
        # потеря на округлении цены ≤ 1 шаг ≈ 0,0025 % для ADA, а не 25 % при шаге 0,01
        f = market_fill("buy", 0.0412, 20000, 1e9, ada, ZERO, 0)
        self.assertLess(f.price / 0.0412 - 1, 1e-4)
        self.assertGreater(btc.step_size * 29_000, 0.0001)

    def test_rounding_dust_does_not_block_position(self):
        """Остаток от погрешности округления не «застревает»: позиция закрывается, отказов нет."""
        inst = {"X": Instrument("X", tick_size=0.0, step_size=0.1, min_notional=0.0)}
        _, r = run(FLAT_UP, once(max_bars=2), inst=inst, qv=10_000.0 * 1.0001)
        self.assertEqual(len(r["trades"]), 1)
        self.assertFalse(any(k.startswith("exit_") for k in r["execution_rejections"]))

    def test_unknown_volume_is_rejected_not_infinite(self):
        f = market_fill("buy", 100, 1, float("nan"), Instrument("X", 0, 0, 0), ZERO, 0)
        self.assertIsInstance(f, Reject)
        self.assertEqual(f.reason, "NO_VOLUME_DATA")

    def test_stale_order_after_data_gap_cancelled(self):
        times = [sc.T0, sc.T0 + H, sc.T0 + 5 * H, sc.T0 + 6 * H]
        _, r = run(FLAT_UP[:4], once(at=1, max_bars=1), times=times)
        self.assertEqual(r["trades"], [])
        self.assertEqual(r["execution_rejections"].get("STALE_ORDER"), 1)

    def test_stop_take_rules(self):
        # стоп 98: бар 2 задевает и стоп (low 97), и тейк (high 110) → стоп (консервативно)
        bars = [(100, 100.5, 99.5, 100), (100, 100.5, 99.5, 100), (100, 110, 97, 105), (105, 106, 104, 105)]
        _, r = run(bars, once(stop=98.0, take=109.0, max_bars=10), ex=ZERO)
        self.assertEqual(r["trades"][0]["reason"], "stop")
        self.assertAlmostEqual(r["trades"][0]["exit_price"], 98.0)
        # гэп через стоп → по open (хуже стопа)
        bars = [(100, 100.5, 99.5, 100), (100, 100.5, 99.5, 100), (95, 96, 94, 95), (95, 96, 94, 95)]
        _, r = run(bars, once(stop=98.0, take=109.0, max_bars=10), ex=ZERO)
        self.assertEqual(r["trades"][0]["reason"], "gap_stop")
        self.assertAlmostEqual(r["trades"][0]["exit_price"], 95.0)
        # тейк ровно на high НЕ исполняется (цена должна пройти уровень), выше — исполняется по уровню
        bars = [(100, 100.5, 99.5, 100), (100, 100.5, 99.5, 100), (100, 105, 99.5, 104), (104, 105.5, 103, 105)]
        _, r = run(bars, once(stop=90.0, take=105.0, max_bars=10), ex=ZERO)
        self.assertEqual(r["trades"][0]["reason"], "take")
        self.assertEqual(r["trades"][0]["exit_time"], sc.T0 + 3 * H)
        self.assertAlmostEqual(r["trades"][0]["exit_price"], 105.0)

    def test_entry_cancelled_if_open_gaps_through_stop(self):
        bars = [(100, 100.5, 99.5, 100), (90, 91, 89, 90), (90, 91, 89, 90)]
        _, r = run(bars, once(stop=95.0, max_bars=5))
        self.assertEqual(r["trades"], [])
        self.assertEqual(r["execution_rejections"].get("GAP_THROUGH_STOP"), 1)

    def test_period_end_closed_and_reported(self):
        _, r = run(FLAT_UP, once(at=2, max_bars=100))
        self.assertEqual(r["trades"][0]["reason"], "period_end")
        self.assertEqual(len(r["open_at_end"]), 1)

    def test_unclosed_candle_rejected(self):
        class C:  # noqa: D401
            open_time, open, high, low, close, volume, quote_volume, closed = 0, 1, 1, 1, 1, 1, 1, False
        with self.assertRaises(ValueError):
            series_from_candles([C()], "X", "1h")

    def test_quote_currencies_not_mixed(self):
        a, b = sc.from_closes("A", [1, 2, 3]), sc.from_closes("B", [1, 2, 3])
        with self.assertRaises(ValueError):
            Engine([a, b], [], instruments={"A": Instrument("A", quote="USDT"), "B": Instrument("B", quote="USDC")})


class NoLookAhead(unittest.TestCase):
    def test_view_contains_only_known_bars_and_is_readonly(self):
        seen = []

        def fn(ctx):
            v = ctx.view()
            seen.append((ctx.index(), len(v), float(v.close[-1])))
            with self.assertRaises(IndexError):
                _ = v.close[len(v)]
            with self.assertRaises(ValueError):
                v.close[-1] = 0.0
            return []
        s = sc.bars("X", FLAT_UP)
        Engine([s], [FuncStrategy("s", fn)], execution=FEE).run()
        self.assertEqual([x[0] + 1 for x in seen], [x[1] for x in seen])
        self.assertEqual([x[2] for x in seen], [float(b[3]) for b in FLAT_UP])

    def test_peeking_features_are_refused(self):
        s = sc.gbm("X", 600, seed=4)
        st = LabStrategy("donchian")

        class Peek:  # условие «завтра закрытие выше» — заглядывание вперёд
            name, version = "peek", "1"

            @staticmethod
            def mask(f, p):
                return np.r_[f.close[1:] > f.close[:-1], False]
        st.spec = Peek()
        with self.assertRaises(ValueError) as cm:
            Engine([s], [st], execution=FEE)
        self.assertIn("будущих", str(cm.exception))

    def test_lab_strategy_passes_causality_audit(self):
        s = sc.gbm("X", 800, seed=6)
        eng = Engine([s], [LabStrategy("donchian"), LabStrategy("rsi_mr")], execution=FEE)
        self.assertTrue(all(a["ok"] and a["checked"] > 0 for a in eng.audit.values()))


class Survivorship(unittest.TestCase):
    def test_delisted_position_force_closed_with_haircut(self):
        a = sc.from_closes("A", [100] * 10, spread=0.001)
        inst = {"A": Instrument("A", tick_size=0, step_size=0, min_notional=0, listed_to=sc.T0 + 5 * H)}
        calls = []

        def fn(ctx):
            calls.append(ctx.index())
            return [Intent("A", "buy", max_bars=100)] if ctx.index() == 0 else []
        r = Engine([a], [FuncStrategy("s", fn)], instruments=inst, execution=FEE.with_(delist_haircut=0.1)).run()
        self.assertEqual(r["trades"][0]["reason"], "delisted")
        self.assertAlmostEqual(r["trades"][0]["exit_price"], 90.0)
        self.assertTrue(all(sc.T0 + (i + 1) * H < sc.T0 + 5 * H for i in calls))   # после делистинга не видит

    def test_not_tradable_before_listing(self):
        a = sc.from_closes("A", [100] * 10)
        inst = {"A": Instrument("A", tick_size=0, step_size=0, min_notional=0, listed_from=sc.T0 + 6 * H)}
        r = Engine([a], [FuncStrategy("s", lambda c: [Intent("A", "buy", max_bars=1)])], instruments=inst,
                   execution=FEE).run()
        self.assertTrue(all(t["entry_time"] >= sc.T0 + 6 * H for t in r["trades"]))


class PortfolioRisk(unittest.TestCase):
    def _two(self, closes_b=None, qv=1e7):
        a = sc.from_closes("A", [100, 100, 101, 102, 103, 104, 105], quote_volume=qv)
        b = sc.from_closes("B", closes_b or [50, 50, 51, 52, 53, 54, 55], quote_volume=qv)
        return [a, b]

    def test_capital_competition_by_score(self):
        def fn(ctx):
            if ctx.index() == 0:
                return [Intent(ctx.symbol, "buy", max_bars=3, score=2.0 if ctx.symbol == "B" else 1.0)]
            return []
        r = Engine(self._two(), [FuncStrategy("s", fn)], execution=FEE, risk=RiskConfig(max_positions=1)).run()
        self.assertEqual([t["symbol"] for t in r["trades"]], ["B"])
        self.assertEqual(r["risk_rejections"].get("MAX_POSITIONS"), 1)

    def test_strategy_allocation_cap(self):
        r = Engine(self._two(), [FuncStrategy("s", once(max_bars=2))], execution=FEE,
                   risk=RiskConfig(allocations={"s": 0.05})).run()
        notional = sorted(t["qty"] * t["entry_price"] for t in r["trades"])
        self.assertAlmostEqual(sum(notional), 500.0, places=6)          # 5 % капитала на стратегию всего
        self.assertTrue(r["risk_rejections"].get("CAP_STRATEGY", 0) >= 1 or len(notional) == 1)

    def test_risk_per_trade_sizing(self):
        """Риск 0,5 % (50) при стопе на 2 ниже цены 100 → 25 шт., но потолок позиции 10 % → 1000/100 = 10 шт."""
        _, r = run(FLAT_UP, once(stop=98.0, max_bars=2), risk=RiskConfig(max_position_frac=1.0, max_asset_frac=1.0,
                                                                       max_total_exposure=1.0, max_strategy_frac=1.0))
        self.assertAlmostEqual(r["trades"][0]["qty"], 25.0)
        _, r = run(FLAT_UP, once(stop=98.0, max_bars=2))
        self.assertAlmostEqual(r["trades"][0]["qty"], 10.0)

    def test_correlation_limit(self):
        rng = np.random.default_rng(1)
        c = 100 * np.exp(np.cumsum(rng.normal(0, 0.01, 200)))
        a, b = sc.from_closes("A", c), sc.from_closes("B", c * 2)

        def fn(ctx):
            if ctx.index() == 150 and ctx.symbol == "A" or ctx.index() == 152 and ctx.symbol == "B":
                return [Intent(ctx.symbol, "buy", max_bars=20)]
            return []
        r = Engine([a, b], [FuncStrategy("s", fn)], execution=FEE).run()
        self.assertEqual(r["risk_rejections"].get("CORRELATION"), 1)
        self.assertEqual([t["symbol"] for t in r["trades"]], ["A"])

    def test_daily_loss_and_drawdown_halts(self):
        closes = [100] * 5 + [60] * 30
        a = sc.from_closes("A", closes)

        def fn(ctx):
            return [Intent("A", "buy", max_bars=2)] if ctx.position() is None else []
        rk = RiskConfig(max_position_frac=1.0, max_asset_frac=1.0, max_total_exposure=1.0, max_strategy_frac=1.0,
                        daily_loss_limit=0.03, max_drawdown_halt=0.2)
        r = Engine([a], [FuncStrategy("s", fn)], execution=FEE, risk=rk).run()
        kinds = {h["kind"] for h in r["halts"]}
        self.assertIn("drawdown", kinds)
        self.assertTrue(r["risk_rejections"].get("HALT_DRAWDOWN", 0) > 0)

    def test_no_shorts_no_leverage(self):
        s = [sc.gbm(x, 1500, seed=i + 2) for i, x in enumerate(("A", "B", "C"))]

        def fn(ctx):
            i = ctx.index()
            return [Intent(ctx.symbol, "sell")] if i % 7 == 0 else [Intent(ctx.symbol, "buy", max_bars=5)] \
                if i % 5 == 0 else []
        eng = Engine(s, [FuncStrategy("s", fn)], execution=FEE)
        r = eng.run()
        self.assertTrue(all(c[2] <= 1.0 + 1e-9 for c in r["curve"]))
        self.assertGreaterEqual(eng.pf.cash, 0)
        self.assertTrue(all(f["side"] == "sell" for f in r["fills"] if f["order_kind"] == "exit"))
        self.assertEqual(sum(1 for f in r["fills"] if f["order_kind"] == "entry"), len(r["trades"]))


class CheckpointAndCancel(unittest.TestCase):
    def test_resume_gives_identical_result(self):
        s = [sc.gbm(x, 1200, seed=i + 7) for i, x in enumerate(("A", "B"))]
        mk = lambda: [LabStrategy("donchian"), LabStrategy("rsi_mr")]  # noqa: E731
        full = Engine(s, mk(), execution=FEE).run()
        with tempfile.TemporaryDirectory() as d:
            cp = Path(d) / "cp.json"
            e1 = Engine(s, mk(), execution=FEE, checkpoint_path=cp, config=EngineConfig(checkpoint_every=50))
            e1.on_progress = lambda k, n: e1.cancel() if k > n // 2 else None
            with self.assertRaises(Cancelled):
                e1.run()
            self.assertTrue(cp.exists())
            e2 = Engine(s, mk(), execution=FEE, checkpoint_path=cp, config=EngineConfig(checkpoint_every=50))
            self.assertTrue(e2.resume())
            self.assertGreater(e2.cursor, 0)
            part = e2.run()
            self.assertEqual(part["result_sha"], full["result_sha"])
            self.assertAlmostEqual(part["final_equity"], full["final_equity"])
            e3 = Engine(s, mk(), execution=FEE.with_(fee_rate=0.002), checkpoint_path=cp)
            with self.assertRaises(ValueError):
                e3.resume()                                   # чужая контрольная точка не подходит


class Metrics(unittest.TestCase):
    def _res(self, eq, trades=(), capital=100.0, notional=0.0):
        d = 86_400_000
        curve = [[sc.T0 + (i + 1) * d, float(e), 0.5] for i, e in enumerate(eq)]
        return {"curve": curve, "initial_capital": capital, "final_equity": float(eq[-1]), "trades": list(trades),
                "traded_notional": notional}

    def test_drawdown_return_cagr(self):
        m = mx.compute(self._res([110, 99, 120]))
        self.assertAlmostEqual(m["max_drawdown"], 0.1)
        self.assertAlmostEqual(m["total_return"], 0.2)
        self.assertIsNone(m["cagr"])                          # < 90 дней — не считается
        eq = 100 * 2 ** (np.arange(1, 367) / 365)
        m = mx.compute(self._res(eq))
        days = len(eq) - 1                                    # от первой до последней точки капитала
        self.assertAlmostEqual(m["cagr"], (eq[-1] / 100) ** (365.25 / days) - 1, places=9)

    def test_trade_metrics(self):
        tr = [{"pnl": p, "fees": 0.1, "spread_cost": 0.0, "slippage_cost": 0.0, "impact_cost": 0.0, "qty": 1.0,
               "entry_price": 100.0, "equity_before": 100.0} for p in (10, -5, 20, -5)]
        m = mx.compute(self._res([110, 105, 125, 120], tr))
        self.assertAlmostEqual(m["profit_factor"], 3.0)
        self.assertAlmostEqual(m["win_rate"], 0.5)
        self.assertAlmostEqual(m["expectancy"], 5.0)
        self.assertAlmostEqual(m["payoff"], 3.0)
        self.assertAlmostEqual(m["cost_of_trading"]["fees"], 0.4)
        self.assertTrue(any("мало сделок" in w for w in m["warnings"]))

    def test_profit_factor_undefined_without_losses(self):
        tr = [{"pnl": 1.0, "fees": 0, "spread_cost": 0, "slippage_cost": 0, "impact_cost": 0, "qty": 1,
               "entry_price": 10, "equity_before": 100}]
        self.assertIsNone(mx.compute(self._res([101], tr))["profit_factor"])

    def test_sharpe_sortino_formula(self):
        r = np.array([0.01, -0.005] * 30)
        eq = 100 * np.cumprod(1 + r)
        m = mx.compute(self._res(eq))
        self.assertAlmostEqual(m["sharpe"], r.mean() / r.std(ddof=1) * math.sqrt(365), places=6)
        self.assertAlmostEqual(m["sortino"], r.mean() / math.sqrt(np.mean(np.minimum(r, 0) ** 2)) * math.sqrt(365),
                               places=6)
        self.assertIsNotNone(m["ci"]["sharpe"])

    def test_risk_of_ruin_extremes(self):
        self.assertEqual(mx.risk_of_ruin(np.full(20, 0.01))["probability"], 0.0)
        self.assertEqual(mx.risk_of_ruin(np.full(20, -0.1))["probability"], 1.0)
        self.assertIsNone(mx.risk_of_ruin(np.full(5, -0.1))["probability"])

    def test_every_metric_has_formula(self):
        for k in ("net_pnl", "cagr", "max_drawdown", "sharpe", "sortino", "calmar", "profit_factor", "expectancy",
                  "win_rate", "recovery_factor", "exposure", "turnover", "risk_of_ruin", "cost_of_trading"):
            self.assertIn(k, mx.FORMULAS)


class Benchmarks(unittest.TestCase):
    def test_buy_and_hold_zero_costs(self):
        s = sc.from_closes("A", np.linspace(100, 150, 50))
        curve = bx.buy_and_hold_curve([s], 1000.0, ZERO)
        self.assertAlmostEqual(curve[-1][1], 1000 * 150 / 100, places=6)

    def test_blend_and_conclusion(self):
        bh = [(i, 100 * (1 + 0.01) ** i, 1.0) for i in range(1, 11)]
        bl = bx.blend_curve(bh, 100.0, 0.5)
        self.assertAlmostEqual(bl[-1][1], 100 * 1.005 ** 10, places=9)
        tbl = {"strategy": {"total_return": 0.05, "max_drawdown": 0.05},
               "buy_and_hold": {"total_return": 0.3, "max_drawdown": 0.4},
               "exposure_matched": {"total_return": 0.04, "max_drawdown": 0.1}}
        tbl["strategy"]["sharpe"], tbl["exposure_matched"]["sharpe"] = 0.5, 1.2
        text = " ".join(bx.conclusion(tbl))
        self.assertIn("риск (просадка) ниже", text)
        self.assertIn("доходность выше, Sharpe не выше, просадка меньше", text)
        self.assertNotIn("плох", text)


class Robustness(unittest.TestCase):
    def test_walk_forward_purge_embargo(self):
        f = rb.walk_forward(100, train=40, test=20, purge=5, embargo=3)
        self.assertEqual(f[0]["train"], (0, 35))
        self.assertEqual(f[0]["test"], (40, 60))
        self.assertEqual(f[1]["train"][0], 23)
        for x in f:
            self.assertLessEqual(x["train"][1], x["test"][0] - 5)

    def test_purged_kfold(self):
        folds = rb.purged_kfold(100, 4, horizon=5, embargo=2)
        f = folds[1]
        a, b = f["test"]
        idx = set(f["train_idx"].tolist())
        self.assertFalse(idx & set(range(a - 5, b + 2)))
        self.assertIn(0, idx)

    def test_monte_carlo_reproducible(self):
        s = sc.gbm("A", 24 * 120, seed=3)
        r = Engine([s], [LabStrategy("donchian")], execution=FEE).run()
        m1, m2 = rb.monte_carlo(r, n_paths=200, seed=5), rb.monte_carlo(r, n_paths=200, seed=5)
        self.assertEqual(m1["total_return"], m2["total_return"])

    def test_stress_costs_monotone(self):
        s = [sc.gbm("A", 2000, seed=8)]
        strat = [LabStrategy("donchian")]
        run_ = lambda ser, e: Engine(ser, strat, execution=e, audit=False).run()  # noqa: E731
        base = mx.compute(run_(s, FEE))["net_pnl"]
        st = rb.stress(run_, s, FEE, only=["fees_x2", "slippage_x3", "missing_data_5pct"])
        self.assertLessEqual(st["fees_x2"]["net_pnl"], base)
        self.assertLessEqual(st["slippage_x3"]["net_pnl"], base)
        self.assertIn("missing_data_5pct", st)

    def test_drop_bars_keeps_edges(self):
        s = sc.gbm("A", 100, seed=1)
        d = rb.drop_bars([s], 0.5, 2)[0]
        self.assertEqual(d.open_time[0], s.open_time[0])
        self.assertEqual(d.open_time[-1], s.open_time[-1])
        self.assertLess(len(d), len(s))


class ProtocolAndStore(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / "bt.db")
        from strategy_lab.registry import Registry
        self.reg = Registry(Path(self.tmp.name) / "lab.db")
        self.hist = [sc.from_closes(x, 100 + np.sin(np.arange(400) / 9) * 5, label="historical")
                     for x in ("AUSDT", "BUSDT")]

    def tearDown(self):
        self.tmp.cleanup()

    def _proto(self, strategies, **kw):
        s = self.hist
        start = int(min(x.open_time[0] for x in s))
        end = int(max(x.open_time[-1] for x in s)) + H
        args = dict(title="t", strategies=strategies, source="binance", market="spot", symbols=[x.symbol for x in s],
                    tf="1h", start_ms=start, end_ms=end, success_criteria={"sharpe_min": 1.0}, execution=FEE,
                    risk=RiskConfig(), n_boot=100, robustness=False)
        args.update(kw)
        return px.make_protocol(**args)

    def _run(self, mode, strategies, protocol=None, owner=1, claims=None):
        data = (lambda: self.hist) if mode == "confirmatory" else self.hist     # подтверждение — только загрузчиком
        return run_workflow(data, strategies, mode=mode, owner_user_id=owner, store=self.store, registry=self.reg,
                            protocol=protocol, execution=FEE, source="binance", market="spot", robustness=False,
                            claims=claims, n_boot=100)

    def test_synthetic_cannot_be_research_or_confirmatory(self):
        syn = [sc.gbm("A", 300, seed=1)]
        rep = run_workflow(syn, [LabStrategy("donchian")], mode="research", owner_user_id=1, store=self.store,
                           robustness=False)
        self.assertEqual(rep["status"], "failed")
        self.assertIn("синтетика", rep["error"])

    def test_confirmatory_requires_registered_protocol(self):
        st = [LabStrategy("donchian")]
        rep = self._run("confirmatory", st, protocol=self._proto(st))
        self.assertEqual(rep["status"], "failed")
        self.assertIn("не зарегистрирован", rep["error"])

    def test_confirmatory_once_on_unused_period_then_blocked(self):
        st = [LabStrategy("donchian")]
        p = self._proto(st)
        self.store.register_protocol(p, 1)
        rep = self._run("confirmatory", st, protocol=p)
        self.assertEqual(rep["status"], "finished", rep.get("error"))
        self.assertTrue(rep["usage"]["independent"])
        self.assertTrue(self.reg.overlaps(source="binance", market="spot", symbols=["AUSDT"],
                                          start_ms=p.start_ms, end_ms=p.end_ms))
        again = self._run("confirmatory", st, protocol=p)          # повтор по тому же протоколу
        self.assertEqual(again["status"], "failed")
        p2 = self._proto(st, notes="другая формулировка")           # новый протокол на уже использованном периоде
        self.store.register_protocol(p2, 1)
        third = self._run("confirmatory", st, protocol=p2)
        self.assertEqual(third["status"], "failed")
        self.assertIn("уже использовался", third["error"])
        res = self._run("research", st)                             # исследование можно, но с пометкой
        self.assertTrue(res["usage"]["period_reused"])
        codes = {f["code"] for f in res["skeptic"]["flags"]}
        self.assertTrue({"OOS_REUSE", "NOT_INDEPENDENT"} <= codes)

    def test_protocol_mismatch_rejected(self):
        st = [LabStrategy("donchian")]
        p = self._proto(st)
        self.store.register_protocol(p, 1)
        rep = self._run("confirmatory", [LabStrategy("donchian", {"rr": 3.0})], protocol=p)
        self.assertEqual(rep["status"], "failed")
        self.assertIn("не совпадает", rep["error"])

    def test_protocol_of_other_owner_not_usable(self):
        st = [LabStrategy("donchian")]
        p = self._proto(st)
        self.store.register_protocol(p, 1)
        rep = self._run("confirmatory", st, protocol=p, owner=2)
        self.assertEqual(rep["status"], "failed")

    def test_user_isolation_and_immutable_history(self):
        r1 = self._run("research", [LabStrategy("donchian")], owner=1)
        self.assertEqual([x["run_id"] for x in self.store.runs(1)], [r1["run_id"]])
        self.assertEqual(self.store.runs(2), [])
        self.assertIsNone(self.store.run(r1["run_id"], 2))
        self.assertIsNotNone(self.store.run(r1["run_id"], 1))
        con = sqlite3.connect(self.store.path)
        try:
            with self.assertRaises(sqlite3.DatabaseError):
                con.execute("UPDATE bt_runs SET verdict='moderate_confidence'")
            with self.assertRaises(sqlite3.DatabaseError):
                con.execute("DELETE FROM bt_runs")
        finally:
            con.close()
        self.assertEqual(len(self.store.runs(1)), 1)

    def test_failures_are_kept(self):
        st = [LabStrategy("donchian")]
        rep = self._run("confirmatory", st, protocol=self._proto(st))
        row = self.store.run(rep["run_id"], 1)
        self.assertEqual(row["verdict"], "refused")                 # отказ до прогона тоже сохраняется


class Events(unittest.TestCase):
    def test_all_roles_emit_real_events_owner_visibility(self):
        with tempfile.TemporaryDirectory() as d:
            s = [sc.gbm(x, 1500, seed=i) for i, x in enumerate(("A", "B"))]
            rep = run_workflow(s, [LabStrategy("donchian")], mode="demo", owner_user_id=42, store=Store(Path(d) / "b.db"),
                               execution=FEE, n_boot=100)
        ev = rep["events"]
        roles = {e["payload"]["role"] for e in ev}
        self.assertEqual(roles, set(ROLES))
        self.assertTrue(all(e["visibility"] == "owner" and e["owner_user_id"] == 42 for e in ev))
        self.assertTrue(all(e["task_id"] == rep["run_id"] for e in ev))
        types = [e["type"] for e in ev]
        self.assertEqual(types[0], "workflow.started")
        self.assertEqual(types[-1], "workflow.finished")
        fin = next(e for e in ev if e["type"] == "backtest.finished")
        self.assertEqual(fin["payload"]["trades"], rep["metrics"]["n_trades"])

    def test_failed_workflow_has_no_fake_activity(self):
        with tempfile.TemporaryDirectory() as d:
            rep = run_workflow([sc.gbm("A", 300)], [LabStrategy("donchian")], mode="confirmatory", owner_user_id=1,
                               store=Store(Path(d) / "b.db"))
        types = {e["type"] for e in rep["events"]}
        self.assertIn("workflow.failed", types)
        self.assertFalse(types & {"backtest.started", "metrics.computed", "skeptic.reviewed"})


class Skeptic(unittest.TestCase):
    def _m(self, **kw):
        base = {"net_pnl": 100.0, "days": 400, "ci": {"mean_daily": [0.0001, 0.002]}, "sharpe": 1.0}
        base.update(kw)
        return base

    def _t(self, pnls, syms=None):
        return [{"pnl": p, "symbol": (syms or ["A"] * len(pnls))[i]} for i, p in enumerate(pnls)]

    def test_never_grants_trading_permission(self):
        res = {"trades": self._t([1.0] * 200), "labels": ["historical"], "counters": {"fills": 400}}
        out = sk.review(res, self._m(), mode="confirmatory", usage={"independent": True, "period_reused": False})
        self.assertEqual(out["trading_permission"], "none")
        self.assertIn(out["verdict"], ("moderate_confidence", "low_confidence", "rejected"))

    def test_single_coin_and_few_big_trades(self):
        pnl = [500, 300, 200, 100, 50] + [-10] * 100
        syms = ["A"] * 5 + ["B"] * 100
        res = {"trades": self._t(pnl, syms), "labels": ["historical"], "counters": {"fills": 210}}
        codes = {f["code"] for f in sk.review(res, self._m(), mode="research")["flags"]}
        self.assertTrue({"SINGLE_COIN", "FEW_BIG_TRADES", "NOT_INDEPENDENT"} <= codes)

    def test_wrong_conclusions(self):
        res = {"trades": self._t([1.0] * 120), "labels": ["historical"], "counters": {"fills": 240}}
        bench = {"table": {"strategy": {"total_return": 0.05, "max_drawdown": 0.05},
                           "buy_and_hold": {"total_return": 0.5, "max_drawdown": 0.6},
                           "exposure_matched": {"total_return": 0.1, "max_drawdown": 0.1}}}
        out = sk.review(res, self._m(ci={"mean_daily": [-0.001, 0.002]}), mode="research", benchmarks=bench,
                        claims=["worse_than_bh_so_bad", "confirmed", "beats_risk_matched", "profitable"])
        wrong = [f for f in out["flags"] if f["code"] == "WRONG_CONCLUSION"]
        self.assertEqual(len(wrong), 4)
        self.assertEqual(out["verdict"], "rejected")

    def test_fee_sensitivity_and_execution(self):
        res = {"trades": self._t([1.0] * 120), "labels": ["historical"],
               "counters": {"fills": 100, "partial_entry": 40}}
        out = sk.review(res, self._m(), mode="research", stress={"fees_x2": {"net_pnl": -5.0}})
        codes = {f["code"] for f in out["flags"]}
        self.assertTrue({"FEE_SENSITIVITY", "UNREALISTIC_EXECUTION"} <= codes)
        self.assertEqual(out["verdict"], "rejected")


class Resources(unittest.TestCase):
    def test_limits(self):
        s = [sc.gbm("A", 1000)]
        self.assertEqual(resources.check(s, 1, resources.Limits())["bars"], 1000)
        with self.assertRaises(resources.ResourceError):
            resources.check(s, 1, resources.Limits(max_bars_total=10))
        with self.assertRaises(resources.ResourceError):
            resources.check(s, 1, resources.Limits(max_memory_mb=1))

    def test_single_run_lock_and_stale_lock(self):
        with tempfile.TemporaryDirectory() as d:
            lp = Path(d) / "run.lock"
            with resources.single_run(lp):
                with self.assertRaises(resources.ResourceError):
                    with resources.single_run(lp):
                        pass
            self.assertFalse(lp.exists())
            lp.write_text("999999999 0")                    # процесс давно не существует
            with resources.single_run(lp):
                self.assertTrue(lp.exists())

    def test_refuses_on_server_by_default(self):
        with mock.patch.object(resources, "on_server", return_value=True), mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("BACKTEST_ALLOW_SERVER", None)
            with self.assertRaises(resources.ResourceError):
                resources.assert_allowed_here()

    def test_bounded_queue(self):
        q = resources.BoundedQueue(2)
        q.put(1)
        q.put(2)
        with self.assertRaises(resources.ResourceError):
            q.put(3)
        self.assertEqual(q.get(), 1)


class SafetyOfCode(unittest.TestCase):
    def test_no_trading_or_network_in_engine(self):
        root = Path(__file__).resolve().parent.parent / "backtest_engine"
        src = "\n".join(p.read_text(encoding="utf-8") for p in root.glob("*.py"))
        for bad in ("aiohttp", "requests", "BROKER_MODE", "api_key", "place_order", "create_order"):
            self.assertNotIn(bad, src)
        low = src.lower()
        for word in ("покупай", "продавай", "входи", "сигнал"):
            self.assertNotIn(word, low)


if __name__ == "__main__":
    unittest.main()
