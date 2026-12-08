"""Multi-asset: модель инструментов, сборщики Treasury / H.10 / ECB / EIA / World Bank / FRED (локальный импорт).

Сети нет: Fetcher получает подменный сетевой вызов, но проходит настоящие Source Policy, суточные лимиты и паузы.
Фикстуры — маленькие строки в формате настоящих файлов (структура сверена с файлами, полученными 2026-12-08);
значения в них — образец структуры, а не реальные публикации. Файл .xls собирается здесь же (OLE2 + BIFF8),
.xlsx — через zipfile.
"""
from __future__ import annotations

import io
import os
import struct
import tempfile
import unittest
import zipfile
from datetime import datetime, timezone

from corp import instruments, sources
from corp.collectors import ecb, eia, fred, h10, treasury, worldbank
from corp.http import Fetcher, QuotaExceeded
from corp.macro_store import MacroStore
from tests.corp_fixtures import T_FETCH, Clock

# --------------------------------------------------------------------------- фикстуры CSV
TSY_NOM = (b'Date,"1 Mo","1.5 Month","2 Mo","3 Mo","4 Mo","6 Mo","1 Yr","2 Yr","3 Yr","5 Yr","7 Yr","10 Yr",'
           b'"20 Yr","30 Yr"\r\n'
           b"12/04/2026,4.28,4.30,4.34,4.34,4.44,4.51,4.67,4.79,4.81,4.85,4.91,5.01,5.42,5.37\r\n"
           b"12/03/2026,4.29,,4.35,4.34,4.45,4.52,4.71,4.86,4.89,4.92,4.99,5.08,5.47,\r\n")
TSY_REAL = (b'Date,"5 YR","7 YR","10 YR","20 YR","30 YR"\r\n'
            b"12/04/2026,2.73,2.81,2.90,3.13,3.26\r\n12/03/2026,2.75,2.83,2.92,3.15,3.27\r\n")
H10_RATES = (
    b'"Series Description","Euro-Area Euro","United Kingdom Pound","Japanese Yen","Swiss Franc","Canadian Dollar"\n'
    b'"Unit:","Currency","Currency","Currency","Currency","Currency"\n'
    b'"Multiplier:","1","1","1","1","1"\n'
    b'"Currency:","EUR","GBP","JPY","CHF","CAD"\n'
    b'"Unique Identifier: ","H10/H10/RXI$US_N.B.EU","H10/H10/RXI$US_N.B.UK","H10/H10/RXI_N.B.JA",'
    b'"H10/H10/RXI_N.B.SZ","H10/H10/RXI_N.B.CA"\n'
    b'"Time Period","RXI$US_N.B.EU","RXI$US_N.B.UK","RXI_N.B.JA","RXI_N.B.SZ","RXI_N.B.CA"\n'
    b"2026-11-20,1.0981,1.3104,158.7600,0.8000,1.4323\n"
    b"2026-11-23,1.0894,1.3023,159.2800,0.8050,1.4367\n"
    b"2026-11-26,ND,ND,ND,ND,ND\n")
H10_IDX = (b'"Series Description","Nominal Broad Dollar Index","Nominal Advanced Foreign Economies Dollar Index"\n'
           b'"Unit:","Index:_1997_Jan_100","Index:_1997_Jan_100"\n"Multiplier:","1","1"\n"Currency:","NA","NA"\n'
           b'"Unique Identifier: ","H10/H10/JRXWTFB_N.B","H10/H10/JRXWTFN_N.B"\n'
           b'"Time Period","JRXWTFB_N.B","JRXWTFN_N.B"\n'
           b"2026-12-03,124.6154,117.7387\n2026-12-04,124.5892,117.4684\n")
ECB_CSV = (b"KEY,FREQ,CURRENCY,CURRENCY_DENOM,EXR_TYPE,EXR_SUFFIX,TIME_PERIOD,OBS_VALUE,OBS_STATUS,UNIT_MULT\n"
           b"EXR.D.USD.EUR.SP00.A,D,USD,EUR,SP00,A,2026-12-04,1.0801,A,0\n"
           b"EXR.D.USD.EUR.SP00.A,D,USD,EUR,SP00,A,2026-12-07,1.0865,A,0\n"
           b"EXR.D.JPY.EUR.SP00.A,D,JPY,EUR,SP00,A,2026-12-07,171.20,A,0\n"
           b"EXR.D.GBP.EUR.SP00.A,D,GBP,EUR,SP00,A,2026-12-07,,A,0\n")
