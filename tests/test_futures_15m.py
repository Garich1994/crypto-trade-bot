"""Автоторговля на 15M и защита от ложных стопов.

Регрессия (production, 17.12.2026): в стакане SOL на одну проверку разошлись заявки (bid 55.53, ask 59.46), сделок не
было, цена стояла около 56.14. Симулятор закрыл шорт по 59.46 при стопе 56.48. Котировки, свечи и часы — подставные.
"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from signal_desk import fast_scan as FS
from signal_desk import futures as F
from signal_desk import futures_auto as A
from signal_desk import risk as RK
from signal_desk.store import Journal

T0 = 1_797_000_000
M15 = 15 * 60_000
NOW = T0 * 1000
OK = {"SOL/USD": {"bid": 56.10, "ask": 56.16}}
GLITCH = {"SOL/USD": {"bid": 55.53, "ask": 59.46}}


class Env(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.journal = Journal(Path(self.tmp) / "journal.db")
        self.clock = {"t": T0}
        self.now = lambda: self.clock["t"]
        self.rm = RK.RiskManager(self.journal, gemini_path=Path(self.tmp) / "none.db", clock=self.now)
        self.sim = F.FuturesSim(self.journal, clock=self.now, risk=self.rm)

    def tearDown(self):
        self.journal.close()

    def row(self, pid: str) -> dict:
        return self.sim._all("WHERE position_id=?", (pid,))[0]  # noqa: SLF001

    def short(self, **kw) -> str:
        a = dict(symbol="SOL/USD", side="short", leverage=5, size=100, stop=56.4839, take=47.8652,
                 quotes={"SOL/USD": {"bid": 53.6, "ask": 53.65}}, now_ms=NOW)
        return self.sim.open(**{**a, **kw})["position_id"]


class FalseStops(Env):
    def test_one_abnormal_quote_does_not_close_the_position(self):
        pid = self.short()
        self.assertEqual(self.sim.tick(GLITCH, NOW + 15_000)["events"], [])
        self.assertEqual(self.sim.tick(OK, NOW + 30_000)["events"], [])
        self.assertEqual(self.row(pid)["status"], F.OPEN)

    def test_normal_quote_resets_the_waiting_time(self):
        pid = self.short()
        self.sim.tick(GLITCH, NOW + 15_000)
        self.sim.tick(OK, NOW + 30_000)
        late = NOW + 30_000 + F.WIDE_CONFIRM_MS
        self.assertEqual(self.sim.tick(GLITCH, late)["events"], [])      # отсчёт начался заново
        self.assertEqual(self.row(pid)["status"], F.OPEN)

    def test_lasting_wide_spread_still_closes_by_stop(self):
        """Настоящий разрыв ликвидности стоп не отменяет: после WIDE_CONFIRM_MS позиция закрывается."""
        pid = self.short()
        self.sim.tick(GLITCH, NOW + 15_000)
        ev = self.sim.tick(GLITCH, NOW + 15_000 + F.WIDE_CONFIRM_MS)["events"]
        self.assertEqual([e["event"] for e in ev], ["stop"])
        self.assertEqual(self.row(pid)["status"], F.CLOSED)

    def test_real_stop_with_normal_spread_is_immediate(self):
        self.short()
        ev = self.sim.tick({"SOL/USD": {"bid": 56.50, "ask": 56.55}}, NOW + 15_000)["events"]
        self.assertEqual([e["event"] for e in ev], ["stop"])

    def test_abnormal_quote_neither_fills_a_limit_nor_opens(self):
        pid = self.short(entry_mode="limit", limit_price=54.0)
        wide = {"SOL/USD": {"bid": 54.1, "ask": 56.2}}
        self.assertEqual(self.sim.tick(wide, NOW + 15_000)["events"], [])
        self.assertEqual(self.row(pid)["status"], F.PENDING)
        with self.assertRaises(F.FuturesRetry):
            self.sim.open(symbol="SOL/USD", side="long", leverage=1, size=10, stop=50, take=70, quotes=GLITCH, now_ms=NOW)


def coin15(side: str, entry: float, stop: float, take: float, last: int = NOW - 60_000) -> dict:
    return {"scenario": {"status": side.upper() + " SETUP", "direction": side, "entry": entry, "stop": stop, "take": take,
                         "strategy": "trend_pullback"}, "last_close_ms": last}


BTC = {"BTC/USD": {"bid": 99.99, "ask": 100.0}}


class Auto15m(Env):
    def setUp(self):
        super().setUp()
        self.journal.coins = lambda: {}
        A.set_settings(self.journal, enabled=True, by="t")
        self.journal.set_setting("futures_profile", "virtual", "t")

    def put(self, sym: str, st: dict) -> None:
        self.journal.put_fast(sym, "15m", st["last_close_ms"], st)

    def run_auto(self, quotes=None):
        return A.run(self.journal, quotes or BTC, clock=self.now)

    def test_15m_scenario_opens_with_its_timeframe(self):
        self.put("BTC/USD", coin15("long", 100.0, 99.0, 102.0))
        self.assertEqual(self.run_auto()["opened"], 1)
        p = self.sim.view(BTC)["open"][0]
        self.assertEqual((p["tf"], p["strategy"], p["side"]), ("15m", "trend_pullback", "long"))
        self.assertEqual(self.run_auto()["opened"], 0)                   # одна свеча — одна попытка

    def test_old_15m_candle_is_not_executed(self):
        self.put("BTC/USD", coin15("long", 100.0, 99.0, 102.0, last=NOW - 21 * 60_000))
        self.assertEqual(self.run_auto()["opened"], 0)
        self.assertIn("допустимо для 15m — до 0.35 ч", A.recent_log(self.journal)[0]["detail"])

    def test_scan_late_by_a_few_minutes_is_still_fresh(self):
        """Регрессия: разбор 15M приходит через 1–3 мин после закрытия, и сценарий 0,3 ч ложно считался устаревшим."""
        self.put("BTC/USD", coin15("long", 100.0, 99.0, 102.0, last=NOW - 18 * 60_000))
        self.assertEqual(self.run_auto()["opened"], 1)

    def test_timeframe_can_be_switched_off(self):
        self.put("BTC/USD", coin15("long", 100.0, 99.0, 102.0))
        self.assertEqual(A.settings(self.journal)["tfs"], ["15m", "4h", "1d"])
        self.assertEqual(A.set_settings(self.journal, tfs=["4h"], by="t")["tfs"], ["4h"])
        self.assertEqual(self.run_auto()["opened"], 0)
        for bad in ([], ["1h"], "15m", [15]):
            with self.subTest(bad=bad), self.assertRaises(F.FuturesError):
                A.set_settings(self.journal, tfs=bad, by="t")

    def test_spread_too_large_for_the_stop_is_refused_but_can_repeat(self):
        """У XRP спред около 0,4%: при стопе 1% он съедает больше четверти риска."""
        self.put("XRP/USD", coin15("long", 1.0, 0.99, 1.02))
        wide = {"XRP/USD": {"bid": 0.996, "ask": 1.0}}
        self.assertEqual(self.run_auto(wide)["opened"], 0)
        self.assertIn("спред", A.recent_log(self.journal)[0]["detail"])
        self.assertEqual(self.run_auto({"XRP/USD": {"bid": 0.9995, "ask": 1.0}})["opened"], 1)

    def test_limit_order_lifetime_per_timeframe(self):
        """5M — 20 минут (4 свечи), 15M и 4H — 60 минут (таймаут настроек)."""
        for tf, minutes in (("5m", 20), ("15m", 60), ("4h", 60)):
            with self.subTest(tf=tf):
                self.setUp()
                A.set_settings(self.journal, entry="limit", tfs=["5m", "15m", "4h"], tg=True, by="t")
                self.journal.put_fast("BTC/USD", tf, NOW - 60_000, coin15("long", 99.9, 99.0, 102.0))
                self.assertEqual(self.run_auto()["opened"], 1)
                p = self.sim._all()[0]  # noqa: SLF001
                self.assertEqual(p["expires_at_ms"] - p["created_at_ms"], minutes * 60_000)
                self.assertIn(f"срок {minutes} мин", A.cards_to_send(self.journal, NOW)[0][1])
                far = {"BTC/USD": {"bid": 100.5, "ask": 100.51}}
                self.assertEqual(self.sim.tick(far, p["expires_at_ms"] - 1)["events"], [])
                self.sim.tick(far, p["expires_at_ms"])
                self.assertEqual(self.sim.get(p["position_id"])["status"], F.EXPIRED)

    def test_5m_scenario_is_fresh_for_seven_minutes(self):
        A.set_settings(self.journal, tfs=["5m"], by="t")
        for age, opened in ((7 * 60_000 - 1000, 1), (7 * 60_000, 0)):
            with self.subTest(age=age):
                self.setUp()
                A.set_settings(self.journal, tfs=["5m"], by="t")
                self.journal.put_fast("BTC/USD", "5m", NOW - age, coin15("long", 100.0, 99.0, 102.0, last=NOW - age))
                self.assertEqual(self.run_auto()["opened"], opened)

    def test_5m_is_off_until_chosen_in_settings(self):
        self.journal.put_fast("BTC/USD", "5m", NOW - 60_000, coin15("long", 100.0, 99.0, 102.0))
        self.assertEqual(self.run_auto()["opened"], 0)
        A.set_settings(self.journal, tfs=["5m", "15m"], by="t")
        self.assertEqual(self.run_auto()["opened"], 1)
        self.assertEqual(self.sim.view(BTC)["open"][0]["tf"], "5m")

    def test_5m_labels_in_card_notices_and_time_exit(self):
        A.set_settings(self.journal, entry="limit", tfs=["5m"], tg=True, by="t")
        self.journal.put_fast("BTC/USD", "5m", NOW - 60_000, coin15("long", 99.9, 99.0, 103.0))
        self.run_auto()
        key, card = A.cards_to_send(self.journal, NOW)[0]
        self.assertIn("демо · 5M", card)
        A.card_sent(self.journal, key, NOW)
        filled = NOW + 15_000
        self.sim.tick({"BTC/USD": {"bid": 99.7, "ask": 99.71}}, filled)
        ev = self.sim.tick(BTC, filled + 48 * 5 * 60_000)["events"]
        self.assertEqual([e["event"] for e in ev], ["срок 48 свечей 5M"])
        texts = [t for _, t in A.notices_to_send(self.journal, filled + 48 * 5 * 60_000)]
        self.assertTrue(any("BTC/USD LONG · 5M" in t and "ЗАКРЫТО ПО СРОКУ (48 свечей 5M)" in t for t in texts), texts)

    def test_15m_position_closes_after_48_candles_and_4h_does_not(self):
        self.put("BTC/USD", coin15("long", 100.0, 99.0, 102.0))
        self.run_auto()
        end = NOW + 48 * M15
        self.assertEqual(self.sim.tick(BTC, end - 1)["events"], [])
        ev = self.sim.tick(BTC, end)["events"]
        self.assertEqual([(e["event"], e["exit_price"]) for e in ev], [("срок 48 свечей 15M", 99.99)])
        pid = self.sim.open(symbol="BTC/USD", side="long", leverage=1, size=10, stop=99, take=102, quotes=BTC,
                            now_ms=NOW, source="agent", scenario=f"BTC/USD:4h:long:{NOW}")["position_id"]
        self.sim.tick(BTC, end)
        self.assertEqual(self.row(pid)["status"], F.OPEN)

    def test_changing_amount_in_the_reason_does_not_flood_the_log(self):
        """Регрессия: 2801 запись «отказ» — в тексте дневного лимита каждый раз другая сумма."""
        c = {"key": "k", "symbol": "BTC/USD", "side": "long", "tf": "15m"}
        A._ensure(self.journal)  # noqa: SLF001
        for i, text in enumerate(("дневной результат $-119.40 при лимите −$100", "дневной результат $-121.07 при лимите −$100",
                                  "нет котировки BTC/USD")):
            A._log_retry(self.journal, c, text, NOW + i)  # noqa: SLF001
        self.assertEqual(len(A.recent_log(self.journal)), 2)

    def test_board_shows_the_15m_scenario(self):
        self.put("BTC/USD", coin15("long", 100.0, 99.0, 102.0))
        b = A.board(self.journal, A.coins_state(self.journal))["BTC/USD"]
        self.assertEqual((b["state"], b["tf"]), ("waiting", "15m"))


class FakeData:
    """Свечи 15M с ровным трендом; последняя закрытая свеча приходит, когда `lag` снят."""
    def __init__(self, clock):
        self.clock, self.lag, self.calls = clock, False, []

    def bars(self, symbols, tf, start_ms, end_ms=None, **_):
        self.calls.append((tuple(symbols), tf))
        last = int(self.clock() * 1000) // M15 * M15 - M15 - (M15 if self.lag else 0)
        out = {}
        for s in symbols:
            rows, t, px = [], last - 399 * M15, 100.0
            while t <= last:
                c = px + (0.12 if (t // M15) % 5 else -0.25)
                rows.append([t, px, max(px, c) + 0.1, min(px, c) - 0.1, c, 5.0])
                t, px = t + M15, c
            out[s] = [r for r in rows if r[0] >= start_ms]
        return out

    def orderbooks(self, symbols):
        return {s: {"bid": 99.99, "ask": 100.0, "spread_bps": 1.0, "t_ms": int(self.clock() * 1000)} for s in symbols}


class Scan15m(Env):
    def setUp(self):
        super().setUp()
        self.clock["t"] = T0 // 900 * 900 + 70                            # 70 с после закрытия свечи
        self.data = FakeData(self.now)

    def scan(self):
        return FS.scan(self.journal, self.data, clock=self.now, tfs=("15m",))

    def test_every_main_coin_gets_a_state_once_per_candle(self):
        self.scan()
        st = self.journal.fast_states()
        self.assertEqual(sorted(st), sorted(F.SYMBOLS))
        self.assertEqual(st["BTC/USD"]["15m"]["last_close_ms"], T0 // 900 * 900 * 1000)
        self.assertIn("trend", st["BTC/USD"]["15m"])
        n = len(self.data.calls)
        self.assertEqual(self.scan()["status"], "skipped")
        self.assertEqual(len(self.data.calls), n)                         # до следующей свечи запросов нет

    def test_late_candle_is_requested_again(self):
        self.data.lag = True
        self.scan()
        self.data.lag = False
        self.clock["t"] += 60
        self.scan()
        self.assertEqual(self.journal.fast_states()["BTC/USD"]["15m"]["last_close_ms"], T0 // 900 * 900 * 1000)

    def test_costs_follow_the_futures_profile_not_spot(self):
        self.journal.set_setting("futures_profile", "virtual", "t")
        self.scan()
        pct = self.journal.fast_states()["BTC/USD"]["15m"]["costs_round_trip_pct"]
        self.assertLess(pct, 0.2)                                         # 2×0,05% + проскальзывание, не 0,5% спота


if __name__ == "__main__":
    unittest.main()
