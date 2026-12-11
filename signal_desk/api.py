"""HTTP API Signal Desk — только владелец, только личный режим (owner_display), без кэширования в браузере.

GET  /api/owner/analysis?symbol=BTC&tf=15m   график (закрытые свечи), сводка всех таймфреймов, уровни, последнее решение
POST /api/owner/analysis/run {symbol}         анализ вручную (решение по последней закрытой 15M, запись в журнал)
GET  /api/owner/analysis/journal              история решений (фильтры symbol, action)
GET  /api/owner/analysis/demo                 демоконтур `signals`: баланс, позиции, сделки, история баланса, replay
POST /api/owner/analysis/replay {symbols}     исторический replay (помечен, отдельно от live)
"""
from __future__ import annotations

import asyncio

from aiohttp import web

from miniapp.security import ApiError, audit, client_ip, json_resp, require_perm
from signal_desk import data, engine
from signal_desk.desk import BOOK, SignalDesk

NO_STORE = {"Cache-Control": "no-store, private"}


def _owner(request: web.Request, perm: str = "corp.read") -> int:
    from market_data import rights, source_policy
    uid = require_perm(request, perm)
    if not source_policy.owner_scope_allowed(uid):
        raise ApiError(403, "Анализ графиков доступен только владельцу (личный режим, данные Gemini)", "forbidden")
    try:
        rights.require("owner_display")
    except (PermissionError, rights.ModeDenied) as exc:
        raise ApiError(403, f"Недоступно: {exc}"[:200], "forbidden") from None
    return uid


_ADAPTER = None


def _adapter():
    """Один адаптер Gemini на процесс сервера (одна HTTP-сессия в цикле событий сервера)."""
    global _ADAPTER
    if _ADAPTER is None:
        _ADAPTER = data.adapter()
    return _ADAPTER


def _desk(request: web.Request, uid: int) -> SignalDesk:
    pilot = request.app.get("owner_autopilot")
    return SignalDesk(uid, adapter=_adapter(), paper_factory=getattr(pilot, "paper_factory", None))


def _symbol(raw) -> str:
    try:
        return data.norm(str(raw or "BTCUSD"))
    except ValueError as exc:
        raise ApiError(400, str(exc), "bad_request") from None


async def api_chart(request: web.Request) -> web.Response:
    uid = _owner(request)
    sym, tf = _symbol(request.query.get("symbol")), request.query.get("tf", "15m")
    if tf not in engine.TFS:
        raise ApiError(400, "таймфрейм: " + ", ".join(engine.TFS), "bad_request")
    desk = _desk(request, uid)
    try:
        snap = await desk.snapshot(sym, use_cache=True)
        frames = {t: engine.frame(snap["rows"].get(t, [])[-400:]) for t in engine.TFS}
        ctx = {t: engine.summary(frames[t], t) if len(frames[t]) else {"tf": t, "status": "missing", "bars": 0}
               for t in engine.TFS}
        latest = desk.journal.latest(sym)
    finally:
        desk.close()
    rows = snap["rows"].get(tf, [])[-300:]
    out = {"symbol": sym, "tf": tf, "tradable": sym in data.TRADABLE, "rows": rows, "context": ctx,
           "levels": engine.chart_levels(ctx[tf]) if ctx[tf].get("status") == "ok" else [],
           "decision": latest, "d1_rules": engine.d1_rules(snap["rows"].get("1d", [])) if tf == "1d" else None,
           "quote": snap.get("quote"), "spread_bps": snap.get("spread_bps"), "errors": snap.get("errors"),
           "fetched_at_ms": snap.get("fetched_at_ms"), "symbols": list(data.ANALYSIS), "tfs": list(engine.TFS),
           "source": "Gemini spot · личный режим владельца · только закрытые свечи" +
                     (" · 4H собрано из закрытых 1H" if tf == "4h" else "")}
    return json_resp({"ok": True, **out}, headers=NO_STORE)


async def api_run(request: web.Request) -> web.Response:
    uid = _owner(request, "corp.manage")
    body = await request.json() if request.can_read_body else {}
    sym = _symbol((body or {}).get("symbol"))
    desk = _desk(request, uid)
    try:
        row = await desk.analyze(sym, trigger="manual")
    finally:
        desk.close()
    audit("owner.analysis_run", actor_id=uid, channel="web", target=sym, result=row["action"], ip=client_ip(request))
    return json_resp({"ok": True, "decision": row}, headers=NO_STORE)


async def api_journal(request: web.Request) -> web.Response:
    uid = _owner(request)
    sym = request.query.get("symbol")
    act = request.query.get("action")
    desk = _desk(request, uid)
    try:
        hist = desk.journal.history(int(request.query.get("limit", "100") or 100), _symbol(sym) if sym else None,
                                    act if act in ("LONG", "WAIT") else None)
        counts = desk.journal.counts()
    finally:
        desk.close()
    return json_resp({"ok": True, "history": hist, "counts": counts}, headers=NO_STORE)


async def api_demo(request: web.Request) -> web.Response:
    uid = _owner(request)
    from private_paper import PrivatePaper
    pp = PrivatePaper(market=None)
    desk = _desk(request, uid)
    try:
        led = pp.ledger(uid, BOOK)
        eq = pp.equity_history(uid, BOOK)
        rec = pp.reconcile(uid, BOOK)
        rep = desk.journal.last_replay()
    finally:
        pp.close()
        desk.close()
    if rep:
        rep["trades"] = rep["trades"][-100:]
    live = request.app.get("owner_autopilot") is not None
    return json_resp({"ok": True, "book": BOOK, "ledger": led, "equity": eq, "reconcile": rec, "replay": rep,
                      "autopilot": live, "mode": "live_forward",
                      "note": "Демоконтур: виртуальные позиции по стакану Gemini, комиссия и проскальзывание; реальных "
                              "заявок нет. Replay показан отдельно и не учитывается в результатах демоконтура."},
                     headers=NO_STORE)


async def api_replay(request: web.Request) -> web.Response:
    uid = _owner(request, "corp.manage")
    body = await request.json() if request.can_read_body else {}
    syms = [_symbol(s) for s in ((body or {}).get("symbols") or data.TRADABLE)][:5]
    desk = _desk(request, uid)
    try:
        snaps = {s: await desk.snapshot(s, use_cache=True) for s in syms}           # сеть — в цикле сервера
        rep = await asyncio.to_thread(desk.replay_from, snaps)                       # расчёт — в отдельном потоке
    finally:
        desk.close()
    audit("owner.analysis_replay", actor_id=uid, channel="web", target=",".join(syms), result="ok",
          ip=client_ip(request))
    rep["trades"] = rep["trades"][-100:]
    return json_resp({"ok": True, **rep}, headers=NO_STORE)


def routes(app: web.Application) -> None:
    app.router.add_get("/api/owner/analysis", api_chart)
    app.router.add_post("/api/owner/analysis/run", api_run)
    app.router.add_get("/api/owner/analysis/journal", api_journal)
    app.router.add_get("/api/owner/analysis/demo", api_demo)
    app.router.add_post("/api/owner/analysis/replay", api_replay)
