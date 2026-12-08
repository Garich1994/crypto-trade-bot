"""Глобальный портфель виртуального счёта: размер позиции от риска (лимиты, волатильность, издержки, гэп),
стоп по классу актива (10 % — только запасной вариант), доходность не позиция, разложение риска, концентрация,
валюты, контроль просадки только сужает лимиты, подключение к портфельному менеджеру. Данные синтетические."""
from __future__ import annotations

import math
import os
import shutil
import tempfile
import unittest
from dataclasses import asdict
from unittest import mock

import numpy as np

from tests.helpers import fresh_env  # noqa: F401

from corp import portfolio_global as pg
from execution.risk import RiskLimits

APPROVED = RiskLimits()


def rets(n=400, seed=1, vols=(0.03, 0.04, 0.05, 0.01), corr=0.6):
    rng = np.random.default_rng(seed)
    k = len(vols)
    C = np.full((k, k), corr)
    np.fill_diagonal(C, 1.0)
    L = np.linalg.cholesky(C)
    Z = rng.standard_normal((n, k)) @ L.T * np.array(vols)
    return {s: Z[:, i].tolist() for i, s in enumerate(["BTC", "ETH", "SOL", "TLT"][:k])}


class Sizing(unittest.TestCase):
    btc = pg.Instrument("BTCUSD", "crypto")

    def test_never_exceeds_approved_limits(self):
        st = pg.stop_policy("crypto", annual_vol=0.5)
        r = pg.size_position(self.btc, price=90_000, stop=st, risk_budget_usd=10_000)
        self.assertLessEqual(r["notional_usd"], APPROVED.max_order_usd + 1e-9)
        self.assertEqual(r["risk_budget_usd"], APPROVED.daily_loss_usd)        # бюджет обрезан дневным лимитом
        self.assertTrue(r["notes"])
        self.assertEqual(r["binding"], "max_order_usd")
        full = pg.size_position(self.btc, price=90_000, stop=st, open_positions=APPROVED.max_open_positions)
        self.assertEqual(full["qty"], 0.0)
        self.assertEqual(full["binding"], "max_open_positions")
        cash = pg.size_position(self.btc, price=90_000, stop=st, available_cash_usd=50.0, risk_budget_usd=100)
        self.assertLessEqual(cash["notional_usd"], 50.0 + 1e-9)
        self.assertEqual(r["limits"], asdict(APPROVED))                         # лимиты не изменены
        self.assertEqual(r["trading_permission"], "none")
        self.assertIn("виртуального", r["label"])

    def test_default_budget_keeps_daily_loss(self):
        b = pg.default_risk_budget()
        self.assertAlmostEqual(b * APPROVED.max_open_positions, APPROVED.daily_loss_usd)
        r = pg.size_position(self.btc, price=90_000, stop=pg.stop_policy("crypto", annual_vol=0.5),
                             round_trip_cost_pct=0.024)
        self.assertEqual(r["binding"], "risk")
        self.assertLessEqual(r["risk_effective_usd"], b + 1e-6)                 # с гэпом и издержками ≤ бюджета

    def test_shrinks_with_vol_costs_and_gap(self):
        lo = pg.size_position(self.btc, price=100, stop=pg.stop_policy("crypto", annual_vol=0.3))
        hi = pg.size_position(self.btc, price=100, stop=pg.stop_policy("crypto", annual_vol=0.9))
        self.assertLess(hi["notional_usd"], lo["notional_usd"])
        st = pg.stop_policy("crypto", annual_vol=0.5)
        c0 = pg.size_position(self.btc, price=100, stop=st, round_trip_cost_pct=0.0)
        c1 = pg.size_position(self.btc, price=100, stop=st, round_trip_cost_pct=0.024)
        self.assertLess(c1["notional_usd"], c0["notional_usd"])
        eq = pg.Instrument("SPY", "etf")
        est = pg.stop_policy("etf", annual_vol=0.18)
        g0 = pg.size_position(eq, price=600, stop=est, gap_tail_pct=0.0)
        g1 = pg.size_position(eq, price=600, stop=est, gap_tail_pct=0.12)          # хвост гэпа через стоп
        self.assertLess(g1["notional_usd"], g0["notional_usd"])
        self.assertGreater(g1["gap"]["gap_multiplier"], 1.0)

    def test_sessions_have_gap_risk_crypto_does_not(self):
        c = pg.gap_risk("crypto", 0.05, daily_vol=0.02)
        e = pg.gap_risk("equity", 0.05, daily_vol=0.02)
        self.assertEqual(c["gap_tail_pct"], 0.0)
        self.assertGreater(e["gap_tail_pct"], 0.05)
        self.assertGreater(e["effective_loss_pct"], c["effective_loss_pct"])
        unk = pg.gap_risk("future", 0.04)                                         # без σ и истории — консервативно
        self.assertEqual(unk["gap_source"], "conservative_default")
        self.assertGreater(unk["effective_loss_pct"], 0.04)

    def test_gap_tail_from_history(self):
        rng = np.random.default_rng(5)
        closes = 100 * np.exp(np.cumsum(rng.normal(0, 0.01, 300)))
        opens = np.r_[closes[0], closes[:-1] * np.exp(rng.normal(0, 0.008, 299))]
        g = pg.session_gaps(opens, closes)
        self.assertEqual(len(g), 299)
        tail = pg.gap_tail_from_history(g)
        self.assertGreater(tail, 0.0)
        self.assertIsNone(pg.gap_tail_from_history(g[:10]))                      # мало наблюдений

    def test_contract_multiplier_and_lot(self):
        fut = pg.Instrument("MES", "future", multiplier=5.0, lot=1.0)
        r = pg.size_position(fut, price=60.0, stop=0.03, risk_budget_usd=100, daily_vol=0.01)
        self.assertEqual(r["qty"], math.floor(r["qty"]))
        self.assertAlmostEqual(r["notional_usd"], r["qty"] * 60.0 * 5.0)
        self.assertLessEqual(r["notional_usd"], APPROVED.max_order_usd)
        big = pg.Instrument("ES", "future", multiplier=50.0, lot=1.0)
        z = pg.size_position(big, price=6000.0, stop=0.03, risk_budget_usd=30)    # 1 контракт = $300 000
        self.assertEqual(z["qty"], 0.0)
        self.assertTrue(any("нулю" in n for n in z["notes"]))

    def test_bad_inputs(self):
        with self.assertRaises(ValueError):
            pg.size_position(self.btc, price=float("nan"), stop=0.05)
        with self.assertRaises(ValueError):
            pg.size_position(self.btc, price=100, stop=1.5)
        with self.assertRaises(ValueError):
            pg.Instrument("X", "unknown_class")


