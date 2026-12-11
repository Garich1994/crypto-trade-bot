"""Mini App v1 — локальный aiohttp-сервер дашборда.

Отдаёт index.html и /api/* (JSON). API вызывает функции агентов напрямую, без
дублирования их логики. Запускается рядом с ботом (порт 8080).
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from datetime import datetime, timezone
from pathlib import Path

from aiohttp import web

from core import auth as core_auth
from core import health as core_health
from core import maintenance as core_maintenance
from core import metrics as core_metrics
from core import roles
from core.audit import audit, recent as audit_recent
from core.config import require_bot_token
from miniapp.security import (
    SESSION_COOKIE,
    ApiError,
    HeavyGuard,
    LRUCache,
    client_ip,
    internal_error,
    is_https,
    json_resp,
    require_perm,
    require_user,
    security_middleware,
    v_int,
    v_num,
    v_side,
    v_symbol,
    v_tf,
)

logger = logging.getLogger(__name__)

# Имена агентов на уровне модуля — чтобы подменять в тестах.
from agents.alerts_agent import list_alerts
from agents.backtest_agent import time_machine
from agents.budget_agent import calc_position
from agents.coordinator_agent import build_brief
from agents.data_agent import get_klines, get_ticker_24h
from agents.entry_agent import score_entry
from agents.exit_agent import plan_exit
from agents.journal_agent import stats as journal_stats
from agents.market_index import market_index
from agents.news_agent import get_crypto_news, get_news_for_symbol, news_status
from agents.paper_agent import PaperError, open_position
from agents.paper_agent import portfolio as paper_portfolio
from agents.scanner_agent import scan_all
from agents.skeptic_agent import skeptic
from agents.ta_agent import analyze
from agents.whale_agent import get_whales
import agents.best_setups as best_setups
from agents import safety_agent as safety
from agents.backtest_agent import BacktestError
from agents.data_agent import DataAgentError, DataPolicyError
from core import data_policy

_INDEX = Path(__file__).resolve().parent / "index.html"          # совместимый режим Telegram Mini App (/tg)
#: единая платформа CryptoPilot AI (главный интерфейс владельца): оболочка, разделы, дизайн-система Phase 12 (3D-команда)
_PLATFORM = Path(__file__).resolve().parent / "platform"
_PLATFORM_TYPES = {".js": "application/javascript", ".css": "text/css", ".json": "application/json",
                   ".svg": "image/svg+xml"}

# Хост/порт берём из окружения (удобно для Docker).
HOST = os.environ.get("MINIAPP_HOST", "0.0.0.0")
PORT = int(os.environ.get("MINIAPP_PORT", "8080"))
# Если задан DOMAIN (прод за HTTPS) — ссылка на дашборд идёт на него, иначе локально.
_DOMAIN = os.environ.get("DOMAIN", "").strip()
DASHBOARD_URL = f"https://{_DOMAIN}" if _DOMAIN else f"http://localhost:{PORT}"
# Имя бота для Telegram Login Widget на сайте (вне Telegram). Пусто — гостевой режим.
BOT_USERNAME = os.environ.get("BOT_USERNAME", "").strip().lstrip("@")
# Версия сборки — для подписи и обхода кэша Telegram (?v= / no-cache).
APP_VERSION = (os.environ.get("APP_VERSION", "").strip()
               or datetime.now(timezone.utc).strftime("%Y%m%d%H%M"))

#: Монеты рынка на дашборде.
_MARKET_SYMBOLS = ("BTCUSDT", "ETHUSDT", "SOLUSDT")

# Тяжёлые расчёты (индекс рынка и скан) считаются в фоне и кэшируются — обработчики
# API отдают последний результат мгновенно, без тяжёлых вычислений внутри.
_REFRESH_INTERVAL = 300  # секунд (5 минут)
AUTO_REFRESH = True       # в тестах выключается, чтобы управлять кэшем вручную
_INDEX_CACHE: dict = {"data": None, "updated_at": None}
_SCAN_CACHE: dict = {"data": None, "updated_at": None}
_BRIEF_CACHE: dict = {"data": None, "updated_at": None}

# Кэш Машины времени: ключ (symbol, side, tf, округлённые уровни) → data.
# Монте-Карло тяжёлый (~7с): результат 10 минут, не больше 256 записей (память).
_TM_TTL = 600.0
_TM_CACHE = LRUCache(max_items=256, ttl=_TM_TTL)
# Не больше 2 Монте-Карло одновременно, очередь до 4; одинаковые запросы — один расчёт.
def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, "").strip() or default)
    except ValueError:
        return default


_TM_GUARD = HeavyGuard(max_concurrent=_env_int("MC_MAX_CONCURRENT", 2),
                       max_queue=_env_int("MC_MAX_QUEUE", 4))

#: Ошибки агентов, текст которых безопасно показать пользователю (без трейсбека).
_USER_FACING = (DataAgentError, BacktestError, PaperError)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


async def _refresh_index() -> None:
    try:
        data = await market_index()
        _INDEX_CACHE["data"] = data
        _INDEX_CACHE["updated_at"] = data.get("updated_at") or _now_iso()
    except Exception:  # noqa: BLE001 — оставляем прошлый кэш, не роняем цикл
        logger.exception("Не удалось обновить индекс рынка")


async def _refresh_scan() -> None:
    try:
        # Вся вселенная USDT-пар (главная = сканер): параллельно, ≤3 мин.
        findings = await scan_all(timeframe="1h")
        _SCAN_CACHE["data"] = findings
        _SCAN_CACHE["updated_at"] = _now_iso()
    except Exception:  # noqa: BLE001
        logger.exception("Не удалось обновить скан")


async def _refresh_brief() -> None:
    try:
        brief = await build_brief(top=3)
        _BRIEF_CACHE["data"] = brief
        _BRIEF_CACHE["updated_at"] = _now_iso()
    except Exception:  # noqa: BLE001
        logger.exception("Не удалось обновить сводку (brief)")


async def refresh_now() -> None:
    """Пересчитать индекс, скан и сводку сейчас (используется циклом и тестами)."""
    await asyncio.gather(_refresh_index(), _refresh_scan(), _refresh_brief())


async def _refresh_loop() -> None:
    """Фоновый пересчёт каждые 5 минут. Первый расчёт — сразу при старте."""
    while True:
        await refresh_now()
        await asyncio.sleep(_REFRESH_INTERVAL)


async def _on_startup(app: web.Application) -> None:
    if not data_policy.display_allowed():
        # Source Policy: показ рыночных данных не разрешён — фоновые расчёты для показа не запускаются
        # (ни запросов к источнику, ни кэша, который мог бы быть показан позже как «свежий»).
        logger.warning("Source Policy: показ рыночных данных отключён — скан, индекс, сводка и идеи не считаются")
        return
    if AUTO_REFRESH:
        app["refresh_task"] = asyncio.create_task(_refresh_loop())
        # Топ-идеи считаются своим циклом (каждые 30 минут).
        if best_setups.AUTO_REFRESH:
            app["best_task"] = asyncio.create_task(best_setups._loop())


async def _on_cleanup(app: web.Application) -> None:
    for key in ("refresh_task", "best_task"):
        task = app.get(key)
        if task is not None:
            task.cancel()


def _resp(data, status: int = 200) -> web.Response:
    return web.json_response(
        data,
        status=status,
        dumps=lambda o: json.dumps(o, ensure_ascii=False, default=str),
    )


def _policy_resp(purpose: str = "display", message: str | None = None) -> web.Response:
    """Использование данных не разрешено Source Policy: 451 (Unavailable For Legal Reasons), честный текст."""
    msg = message or (data_policy.REFERENCE_MESSAGE if purpose == "reference" else data_policy.USER_MESSAGE)
    return _resp({"ok": False, "policy_disabled": True, "purpose": purpose, "error": msg}, status=451)


def _fail(exc: BaseException, where: str) -> web.Response:
    """Ошибка обработчика: понятные ошибки агентов — текстом, прочее — без деталей."""
    if isinstance(exc, ApiError):
        raise exc
    if isinstance(exc, DataPolicyError):
        return _policy_resp(getattr(exc, "purpose", "display"), str(exc))
    if isinstance(exc, _USER_FACING) or type(exc).__name__.endswith(
            ("EntryError", "ExitError", "SkepticError", "BudgetError", "AlertError")):
        return _resp({"ok": False, "error": str(exc)}, status=400 if not isinstance(
            exc, DataAgentError) else 502)
    return internal_error(exc, where)


_NO_CACHE = {"Cache-Control": "no-cache, no-store, must-revalidate", "Pragma": "no-cache", "Expires": "0"}


async def index(request: web.Request) -> web.Response:
    """Главная: единая платформа CryptoPilot AI. Открытие внутри Telegram страница сама переводит на /tg."""
    return web.FileResponse(_PLATFORM / "index.html", headers=_NO_CACHE)


async def tg_index(request: web.Request) -> web.Response:
    # Совместимый режим Telegram Mini App. no-cache: Telegram WebApp агрессивно кэширует страницу.
    return web.FileResponse(_INDEX, headers=_NO_CACHE)


async def platform_file(request: web.Request) -> web.StreamResponse:
    """Файлы платформы (/app/…): только существующие файлы внутри каталога и только известные типы."""
    rel = request.match_info["path"]
    try:
        f = (_PLATFORM / rel).resolve(strict=True)
        f.relative_to(_PLATFORM.resolve())
    except (OSError, ValueError, RuntimeError):
        raise web.HTTPNotFound() from None
    ctype = _PLATFORM_TYPES.get(f.suffix)
    if ctype is None or not f.is_file() or any(part.startswith(".") for part in Path(rel).parts):
        raise web.HTTPNotFound()
    # no-cache = браузер переспрашивает по ETag: после выпуска новой версии старые модули не остаются в кэше
    return web.FileResponse(f, headers={"Content-Type": ctype + "; charset=utf-8", "Cache-Control": "no-cache"})


async def api_config(request: web.Request) -> web.Response:
    """Конфиг для фронта: имя бота для входа и версия сборки."""
    return _resp({"ok": True, "bot_username": BOT_USERNAME, "version": APP_VERSION,
                  "market_data": data_policy.public_status()})


async def healthz(request: web.Request) -> web.Response:
    """Живость для Docker/мониторинга: процесс отвечает, база читается, приём сообщений
    Telegram не «завис» (если бот уже ставил пульс). Без секретов и персональных данных."""
    healthy, detail = await asyncio.to_thread(core_health.liveness)
    return _resp({"ok": healthy, "version": APP_VERSION, **detail},
                 status=200 if healthy else 503)


#: Эндпоинты, которые только показывают рыночные данные или аналитику по ним (вид использования «display»).
_MARKET_DATA_PATHS = frozenset({
    "/api/best", "/api/ta", "/api/market", "/api/market_index", "/api/scan", "/api/brief", "/api/timemachine",
    "/api/whales", "/api/klines", "/api/entry", "/api/exit", "/api/skeptic", "/api/risk",
})


@web.middleware
async def source_policy_middleware(request: web.Request, handler):
    """Source Policy для показа: запрещённый показ не отдаётся ни из сети, ни из кэша."""
    if request.path in _MARKET_DATA_PATHS and not data_policy.display_allowed():
        return _policy_resp("display")
    return await handler(request)


@web.middleware
async def metrics_middleware(request: web.Request, handler):
    """Задержки и 5xx по API для мониторинга (/healthz и статика не считаются)."""
    track = request.path.startswith("/api/")
    t0 = time.perf_counter()
    status = 500
    try:
        resp = await handler(request)
        status = resp.status
        return resp
    except web.HTTPException as exc:
        status = exc.status
        raise
    finally:
        if track:
            core_metrics.observe(status, (time.perf_counter() - t0) * 1000)


async def api_csp_report(request: web.Request) -> web.Response:
    """Отчёты браузера о нарушениях CSP: одна короткая строка в лог (видно, если политика
    что-то блокирует у реальных пользователей, в т.ч. Telegram Login Widget)."""
    if (request.content_length or 0) > 16384:
        return web.Response(status=413)
    try:
        raw = (await request.content.read(8192))
        data = json.loads(raw.decode("utf-8", "replace") or "{}")
        rep = data.get("csp-report", data) if isinstance(data, dict) else {}
        logger.warning("CSP: %s заблокировал %s (стр. %s)",
                       str(rep.get("effective-directive") or rep.get("violated-directive"))[:60],
                       str(rep.get("blocked-uri") or rep.get("blockedURL"))[:120],
                       str(rep.get("document-uri") or "")[:80].split("?")[0])
    except Exception:  # noqa: BLE001
        pass
    return web.Response(status=204)


async def api_market(request: web.Request) -> web.Response:  # noqa: D401
    try:
        coins = []
        for sym in _MARKET_SYMBOLS:
            ticker = await get_ticker_24h(sym)
            kl = await get_klines(sym, "1h", 30)
            coins.append(
                {
                    "symbol": sym,
                    "price": float(ticker["lastPrice"]),
                    "change24h": float(ticker["priceChangePercent"]),
                    "spark": [float(r[4]) for r in kl],
                }
            )
        return _resp({"ok": True, "coins": coins})
    except Exception as exc:  # noqa: BLE001 — дашборд деградирует мягко
        return _fail(exc, "market")


async def api_market_index(request: web.Request) -> web.Response:
    # Только отдача кэша — без тяжёлых вычислений в обработчике.
    if _INDEX_CACHE["data"] is None:
        return _resp({"ok": True, "warming": True})
    return _resp({
        "ok": True,
        "index": _INDEX_CACHE["data"],
        "updated_at": _INDEX_CACHE["updated_at"],
    })


async def api_scan(request: web.Request) -> web.Response:
    if _SCAN_CACHE["data"] is None:
        return _resp({"ok": True, "warming": True})
    return _resp({
        "ok": True,
        "findings": _SCAN_CACHE["data"],
        "updated_at": _SCAN_CACHE["updated_at"],
    })


async def _entry_price(symbol: str) -> float:
    ticker = await get_ticker_24h(symbol)
    return float(ticker["lastPrice"])


async def api_entry(request: web.Request) -> web.Response:
    symbol = v_symbol(request.query.get("symbol"))
    tf = v_tf(request.query.get("tf"))
    side = v_side(request.query.get("side"))
    try:
        return _resp({"ok": True, "entry": await score_entry(symbol, tf, side)})
    except Exception as exc:  # noqa: BLE001
        return _fail(exc, "entry")


async def api_exit(request: web.Request) -> web.Response:
    symbol = v_symbol(request.query.get("symbol"))
    tf = v_tf(request.query.get("tf"))
    side = v_side(request.query.get("side"))
    entry = v_num(request.query.get("entry"), "entry", optional=True)
    # Пресеты выхода задают множитель ATR (стоп/тейки). По умолчанию 1.5 (базовая).
    mult = v_num(request.query.get("mult"), "mult", hi=10, default=1.5)
    try:
        entry = entry if entry is not None else await _entry_price(symbol)
        return _resp({"ok": True, "exit": await plan_exit(symbol, tf, side, entry, mult)})
    except Exception as exc:  # noqa: BLE001
        return _fail(exc, "exit")


async def api_best(request: web.Request) -> web.Response:
    """Топ-идеи из фонового кэша. Мгновенно, без тяжёлых вычислений в обработчике."""
    data = best_setups.get_cached()
    if data is None:
        return _resp({"ok": True, "warming": True})
    ideas = data.get("ideas", [])
    return _resp({
        "ok": True,
        "ideas": ideas,
        "scanned": data.get("scanned"),
        "passed": data.get("passed"),
        "empty_text": None if ideas else best_setups.EMPTY_TEXT,
        "updated_at": data.get("updated_at"),
    })


async def api_ta(request: web.Request) -> web.Response:
    """Технический анализ пары для выбранного таймфрейма (все индикаторы заново)."""
    symbol = v_symbol(request.query.get("symbol"))
    tf = v_tf(request.query.get("tf"))
    try:
        return _resp({"ok": True, "ta": await analyze(symbol, tf)})
    except Exception as exc:  # noqa: BLE001
        return _fail(exc, "ta")


async def api_news(request: web.Request) -> web.Response:
    """Новости: по паре (symbol=...) или общая лента (без symbol)."""
    symbol = request.query.get("symbol", "").strip().upper()
    if symbol:
        symbol = v_symbol(symbol)
    limit = v_int(request.query.get("limit"), "limit", 1, 20, 6)
    st = news_status()
    if not st["enabled"]:
        # Source Policy: ленты отключены — без сетевых запросов и без материалов; только статус и обычные
        # ссылки на официальные сайты издателей. Клиент не повторяет запрос (permanent=True).
        return _resp({"ok": False, "policy_disabled": True, "permanent": True, "purpose": "display",
                      "news": [], "error": st["message"], "links": st["links"]}, status=451)
    try:
        if symbol:
            items = await get_news_for_symbol(symbol, limit=limit)
            return _resp({"ok": True, "symbol": symbol, "news": items,
                          "empty_text": None if items else
                          "Свежих новостей по этой монете за 24ч нет"})
        items = await get_crypto_news(limit=limit)
        return _resp({"ok": True, "news": items})
    except Exception as exc:  # noqa: BLE001
        return _fail(exc, "news")


async def api_timemachine(request: web.Request) -> web.Response:
    """Машина времени: Монте-Карло (5-мин бары) + исторический replay.

    Тяжёлый расчёт (~7с): кэш 10 минут (LRU), не больше 2 расчётов одновременно,
    одинаковые запросы ждут общий результат; rate limit — в security_middleware.
    """
    symbol = v_symbol(request.query.get("symbol"))
    tf = v_tf(request.query.get("tf"))
    side = v_side(request.query.get("side"))
    entry = v_num(request.query.get("entry"), "entry")
    stop = v_num(request.query.get("stop"), "stop")
    target = v_num(request.query.get("target"), "target")

    key = (symbol, side, tf, round(entry, 6), round(stop, 6), round(target, 6))
    cached = _TM_CACHE.get(key)
    if cached is not None:
        return _resp({"ok": True, "timemachine": cached, "cached": True})
    try:
        data, shared = await _TM_GUARD.run(
            key, lambda: time_machine(symbol, tf, side, entry, stop, target))
    except ApiError:
        raise
    except Exception as exc:  # noqa: BLE001
        return _fail(exc, "timemachine")
    _TM_CACHE.set(key, data)
    return _resp({"ok": True, "timemachine": data, "cached": False, "shared": shared})


async def _open_ticket(request: web.Request, user_id: int) -> web.Response:
    """Билет (paper) → Safety Engine. Цена исполнения — серверная, не из билета."""
    body = await _json_body(request)
    symbol = v_symbol(body.get("symbol"), default=None)
    side = v_side(body.get("side"), default="")
    qty = v_num(body.get("qty"), "qty")
    entry = v_num(body.get("entry"), "entry", optional=True)
    stop = v_num(body.get("stop"), "stop", optional=True)
    take = v_num(body.get("take"), "take", optional=True)
    idem = str(body.get("idempotency_key") or "")[:80] or None
    res = await safety.open_paper_position(
        user_id, symbol, side, qty, stop, take, channel="web",
        idempotency_key=idem, client_price=entry, ip=client_ip(request))
    if not res.get("ok"):
        return _resp({"ok": False, "code": res.get("code"),
                      "error": f"Safety Engine: {res.get('reason')}"}, status=409)
    return _resp({"ok": True, "position": res["position"], "price": res["price"],
                  "risk_usdt": res.get("risk_usdt"), "replayed": bool(res.get("replayed"))})


async def api_me_paper_open(request: web.Request) -> web.Response:
    """POST /api/me/paper/open — бумажная сделка ТОЛЬКО от имени вошедшего."""
    uid = require_perm(request, "paper.trade")
    return await _open_ticket(request, uid)


def _path_uid_must_match(request: web.Request) -> int:
    """Старые маршруты /api/.../{user_id}: id из URL обязан совпасть с сессией."""
    uid = require_user(request)
    try:
        path_uid = int(request.match_info["user_id"])
    except (KeyError, ValueError):
        raise ApiError(400, "Некорректный id.", "bad_id")
    if path_uid != uid:
        audit("access.denied", actor_id=uid, channel="web", target=request.path,
              result="idor_blocked", ip=client_ip(request), details={"path_uid": path_uid})
        raise ApiError(403, "Доступ к чужим данным запрещён.", "forbidden")
    return uid


async def api_paper_open(request: web.Request) -> web.Response:
    """Совместимость: POST /api/paper/{user_id}/open — только свой id (как у сессии)."""
    uid = _path_uid_must_match(request)
    require_perm(request, "paper.trade")
    return await _open_ticket(request, uid)


async def api_budget(request: web.Request) -> web.Response:
    balance = v_num(request.query.get("balance"), "balance", default=10000.0)
    risk = v_num(request.query.get("risk"), "risk", hi=100, default=1.0)
    entry = v_num(request.query.get("entry"), "entry")
    stop = v_num(request.query.get("stop"), "stop")
    try:
        res = calc_position(balance, risk, entry, stop)
        return _resp({"ok": True, "budget": res})
    except Exception as exc:  # noqa: BLE001
        return _fail(exc, "budget")


async def api_skeptic(request: web.Request) -> web.Response:
    symbol = v_symbol(request.query.get("symbol"))
    tf = v_tf(request.query.get("tf"))
    side = v_side(request.query.get("side"))
    entry = v_num(request.query.get("entry"), "entry", optional=True)
    try:
        entry = entry if entry is not None else await _entry_price(symbol)
        ex = await plan_exit(symbol, tf, side, entry)
        sk = await skeptic(symbol, side, entry, ex["stop"], ex["take1"])
        return _resp({"ok": True, "skeptic": sk, "exit": ex})
    except Exception as exc:  # noqa: BLE001
        return _fail(exc, "skeptic")


async def api_risk(request: web.Request) -> web.Response:
    symbol = v_symbol(request.query.get("symbol"))
    tf = v_tf(request.query.get("tf"))
    side = v_side(request.query.get("side"))
    entry = v_num(request.query.get("entry"), "entry", optional=True)
    try:
        entry = entry if entry is not None else await _entry_price(symbol)
        ex = await plan_exit(symbol, tf, side, entry)
        sk = await skeptic(symbol, side, entry, ex["stop"], ex["take1"])
        st = {c["name"]: c["status"] for c in sk["checks"]}
        rr = ex["rr1"]
        checks = [
            {"name": "Стоп указан", "status": "PASS"},
            {"name": "R:R ≥ 1.5", "status": "PASS" if rr >= 1.5 else "FAIL"},
            {"name": "Тренд по EMA", "status": st.get("Тренд против", "PASS")},
            {"name": "RSI в зоне", "status": st.get("RSI против направления", "PASS")},
            {"name": "Волатильность", "status": st.get("Стоп vs волатильность", "PASS")},
            {"name": "Конфликты уровней", "status":
                "PASS" if st.get("Уровни против") == "PASS" else "FAIL"},
        ]
        verdict = "PASS" if all(c["status"] == "PASS" for c in checks) else "ВНИМАНИЕ"
        return _resp({"ok": True, "risk": {
            "verdict": verdict, "rr": rr, "checks": checks,
            "entry": entry, "stop": ex["stop"], "take1": ex["take1"]}})
    except Exception as exc:  # noqa: BLE001
        return _fail(exc, "risk")


async def api_alerts(request: web.Request) -> web.Response:
    """Совместимость: /api/alerts/{user_id} — только свой id."""
    uid = _path_uid_must_match(request)
    return _resp({"ok": True, "alerts": await asyncio.to_thread(list_alerts, uid)})


async def api_klines(request: web.Request) -> web.Response:
    symbol = v_symbol(request.query.get("symbol"))
    tf = v_tf(request.query.get("tf"))
    limit = v_int(request.query.get("limit"), "limit", 10, 300, 180)
    try:
        raw = await get_klines(symbol, tf, limit=limit)
        candles = [[int(r[0]), float(r[1]), float(r[2]), float(r[3]), float(r[4])]
                   for r in raw]
        return _resp({"ok": True, "symbol": symbol, "tf": tf, "candles": candles})
    except Exception as exc:  # noqa: BLE001
        return _fail(exc, "klines")


async def api_brief(request: web.Request) -> web.Response:
    # Только отдача фонового кэша — без тяжёлой сборки сводки в обработчике.
    if _BRIEF_CACHE["data"] is None:
        return _resp({"ok": True, "warming": True})
    return _resp({
        "ok": True,
        "brief": _BRIEF_CACHE["data"],
        "updated_at": _BRIEF_CACHE["updated_at"],
    })


async def api_whales(request: web.Request) -> web.Response:
    symbol = v_symbol(request.query.get("symbol"))
    try:
        data = await get_whales(symbol)
        return _resp({"ok": True, "whales": data})
    except Exception as exc:  # noqa: BLE001
        return _fail(exc, "whales")


async def api_journal(request: web.Request) -> web.Response:
    """Совместимость: /api/journal/{user_id} — только свой id."""
    uid = _path_uid_must_match(request)
    return _resp({"ok": True, "stats": await asyncio.to_thread(journal_stats, uid)})


async def api_paper(request: web.Request) -> web.Response:
    """Совместимость: /api/paper/{user_id} — только свой id."""
    uid = _path_uid_must_match(request)
    return _resp({"ok": True, "portfolio": await asyncio.to_thread(paper_portfolio, uid)})


# ------------------------------------------------------------------ авторизация

def _bot_token() -> str:
    try:
        return require_bot_token()
    except RuntimeError:
        raise ApiError(503, "Авторизация не настроена на сервере.", "auth_not_configured")


def _login_response(request: web.Request, verified: dict, method: str) -> web.Response:
    uid = verified["user_id"]
    token = core_auth.create_session(uid, method)
    audit("auth.login", actor_id=uid, channel="web", result="ok", ip=client_ip(request),
          details={"method": method})
    user = verified.get("user") or {}
    resp = _resp({"ok": True, "user": {"id": uid, "first_name": user.get("first_name"),
                                       "username": user.get("username")},
                  "role": roles.role_of(uid), "token": token,
                  "expires_in": core_auth.session_ttl()})
    resp.set_cookie(SESSION_COOKIE, token, max_age=core_auth.session_ttl(), httponly=True,
                    secure=is_https(request), samesite="Lax", path="/")
    return resp


async def _json_body(request: web.Request) -> dict:
    try:
        body = await request.json()
    except web.HTTPException:
        raise  # 413: тело больше client_max_size
    except Exception:  # noqa: BLE001
        raise ApiError(400, "Тело запроса — JSON.", "bad_json")
    if not isinstance(body, dict):
        raise ApiError(400, "Тело запроса — JSON-объект.", "bad_json")
    return body


async def api_auth_webapp(request: web.Request) -> web.Response:
    """POST /api/auth/webapp {init_data} — вход из Telegram Mini App (подпись initData)."""
    body = await _json_body(request)
    try:
        verified = core_auth.verify_webapp_init_data(str(body.get("init_data") or ""),
                                                     _bot_token())
    except core_auth.AuthError as exc:
        audit("auth.fail", channel="web", result=exc.code, ip=client_ip(request),
              details={"method": "webapp"})
        raise ApiError(401, str(exc), exc.code)
    return _login_response(request, verified, "webapp")


async def api_auth_telegram(request: web.Request) -> web.Response:
    """POST /api/auth/telegram {id, ..., auth_date, hash} — вход через Login Widget."""
    body = await _json_body(request)
    try:
        verified = core_auth.verify_login_widget(body, _bot_token())
    except core_auth.AuthError as exc:
        audit("auth.fail", channel="web", result=exc.code, ip=client_ip(request),
              details={"method": "widget"})
        raise ApiError(401, str(exc), exc.code)
    return _login_response(request, verified, "widget")


async def api_auth_logout(request: web.Request) -> web.Response:
    """POST /api/auth/logout — отзыв серверной сессии и удаление cookie."""
    tok = request.get("session_token")
    revoked = core_auth.revoke_session(tok) if tok else False
    if request.get("uid") is not None:
        audit("auth.logout", actor_id=request["uid"], channel="web", ip=client_ip(request))
    resp = _resp({"ok": True, "revoked": revoked})
    resp.del_cookie(SESSION_COOKIE, path="/")
    return resp


async def api_me(request: web.Request) -> web.Response:
    """GET /api/me — кто я по серверной сессии (гость — authenticated: false)."""
    uid = request.get("uid")
    return _resp({"ok": True, "authenticated": uid is not None, "user_id": uid,
                  "role": roles.role_of(uid)})


async def api_me_paper(request: web.Request) -> web.Response:
    uid = require_perm(request, "own.read")
    return _resp({"ok": True, "portfolio": await asyncio.to_thread(paper_portfolio, uid)})


async def api_me_journal(request: web.Request) -> web.Response:
    uid = require_perm(request, "own.read")
    return _resp({"ok": True, "stats": await asyncio.to_thread(journal_stats, uid)})


async def api_me_alerts(request: web.Request) -> web.Response:
    uid = require_perm(request, "own.read")
    return _resp({"ok": True, "alerts": await asyncio.to_thread(list_alerts, uid)})


async def api_me_rejections(request: web.Request) -> web.Response:
    uid = require_perm(request, "own.read")
    rows = await asyncio.to_thread(safety.rejections, uid, 20)
    return _resp({"ok": True, "rejections": rows})


# ------------------------------------------------------------------ владелец/админ
# Основа для будущей админ-панели: только чтение, права проверяются здесь.

async def api_admin_limits(request: web.Request) -> web.Response:
    require_perm(request, "safety.read")
    return _resp({"ok": True, "limits": safety.limits_status(),
                  "owner_configured": roles.owner_configured()})


async def api_admin_health(request: web.Request) -> web.Response:
    """Состояние обслуживания: пульс задач, копии БД, доставка алертов, лимиты."""
    require_perm(request, "safety.read")
    from agents.alerts_agent import delivery_stats
    data = {
        "version": APP_VERSION,
        "heartbeats_age_sec": await asyncio.to_thread(core_health.ages),
        "backups": await asyncio.to_thread(core_maintenance.status),
        "alerts_delivery": await asyncio.to_thread(delivery_stats),
        "limits_configured": safety.limits_status().get("configured"),
        "owner_configured": roles.owner_configured(),
    }
    return _resp({"ok": True, "health": data})


async def api_admin_metrics(request: web.Request) -> web.Response:
    """Сводка мониторинга стабильности за N дней (владелец/админ): ресурсы, перезапуски, ошибки, задержки."""
    require_perm(request, "safety.read")
    days = v_int(request.query.get("days"), "days", 1, 14, 7)
    summ = await asyncio.to_thread(core_metrics.summary, days)
    return _resp({"ok": True, "metrics": summ, "notes": core_metrics.verdict(summ)})


async def api_admin_audit(request: web.Request) -> web.Response:
    require_perm(request, "audit.read")
    limit = v_int(request.query.get("limit"), "limit", 1, 500, 100)
    return _resp({"ok": True, "events": await asyncio.to_thread(audit_recent, limit)})


async def api_admin_rejections(request: web.Request) -> web.Response:
    require_perm(request, "safety.read")
    limit = v_int(request.query.get("limit"), "limit", 1, 500, 100)
    return _resp({"ok": True, "rejections": await asyncio.to_thread(safety.rejections, None,
                                                                    limit)})


def create_app() -> web.Application:
    # Тело запроса — не больше 64 КБ (билеты и вход — маленькие JSON).
    app = web.Application(middlewares=[metrics_middleware, security_middleware, source_policy_middleware],
                          client_max_size=64 * 1024)
    app["csp_widget"] = lambda: bool(BOT_USERNAME)  # eval для Login Widget — только если он включён
    app.router.add_get("/", index)
    app.router.add_get("/tg", tg_index)
    app.router.add_get("/app/{path:.+}", platform_file)
    app.router.add_get("/healthz", healthz)
    app.router.add_get("/api/config", api_config)
    app.router.add_get("/api/best", api_best)
    app.router.add_get("/api/ta", api_ta)
    app.router.add_get("/api/market", api_market)
    app.router.add_get("/api/market_index", api_market_index)
    app.router.add_get("/api/scan", api_scan)
    app.router.add_get("/api/brief", api_brief)
    app.router.add_get("/api/news", api_news)
    app.router.add_get("/api/timemachine", api_timemachine)
    app.router.add_get("/api/whales", api_whales)
    app.router.add_get("/api/journal/{user_id}", api_journal)
    app.router.add_get("/api/paper/{user_id}", api_paper)
    app.router.add_post("/api/paper/{user_id}/open", api_paper_open)
    app.router.add_get("/api/entry", api_entry)
    app.router.add_get("/api/exit", api_exit)
    app.router.add_get("/api/budget", api_budget)
    app.router.add_get("/api/skeptic", api_skeptic)
    app.router.add_get("/api/risk", api_risk)
    app.router.add_get("/api/alerts/{user_id}", api_alerts)
    app.router.add_get("/api/klines", api_klines)
    # Авторизация и личные данные (только по серверной сессии).
    app.router.add_post("/api/auth/webapp", api_auth_webapp)
    app.router.add_post("/api/auth/telegram", api_auth_telegram)
    app.router.add_post("/api/auth/logout", api_auth_logout)
    from miniapp import owner_auth
    owner_auth.setup(app)              # вход владельца по passkey, коды восстановления, веб-killswitch
    app.router.add_get("/api/me", api_me)
    app.router.add_get("/api/me/paper", api_me_paper)
    app.router.add_post("/api/me/paper/open", api_me_paper_open)
    app.router.add_get("/api/me/journal", api_me_journal)
    app.router.add_get("/api/me/alerts", api_me_alerts)
    app.router.add_get("/api/me/rejections", api_me_rejections)
    # Владелец/админ (основа без админ-панели).
    app.router.add_post("/api/csp-report", api_csp_report)
    app.router.add_get("/api/admin/health", api_admin_health)
    app.router.add_get("/api/admin/metrics", api_admin_metrics)
    app.router.add_get("/api/admin/limits", api_admin_limits)
    app.router.add_get("/api/admin/audit", api_admin_audit)
    app.router.add_get("/api/admin/rejections", api_admin_rejections)
    from miniapp import lab_api              # Strategy Laboratory (Phase 04.1): только владелец
    lab_api.setup(app)
    if os.environ.get("CORP_API_ENABLED", "").strip() == "1":   # Phase 07: по умолчанию выключено
        from corp import api as corp_api
        corp_api.setup(app)
        from corp import static3d          # 3D Headquarters под /3d/ (включается только при CP_3D_DIR; тот же origin и cookie)
        static3d.setup(app)
    # Статика: локально поставленные библиотеки (TradingView Lightweight Charts).
    _vendor = _INDEX.parent / "vendor"
    if _vendor.is_dir():
        app.router.add_static("/vendor/", path=str(_vendor), name="vendor")
    app.on_startup.append(_on_startup)
    app.on_cleanup.append(_on_cleanup)
    return app


async def start_miniapp(host: str = HOST, port: int = PORT) -> web.AppRunner:
    """Запустить сервер дашборда, вернуть runner (для остановки)."""
    runner = web.AppRunner(create_app())
    await runner.setup()
    site = web.TCPSite(runner, host, port)
    await site.start()
    return runner
