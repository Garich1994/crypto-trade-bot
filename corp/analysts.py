"""Детерминированные аналитики workflow «макро-бриф» (алгоритмы, не LLM).

Macro Analyst: считает показатели только из версий, известных к моменту as_of (point-in-time), и прикладывает к
каждому показателю ссылки на исходные версии (серия, период, версия, время получения, источник).
Market Intelligence Coordinator: сводит показатели в наблюдения, явно перечисляет отсутствующие данные и
выводы, которые НЕ делаются (например, реакция BTC без разрешённых котировок).
"""
from __future__ import annotations

METHOD = "macro-rules-1"


def _ref(r: dict) -> dict:
    return {"series": r["series"], "period": r["period"], "vintage": r["vintage"], "value": r["value"],
            "known_by_ms": r["known_by_ms"], "source": r["source"], "publication_basis": r["publication_basis"],
            "preliminary": any(n.get("code") == "P" for n in r.get("footnotes", []))}


def _shift_month(period: str, months: int) -> str:
    y, m = int(period[:4]), int(period[5:7])
    k = y * 12 + (m - 1) + months
    return f"{k // 12:04d}-{k % 12 + 1:02d}"


def yoy(store, series: str, t_ms: int) -> dict:
    """Годовой темп по индексу: I(t)/I(t-12) − 1. Обе точки — версии, известные к t."""
    rows = [r for r in store.series_as_of(series, t_ms) if r["value"] is not None]
    if not rows:
        return {"status": "insufficient_data", "reason": f"нет значений {series} к моменту as_of"}
    latest = rows[-1]["period"]
    gaps = []
    for last in reversed(rows[-6:]):              # не дальше полугода назад: старый показатель — уже не «текущий»
        base = _shift_month(last["period"], -12)
        prev = store.value_as_of(series, base, t_ms)
        if prev is None or prev["value"] in (None, 0):
            gaps.append(f"{last['period']}: нет значения за {base}")
            continue
        out = {"status": "ok", "period": last["period"], "value": round((last["value"] / prev["value"] - 1) * 100, 2),
               "unit": "%", "inputs": [_ref(last), _ref(prev)]}
        if last["period"] != latest:
            out["note"] = (f"за последний период {latest} годовой темп не рассчитывается ("
                           + "; ".join(gaps) + "); показан последний рассчитываемый период")
        return out
    return {"status": "insufficient_data", "reason": "; ".join(gaps)}


CHANGES_SHOWN = 30


def changes_summary(store, since_ms: int | None, as_of_ms: int) -> dict:
    """Что изменилось с прошлого отчёта (по данным хранилища). Первый сбор — только счётчики, без списка."""
    ch = store.changes(since_ms, as_of_ms)
    counts = {"new": sum(c["kind"] == "new" for c in ch), "revision": sum(c["kind"] == "revision" for c in ch)}
    first = since_ms is None
    items = [] if first else sorted(ch, key=lambda c: (c["kind"] != "revision", c["series"], c["period"]),
                                    reverse=False)[:CHANGES_SHOWN]
    return {"since_ms": since_ms, "as_of_ms": int(as_of_ms), "first_collection": first, "counts": counts,
            "items": items, "truncated": (not first) and len(ch) > CHANGES_SHOWN}


