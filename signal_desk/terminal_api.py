"""HTTP API простого терминала — только владелец (личный режим, данные Gemini), без кэширования в браузере.

GET  /api/owner/terminal/overview          все монеты: цена, изменение за сутки, тренд и сценарии 1H/4H/1D, ликвидность
GET  /api/owner/terminal/chart?symbol&tf    свечи и анализ одной монеты (1H/4H/1D; 15M — для BTC, ETH, SOL, XRP, DOGE)
GET  /api/owner/terminal/agents             решения агентов по монетам: график, сценарий, риск, новости, итог
GET  /api/owner/terminal/demo               демосчёт: баланс, позиции, сделки до и после комиссий, точность сценариев
GET  /api/owner/terminal/settings           настройки демоторговли
POST /api/owner/terminal/settings {..}      изменить настройки (лимиты — только в пределах утверждённых)
POST /api/owner/terminal/open {symbol, usd, stop, take}   открыть демопозицию вручную (LONG, по рынку)
POST /api/owner/terminal/close {position_id}              закрыть демопозицию по рынку
Реальных заявок нет: все сделки — виртуальные (симулятор private_paper, контур `signals`).
"""
from __future__ import annotations

import math
import time

from aiohttp import web

from market_data import source_policy
from miniapp.security import ApiError, audit, client_ip, json_resp
from signal_desk import data, engine, overlay, scanner, strategies, tfview, universe
from signal_desk.api import NO_STORE, _adapter, _owner
from signal_desk.store import Journal

CHART_TFS = ("15m", "1h", "4h", "1d")
STATUS_TEXT = {"LONG SETUP": "LONG", "SHORT SETUP": "SHORT (только наблюдение)", "BLOCKED BY COSTS":
               "не окупает комиссию", "BLOCKED BY RISK": "риск вне правил", "WAIT": "ждать", "NO DATA": "нет данных"}
NEWS_TEXT = ("Новости по монетам: источник не подключён — права CoinDesk и Cointelegraph не подтверждены (Source "
             "Policy), решение владельца. В решениях новости не учитываются.")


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
                      "source": "Gemini spot · личный режим владельца · только закрытые свечи"}, headers=NO_STORE)


async def api_chart(request: web.Request) -> web.Response:
    uid = _owner(request)
    try:
        sym = universe.symbol(request.query.get("symbol") or "BTC")
    except ValueError as exc:
        raise ApiError(400, str(exc), "bad_request") from None
    tf = request.query.get("tf", "4h")
    if tf not in CHART_TFS or (tf == "15m" and sym not in data.ANALYSIS):
        raise ApiError(400, "таймфрейм: 1h, 4h, 1d (15m — только BTC, ETH, SOL, XRP, DOGE)", "bad_request")
    now = int(time.time() * 1000)
    with source_policy.owner_scope(uid):
        if tf == "15m":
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
                      "tfs": [t for t in CHART_TFS if t != "15m" or sym in data.ANALYSIS],
                      "live": sym in universe.LIVE_SYMBOLS,
                      "source": "Gemini spot · только закрытые свечи" + (" · 4H собрано из 1H" if tf == "4h" else "")},
                     headers=NO_STORE)


def _money(v) -> str:
    return f"${v:,.0f}" if v is not None else "—"


