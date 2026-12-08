"""Точка входа staging-контейнера (Phase 07.2): только веб-приложение, без Telegram.

Отличия от `python -m bot.main` (production):
- нет long polling Telegram (на одном токене два polling-процесса конфликтуют) и нет фоновых рассылок
  (алерты, дайджест, автопуш): staging никому ничего не отправляет;
- в staging-окружении бот-токен тестовый, сгенерирован на сервере — к настоящему боту он не подходит;
- пульс polling из скопированной production-базы удаляется (в копии), иначе /healthz через 5 минут стал бы 503.

Как в production: восстановление Safety Engine после старта (recover_on_startup), тот же aiohttp-сервер mini-app,
те же Source Policy, Safety Engine и база (копия). Запускается только при CP_STAGING=1.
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
    from core.db import CORE_DB
    from core import health
    with CORE_DB.connect() as con:
        con.executescript(health._SCHEMA)
        con.execute("DELETE FROM heartbeats WHERE name = 'polling'")
    from agents.safety_agent import recover_on_startup
    logging.info("Safety Engine: восстановление после старта %s", recover_on_startup())
    from miniapp.server import start_miniapp
    runner = await start_miniapp()
    logging.info("staging: mini-app запущен без Telegram polling и без рассылок")
    try:
        await asyncio.Event().wait()
    finally:
        await runner.cleanup()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    asyncio.run(main())
