"""Реальные события ролей Backtesting Engine в формате docs/AGENT_EVENT_ARCHITECTURE.md.

Роль = реальный шаг программы (никаких «сотрудников» без работы):
| Роль                  | Отдел         | Что реально делает                                   | События |
|-----------------------|---------------|------------------------------------------------------|---------|
| ai_coordinator        | ai_management | запускает рабочий процесс, передаёт работу ролям      | workflow.started/finished/failed, handoff.sent |
| strategy_researcher   | strategy_lab  | фиксирует протокол/постановку прогона, режим          | protocol.registered, research.defined |
| backtesting_engine    | strategy_lab  | выполняет событийный прогон                          | backtest.started/finished/cancelled/failed |
| risk_manager          | risk          | отказы и остановки Risk Engine в прогоне (сводка)     | risk.summary |
| portfolio_analyst     | finance       | экспозиция, диверсификация, сравнение с бенчмарками  | portfolio.analyzed |
| quantitative_analyst  | strategy_lab  | метрики, интервалы, Монте-Карло, стрессы             | metrics.computed, robustness.completed |
| strategy_skeptic      | strategy_lab  | проверки Скептика                                    | skeptic.reviewed |

Прогоны принадлежат владельцу: visibility = "owner", owner_user_id — кто запустил. Данные пользователей в
события не попадают; стратегии и ключи — тоже (только имена стратегий и числа).
"""
from __future__ import annotations

import itertools
import uuid
from datetime import datetime, timezone

SCHEMA_VERSION = 1
ROLES = {
    "ai_coordinator": "ai_management", "strategy_researcher": "strategy_lab", "backtesting_engine": "strategy_lab",
    "risk_manager": "risk", "portfolio_analyst": "finance", "quantitative_analyst": "strategy_lab",
    "strategy_skeptic": "strategy_lab",
}
_KIND = {"ai_coordinator": "deterministic", "strategy_researcher": "research_process",
         "backtesting_engine": "research_process", "risk_manager": "deterministic",
         "portfolio_analyst": "statistical", "quantitative_analyst": "statistical", "strategy_skeptic": "deterministic"}


class Recorder:
    """Собирает события прогона и передаёт их в шину (если есть). Буфер ограничен."""

    def __init__(self, bus=None, *, run_id: str, owner_user_id: int | None, maxlen: int = 500):
        self.bus, self.run_id, self.owner = bus, run_id, owner_user_id
        self.events: list[dict] = []
        self.maxlen = maxlen
        self._seq = itertools.count(1)
        self.dropped = 0

    def emit(self, role: str, etype: str, *, status: str = "succeeded", payload: dict | None = None,
             handoff: dict | None = None, error: dict | None = None) -> dict:
        if role not in ROLES:
            raise ValueError(f"неизвестная роль {role}")
        ev = {
            "event_id": str(uuid.uuid4()), "seq": next(self._seq),
            "ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
            "type": etype, "visibility": "owner", "owner_user_id": self.owner,
            "agent_id": f"{ROLES[role]}.{role}", "agent_kind": _KIND[role], "department_id": ROLES[role],
            "task_id": self.run_id, "workflow_id": self.run_id, "correlation_id": self.run_id,
            "parent_task_id": None, "status": status, "data_sources": None, "handoff": handoff, "error": error,
            "payload": {"schema_version": SCHEMA_VERSION, "role": role, **(payload or {})},
        }
        if len(self.events) >= self.maxlen:
            self.dropped += 1
        else:
            self.events.append(ev)
        if self.bus is not None:
            try:
                self.bus._deliver(ev)
            except Exception:  # noqa: BLE001 — доставка событий не ломает прогон
                pass
        return ev

    def handoff(self, frm: str, to: str, what: str) -> dict:
        return self.emit("ai_coordinator", "handoff.sent", payload={"from": frm, "to": to, "what": what},
                         handoff={"from": f"{ROLES[frm]}.{frm}", "to": f"{ROLES[to]}.{to}"})
