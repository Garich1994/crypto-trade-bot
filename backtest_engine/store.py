"""Неизменяемая история прогонов и протоколов (SQLite, data/backtests.db).

- Записи только добавляются: UPDATE и DELETE запрещены триггерами базы (история сохраняется, в том числе
  неудачные и отклонённые результаты).
- Изоляция: каждая запись принадлежит владельцу (`owner_user_id`); чтение — только своих записей, фильтр в
  SQL-запросе (не в клиенте).
- Повторный подтверждающий прогон по тому же протоколу запрещён (уникальный индекс). Отказ ДО резервирования
  (verdict «refused») данные не открывал и протокол не расходует.
- Резервирование подтверждающего периода (Phase 05.1 §6.4) — АТОМАРНО и ДО загрузки проверочных данных:
  `reserve()` под блокировкой записи SQLite (BEGIN IMMEDIATE) проверяет, что протокол не использован и период не
  пересекается с другими резервированиями, и записывает резервирование. Уникальный индекс по протоколу не даёт двум
  одновременным процессам зарезервировать одно и то же. Резервирование неизменяемо: после сбоя питания, kill -9 или
  исключения период остаётся израсходованным. Ход прогона — отдельные записи событий (journal_written,
  data_opened, completed, failed); незавершённые резервирования находит `pending_reservations()`, а
  `recover_reservations()` дописывает журнал периодов и событие «aborted_recovered» (ничего не освобождая).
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
CREATE TABLE IF NOT EXISTS bt_reservations (
  reservation_id TEXT PRIMARY KEY, protocol_hash TEXT NOT NULL UNIQUE, owner_user_id INTEGER NOT NULL,
  created REAL NOT NULL, run_id TEXT NOT NULL, source TEXT NOT NULL, market TEXT NOT NULL, symbols TEXT NOT NULL,
  tf TEXT NOT NULL, start_ms INTEGER NOT NULL, end_ms INTEGER NOT NULL, pid INTEGER, host TEXT);
CREATE TABLE IF NOT EXISTS bt_reservation_events (
  event_id TEXT PRIMARY KEY, reservation_id TEXT NOT NULL, created REAL NOT NULL, kind TEXT NOT NULL,
  detail TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS bt_res_events ON bt_reservation_events(reservation_id);
CREATE TRIGGER IF NOT EXISTS bt_res_no_update BEFORE UPDATE ON bt_reservations
  BEGIN SELECT RAISE(ABORT, 'резервирование неизменяемо'); END;
CREATE TRIGGER IF NOT EXISTS bt_res_no_delete BEFORE DELETE ON bt_reservations
  BEGIN SELECT RAISE(ABORT, 'резервирование неизменяемо'); END;
CREATE TRIGGER IF NOT EXISTS bt_resev_no_update BEFORE UPDATE ON bt_reservation_events
  BEGIN SELECT RAISE(ABORT, 'журнал резервирований неизменяем'); END;
CREATE TRIGGER IF NOT EXISTS bt_resev_no_delete BEFORE DELETE ON bt_reservation_events
  BEGIN SELECT RAISE(ABORT, 'журнал резервирований неизменяем'); END;
"""


TERMINAL = ("completed", "failed", "aborted_recovered")


