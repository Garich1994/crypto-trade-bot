"""Multi-Agent Orchestration Engine: долговечная очередь задач в SQLite и управляемые DAG.

Без внешних оркестраторов, брокеров сообщений и дополнительных баз: одна SQLite-база (WAL) рядом с журналом.

Задача: task_id, workflow_id, parent_task_id, correlation_id, agent_id, зависимости, приоритет, срок (deadline),
политика повторов (max_attempts, backoff), тайм-аут, контрольная точка, ключ идемпотентности, ворота
подтверждения человеком.

Состояния: pending (ждёт зависимостей) → queued → running → succeeded | failed | timed_out | cancelled;
running → queued (повтор после временной ошибки, с паузой); pending → awaiting_approval → queued (подтверждение);
зависимость провалилась → skipped.

Устойчивость:
- захват задачи — транзакция BEGIN IMMEDIATE с арендой (lease) и токеном: два исполнителя не возьмут одну задачу;
- после сбоя процесса задачи с истёкшей арендой возвращаются в очередь (`recover`), попытка засчитывается;
- поздний результат после тайм-аута не принимается (токен аренды уже другой);
- повторная подача workflow с тем же ключом идемпотентности возвращает существующий workflow;
- результат задачи передаётся зависимым задачам через протокол handoff (с подтверждением получения).

Оркестратор не знает о торговле: среди агентов нет исполняющих сделки, и задача не может их запросить.
"""
from __future__ import annotations

import concurrent.futures as cf
import json
import logging
import sqlite3
import threading
import time
import traceback
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field

from corp.journal import EventJournal, now_iso
from corp.protocol import Handoffs, ProtocolError
from corp.registry import AgentRegistry

logger = logging.getLogger(__name__)
TERMINAL = ("succeeded", "failed", "timed_out", "cancelled", "skipped")
_SCHEMA = """
CREATE TABLE IF NOT EXISTS workflows (
    workflow_id TEXT PRIMARY KEY, kind TEXT NOT NULL, owner_user_id INTEGER, correlation_id TEXT NOT NULL,
    idempotency_key TEXT UNIQUE, status TEXT NOT NULL, created_ms INTEGER NOT NULL, finished_ms INTEGER,
    deadline_ms INTEGER, params TEXT NOT NULL, cancel_requested INTEGER NOT NULL DEFAULT 0,
    paused INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS tasks (
    task_id TEXT PRIMARY KEY, workflow_id TEXT NOT NULL, parent_task_id TEXT, name TEXT NOT NULL,
    agent_id TEXT NOT NULL, priority INTEGER NOT NULL, deps TEXT NOT NULL, status TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0, max_attempts INTEGER NOT NULL, backoff_s REAL NOT NULL,
    timeout_s REAL NOT NULL, deadline_ms INTEGER, not_before_ms INTEGER NOT NULL DEFAULT 0,
    lease_token TEXT, lease_until_ms INTEGER, idempotency_key TEXT NOT NULL UNIQUE, input TEXT NOT NULL,
    checkpoint TEXT, result TEXT, error TEXT, requires_approval INTEGER NOT NULL DEFAULT 0, approved_by INTEGER,
    created_ms INTEGER NOT NULL, started_ms INTEGER, finished_ms INTEGER, cpu_ms INTEGER
);
CREATE TABLE IF NOT EXISTS command_log (
    idem_key TEXT PRIMARY KEY, command TEXT NOT NULL, target TEXT NOT NULL, actor_id INTEGER,
    ts_ms INTEGER NOT NULL, response TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_tasks_wf ON tasks(workflow_id);
CREATE INDEX IF NOT EXISTS ix_tasks_status ON tasks(status, priority, created_ms);
"""


class OrchestratorError(Exception):
    pass


class IdempotencyConflict(OrchestratorError):
    """Ключ идемпотентности уже использован для другой команды или цели."""


class QueueFull(OrchestratorError):
    """Слишком много активных workflow: новое задание отклонено (а не поставлено в бесконечную очередь)."""


class RetryableError(Exception):
    """Временная ошибка (сеть, 429/5xx): задача будет повторена по политике повторов."""


@dataclass
class TaskSpec:
    name: str
    agent_id: str
    deps: tuple = ()
    priority: int = 0
    input: dict = field(default_factory=dict)
    max_attempts: int = 3
    backoff_s: float = 2.0
    timeout_s: float | None = None
    deadline_s: float | None = None
    requires_approval: bool = False


class TaskContext:
    """То, что видит обработчик: вход, полученные (подтверждённые) результаты зависимостей, контрольная точка."""

    def __init__(self, orch: "Orchestrator", row: sqlite3.Row, inputs: dict, owner_user_id):
        self.orch, self.task_id, self.workflow_id = orch, row["task_id"], row["workflow_id"]
        self.name, self.agent_id = row["name"], row["agent_id"]
        self.input = json.loads(row["input"])
        self.inputs = inputs                         # {имя зависимости: тело результата}
        self.envelopes: dict = {}
        self.checkpoint = json.loads(row["checkpoint"]) if row["checkpoint"] else None
        self.attempt = int(row["attempts"])
        self.owner_user_id = owner_user_id
        self.provenance: list = []
        self.limitations: list = []
        self.confidence = "n/a"

    def save_checkpoint(self, data: dict) -> None:
        self.orch._save_checkpoint(self.task_id, data)
        self.checkpoint = data

    def cancelled(self) -> bool:
        return self.orch.is_cancel_requested(self.workflow_id)

    def emit(self, etype: str, **kw) -> dict:
        return self.orch.emit(etype, self.agent_id, workflow_id=self.workflow_id, task_id=self.task_id,
                              owner_user_id=self.owner_user_id, **kw)


