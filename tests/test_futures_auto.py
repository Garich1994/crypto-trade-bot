"""Автоторговля агентов на виртуальных фьючерсах: отбор сценариев, настройки, одна позиция на монету,
однократное исполнение сценария, отказы Risk Manager, лимит, проценты с комиссиями.

Котировки, сценарии и часы — подставные; сеть и брокер не используются.
"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from signal_desk import futures as F
from signal_desk import futures_auto as A
from signal_desk import risk as RK
from signal_desk.store import Journal

T0 = 1_797_000_000
BAR = 1_797_000_000_000 - 3_600_000
QUOTES = {"BTC/USD": {"bid": 99.9, "ask": 100.0}, "ETH/USD": {"bid": 49.9, "ask": 50.0},
          "SOL/USD": {"bid": 19.9, "ask": 20.0}, "XRP/USD": {"bid": 1.99, "ask": 2.0}}


def scen(status: str, direction: str, entry: float, stop: float, take: float) -> dict:
    return {"status": status, "direction": direction, "entry": entry, "stop": stop, "take": take}


def coin(tfs: dict, bar: int = BAR) -> dict:
    return {"bar_1h_ms": bar, "tfs": {tf: {"scenario": sc} for tf, sc in tfs.items()}}


COINS = {
    "BTC/USD": coin({"4h": scen("LONG SETUP", "long", 100.0, 98.0, 104.0),
                     "1h": scen("LONG SETUP", "long", 100.0, 98.0, 104.0)}),
    "ETH/USD": coin({"1d": scen("SHORT SETUP", "short", 50.0, 52.0, 46.0)}),
    "SOL/USD": coin({"4h": scen("BLOCKED BY RISK", "long", 20.0, 19.0, 22.0)}),
    "XRP/USD": coin({"4h": scen("LONG SETUP", "short", 2.0, 2.1, 1.8)}),
}


class Env(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.journal = Journal(Path(self.tmp) / "journal.db")
        self.journal.coins = lambda: COINS
        self.clock = {"t": T0}
        now = lambda: self.clock["t"]  # noqa: E731
        self.rm = RK.RiskManager(self.journal, gemini_path=Path(self.tmp) / "none.db", clock=now)
        self.clock_fn = now

    def tearDown(self):
        self.journal.close()

    def positions(self):
        F.FuturesSim(self.journal)  # создаёт таблицу, если её ещё нет
        rows = self.journal._db().execute(  # noqa: SLF001
            "SELECT symbol, side, status, source, scenario FROM futures_positions").fetchall()
        return [tuple(r) for r in rows]


class Candidates(unittest.TestCase):
    def test_only_4h_and_1d_setups_on_main_coins(self):
        got = {(c["symbol"], c["tf"], c["side"]) for c in A.candidates(COINS)}
        self.assertEqual(got, {("BTC/USD", "4h", "long"), ("ETH/USD", "1d", "short")})

    def test_blocked_and_mismatched_are_excluded(self):
        keys = [c["symbol"] for c in A.candidates(COINS)]
        self.assertNotIn("SOL/USD", keys)   # BLOCKED BY RISK
        self.assertNotIn("XRP/USD", keys)   # статус LONG при направлении short — не сценарий

    def test_unknown_coin_is_ignored(self):
        coins = {"DOGE/USD": coin({"4h": scen("LONG SETUP", "long", 1, 0.9, 1.2)})}
        self.assertEqual(A.candidates(coins), [])

    def test_key_includes_bar(self):
        c = A.candidates(COINS)[0]
        self.assertIn(str(BAR), c["key"])


class Settings(Env):
    def test_defaults_and_bad_stored_values_fall_back(self):
        self.journal.set_setting(A.KEY_LEV, "7", "t")
        self.journal.set_setting(A.KEY_MODE, "shares", "t")
        self.journal.set_setting(A.KEY_SIZE, "abc", "t")
        s = A.settings(self.journal)
        self.assertFalse(s["enabled"])
        self.assertEqual((s["leverage"], s["size_mode"], s["size"], s["entry"]), (1, "usd", 10.0, "market"))

    def test_validation_rejects_bad_input(self):
        bad = [dict(leverage=7), dict(enabled="yes"), dict(size_mode="pct", size=150), dict(size=0),
               dict(entry="stop"), dict(leverage="abc"), dict(size="xyz")]
        for kw in bad:
            with self.subTest(kw=kw), self.assertRaises(F.FuturesError):
                A.set_settings(self.journal, **kw)

    def test_valid_settings_are_stored(self):
        s = A.set_settings(self.journal, enabled=True, leverage=5, size_mode="pct", size=10, entry="limit", by="t")
        self.assertEqual((s["enabled"], s["leverage"], s["size_mode"], s["size"], s["entry"]),
                         (True, 5, "pct", 10.0, "limit"))


class Run(Env):
    def on(self, **kw):
        return A.set_settings(self.journal, enabled=True, by="t", **kw)

    def test_off_does_nothing(self):
        res = A.run(self.journal, QUOTES, clock=self.clock_fn)
        self.assertEqual(res["status"], "off")
        self.assertEqual(self.positions(), [])

    def test_opens_agent_position_once(self):
        self.on()
        res = A.run(self.journal, QUOTES, clock=self.clock_fn)
        self.assertEqual(res["opened"], 2)
        rows = self.positions()
        self.assertEqual({(r[0], r[1]) for r in rows}, {("BTC/USD", "long"), ("ETH/USD", "short")})
        self.assertTrue(all(r[3] == "agent" for r in rows))
        again = A.run(self.journal, QUOTES, clock=self.clock_fn)
        self.assertEqual(again["opened"], 0)
        self.assertEqual(len(self.positions()), 2)

    def test_one_active_position_per_coin(self):
        self.on()
        coins = {"BTC/USD": coin({"4h": scen("LONG SETUP", "long", 100, 98, 104),
                                  "1d": scen("LONG SETUP", "long", 100, 97, 110)}, bar=BAR + 3_600_000)}
        self.journal.coins = lambda: coins
        A.run(self.journal, QUOTES, clock=self.clock_fn)
        # открыта позиция по BTC 4h; второй сценарий по BTC (1d) пропускается, а не открывается
        res = A.run(self.journal, QUOTES, clock=self.clock_fn)
        btc = [r for r in self.positions() if r[0] == "BTC/USD"]
        self.assertEqual(len(btc), 1)
        self.assertGreaterEqual(res["skipped"], 1)

    def test_risk_refusal_is_logged_and_not_opened(self):
        # размер позиции $200 при плече 10x = $2000 > лимита $1000 на позицию — отказ Risk Manager
        self.on(leverage=10, size=200)
        res = A.run(self.journal, QUOTES, clock=self.clock_fn)
        self.assertEqual(res["opened"], 0)
        self.assertEqual(res["refused"], 2)
        self.assertEqual(self.positions(), [])
        log = A.recent_log(self.journal)
        self.assertTrue(log and all(x["status"] == "refused" for x in log))

    def test_limit_entry_pending_on_agent_levels(self):
        self.on(entry="limit")
        coins = {"BTC/USD": coin({"4h": scen("LONG SETUP", "long", 99.5, 98, 104)})}
        self.journal.coins = lambda: coins
        A.run(self.journal, QUOTES, clock=self.clock_fn)
        rows = self.positions()
        self.assertEqual(rows, [("BTC/USD", "long", "pending_limit", "agent", rows[0][4])])

    def test_temporary_refusal_does_not_burn_scenario(self):
        from unittest import mock
        # временная причина (дневной лимит): сценарии остаются доступными для следующего прохода
        self.on()
        real_open = F.FuturesSim.open
        calls = {"n": 0}

        def daily_limit_first(sim, **kw):
            calls["n"] += 1
            if calls["n"] <= 2:
                raise RK.RiskBlocked("дневной результат $-120.00 при лимите −$100: новые позиции запрещены")
            return real_open(sim, **kw)

        with mock.patch.object(F.FuturesSim, "open", daily_limit_first):
            first = A.run(self.journal, QUOTES, clock=self.clock_fn)
            second = A.run(self.journal, QUOTES, clock=self.clock_fn)
        self.assertEqual((first["refused"], second["opened"]), (2, 2))
        self.assertEqual(len(self.positions()), 2)
        # окончательная причина (уровни стопа неверны): сценарий списывается и больше не исполняется
        self.journal.coins = lambda: {"SOL/USD": coin({"4h": scen("LONG SETUP", "long", 20.0, 21.0, 22.0)})}
        bad_first = A.run(self.journal, QUOTES, clock=self.clock_fn)
        bad_again = A.run(self.journal, QUOTES, clock=self.clock_fn)
        self.assertEqual(bad_first["refused"], 1)
        self.assertEqual((bad_again["refused"], bad_again["opened"]), (0, 0))


class MovePct(unittest.TestCase):
    def test_long_example_after_profile_fees(self):
        # вход 100, цель 102,18, стоп 98,91; профиль Alpaca: вход рынком (taker 0,25%), выход по цели maker 0,15%,
        # по стопу taker 0,25%
        m = A.move_pct(100.0, 98.91, 102.18, "long", 5, "alpaca", "market")
        self.assertEqual(m["target_pct"], 1.78)
        self.assertEqual(m["stop_pct"], -1.59)
        self.assertEqual(m["target_lev_pct"], 8.9)
        self.assertEqual(m["stop_lev_pct"], -7.95)

    def test_short_side(self):
        m = A.move_pct(100.0, 102.0, 97.0, "short", 1, "alpaca", "limit")
        self.assertEqual(m["target_pct"], round(3 - (0.15 + 0.15), 2))
        self.assertEqual(m["stop_pct"], round(-(2 + (0.15 + 0.25)), 2))

    def test_text_line_format(self):
        from signal_desk import terminal_api as T
        m = A.move_pct(100.0, 98.91, 102.18, "long", 5, "alpaca", "market")
        self.assertEqual(T._move_text(m), "Цель: +1,78% (+8,90% при 5x) · Стоп: −1,59% (−7,95% при 5x) · "
                                          "после комиссий профиля «Alpaca»")

    def test_invalid_levels_return_none(self):
        self.assertIsNone(A.move_pct(100.0, 101.0, 105.0, "long", 1, "alpaca", "market"))
        self.assertIsNone(A.move_pct(0.0, 98.0, 104.0, "long", 1, "alpaca", "market"))


if __name__ == "__main__":
    unittest.main()
