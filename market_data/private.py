"""Личный режим владельца: Private Research, Private Market Intelligence, Private Paper Trading.

Технически отделён от коммерческих режимов:
- каждая операция выполняется внутри `source_policy.owner_scope(user_id)` (id проверяется по OWNER_TELEGRAM_IDS);
- используются только личные виды использования (private_research / private_store / private_reference);
- источники «только для владельца» (Gemini, Chainlink) вне личного режима недоступны даже для сбора;
- результаты не публикуются в общие каналы: модуль ничего не показывает сам и не пишет в общие таблицы.

Эталон личной виртуальной торговли (`reference_quote`) — строже Safety Engine, не мягче:
- предел возраста — SAFETY_MAX_DATA_AGE_SEC (обязателен, конечен, > 0); переданный max_age может только СУЖАТЬ
  предел (больше лимита, NaN, ∞, ≤ 0 → отказ);
- биржевой эталон (Gemini) — только из WebSocket-события с временем биржи; REST-снимок без времени события
  эталоном не считается;
- проверяются источник, рынок, символ и валюта котировки ответа; bid/ask > 0, конечны, ask ≥ bid, спред ≤ 1 %;
- молчаливой подстановки другого источника нет; цена оракула и пула DEX — отдельные символы с явной меткой.
Реальных сделок модуль не выполняет и не готовит.
"""
from __future__ import annotations

import math
import os
import time

from market_data import source_policy
from market_data.adapters.base import MarketDataAdapter
from market_data.adapters.chainlink import ChainlinkAdapter
from market_data.adapters.gemini import GeminiAdapter
from market_data.adapters.uniswap import UniswapV3Adapter
from market_data.errors import DataStale, SourceUnavailable
from market_data.quality import check_quote

#: символ → (источник, рынок, символ источника, валюта котировки, метка вида данных)
PRIVATE_REFERENCE: dict[str, tuple[str, str, str, str, str]] = {
    "BTCUSD": ("gemini", "spot", "BTCUSD", "USD", "Gemini BTC/USD — котировка биржи Gemini (USD), событие WebSocket"),
    "ETHUSD": ("gemini", "spot", "ETHUSD", "USD", "Gemini ETH/USD — котировка биржи Gemini (USD), событие WebSocket"),
    "SOLUSD": ("gemini", "spot", "SOLUSD", "USD", "Gemini SOL/USD — котировка биржи Gemini (USD), событие WebSocket"),
    "BTCUSD.ORACLE": ("chainlink", "oracle", "BTCUSD", "USD",
                      "Chainlink BTC/USD (Arbitrum) — агрегированная цена оракула, не котировка конкретной биржи"),
    "ETHUSD.ORACLE": ("chainlink", "oracle", "ETHUSD", "USD",
                      "Chainlink ETH/USD (Arbitrum) — агрегированная цена оракула, не котировка конкретной биржи"),
    "ETHUSDC": ("uniswap_v3", "dex", "ETHUSDC", "USDC", "Uniswap v3 WETH/USDC 0.05 % (Ethereum) — цена пула DEX в USDC"),
    "BTCUSDC": ("uniswap_v3", "dex", "BTCUSDC", "USDC", "Uniswap v3 WBTC/USDC 0.3 % (Ethereum) — цена пула DEX в USDC"),
}


def register_gemini_usd(symbols) -> None:
    """Дополнительные спотовые рынки Gemini к USD как эталон личной виртуальной торговли (тот же источник и правила:
    событие WebSocket, свежесть, спред не шире MAX_SPREAD_PCT). Уже заданные символы не меняются."""
    for s in symbols:
        s = str(s).upper()
        if not s.endswith("USD") or len(s) < 4:
            raise ValueError(f"эталон Gemini: {s} — не рынок к USD")
        PRIVATE_REFERENCE.setdefault(s, ("gemini", "spot", s, "USD",
                                         f"Gemini {s[:-3]}/USD — котировка биржи Gemini (USD), событие WebSocket"))
MAX_SPREAD_PCT = 1.0


def safety_max_age() -> float:
    """Лимит возраста котировки Safety Engine из окружения: обязателен, конечен, > 0."""
    raw = os.environ.get("SAFETY_MAX_DATA_AGE_SEC", "").strip()
    try:
        v = float(raw)
    except ValueError:
        v = math.nan
    if not math.isfinite(v) or v <= 0:
        raise SourceUnavailable("SAFETY_MAX_DATA_AGE_SEC не задан или некорректен — эталонная цена не выдаётся")
    return v


def effective_max_age(requested: float | None) -> float:
    """Запрошенный предел может только сузить лимит Safety Engine."""
    limit = safety_max_age()
    if requested is None:
        return limit
    try:
        v = float(requested)
    except (TypeError, ValueError):
        raise SourceUnavailable("max_age: не число") from None
    if not math.isfinite(v) or v <= 0:
        raise SourceUnavailable("max_age: должен быть конечным и > 0")
    if v > limit:
        raise SourceUnavailable(f"max_age {v:g} с больше лимита Safety Engine {limit:g} с — отказ")
    return v


def _finite_pos(x) -> bool:
    return isinstance(x, (int, float)) and math.isfinite(x) and x > 0


