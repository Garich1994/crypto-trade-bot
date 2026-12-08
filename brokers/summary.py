"""Сводка четырёх контуров для владельца и 3D: только учёт и состояние, без цен, символов и котировок.

Журналы внешних контуров читаются только на чтение (`mode=ro`). Нет журнала — контур «не подключён», а не ноль.
"""
from __future__ import annotations

import os
import sqlite3
from pathlib import Path

from brokers.contours import CONTOURS

ROOT = Path(__file__).resolve().parent.parent


def _ledger_dir(env=None) -> Path:
    e = env if env is not None else os.environ
    return Path(e.get("BROKERS_DATA_DIR") or (ROOT / "data" / "brokers"))


def _read(path: Path) -> dict:
    con = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
    try:
        states = dict(con.execute("SELECT state, COUNT(*) FROM intents GROUP BY state").fetchall())
        eq = con.execute("SELECT * FROM equity ORDER BY ts_ms DESC LIMIT 1").fetchone()
        cols = [d[0] for d in con.execute("SELECT * FROM equity LIMIT 0").description]
    finally:
        con.close()
    last = dict(zip(cols, eq)) if eq else {}
    return {"open_positions": states.get("open", 0), "closed_trades": states.get("closed", 0),
            "pending_or_unknown": states.get("pending", 0) + states.get("submitted", 0) + states.get("unknown", 0),
            "rejected_or_blocked": states.get("rejected", 0) + states.get("blocked", 0),
            "equity_usd": last.get("equity"), "snapshot_ms": last.get("ts_ms")}


def contours_summary(env=None) -> list[dict]:
    e = env if env is not None else os.environ
    out = []
    for c in CONTOURS.values():
        row = {"contour": c.contour_id, "title": c.title, "kind": c.kind, "real_money": False}
        if c.kind == "internal":
            row["accounting"] = "virtual_accounts"           # учёт внутренних контуров — в своём разделе
        else:
            row["execution_enabled"] = (e.get(c.enable_env) or "").strip() == "1"
            path = _ledger_dir(e) / Path(c.ledger).name
            if not path.exists():
                row["status"] = "not_connected"
            else:
                try:
                    row.update(status="ledger", **_read(path))
                except sqlite3.Error as exc:
                    row.update(status="unavailable", reason=type(exc).__name__)
        out.append(row)
    return out
