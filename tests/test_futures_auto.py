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


def coin(tfs: dict, bar: int = BAR, last: int = BAR) -> dict:
    """last — время закрытия последней свечи ТФ (last_close_ms), как в снимке монеты."""
    return {"bar_1h_ms": bar,
            "tfs": {tf: {"scenario": sc, "last_close_ms": last} for tf, sc in tfs.items()}}


NOW_MS = T0 * 1000
HOUR = 3_600_000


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

    def on(self, **kw):
        return A.set_settings(self.journal, enabled=True, by="t", **kw)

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

    def test_candidate_carries_candle_close_and_strategy(self):
        c = A.candidates(COINS)[0]
        self.assertEqual(c["last_close_ms"], BAR)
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


def _key(sym: str, tf: str, side: str, last: int) -> str:
    return f"{sym}:{tf}:{side}:{last}"


class Freshness(Env):
    """Свежесть сценария — по длительности его таймфрейма (4H — 4 ч, 1D — 24 ч), а не по одному порогу."""

    def test_window_per_timeframe(self):
        self.assertEqual(A.TF_MS["5m"], 5 * 60_000)
        self.assertEqual(A.TF_MS["15m"], 15 * 60_000)
        self.assertEqual(A.TF_MS["4h"], 4 * HOUR)
        self.assertEqual(A.TF_MS["1d"], 24 * HOUR)

    def test_4h_scenario_at_or_over_four_hours_is_stale(self):
        self.journal.coins = lambda: {"BTC/USD": coin({"4h": scen("LONG SETUP", "long", 100.0, 98.0, 104.0)},
                                                      last=NOW_MS - 4 * HOUR)}
        self.on()
        res = A.run(self.journal, QUOTES, clock=self.clock_fn)
        self.assertEqual((res["opened"], res["refused"]), (0, 1))
        self.assertEqual(self.positions(), [])
        self.assertIn("устарел", A.recent_log(self.journal)[0]["detail"])

    def test_4h_scenario_fresh_within_four_hours_opens(self):
        self.journal.coins = lambda: {"BTC/USD": coin({"4h": scen("LONG SETUP", "long", 100.0, 98.0, 104.0)},
                                                      last=NOW_MS - 3 * HOUR)}
        self.on()
        self.assertEqual(A.run(self.journal, QUOTES, clock=self.clock_fn)["opened"], 1)

    def test_daily_scenario_is_fresh_within_24_hours(self):
        self.journal.coins = lambda: {"ETH/USD": coin({"1d": scen("SHORT SETUP", "short", 50.0, 52.0, 46.0)},
                                                      last=NOW_MS - 10 * HOUR)}
        self.on()
        self.assertEqual(A.run(self.journal, QUOTES, clock=self.clock_fn)["opened"], 1)

    def test_daily_scenario_older_than_24_hours_is_stale(self):
        self.journal.coins = lambda: {"ETH/USD": coin({"1d": scen("SHORT SETUP", "short", 50.0, 52.0, 46.0)},
                                                      last=NOW_MS - 25 * HOUR)}
        self.on()
        res = A.run(self.journal, QUOTES, clock=self.clock_fn)
        self.assertEqual((res["opened"], res["refused"]), (0, 1))

    def test_stale_scenario_is_not_retried_or_relogged(self):
        self.journal.coins = lambda: {"BTC/USD": coin({"4h": scen("LONG SETUP", "long", 100.0, 98.0, 104.0)},
                                                      last=NOW_MS - 5 * HOUR)}
        self.on()
        A.run(self.journal, QUOTES, clock=self.clock_fn)
        again = A.run(self.journal, QUOTES, clock=self.clock_fn)
        self.assertEqual(again["refused"], 0)
        self.assertEqual(len(A.recent_log(self.journal)), 1)


