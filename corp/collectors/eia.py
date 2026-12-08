"""Сборщик U.S. EIA: дневные спот-цены WTI (Cushing), Brent и Henry Hub из файлов hist_xls (без ключа API).

Файлы — старый двоичный Excel (.xls: контейнер OLE2/CFB, внутри поток Workbook в формате BIFF8). Чтобы не
добавлять зависимостей, здесь минимальный разбор на стандартной библиотеке: только то, что нужно для этих файлов
(листы, таблица строк SST, числовые ячейки NUMBER/RK/MULRK/FORMULA, LABELSST). Структура файла EIA:
- лист «Contents»: «Release Date:» и «Next Release Date:» (выпуск еженедельный);
- лист «Data 1»: строка 2 — «Sourcekey» и ключ ряда (RWTC, RBRTE, RNGWHHD), с 4-й строки — дата (серийный номер
  Excel) и значение.
Ключ ряда сверяется с ожидаемым: чужой файл по ошибочной ссылке не будет записан в ряд.

API v2 EIA требует регистрационный ключ — не используется. Данные EIA — общественное достояние; атрибуция
с датой выпуска («Source: U.S. Energy Information Administration (Dec 2026)»). Дата выпуска файла сохраняется
как data_version; время публикации отдельного значения неизвестно → publication_basis "unknown",
known_by_ms = время получения.
"""
from __future__ import annotations

import struct
from datetime import datetime, timedelta, timezone

from corp import instruments
from corp.sources import SOURCES

BASE = "https://www.eia.gov/dnav/"
FILES = {  # ряд MacroStore → (путь файла, ожидаемый Sourcekey)
    "EIA_WTI_SPOT": ("pet/hist_xls/RWTCd.xls", "RWTC"),
    "EIA_BRENT_SPOT": ("pet/hist_xls/RBRTEd.xls", "RBRTE"),
    "EIA_HENRYHUB_SPOT": ("ng/hist_xls/RNGWHHDd.xls", "RNGWHHD"),
}


class XLSParseError(Exception):
    pass


# --------------------------------------------------------------------------- OLE2 / CFB
_CFB_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
_END = 0xFFFFFFFA            # номера секторов >= этого — служебные (конец цепочки, свободный и т.д.)


