"""Сборщик Eurostat: HICP еврозоны, годовой темп (prc_hicp_minr, ECOICOP ver.2, unit RCH_A, coicop18 TOTAL).

Прежний набор prc_hicp_manr закрыт (охватывает 1997–2025). Новый — prc_hicp_minr, DOI 10.2908/PRC_HICP_MINR.
Версия данных — поле `updated` ответа JSON-stat (время обновления набора). Время публикации конкретного значения
в ответе не указано → publication_basis "unknown". Цитирование: «Source: Eurostat, doi:…, дата обращения».
"""
from __future__ import annotations

import json
from datetime import datetime, timezone

from corp.sources import SOURCES

DATASET = "prc_hicp_minr"
URL = ("https://ec.europa.eu/eurostat/api/dissemination/statistics/1.0/data/" + DATASET +
       "?geo={geo}&coicop18=TOTAL&unit=RCH_A&sinceTimePeriod={since}")


def parse(doc: dict) -> list[tuple[str, float | None, str | None]]:
    """JSON-stat 2.0 → [(период, значение, флаг статуса)]. Ожидается одна точка на период."""
    dims, sizes = doc["id"], doc["size"]
    if any(sz != 1 for d, sz in zip(dims, sizes) if d != "time"):
        raise ValueError("ожидался один ряд (все измерения, кроме времени, зафиксированы)")
    times = sorted(doc["dimension"]["time"]["category"]["index"].items(), key=lambda x: x[1])
    vals, stat = doc.get("value", {}), doc.get("status", {}) or {}
    out = []
    for period, i in times:
        v = vals.get(str(i))
        out.append((period, None if v is None else float(v), stat.get(str(i))))
    return out


def collect(fetcher, store, *, geo: str = "EA", since: str = "2024-01") -> dict:
    src = SOURCES["eurostat"]
    url = URL.format(geo=geo, since=since)
    resp = fetcher.fetch("eurostat", url)
    doc = json.loads(resp["body"])
    version = doc.get("updated")
    fid = store.begin_fetch("eurostat", url, resp["fetched_ms"], data_version=version)
    seen = new = rev = 0
    missing = []
    sid = f"HICP_{geo}_RCH_A"
    for period, val, flag in parse(doc):
        notes = [{"code": flag, "text": doc.get("extension", {}).get("status", {}).get("label", {}).get(flag)
                  if isinstance(doc.get("extension"), dict) else None}] if flag else []
        why = None
        if val is None:
            why = "значение отсутствует в ответе Eurostat"
            missing.append({"series": sid, "period": period})
        r = store.record(series=sid, period=period, value=val, missing_reason=why, source="eurostat", fetch_id=fid,
                         known_by_ms=resp["fetched_ms"], attribution=src.attribution, footnotes=notes,
                         publication_basis="unknown", data_version=version)
        seen += 1
        new += r == "new"
        rev += r == "revision"
    store.end_fetch(fid, status="ok", values_seen=seen, new_vintages=new, revisions=rev)
    access = datetime.fromtimestamp(resp["fetched_ms"] / 1000, tz=timezone.utc).strftime("%Y-%m-%d")
    return {"source": "eurostat", "fetch_id": fid, "fetched_ms": resp["fetched_ms"], "url": url, "series": sid,
            "dataset_label": doc.get("label"), "data_version": version, "values_seen": seen, "new_vintages": new,
            "revisions": rev, "missing": missing,
            "attribution": f"{src.attribution}, accessed {access}"}
