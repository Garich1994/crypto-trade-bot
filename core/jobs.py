"""Фоновые задачи процесса приложения (перенесены из bot/main.py без изменения логики и периодов).

Работают и с Telegram, и без него: сообщения пользователям уходят через уведомитель (`core.notify`):
`TelegramNotifier` — как раньше, `InboxNotifier` — во входящие веб-платформы (TELEGRAM_ENABLED=0).

- Сторож (120 с): подписки на условия; исполнение виртуальных лимитных ордеров; автозакрытие виртуальных
  позиций по стоп/тейк;
- автодайджест (900 с) и автопуш наблюдений (900 с);
- обслуживание (1800 с): ежедневная копия баз, ограничение роста журналов;
- метрики (каждые 5 минут) для наблюдения за стабильностью.

Пульс приёма сообщений Telegram (`polling`) здесь нет: он есть только в режиме с Telegram (core/runtime.py).
Ошибка итерации не роняет цикл; после каждой итерации пишется пульс (core.health).
"""
from __future__ import annotations

import asyncio
import logging

from agents.alerts_agent import confirm_delivery, record_delivery_failure, run_check
from agents.autopush_agent import run_push_cycle
from agents.coordinator_agent import build_brief, due_subscriptions, mark_brief_sent
from agents.paper_agent import run_limit_check, run_paper_check
from bot.formatting import (
    format_alert_fired,
    format_brief,
    format_paper_closed,
    format_paper_limit_fill,
    format_push,
)
from core import data_policy, health, maintenance, metrics as core_metrics

#: Период фоновой проверки подписок (Сторож), секунды.
ALERTS_INTERVAL = 120
#: Период проверки подписок на автодайджест, секунды.
BRIEF_INTERVAL = 900
#: Период проверки подписок на автопуш наблюдений, секунды.
PUSH_INTERVAL = 900
#: Период фонового обслуживания (копия БД, ограничение роста журналов), секунды.
MAINTENANCE_INTERVAL = 1800
#: Пауза перед первым снимком метрик, секунды.
METRICS_FIRST_DELAY = 30


async def deliver_alert(notifier, event: dict) -> None:
    """Отправить уведомление подписки; подписка помечается доставленной только после успеха.

    Постоянной ошибкой (подписка сразу «failed») сбой считается, только если так решил уведомитель:
    у Telegram это блокировка бота/удалённый чат; у входящих постоянных ошибок нет — только повтор.
    """
    try:
        await notifier.deliver(event["user_id"], format_alert_fired(event))
    except Exception as exc:  # noqa: BLE001
        status = record_delivery_failure(
            event["alert_id"], f"{type(exc).__name__}: {exc}",
            permanent=notifier.is_permanent_error(exc))
        logging.warning("Уведомление подписки №%s не доставлено (%s), статус: %s",
                        event["alert_id"], type(exc).__name__, status)
        return
    confirm_delivery(event["alert_id"])


async def alerts_tick(notifier) -> None:
    """Одна итерация Сторожа (без пульса и паузы)."""
    # Source Policy: подписки — это показ данных (display); исполнение лимиток и автозакрытие —
    # эталонная цена (reference). Без разрешения шаг пропускается: подписки и позиции сохраняются,
    # ничего не срабатывает и не закрывается по неподтверждённой цене.
    display_ok, reference_ok = data_policy.display_allowed(), data_policy.reference_allowed()
    # 1) Пользовательские подписки: «fired» только после подтверждённой доставки.
    for event in (await run_check() if display_ok else []):
        await deliver_alert(notifier, event)
    # 2) Исполнение лимитных ордеров (paper) по касанию цены.
    for event in (await run_limit_check() if reference_ok else []):
        try:
            await notifier.deliver(event["user_id"], format_paper_limit_fill(event))
        except Exception:
            logging.exception("Не удалось отправить уведомление лимитного ордера")
    # 3) Автозакрытие виртуальных позиций по стоп/тейк.
    for event in (await run_paper_check() if reference_ok else []):
        try:
            await notifier.deliver(event["user_id"], format_paper_closed(event))
        except Exception:
            logging.exception("Не удалось отправить уведомление paper")


async def alerts_loop(notifier) -> None:
    """Фоновый Сторож: каждые 120 с проверяет подписки и доставляет уведомления.

    Работает, пока жив процесс. Ошибки не роняют цикл.
    """
    while True:
        try:
            await alerts_tick(notifier)
        except Exception:
            logging.exception("Ошибка в цикле Сторожа")
        health.beat("alerts")
        await asyncio.sleep(ALERTS_INTERVAL)


async def brief_tick(notifier) -> None:
    due = due_subscriptions() if data_policy.display_allowed() else []   # Source Policy: показ
    if due:
        brief = await build_brief(top=5)
        text = format_brief(brief, auto=True)
        for user_id in due:
            try:
                await notifier.deliver(user_id, text)
                mark_brief_sent(user_id)
            except Exception:
                logging.exception("Не удалось отправить автодайджест")


async def brief_loop(notifier) -> None:
    """Фоновая авторассылка дайджеста подписчикам. Работает, пока жив процесс."""
    while True:
        try:
            await brief_tick(notifier)
        except Exception:
            logging.exception("Ошибка в цикле автодайджеста")
        health.beat("brief")
        await asyncio.sleep(BRIEF_INTERVAL)


async def push_tick(notifier) -> None:
    for event in (await run_push_cycle() if data_policy.display_allowed() else []):  # Source Policy
        try:
            await notifier.deliver(event["user_id"], format_push(event["idea"]))
        except Exception:
            logging.exception("Не удалось отправить автопуш")


async def push_loop(notifier) -> None:
    """Фоновый автопуш сильных наблюдений подписчикам. Работает, пока жив процесс."""
    while True:
        try:
            await push_tick(notifier)
        except Exception:
            logging.exception("Ошибка в цикле автопуша")
        health.beat("push")
        await asyncio.sleep(PUSH_INTERVAL)


async def maintenance_loop() -> None:
    """Ежедневная копия БД + ограничение роста журналов. Сбой не роняет процесс."""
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
        await asyncio.sleep(MAINTENANCE_INTERVAL)


async def metrics_loop() -> None:
    """Раз в 5 минут снимок метрик для наблюдения за стабильностью. Сбой не роняет процесс."""
    from miniapp import server as _srv
    await asyncio.sleep(METRICS_FIRST_DELAY)
    while True:
        try:
            await asyncio.to_thread(core_metrics.record, _srv._SCAN_CACHE.get("updated_at"))
            health.beat("metrics")
        except Exception:
            logging.exception("Ошибка записи метрик")
        await asyncio.sleep(core_metrics.SAMPLE_INTERVAL_SEC)


def start_jobs(notifier) -> list[asyncio.Task]:
    """Запустить все фоновые задачи (в том же порядке, что раньше в bot/main.py). Вернуть задачи."""
    return [
        asyncio.create_task(alerts_loop(notifier), name="jobs.alerts"),   # Сторож
        asyncio.create_task(brief_loop(notifier), name="jobs.brief"),     # Автодайджест
        asyncio.create_task(push_loop(notifier), name="jobs.push"),       # Автопуш наблюдений
        asyncio.create_task(maintenance_loop(), name="jobs.maintenance"),  # Копии БД, ограничение журналов
        asyncio.create_task(metrics_loop(), name="jobs.metrics"),         # Метрики для наблюдения
    ]


def cancel_jobs(tasks: list[asyncio.Task]) -> None:
    for t in tasks:
        t.cancel()
