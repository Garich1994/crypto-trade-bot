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
        # вход по рынку 100 (ask), стоп 99,95, цель 1:3 — 100,15: до комиссий 3.0, после 0.53 (virtual: 0.05/0.02/0.05 %)
        sc = scen("LONG SETUP", "long", 100.0, 99.95, 101.0)
        self.journal.coins = lambda: {"BTC/USD": coin({"4h": sc})}
        self.on()
        res = A.run(self.journal, QUOTES, clock=self.clock_fn)
        self.assertEqual((res["opened"], res["refused"]), (0, 1))
        self.assertEqual(self.positions(), [])
        self.assertIsNone(self.journal.get_setting("fut_auto:" + _key("BTC/USD", "4h", "long", BAR)))
        self.assertIn("R:R", A.recent_log(self.journal)[0]["detail"])

    def test_net_above_one_opens_and_logs_futures_rr(self):
        self.journal.coins = lambda: self._coins(take=110.0)   # цель сценария не важна: цель агента 1:2 — 102
        self.on(rr=2)
        self.assertEqual(A.run(self.journal, QUOTES, clock=self.clock_fn)["opened"], 1)
        detail = A.recent_log(self.journal)[0]["detail"]
        self.assertIn("R:R после комиссий 1,75", detail)     # 1.93 / 1.10, а не спотовые 3.0

    def test_futures_rr_matches_move_pct_for_profile(self):
        m = A.move_pct(100.0, 99.0, 102.0, "long", 1, "virtual", "market")
        self.assertAlmostEqual(m["target_pct"] / abs(m["stop_pct"]), 1.75, places=1)


