"""Точка входа staging-контейнера (Phase 07.2): веб-приложение без Telegram.

Запускает автономный режим приложения (`core.runtime.run_standalone`, как `TELEGRAM_ENABLED=0 python -m core.runtime`):
- нет long polling Telegram (на одном токене два polling-процесса конфликтуют) и нет отправки в Telegram:
  уведомления фоновых задач сохраняются во входящие staging-базы, staging никому ничего не отправляет;
- в staging-окружении бот-токен тестовый, сгенерирован на сервере — к настоящему боту он не подходит;
- пульс polling из скопированной production-базы удаляется (в копии), иначе /healthz через 5 минут стал бы 503.

Как в production: восстановление Safety Engine после старта (recover_on_startup), тот же aiohttp-сервер mini-app,
те же фоновые задачи (Сторож и виртуальные стоп/тейк/лимитки, копии баз, метрики) — на копии базы в томе staging,
те же Source Policy и Safety Engine. Запускается только при CP_STAGING=1.
"""
from __future__ import annotations

import asyncio
import logging
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


async def main() -> None:
    if os.environ.get("CP_STAGING") != "1":
        raise SystemExit("staging_app.py запускается только в staging (CP_STAGING=1)")
    from core import runtime
    await runtime.run_standalone()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    asyncio.run(main())
