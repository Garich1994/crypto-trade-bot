"""Общие утилиты тестов: изолированная БД, тестовый бот-токен, подписи Telegram.

Тесты НЕ используют боевые секреты и боевую базу: BOT_TOKEN — фиктивный, база —
временный файл. Сеть не нужна: котировки подменяются.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import shutil
import tempfile
import time
from pathlib import Path
from urllib.parse import urlencode

TEST_BOT_TOKEN = "123456:TEST-ONLY-not-a-real-token"

_LIMIT_ENV = {
    "SAFETY_MAX_DAILY_LOSS_USDT": "300",
    "SAFETY_MAX_POSITION_USDT": "5000",
    "SAFETY_MAX_OPEN_POSITIONS": "3",
    "SAFETY_MAX_DATA_AGE_SEC": "120",
}
_CLEAR_ENV = ("SAFETY_MAX_DAILY_LOSS_USDT", "SAFETY_MAX_POSITION_USDT",
              "SAFETY_MAX_OPEN_POSITIONS", "SAFETY_MAX_DATA_AGE_SEC",
              "SAFETY_MAX_RISK_PER_TRADE_PCT", "SAFETY_MAX_TOTAL_RISK_PCT", "SAFETY_MIN_RR",
              "SAFETY_FEE_RATE", "SAFETY_MAX_PRICE_DEVIATION_PCT", "SAFETY_DEDUP_WINDOW_SEC",
              "SAFETY_EXCHANGE_EQUITY_USDT", "BROKER_MAX_DAILY_LOSS_USDT", "OWNER_TELEGRAM_IDS",
              "ADMIN_TELEGRAM_IDS", "BROKER_MODE", "RATE_LIMIT_SCALE", "BINANCE_API_KEY",
              "BINANCE_API_SECRET")

# Изоляция ДО импорта модулей проекта: без .env (никаких боевых секретов), своя БД.
os.environ["CRYPTOPILOT_NO_DOTENV"] = "1"
_TMP_ROOT = Path(tempfile.mkdtemp(prefix="cp-tests-"))
os.environ["CRYPTOPILOT_DB_PATH"] = str(_TMP_ROOT / "bootstrap.db")
os.environ["BOT_TOKEN"] = TEST_BOT_TOKEN
# Без сети: основной источник фьючерсного контура в тестах — Alpaca (подменяется подставными клиентами). Путь
# «Kraken + резерв Alpaca» проверяется в test_kraken_public подставным HTTP-клиентом с явным primary_="kraken".
os.environ["MARKET_DATA_PRIMARY"] = "alpaca"


def fresh_env(with_limits: bool = True, **extra: str) -> Path:
    """Новая пустая БД для всех модулей + чистое окружение лимитов/ролей."""
    for k in _CLEAR_ENV:
        os.environ.pop(k, None)
    if with_limits:
        os.environ.update(_LIMIT_ENV)
    os.environ.update({k: str(v) for k, v in extra.items()})
    os.environ["BOT_TOKEN"] = TEST_BOT_TOKEN

    db = Path(tempfile.mkdtemp(dir=_TMP_ROOT)) / "test.db"
    from core.db import CORE_DB
    from agents.alerts_agent import alerts
    from agents.autopush_agent import autopush
    from agents.broker_agent import broker
    from agents.coordinator_agent import subs
    from agents.journal_agent import journal
    from agents.paper_agent import paper
    from agents.safety_agent import engine
    import core.config as cfg

    cfg._BOT_TOKEN = TEST_BOT_TOKEN
    CORE_DB.set_path(db)
    for mod in (alerts, autopush, broker, subs, journal, paper):
        mod.set_db_path(db)
    engine._user_locks.clear()
    broker._pending.clear()
    try:
        from miniapp import security
        security.LIMITER.reset()
    except Exception:  # noqa: BLE001
        pass
    return db


def cleanup() -> None:
    shutil.rmtree(_TMP_ROOT, ignore_errors=True)


def fresh_price(price: float):
    """Фейковый источник котировок: (цена, время сейчас)."""
    async def _f(symbol: str):
        return price, time.time()
    return _f


def stale_price(price: float, age_sec: float):
    async def _f(symbol: str):
        return price, time.time() - age_sec
    return _f


def sign_init_data(user_id: int, auth_date: int | None = None, token: str = TEST_BOT_TOKEN,
                   extra: dict | None = None) -> str:
    """Подписать initData так же, как это делает Telegram (для тестов)."""
    fields = {
        "auth_date": str(auth_date if auth_date is not None else int(time.time())),
        "query_id": "AAEtest",
        "user": json.dumps({"id": user_id, "first_name": "Test"}, separators=(",", ":")),
    }
    fields.update(extra or {})
    dcs = "\n".join(f"{k}={fields[k]}" for k in sorted(fields))
    secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    fields["hash"] = hmac.new(secret, dcs.encode(), hashlib.sha256).hexdigest()
    return urlencode(fields)


def sign_widget(user_id: int, auth_date: int | None = None, token: str = TEST_BOT_TOKEN) -> dict:
    data = {"id": str(user_id), "first_name": "Test", "username": "tester",
            "auth_date": str(auth_date if auth_date is not None else int(time.time()))}
    dcs = "\n".join(f"{k}={data[k]}" for k in sorted(data))
    secret = hashlib.sha256(token.encode()).digest()
    data["hash"] = hmac.new(secret, dcs.encode(), hashlib.sha256).hexdigest()
    return data