WB_PAGE = (b'<a href="https://thedocs.worldbank.org/en/doc/abc123-0050012026/related/CMO-Historical-Data-Monthly.xlsx">'
           b'Monthly prices</a> <a href="https://evil.example/CMO-Historical-Data-Monthly.xlsx">x</a>')
WB_URL = "https://thedocs.worldbank.org/en/doc/abc123-0050012026/related/CMO-Historical-Data-Monthly.xlsx"


# --------------------------------------------------------------------------- фикстура .xlsx
def _xlsx(units_override: dict | None = None, palladium: bool = False) -> bytes:
    names = ["Crude oil, WTI", "Coffee, Arabica", "Coffee, Robusta", "Wheat, US SRW", "Wheat, US HRW", "Aluminum",
             "Copper", "Gold", "Platinum", "Silver"] + (["Palladium"] if palladium else [])
    units = {"Crude oil, WTI": "($/bbl)", "Coffee, Arabica": "($/kg)", "Coffee, Robusta": "($/kg)",
             "Wheat, US SRW": "($/mt)", "Wheat, US HRW": "($/mt)", "Aluminum": "($/mt)", "Copper": "($/mt)",
             "Gold": "($/troy oz)", "Platinum": "($/troy oz)", "Silver": "($/troy oz)", "Palladium": "($/troy oz)",
             **(units_override or {})}
    sst = ["World Bank Commodity Price Data (The Pink Sheet)", "Updated on December 02, 2026", "2026M10", "2026M11",
           "…"] + names + sorted(set(units.values()))
    si = {s: i for i, s in enumerate(sst)}

    def col(i):
        return chr(ord("B") + i)

    def s(ref, text):
        return f'<c r="{ref}" t="s"><v>{si[text]}</v></c>'

    rows = [f'<row r="1">{s("A1", sst[0])}</row>', f'<row r="4">{s("A4", sst[1])}</row>',
            '<row r="5">' + "".join(s(f"{col(i)}5", n) for i, n in enumerate(names)) + "</row>",
            '<row r="6">' + "".join(s(f"{col(i)}6", units[n]) for i, n in enumerate(names)) + "</row>"]
    for r, per, base in ((7, "2026M10", 100.0), (8, "2026M11", 110.0)):
        cells = [s(f"A{r}", per)]
        for i, n in enumerate(names):
            if n == "Coffee, Robusta" and r == 8:
                cells.append(s(f"{col(i)}{r}", "…"))          # «…» — нет значения
            else:
                cells.append(f'<c r="{col(i)}{r}"><v>{base + i}</v></c>')
        rows.append(f'<row r="{r}">' + "".join(cells) + "</row>")
    ns = 'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"'
    rns = 'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"'
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("xl/workbook.xml", f'<workbook {ns} {rns}><sheets><sheet name="Hidden" sheetId="1" r:id="rId1"/>'
                                      f'<sheet name="Monthly Prices" sheetId="2" r:id="rId2"/></sheets></workbook>')
        z.writestr("xl/_rels/workbook.xml.rels",
                   '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                   '<Relationship Id="rId1" Target="worksheets/sheet1.xml"/>'
                   '<Relationship Id="rId2" Target="worksheets/sheet2.xml"/></Relationships>')
        z.writestr("xl/sharedStrings.xml", f"<sst {ns}>" + "".join(f"<si><t>{x}</t></si>" for x in sst) + "</sst>")
        z.writestr("xl/worksheets/sheet1.xml", f"<worksheet {ns}><sheetData/></worksheet>")
        z.writestr("xl/worksheets/sheet2.xml", f"<worksheet {ns}><sheetData>{''.join(rows)}</sheetData></worksheet>")
    return buf.getvalue()


# --------------------------------------------------------------------------- фикстура .xls (OLE2 + BIFF8)
def _rec(t: int, data: bytes) -> bytes:
    return struct.pack("<HH", t, len(data)) + data


