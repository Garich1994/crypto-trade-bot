"""HTTP API простого терминала — только владелец (личный режим), без кэширования в браузере.

Две площадки (параметр `venue`, по умолчанию gemini): `gemini` — виртуальный счёт (симулятор private_paper, цены и
комиссия Gemini, реальных заявок нет); `alpaca` — paper-счёт Alpaca (настоящие заявки ТОЛЬКО на paper-api, деньги
демонстрационные; signal_desk.alpaca_venue). «Рынок» и «Анализ» принимают ещё `kraken` — монеты обхода виртуальных
фьючерсов (Топ-N Kraken, только чтение; signal_desk.kraken_api).

GET  /api/owner/terminal/overview          все монеты: цена, изменение за сутки, тренд и сценарии 1H/4H/1D, ликвидность
GET  /api/owner/terminal/chart?symbol&tf    свечи и анализ одной монеты (1H/4H/1D; 5M/15M — только просмотр: Gemini —
                                           BTC, ETH, SOL, XRP, DOGE; Alpaca — BTC, ETH, SOL, XRP)
GET  /api/owner/terminal/agents             решения агентов по монетам: график, сценарий, риск, новости, итог
GET  /api/owner/terminal/demo               демосчёт: баланс, позиции, сделки до и после комиссий, точность сценариев
GET  /api/owner/terminal/settings           настройки демоторговли
POST /api/owner/terminal/settings {..}      изменить настройки (лимиты — только в пределах утверждённых)
POST /api/owner/terminal/open {symbol, usd, stop, take}   открыть демопозицию вручную (LONG, по рынку)
POST /api/owner/terminal/close {position_id}              закрыть демопозицию по рынку
Реальных денег нет: Gemini — виртуальные сделки симулятора (контур `signals`), Alpaca — paper-счёт.
"""
from __future__ import annotations

import asyncio
import logging
import math
import time

from aiohttp import web

from market_data import source_policy
from miniapp.security import ApiError, audit, client_ip, json_resp
from signal_desk import alpaca_venue as AV
from signal_desk import data, engine, overlay, scanner, strategies, tfview, trend_r4, universe
from signal_desk import futures_auto as FA_AUTO
from signal_desk import ta_core
from signal_desk.api import NO_STORE, _adapter, _owner
from signal_desk.store import Journal

log = logging.getLogger(__name__)

CHART_TFS = ("5m", "15m", "1h", "4h", "1d")
#: 5M и 15M загружаются для графика по требованию; разбор 15M для автоторговли — отдельно (signal_desk.fast_scan)
INTRADAY = ("5m", "15m")
INTRADAY_NOTE = " · 5M и 15M этой площадки — только просмотр; агенты торгуют виртуальными фьючерсами по данным Kraken"
INTRADAY_BARS = 400                                     # глубина свечей 5M/15M Alpaca для графика и разметки
INTRADAY_CACHE_MS = {"5m": 60_000, "15m": 120_000}
_INTRADAY: dict = {}
STATUS_TEXT = {"LONG SETUP": "LONG", "SHORT SETUP": "SHORT (только наблюдение)", "BLOCKED BY COSTS":
               "не окупает комиссию", "BLOCKED BY RISK": "риск вне правил", "WAIT": "ждать", "NO DATA": "нет данных"}
NEWS_TEXT = ("Новости по монетам: источник не подключён — права CoinDesk и Cointelegraph не подтверждены (Source "
             "Policy), решение владельца. В решениях новости не учитываются.")


VENUES = ("gemini", "alpaca")


def _venue(raw, extra: tuple = ()) -> str:
    v = str(raw or "gemini").lower()
    if v not in VENUES + extra:
        raise ApiError(400, "площадка: " + " или ".join(VENUES + extra), "bad_request")
    return v


async def _kraken(fn) -> web.Response:
    """Экран монет обхода Kraken (signal_desk.kraken_api): чтение журнала и загрузка свечей — вне цикла событий."""
    def work() -> dict:
        j = Journal()
        try:
            return fn(j)
        finally:
            j.close()
    return json_resp({"ok": True, **await asyncio.to_thread(work)}, headers=NO_STORE)


async def _kraken_chart(request: web.Request, uid: int) -> web.Response:
    from signal_desk import kraken_api, kraken_universe
    sym, tf = str(request.query.get("symbol") or "BTC/USD").upper(), request.query.get("tf", "4h")
    if tf not in kraken_api.CHART_TFS:
        raise ApiError(400, "таймфрейм: " + ", ".join(kraken_api.CHART_TFS), "bad_request")

    def work(j) -> dict:
        if sym not in kraken_universe.symbols(j):
            raise ApiError(400, "монеты нет в обходе Kraken", "bad_request")
        return kraken_api.chart(j, uid, sym, tf)
    try:
        return await _kraken(work)
    except ApiError:
        raise
    except Exception as e:                                            # noqa: BLE001 — источник недоступен
        log.warning("график Kraken %s %s не получен (%s): %s", sym, tf, type(e).__name__, str(e)[:200])
        raise ApiError(503, f"данные Kraken недоступны: {type(e).__name__}", "unavailable") from None


def venue_info() -> dict:
    """Площадки терминала для экрана: название, комиссия, готовность исполнения (без сетевых запросов)."""
    from brokers.alpaca import crypto as AC
    from economics.fees import ALPACA_CRYPTO, GEMINI
    return {"gemini": {"name": "Gemini", "kind": "виртуальный счёт (симулятор, реальных заявок нет)",
                       "taker_pct": round(GEMINI.base.taker * 100, 3), "coins": len(universe.SYMBOLS),
                       "configured": True, "text": "цены и стакан Gemini, комиссия Gemini, проскальзывание"},
            "alpaca": {"name": "Alpaca Paper", "kind": "paper-счёт Alpaca (демо-деньги, заявки только на paper-api)",
                       "taker_pct": round(ALPACA_CRYPTO.base.taker * 100, 3), "coins": len(AV.SYMBOLS),
                       "ready": len(AV.STORE.ready()), **AC.status(),
                       "fee_note": AC.FEE_NOTE, "exit_note": AV.EXIT_NOTE,
                       "fee_source": f"тариф Alpaca Crypto, проверен {ALPACA_CRYPTO.checked_on}: базовый уровень "
                                     f"{ALPACA_CRYPTO.base.maker * 100:.2f}% maker / {ALPACA_CRYPTO.base.taker * 100:.2f}% taker"}}


def _num(v, name: str) -> float:
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or v <= 0:
        raise ApiError(400, f"{name}: нужно положительное число", "bad_request")
    return float(v)


def _paper(request: web.Request):
    pilot = request.app.get("owner_autopilot")
    pf = getattr(pilot, "paper_factory", None)
    if pf is None:
        raise ApiError(503, "нет потока котировок Gemini — демосделки сейчас недоступны", "unavailable")
    pp = pf()
    return pp


def _b1h(now_ms: int) -> int:
    b = now_ms // engine.TF_MS["1h"] * engine.TF_MS["1h"]
    return b - engine.TF_MS["1h"] if now_ms - b < scanner.START_DELAY_MS else b


