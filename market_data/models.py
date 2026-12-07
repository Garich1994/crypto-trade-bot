"""Нормализованные модели Market Data Engine (одинаковые для всех бирж).

Правила:
- время — целые миллисекунды UTC (epoch ms); «секунды» только в полях *_at (epoch s, float);
- источник и рынок указываются ВСЕГДА (`source`, `market`): котировки разных бирж не смешиваются молча;
- USD, USDT и USDC — РАЗНЫЕ активы (см. `symbols.py`), сравниваются только при явной методологии;
- незакрытая свеча помечена `closed=False` и никогда не попадает в историческое хранилище и бэктест.
"""
from __future__ import annotations

import math
import time
from dataclasses import asdict, dataclass, field
from typing import Any

#: Поддерживаемые таймфреймы и их длительность в мс.
TIMEFRAMES: dict[str, int] = {
    "1m": 60_000,
    "5m": 5 * 60_000,
    "15m": 15 * 60_000,
    "1h": 60 * 60_000,
    "4h": 4 * 60 * 60_000,
    "1d": 24 * 60 * 60_000,
}

#: Типы рынков. linear — USDT/USDC-маржинальные бессрочные/срочные контракты.
MARKETS = ("spot", "linear")


def tf_ms(tf: str) -> int:
    try:
        return TIMEFRAMES[tf]
    except KeyError:
        raise ValueError(f"неподдерживаемый таймфрейм {tf!r}; доступны: {', '.join(TIMEFRAMES)}") from None


def now_ms() -> int:
    return int(time.time() * 1000)


def _fin(x: Any) -> float | None:
    """float или None для пустых/нечисловых/нефинитных значений (данные не выдумываются)."""
    if x is None or x == "":
        return None
    try:
        f = float(x)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


@dataclass(frozen=True)
class Candle:
    source: str
    market: str
    symbol: str
    tf: str
    open_time: int          # мс UTC, начало интервала (выровнено по tf)
    open: float
    high: float
    low: float
    close: float
    volume: float           # в базовом активе
    quote_volume: float | None  # в котируемом активе (оборот), если источник даёт
    closed: bool            # True — интервал завершён на момент получения

    @property
    def close_time(self) -> int:
        """Момент, начиная с которого свеча известна целиком (исключительная граница)."""
        return self.open_time + tf_ms(self.tf)

    def row(self) -> list:
        """Совместимый с Binance формат строки [open_time, o, h, l, c, v, close_time-1, quote_volume]."""
        return [self.open_time, str(self.open), str(self.high), str(self.low), str(self.close),
                str(self.volume), self.close_time - 1,
                None if self.quote_volume is None else str(self.quote_volume)]


