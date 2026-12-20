"""Надёжная доставка алертов: fired только после подтверждения, повторы, без дублей."""
from __future__ import annotations

import asyncio
import unittest
from datetime import datetime, timedelta, timezone

from tests.helpers import fresh_env

from agents.alerts_agent import alerts as al

U = 8001


def run(c):
    return asyncio.run(c)


async def _hit(symbol, need_klines):
    return {"price": 90000.0, "change24h": 1.0}


async def _miss(symbol, need_klines):
    return {"price": 70000.0, "change24h": 1.0}


def _status(aid):
    with al._connect() as con:
        r = con.execute("SELECT * FROM alerts WHERE id = ?", (aid,)).fetchone()
    return dict(r)


def _due_now(aid):
    """Сдвинуть время следующей попытки в прошлое (имитация ожидания)."""
    past = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
    with al._connect() as con:
        con.execute("UPDATE alerts SET next_attempt_at = ? WHERE id = ?", (past, aid))


class DeliveryTests(unittest.TestCase):
    def setUp(self):
        fresh_env()
        self.a = al.add_alert(U, "BTCUSDT", "price_above", 80000)["id"]

    def test_not_fired_until_confirmed(self):
        ev = run(al.run_check(_hit))
        self.assertEqual(len(ev), 1)
        self.assertEqual(_status(self.a)["status"], "pending")   # не «fired» до подтверждения
        self.assertEqual(al.list_alerts(U), [])                   # активной подписки уже нет
        self.assertTrue(al.confirm_delivery(self.a))
        st = _status(self.a)
        self.assertEqual(st["status"], "fired")
        self.assertTrue(st["delivered_at"])

    def test_no_event_without_condition(self):
        self.assertEqual(run(al.run_check(_miss)), [])
        self.assertEqual(_status(self.a)["status"], "active")

    def test_no_duplicate_while_leased(self):
        self.assertEqual(len(run(al.run_check(_hit))), 1)
        self.assertEqual(run(al.run_check(_hit)), [])             # аренда: второй раз не выдаётся
        self.assertEqual(_status(self.a)["attempts"], 1)

    def test_failure_schedules_retry_and_retry_succeeds(self):
        run(al.run_check(_hit))
        self.assertEqual(al.record_delivery_failure(self.a, "network"), "pending")
        st = _status(self.a)
        self.assertEqual(st["status"], "pending")
        self.assertEqual(st["last_error"], "network")
        self.assertEqual(run(al.run_check(_miss)), [])            # ещё рано
        _due_now(self.a)
        ev = run(al.run_check(_miss))
        self.assertEqual([e["alert_id"] for e in ev], [self.a])
        self.assertEqual(ev[0]["actual"], 90000.0)                # факт сохранён для повтора
        al.confirm_delivery(self.a)
        self.assertEqual(_status(self.a)["status"], "fired")

    def test_gives_up_after_max_attempts(self):
        for _ in range(al.MAX_ATTEMPTS + 2):
            ev = run(al.run_check(_hit))
            if not ev:
                _due_now(self.a)
                continue
            al.record_delivery_failure(self.a, "boom")
            _due_now(self.a)
        self.assertEqual(_status(self.a)["status"], "failed")
        self.assertLessEqual(_status(self.a)["attempts"], al.MAX_ATTEMPTS)

    def test_permanent_error_fails_immediately(self):
        run(al.run_check(_hit))
        self.assertEqual(al.record_delivery_failure(self.a, "bot was blocked", permanent=True),
                         "failed")
        _due_now(self.a)
        self.assertEqual(run(al.run_check(_miss)), [])

    def test_stale_pending_expires(self):
        run(al.run_check(_hit))
        old = (datetime.now(timezone.utc) - timedelta(hours=al.MAX_AGE_HOURS + 1)).isoformat()
        with al._connect() as con:
            con.execute("UPDATE alerts SET triggered_at = ? WHERE id = ?", (old, self.a))
        _due_now(self.a)
        self.assertEqual(run(al.run_check(_miss)), [])
        self.assertEqual(_status(self.a)["status"], "failed")

    def test_survives_restart(self):
        run(al.run_check(_hit))                                   # выдано, процесс «упал»
        with al._connect() as con:                                # аренда истекла
            con.execute("UPDATE alerts SET next_attempt_at = ? WHERE id = ?",
                        ((datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat(), self.a))
        ev = run(al.run_check(_miss))                             # «новый процесс»
        self.assertEqual(len(ev), 1)                              # уведомление не потеряно

    def test_confirm_is_idempotent(self):
        run(al.run_check(_hit))
        self.assertTrue(al.confirm_delivery(self.a))
        self.assertFalse(al.confirm_delivery(self.a))

    def test_concurrent_checks_single_delivery(self):
        async def both():
            return await asyncio.gather(al.run_check(_hit), al.run_check(_hit))
        r = run(both())
        self.assertEqual(sum(len(x) for x in r), 1)

    def test_old_database_migrates(self):
        import sqlite3
        with sqlite3.connect(al._db_path) as con:
            con.execute("DROP TABLE alerts")
            con.execute("CREATE TABLE alerts (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER "
                        "NOT NULL, symbol TEXT NOT NULL, condition_type TEXT NOT NULL, threshold REAL "
                        "NOT NULL, direction TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'active', "
                        "created_at TEXT NOT NULL, fired_at TEXT)")
            con.execute("INSERT INTO alerts (user_id,symbol,condition_type,threshold,direction,created_at)"
                        " VALUES (1,'ETHUSDT','price_above',1,'above','2026-01-01')")
        self.assertEqual(len(al.list_alerts(1)), 1)               # данные сохранены, столбцы добавлены
        self.assertIn("attempts", _status(1))


class BotDeliveryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        fresh_env()
        self.a = al.add_alert(U, "BTCUSDT", "price_above", 80000)["id"]

    async def _event(self):
        return (await al.run_check(_hit))[0]

    async def test_send_ok_marks_fired(self):
        import bot.main as bm

        class B:
            async def send_message(self, uid, text):
                self.sent = (uid, text)
        b = B()
        await bm._deliver_alert(b, await self._event())
        self.assertEqual(_status(self.a)["status"], "fired")
        self.assertEqual(b.sent[0], U)

    async def test_send_error_keeps_pending(self):
        import bot.main as bm

        class B:
            async def send_message(self, uid, text):
                raise ConnectionError("timeout")
        await bm._deliver_alert(B(), await self._event())
        st = _status(self.a)
        self.assertEqual(st["status"], "pending")
        self.assertIn("timeout", st["last_error"])

    async def test_blocked_user_fails_permanently(self):
        import bot.main as bm

        class TelegramForbiddenError(Exception):
            pass

        class B:
            async def send_message(self, uid, text):
                raise TelegramForbiddenError("Forbidden: bot was blocked by the user")
        await bm._deliver_alert(B(), await self._event())
        self.assertEqual(_status(self.a)["status"], "failed")


if __name__ == "__main__":
    unittest.main()


class DecisionCardsDelivery(unittest.IsolatedAsyncioTestCase):
    """Карточки решений агентов уходят владельцам один раз; сбой отправки — повтор на следующем проходе."""

    async def test_sent_once_and_retried_after_error(self):
        from unittest import mock

        import bot.main as bm
        from signal_desk import futures_auto as FA
        state = {"pending": [("BTC/USD:4h:long:1", "карточка")], "done": []}

        class B:
            fail = True
            sent = []

            async def send_message(self, uid, text):
                if self.fail:
                    raise ConnectionError("timeout")
                self.sent.append((uid, text))
        b = B()
        with mock.patch.object(FA, "cards_to_send", lambda j, now: list(state["pending"])), \
                mock.patch.object(FA, "card_sent", lambda j, s, now: state["done"].append(s)), \
                mock.patch("core.roles.owner_ids", lambda: {42}):
            with self.assertLogs(level="WARNING"):
                await bm._send_cards(b)
            self.assertEqual(state["done"], [])
            b.fail = False
            await bm._send_cards(b)
        self.assertEqual(b.sent, [(42, "карточка")])
        self.assertEqual(state["done"], ["BTC/USD:4h:long:1"])
