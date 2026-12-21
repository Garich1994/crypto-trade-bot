"""HTTP-интерфейс виртуальных фьючерсов (демосчёт). Только владелец. Заявки брокеру не отправляются.

GET  /api/owner/terminal/futures            — счёт, открытые позиции, лимитные заявки, история, статистика, настройки
GET  /api/owner/terminal/futures/trade?id=   — разметка одной сделки для графика: паттерн, вход, выход, шаги
GET  /api/owner/terminal/futures/live?id=    — живая оценка одной сделки: цена, PnL, результат при стопе и цели
GET  /api/owner/terminal/futures/journal     — журнал сделок: все исполненные позиции (открытые и закрытые)
POST /api/owner/terminal/futures/open       — открыть позицию (рынок или лимит)
POST /api/owner/terminal/futures/close      — закрыть открытую позицию по рынку (виртуально)
POST /api/owner/terminal/futures/cancel     — отменить лимитную заявку до исполнения
POST /api/owner/terminal/futures/settings   — профиль комиссий и таймаут лимитных заявок
"""
from __future__ import annotations

import asyncio
import logging
import time

from aiohttp import web

from miniapp.security import ApiError, audit, client_ip, json_resp
from signal_desk import futures as F
from signal_desk import futures_auto as FA_AUTO
from signal_desk import kraken_public as KP
from signal_desk import kraken_universe as KU
from signal_desk import risk as RK
from signal_desk import trade_story
from signal_desk.api import NO_STORE, _owner
from signal_desk.store import Journal


def _system_owner() -> int | None:
    """Владелец для фоновых запросов (без HTTP-сессии). Берётся из OWNER_TELEGRAM_IDS, а не из запроса."""
    from core import roles
    ids = sorted(roles.owner_ids())
    return ids[0] if ids else None


log = logging.getLogger(__name__)
NO_QUOTES_LOG_EVERY_SEC = 300


def no_quotes_should_log(state: dict, now: float) -> bool:
    """Предупреждение об отсутствии котировок в фоновом цикле — не чаще раза в NO_QUOTES_LOG_EVERY_SEC секунд."""
    last = state.get("last")
    if last is None or now - last >= NO_QUOTES_LOG_EVERY_SEC:
        state["last"] = now
        return True
    return False


def _quotes_sync(symbols, owner: int | None = None) -> dict:
    """Котировки фьючерсного контура (только чтение): Kraken, резерв — Alpaca (kraken_public.Feed). Источники «только
    для владельца»: запрос идёт внутри owner_scope. Каждая котировка помечена источником (`src`, у резерва
    `fallback`). Ошибка или отказ политики — пустой словарь: оценки нет, новых позиций нет. Причина пишется в лог."""
    from market_data import source_policy
    from signal_desk import kraken_public as KP
    uid = owner if owner is not None else _system_owner()
    if uid is None:
        log.warning("котировки фьючерсов не запрошены: OWNER_TELEGRAM_IDS не задан — оценка счёта и стопы не работают")
        return {}
    try:
        with source_policy.owner_scope(uid):
            books = KP.Feed().orderbooks(list(symbols))
    except Exception as exc:                             # noqa: BLE001 — без котировок счёт честно не оценивается
        log.warning("котировки фьючерсов не получены (%s): %s", type(exc).__name__, str(exc)[:200])
        return {}
    out = {}
    for sym, b in (books or {}).items():
        if b and b.get("bid") is not None and b.get("ask") is not None:
            out[sym] = {"bid": float(b["bid"]), "ask": float(b["ask"]), "src": b.get("src") or "alpaca"}
            if b.get("fallback"):
                out[sym]["fallback"] = True
            if b.get("vol_usd") is not None:
                out[sym]["vol_usd"] = b["vol_usd"]                # оборот за 24 ч — для очереди сценариев
    if not out:
        log.warning("котировки фьючерсов пусты: запрошено %d, получено 0", len(list(symbols)))
    return out


def _active_quotes(uid: int, *extra: str) -> dict:
    """Котировки монет с открытыми позициями и заявками (и `extra`) — остальные монеты обхода не запрашиваются."""
    syms = _with_sim(lambda _sim, j: KU.active(j))
    syms += [s for s in extra if s and s not in syms]
    return _quotes_sync(syms, uid) if syms else {}


