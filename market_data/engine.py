"""Market Data Engine — единая точка доступа к рыночным данным для всех модулей платформы.

    from market_data import engine
    q = await engine().quote("BTCUSDT")                       # Binance spot (основной источник)
    q = await engine().quote("BTCUSDT", source="bybit", market="linear")
    c = await engine().candles("ETHUSDT", "1h", limit=300, closed_only=True)

Принципы:
- один адаптер (и один пул соединений/лимит) на биржу на процесс — не на пользователя/агента;
- источник указывается всегда; «резервный источник» используется только по явному `allow_fallback=True`,
  только для того же символа с ТЕМ ЖЕ котируемым активом, и котировка помечается `fallback=True`;
- `safety_quote()` для Financial Safety Engine: только эталонный источник исполнения, без резерва,
  с проверкой качества (устарело / некорректно / перекрёстная книга → отказ);
- если поток WebSocket свежий — котировка берётся из него, иначе REST (fallback на REST автоматический);
- события для Data Center (агрегированные, без событий на каждый тик) — `market_data.events.BUS`.

Источники включаются `MDE_SOURCES` (по умолчанию `binance,bybit`). Регион, где источник запрещён,
определяется ФАКТИЧЕСКИМ ответом (451/403) — тогда источник помечается `restricted` и не используется;
никаких обходов.
"""
from __future__ import annotations

import asyncio
import os
import time
from collections import deque

from market_data.adapters.base import MarketDataAdapter, NotSupported
from market_data.adapters.binance import BinanceAdapter
from market_data.adapters.bybit import BybitAdapter
from market_data.errors import (BadRequest, DataStale, MarketDataError, SourceRestricted, SourceUnavailable)
from market_data.events import BUS, EventBus
from market_data.models import Candle, Liquidation, Quote, TIMEFRAMES, now_ms
from market_data.quality import check_divergence, check_quote
from market_data.symbols import same_quote, split_symbol

ADAPTERS = {"binance": BinanceAdapter, "bybit": BybitAdapter}

#: Эталонный источник для виртуального исполнения и Safety Engine (котировки бумажных сделок — Binance spot).
EXECUTION_REFERENCE = ("binance", "spot")