class Stops(unittest.TestCase):
    def test_stop_differs_by_asset_class(self):
        s = {c: pg.stop_policy(c, annual_vol=0.20) for c in ("crypto", "equity", "etf", "future", "fx")}
        self.assertGreater(len({round(x.stop_pct, 4) for x in s.values()}), 3)
        self.assertGreater(s["equity"].stop_pct, s["crypto"].stop_pct)
        for x in s.values():
            self.assertFalse(x.fallback)
            self.assertEqual(x.method, "volatility_sigma")
            self.assertLess(x.stop_pct, pg.FALLBACK_STOP_PCT)
        btc, fx = pg.stop_policy("crypto", annual_vol=0.5), pg.stop_policy("fx", annual_vol=0.08)
        self.assertGreater(btc.stop_pct, 4 * fx.stop_pct)                         # инструмент-специфично

    def test_ten_percent_only_as_fallback_or_cap(self):
        fb = pg.stop_policy("crypto")
        self.assertTrue(fb.fallback)
        self.assertEqual(fb.method, "fallback_fixed")
        self.assertEqual(fb.stop_pct, 0.10)
        capped = pg.stop_policy("crypto", annual_vol=2.0)
        self.assertFalse(capped.fallback)
        self.assertTrue(capped.capped)
        self.assertEqual(capped.stop_pct, 0.10)
        wide = pg.stop_policy("crypto", annual_vol=2.0, cap=0.5)                  # граница шире 10 % не бывает
        self.assertLessEqual(wide.stop_pct, 0.10)
        atr = pg.stop_policy("equity", atr_daily_pct=0.015)
        self.assertEqual(atr.method, "volatility_atr")
        self.assertFalse(atr.fallback)

    def test_floor_above_costs(self):
        s = pg.stop_policy("fx", annual_vol=0.01, round_trip_cost_pct=0.01)
        self.assertTrue(s.floored)
        self.assertGreaterEqual(s.stop_pct, 0.02)

    def test_stop_for_order_hook(self):
        mr = {"per_symbol": {"BTCUSD": {"status": "ok", "realized_vol_annual": 0.45, "round_trip_cost_pct": 2.5},
                             "SOLUSD": {"status": "insufficient_data"}}}
        b = pg.stop_for_order("BTCUSD", mr)
        self.assertFalse(b["fallback"])
        self.assertNotEqual(b["stop_pct"], 0.10)
        self.assertGreaterEqual(b["stop_pct"], 0.05)                              # не внутри 2 × издержек круга
        self.assertTrue(pg.stop_for_order("SOLUSD", mr)["fallback"])
        self.assertTrue(pg.stop_for_order("ETHUSD", None)["fallback"])
        self.assertTrue(pg.stop_for_order("BTCUSD", {"per_symbol": {"BTCUSD": {"status": "ok",
                                                                              "realized_vol_annual": "bad"}}})["fallback"])


