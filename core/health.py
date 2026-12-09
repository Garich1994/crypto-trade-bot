"""Пульс фоновых задач и проверка живости.

Каждый фоновый цикл (Сторож, автодайджест, автопуш, обслуживание, приём сообщений
Telegram) после итерации пишет отметку времени в таблицу `heartbeats`. По ней
healthcheck и деплой-проверка видят, что бот реально работает, а не только что
процесс жив. Запись пульса НИКОГДА не роняет вызывающий код.
"""
from __future__ import annotations

import time

from core.db import CORE_DB

_SCHEMA = """
CREATE TABLE IF NOT EXISTS heartbeats (
    name TEXT PRIMARY KEY,
    ts   REAL NOT NULL,
    info TEXT
);
"""


def beat(name: str, info: str | None = None) -> None:
    try:
        with CORE_DB.connect() as con:
            con.executescript(_SCHEMA)
            con.execute(
                "INSERT INTO heartbeats (name, ts, info) VALUES (?,?,?) "
                "ON CONFLICT(name) DO UPDATE SET ts = excluded.ts, info = excluded.info",
                (name, time.time(), (info or "")[:200]))
    except Exception:  # noqa: BLE001
        pass


def forget(name: str) -> None:
    """Удалить пульс задачи, которой в этом процессе нет (например, polling в режиме без Telegram)."""
    with CORE_DB.connect() as con:
        con.executescript(_SCHEMA)
        con.execute("DELETE FROM heartbeats WHERE name = ?", (name,))


def ages(now: float | None = None) -> dict[str, float]:
    """Возраст последнего пульса каждой задачи, секунды."""
    now = time.time() if now is None else now
    with CORE_DB.connect() as con:
        con.executescript(_SCHEMA)
        rows = con.execute("SELECT name, ts FROM heartbeats").fetchall()
    return {r["name"]: round(now - r["ts"], 1) for r in rows}


def db_ok() -> bool:
    """База читается и записывается (для /healthz)."""
    try:
        with CORE_DB.connect() as con:
            con.executescript(_SCHEMA)
            con.execute("SELECT 1").fetchone()
        return True
    except Exception:  # noqa: BLE001
        return False


#: Максимальный возраст пульса приёма сообщений Telegram, после которого /healthz = 503.
POLLING_STALE_SEC = 300


def liveness(now: float | None = None) -> tuple[bool, dict]:
    """(здоров, детали) для /healthz. Пульс polling проверяется, только если он был."""
    detail: dict = {"db": db_ok()}
    healthy = detail["db"]
    # Незавершённое восстановление набора баз (Phase 07.3): базы могут быть в смешанном состоянии.
    if (CORE_DB.path.parent / ".restore-in-progress.json").exists():
        healthy = False
        detail["restore"] = "incomplete"
    try:
        a = ages(now)
    except Exception:  # noqa: BLE001
        a = {}
    if "polling" in a:
        detail["polling_age_sec"] = a["polling"]
        if a["polling"] > POLLING_STALE_SEC:
            healthy = False
            detail["polling"] = "stale"
    return healthy, detail