class ReservationError(Exception):
    pass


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

    def protocols(self, owner_user_id: int, limit: int = 50) -> list[dict]:
        """Зарегистрированные протоколы владельца, новые первыми (только чтение)."""
        with self._db() as con:
            rows = con.execute("SELECT hash, created, body FROM bt_protocols WHERE owner_user_id=? "
                               "ORDER BY created DESC LIMIT ?", (int(owner_user_id), int(limit))).fetchall()
        return [{"hash": r["hash"], "created": r["created"], "body": json.loads(r["body"])} for r in rows]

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

    # ---------------------------------------------------------------- резервирования подтверждающих периодов
    def reserve(self, *, protocol_hash: str, owner_user_id: int, run_id: str, source: str, market: str,
                symbols: list[str], tf: str, start_ms: int, end_ms: int, conflicts=None) -> str:
        """Атомарно зарезервировать период под протокол. `conflicts()` вызывается ВНУТРИ блокировки и
        возвращает текст причины отказа или None (проверка журнала периодов и пересечений)."""
        import os
        import socket
        rid = "rs_" + uuid.uuid4().hex[:16]
        con = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        con.row_factory = sqlite3.Row
        try:
            con.execute("BEGIN IMMEDIATE")
            try:
                if con.execute("SELECT 1 FROM bt_reservations WHERE protocol_hash=?", (protocol_hash,)).fetchone() \
                        or con.execute("SELECT 1 FROM bt_runs WHERE protocol_hash=? AND mode='confirmatory' AND "
                                       "verdict != 'refused'", (protocol_hash,)).fetchone():
                    raise ReservationError("протокол уже зарезервирован или использован другим прогоном")
                why = conflicts() if conflicts else None
                if why:
                    raise ReservationError(why)
                con.execute("INSERT INTO bt_reservations VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                            (rid, protocol_hash, owner_user_id, time.time(), run_id, source, market,
                             json.dumps(sorted(s.upper() for s in symbols)), tf, int(start_ms), int(end_ms),
                             os.getpid(), socket.gethostname()))
                con.execute("INSERT INTO bt_reservation_events VALUES (?,?,?,?,?)",
                            ("re_" + uuid.uuid4().hex[:16], rid, time.time(), "reserved", "{}"))
                con.execute("COMMIT")
            except BaseException:
                con.execute("ROLLBACK")
                raise
        finally:
            con.close()
        return rid

    def reservation_event(self, reservation_id: str, kind: str, detail: dict | None = None) -> None:
        with self._db() as con:
            con.execute("INSERT INTO bt_reservation_events VALUES (?,?,?,?,?)",
                        ("re_" + uuid.uuid4().hex[:16], reservation_id, time.time(), kind,
                         json.dumps(detail or {}, default=str)))

    def reservation_for(self, protocol_hash: str) -> dict | None:
        with self._db() as con:
            r = con.execute("SELECT * FROM bt_reservations WHERE protocol_hash=?", (protocol_hash,)).fetchone()
        return None if r is None else dict(r)

    def reservation_events(self, reservation_id: str) -> list[dict]:
        with self._db() as con:
            return [dict(r) for r in con.execute("SELECT * FROM bt_reservation_events WHERE reservation_id=? "
                                                 "ORDER BY created, rowid", (reservation_id,))]

    def reservation_periods(self) -> list[dict]:
        """Все резервирования (в любом состоянии) как записи периодов — для проверки пересечений."""
        out = []
        with self._db() as con:
            for r in con.execute("SELECT * FROM bt_reservations"):
                for sym in json.loads(r["symbols"]):
                    out.append({"source": r["source"], "market": r["market"], "symbol": sym, "tf": r["tf"],
                                "segment": "phase05_confirmatory_reservation", "start_ms": r["start_ms"],
                                "end_ms": r["end_ms"], "note": r["reservation_id"]})
        return out

    def pending_reservations(self) -> list[dict]:
        """Резервирования без завершающего события (процесс упал, выключен, убит или ещё работает)."""
        with self._db() as con:
            rows = con.execute(
                "SELECT * FROM bt_reservations r WHERE NOT EXISTS (SELECT 1 FROM bt_reservation_events e WHERE "
                "e.reservation_id = r.reservation_id AND e.kind IN (%s))" % ",".join("?" * len(TERMINAL)),
                TERMINAL).fetchall()
        return [dict(r) for r in rows]

    def recover_reservations(self, registry, *, older_than_s: float = 6 * 3600, now: float | None = None,
                             alive=None) -> list[dict]:
        """Восстановление после аварии: для незавершённых резервирований старше `older_than_s`, чей процесс
        не работает, — дописать журнал периодов (если не был записан) и событие «aborted_recovered».
        Период и протокол остаются израсходованными: восстановление ничего не освобождает."""
        import os
        import socket
        from backtest_engine import resources
        alive = alive or resources._pid_alive
        now = time.time() if now is None else now
        done = []
        for r in self.pending_reservations():
            same_host = r.get("host") == socket.gethostname()
            if now - r["created"] < older_than_s or (same_host and r.get("pid") and alive(int(r["pid"]))
                                                     and r["pid"] != os.getpid()):
                continue
            kinds = {e["kind"] for e in self.reservation_events(r["reservation_id"])}
            wrote = False
            if "journal_written" not in kinds and registry is not None:
                for sym in json.loads(r["symbols"]):
                    registry.record_usage(source=r["source"], market=r["market"], symbol=sym, tf=r["tf"],
                                          segment="phase05_confirmatory", start_ms=r["start_ms"], end_ms=r["end_ms"],
                                          note=f"protocol {r['protocol_hash']} reservation {r['reservation_id']} "
                                               "(восстановлено после аварии)")
                wrote = True
            self.reservation_event(r["reservation_id"], "aborted_recovered",
                                   {"journal_written_now": wrote, "previous_events": sorted(kinds)})
            done.append({"reservation_id": r["reservation_id"], "protocol_hash": r["protocol_hash"],
                         "journal_written_now": wrote})
        return done