class Yields(unittest.TestCase):
    def test_yield_is_not_a_position(self):
        y = pg.Instrument("US10Y", kind="yield_pct", asset_class="bond_yield")
        with self.assertRaises(pg.NotHoldable):
            pg.size_position(y, price=4.2, stop=0.05)
        with self.assertRaises(pg.NotHoldable):
            pg.stop_policy(instrument=y)
        ex = pg.exposures({"US10Y": 1000.0, "TLT": 900.0}, {"US10Y": y, "TLT": pg.Instrument("TLT", "etf")})
        self.assertEqual([r["symbol"] for r in ex["refused"]], ["US10Y"])
        self.assertIn("TLT", ex["positions_usd"])                                 # облигации — через фонд с ценой
        rb = pg.rebalance_proposal({}, {"US10Y": 0.1}, 10_000, instruments={"US10Y": y})
        self.assertEqual(rb["refused"][0]["symbol"], "US10Y")
        chk = {r["symbol"]: r["ok"] for r in pg.check_holdings(["US10Y", "TLT", "ZZZ"],
                                                               {"US10Y": y, "TLT": pg.Instrument("TLT", "etf")})}
        self.assertEqual(chk, {"US10Y": False, "TLT": True, "ZZZ": False})


class PortfolioRisk(unittest.TestCase):
    def test_risk_contributions_sum_to_vol(self):
        R = rets()
        w = {"BTC": 0.3, "ETH": 0.2, "SOL": 0.1, "TLT": 0.4}
        for shrink in (None, 0.0, 0.5):
            rep = pg.portfolio_risk(R, w, shrink=shrink)
            self.assertAlmostEqual(sum(rep["risk_contrib_period"].values()), rep["vol_period"], places=12)
            self.assertAlmostEqual(sum(rep["risk_contrib_pct"].values()), 1.0, places=10)
            self.assertAlmostEqual(rep["vol_annual"], rep["vol_period"] * math.sqrt(365))
            self.assertGreaterEqual(rep["diversification_ratio"], 1.0)
        self.assertEqual(rep["trading_permission"], "none")

    def test_shrinkage(self):
        R = rets(n=60)
        c = pg.shrunk_covariance(R)
        self.assertTrue(0.0 <= c["shrinkage"] <= 1.0)
        np.testing.assert_allclose(np.diag(c["cov"]), np.diag(c["sample_cov"]))  # дисперсии сохраняются
        s0 = pg.shrunk_covariance(R, 0.0)
        np.testing.assert_allclose(s0["cov"], s0["sample_cov"])
        s1 = pg.shrunk_covariance(R, 1.0)
        self.assertAlmostEqual(float(np.abs(pg.correlation_from_cov(s1["cov"]) - np.eye(4)).max()), 0.0)
        with self.assertRaises(ValueError):
            pg.shrunk_covariance({"a": [0.1, 0.2], "b": [0.1]})

    def test_correlation_risk_flags_pairs(self):
        rep = pg.portfolio_risk(rets(corr=0.95), {"BTC": .25, "ETH": .25, "SOL": .25, "TLT": .25}, shrink=0.0)
        self.assertGreater(rep["avg_pairwise_corr"], 0.8)
        self.assertTrue(rep["high_corr_pairs"])

    def test_erc_and_inverse_vol_with_caps(self):
        R = rets(corr=0.3)
        c = pg.shrunk_covariance(R)
        w = pg.erc_weights(c["cov"], c["symbols"])
        wv = np.array([w[s] for s in c["symbols"]])
        rc = pg.risk_contributions(wv, c["cov"])
        self.assertLess(float(rc.max() - rc.min()) / float(rc.mean()), 1e-4)     # вклады равны
        self.assertGreater(w["TLT"], w["SOL"])                                    # меньше σ — больше доля
        iv = pg.inverse_vol_weights({"a": 0.1, "b": 0.2, "c": None})
        self.assertAlmostEqual(iv["a"], 2 * iv["b"])
        self.assertEqual(iv["c"], 0.0)
        capped = pg.portfolio_plan(R, method="erc", cap=0.3)
        self.assertTrue(all(v <= 0.3 + 1e-12 for v in capped["weights"].values()))
        self.assertAlmostEqual(sum(capped["weights"].values()), 1.0)
        tiny = pg.cap_weights({"a": 1, "b": 1, "c": 1}, 0.2)                      # cap·n < 1 → остаток — деньги
        self.assertAlmostEqual(sum(tiny.values()), 0.6)

    def test_concentration_and_currency_exposure(self):
        c = pg.concentration({"a": 0.5, "b": 0.5})
        self.assertAlmostEqual(c["hhi"], 0.5)
        self.assertAlmostEqual(c["effective_n"], 2.0)
        c2 = pg.concentration({"a": 0.9, "b": 0.1})
        self.assertEqual(c2["top_symbol"], "a")
        self.assertGreater(c2["hhi"], c["hhi"])
        inst = {"BTCUSD": pg.Instrument("BTCUSD", "crypto"), "SAP": pg.Instrument("SAP", "equity", currency="EUR"),
                "7203": pg.Instrument("7203", "equity", currency="JPY")}
        ex = pg.exposures({"BTCUSD": 600.0, "SAP": 300.0, "7203": 50_000.0}, inst, {"EUR": 1.1})
        self.assertAlmostEqual(ex["positions_usd"]["SAP"], 330.0)
        self.assertEqual(ex["missing_fx"], [{"symbol": "7203", "currency": "JPY"}])  # курс не выдумывается
        self.assertAlmostEqual(ex["by_currency"]["USD"]["share"] + ex["by_currency"]["EUR"]["share"], 1.0)
        self.assertAlmostEqual(ex["by_asset_class"]["equity"]["usd"], 330.0)
        self.assertEqual(ex["gross_usd"], 930.0)