async def api_overview(request: web.Request) -> web.Response:
    uid = _owner(request)
    venue = _venue(request.query.get("venue"), ("kraken",))
    if venue == "kraken":
        from signal_desk import kraken_api
        return await _kraken(lambda j: {**kraken_api.overview(j, int(time.time() * 1000)), "venues": venue_info()})
    if venue == "alpaca":
        return await _alpaca_overview(uid)
    j = Journal()
    try:
        st, sett = j.coins(), scanner.settings(j)
        from signal_desk.desk import SignalDesk
        ax = SignalDesk(uid, journal=j).auto_exec()
    finally:
        j.close()
    from private_paper import PrivatePaper
    pp = PrivatePaper(market=None)
    try:
        led = pp.ledger(uid, scanner.BOOK)
    finally:
        pp.close()
    b1h = _b1h(int(time.time() * 1000))
    coins = [st[s] for s in universe.SYMBOLS if s in st]
    return json_resp({"ok": True, "coins": coins, "total": len(universe.SYMBOLS),
                      "scanned_this_hour": sum(1 for c in coins if c["bar_1h_ms"] >= b1h),
                      "demo": {"cash_usd": led["cash_usd"], "capital_usd": led["capital_usd"],
                               "realized_pnl_usd": led["realized_pnl_usd"], "today_usd": led["today_realized_usd"],
                               "fees_usd": led["fees_paid_usd"], "open": len(led["open_positions"])},
                      "auto_exec": ax, "cost_filter": sett["cost_filter"], "min_liq_usd": universe.MIN_LIQ_USD,
                      "venue": "gemini", "venues": venue_info(),
                      "source": "Gemini spot · личный режим владельца · только закрытые свечи"}, headers=NO_STORE)


async def _alpaca_overview(uid: int) -> web.Response:
    j = Journal()
    try:
        st, sett = j.coins(), scanner.settings(j)
        from signal_desk.desk import SignalDesk
        ax = SignalDesk(uid, journal=j).auto_exec()
        led = AV.ledger_summary(j, int(time.time() * 1000))
    finally:
        j.close()
    b1h = _b1h(int(time.time() * 1000))
    coins = [st[s] for s in AV.SYMBOLS if s in st]
    return json_resp({"ok": True, "coins": coins, "total": len(AV.SYMBOLS),
                      "scanned_this_hour": sum(1 for c in coins if c["bar_1h_ms"] >= b1h),
                      "demo": {"cash_usd": None, "realized_pnl_usd": led["realized_usd"], "today_usd": led["today_usd"],
                               "fees_usd": led["fees_usd"], "open": len(led["open"])},
                      "auto_exec": ax, "cost_filter": sett["cost_filter"], "min_liq_usd": universe.MIN_LIQ_USD,
                      "venue": "alpaca", "venues": venue_info(), "source": AV.SOURCE_TEXT}, headers=NO_STORE)


def chart_tfs(venue: str, sym: str) -> list[str]:
    """Таймфреймы графика монеты: 5M/15M — у основных монет (Gemini: BTC, ETH, SOL, XRP, DOGE; Alpaca: BTC, ETH,
    SOL, XRP), у остальных — 1H/4H/1D."""
    intraday = AV.base(sym) in MAIN_BASES if venue == "alpaca" else sym in data.ANALYSIS
    return [t for t in CHART_TFS if intraday or t not in INTRADAY]


async def api_chart(request: web.Request) -> web.Response:
    uid = _owner(request)
    venue = _venue(request.query.get("venue"), ("kraken",))
    if venue == "kraken":
        return await _kraken_chart(request, uid)
    if venue == "alpaca":
        return await _alpaca_chart(request, uid)
    try:
        sym = universe.symbol(request.query.get("symbol") or "BTC")
    except ValueError as exc:
        raise ApiError(400, str(exc), "bad_request") from None
    tf = request.query.get("tf", "4h")
    if tf not in chart_tfs("gemini", sym):
        raise ApiError(400, "таймфрейм: 1h, 4h, 1d (5m и 15m — только BTC, ETH, SOL, XRP, DOGE)", "bad_request")
    now = int(time.time() * 1000)
    with source_policy.owner_scope(uid):
        if tf in INTRADAY:                                   # 5M и 15M Gemini отдаёт для пяти монет анализа
            snap = await data.fetch(_adapter(), sym, now_ms=now, use_cache=True)
        else:
            snap = await data.fetch_wide(_adapter(), sym, now_ms=now, use_cache=True,
                                         with_quote=sym in universe.LIVE_SYMBOLS)
    rows = snap["rows"].get(tf, [])
    sp = snap.get("spread_bps")
    an = tfview.analyze(sym, tf, rows, now_ms=now, spread_bps=sp, spread_source="live" if sp is not None else
                        "assumption", tradable=sym in universe.LIVE_SYMBOLS)
    fr = engine.frame(rows[-400:])
    levels = engine.chart_levels(engine.summary(fr, tf)) if len(fr) and an["status"] != "NO DATA" else []
    from private_paper import PrivatePaper
    pp = PrivatePaper(market=None)
    try:
        pos = [p for p in pp.ledger(uid, scanner.BOOK)["open_positions"] if p["symbol"] == sym]
    finally:
        pp.close()
    j = Journal()
    try:
        past = j.setups(300, symbol=sym, tf=tf)
    finally:
        j.close()
    ta = overlay.build(rows, tf, setups=past, shown=overlay.SHOWN) if rows else {"ok": False, "reason": "нет свечей"}
    return json_resp({"ok": True, "symbol": sym, "base": universe.base(sym), "tf": tf, "rows": rows[-overlay.SHOWN:],
                      "summary": scanner.tf_summary(an), "levels": levels, "positions": pos, "ta": ta,
                      "quote": snap.get("quote"), "spread_bps": sp, "errors": snap.get("errors"),
                      "tfs": chart_tfs("gemini", sym),
                      "live": sym in universe.LIVE_SYMBOLS, "venue": "gemini",
                      "source": "Gemini spot · только закрытые свечи" + (" · 4H собрано из 1H" if tf == "4h" else "")
                      + (INTRADAY_NOTE if tf in INTRADAY else "")},
                     headers=NO_STORE)


def _futures_note(sym: str, traded=None) -> str:
    """«Рынок» показывает площадку Alpaca (paper-счёт); у монет фьючерсов — честная пометка, откуда их данные."""
    from signal_desk import futures as _F
    from signal_desk import kraken_public as KP
    if sym not in (_F.SYMBOLS if traded is None else traded):
        return ""
    return f" · сделки агентов на виртуальных фьючерсах по этой монете — по свечам и котировкам {KP.LABEL[KP.primary()]}"


