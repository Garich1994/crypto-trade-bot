"""Виртуальные фьючерсы: ликвидация, уровни, исполнение (рынок, лимит, стоп, цель, ликвидация), лимиты риска.

Котировки и часы — подставные; сеть и брокер не используются.
"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from signal_desk import futures as F
from signal_desk import risk as RK
from signal_desk.store import Journal

T0 = 1_797_000_000  # секунды; внутри одних суток для всех тестов
MS = 1000


def q(symbol_bid: float, symbol_ask: float) -> dict:
    return {"bid": symbol_bid, "ask": symbol_ask}


class Env(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.journal = Journal(Path(self.tmp) / "journal.db")
        self.clock = {"t": T0}
        now = lambda: self.clock["t"]  # noqa: E731
        self.rm = RK.RiskManager(self.journal, gemini_path=Path(self.tmp) / "none.db", clock=now)
        self.sim = F.FuturesSim(self.journal, clock=now, risk=self.rm)

    def tearDown(self):
        self.journal.close()

    def at(self, seconds: int) -> int:
        self.clock["t"] = seconds
        return seconds * MS


class Liquidation(unittest.TestCase):
    def test_long_liquidation_below_entry_short_above(self):
        self.assertAlmostEqual(F.liquidation_price("long", 100.0, 10), 100 * (1 - 0.1 + F.MMR))
        self.assertAlmostEqual(F.liquidation_price("short", 100.0, 10), 100 * (1 + 0.1 - F.MMR))

    def test_stop_must_be_strictly_before_liquidation(self):
        liq = F.liquidation_price("long", 100.0, 10)            # 90.5
        with self.assertRaises(F.FuturesError):
            F.check_levels("long", 100.0, liq, 110.0, liq)      # стоп == ликвидация
        with self.assertRaises(F.FuturesError):
            F.check_levels("long", 100.0, 90.0, 110.0, liq)     # стоп ниже ликвидации
        F.check_levels("long", 100.0, 95.0, 110.0, liq)         # допустимо

    def test_short_levels_and_liquidation_side(self):
        liq = F.liquidation_price("short", 100.0, 10)           # 109.5
        F.check_levels("short", 100.0, 105.0, 90.0, liq)
        with self.assertRaises(F.FuturesError):
            F.check_levels("short", 100.0, 110.0, 90.0, liq)    # стоп выше ликвидации
        with self.assertRaises(F.FuturesError):
            F.check_levels("short", 100.0, 105.0, 101.0, liq)   # цель выше входа

    def test_non_positive_levels_rejected(self):
        with self.assertRaises(F.FuturesError):
            F.check_levels("long", 100.0, 95.0, 0.0, 90.5)      # цель 0
        with self.assertRaises(F.FuturesError):
            F.check_levels("short", 100.0, 105.0, -1.0, 109.5)  # цель отрицательна


class Market(Env):
    def test_market_long_uses_ask_and_taker_fee(self):
        quotes = {"BTC/USD": q(99.9, 100.0)}
        r = self.sim.open(symbol="BTC/USD", side="long", leverage=10, size=100, stop=95.0, take=110.0,
                          quotes=quotes, now_ms=self.at(T0))
        self.assertEqual(r["status"], "open")
        self.assertAlmostEqual(r["notional_usd"], 1000.0)
        self.assertAlmostEqual(r["qty"], 10.0)
        p = self.sim._all("WHERE position_id=?", (r["position_id"],))[0]
        self.assertAlmostEqual(p["entry_price"], 100.0)
        self.assertAlmostEqual(p["entry_fee_usd"], 1000 * 0.0025)   # профиль alpaca: taker 0,25%

    def test_short_market_uses_bid(self):
        quotes = {"ETH/USD": q(100.0, 100.1)}
        r = self.sim.open(symbol="ETH/USD", side="short", leverage=5, size=50, stop=105.0, take=90.0,
                          quotes=quotes, now_ms=self.at(T0))
        self.assertAlmostEqual(r["entry_price"], 100.0)

    def test_rejections(self):
        quotes = {"BTC/USD": q(99.9, 100.0)}
        with self.assertRaises(F.FuturesError):      # плечо не из набора
            self.sim.open(symbol="BTC/USD", side="long", leverage=7, size=100, stop=95, take=110, quotes=quotes)
        with self.assertRaises(F.FuturesError):      # монета вне набора
            self.sim.open(symbol="DOGE/USD", side="long", leverage=1, size=100, stop=95, take=110, quotes=quotes)
        with self.assertRaises(F.FuturesError):      # нет котировки
            self.sim.open(symbol="SOL/USD", side="long", leverage=1, size=100, stop=95, take=110, quotes=quotes)
        with self.assertRaises(F.FuturesError):      # стоп ниже ликвидации при 10x
            self.sim.open(symbol="BTC/USD", side="long", leverage=10, size=100, stop=85, take=110, quotes=quotes)

    def test_margin_cannot_exceed_capital(self):
        quotes = {"BTC/USD": q(99.9, 100.0)}
        with self.assertRaises(F.FuturesError):
            self.sim.open(symbol="BTC/USD", side="long", leverage=1, size=20000, stop=95, take=110, quotes=quotes)


class LimitOrders(Env):
    def test_limit_long_fills_only_when_ask_reaches_limit(self):
        quotes = {"BTC/USD": q(99.9, 100.0)}
        r = self.sim.open(symbol="BTC/USD", side="long", leverage=2, size=100, stop=90.0, take=120.0,
                          entry_mode="limit", limit_price=98.0, quotes=quotes, now_ms=self.at(T0))
        self.assertEqual(r["status"], "pending_limit")
        self.sim.tick({"BTC/USD": q(97.5, 97.9)}, now_ms=self.at(T0 + 60))     # ASK 97.9 ≤ 98 → исполнение
        p = self.sim._all("WHERE position_id=?", (r["position_id"],))[0]
        self.assertEqual(p["status"], "open")
        self.assertAlmostEqual(p["entry_price"], 98.0)
        self.assertAlmostEqual(p["entry_fee_usd"], 200 * 0.0015)                # maker 0,15%

    def test_limit_not_touched_stays_pending_then_expires(self):
        quotes = {"BTC/USD": q(99.9, 100.0)}
        r = self.sim.open(symbol="BTC/USD", side="long", leverage=2, size=100, stop=90.0, take=120.0,
                          entry_mode="limit", limit_price=98.0, timeout_min=30, quotes=quotes, now_ms=self.at(T0))
        self.sim.tick({"BTC/USD": q(99.0, 99.5)}, now_ms=self.at(T0 + 29 * 60))
        self.assertEqual(self.sim._all("WHERE position_id=?", (r["position_id"],))[0]["status"], "pending_limit")
        self.sim.tick({"BTC/USD": q(99.0, 99.5)}, now_ms=self.at(T0 + 31 * 60))
        self.assertEqual(self.sim._all("WHERE position_id=?", (r["position_id"],))[0]["status"], "expired")
        self.assertAlmostEqual(self.sim.stats()["limit"]["fill_rate_pct"], 0.0)

    def test_limit_on_wrong_side_of_market_rejected(self):
        quotes = {"BTC/USD": q(99.9, 100.0)}
        with self.assertRaises(F.FuturesError):
            self.sim.open(symbol="BTC/USD", side="long", leverage=2, size=100, stop=90.0, take=120.0,
                          entry_mode="limit", limit_price=101.0, quotes=quotes)

    def test_cancel_pending_has_no_fee(self):
        quotes = {"BTC/USD": q(99.9, 100.0)}
        r = self.sim.open(symbol="BTC/USD", side="long", leverage=2, size=100, stop=90.0, take=120.0,
                          entry_mode="limit", limit_price=98.0, quotes=quotes, now_ms=self.at(T0))
        self.sim.cancel(r["position_id"], now_ms=self.at(T0 + 5))
        p = self.sim._all("WHERE position_id=?", (r["position_id"],))[0]
        self.assertEqual(p["status"], "cancelled")
        self.assertIsNone(p["entry_fee_usd"])


class Exits(Env):
    def test_long_stop_out_realizes_loss_after_fees(self):
        quotes = {"BTC/USD": q(99.9, 100.0)}
        r = self.sim.open(symbol="BTC/USD", side="long", leverage=10, size=100, stop=95.0, take=110.0,
                          quotes=quotes, now_ms=self.at(T0))
        res = self.sim.tick({"BTC/USD": q(94.9, 95.0)}, now_ms=self.at(T0 + 60))
        self.assertEqual(res["events"][0]["event"], "stop")
        p = self.sim._all("WHERE position_id=?", (r["position_id"],))[0]
        gross = 10 * (94.9 - 100.0)
        exit_fee = 10 * 94.9 * 0.0025
        self.assertAlmostEqual(p["gross_pnl_usd"], gross, places=4)
        self.assertAlmostEqual(p["net_pnl_usd"], gross - 2.5 - exit_fee, places=4)
        self.assertLess(p["net_pnl_usd"], p["gross_pnl_usd"])                    # комиссии уменьшают результат

    def test_short_take_profit_uses_maker_exit(self):
        quotes = {"ETH/USD": q(100.0, 100.1)}
        r = self.sim.open(symbol="ETH/USD", side="short", leverage=10, size=100, stop=105.0, take=90.0,
                          quotes=quotes, now_ms=self.at(T0))
        res = self.sim.tick({"ETH/USD": q(89.8, 89.9)}, now_ms=self.at(T0 + 60))
        self.assertEqual(res["events"][0]["event"], "take")
        p = self.sim._all("WHERE position_id=?", (r["position_id"],))[0]
        self.assertAlmostEqual(p["exit_price"], 90.0)
        self.assertAlmostEqual(p["exit_fee_usd"], 10 * 90.0 * 0.0015)             # maker при цели
        self.assertAlmostEqual(p["gross_pnl_usd"], 10 * (100.0 - 90.0), places=4)

    def test_liquidation_exit_at_liquidation_price_loss_below_margin(self):
        quotes = {"BTC/USD": q(99.9, 100.0)}
        r = self.sim.open(symbol="BTC/USD", side="long", leverage=10, size=100, stop=95.0, take=110.0,
                          quotes=quotes, now_ms=self.at(T0))
        liq = F.liquidation_price("long", 100.0, 10)
        res = self.sim.tick({"BTC/USD": q(liq - 1.0, liq - 0.9)}, now_ms=self.at(T0 + 60))
        self.assertEqual(res["events"][0]["event"], "liquidation")
        p = self.sim._all("WHERE position_id=?", (r["position_id"],))[0]
        self.assertAlmostEqual(p["exit_price"], liq, places=6)
        self.assertGreater(p["net_pnl_usd"], -100.0)                              # убыток не больше маржи + комиссии

    def test_missing_quote_leaves_position_untouched(self):
        quotes = {"BTC/USD": q(99.9, 100.0)}
        r = self.sim.open(symbol="BTC/USD", side="long", leverage=10, size=100, stop=95.0, take=110.0,
                          quotes=quotes, now_ms=self.at(T0))
        self.sim.tick({"SOL/USD": q(1.0, 1.1)}, now_ms=self.at(T0 + 60))
        self.assertEqual(self.sim._all("WHERE position_id=?", (r["position_id"],))[0]["status"], "open")

    def test_manual_close_at_mark_pays_taker(self):
        quotes = {"BTC/USD": q(99.9, 100.0)}
        r = self.sim.open(symbol="BTC/USD", side="long", leverage=2, size=100, stop=90.0, take=120.0,
                          quotes=quotes, now_ms=self.at(T0))
        out = self.sim.close(r["position_id"], {"BTC/USD": q(101.0, 101.1)}, now_ms=self.at(T0 + 120))
        self.assertEqual(out["event"], "вручную")
        p = self.sim._all("WHERE position_id=?", (r["position_id"],))[0]
        self.assertAlmostEqual(p["exit_price"], 101.0)
        self.assertAlmostEqual(p["exit_fee_usd"], p["qty"] * 101.0 * 0.0025, places=6)


class RiskLimits(Env):
    def test_position_cap_uses_notional_not_margin(self):
        quotes = {"BTC/USD": q(99.9, 100.0)}
        with self.assertRaises(RK.RiskBlocked):   # маржа 200 при 10x = номинал 2000 > $1000
            self.sim.open(symbol="BTC/USD", side="long", leverage=10, size=200, stop=95.0, take=110.0,
                          quotes=quotes, now_ms=self.at(T0))

    def test_max_open_setting_blocks_the_next_position(self):
        self.journal.set_setting(RK.FUTURES_MAX_OPEN_KEY, "3", "t")
        quotes = {c: q(99.9, 100.0) for c in ("BTC/USD", "ETH/USD", "SOL/USD", "XRP/USD")}
        for c in ("BTC/USD", "ETH/USD", "SOL/USD"):
            self.sim.open(symbol=c, side="long", leverage=10, size=100, stop=95.0, take=110.0,
                          quotes=quotes, now_ms=self.at(T0))
        with self.assertRaises(RK.RiskBlocked):   # четвёртая позиция
            self.sim.open(symbol="XRP/USD", side="long", leverage=10, size=100, stop=95.0, take=110.0,
                          quotes=quotes, now_ms=self.at(T0))

    def test_same_coin_twice_blocked(self):
        quotes = {"BTC/USD": q(99.9, 100.0)}
        self.sim.open(symbol="BTC/USD", side="long", leverage=10, size=100, stop=95.0, take=110.0,
                      quotes=quotes, now_ms=self.at(T0))
        with self.assertRaises(RK.RiskBlocked):
            self.sim.open(symbol="BTC/USD", side="short", leverage=10, size=100, stop=105.0, take=90.0,
                          quotes=quotes, now_ms=self.at(T0))

    def test_pending_limit_counts_toward_open_limit(self):
        self.journal.set_setting(RK.FUTURES_MAX_OPEN_KEY, "3", "t")
        quotes = {c: q(99.9, 100.0) for c in ("BTC/USD", "ETH/USD", "SOL/USD", "XRP/USD")}
        for c in ("BTC/USD", "ETH/USD"):
            self.sim.open(symbol=c, side="long", leverage=10, size=100, stop=95.0, take=110.0,
                          quotes=quotes, now_ms=self.at(T0))
        self.sim.open(symbol="SOL/USD", side="long", leverage=10, size=100, stop=95.0, take=110.0,
                      entry_mode="limit", limit_price=99.0, quotes=quotes, now_ms=self.at(T0))
        with self.assertRaises(RK.RiskBlocked):
            self.sim.open(symbol="XRP/USD", side="long", leverage=10, size=100, stop=95.0, take=110.0,
                          quotes=quotes, now_ms=self.at(T0))

    def test_daily_loss_blocks_new_positions(self):
        quotes = {c: q(99.9, 100.0) for c in ("BTC/USD", "ETH/USD", "SOL/USD")}
        for c in ("BTC/USD", "ETH/USD"):
            r = self.sim.open(symbol=c, side="long", leverage=10, size=100, stop=95.0, take=110.0,
                              quotes=quotes, now_ms=self.at(T0))
            self.sim.tick({c: q(94.9, 95.0)}, now_ms=self.at(T0 + 60))        # стоп: около −$56 на позицию
        self.assertLess(self.sim.view({})["account"]["realized_net_usd"], -100.0)
        with self.assertRaises(RK.RiskBlocked):
            self.sim.open(symbol="SOL/USD", side="long", leverage=10, size=100, stop=95.0, take=110.0,
                          quotes=quotes, now_ms=self.at(T0 + 120))

    def test_open_fails_closed_without_quote_for_open_position(self):
        quotes = {"BTC/USD": q(99.9, 100.0)}
        self.sim.open(symbol="BTC/USD", side="long", leverage=10, size=100, stop=95.0, take=110.0,
                      quotes=quotes, now_ms=self.at(T0))
        with self.assertRaises(RK.RiskBlocked):
            self.sim.open(symbol="ETH/USD", side="long", leverage=10, size=100, stop=95.0, take=110.0,
                          quotes={"ETH/USD": q(99.9, 100.0)}, now_ms=self.at(T0))


class StatsAndView(Env):
    def test_stats_split_gross_and_net_and_fill_rate(self):
        quotes = {"BTC/USD": q(99.9, 100.0), "ETH/USD": q(99.9, 100.0)}
        a = self.sim.open(symbol="BTC/USD", side="long", leverage=10, size=100, stop=95.0, take=110.0,
                          quotes=quotes, now_ms=self.at(T0))
        self.sim.tick({"BTC/USD": q(94.9, 95.0)}, now_ms=self.at(T0 + 60))
        self.sim.open(symbol="ETH/USD", side="long", leverage=2, size=100, stop=90.0, take=120.0,
                      entry_mode="limit", limit_price=98.0, quotes=quotes, now_ms=self.at(T0))
        self.sim.tick({"ETH/USD": q(97.0, 97.5)}, now_ms=self.at(T0 + 120))  # лимит исполнен
        s = self.sim.stats()
        self.assertEqual(s["closed"], 1)
        self.assertLess(s["net_usd"], s["gross_usd"])
        self.assertAlmostEqual(s["fees_usd"], round(s["gross_usd"] - s["net_usd"], 2), places=2)
        self.assertEqual(s["limit"]["filled"], 1)
        self.assertEqual(s["limit"]["fill_rate_pct"], 100.0)
        self.assertEqual(s["venue"], "virtual_futures")
        self.assertIsNotNone(a)

    def test_view_marks_open_positions_and_reports_equity(self):
        quotes = {"BTC/USD": q(99.9, 100.0)}
        self.sim.open(symbol="BTC/USD", side="long", leverage=10, size=100, stop=95.0, take=110.0,
                      quotes=quotes, now_ms=self.at(T0))
        v = self.sim.view({"BTC/USD": q(104.9, 105.0)})
        row = v["open"][0]
        self.assertAlmostEqual(row["mark"], 104.9)
        self.assertGreater(row["unrealized_net_usd"], 0)
        self.assertIsNotNone(v["account"]["equity_usd"])
        self.assertEqual(v["account"]["unmarked"], [])
        v2 = self.sim.view({})
        self.assertIsNone(v2["account"]["equity_usd"])
        self.assertEqual(v2["account"]["unmarked"], ["BTC/USD"])


class MarginRace(Env):
    def test_concurrent_opens_cannot_exceed_capital(self):
        import threading
        import time
        from unittest import mock
        # свободно $150 маржи: одна позиция по $100 проходит, вторая — нет, даже при одновременных запросах
        self.sim.capital = 150.0
        quotes = {"BTC/USD": {"bid": 99.9, "ask": 100.0}, "ETH/USD": {"bid": 99.9, "ask": 100.0}}
        real = F.FuturesSim._margin_in_use

        def slow(sim_self):
            value = real(sim_self)
            time.sleep(0.2)                     # окно между проверкой маржи и записью позиции
            return value

        results = []

        def worker(sym):
            try:
                r = self.sim.open(symbol=sym, side="long", leverage=10, size_mode="usd", size=100.0,
                                  stop=95.0, take=110.0, quotes=quotes, now_ms=T0 * MS)
                results.append(("ok", r["position_id"]))
            except F.FuturesError as exc:
                results.append(("err", str(exc)))

        with mock.patch.object(F.FuturesSim, "_margin_in_use", slow):
            threads = [threading.Thread(target=worker, args=(s,)) for s in ("BTC/USD", "ETH/USD")]
            for t in threads:
                t.start()
            for t in threads:
                t.join(10)
        self.assertEqual(len([r for r in results if r[0] == "ok"]), 1, results)
        active = [p for p in self.sim._all() if p["status"] in ("open", "pending_limit")]  # noqa: SLF001
        self.assertEqual(len(active), 1)


if __name__ == "__main__":
    unittest.main()
