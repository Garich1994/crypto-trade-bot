"""Сборщик H.10 (Совет ФРС): курсы EUR, GBP, JPY, CHF и номинальный широкий индекс доллара (Data Download Program).

Пакеты DDP (страница выбора: https://www.federalreserve.gov/datadownload/Choose.aspx?rel=H10):
- «H.10 Daily rates»   series=60f32914ab61dfab590e0e470153e3ae (23 валюты, нужны 4);
- «H.10 Daily Indexes» series=122e3bcb627e8e53f1bf72a1a09cfb81 (Broad, AFE, EME; нужен Broad).
CSV: строки-заголовки «Series Description», «Unit:», «Multiplier:», «Currency:», «Unique Identifier:», затем
«Time Period» с идентификаторами рядов. «ND» — нет данных (выходной/праздник или ещё не опубликовано): такое
значение не записывается и не превращается в ноль.

Направление котировки сохраняется как в источнике: EUR и GBP — долларов США за единицу валюты
(RXI$US_N.B.EU, RXI$US_N.B.UK), JPY и CHF — единиц валюты за доллар (RXI_N.B.JA, RXI_N.B.SZ).
Это noon buying rates в Нью-Йорке (заверены NY Fed для таможенных целей), выпуск еженедельный: дневное значение
становится известно с задержкой до недели. known_by_ms = время получения, publication_basis "unknown".
Источник — общественное достояние, ссылка на Board (политика fed_board).
"""
from __future__ import annotations

import csv
import io

from corp import instruments
from corp.sources import SOURCES

URL = ("https://www.federalreserve.gov/datadownload/Output.aspx?rel=H10&series={pkg}&lastobs={n}&from=&to="
       "&filetype=csv&label=include&layout=seriescolumn")
PACKAGES = {
    "60f32914ab61dfab590e0e470153e3ae": {"RXI$US_N.B.EU": "H10_EURUSD", "RXI$US_N.B.UK": "H10_GBPUSD",
                                         "RXI_N.B.JA": "H10_USDJPY", "RXI_N.B.SZ": "H10_USDCHF"},
    "122e3bcb627e8e53f1bf72a1a09cfb81": {"JRXWTFB_N.B": "H10_USD_BROAD_NOMINAL"},
}


class H10ParseError(Exception):
    pass


def parse_csv(raw: bytes, wanted: dict) -> dict:
    """CSV DDP → {"points": [(series, date, value)], "meta": {series: {...}}, "nd": {series: n}}."""
    rows = list(csv.reader(io.StringIO(raw.decode("utf-8-sig"))))
    labels: dict[str, list] = {}
    tp = None
    for i, r in enumerate(rows):
        if not r:
            continue
        key = r[0].strip()
        if key == "Time Period":
            tp = i
            break
        labels[key.rstrip(":").strip()] = r
    if tp is None:
        raise H10ParseError("нет строки «Time Period»")
    ids = [c.strip() for c in rows[tp]]
    meta, idx = {}, {}
    for ddp_id, sid in wanted.items():
        if ddp_id not in ids:
            raise H10ParseError(f"в пакете нет ряда {ddp_id}")
        j = ids.index(ddp_id)
        idx[sid] = j
        meta[sid] = {"ddp_id": ddp_id, **{k.lower().replace(" ", "_"): (v[j].strip() if j < len(v) else None)
                                          for k, v in labels.items()}}
        mult = meta[sid].get("multiplier")
        if mult not in (None, "", "1"):
            raise H10ParseError(f"{ddp_id}: множитель {mult} не поддерживается")
    points, nd = [], {sid: 0 for sid in idx}
    for r in rows[tp + 1:]:
        if not r or not r[0].strip():
            continue
        day = r[0].strip()
        if len(day) != 10 or day[4] != "-" or day[7] != "-":
            raise H10ParseError(f"неожиданная дата {day!r}")
        for sid, j in idx.items():
            cell = r[j].strip() if j < len(r) else ""
            if cell in ("ND", "NA", ""):
                nd[sid] += 1
                continue
            try:
                points.append((sid, day, float(cell)))
            except ValueError:
                raise H10ParseError(f"{sid} {day}: не число {cell!r}") from None
    return {"points": points, "meta": meta, "nd": nd}


def collect(fetcher, store, *, last_obs: int = 30) -> dict:
    """Два запроса (курсы + индексы). last_obs — сколько последних дат запросить (1…500)."""
    src = SOURCES["fed_board"]
    n = max(1, min(int(last_obs), 500))
    out = {"source": "fed_board", "release": "H.10", "attribution": src.attribution, "publication_basis": "unknown",
           "fetches": [], "series": {}, "meta": {}, "nd_skipped": {}, "values_seen": 0, "new_vintages": 0,
           "revisions": 0}
    for pkg, wanted in PACKAGES.items():
        url = URL.format(pkg=pkg, n=n)
        resp = fetcher.fetch("fed_board", url)
        if not resp["body"].strip():            # сервер ФРС изредка отвечает 200 с пустым телом — один повтор
            resp = fetcher.fetch("fed_board", url)
        fid = store.begin_fetch("fed_board", url, resp["fetched_ms"])
        try:
            parsed = parse_csv(resp["body"], wanted)
            rep = instruments.record_points(store, source="fed_board", fetch_id=fid, known_by_ms=resp["fetched_ms"],
                                            attribution=src.attribution, points=parsed["points"])
        except Exception as e:  # noqa: BLE001
            store.end_fetch(fid, status="error", error=str(e)[:300])
            raise
        store.end_fetch(fid, status="ok", values_seen=rep["values_seen"], new_vintages=rep["new_vintages"],
                        revisions=rep["revisions"])
        out["fetches"].append({"package": pkg, "url": url, "fetch_id": fid, "fetched_ms": resp["fetched_ms"]})
        out["series"].update(rep["series"])
        out["meta"].update(parsed["meta"])
        out["nd_skipped"].update(parsed["nd"])
        for k in ("values_seen", "new_vintages", "revisions"):
            out[k] += rep[k]
    out["fetched_ms"] = out["fetches"][-1]["fetched_ms"]
    out["url"], out["fetch_id"] = out["fetches"][0]["url"], out["fetches"][0]["fetch_id"]
    return out