def futures_source_text(fast: dict, venue: str = "alpaca") -> str:
    """Откуда данные: решения фьючерсов — разбор фьючерсного контура (Kraken, резерв Alpaca), карточки — обход
    площадки Alpaca (paper-счёт). Монеты, разобранные по резерву, перечислены."""
    from signal_desk import kraken_public as KP
    prim = KP.primary()
    fb = sorted({s.split("/")[0] for s, tfs in (fast or {}).items()
                 for st in tfs.values() if st.get("data_source") and st["data_source"] != prim})
    where = KP.LABEL[prim] + (f"; {KP.label('alpaca', prim)}: {', '.join(fb)}" if fb else "")
    if venue == "kraken":
        return f"Источник данных: свечи и котировки — {where}. Разбор — по закрытым свечам."
    return (f"Источник данных. Сделки агентов на виртуальных фьючерсах (статус под карточкой): свечи и "
            f"котировки — {where}. Уровни и сценарии карточек — обход площадки Alpaca (paper-счёт Alpaca).")


def _alpaca_data():
    from brokers.alpaca.crypto import CryptoData
    return CryptoData()


def _alpaca_prepare(uid: int, sym: str, now: int) -> dict:
    """Свечи монеты для графика: если история ещё не загружена обходом — загрузить сейчас; стакан — для спреда."""
    d, errors = _alpaca_data(), {}
    with source_policy.owner_scope(uid):
        if not AV.STORE.rows(sym, "1d"):
            AV.STORE.refresh(d, now, backfill=0)
        if not AV.STORE.is_ready(sym):
            AV.STORE.backfill(d, sym, now)
        try:
            book = d.orderbooks([sym]).get(sym)
        except Exception as e:                                        # noqa: BLE001 — без стакана: спред — предположение
            book, errors["quote"] = None, f"{type(e).__name__}: {e}"[:200]
    return AV.snapshot_from(AV.STORE, sym, book, now, errors)


def _alpaca_intraday(uid: int, sym: str, tf: str, now: int) -> list:
    """Закрытые свечи 5M/15M Alpaca для графика (только просмотр): запрос по требованию, кэш в памяти процесса.
    В хранилище сканера не пишутся и в анализе 4H/1D не участвуют."""
    from brokers.alpaca import crypto as AC
    hit = _INTRADAY.get((sym, tf))
    if hit and now - hit[0] < INTRADAY_CACHE_MS[tf]:
        return hit[1]
    step = AC.TF[tf][1]
    with source_policy.owner_scope(uid):
        rows = _alpaca_data().bars([sym], tf, now - INTRADAY_BARS * step).get(sym, [])
    _INTRADAY[(sym, tf)] = (now, rows)
    return rows


async def _alpaca_chart(request: web.Request, uid: int) -> web.Response:
    from signal_desk import kraken_universe
    try:
        sym = AV.symbol(request.query.get("symbol") or "BTC")
    except ValueError as exc:
        raise ApiError(400, str(exc), "bad_request") from None
    tf = request.query.get("tf", "4h")
    if tf not in chart_tfs("alpaca", sym):
        raise ApiError(400, "таймфрейм Alpaca: 1h, 4h, 1d (5m и 15m — только BTC, ETH, SOL, XRP)", "bad_request")
    now = int(time.time() * 1000)
    try:
        snap = await asyncio.to_thread(_alpaca_prepare, uid, sym, now)
    except Exception as e:                                            # noqa: BLE001 — площадка недоступна
        raise ApiError(503, f"данные Alpaca недоступны: {type(e).__name__}", "unavailable") from None
    rows, sp = snap["rows"].get(tf, []), snap.get("spread_bps")
    if tf in INTRADAY:
        try:
            rows = await asyncio.to_thread(_alpaca_intraday, uid, sym, tf, now)
        except Exception as e:                                        # noqa: BLE001 — свечи 5M/15M недоступны
            log.warning("свечи Alpaca %s %s не получены (%s): %s", sym, tf, type(e).__name__, str(e)[:200])
            raise ApiError(503, f"свечи Alpaca {tf.upper()} недоступны: {type(e).__name__}", "unavailable") from None
    an = AV.analyze_tf(sym, tf, rows, now, sp)
    fr = engine.frame(rows[-400:])
    levels = engine.chart_levels(engine.summary(fr, tf)) if len(fr) and an["status"] != "NO DATA" else []
    j = Journal()
    try:
        pos = [{"position_id": p["position_id"], "symbol": sym, "entry_price": p["entry_price"],
                "stop_price": p["stop"] or None, "take_price": p["take"] or None, "qty": p["qty"], "status": p["status"]}
               for p in j.apos_list(AV.ACTIVE) if p["symbol"] == sym]
        past = j.setups(300, symbol=sym, tf=tf)
        traded = kraken_universe.symbols(j)
    finally:
        j.close()
    ta = overlay.build(rows, tf, setups=past, shown=overlay.SHOWN) if rows else {"ok": False, "reason": "нет свечей"}
    return json_resp({"ok": True, "symbol": sym, "base": AV.base(sym), "tf": tf, "rows": rows[-overlay.SHOWN:],
                      "summary": scanner.tf_summary(an), "levels": levels, "positions": pos, "ta": ta,
                      "quote": snap.get("quote"), "spread_bps": sp, "errors": snap.get("errors"),
                      "tfs": chart_tfs("alpaca", sym), "live": True, "venue": "alpaca",
                      "source": AV.SOURCE_TEXT + (" · 4H — свечи Alpaca 4Hour" if tf == "4h" else "")
                      + (INTRADAY_NOTE if tf in INTRADAY else "") + _futures_note(sym, traded)},
                     headers=NO_STORE)


def _money(v) -> str:
    return f"${v:,.0f}" if v is not None else "—"


#: агенты: по умолчанию — основные монеты и только активные решения (LONG и «не окупает комиссию»)
AGENT_SCOPES = ("main", "all")
AGENT_STATUSES = ("active", "all")
MAIN_BASES = ("BTC", "ETH", "SOL", "XRP")
ACTIVE_KINDS = ("long", "futures", "cost")
KIND_ORDER = {"long": 0, "futures": 1, "cost": 2, "watch": 3, "wait": 4}


def _fin(x) -> float | None:
    """Конечное число или None (нет значения, строка, NaN, бесконечность)."""
    if isinstance(x, bool):
        return None
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def fmt_price(x) -> str:
    """Цена обычной десятичной записью без экспоненты, до 8 значащих цифр: 4e-06 → 0.000004, 2400.5 → 2400.5."""
    v = _fin(x)
    if v is None:
        return "—"
    if v == 0:
        return "0"
    r = float(f"{v:.8g}")
    exp = math.floor(math.log10(abs(r)))
    if exp >= 7:                                            # крупные числа: без хвоста двоичной записи
        step = 10 ** (exp - 7)
        return str(int(round(r / step)) * step)
    s = f"{r:.{7 - exp}f}"
    return s.rstrip("0").rstrip(".") if "." in s else s


def _main_symbols(venue: str) -> frozenset:
    """Основные монеты площадки (BTC, ETH, SOL, XRP): пересечение с её списком монет."""
    if venue == "alpaca":
        return frozenset(s for s in AV.SYMBOLS if AV.base(s) in MAIN_BASES)
    return frozenset(s for s in universe.SYMBOLS if universe.base(s) in MAIN_BASES)


def _query_choice(request: web.Request, name: str, allowed: tuple, default: str) -> str:
    v = str(request.query.get(name) or default).lower()
    if v not in allowed:
        raise ApiError(400, f"{name}: " + " или ".join(allowed), "bad_request")
    return v