def _with_sim(fn):
    j = Journal()
    try:
        return fn(F.FuturesSim(j), j)
    finally:
        j.close()


def _profiles() -> list[dict]:
    return [{"key": p.key, "label": p.label, "maker_pct": round(p.maker * 100, 4), "taker_pct": round(p.taker * 100, 4)}
            for p in F.fee_profiles().values()]


async def api_futures(request: web.Request) -> web.Response:
    uid = _owner(request)
    quotes = await asyncio.to_thread(_active_quotes, uid)

    def work(sim: F.FuturesSim, j: Journal) -> dict:
        ticked = sim.tick(quotes)
        return {"has_active": bool(KU.active(j)), "view": sim.view(quotes), "stats": sim.stats(), "settings": sim.settings(),
                "risk": RK.manager(j).status("futures"), "events": ticked["events"],
                "auto": FA_AUTO.settings(j), "auto_log": FA_AUTO.recent_log(j)}

    data = await asyncio.to_thread(_with_sim, work)
    v = data["view"]
    return json_resp({"ok": True, "quotes_ok": bool(quotes) or not data["has_active"],
                      "quotes_source": KP.describe(quotes) if quotes or data["has_active"] else KP.label(KP.primary()), **v,
                      "stats": data["stats"],
                      "settings": data["settings"], "events": data["events"], "risk": data["risk"],
                      "auto": data["auto"], "auto_log": data["auto_log"],
                      "profiles": _profiles(), "leverages": list(F.LEVERAGES), "symbols": list(F.SYMBOLS),
                      "note": ("Виртуальные фьючерсы: заявки брокеру не отправляются. Стоп и цель проверяются "
                               "при каждом обновлении котировок; между проверками движение цены не моделируется.")},
                     headers=NO_STORE)


#: свечи сделки: закрытая больше не меняется, открытой хватает обновления раз в минуту
_TRADE_ROWS: dict[str, tuple[int, list]] = {}
TRADE_CACHE_MS, TRADE_CACHE_MAX = 60_000, 60


def _trade_rows(uid: int, p: dict, now: int) -> tuple[str, list, str | None]:
    """(ТФ, свечи, источник свечей) — Kraken, а если он не ответил — резерв Alpaca."""
    from market_data import source_policy
    from signal_desk import kraken_public as KP
    tf, start, end = trade_story.window(p, now)
    hit = _TRADE_ROWS.get(p["position_id"])
    if hit and (end < now or now - hit[0] < TRADE_CACHE_MS):
        return tf, hit[1], hit[2]
    feed = KP.Feed()
    with source_policy.owner_scope(uid):
        got, src = feed.bars_any([p["symbol"]], tf, start, end)
    rows, s = got.get(p["symbol"], []), src.get(p["symbol"])
    label = KP.label(s, feed.primary) if s else None
    if rows:
        if len(_TRADE_ROWS) >= TRADE_CACHE_MAX:
            _TRADE_ROWS.pop(next(iter(_TRADE_ROWS)))
        _TRADE_ROWS[p["position_id"]] = (now, rows, label)
    return tf, rows, label


async def api_futures_trade(request: web.Request) -> web.Response:
    uid = _owner(request)
    pid = request.query.get("id") or ""
    p = await asyncio.to_thread(_with_sim, lambda sim, _j: sim.get(pid))
    if p is None:
        raise ApiError(404, "сделка не найдена", "not_found")
    try:
        tf, rows, src = await asyncio.to_thread(_trade_rows, uid, p, int(time.time() * 1000))
    except Exception as exc:                             # noqa: BLE001 — площадка недоступна: сделку показываем без свечей
        log.warning("свечи сделки %s не получены (%s): %s", p["symbol"], type(exc).__name__, str(exc)[:200])
        tf, rows, src = F.scenario_tf(p["scenario"]) or trade_story.DEFAULT_TF, [], None
    story = await asyncio.to_thread(trade_story.build, p, rows, tf)
    card = await asyncio.to_thread(_with_sim, lambda _sim, j: FA_AUTO.card_for(j, pid))
    return json_resp({"ok": True, "position": F.public(p), "story": story, "card": card, "candles_source": src},
                     headers=NO_STORE)


