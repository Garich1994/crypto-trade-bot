"""Личный режим владельца: Private Research, Private Trading Intelligence, Private Paper Trading.

Технически отделён от коммерческих режимов:
- каждая операция выполняется внутри `source_policy.owner_scope(user_id)` (id проверяется по OWNER_TELEGRAM_IDS);
- используются только личные виды использования (private_research / private_store / private_reference);
- источники «только для владельца» (Chainlink) вне этого модуля недоступны даже для сбора;
- результаты не публикуются в общие каналы (сайт, бот для пользователей, Data Center): модуль ничего не
  показывает сам и не пишет в общие таблицы — вызывающий код обязан отдавать результат только владельцу.

Эталон личной виртуальной торговли (`reference_quote`) проходит те же проверки качества, что Safety Engine
(возраст цены ≤ SAFETY_MAX_DATA_AGE_SEC, цена > 0); подстановки другого источника нет. Каждая цена несёт метку
вида данных: цена оракула или пула DEX — НЕ исполнимая котировка конкретной биржи.
Реальных сделок модуль не выполняет и не готовит.
"""
from __future__ import annotations

import os
import time

from market_data import source_policy
from market_data.adapters.base import MarketDataAdapter
from market_data.adapters.chainlink import ChainlinkAdapter
from market_data.adapters.gemini import GeminiAdapter
from market_data.adapters.uniswap import UniswapV3Adapter
from market_data.errors import DataStale, SourceUnavailable
from market_data.quality import check_quote

#: Эталон личной виртуальной торговли: символ → (источник, рынок, символ источника, метка вида данных).
#: Основной эталон — исполнимая котировка конкретной биржи (Gemini, USD). Цена оракула и цена пула DEX — отдельные
#: символы с явной меткой (не «резерв», который молча подставляется).
PRIVATE_REFERENCE: dict[str, tuple[str, str, str, str]] = {
    "BTCUSD": ("gemini", "spot", "BTCUSD", "Gemini BTC/USD — котировка биржи Gemini (USD)"),
    "ETHUSD": ("gemini", "spot", "ETHUSD", "Gemini ETH/USD — котировка биржи Gemini (USD)"),
    "SOLUSD": ("gemini", "spot", "SOLUSD", "Gemini SOL/USD — котировка биржи Gemini (USD)"),
    "BTCUSD.ORACLE": ("chainlink", "oracle", "BTCUSD",
                      "Chainlink BTC/USD (Arbitrum) — агрегированная цена оракула, не котировка конкретной биржи"),
    "ETHUSD.ORACLE": ("chainlink", "oracle", "ETHUSD",
                      "Chainlink ETH/USD (Arbitrum) — агрегированная цена оракула, не котировка конкретной биржи"),
    "ETHUSDC": ("uniswap_v3", "dex", "ETHUSDC",
                "Uniswap v3 WETH/USDC 0.05 % (Ethereum) — цена пула DEX в USDC"),
    "BTCUSDC": ("uniswap_v3", "dex", "BTCUSDC",
                "Uniswap v3 WBTC/USDC 0.3 % (Ethereum) — цена пула DEX в USDC"),
}


def _max_age_from_env() -> float:
    raw = os.environ.get("SAFETY_MAX_DATA_AGE_SEC", "").strip()
    try:
        v = float(raw)
    except ValueError:
        v = 0.0
    if v <= 0:
        raise SourceUnavailable("SAFETY_MAX_DATA_AGE_SEC не задан — эталонная цена не выдаётся")
    return v


class PrivateMarketData:
    def __init__(self, adapters: dict[str, MarketDataAdapter] | None = None):
        self.adapters = adapters if adapters is not None else {
            "gemini": GeminiAdapter(), "chainlink": ChainlinkAdapter("arbitrum"),
            "uniswap_v3": UniswapV3Adapter("ethereum")}

    def _adapter(self, source: str) -> MarketDataAdapter:
        a = self.adapters.get(source)
        if a is None:
            raise SourceUnavailable(f"личный режим: источник {source} не подключён")
        return a

    async def reference_quote(self, user_id: int, symbol: str, max_age: float | None = None) -> dict:
        """Эталонная цена ЛИЧНОЙ виртуальной сделки владельца. Любое сомнение → исключение (сделка не проводится)."""
        sym = symbol.upper().replace("/", "")
        ref = PRIVATE_REFERENCE.get(sym)
        if ref is None:
            raise SourceUnavailable(f"личный режим: эталон для {sym} не задан")
        src, market, src_sym, label = ref
        limit = max_age if max_age is not None else _max_age_from_env()
        with source_policy.owner_scope(user_id):
            source_policy.check(src, "private_reference", market)
            q = await self._adapter(src).quote(market, src_sym, max_age=limit)
            rep = check_quote(q, max_age=limit, max_spread_pct=5.0)
        if q.source != src or q.market != market or q.fallback:
            raise SourceUnavailable("личный режим: котировка не из эталонного источника")
        bad = [i for i in rep.issues if i.severity == "rejected"]
        if bad:
            if any(i.code == "STALE" for i in bad):
                raise DataStale("; ".join(i.detail for i in bad))
            raise SourceUnavailable("; ".join(i.detail for i in bad))
        return {"symbol": sym, "price": float(q.last), "bid": q.bid, "ask": q.ask, "quote_asset": q.quote,
                "asof": time.time() - q.price_age_sec(), "age_sec": round(q.price_age_sec(), 1), "source": src,
                "market": market, "label": label, "mode": "private_paper_trading"}

    async def research_candles(self, user_id: int, source: str, market: str, symbol: str, tf: str,
                               start_ms: int, end_ms: int) -> list:
        """Свечи для личных исследований: Gemini (spot, USD) или собственные свечи пула DEX (uniswap_v3)."""
        with source_policy.owner_scope(user_id):
            source_policy.check(source, "private_research", market)
            return await self._adapter(source).candles_range(market, symbol, tf, start_ms, end_ms)

    async def collect(self, user_id: int, store, source: str, market: str, symbol: str, tf: str,
                      start_ms: int, end_ms: int | None = None) -> dict:
        """Сбор истории вперёд в ОТДЕЛЬНОЕ хранилище личного режима (HistoryStore(store_purpose="private_store"))."""
        from market_data.history import sync
        if getattr(store, "store_purpose", "store") != "private_store":
            raise source_policy.PolicyDenied("личный режим пишет только в хранилище private_store")
        with source_policy.owner_scope(user_id):
            return await sync(store, self._adapter(source), market, symbol, tf, start_ms, end_ms)

    async def oracle_history(self, user_id: int, symbol: str, count: int = 500) -> list[dict]:
        """История раундов оракула для личных исследований (цена и момент публикации каждого раунда)."""
        with source_policy.owner_scope(user_id):
            source_policy.check("chainlink", "private_research", "oracle")
            return await self._adapter("chainlink").rounds(symbol, count=count)

    async def aclose(self) -> None:
        for a in self.adapters.values():
            await a.t.aclose()
