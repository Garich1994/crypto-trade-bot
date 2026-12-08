"""Фоновое обслуживание: ежедневная копия БД и ограничение роста служебных таблиц.

Вызывается циклом бота раз в 30 минут (`bot/main.py::_maintenance_loop`) и командой
`python -m core.maintenance`. Бэкап делается, только если последний старше 24 часов
(или копий нет) — то есть сразу после старта на новом сервере и далее раз в сутки.
Ошибки не бросаются наружу: сбой обслуживания не должен ронять бота; он виден в
`/api/admin/health` и в статусе деплоя.

Настройки (необязательные, `.env`): BACKUP_ENABLED (1), BACKUP_DIR (data/backups),
BACKUP_INTERVAL_HOURS (24), BACKUP_KEEP_DAILY (7), BACKUP_KEEP_WEEKLY (4),
BACKUP_KEEP_PREDEPLOY (5), BACKUP_MAX_TOTAL_MB (500), AUDIT_RETENTION_DAYS (180),
AUDIT_MAX_ROWS (200000).
"""
from __future__ import annotations

import logging
import os
import time
from datetime import datetime, timezone
from pathlib import Path

from core import audit, backup
from core.db import CORE_DB

logger = logging.getLogger("cryptopilot.maintenance")

_PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _num(name: str, default: float) -> float:
    try:
        raw = os.environ.get(name, "").strip()
        return float(raw) if raw else default
    except ValueError:
        return default


def backup_dir() -> Path:
    env = os.environ.get("BACKUP_DIR", "").strip()
    if env:
        return Path(env)
    # Рядом с базой: data/backups (в Docker — внутри тома ./data).
    return CORE_DB.path.parent / "backups"


def enabled() -> bool:
    return os.environ.get("BACKUP_ENABLED", "1").strip().lower() not in ("0", "false", "no", "off")


def prune_tables(now: datetime | None = None) -> dict:
    """Ограничить рост аудита, отказов Safety Engine, идемпотентных ключей и сессий."""
    now = now or datetime.now(timezone.utc)
    out: dict = {}
    out["audit"] = audit.prune(_num("AUDIT_RETENTION_DAYS", audit.DEFAULT_RETENTION_DAYS),
                               int(_num("AUDIT_MAX_ROWS", audit.DEFAULT_MAX_ROWS)), now)
    t = time.time()
    with CORE_DB.connect() as con:
        # Идемпотентные ключи нужны только в пределах окна повтора запроса — храним 30 суток.
        try:
            out["safety_ops"] = con.execute(
                "DELETE FROM safety_ops WHERE created_at < ?", (t - 30 * 86400,)).rowcount
        except Exception:  # noqa: BLE001 — таблицы может ещё не быть
            out["safety_ops"] = 0
        try:
            out["safety_rejections"] = con.execute(
                "DELETE FROM safety_rejections WHERE id IN (SELECT id FROM safety_rejections "
                "ORDER BY id ASC LIMIT MAX(0, (SELECT COUNT(*) FROM safety_rejections) - 100000))"
            ).rowcount
        except Exception:  # noqa: BLE001
            out["safety_rejections"] = 0
        try:
            out["auth_sessions"] = con.execute(
                "DELETE FROM auth_sessions WHERE expires_at < ?", (t - 30 * 86400,)).rowcount
        except Exception:  # noqa: BLE001
            out["auth_sessions"] = 0
    return out


def run_once(now: datetime | None = None) -> dict:
    """Один проход обслуживания. Никогда не бросает исключений."""
    res: dict = {}
    try:
        if enabled():
            res["backup"] = backup.run_daily(
                CORE_DB.path, backup_dir(),
                interval_hours=_num("BACKUP_INTERVAL_HOURS", 24),
                now=now,
                keep_daily=int(_num("BACKUP_KEEP_DAILY", backup.DEFAULT_KEEP_DAILY)),
                keep_weekly=int(_num("BACKUP_KEEP_WEEKLY", backup.DEFAULT_KEEP_WEEKLY)),
                keep_predeploy=int(_num("BACKUP_KEEP_PREDEPLOY", backup.DEFAULT_KEEP_PREDEPLOY)),
                max_total_mb=_num("BACKUP_MAX_TOTAL_MB", backup.DEFAULT_MAX_TOTAL_MB))
            # ПОЛНЫЙ набор всех баз в data/ (база приложения, MDE, Strategy Lab, Backtesting, MI, корпорация),
            # снятых в один момент времени (Phase 07.3) — раз в сутки.
            res["backup_set"] = backup.run_daily_set(
                CORE_DB.path.parent, backup_dir(), exclude=(backup_dir(),),
                interval_hours=_num("BACKUP_INTERVAL_HOURS", 24), now=now,
                keep=int(_num("BACKUP_KEEP_SETS", backup.DEFAULT_KEEP_SETS)),
                max_total_mb=_num("BACKUP_SETS_MAX_TOTAL_MB", backup.DEFAULT_SETS_MAX_TOTAL_MB))
        else:
            res["backup"] = {"ran": False, "disabled": True}
    except Exception as exc:  # noqa: BLE001
        logger.exception("maintenance: backup")
        res["backup"] = {"ran": False, "error": str(exc)[:200]}
    try:
        res["prune"] = prune_tables(now)
    except Exception as exc:  # noqa: BLE001
        logger.exception("maintenance: prune")
        res["prune"] = {"error": str(exc)[:200]}
    if res.get("backup", {}).get("ran"):
        audit.audit("system.backup", channel="system",
                    result="ok", details={"file": res["backup"].get("file")})
    return res


def status() -> dict:
    """Сводка для /api/admin/health: копии, их проверка, пульс."""
    st = backup.read_status(backup_dir())
    items = backup.list_backups(backup_dir())
    return {
        "enabled": enabled(),
        "dir": str(backup_dir()),
        "count": len(items),
        "latest": items[0]["file"] if items else None,
        "latest_age_hours": (round((datetime.now(timezone.utc) - items[0]["at"]).total_seconds()
                                   / 3600, 1) if items else None),
        "last_ok_at": st.get("last_ok_at"),
        "last_verify_ok": st.get("last_verify_ok"),
        "last_error": st.get("last_error"),
        "retention": st.get("retention"),
    }


if __name__ == "__main__":
    import json
    print(json.dumps(run_once(), ensure_ascii=False, indent=2, default=str))
