"""Agent Communication Protocol: передача результата между агентами с подтверждением получения.

Конверт результата: result_id, source_agent, target_agent, workflow_id, task_id (отправителя), target_task_id,
data_refs, provenance, timestamp, schema_version, confidence, limitations, result_hash.

Жизненный цикл: sent → received → acked (или lost после исчерпания повторов).
- передача считается состоявшейся ТОЛЬКО после подтверждения получения (`acked`);
- получатель проверяет хеш: искажённый результат не принимается;
- повторная доставка того же result_id не создаёт дубля (идемпотентность по result_id);
- неподтверждённые передачи после перезапуска досылаются (`redeliver`), после `max_attempts` — `lost`;
- события handoff.* пишутся только при реальной передаче, «для визуализации» ничего не создаётся.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager

from corp.journal import now_iso

SCHEMA_VERSION = 1
_SCHEMA = """
CREATE TABLE IF NOT EXISTS handoffs (
    result_id TEXT PRIMARY KEY, workflow_id TEXT NOT NULL, task_id TEXT NOT NULL, target_task_id TEXT,
    source_agent TEXT NOT NULL, target_agent TEXT NOT NULL, owner_user_id INTEGER,
    created_ts TEXT NOT NULL, schema_version INTEGER NOT NULL, confidence TEXT, limitations TEXT NOT NULL,
    data_refs TEXT NOT NULL, provenance TEXT NOT NULL, result_hash TEXT NOT NULL, body TEXT NOT NULL,
    status TEXT NOT NULL, attempts INTEGER NOT NULL, last_sent_ms INTEGER NOT NULL, received_ms INTEGER,
    acked_ms INTEGER
);
CREATE INDEX IF NOT EXISTS ix_handoff_target ON handoffs(target_task_id);
CREATE INDEX IF NOT EXISTS ix_handoff_status ON handoffs(status, last_sent_ms);
CREATE TRIGGER IF NOT EXISTS handoff_body_frozen BEFORE UPDATE OF body, result_hash, source_agent, target_agent
    ON handoffs BEGIN SELECT RAISE(ABORT, 'содержимое переданного результата неизменяемо'); END;