def _ustr16(s: str) -> bytes:        # строка SST: cch u16, flags u8 (0 — латиница), символы
    return struct.pack("<HB", len(s), 0) + s.encode("latin-1")


def _biff_workbook(sourcekey: str = "RWTC") -> bytes:
    strings = ["Sourcekey", sourcekey, "Date", "Cushing, OK WTI Spot Price FOB (Dollars per Barrel)",
               "Release Date:", "12/2/2026", "Next Release Date:", "12/9/2026"]
    si = {s: i for i, s in enumerate(strings)}
    body = b"".join(_ustr16(s) for s in strings)
    # SST разрезан: последняя строка «12/9/2026» продолжается в CONTINUE (первый байт CONTINUE — флаг кодировки)
    cut = len(body) - 4
    sst = _rec(0x00FC, struct.pack("<ii", len(strings), len(strings)) + body[:cut]) + \
        _rec(0x003C, b"\x00" + body[cut:])
    bof_g = _rec(0x0809, struct.pack("<HH", 0x0600, 0x0005) + b"\x00" * 12)
    bof_s = _rec(0x0809, struct.pack("<HH", 0x0600, 0x0010) + b"\x00" * 12)
    eof = _rec(0x000A, b"")

    def labelsst(r, c, s):
        return _rec(0x00FD, struct.pack("<HHHI", r, c, 0, si[s]))

    def number(r, c, v):
        return _rec(0x0203, struct.pack("<HHHd", r, c, 0, v))

    def rk_int(v, div100=False):
        return (v << 2) | 2 | (1 if div100 else 0)

    contents = bof_s + labelsst(8, 1, "Release Date:") + labelsst(8, 2, "12/2/2026") + \
        labelsst(9, 1, "Next Release Date:") + labelsst(9, 2, "12/9/2026") + eof
    data1 = (bof_s + labelsst(1, 0, "Sourcekey") + labelsst(1, 1, sourcekey) + labelsst(2, 0, "Date")
             + labelsst(2, 1, strings[3])
             + number(3, 0, 46356.0) + number(3, 1, 85.5)                                       # 2026-11-30
             + _rec(0x027E, struct.pack("<HHHI", 4, 0, 0, rk_int(46357))) + number(4, 1, 86.72)  # 2026-12-01
             + _rec(0x00BD, struct.pack("<HH", 5, 0) + struct.pack("<HI", 0, rk_int(46358))
                    + struct.pack("<HI", 0, rk_int(8725, True)) + struct.pack("<H", 1))           # 2026-12-02, 87.25
             + number(6, 0, 46359.0) + eof)                                                     # дата без значения

    def globals_(off_contents, off_data):
        bs = b""
        for name, off in (("Contents", off_contents), ("Data 1", off_data)):
            bs += _rec(0x0085, struct.pack("<IBBBB", off, 0, 0, len(name), 0) + name.encode("latin-1"))
        return bof_g + _rec(0x0022, struct.pack("<H", 0)) + bs + sst + eof

    g_len = len(globals_(0, 0))
    wb = globals_(g_len, g_len + len(contents)) + contents + data1
    return wb + b"\x00" * max(0, 4096 - len(wb))               # не меньше порога mini-stream


def _ole2(stream: bytes, name: str = "Workbook") -> bytes:
    ssz, size = 512, len(stream)
    n = (size + ssz - 1) // ssz
    stream = stream + b"\x00" * (n * ssz - len(stream))
    hdr = (b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00" * 16 + struct.pack("<HHHHH", 0x3E, 3, 0xFFFE, 9, 6)
           + b"\x00" * 6 + struct.pack("<IIIIIIIII", 0, 1, 1, 0, 4096, 0xFFFFFFFE, 0, 0xFFFFFFFE, 0)
           + struct.pack("<109I", 0, *([0xFFFFFFFF] * 108)))
    fat = [0xFFFFFFFD, 0xFFFFFFFE] + [3 + i if i < n - 1 else 0xFFFFFFFE for i in range(n)]
    fat += [0xFFFFFFFF] * (128 - len(fat))

    def entry(nm, typ, start, size):
        raw = nm.encode("utf-16-le") + b"\x00\x00"
        e = raw + b"\x00" * (64 - len(raw)) + struct.pack("<HBB", len(raw), typ, 1)
        e += struct.pack("<III", 0xFFFFFFFF, 0xFFFFFFFF, 0xFFFFFFFF) + b"\x00" * 16 + b"\x00" * 4 + b"\x00" * 16
        e += struct.pack("<III", start, size, 0)
        return e

    d = entry("Root Entry", 5, 0xFFFFFFFE, 0) + entry(name, 2, 2, size)
    d = d.ljust(ssz, b"\x00")
    return hdr + struct.pack("<128I", *fat) + d + stream


