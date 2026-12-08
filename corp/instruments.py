"""Универсальная модель инструмента для нескольких классов активов (multi-asset).

Зачем: одно и то же слово («золото», «нефть», «евро») означает разные инструменты с разной природой цены,
временем публикации и способом считать изменения. Каталог фиксирует эти различия, а проверки ниже не дают
их смешать:

- золото спот, фьючерс на золото, ETF на золото, среднемесячная справочная цена Всемирного банка и токен PAXG —
  РАЗНЫЕ инструменты; ни один не подставляется вместо другого (PAXG — токен, обеспеченный золотом, а не спот);
- доходность — не цена: `value_kind = "yield_pct"`, изменение считается в базисных пунктах (разность уровней),
  а не в процентах от уровня. `pct_return` для доходности отказывает;
- курс ЕЦБ (около 14:10 CET) и курс H.10 (полдень в Нью-Йорке) для одной пары — разные фиксации, разные ряды;
- среднемесячная цена — не цена закрытия дня и не котировка, по которой можно совершить сделку.

Каталог содержит только то, что реально собирается (corp/collectors/*), плюс существующие крипто-котировки
Gemini (BTC/ETH/SOL — собираются в market_data, код крипто-контура не меняется) и токен PAXG как отдельный
инструмент (пока не собирается). Ряды MacroStore связаны с инструментами через `series_id`.
"""
from __future__ import annotations

import math
from dataclasses import asdict, dataclass

ASSET_CLASSES = ("crypto", "precious_metals", "energy", "equities", "indices", "forex", "fixed_income",
                 "commodities")
INSTRUMENT_TYPES = ("spot", "futures", "etf", "index", "fx_rate", "yield", "token", "reference_price")
VALUE_KINDS = ("price", "yield_pct", "fx_rate", "index_level")
DATA_FREQUENCIES = ("realtime", "delayed", "eod", "weekly", "monthly", "historical")
OBSERVATION_FREQUENCIES = ("tick", "daily", "monthly")
PRICE_NATURES = ("indicative", "reference", "executable")
AGGREGATIONS = ("point", "daily_fixing", "daily_close", "daily_assessment", "monthly_average")


class InstrumentError(Exception):
    pass


class InstrumentMixError(InstrumentError):
    """Попытка смешать разные инструменты (подставить один вместо другого или сравнить как одно и то же)."""


@dataclass(frozen=True)
class Instrument:
    instrument_id: str               # уникальный ключ каталога
    name: str
    asset_class: str
    instrument_type: str
    underlying: str                  # что именно измеряется (для объяснений; НЕ основание для подстановки)
    venue: str                       # площадка или публикатор
    source: str                      # ключ Source Policy (corp/sources.py или market_data/source_policy.py)
    series_id: str | None            # ряд MacroStore; None — хранится в другом контуре (крипто)
    quote_currency: str
    unit: str                        # например "USD/troy oz", "USD/bbl", "USD/MMBtu", "percent"
    value_kind: str
    data_frequency: str              # класс обновления: realtime | delayed | eod | weekly | monthly | historical
    observation_frequency: str       # частота самих наблюдений: tick | daily | monthly
    price_nature: str                # indicative | reference | executable
    aggregation: str                 # point | daily_fixing | daily_close | daily_assessment | monthly_average
    timezone: str
    calendar: str
    sessions: str
    publication_note: str            # когда и как значение становится известным
    base_currency: str | None = None
    contract_multiplier: float | None = None
    tick_size: float | None = None
    expiry: str | None = None        # для фьючерсов
    roll_rule: str | None = None     # для непрерывных фьючерсных рядов
    has_dividends: bool = False
    has_splits: bool = False
    collector: str | None = None     # модуль:функция сборщика; None — не собирается
    notes: str = ""

    def validate(self) -> None:
        for field, allowed_values in (("asset_class", ASSET_CLASSES), ("instrument_type", INSTRUMENT_TYPES),
                                      ("value_kind", VALUE_KINDS), ("data_frequency", DATA_FREQUENCIES),
                                      ("observation_frequency", OBSERVATION_FREQUENCIES),
                                      ("price_nature", PRICE_NATURES), ("aggregation", AGGREGATIONS)):
            if getattr(self, field) not in allowed_values:
                raise InstrumentError(f"{self.instrument_id}: {field}={getattr(self, field)!r} вне {allowed_values}")
        if (self.value_kind == "yield_pct") != (self.instrument_type == "yield"):
            raise InstrumentError(f"{self.instrument_id}: доходность — только instrument_type=yield и наоборот")
        if self.value_kind == "yield_pct" and self.unit != "percent":
            raise InstrumentError(f"{self.instrument_id}: доходность хранится в процентах годовых")
        if self.instrument_type == "fx_rate" and self.value_kind != "fx_rate":
            raise InstrumentError(f"{self.instrument_id}: курс валют — value_kind=fx_rate")
        if self.instrument_type == "futures" and not (self.expiry or self.roll_rule):
            raise InstrumentError(f"{self.instrument_id}: фьючерс без экспирации или правила ролла")
        if self.instrument_type != "futures" and (self.expiry or self.roll_rule):
            raise InstrumentError(f"{self.instrument_id}: экспирация/ролл только у фьючерсов")
        if self.price_nature == "executable" and self.aggregation != "point":
            raise InstrumentError(f"{self.instrument_id}: агрегированное значение не может быть исполнимой ценой")
        if self.aggregation == "monthly_average" and self.observation_frequency != "monthly":
            raise InstrumentError(f"{self.instrument_id}: среднемесячное значение — только месячные наблюдения")

    def to_dict(self) -> dict:
        return asdict(self)