class Board(Env):
    """Состояние автоторговли фьючерсами по монете для экрана «Агенты»: только чтение журнала и позиций."""

    def board(self):
        return A.board(self.journal, self.journal.coins())

    def test_waiting_before_first_pass_and_none_without_scenario(self):
        self.on()
        b = self.board()
        self.assertEqual((b["BTC/USD"]["state"], b["BTC/USD"]["text"]), ("waiting", "Ждёт условия входа"))
        self.assertEqual((b["BTC/USD"]["side"], b["BTC/USD"]["tf"]), ("long", "4h"))
        self.assertEqual(b["SOL/USD"]["state"], "none")         # BLOCKED BY RISK — сценария для фьючерсов нет
        self.assertEqual(set(b), set(F.SYMBOLS))

    def test_open_position_after_pass(self):
        self.on()
        A.run(self.journal, QUOTES, clock=self.clock_fn)
        b = self.board()
        self.assertEqual(b["BTC/USD"]["state"], "open")
        self.assertEqual(b["BTC/USD"]["text"], "Позиция открыта в фьючерсах: LONG 4H")
        self.assertEqual(b["ETH/USD"]["text"], "Позиция открыта в фьючерсах: SHORT 1D")

    def test_pending_limit_order(self):
        self.on(entry="limit")
        quotes = dict(QUOTES, **{"BTC/USD": {"bid": 100.4, "ask": 100.5}})   # лимит LONG 100 ниже ASK — заявка ждёт
        A.run(self.journal, quotes, clock=self.clock_fn)
        b = self.board()
        self.assertEqual((b["BTC/USD"]["state"], b["BTC/USD"]["text"]),
                         ("pending", "Лимитная заявка в фьючерсах: LONG 4H"))

    def test_refused_shows_reason_and_retry(self):
        self.on(leverage=10, size=200)                          # $2000 > $1000 на позицию — отказ Risk Manager
        A.run(self.journal, QUOTES, clock=self.clock_fn)
        b = self.board()["BTC/USD"]
        self.assertEqual(b["state"], "refused")
        self.assertTrue(b["text"].startswith("Не открыта, повтор позже: "), b["text"])
        self.assertNotIn("временный отказ", b["text"])

    def test_done_after_position_closed(self):
        self.on()
        A.run(self.journal, QUOTES, clock=self.clock_fn)
        sim = F.FuturesSim(self.journal, clock=self.clock_fn)
        pid = next(p["position_id"] for p in sim.view(QUOTES)["open"] if p["symbol"] == "BTC/USD")
        sim.close(pid, QUOTES)
        b = self.board()["BTC/USD"]
        self.assertEqual(b["state"], "done")
        self.assertIn("ждёт следующей свечи", b["text"])

    def test_stale_migrated_and_old_claims_are_done(self):
        self.on()
        key = A.candidates(COINS)[0]["key"]
        for value in ("stale", "migrated", "claimed"):
            self.journal.set_setting("fut_auto:" + key, value, "t")
            self.assertEqual(self.board()["BTC/USD"]["state"], "done", value)

    def test_off_keeps_positions_and_hides_candidates(self):
        b = self.board()
        self.assertEqual((b["BTC/USD"]["state"], b["BTC/USD"]["text"]), ("off", "автоторговля фьючерсами выключена"))
        self.on()
        A.run(self.journal, QUOTES, clock=self.clock_fn)
        A.set_settings(self.journal, enabled=False, by="t")
        self.assertEqual(self.board()["BTC/USD"]["state"], "open")   # открытая позиция видна и при выключенной

    def test_manual_position_is_shown_as_manual(self):
        sim = F.FuturesSim(self.journal, clock=self.clock_fn)
        sim.open(symbol="SOL/USD", side="long", leverage=1, size=10, stop=19.0, take=22.0, quotes=QUOTES)
        b = self.board()["SOL/USD"]
        self.assertEqual((b["state"], b["text"]), ("open", "Позиция открыта в фьючерсах: LONG, вручную"))

    def test_board_is_read_only(self):
        self.on()
        F.FuturesSim(self.journal)
        db = self.journal._db()  # noqa: SLF001
        before = db.execute("SELECT COUNT(*) FROM settings").fetchone()[0]
        self.board()
        self.assertEqual(db.execute("SELECT COUNT(*) FROM settings").fetchone()[0], before)
        self.assertEqual(self.positions(), [])
        self.assertEqual(A.recent_log(self.journal), [])

    def test_texts_have_no_banned_words(self):
        self.on(leverage=10, size=200)
        A.run(self.journal, QUOTES, clock=self.clock_fn)
        for b in self.board().values():
            for w in ("покупай", "продавай", "входи", "сигнал"):
                self.assertNotIn(w, b["text"].lower())


class ViewTfStrategy(Env):
    """Экран «Демосчёт»: у позиции видны ТФ (из ключа сценария) и стратегия; у ручной — нет."""

    def test_agent_position_has_tf_and_strategy_manual_has_none(self):
        sc = scen("LONG SETUP", "long", 100.0, 98.0, 104.0)
        sc["strategy"] = "trend_pullback"
        self.journal.coins = lambda: {"BTC/USD": coin({"4h": sc})}
        self.on()
        A.run(self.journal, QUOTES, clock=self.clock_fn)
        sim = F.FuturesSim(self.journal, clock=self.clock_fn)
        sim.open(symbol="SOL/USD", side="long", leverage=1, size=10, stop=19.0, take=22.0, quotes=QUOTES)
        rows = {p["symbol"]: p for p in sim.view(QUOTES)["open"]}
        self.assertEqual((rows["BTC/USD"]["tf"], rows["BTC/USD"]["strategy"], rows["BTC/USD"]["source"]),
                         ("4h", "trend_pullback", "agent"))
        self.assertEqual((rows["SOL/USD"]["tf"], rows["SOL/USD"]["strategy"], rows["SOL/USD"]["source"]),
                         (None, None, "manual"))

    def test_tf_from_scenario_key(self):
        self.assertEqual(F.scenario_tf("BTC/USD:4h:short:1797163200000"), "4h")
        self.assertEqual(F.scenario_tf("BTC/USD:1d:long:1"), "1d")
        for bad in (None, "", "manual", "BTC/USD:7h:long:1"):
            self.assertIsNone(F.scenario_tf(bad), bad)