async def _body(request: web.Request) -> dict:
    try:
        body = await request.json() if request.can_read_body else {}
    except Exception:                                    # noqa: BLE001
        raise ApiError(400, "нужен JSON", "bad_request") from None
    return body or {}


def _fail(exc: Exception):
    if isinstance(exc, RK.RiskBlocked):
        raise ApiError(409, f"не открыто: {exc}"[:300], "risk_blocked") from None
    raise ApiError(400, str(exc)[:300], "bad_request") from None


async def api_futures_open(request: web.Request) -> web.Response:
    uid = _owner(request, "corp.manage")
    b = await _body(request)
    sym = b.get("symbol")
    known = await asyncio.to_thread(_with_sim, lambda _sim, j: KU.symbols(j))
    quotes = await asyncio.to_thread(_active_quotes, uid, *([sym] if sym in known else []))

    def work(sim: F.FuturesSim, _j) -> dict:
        return sim.open(symbol=b.get("symbol"), side=b.get("side"), leverage=b.get("leverage"),
                        size_mode=b.get("size_mode", "usd"), size=b.get("size"), stop=b.get("stop"),
                        take=b.get("take"), entry_mode=b.get("entry_mode", "market"),
                        limit_price=b.get("limit_price"), timeout_min=b.get("timeout_min"),
                        profile=b.get("profile"), quotes=quotes)

    try:
        r = await asyncio.to_thread(_with_sim, work)
    except (RK.RiskBlocked, F.FuturesError) as exc:
        audit("owner.futures_open", actor_id=uid, channel="web", target=str(b.get("symbol"))[:20],
              result="rejected", ip=client_ip(request))
        _fail(exc)
    audit("owner.futures_open", actor_id=uid, channel="web", target=str(b.get("symbol"))[:20],
          result="opened", ip=client_ip(request))
    return json_resp({"ok": True, **r}, headers=NO_STORE)


async def _position_action(request: web.Request, action: str) -> web.Response:
    uid = _owner(request, "corp.manage")
    b = await _body(request)
    pid = str(b.get("position_id") or "")
    if not pid.startswith("fut_"):
        raise ApiError(400, "нужен идентификатор позиции", "bad_request")
    quotes = await asyncio.to_thread(_active_quotes, uid)

    def work(sim: F.FuturesSim, _j) -> dict:
        if action == "close":
            return sim.close(pid, quotes)
        return sim.cancel(pid)

    try:
        r = await asyncio.to_thread(_with_sim, work)
    except F.FuturesError as exc:
        _fail(exc)
    audit(f"owner.futures_{action}", actor_id=uid, channel="web", target=pid[:24], result="done",
          ip=client_ip(request))
    return json_resp({"ok": True, **r}, headers=NO_STORE)


async def api_futures_close(request: web.Request) -> web.Response:
    return await _position_action(request, "close")


async def api_futures_cancel(request: web.Request) -> web.Response:
    return await _position_action(request, "cancel")


async def api_futures_settings(request: web.Request) -> web.Response:
    uid = _owner(request, "corp.manage")
    b = await _body(request)

    def work(sim: F.FuturesSim, _j) -> dict:
        return sim.set_settings(profile=b.get("profile"), timeout_min=b.get("timeout_min"), by="owner")

    try:
        s = await asyncio.to_thread(_with_sim, work)
    except F.FuturesError as exc:
        _fail(exc)
    audit("owner.futures_settings", actor_id=uid, channel="web", target="futures", result="saved",
          ip=client_ip(request))
    return json_resp({"ok": True, "settings": s}, headers=NO_STORE)


async def api_futures_auto(request: web.Request) -> web.Response:
    """Автоторговля агентов на виртуальных фьючерсах: переключатель, плечо, размер, тип входа, таймфреймы, R:R и
    предел ширины стопа, отправка карточек решений в Telegram."""
    uid = _owner(request, "corp.manage")
    b = await _body(request)
    allowed = {"enabled", "leverage", "size_mode", "size", "entry", "tfs", "rr", "stop_max", "tg", "coins", "universe",
               "max_open"}
    if set(b) - allowed:
        raise ApiError(400, "неизвестные поля: " + ", ".join(sorted(set(b) - allowed)), "bad_request")

    def work(_sim, j: Journal) -> dict:
        return FA_AUTO.set_settings(j, by=f"web:{uid}", **{k: b[k] for k in b})

    try:
        s = await asyncio.to_thread(_with_sim, work)
    except F.FuturesError as exc:
        _fail(exc)
    audit("owner.futures_auto", actor_id=uid, channel="web", target="futures_auto",
          result="on" if s["enabled"] else "off", ip=client_ip(request))
    return json_resp({"ok": True, "auto": s}, headers=NO_STORE)