def _select_cards(cards: list, syms: tuple, main: frozenset, scope: str, status: str) -> tuple:
    """Карточки по фильтрам (монеты main/all, решения active/all) и число скрытых; порядок: LONG, комиссия, наблюдение, ждать."""
    rank = {s: i for i, s in enumerate(syms)}
    kept = [c for c in cards if (scope == "all" or c["symbol"] in main) and (status == "all" or c["kind"] in ACTIVE_KINDS)]
    kept.sort(key=lambda c: (KIND_ORDER[c["kind"]], rank.get(c["symbol"], len(rank))))
    return kept, len(cards) - len(kept)


def _level_ok(price, entry: float, direction: str, role: str) -> bool:
    """Стоп и цель: положительные и по нужную сторону от входа (LONG: стоп ниже, цель выше; SHORT — наоборот)."""
    p = _fin(price)
    if p is None or p <= 0:
        return False
    above = (role == "take") == (direction == "long")
    return p > entry if above else p < entry


def _quality(s: dict | None, ok: bool) -> str:
    """R:R до издержек и после — из расчёта сценария; без корректных уровней или R:R — «—»."""
    rr = _fin((s or {}).get("rr"))
    rr_net = _fin((s or {}).get("rr_net"))
    if not ok or rr is None:
        return "—"
    if rr_net is None:
        return f"R:R {rr:.2f} до издержек"
    return f"R:R {rr:.2f} до издержек, {rr_net:.2f} после"


def agent_card(c: dict, sett: dict, auto: bool, venue: str = "Gemini", fut: dict | None = None,
               futures: dict | None = None) -> dict:
    """Карточка монеты: направление, вход, стоп, цель, качество и одна фраза-причина (правила и расчёты, без языковой модели).

    Стоп или цель ≤ 0 либо не с той стороны от входа — показываются как «—», такой сценарий не активен.
    `futures` — состояние автоторговли виртуальными фьючерсами по монете (futures_auto.board): при включённой
    автоторговле SHORT-карточка показывает его вместо «на споте не исполняется».
    """
    fstat = futures if futures and futures.get("state") else None
    fut_on = fstat is not None and fstat["state"] not in ("off", "none")   # «none» — у фьючерсов сценария нет
    t4, t1d, t1h = (c["tfs"].get(k) or {} for k in ("4h", "1d", "1h"))
    pats = sorted({p for t in (t1h, t4, t1d) for p in t.get("patterns") or []})
    chart = (f"4H {t4.get('trend') or 'нет данных'}, 1D {t1d.get('trend') or 'нет данных'}"
             + (f", {', '.join(pats[:2])}" if pats else ""))
    best = None
    for tf in ("4h", "1d", "1h"):
        s = (c["tfs"].get(tf) or {}).get("scenario")
        if s and (best is None or (s["status"] == "LONG SETUP" and best[1]["status"] != "LONG SETUP")):
            best = (tf, s)
    tf, s = best or (None, None)
    direction, entry, stop, take = "—", None, None, None
    entry_ok = stop_ok = take_ok = True
    if s:
        direction = s["direction"].upper()
        e = _fin(s.get("entry"))
        entry_ok = e is not None and e > 0
        if entry_ok:
            stop_ok = _level_ok(s.get("stop"), e, s["direction"], "stop")
            take_ok = _level_ok(s.get("take"), e, s["direction"], "take")
            entry = fmt_price(e)
            stop = fmt_price(s["stop"]) if stop_ok else None
            take = fmt_price(s["take"]) if take_ok else None
        else:
            stop_ok = take_ok = False
    ok = entry_ok and stop_ok and take_ok
    entry_mode = "рынок" if entry is not None else "—"    # вход по рынку: исполнение на открытии следующей свечи
    liq = _money(c.get("liq_usd"))
    cost = _fin(t4.get("costs_round_trip_pct"))
    if c.get("thin"):
        risk = f"тонкий рынок, оборот {liq}/сутки, сделок нет"
    else:
        risk = f"оборот {liq}/сутки" + (f", издержки {cost:.2f}% за круг" if cost is not None else "")
    if s is None:
        kind, final, reason = "wait", "ждать", "условия стратегий не выполнены на закрытых свечах"
    elif not ok:
        bad = "Вход" if not entry_ok else "Стоп" if not stop_ok else "Цель"
        kind, final = "wait", "ждать"
        reason = f"{bad} сценария не годится: ≤ 0 или не с той стороны от входа, сценарий не учитывается"
    elif s["direction"] == "long" and s["status"] in ("LONG SETUP", "BLOCKED BY COSTS"):
        acted = [d for d in c.get("demo") or [] if d.get("tf") == tf]
        if acted and acted[0]["status"] == "opened":
            kind, final, reason = "long", "LONG — демопозиция открыта", "демопозиция открыта по правилу"
        elif s["status"] == "BLOCKED BY COSTS" and sett["cost_filter"] == "gemini":
            kind, final = "cost", f"не окупает комиссию {venue}"
            reason = "после издержек сделка не окупает комиссию, не открывается"
        elif acted:
            kind, final, reason = "long", "LONG по анализу", f"демосделка не открыта: {acted[0]['text']}"
        elif (s["strategy"], tf) not in scanner.DEMO_RULES:
            kind, final = "watch", f"LONG {tf.upper()} — наблюдение"
            reason = "правила демоторговли для этого сценария нет"
        else:
            kind = "long"
            final = "LONG — ждёт исполнения" if auto else "LONG — автоторговля выключена"
            reason = "правило демоторговли, автоторговля включена" if auto else "правило демоторговли, автоторговля выключена"
    elif s["direction"] == "short" and fut_on:
        kind, final = "futures", fstat["text"]
        reason = "SHORT исполняется автоторговлей в виртуальных фьючерсах (демо, заявки брокеру не отправляются)"
    elif s["direction"] == "short":
        kind, final, reason = "watch", "SHORT — только наблюдение", "на споте короткая позиция не исполняется"
    else:
        kind, final = "wait", "ждать"
        reason = "риск вне правил" if s["status"] == "BLOCKED BY RISK" else "условия стратегии не выполнены"
    lines = [{"agent": "График", "text": chart},
             {"agent": "Сценарий", "text": f"{s['title']} {tf.upper()} {direction}" if s else "нет сценария"},
             {"agent": "Риск", "text": risk},
             {"agent": "Новости", "text": "источник не подключён"}]
    ta4 = ta_core.short(t4.get("ta"))
    if ta4:
        lines.insert(1, {"agent": "Теханализ", "text": "4H: " + ta4})
    if fstat and kind != "futures":
        lines.append({"agent": "Фьючерсы", "text": fstat["text"]})
    lines.append({"agent": "Итог", "text": final})
    move = move_line = None
    if s and ok and fut:
        take_fut = FA_AUTO.target(e, s["stop"], s["direction"], fut["rr"])     # цель агента — по R:R настроек
        move = FA_AUTO.move_pct(e, s["stop"], take_fut, s["direction"], fut["leverage"], fut["profile"], fut["entry"])
        if move:
            move_line = _move_text(move)
    return {"symbol": c["symbol"], "base": c["base"], "price": c.get("price"), "chg24h_pct": c.get("chg24h_pct"),
            "kind": kind, "venue": c.get("venue") or "gemini", "tf": tf, "direction": direction, "entry_mode": entry_mode,
            "entry": entry, "stop": stop, "take": take, "quality": _quality(s, ok), "reason": reason, "lines": lines,
            "updated_at_ms": c.get("updated_at_ms"), "move": move, "move_text": move_line, "futures": fstat}


