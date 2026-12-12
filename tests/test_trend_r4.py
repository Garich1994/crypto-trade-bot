"""Проверка вперёд R4 (тренд BTC/ETH, M5_L28): поддельные часы и площадки, без сети.

Проверяется: срабатывание в понедельник (после START_DELAY), идемпотентность и перезапуск, пропущенная неделя и
исполнение с опозданием в ту же неделю, смена состояния, выключатель автоторговли, аварийная остановка, лимиты,
отсутствие заглядывания (только свеча воскресенья), обе площадки (виртуальный контур Gemini `trend`, paper Alpaca),
карточка «Демосчёта» и HTTP.
"""
from __future__ import annotations

import os
import shutil
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from tests.helpers import fresh_env  # noqa: F401

from market_data import source_policy as SP
from signal_desk import data
from signal_desk import trend_r4 as R4
from signal_desk.store import Journal
from tests.test_signal_desk import OWNER, FakeAdapter, FakeMarket, run

DAY, WEEK = R4.DAY_MS, R4.WEEK_MS
MON = 1_796_601_600_000 + WEEK            # понедельник 2026-12-14 00:00 UTC
T0 = MON + R4.START_DELAY_MS + 30_000     # первый запуск после понедельника


def day_rows(end_ms: int, price, start_ms: int | None = None) -> list:
    """Свечи 1D с открытием от start_ms до end_ms включительно; price(t) — цена закрытия свечи с открытием t."""
    start = start_ms if start_ms is not None else end_ms - 80 * DAY
    return [[t, price(t), price(t) * 1.01, price(t) * 0.99, price(t), 10.0] for t in range(start, end_ms + 1, DAY)]


def trend(up_weeks: set[int] | None = None, base: int = MON):
    """Закрытия воскресений: для недели W (понедельник) доходность за 28 дней ровно +10%, если W в up_weeks, иначе −10%."""
    up_weeks = up_weeks if up_weeks is not None else {base}
    marks = {}
    for k in range(-12, 12):
        w = base + k * WEEK
        marks[w - DAY] = marks.get(w - DAY - 4 * WEEK, 100.0) * (1.1 if w in up_weeks else 0.9)

    def price(t):
        return marks.get(t, 100.0)
    return price


