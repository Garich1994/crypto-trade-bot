"""Financial Safety Engine: лимиты, дубли, котировки, killswitch, рестарт, комиссии."""
from __future__ import annotations

import asyncio
import json
import os
import unittest
from datetime import datetime, timezone

from tests.helpers import fresh_env, fresh_price, stale_price

from agents.broker_agent import broker
from agents.data_agent import DataAgentError
from agents.paper_agent import paper
from agents.safety_agent import engine as se
from core import audit

U = 5001


def run(coro):
    return asyncio.run(coro)


def open_(qty=0.01, stop=79000.0, take=82000.0, price=80000.0, fetcher=None, **kw):
    return run(se.open_paper_position(U, "BTCUSDT", "long", qty, stop, take, channel="test",
                                      price_fetcher=fetcher or fresh_price(price), **kw))


class LimitsTests(unittest.TestCase):
    def test_missing_limits_block(self):
        fresh_env(with_limits=False)
        r = open_()
        self.assertFalse(r["ok"])
        self.assertEqual(r["code"], se.LIMITS_NOT_CONFIGURED)
        for name in ("SAFETY_MAX_DAILY_LOSS_USDT", "SAFETY_MAX_POSITION_USDT",
                     "SAFETY_MAX_OPEN_POSITIONS", "SAFETY_MAX_DATA_AGE_SEC"):
            self.assertIn(name, r["reason"])
        self.assertEqual(paper.open_positions(U), [])

    def test_legacy_broker_daily_limit_is_used(self):
        fresh_env(with_limits=True)
        os.environ.pop("SAFETY_MAX_DAILY_LOSS_USDT")
        os.environ["BROKER_MAX_DAILY_LOSS_USDT"] = "250"
        self.assertEqual(se.load_limits().max_daily_loss_usdt, 250.0)

    def test_approved_defaults_only(self):
        fresh_env()
        lim = se.load_limits()
        self.assertEqual((lim.max_risk_per_trade_pct, lim.max_total_risk_pct, lim.min_rr),
                         (2.0, 6.0, 1.5))


class GateTests(unittest.TestCase):
    def setUp(self):
        fresh_env()

    def test_happy_path_uses_server_price_and_fees(self):
        r = open_(client_price=12345)  # цена билета игнорируется — исполняется по рынку
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["position"]["entry_price"], 80000.0)
        self.assertAlmostEqual(r["position"]["fee_usdt"], 800 * 0.001)
        self.assertAlmostEqual(paper.get_balance(U), 10000 - 800 - 0.8)

    def test_stop_required(self):
        r = open_(stop=None)
        self.assertEqual(r["code"], se.STOP_REQUIRED)

    def test_risk_per_trade(self):
        # риск 0.06*(80000-77000)=180 USDT = 1.8% ... увеличим объём → >2%
        r = open_(qty=0.0625, stop=76500, take=86000)  # 0.0625*3500=218.75 + комиссии > 2%
        self.assertEqual(r["code"], se.RISK_PER_TRADE, r)

    def test_position_size(self):
        os.environ["SAFETY_MAX_POSITION_USDT"] = "500"
        r = open_(qty=0.01)  # 800 USDT > 500
        self.assertEqual(r["code"], se.POSITION_SIZE)

    def test_max_open_positions(self):
        for i in range(3):
            self.assertTrue(open_(qty=0.001 + i * 0.0001)["ok"])
        r = open_(qty=0.002)
        self.assertEqual(r["code"], se.MAX_OPEN_POSITIONS)

    def test_portfolio_risk(self):
        os.environ["SAFETY_MAX_TOTAL_RISK_PCT"] = "1.5"
        self.assertTrue(open_(qty=0.06, stop=78500, take=83000)["ok"])   # ~1.0%
        r = open_(qty=0.059, stop=78500, take=83000)                     # суммарно ~2% > 1.5%
        self.assertEqual(r["code"], se.PORTFOLIO_RISK, r)

    def test_daily_loss_exceeded(self):
        p = paper.open_position(U, "BTCUSDT", "long", 0.1, 80000, 70000)
        paper.close_position(U, p["id"], 76900)   # убыток 310 > лимита 300
        r = open_()
        self.assertEqual(r["code"], se.DAILY_LOSS)

    def test_daily_loss_potential(self):
        p = paper.open_position(U, "BTCUSDT", "long", 0.1, 80000, 70000)
        paper.close_position(U, p["id"], 78000)   # убыток 200
        r = open_(qty=0.06, stop=78000, take=83000)  # риск ~130 → 200+130 > 300
        self.assertEqual(r["code"], se.DAILY_LOSS, r)

    def test_yesterday_loss_not_counted(self):
        p = paper.open_position(U, "BTCUSDT", "long", 0.1, 80000, 70000)
        paper.close_position(U, p["id"], 76000)
        with paper._connect() as con:  # сдвигаем закрытие на вчера (UTC)
            con.execute("UPDATE paper_positions SET closed_at='2000-01-01T00:00:00+00:00'")
        self.assertTrue(open_()["ok"])

    def test_idempotency_key_replay(self):
        a = open_(idempotency_key="ticket-1")
        b = open_(idempotency_key="ticket-1")
        self.assertTrue(a["ok"] and b["ok"])
        self.assertTrue(b.get("replayed"))
        self.assertEqual(len(paper.open_positions(U)), 1)

    def test_duplicate_ticket_window(self):
        self.assertTrue(open_()["ok"])
        r = open_()
        self.assertEqual(r["code"], se.DUPLICATE)
        self.assertEqual(len(paper.open_positions(U)), 1)

    def test_concurrent_duplicates(self):
        async def both():
            return await asyncio.gather(*[
                se.open_paper_position(U, "BTCUSDT", "long", 0.01, 79000, 82000,
                                       channel="test", price_fetcher=fresh_price(80000),
                                       idempotency_key="same") for _ in range(5)])
        res = asyncio.run(both())
        self.assertEqual(len(paper.open_positions(U)), 1)
        self.assertTrue(all(r["ok"] for r in res))

    def test_retry_after_transient_failure_allowed(self):
        async def down(_):
            raise DataAgentError("нет сети")
        self.assertEqual(open_(fetcher=down, idempotency_key="k")["code"], se.DATA_UNAVAILABLE)
        self.assertTrue(open_(idempotency_key="k")["ok"])

    def test_data_unavailable(self):
        async def down(_):
            raise DataAgentError("нет сети")
        self.assertEqual(open_(fetcher=down)["code"], se.DATA_UNAVAILABLE)

    def test_stale_data(self):
        self.assertEqual(open_(fetcher=stale_price(80000, 600))["code"], se.DATA_STALE)

    def test_price_deviation(self):
        os.environ["SAFETY_MAX_PRICE_DEVIATION_PCT"] = "1"
        self.assertEqual(open_(client_price=75000)["code"], se.PRICE_DEVIATION)

    def test_levels_vs_current_price(self):
        self.assertEqual(open_(stop=81000, price=80000)["code"], se.LEVELS_INVALID)

    def test_rr_too_low(self):
        self.assertEqual(open_(stop=79000, take=80500)["code"], se.RR_TOO_LOW)

    def test_killswitch_blocks_paper(self):
        broker._set_state("killswitch", "on")
        self.assertEqual(open_()["code"], se.KILLSWITCH)

    def test_calc_error_safe_stop(self):
        async def weird(_):
            raise RuntimeError("неожиданное")
        r = open_(fetcher=weird)
        self.assertEqual(r["code"], se.CALC_ERROR)
        self.assertEqual(paper.open_positions(U), [])

    def test_non_finite_inputs(self):
        for q in ("nan", "inf", -1, 0, "abc"):
            self.assertEqual(open_(qty=q)["code"], se.INVALID_INPUT, q)

    def test_rejections_logged_with_reason(self):
        os.environ["SAFETY_MAX_POSITION_USDT"] = "100"
        open_()
        rows = se.rejections(U)
        self.assertEqual(rows[0]["code"], se.POSITION_SIZE)
        self.assertTrue(rows[0]["reason"])
        ev = audit.recent(5, "safety.reject")
        self.assertTrue(ev and ev[0]["result"] == se.POSITION_SIZE)

    def test_fees_in_net_pnl(self):
        r = open_()
        res = paper.close_position(U, r["position"]["id"], 81000)
        gross = 1000 * 0.01
        fees = 800 * 0.001 + 810 * 0.001
        self.assertAlmostEqual(res["pnl_usdt"], gross - fees)
        self.assertAlmostEqual(paper.get_balance(U), 10000 + gross - fees)