def live_status(c: dict) -> dict:
    """«Живой статус анализа» монеты из последнего разбора (без запросов к бирже): цена, тренд 4H, ближайший уровень
    4H и расстояние до него, вход текущего сценария 4H/1D и расстояние до него, время разбора."""
    tfs = c.get("tfs") or {}
    t4 = tfs.get("4h") or {}
    price = _fin(c.get("price"))
    has_price = price is not None and price > 0
    level = None
    if has_price:
        near = [("support", _fin(x)) for x in t4.get("supports") or []]
        near += [("resistance", _fin(x)) for x in t4.get("resistances") or []]
        near = [(k, p) for k, p in near if p is not None and p > 0]
        if near:
            k, p = min(near, key=lambda kp: abs(kp[1] - price))
            level = {"kind": k, "price": p, "dist_pct": round((p - price) / price * 100, 2)}
    sc = None
    for tf in ("4h", "1d"):
        s = (tfs.get(tf) or {}).get("scenario")
        e = _fin((s or {}).get("entry"))
        if s and e is not None and e > 0 and has_price:
            sc = {"direction": str(s.get("direction") or "").upper(), "tf": tf, "title": s.get("title"),
                  "status": s.get("status"), "entry": e, "dist_pct": round((e - price) / price * 100, 2)}
            break
    return {"symbol": c.get("symbol"), "base": c.get("base"), "price": price, "chg24h_pct": c.get("chg24h_pct"),
            "trend": t4.get("trend"), "level": level, "scenario": sc, "updated_at_ms": c.get("updated_at_ms")}


def _sgn(x: float) -> str:
    """Процент с десятичной запятой и знаком: +2,18 / −1,09."""
    return f"{x:+.2f}".replace(".", ",").replace("-", "−")


def _move_text(m: dict) -> str:
    """«Цель: +1,78% (+8,90% при 5x) · Стоп: −1,59% (−7,95% при 5x) · после комиссий профиля …»"""
    lev = m["leverage"]
    tail = f" при {lev}x" if lev > 1 else ""
    prof = "Alpaca" if m["profile"] == "alpaca" else "виртуальный"
    body = (f"Цель: {_sgn(m['target_pct'])}% ({_sgn(m['target_lev_pct'])}%{tail})"
            f" · Стоп: {_sgn(m['stop_pct'])}% ({_sgn(m['stop_lev_pct'])}%{tail})")
    return body + f" · после комиссий профиля «{prof}»"


async def api_agents(request: web.Request) -> web.Response:
    uid = _owner(request)
    venue = _venue(request.query.get("venue"), ("kraken",))
    scope = _query_choice(request, "scope", AGENT_SCOPES, "main")
    status = _query_choice(request, "status", AGENT_STATUSES, "active")
    if venue == "kraken":
        from signal_desk import kraken_api
        return await _kraken(lambda j: kraken_api.agents(j, scope, status, int(time.time() * 1000)))
    syms, name = (AV.SYMBOLS, AV.NAME) if venue == "alpaca" else (universe.SYMBOLS, "Gemini")
    j = Journal()
    try:
        st, sett = j.coins(), scanner.settings(j)
        from signal_desk.desk import SignalDesk
        auto = SignalDesk(uid, journal=j).auto_exec()["enabled"]
    finally:
        j.close()
    from signal_desk import futures as _F
    from signal_desk import futures_auto as FA_AUTO
    fut = None
    board: dict = {}
    j2 = Journal()
    try:
        cfg = FA_AUTO.settings(j2)
        fut = {"leverage": cfg["leverage"], "entry": cfg["entry"], "rr": cfg["rr"],
               "profile": _F.FuturesSim(j2).settings()["profile"]}
        try:
            board = FA_AUTO.board(j2, FA_AUTO.coins_state(j2))
        except Exception:                                  # noqa: BLE001 — экран работает и без статуса фьючерсов
            log.exception("Агенты: статус автоторговли фьючерсами не получен")
        fast = j2.fast_states()
    finally:
        j2.close()
    by_base = {AV.base(s): b for s, b in board.items()}
    cards = [agent_card(st[s], sett, auto, name, fut, by_base.get(st[s].get("base"))) for s in syms if s in st]
    main = _main_symbols(venue)
    shown, hidden = _select_cards(cards, syms, main, scope, status)
    rank = {b: i for i, b in enumerate(MAIN_BASES)}
    live = sorted((live_status(st[s]) for s in syms if s in st and s in main),
                  key=lambda x: rank.get(x["base"], len(rank)))
    return json_resp({"ok": True, "cards": shown, "news": NEWS_TEXT, "venue": venue, "hidden_count": hidden,
                      "live": live, "futures_auto": bool(cfg["enabled"]), "futures_source": futures_source_text(fast),
                      "note": "Агенты — правила и расчёты (без языковой модели): анализ графика, сценарии стратегий, "
                              "риск и издержки. Решение о демосделке — по правилам docs/DEMO_FORWARD_PREREG.md."},
                     headers=NO_STORE)


def _trade(p: dict, link: dict | None) -> dict:
    qty, e, x = float(p["qty"]), float(p["entry_price"]), p.get("exit_price")
    stop = p.get("stop_price") or (link or {}).get("stop")
    gross = qty * (float(x) - e) if x is not None else None
    r = (float(x) - e) / (e - float(stop)) if x is not None and stop and e > float(stop) else None
    return {"position_id": p["position_id"], "symbol": p["symbol"], "base": p["symbol"][:-3],
            "strategy": p["strategy"], "version": p["version"], "manual": p["strategy"] == "manual",
            "tf": (link or {}).get("tf"), "qty": qty, "entry": e, "exit": x, "stop": stop,
            "take": p.get("take_price") or (link or {}).get("take"), "opened_at": p["opened_at"],
            "closed_at": p.get("closed_at"), "fees_usd": float(p.get("entry_fee") or 0) + float(p.get("exit_fee") or 0),
            "gross_usd": gross, "net_usd": p.get("pnl_usd"), "r_gross": r, "reason": p.get("reason"),
            "cost_filter": (link or {}).get("cost_filter")}


