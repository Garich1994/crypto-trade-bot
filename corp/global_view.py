"""Глобальная панель владельца (/owner/global): рынки по классам активов, межрыночный анализ, макро, новости,
сводка директора, состояние корпорации. Только владелец.

Каждое значение показывается с природой и частотой (индикативное / справочное / исполнимое; дневное / месячное),
датой периода и временем, когда система его узнала. Где данных нет — явная отметка «недоступно» с причиной,
а не пустое место и не подставленное значение другого инструмента.
"""
from __future__ import annotations

from corp import instruments

CLASS_TITLES = {"crypto": "Криптовалюты", "precious_metals": "Драгоценные металлы", "energy": "Энергоносители",
                "equities": "Акции и ETF", "indices": "Индексы", "forex": "Валюты и индекс доллара",
                "fixed_income": "Облигации и ставки", "commodities": "Сырьё"}
NATURE_RU = {"indicative": "индикативная", "reference": "справочная", "executable": "исполнимая"}
FREQ_RU = {"realtime": "в реальном времени", "delayed": "с задержкой", "eod": "конец дня", "weekly": "еженедельно",
           "monthly": "ежемесячно", "historical": "история"}
AGG_RU = {"point": "точка", "daily_fixing": "дневная фиксация", "daily_close": "закрытие дня",
          "daily_assessment": "дневная оценка", "monthly_average": "среднее за месяц"}
#: классы без разрешённого источника — показываются как недоступные с причиной
UNAVAILABLE_CLASSES = {
    "equities": "нет разрешённого бесплатного источника котировок акций и ETF для этого контура: биржевые данные "
                "Nasdaq/NYSE требуют лицензии, неофициальные агрегаторы не используются",
    "indices": "нет разрешённого источника индексов (S&P 500, Nasdaq-100, VIX): Cboe отвечает переадресацией "
               "Cloudflare (не обходится), FRED с сервера недоступен (тайм-аут) и не обходится",
}
WORKFLOW_RESULTS = {"global_markets": "intermarket_analysis", "news_scan": "news_scan",
                    "director_review": "director_review", "macro_brief": "owner_report",
                    "onchain_review": "onchain_analysis", "arbitrage_watch": "arbitrage_watch"}


#: после скольких дней без нового периода значение помечается «устарело» (дневные — с запасом на праздники)
STALE_DAYS = {"daily": 7, "monthly": 62}
#: пояснение к классу, где часть инструментов есть, а основной части нет
CLASS_NOTES = {"indices": "Есть только индекс доллара ФРС (H.10). Индексы акций недоступны: " + UNAVAILABLE_CLASSES["indices"]}


