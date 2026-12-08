"""Сборщик World Bank Commodity Markets («Pink Sheet»): среднемесячные цены металлов и сырья.

Файл CMO-Historical-Data-Monthly.xlsx лежит на thedocs.worldbank.org, его адрес меняется каждый месяц — поэтому
сначала читается официальная страница https://www.worldbank.org/en/research/commodity-markets и из неё берётся
ссылка «Monthly prices» (2 запроса за сбор). .xlsx разбирается стандартной библиотекой (zipfile + XML).

Лист «Monthly Prices»: строка с названиями товаров, под ней строка единиц («($/troy oz)», «($/mt)», «($/kg)»),
далее строки «1960M01»…; «…» и пустые ячейки — нет значения (не ноль). Единицы сверяются с ожидаемыми:
смена единицы в файле остановит запись, а не исказит ряд. Строка «Updated on …» сохраняется как data_version.
Палладий в текущем файле отсутствует — если колонка появится, сборщик сообщит об этом, но не запишет её без
описания инструмента в каталоге.

Это СРЕДНЕМЕСЯЧНЫЕ цены в номинальных USD (instrument_type reference_price, aggregation monthly_average): не спот
на дату и не фьючерс. Лицензия: CC BY 4.0 — лицензия по умолчанию для наборов, созданных Всемирным банком
(https://datacatalog.worldbank.org/public-licenses#cc-by); указывать источник и отмечать изменения.
known_by_ms = время получения, publication_basis "unknown".
"""
from __future__ import annotations

import io
import re
import zipfile
import xml.etree.ElementTree as ET
from datetime import datetime

from corp import instruments
from corp.sources import SOURCES

PAGE = "https://www.worldbank.org/en/research/commodity-markets"
_LINK = re.compile(rb'https://thedocs\.worldbank\.org/[A-Za-z0-9/_.\-]+/CMO-Historical-Data-Monthly\.xlsx')
SHEET = "Monthly Prices"
COLUMNS = {  # заголовок колонки → (ряд MacroStore, ожидаемая единица)
    "Gold": ("WB_GOLD_M", "($/troy oz)"),
    "Silver": ("WB_SILVER_M", "($/troy oz)"),
    "Platinum": ("WB_PLATINUM_M", "($/troy oz)"),
    "Copper": ("WB_COPPER_M", "($/mt)"),
    "Aluminum": ("WB_ALUMINUM_M", "($/mt)"),
    "Wheat, US HRW": ("WB_WHEAT_US_HRW_M", "($/mt)"),
    "Wheat, US SRW": ("WB_WHEAT_US_SRW_M", "($/mt)"),
    "Coffee, Arabica": ("WB_COFFEE_ARABICA_M", "($/kg)"),
    "Coffee, Robusta": ("WB_COFFEE_ROBUSTA_M", "($/kg)"),
}
_NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_RNS = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
_MAX_XML = 80 * 1024 * 1024          # защита от «zip-бомбы»: распакованный XML листа не больше 80 МБ


class WBParseError(Exception):
    pass


def find_monthly_url(page_html: bytes) -> str:
    m = _LINK.search(page_html)
    if not m:
        raise WBParseError("на странице commodity-markets нет ссылки на CMO-Historical-Data-Monthly.xlsx")
    return m.group(0).decode()


def _col(ref: str) -> int:
    n = 0
    for ch in ref:
        if not ch.isalpha():
            break
        n = n * 26 + (ord(ch.upper()) - 64)
    return n - 1


def _read(z: zipfile.ZipFile, name: str) -> bytes:
    info = z.getinfo(name)
    if info.file_size > _MAX_XML:
        raise WBParseError(f"{name}: слишком большой ({info.file_size} байт)")
    return z.read(name)


