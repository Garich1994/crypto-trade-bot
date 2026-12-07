"""Alerts Agent (Сторож) — фоновые уведомления о срабатывании условий.

Подписки одноразовые. Жизненный цикл (надёжная доставка, Phase 02.1):

    active ──условие выполнено──▶ pending ──отправка подтверждена──▶ fired
                                     │ сбой отправки → повтор с задержкой (1, 5, 15, 60, 180 мин)
                                     └─ лимит попыток / постоянная ошибка / старше 24 ч ──▶ failed

«fired» ставится ТОЛЬКО после подтверждения отправки (`confirm_delivery`). Пока уведомление
не доставлено, оно остаётся «pending» и переживает рестарт. Защита от дублей: переход
active→pending атомарный (`WHERE status='active'`), выдача на отправку — атомарная «аренда»
(`next_attempt_at` сдвигается на 5 минут), поэтому два одновременных прохода не отправят
одно и то же. Гарантия — «хотя бы раз»: если процесс упал ровно между отправкой и
подтверждением, после аренды уведомление уйдёт повторно (с тем же номером подписки).

Уведомление — это факт о цене/индикаторе, а не рекомендация. Данные берутся у Data Agent
(кэш TTL 60с), живые котировки не гарантируются.
"""
from __future__ import annotations

from core.db import connect as _db_connect, default_db_path

import sqlite3
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pandas as pd

from agents.data_agent import DataAgentError, get_klines, get_ticker_24h
from agents.ta_agent import indicators as ind

_PROJECT_ROOT = Path(__file__).resolve().parents[2]
_DEFAULT_DB = default_db_path()  # data/journal.db или CRYPTOPILOT_DB_PATH
_db_path: Path = _DEFAULT_DB

