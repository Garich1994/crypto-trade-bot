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
