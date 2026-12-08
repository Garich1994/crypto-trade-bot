"""Сборщик U.S. Treasury: Daily Treasury Par Yield Curve Rates (номинальные) и Par Real Yield Curve Rates (TIPS).

Файл: CSV за календарный год с home.treasury.gov (без ключа). Заголовок номинальной кривой:
`Date,"1 Mo",…,"2 Yr",…,"5 Yr",…,"10 Yr",…,"30 Yr"`, реальной: `Date,"5 YR","7 YR","10 YR","20 YR","30 YR"`;
даты MM/DD/YYYY, новые строки сверху. Пустая ячейка — значения нет (не ноль, не записывается).

Значения — доходности в процентах годовых (value_kind "yield_pct"), а не цены: изменения считаются в базисных
пунктах (corp.instruments.change). Кривая строится по индикативным котировкам закрытия (bid), которые NY Fed
собирает около 15:30 ET; время размещения файла Treasury не сообщает → publication_basis "unknown",
known_by_ms = время получения. Лицензия набора на data.gov — CC0 (работа федерального правительства США).
Спреды кривой (2s10s, 5s30s, breakeven = номинал − реал) выводятся позже из сохранённых рядов.
"""
from __future__ import annotations

import csv
import io
from datetime import datetime, timezone

from corp import instruments
from corp.sources import SOURCES

URL = ("https://home.treasury.gov/resource-center/data-chart-center/interest-rates/daily-treasury-rates.csv/"
       "{year}/all?type={kind}&field_tdr_date_value={year}&page&_format=csv")
CURVES = {  # тип кривой Treasury → {колонка (в верхнем регистре) → ряд MacroStore}
    "daily_treasury_yield_curve": {"2 YR": "UST_YLD_NOM_2Y", "5 YR": "UST_YLD_NOM_5Y", "10 YR": "UST_YLD_NOM_10Y",
                                   "30 YR": "UST_YLD_NOM_30Y"},
    "daily_treasury_real_yield_curve": {"5 YR": "UST_YLD_REAL_5Y", "10 YR": "UST_YLD_REAL_10Y",
                                        "30 YR": "UST_YLD_REAL_30Y"},
}


class TreasuryParseError(Exception):
    pass


def parse_csv(raw: bytes, columns: dict) -> list[tuple[str, str, float]]:
    """CSV Treasury → [(series, 'YYYY-MM-DD', value)] по возрастанию даты. Нужные колонки обязательны."""
    text = raw.decode("utf-8-sig", errors="strict")
    rows = list(csv.reader(io.StringIO(text)))
    if not rows or rows[0][0].strip().lower() != "date":
        raise TreasuryParseError("нет заголовка Date")
    head = [h.strip().upper() for h in rows[0]]
    idx = {}
    for col, sid in columns.items():
        if col not in head:
            raise TreasuryParseError(f"нет колонки {col!r} в заголовке")
        idx[sid] = head.index(col)
    out = []
    for r in rows[1:]:
        if not r or not r[0].strip():
            continue
        try:
            day = datetime.strptime(r[0].strip(), "%m/%d/%Y").strftime("%Y-%m-%d")
        except ValueError:
            raise TreasuryParseError(f"неожиданная дата {r[0]!r}") from None
        for sid, i in idx.items():
            cell = r[i].strip() if i < len(r) else ""
            if cell in ("", "N/A", "NA"):
                continue
            try:
                out.append((sid, day, float(cell)))
            except ValueError:
                raise TreasuryParseError(f"{sid} {day}: не число {cell!r}") from None
    out.sort(key=lambda x: (x[0], x[1]))
    return out


def _last_n(points: list, n: int | None) -> list:
    if n is None:
        return points
    by: dict[str, list] = {}
    for p in points:
        by.setdefault(p[0], []).append(p)
    return [p for sid in sorted(by) for p in by[sid][-int(n):]]


def collect(fetcher, store, *, year: int | None = None, last_n: int | None = 30, real: bool = True) -> dict:
    """Получить номинальную (и реальную) кривую за год и записать последние last_n дат каждого ряда.

    2 запроса (1 без реальной кривой). last_n=None — весь годовой файл (для начальной загрузки)."""
    src = SOURCES["treasury"]
    if year is None:
        year = datetime.fromtimestamp(fetcher.clock(), tz=timezone.utc).year
    out = {"source": "treasury", "year": int(year), "attribution": src.attribution, "value_kind": "yield_pct",
           "publication_basis": "unknown", "fetches": [], "series": {}, "values_seen": 0, "new_vintages": 0,
           "revisions": 0}
    for kind, columns in CURVES.items():
        if kind.endswith("real_yield_curve") and not real:
            continue
        url = URL.format(year=int(year), kind=kind)
        resp = fetcher.fetch("treasury", url)
        fid = store.begin_fetch("treasury", url, resp["fetched_ms"])
        try:
            pts = _last_n(parse_csv(resp["body"], columns), last_n)
            rep = instruments.record_points(store, source="treasury", fetch_id=fid, known_by_ms=resp["fetched_ms"],
                                            attribution=src.attribution, points=pts)
        except Exception as e:  # noqa: BLE001 — журнал загрузки отмечает сбой разбора, ошибка пробрасывается
            store.end_fetch(fid, status="error", error=str(e)[:300])
            raise
        store.end_fetch(fid, status="ok", values_seen=rep["values_seen"], new_vintages=rep["new_vintages"],
                        revisions=rep["revisions"])
        out["fetches"].append({"curve": kind, "url": url, "fetch_id": fid, "fetched_ms": resp["fetched_ms"]})
        out["series"].update(rep["series"])
        for k in ("values_seen", "new_vintages", "revisions"):
            out[k] += rep[k]
    out["fetched_ms"] = out["fetches"][-1]["fetched_ms"] if out["fetches"] else None
    out["url"] = out["fetches"][0]["url"] if out["fetches"] else None
    out["fetch_id"] = out["fetches"][0]["fetch_id"] if out["fetches"] else None
    return out