def agent_card(c: dict, sett: dict, auto: bool) -> dict:
    """Решение по монете в пять строк: что видит каждый агент и итог (правила и расчёты, не языковая модель)."""
    t4, t1d, t1h = (c["tfs"].get(k) or {} for k in ("4h", "1d", "1h"))
    pats = sorted({p for t in (t1h, t4, t1d) for p in t.get("patterns") or []})
    chart = (f"4H: {t4.get('trend') or 'нет данных'}; 1D: {t1d.get('trend') or 'нет данных'}"
             + (f"; паттерны: {', '.join(pats[:3])}" if pats else ""))
    best = None
    for tf in ("4h", "1d", "1h"):
        s = (c["tfs"].get(tf) or {}).get("scenario")
        if s and (best is None or (s["status"] == "LONG SETUP" and best[1]["status"] != "LONG SETUP")):
            best = (tf, s)
    if best:
        tf, s = best
        scen = (f"{s['title']} {tf.upper()} {s['direction'].upper()}: точка входа {s['entry']:.6g}, стоп {s['stop']:.6g}, "
                f"цель {s['take']:.6g} (R:R {s['rr']}, после комиссии {s['rr_net']})")
    else:
        scen = "условия стратегий не выполнены на последних закрытых свечах"
    cost = t4.get("costs_round_trip_pct")
    if c.get("thin"):
        risk = f"тонкий рынок: оборот {_money(c.get('liq_usd'))}/сутки — сделки не открываются"
    else:
        risk = (f"оборот {_money(c.get('liq_usd'))}/сутки"
                + (f", спред {c['spread_bps'] / 100:.2f}%" if c.get("spread_bps") is not None else "")
                + (f", комиссия и проскальзывание за круг {cost:.2f}%" if cost is not None else ""))
    if best and best[1]["direction"] == "long" and best[1]["status"] in ("LONG SETUP", "BLOCKED BY COSTS"):
        tf, s = best
        acted = [d for d in c.get("demo") or [] if d.get("tf") == tf]
        if acted and acted[0]["status"] == "opened":
            final, kind = f"LONG — демопозиция открыта ({acted[0]['text']})", "long"
        elif s["status"] == "BLOCKED BY COSTS" and sett["cost_filter"] == "gemini":
            final, kind = "не окупает комиссию Gemini — не открываем", "cost"
        elif acted:
            final, kind = f"LONG по анализу, демосделка не открыта: {acted[0]['text']}", "long"
        elif (s["strategy"], tf) not in scanner.DEMO_RULES:
            final, kind = f"LONG по анализу {tf.upper()} — правило не участвует в демоторговле (только наблюдение)", "watch"
        else:
            final, kind = ("LONG — " + ("ждёт исполнения" if auto else "автоторговля выключена")), "long"
    elif best and best[1]["direction"] == "short":
        final, kind = "SHORT по анализу — на споте только наблюдение", "watch"
    else:
        final, kind = "ждать", "wait"
    return {"symbol": c["symbol"], "base": c["base"], "price": c.get("price"), "chg24h_pct": c.get("chg24h_pct"),
            "kind": kind, "lines": [{"agent": "График", "text": chart}, {"agent": "Сценарий", "text": scen},
                                    {"agent": "Риск", "text": risk}, {"agent": "Новости", "text": "источник не подключён"},
                                    {"agent": "Итог", "text": final}], "updated_at_ms": c.get("updated_at_ms")}


async def api_agents(request: web.Request) -> web.Response:
    uid = _owner(request)
    j = Journal()
    try:
        st, sett = j.coins(), scanner.settings(j)
        from signal_desk.desk import SignalDesk
        auto = SignalDesk(uid, journal=j).auto_exec()["enabled"]
    finally:
        j.close()
    order = {"long": 0, "cost": 1, "watch": 2, "wait": 3}
    cards = [agent_card(st[s], sett, auto) for s in universe.SYMBOLS if s in st]
    rank = {s: i for i, s in enumerate(universe.SYMBOLS)}
    cards.sort(key=lambda c: (order[c["kind"]], rank[c["symbol"]]))
    return json_resp({"ok": True, "cards": cards, "news": NEWS_TEXT,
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
    from private_paper import PrivatePaper
    j = Journal()
    try:
        links, attempts, acc = j.demo_by_position(), j.demo_trades(limit=60), j.setup_stats_tf()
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
                      "accuracy": acc, "attempts": attempts, "auto_exec": ax, "settings": sett,
                      "note": "Виртуальный счёт: цены и стакан Gemini, комиссия Gemini, проскальзывание. Реальных "
                              "заявок нет. «До комиссий» — качество анализа, «после» — результат счёта."},
                     headers=NO_STORE)


async def api_settings(request: web.Request) -> web.Response:
    uid = _owner(request)
    j = Journal()
    try:
        sett = scanner.settings(j)
        from signal_desk.desk import SignalDesk
        sett["auto_exec"] = SignalDesk(uid, journal=j).auto_exec()
    finally:
        j.close()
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
            raise PaperError("BLOCKED_BY_RISK", f"по цене исполнения {avg:.6g} R:R {rr:.2f} ниже {engine.min_rr():.1f}")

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
    from private_paper import PrivatePaper
    ro = PrivatePaper(market=None)
    try:
        p = ro.get_position(pid)
    finally:
        ro.close()
    if p is None or p["book"] != scanner.BOOK or p["status"] != "open":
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


def routes(app: web.Application) -> None:
    app.router.add_get("/api/owner/terminal/overview", api_overview)
    app.router.add_get("/api/owner/terminal/chart", api_chart)
    app.router.add_get("/api/owner/terminal/agents", api_agents)
    app.router.add_get("/api/owner/terminal/demo", api_demo)
    app.router.add_get("/api/owner/terminal/settings", api_settings)
    app.router.add_post("/api/owner/terminal/settings", api_settings_set)
    app.router.add_post("/api/owner/terminal/open", api_open)
    app.router.add_post("/api/owner/terminal/close", api_close)
