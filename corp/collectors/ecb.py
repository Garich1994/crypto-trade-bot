"""Сборщик ECB Data Portal: эталонные курсы евро (euro foreign exchange reference rates), ряд EXR.

Один запрос SDMX REST (без ключа): EXR/D.USD+GBP+JPY+CHF.EUR.SP00.A, format=csvdata. Значение — единиц валюты
за 1 EUR (EUR/USD = долларов за евро). Концертация около 14:10 CET, публикация обычно около 16:00 CET по рабочим
дням TARGET. ЕЦБ публикует курсы «только для информации» и настоятельно не рекомендует использовать их для сделок —
поэтому price_nature "reference".

Условия (политика повторного использования статистики ESCB и Disclaimer & copyright ЕЦБ): бесплатное повторное
использование при указании источника («Source: ECB statistics»), данные и метаданные не изменяются; любые
производные расчёты (изменения, кросс-курсы) явно помечаются как наши. Ключ политики — `ecb_data`
(запись `ecb` относится к ЕЦБ как регулятору и остаётся без изменения статуса).
known_by_ms = время получения, publication_basis "unknown" (время публикации конкретного значения в ответе нет).
"""
from __future__ import annotations

import csv
import io

from corp import instruments
from corp.sources import SOURCES

URL = ("https://data-api.ecb.europa.eu/service/data/EXR/D.{currencies}.EUR.SP00.A"
       "?format=csvdata&lastNObservations={n}")
CURRENCIES = {"USD": "ECB_EURUSD", "GBP": "ECB_EURGBP", "JPY": "ECB_EURJPY", "CHF": "ECB_EURCHF"}


class ECBParseError(Exception):
    pass


def parse_csv(raw: bytes) -> list[tuple[str, str, float]]:
    rd = csv.DictReader(io.StringIO(raw.decode("utf-8-sig")))
    need = {"CURRENCY", "CURRENCY_DENOM", "EXR_TYPE", "TIME_PERIOD", "OBS_VALUE"}
    if not rd.fieldnames or not need.issubset(rd.fieldnames):
        raise ECBParseError(f"нет колонок {sorted(need - set(rd.fieldnames or []))}")
    out = []
    for r in rd:
        cur = (r.get("CURRENCY") or "").strip()
        if cur not in CURRENCIES:
            continue
        if r["CURRENCY_DENOM"].strip() != "EUR" or r["EXR_TYPE"].strip() != "SP00":
            raise ECBParseError(f"неожиданный ряд {r.get('KEY')}")
        if (r.get("UNIT_MULT") or "0").strip() not in ("0", ""):
            raise ECBParseError(f"{r.get('KEY')}: множитель {r.get('UNIT_MULT')} не поддерживается")
        val = (r.get("OBS_VALUE") or "").strip()
        if not val:
            continue
        day = r["TIME_PERIOD"].strip()
        if len(day) != 10:
            raise ECBParseError(f"неожиданная дата {day!r}")
        out.append((CURRENCIES[cur], day, float(val)))
    out.sort(key=lambda x: (x[0], x[1]))
    return out


def collect(fetcher, store, *, last_n: int = 30) -> dict:
    """Один запрос: последние last_n наблюдений по USD, GBP, JPY, CHF против EUR."""
    src = SOURCES["ecb_data"]
    url = URL.format(currencies="+".join(CURRENCIES), n=max(1, min(int(last_n), 500)))
    resp = fetcher.fetch("ecb_data", url)
    fid = store.begin_fetch("ecb_data", url, resp["fetched_ms"])
    try:
        rep = instruments.record_points(store, source="ecb_data", fetch_id=fid, known_by_ms=resp["fetched_ms"],
                                        attribution=src.attribution, points=parse_csv(resp["body"]))
    except Exception as e:  # noqa: BLE001
        store.end_fetch(fid, status="error", error=str(e)[:300])
        raise
    store.end_fetch(fid, status="ok", values_seen=rep["values_seen"], new_vintages=rep["new_vintages"],
                    revisions=rep["revisions"])
    return {"source": "ecb_data", "fetch_id": fid, "fetched_ms": resp["fetched_ms"], "url": url,
            "attribution": src.attribution, "publication_basis": "unknown", **rep,
            "notice": "курсы ЕЦБ публикуются только для информации; производные расчёты — наши, не ЕЦБ"}
