"""Сборщик NY Fed Markets Data API: эффективная ставка федеральных фондов (EFFR) и целевой диапазон.

Атрибуция (Terms of Use NY Fed): «Content from the New York Fed subject to the Terms of Use at newyorkfed.org».
EFFR — эталонная ставка NY Fed; страница ставки: https://www.newyorkfed.org/markets/reference-rates/effr.
Поле revisionIndicator сохраняется сноской. Время публикации в ответе не указано → publication_basis "unknown";
`effectiveDate` — дата, к которой относится ставка, а не время публикации.
"""
from __future__ import annotations

import json

from corp.sources import SOURCES

URL = "https://markets.newyorkfed.org/api/rates/unsecured/effr/last/{n}.json"
RATE_PAGE = "https://www.newyorkfed.org/markets/reference-rates/effr"


def collect(fetcher, store, *, last_n: int = 30) -> dict:
    src = SOURCES["nyfed"]
    url = URL.format(n=max(1, min(int(last_n), 100)))
    resp = fetcher.fetch("nyfed", url)
    fid = store.begin_fetch("nyfed", url, resp["fetched_ms"])
    rates = json.loads(resp["body"]).get("refRates", [])
    seen = new = rev = 0
    for r in rates:
        if r.get("type") != "EFFR" or not r.get("effectiveDate"):
            continue
        notes = [{"code": "revisionIndicator", "text": r.get("revisionIndicator")}] if r.get("revisionIndicator") else []
        for sid, key in (("EFFR", "percentRate"), ("FFR_TARGET_LOW", "targetRateFrom"), ("FFR_TARGET_HIGH",
                                                                                         "targetRateTo")):
            if r.get(key) is None:
                continue
            res = store.record(series=sid, period=r["effectiveDate"], value=float(r[key]), source="nyfed",
                               fetch_id=fid, known_by_ms=resp["fetched_ms"], attribution=src.attribution,
                               footnotes=notes, publication_basis="unknown")
            seen += 1
            new += res == "new"
            rev += res == "revision"
    store.end_fetch(fid, status="ok", values_seen=seen, new_vintages=new, revisions=rev)
    return {"source": "nyfed", "fetch_id": fid, "fetched_ms": resp["fetched_ms"], "url": url, "values_seen": seen,
            "new_vintages": new, "revisions": rev, "attribution": src.attribution, "rate_page": RATE_PAGE,
            "notice": "NY Fed не аффилирован с CryptoPilot и не одобряет его"}