class Drawdown(unittest.TestCase):
    def test_only_reduces(self):
        prev = 1.0
        for dd in np.linspace(0, 0.5, 51):
            s = pg.drawdown_scale(float(dd))
            self.assertLessEqual(s, prev)
            self.assertLessEqual(s, 1.0)
            prev = s
            L = pg.scaled_limits(APPROVED, s)
            self.assertLessEqual(L.max_order_usd, APPROVED.max_order_usd)
            self.assertLessEqual(L.max_open_positions, APPROVED.max_open_positions)
            self.assertLessEqual(L.daily_loss_usd, APPROVED.daily_loss_usd)
        self.assertEqual(pg.scaled_limits(APPROVED, 5.0), APPROVED)                # не расширяется
        self.assertEqual(pg.scaled_limits(APPROVED, float("nan")).max_open_positions, 0)
        self.assertEqual(pg.drawdown_scale(None), 0.0)
        with self.assertRaises(ValueError):
            pg.drawdown_scale(0.1, steps=((0.05, 1.5),))

    def test_control_from_equity(self):
        eq = [10_000, 10_200, 9_500, 9_000]
        r = pg.drawdown_control(eq)
        self.assertAlmostEqual(r["drawdown"]["current"], 1 - 9_000 / 10_200)
        self.assertEqual(r["scale"], 0.5)
        self.assertEqual(r["limits_after"]["max_order_usd"], 500.0)
        self.assertEqual(r["limits_after"]["max_open_positions"], 1)
        self.assertEqual(pg.drawdown_control([10_000, 10_100])["scale"], 1.0)
        self.assertFalse(pg.drawdown_control([10_000, 7_500])["new_positions_allowed"])


