"""Структурированный audit trail: кто, что, над чем, с каким результатом.

Каждое событие пишется в таблицу audit_log (SQLite) и строкой JSON в лог
"cryptopilot.audit". Запись аудита НИКОГДА не роняет вызывающий код.
Секреты сюда не попадают: details фильтруются по чёрному списку ключей.
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timezone

from core.db import CORE_DB
from core.roles import role_of

logger = logging.getLogger("cryptopilot.audit")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS audit_log (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    ts        TEXT NOT NULL,
    actor_id  INTEGER,
    role      TEXT NOT NULL,
    channel   TEXT NOT NULL,
    action    TEXT NOT NULL,
    target    TEXT,
    result    TEXT NOT NULL,
    ip        TEXT,
    details   TEXT
);
CREATE INDEX IF NOT EXISTS idx_audit_ts ON audit_log(ts);
CREATE INDEX IF NOT EXISTS idx_audit_actor ON audit_log(actor_id);
"""

_SECRET_KEYS = ("token", "secret", "key", "hash", "password", "init_data", "initdata",
                "signature", "cookie", "authorization")


def _clean(details: dict | None) -> dict:
    out = {}
    for k, v in (details or {}).items():
        if any(s in str(k).lower() for s in _SECRET_KEYS):
            out[k] = "[скрыто]"
        else:
            out[k] = v if isinstance(v, (int, float, bool, type(None))) else str(v)[:300]
    return out


def audit(action: str, *, actor_id: int | None = None, channel: str = "system",
          target: str | None = None, result: str = "ok", ip: str | None = None,
          details: dict | None = None) -> None:
    rec = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "actor_id": actor_id, "role": role_of(actor_id), "channel": channel,
        "action": action, "target": target, "result": result, "ip": ip,
        "details": _clean(details),
    }
    try:
        logger.info(json.dumps(rec, ensure_ascii=False, default=str))
    except Exception:  # noqa: BLE001
        pass
    try:
        with CORE_DB.connect() as con:
            con.executescript(_SCHEMA)
            con.execute(
                "INSERT INTO audit_log (ts, actor_id, role, channel, action, target, "
                "result, ip, details) VALUES (?,?,?,?,?,?,?,?,?)",
                (rec["ts"], actor_id, rec["role"], channel, action, target, result, ip,
                 json.dumps(rec["details"], ensure_ascii=False, default=str)),
            )
    except Exception:  # noqa: BLE001 — аудит не должен ронять операцию
        logger.exception("audit: не удалось записать событие %s", action)


def recent(limit: int = 100, action_prefix: str | None = None) -> list[dict]:
    with CORE_DB.connect() as con:
        con.executescript(_SCHEMA)
        if action_prefix:
            rows = con.execute(
                "SELECT * FROM audit_log WHERE action LIKE ? ORDER BY id DESC LIMIT ?",
                (action_prefix + "%", int(limit))).fetchall()
        else:
            rows = con.execute("SELECT * FROM audit_log ORDER BY id DESC LIMIT ?",
                               (int(limit),)).fetchall()
    return [dict(r) for r in rows]


#: Сколько дней хранить события аудита и максимум строк (ограничение роста журнала).
DEFAULT_RETENTION_DAYS = 180
DEFAULT_MAX_ROWS = 200_000


def prune(retention_days: float = DEFAULT_RETENTION_DAYS, max_rows: int = DEFAULT_MAX_ROWS,
          now: datetime | None = None) -> dict:
    """Ограничить рост журнала: удалить старше `retention_days` и всё сверх `max_rows`.

    Сначала удаляются самые старые записи. Копии базы (`core/backup.py`) содержат журнал
    за срок их хранения. Возвращает {'deleted_old', 'deleted_over_cap', 'rows'}.
    """
    from datetime import timedelta
    now = now or datetime.now(timezone.utc)
    cutoff = (now - timedelta(days=retention_days)).isoformat()
    with CORE_DB.connect() as con:
        con.executescript(_SCHEMA)
        old = con.execute("DELETE FROM audit_log WHERE ts < ?", (cutoff,)).rowcount
        total = con.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0]
        over = 0
        if total > max_rows:
            over = con.execute(
                "DELETE FROM audit_log WHERE id IN (SELECT id FROM audit_log "
                "ORDER BY id ASC LIMIT ?)", (total - max_rows,)).rowcount
        rows = con.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0]
    return {"deleted_old": old, "deleted_over_cap": over, "rows": rows}