# --------------------------------------------------------------------------- каталог
_US_FED_CAL = "US federal business days (SIFMA bond market calendar for Treasury)"


def _ust(tenor: str, real: bool) -> Instrument:
    kind = "REAL" if real else "NOM"
    title = "TIPS real par yield" if real else "Treasury par yield (nominal)"
    return Instrument(
        f"UST_YLD_{kind}_{tenor}", f"U.S. {title}, {tenor}", "fixed_income", "yield",
        f"us_treasury_{'tips_' if real else ''}{tenor.lower()}_par_yield", "U.S. Treasury (par yield curve)",
        "treasury", f"UST_YLD_{kind}_{tenor}", "USD", "percent", "yield_pct", "eod", "daily", "reference",
        "daily_close", "America/New_York", _US_FED_CAL, "один раз за рабочий день",
        "кривая строится по индикативным котировкам на закрытие (bid), которые NY Fed собирает около 15:30 ET; "
        "время размещения файла Treasury не сообщает — известно с момента получения",
        collector="corp.collectors.treasury:collect",
        notes="модельная par-доходность кривой, а не доходность конкретного выпуска; не цена облигации")


def _h10(iid: str, name: str, base: str, quote: str, ddp_id: str) -> Instrument:
    return Instrument(
        iid, name, "forex", "fx_rate", f"{base}/{quote}", "Federal Reserve Board H.10 (noon buying rates, NY)",
        "fed_board", iid, quote, f"{quote} per {base}", "fx_rate", "weekly", "daily", "reference", "daily_fixing",
        "America/New_York", "US federal business days", "фиксация около полудня по Нью-Йорку",
        "noon buying rates in New York, заверены NY Fed для таможенных целей; выпуск H.10 еженедельный (данные "
        "прошлой недели), поэтому значение за день становится известно с задержкой до недели",
        base_currency=base, collector="corp.collectors.h10:collect", notes=f"DDP {ddp_id}")


def _ecb(quote: str) -> Instrument:
    return Instrument(
        f"ECB_EUR{quote}", f"ECB euro reference rate EUR/{quote}", "forex", "fx_rate", f"EUR/{quote}",
        "European Central Bank (euro foreign exchange reference rates)", "ecb_data", f"ECB_EUR{quote}", quote,
        f"{quote} per EUR", "fx_rate", "eod", "daily", "reference", "daily_fixing", "Europe/Berlin",
        "TARGET working days", "концертация около 14:10 CET",
        "публикация обычно около 16:00 CET по рабочим дням TARGET; ЕЦБ публикует курсы только для информации и "
        "настоятельно не рекомендует использовать их для сделок",
        base_currency="EUR", collector="corp.collectors.ecb:collect",
        notes="другая фиксация, чем H.10: ECB_EURUSD и H10_EURUSD — разные ряды, не подставляются друг вместо друга")


def _eia(iid: str, name: str, underlying: str, unit: str, key: str) -> Instrument:
    return Instrument(
        iid, name, "energy", "reference_price", underlying, "U.S. EIA (spot prices)", "eia", iid, "USD", unit,
        "price", "weekly", "daily", "reference", "daily_assessment", "America/New_York", "US business days",
        "дневная оценка спот-цены",
        "дневные значения, файл обновляется еженедельно (Release Date / Next Release Date в листе Contents); "
        "время суток оценки в файле не указано",
        collector="corp.collectors.eia:collect",
        notes=f"EIA sourcekey {key}; спот-оценка, не фьючерс NYMEX/ICE и не исполнимая котировка")