class FixedRiskAndTarget(Env):
    """Цель по R:R настроек (1:3 по умолчанию), предел ширины стопа по ТФ и фиксированный риск в долларах."""

    def one(self, tf="4h", stop=98.0, side="long"):
        entry = 100.0
        sc = scen("LONG SETUP" if side == "long" else "SHORT SETUP", side, entry, stop, 200.0 if side == "long" else 1.0)
        last = NOW_MS - 60_000 if tf in ("5m", "15m") else BAR   # короткие свежи только в течение своей свечи
        self.journal.coins = lambda: {"BTC/USD": coin({tf: sc}, last=last)}

    def pos(self):
        F.FuturesSim(self.journal)
        r = self.journal._db().execute(  # noqa: SLF001
            "SELECT entry_price, stop_price, take_price, notional_usd, margin_usd, qty FROM futures_positions").fetchall()
        return [tuple(x) for x in r]

    def run_once(self):
        return A.run(self.journal, QUOTES, clock=self.clock_fn)

    def test_default_target_is_one_to_three_from_fill_price(self):
        self.one(stop=98.0)
        self.on()
        self.assertEqual(A.settings(self.journal)["rr"], 3)
        self.run_once()
        e, st, tk, *_ = self.pos()[0]
        self.assertEqual((e, st), (100.0, 98.0))              # рынок: ASK 100
        self.assertAlmostEqual(tk, 106.0)                     # 100 + 3 × 2, цель сценария 200 не используется
        self.assertIn("цель 1:3", A.recent_log(self.journal)[0]["detail"])

    def test_one_to_two_and_short_side(self):
        self.one(stop=102.0, side="short")
        self.on(rr=2)
        self.run_once()
        e, st, tk, *_ = self.pos()[0]
        self.assertEqual(e, 99.9)                             # шорт по BID
        self.assertAlmostEqual(tk, 99.9 - 2 * (102.0 - 99.9))

    def test_limit_target_from_scenario_entry(self):
        self.one(stop=98.0)
        self.on(entry="limit")
        q = {**QUOTES, "BTC/USD": {"bid": 100.4, "ask": 100.5}}
        A.run(self.journal, q, clock=self.clock_fn)
        e, st, tk, *_ = self.pos()[0]
        self.assertEqual((e, tk), (100.0, 106.0))

    def test_target_helper(self):
        self.assertEqual(A.target(100.0, 98.0, "long", 3), 106.0)
        self.assertEqual(A.target(100.0, 102.0, "short", 2), 96.0)

    def test_stop_wider_than_limit_is_not_opened_market_retries(self):
        self.one(stop=96.5)                                   # 3,5% при пределе 4H 3%
        self.on()
        res = self.run_once()
        self.assertEqual((res["opened"], res["refused"]), (0, 1))
        self.assertEqual(self.pos(), [])
        detail = A.recent_log(self.journal)[0]["detail"]
        self.assertIn("шире предела 3% для 4H", detail)
        self.assertIn("10,5%", detail)                        # цель 1:3 была бы 10,5%
        self.assertIsNone(self.journal.get_setting("fut_auto:" + _key("BTC/USD", "4h", "long", BAR)))

    def test_stop_wider_than_limit_limit_entry_is_burned(self):
        self.one(stop=96.5)
        self.on(entry="limit")
        self.run_once()
        self.assertEqual(self.journal.get_setting("fut_auto:" + _key("BTC/USD", "4h", "long", BAR))["value"],
                         "rejected")

    def test_default_limits_per_timeframe(self):
        self.assertEqual(A.settings(self.journal)["stop_max"], {"5m": 1.2, "15m": 2.2, "4h": 3.0, "1d": 5.0})
        for tf, stop, opened in (("5m", 98.85, 1), ("5m", 98.75, 0), ("15m", 97.9, 1), ("15m", 97.7, 0), ("1d", 95.2, 1), ("1d", 94.8, 0)):
            with self.subTest(tf=tf, stop=stop):
                self.setUp()
                self.one(tf=tf, stop=stop)
                self.on(tfs=[tf])
                self.assertEqual(self.run_once()["opened"], opened)

    def test_custom_stop_limit_is_saved(self):
        s = self.on(stop_max={"4h": 4.0})
        self.assertEqual(s["stop_max"], {"5m": 1.2, "15m": 2.2, "4h": 4.0, "1d": 5.0})
        self.assertEqual(self.on(stop_max={"5m": 1.0})["stop_max"]["5m"], 1.0)
        self.one(stop=96.5)
        self.assertEqual(self.run_once()["opened"], 1)

    def test_fixed_dollar_risk_makes_stop_one_r(self):
        self.one(stop=98.0)                                   # стоп 2%: объём 15 / 0,02 = $750
        self.on(size_mode="risk_usd", size=15, leverage=5)
        self.run_once()
        e, st, tk, notional, margin, qty = self.pos()[0]
        self.assertAlmostEqual(notional, 750.0, delta=0.05)
        self.assertAlmostEqual(margin, 150.0)
        self.assertAlmostEqual(qty * (e - st), 15.0, delta=0.01)      # стоп = −1R = −$15 до комиссий
        self.assertAlmostEqual(qty * (tk - e), 45.0, delta=0.01)      # цель = +3R
        self.assertIn("риск $15,00 = 1R", A.recent_log(self.journal)[0]["detail"])

    def test_risk_is_the_same_for_any_stop_width(self):
        for stop in (99.0, 98.0, 97.2):
            with self.subTest(stop=stop):
                self.setUp()
                self.one(stop=stop)
                self.on(size_mode="risk_usd", size=8)
                self.run_once()
                e, st, _tk, _n, _m, qty = self.pos()[0]
                self.assertAlmostEqual(qty * (e - st), 8.0, delta=0.01)

    def test_risk_pct_of_deposit(self):
        self.one(stop=98.0)
        self.on(size_mode="risk_pct", size=0.15)              # 0,15% от $10 000 = $15
        self.run_once()
        e, st, *_r, qty = self.pos()[0]
        self.assertAlmostEqual(qty * (e - st), 15.0, delta=0.01)

    def test_position_limit_caps_volume_and_is_logged(self):
        self.one(stop=99.0)                                   # стоп 1%: нужно $1500, лимит позиции $1000
        self.on(size_mode="risk_usd", size=15)
        self.assertEqual(self.run_once()["opened"], 1)
        e, st, _tk, notional, _m, qty = self.pos()[0]
        self.assertLessEqual(notional, RK.MAX_POSITION_USD)
        self.assertAlmostEqual(qty * (e - st), 10.0, delta=0.01)
        self.assertIn("меньше заданного: лимит позиции $1,000", A.recent_log(self.journal)[0]["detail"])

    def test_risk_settings_validation(self):
        bad = [dict(size_mode="risk_usd", size=150), dict(size_mode="risk_pct", size=2), dict(rr=4), dict(rr="x"),
               dict(stop_max={"1h": 2}), dict(stop_max={"4h": 0}), dict(stop_max={"4h": 30}), dict(stop_max=[1]),
               dict(size_mode="shares")]
        for kw in bad:
            with self.subTest(kw=kw), self.assertRaises(F.FuturesError):
                A.set_settings(self.journal, **kw)

    def test_mode_switch_checks_stored_size(self):
        A.set_settings(self.journal, size_mode="usd", size=500, by="t")
        with self.assertRaises(F.FuturesError):
            A.set_settings(self.journal, size_mode="risk_usd", by="t")   # $500 риска больше дневного лимита

    def test_bad_stored_risk_values_fall_back(self):
        self.journal.set_setting(A.KEY_RR, "5", "t")
        self.journal.set_setting(A.KEY_STOP_MAX, "{oops", "t")
        self.journal.set_setting(A.KEY_MODE, "risk_pct", "t")
        self.journal.set_setting(A.KEY_SIZE, "50", "t")
        with self.assertLogs("signal_desk.futures_auto", "WARNING"):
            s = A.settings(self.journal)
        self.assertEqual((s["rr"], s["stop_max"]["4h"], s["size_mode"], s["size"]), (3, 3.0, "usd", 10.0))