class RebalanceAndPnl(unittest.TestCase):
    def test_no_trade_band_limits_and_cost(self):
        cur = {"BTCUSD": 1000.0, "ETHUSD": 500.0}
        tgt = {"BTCUSD": 0.105, "ETHUSD": 0.10, "SOLUSD": 0.2, "AAAUSD": 0.1, "BBBUSD": 0.1}
        r = pg.rebalance_proposal(cur, tgt, 10_000, band=0.02, one_way_cost_pct=0.0125)
        rows = {x["symbol"]: x for x in r["rows"]}
        self.assertEqual(rows["BTCUSD"]["action"], "hold")                         # внутри полосы
        self.assertEqual(rows["ETHUSD"]["action"], "increase")
        self.assertLessEqual(rows["SOLUSD"]["delta_usd"], APPROVED.max_order_usd)  # позиция ≤ $1000
        opened = [x for x in r["rows"] if x["current_usd"] == 0 and x["action"] == "increase"]
        self.assertLessEqual(len(opened) + 2, APPROVED.max_open_positions)          # ≤ 3 позиций всего
        self.assertTrue(any("лимит" in x["reason"] for x in r["rows"]))
        self.assertAlmostEqual(r["est_cost_usd"], r["turnover_usd"] * 0.0125, places=2)
        self.assertEqual(r["trading_permission"], "none")
        dec = pg.rebalance_proposal({"BTCUSD": 1000.0}, {"BTCUSD": 0.0}, 10_000)
        self.assertEqual(dec["rows"][0]["action"], "decrease")

    def test_net_pnl_after_fees(self):
        rows = [{"symbol": "BTCUSD", "currency": "USD", "asset_class": "crypto", "realized": 50, "unrealized": -10,
                 "fees": 24},
                {"symbol": "SAP", "currency": "EUR", "asset_class": "equity", "realized": 10, "unrealized": 0,
                 "fees": 2},
                {"symbol": "7203", "currency": "JPY", "asset_class": "equity", "realized": 1000, "fees": 0}]
        p = pg.aggregate_pnl(rows, {"EUR": 1.1})
        self.assertAlmostEqual(p["gross_pnl_usd"], 40 + 11)
        self.assertAlmostEqual(p["fees_usd"], 24 + 2.2)
        self.assertAlmostEqual(p["net_pnl_usd"], 51 - 26.2)
        self.assertEqual(p["missing_fx"], ["7203"])
        self.assertAlmostEqual(p["by_asset_class"]["crypto"]["net"], 16.0)

    def test_round_trip_cost_from_economics(self):
        self.assertAlmostEqual(pg.round_trip_cost_pct(spread_bps=0, slippage_bps=0), 0.024)


class TradingDeskHook(unittest.TestCase):
    """Портфельный менеджер берёт стоп инструмента из portfolio_global; без данных — 10 % с пометкой."""

    def setUp(self):
        from tests.test_market_desk import OWNER
        self.dir = tempfile.mkdtemp()
        self._env = mock.patch.dict(os.environ, {"OWNER_TELEGRAM_IDS": str(OWNER), "SAFETY_MAX_DATA_AGE_SEC": "60",
                                                 "PRIVATE_PAPER_DB_PATH": os.path.join(self.dir, "paper.db"),
                                                 "LAB_DB_PATH": os.path.join(self.dir, "lab.db")})
        self._env.start()

    def tearDown(self):
        self._env.stop()
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_instrument_specific_stop_in_orders(self):
        from corp import trading_desk as td
        import tests.test_trading_desk as ttd
        d = td.TradingDesk(market_desk=None, daily=ttd.SyntheticDaily(), lab_path=os.path.join(self.dir, "lab.db"))
        base = dict(strategy_risk={"experimental_approved": [{"hypothesis_id": "hy_1", "family": "lf_trend_sma"}]},
                    backtest={"current_targets": {"hy_1": {"weights": {"BTCUSDT": 0.5, "ETHUSDT": 0.5}}}},
                    correlation_analysis={"status": "ok", "avg_corr": 0.5})
        mr = {"per_symbol": {"BTCUSD": {"status": "ok", "realized_vol_annual": 0.40, "round_trip_cost_pct": 2.5},
                             "ETHUSD": {"status": "insufficient_data"}}}
        plan = d.h_portfolio(ttd.ctx(**base, market_risk=mr))
        o = {x["symbol"]: x for x in plan["orders"]}
        self.assertFalse(o["BTCUSD"]["stop_policy"]["fallback"])
        self.assertLess(o["BTCUSD"]["stop_pct"], 0.10)
        self.assertTrue(o["ETHUSD"]["stop_policy"]["fallback"])
        self.assertEqual(o["ETHUSD"]["stop_pct"], 0.10)
        old = d.h_portfolio(ttd.ctx(**base))                                       # старый вход — прежнее поведение
        self.assertTrue(all(x["stop_pct"] == 0.10 for x in old["orders"]))
        self.assertTrue(all(0 < x["stop_pct"] <= td.PROTECTIVE_STOP_PCT for x in plan["orders"]))
        self.assertIn("market_risk", next(t for t in td.task_specs({}) if t.name == "portfolio_plan").deps)


if __name__ == "__main__":
    unittest.main()