async def api_demo(request: web.Request) -> web.Response:
    uid = _owner(request)
    if _venue(request.query.get("venue")) == "alpaca":
        return await _alpaca_demo(uid)
    from private_paper import PrivatePaper
    j = Journal()
    try:
        links, attempts = j.demo_by_position(), j.demo_trades(limit=60, venue="gemini")
        acc = j.setup_stats_tf(venue="gemini")
        sett = scanner.settings(j)
        from signal_desk.desk import SignalDesk
        ax = SignalDesk(uid, journal=j).auto_exec()
    finally:
        j.close()
    ro = PrivatePaper(market=None)
    try:
        led = ro.ledger(uid, scanner.BOOK)
        with ro._db() as con:
            closed = [dict(r) for r in con.execute("SELECT * FROM positions WHERE book=? AND status='closed' "
                                                   "ORDER BY closed_at DESC LIMIT 200", (scanner.BOOK,))]
    finally:
        ro.close()
    marks, missing = {}, []
    pilot = request.app.get("owner_autopilot")
    if getattr(pilot, "paper_factory", None) is not None and led["open_positions"]:
        pp = pilot.paper_factory()
        try:
            with source_policy.owner_scope(uid):
                u = await pp._unrealized(uid, scanner.BOOK)
            marks = {p["position_id"]: p for p in u["positions"]}
            missing = u["missing"]
        except Exception:                                             # noqa: BLE001 — без оценки, но со счётом
            missing = [p["symbol"] for p in led["open_positions"]]
        finally:
            pp.close()
    open_ = []
    for p in led["open_positions"]:
        t = _trade(p, links.get(p["position_id"]))
        m = marks.get(p["position_id"])
        t.update(mark_bid=m["mark_bid"] if m else None, unrealized_usd=m["unrealized_usd"] if m else None)
        open_.append(t)
    trades = [_trade(p, links.get(p["position_id"])) for p in closed]
    n = len(trades)
    tot = {"trades": n, "wins": sum(1 for t in trades if (t["net_usd"] or 0) > 0),
           "wins_gross": sum(1 for t in trades if (t["gross_usd"] or 0) > 0),
           "gross_usd": round(sum(t["gross_usd"] or 0 for t in trades), 2),
           "net_usd": round(sum(t["net_usd"] or 0 for t in trades), 2),
           "fees_usd": round(sum(t["fees_usd"] for t in trades), 2)}
    by = {}
    for t in trades:
        k = ("вручную" if t["manual"] else t["strategy"]) + (f" {t['tf'].upper()}" if t["tf"] else "") + \
            (" · проверка анализа" if t["cost_filter"] == "analysis" else "")
        b = by.setdefault(k, {"name": k, "trades": 0, "wins_gross": 0, "gross_usd": 0.0, "net_usd": 0.0})
        b["trades"] += 1
        b["wins_gross"] += int((t["gross_usd"] or 0) > 0)
        b["gross_usd"] = round(b["gross_usd"] + (t["gross_usd"] or 0), 2)
        b["net_usd"] = round(b["net_usd"] + (t["net_usd"] or 0), 2)
    unreal = sum(t["unrealized_usd"] or 0 for t in open_ if t["unrealized_usd"] is not None)
    equity = led["cash_usd"] + sum(t["qty"] * t["mark_bid"] for t in open_ if t["mark_bid"]) + \
        sum(float(p["cost_usd"]) for p in led["open_positions"] if p["position_id"] not in marks)
    return json_resp({"ok": True, "account": {"capital_usd": led["capital_usd"], "cash_usd": led["cash_usd"],
                                              "equity_usd": round(equity, 2), "unrealized_usd": round(unreal, 2),
                                              "realized_usd": led["realized_pnl_usd"], "today_usd": led["today_realized_usd"],
                                              "max_drawdown_pct": led["max_drawdown_pct"], "unmarked": missing},
                      "open": open_, "closed": trades[:50], "totals": tot, "by_strategy": list(by.values()),
                      "accuracy": acc, "attempts": attempts, "auto_exec": ax, "settings": sett, "venue": "gemini",
                      "venues": venue_info(), "trend": await _trend_card(uid, "gemini", request),
                      "note": "Виртуальный счёт: цены и стакан Gemini, комиссия Gemini, проскальзывание. Реальных "
                              "заявок нет. «До комиссий» — качество анализа, «после» — результат счёта."},
                     headers=NO_STORE)


async def _trend_card(uid: int, venue: str, request: web.Request | None = None) -> dict:
    """Карточка проверки вперёд R4 для площадки: состояние, доходность за 28 дней, результат и сравнение с 50/50."""
    from signal_desk.desk import SignalDesk
    now = int(time.time() * 1000)
    j = Journal()
    try:
        ax = SignalDesk(uid, journal=j).auto_exec()["enabled"]
        if venue == "alpaca":
            leg = trend_r4.AlpacaLeg(uid, j, data=_alpaca_data())
            why = await asyncio.to_thread(leg.unavailable)
        else:
            pilot = request.app.get("owner_autopilot") if request is not None else None
            leg = trend_r4.GeminiLeg(uid, j, paper_factory=getattr(pilot, "paper_factory", None))
            why = leg.unavailable()
        held = [p for p in leg.positions() if p["status"] == "open"]
        need = j.r4_list(venue, limit=1) or held
        marks = {}
        if need:
            try:
                marks = await leg.marks(trend_r4.COINS)
            except Exception:                                         # noqa: BLE001 — без оценки по рынку
                marks = {}
        return trend_r4.card(leg, j, marks, now, auto_exec=ax, unavailable=why)
    except Exception as e:                                            # noqa: BLE001 — карточка не ломает экран
        return {"title": trend_r4.TITLE, "hypothesis": trend_r4.HYPOTHESIS, "venue": venue,
                "error": f"{type(e).__name__}: {e}"[:200]}
    finally:
        j.close()


def _atrade(p: dict, link: dict | None) -> dict:
    qty = float(p["qty"] or 0)
    e, x = p["entry_price"], p["exit_price"]
    fees = float(p["entry_fee"] or 0) + float(p["exit_fee"] or 0)
    r = ((float(x) - float(e)) / (float(e) - float(p["stop"])) if x is not None and e and float(e) > float(p["stop"])
         else None)
    return {"position_id": p["position_id"], "symbol": p["symbol"], "base": AV.base(p["symbol"]),
            "strategy": p["strategy"], "version": p["version"], "manual": p["strategy"] == "manual", "tf": p["tf"],
            "qty": qty, "entry": e, "exit": x, "stop": p["stop"] or None, "take": p["take"] or None,
            "opened_at": p["opened_at_ms"],
            "closed_at": p["closed_at_ms"], "fees_usd": round(fees, 4), "gross_usd": p["gross_usd"],
            "net_usd": p["net_usd"], "r_gross": r, "reason": p.get("exit_reason") or p.get("reason"),
            "status": p["status"], "detail": p["detail"], "fee_source": p["fee_source"],
            "cost_filter": (link or {}).get("cost_filter")}


def _alpaca_account(uid: int) -> tuple[dict | None, str | None]:
    j = Journal()
    try:
        ex = AV.executor(j)
        if ex is None:
            from brokers.alpaca import crypto as AC
            return None, AC.status()["text"]
        with source_policy.owner_scope(uid):
            return ex.account(), None
    except Exception as e:                                            # noqa: BLE001 — счёт недоступен, журнал есть
        return None, f"счёт Alpaca недоступен: {type(e).__name__}"
    finally:
        j.close()