def _cfb_stream(raw: bytes, names=("Workbook", "Book")) -> bytes:
    if raw[:8] != _CFB_MAGIC:
        raise XLSParseError("не файл OLE2 (.xls)")
    ssz = 1 << struct.unpack_from("<H", raw, 0x1E)[0]
    mssz = 1 << struct.unpack_from("<H", raw, 0x20)[0]
    n_fat, dir_start = struct.unpack_from("<II", raw, 0x2C)
    cutoff, minifat_start, n_minifat, dif_start, n_dif = struct.unpack_from("<IIIII", raw, 0x38)
    per = ssz // 4

    def sector(sid: int) -> bytes:
        off = (sid + 1) * ssz
        if off >= len(raw):
            raise XLSParseError("сектор за пределами файла")
        return raw[off:off + ssz]

    difat = list(struct.unpack_from("<109I", raw, 0x4C))
    sid, guard = dif_start, 0
    while n_dif and sid < _END:
        vals = struct.unpack("<%dI" % per, sector(sid))
        difat.extend(vals[:-1])
        sid, n_dif, guard = vals[-1], n_dif - 1, guard + 1
        if guard > 10_000:
            raise XLSParseError("зацикленная цепочка DIFAT")
    fat: list[int] = []
    for s in difat[:n_fat]:
        if s >= _END:
            break
        fat.extend(struct.unpack("<%dI" % per, sector(s)))

    def chain(start: int, table: list, get) -> bytes:
        parts, s, seen = [], start, set()
        while s < _END:
            if s in seen or s >= len(table):
                raise XLSParseError("повреждённая цепочка секторов")
            seen.add(s)
            parts.append(get(s))
            s = table[s]
        return b"".join(parts)

    dir_bytes = chain(dir_start, fat, sector)
    entries = []
    for i in range(0, len(dir_bytes) - 127, 128):
        e = dir_bytes[i:i + 128]
        nlen = struct.unpack_from("<H", e, 0x40)[0]
        name = e[:max(0, min(nlen, 64) - 2)].decode("utf-16-le", errors="replace")
        entries.append((name, e[0x42], struct.unpack_from("<I", e, 0x74)[0], struct.unpack_from("<I", e, 0x78)[0]))
    if not entries:
        raise XLSParseError("пустой каталог OLE2")
    wanted = {n.lower() for n in names}
    hit = next((x for x in entries if x[1] == 2 and x[0].lower() in wanted), None)
    if hit is None:
        raise XLSParseError("в файле нет потока Workbook")
    _, _, start, size = hit
    if size >= cutoff:
        return chain(start, fat, sector)[:size]
    minifat: list[int] = []
    if n_minifat:
        mf = chain(minifat_start, fat, sector)
        minifat = list(struct.unpack("<%dI" % (len(mf) // 4), mf))
    ministream = chain(entries[0][2], fat, sector)
    return chain(start, minifat, lambda s: ministream[s * mssz:(s + 1) * mssz])[:size]


# --------------------------------------------------------------------------- BIFF8
def _records(stream: bytes, pos: int = 0):
    n = len(stream)
    while pos + 4 <= n:
        rtype, ln = struct.unpack_from("<HH", stream, pos)
        yield rtype, stream[pos + 4:pos + 4 + ln]
        pos += 4 + ln
        if rtype == 0x000A:       # EOF подпотока
            return


def _rk(v: int) -> float:
    if v & 2:
        x = float(struct.unpack("<i", struct.pack("<I", v))[0] >> 2)
    else:
        x = struct.unpack("<d", struct.pack("<Q", (v & 0xFFFFFFFC) << 32))[0]
    return x / 100.0 if v & 1 else x


def _sst(segments: list[bytes]) -> list[str]:
    """Таблица строк SST с учётом переноса строк в записи CONTINUE (там первый байт — флаг кодировки)."""
    si, data = 0, segments[0]
    nstr = struct.unpack_from("<i", data, 4)[0]
    pos, out = 8, []
    for _ in range(max(0, nstr)):
        if pos >= len(data):
            si += 1
            if si >= len(segments):
                break
            data, pos = segments[si], 0
        nchars, flags = struct.unpack_from("<HB", data, pos)
        pos += 3
        rt = ext = 0
        if flags & 0x08:
            rt = struct.unpack_from("<H", data, pos)[0]
            pos += 2
        if flags & 0x04:
            ext = struct.unpack_from("<I", data, pos)[0]
            pos += 4
        parts, got = [], 0
        while True:
            need = nchars - got
            if flags & 0x01:
                take = min((len(data) - pos) // 2, need)
                parts.append(data[pos:pos + 2 * take].decode("utf-16-le", errors="replace"))
                pos += 2 * take
            else:
                take = min(len(data) - pos, need)
                parts.append(data[pos:pos + take].decode("latin-1"))
                pos += take
            got += take
            if got >= nchars:
                break
            si += 1
            if si >= len(segments):
                raise XLSParseError("обрыв таблицы строк")
            data = segments[si]
            flags, pos = data[0], 1
        pos += 4 * rt + ext
        while pos > len(data) and si + 1 < len(segments):
            pos -= len(data)
            si += 1
            data = segments[si]
        out.append("".join(parts))
    return out


def read_xls(raw: bytes) -> dict:
    """{"datemode": 0|1, "sheets": {имя листа: {(строка, колонка): значение}}} — числа и строки."""
    wb = _cfb_stream(raw)
    sheets, sst_parts, datemode, prev = [], [], 0, None
    for rtype, d in _records(wb):
        if rtype == 0x0809 and prev is None:
            if struct.unpack_from("<H", d, 0)[0] != 0x0600:
                raise XLSParseError("поддерживается только BIFF8 (Excel 97–2003)")
        elif rtype == 0x002F:
            raise XLSParseError("файл зашифрован")
        elif rtype == 0x0022:
            datemode = struct.unpack_from("<H", d, 0)[0]
        elif rtype == 0x0085:
            off, cch, fl = struct.unpack_from("<I", d, 0)[0], d[6], d[7]
            name = d[8:8 + 2 * cch].decode("utf-16-le") if fl & 1 else d[8:8 + cch].decode("latin-1")
            sheets.append((name, off))
        elif rtype == 0x00FC:
            sst_parts = [d]
        elif rtype == 0x003C and prev == "sst":
            sst_parts.append(d)
        prev = "sst" if rtype == 0x00FC or (rtype == 0x003C and prev == "sst") else rtype
    strings = _sst(sst_parts) if sst_parts else []
    out = {}
    for name, off in sheets:
        cells: dict[tuple[int, int], object] = {}
        for rtype, d in _records(wb, off):
            if rtype == 0x0203:                                   # NUMBER
                r, c = struct.unpack_from("<HH", d, 0)
                cells[(r, c)] = struct.unpack_from("<d", d, 6)[0]
            elif rtype == 0x027E:                                 # RK
                r, c = struct.unpack_from("<HH", d, 0)
                cells[(r, c)] = _rk(struct.unpack_from("<I", d, 6)[0])
            elif rtype == 0x00BD:                                 # MULRK
                r, c0 = struct.unpack_from("<HH", d, 0)
                for k in range((len(d) - 6) // 6):
                    cells[(r, c0 + k)] = _rk(struct.unpack_from("<I", d, 4 + 6 * k + 2)[0])
            elif rtype == 0x00FD:                                 # LABELSST
                r, c, _, i = struct.unpack_from("<HHHI", d, 0)
                if i < len(strings):
                    cells[(r, c)] = strings[i]
            elif rtype == 0x0006:                                 # FORMULA: только числовой результат
                r, c = struct.unpack_from("<HH", d, 0)
                if d[12:14] != b"\xff\xff":
                    cells[(r, c)] = struct.unpack_from("<d", d, 6)[0]
        out[name] = cells
    return {"datemode": datemode, "sheets": out}


def _serial_to_date(x: float, datemode: int) -> str:
    base = datetime(1904, 1, 1) if datemode else datetime(1899, 12, 30)
    if not 1 <= x < 2_958_466:
        raise XLSParseError(f"неожиданная дата Excel {x}")
    return (base + timedelta(days=int(x))).strftime("%Y-%m-%d")


def parse_spot_xls(raw: bytes, series: str, sourcekey: str) -> dict:
    """Файл hist_xls EIA → {"points": [(series, 'YYYY-MM-DD', value)], "release_date", "next_release_date"}."""
    book = read_xls(raw)
    data = book["sheets"].get("Data 1")
    if data is None:
        raise XLSParseError("нет листа «Data 1»")
    if str(data.get((1, 0), "")).strip() != "Sourcekey" or str(data.get((1, 1), "")).strip() != sourcekey:
        raise XLSParseError(f"ожидался Sourcekey {sourcekey}, в файле {data.get((1, 1))!r}")
    rows = sorted({r for (r, c) in data if r >= 3})
    pts = []
    for r in rows:
        d, v = data.get((r, 0)), data.get((r, 1))
        if not isinstance(d, float) or not isinstance(v, float):
            continue                          # пропуск значения в источнике — не ноль
        pts.append((series, _serial_to_date(d, book["datemode"]), v))
    contents = book["sheets"].get("Contents", {})
    meta = {}
    for (r, c), v in contents.items():
        if c == 1 and isinstance(v, str) and v.strip() in ("Release Date:", "Next Release Date:"):
            meta[v.strip()] = contents.get((r, 2))
    return {"points": sorted(pts, key=lambda p: p[1]), "header": data.get((2, 1)),
            "release_date": _mdy(meta.get("Release Date:")), "next_release_date": _mdy(meta.get("Next Release Date:"))}


def _mdy(v) -> str | None:
    if isinstance(v, str):
        try:
            return datetime.strptime(v.strip(), "%m/%d/%Y").strftime("%Y-%m-%d")
        except ValueError:
            return None
    return None


def collect(fetcher, store, *, last_n: int | None = 30, series: tuple = tuple(FILES)) -> dict:
    """По одному запросу на ряд (файл содержит всю историю). last_n=None — записать всю историю."""
    src = SOURCES["eia"]
    out = {"source": "eia", "publication_basis": "unknown", "fetches": [], "series": {}, "values_seen": 0,
           "new_vintages": 0, "revisions": 0}
    for sid in series:
        path, key = FILES[sid]
        url = BASE + path
        resp = fetcher.fetch("eia", url)
        fid = None
        try:
            parsed = parse_spot_xls(resp["body"], sid, key)
            rel = parsed["release_date"]
            fid = store.begin_fetch("eia", url, resp["fetched_ms"], data_version=rel)
            when = (datetime.strptime(rel, "%Y-%m-%d") if rel else
                    datetime.fromtimestamp(resp["fetched_ms"] / 1000, tz=timezone.utc)).strftime("%b %Y")
            attribution = f"{src.attribution} ({when})"
            pts = parsed["points"] if last_n is None else parsed["points"][-int(last_n):]
            rep = instruments.record_points(store, source="eia", fetch_id=fid, known_by_ms=resp["fetched_ms"],
                                            attribution=attribution, points=pts, data_version=rel)
        except Exception as e:  # noqa: BLE001
            if fid is None:
                fid = store.begin_fetch("eia", url, resp["fetched_ms"])
            store.end_fetch(fid, status="error", error=str(e)[:300])
            raise
        store.end_fetch(fid, status="ok", values_seen=rep["values_seen"], new_vintages=rep["new_vintages"],
                        revisions=rep["revisions"])
        out["fetches"].append({"series": sid, "url": url, "fetch_id": fid, "fetched_ms": resp["fetched_ms"],
                               "release_date": rel, "next_release_date": parsed["next_release_date"],
                               "header": parsed["header"], "rows_in_file": len(parsed["points"])})
        out["series"].update(rep["series"])
        out["attribution"] = attribution
        for k in ("values_seen", "new_vintages", "revisions"):
            out[k] += rep[k]
    out["fetched_ms"] = out["fetches"][-1]["fetched_ms"] if out["fetches"] else None
    out["url"] = out["fetches"][0]["url"] if out["fetches"] else None
    out["fetch_id"] = out["fetches"][0]["fetch_id"] if out["fetches"] else None
    return out
