"""Уведомления пользователям без привязки к каналу доставки.

Фоновые задачи (Сторож, исполнение лимиток и стоп/тейк виртуальных позиций, автодайджест, автопуш)
отправляют текст через «уведомитель», а не напрямую через Telegram-бота:

- `TelegramNotifier(bot)` — как раньше: `bot.send_message(user_id, text)`, плюс копия во «входящие»;
- `InboxNotifier()` — автономный режим без Telegram (TELEGRAM_ENABLED=0): сообщение сохраняется во
  «входящие» (таблица `notifications` в основной базе), чтобы веб-платформа могла показать его позже.
  Хранится не больше `INBOX_MAX_ROWS` последних строк.

Общий интерфейс: `await notifier.send(user_id, text) -> bool` (ошибки не пробрасываются). Для точного учёта
доставки подписок есть `deliver()` (бросает исключение при сбое) и `is_permanent_error(exc)`: только
Telegram знает «постоянные» ошибки (пользователь заблокировал бота) — входящие такими ошибками не бывают.
"""
from __future__ import annotations

import logging
import time
from typing import Protocol, runtime_checkable

from core.db import CORE_DB

#: Сколько последних сообщений хранится во входящих (по всем пользователям).
INBOX_MAX_ROWS = 2000
#: Максимальная длина хранимого текста (у Telegram предел 4096 символов).
_MAX_TEXT = 8000

_SCHEMA = """
CREATE TABLE IF NOT EXISTS notifications (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    ts      REAL NOT NULL,
    text    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_notifications_user ON notifications (user_id, id);
"""


@runtime_checkable
class Notifier(Protocol):
    """Интерфейс уведомителя."""

    channel: str

    async def send(self, user_id: int, text: str) -> bool: ...


class _BaseNotifier:
    channel = "base"

    async def deliver(self, user_id: int, text: str) -> None:
        """Доставить сообщение или бросить исключение (для учёта доставки)."""
        raise NotImplementedError

    def is_permanent_error(self, exc: Exception) -> bool:
        """Повтор бессмысленен? По умолчанию — нет: сбой считается временным."""
        return False

    async def send(self, user_id: int, text: str) -> bool:
        try:
            await self.deliver(user_id, text)
        except Exception:  # noqa: BLE001 — сбой доставки не должен ронять фоновый цикл
            logging.exception("Не удалось отправить уведомление (%s)", self.channel)
            return False
        return True


def is_permanent_telegram_error(exc: Exception) -> bool:
    """Повтор бессмысленен: пользователь заблокировал бота / чат не найден / аккаунт удалён."""
    name = type(exc).__name__
    if name in ("TelegramForbiddenError", "TelegramNotFound", "TelegramUnauthorizedError"):
        return True
    text = str(exc).lower()
    return any(m in text for m in ("bot was blocked", "user is deactivated", "chat not found"))


class TelegramNotifier(_BaseNotifier):
    """Доставка через Telegram-бота (aiogram Bot или любой объект с `send_message`)."""

    channel = "telegram"

    def __init__(self, bot) -> None:
        self.bot = bot

    async def deliver(self, user_id: int, text: str) -> None:
        await self.bot.send_message(user_id, text)
        # копия во «входящие» — уведомления видны и на веб-платформе; сбой копии не делает доставку неудачной
        try:
            store(user_id, text)
        except Exception:  # noqa: BLE001
            logging.exception("Не удалось сохранить копию уведомления во входящих")

    def is_permanent_error(self, exc: Exception) -> bool:
        return is_permanent_telegram_error(exc)


class InboxNotifier(_BaseNotifier):
    """Входящие в базе: сообщение сохраняется для показа в веб-платформе. Никуда не отправляется."""

    channel = "inbox"

    def __init__(self, max_rows: int = INBOX_MAX_ROWS) -> None:
        self.max_rows = max(1, int(max_rows))

    async def deliver(self, user_id: int, text: str) -> None:
        store(user_id, text, max_rows=self.max_rows)


def store(user_id: int, text: str, *, max_rows: int = INBOX_MAX_ROWS) -> int:
    """Записать сообщение во входящие и обрезать таблицу до `max_rows` последних строк. Вернуть id."""
    with CORE_DB.connect() as con:
        con.executescript(_SCHEMA)
        cur = con.execute("INSERT INTO notifications (user_id, ts, text) VALUES (?,?,?)",
                          (int(user_id), time.time(), str(text)[:_MAX_TEXT]))
        new_id = cur.lastrowid
        con.execute(
            "DELETE FROM notifications WHERE id <= "
            "(SELECT id FROM notifications ORDER BY id DESC LIMIT 1 OFFSET ?)", (int(max_rows),))
    return int(new_id)


def recent(user_id: int, limit: int = 50) -> list[dict]:
    """Последние сообщения пользователя, новые первыми: [{id, ts, text}]."""
    limit = max(1, min(int(limit), INBOX_MAX_ROWS))
    with CORE_DB.connect() as con:
        con.executescript(_SCHEMA)
        rows = con.execute("SELECT id, ts, text FROM notifications WHERE user_id = ? "
                           "ORDER BY id DESC LIMIT ?", (int(user_id), limit)).fetchall()
    return [dict(r) for r in rows]


def count() -> int:
    """Всего сообщений во входящих (для проверок и мониторинга)."""
    with CORE_DB.connect() as con:
        con.executescript(_SCHEMA)
        return int(con.execute("SELECT COUNT(*) FROM notifications").fetchone()[0])
