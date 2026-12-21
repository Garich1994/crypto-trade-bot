"""Точка входа бота: long polling для локального запуска на Windows.

Запуск:  python -m bot.main
Токен берётся из .env (BOT_TOKEN) и нигде не логируется.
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

from aiogram import Bot, Dispatcher

from agents.alerts_agent import confirm_delivery, record_delivery_failure, run_check
from agents.autopush_agent import run_push_cycle
from agents.broker_agent import reset_killswitch_if_env
from agents.coordinator_agent import (
    build_brief,
    due_subscriptions,
    mark_brief_sent,
)
from agents.paper_agent import run_limit_check, run_paper_check
from bot.formatting import (
    format_alert_fired,
    format_brief,
    format_paper_closed,
    format_paper_limit_fill,
    format_push,
)
from bot.handlers import router
from core import data_policy, health, maintenance, metrics as core_metrics
from core.config import require_bot_token
from miniapp import start_miniapp

#: Период фоновой проверки подписок (Сторож), секунды.
_ALERTS_INTERVAL = 120
#: Период проверки подписок на автодайджест, секунды.
_BRIEF_INTERVAL = 900
#: Период проверки подписок на автопуш наблюдений, секунды.
_PUSH_INTERVAL = 900
#: Период фонового обслуживания (копия БД, ограничение роста журналов), секунды.
_MAINTENANCE_INTERVAL = 1800
#: Период пульса приёма сообщений Telegram, секунды.
_POLLING_BEAT_INTERVAL = 30


def _is_permanent_send_error(exc: Exception) -> bool:
    """Повтор бессмысленен: пользователь заблокировал бота / чат не найден / аккаунт удалён."""
    name = type(exc).__name__
    if name in ("TelegramForbiddenError", "TelegramNotFound", "TelegramUnauthorizedError"):
        return True
    text = str(exc).lower()
    return any(m in text for m in ("bot was blocked", "user is deactivated", "chat not found"))


async def _deliver_alert(bot: Bot, event: dict) -> None:
    """Отправить уведомление; подписка помечается доставленной только после успеха."""
    try:
        await bot.send_message(event["user_id"], format_alert_fired(event))
    except Exception as exc:  # noqa: BLE001
        status = record_delivery_failure(
            event["alert_id"], f"{type(exc).__name__}: {exc}",
            permanent=_is_permanent_send_error(exc))
        logging.warning("Уведомление подписки №%s не доставлено (%s), статус: %s",
                        event["alert_id"], type(exc).__name__, status)
        return
    confirm_delivery(event["alert_id"])


async def _alerts_loop(bot: Bot) -> None:
    """Фоновый Сторож: каждые 120с проверяет подписки и шлёт уведомления.

    Работает только пока жив процесс бота. Ошибки не роняют цикл.
    """
    while True:
        try:
            # Source Policy: подписки — это показ данных (display); исполнение лимиток и автозакрытие —
            # эталонная цена (reference). Без разрешения шаг пропускается: подписки и позиции сохраняются,
            # ничего не срабатывает и не закрывается по неподтверждённой цене.
            display_ok, reference_ok = data_policy.display_allowed(), data_policy.reference_allowed()
            # 1) Пользовательские подписки: «fired» только после подтверждённой отправки.
            for event in (await run_check() if display_ok else []):
                await _deliver_alert(bot, event)
            # 2) Исполнение лимитных ордеров (paper) по касанию цены.
            for event in (await run_limit_check() if reference_ok else []):
                try:
                    await bot.send_message(
                        event["user_id"], format_paper_limit_fill(event)
                    )
                except Exception:
                    logging.exception("Не удалось отправить уведомление лимитного ордера")
            # 3) Автозакрытие виртуальных позиций по стоп/тейк.
            for event in (await run_paper_check() if reference_ok else []):
                try:
                    await bot.send_message(
                        event["user_id"], format_paper_closed(event)
                    )
                except Exception:
                    logging.exception("Не удалось отправить уведомление paper")
        except Exception:
            logging.exception("Ошибка в цикле Сторожа")
        health.beat("alerts")
        await asyncio.sleep(_ALERTS_INTERVAL)


async def _brief_loop(bot: Bot) -> None:
    """Фоновая авторассылка дайджеста подписчикам. Работает пока жив процесс бота."""
    while True:
        try:
            due = due_subscriptions() if data_policy.display_allowed() else []   # Source Policy: показ
            if due:
                brief = await build_brief(top=5)
                text = format_brief(brief, auto=True)
                for user_id in due:
                    try:
                        await bot.send_message(user_id, text)
                        mark_brief_sent(user_id)
                    except Exception:
                        logging.exception("Не удалось отправить автодайджест")
        except Exception:
            logging.exception("Ошибка в цикле автодайджеста")
        health.beat("brief")
        await asyncio.sleep(_BRIEF_INTERVAL)


async def _push_loop(bot: Bot) -> None:
    """Фоновый автопуш сильных наблюдений подписчикам. Работает пока жив бот."""
    while True:
        try:
            for event in (await run_push_cycle() if data_policy.display_allowed() else []):  # Source Policy
                try:
                    await bot.send_message(event["user_id"], format_push(event["idea"]))
                except Exception:
                    logging.exception("Не удалось отправить автопуш")
        except Exception:
            logging.exception("Ошибка в цикле автопуша")
        health.beat("push")
        await asyncio.sleep(_PUSH_INTERVAL)


async def _maintenance_loop() -> None:
    """Ежедневная копия БД + ограничение роста журналов. Сбой не роняет бота."""
    while True:
        try:
            res = await asyncio.to_thread(maintenance.run_once)
            bk = res.get("backup", {})
            if bk.get("ran"):
                logging.info("Резервная копия создана и проверена: %s", bk.get("file"))
            elif bk.get("error"):
                logging.error("Резервная копия НЕ создана: %s", bk["error"])
        except Exception:
            logging.exception("Ошибка в цикле обслуживания")
        health.beat("maintenance")
        await asyncio.sleep(_MAINTENANCE_INTERVAL)


async def _metrics_loop() -> None:
    """Раз в 5 минут снимок метрик для наблюдения за стабильностью. Сбой не роняет бота."""
    from miniapp import server as _srv
    await asyncio.sleep(30)
    while True:
        try:
            await asyncio.to_thread(core_metrics.record, _srv._SCAN_CACHE.get("updated_at"))
            health.beat("metrics")
        except Exception:
            logging.exception("Ошибка записи метрик")
        await asyncio.sleep(core_metrics.SAMPLE_INTERVAL_SEC)


FUTURES_TICK_SEC = 15


async def _futures_loop(bot: Bot) -> None:
    """Раз в 15 секунд проверяет стопы, цели, ликвидации и лимитные заявки виртуальных фьючерсов.
    Без этого стоп срабатывал бы только при открытом экране. Котировки запрашиваются, только если есть
    активные позиции или заявки. Сбой не роняет бота."""
    import time as _time

    from signal_desk import futures as _F
    from signal_desk import futures_api as _fa
    from signal_desk.store import Journal

    no_quotes_state: dict = {}

    def _active() -> bool:
        j = Journal()
        try:
            return bool(j._db().execute(  # noqa: SLF001
                "SELECT 1 FROM futures_positions WHERE status IN ('open','pending_limit') LIMIT 1").fetchone())
        except Exception:                                   # noqa: BLE001 — таблицы ещё нет: активных нет
            return False
        finally:
            j.close()

    def _tick(quotes: dict) -> list:
        j = Journal()
        try:
            return _F.FuturesSim(j).tick(quotes)["events"]
        finally:
            j.close()

    def _auto_on() -> bool:
        from signal_desk import futures_auto as _FA
        j = Journal()
        try:
            return _FA.settings(j)["enabled"]
        finally:
            j.close()

    def _watch() -> tuple:
        from signal_desk import futures_auto as _FA
        j = Journal()
        try:
            return _FA.watch(j)
        finally:
            j.close()

    def _auto(quotes: dict, busy: set) -> dict:
        from signal_desk import futures_auto as _FA
        j = Journal()
        try:
            return _FA.run(j, quotes, busy=busy)
        finally:
            j.close()

    await asyncio.sleep(20)
    while True:
        try:
            active = await asyncio.to_thread(_active)
            auto = await asyncio.to_thread(_auto_on)
            if active or auto:
                syms, busy = await asyncio.to_thread(_watch)      # только позиции, заявки и свежие сценарии
                quotes = await asyncio.to_thread(_fa._quotes_sync, syms) if syms else {}  # noqa: SLF001
                if quotes or not syms:                      # и без позиций: оценка счёта для Risk Manager обновляется
                    for e in await asyncio.to_thread(_tick, quotes):
                        logging.info("Виртуальные фьючерсы: %s", e)
                    if auto:
                        res = await asyncio.to_thread(_auto, quotes, busy)
                        if res.get("opened") or res.get("errors"):
                            logging.info("Автоторговля агентов (виртуальные фьючерсы): %s", res)
                elif _fa.no_quotes_should_log(no_quotes_state, _time.monotonic()):
                    logging.warning("Виртуальные фьючерсы: котировок нет — стопы, цели и ликвидации не проверяются "
                                    "(открытых позиций и заявок: %s, автоторговля: %s)", active, auto)
        except Exception:
            logging.exception("Ошибка проверки виртуальных фьючерсов")
        try:                                    # и после закрытия последней позиции, и при выключенной автоторговле
            await _send_cards(bot)
        except Exception:
            logging.exception("Ошибка отправки карточек и уведомлений о сделках в Telegram")
        await asyncio.sleep(FUTURES_TICK_SEC)


async def _send_cards(bot: Bot) -> None:
    """Карточки решений агентов и уведомления о судьбе их заявок и сделок (исполнена, отменена, закрыта) —
    владельцам в Telegram, каждое один раз (переключатель в «Настройках»)."""
    import time as _time

    from core import roles
    from signal_desk import futures_auto as _FA
    from signal_desk.store import Journal

    def _pending() -> list:
        j = Journal()
        try:
            return _FA.outbox(j, int(_time.time() * 1000))
        finally:
            j.close()

    def _done(key: str) -> None:
        j = Journal()
        try:
            _FA.outbox_sent(j, key, int(_time.time() * 1000))
        finally:
            j.close()

    owners = sorted(roles.owner_ids())
    if not owners:
        return
    for scenario, text in await asyncio.to_thread(_pending):
        sent = False
        for uid in owners:
            try:
                await bot.send_message(uid, text)
                sent = True
            except Exception as exc:                    # noqa: BLE001 — повтор на следующем проходе (окно 15 минут)
                logging.warning("Сообщение %s не отправлено в Telegram: %s", scenario, type(exc).__name__)
        if sent:
            await asyncio.to_thread(_done, scenario)


async def _polling_beat(polling_task: "asyncio.Task") -> None:
    """Пульс «приём сообщений жив» — только пока задача polling не завершилась."""
    while not polling_task.done():
        health.beat("polling")
        await asyncio.sleep(_POLLING_BEAT_INTERVAL)


async def main() -> None:
    token = require_bot_token()  # упадёт понятно, если токена нет
    bot = Bot(token=token)
    dp = Dispatcher()
    dp.include_router(router)

    logging.info("Бот запускается (long polling)...")
    if reset_killswitch_if_env():
        logging.info("Killswitch снят по BROKER_KILLSWITCH_RESET из .env")
    # Восстановление после рестарта: незавершённые операции, сводка позиций/лимитов.
    try:
        from agents.safety_agent import recover_on_startup
        info = recover_on_startup()
        logging.info("Safety Engine: восстановление после старта %s", info)
    except Exception:
        logging.exception("Safety Engine: ошибка восстановления состояния при старте")
    # Чистим апдейты, накопившиеся пока бот был офлайн.
    await bot.delete_webhook(drop_pending_updates=True)

    alerts_task = asyncio.create_task(_alerts_loop(bot))  # Сторож
    brief_task = asyncio.create_task(_brief_loop(bot))    # Автодайджест
    push_task = asyncio.create_task(_push_loop(bot))      # Автопуш наблюдений
    maint_task = asyncio.create_task(_maintenance_loop())  # Копии БД, ограничение журналов
    metrics_task = asyncio.create_task(_metrics_loop())    # Метрики для 7-дневного наблюдения
    futures_task = asyncio.create_task(_futures_loop(bot))  # Стопы, лимитки и карточки решений виртуальных фьючерсов

    miniapp_runner = None
    try:
        miniapp_runner = await start_miniapp()  # веб-дашборд на :8080
        logging.info("Дашборд запущен на http://localhost:8080")
    except Exception:
        logging.exception("Не удалось запустить дашборд (бот продолжит работу)")

    polling_task = asyncio.create_task(dp.start_polling(bot))
    beat_task = asyncio.create_task(_polling_beat(polling_task))
    try:
        await polling_task
    finally:
        beat_task.cancel()
        alerts_task.cancel()
        brief_task.cancel()
        push_task.cancel()
        maint_task.cancel()
        metrics_task.cancel()
        futures_task.cancel()
        if miniapp_runner is not None:
            await miniapp_runner.cleanup()
        await bot.session.close()


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        logging.info("Бот остановлен.")