"""


class ProtocolError(Exception):
    pass


def result_hash(body) -> str:
    return "sha256:" + hashlib.sha256(json.dumps(body, ensure_ascii=False, sort_keys=True,
                                                 default=str).encode("utf-8")).hexdigest()


class Handoffs:
    def __init__(self, con: sqlite3.Connection, lock: threading.RLock, emit, *, clock=time.time,
                 ack_timeout_s: float = 30.0, max_attempts: int = 3):
        self._con, self._lock, self._emit, self.clock = con, lock, emit, clock
        self.ack_timeout_s, self.max_attempts = ack_timeout_s, max_attempts
        self._con.executescript(_SCHEMA)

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

    def _ms(self) -> int:
        return int(self.clock() * 1000)

    def send(self, *, workflow_id: str, task_id: str, target_task_id: str | None, source_agent: str,
             target_agent: str, body: dict, owner_user_id: int | None, provenance: list | dict,
             data_refs: list | None = None, confidence: str = "n/a", limitations: list | None = None,
             result_id: str | None = None) -> dict:
        rid = result_id or ("res_" + uuid.uuid4().hex)
        h = result_hash(body)
        env = {"result_id": rid, "source_agent": source_agent, "target_agent": target_agent,
               "workflow_id": workflow_id, "task_id": task_id, "target_task_id": target_task_id,
               "data_refs": data_refs or [], "provenance": provenance, "timestamp": now_iso(self.clock()),
               "schema_version": SCHEMA_VERSION, "confidence": confidence, "limitations": limitations or [],
               "result_hash": h}
        with self._tx() as con:
            old = con.execute("SELECT result_hash FROM handoffs WHERE result_id=?", (rid,)).fetchone()
            if old is not None:
                if old[0] != h:
                    raise ProtocolError("тот же result_id с другим содержимым")
                return {**env, "duplicate": True}
            con.execute("INSERT INTO handoffs VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (rid, workflow_id, task_id, target_task_id, source_agent, target_agent, owner_user_id,
                         env["timestamp"], SCHEMA_VERSION, confidence,
                         json.dumps(env["limitations"], ensure_ascii=False),
                         json.dumps(env["data_refs"], ensure_ascii=False),
                         json.dumps(provenance, ensure_ascii=False, default=str), h,
                         json.dumps(body, ensure_ascii=False, sort_keys=True, default=str), "sent", 1,
                         self._ms(), None, None))
        self._emit("handoff.sent", source_agent, workflow_id=workflow_id, task_id=task_id,
                   owner_user_id=owner_user_id,
                   handoff={"result_id": rid, "to_agent_id": target_agent, "to_task_id": target_task_id,
                            "result_hash": h})
        return {**env, "duplicate": False}

    def receive(self, result_id: str, *, receiver_agent: str, receiver_task_id: str | None = None) -> dict:
        """Получить результат, проверить хеш и подтвердить (ack). Повторный вызов — тот же результат без событий."""
        with self._lock:
            r = self._con.execute("SELECT * FROM handoffs WHERE result_id=?", (result_id,)).fetchone()
        if r is None:
            raise ProtocolError("результат не найден")
        if r["target_agent"] != receiver_agent:
            raise ProtocolError("результат адресован другому агенту")
        if r["status"] == "lost":
            raise ProtocolError("передача помечена потерянной")
        body = json.loads(r["body"])
        if result_hash(body) != r["result_hash"]:
            raise ProtocolError("хеш результата не совпадает")
        if r["status"] == "acked":
            return {"body": body, "envelope": self._env(r), "duplicate": True}
        now = self._ms()
        with self._tx() as con:
            con.execute("UPDATE handoffs SET status='acked', received_ms=COALESCE(received_ms, ?), acked_ms=? "
                        "WHERE result_id=? AND status IN ('sent','received')", (now, now, result_id))
        kw = dict(workflow_id=r["workflow_id"], task_id=receiver_task_id or r["target_task_id"],
                  owner_user_id=r["owner_user_id"])
        self._emit("handoff.received", receiver_agent, handoff={"result_id": result_id,
                                                                "from_agent_id": r["source_agent"]}, **kw)
        self._emit("handoff.ack", receiver_agent, handoff={"result_id": result_id, "from_agent_id": r["source_agent"],
                                                           "result_hash": r["result_hash"]}, **kw)
        return {"body": body, "envelope": self._env(r), "duplicate": False}

    @staticmethod
    def _env(r) -> dict:
        return {"result_id": r["result_id"], "source_agent": r["source_agent"], "target_agent": r["target_agent"],
                "workflow_id": r["workflow_id"], "task_id": r["task_id"], "target_task_id": r["target_task_id"],
                "data_refs": json.loads(r["data_refs"]), "provenance": json.loads(r["provenance"]),
                "timestamp": r["created_ts"], "schema_version": r["schema_version"], "confidence": r["confidence"],
                "limitations": json.loads(r["limitations"]), "result_hash": r["result_hash"]}

    def inbox(self, target_task_id: str) -> list[dict]:
        with self._lock:
            rows = self._con.execute("SELECT result_id, task_id, source_agent, status FROM handoffs WHERE target_task_id=? "
                                     "ORDER BY created_ts, result_id", (target_task_id,)).fetchall()
        return [dict(r) for r in rows]

    def status(self, result_id: str) -> str | None:
        with self._lock:
            r = self._con.execute("SELECT status FROM handoffs WHERE result_id=?", (result_id,)).fetchone()
        return r[0] if r else None

    def recent(self, limit: int = 30) -> dict:
        """Для владельца: последние передачи (без тела результата) и счётчики по статусам."""
        with self._lock:
            rows = [dict(r) for r in self._con.execute(
                "SELECT result_id, workflow_id, source_agent, target_agent, status, attempts, last_sent_ms, received_ms, "
                "acked_ms, result_hash FROM handoffs ORDER BY last_sent_ms DESC LIMIT ?", (int(limit),))]
            counts = {r[0]: r[1] for r in self._con.execute("SELECT status, COUNT(*) FROM handoffs GROUP BY status")}
        return {"items": rows, "counts": counts}

    def redeliver(self) -> dict:
        """Неподтверждённые передачи старше ack_timeout: повтор уведомления или «потеряна» после max_attempts."""
        now = self._ms()
        cutoff = now - int(self.ack_timeout_s * 1000)
        with self._lock:
            rows = self._con.execute("SELECT * FROM handoffs WHERE status='sent' AND last_sent_ms <= ?",
                                     (cutoff,)).fetchall()
        out = {"redelivered": 0, "lost": 0}
        for r in rows:
            kw = dict(workflow_id=r["workflow_id"], task_id=r["task_id"], owner_user_id=r["owner_user_id"])
            if r["attempts"] >= self.max_attempts:
                with self._tx() as con:
                    con.execute("UPDATE handoffs SET status='lost' WHERE result_id=? AND status='sent'",
                                (r["result_id"],))
                self._emit("handoff.lost", r["source_agent"], status="failed",
                           handoff={"result_id": r["result_id"], "to_agent_id": r["target_agent"]},
                           error={"code": "HANDOFF_LOST", "message": "получение не подтверждено", "retryable": False},
                           **kw)
                out["lost"] += 1
            else:
                with self._tx() as con:
                    con.execute("UPDATE handoffs SET attempts=attempts+1, last_sent_ms=? WHERE result_id=? AND "
                                "status='sent'", (now, r["result_id"]))
                self._emit("handoff.redelivered", r["source_agent"],
                           handoff={"result_id": r["result_id"], "to_agent_id": r["target_agent"],
                                    "attempt": r["attempts"] + 1}, **kw)
                out["redelivered"] += 1
        return out
