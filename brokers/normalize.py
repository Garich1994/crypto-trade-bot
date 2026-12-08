"""Нормализованная котировка брокера с происхождением. Без происхождения значение не создаётся.

Котировки разных площадок одного инструмента — разные объекты (`listing_id` = символ@брокер:сервер). Сравнение
площадок — отдельный расчёт (`compare`), а не «средняя цена».
"""
from __future__ import annotations

import math
import time
from dataclasses import asdict, dataclass, field

#: природа инструмента у площадки
NATURES = ("forex_otc", "cfd", "futures", "exchange_stock", "etf", "index", "option", "bond", "crypto_otc",
           "collateral", "unknown")
PRICE_NATURES = ("executable_demo", "indicative", "reference")
FEEDS = ("realtime", "delayed", "eod")


class ProvenanceError(ValueError):
    pass


@dataclass(frozen=True)
class NormalizedQuote:
    listing_id: str             # SYMBOL@broker:server — уникально для площадки
    broker_id: str              # mt5 | alpaca | …
    server: str                 # MetaQuotes-Demo | iex | …
    venue_symbol: str
    nature: str
    bid: float | None
    ask: float | None
    last: float | None
    ts_source_ms: int           # время источника (UTC, после поправки часового пояса сервера)
    ts_received_ms: int
    price_nature: str           # executable_demo — цена учебного исполнения у этой площадки, не рынка в целом
    feed: str
    adapter_version: str
    currency: str | None = None
    notes: tuple[str, ...] = field(default_factory=tuple)

    def __post_init__(self):
        for k in ("listing_id", "broker_id", "server", "venue_symbol", "adapter_version"):
            if not getattr(self, k):
                raise ProvenanceError(f"котировка без происхождения: пустое поле {k}")
        if self.nature not in NATURES:
            raise ProvenanceError(f"природа {self.nature!r} не из {NATURES}")
        if self.price_nature not in PRICE_NATURES or self.feed not in FEEDS:
            raise ProvenanceError("неизвестная природа цены или тип потока")
        if not self.ts_source_ms or not self.ts_received_ms:
            raise ProvenanceError("нет времени источника или получения")
        for k in ("bid", "ask", "last"):
            v = getattr(self, k)
            if v is not None and (not math.isfinite(v) or v <= 0):
                raise ProvenanceError(f"{k}={v!r} — недопустимое значение")
        if self.bid is not None and self.ask is not None and self.ask < self.bid:
            raise ProvenanceError("ask < bid — перевёрнутая котировка")

    @property
    def mid(self) -> float | None:
        return None if self.bid is None or self.ask is None else (self.bid + self.ask) / 2

    @property
    def spread(self) -> float | None:
        return None if self.bid is None or self.ask is None else self.ask - self.bid

    @property
    def spread_bps(self) -> float | None:
        m = self.mid
        return None if not m else self.spread / m * 1e4

    def age_s(self, now_ms: int | None = None) -> float:
        return ((now_ms or int(time.time() * 1000)) - self.ts_source_ms) / 1000

    def to_dict(self) -> dict:
        d = asdict(self)
        d.update(mid=self.mid, spread=self.spread, spread_bps=self.spread_bps)
        return d


def listing_id(symbol: str, broker: str, server: str) -> str:
    return f"{symbol}@{broker}:{server}"


def compare(a: NormalizedQuote, b: NormalizedQuote) -> dict:
    """Расхождение двух площадок — отдельный результат с перечнем составляющих (не подмена одной другой)."""
    if a.listing_id == b.listing_id:
        raise ValueError("сравнение площадки с самой собой")
    if a.mid is None or b.mid is None:
        return {"status": "insufficient_data", "components": [a.listing_id, b.listing_id]}
    return {"status": "ok", "components": [a.listing_id, b.listing_id], "natures": [a.nature, b.nature],
            "diff_bps": (a.mid / b.mid - 1) * 1e4, "skew_ms": a.ts_source_ms - b.ts_source_ms,
            "note": "разные площадки и, возможно, разная природа инструмента — это не арбитражная возможность"}