async def _alpaca_demo(uid: int) -> web.Response:
    now = int(time.time() * 1000)
    j = Journal()
    try:
        led = AV.ledger_summary(j, now)
        links, attempts = j.demo_by_position(), j.demo_trades(limit=60, venue="alpaca")
        acc, sett = j.setup_stats_tf(venue="alpaca"), scanner.settings(j)
        from signal_desk.desk import SignalDesk
        ax = SignalDesk(uid, journal=j).auto_exec()
    finally:
        j.close()
    account, acc_err = await asyncio.to_thread(_alpaca_account, uid)
    books, missing = {}, []
    held = [p for p in led["open"] if p["status"] == "open"]
    if held:
        try:
            with source_policy.owner_scope(uid):
                books = await asyncio.to_thread(_alpaca_data().orderbooks, sorted({p["symbol"] for p in held}))
        except Exception:                                             # noqa: BLE001 — без оценки по рынку
            books = {}
    fee = AV.fee_taker()
    open_ = []
    for p in led["open"]:
        t = _atrade(p, links.get(p["position_id"]))
        b = books.get(p["symbol"])
        if b and p["status"] == "open" and p["qty"]:
            q = float(p["qty"])
            t.update(mark_bid=b["bid"], unrealized_usd=round(q * (b["bid"] - float(p["entry_price"]))
                                                             - float(p["entry_fee"] or 0) - q * b["bid"] * fee, 2))
        else:
            t.update(mark_bid=None, unrealized_usd=None)
            if p["status"] == "open":
                missing.append(AV.base(p["symbol"]))
        open_.append(t)
    trades = [_atrade(p, links.get(p["position_id"])) for p in led["closed"]]
    tot = {"trades": len(trades), "wins": sum(1 for t in trades if (t["net_usd"] or 0) > 0),
           "wins_gross": sum(1 for t in trades if (t["gross_usd"] or 0) > 0), "gross_usd": led["gross_usd"],
           "net_usd": led["realized_usd"], "fees_usd": led["fees_usd"]}
    by = {}
    for t in trades:
        k = ("вручную" if t["manual"] else t["strategy"]) + (f" {t['tf'].upper()}" if t["tf"] else "") + \
            (" · проверка анализа" if t["cost_filter"] == "analysis" else "")
        b = by.setdefault(k, {"name": k, "trades": 0, "wins_gross": 0, "gross_usd": 0.0, "net_usd": 0.0})
        b["trades"] += 1
        b["wins_gross"] += int((t["gross_usd"] or 0) > 0)
        b["gross_usd"] = round(b["gross_usd"] + (t["gross_usd"] or 0), 2)
        b["net_usd"] = round(b["net_usd"] + (t["net_usd"] or 0), 2)
    unreal = sum(t["unrealized_usd"] for t in open_ if t["unrealized_usd"] is not None)
    return json_resp({"ok": True, "venue": "alpaca", "venues": venue_info(),
                      "account": {"broker": account, "broker_error": acc_err, "unrealized_usd": round(unreal, 2),
                                  "realized_usd": led["realized_usd"], "today_usd": led["today_usd"],
                                  "unmarked": missing},
                      "open": open_, "closed": trades[:50], "totals": tot, "by_strategy": list(by.values()),
                      "accuracy": acc, "attempts": attempts, "auto_exec": ax, "settings": sett,
                      "trend": await _trend_card(uid, "alpaca"),
                      "note": "Paper-счёт Alpaca: заявки настоящие, деньги демонстрационные. " + AV.EXIT_NOTE + ". "
                              + "Демо Alpaca не моделирует влияние на рынок и размер заявки. «До комиссий» — качество "
                                "анализа, «после» — результат счёта."}, headers=NO_STORE)


async def api_settings(request: web.Request) -> web.Response:
    uid = _owner(request)
    j = Journal()
    try:
        sett = scanner.settings(j)
        from signal_desk.desk import SignalDesk
        sett["auto_exec"] = SignalDesk(uid, journal=j).auto_exec()
    finally:
        j.close()
    sett["venues"] = venue_info()
    return json_resp({"ok": True, "settings": sett}, headers=NO_STORE)


async def api_settings_set(request: web.Request) -> web.Response:
    uid = _owner(request, "corp.manage")
    body = await request.json() if request.can_read_body else {}
    if not isinstance(body, dict):
        raise ApiError(400, "нужен объект настроек", "bad_request")
    j = Journal()
    try:
        sett = scanner.set_settings(j, body, f"web:{uid}")
    except ValueError as exc:
        raise ApiError(400, str(exc), "bad_request") from None
    finally:
        j.close()
    audit("owner.terminal_settings", actor_id=uid, channel="web", target="signals",
          result=",".join(sorted(body))[:120], ip=client_ip(request))
    return json_resp({"ok": True, "settings": sett}, headers=NO_STORE)


async def api_open(request: web.Request) -> web.Response:
    uid = _owner(request, "corp.manage")
    body = await request.json() if request.can_read_body else {}
    if _venue((body or {}).get("venue")) == "alpaca":
        return await _alpaca_open(request, uid, body)
    try:
        sym = universe.symbol((body or {}).get("symbol"))
    except ValueError as exc:
        raise ApiError(400, str(exc), "bad_request") from None
    if sym not in universe.LIVE_SYMBOLS:
        raise ApiError(400, "демосделки — только по монетам с потоком котировок: " + ", ".join(universe.LIVE),
                       "bad_request")
    usd, stop, take = (_num((body or {}).get(k), k) for k in ("usd", "stop", "take"))
    if not stop < take:
        raise ApiError(400, "LONG: стоп ниже цели", "bad_request")
    j = Journal()
    try:
        lim = scanner.book_limits(j)
    finally:
        j.close()
    if usd < scanner.MIN_USD or usd > lim.max_position_usd:
        raise ApiError(400, f"сумма: от ${scanner.MIN_USD:g} до ${lim.max_position_usd:g}", "bad_request")
    check: dict = {}

    def accept(fill: dict) -> None:
        from private_paper import PaperError
        avg = float(fill["avg_price"])
        rr = (take - avg) / (avg - stop) if avg > stop else 0.0
        check.update(fill=avg, rr=round(rr, 2))
        if rr < engine.min_rr():
            raise PaperError("BLOCKED_BY_RISK", f"по цене исполнения {fmt_price(avg)} R:R {rr:.2f} ниже {engine.min_rr():.1f}")

    pp = _paper(request)
    pp.limits = lim
    try:
        with source_policy.owner_scope(uid):
            r = await pp.open(uid, book=scanner.BOOK, strategy="manual", version="owner", symbol=sym, usd=usd,
                              reason="открыта владельцем вручную", stop_price=stop, take_price=take, accept=accept)
    except Exception as e:                                            # noqa: BLE001 — причина отказа — владельцу
        audit("owner.terminal_open", actor_id=uid, channel="web", target=sym, result="rejected", ip=client_ip(request))
        raise ApiError(409, f"не открыто: {e}"[:300], getattr(e, "code", "rejected")) from None
    finally:
        pp.close()
    audit("owner.terminal_open", actor_id=uid, channel="web", target=sym, result="opened", ip=client_ip(request))
    return json_resp({"ok": True, "position_id": r["position_id"], "fill": r["fill"], "rr": check.get("rr")},
                     headers=NO_STORE)