class LeverageGuardAndCards(FixedRiskAndTarget):
    """Плечо до 20x с защитой от близкой ликвидации; карточка решения — одна на сценарий, в Telegram по переключателю."""

    def rich(self, stop=98.0, tf="4h"):
        sc = scen("LONG SETUP", "long", 100.0, stop, 200.0)
        sc["strategy"] = "trend_pullback"
        state = {"scenario": sc, "last_close_ms": BAR, "trend": "восходящий", "resistances": [107.0, 110.0],
                 "ta": {"structure": "вершины и впадины растут — восходящая структура", "structure_dir": 1,
                        "sweep": {"bias": 1, "level": 98.5, "text": "Вынос стопов снизу под 98,5, закрытие вернулось"},
                        "figures": [{"title": "Двойное дно", "status": "forming", "bias": 1}],
                        "position": "S1", "position_text": "у поддержки S1"}}
        self.journal.coins = lambda: {"BTC/USD": {"tfs": {tf: state}}}

    def test_safe_leverage_keeps_liquidation_far(self):
        for stop_px in (2.0, 3.0, 5.0, 8.0):
            lev, note = A.safe_leverage("long", 100.0, stop_px, 20)
            self.assertGreaterEqual(100.0 - F.liquidation_price("long", 100.0, lev), A.LIQ_GAP * stop_px)
            higher = [x for x in F.LEVERAGES if lev < x <= 20]
            if higher:
                self.assertLess(100.0 - F.liquidation_price("long", 100.0, higher[0]), A.LIQ_GAP * stop_px)
                self.assertIn(f"плечо снижено с 20x до {lev}x", note)
            else:
                self.assertIsNone(note)

    def test_twenty_x_is_lowered_for_wide_stop(self):
        self.one(tf="1d", stop=95.0)                        # стоп 5%: при 20x ликвидация около 4,5%
        self.on(leverage=20)
        self.assertEqual(self.run_once()["opened"], 1)
        lev = self.journal._db().execute("SELECT leverage FROM futures_positions").fetchone()[0]  # noqa: SLF001
        self.assertLess(lev, 20)
        self.assertIn(f"плечо снижено с 20x до {lev}x", A.recent_log(self.journal)[0]["detail"])

    def test_card_is_saved_with_levels_and_reasons(self):
        self.rich()
        self.on(size_mode="risk_usd", size=15)
        self.run_once()
        pid = self.journal._db().execute("SELECT position_id FROM futures_positions").fetchone()[0]  # noqa: SLF001
        card = A.card_for(self.journal, pid)
        text = "\n".join(card["lines"])
        for part in ("BTC/USD", "LONG (плечо x1 · демо · 4H)", "Вход: 100,00", "Цель 1 (1:3): 106,00",
                     "Цель 2 (уровень, ориентир): 107,00", "Стоп: 98 (−2% · риск $15,00)", "Почему принято решение:",
                     "Тренд / структура: 4H — тренд восходящий", "вынос стопов снизу", "двойное дно", "ликвидация"):
            self.assertIn(part, text)
        for w in ("покупай", "продавай", "входи", "сигнал"):
            self.assertNotIn(w, text.lower())

    def test_telegram_off_never_sends_even_after_switch_on(self):
        self.rich()
        self.on()
        self.run_once()
        A.set_settings(self.journal, tg=True, by="t")
        self.assertEqual(A.cards_to_send(self.journal, NOW_MS), [])

    def test_telegram_one_message_per_scenario(self):
        self.rich()
        self.on(tg=True)
        self.run_once()
        pending = A.cards_to_send(self.journal, NOW_MS)
        self.assertEqual(len(pending), 1)
        self.assertIn("Почему принято решение", pending[0][1])
        A.card_sent(self.journal, pending[0][0], NOW_MS)
        self.run_once()
        self.assertEqual(A.cards_to_send(self.journal, NOW_MS), [])
        n = self.journal._db().execute("SELECT count(*) FROM futures_cards").fetchone()[0]  # noqa: SLF001
        self.assertEqual(n, 1)

    def test_old_unsent_card_is_dropped(self):
        self.rich()
        self.on(tg=True)
        self.run_once()
        self.assertEqual(A.cards_to_send(self.journal, NOW_MS + A.TG_WINDOW_MS + 1), [])

    def test_tg_setting_validation(self):
        with self.assertRaises(F.FuturesError):
            A.set_settings(self.journal, tg="yes")
        self.assertFalse(A.settings(self.journal)["tg"])
        self.assertEqual(A.settings(self.journal)["leverages"], [1, 2, 3, 5, 10, 15, 20])