class MarketDataEngine:
    def __init__(self, adapters: dict[str, MarketDataAdapter] | None = None, primary: str = "binance",
                 bus: EventBus | None = None):
        if adapters is None:
            names = [s.strip().lower() for s in os.environ.get("MDE_SOURCES", "binance,bybit").split(",") if s.strip()]
            adapters = {n: ADAPTERS[n]() for n in names if n in ADAPTERS}
        self.adapters = adapters
        self.primary = primary if primary in adapters else next(iter(adapters))
        self.bus = bus or BUS
        self._state: dict[str, str] = {}               # source → up | down | restricted
        self.ws_quotes: dict[tuple, Quote] = {}
        self.liquidations: dict[str, deque] = {}
        self.streams: dict[str, object] = {}

    # ---------- служебное ----------
    def adapter(self, source: str | None = None) -> MarketDataAdapter:
        name = (source or self.primary).lower()
        a = self.adapters.get(name)
        if a is None:
            raise SourceUnavailable(f"источник {name} не подключён (MDE_SOURCES)")
        return a

    def _ok(self, source: str, market: str) -> None:
        key = f"{source}:{market}"
        if self._state.get(key) != "up":
            prev = self._state.get(key)
            self._state[key] = "up"
            self.bus.emit("source_connected", source=source,
                          payload={"previous": prev, "channel": "rest", "market": market})

    def _fail(self, source: str, market: str, exc: Exception, op: str) -> None:
        state = "restricted" if isinstance(exc, SourceRestricted) else "down"
        if isinstance(exc, (BadRequest, NotSupported)):
            return                                     # ошибка запроса, а не источника
        key = f"{source}:{market}"
        changed = self._state.get(key) != state
        self._state[key] = state
        if changed:
            self.bus.emit("source_disconnected", source=source, status="failed",
                          payload={"state": state, "op": op, "market": market},
                          error={"code": getattr(exc, "code", "DATA_ERROR"), "message": str(exc)[:200],
                                 "retryable": getattr(exc, "retryable", True)})
        self.bus.emit("source_error", source=source, status="failed", key=f"{market}:{op}",
                      payload={"op": op, "state": state, "market": market},
                      error={"code": getattr(exc, "code", "DATA_ERROR"), "message": str(exc)[:200],
                             "retryable": getattr(exc, "retryable", True)})

    async def _call(self, source: str, market: str, op: str, coro):
        try:
            res = await coro
        except MarketDataError as exc:
            self._fail(source, market, exc, op)
            raise
        self._ok(source, market)
        return res

    # ---------- котировки ----------
    async def quote(self, symbol: str, *, source: str | None = None, market: str = "spot",
                    max_age: float | None = None, allow_fallback: bool = False) -> Quote:
        src = (source or self.primary).lower()
        sym = symbol.upper()
        wq = self.ws_quotes.get((src, market, sym))
        stream = self.streams.get(f"{src}:{market}")
        if wq is not None and stream is not None and not stream.is_stale() \
                and (max_age is None or wq.age_sec() <= max_age) and wq.last is not None:
            self.bus.received(src, market, "ws.quote", sym)
            return wq
        try:
            q = await self._call(src, market, "quote", self.adapter(src).quote(market, sym, max_age=max_age))
            self.bus.received(src, market, "rest.quote", sym)
            return q
        except (SourceUnavailable, SourceRestricted, DataStale) as exc:
            if not allow_fallback:
                raise
            last_exc: Exception = exc
        sp = split_symbol(sym)
        for name, ad in self.adapters.items():
            if name == src or not ad.supports(market, "quote"):
                continue
            try:
                q = await self._call(name, market, "quote", ad.quote(market, sym, max_age=max_age))
            except MarketDataError as e2:
                last_exc = e2
                continue
            if sp and not same_quote(q.quote, sp[1]):
                continue
            q.fallback = True
            self.bus.emit("fallback", source=name, key=f"{src}->{name}:{sym}",
                          payload={"from": src, "to": name, "symbol": sym, "market": market, "reason": str(last_exc)[:160]})
            return q
        raise last_exc

    async def safety_quote(self, symbol: str, max_age: float) -> tuple[float, float]:
        """Котировка для Financial Safety Engine: (цена, момент актуальности epoch s).

        Только эталонный источник исполнения (Binance spot), без резервного источника; данные должны пройти
        проверку качества. Любое сомнение → исключение (Safety Engine отклоняет операцию)."""
        src, market = EXECUTION_REFERENCE
        q = await self.quote(symbol, source=src, market=market, max_age=max_age, allow_fallback=False)
        rep = check_quote(q, max_age=max_age, max_spread_pct=5.0)
        bad = [i for i in rep.issues if i.severity == "rejected"]
        if q.fallback or q.source != src or q.market != market:
            raise SourceUnavailable("котировка не из эталонного источника исполнения")
        sp = split_symbol(symbol)
        if sp and not same_quote(q.quote, sp[1]):
            raise SourceUnavailable(f"котируемый актив {q.quote} не совпадает с {sp[1]}")
        if bad:
            if any(i.code == "STALE" for i in bad):
                raise DataStale("; ".join(i.detail for i in bad))
            raise SourceUnavailable("; ".join(i.detail for i in bad))
        return float(q.last), time.time() - q.age_sec()

    # ---------- свечи ----------
    async def candles(self, symbol: str, tf: str, *, limit: int = 200, source: str | None = None,
                      market: str = "spot", closed_only: bool = False, start_ms: int | None = None,
                      end_ms: int | None = None) -> list[Candle]:
        """Свечи из живого API. closed_only=True — для аналитики гипотез/бэктеста (без текущей свечи)."""
        if tf not in TIMEFRAMES:
            raise BadRequest(f"неподдерживаемый таймфрейм {tf}; доступны: {', '.join(TIMEFRAMES)}")
        src = (source or self.primary).lower()
        rows = await self._call(src, market, "candles", self.adapter(src).candles(
            market, symbol.upper(), tf, limit=limit + (1 if closed_only else 0), start_ms=start_ms, end_ms=end_ms))
        self.bus.received(src, market, "rest.candles", symbol.upper())
        if closed_only:
            rows = [c for c in rows if c.closed]
        return rows[-limit:]

    async def cross_check(self, symbol: str, market: str = "spot", max_pct: float = 0.5) -> dict:
        """Сравнение цены одного символа на всех источниках (только одинаковый котируемый актив)."""
        quotes, errors = [], {}
        for name, ad in self.adapters.items():
            if not ad.supports(market, "quote"):
                continue
            try:
                quotes.append(await self.quote(symbol, source=name, market=market))
            except MarketDataError as exc:
                errors[name] = f"{exc.code}: {exc}"[:160]
        rep = check_divergence(quotes, max_pct=max_pct)
        if rep.status != "ok" and any(i.code == "DIVERGENCE" for i in rep.issues):
            self.bus.emit("divergence", source=None, agent_role="quality", key=f"{market}:{symbol}",
                          status="succeeded", payload={"symbol": symbol, "market": market, **rep.stats,
                                                       "issues": [i.to_dict() for i in rep.issues]})
        return {"report": rep.to_dict(), "quotes": [q.to_dict() for q in quotes], "errors": errors}

    # ---------- WebSocket ----------
    def on_ws_objects(self, source: str, market: str, objs: list) -> None:
        for o in objs:
            if isinstance(o, Quote):
                prev = self.ws_quotes.get((source, market, o.symbol))
                if prev is not None:      # дельты Bybit приходят частично — дополняем известными полями
                    for f in ("last", "bid", "ask", "volume_24h", "quote_volume_24h", "change_24h_pct",
                              "high_24h", "low_24h", "funding_rate", "open_interest", "mark_price"):
                        if getattr(o, f) is None:
                            setattr(o, f, getattr(prev, f))
                self.ws_quotes[(source, market, o.symbol)] = o
                self.bus.received(source, market, "ws.quote", o.symbol)
            elif isinstance(o, Liquidation):
                self.liquidations.setdefault(source, deque(maxlen=5000)).append(o)
                self.bus.received(source, market, "ws.liquidation", o.symbol)

    def start_bybit_stream(self, market: str, symbols: list[str], liquidations: bool = False, connect=None):
        from market_data.adapters.bybit import WS_URLS
        from market_data.ws import ManagedStream, bybit_ping, parse_bybit
        topics = [f"tickers.{s.upper()}" for s in symbols]
        if liquidations and market == "linear":
            topics += [f"allLiquidation.{s.upper()}" for s in symbols]
        kw = {"connect": connect} if connect else {}
        st = ManagedStream(f"bybit:{market}", WS_URLS[market], topics,
                           lambda msg, rcv: self.on_ws_objects("bybit", market, parse_bybit(market, msg, rcv)),
                           ping=bybit_ping, ping_interval=20, stale_after=60,
                           on_state=lambda s, info: self._ws_state("bybit", s, info), **kw)
        self.streams[f"bybit:{market}"] = st
        st.start()
        return st

    def _ws_state(self, source: str, state: str, info: dict) -> None:
        if state == "connected":
            self.bus.emit("source_connected", source=source, payload={"channel": "ws", **info})
        else:
            self.bus.emit("source_disconnected", source=source, status="failed", payload={"channel": "ws", **info})

    # ---------- состояние ----------
    def status(self) -> dict:
        out = {}
        for name, ad in self.adapters.items():
            trs = [ad.t] + ([ad.lt] if hasattr(ad, "lt") else [])
            out[name] = {
                "state": {m: self._state.get(f"{name}:{m}", "unknown") for m in ("spot", "linear")},
                "version": ad.version,
                "capabilities": sorted(f"{m}:{c}" for m, c in ad.capabilities),
                "rate_limit": ad.rate_limit_note, "known_restrictions": list(ad.restricted_regions),
                "transports": {t.name: {**t.stats.snapshot(), "paused_for_sec": round(t.paused_for(), 1)} for t in trs},
                "streams": {k: v.stats.snapshot() for k, v in self.streams.items() if k.startswith(name + ":")},
            }
        return {"primary": self.primary, "execution_reference": "/".join(EXECUTION_REFERENCE),
                "checked_at": now_ms(), "sources": out}

    async def aclose(self) -> None:
        for st in list(self.streams.values()):
            await st.stop()
        for ad in self.adapters.values():
            await ad.t.aclose()
            if hasattr(ad, "lt"):
                await ad.lt.aclose()


_ENGINE: MarketDataEngine | None = None


def engine() -> MarketDataEngine:
    global _ENGINE
    if _ENGINE is None:
        _ENGINE = MarketDataEngine()
    return _ENGINE


def set_engine(e: MarketDataEngine | None) -> None:
    """Подмена движка (тесты, изолированная среда)."""
    global _ENGINE
    _ENGINE = e
