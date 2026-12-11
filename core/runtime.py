"""Единая точка запуска приложения: с Telegram-ботом или без него.

Запуск:  python -m core.runtime
Режим задаёт TELEGRAM_ENABLED (по умолчанию 1 — как раньше `python -m bot.main`):

- TELEGRAM_ENABLED=1 — бот aiogram (нужен BOT_TOKEN), long polling и его пульс, уведомления в Telegram.
  Процесс живёт, пока жив polling (прежняя семантика: Docker перезапустит контейнер);
- TELEGRAM_ENABLED=0 — автономный режим: без бота и без polling, BOT_TOKEN не обязателен (без него не работает
  только вход по подписи Telegram), устаревший пульс polling удаляется, уведомления — во входящие
  (core.notify.InboxNotifier). Процесс живёт до команды остановки (SIGTERM/SIGINT).

В обоих режимах: снятие killswitch по BROKER_KILLSWITCH_RESET, восстановление Safety Engine после старта,
фоновые задачи (core.jobs: Сторож и виртуальные стоп/тейк/лимитки, дайджест, автопуш, копии баз, метрики),
веб-платформа (miniapp: дашборд, корпорация, планировщик, лаборатория).
"""
from __future__ import annotations

import asyncio
import logging
import signal
import sys

from core import health, jobs
from core.config import require_bot_token, telegram_enabled
from core.notify import InboxNotifier, TelegramNotifier

#: Период пульса приёма сообщений Telegram, секунды.
POLLING_BEAT_INTERVAL = 30


async def _startup_recovery() -> None:
    """Общий старт: killswitch по .env и восстановление незавершённых операций."""
    from agents.broker_agent import reset_killswitch_if_env
    if reset_killswitch_if_env():
        logging.info("Killswitch снят по BROKER_KILLSWITCH_RESET из .env")
    # Восстановление после рестарта: незавершённые операции, сводка позиций/лимитов.
    try:
        from agents.safety_agent import recover_on_startup
        info = recover_on_startup()
        logging.info("Safety Engine: восстановление после старта %s", info)
    except Exception:
        logging.exception("Safety Engine: ошибка восстановления состояния при старте")


async def _start_web():
    """Веб-платформа (aiohttp) на MINIAPP_HOST:MINIAPP_PORT; вернуть runner."""
    from miniapp import server
    return await server.start_miniapp()


async def _polling_beat(polling_task: "asyncio.Task") -> None:
    """Пульс «приём сообщений жив» — только пока задача polling не завершилась."""
    while not polling_task.done():
        health.beat("polling")
        await asyncio.sleep(POLLING_BEAT_INTERVAL)


async def run_telegram() -> None:
    """Режим с Telegram — ровно как прежний `bot.main.main()`."""
    token = require_bot_token()  # упадёт понятно, если токена нет
    from aiogram import Bot, Dispatcher
    from bot.handlers import router
    bot = Bot(token=token)
    dp = Dispatcher()
    dp.include_router(router)

    logging.info("Бот запускается (long polling)...")
    await _startup_recovery()
    # Чистим апдейты, накопившиеся пока бот был офлайн.
    await bot.delete_webhook(drop_pending_updates=True)

    tasks = jobs.start_jobs(TelegramNotifier(bot))

    miniapp_runner = None
    try:
        miniapp_runner = await _start_web()  # веб-дашборд на :8080
        logging.info("Дашборд запущен на http://localhost:8080")
    except Exception:
        logging.exception("Не удалось запустить дашборд (бот продолжит работу)")

    polling_task = asyncio.create_task(dp.start_polling(bot))
    beat_task = asyncio.create_task(_polling_beat(polling_task))
    try:
        await polling_task
    finally:
        beat_task.cancel()
        jobs.cancel_jobs(tasks)
        if miniapp_runner is not None:
            await miniapp_runner.cleanup()
        await bot.session.close()


def _install_stop_signals(stop: asyncio.Event) -> list[int]:
    """SIGTERM/SIGINT → корректная остановка. На Windows add_signal_handler нет — там Ctrl+C как обычно."""
    loop = asyncio.get_running_loop()
    installed = []
    for sig in (getattr(signal, "SIGTERM", None), getattr(signal, "SIGINT", None)):
        if sig is None:
            continue
        try:
            loop.add_signal_handler(sig, stop.set)
            installed.append(sig)
        except (NotImplementedError, RuntimeError, ValueError):
            pass
    return installed


async def run_standalone(stop: asyncio.Event | None = None) -> None:
    """Режим без Telegram: веб-платформа, фоновые задачи, уведомления во входящие."""
    stop = stop or asyncio.Event()
    logging.info("Запуск без Telegram (TELEGRAM_ENABLED=0): веб-платформа и фоновые задачи, "
                 "уведомления — во входящие")
    # Пульс polling от прежнего процесса с ботом: иначе /healthz через 5 минут стал бы 503.
    health.forget("polling")
    await _startup_recovery()

    tasks = jobs.start_jobs(InboxNotifier())
    installed = _install_stop_signals(stop)
    runner = None
    try:
        runner = await _start_web()  # без веб-платформы автономный процесс бесполезен — сбой старта роняет его
        logging.info("Веб-платформа запущена (без Telegram)")
        await stop.wait()
        logging.info("Получена команда остановки")
    finally:
        jobs.cancel_jobs(tasks)
        if runner is not None:
            await runner.cleanup()
        loop = asyncio.get_running_loop()
        for sig in installed:
            loop.remove_signal_handler(sig)


async def run(telegram: bool | None = None, stop: asyncio.Event | None = None) -> None:
    """Запустить приложение. telegram=None — по TELEGRAM_ENABLED (по умолчанию включён)."""
    if telegram is None:
        telegram = telegram_enabled()
    if telegram:
        await run_telegram()
    else:
        await run_standalone(stop)


def _utf8_console() -> None:
    # На Windows консоль по умолчанию cp1252 и портит кириллицу в логах — переключаем в UTF-8.
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except (AttributeError, ValueError):
            pass


def main(telegram: bool | None = None) -> None:
    _utf8_console()
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    try:
        asyncio.run(run(telegram))
    except (KeyboardInterrupt, SystemExit):
        logging.info("Приложение остановлено.")


if __name__ == "__main__":
    main()