def _wb(iid: str, name: str, asset_class: str, underlying: str, unit: str, column: str) -> Instrument:
    return Instrument(
        iid, name, asset_class, "reference_price", underlying, "World Bank Commodity Markets (Pink Sheet)",
        "worldbank", iid, "USD", unit, "price", "monthly", "monthly", "reference", "monthly_average", "UTC",
        "calendar months", "нет торговых сессий: среднее за месяц",
        "среднемесячная цена в номинальных долларах США; файл обновляется примерно раз в месяц (строка "
        "«Updated on …»); значение месяца известно только после его окончания и выхода файла",
        collector="corp.collectors.worldbank:collect",
        notes=f"колонка Pink Sheet «{column}»; не спот на дату и не фьючерс")


def _gemini(sym: str, base: str) -> Instrument:
    return Instrument(
        f"GEMINI_{sym}", f"{base}/USD spot on Gemini", "crypto", "spot", base.lower(), "Gemini", "gemini", None,
        "USD", f"USD per {base}", "price", "realtime", "tick", "executable", "point", "UTC", "24/7",
        "круглосуточно",
        "котировка площадки в реальном времени (лучшие цены книги и сделки); хранится в market_data, а не в "
        "MacroStore", base_currency=base, collector="market_data.adapters.gemini",
        notes="рынок в USD: USD ≠ USDT; существующий крипто-контур не меняется")


CATALOG: tuple[Instrument, ...] = (
    # fixed income: доходности Treasury (проценты годовых)
    *(_ust(t, False) for t in ("2Y", "5Y", "10Y", "30Y")),
    *(_ust(t, True) for t in ("5Y", "10Y", "30Y")),
    # forex: H.10 (Совет ФРС)
    _h10("H10_EURUSD", "EUR/USD noon buying rate (H.10)", "EUR", "USD", "RXI$US_N.B.EU"),
    _h10("H10_GBPUSD", "GBP/USD noon buying rate (H.10)", "GBP", "USD", "RXI$US_N.B.UK"),
    _h10("H10_USDJPY", "USD/JPY noon buying rate (H.10)", "USD", "JPY", "RXI_N.B.JA"),
    _h10("H10_USDCHF", "USD/CHF noon buying rate (H.10)", "USD", "CHF", "RXI_N.B.SZ"),
    Instrument(
        "H10_USD_BROAD_NOMINAL", "Nominal Broad Dollar Index (H.10)", "indices", "index",
        "usd_trade_weighted_broad", "Federal Reserve Board H.10", "fed_board", "H10_USD_BROAD_NOMINAL", "USD",
        "index (база — как в заголовке файла DDP)", "index_level", "weekly", "daily", "reference", "daily_fixing",
        "America/New_York", "US federal business days", "дневное значение индекса",
        "выпуск H.10 еженедельный; база индекса указана в строке Unit файла (сохраняется в отчёте сборщика)",
        collector="corp.collectors.h10:collect",
        notes="DDP JRXWTFB_N.B; взвешенный по торговле индекс доллара, не котировка DXY (ICE)"),
    # forex: ECB
    *(_ecb(q) for q in ("USD", "GBP", "JPY", "CHF")),
    # energy: EIA
    _eia("EIA_WTI_SPOT", "WTI Cushing, OK spot price FOB", "crude_oil_wti", "USD/bbl", "RWTC"),
    _eia("EIA_BRENT_SPOT", "Europe Brent spot price FOB", "crude_oil_brent", "USD/bbl", "RBRTE"),
    _eia("EIA_HENRYHUB_SPOT", "Henry Hub natural gas spot price", "natural_gas_henry_hub", "USD/MMBtu",
         "RNGWHHD"),
    # precious metals / commodities: World Bank Pink Sheet (среднемесячные)
    _wb("WB_GOLD_M", "Gold, monthly average (Pink Sheet)", "precious_metals", "gold", "USD/troy oz", "Gold"),
    _wb("WB_SILVER_M", "Silver, monthly average (Pink Sheet)", "precious_metals", "silver", "USD/troy oz",
        "Silver"),
    _wb("WB_PLATINUM_M", "Platinum, monthly average (Pink Sheet)", "precious_metals", "platinum", "USD/troy oz",
        "Platinum"),
    _wb("WB_COPPER_M", "Copper, monthly average (Pink Sheet)", "commodities", "copper", "USD/mt", "Copper"),
    _wb("WB_ALUMINUM_M", "Aluminum, monthly average (Pink Sheet)", "commodities", "aluminum", "USD/mt",
        "Aluminum"),
    _wb("WB_WHEAT_US_HRW_M", "Wheat, US HRW, monthly average (Pink Sheet)", "commodities", "wheat_us_hrw",
        "USD/mt", "Wheat, US HRW"),
    _wb("WB_WHEAT_US_SRW_M", "Wheat, US SRW, monthly average (Pink Sheet)", "commodities", "wheat_us_srw",
        "USD/mt", "Wheat, US SRW"),
    _wb("WB_COFFEE_ARABICA_M", "Coffee, Arabica, monthly average (Pink Sheet)", "commodities", "coffee_arabica",
        "USD/kg", "Coffee, Arabica"),
    _wb("WB_COFFEE_ROBUSTA_M", "Coffee, Robusta, monthly average (Pink Sheet)", "commodities", "coffee_robusta",
        "USD/kg", "Coffee, Robusta"),
    # crypto: существующие котировки Gemini (без изменений крипто-кода)
    _gemini("BTCUSD", "BTC"),
    _gemini("ETHUSD", "ETH"),
    _gemini("SOLUSD", "SOL"),
    Instrument(
        "GEMINI_PAXGUSD", "PAX Gold token (PAXG/USD) on Gemini", "crypto", "token", "paxg_token", "Gemini",
        "gemini", None, "USD", "USD per PAXG token", "price", "realtime", "tick", "executable", "point", "UTC",
        "24/7", "круглосуточно",
        "котировка токена на площадке; публичный тикер /v1/pubticker/paxgusd отвечает, но сборщик не подключён",
        base_currency="PAXG", collector=None,
        notes="токен эмитента, обеспеченный золотом: несёт риски эмитента, хранения и площадки; это НЕ спот-цена "
              "золота и не подставляется вместо WB_GOLD_M или любого золотого инструмента"),
)

