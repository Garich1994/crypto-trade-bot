"""Долговечный централизованный журнал событий агентов (docs/AGENT_EVENT_ARCHITECTURE.md, Phase 07).

Гарантии:
- `server_seq` — глобальный монотонный номер (SQLite AUTOINCREMENT: номера не переиспользуются даже после
  обрезки); `event_id` уникален, повторная запись того же события не создаёт дубля (идемпотентность);
- append-only: UPDATE запрещён триггером; удаление — только обрезкой хранения (`prune`), граница обрезки
  записывается (`pruned_through_seq`), клиент с более старым курсором получает `resync_required`;
- критические группы событий пишутся атомарно (`append_many` — одна транзакция);
- журнал на диске (WAL) переживает перезапуск процесса; `recover()` сообщает состояние после старта;
- изоляция: фильтр видимости выполняется в SQL-запросе (`query`), а не в клиенте;
- payload ≤ `MAX_EVENT_BYTES`, секреты вычищаются по ключам и по виду значений, схема версионируется;
- потерянные (отклонённые) события учитываются: счётчики и таблица `journal_rejects` без содержимого события;
- размер ограничен: `AGENT_EVENTS_RETENTION_DAYS` и `AGENT_EVENTS_MAX_ROWS`.

Локальный номер события внутри процесса (`wf_seq`) и глобальный `server_seq` — разные поля.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone

SCHEMA_VERSION = 1
MAX_EVENT_BYTES = 8192
VISIBILITY = ("public", "user", "owner")
REQUIRED = ("event_id", "ts", "type", "visibility", "agent_id")
EVENT_TYPES = (
    "task.queued", "task.started", "task.progress", "task.succeeded", "task.failed", "task.cancelled",
    "task.timed_out", "task.retry_scheduled", "task.awaiting_approval",
    "handoff.sent", "handoff.received", "handoff.ack", "handoff.redelivered", "handoff.lost",
    "data.fetch", "data.stale", "data.unavailable", "data.changed",
    "hypothesis.created", "decision.made", "action.recorded",
    "workflow.started", "workflow.succeeded", "workflow.failed", "workflow.cancelled",
    "workflow.paused", "workflow.resumed",
    "system.heartbeat", "system.recover", "system.maintenance",
    "agent.registered", "agent.enabled", "agent.disabled", "schedule.fired", "schedule.skipped",
)
_SECRET_KEYS = {"token", "api_key", "apikey", "secret", "password", "passwd", "init_data", "initdata", "cookie",
                "authorization", "private_key", "session", "bearer", "signature"}
_SECRET_VALUES = (
    re.compile(r"\b\d{6,12}:[A-Za-z0-9_-]{30,}\b"),            # токен Telegram-бота
    re.compile(r"(?i)bearer\s+[A-Za-z0-9._~+/=-]{12,}"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    re.compile(r"(?i)\b(?:api[_-]?key|secret|password)\s*[=:]\s*\S{6,}"),
    re.compile(r"(?<!sha256:)\b[A-Za-z0-9]{64}\b"),            # длинные ключи вида HMAC/API secret
    # (хеш содержимого «sha256:<64 hex>» — не секрет: по нему получатель сверяет результат)
)
SCHEMA = """
CREATE TABLE IF NOT EXISTS agent_events (
    server_seq INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id TEXT NOT NULL UNIQUE,
    ts TEXT NOT NULL, ts_ms INTEGER NOT NULL,
    type TEXT NOT NULL, visibility TEXT NOT NULL, owner_user_id INTEGER,
    agent_id TEXT NOT NULL, department_id TEXT, workflow_id TEXT, task_id TEXT, correlation_id TEXT,
    wf_seq INTEGER, schema_version INTEGER NOT NULL, body TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_ev_owner ON agent_events(owner_user_id, server_seq);
CREATE INDEX IF NOT EXISTS ix_ev_agent ON agent_events(agent_id, server_seq);
CREATE INDEX IF NOT EXISTS ix_ev_wf ON agent_events(workflow_id, server_seq);
CREATE INDEX IF NOT EXISTS ix_ev_dep ON agent_events(department_id, server_seq);
CREATE INDEX IF NOT EXISTS ix_ev_ts ON agent_events(ts_ms);
CREATE TRIGGER IF NOT EXISTS agent_events_append_only BEFORE UPDATE ON agent_events
    BEGIN SELECT RAISE(ABORT, 'журнал событий только дополняется'); END;
CREATE TABLE IF NOT EXISTS journal_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS journal_rejects (
    id INTEGER PRIMARY KEY AUTOINCREMENT, ts_ms INTEGER NOT NULL, reason TEXT NOT NULL, event_type TEXT
);
"""


class JournalError(Exception):
    """Событие отклонено (схема, размер, видимость). Причина учтена в журнале потерь."""


def now_iso(t: float | None = None) -> str:
    dt = datetime.fromtimestamp(time.time() if t is None else t, tz=timezone.utc)
    return dt.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _ts_ms(ts: str) -> int:
    return int(datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp() * 1000)


def scrub(v):
    """Удалить секреты: ключи из чёрного списка и значения, похожие на токены/ключи."""
    if isinstance(v, dict):
        return {k: ("[скрыто]" if str(k).lower() in _SECRET_KEYS else scrub(x)) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [scrub(x) for x in v]
    if isinstance(v, str):
        for rx in _SECRET_VALUES:
            v = rx.sub("[скрыто]", v)
        return v
    return v


class Viewer:
    """Кто читает журнал. Гость: user_id=None. Владелец платформы: is_owner=True (видит всё)."""

    def __init__(self, user_id: int | None, *, is_owner: bool = False):
        self.user_id = None if user_id is None else int(user_id)
        self.is_owner = bool(is_owner)


class EventJournal:
    def __init__(self, path: str, *, retention_days: float | None = None, max_rows: int | None = None,
                 clock=time.time):
        self.path, self.clock = path, clock
        self.retention_days = float(retention_days if retention_days is not None
                                    else os.environ.get("AGENT_EVENTS_RETENTION_DAYS", 30))
        self.max_rows = int(max_rows if max_rows is not None else os.environ.get("AGENT_EVENTS_MAX_ROWS", 500_000))
        self._lock = threading.RLock()
        self._new = threading.Condition(self._lock)
        self.listeners: list = []                    # вызываются после фиксации новых событий (будят SSE-потоки)
        self._con = sqlite3.connect(path, isolation_level=None, check_same_thread=False, timeout=10)
        self._con.row_factory = sqlite3.Row
        if path != ":memory:":
            self._con.execute("PRAGMA journal_mode=WAL")
        self._con.execute("PRAGMA synchronous=NORMAL")
        self._con.executescript(SCHEMA)

    # ------------------------------------------------------------------ запись
    @contextmanager
    def _tx(self):
        with self._lock:
            self._con.execute("BEGIN IMMEDIATE")
            try:
                yield self._con
                self._con.execute("COMMIT")
            except BaseException:
                self._con.execute("ROLLBACK")
                raise

    def _reject(self, reason: str, etype) -> None:
        with self._lock:
            self._con.execute("INSERT INTO journal_rejects(ts_ms, reason, event_type) VALUES (?,?,?)",
                              (int(self.clock() * 1000), reason, None if etype is None else str(etype)[:64]))
            self._bump("rejected_total")

    def _bump(self, key: str, n: int = 1) -> None:
        self._con.execute("INSERT INTO journal_meta(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET "
                          "value = CAST(value AS INTEGER) + ?", (key, str(n), n))

    def _prepare(self, ev: dict) -> tuple[dict, str]:
        ev = dict(ev)
        ev.setdefault("event_id", str(uuid.uuid4()))
        ev.setdefault("ts", now_iso(self.clock()))
        ev.setdefault("schema_version", SCHEMA_VERSION)
        for f in REQUIRED:
            if not ev.get(f):
                raise JournalError(f"нет обязательного поля {f}")
        if ev["type"] not in EVENT_TYPES:
            raise JournalError(f"неизвестный тип события {ev['type']}")
        if ev["visibility"] not in VISIBILITY:
            raise JournalError("неизвестная видимость")
        if ev["visibility"] == "user" and ev.get("owner_user_id") is None:
            raise JournalError("событие пользователя без owner_user_id")
        if ev["visibility"] == "public" and ev.get("owner_user_id") is not None:
            raise JournalError("публичное событие не содержит идентификатор пользователя")
        ev.pop("server_seq", None)                   # номер присваивает только журнал
        ev = scrub(ev)
        body = json.dumps(ev, ensure_ascii=False, sort_keys=True, default=str)
        if len(body.encode("utf-8")) > MAX_EVENT_BYTES:
            raise JournalError(f"событие больше {MAX_EVENT_BYTES} байт: большие результаты — по ссылке result.ref")
        return ev, body

    def _insert(self, con, ev: dict, body: str) -> tuple[int, bool]:
        row = con.execute("SELECT server_seq FROM agent_events WHERE event_id=?", (ev["event_id"],)).fetchone()
        if row is not None:                          # дубль: номер не расходуется
            return int(row[0]), False
        cur = con.execute(
            "INSERT OR IGNORE INTO agent_events(event_id, ts, ts_ms, type, visibility, owner_user_id, agent_id, "
            "department_id, workflow_id, task_id, correlation_id, wf_seq, schema_version, body) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (ev["event_id"], ev["ts"], _ts_ms(ev["ts"]), ev["type"], ev["visibility"], ev.get("owner_user_id"),
             ev["agent_id"], ev.get("department_id"), ev.get("workflow_id"), ev.get("task_id"),
             ev.get("correlation_id"), ev.get("wf_seq"), int(ev["schema_version"]), body))
        if cur.rowcount == 1:
            return int(cur.lastrowid), True
        row = con.execute("SELECT server_seq FROM agent_events WHERE event_id=?", (ev["event_id"],)).fetchone()
        return int(row[0]), False

    def append(self, ev: dict) -> dict:
        """Записать событие. Возвращает событие с `server_seq` (для дубля — номер ранее записанного)."""
        return self.append_many([ev])[0]

    def append_many(self, events: list[dict]) -> list[dict]:
        """Атомарная запись группы: или все события, или ни одного."""
        prepared = []
        for ev in events:
            try:
                prepared.append(self._prepare(ev))
            except JournalError as e:
                self._reject(str(e)[:120], ev.get("type") if isinstance(ev, dict) else None)
                raise
        out = []
        with self._tx() as con:
            for ev, body in prepared:
                seq, new = self._insert(con, ev, body)
                out.append({**ev, "server_seq": seq, "duplicate": not new})
            self._new.notify_all()
        if any(not o["duplicate"] for o in out):
            for fn in list(self.listeners):
                try:
                    fn()
                except Exception:  # noqa: BLE001 — уведомление не должно мешать записи
                    pass
        return out

    # ------------------------------------------------------------------ чтение
    @staticmethod
    def _visibility_sql(viewer: Viewer) -> tuple[str, list]:
        if viewer.is_owner:
            return "1=1", []
        if viewer.user_id is None:
            return "visibility='public'", []
        return "(visibility='public' OR (visibility='user' AND owner_user_id=?))", [viewer.user_id]

    def query(self, viewer: Viewer, *, since: int = 0, limit: int = 200, agent: str | None = None,
              department: str | None = None, workflow: str | None = None, etype: str | None = None) -> dict:
        """События с server_seq > since, видимые этому читателю, с фильтрами на сервере.

        Пропуски номеров в ответе допустимы (фильтры, видимость, обрезка) — клиент продолжает с `next_since`,
        а не с ожидаемого «следующего» номера."""
        limit = max(1, min(int(limit), 1000))
        since = max(0, int(since))
        pruned = self.pruned_through()
        where, args = self._visibility_sql(viewer)
        sql = f"SELECT server_seq, body FROM agent_events WHERE server_seq > ? AND {where}"
        params: list = [since, *args]
        for col, val in (("agent_id", agent), ("department_id", department), ("workflow_id", workflow),
                         ("type", etype)):
            if val:
                sql += f" AND {col} = ?"
                params.append(val)
        sql += " ORDER BY server_seq LIMIT ?"
        params.append(limit)
        with self._lock:
            rows = self._con.execute(sql, params).fetchall()
            head = self.head_seq()
        events = [self._present({**json.loads(r["body"]), "server_seq": int(r["server_seq"])}, viewer)
                  for r in rows]
        next_since = events[-1]["server_seq"] if len(events) == limit else max(since, head)
        return {"events": events, "server_seq": head, "next_since": next_since,
                "resync_required": since > 0 and since < pruned, "pruned_through_seq": pruned,
                "more": len(events) == limit}

    def _salt(self) -> str:
        with self._lock:
            r = self._con.execute("SELECT value FROM journal_meta WHERE key='pseudonym_salt'").fetchone()
            if r:
                return r[0]
            salt = uuid.uuid4().hex
            self._con.execute("INSERT OR IGNORE INTO journal_meta(key, value) VALUES ('pseudonym_salt', ?)", (salt,))
            return self._con.execute("SELECT value FROM journal_meta WHERE key='pseudonym_salt'").fetchone()[0]

    def pseudonym(self, user_id: int) -> str:
        import hashlib
        return "u_" + hashlib.sha256(f"{self._salt()}:{int(user_id)}".encode()).hexdigest()[:12]

    def _present(self, ev: dict, viewer: Viewer) -> dict:
        """Владелец видит чужие события с обезличенным идентификатором пользователя; свой id — как есть."""
        uid = ev.get("owner_user_id")
        if uid is not None and viewer.is_owner and uid != viewer.user_id:
            ev["owner_user_id"] = self.pseudonym(uid)
        return ev

    def head_seq(self) -> int:
        with self._lock:
            r = self._con.execute("SELECT seq FROM sqlite_sequence WHERE name='agent_events'").fetchone()
        return int(r[0]) if r else 0

    def pruned_through(self) -> int:
        with self._lock:
            r = self._con.execute("SELECT value FROM journal_meta WHERE key='pruned_through_seq'").fetchone()
        return int(r[0]) if r else 0

    def wait_for(self, after_seq: int, timeout: float) -> bool:
        """Ждать в этом процессе новое событие после after_seq (для SSE). True — появилось."""
        with self._new:
            if self.head_seq() > after_seq:
                return True
            self._new.wait(timeout)
            return self.head_seq() > after_seq

    # ------------------------------------------------------------------ обслуживание
    def max_wf_seq(self, workflow_id: str) -> int:
        with self._lock:
            r = self._con.execute("SELECT MAX(wf_seq) FROM agent_events WHERE workflow_id=?", (workflow_id,)).fetchone()
        return int(r[0] or 0)

    def stats(self) -> dict:
        with self._lock:
            n = self._con.execute("SELECT COUNT(*) FROM agent_events").fetchone()[0]
            meta = {r["key"]: r["value"] for r in self._con.execute("SELECT key, value FROM journal_meta")}
            rej = [dict(r) for r in self._con.execute(
                "SELECT reason, COUNT(*) AS n FROM journal_rejects GROUP BY reason ORDER BY n DESC LIMIT 10")]
        size = os.path.getsize(self.path) if self.path != ":memory:" and os.path.exists(self.path) else None
        return {"rows": int(n), "head_seq": self.head_seq(), "pruned_through_seq": self.pruned_through(),
                "rejected_total": int(meta.get("rejected_total", 0)),
                "pruned_total": int(meta.get("pruned_total", 0)), "rejects_by_reason": rej,
                "db_bytes": size, "max_rows": self.max_rows, "retention_days": self.retention_days}

    def prune(self) -> int:
        """Обрезка по сроку и числу строк. Граница записывается: клиенты с более старым курсором — resync."""
        cutoff = int((self.clock() - self.retention_days * 86400) * 1000)
        with self._tx() as con:
            hi_age = con.execute("SELECT MAX(server_seq) FROM agent_events WHERE ts_ms < ?", (cutoff,)).fetchone()[0]
            n = con.execute("SELECT COUNT(*) FROM agent_events").fetchone()[0]
            hi_rows = None
            if n > self.max_rows:
                hi_rows = con.execute("SELECT server_seq FROM agent_events ORDER BY server_seq LIMIT 1 OFFSET ?",
                                      (n - self.max_rows - 1,)).fetchone()[0]
            hi = max(x for x in (hi_age or 0, hi_rows or 0))
            if not hi:
                return 0
            removed = con.execute("DELETE FROM agent_events WHERE server_seq <= ?", (hi,)).rowcount
            con.execute("INSERT INTO journal_meta(key, value) VALUES ('pruned_through_seq', ?) "
                        "ON CONFLICT(key) DO UPDATE SET value = MAX(CAST(value AS INTEGER), ?)", (str(hi), hi))
            self._bump("pruned_total", removed)
        return removed

    def recover(self) -> dict:
        """После перезапуска: целостность базы и текущий номер. Журнал сам по себе ничего не «досылает»."""
        with self._lock:
            ok = self._con.execute("PRAGMA quick_check").fetchone()[0] == "ok"
        return {"integrity": "ok" if ok else "damaged", "head_seq": self.head_seq(),
                "pruned_through_seq": self.pruned_through()}

    def close(self) -> None:
        with self._lock:
            self._con.close()
