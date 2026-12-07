"""Strategy Laboratory — минимальный интерфейс владельца (Phase 04.1 §10).

Только владелец (права lab.read / lab.manage проверяются на сервере). Это рабочий инструмент, а не
итоговый дизайн (визуальный прототип делается отдельно, см. docs/STRATEGY_LAB_INTEGRATION.md).

Маршруты:
  GET  /lab                          — страница
  GET  /api/lab/overview             — стратегии, жизненный цикл, право торговли, лимиты, состояние исполнителя
  GET  /api/lab/studies              — исследования (последние)
  GET  /api/lab/studies/{study_id}   — отчёт исследования
  GET  /api/lab/jobs                 — очередь и история
  POST /api/lab/jobs                 — поставить исследование (параметры проверяются, лимиты очереди)
  POST /api/lab/jobs/{job_id}/cancel — отменить
  POST /api/lab/jobs/{job_id}/retry  — повторить упавшее
  GET  /api/lab/usage                — журнал использованных периодов (сводка)

Исполнитель очереди в процессе сервера включается только явно: LAB_WORKER=1 (по умолчанию выключен —
тяжёлые расчёты не должны мешать боту и сайту без решения владельца).
"""
from __future__ import annotations

import asyncio
import logging
import os
from pathlib import Path

from aiohttp import web

from miniapp.security import ApiError, audit, client_ip, json_resp, require_perm

log = logging.getLogger(__name__)
_PAGE = Path(__file__).resolve().parent / "lab.html"


def _registry():
    from strategy_lab.registry import Registry
    return Registry()


def _queue():
    from strategy_lab.jobs import JobQueue
    return JobQueue()


def worker_enabled() -> bool:
    return os.environ.get("LAB_WORKER", "").strip() == "1"


async def lab_page(request: web.Request) -> web.StreamResponse:
    return web.FileResponse(_PAGE, headers={"Cache-Control": "no-cache, no-store, must-revalidate"})


def _overview() -> dict:
    from market_data import source_policy
    from strategy_lab import jobs
    from strategy_lab import strategies as sx
    from strategy_lab.simulator import METHODOLOGY
    reg = _registry()
    cat = sx.catalog()
    for c in cat:
        c["lifecycle"] = reg.lifecycle_status(c["name"], c["version"])
        c["trading_permission"] = reg.trading_permission(c["name"], c["version"])
    return {"strategies": cat, "summary": reg.summary(), "family_size_global": reg.global_family_size(),
            "limits": jobs.limits(), "worker_enabled": worker_enabled(), "methodology": METHODOLOGY,
            "research_sources": source_policy.sources_for("research", "spot"),
            "note": "Статус гипотезы не даёт права торговли. Результаты — исследование прошлых данных, "
                    "не прогноз и не рекомендация."}


async def api_overview(request: web.Request) -> web.Response:
    require_perm(request, "lab.read")
    return json_resp({"ok": True, **(await asyncio.to_thread(_overview))})


async def api_studies(request: web.Request) -> web.Response:
    require_perm(request, "lab.read")
    rows = await asyncio.to_thread(lambda: _registry().studies(100))
    return json_resp({"ok": True, "studies": rows})


async def api_study(request: web.Request) -> web.Response:
    require_perm(request, "lab.read")
    sid = request.match_info["study_id"]
    if not sid.startswith("st_") or len(sid) > 40:
        raise ApiError(400, "Неверный идентификатор.", "bad_request")
    st = await asyncio.to_thread(lambda: _registry().study(sid))
    if not st:
        raise ApiError(404, "Исследование не найдено.", "not_found")
    return json_resp({"ok": True, "study": st})


async def api_jobs(request: web.Request) -> web.Response:
    require_perm(request, "lab.read")
    rows = await asyncio.to_thread(lambda: _queue().list(100))
    return json_resp({"ok": True, "jobs": rows, "worker_enabled": worker_enabled()})