BY_ID: dict[str, Instrument] = {}
BY_SERIES: dict[str, Instrument] = {}


def _build() -> None:
    for inst in CATALOG:
        inst.validate()
        if inst.instrument_id in BY_ID:
            raise InstrumentError(f"дублирующийся инструмент {inst.instrument_id}")
        BY_ID[inst.instrument_id] = inst
        if inst.series_id is not None:
            if inst.series_id in BY_SERIES:
                raise InstrumentError(f"ряд {inst.series_id} привязан к двум инструментам")
            BY_SERIES[inst.series_id] = inst


_build()


def get(instrument_id: str) -> Instrument:
    try:
        return BY_ID[instrument_id]
    except KeyError:
        raise InstrumentError(f"инструмент {instrument_id} не описан в каталоге") from None


def for_series(series_id: str) -> Instrument:
    try:
        return BY_SERIES[series_id]
    except KeyError:
        raise InstrumentError(f"ряд {series_id} не привязан к инструменту каталога") from None


def by_source(source: str) -> list[Instrument]:
    return [i for i in CATALOG if i.source == source]


# --------------------------------------------------------------------------- запрет смешивания
def require_same(a: Instrument | str, b: Instrument | str) -> Instrument:
    """Значения двух рядов можно объединять (склеивать, подставлять, сравнивать как одно) только для одного и того же
    инструмента. Иначе — InstrumentMixError с объяснением различий."""
    a = get(a) if isinstance(a, str) else a
    b = get(b) if isinstance(b, str) else b
    if a.instrument_id == b.instrument_id and a == b:
        return a
    diffs = [f"{f}: {getattr(a, f)!r} ≠ {getattr(b, f)!r}"
             for f in ("asset_class", "instrument_type", "underlying", "venue", "unit", "value_kind",
                       "price_nature", "aggregation", "data_frequency")
             if getattr(a, f) != getattr(b, f)]
    raise InstrumentMixError(f"{a.instrument_id} и {b.instrument_id} — разные инструменты; подстановка запрещена"
                             + (f" ({'; '.join(diffs)})" if diffs else ""))


def same_underlying_family(a: Instrument, b: Instrument) -> bool:
    """Справочно: оба связаны с одним базовым активом (например, золото). Это НЕ разрешение на подстановку —
    для объединения значений используется только require_same()."""
    fam = {"paxg_token": "gold"}
    return fam.get(a.underlying, a.underlying) == fam.get(b.underlying, b.underlying)