class PrivateMarketData:
    def __init__(self, adapters: dict[str, MarketDataAdapter] | None = None, live=None):
        self.adapters = adapters if adapters is not None else {
            "gemini": GeminiAdapter(), "chainlink": ChainlinkAdapter("arbitrum"),
            "uniswap_v3": UniswapV3Adapter("ethereum")}
        self.live = live                      # GeminiLiveQuotes (WebSocket) — единственный биржевой эталон

    def _adapter(self, source: str) -> MarketDataAdapter:
        a = self.adapters.get(source)
        if a is None:
            raise SourceUnavailable(f"личный режим: источник {source} не подключён")
        return a

    async def reference_quote(self, user_id: int, symbol: str, max_age: float | None = None) -> dict:
        """Эталонная цена ЛИЧНОЙ виртуальной сделки владельца. Любое сомнение → исключение (сделка не проводится)."""
        sym = str(symbol or "").upper().replace("/", "").strip()
        ref = PRIVATE_REFERENCE.get(sym)
        if ref is None:
            raise SourceUnavailable(f"личный режим: эталон для {sym or '?'} не задан")
        src, market, src_sym, quote_ccy, label = ref
        limit = effective_max_age(max_age)
        with source_policy.owner_scope(user_id):
            source_policy.check(src, "private_reference", market)
            if src == "gemini":
                if self.live is None:
                    raise SourceUnavailable("Gemini: нет потока WebSocket — REST-снимок без времени события "
                                            "не является доказанно свежей котировкой")
                q = self.live.quote(src_sym, limit)
            else:
                q = await self._adapter(src).quote(market, src_sym, max_age=limit)
            rep = check_quote(q, max_age=limit, max_spread_pct=MAX_SPREAD_PCT)
        if (q.source, q.market, q.symbol, q.quote) != (src, market, src_sym, quote_ccy) or q.fallback:
            raise SourceUnavailable(f"личный режим: ответ {q.source}/{q.market}/{q.symbol}/{q.quote} не совпадает с "
                                    f"эталоном {src}/{market}/{src_sym}/{quote_ccy}")
        if not q.exchange_ts:
            raise SourceUnavailable("личный режим: нет времени события источника — свежесть не доказана")
        if market == "spot":
            if not (_finite_pos(q.bid) and _finite_pos(q.ask)) or q.ask < q.bid:
                raise SourceUnavailable("личный режим: bid/ask отсутствуют или некорректны")
            if (q.ask - q.bid) / ((q.ask + q.bid) / 2) * 100 > MAX_SPREAD_PCT:
                raise SourceUnavailable(f"личный режим: спред больше {MAX_SPREAD_PCT} %")
            price = (q.bid + q.ask) / 2
        else:
            if not _finite_pos(q.last):
                raise SourceUnavailable("личный режим: цена некорректна")
            price = q.last
        bad = [i for i in rep.issues if i.severity == "rejected"]
        if bad:
            if any(i.code == "STALE" for i in bad):
                raise DataStale("; ".join(i.detail for i in bad))
            raise SourceUnavailable("; ".join(i.detail for i in bad))
        # возраст той цены, которая используется: для спота — старшая из меток bid/ask, иначе — last
        age = max(q.field_age("bid"), q.field_age("ask")) if market == "spot" else q.price_age_sec()
        if not math.isfinite(age) or age > limit:
            raise DataStale(f"личный режим: возраст цены {age:.1f} с > {limit:g} с")
        if age < -5:
            raise SourceUnavailable("личный режим: метка времени цены в будущем")
        return {"symbol": sym, "price": float(price), "bid": q.bid, "ask": q.ask, "last": q.last,
                "quote_asset": q.quote, "event_ts": q.exchange_ts / 1000.0, "received_at": q.received_at,
                "asof": time.time() - age, "age_sec": round(age, 2), "max_age_sec": limit, "source": src,
                "market": market, "label": label, "mode": "private_paper_trading"}

    async def research_candles(self, user_id: int, source: str, market: str, symbol: str, tf: str,
                               start_ms: int, end_ms: int) -> list:
        """Свечи для личных исследований: Gemini (spot, USD) или собственные свечи пула DEX (uniswap_v3)."""
        with source_policy.owner_scope(user_id):
            source_policy.check(source, "private_research", market)
            return await self._adapter(source).candles_range(market, symbol, tf, start_ms, end_ms)

    async def orderbook(self, user_id: int, symbol: str, depth: int = 50):
        """Стакан Gemini для расчёта виртуального исполнения (личный режим)."""
        with source_policy.owner_scope(user_id):
            source_policy.check("gemini", "private_reference", "spot")
            return await self._adapter("gemini").orderbook("spot", symbol, depth)

    async def oracle_history(self, user_id: int, symbol: str, count: int = 500) -> list[dict]:
        """История раундов оракула для личных исследований (цена и момент публикации каждого раунда)."""
        with source_policy.owner_scope(user_id):
            source_policy.check("chainlink", "private_research", "oracle")
            return await self._adapter("chainlink").rounds(symbol, count=count)

    async def collect(self, user_id: int, store, source: str, market: str, symbol: str, tf: str,
                      start_ms: int, end_ms: int | None = None) -> dict:
        """Сбор истории вперёд в ОТДЕЛЬНОЕ хранилище личного режима (HistoryStore(store_purpose="private_store"))."""
        from market_data.history import sync
        if getattr(store, "store_purpose", "store") != "private_store":
            raise source_policy.PolicyDenied("личный режим пишет только в хранилище private_store")
        with source_policy.owner_scope(user_id):
            return await sync(store, self._adapter(source), market, symbol, tf, start_ms, end_ms)

    async def aclose(self) -> None:
        if self.live is not None:
            await self.live.stop()
        for a in self.adapters.values():
            await a.t.aclose()
