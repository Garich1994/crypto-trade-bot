"""Неизменяемая история прогонов и протоколов (SQLite, data/backtests.db).

- Записи только добавляются: UPDATE и DELETE запрещены триггерами базы (история сохраняется, в том числе
  неудачные и отклонённые результаты).
- Изоляция: каждая запись принадлежит владельцу (`owner_user_id`); чтение — только своих записей, фильтр в
  SQL-запросе (не в клиенте).
- Повторный подтверждающий прогон по тому же протоколу запрещён (уникальный индекс). Отказ ДО запуска движка
  (verdict «refused») данные не открывал и протокол не расходует; сбой или отмена ПОСЛЕ запуска — расходует.
"""
from __future__ import annotations

import json
import sqlite3
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS bt_protocols (
  hash TEXT PRIMARY KEY, owner_user_id INTEGER NOT NULL, created REAL NOT NULL, body TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS bt_runs (
  run_id TEXT PRIMARY KEY, owner_user_id INTEGER NOT NULL, created REAL NOT NULL, mode TEXT NOT NULL,
  labels TEXT NOT NULL, protocol_hash TEXT, independent INTEGER NOT NULL, verdict TEXT,
  result_sha TEXT NOT NULL, code_version TEXT, report TEXT NOT NULL);
CREATE UNIQUE INDEX IF NOT EXISTS bt_one_confirmatory ON bt_runs(protocol_hash)
  WHERE mode = 'confirmatory' AND verdict != 'refused';
CREATE INDEX IF NOT EXISTS bt_runs_owner ON bt_runs(owner_user_id, created);
CREATE TRIGGER IF NOT EXISTS bt_runs_no_update BEFORE UPDATE ON bt_runs
  BEGIN SELECT RAISE(ABORT, 'история прогонов неизменяема'); END;
CREATE TRIGGER IF NOT EXISTS bt_runs_no_delete BEFORE DELETE ON bt_runs
  BEGIN SELECT RAISE(ABORT, 'история прогонов неизменяема'); END;
CREATE TRIGGER IF NOT EXISTS bt_protocols_no_update BEFORE UPDATE ON bt_protocols
  BEGIN SELECT RAISE(ABORT, 'протокол неизменяем'); END;
CREATE TRIGGER IF NOT EXISTS bt_protocols_no_delete BEFORE DELETE ON bt_protocols
  BEGIN SELECT RAISE(ABORT, 'протокол неизменяем'); END;
"""


def default_path() -> Path:
    return Path(__file__).resolve().parent.parent / "data" / "backtests.db"


class Store:
    def __init__(self, path: str | Path | None = None):
        self.path = Path(path) if path else default_path()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._db() as con:
            con.executescript(SCHEMA)

    @contextmanager
    def _db(self):
        con = sqlite3.connect(self.path, timeout=30)
        con.row_factory = sqlite3.Row
        try:
            yield con
            con.commit()
        finally:
            con.close()

    # ---------------------------------------------------------------- протоколы
    def register_protocol(self, protocol, owner_user_id: int) -> str:
        with self._db() as con:
            row = con.execute("SELECT owner_user_id FROM bt_protocols WHERE hash=?", (protocol.hash,)).fetchone()
            if row is not None:
                if row["owner_user_id"] != owner_user_id:
                    raise PermissionError("протокол с таким содержимым зарегистрирован другим владельцем")
                return protocol.hash
            con.execute("INSERT INTO bt_protocols VALUES (?,?,?,?)",
                        (protocol.hash, owner_user_id, time.time(), json.dumps(protocol.to_dict(), default=str)))
        return protocol.hash

    def protocol(self, h: str, owner_user_id: int | None) -> dict | None:
        with self._db() as con:
            r = con.execute("SELECT * FROM bt_protocols WHERE hash=? AND owner_user_id=?",
                            (h, owner_user_id)).fetchone()
        return None if r is None else {**dict(r), "body": json.loads(r["body"])}

    def protocol_used(self, h: str) -> bool:
        with self._db() as con:
            return con.execute("SELECT 1 FROM bt_runs WHERE protocol_hash=? AND mode='confirmatory' "
                               "AND verdict != 'refused'",
                               (h,)).fetchone() is not None

    # ---------------------------------------------------------------- прогоны
    def record_run(self, *, owner_user_id: int, mode: str, labels: list[str], report: dict, result_sha: str,
                   protocol_hash: str | None = None, independent: bool = False, verdict: str | None = None,
                   code_version: str | None = None, run_id: str | None = None) -> str:
        rid = run_id or "bt_" + uuid.uuid4().hex[:16]
        with self._db() as con:
            con.execute("INSERT INTO bt_runs VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                        (rid, owner_user_id, time.time(), mode, json.dumps(labels), protocol_hash, int(independent),
                         verdict, result_sha, code_version, json.dumps(report, default=str)))
        return rid

    def runs(self, owner_user_id: int, limit: int = 50) -> list[dict]:
        with self._db() as con:
            rows = con.execute("SELECT run_id, created, mode, labels, protocol_hash, independent, verdict, result_sha "
                               "FROM bt_runs WHERE owner_user_id=? ORDER BY created DESC LIMIT ?",
                               (owner_user_id, int(limit))).fetchall()
        return [dict(r) for r in rows]

    def run(self, run_id: str, owner_user_id: int) -> dict | None:
        with self._db() as con:
            r = con.execute("SELECT * FROM bt_runs WHERE run_id=? AND owner_user_id=?",
                            (run_id, owner_user_id)).fetchone()
        return None if r is None else {**dict(r), "report": json.loads(r["report"])}