class Dedup(Env):
    """Ключ — монета+ТФ+сторона+время закрытия свечи. Один сценарий исполняется не более одного раза за свечу."""

    def test_key_uses_candle_close_not_scan_hour(self):
        a = {"BTC/USD": coin({"4h": scen("LONG SETUP", "long", 100.0, 98.0, 104.0)}, bar=BAR, last=BAR)}
        b = {"BTC/USD": coin({"4h": scen("LONG SETUP", "long", 100.0, 98.0, 104.0)}, bar=BAR + HOUR, last=BAR)}
        ka = A.candidates(a)[0]["key"]
        kb = A.candidates(b)[0]["key"]
        self.assertEqual(ka, kb)
        self.assertEqual(ka, _key("BTC/USD", "4h", "long", BAR))

    def test_no_reentry_after_stop_within_same_candle(self):
        # Регрессия: новый час скана при той же свече раньше давал новый ключ и повторный вход.
        self.on()
        A.run(self.journal, QUOTES, clock=self.clock_fn)                  # BTC long 4h открыт по рынку
        F.FuturesSim(self.journal, clock=self.clock_fn).tick(
            {**QUOTES, "BTC/USD": {"bid": 97.5, "ask": 97.6}}, now_ms=NOW_MS + HOUR)   # стоп 98
        self.assertEqual([r[2] for r in self.positions() if r[0] == "BTC/USD"], ["closed"])
        self.clock["t"] += 3600
        self.journal.coins = lambda: {"BTC/USD": coin({"4h": scen("LONG SETUP", "long", 100.0, 98.0, 104.0)},
                                                      bar=BAR + HOUR, last=BAR)}
        res = A.run(self.journal, QUOTES, clock=self.clock_fn)
        self.assertEqual(res["opened"], 0)
        self.assertEqual(len([r for r in self.positions() if r[0] == "BTC/USD"]), 1)

    def test_new_candle_can_open_again(self):
        self.on()
        A.run(self.journal, QUOTES, clock=self.clock_fn)
        F.FuturesSim(self.journal, clock=self.clock_fn).tick(
            {**QUOTES, "BTC/USD": {"bid": 97.5, "ask": 97.6}}, now_ms=NOW_MS + HOUR)
        self.clock["t"] += 4 * 3600
        self.journal.coins = lambda: {"BTC/USD": coin({"4h": scen("LONG SETUP", "long", 100.0, 98.0, 104.0)},
                                                      last=BAR + 4 * HOUR)}
        self.assertEqual(A.run(self.journal, QUOTES, clock=self.clock_fn)["opened"], 1)

    def test_migration_does_not_reopen_current_candles(self):
        # Установка с историей (журнал не пуст) — первый проход после выката: текущие сценарии помечаются
        # обработанными, а не открываются заново.
        A._log(self.journal, {"key": "old", "symbol": "BTC/USD", "tf": "4h", "side": "long", "strategy": None},
               "opened", "старая запись", NOW_MS - HOUR)
        self.on()
        first = A.run(self.journal, QUOTES, clock=self.clock_fn)
        self.assertEqual(first["opened"], 0)
        self.assertEqual(self.positions(), [])
        self.assertIsNotNone(self.journal.get_setting(A.KEY_MIG))
        self.clock["t"] += 4 * 3600
        self.journal.coins = lambda: {"BTC/USD": coin({"4h": scen("LONG SETUP", "long", 100.0, 98.0, 104.0)},
                                                      last=BAR + 4 * HOUR)}
        self.assertEqual(A.run(self.journal, QUOTES, clock=self.clock_fn)["opened"], 1)


class Strategy(Env):
    def test_strategy_saved_in_position_and_log(self):
        sc = scen("LONG SETUP", "long", 100.0, 98.0, 104.0)
        sc["strategy"] = "trend_pullback"
        self.journal.coins = lambda: {"BTC/USD": coin({"4h": sc})}
        self.on()
        self.assertEqual(A.run(self.journal, QUOTES, clock=self.clock_fn)["opened"], 1)
        self.assertEqual(self.strategies(), [("BTC/USD", "trend_pullback")])
        self.assertEqual(A.recent_log(self.journal)[0]["strategy"], "trend_pullback")

    def test_manual_position_has_no_strategy(self):
        F.FuturesSim(self.journal, clock=self.clock_fn).open(
            symbol="BTC/USD", side="long", leverage=1, size=10, stop=98.0, take=104.0, quotes=QUOTES,
            now_ms=NOW_MS)
        self.assertEqual(self.strategies(), [("BTC/USD", None)])

    def strategies(self):
        F.FuturesSim(self.journal)
        return [tuple(r) for r in self.journal._db().execute(  # noqa: SLF001
            "SELECT symbol, strategy FROM futures_positions ORDER BY created_at_ms").fetchall()]


class NetRiskReward(Env):
    """R:R после фьючерсных комиссий профиля (virtual). Ниже 1.0 — не открывать; сценарий не списывается."""

    def setUp(self):
        super().setUp()
        F.FuturesSim(self.journal).set_settings(profile="virtual", by="t")   # модель комиссий владельца

    def _coins(self, take: float, rr_net_spot: float = 3.0):
        sc = scen("LONG SETUP", "long", 100.0, 99.0, take)
        sc["rr_net"] = rr_net_spot                  # спотовая оценка не должна влиять на решение
        return {"BTC/USD": coin({"4h": sc})}

    def test_net_below_one_is_not_opened_and_not_burned(self):
        # вход по рынку 100 (ask), стоп 99, цель 101,1: до комиссий 1.10, после 0.94 (virtual: 0.05/0.02/0.05 %)
        self.journal.coins = lambda: self._coins(take=101.1)
        self.on()
        res = A.run(self.journal, QUOTES, clock=self.clock_fn)
        self.assertEqual((res["opened"], res["refused"]), (0, 1))
        self.assertEqual(self.positions(), [])
        self.assertIsNone(self.journal.get_setting("fut_auto:" + _key("BTC/USD", "4h", "long", BAR)))
        self.assertIn("R:R", A.recent_log(self.journal)[0]["detail"])

    def test_net_above_one_opens_and_logs_futures_rr(self):
        self.journal.coins = lambda: self._coins(take=102.0)
        self.on()
        self.assertEqual(A.run(self.journal, QUOTES, clock=self.clock_fn)["opened"], 1)
        detail = A.recent_log(self.journal)[0]["detail"]
        self.assertIn("R:R после комиссий 1,75", detail)     # 1.93 / 1.10, а не спотовые 3.0

    def test_futures_rr_matches_move_pct_for_profile(self):
        m = A.move_pct(100.0, 99.0, 102.0, "long", 1, "virtual", "market")
        self.assertAlmostEqual(m["target_pct"] / abs(m["stop_pct"]), 1.75, places=1)