class Orchestrator:
    def __init__(self, path: str, journal: EventJournal, registry: AgentRegistry, handlers: dict, *,
                 clock=time.time, ack_timeout_s: float = 30.0, default_timeout_s: float = 60.0,
                 max_active_workflows: int = 20):
        self.journal, self.registry, self.handlers, self.clock = journal, registry, dict(handlers), clock
        self.default_timeout_s = default_timeout_s
        self._emit_lock = threading.Lock()
        self.max_active_workflows = max_active_workflows
        self._lock = threading.RLock()
        self._con = sqlite3.connect(path, isolation_level=None, check_same_thread=False, timeout=10)
        self._con.row_factory = sqlite3.Row
        if path != ":memory:":
            self._con.execute("PRAGMA journal_mode=WAL")
        self._con.executescript(_SCHEMA)
        cols = {r[1] for r in self._con.execute("PRAGMA table_info(workflows)")}
        if "paused" not in cols:                       # база, созданная до Phase 11: добавить столбец без потери данных
            self._con.execute("ALTER TABLE workflows ADD COLUMN paused INTEGER NOT NULL DEFAULT 0")
        self.handoffs = Handoffs(self._con, self._lock, self.emit, clock=clock, ack_timeout_s=ack_timeout_s)
        self._wf_seq: dict[str, int] = {}

    # ------------------------------------------------------------------ события
    def emit(self, etype: str, agent_id: str, *, workflow_id: str | None = None, task_id: str | None = None,
             owner_user_id: int | None = None, status: str | None = None, payload: dict | None = None,
             handoff: dict | None = None, error: dict | None = None, parent_task_id: str | None = None,
             correlation_id: str | None = None, cost: dict | None = None) -> dict | None:
        try:
            spec = self.registry.get(agent_id)
            dep, kind = spec.department_id, spec.agent_kind
        except Exception:  # noqa: BLE001
            dep, kind = agent_id.split(".")[0], "service"
        ev = {"type": etype, "visibility": "user" if owner_user_id is not None else "owner",
              "owner_user_id": owner_user_id, "agent_id": agent_id, "agent_kind": kind, "department_id": dep,
              "workflow_id": workflow_id, "task_id": task_id, "parent_task_id": parent_task_id,
              "correlation_id": correlation_id or workflow_id, "wf_seq": None, "status": status,
              "handoff": handoff, "error": error, "payload": payload or {},
              "cost": cost or {"llm_tokens_in": 0, "llm_tokens_out": 0, "llm_cost_usd": 0.0}}
        try:
            # номер внутри workflow и запись в журнал — один шаг: порядок wf_seq совпадает с порядком server_seq
            # даже при параллельных исполнителях; после перезапуска нумерация продолжается из журнала
            with self._emit_lock:
                key = workflow_id or "-"
                if key not in self._wf_seq:
                    self._wf_seq[key] = self.journal.max_wf_seq(workflow_id) if workflow_id else 0
                ev["wf_seq"] = self._wf_seq[key] + 1
                out = self.journal.append(ev)
                self._wf_seq[key] = ev["wf_seq"]
                return out
        except Exception:  # noqa: BLE001 — сбой записи события учитывается, исполнение продолжается
            logger.exception("событие %s не записано", etype)
            return None

    # ------------------------------------------------------------------ транзакции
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

    # ------------------------------------------------------------------ подача workflow
    def running_of(self, kind: str, owner_user_id: int | None) -> str | None:
        """Выполняющийся workflow этого вида у этого владельца (для защиты кнопки запуска от повтора)."""
        with self._tx() as con:
            r = con.execute("SELECT workflow_id FROM workflows WHERE kind=? AND status='running' AND "
                            "owner_user_id IS ? ORDER BY created_ms LIMIT 1", (kind, owner_user_id)).fetchone()
        return r[0] if r else None

    def submit(self, kind: str, tasks: list[TaskSpec], *, owner_user_id: int | None, params: dict | None = None,
               idempotency_key: str | None = None, deadline_s: float | None = None,
               correlation_id: str | None = None) -> dict:
        names = [t.name for t in tasks]
        if len(set(names)) != len(names):
            raise OrchestratorError("имена задач в workflow должны быть уникальны")
        for t in tasks:
            for d in t.deps:
                if d not in names:
                    raise OrchestratorError(f"{t.name}: неизвестная зависимость {d}")
            try:
                runnable = self.registry.runnable(t.agent_id)
            except Exception:  # noqa: BLE001 — неизвестный агент
                runnable = False
            if not runnable:
                raise OrchestratorError(f"{t.agent_id}: агент не реализован или выключен — задачу поставить нельзя")
            if t.agent_id not in self.handlers:
                raise OrchestratorError(f"{t.agent_id}: нет обработчика")
        self._check_acyclic(tasks)
        now = self._ms()
        with self._tx() as con:
            if idempotency_key:
                r = con.execute("SELECT workflow_id FROM workflows WHERE idempotency_key=?",
                                (idempotency_key,)).fetchone()
                if r:
                    return {"workflow_id": r[0], "duplicate": True}
            active = con.execute("SELECT COUNT(*) FROM workflows WHERE status='running'").fetchone()[0]
            if active >= self.max_active_workflows:          # защита от переполнения очереди
                raise QueueFull(f"очередь заполнена: активных workflow {active} (лимит "
                                f"{self.max_active_workflows}) — новое задание не создано")
            wf = "wf_" + uuid.uuid4().hex
            corr = correlation_id or wf
            con.execute("INSERT INTO workflows(workflow_id, kind, owner_user_id, correlation_id, idempotency_key, status, "
                        "created_ms, finished_ms, deadline_ms, params, cancel_requested) VALUES (?,?,?,?,?,?,?,?,?,?,0)",
                        (wf, kind, owner_user_id, corr, idempotency_key, "running", now, None,
                         None if deadline_s is None else now + int(deadline_s * 1000),
                         json.dumps(params or {}, ensure_ascii=False, default=str)))
            ids = {t.name: "tk_" + uuid.uuid4().hex for t in tasks}
            for t in tasks:
                spec = self.registry.get(t.agent_id)
                timeout = t.timeout_s or float(spec.resource_limits.get("timeout_s", self.default_timeout_s))
                status = "pending" if t.deps or t.requires_approval else "queued"
                con.execute(
                    "INSERT INTO tasks(task_id, workflow_id, parent_task_id, name, agent_id, priority, deps, status, "
                    "max_attempts, backoff_s, timeout_s, deadline_ms, idempotency_key, input, requires_approval, "
                    "created_ms) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (ids[t.name], wf, None, t.name, t.agent_id, int(t.priority),
                     json.dumps({d: ids[d] for d in t.deps}), status, int(t.max_attempts), float(t.backoff_s),
                     float(timeout), None if t.deadline_s is None else now + int(t.deadline_s * 1000),
                     f"{wf}:{t.name}", json.dumps(t.input, ensure_ascii=False, default=str),
                     int(t.requires_approval), now))
        self.emit("workflow.started", "ai_management.ai_coordinator", workflow_id=wf, owner_user_id=owner_user_id,
                  status="running", payload={"kind": kind, "tasks": names}, correlation_id=corr)
        for t in tasks:
            self.emit("task.queued", t.agent_id, workflow_id=wf, task_id=ids[t.name], owner_user_id=owner_user_id,
                      status="queued", payload={"name": t.name, "deps": list(t.deps), "priority": t.priority},
                      correlation_id=corr)
        return {"workflow_id": wf, "duplicate": False, "task_ids": ids}

    @staticmethod
    def _check_acyclic(tasks: list[TaskSpec]) -> None:
        deps = {t.name: set(t.deps) for t in tasks}
        done: set = set()
        while deps:
            ready = [n for n, d in deps.items() if d <= done]
            if not ready:
                raise OrchestratorError("цикл в зависимостях задач")
            for n in ready:
                done.add(n)
                deps.pop(n)

    # ------------------------------------------------------------------ продвижение состояний
    def _wf(self, con, wf: str) -> sqlite3.Row:
        return con.execute("SELECT * FROM workflows WHERE workflow_id=?", (wf,)).fetchone()

    RECLAIM_GRACE_MS = 30_000   # запас после истечения аренды: исполнитель с тайм-аутом успевает сам закрыть задачу

    def _reclaim_expired(self, grace_ms: int = 0, orphaned_before_ms: int | None = None) -> tuple[list, list]:
        """Задачи `running` с ИСТЁКШЕЙ арендой (исполнитель прерван перезапуском или завис) → снова в очередь,
        либо `failed` (CRASH), если попытки исчерпаны. Вызывается на каждом шаге, а не только при старте:
        после быстрого перезапуска аренда ещё действует, и разовая проверка при старте её не видит. Поздний
        результат прежнего исполнителя отклоняется по токену аренды (`complete` → «stale»).
        orphaned_before_ms — только для единственного процесса-исполнителя при его старте: задачи, захваченные
        ДО старта этого процесса, принадлежат завершённому процессу и подбираются сразу, не дожидаясь аренды."""
        now = self._ms()
        back, dead = [], []
        with self._tx() as con:
            q = "SELECT * FROM tasks WHERE status='running' AND (lease_until_ms < ?"
            args: list = [now - grace_ms]
            if orphaned_before_ms is not None:
                q += " OR started_ms < ?"
                args.append(int(orphaned_before_ms))
            for r in con.execute(q + ")", args).fetchall():
                if r["attempts"] < r["max_attempts"]:
                    con.execute("UPDATE tasks SET status='queued', lease_token=NULL WHERE task_id=? AND status='running'",
                                (r["task_id"],))
                    back.append(r)
                else:
                    con.execute("UPDATE tasks SET status='failed', lease_token=NULL, finished_ms=?, error=? "
                                "WHERE task_id=? AND status='running'",
                                (now, json.dumps({"code": "CRASH", "message": "исполнитель прерван, попытки "
                                                                               "исчерпаны"}), r["task_id"]))
                    dead.append(r)
        for r in back + dead:
            self.emit("system.recover", r["agent_id"], workflow_id=r["workflow_id"], task_id=r["task_id"],
                      owner_user_id=self._owner(r["workflow_id"]),
                      payload={"name": r["name"], "action": "requeued" if r in back else "failed"})
        return back, dead

    def _promote(self) -> None:
        """pending → queued/awaiting_approval/skipped по состоянию зависимостей; сроки → timed_out;
        running с истёкшей арендой → очередь (или failed)."""
        self._reclaim_expired(self.RECLAIM_GRACE_MS)
        now = self._ms()
        changed = []
        with self._tx() as con:
            for r in con.execute("SELECT * FROM tasks WHERE status IN ('pending','queued')").fetchall():
                wf = self._wf(con, r["workflow_id"])
                if (r["deadline_ms"] and now > r["deadline_ms"]) or (wf["deadline_ms"] and now > wf["deadline_ms"]):
                    con.execute("UPDATE tasks SET status='timed_out', finished_ms=?, error=? WHERE task_id=?",
                                (now, json.dumps({"code": "DEADLINE", "message": "срок задачи истёк"}), r["task_id"]))
                    changed.append(("task.timed_out", r, {"code": "DEADLINE", "message": "срок задачи истёк",
                                                          "retryable": False}))
                    continue
                if r["status"] != "pending":
                    continue
                deps = json.loads(r["deps"])
                st = {d: con.execute("SELECT status FROM tasks WHERE task_id=?", (tid,)).fetchone()[0]
                      for d, tid in deps.items()}
                if any(s in ("failed", "timed_out", "cancelled", "skipped") for s in st.values()):
                    con.execute("UPDATE tasks SET status='skipped', finished_ms=? WHERE task_id=?", (now, r["task_id"]))
                    changed.append(("task.cancelled", r, {"code": "DEPENDENCY_FAILED",
                                                          "message": "зависимость не выполнена", "retryable": False}))
                elif all(s == "succeeded" for s in st.values()):
                    if r["requires_approval"] and r["approved_by"] is None:
                        con.execute("UPDATE tasks SET status='awaiting_approval' WHERE task_id=?", (r["task_id"],))
                        changed.append(("task.awaiting_approval", r, None))
                    else:
                        con.execute("UPDATE tasks SET status='queued' WHERE task_id=?", (r["task_id"],))
        for etype, r, err in changed:
            owner = self._owner(r["workflow_id"])
            self.emit(etype, r["agent_id"], workflow_id=r["workflow_id"], task_id=r["task_id"], owner_user_id=owner,
                      status=etype.split(".")[1], error=err, payload={"name": r["name"]})
        self._finish_workflows()

    def _owner(self, wf: str):
        with self._lock:
            r = self._con.execute("SELECT owner_user_id FROM workflows WHERE workflow_id=?", (wf,)).fetchone()
        return r[0] if r else None

    def _finish_workflows(self) -> None:
        now = self._ms()
        done = []
        with self._tx() as con:
            for w in con.execute("SELECT * FROM workflows WHERE status='running'").fetchall():
                sts = [r[0] for r in con.execute("SELECT status FROM tasks WHERE workflow_id=?", (w["workflow_id"],))]
                if sts and all(s in TERMINAL for s in sts):
                    final = ("cancelled" if w["cancel_requested"] else
                             "succeeded" if all(s == "succeeded" for s in sts) else "failed")
                    con.execute("UPDATE workflows SET status=?, finished_ms=? WHERE workflow_id=?",
                                (final, now, w["workflow_id"]))
                    done.append((w, final, sts))
        for w, final, sts in done:
            self.emit(f"workflow.{final}", "ai_management.ai_coordinator", workflow_id=w["workflow_id"],
                      owner_user_id=w["owner_user_id"], status=final,
                      payload={"tasks": {s: sts.count(s) for s in set(sts)}})

    # ------------------------------------------------------------------ захват и исполнение
    def claim(self) -> tuple[sqlite3.Row, str] | None:
        self._promote()
        now = self._ms()
        with self._tx() as con:
            r = con.execute("SELECT t.* FROM tasks t JOIN workflows w USING(workflow_id) WHERE t.status='queued' "
                            "AND t.not_before_ms <= ? AND w.paused=0 "
                            "ORDER BY t.priority DESC, t.created_ms, t.task_id LIMIT 1", (now,)).fetchone()
            if r is None:
                return None
            token = uuid.uuid4().hex
            con.execute("UPDATE tasks SET status='running', attempts=attempts+1, lease_token=?, lease_until_ms=?, "
                        "started_ms=? WHERE task_id=? AND status='queued'",
                        (token, now + int(r["timeout_s"] * 1000), now, r["task_id"]))
            r = con.execute("SELECT * FROM tasks WHERE task_id=?", (r["task_id"],)).fetchone()
        self.emit("task.started", r["agent_id"], workflow_id=r["workflow_id"], task_id=r["task_id"],
                  owner_user_id=self._owner(r["workflow_id"]), status="running",
                  payload={"name": r["name"], "attempt": r["attempts"]})
        return r, token

    def _gather_inputs(self, r: sqlite3.Row, ctx_owner) -> tuple[dict, dict]:
        inputs, envs = {}, {}
        deps = json.loads(r["deps"])
        for name, tid in deps.items():
            items = [h for h in self.handoffs.inbox(r["task_id"])]
            # сопоставление по задаче-источнику: два входа от одного агента (fan-in) не путаются
            got = [h for h in items if h.get("task_id") == tid]
            if not got:
                src = self._agent_of(tid)
                got = [h for h in items if h["source_agent"] == src and not h.get("task_id")]
            if not got:
                raise ProtocolError(f"нет переданного результата от {name}")
            rec = self.handoffs.receive(got[-1]["result_id"], receiver_agent=r["agent_id"],
                                        receiver_task_id=r["task_id"])
            inputs[name] = rec["body"]
            envs[name] = rec["envelope"]
        return inputs, envs

    def _agent_of(self, task_id: str) -> str:
        with self._lock:
            return self._con.execute("SELECT agent_id FROM tasks WHERE task_id=?", (task_id,)).fetchone()[0]

    def execute(self, claimed: tuple[sqlite3.Row, str], pool: cf.ThreadPoolExecutor | None = None) -> str:
        r, token = claimed
        owner = self._owner(r["workflow_id"])
        try:
            inputs, envs = self._gather_inputs(r, owner)
        except ProtocolError as e:
            return self._finish(r, token, error={"code": "HANDOFF", "message": str(e), "retryable": False})
        ctx = TaskContext(self, r, inputs, owner)
        ctx.envelopes = envs
        handler = self.handlers[r["agent_id"]]
        own_pool = pool is None
        pool = pool or cf.ThreadPoolExecutor(max_workers=1)
        t_cpu = time.thread_time
        box: dict = {}

        def call():
            c0 = t_cpu()
            try:
                return handler(ctx)
            finally:
                box["cpu_ms"] = int((t_cpu() - c0) * 1000)

        fut = pool.submit(call)
        try:
            result = fut.result(timeout=float(r["timeout_s"]))
        except cf.TimeoutError:
            return self._finish(r, token, error={"code": "TIMEOUT", "message": "превышен тайм-аут задачи",
                                                 "retryable": True}, timed_out=True)
        except RetryableError as e:
            return self._finish(r, token, error={"code": "TEMPORARY", "message": str(e)[:200], "retryable": True})
        except Exception as e:  # noqa: BLE001 — ошибка обработчика: детали в логе, в событии безопасный текст
            logger.error("задача %s упала: %s", r["task_id"], traceback.format_exc())
            return self._finish(r, token, error={"code": type(e).__name__, "message": "ошибка обработчика "
                                                 "(подробности — в серверном логе)", "retryable": False})
        finally:
            if own_pool:
                pool.shutdown(wait=False)
        if ctx.cancelled():
            return self._finish(r, token, error={"code": "CANCELLED", "message": "workflow отменён",
                                                 "retryable": False}, cancelled=True)
        return self._finish(r, token, result=result, ctx=ctx, cpu_ms=box.get("cpu_ms"))

    def _finish(self, r, token, *, result=None, error=None, ctx: TaskContext | None = None, timed_out=False,
                cancelled=False, cpu_ms=None) -> str:
        now = self._ms()
        owner = self._owner(r["workflow_id"])
        with self._tx() as con:
            cur = con.execute("SELECT status, lease_token, attempts, max_attempts, backoff_s FROM tasks "
                              "WHERE task_id=?", (r["task_id"],)).fetchone()
            if cur["status"] != "running" or cur["lease_token"] != token:
                return "stale"                          # аренда перехвачена (тайм-аут/восстановление) — не принимаем
            if error is None:
                con.execute("UPDATE tasks SET status='succeeded', result=?, finished_ms=?, lease_token=NULL, "
                            "cpu_ms=? WHERE task_id=?",
                            (json.dumps(result, ensure_ascii=False, default=str), now, cpu_ms, r["task_id"]))
                outcome = "succeeded"
            elif cancelled:
                con.execute("UPDATE tasks SET status='cancelled', error=?, finished_ms=?, lease_token=NULL "
                            "WHERE task_id=?", (json.dumps(error, ensure_ascii=False), now, r["task_id"]))
                outcome = "cancelled"
            elif error.get("retryable") and cur["attempts"] < cur["max_attempts"]:
                delay = float(cur["backoff_s"]) * (2 ** (cur["attempts"] - 1))
                con.execute("UPDATE tasks SET status='queued', error=?, not_before_ms=?, lease_token=NULL "
                            "WHERE task_id=?", (json.dumps(error, ensure_ascii=False), now + int(delay * 1000),
                                                r["task_id"]))
                outcome = "retry"
            else:
                st = "timed_out" if timed_out else "failed"
                con.execute("UPDATE tasks SET status=?, error=?, finished_ms=?, lease_token=NULL WHERE task_id=?",
                            (st, json.dumps(error, ensure_ascii=False), now, r["task_id"]))
                outcome = st
        kw = dict(workflow_id=r["workflow_id"], task_id=r["task_id"], owner_user_id=owner)
        if outcome == "succeeded":
            self.emit("task.succeeded", r["agent_id"], status="succeeded", payload={"name": r["name"]},
                      cost={"cpu_ms": cpu_ms, "llm_tokens_in": 0, "llm_tokens_out": 0, "llm_cost_usd": 0.0}, **kw)
            self._send_downstream(r, result, ctx)
        elif outcome == "retry":
            self.emit("task.retry_scheduled", r["agent_id"], status="queued", error=error,
                      payload={"name": r["name"], "attempt": cur["attempts"]}, **kw)
        else:
            self.emit({"failed": "task.failed", "timed_out": "task.timed_out", "cancelled": "task.cancelled"}[outcome],
                      r["agent_id"], status=outcome, error=error, payload={"name": r["name"]}, **kw)
        self._promote()
        return outcome

    def _send_downstream(self, r, result, ctx: TaskContext | None) -> None:
        with self._lock:
            rows = self._con.execute("SELECT task_id, agent_id, deps FROM tasks WHERE workflow_id=?",
                                     (r["workflow_id"],)).fetchall()
        owner = self._owner(r["workflow_id"])
        for d in rows:
            if r["task_id"] in json.loads(d["deps"]).values():
                self.handoffs.send(workflow_id=r["workflow_id"], task_id=r["task_id"], target_task_id=d["task_id"],
                                   source_agent=r["agent_id"], target_agent=d["agent_id"], body=result,
                                   owner_user_id=owner, provenance=(ctx.provenance if ctx else []),
                                   confidence=(ctx.confidence if ctx else "n/a"),
                                   limitations=(ctx.limitations if ctx else []),
                                   result_id=f"res_{r['task_id']}_{d['task_id']}")

    # ------------------------------------------------------------------ управление
    def run_until_idle(self, *, max_steps: int = 1000, workers: int = 2) -> int:
        """Исполнять готовые задачи (до `workers` параллельно), пока есть работа. Возвращает число шагов."""
        steps = 0
        with cf.ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
            while steps < max_steps:
                batch = []
                for _ in range(max(1, workers)):
                    c = self.claim()
                    if c is None:
                        break
                    batch.append(c)
                if not batch:
                    # возможно, есть задачи с паузой повтора — ждать их здесь не нужно
                    break
                inner = cf.ThreadPoolExecutor(max_workers=len(batch))
                try:
                    list(pool.map(lambda c: self.execute(c, inner), batch))
                finally:
                    inner.shutdown(wait=False)
                steps += len(batch)
        self._promote()
        return steps

    def approve(self, task_id: str, *, actor_id: int) -> None:
        self.command("approve", task_id, actor_id=actor_id)

    def cancel(self, workflow_id: str, *, actor_id: int | None) -> int:
        now = self._ms()
        with self._tx() as con:
            con.execute("UPDATE workflows SET cancel_requested=1 WHERE workflow_id=?", (workflow_id,))
            rows = con.execute("SELECT * FROM tasks WHERE workflow_id=? AND status IN "
                               "('pending','queued','awaiting_approval')", (workflow_id,)).fetchall()
            con.execute("UPDATE tasks SET status='cancelled', finished_ms=? WHERE workflow_id=? AND status IN "
                        "('pending','queued','awaiting_approval')", (now, workflow_id))
        owner = self._owner(workflow_id)
        for r in rows:
            self.emit("task.cancelled", r["agent_id"], workflow_id=workflow_id, task_id=r["task_id"],
                      owner_user_id=owner, status="cancelled", payload={"name": r["name"], "by": "owner"})
        self._finish_workflows()
        return len(rows)

    # ------------------------------------------------------------------ команды владельца (Phase 11)
    # Допустимые переходы (всё остальное — OrchestratorError «конфликт состояния», состояние не меняется):
    #   approve: task awaiting_approval → queued            reject: task awaiting_approval → cancelled (+ workflow отменяется)
    #   pause:   workflow running (не на паузе) → paused    resume: workflow paused → running
    #   retry:   task failed | timed_out → queued (+1 попытка; зависимые skipped → pending; failed workflow → running)
    # Approve относится только к воротам ЭТОЙ задачи: он не меняет реестр, права, режим брокера и не разрешает торговлю.
    #
    # Атомарность: проверка ключа идемпотентности, переход состояния и запись ответа в command_log — ОДНА транзакция
    # BEGIN IMMEDIATE (сериализует писателей и между процессами). Параллельные запросы с одним ключом: первый выполняет,
    # второй видит запись и получает прежний ответ (replayed). Сбой процесса до COMMIT не оставляет ни перехода, ни записи;
    # после COMMIT — есть и переход, и запись, повтор вернёт replayed. События публикуются только после COMMIT.
    def command(self, name: str, target: str, *, actor_id: int, idem_key: str | None = None) -> dict:
        impl = {"approve": self._cmd_approve, "reject": self._cmd_reject, "pause": self._cmd_pause,
                "resume": self._cmd_resume, "retry": self._cmd_retry}.get(name)
        if impl is None:
            raise OrchestratorError(f"неизвестная команда {name}")
        with self._tx() as con:
            if idem_key:
                r = con.execute("SELECT command, target, response FROM command_log WHERE idem_key=?",
                                (idem_key,)).fetchone()
                if r is not None:
                    if r[0] != name or r[1] != target:
                        raise IdempotencyConflict("ключ идемпотентности уже использован для другой команды")
                    return {"replayed": True, **json.loads(r[2])}
            out, after = impl(con, target, actor_id)
            if idem_key:
                con.execute("INSERT INTO command_log VALUES (?,?,?,?,?,?)",
                            (idem_key, name, target, actor_id, self._ms(), json.dumps(out, ensure_ascii=False)))
        after()
        return {"replayed": False, **out}

    def _cmd_approve(self, con, task_id: str, actor_id: int):
        r = con.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
        if r is None or r["status"] != "awaiting_approval":
            raise OrchestratorError("задача не ожидает подтверждения")
        con.execute("UPDATE tasks SET status='queued', approved_by=? WHERE task_id=?", (int(actor_id), task_id))
        owner = self._owner_con(con, r["workflow_id"])

        def after():
            self.emit("decision.made", "owner_office.owner_approval", workflow_id=r["workflow_id"], task_id=task_id,
                      owner_user_id=owner, payload={"decision": "approved", "name": r["name"]})
        return {"task_id": task_id, "workflow_id": r["workflow_id"], "approved": True}, after

    def _owner_con(self, con, workflow_id: str):
        w = self._wf(con, workflow_id)
        return None if w is None else w["owner_user_id"]

    def has_work(self) -> bool:
        """Есть задачи, которые будут исполнены сами: идущие или queued в workflow не на паузе."""
        with self._lock:
            r = self._con.execute("SELECT COUNT(*) FROM tasks t JOIN workflows w USING(workflow_id) WHERE "
                                  "t.status='running' OR (t.status='queued' AND w.paused=0)").fetchone()
        return bool(r[0])

    def awaiting_approvals(self) -> list[dict]:
        with self._lock:
            rows = self._con.execute(
                "SELECT t.task_id, t.workflow_id, t.name, t.agent_id, t.created_ms, w.kind FROM tasks t JOIN workflows w "
                "USING(workflow_id) WHERE t.status='awaiting_approval' AND w.status='running' "
                "ORDER BY t.created_ms").fetchall()
        return [dict(r) for r in rows]

    def reject(self, task_id: str, *, actor_id: int) -> dict:
        out = self.command("reject", task_id, actor_id=actor_id)
        out.pop("replayed", None)
        return out

    def pause(self, workflow_id: str, *, actor_id: int) -> dict:
        out = self.command("pause", workflow_id, actor_id=actor_id)
        out.pop("replayed", None)
        return out

    def resume(self, workflow_id: str, *, actor_id: int) -> dict:
        out = self.command("resume", workflow_id, actor_id=actor_id)
        out.pop("replayed", None)
        return out

    def retry(self, task_id: str, *, actor_id: int) -> dict:
        out = self.command("retry", task_id, actor_id=actor_id)
        out.pop("replayed", None)
        return out

    def _cmd_reject(self, con, task_id: str, actor_id: int):
        """Отказ и отмена всего дальнейшего плана workflow — в одной транзакции."""
        now = self._ms()
        r = con.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
        if r is None:
            raise OrchestratorError("задача не найдена")
        if r["status"] != "awaiting_approval":
            raise OrchestratorError(f"задача не ожидает подтверждения (состояние: {r['status']})")
        wf = r["workflow_id"]
        err = {"code": "REJECTED", "message": "отклонено владельцем", "retryable": False}
        con.execute("UPDATE tasks SET status='cancelled', finished_ms=?, error=? WHERE task_id=?",
                    (now, json.dumps(err), task_id))
        con.execute("UPDATE workflows SET cancel_requested=1 WHERE workflow_id=?", (wf,))
        rows = con.execute("SELECT * FROM tasks WHERE workflow_id=? AND status IN ('pending','queued','awaiting_approval')",
                           (wf,)).fetchall()
        con.execute("UPDATE tasks SET status='cancelled', finished_ms=? WHERE workflow_id=? AND status IN "
                    "('pending','queued','awaiting_approval')", (now, wf))
        owner = self._owner_con(con, wf)

        def after():
            self.emit("decision.made", "owner_office.owner_approval", workflow_id=wf, task_id=task_id,
                      owner_user_id=owner, payload={"decision": "rejected", "name": r["name"]})
            self.emit("task.cancelled", r["agent_id"], workflow_id=wf, task_id=task_id, owner_user_id=owner,
                      status="cancelled", error=err, payload={"name": r["name"], "by": "owner"})
            for x in rows:
                self.emit("task.cancelled", x["agent_id"], workflow_id=wf, task_id=x["task_id"],
                          owner_user_id=owner, status="cancelled", payload={"name": x["name"], "by": "owner"})
            self._finish_workflows()
        return {"task_id": task_id, "workflow_id": wf, "cancelled_tasks": len(rows) + 1}, after

    def _cmd_pause(self, con, workflow_id: str, actor_id: int):
        w = self._wf(con, workflow_id)
        if w is None:
            raise OrchestratorError("workflow не найден")
        if w["status"] != "running":
            raise OrchestratorError(f"workflow не выполняется (состояние: {w['status']})")
        if w["paused"]:
            raise OrchestratorError("workflow уже на паузе")
        con.execute("UPDATE workflows SET paused=1 WHERE workflow_id=?", (workflow_id,))

        def after():
            self.emit("workflow.paused", "ai_management.ai_coordinator", workflow_id=workflow_id,
                      owner_user_id=w["owner_user_id"], status="paused",
                      payload={"by": "owner", "note": "новые задачи не запускаются; уже идущая задача завершится"})
        return {"workflow_id": workflow_id, "paused": True}, after

    def _cmd_resume(self, con, workflow_id: str, actor_id: int):
        w = self._wf(con, workflow_id)
        if w is None:
            raise OrchestratorError("workflow не найден")
        if w["status"] != "running" or not w["paused"]:
            raise OrchestratorError("workflow не на паузе")
        con.execute("UPDATE workflows SET paused=0 WHERE workflow_id=?", (workflow_id,))

        def after():
            self.emit("workflow.resumed", "ai_management.ai_coordinator", workflow_id=workflow_id,
                      owner_user_id=w["owner_user_id"], status="running", payload={"by": "owner", "reason": "resume"})
        return {"workflow_id": workflow_id, "paused": False}, after

    def _cmd_retry(self, con, task_id: str, actor_id: int):
        now = self._ms()
        revived: list = []
        r = con.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
        if r is None:
            raise OrchestratorError("задача не найдена")
        if r["status"] not in ("failed", "timed_out"):
            raise OrchestratorError(f"повторить можно только упавшую задачу (состояние: {r['status']})")
        w = self._wf(con, r["workflow_id"])
        if w["cancel_requested"] or w["status"] == "cancelled":
            raise OrchestratorError("workflow отменён — повтор невозможен")
        if w["deadline_ms"] and now > w["deadline_ms"]:
            raise OrchestratorError("срок workflow истёк — повтор невозможен")
        con.execute("UPDATE tasks SET status='queued', max_attempts=attempts+1, not_before_ms=0, finished_ms=NULL, "
                    "lease_token=NULL WHERE task_id=?", (task_id,))
        frontier = {task_id}                                  # зависимые, пропущенные из-за этого сбоя, снова ждут
        while frontier:
            nxt = set()
            for d in con.execute("SELECT task_id, deps, status FROM tasks WHERE workflow_id=?",
                                 (r["workflow_id"],)).fetchall():
                if d["status"] == "skipped" and frontier & set(json.loads(d["deps"]).values()):
                    con.execute("UPDATE tasks SET status='pending', finished_ms=NULL WHERE task_id=?", (d["task_id"],))
                    nxt.add(d["task_id"])
                    revived.append(d["task_id"])
            frontier = nxt
        reopened = w["status"] != "running"
        if reopened:
            con.execute("UPDATE workflows SET status='running', finished_ms=NULL WHERE workflow_id=?",
                        (r["workflow_id"],))
        owner = w["owner_user_id"]

        def after():
            if reopened:
                self.emit("workflow.resumed", "ai_management.ai_coordinator", workflow_id=r["workflow_id"],
                          owner_user_id=owner, status="running", payload={"by": "owner", "reason": "retry"})
            self.emit("task.retry_scheduled", r["agent_id"], workflow_id=r["workflow_id"], task_id=task_id,
                      owner_user_id=owner, status="queued", payload={"name": r["name"], "attempt": r["attempts"],
                                                                     "by": "owner", "manual": True})
        return {"task_id": task_id, "workflow_id": r["workflow_id"], "revived_tasks": len(revived)}, after

    def is_cancel_requested(self, workflow_id: str) -> bool:
        with self._lock:
            r = self._con.execute("SELECT cancel_requested FROM workflows WHERE workflow_id=?", (workflow_id,)).fetchone()
        return bool(r and r[0])

    def recover(self, *, orphaned_before_ms: int | None = None) -> dict:
        """После перезапуска: задачи с истёкшей арендой → в очередь (или failed, если попытки исчерпаны);
        неподтверждённые передачи → повторная доставка. orphaned_before_ms — см. `_reclaim_expired`."""
        back, dead = self._reclaim_expired(orphaned_before_ms=orphaned_before_ms)
        redo = self.handoffs.redeliver()
        self._promote()
        return {"requeued": len(back), "failed": len(dead), **redo}

    def _save_checkpoint(self, task_id: str, data: dict) -> None:
        with self._tx() as con:
            con.execute("UPDATE tasks SET checkpoint=? WHERE task_id=?", (json.dumps(data, ensure_ascii=False,
                                                                                    default=str), task_id))

    # ------------------------------------------------------------------ чтение
    def workflow(self, workflow_id: str) -> dict | None:
        with self._lock:
            w = self._con.execute("SELECT * FROM workflows WHERE workflow_id=?", (workflow_id,)).fetchone()
            if w is None:
                return None
            ts = self._con.execute("SELECT * FROM tasks WHERE workflow_id=? ORDER BY created_ms, task_id",
                                   (workflow_id,)).fetchall()
        tasks = []
        for t in ts:
            d = dict(t)
            for k in ("deps", "input", "checkpoint", "result", "error"):
                d[k] = json.loads(d[k]) if d[k] else None
            d.pop("lease_token", None)
            tasks.append(d)
        out = dict(w)
        out["params"] = json.loads(out["params"])
        out["tasks"] = tasks
        return out

    def result(self, workflow_id: str, name: str):
        wf = self.workflow(workflow_id)
        for t in (wf or {}).get("tasks", []):
            if t["name"] == name:
                return t["result"]
        return None

    def queue(self, *, owner_user_id: int | None = None, is_owner: bool = False, limit: int = 100) -> dict:
        sql = ("SELECT t.task_id, t.workflow_id, t.name, t.agent_id, t.status, t.attempts, t.priority, t.created_ms, "
               "t.started_ms, t.finished_ms, t.cpu_ms, w.kind, w.owner_user_id FROM tasks t JOIN workflows w "
               "USING(workflow_id)")
        args: list = []
        if not is_owner:
            sql += " WHERE w.owner_user_id = ?"
            args.append(owner_user_id)
        sql += " ORDER BY t.created_ms DESC LIMIT ?"
        args.append(int(limit))
        with self._lock:
            rows = [dict(r) for r in self._con.execute(sql, args)]
            counts = {r[0]: r[1] for r in self._con.execute("SELECT status, COUNT(*) FROM tasks GROUP BY status")}
        return {"tasks": rows, "counts": counts if is_owner else None}

    def recent_errors(self, limit: int = 20) -> list[dict]:
        with self._lock:
            rows = [dict(r) for r in self._con.execute(
                "SELECT t.task_id, t.workflow_id, t.name, t.agent_id, t.status, t.attempts, t.error, t.finished_ms, w.kind "
                "FROM tasks t JOIN workflows w USING(workflow_id) WHERE t.status IN ('failed','timed_out') "
                "OR (t.error IS NOT NULL AND t.status != 'succeeded') ORDER BY COALESCE(t.finished_ms, t.created_ms) DESC "
                "LIMIT ?", (int(limit),))]
        for r in rows:
            try:
                r["error"] = json.loads(r["error"]) if r["error"] else None
            except (TypeError, ValueError):
                pass
        return rows

    def latest_reports(self, limit: int = 8) -> list[dict]:
        """Результаты исследований: последние успешные workflow и первые строки их отчёта."""
        out = []
        with self._lock:
            wfs = [dict(r) for r in self._con.execute(
                "SELECT workflow_id, kind, owner_user_id, finished_ms FROM workflows WHERE status='succeeded' "
                "ORDER BY finished_ms DESC LIMIT ?", (int(limit),))]
        for w in wfs:
            rep = (self.result(w["workflow_id"], "owner_report") or self.result(w["workflow_id"], "calendar_report")
                   or self.result(w["workflow_id"], "market_report")
                   or self.result(w["workflow_id"], "trading_report"))
            text = (rep or {}).get("text") or ""
            out.append({**w, "headline": text.splitlines()[:2], "verdict": ((rep or {}).get("sections") or {})
                        .get("summary", {}).get("validation_verdict") or (rep or {}).get("validation_verdict")})
        return out

    def workflows(self, *, owner_user_id: int | None = None, is_owner: bool = False, limit: int = 50) -> list[dict]:
        sql = "SELECT workflow_id, kind, owner_user_id, status, created_ms, finished_ms FROM workflows"
        args: list = []
        if not is_owner:
            sql += " WHERE owner_user_id = ?"
            args.append(owner_user_id)
        sql += " ORDER BY created_ms DESC LIMIT ?"
        args.append(int(limit))
        with self._lock:
            return [dict(r) for r in self._con.execute(sql, args)]


def human_gate(ctx: TaskContext) -> dict:
    """Обработчик ворот подтверждения: задача доходит до исполнения только после approve()."""
    return {"approved": True, "task": ctx.name, "ts": now_iso()}