# --------------------------------------------------------------------------- изменения и доходности
def return_transform(inst: Instrument | str) -> dict:
    """Какое преобразование использовать для изменений значения инструмента."""
    inst = get(inst) if isinstance(inst, str) else inst
    if inst.value_kind == "yield_pct":
        return {"instrument_id": inst.instrument_id, "transform": "diff_bp", "unit": "bp",
                "formula": "(y_t - y_{t-1}) * 100", "pct_return_allowed": False,
                "note": "доходность — не цена: изменение в базисных пунктах, процентная «доходность доходности» "
                        "не считается"}
    if inst.value_kind == "fx_rate":
        return {"instrument_id": inst.instrument_id, "transform": "log_return", "unit": "ratio",
                "formula": "ln(x_t / x_{t-1})", "pct_return_allowed": True,
                "note": f"изменение стоимости {inst.base_currency} в {inst.quote_currency}; направление котировки "
                        f"({inst.unit}) не переворачивается молча"}
    note = "среднемесячные значения: изменение месяц к месяцу средних, не доходность позиции" \
        if inst.aggregation == "monthly_average" else "изменение уровня цены/индекса"
    return {"instrument_id": inst.instrument_id, "transform": "log_return", "unit": "ratio",
            "formula": "ln(p_t / p_{t-1})", "pct_return_allowed": True, "note": note}


def change(inst: Instrument | str, prev: float, cur: float) -> dict:
    """Изменение между двумя значениями ОДНОГО инструмента в правильных единицах."""
    t = return_transform(inst)
    if t["transform"] == "diff_bp":
        return {"value": round((float(cur) - float(prev)) * 100.0, 6), "unit": "bp", "transform": "diff_bp"}
    if prev is None or float(prev) <= 0 or float(cur) <= 0:
        raise InstrumentError("логарифмическое изменение требует положительных значений")
    return {"value": math.log(float(cur) / float(prev)), "unit": "log_return", "transform": "log_return"}


def pct_return(inst: Instrument | str, prev: float, cur: float) -> float:
    """Процентное изменение уровня. Для доходностей запрещено (используйте change() → базисные пункты)."""
    t = return_transform(inst)
    if not t["pct_return_allowed"]:
        raise InstrumentError(f"{t['instrument_id']}: для доходности процентное изменение не считается — "
                              "используйте change() в базисных пунктах")
    if float(prev) == 0:
        raise InstrumentError("деление на ноль")
    return float(cur) / float(prev) - 1.0


def catalog_table() -> list[dict]:
    return [i.to_dict() for i in CATALOG]


# --------------------------------------------------------------------------- запись наблюдений сборщиками
def record_points(store, *, source: str, fetch_id: str, known_by_ms: int, attribution: str, points,
                  data_version: str | None = None) -> dict:
    """Записать наблюдения (series_id, period, value) в MacroStore с проверкой по каталогу.

    - ряд обязан быть привязан к инструменту каталога, а источник инструмента — совпадать с источником загрузки
      (значение одного публикатора не попадёт в ряд другого);
    - known_by_ms — время получения (честный as-of), publication_basis = "unknown": время публикации конкретного
      значения источники не сообщают;
    - нечисловые и бесконечные значения не записываются (пропуск источника — не ноль)."""
    seen = new = rev = 0
    per: dict[str, dict] = {}
    for sid, period, value in points:
        inst = for_series(sid)
        if inst.source != source:
            raise InstrumentMixError(f"ряд {sid} принадлежит источнику {inst.source}, а не {source}")
        v = float(value)
        if not math.isfinite(v):
            raise InstrumentError(f"{sid} {period}: нечисловое значение")
        res = store.record(series=sid, period=period, value=v, source=source, fetch_id=fetch_id,
                           known_by_ms=int(known_by_ms), attribution=attribution, footnotes=[],
                           publication_basis="unknown", data_version=data_version)
        seen += 1
        new += res == "new"
        rev += res == "revision"
        s = per.setdefault(sid, {"instrument_id": inst.instrument_id, "value_kind": inst.value_kind,
                                 "unit": inst.unit, "count": 0, "first_period": period, "latest_period": period})
        s["count"] += 1
        s["first_period"] = min(s["first_period"], period)
        s["latest_period"] = max(s["latest_period"], period)
    return {"values_seen": seen, "new_vintages": new, "revisions": rev, "series": per}