def macro_analyst(store, as_of_ms: int, *, changes_since_ms: int | None = None) -> dict:
    ind = []
    for iid, sid, title in (("us_cpi_yoy", "CUUR0000SA0", "Инфляция CPI-U, год к году (без сезонной корр.)"),
                            ("us_core_cpi_yoy", "CUUR0000SA0L1E", "Базовая инфляция CPI-U (без еды и энергии), г/г")):
        r = yoy(store, sid, as_of_ms)
        ind.append({"id": iid, "title": title, "method": "I(t)/I(t-12)-1, индекс BLS без сезонной корректировки",
                    **r})
    u = store.latest_as_of("LNS14000000", as_of_ms)
    if u:
        u3 = store.value_as_of("LNS14000000", _shift_month(u["period"], -3), as_of_ms)
        ind.append({"id": "us_unemployment", "title": "Уровень безработицы США (с сезонной корр.)", "status": "ok",
                    "period": u["period"], "value": u["value"], "unit": "%",
                    "change_3m_pp": None if not u3 or u3["value"] is None else round(u["value"] - u3["value"], 2),
                    "method": "последнее известное значение; изменение к значению 3 месяцами ранее",
                    "inputs": [_ref(u)] + ([_ref(u3)] if u3 else [])})
    else:
        ind.append({"id": "us_unemployment", "status": "insufficient_data", "reason": "нет значений LNS14000000"})
    e = store.latest_as_of("EFFR", as_of_ms)
    lo, hi = (store.latest_as_of("FFR_TARGET_LOW", as_of_ms), store.latest_as_of("FFR_TARGET_HIGH", as_of_ms))
    if e and lo and hi:
        ind.append({"id": "us_effr", "title": "Эффективная ставка федеральных фондов (EFFR)", "status": "ok",
                    "period": e["period"], "value": e["value"], "unit": "%",
                    "target_range": [lo["value"], hi["value"]],
                    "position_in_range": "внутри диапазона" if lo["value"] <= e["value"] <= hi["value"]
                    else "вне диапазона", "method": "последнее известное значение NY Fed",
                    "inputs": [_ref(e), _ref(lo), _ref(hi)]})
    else:
        ind.append({"id": "us_effr", "status": "insufficient_data", "reason": "нет данных NY Fed"})
    h = store.latest_as_of("HICP_EA_RCH_A", as_of_ms)
    ind.append({"id": "ea_hicp_yoy", "title": "Инфляция еврозоны HICP, годовой темп (Eurostat)",
                **({"status": "ok", "period": h["period"], "value": h["value"], "unit": "%",
                    "method": "значение Eurostat (unit RCH_A)", "inputs": [_ref(h)]} if h else
                   {"status": "insufficient_data", "reason": "нет данных Eurostat"})})
    missing = []
    for sid in ("CUUR0000SA0", "CUUR0000SA0L1E", "LNS14000000", "CUSR0000SA0"):
        for r in store.series_as_of(sid, as_of_ms):
            if r["value"] is None:
                missing.append({"series": sid, "period": r["period"], "reason": r["missing_reason"]})
    cal = store.calendar(as_of_ms)
    return {"as_of_ms": int(as_of_ms), "method": METHOD, "indicators": ind, "missing_values": missing,
            "revisions_known": store.revisions(as_of_ms),
            "changes": changes_summary(store, changes_since_ms, as_of_ms),
            "calendar_upcoming": [{"kind": c["kind"], "title": c["title"], "scheduled_ms": c["scheduled_ms"],
                                   "time_basis": c["time_basis"], "source": c["source"]} for c in cal["upcoming"]],
            "publication_time_note": ("Время первоначальной публикации значений источники в API не сообщают: "
                                      "история первоначальных публикаций отсутствует. Для каждого значения известно "
                                      "только время, когда система его получила (known_by).")}


def mi_coordinator(macro: dict, *, crypto_research_available: bool = False) -> dict:
    """Свести показатели. Никаких выводов о реакции криптоактивов без разрешённых котировок."""
    obs, not_concluded, missing = [], [], []
    for i in macro["indicators"]:
        if i["status"] != "ok":
            missing.append({"indicator": i["id"], "reason": i.get("reason")})
            continue
        line = f"{i['title']}: {i['value']}{i.get('unit', '')} за {i['period']}"
        if i["id"] == "us_effr":
            line += f"; целевой диапазон {i['target_range'][0]}–{i['target_range'][1]}%, {i['position_in_range']}"
        if i["id"] == "us_unemployment" and i.get("change_3m_pp") is not None:
            line += f"; изменение за 3 месяца {i['change_3m_pp']:+} п.п."
        if any(x.get("preliminary") for x in i.get("inputs", [])):
            line += " (предварительное значение)"
        if i.get("note"):
            line += f". Примечание: {i['note']}"
        obs.append({"indicator": i["id"], "text": line, "inputs": i.get("inputs", [])})
    for m in macro["missing_values"]:
        missing.append({"indicator": m["series"], "period": m["period"], "reason": m["reason"]})
    if not crypto_research_available:
        missing.append({"indicator": "crypto_quotes", "reason": "нет разрешённого источника котировок для показа; "
                                                                "реакция BTC и других активов не анализировалась"})
        not_concluded.append("Влияние макропоказателей на BTC и другие криптоактивы — не оценивалось (нет данных).")
    not_concluded.append("Прогноз будущих значений показателей — не делается.")
    not_concluded.append("Торговые выводы — не делаются: отчёт не является рекомендацией.")
    return {"as_of_ms": macro["as_of_ms"], "observations": obs, "missing_data": missing,
            "not_concluded": not_concluded, "calendar_upcoming": macro["calendar_upcoming"],
            "revisions_known": macro["revisions_known"], "publication_time_note": macro["publication_time_note"],
            "crypto_research_available": bool(crypto_research_available), "method": METHOD,
            "changes": macro.get("changes")}
