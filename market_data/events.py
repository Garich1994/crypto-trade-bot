"""События Market Data Engine в формате конверта `docs/AGENT_EVENT_ARCHITECTURE.md` (§2).

Это подготовка для будущего Data Center (3D/терминал): события РЕАЛЬНЫЕ — создаются только кодом,
который действительно выполнил действие. Никакой фиктивной активности.

Защита от «шума»:
- рыночные тики НЕ порождают событие каждый: `data.received` агрегируется по (источник, рынок, канал)
  и выпускается не чаще раза в `aggregate_sec` (счётчик сообщений, число инструментов, макс. задержка);
- повторяющиеся состояния (`data.stale`, `data.unavailable`, `data.divergence`) по одному ключу — не чаще
  `dedup_sec`;
- буфер в памяти ограничен (`maxlen`); персистентный журнал `agent_events` появится на этапе Agent
  Orchestration — тогда `sink` будет писать в БД. Ошибка доставки не ломает сбор данных.

Все события публичные (`visibility=public`): рыночные данные не содержат личных данных пользователей.
"""
from __future__ import annotations

import itertools
import logging
import threading
import time
import uuid
from collections import deque
from datetime import datetime, timezone
from typing import Callable

log = logging.getLogger("cryptopilot.mde.events")

SCHEMA_VERSION = 1
DEPARTMENT = "data_center"

#: Каталог событий Market Data Engine → тип конверта.
TYPES = {
    "source_connected": "data.source_connected",
    "source_disconnected": "data.source_disconnected",
    "received": "data.received",            # агрегированно
    "divergence": "data.divergence",
    "history_loaded": "data.history_loaded",
    "validated": "data.validated",
    "handoff_scanner": "handoff.sent",
    "handoff_strategy_lab": "handoff.sent",
    "source_error": "data.unavailable",
    "fallback": "data.fallback",
    "stale": "data.stale",
}
_DEDUP_TYPES = {"data.stale", "data.unavailable", "data.divergence", "data.fallback"}


def agent_id_for(source: str | None, role: str | None = None) -> str:
    if role:
        return f"data_center.{role}"
    return f"data_center.{source}" if source else "data_center.engine"


class EventBus:
    def __init__(self, maxlen: int = 2000, aggregate_sec: float = 30.0, dedup_sec: float = 60.0,
                 clock: Callable[[], float] = time.time):
        self.buffer: deque = deque(maxlen=maxlen)
        self.aggregate_sec, self.dedup_sec, self._clock = aggregate_sec, dedup_sec, clock
        self._seq = itertools.count(1)
        self._agg: dict[tuple, dict] = {}
        self._last: dict[tuple, float] = {}
        self._lock = threading.Lock()
        self.sinks: list[Callable[[dict], None]] = []
        self.dropped = 0
        self.suppressed = 0

    def _envelope(self, etype: str, *, source: str | None, agent_role: str | None, status: str,
                  payload: dict, task_id: str | None, workflow_id: str | None, correlation_id: str | None,
                  error: dict | None, handoff: dict | None, data_sources: list | None) -> dict:
        ts = self._clock()
        return {
            "event_id": str(uuid.uuid4()), "seq": next(self._seq),
            "ts": datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
            "type": etype, "visibility": "public", "owner_user_id": None,
            "agent_id": agent_id_for(source, agent_role), "agent_kind": "system_service",
            "department_id": DEPARTMENT, "task_id": task_id, "workflow_id": workflow_id,
            "correlation_id": correlation_id or str(uuid.uuid4()), "parent_task_id": None,
            "status": status, "data_sources": data_sources, "handoff": handoff, "error": error,
            "payload": {"schema_version": SCHEMA_VERSION, "source": source, **(payload or {})},
        }

    def _deliver(self, ev: dict) -> dict:
        with self._lock:
            if len(self.buffer) == self.buffer.maxlen:
                self.dropped += 1
            self.buffer.append(ev)
        for sink in list(self.sinks):
            try:
                sink(ev)
            except Exception:  # noqa: BLE001 — доставка событий не ломает сбор данных
                log.exception("event sink")
        return ev

    def emit(self, kind: str, *, source: str | None = None, agent_role: str | None = None, status: str = "succeeded",
             payload: dict | None = None, key: str = "", task_id: str | None = None,
             workflow_id: str | None = None, correlation_id: str | None = None, error: dict | None = None,
             handoff: dict | None = None, data_sources: list | None = None) -> dict | None:
        etype = TYPES.get(kind, kind)
        if etype in _DEDUP_TYPES:
            k = (etype, source, key)
            now = self._clock()
            if now - self._last.get(k, -1e18) < self.dedup_sec:
                self.suppressed += 1
                return None
            self._last[k] = now
        return self._deliver(self._envelope(etype, source=source, agent_role=agent_role, status=status,
                                            payload=payload or {}, task_id=task_id, workflow_id=workflow_id,
                                            correlation_id=correlation_id, error=error, handoff=handoff,
                                            data_sources=data_sources))

    def received(self, source: str, market: str, channel: str, symbol: str, latency_ms: float | None = None) -> None:
        """Учёт полученных данных без отдельного события на каждый тик."""
        k = (source, market, channel)
        now = self._clock()
        a = self._agg.get(k)
        if a is None:
            a = self._agg[k] = {"since": now, "count": 0, "symbols": set(), "max_latency_ms": None}
        a["count"] += 1
        a["symbols"].add(symbol)
        if latency_ms is not None:
            a["max_latency_ms"] = latency_ms if a["max_latency_ms"] is None else max(a["max_latency_ms"], latency_ms)
        if now - a["since"] >= self.aggregate_sec:
            self.flush(k)

    def flush(self, key: tuple | None = None) -> list[dict]:
        out = []
        for k in ([key] if key else list(self._agg)):
            a = self._agg.pop(k, None)
            if not a or not a["count"]:
                continue
            source, market, channel = k
            out.append(self._deliver(self._envelope(
                "data.received", source=source, agent_role=None, status="succeeded",
                payload={"market": market, "channel": channel, "messages": a["count"],
                         "instruments": len(a["symbols"]), "window_sec": round(self._clock() - a["since"], 1),
                         "max_latency_ms": a["max_latency_ms"]},
                task_id=None, workflow_id=None, correlation_id=None, error=None, handoff=None, data_sources=None)))
        return out

    def recent(self, limit: int = 100, etype: str | None = None) -> list[dict]:
        with self._lock:
            items = [e for e in self.buffer if etype is None or e["type"] == etype]
        return items[-limit:]


BUS = EventBus()
