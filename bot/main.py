"""Точка входа бота: long polling (production-контейнер и локальный запуск на Windows).

Запуск:  python -m bot.main
Токен берётся из .env (BOT_TOKEN) и нигде не логируется.

Реализация общая с `python -m core.runtime` (core/runtime.py, фоновые задачи — core/jobs.py). Эта точка входа
всегда запускает режим с Telegram, независимо от TELEGRAM_ENABLED: режим без бота — только через core.runtime.
"""
from __future__ import annotations

import asyncio
import logging
import sys

# На Windows консоль по умолчанию cp1252 и портит кириллицу в логах — переключаем в UTF-8.
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass

from core import jobs, runtime
from core.notify import TelegramNotifier, is_permanent_telegram_error

# Совместимость со старыми именами (тесты доставки, внешние скрипты).
_is_permanent_send_error = is_permanent_telegram_error


async def _deliver_alert(bot, event: dict) -> None:
    """Отправить уведомление через бота; подписка помечается доставленной только после успеха."""
    await jobs.deliver_alert(TelegramNotifier(bot), event)


async def main() -> None:
    """Прежняя команда `python -m bot.main` = `python -m core.runtime`: режим задаёт TELEGRAM_ENABLED."""
    await runtime.run()


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        logging.info("Бот остановлен.")