async def api_close(request: web.Request) -> web.Response:
    uid = _owner(request, "corp.manage")
    body = await request.json() if request.can_read_body else {}
    pid = str((body or {}).get("position_id") or "")
    if _venue((body or {}).get("venue")) == "alpaca" or pid.startswith("ap_"):
        try:
            r = await asyncio.to_thread(_alpaca_close_sync, uid, pid)
        except ApiError:
            raise
        except Exception as e:                                        # noqa: BLE001
            raise ApiError(409, f"не закрыто: {e}"[:300], getattr(e, "code", "rejected")) from None
        audit("owner.terminal_close", actor_id=uid, channel="web", target=r["symbol"], result=r["status"],
              ip=client_ip(request))
        return json_resp({"ok": True, "venue": "alpaca", "status": r["status"], "pnl_usd": r.get("net_usd"),
                          "partial": r["status"] != "closed", "fill": {"qty": r.get("qty"), "avg_price": r.get("price")}},
                         headers=NO_STORE)
    from private_paper import PrivatePaper
    ro = PrivatePaper(market=None)
    try:
        p = ro.get_position(pid)
    finally:
        ro.close()
    if p is None or p["book"] not in (scanner.BOOK, trend_r4.BOOK) or p["status"] != "open":
        raise ApiError(404, "открытой демопозиции с таким id нет", "not_found")
    pp = _paper(request)
    try:
        with source_policy.owner_scope(uid):
            r = await pp.close_position(uid, pid, "закрыта владельцем вручную")
    except Exception as e:                                            # noqa: BLE001
        raise ApiError(409, f"не закрыто: {e}"[:300], getattr(e, "code", "rejected")) from None
    finally:
        pp.close()
    if not r["partial"]:
        j = Journal()
        try:
            link = j.demo_by_position().get(pid)
            if link:
                j.demo_set(link["setup_id"], "closed", "закрыта владельцем вручную", closed=True)
        finally:
            j.close()
    audit("owner.terminal_close", actor_id=uid, channel="web", target=p["symbol"], result="closed",
          ip=client_ip(request))
    return json_resp({"ok": True, "pnl_usd": r["pnl_usd"], "partial": r["partial"], "fill": r["fill"]},
                     headers=NO_STORE)


def _alpaca_open_sync(uid: int, sym: str, usd: float, stop: float, take: float) -> dict:
    import hashlib
    j = Journal()
    try:
        term = AV.AlpacaTerminal(uid, journal=j)
        if term.executor() is None:
            raise ApiError(503, "Alpaca Paper " + term.can_execute(), "unavailable")
        st = scanner.settings(j)
        if any(p["symbol"] == sym for p in term._open_positions()):
            raise ApiError(409, "по монете уже есть открытая демопозиция Alpaca", "duplicate")
        why = term.limits_reason(st, usd)
        if why:
            raise ApiError(409, f"не открыто: {why}", "limits")
        with source_policy.owner_scope(uid):
            term._books = term.data.orderbooks([sym])
        why, book = term.book_reason(sym)
        if why:
            raise ApiError(409, f"не открыто: {why}", "quote")
        ask = float(book["ask"])
        rr = (take - ask) / (ask - stop) if ask > stop else 0.0
        if rr < engine.min_rr():
            raise ApiError(409, f"не открыто: по текущей цене {fmt_price(ask)} R:R {rr:.2f} ниже {engine.min_rr():.1f}",
                           "BLOCKED_BY_RISK")
        pid = "ap_man_" + hashlib.sha256(f"{uid}:{sym}:{time.time_ns()}".encode()).hexdigest()[:20]
        with source_policy.owner_scope(uid):
            r = term.executor().open(position_id=pid, symbol=sym, usd=usd, stop=stop, take=take, strategy="manual",
                                     version="owner", reason="открыта владельцем вручную")
        return {**r, "rr": round(rr, 2)}
    finally:
        j.close()


async def _alpaca_open(request: web.Request, uid: int, body: dict) -> web.Response:
    try:
        sym = AV.symbol((body or {}).get("symbol"))
    except ValueError as exc:
        raise ApiError(400, str(exc), "bad_request") from None
    usd, stop, take = (_num((body or {}).get(k), k) for k in ("usd", "stop", "take"))
    if not stop < take:
        raise ApiError(400, "LONG: стоп ниже цели", "bad_request")
    j = Journal()
    try:
        lim = scanner.book_limits(j)
    finally:
        j.close()
    if usd < scanner.MIN_USD or usd > lim.max_position_usd:
        raise ApiError(400, f"сумма: от ${scanner.MIN_USD:g} до ${lim.max_position_usd:g}", "bad_request")
    try:
        r = await asyncio.to_thread(_alpaca_open_sync, uid, sym, usd, stop, take)
    except ApiError:
        audit("owner.terminal_open", actor_id=uid, channel="web", target=sym, result="rejected", ip=client_ip(request))
        raise
    except Exception as e:                                            # noqa: BLE001 — причина отказа — владельцу
        audit("owner.terminal_open", actor_id=uid, channel="web", target=sym, result="rejected", ip=client_ip(request))
        raise ApiError(409, f"не открыто: {e}"[:300], getattr(e, "code", "rejected")) from None
    audit("owner.terminal_open", actor_id=uid, channel="web", target=sym, result=r["status"], ip=client_ip(request))
    fill = {"qty": r.get("qty"), "avg_price": r.get("price"), "fee": r.get("fee")} if r["status"] == "open" else None
    return json_resp({"ok": True, "venue": "alpaca", "position_id": r["position_id"], "status": r["status"],
                      "fill": fill, "rr": r.get("rr")}, headers=NO_STORE)


def _alpaca_close_sync(uid: int, pid: str) -> dict:
    j = Journal()
    try:
        p = j.apos_get(pid)
        if p is None or p["status"] not in ("open", "closing"):
            raise ApiError(404, "открытой демопозиции Alpaca с таким id нет", "not_found")
        ex = AV.executor(j)
        if ex is None:
            from brokers.alpaca import crypto as AC
            raise ApiError(503, "Alpaca Paper " + AC.status()["text"], "unavailable")
        with source_policy.owner_scope(uid):
            r = ex.close(pid, "закрыта владельцем вручную")
        if r["status"] == "closed":
            link = j.demo_by_position().get(pid)
            if link:
                j.demo_set(link["setup_id"], "closed", "закрыта владельцем вручную", closed=True)
        return {**r, "symbol": p["symbol"]}
    finally:
        j.close()


def routes(app: web.Application) -> None:
    app.router.add_get("/api/owner/terminal/overview", api_overview)
    app.router.add_get("/api/owner/terminal/chart", api_chart)
    app.router.add_get("/api/owner/terminal/agents", api_agents)
    app.router.add_get("/api/owner/terminal/demo", api_demo)
    app.router.add_get("/api/owner/terminal/settings", api_settings)
    app.router.add_post("/api/owner/terminal/settings", api_settings_set)
    app.router.add_post("/api/owner/terminal/open", api_open)
    app.router.add_post("/api/owner/terminal/close", api_close)