class Lifecycle(LeverageGuardAndCards):
    """Telegram: шапка карточки (лимитная заявка или позиция открыта) и по одному короткому уведомлению о судьбе
    заявки и сделки — исполнена, отменена, закрыта по цели или стопу. Только для карточек, ушедших в Telegram."""

    LIMIT_Q = {**QUOTES, "BTC/USD": {"bid": 100.4, "ask": 100.5}}

    def sim(self):
        return F.FuturesSim(self.journal, clock=self.clock_fn)

    def opened(self, entry="market", quotes=None):
        self.rich()
        self.on(tg=True, entry=entry)
        A.run(self.journal, quotes or QUOTES, clock=self.clock_fn)
        (key, text), = A.outbox(self.journal, NOW_MS)
        A.outbox_sent(self.journal, key, NOW_MS)
        pid = self.journal._db().execute("SELECT position_id FROM futures_positions").fetchone()[0]  # noqa: SLF001
        return pid, text

    def tick(self, bid, ask, dt_ms):
        self.sim().tick({**QUOTES, "BTC/USD": {"bid": bid, "ask": ask}}, now_ms=NOW_MS + dt_ms)

    def test_market_card_says_position_open(self):
        _, text = self.opened()
        self.assertTrue(text.startswith("✅ ПОЗИЦИЯ ОТКРЫТА\n"))
        self.assertEqual(A.outbox(self.journal, NOW_MS), [])

    def test_limit_card_says_order_waits_with_its_term(self):
        pid, text = self.opened("limit", self.LIMIT_Q)
        p = self.sim().get(pid)
        minutes = (p["expires_at_ms"] - p["created_at_ms"]) // 60_000
        self.assertTrue(text.startswith(f"⏳ ЛИМИТНАЯ ЗАЯВКА (ждёт цену входа, срок {minutes} мин)\n"))

    def test_limit_fill_then_take_two_notices_in_order_once(self):
        pid, _ = self.opened("limit", self.LIMIT_Q)
        self.tick(99.9, 100.0, 60_000)                       # лимит 100 исполнился
        self.tick(106.0, 106.1, 120_000)                     # цель 106
        out = A.outbox(self.journal, NOW_MS + 130_000)
        self.assertEqual([k for k, _ in out], [f"fill:{pid}", f"end:{pid}"])
        fill, end = out[0][1], out[1][1]
        self.assertEqual(fill.splitlines(), ["✅ ЗАЯВКА ИСПОЛНЕНА → позиция открыта", "BTC/USD LONG · 4H · демо",
                                             "Вход 100,00 · стоп 98 · цель 106,00"])
        self.assertEqual(end.splitlines()[:2], ["🎯 ЗАКРЫТО ПО ЦЕЛИ", "BTC/USD LONG · 4H · демо"])
        net = self.sim().get(pid)["net_pnl_usd"]
        self.assertGreater(net, 0)
        self.assertIn(f"100,00 → 106,00 · чистый PnL +${net:,.2f}".replace(".", ","), end)
        for k, _ in out:
            A.outbox_sent(self.journal, k, NOW_MS + 130_000)
        self.assertEqual(A.outbox(self.journal, NOW_MS + 140_000), [])

    def test_stop_close_shows_net_loss(self):
        pid, _ = self.opened()
        self.tick(97.9, 98.0, 60_000)
        (key, text), = A.outbox(self.journal, NOW_MS + 70_000)
        self.assertEqual(key, f"end:{pid}")
        self.assertTrue(text.startswith("🛑 ЗАКРЫТО ПО СТОПУ\nBTC/USD LONG · 4H · демо\n100,00 → 97,9"))
        self.assertIn("чистый PnL −$", text)
        self.assertRegex(text, r"\(−\d+,\d\d%\)$")

    def test_expired_limit_says_why(self):
        pid, _ = self.opened("limit", self.LIMIT_Q)
        p = self.sim().get(pid)
        minutes = (p["expires_at_ms"] - p["created_at_ms"]) // 60_000
        self.tick(100.4, 100.5, p["expires_at_ms"] - NOW_MS)
        (key, text), = A.outbox(self.journal, p["expires_at_ms"] + 1000)
        self.assertEqual(text.splitlines(), ["❌ ЗАЯВКА ОТМЕНЕНА", "BTC/USD LONG · 4H · демо",
                                             f"Причина: истёк срок {minutes} мин, цена не дошла до входа"])

    def test_unfilled_limit_has_no_fill_notice_even_with_huge_window(self):
        pid, _ = self.opened("limit", self.LIMIT_Q)
        self.sim().cancel(pid, now_ms=NOW_MS + 60_000)
        win = A.TG_WINDOW_MS
        try:
            A.TG_WINDOW_MS = 10 ** 13                        # окно больше эпохи: since < 0, filled_at_ms пуст
            self.assertEqual([k for k, _ in A.outbox(self.journal, NOW_MS + 70_000)], [f"end:{pid}"])
        finally:
            A.TG_WINDOW_MS = win

    def test_owner_cancel_reason(self):
        pid, _ = self.opened("limit", self.LIMIT_Q)
        self.sim().cancel(pid, now_ms=NOW_MS + 60_000)
        (_, text), = A.outbox(self.journal, NOW_MS + 70_000)
        self.assertIn("Причина: отменено владельцем", text)

    def test_no_notice_without_sent_card_or_after_window(self):
        self.rich()
        self.on()                                            # Telegram выключен: карточка помечена «не отправлять»
        self.run_once()
        A.set_settings(self.journal, tg=True, by="t")
        self.tick(97.9, 98.0, 60_000)
        self.assertEqual(A.outbox(self.journal, NOW_MS + 70_000), [])

    def test_old_event_is_not_sent_after_outage(self):
        self.opened()
        self.tick(97.9, 98.0, 60_000)
        self.assertEqual(A.outbox(self.journal, NOW_MS + 60_000 + A.TG_WINDOW_MS + 1), [])

    def test_no_notices_when_telegram_switched_off(self):
        self.opened()
        self.tick(97.9, 98.0, 60_000)
        A.set_settings(self.journal, tg=False, by="t")
        self.assertEqual(A.outbox(self.journal, NOW_MS + 70_000), [])

    def test_notice_texts_have_no_banned_words(self):
        pid, _ = self.opened("limit", self.LIMIT_Q)
        self.tick(99.9, 100.0, 60_000)
        self.tick(97.9, 98.0, 120_000)
        for _, t in A.outbox(self.journal, NOW_MS + 130_000):
            for w in ("покупай", "продавай", "входи", "сигнал"):
                self.assertNotIn(w, t.lower())

    def test_money_format_with_thousands(self):
        from signal_desk import decision_card as DC
        p = {"symbol": "BTC/USD", "side": "short", "scenario": "BTC/USD:15m:short:1", "status": F.CLOSED,
             "exit_reason": "take", "entry_price": 90000.0, "exit_price": 87000.0, "net_pnl_usd": 1234.5,
             "margin_usd": 1000.0}
        self.assertEqual(DC.end_text(p).splitlines()[1:], ["BTC/USD SHORT · 15M · демо",
                                                           "90 000,00 → 87 000,00 · чистый PnL +$1 234,50 (+123,45%)"])

    def test_pending_tab_lists_expired_and_cancelled_for_a_day(self):
        pid, _ = self.opened("limit", self.LIMIT_Q)
        p = self.sim().get(pid)
        self.tick(100.4, 100.5, p["expires_at_ms"] - NOW_MS)
        self.clock["t"] = p["expires_at_ms"] / 1000 + 3600
        ended = self.sim().view(QUOTES)["ended"]
        self.assertEqual([(e["position_id"], e["tf"]) for e in ended], [(pid, "4h")])
        self.assertIn("цена не дошла до входа", ended[0]["reason"])
        self.clock["t"] = p["expires_at_ms"] / 1000 + 25 * 3600
        self.assertEqual(self.sim().view(QUOTES)["ended"], [])