def _age_days(period: str, now_ms: int) -> int | None:
    from datetime import datetime, timezone
    try:
        d = datetime.strptime(period + ("-01" if len(period) == 7 else ""), "%Y-%m-%d").replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None
    if len(period) == 7:                      # месяц: считаем от конца месяца
        d = d.replace(day=28)
    return int((now_ms - d.timestamp() * 1000) // 86_400_000)


def _safe(fn):
    try:
        return fn()
    except Exception as e:  # noqa: BLE001 — раздел без данных показывается недоступным, панель не падает
        return {"status": "unavailable", "reason": f"{type(e).__name__}: {e}"[:200]}


def _row(store, inst, now_ms: int) -> dict:
    base = {"instrument_id": inst.instrument_id, "name": inst.name, "unit": inst.unit, "source": inst.source,
            "venue": inst.venue, "type": inst.instrument_type, "value_kind": inst.value_kind,
            "price_nature": NATURE_RU.get(inst.price_nature, inst.price_nature),
            "frequency": FREQ_RU.get(inst.data_frequency, inst.data_frequency),
            "aggregation": AGG_RU.get(inst.aggregation, inst.aggregation),
            "publication": inst.publication_note, "notes": inst.notes}
    if not inst.series_id:
        return {**base, "status": "elsewhere", "reason": "хранится в крипто-контуре (вкладка «Крипто»)"}
    if not inst.collector:
        return {**base, "status": "unavailable", "reason": "инструмент описан, но не собирается"}
    rows = [r for r in store.series_as_of(inst.series_id, now_ms) if r["value"] is not None]
    if not rows:
        return {**base, "status": "no_data", "reason": "данные ещё не собраны (workflow global_markets)"}
    cur = rows[-1]
    out = {**base, "status": "ok", "value": cur["value"], "period": cur["period"], "known_by_ms": cur["known_by_ms"],
           "observations": len(rows)}
    age = _age_days(cur["period"], now_ms)
    limit = STALE_DAYS.get(inst.observation_frequency)
    if age is not None and limit is not None and age > limit:
        out["status"] = "stale"
        out["reason"] = (f"последнее опубликованное значение — за {cur['period']} ({age} дн. назад); источник после "
                         f"этой даты значений не публиковал")
    if len(rows) >= 2:
        prev = rows[-2]
        try:
            ch = instruments.change(inst, prev["value"], cur["value"])
            out["change"] = {"from_period": prev["period"], "unit": ch["unit"],
                             "value": round(ch["value"], 2) if ch["unit"] == "bp" else round(ch["value"] * 100, 3)}
            out["change"]["label"] = "б.п." if ch["unit"] == "bp" else "% (лог.)"
        except instruments.InstrumentError as e:
            out["change"] = {"status": "unavailable", "reason": str(e)[:120]}
    return out


def markets(rt, now_ms: int) -> dict:
    out = {}
    for cls in instruments.ASSET_CLASSES:
        items = [i for i in instruments.CATALOG if i.asset_class == cls]
        rows = [_row(rt.multi_store, i, now_ms) for i in items]
        if cls in UNAVAILABLE_CLASSES and not any(r["status"] == "ok" for r in rows):
            out[cls] = {"title": CLASS_TITLES[cls], "status": "unavailable", "reason": UNAVAILABLE_CLASSES[cls],
                        "instruments": rows}
            continue
        ok = sum(1 for r in rows if r["status"] in ("ok", "stale"))
        out[cls] = {"title": CLASS_TITLES[cls], "status": "ok" if ok else ("elsewhere" if cls == "crypto" else "no_data"),
                    "instruments": rows, "with_data": ok, "stale": sum(1 for r in rows if r["status"] == "stale"),
                    "note": CLASS_NOTES.get(cls)}
    return out


def _latest(rt, owner: int, kind: str) -> dict | None:
    for w in rt.orch.workflows(owner_user_id=owner, is_owner=True, limit=200):
        if w["kind"] == kind and w["status"] == "succeeded":
            return {"workflow_id": w["workflow_id"], "finished_ms": w.get("finished_ms"),
                    "result": rt.orch.result(w["workflow_id"], WORKFLOW_RESULTS[kind]) or {}}
    return None


def intermarket(rt, owner: int) -> dict:
    w = _latest(rt, owner, "global_markets")
    if not w:
        return {"status": "no_data", "reason": "межрыночный анализ ещё не выполнялся (workflow global_markets)"}
    r = w["result"]
    pairs = []
    for p in r.get("pairs") or []:
        c = p.get("correlation") or {}
        pairs.append({"id": p.get("id"), "label": p.get("label"), "status": p.get("status"),
                      "frequency": p.get("frequency"), "pearson": c.get("pearson"), "n": c.get("n"),
                      "p_value": c.get("p_value"), "reason": p.get("reason") or "; ".join(p.get("missing") or []),
                      "notes": p.get("notes")})
    return {"status": "ok", "workflow_id": w["workflow_id"], "finished_ms": w["finished_ms"],
            "as_of_date": r.get("as_of_date"), "mode_note": r.get("mode_note"), "btc_source": r.get("btc_source"),
            "collectors": r.get("collectors"), "status_counts": r.get("status_counts"), "pairs": pairs,
            "wording": r.get("wording"), "limitations": r.get("limitations")}


def _text_block(rt, owner: int, kind: str, empty: str) -> dict:
    w = _latest(rt, owner, kind)
    if not w:
        return {"status": "no_data", "reason": empty}
    r = w["result"]
    return {"status": "ok", "workflow_id": w["workflow_id"], "finished_ms": w["finished_ms"],
            "text": r.get("text") or r.get("summary_text") or "", "missing": r.get("missing")}


def onchain_block(rt, owner: int) -> dict:
    w = _latest(rt, owner, "onchain_review")
    if not w:
        return {"status": "no_data", "reason": "on-chain обзор ещё не выполнялся (workflow onchain_review)"}
    r = w["result"]
    cf = r.get("capital_flow") or {}
    return {"status": r.get("status") or "unavailable", "reason": r.get("reason"), "workflow_id": w["workflow_id"],
            "finished_ms": w["finished_ms"], "text": cf.get("text"), "pool": r.get("pool"),
            "block_range": r.get("block_range"), "gaps": r.get("gaps"), "large_flows": cf.get("large_flows"),
            "attribution": r.get("attribution"), "label": r.get("label")}


def arbitrage_block(rt, owner: int) -> dict:
    w = _latest(rt, owner, "arbitrage_watch")
    if not w:
        return {"status": "no_data", "reason": "наблюдение арбитража ещё не запускалось (workflow arbitrage_watch)"}
    r = w["result"]
    xex, tri = r.get("cross_exchange") or {}, r.get("triangular") or {}
    return {"status": r.get("status") or "unavailable", "reason": r.get("reason"), "workflow_id": w["workflow_id"],
            "finished_ms": w["finished_ms"], "text": r.get("text"), "note": r.get("note"),
            "directions": xex.get("directions"), "cycles": tri.get("cycles"),
            "xex_windows": {k: (xex.get("windows") or {}).get(k) for k in ("observations", "windows", "label")},
            "tri_windows": {k: (tri.get("windows") or {}).get(k) for k in ("observations", "windows", "label")},
            "tri_fee_per_leg": tri.get("venue_fee_per_leg")}


def corporation(rt) -> dict:
    agents = rt.registry.all()
    by = {}
    for a in agents:
        by[a["operational_status"]] = by.get(a["operational_status"], 0) + 1
    return {"employees": len(agents), "by_status": by,
            "llm_agents": 0, "note": "Сотрудники — программные модули (правила и расчёты), языковых моделей нет.",
            "agents": [{k: a[k] for k in ("agent_id", "display_name", "department_name", "operational_status",
                                          "enabled")} for a in agents]}


def build(rt, owner: int) -> dict:
    now_ms = int(rt.clock() * 1000)
    return {
        "as_of_ms": now_ms,
        "markets": _safe(lambda: markets(rt, now_ms)),
        "intermarket": _safe(lambda: intermarket(rt, owner)),
        "macro": _safe(lambda: _text_block(rt, owner, "macro_brief", "макро-брифа ещё не было")),
        "news": _safe(lambda: _text_block(rt, owner, "news_scan", "новостной обзор ещё не выполнялся")),
        "director": _safe(lambda: _text_block(rt, owner, "director_review", "обзора директора ещё не было")),
        "onchain": _safe(lambda: onchain_block(rt, owner)),
        "arbitrage": _safe(lambda: arbitrage_block(rt, owner)),
        "corporation": _safe(lambda: corporation(rt)),
        "workflows": rt.orch.workflows(owner_user_id=owner, is_owner=True, limit=40),
        "disclaimer": "Личная панель владельца. Официальные данные публикуются с задержкой (конец дня, неделя, "
                      "месяц) и не являются исполнимыми котировками. Корреляция не означает причинности. Это "
                      "описание рынков, не прогноз и не рекомендация. Реальных сделок нет.",
    }