XLS_WTI = _ole2(_biff_workbook("RWTC"))
XLS_WRONG_KEY = _ole2(_biff_workbook("RBRTE"))


# --------------------------------------------------------------------------- подменная сеть
class Net:
    def __init__(self, routes: dict):
        self.routes = dict(routes)        # подстрока URL → тело ответа
        self.calls: list[str] = []

    def __call__(self, req, timeout):
        url = req.full_url
        self.calls.append(url)
        for key, body in self.routes.items():
            if key in url:
                return 200, {}, body() if callable(body) else body
        raise AssertionError(f"запрос к неожиданному адресу {url}")


def default_routes() -> dict:
    return {"daily_treasury_real_yield_curve": TSY_REAL, "daily_treasury_yield_curve": TSY_NOM,
            "60f32914ab61dfab590e0e470153e3ae": H10_RATES, "122e3bcb627e8e53f1bf72a1a09cfb81": H10_IDX,
            "data-api.ecb.europa.eu": ECB_CSV, "RWTCd.xls": XLS_WTI, "RBRTEd.xls": XLS_WTI,     # по ссылке Brent — чужой файл
            "commodity-markets": WB_PAGE, "CMO-Historical-Data-Monthly.xlsx": _xlsx()}


def setup(routes=None, clock=None):
    net = Net(routes or default_routes())
    clock = clock or Clock()
    sleeps: list[float] = []
    f = Fetcher(clock=clock, sleep=sleeps.append, opener=net)
    return f, MacroStore(), net, clock, sleeps


T_MS = int(T_FETCH * 1000)