class FakeLeg:
    venue, name, prefix = "gemini", "fake", "pp_r4_"

    def __init__(self, clock):
        self.clock = clock
        self.price = trend()
        self.pos: list[dict] = []
        self.opens: list[tuple] = []
        self.closes: list[str] = []
        self.why = None
        self.limit = None
        self.fail_open = None
        self.open_then_fail = False

    def symbol(self, c):
        return c + "USD"

    def taker(self):
        return 0.012

    def unavailable(self):
        return self.why

    async def daily(self, coins, week_ms):
        now = int(self.clock() * 1000)
        rows = [r for r in day_rows(now // DAY * DAY + 3 * DAY, self.price) if r[0] + DAY <= now]
        return {c: rows for c in coins}

    def positions(self):
        return [dict(p) for p in self.pos]

    def limits_reason(self, usd, st):
        return self.limit

    def reconcile(self):
        return None

    async def open(self, coin, usd, pid, reason):
        self.opens.append((coin, usd, pid))
        if self.fail_open:
            raise RuntimeError(self.fail_open)
        self.pos.append({"position_id": pid, "coin": coin, "symbol": coin + "USD", "status": "open", "qty": usd / 100,
                         "entry": 100.0, "cost": usd, "entry_fee": usd * 0.012, "exit": None, "exit_fee": 0.0,
                         "gross": None, "net": None, "opened_at_ms": int(self.clock() * 1000), "closed_at_ms": None})
        if self.open_then_fail:
            raise RuntimeError("связь потеряна после исполнения")
        return {"status": "open", "price": 100.0, "qty": usd / 100, "fee": usd * 0.012}

    async def close(self, pos, reason):
        self.closes.append(pos["position_id"])
        for p in self.pos:
            if p["position_id"] == pos["position_id"]:
                p.update(status="closed", exit=101.0, exit_fee=1.2, gross=p["qty"] * 1.0,
                         net=p["qty"] * 1.0 - p["entry_fee"] - 1.2, closed_at_ms=int(self.clock() * 1000))
        return {"status": "closed", "price": 101.0, "qty": pos["qty"], "fee": 1.2}

    async def marks(self, coins):
        return {c: 105.0 for c in coins}


class Base(unittest.TestCase):
    auto = "1"

    def setUp(self):
        fresh_env()
        self.tmp = Path(tempfile.mkdtemp())
        self._env = mock.patch.dict(os.environ, {"OWNER_TELEGRAM_IDS": str(OWNER), "SIGNAL_DESK_AUTO_EXEC": self.auto,
                                                 "PRIVATE_PAPER_DB_PATH": str(self.tmp / "pp.db")})
        self._env.start()
        self.journal = Journal(self.tmp / "sd.db")
        self.now = T0
        self.leg = FakeLeg(lambda: self.now / 1000)
        data.reset()

    def tearDown(self):
        self.journal.close()
        self._env.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def r4(self, legs=None):
        return R4.TrendR4(OWNER, journal=self.journal, legs=legs or [self.leg], clock=lambda: self.now / 1000)

    def tick(self, legs=None):
        return run(self.r4(legs).tick())

    def rows(self, venue="gemini"):
        return {(r["week_ms"], r["coin"]): r for r in self.journal.r4_list(venue)}


class RuleTests(Base):
    def test_week_boundary_and_next_decision(self):
        self.assertEqual(R4.week_of(MON + 30_000), MON - WEEK)            # до START_DELAY — ещё прошлая неделя
        self.assertEqual(R4.week_of(MON + R4.START_DELAY_MS), MON)
        self.assertEqual(R4.week_of(MON + 6 * DAY), MON)
        self.assertEqual(time.gmtime(MON / 1000).tm_wday, 0)
        self.assertEqual(R4.next_decision_ms(T0), MON + WEEK + R4.START_DELAY_MS)

    def test_signal_uses_only_sunday_closed_candle(self):
        price = trend({MON})
        rows = day_rows(MON + 3 * DAY, price)                             # есть понедельник и дальше
        rows[-4][4] = 1.0                                                 # понедельник: обвал — не должен влиять
        sig, why = R4.signal(rows, MON)
        self.assertIsNone(why)
        self.assertEqual((sig["sun_ms"], sig["ref_ms"]), (MON - DAY, MON - DAY - 28 * DAY))
        self.assertAlmostEqual(sig["ret28"], 0.10)
        self.assertEqual(sig["target"], "in")
        no_sun = [r for r in rows if r[0] != MON - DAY]
        sig, why = R4.signal(no_sun, MON)                                 # свечи воскресенья нет — решения нет,
        self.assertIsNone(sig)                                            # даже если более поздние свечи есть
        self.assertIn("воскресенье", why)
        self.assertEqual(R4.signal([r for r in rows if r[0] != MON - 29 * DAY], MON)[1][:20], "нет свечи 1D 28 дней"[:20])
        sig, _ = R4.signal(day_rows(MON, trend(set())), MON)
        self.assertEqual(sig["target"], "out")                            # доходность ≤ 0 — вне рынка

    def test_monday_trigger_opens_once_idempotent_and_restart_safe(self):
        self.now = MON + 30_000                                           # раньше START_DELAY: неделя ещё прошлая
        out = self.tick()
        self.assertEqual(out["gemini"]["week"], R4.day_iso(MON - WEEK))
        self.assertEqual({r["status"] for r in self.rows().values()}, {"missed"})   # начало не с середины недели
        self.assertEqual(self.leg.opens, [])
        self.now = T0
        out = self.tick()
        self.assertEqual(out["gemini"]["coins"]["BTC"]["action"], "open")
        self.assertEqual([o[:2] for o in self.leg.opens], [("BTC", 1000.0), ("ETH", 1000.0)])   # сумма на сделку × 2 / 2
        r = self.rows()[(MON, "BTC")]
        self.assertEqual((r["status"], r["target"], r["action"]), ("done", "in", "open"))
        self.assertAlmostEqual(r["ret28"], 0.10)
        self.now += 60_000
        self.tick()
        R4.TrendR4(OWNER, journal=self.journal, legs=[self.leg], clock=lambda: self.now / 1000)   # «перезапуск»
        self.tick()
        self.assertEqual(len(self.leg.opens), 2)                           # повторных заявок нет
        self.assertEqual(len(self.journal.r4_list("gemini")), 4)

    def test_first_start_mid_week_is_recorded_as_missed(self):
        self.now = MON + 3 * DAY
        self.tick()
        self.assertEqual({(r["status"], r["target"]) for r in self.rows().values()}, {("missed", "in")})
        self.assertIn("не в начале недели", self.rows()[(MON, "BTC")]["detail"])
        self.assertEqual(self.leg.opens, [])

    def test_state_changes_only_on_change(self):
        self.leg.price = trend({MON, MON + 3 * WEEK})
        self.tick()                                                        # неделя 1: в рынке
        self.now = T0 + WEEK
        self.tick()                                                        # неделя 2: ≤ 0 — закрыть
        self.assertEqual(len(self.leg.closes), 2)
        self.assertEqual(self.rows()[(MON + WEEK, "ETH")]["action"], "close")
        self.now = T0 + 2 * WEEK
        self.tick()                                                        # неделя 3: ≤ 0 и вне рынка — ничего
        self.assertEqual(self.rows()[(MON + 2 * WEEK, "BTC")]["action"], "stay_out")
        self.assertEqual((len(self.leg.opens), len(self.leg.closes)), (2, 2))
        self.now = T0 + 3 * WEEK
        self.tick()                                                        # неделя 4: > 0 — снова в рынке
        self.assertEqual(len(self.leg.opens), 4)
        self.now = T0 + 4 * WEEK
        self.leg.price = trend({MON + 3 * WEEK, MON + 4 * WEEK})
        self.tick()                                                        # неделя 5: > 0 и в рынке — держать
        self.assertEqual(self.rows()[(MON + 4 * WEEK, "BTC")]["action"], "hold")
        self.assertEqual((len(self.leg.opens), len(self.leg.closes)), (4, 2))

    def test_missed_week_and_late_execution_same_week_only(self):
        self.leg.price = trend({MON, MON + 2 * WEEK})
        self.tick()
        self.now = T0 + 2 * WEEK + 2 * DAY                                  # неделя 2 без запусков; неделя 3 — среда
        self.leg.price = trend({MON, MON + 2 * WEEK})
        out = self.tick()
        rows = self.rows()
        self.assertEqual(rows[(MON + WEEK, "BTC")]["status"], "missed")
        self.assertIn(R4.decision_id("gemini", MON + WEEK, "BTC"), out["gemini"]["missed"])
        r3 = rows[(MON + 2 * WEEK, "BTC")]
        self.assertEqual((r3["status"], r3["action"]), ("done", "hold"))
        self.leg.price = trend({MON + 3 * WEEK})
        self.leg.pos.clear()
        self.now = T0 + 3 * WEEK + 4 * DAY                                  # понедельник пропущен — пятница той же недели
        self.tick()
        r4 = self.rows()[(MON + 3 * WEEK, "BTC")]
        self.assertEqual(r4["action"], "open")
        self.assertIn("опозданием", r4["detail"])

    def test_auto_exec_off_blocks_open_but_not_rule_exit(self):
        self.tick()
        self.journal.set_setting("auto_exec", "off", "t")
        self.now = T0 + WEEK
        self.leg.price = trend({MON + 2 * WEEK})                            # неделя 2: ≤ 0 — выход работает всегда
        self.tick()
        self.assertEqual(len(self.leg.closes), 2)
        self.now = T0 + 2 * WEEK
        self.tick()                                                         # неделя 3: > 0, но автоторговля выключена
        r = self.rows()[(MON + 2 * WEEK, "BTC")]
        self.assertEqual(r["status"], "pending")
        self.assertIn("автоторговля выключена", r["detail"])
        self.assertEqual(len(self.leg.opens), 2)
        self.now = T0 + 3 * WEEK
        self.tick()
        self.assertEqual(self.rows()[(MON + 2 * WEEK, "BTC")]["status"], "missed")   # неделя прошла — «пропущено»

    def test_kill_switch_and_limits_block_new_positions(self):
        from agents.broker_agent import broker
        broker._set_state("killswitch", "on")
        self.tick()
        self.assertIn("аварийная остановка", self.rows()[(MON, "BTC")]["detail"])
        self.assertEqual(self.leg.opens, [])
        broker._set_state("killswitch", "off")
        self.leg.limit = "дневной убыток достиг лимита"
        self.now += 60_000
        self.tick()
        self.assertIn("дневной убыток", self.rows()[(MON, "ETH")]["detail"])
        self.assertEqual(self.leg.opens, [])
        self.leg.limit = None
        self.now += 60_000
        self.tick()
        self.assertEqual(len(self.leg.opens), 2)

    def test_failed_open_is_retried_later_with_new_id_and_capped(self):
        self.leg.fail_open = "DATA_UNAVAILABLE: нет котировки"
        self.tick()
        self.assertEqual(len(self.leg.opens), 2)
        self.now += 60_000
        self.tick()
        self.assertEqual(len(self.leg.opens), 2)                            # пауза между попытками
        self.now += R4.RETRY_MS
        self.leg.fail_open = None
        self.tick()
        ids = [o[2] for o in self.leg.opens if o[0] == "BTC"]
        self.assertEqual(len(set(ids)), 2)
        self.assertEqual(self.rows()[(MON, "BTC")]["attempts"], 2)

    def test_restart_after_fill_is_reconciled_not_repeated(self):
        self.leg.open_then_fail = True
        self.tick()
        self.leg.open_then_fail = False
        self.now += 60_000
        self.tick()
        r = self.rows()[(MON, "BTC")]
        self.assertEqual((r["status"], r["action"]), ("done", "open"))
        self.assertIn("перезапуска", r["detail"])
        self.assertEqual(len(self.leg.opens), 2)

    def test_unavailable_venue_records_nothing(self):
        self.leg.why = "не настроено"
        self.assertEqual(self.tick()["gemini"]["status"], "skipped")
        self.assertEqual(self.journal.r4_list(), [])

    def test_card_shows_state_return_and_benchmark(self):
        self.tick()
        c = R4.card(self.leg, self.journal, {"BTC": 105.0, "ETH": 105.0}, self.now, auto_exec=True, unavailable=None)
        self.assertEqual(c["hypothesis"], "гипотеза после исследования R3; оценка не раньше 2027-06-14; "
                                          "не доказанная стратегия")
        self.assertEqual([x["state"] for x in c["coins"]], ["in", "in"])
        self.assertAlmostEqual(c["coins"][0]["ret28"], 0.10)
        self.assertEqual(c["start_week_ms"], MON)
        sun = self.rows()[(MON, "BTC")]["close_sun"]
        self.assertAlmostEqual(c["bench"]["gross_usd"], 2 * 1000 * (105 / sun - 1), places=2)   # 50/50 от воскресенья
        self.assertAlmostEqual(c["pnl"]["gross_usd"], 2 * (10 * 105 - 1000), places=2)
        self.assertLess(c["pnl"]["net_usd"], c["pnl"]["gross_usd"])
        self.assertEqual(c["next_decision_ms"], MON + WEEK + R4.START_DELAY_MS)
        for w in ("покупай", "продавай", "входи", "сигнал"):
            self.assertNotIn(w, str(c).lower())


class GeminiLegTests(Base):
    def pp(self):
        from private_paper import PrivatePaper
        p = PrivatePaper(FakeMarket(), path=self.tmp / "pp.db")
        return p

    def test_virtual_book_trend_open_close_and_signals_book_untouched(self):
        rows = {"1h": [], "1d": day_rows(MON - DAY, trend({MON}))}
        leg = R4.GeminiLeg(OWNER, self.journal, adapter=FakeAdapter(rows), paper_factory=self.pp,
                           clock=lambda: self.now / 1000)
        out = self.tick([leg])
        self.assertEqual(out["gemini"]["coins"]["BTC"]["action"], "open", out)
        pos = leg.positions()
        self.assertEqual({(p["coin"], p["status"]) for p in pos}, {("BTC", "open"), ("ETH", "open")})
        from private_paper import PrivatePaper
        ro = PrivatePaper(market=None)
        try:
            with SP.owner_scope(OWNER):
                self.assertEqual(ro.ledger(OWNER, "signals")["open_positions"], [])
                self.assertEqual(len(ro.ledger(OWNER, "trend")["open_positions"]), 2)
        finally:
            ro.close()
        self.now = T0 + WEEK
        data.reset()
        leg._adapter = FakeAdapter({"1h": [], "1d": day_rows(MON + 6 * DAY, trend(set()))})
        self.tick([leg])
        self.assertEqual({p["status"] for p in leg.positions()}, {"closed"})
        self.assertTrue(all(p["exit_fee"] > 0 for p in leg.positions()))


class AlpacaLegTests(Base):
    def test_paper_orders_tagged_and_ignored_by_scanner_exits(self):
        from brokers.alpaca import crypto as AC
        from brokers.alpaca.http import AlpacaHTTP
        from signal_desk import alpaca_venue as AV
        from tests.test_alpaca_crypto import KEYS, FakeAlpaca
        fake = FakeAlpaca(clock_ms=lambda: self.now)
        fake.page = 10_000
        fake.book_t = self.now
        fake.prices["ETH/USD"] = (99.9, 100.0)
        for s in ("BTC/USD", "ETH/USD"):
            fake.bars[(s, "1d")] = day_rows(MON - DAY, trend({MON}))
        http = AlpacaHTTP(KEYS["ALPACA_API_KEY_ID"], KEYS["ALPACA_API_SECRET_KEY"], transport=fake)
        ex = AC.CryptoPaper(http, self.journal, fee_taker=0.0025, env=dict(KEYS), clock=lambda: self.now / 1000,
                            sleep=lambda s: None, key=KEYS["ALPACA_API_KEY_ID"])
        d = AC.CryptoData(AC.PublicCaller(transport=fake), clock=lambda: self.now / 1000)
        leg = R4.AlpacaLeg(OWNER, self.journal, data=d, executor_=ex, clock=lambda: self.now / 1000)
        out = self.tick([leg])
        self.assertEqual(out["alpaca"]["coins"]["ETH"]["action"], "open", out)
        posts = [c[3] for c in fake.calls if c[0] == "POST"]
        self.assertEqual([(p["symbol"], p["notional"]) for p in posts], [("BTC/USD", "1000.00"), ("ETH/USD", "1000.00")])
        rows = self.journal.apos_list(AV.ACTIVE)
        self.assertEqual({r["strategy"] for r in rows}, {R4.STRATEGY})
        self.assertTrue(all(r["position_id"].startswith("ap_r4_") for r in rows))
        t = AV.AlpacaTerminal(OWNER, journal=self.journal, data=d, executor_=ex, store=AV.BarStore(),
                              clock=lambda: self.now / 1000)
        self.assertEqual(t._open_positions(), [])                           # сценарии терминала их не считают
        fake.prices["BTC/USD"] = (1.0, 1.1)                                 # обвал: у R4 нет стопа
        self.assertEqual(run(t.time_exits())["closed"], [])
        self.assertEqual(len(self.journal.apos_list(("open",))), 2)
        self.assertEqual(AV.ledger_summary(self.journal, self.now)["open"], [])
        self.assertEqual(len(AV.ledger_summary(self.journal, self.now, r4=True)["open"]), 2)


class Hygiene(unittest.TestCase):
    def test_no_banned_words(self):
        root = Path(__file__).resolve().parents[1]
        for f in ("signal_desk/trend_r4.py", "miniapp/platform/js/sections/demo.js"):
            text = (root / f).read_text(encoding="utf-8").lower()
            for w in ("покупай", "продавай", "входи", "сигнал"):
                self.assertNotIn(w, text, (f, w))


class TrendHttp(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from tests import test_corp_api as tca
        self.dir = tempfile.mkdtemp()
        self.env = {"CORP_API_ENABLED": "1", "SIGNAL_DESK_DB_PATH": os.path.join(self.dir, "sd.db"),
                    "SIGNAL_DESK_AUTO_EXEC": "", "PRIVATE_PAPER_DB_PATH": os.path.join(self.dir, "pp.db"),
                    "ALPACA_API_KEY_ID": "", "ALPACA_API_SECRET_KEY": ""}
        os.environ.update(self.env)
        self.base = type("B", (tca.CorpApiBase,), {"runTest": lambda s: None})()
        self.base.extra_env = {"CORP_API_ENABLED": "1", "RATE_LIMIT_SCALE": "50"}
        await self.base.asyncSetUp()
        self.client = self.base.client

    async def asyncTearDown(self):
        await self.base.asyncTearDown()
        for k in self.env:
            os.environ.pop(k, None)
        shutil.rmtree(self.dir, ignore_errors=True)

    async def test_demo_card_on_both_venues_without_orders(self):
        from tests.test_http import OWNER as HO, bearer
        to = await self.base.login(HO)
        for v in ("gemini", "alpaca"):
            r = await self.client.get(f"/api/owner/terminal/demo?venue={v}", headers=bearer(to))
            self.assertEqual(r.status, 200, await r.text())
            t = (await r.json())["trend"]
            self.assertNotIn("error", t, t)
            self.assertEqual(t["title"], "Проверка вперёд: тренд BTC/ETH (R4)")
            self.assertIn("оценка не раньше 2027-06-14", t["hypothesis"])
            self.assertEqual([c["coin"] for c in t["coins"]], ["BTC", "ETH"])
            self.assertFalse(t["auto_exec"])                                   # по умолчанию выключено
            self.assertFalse(t["configured"])                                  # нет потока котировок / ключей
            self.assertTrue(t["text"])
            self.assertEqual(t["decisions"], [])