@dataclass
class Quote:
    source: str
    market: str
    symbol: str
    base: str
    quote: str
    last: float | None
    bid: float | None
    ask: float | None
    volume_24h: float | None        # базовый актив
    quote_volume_24h: float | None  # котируемый актив
    change_24h_pct: float | None
    high_24h: float | None = None
    low_24h: float | None = None
    exchange_ts: int | None = None  # мс, метка времени самой биржи (если есть)
    received_at: float = field(default_factory=time.time)  # epoch s, когда ответ получен нами
    fallback: bool = False          # получено из резервного источника
    funding_rate: float | None = None    # только linear
    open_interest: float | None = None   # только linear, в контрактах/базовом активе
    mark_price: float | None = None      # только linear
    #: Момент актуальности ОТДЕЛЬНЫХ полей (epoch s, консервативно: старшая из меток биржа/получение).
    #: Заполняется при слиянии частичных WS-обновлений: поле, не пришедшее в обновлении, сохраняет СВОЮ метку,
    #: а не получает время нового сообщения. Пусто — все поля из одного ответа (REST).
    field_ts: dict = field(default_factory=dict)

    def age_sec(self, now: float | None = None) -> float:
        """Консервативный возраст сообщения: по более старой из меток (наша/биржевая)."""
        now = time.time() if now is None else now
        ages = [now - self.received_at]
        if self.exchange_ts:
            ages.append(now - self.exchange_ts / 1000.0)
        return max(ages)

    def asof(self) -> float:
        """Момент актуальности всего сообщения (epoch s), консервативно."""
        t = self.received_at
        if self.exchange_ts:
            t = min(t, self.exchange_ts / 1000.0)
        return t

    def field_age(self, name: str, now: float | None = None) -> float:
        """Возраст конкретного поля (last, bid, ask, …)."""
        now = time.time() if now is None else now
        ts = self.field_ts.get(name)
        return (now - ts) if ts is not None else self.age_sec(now)

    def price_age_sec(self, now: float | None = None) -> float:
        """Возраст цены: last, а если её нет — старшая из bid/ask."""
        if self.last is not None:
            return self.field_age("last", now)
        return max(self.field_age("bid", now), self.field_age("ask", now))

    @property
    def spread_pct(self) -> float | None:
        if self.bid and self.ask and self.bid > 0 and self.ask >= self.bid:
            mid = (self.bid + self.ask) / 2
            return (self.ask - self.bid) / mid * 100
        return None

    def to_dict(self) -> dict:
        d = asdict(self)
        d["age_sec"] = round(self.age_sec(), 3)
        d["price_age_sec"] = round(self.price_age_sec(), 3)
        d["spread_pct"] = self.spread_pct
        return d


@dataclass(frozen=True)
class Instrument:
    source: str
    market: str
    symbol: str             # родной символ биржи (BTCUSDT)
    base: str               # нормализованный базовый актив (BTC)
    quote: str              # нормализованный котируемый актив (USDT / USDC / USD …)
    kind: str               # spot | perpetual | futures
    status: str             # trading | halted | pre_trading | delisted | unknown
    tick_size: float | None = None
    step_size: float | None = None
    min_qty: float | None = None
    min_notional: float | None = None
    settle: str | None = None       # актив расчёта для деривативов
    raw_status: str | None = None   # статус в терминах биржи — для аудита


@dataclass(frozen=True)
class Trade:
    source: str
    market: str
    symbol: str
    ts: int                 # мс
    price: float
    qty: float              # базовый актив
    taker_side: str         # buy | sell (сторона агрессора)
    trade_id: str | None = None


@dataclass
class OrderBook:
    source: str
    market: str
    symbol: str
    bids: list[tuple[float, float]]   # (цена, объём) по убыванию цены
    asks: list[tuple[float, float]]   # по возрастанию цены
    exchange_ts: int | None
    received_at: float = field(default_factory=time.time)
    update_id: int | None = None

    def depth_quote(self, pct: float = 1.0) -> dict:
        """Ликвидность (в котируемом активе) в пределах ±pct% от середины."""
        if not self.bids or not self.asks:
            return {"bid": 0.0, "ask": 0.0, "mid": None}
        mid = (self.bids[0][0] + self.asks[0][0]) / 2
        lo, hi = mid * (1 - pct / 100), mid * (1 + pct / 100)
        return {"mid": mid,
                "bid": sum(p * q for p, q in self.bids if p >= lo),
                "ask": sum(p * q for p, q in self.asks if p <= hi)}


@dataclass(frozen=True)
class FundingRate:
    source: str
    symbol: str
    rate: float             # доля за период фандинга (0.0001 = 0.01 %)
    funding_time: int       # мс, момент начисления
    interval_hours: float | None = None


@dataclass(frozen=True)
class OpenInterest:
    source: str
    symbol: str
    ts: int
    value: float            # в контрактах/базовом активе (как отдаёт биржа)
    value_quote: float | None = None


@dataclass(frozen=True)
class Liquidation:
    source: str
    symbol: str
    ts: int
    side: str               # long | short — какая позиция ликвидирована
    qty: float
    price: float            # цена банкротства/исполнения (как отдаёт биржа)