#: Поддерживаемые типы условий.
CONDITION_TYPES = (
    "price_above",
    "price_below",
    "rsi_above",
    "rsi_below",
    "change24h_abs",
    "volume_spike",
)
_NEEDS_KLINES = {"rsi_above", "rsi_below", "volume_spike"}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS alerts (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id        INTEGER NOT NULL,
    symbol         TEXT    NOT NULL,
    condition_type TEXT    NOT NULL,
    threshold      REAL    NOT NULL,
    direction      TEXT    NOT NULL,
    status         TEXT    NOT NULL DEFAULT 'active',
    created_at     TEXT    NOT NULL,
    fired_at       TEXT
);
"""

# Столбцы доставки добавляются к существующей таблице без потери данных.
_MIGRATE_COLUMNS = (
    ("actual", "REAL"),
    ("triggered_at", "TEXT"),
    ("delivered_at", "TEXT"),
    ("attempts", "INTEGER NOT NULL DEFAULT 0"),
    ("next_attempt_at", "TEXT"),
    ("last_error", "TEXT"),
)

#: Задержки перед повтором после сбоя отправки (минуты), по номеру попытки.
RETRY_BACKOFF_MIN = (1, 5, 15, 60, 180)
#: Максимум попыток отправки одного уведомления.
MAX_ATTEMPTS = len(RETRY_BACKOFF_MIN) + 1
#: «Аренда» выданного на отправку уведомления (сек): в это время его не выдадут второй раз.
LEASE_SEC = 300
#: Уведомление старше этого срока уже не актуально (условие — факт момента) → failed.
MAX_AGE_HOURS = 24

_DIRECTION = {
    "price_above": "above",
    "price_below": "below",
    "rsi_above": "above",
    "rsi_below": "below",
    "change24h_abs": "abs",
    "volume_spike": "spike",
}


class AlertError(Exception):
    """Понятная наружу ошибка (валидация, нет подписки и т.п.)."""


def set_db_path(path) -> None:
    """Переопределить путь к файлу БД (для тестов)."""
    global _db_path
    _db_path = Path(path)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _connect() -> sqlite3.Connection:
    _db_path.parent.mkdir(parents=True, exist_ok=True)
    con = _db_connect(_db_path)
    con.row_factory = sqlite3.Row
    con.execute(_SCHEMA)
    have = {r["name"] for r in con.execute("PRAGMA table_info(alerts)")}
    for name, decl in _MIGRATE_COLUMNS:
        if name not in have:
            con.execute(f"ALTER TABLE alerts ADD COLUMN {name} {decl}")
    return con


def _validate(condition_type: str, threshold: float) -> float:
    if condition_type not in CONDITION_TYPES:
        raise AlertError(
            "Неизвестный тип условия. Доступны: " + ", ".join(CONDITION_TYPES) + "."
        )
    try:
        threshold = float(threshold)
    except (TypeError, ValueError):
        raise AlertError("Порог должен быть числом.")

    if condition_type in ("price_above", "price_below") and threshold <= 0:
        raise AlertError("Цена-порог должна быть больше нуля.")
    if condition_type in ("rsi_above", "rsi_below") and not (0 <= threshold <= 100):
        raise AlertError("Порог RSI должен быть в диапазоне [0, 100].")
    if condition_type in ("change24h_abs", "volume_spike") and threshold <= 0:
        raise AlertError("Порог должен быть больше нуля.")
    return threshold


def add_alert(user_id: int, symbol: str, condition_type: str, threshold: float) -> dict:
    """Создать активную подписку, вернуть её данные (id, symbol, type, threshold)."""
    condition_type = str(condition_type).strip().lower()
    threshold = _validate(condition_type, threshold)
    symbol = symbol.upper().strip()

    with _connect() as con:
        cur = con.execute(
            "INSERT INTO alerts "
            "(user_id, symbol, condition_type, threshold, direction, status, created_at) "
            "VALUES (?, ?, ?, ?, ?, 'active', ?)",
            (int(user_id), symbol, condition_type, threshold,
             _DIRECTION[condition_type], _now()),
        )
        alert_id = int(cur.lastrowid)

    return {
        "id": alert_id,
        "symbol": symbol,
        "condition_type": condition_type,
        "threshold": threshold,
    }


def list_alerts(user_id: int) -> list[dict]:
    """Активные подписки пользователя."""
    with _connect() as con:
        rows = con.execute(
            "SELECT id, symbol, condition_type, threshold, created_at "
            "FROM alerts WHERE user_id = ? AND status = 'active' ORDER BY id",
            (int(user_id),),
        ).fetchall()
    return [dict(r) for r in rows]


def remove_alert(user_id: int, alert_id: int) -> bool:
    """Отменить активную подписку пользователя. Чужая/несуществующая — ошибка."""
    with _connect() as con:
        cur = con.execute(
            "DELETE FROM alerts WHERE id = ? AND user_id = ? AND status = 'active'",
            (int(alert_id), int(user_id)),
        )
        if cur.rowcount == 0:
            raise AlertError(
                f"Подписка №{alert_id} не найдена (или принадлежит другому пользователю)."
            )
    return True


def evaluate_condition(
    condition_type: str, threshold: float, metrics: dict
) -> tuple[bool, float | None]:
    """Проверить условие по метрикам. Возвращает (сработало, фактическое значение)."""
    if condition_type == "price_above":
        a = metrics.get("price")
        return (a is not None and a > threshold), a
    if condition_type == "price_below":
        a = metrics.get("price")
        return (a is not None and a < threshold), a
    if condition_type == "rsi_above":
        a = metrics.get("rsi")
        return (a is not None and a > threshold), a
    if condition_type == "rsi_below":
        a = metrics.get("rsi")
        return (a is not None and a < threshold), a
    if condition_type == "change24h_abs":
        ch = metrics.get("change24h")
        a = abs(ch) if ch is not None else None
        return (a is not None and a >= threshold), a
    if condition_type == "volume_spike":
        a = metrics.get("volume_ratio")
        return (a is not None and a >= threshold), a
    return False, None


def _iso(dt: datetime) -> str:
    return dt.isoformat()


def _mark_triggered(alert_id: int, actual: float | None) -> bool:
    """active → pending (атомарно). False, если подписку уже обработал другой проход."""
    now = _now()
    with _connect() as con:
        cur = con.execute(
            "UPDATE alerts SET status = 'pending', triggered_at = ?, actual = ?, "
            "attempts = 0, next_attempt_at = ? WHERE id = ? AND status = 'active'",
            (now, actual, now, int(alert_id)),
        )
        return cur.rowcount == 1


def confirm_delivery(alert_id: int) -> bool:
    """Отправка подтверждена (Telegram принял сообщение) → fired."""
    with _connect() as con:
        cur = con.execute(
            "UPDATE alerts SET status = 'fired', fired_at = ?, delivered_at = ?, "
            "last_error = NULL WHERE id = ? AND status = 'pending'",
            (_now(), _now(), int(alert_id)),
        )
        return cur.rowcount == 1


def record_delivery_failure(alert_id: int, error: str, permanent: bool = False) -> str:
    """Сбой отправки. Возвращает новый статус: 'pending' (повтор позже) или 'failed'.

    permanent=True — повтор бессмысленен (пользователь заблокировал бота и т.п.).
    """
    err = (error or "ошибка отправки")[:200]
    with _connect() as con:
        row = con.execute(
            "SELECT attempts FROM alerts WHERE id = ? AND status = 'pending'",
            (int(alert_id),),
        ).fetchone()
        if row is None:
            return "unknown"
        attempts = int(row["attempts"])
        if permanent or attempts >= MAX_ATTEMPTS:
            con.execute(
                "UPDATE alerts SET status = 'failed', last_error = ? WHERE id = ?",
                (err, int(alert_id)),
            )
            return "failed"
        delay = RETRY_BACKOFF_MIN[min(attempts, len(RETRY_BACKOFF_MIN)) - 1] if attempts else 1
        nxt = _iso(datetime.now(timezone.utc) + timedelta(minutes=delay))
        con.execute(
            "UPDATE alerts SET last_error = ?, next_attempt_at = ? WHERE id = ?",
            (err, nxt, int(alert_id)),
        )
        return "pending"


def _claim_due() -> list[dict]:
    """Выдать на отправку pending-уведомления, у которых подошло время (атомарная аренда)."""
    now_dt = datetime.now(timezone.utc)
    now = _iso(now_dt)
    lease = _iso(now_dt + timedelta(seconds=LEASE_SEC))
    expire_before = _iso(now_dt - timedelta(hours=MAX_AGE_HOURS))
    claimed: list[dict] = []
    with _connect() as con:
        # Слишком старые и исчерпавшие попытки — закрываем как failed (честно, не молча).
        con.execute(
            "UPDATE alerts SET status = 'failed', last_error = COALESCE(last_error, 'устарело') "
            "WHERE status = 'pending' AND (triggered_at < ? OR attempts >= ?) "
            "AND next_attempt_at <= ?",
            (expire_before, MAX_ATTEMPTS, now),
        )
        rows = con.execute(
            "SELECT id, user_id, symbol, condition_type, threshold, actual "
            "FROM alerts WHERE status = 'pending' AND next_attempt_at <= ? ORDER BY id",
            (now,),
        ).fetchall()
        for r in rows:
            cur = con.execute(
                "UPDATE alerts SET attempts = attempts + 1, next_attempt_at = ? "
                "WHERE id = ? AND status = 'pending' AND next_attempt_at <= ?",
                (lease, r["id"], now),
            )
            if cur.rowcount == 1:
                claimed.append({
                    "user_id": r["user_id"], "alert_id": r["id"], "symbol": r["symbol"],
                    "condition_type": r["condition_type"], "threshold": r["threshold"],
                    "actual": r["actual"],
                })
    return claimed


def delivery_stats() -> dict:
    """Сколько уведомлений в каждом состоянии (для мониторинга/админки)."""
    with _connect() as con:
        rows = con.execute("SELECT status, COUNT(*) AS n FROM alerts GROUP BY status").fetchall()
    return {r["status"]: r["n"] for r in rows}


def _all_active_alerts() -> list[dict]:
    with _connect() as con:
        rows = con.execute(
            "SELECT id, user_id, symbol, condition_type, threshold "
            "FROM alerts WHERE status = 'active' ORDER BY id"
        ).fetchall()
    return [dict(r) for r in rows]


async def _default_fetch_metrics(symbol: str, need_klines: bool) -> dict:
    """Собрать метрики по паре через Data Agent (кэш TTL 60с)."""
    ticker = await get_ticker_24h(symbol)
    metrics: dict = {}
    try:
        metrics["price"] = float(ticker.get("lastPrice"))
    except (TypeError, ValueError):
        metrics["price"] = None
    try:
        metrics["change24h"] = float(ticker.get("priceChangePercent"))
    except (TypeError, ValueError):
        metrics["change24h"] = None

    if need_klines:
        raw = await get_klines(symbol, "1h", limit=200)
        close = pd.to_numeric(pd.Series([c[4] for c in raw]), errors="coerce")
        volume = pd.to_numeric(pd.Series([c[5] for c in raw]), errors="coerce")
        metrics["rsi"] = float(ind.rsi(close, 14).iloc[-1])
        avg_vol = float(volume.tail(20).mean())
        metrics["volume_ratio"] = (
            float(volume.iloc[-1]) / avg_vol if avg_vol > 0 else 0.0
        )
    return metrics


async def run_check(fetcher=None) -> list[dict]:
    """Проверить подписки и вернуть уведомления, которые нужно ОТПРАВИТЬ.

    1) active-подписки с выполненным условием переводятся в pending (не «fired»!);
    2) возвращаются все pending, у которых подошло время отправки (новые и повторы).
    Вызывающий обязан после каждой отправки вызвать `confirm_delivery(alert_id)` при
    успехе или `record_delivery_failure(alert_id, текст)` при сбое — иначе уведомление
    вернётся через `LEASE_SEC` секунд.

    `fetcher(symbol, need_klines)` — awaitable, возвращает метрики (по умолчанию
    реальные данные). Сбой данных по паре пропускается (не выдумываем).
    """
    fetcher = fetcher or _default_fetch_metrics
    alerts = _all_active_alerts()

    by_symbol: dict[str, list[dict]] = defaultdict(list)
    for a in alerts:
        by_symbol[a["symbol"]].append(a)

    for symbol, group in by_symbol.items():
        need_klines = any(a["condition_type"] in _NEEDS_KLINES for a in group)
        try:
            metrics = await fetcher(symbol, need_klines)
        except DataAgentError:
            continue  # честно: нет данных — не трогаем подписку

        for a in group:
            fired, actual = evaluate_condition(
                a["condition_type"], a["threshold"], metrics
            )
            if fired:
                _mark_triggered(a["id"], actual)
    return _claim_due()
