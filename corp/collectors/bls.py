"""Сборщик BLS (API v1 без регистрации): CPI, core CPI, безработица; календарь публикаций (ICS).

Лимиты v1: 25 запросов в сутки, до 25 рядов и 10 лет в одном запросе. Один вызов `collect` — один запрос на все
ряды. В ответе v1 нет даты публикации, поэтому `publication_basis = "unknown"`; сноска "P" = preliminary.
Атрибуция: «Source: U.S. Bureau of Labor Statistics». Эмблема BLS не используется.
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone

from corp.sources import SOURCES

API = "https://api.bls.gov/publicAPI/v1/timeseries/data/"
ICS = "https://www.bls.gov/schedule/news_release/bls.ics"
SERIES = {
    "CUUR0000SA0": "CPI-U, все товары и услуги, США, без сезонной корректировки (1982-84=100)",
    "CUSR0000SA0": "CPI-U, все товары и услуги, США, с сезонной корректировкой (1982-84=100)",
    "CUUR0000SA0L1E": "CPI-U без продуктов питания и энергии (core), без сезонной корректировки",
    "LNS14000000": "Уровень безработицы, %, с сезонной корректировкой",
}
CALENDAR_KINDS = {"Consumer Price Index": "cpi_release", "Employment Situation": "jobs_release"}


def collect(fetcher, store, *, end_year: int, years: int = 3, series: tuple = tuple(SERIES)) -> dict:
    src = SOURCES["bls"]
    start = end_year - max(1, min(int(years), 10)) + 1
    resp = fetcher.fetch("bls", API, data={"seriesid": list(series)[:25], "startyear": str(start),
                                           "endyear": str(end_year)})
    fid = store.begin_fetch("bls", API, resp["fetched_ms"])
    try:
        doc = json.loads(resp["body"])
    except ValueError:
        store.end_fetch(fid, status="failed", error="ответ не JSON")
        raise
    if doc.get("status") != "REQUEST_SUCCEEDED":
        msg = "; ".join(doc.get("message") or [])[:300]
        store.end_fetch(fid, status="failed", error=msg or doc.get("status"))
        raise RuntimeError(f"BLS: {doc.get('status')}: {msg}")
    seen = new = rev = 0
    missing, per_series = [], {}
    for s in doc.get("Results", {}).get("series", []):
        sid = s.get("seriesID")
        cnt = 0
        for d in s.get("data", []):
            if not str(d.get("period", "")).startswith("M") or d["period"] == "M13":
                continue
            period = f"{d['year']}-{d['period'][1:]}"
            notes = [{"code": f.get("code"), "text": f.get("text")} for f in d.get("footnotes", []) if f]
            raw = str(d.get("value", "")).strip()
            try:
                val, why = float(raw), None
            except ValueError:
                val = None
                why = "; ".join(n["text"] for n in notes if n.get("text")) or f"значение «{raw}» в ответе BLS"
                missing.append({"series": sid, "period": period, "reason": why})
            r = store.record(series=sid, period=period, value=val, missing_reason=why, source="bls", fetch_id=fid,
                             known_by_ms=resp["fetched_ms"], attribution=src.attribution, footnotes=notes,
                             publication_basis="unknown", data_version=None)
            seen += 1
            cnt += 1
            new += r == "new"
            rev += r == "revision"
        per_series[sid] = cnt
    store.end_fetch(fid, status="ok", values_seen=seen, new_vintages=new, revisions=rev)
    return {"source": "bls", "fetch_id": fid, "fetched_ms": resp["fetched_ms"], "url": API, "series": per_series,
            "values_seen": seen, "new_vintages": new, "revisions": rev, "missing": missing,
            "attribution": src.attribution, "publication_time": "не сообщается API v1 (unknown)",
            "messages": doc.get("message") or [], "requests_used_today": fetcher.used_today("bls")}


def _eastern_to_utc(local: datetime) -> datetime:
    """Время US/Eastern → UTC. zoneinfo, если доступна база часовых поясов; иначе правило DST США (с 2007 г.)."""
    try:
        from zoneinfo import ZoneInfo
        return local.replace(tzinfo=ZoneInfo("America/New_York")).astimezone(timezone.utc)
    except Exception:  # noqa: BLE001
        y = local.year
        mar = datetime(y, 3, 8) + timedelta(days=(6 - datetime(y, 3, 8).weekday()) % 7)      # 2-е воскресенье марта
        nov = datetime(y, 11, 1) + timedelta(days=(6 - datetime(y, 11, 1).weekday()) % 7)    # 1-е воскресенье ноября
        dst = mar.replace(hour=2) <= local < nov.replace(hour=2)
        return (local + timedelta(hours=4 if dst else 5)).replace(tzinfo=timezone.utc)


def parse_ics(text: str) -> list[dict]:
    out = []
    text = text.replace(chr(13) + chr(10), chr(10)).replace(chr(13), chr(10))   # ICS по стандарту — CRLF
    for block in re.findall(r"BEGIN:VEVENT(.*?)END:VEVENT", text, flags=re.S):
        block = re.sub(r"\r?\n[ \t]", "", block)                          # развернуть перенос строк ICS
        summ = re.search(r"^SUMMARY[^:]*:(.*)$", block, flags=re.M)
        start = re.search(r"^DTSTART(;TZID=([^:;]+))?[^:]*:(\d{8}T\d{6})(Z?)$", block, flags=re.M)
        if not summ or not start:
            continue
        title = summ.group(1).strip()
        kind = next((k for name, k in CALENDAR_KINDS.items() if title.startswith(name)), None)
        if kind is None:
            continue
        local = datetime.strptime(start.group(3), "%Y%m%dT%H%M%S")
        if start.group(4) == "Z":
            utc, basis = local.replace(tzinfo=timezone.utc), "ics_utc"
        elif (start.group(2) or "").replace("_", "-") in ("US-Eastern", "America/New-York"):
            utc, basis = _eastern_to_utc(local), "ics_us_eastern"
        else:
            continue
        out.append({"title": title, "kind": kind, "scheduled_ms": int(utc.timestamp() * 1000), "time_basis": basis})
    return out


def collect_calendar(fetcher, store) -> dict:
    resp = fetcher.fetch("bls", ICS)
    events = parse_ics(resp["body"].decode("utf-8", errors="replace"))
    added = 0
    for e in events:
        key = f"bls:{e['kind']}:{e['scheduled_ms']}"
        added += store.add_event(key=key, source="bls", kind=e["kind"], title=e["title"],
                                 scheduled_ms=e["scheduled_ms"], time_basis=e["time_basis"], url=ICS,
                                 known_by_ms=resp["fetched_ms"])
    return {"source": "bls", "url": ICS, "fetched_ms": resp["fetched_ms"], "events": len(events), "new": added}