def read_sheet(raw: bytes, sheet_name: str) -> list[dict]:
    """Строки листа .xlsx: [{колонка: значение}] (строки — str, числа — float)."""
    try:
        z = zipfile.ZipFile(io.BytesIO(raw))
    except zipfile.BadZipFile:
        raise WBParseError("не файл .xlsx") from None
    wb = ET.fromstring(_read(z, "xl/workbook.xml"))
    rid = next((s.get(_RNS + "id") for s in wb.iter(_NS + "sheet") if s.get("name") == sheet_name), None)
    if rid is None:
        raise WBParseError(f"нет листа «{sheet_name}»")
    rels = ET.fromstring(_read(z, "xl/_rels/workbook.xml.rels"))
    target = next((r.get("Target") for r in rels if r.get("Id") == rid), None)
    if not target:
        raise WBParseError("нет связи листа")
    path = target.lstrip("/") if target.startswith("/") else "xl/" + target
    sst = []
    if "xl/sharedStrings.xml" in z.namelist():
        for si in ET.fromstring(_read(z, "xl/sharedStrings.xml")).iter(_NS + "si"):
            sst.append("".join(t.text or "" for t in si.iter(_NS + "t")))
    rows = []
    for row in ET.fromstring(_read(z, path)).iter(_NS + "row"):
        cells = {}
        for c in row.iter(_NS + "c"):
            t, v = c.get("t"), c.find(_NS + "v")
            if t == "inlineStr":
                val = "".join(x.text or "" for x in c.iter(_NS + "t"))
            elif v is None or v.text is None:
                continue
            elif t == "s":
                val = sst[int(v.text)]
            elif t in (None, "n"):
                val = float(v.text)
            else:
                val = v.text
            cells[_col(c.get("r", ""))] = val
        rows.append(cells)
    return rows


def parse_monthly(raw: bytes) -> dict:
    rows = read_sheet(raw, SHEET)
    head_i = next((i for i, r in enumerate(rows) if "Gold" in [str(v).strip() for v in r.values()]), None)
    if head_i is None or head_i + 1 >= len(rows):
        raise WBParseError("нет строки заголовков с «Gold»")
    head = {str(v).strip(): k for k, v in rows[head_i].items() if isinstance(v, str)}
    units = rows[head_i + 1]
    idx = {}
    for name, (sid, unit) in COLUMNS.items():
        if name not in head:
            raise WBParseError(f"нет колонки «{name}»")
        got = str(units.get(head[name], "")).strip()
        if got != unit:
            raise WBParseError(f"«{name}»: единица {got!r} вместо {unit!r}")
        idx[sid] = head[name]
    updated = None
    for r in rows[:head_i]:
        for v in r.values():
            m = re.match(r"Updated on (\w+ \d{1,2}, \d{4})", str(v).strip())
            if m:
                updated = datetime.strptime(m.group(1), "%B %d, %Y").strftime("%Y-%m-%d")
    pts = []
    for r in rows[head_i + 2:]:
        per = str(r.get(0, "")).strip()
        m = re.fullmatch(r"(\d{4})M(\d{2})", per)
        if not m:
            continue
        for sid, k in idx.items():
            v = r.get(k)
            if isinstance(v, float):
                pts.append((sid, f"{m.group(1)}-{m.group(2)}", v))
    pts.sort(key=lambda p: (p[0], p[1]))
    return {"points": pts, "updated": updated, "palladium_present": "Palladium" in head}


def collect(fetcher, store, *, last_n: int | None = 24, url: str | None = None) -> dict:
    """2 запроса: страница (поиск ссылки) и файл. url — готовая ссылка на файл (тогда 1 запрос).
    last_n — сколько последних месяцев каждого ряда записать; None — вся история с 1960 г."""
    src = SOURCES["worldbank"]
    if url is None:
        url = find_monthly_url(fetcher.fetch("worldbank", PAGE)["body"])
    resp = fetcher.fetch("worldbank", url)
    fid = store.begin_fetch("worldbank", url, resp["fetched_ms"])
    try:
        parsed = parse_monthly(resp["body"])
        pts = parsed["points"]
        if last_n is not None:
            by: dict[str, list] = {}
            for p in pts:
                by.setdefault(p[0], []).append(p)
            pts = [p for sid in sorted(by) for p in by[sid][-int(last_n):]]
        rep = instruments.record_points(store, source="worldbank", fetch_id=fid, known_by_ms=resp["fetched_ms"],
                                        attribution=src.attribution, points=pts, data_version=parsed["updated"])
    except Exception as e:  # noqa: BLE001
        store.end_fetch(fid, status="error", error=str(e)[:300])
        raise
    store.end_fetch(fid, status="ok", values_seen=rep["values_seen"], new_vintages=rep["new_vintages"],
                    revisions=rep["revisions"])
    return {"source": "worldbank", "fetch_id": fid, "fetched_ms": resp["fetched_ms"], "url": url,
            "attribution": src.attribution, "data_version": parsed["updated"], "publication_basis": "unknown",
            "palladium_present": parsed["palladium_present"], **rep,
            "notice": "среднемесячные цены (не спот и не фьючерс); лицензия CC BY 4.0, изменения отмечаются"}