async def api_submit(request: web.Request) -> web.Response:
    uid = require_perm(request, "lab.manage")
    from strategy_lab.jobs import QueueError
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        raise ApiError(400, "Ожидался JSON.", "bad_request") from None
    if not isinstance(body, dict):
        raise ApiError(400, "Ожидался объект JSON.", "bad_request")
    prio = body.pop("priority", 0)
    try:
        job = await asyncio.to_thread(lambda: _queue().submit(body, priority=int(prio), requested_by=f"owner:{uid}"))
    except (QueueError, ValueError, TypeError, KeyError) as exc:
        raise ApiError(400, f"Параметры отклонены: {exc}"[:300], "bad_request") from None
    audit("lab.submit", actor_id=uid, channel="web", target=job["job_id"], result="ok", ip=client_ip(request),
          details={"dedup": job.get("deduplicated")})
    return json_resp({"ok": True, "job": job})


async def _job_action(request: web.Request, action: str) -> web.Response:
    uid = require_perm(request, "lab.manage")
    from strategy_lab.jobs import QueueError
    jid = request.match_info["job_id"]
    q = _queue()
    try:
        res = await asyncio.to_thread(getattr(q, action), jid)
    except QueueError as exc:
        raise ApiError(409, str(exc), "conflict") from None
    audit(f"lab.{action}", actor_id=uid, channel="web", target=jid, result="ok", ip=client_ip(request))
    return json_resp({"ok": True, "result": res, "job": await asyncio.to_thread(q.get, jid)})


async def api_cancel(request: web.Request) -> web.Response:
    return await _job_action(request, "cancel")


async def api_retry(request: web.Request) -> web.Response:
    return await _job_action(request, "retry")


async def api_usage(request: web.Request) -> web.Response:
    require_perm(request, "lab.read")

    def summary():
        rows = _registry().usage()
        agg: dict[tuple, dict] = {}
        for r in rows:
            k = (r["symbol"], r["tf"], r["segment"])
            a = agg.setdefault(k, {"symbol": r["symbol"], "tf": r["tf"], "segment": r["segment"],
                                   "start_ms": r["start_ms"], "end_ms": r["end_ms"], "records": 0})
            a["start_ms"], a["end_ms"] = min(a["start_ms"], r["start_ms"]), max(a["end_ms"], r["end_ms"])
            a["records"] += 1
        return sorted(agg.values(), key=lambda x: (x["symbol"], x["tf"], x["segment"]))
    return json_resp({"ok": True, "usage": await asyncio.to_thread(summary)})


async def _worker_loop(app: web.Application) -> None:
    from market_data.history import HistoryStore
    from strategy_lab.jobs import study_runner
    q, reg = _queue(), _registry()
    runner = study_runner(HistoryStore(), reg)
    while True:
        try:
            done = await asyncio.to_thread(q.run_next, runner)
        except Exception:  # noqa: BLE001
            log.exception("lab worker")
            done = None
        await asyncio.sleep(2 if done else 15)


async def _start_worker(app: web.Application) -> None:
    if worker_enabled():
        app["lab_worker"] = asyncio.create_task(_worker_loop(app))


async def _stop_worker(app: web.Application) -> None:
    t = app.get("lab_worker")
    if t:
        t.cancel()


def setup(app: web.Application) -> None:
    app.router.add_get("/lab", lab_page)
    app.router.add_get("/api/lab/overview", api_overview)
    app.router.add_get("/api/lab/studies", api_studies)
    app.router.add_get("/api/lab/studies/{study_id}", api_study)
    app.router.add_get("/api/lab/jobs", api_jobs)
    app.router.add_post("/api/lab/jobs", api_submit)
    app.router.add_post("/api/lab/jobs/{job_id}/cancel", api_cancel)
    app.router.add_post("/api/lab/jobs/{job_id}/retry", api_retry)
    app.router.add_get("/api/lab/usage", api_usage)
    app.on_startup.append(_start_worker)
    app.on_cleanup.append(_stop_worker)
