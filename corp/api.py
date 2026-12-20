"""HTTP API виртуальной корпорации: реестр и состояние агентов, журнал событий, SSE-поток, Owner Command Center.

Эндпоинты (документация и примеры — docs/PHASE07_EVENTS_API.md):
- GET  /api/agents                       — снимок: реестр + вычисленное состояние + server_seq
- GET  /api/events?since=&limit=&agent=&department=&workflow=&type=  — история (курсор по server_seq)
- GET  /api/events/stream[?since=N]      — SSE: без курсора — snapshot, затем события; since=N или Last-Event-ID —
                                           повтор событий после N; heartbeat; resync; reconnect
- GET  /api/corp/overview                — (владелец) очередь, workflow, источники, планировщик, журнал, ресурсы
- GET  /api/corp/workflows/{id}          — (владелец или автор) задачи и отчёт
- POST /api/corp/research                — (владелец) запустить разрешённое исследование «макро-бриф»
- POST /api/corp/workflows/{id}/cancel   — (владелец) отменить
- POST /api/corp/agents/{id}/enabled     — (владелец) включить/выключить модуль (критические — нельзя)
- GET  /api/corp/approvals                — (владелец) задачи, ожидающие решения владельца
- POST /api/corp/approvals/{task}/approve | /reject       — (владелец) решение по воротам задачи
- POST /api/corp/workflows/{id}/pause | /resume           — (владелец) пауза / продолжение workflow
- POST /api/corp/tasks/{id}/retry         — (владелец) повтор упавшей задачи (+1 попытка)
  Команды: право corp.manage, допустимые переходы (иначе 409, состояние не меняется), заголовок X-Idempotency-Key
  (повтор с тем же ключом — прежний ответ без повторного выполнения), запись в аудит и в журнал событий.
- GET  /owner/command                    — страница Owner Command Center (данные — только через API)

Изоляция: фильтр видимости — в SQL журнала (corp/journal.py). Гость видит только public, пользователь — public и
свои user-события, владелец платформы — всё (чтение владельцем пишется в аудит при запросе чужих событий).
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from pathlib import Path

from aiohttp import web

from core import roles
from corp import ai_provider, regulatory, sources
from corp.journal import Viewer, now_iso
from corp.orchestrator import IdempotencyConflict, OrchestratorError, QueueFull
from corp.registry import RegistryError
from corp.scheduler import enabled_by_env
from corp.service import CorpService
from corp.state import operational_states, visual_state
from miniapp.security import ApiError, audit, client_ip, json_resp, require_perm

_PAGE = Path(__file__).resolve().parent / "static" / "command_center.html"
_INTEL_PAGE = Path(__file__).resolve().parent / "static" / "owner_intel.html"
_GLOBAL_PAGE = Path(__file__).resolve().parent / "static" / "owner_global.html"
#: виды заданий, которые владелец может запустить из веб-интерфейса
RESEARCH_KINDS = ("macro_brief", "calendar", "market_review", "trading_research", "news_scan", "director_review",
                  "global_markets", "onchain_review", "arbitrage_watch")
#: задания с воротами подтверждения владельца (POST /api/corp/research {"require_approval": true})
APPROVAL_KINDS = ("macro_brief", "director_review")
#: официальные источники, чьи суточные лимиты запросов показываются в Command Center
HTTP_SOURCES = ("bls", "nyfed", "eurostat", "fed_board", "treasury", "eia", "worldbank", "ecb_data")
HEARTBEAT_S = float(os.environ.get("CORP_SSE_HEARTBEAT_S", 15))
POLL_S = float(os.environ.get("CORP_SSE_POLL_S", 1.0))
MAX_STREAM_S = float(os.environ.get("CORP_SSE_MAX_S", 1800))
MAX_STREAMS_PER_KEY = int(os.environ.get("CORP_SSE_PER_USER", 2))
MAX_STREAMS_TOTAL = int(os.environ.get("CORP_SSE_TOTAL", 50))
STREAM_PROTOCOL = "cp-events/1"           # версия протокола потока (docs/3d/SPEC_v1.md)


def _scope(v: Viewer) -> str:
    return "owner" if v.is_owner else ("user" if v.user_id is not None else "guest")


def _viewer(request: web.Request) -> Viewer:
    uid = request.get("uid")
    return Viewer(uid, is_owner=roles.role_of(uid) == roles.OWNER)


def _rt(request: web.Request):
    return request.app["corp"]


def _int(v, default: int, lo: int, hi: int) -> int:
    try:
        x = int(v)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, x))


def _filters(request: web.Request) -> dict:
    q = request.query
    out = {}
    for k, col in (("agent", "agent"), ("department", "department"), ("workflow", "workflow"), ("type", "etype")):
        v = (q.get(k) or "").strip()
        if v:
            if len(v) > 80 or not all(c.isalnum() or c in "._-:" for c in v):
                raise ApiError(400, "Неверный фильтр.", "bad_request")
            out[col] = v
    return out


def snapshot(rt, viewer: Viewer) -> dict:
    st = operational_states(rt.registry, rt.journal, viewer)
    now = time.time()
    agents = []
    for spec in rt.registry.all():
        op = st["states"][spec["agent_id"]]
        idle_s = None
        if op["last_event_ts"]:
            from corp.journal import _ts_ms
            idle_s = now - _ts_ms(op["last_event_ts"]) / 1000
        agents.append({"agent_id": spec["agent_id"], "display_name": spec["display_name"], "role": spec["role"],
                       "department_id": spec["department_id"], "department_name": spec["department_name"],
                       "agent_kind": spec["agent_kind"], "enabled": spec["enabled"], "critical": spec["critical"],
                       "version": spec["version"], "capabilities": list(spec["capabilities"]),
                       "supported_workflows": list(spec["supported_workflows"]),
                       "operational_status": spec["operational_status"], **op,
                       "visual_state": visual_state(op, idle_s=idle_s, registry=rt.registry)})
    return {"server_seq": st["server_seq"], "ts": now_iso(), "agents": agents,
            "state_basis": "вычислено из журнала событий; визуальное состояние — производное"}


async def api_agents(request: web.Request) -> web.Response:
    v = _viewer(request)
    return json_resp({"ok": True, "scope": _scope(v), **(await asyncio.to_thread(snapshot, _rt(request), v))})


async def api_events(request: web.Request) -> web.Response:
    v = _viewer(request)
    since = _int(request.query.get("since"), 0, 0, 2 ** 62)
    limit = _int(request.query.get("limit"), 200, 1, 1000)
    page = await asyncio.to_thread(_rt(request).journal.query, v, since=since, limit=limit, **_filters(request))
    _audit_owner_read(request, v, "rest")
    return json_resp({"ok": True, **page})


def _audit_owner_read(request: web.Request, v: Viewer, channel: str) -> None:
    """Владелец платформы видит события всех пользователей — каждое такое чтение фиксируется в аудите."""
    if v.is_owner:
        audit("corp.events_read", actor_id=v.user_id, channel="web", target=channel, result="ok",
              ip=client_ip(request))


def _sse(event: str, data: dict, eid: int | None = None) -> bytes:
    head = f"id: {eid}\n" if eid is not None else ""
    return (head + f"event: {event}\ndata: " + json.dumps(data, ensure_ascii=False, default=str) + "\n\n").encode()


async def api_events_stream(request: web.Request) -> web.StreamResponse:
    rt, v = _rt(request), _viewer(request)
    filters = _filters(request)
    raw = request.headers.get("Last-Event-ID") or request.query.get("since")
    want_snapshot = raw is None or raw.strip() == ""        # без курсора — снимок; since=N (и 0) — повтор после N
    since = _int(raw, 0, 0, 2 ** 62)
    streams = request.app["corp_streams"]
    key = f"u:{v.user_id}" if v.user_id is not None else f"ip:{client_ip(request)}"
    if sum(streams.values()) >= MAX_STREAMS_TOTAL or streams.get(key, 0) >= MAX_STREAMS_PER_KEY:
        raise ApiError(429, "Слишком много открытых потоков.", "too_many_streams")
    streams[key] = streams.get(key, 0) + 1
    wake = asyncio.Event()                                    # будится журналом при новых событиях в этом процессе
    request.app["corp_waiters"].add(wake)
    _audit_owner_read(request, v, "stream")
    resp = web.StreamResponse(headers={"Content-Type": "text/event-stream; charset=utf-8",
                                       "Cache-Control": "no-cache, no-store", "X-Accel-Buffering": "no"})
    try:
        await resp.prepare(request)
        await resp.write(f"retry: 5000\n\n".encode())
        await resp.write(_sse("hello", {"protocol": STREAM_PROTOCOL, "scope": _scope(v),
                                        "since": None if want_snapshot else since, "heartbeat_s": HEARTBEAT_S,
                                        "max_stream_s": MAX_STREAM_S, "ts": now_iso()}))
        if want_snapshot:
            snap = {"scope": _scope(v), **(await asyncio.to_thread(snapshot, rt, v))}
            await resp.write(_sse("snapshot", snap, snap["server_seq"]))
            cursor = snap["server_seq"]
        else:
            cursor = since
        started = last_beat = time.monotonic()
        while True:
            page = await asyncio.to_thread(rt.journal.query, v, since=cursor, limit=200, **filters)
            if page["resync_required"]:
                await resp.write(_sse("resync", {"reason": "события до этого номера удалены по сроку хранения",
                                                 "pruned_through_seq": page["pruned_through_seq"]}))
                break
            for e in page["events"]:
                await resp.write(_sse("agent_event", e, e["server_seq"]))
            cursor = max(cursor, page["next_since"])      # пропуски номеров при фильтрации — допустимы
            now = time.monotonic()
            if now - last_beat >= HEARTBEAT_S:
                await resp.write(_sse("heartbeat", {"server_seq": page["server_seq"], "cursor": cursor,
                                                    "scope": _scope(v), "ts": now_iso()}))
                last_beat = now
            if now - started >= MAX_STREAM_S:
                await resp.write(_sse("reconnect", {"cursor": cursor}))
                break
            if not page["more"]:
                try:                                          # опрос — запасной путь (запись другим процессом)
                    await asyncio.wait_for(wake.wait(), POLL_S)
                except asyncio.TimeoutError:
                    pass
                wake.clear()
    except (ConnectionResetError, asyncio.CancelledError):
        pass
    finally:
        request.app["corp_waiters"].discard(wake)
        streams[key] = streams.get(key, 1) - 1
        if streams[key] <= 0:
            streams.pop(key, None)
    return resp


UNAVAILABLE = [
    {"feature": "Котировки криптоактивов для пользователей", "why": "нет источника, разрешённого для показа другим "
     "(Source Policy, «вариант В»); владельцу доступен личный обзор рынка по данным Gemini (market_review)"},
    {"feature": "Крипто-новости изданий", "why": "CoinDesk и Cointelegraph отключены: нужны письменные разрешения "
     "изданий; новостной аналитик читает официальные ленты (ФРС, EIA, ЕЦБ)"},
    {"feature": "SEC", "why": "SEC требует контакт отправителя в User-Agent — ждём служебный контакт владельца"},
    {"feature": "Ставки ЕЦБ, CFTC, ESMA", "why": "сайт ставок ЕЦБ не подтверждён (справочные курсы ЕЦБ собираются "
     "через ECB Data Portal); у CFTC и ESMA нет подтверждённых лент"},
    {"feature": "Акции, ETF и индексы", "why": "нет разрешённого бесплатного источника: биржевые данные требуют "
     "лицензии, Cboe за Cloudflare, FRED с сервера недоступен — обходы не используются"},
    {"feature": "LLM-сотрудники", "why": "платные модели запрещены ($0); локальная модель — только на ПК владельца"},
    {"feature": "Планировщик в фоне", "why": "включается только флагом CORP_SCHEDULER_ENABLED=1 после разрешения"},
    {"feature": "Арбитраж по расписанию", "why": "наблюдение arbitrage_watch запускает владелец вручную; в расписание "
     "автопилота — после первого рабочего запуска на сервере. При базовых комиссиях возможностей не найдено"},
    {"feature": "Торговля", "why": "у агентов нет торговых прав; реальная и тестовая биржевая торговля выключены"},
]


def _staff(rt) -> dict:
    allr = rt.registry.all()
    by = {}
    for a in allr:
        st = a["operational_status"] if a["operational_status"] != "active" else ("active" if a["enabled"]
                                                                                    else "disabled")
        by[st] = by.get(st, 0) + 1
    return {"registered": len(allr), "by_status": by,
            "not_working": [{"agent_id": a["agent_id"], "display_name": a["display_name"],
                             "status": a["operational_status"] if a["operational_status"] != "active" else "disabled"}
                            for a in allr if a["operational_status"] != "active" or not a["enabled"]]}


def _storage(rt) -> dict:
    d = getattr(rt, "data_dir", None)
    if not d or not os.path.isdir(d):
        return {"measured": False}
    files = {f: os.path.getsize(os.path.join(d, f)) for f in sorted(os.listdir(d))
             if f.endswith((".db", ".db-wal"))}                  # WAL: свежие записи ещё не перенесены в .db
    return {"measured": True, "files_bytes": files, "total_mb": round(sum(files.values()) / 2 ** 20, 2)}


def _resources() -> dict:
    out = {"measured": False}
    try:
        with open("/proc/self/status", encoding="utf-8") as f:
            for line in f:
                if line.startswith("VmRSS:"):
                    out["rss_mb"] = round(int(line.split()[1]) / 1024, 1)
                    out["measured"] = True
        with open("/proc/loadavg", encoding="utf-8") as f:
            out["loadavg_1m"] = float(f.read().split()[0])
    except OSError:
        pass
    out["process_cpu_s"] = round(time.process_time(), 2)
    return out


async def api_overview(request: web.Request) -> web.Response:
    require_perm(request, "corp.read")
    rt = _rt(request)

    def build():
        return {"queue": rt.orch.queue(is_owner=True, limit=50), "workflows": rt.orch.workflows(is_owner=True),
                "sources": sources.status_table(), "regulators": regulatory.status(),
                "macro_fetches": rt.store.fetches(10), "journal": rt.journal.stats(),
                "scheduler": request.app["corp_service"].status(),
                "ai_providers": ai_provider.providers_status(), "resources": _resources(),
                "costs": {"usd": 0.0, "llm_tokens": 0, "paid_services": 0,
                          "note": "платных API и моделей нет; затраты — только CPU существующего сервера"},
                "http_requests_today": {s: rt.fetcher.used_today(s) for s in HTTP_SOURCES},
                "http_limits": {k: sources.SOURCES[k].limits.get("requests_per_day") for k in HTTP_SOURCES},
                "staff": _staff(rt), "errors": rt.orch.recent_errors(20), "handoffs": rt.orch.handoffs.recent(30),
                "reports": rt.orch.latest_reports(8), "storage": _storage(rt),
                "unavailable_features": UNAVAILABLE}
    return json_resp({"ok": True, **(await asyncio.to_thread(build))})


async def api_workflow(request: web.Request) -> web.Response:
    v = _viewer(request)
    wid = request.match_info["wid"]
    if not wid.startswith("wf_") or len(wid) > 40:
        raise ApiError(400, "Неверный идентификатор.", "bad_request")
    wf = await asyncio.to_thread(_rt(request).orch.workflow, wid)
    if wf is None or not (v.is_owner or (v.user_id is not None and wf["owner_user_id"] == v.user_id)):
        raise ApiError(404, "Не найдено.", "not_found")       # чужой workflow неотличим от несуществующего
    return json_resp({"ok": True, "workflow": wf})


async def api_research(request: web.Request) -> web.Response:
    uid = require_perm(request, "corp.manage")
    rt = _rt(request)
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    kind = (body or {}).get("kind", "macro_brief")
    if kind not in RESEARCH_KINDS:
        raise ApiError(400, "Разрешены только задания: " + ", ".join(RESEARCH_KINDS) + ".", "bad_request")
    want_gate = bool((body or {}).get("require_approval"))
    if want_gate and kind not in APPROVAL_KINDS:          # ворота владельца есть не у всех заданий — молча не игнорируем
        raise ApiError(400, "Подтверждение владельца поддерживается только для: " + ", ".join(APPROVAL_KINDS) + ".",
                       "bad_request")
    idem = (request.headers.get("X-Idempotency-Key") or "")[:64] or None
    # кнопка владельца: то же задание уже выполняется — второе не создаём (двойной клик, повторный запуск)
    busy = await asyncio.to_thread(rt.orch.running_of, kind, uid)
    if busy:
        audit("corp.research", actor_id=uid, channel="web", target=busy, result="duplicate", ip=client_ip(request))
        return json_resp({"ok": True, "workflow_id": busy, "duplicate": True, "reason": "already_running"})
    try:
        sub = await asyncio.to_thread(lambda: rt.start(kind, owner_user_id=uid, idempotency_key=idem,
                                                       require_owner_approval=want_gate))
    except QueueFull as exc:
        raise ApiError(429, str(exc)[:200], "queue_full") from None
    except Exception as exc:  # noqa: BLE001
        raise ApiError(409, f"Задание не создано: {exc}"[:200], "conflict") from None
    audit("corp.research", actor_id=uid, channel="web", target=sub["workflow_id"], result="ok", ip=client_ip(request))
    if not sub["duplicate"]:
        t = asyncio.create_task(asyncio.to_thread(rt.drain))
        request.app["corp_bg"].add(t)
        t.add_done_callback(request.app["corp_bg"].discard)
    return json_resp({"ok": True, **sub})


async def api_cancel(request: web.Request) -> web.Response:
    uid = require_perm(request, "corp.manage")
    wid = request.match_info["wid"]
    n = await asyncio.to_thread(lambda: _rt(request).orch.cancel(wid, actor_id=uid))
    audit("corp.cancel", actor_id=uid, channel="web", target=wid, result="ok", ip=client_ip(request))
    return json_resp({"ok": True, "cancelled_tasks": n})


COMMANDS = ("research", "cancel", "enabled", "approve", "reject", "pause", "resume", "retry")   # реально работающие команды


def _kick(request: web.Request) -> None:
    """После решения владельца продолжить исполнение очереди в фоне (как после запуска исследования)."""
    t = asyncio.create_task(asyncio.to_thread(_rt(request).drain))
    request.app["corp_bg"].add(t)
    t.add_done_callback(request.app["corp_bg"].discard)


async def _command(request: web.Request, name: str, target: str, *, kick: bool) -> web.Response:
    """Единый путь команд владельца: право → идемпотентность → допустимый переход → аудит → ответ."""
    uid = require_perm(request, "corp.manage")
    if not (target.startswith(("wf_", "tk_")) and len(target) <= 40 and all(c.isalnum() or c == "_" for c in target)):
        raise ApiError(400, "Неверный идентификатор.", "bad_request")
    orch = _rt(request).orch
    idem = (request.headers.get("X-Idempotency-Key") or "")[:64] or None
    # Ключ общий для всех команд владельца: повтор того же ключа для ДРУГОЙ команды или цели — 409 idempotency_conflict.
    key = f"{uid}:{idem}" if idem else None
    # Проверка ключа, переход состояния и запись ответа — одна транзакция (Orchestrator.command).
    try:
        out = await asyncio.to_thread(lambda: orch.command(name, target, actor_id=uid, idem_key=key))
    except IdempotencyConflict:
        audit("corp." + name, actor_id=uid, channel="web", target=target, result="idempotency_conflict",
              ip=client_ip(request))
        raise ApiError(409, "Ключ идемпотентности уже использован для другой команды.", "idempotency_conflict") from None
    except OrchestratorError as exc:
        audit("corp." + name, actor_id=uid, channel="web", target=target, result="conflict", ip=client_ip(request))
        raise ApiError(409, str(exc)[:200], "conflict") from None
    audit("corp." + name, actor_id=uid, channel="web", target=target, result="replayed" if out["replayed"] else "ok",
          ip=client_ip(request))
    if kick and not out["replayed"]:
        _kick(request)
    return json_resp({"ok": True, **out})


async def api_approvals(request: web.Request) -> web.Response:
    require_perm(request, "corp.read")
    items = await asyncio.to_thread(_rt(request).orch.awaiting_approvals)
    return json_resp({"ok": True, "approvals": items, "note": "Подтверждение относится только к воротам задачи и не "
                      "разрешает ни тестовую, ни реальную торговлю."})


async def api_approve(request: web.Request) -> web.Response:
    return await _command(request, "approve", request.match_info["tid"], kick=True)


async def api_reject(request: web.Request) -> web.Response:
    return await _command(request, "reject", request.match_info["tid"], kick=False)


async def api_pause(request: web.Request) -> web.Response:
    return await _command(request, "pause", request.match_info["wid"], kick=False)


async def api_resume(request: web.Request) -> web.Response:
    return await _command(request, "resume", request.match_info["wid"], kick=True)


async def api_retry(request: web.Request) -> web.Response:
    return await _command(request, "retry", request.match_info["tid"], kick=True)


async def api_agent_enabled(request: web.Request) -> web.Response:
    uid = require_perm(request, "corp.manage")
    aid = request.match_info["aid"]
    try:
        body = await request.json()
        enabled = body["enabled"]
        if not isinstance(enabled, bool):          # только настоящий JSON boolean: "false", 0, null → 400
            raise TypeError("enabled")
    except Exception:  # noqa: BLE001
        raise ApiError(400, "Ожидался JSON {\"enabled\": true|false}.", "bad_request") from None
    rt = _rt(request)
    try:
        await asyncio.to_thread(lambda: rt.registry.set_enabled(aid, enabled, actor_id=uid, ts=now_iso()))
    except RegistryError as exc:
        raise ApiError(409, str(exc), "conflict") from None
    rt.orch.emit("agent.enabled" if enabled else "agent.disabled", aid, payload={"by": "owner"})
    audit("corp.agent_enabled", actor_id=uid, channel="web", target=aid, result=str(enabled), ip=client_ip(request))
    return json_resp({"ok": True, "agent_id": aid, "enabled": enabled})


async def api_owner_intel(request: web.Request) -> web.Response:
    """Owner Intelligence Center: только владелец (corp.read) и только в личном режиме (owner_display)."""
    from corp import owner_intel
    from market_data import rights
    uid = require_perm(request, "corp.read")
    tf = request.query.get("tf", "1h")
    if tf not in owner_intel.TIMEFRAMES:
        raise ApiError(400, "таймфрейм: 1h, 4h или 1d", "bad_request")
    try:
        rights.require("owner_display")
        q = await owner_intel.quotes(request.app, uid)
        data = await asyncio.to_thread(owner_intel.build, _rt(request), uid, q, tf)
    except (PermissionError, rights.ModeDenied) as exc:
        raise ApiError(403, f"Недоступно: {exc}"[:200], "forbidden") from None
    audit("owner.intel", actor_id=uid, channel="web", target="intel", result="ok", ip=client_ip(request))
    return json_resp({"ok": True, **data}, headers={"Cache-Control": "no-store, private"})   # не кэшировать нигде


async def owner_intel_page(request: web.Request) -> web.StreamResponse:
    return web.FileResponse(_INTEL_PAGE, headers={"Cache-Control": "no-cache, no-store, must-revalidate"})


async def api_owner_global(request: web.Request) -> web.Response:
    """Глобальная панель: официальные рыночные ряды, межрыночный анализ, макро, новости, директор. Только владелец."""
    from corp import global_view
    from market_data import source_policy
    uid = require_perm(request, "corp.read")
    if not source_policy.owner_scope_allowed(uid):
        raise ApiError(403, "Недоступно: панель только для владельца.", "forbidden")
    data = await asyncio.to_thread(global_view.build, _rt(request), uid)
    audit("owner.global", actor_id=uid, channel="web", target="global", result="ok", ip=client_ip(request))
    return json_resp({"ok": True, **data}, headers={"Cache-Control": "no-store, private"})


#: поля виртуального счёта, которые разрешено отдавать 3D-клиенту (только учёт; ни цен, ни инструментов)
FINANCE_3D_FIELDS = ("label", "capital_usd", "cash_usd", "realized_pnl_usd", "today_realized_usd", "fees_paid_usd",
                     "max_drawdown_pct")


def book_extras(x: dict) -> dict:
    """cp-3d-finance v1.4 (серверный учёт, без рыночных данных): реализованная доходность, учётная стоимость по цене входа,
    обезличенный список закрытых сделок (время, результат, комиссии — без инструмента и цен). Поле, которое нельзя
    вычислить достоверно, не добавляется (клиент покажет «данные недоступны», а не ноль). Нереализованный результат
    и рыночная оценка здесь не считаются: им нужна лицензионная котировка, в 3D она не передаётся."""
    def num(v):
        return isinstance(v, (int, float)) and not isinstance(v, bool)
    out: dict = {}
    cap, realized, cash = x.get("capital_usd"), x.get("realized_pnl_usd"), x.get("cash_usd")
    if num(cap) and cap > 0 and num(realized):
        out["realized_roi_pct"] = round(realized / cap * 100, 4)          # за всё время, по реализованному результату
    opens = x.get("open_positions") or []
    if num(cash) and all(num(p.get("cost_usd")) and num(p.get("entry_fee")) for p in opens):
        out["book_value_usd"] = round(cash + sum(p["cost_usd"] + p["entry_fee"] for p in opens), 2)   # по цене входа
    closed = [c for c in (x.get("closed_recent") or []) if num(c.get("pnl_usd"))]
    if x.get("closed_recent") is not None:
        out["closed_trades"] = [{"closed_at_s": c.get("closed_at"), "result_usd": round(c["pnl_usd"], 2),
                                 "fees_usd": round((c.get("entry_fee") or 0) + (c.get("exit_fee") or 0), 4)}
                                for c in closed[:20]]
        out["closed_stats"] = {"n": len(closed), "wins": sum(1 for c in closed if c["pnl_usd"] > 0),
                               "losses": sum(1 for c in closed if c["pnl_usd"] < 0)}
    return out


def finance_3d(rt, owner: int) -> dict:
    """Финансовые показатели для 3D: виртуальный счёт (без позиций и цен), исследования, сотрудники, расходы."""
    from corp import owner_intel
    from corp.agent_audit import audit
    from corp.coordinator import KINDS
    paper = owner_intel._safe(lambda: owner_intel._paper(owner))
    books = {}
    if isinstance(paper, dict) and paper.get("status") != "unavailable":
        for b, x in paper.items():
            books[b] = {**{k: x.get(k) for k in FINANCE_3D_FIELDS}, "open_positions": len(x.get("open_positions") or []),
                        "closed_recent": len(x.get("closed_recent") or []), **book_extras(x)}
    else:
        books = {"status": "unavailable", "reason": (paper or {}).get("reason")}
    lab = owner_intel._safe(owner_intel._lab)
    rows = audit(rt.registry)
    levels: dict[str, int] = {}
    for r in rows:
        levels[r["level"]] = levels.get(r["level"], 0) + 1
    from brokers.summary import contours_summary
    from brokers.mt5.research import summary as mt5_summary
    contours = owner_intel._safe(contours_summary)
    mt5 = owner_intel._safe(lambda: mt5_summary.counts_3d(mt5_summary.load()))
    return {"contract": "cp-3d-finance/1", "virtual_accounts": books,
            "mt5_research": mt5 if isinstance(mt5, dict) else {"status": "unavailable"},
            "contours": contours if isinstance(contours, list) else {"status": "unavailable"},
            "lab": (lab or {}).get("summary") if isinstance(lab, dict) else None,
            "staff": {"records": len(rows), "levels": levels, "llm_agents": 0},
            "workflows": [{k: w.get(k) for k in ("kind", "status", "finished_ms")}
                          for w in rt.orch.workflows(is_owner=True, limit=20)],
            "owner_commands": [{"kind": k, "title": KINDS.get(k, k)} for k in RESEARCH_KINDS],
            "commands": list(COMMANDS),
            "costs": {"usd": 0.0}, "trading_permission": "none",
            "note": "Только виртуальный учёт и состояние корпорации. Цены, свечи, стаканы, инструменты позиций и "
                    "рыночные ряды в 3D не передаются. Реальных сделок нет."}


async def api_3d_finance(request: web.Request) -> web.Response:
    """GET /api/3d/finance — только чтение, только владелец; без рыночных данных (контракт cp-3d-finance/1)."""
    uid = require_perm(request, "corp.read")
    data = await asyncio.to_thread(finance_3d, _rt(request), uid)
    return json_resp({"ok": True, **data}, headers={"Cache-Control": "no-store, private"})


async def owner_global_page(request: web.Request) -> web.StreamResponse:
    return web.FileResponse(_GLOBAL_PAGE, headers={"Cache-Control": "no-cache, no-store, must-revalidate"})


_VENDOR = Path(__file__).resolve().parent / "static" / "vendor"
#: локально закреплённые сторонние файлы (только эти, без обхода каталогов); версия — в пути
_VENDOR_FILES = {"lightweight-charts.js": ("lightweight-charts-5.3.0/lightweight-charts.standalone.production.js",
                                           "application/javascript"),
                 "lightweight-charts.LICENSE": ("lightweight-charts-5.3.0/LICENSE", "text/plain"),
                 "lightweight-charts.NOTICE": ("lightweight-charts-5.3.0/NOTICE", "text/plain")}


async def vendor_file(request: web.Request) -> web.StreamResponse:
    item = _VENDOR_FILES.get(request.match_info["name"])
    if item is None:
        raise web.HTTPNotFound()
    return web.FileResponse(_VENDOR / item[0], headers={"Content-Type": item[1] + "; charset=utf-8",
                                                        "Cache-Control": "public, max-age=86400",
                                                        "X-Content-Type-Options": "nosniff"})


async def command_center(request: web.Request) -> web.StreamResponse:
    return web.FileResponse(_PAGE, headers={"Cache-Control": "no-cache, no-store, must-revalidate"})


async def _startup(app: web.Application) -> None:
    loop = asyncio.get_running_loop()

    def _wake_all():
        for ev in list(app["corp_waiters"]):
            ev.set()

    def _on_append():                                 # вызывается из потоков исполнителей и из цикла событий
        loop.call_soon_threadsafe(_wake_all)
    app["corp_on_append"] = _on_append
    app["corp"].journal.listeners.append(_on_append)
    if enabled_by_env():                              # по умолчанию выключено
        app["corp_stop"] = asyncio.Event()
        app["corp_loop"] = asyncio.create_task(app["corp_service"].loop(app["corp_stop"]))
    from corp import autopilot
    try:
        await autopilot.start(app)                    # только при CORP_OWNER_AUTOPILOT=1
    except Exception:  # noqa: BLE001 — сбой автопилота не должен мешать запуску сервера
        logging.getLogger(__name__).exception("автопилот владельца не запущен")


async def _cleanup(app: web.Application) -> None:
    from corp import autopilot
    await autopilot.stop(app)
    if app.get("corp_on_append") in app["corp"].journal.listeners:
        app["corp"].journal.listeners.remove(app["corp_on_append"])
    if app.get("corp_stop") is not None:
        app["corp_stop"].set()
    for t in list(app["corp_bg"]) + ([app["corp_loop"]] if app.get("corp_loop") else []):
        t.cancel()


def _default_runtime():
    from corp.runtime import Runtime
    return Runtime()


RUNTIME_FACTORY = _default_runtime          # тесты подменяют фабрику (данные без сети)


def setup(app: web.Application, runtime=None) -> None:
    if runtime is None:
        runtime = RUNTIME_FACTORY()
    app["corp"] = runtime
    app["corp_service"] = CorpService(runtime)
    app["corp_streams"] = {}
    app["corp_waiters"] = set()
    app["corp_bg"] = set()
    app.router.add_get("/api/agents", api_agents)
    app.router.add_get("/api/events", api_events)
    app.router.add_get("/api/events/stream", api_events_stream)
    app.router.add_get("/api/corp/overview", api_overview)
    app.router.add_get("/api/corp/workflows/{wid}", api_workflow)
    app.router.add_post("/api/corp/research", api_research)
    app.router.add_post("/api/corp/workflows/{wid}/cancel", api_cancel)
    app.router.add_post("/api/corp/agents/{aid}/enabled", api_agent_enabled)
    app.router.add_get("/api/corp/approvals", api_approvals)
    app.router.add_post("/api/corp/approvals/{tid}/approve", api_approve)
    app.router.add_post("/api/corp/approvals/{tid}/reject", api_reject)
    app.router.add_post("/api/corp/workflows/{wid}/pause", api_pause)
    app.router.add_post("/api/corp/workflows/{wid}/resume", api_resume)
    app.router.add_post("/api/corp/tasks/{tid}/retry", api_retry)
    app.router.add_get("/owner/command", command_center)
    app.router.add_get("/api/owner/intel", api_owner_intel)
    app.router.add_get("/owner/intel", owner_intel_page)
    app.router.add_get("/api/owner/global", api_owner_global)
    app.router.add_get("/owner/global", owner_global_page)
    from signal_desk import api as signal_desk_api                 # анализ графиков владельца (Gemini, личный режим)
    signal_desk_api.routes(app)
    from signal_desk import terminal_api                           # простой терминал владельца (демосчёт, монеты Gemini)
    terminal_api.routes(app)
    from signal_desk import futures_api                            # виртуальные фьючерсы владельца (демо, без заявок)
    futures_api.routes(app)
    from signal_desk import shot_api                               # анализ скриншота графика (в памяти, без сохранения)
    shot_api.routes(app)
    app.router.add_get("/api/3d/finance", api_3d_finance)
    app.router.add_get("/owner/vendor/{name}", vendor_file)
    app.on_startup.append(_startup)
    app.on_cleanup.append(_cleanup)
