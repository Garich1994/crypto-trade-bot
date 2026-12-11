"""Данные для анализа: Gemini spot в личном режиме владельца, только закрытые свечи.

Gemini отдаёт 1m, 5m, 15m, 1hr, 6hr, 1day (глубина: 5M ≈ 5 дней, 15M ≈ 14 дней, 1H ≈ 60 дней, 1D ≈ год);
4H у площадки нет — собирается из закрытых 1H по UTC (помечено «derived»). Вызов — только внутри
`source_policy.owner_scope(...)`; назначение запроса — collect (Source Policy: gemini, private_only).
"""
from __future__ import annotations

import asyncio
import time

from market_data import source_policy
from market_data.adapters import gemini as G
from signal_desk.engine import aggregate

#: демоисполнение (симулятор private_paper) — только эти три; XRP и DOGE — анализ без исполнения
TRADABLE = ("BTCUSD", "ETHUSD", "SOLUSD")
ANALYSIS = TRADABLE + ("XRPUSD", "DOGEUSD")
FETCH = ("5m", "15m", "1h", "1d")
_EXTRA = {"XRPUSD": ("xrpusd", "XRP", "USD"), "DOGEUSD": ("dogeusd", "DOGE", "USD")}
_CACHE: dict = {}
CACHE_SEC = 30.0


def register_symbols() -> None:
    """XRP/USD и DOGE/USD — спотовые рынки Gemini (REST); поток WebSocket и симулятор остаются на BTC/ETH/SOL."""
    for k, v in _EXTRA.items():
        G.EXTRA.setdefault(k, v)


def norm(symbol: str) -> str:
    s = (symbol or "").upper().replace("/", "").replace("-", "")
    if s in ("BTC", "ETH", "SOL", "XRP", "DOGE"):
        s += "USD"
    if s not in ANALYSIS:
        raise ValueError(f"монета {symbol}: доступны {', '.join(x[:-3] for x in ANALYSIS)}")
    return s


async def fetch(adapter, symbol: str, *, now_ms: int | None = None, use_cache: bool = True) -> dict:
    """{'rows': {tf: [[open_ms,o,h,l,c,v], ...]}, 'spread_bps', 'quote', 'fetched_at_ms', 'errors'} — только закрытые."""
    register_symbols()
    now_ms = int(now_ms or time.time() * 1000)
    hit = _CACHE.get(symbol)
    if use_cache and hit and now_ms - hit["fetched_at_ms"] < CACHE_SEC * 1000:
        return hit
    rows, errors = {}, {}
    with source_policy.purpose("collect"):
        for tf in FETCH:
            try:
                cs = await adapter.candles("spot", symbol, tf, limit=adapter.max_candles)
                rows[tf] = [[c.open_time, c.open, c.high, c.low, c.close, c.volume] for c in cs if c.closed]
            except Exception as e:                                  # noqa: BLE001 — ошибка источника видна владельцу
                rows[tf], errors[tf] = [], f"{type(e).__name__}: {e}"[:200]
        spread, quote = None, None
        try:
            q = await adapter.quote("spot", symbol)
            if q.bid and q.ask and q.last:
                spread = (q.ask - q.bid) / ((q.ask + q.bid) / 2) * 1e4
                quote = {"bid": q.bid, "ask": q.ask, "last": q.last, "received_at": q.received_at}
        except Exception as e:                                      # noqa: BLE001
            errors["quote"] = f"{type(e).__name__}: {e}"[:200]
    rows["4h"] = aggregate(rows.get("1h", []), "4h", now_ms)
    out = {"symbol": symbol, "rows": rows, "spread_bps": spread, "quote": quote, "fetched_at_ms": now_ms,
           "errors": errors, "source": "gemini"}
    _CACHE[symbol] = out
    return out


def adapter():
    return G.GeminiAdapter()


def run(coro):
    """Синхронный вызов из потока планировщика."""
    return asyncio.run(coro)