class RestartTests(unittest.TestCase):
    def test_restart_with_open_positions(self):
        fresh_env()
        for i in range(3):
            self.assertTrue(open_(qty=0.001 + i * 0.0001)["ok"])
        # «Перезапуск»: память процесса сброшена, состояние — только из БД.
        se._user_locks.clear()
        with se._con() as con:  # незавершённая операция, оборванная падением
            con.execute("INSERT INTO safety_ops (user_id, op_key, created_at, status) "
                        "VALUES (?, 'idem:crashed', 0, 'pending')", (U,))
        info = se.recover_on_startup()
        self.assertEqual(info["open_paper_positions"], 3)
        self.assertEqual(info["pending_failed"], 1)
        self.assertEqual(len(paper.open_positions(U)), 3)
        self.assertEqual(open_(qty=0.005)["code"], se.MAX_OPEN_POSITIONS)
        again = open_(idempotency_key="crashed")
        self.assertFalse(again["ok"])       # прерванная операция не исполняется повторно молча
        self.assertTrue(again.get("replayed"))

    def test_killswitch_persists_across_restart(self):
        fresh_env()
        broker._set_state("killswitch", "on")
        se._user_locks.clear()
        self.assertTrue(se.recover_on_startup()["killswitch"])
        self.assertEqual(open_()["code"], se.KILLSWITCH)


class ExchangeTests(unittest.TestCase):
    def test_daily_loss_fail_closed_when_not_configured(self):
        fresh_env(with_limits=False)
        self.assertTrue(se.daily_loss_exceeded(U))

    def test_daily_loss_counts_today_losses(self):
        fresh_env()
        self.assertFalse(se.daily_loss_exceeded(U))
        broker.record_live_loss(U, 301)
        self.assertTrue(se.daily_loss_exceeded(U))

    def test_exchange_requires_equity(self):
        fresh_env()
        r = run(se.check_exchange_order(U, "BTCUSDT", "buy", 0.01, 79000, 82000,
                                        channel="test", price_fetcher=fresh_price(80000)))
        self.assertEqual(r["code"], se.LIMITS_NOT_CONFIGURED)
        self.assertIn("SAFETY_EXCHANGE_EQUITY_USDT", r["reason"])


if __name__ == "__main__":
    unittest.main()