# --------------------------------------------------------------------------- тесты
class Instruments(unittest.TestCase):
    def test_catalog_consistent_and_backward_compatible(self):
        from market_data.adapters import gemini
        self.assertEqual(set(gemini.SYMBOLS), {"BTCUSD", "ETHUSD", "SOLUSD"})        # крипто-контур не тронут
        for sym in gemini.SYMBOLS:
            i = instruments.get(f"GEMINI_{sym}")
            self.assertEqual((i.asset_class, i.price_nature, i.venue, i.series_id), ("crypto", "executable",
                                                                                     "Gemini", None))
        for i in instruments.CATALOG:
            i.validate()
            if i.series_id:                                                          # ряд → описанный источник
                self.assertIn(i.source, sources.SOURCES)
        series = set(instruments.BY_SERIES)
        for mapping in (*treasury.CURVES.values(), *h10.PACKAGES.values()):
            self.assertTrue(set(mapping.values()) <= series)
        self.assertTrue(set(eia.FILES) <= series)
        self.assertTrue({sid for sid, _ in worldbank.COLUMNS.values()} <= series)
        self.assertTrue(set(ecb.CURRENCIES.values()) <= series)

    def test_gold_family_never_mixed(self):
        wb_gold, paxg = instruments.get("WB_GOLD_M"), instruments.get("GEMINI_PAXGUSD")
        self.assertEqual(paxg.instrument_type, "token")
        self.assertNotEqual(paxg.underlying, "gold")
        self.assertTrue(instruments.same_underlying_family(wb_gold, paxg))          # справочно связаны…
        with self.assertRaises(instruments.InstrumentMixError):                     # …но не подставляются
            instruments.require_same(wb_gold, paxg)
        common = dict(asset_class="precious_metals", underlying="gold", source="x", series_id=None,
                      quote_currency="USD", unit="USD/troy oz", value_kind="price", data_frequency="delayed",
                      observation_frequency="daily", timezone="America/New_York", calendar="c", sessions="s",
                      publication_note="p")
        spot = instruments.Instrument("XAU_SPOT", "gold spot", instrument_type="spot", venue="OTC London",
                                      price_nature="indicative", aggregation="point", **common)
        fut = instruments.Instrument("GC_FRONT", "gold futures", instrument_type="futures", venue="COMEX",
                                     price_nature="indicative", aggregation="daily_close", contract_multiplier=100,
                                     tick_size=0.1, roll_rule="front month, roll 3 days before FND", **common)
        etf = instruments.Instrument("GLD", "gold ETF", instrument_type="etf", venue="NYSE Arca",
                                     price_nature="indicative", aggregation="daily_close", has_dividends=False,
                                     **{**common, "asset_class": "equities", "unit": "USD/share"})
        for x in (spot, fut, etf):
            x.validate()
        family = [spot, fut, etf, wb_gold, paxg]
        for a in family:
            for b in family:
                if a is not b:
                    with self.assertRaises(instruments.InstrumentMixError):
                        instruments.require_same(a, b)
        self.assertIs(instruments.require_same("WB_GOLD_M", "WB_GOLD_M"), wb_gold)
        with self.assertRaises(instruments.InstrumentError):                         # фьючерс без экспирации/ролла
            instruments.Instrument("GC_BAD", "x", instrument_type="futures", venue="COMEX", price_nature="indicative",
                                   aggregation="daily_close", **common).validate()
        with self.assertRaises(instruments.InstrumentError):                         # среднее не бывает исполнимым
            instruments.Instrument("BAD", "x", instrument_type="spot", venue="v", price_nature="executable",
                                   aggregation="monthly_average", **{**common, "observation_frequency": "monthly"}
                                   ).validate()

    def test_fx_fixings_differ(self):
        with self.assertRaises(instruments.InstrumentMixError):
            instruments.require_same("ECB_EURUSD", "H10_EURUSD")

    def test_yield_is_not_a_price(self):
        y = instruments.get("UST_YLD_NOM_10Y")
        self.assertEqual((y.value_kind, y.instrument_type, y.unit), ("yield_pct", "yield", "percent"))
        t = instruments.return_transform(y)
        self.assertEqual((t["transform"], t["unit"], t["pct_return_allowed"]), ("diff_bp", "bp", False))
        self.assertAlmostEqual(instruments.change(y, 4.79, 4.86)["value"], 7.0, places=6)
        with self.assertRaises(instruments.InstrumentError):
            instruments.pct_return(y, 4.79, 4.86)
        p = instruments.get("EIA_WTI_SPOT")
        self.assertEqual(instruments.return_transform(p)["transform"], "log_return")
        self.assertAlmostEqual(instruments.pct_return(p, 80.0, 88.0), 0.1)
        self.assertIn("среднемесячные", instruments.return_transform("WB_GOLD_M")["note"])
        with self.assertRaises(instruments.InstrumentError):                         # доходность обязана быть yield
            instruments.Instrument(**{**y.to_dict(), "instrument_id": "BAD", "value_kind": "price"}).validate()

    def test_record_points_refuses_foreign_source(self):
        store = MacroStore()
        with self.assertRaises(instruments.InstrumentMixError):
            instruments.record_points(store, source="eia", fetch_id="f", known_by_ms=1, attribution="a",
                                      points=[("UST_YLD_NOM_10Y", "2026-12-04", 5.0)])
        with self.assertRaises(instruments.InstrumentError):                         # ряд вне каталога
            instruments.record_points(store, source="eia", fetch_id="f", known_by_ms=1, attribution="a",
                                      points=[("EIA_UNKNOWN", "2026-12-04", 5.0)])
        self.assertEqual(store.series_list(), [])