async def api_futures_live(request: web.Request) -> web.Response:
    """Живая оценка одной сделки для страницы сделки (опрос раз в 5 секунд): котировка только её монеты.
    Только чтение: стоп и цель исполняет фоновый цикл, счёт здесь не пересчитывается."""
    uid = _owner(request)
    pid = request.query.get("id") or ""
    p = await asyncio.to_thread(_with_sim, lambda sim, _j: sim.get(pid))
    if p is None:
        raise ApiError(404, "сделка не найдена", "not_found")
    active = p["status"] in (F.OPEN, F.PENDING)
    quotes = await asyncio.to_thread(_quotes_sync, [p["symbol"]], uid) if active else {}
    live = await asyncio.to_thread(_with_sim, lambda sim, _j: sim.live(p, quotes))
    src = None
    if quotes.get(p["symbol"]):
        src = KP.label(quotes[p["symbol"]].get("src") or "alpaca")
    return json_resp({"ok": True, "position": F.public(p), "live": live, "quotes_ok": bool(quotes) or not active,
                      "quotes_source": src, "at_ms": int(time.time() * 1000)}, headers=NO_STORE)


def journal_rows(sim: F.FuturesSim, quotes: dict) -> list[dict]:
    """Все исполненные сделки (открытые и закрытые), новые сверху: ТФ, причина закрытия, чистый результат в $ и % к марже.
    Открытые — с текущей оценкой, если есть котировка. Неисполненные и отменённые заявки сделками не считаются."""
    out = []
    for p in sim._all("WHERE status IN (?, ?) ORDER BY COALESCE(filled_at_ms, created_at_ms) DESC",  # noqa: SLF001
                      (F.OPEN, F.CLOSED)):
        item = F.public(p)
        net = p["net_pnl_usd"]
        if p["status"] == F.OPEN:
            v = sim.live(p, quotes)
            net, item["mark"] = v["unrealized_net_usd"], v["mark"]
        item["net_usd"] = None if net is None else round(float(net), 2)
        item["net_pct"] = None if net is None or not p["margin_usd"] else round(float(net) / float(p["margin_usd"]) * 100, 2)
        out.append(item)
    return out


async def api_futures_journal(request: web.Request) -> web.Response:
    uid = _owner(request)
    syms = await asyncio.to_thread(_with_sim, lambda sim, _j: sorted({p["symbol"] for p in sim._all(  # noqa: SLF001
        "WHERE status=?", (F.OPEN,))}))
    quotes = await asyncio.to_thread(_quotes_sync, syms, uid) if syms else {}
    rows = await asyncio.to_thread(_with_sim, lambda sim, _j: journal_rows(sim, quotes))
    return json_resp({"ok": True, "trades": rows, "quotes_ok": bool(quotes) or not syms,
                      "quotes_source": KP.describe(quotes) if quotes else None,
                      "note": "Виртуальные фьючерсы (демо): заявки брокеру не отправляются. Результат — после комиссий."},
                     headers=NO_STORE)


def routes(app: web.Application) -> None:
    app.router.add_post("/api/owner/terminal/futures/auto", api_futures_auto)
    app.router.add_get("/api/owner/terminal/futures", api_futures)
    app.router.add_get("/api/owner/terminal/futures/trade", api_futures_trade)
    app.router.add_get("/api/owner/terminal/futures/live", api_futures_live)
    app.router.add_get("/api/owner/terminal/futures/journal", api_futures_journal)
    app.router.add_post("/api/owner/terminal/futures/open", api_futures_open)
    app.router.add_post("/api/owner/terminal/futures/close", api_futures_close)
    app.router.add_post("/api/owner/terminal/futures/cancel", api_futures_cancel)
    app.router.add_post("/api/owner/terminal/futures/settings", api_futures_settings)
