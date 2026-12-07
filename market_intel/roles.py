"""События программных ролей Market Intelligence (формат docs/AGENT_EVENT_ARCHITECTURE.md).

Роль — это модуль кода, а не LLM. Событие пишется только когда модуль реально выполняет работу:
| роль                         | модуль                    | события |
|------------------------------|---------------------------|---------|
| market_intelligence_director | director                  | task.started/succeeded/failed, handoff.sent |
| market_regime_analyst        | regime                    | task.started/succeeded |
| volatility_analyst           | volatility                | task.started/succeeded |
| liquidity_analyst            | liquidity                 | task.started/succeeded |
| macro_analyst                | macro                     | task.* / data.unavailable |
| news_analyst                 | news                      | task.* / data.unavailable |
| onchain_analyst              | onchain                   | task.* / data.unavailable |
| anomaly_detector             | anomaly                   | task.*  (payload: число аномалий, без указаний к сделкам) |
| hypothesis_researcher        | hypotheses                | hypothesis.created |

Нет данных → событие `data.unavailable` (это факт), а не «работа». Задач нет → событий нет.

ОПЕРАЦИОННОЕ состояние роли вычисляется только из журнала (`operational_state`). ВИЗУАЛЬНОЕ состояние
(`visual_state`) — производное для интерфейса (в том числе будущего 3D): оно не влияет на аналитику и никогда её не
задерживает (в модуле нет ожиданий, таймеров и пауз «для анимации»).
"""
from __future__ import annotations

import itertools
import logging
import uuid
from datetime import datetime, timezone

logger = logging.getLogger(__name__)
SCHEMA_VERSION = 1
ROLES = {
    "market_intelligence_director": ("intelligence", "deterministic"),
    "market_regime_analyst": ("intelligence", "deterministic"),
    "volatility_analyst": ("intelligence", "statistical"),
    "liquidity_analyst": ("intelligence", "statistical"),
    "macro_analyst": ("intelligence", "deterministic"),
    "news_analyst": ("intelligence", "deterministic"),
    "onchain_analyst": ("intelligence", "deterministic"),
    "anomaly_detector": ("intelligence", "statistical"),
    "hypothesis_researcher": ("market_research", "research_process"),
}
#: запрещённые в событиях поля (секреты и сырые данные)
_FORBIDDEN_KEYS = {"token", "api_key", "secret", "password", "init_data", "cookie", "authorization"}
VISUAL = {"running": "at_desk_working", "idle": "resting", "error": "alert", "offline": "away"}


def _ts() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _clean(d):
    if isinstance(d, dict):
        return {k: _clean(v) for k, v in d.items() if str(k).lower() not in _FORBIDDEN_KEYS}
    if isinstance(d, list):
        return [_clean(x) for x in d]
    return d


class Recorder:
    """События одного прогона. `wf_seq` — ЛОКАЛЬНЫЙ номер внутри прогона (с 1); глобальный монотонный номер
    `server_seq` присваивает только долговечный журнал (corp/journal.py) через публичный `append()`.

    Сбой записи в журнал не останавливает аналитику, но и не скрывается: событие остаётся в локальном буфере с
    `server_seq = None`, счётчик `delivery_errors` растёт, причина пишется в лог."""

    def __init__(self, journal=None, *, workflow_id: str | None = None, owner_user_id: int | None,
                 maxlen: int = 1000, bus=None):
        self.journal = journal if journal is not None else bus      # bus — прежнее имя параметра
        if self.journal is not None and not callable(getattr(self.journal, "append", None)):
            raise TypeError("журнал должен предоставлять публичный метод append(event)")
        self.owner = owner_user_id
        self.workflow_id = workflow_id or str(uuid.uuid4())
        self.events: list[dict] = []
        self.maxlen, self.dropped, self.delivery_errors = maxlen, 0, 0
        self._seq = itertools.count(1)

    def emit(self, role: str, etype: str, *, task_id: str | None = None, status: str = "succeeded",
             payload: dict | None = None, error: dict | None = None, handoff: dict | None = None,
             data_sources: list | None = None) -> dict:
        if role not in ROLES:
            raise ValueError(f"неизвестная роль {role}")
        dep, kind = ROLES[role]
        ev = {"event_id": str(uuid.uuid4()), "wf_seq": next(self._seq), "server_seq": None, "ts": _ts(),
              "type": etype, "visibility": "user" if self.owner is not None else "owner",
              "owner_user_id": self.owner, "agent_id": f"{dep}.{role}",
              "agent_kind": kind, "department_id": dep, "task_id": task_id or self.workflow_id,
              "workflow_id": self.workflow_id, "correlation_id": self.workflow_id, "parent_task_id": None,
              "status": status, "data_sources": data_sources, "handoff": handoff, "error": error,
              "cost": {"llm_tokens_in": 0, "llm_tokens_out": 0, "llm_cost_usd": 0.0},
              "payload": _clean({"schema_version": SCHEMA_VERSION, "role": role, **(payload or {})})}
        if self.journal is not None:
            try:
                ev["server_seq"] = self.journal.append(ev)["server_seq"]
            except Exception as e:  # noqa: BLE001 — запись событий не ломает аналитику, но сбой учитывается
                self.delivery_errors += 1
                logger.warning("событие %s не записано в журнал: %s", etype, type(e).__name__)
        if len(self.events) >= self.maxlen:
            self.dropped += 1
        else:
            self.events.append(ev)
        return ev

    def task(self, role: str, what: str):
        return _Task(self, role, what)


class _Task:
    """Контекст реальной работы: started → succeeded/failed. Исключение пробрасывается дальше."""

    def __init__(self, rec: Recorder, role: str, what: str):
        self.rec, self.role, self.what = rec, role, what
        self.task_id = str(uuid.uuid4())
        self.result: dict = {}

    def __enter__(self):
        self.rec.emit(self.role, "task.started", task_id=self.task_id, status="running", payload={"what": self.what})
        return self

    def __exit__(self, et, ev, tb):
        if et is None:
            self.rec.emit(self.role, "task.succeeded", task_id=self.task_id, payload={"what": self.what,
                                                                                      **self.result})
        else:
            self.rec.emit(self.role, "task.failed", task_id=self.task_id, status="failed",
                          error={"code": et.__name__, "message": "ошибка модуля (подробности — в серверном логе)",
                                 "retryable": False}, payload={"what": self.what})
        return False


def operational_state(events: list[dict], role: str) -> str:
    """running — есть открытая задача; error — последняя завершённая задача упала; иначе idle."""
    dep, _ = ROLES[role]
    open_, last_done = set(), None
    for e in sorted((e for e in events if e["agent_id"] == f"{dep}.{role}"), key=lambda e: e["wf_seq"]):
        if e["type"] == "task.started":
            open_.add(e["task_id"])
        elif e["type"] in ("task.succeeded", "task.failed", "task.cancelled", "task.timed_out"):
            open_.discard(e["task_id"])
            last_done = e["type"]
    if open_:
        return "running"
    if last_done == "task.failed":
        return "error"
    return "idle"


def visual_state(op_state: str) -> str:
    """Производное ВИЗУАЛЬНОЕ состояние. Только читает операционное; обратной связи нет."""
    return VISUAL.get(op_state, "away")