class Policy(unittest.TestCase):
    def test_statuses(self):
        for k in ("treasury", "eia", "worldbank", "ecb_data", "fed_board"):
            s = sources.SOURCES[k]
            self.assertEqual(s.status, "approved", k)
            self.assertTrue(s.terms and s.attribution and s.limits.get("requests_per_day"), k)
            self.assertTrue(all(t.startswith("https://") for t in s.terms))
        self.assertEqual(sources.SOURCES["fred"].status, "unavailable")
        self.assertEqual(sources.SOURCES["fred"].uses, ())
        self.assertEqual(sources.SOURCES["ecb"].status, "unavailable")              # запись регулятора не тронута
        self.assertIn("CC BY 4.0", sources.SOURCES["worldbank"].attribution)

    def test_refusals_happen_before_network(self):
        f, store, net, _, _ = setup()
        for key, url in (("fred", "https://fred.stlouisfed.org/graph/fredgraph.csv?id=DGS10"),
                         ("ecb", "https://data-api.ecb.europa.eu/service/data/EXR/D.USD.EUR.SP00.A"),
                         ("treasury", "https://evil.example/daily_treasury_yield_curve"),
                         ("eia", "https://www.eia.gov.evil.example/dnav/pet/hist_xls/RWTCd.xls"),
                         ("worldbank", "https://evil.example/CMO-Historical-Data-Monthly.xlsx"),
                         ("ecb_data", "https://www.ecb.europa.eu/stats/x"),
                         ("fed_board", "https://fred.stlouisfed.org/x"),
                         ("cboe", "https://cdn.cboe.com/api/global/us_indices/daily_prices/VIX_History.csv")):
            with self.assertRaises(sources.SourceDenied, msg=key):
                f.fetch(key, url)
        self.assertEqual(net.calls, [])

    def test_worldbank_link_discovery_only_official_host(self):
        self.assertEqual(worldbank.find_monthly_url(WB_PAGE), WB_URL)
        with self.assertRaises(worldbank.WBParseError):
            worldbank.find_monthly_url(b'<a href="https://evil.example/CMO-Historical-Data-Monthly.xlsx">')

    def test_quota_and_interval_respected(self):
        f, store, net, clock, sleeps = setup()
        lim = sources.SOURCES["eia"].limits["requests_per_day"]
        for _ in range(lim - 1):
            f._take(sources.SOURCES["eia"])
        eia.collect(f, store, series=("EIA_WTI_SPOT",))                              # последний разрешённый
        self.assertEqual(len(net.calls), 1)
        with self.assertRaises(QuotaExceeded):
            eia.collect(f, store)
        self.assertEqual(len(net.calls), 1)                                          # сверх лимита — без сети
        f2, store2, net2, clock2, sleeps2 = setup()
        treasury.collect(f2, store2)
        self.assertEqual(len(net2.calls), 2)                                         # номинал + реал
        self.assertTrue(sleeps2 and sleeps2[0] <= sources.SOURCES["treasury"].limits["min_interval_s"])
        clock2.advance(86400)                                                        # новые сутки — новый лимит
        self.assertEqual(f2.used_today("treasury"), 0)


