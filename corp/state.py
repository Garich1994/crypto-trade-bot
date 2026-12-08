"""Operational State и Visual Life State сотрудников виртуальной корпорации.

ОПЕРАЦИОННОЕ состояние вычисляется ТОЛЬКО из журнала событий:
- planned / unavailable — роль не реализована (из реестра), событий у неё быть не может;
- disabled — выключена владельцем;
- running — есть task.started без завершения; awaiting_approval — задача ждёт владельца;
- error — последняя завершённая задача failed/timed_out и нет более новой успешной;
- idle — иначе.

ВИЗУАЛЬНОЕ состояние — производное для 3D-офиса и не влияет на работу (сервер его не ждёт, анимаций по таймеру нет):
| операционное | визуальное |
|---|---|
| running | at_desk_working (за компьютером) |
| handoff.sent без ack (running/idle) | walking_to:<отдел получателя> (несёт результат) |
| awaiting_approval | visiting_owner_office (в кабинете владельца) |
| error | at_console_alert (у консоли, индикатор ошибки) |
| idle < 10 мин после работы | at_desk_idle |
| idle 10–60 мин | coffee_break |
| idle > 60 мин или ещё не работал | resting |
| disabled / planned / unavailable | away / not_hired |
Перерыв на кофе — это только отображение реального простоя (по времени последнего события), а не «работа».
Никаких финансовых событий для визуализации не создаётся.
"""
from __future__ import annotations

from corp.journal import Viewer

TERMINAL = {"task.succeeded", "task.failed", "task.cancelled", "task.timed_out"}


def operational_states(registry, journal, viewer: Viewer, *, window: int = 5000) -> dict:
    head = journal.head_seq()
    since = max(0, head - window)
    events = []
    cur = since
    while True:
        page = journal.query(viewer, since=cur, limit=1000)
        events.extend(page["events"])
        if not page["more"]:
            break
        cur = page["next_since"]
    per: dict[str, dict] = {}
    for e in events:
        a = per.setdefault(e["agent_id"], {"open": {}, "last_done": None, "last_ts": None, "pending_handoffs": {},
                                           "awaiting": set(), "last_task": None})
        a["last_ts"] = e["ts"]
        t = e["type"]
        if t == "task.started":
            a["open"][e["task_id"]] = (e.get("payload") or {}).get("name")
            a["awaiting"].discard(e["task_id"])
        elif t in TERMINAL:
            a["open"].pop(e["task_id"], None)
            a["last_done"] = t
            a["last_task"] = (e.get("payload") or {}).get("name")
        elif t == "task.retry_scheduled":        # SPEC §3.3: повтор ждёт в очереди — агент не «работает»
            a["open"].pop(e["task_id"], None)
            a["last_done"] = t
        elif t == "task.awaiting_approval":
            a["awaiting"].add(e["task_id"])
        elif t == "handoff.sent":
            h = e.get("handoff") or {}
            a["pending_handoffs"][h.get("result_id")] = h.get("to_agent_id")
        elif t == "handoff.ack":
            rid = (e.get("handoff") or {}).get("result_id")
            src = (e.get("handoff") or {}).get("from_agent_id")
            if src in per:
                per[src]["pending_handoffs"].pop(rid, None)
        elif t == "handoff.lost":                # SPEC §5: передача прекращена — отправитель больше не «несёт» её
            a["pending_handoffs"].pop((e.get("handoff") or {}).get("result_id"), None)
    out = {}
    for spec in registry.all():
        aid = spec["agent_id"]
        a = per.get(aid)
        if spec["operational_status"] in ("planned", "unavailable"):
            st = spec["operational_status"]
        elif not spec["enabled"]:
            st = "disabled"
        elif a and a["open"]:
            st = "running"
        elif a and a["awaiting"]:
            st = "awaiting_approval"
        elif a and a["last_done"] in ("task.failed", "task.timed_out"):
            st = "error"
        else:
            st = "idle"
        out[aid] = {"operational_state": st, "current_task": (next(iter(a["open"].values())) if a and a["open"]
                                                               else None),
                    "last_task": a["last_task"] if a else None, "last_event_ts": a["last_ts"] if a else None,
                    "pending_handoffs": sorted(set((a or {}).get("pending_handoffs", {}).values()))}
    return {"server_seq": head, "states": out, "window_from_seq": since}


def visual_state(op: dict, *, idle_s: float | None, registry=None) -> str:
    st = op["operational_state"]
    if st in ("planned", "unavailable"):
        return "not_hired"
    if st == "disabled":
        return "away"
    if st in ("running", "idle") and op.get("pending_handoffs") and registry is not None:
        try:                                  # результат отправлен, получение ещё не подтверждено
            return "walking_to:" + registry.get(op["pending_handoffs"][0]).department_id
        except Exception:  # noqa: BLE001
            pass
    if st == "running":
        return "at_desk_working"
    if st == "awaiting_approval":
        return "visiting_owner_office"
    if st == "error":
        return "at_console_alert"
    if idle_s is None or idle_s > 3600:
        return "resting"
    return "at_desk_idle" if idle_s < 600 else "coffee_break"