class CoinChoice(FixedRiskAndTarget):
    """До 10 ликвидных монет: агенты торгуют только выбранными в настройках; по умолчанию — BTC, ETH, SOL, XRP."""

    def link(self, spread=False):
        sc = scen("LONG SETUP", "long", 10.0, 9.8, 20.0)
        self.journal.coins = lambda: {"LINK/USD": coin({"4h": sc})}
        ask = 10.0
        return {**QUOTES, "LINK/USD": {"bid": ask - (0.06 if spread else 0.001), "ask": ask}}

    def test_ten_liquid_coins_four_on_by_default(self):
        self.assertEqual([s.split("/")[0] for s in F.SYMBOLS],
                         ["BTC", "ETH", "SOL", "XRP", "LINK", "LTC", "AVAX", "DOGE", "UNI", "BCH"])
        self.assertEqual(A.settings(self.journal)["coins"], ["BTC/USD", "ETH/USD", "SOL/USD", "XRP/USD"])

    def test_not_chosen_coin_is_not_traded(self):
        q = self.link()
        self.on(universe="list")
        self.assertEqual(A.run(self.journal, q, clock=self.clock_fn)["opened"], 0)
        self.assertEqual(A.board(self.journal, self.journal.coins())["LINK/USD"]["text"],
                         "монета не выбрана в настройках агентов")

    def test_chosen_coin_is_traded_with_the_spread_filter(self):
        self.on(coins=["BTC/USD", "LINK/USD"])
        self.assertEqual(A.run(self.journal, self.link(), clock=self.clock_fn)["opened"], 1)
        self.assertEqual(self.journal._db().execute("SELECT symbol FROM futures_positions").fetchone()[0],  # noqa: SLF001
                         "LINK/USD")

    def test_wide_spread_still_blocks_new_coin(self):
        self.on(coins=["LINK/USD"])
        self.assertEqual(A.run(self.journal, self.link(spread=True), clock=self.clock_fn)["opened"], 0)
        self.assertIn("спред", A.recent_log(self.journal)[0]["detail"])

    def test_coin_setting_validation(self):
        for bad in ([], ["PEPE/USD"], "BTC/USD"):
            with self.subTest(bad=bad), self.assertRaises(F.FuturesError):
                A.set_settings(self.journal, coins=bad)
        self.assertEqual(A.set_settings(self.journal, coins=["BCH/USD", "BTC/USD"])["coins"], ["BTC/USD", "BCH/USD"])