class Collectors(unittest.TestCase):
    def test_treasury_yields_stored_as_percent_and_as_of(self):
        f, store, net, clock, _ = setup()
        rep = treasury.collect(f, store, last_n=None)
        self.assertEqual(rep["value_kind"], "yield_pct")
        self.assertEqual(set(rep["series"]), {"UST_YLD_NOM_2Y", "UST_YLD_NOM_5Y", "UST_YLD_NOM_10Y",
                                              "UST_YLD_NOM_30Y", "UST_YLD_REAL_5Y", "UST_YLD_REAL_10Y",
                                              "UST_YLD_REAL_30Y"})
        self.assertTrue(all(s["value_kind"] == "yield_pct" for s in rep["series"].values()))
        self.assertEqual(rep["series"]["UST_YLD_NOM_30Y"]["count"], 1)              # пустая ячейка не стала нулём
        self.assertIsNone(store.value_as_of("UST_YLD_NOM_30Y", "2026-12-03", T_MS + 10))
        v = store.value_as_of("UST_YLD_NOM_10Y", "2026-12-04", T_MS)
        self.assertEqual((v["value"], v["known_by_ms"], v["publication_basis"], v["source"]),
                         (5.01, T_MS, "unknown", "treasury"))                        # 5.01 %, а не 0.0501
        self.assertIsNone(store.value_as_of("UST_YLD_NOM_10Y", "2026-12-04", T_MS - 1))   # до получения неизвестно
        self.assertEqual(store.latest_as_of("UST_YLD_REAL_10Y", T_MS)["period"], "2026-12-04")
        self.assertIn("2026", rep["url"])
        # пересмотр: позже пришло другое значение — старая версия остаётся видна на старый момент времени
        clock.advance(3600)
        net.routes["daily_treasury_yield_curve"] = TSY_NOM.replace(b",5.01,", b",5.02,")
        rep2 = treasury.collect(f, store, last_n=None)
        self.assertEqual(rep2["revisions"], 1)
        self.assertEqual(store.value_as_of("UST_YLD_NOM_10Y", "2026-12-04", T_MS)["value"], 5.01)
        self.assertEqual(store.value_as_of("UST_YLD_NOM_10Y", "2026-12-04", T_MS + 3600_000)["value"], 5.02)

    def test_treasury_bad_file_logged_and_raised(self):
        f, store, _, _, _ = setup({"daily_treasury": b'Date,"1 Mo"\r\n12/04/2026,4.28\r\n'})
        with self.assertRaises(treasury.TreasuryParseError):
            treasury.collect(f, store)
        self.assertEqual(store.fetches()[0]["status"], "error")
        self.assertEqual(store.series_list(), [])

    def test_h10_direction_nd_and_index(self):
        f, store, net, _, _ = setup()
        rep = h10.collect(f, store, last_obs=10)
        self.assertEqual(len(net.calls), 2)
        self.assertTrue(all("lastobs=10" in u for u in net.calls))
        self.assertEqual(rep["nd_skipped"]["H10_EURUSD"], 1)                          # ND не записан
        self.assertEqual(store.latest_as_of("H10_EURUSD", T_MS)["value"], 1.0894)    # USD за EUR
        self.assertEqual(store.latest_as_of("H10_USDJPY", T_MS)["value"], 159.28)    # JPY за USD
        self.assertNotIn("H10_USDCAD", store.series_list())                         # лишние валюты не пишутся
        self.assertEqual(rep["meta"]["H10_USD_BROAD_NOMINAL"]["unit"], "Index:_1997_Jan_100")
        self.assertEqual(instruments.for_series("H10_USD_BROAD_NOMINAL").value_kind, "index_level")
        self.assertEqual(instruments.for_series("H10_USDJPY").unit, "JPY per USD")
        bad = H10_RATES.replace(b"RXI_N.B.SZ", b"RXI_N.B.XX")
        with self.assertRaises(h10.H10ParseError):
            h10.parse_csv(bad, h10.PACKAGES["60f32914ab61dfab590e0e470153e3ae"])

    def test_ecb_reference_rates(self):
        f, store, net, _, _ = setup()
        rep = ecb.collect(f, store, last_n=5)
        self.assertEqual(len(net.calls), 1)
        self.assertIn("D.USD+GBP+JPY+CHF.EUR.SP00.A", net.calls[0])
        self.assertEqual(rep["values_seen"], 3)                                      # пустое значение GBP пропущено
        self.assertEqual(store.latest_as_of("ECB_EURUSD", T_MS)["value"], 1.0865)
        self.assertEqual(store.latest_as_of("ECB_EURUSD", T_MS)["attribution"], "Source: ECB statistics")
        self.assertEqual(instruments.for_series("ECB_EURUSD").price_nature, "reference")

    def test_eia_xls_stdlib_parser(self):
        p = eia.parse_spot_xls(XLS_WTI, "EIA_WTI_SPOT", "RWTC")
        self.assertEqual(p["points"], [("EIA_WTI_SPOT", "2026-11-30", 85.5), ("EIA_WTI_SPOT", "2026-12-01", 86.72),
                                       ("EIA_WTI_SPOT", "2026-12-02", 87.25)])       # NUMBER, RK, MULRK
        self.assertEqual((p["release_date"], p["next_release_date"]), ("2026-12-02", "2026-12-09"))  # SST+CONTINUE
        self.assertIn("Cushing", p["header"])
        with self.assertRaises(eia.XLSParseError):
            eia.parse_spot_xls(XLS_WRONG_KEY, "EIA_WTI_SPOT", "RWTC")
        with self.assertRaises(eia.XLSParseError):
            eia.read_xls(b"<html>not xls</html>")

    def test_eia_collect_release_version_and_wrong_file(self):
        f, store, net, _, _ = setup()
        rep = eia.collect(f, store, series=("EIA_WTI_SPOT",))
        self.assertEqual(rep["values_seen"], 3)
        row = store.latest_as_of("EIA_WTI_SPOT", T_MS)
        self.assertEqual((row["data_version"], row["value"]), ("2026-12-02", 87.25))
        self.assertEqual(row["attribution"], "Source: U.S. Energy Information Administration (Dec 2026)")
        self.assertEqual(instruments.for_series("EIA_HENRYHUB_SPOT").unit, "USD/MMBtu")
        with self.assertRaises(eia.XLSParseError):                                   # RBRTEd.xls с чужим ключом
            eia.collect(f, store, series=("EIA_BRENT_SPOT",))
        self.assertNotIn("EIA_BRENT_SPOT", store.series_list())

    def test_worldbank_monthly(self):
        f, store, net, _, _ = setup()
        rep = worldbank.collect(f, store)
        self.assertEqual(len(net.calls), 2)
        self.assertEqual(net.calls[1], WB_URL)
        self.assertEqual(rep["data_version"], "2026-12-02")
        self.assertFalse(rep["palladium_present"])
        gold = store.series_as_of("WB_GOLD_M", T_MS)
        self.assertEqual([g["period"] for g in gold], ["2026-10", "2026-11"])
        self.assertEqual(rep["series"]["WB_COFFEE_ROBUSTA_M"]["count"], 1)          # «…» не стал нулём
        self.assertNotIn("WB_CRUDE_OIL_WTI_M", store.series_list())
        i = instruments.for_series("WB_GOLD_M")
        self.assertEqual((i.aggregation, i.unit, i.asset_class), ("monthly_average", "USD/troy oz",
                                                                  "precious_metals"))
        with self.assertRaises(worldbank.WBParseError):                              # смена единицы — стоп
            worldbank.parse_monthly(_xlsx({"Gold": "($/kg)"}))
        self.assertTrue(worldbank.parse_monthly(_xlsx(palladium=True))["palladium_present"])
        one = worldbank.collect(f, store, url=WB_URL)                                # готовая ссылка — 1 запрос
        self.assertEqual(one["new_vintages"], 0)
        self.assertEqual(len(net.calls), 3)

    def test_fred_local_import_only(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
            p = os.path.join(d, "DGS10.csv")
            with open(p, "w", encoding="utf-8") as fh:
                fh.write("observation_date,DGS10\n2026-12-03,5.08\n2026-12-04,.\n2026-12-07,5.01\n")
            store = MacroStore()
            rep = fred.import_local_csv(p, store, "DGS10", known_by_ms=T_MS)
            self.assertEqual((rep["values_seen"], rep["latest_period"], rep["server_use"]), (2, "2026-12-07", False))
            self.assertEqual(store.latest_as_of("FRED_DGS10", T_MS)["source"], "fred_local")
            with self.assertRaises(fred.FredImportError):
                fred.parse_csv("DATE,DGS2\n2026-12-03,4.8\n", "DGS10")
        self.assertFalse(sources.allowed("fred", "collect"))


class Hygiene(unittest.TestCase):
    def test_no_forbidden_words_and_no_network_libs(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        for rel in ("corp/instruments.py", "corp/collectors/treasury.py", "corp/collectors/h10.py",
                    "corp/collectors/eia.py", "corp/collectors/worldbank.py", "corp/collectors/ecb.py",
                    "corp/collectors/fred.py"):
            with open(os.path.join(root, rel), encoding="utf-8") as fh:
                text = fh.read()
            for w in ("покупай", "продавай", "входи", "сигнал", "testnet", "place_order", "api_key", "requests"):
                self.assertNotIn(w, text.lower(), rel)
            if rel.endswith("fred.py"):                                              # локальный импорт без сети
                for w in ("urllib", "fetcher", ".fetch(", "http.client", "socket"):
                    self.assertNotIn(w, text)


if __name__ == "__main__":
    unittest.main()
