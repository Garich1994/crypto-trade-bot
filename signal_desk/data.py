"""Данные для анализа: Gemini spot в личном режиме владельца, только закрытые свечи.

Gemini отдаёт 1m, 5m, 15m, 1hr, 6hr, 1day (глубина: 5M ≈ 5 дней, 15M ≈ 14 дней, 1H ≈ 60 дней, 1D ≈ год);
4H у площадки нет — собирается из закрытых 1H по UTC (помечено «derived»). Вызов — только внутри
`source_policy.owner_scope(...)`; назначение запроса — collect (Source Policy: gemini, private_only).
"""
from __future__ import annotations

import asyncio
import threading
import time

from market_data import source_policy
from market_data.adapters import gemini as G
from signal_desk.engine import aggregate

#: демоисполнение (симулятор private_paper, 4H/1D — см. signal_desk/risk.py): BTC, ETH, SOL, XRP; DOGE — анализ
TRADABLE = ("BTCUSD", "ETHUSD", "SOLUSD", "XRPUSD")
ANALYSIS = TRADABLE + ("DOGEUSD",)
FETCH = ("5m", "15m", "1h", "1d")
_EXTRA = {"XRPUSD": ("xrpusd", "XRP", "USD"), "DOGEUSD": ("dogeusd", "DOGE", "USD")}
_CACHE: dict = {}
CACHE_SEC = 30.0
#: Gemini изредка отдаёт серию с «дырой» (наблюдалось 2026-12-11: 1H без 5 часов, у случайной монеты, ~1 ответ из 3).
#: Тогда запрос повторяется и берётся самый полный ответ; свечи не достраиваются. Остаток пропусков ловит quality,
#: а автоцикл (desk) повторяет анализ через минуту, пока решение по свече ещё может действовать.
RETRIES = 2
RETRY_PAUSE = 0.7
GAP_WINDOW = 400
#: Закрытые свечи не меняются: полученные ранее закрытые свечи Gemini (в памяти процесса, private_store) закрывают
#: «дыру» более позднего ответа. Свечи не вычисляются и не берутся из других источников; число подставленных
#: свечей видно в snapshot["retried"][tf]["from_earlier"].
_BARS: dict = {}
_BARS_LOCK = threading.Lock()
KEEP_BARS = 2000


def reset() -> None:
    """Сброс кэшей (тесты)."""
    _CACHE.clear()
    _WIDE.clear()
    with _BARS_LOCK:
        _BARS.clear()


def merge_closed(symbol: str, tf: str, got: list) -> tuple[list, int]:
    """Объединить ответ с ранее полученными закрытыми свечами того же источника; вернуть (ряд, подставлено)."""
    if not got:
        return got, 0
    with _BARS_LOCK:
        store = _BARS.setdefault((symbol, tf), {})
        for r in got:
            store[r[0]] = r
        if len(store) > KEEP_BARS:
            for k in sorted(store)[:len(store) - KEEP_BARS]:
                del store[k]
        lo = got[0][0]
        merged = [store[k] for k in sorted(store) if k >= lo]
    return merged, len(merged) - len(got)


def missing(rows: list, tf: str) -> int:
    """Число пропущенных интервалов в последних GAP_WINDOW свечах (как в quality.assess)."""
    from signal_desk.engine import TF_MS
    step, w = TF_MS[tf], rows[-GAP_WINDOW:]
    return sum(max(0, (b[0] - a[0]) // step - 1) for a, b in zip(w, w[1:]) if b[0] - a[0] > step)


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
    out = await _fetch(adapter, symbol, FETCH, now_ms, with_quote=True)
    _CACHE[symbol] = out
    return out


async def _fetch(adapter, symbol: str, tfs, now_ms: int, *, with_quote: bool) -> dict:
    rows, errors, retried = {}, {}, {}
    with source_policy.purpose("collect"):
        for tf in tfs:
            best, tries = None, 0
            for tries in range(1, RETRIES + 2):
                if tries > 1:
                    await asyncio.sleep(RETRY_PAUSE)
                try:
                    cs = await adapter.candles("spot", symbol, tf, limit=adapter.max_candles)
                    got = [[c.open_time, c.open, c.high, c.low, c.close, c.volume] for c in cs if c.closed]
                except Exception as e:                              # noqa: BLE001 — ошибка источника видна владельцу
                    errors[tf] = f"{type(e).__name__}: {e}"[:200]
                    continue
                if best is None or missing(got, tf) < missing(best, tf):
                    best = got
                if not missing(best, tf):
                    break
            if best is not None:
                errors.pop(tf, None)
                before = missing(best, tf)
                best, added = merge_closed(symbol, tf, best)
                if tries > 1 or added:
                    retried[tf] = {"requests": tries, "missing": missing(best, tf)}
                    if added:
                        retried[tf].update(from_earlier=added, missing_in_response=before)
            rows[tf] = best or []
        spread, quote = None, None
        if with_quote:
            try:
                q = await adapter.quote("spot", symbol)
                if q.bid and q.ask and q.last:
                    spread = (q.ask - q.bid) / ((q.ask + q.bid) / 2) * 1e4
                    quote = {"bid": q.bid, "ask": q.ask, "last": q.last, "received_at": q.received_at}
            except Exception as e:                                  # noqa: BLE001
                errors["quote"] = f"{type(e).__name__}: {e}"[:200]
    rows["4h"] = aggregate(rows.get("1h", []), "4h", now_ms)
    return {"symbol": symbol, "rows": rows, "spread_bps": spread, "quote": quote, "fetched_at_ms": now_ms,
            "errors": errors, "retried": retried, "source": "gemini"}


#: терминал: широкий список монет — только 1H (4H собирается из него) и 1D; кэш графика для экрана «Рынок»
WIDE_FETCH = ("1h", "1d")
_WIDE: dict = {}
WIDE_CACHE_SEC = 120.0


async def fetch_wide(adapter, symbol: str, *, now_ms: int | None = None, use_cache: bool = True,
                     with_quote: bool = True) -> dict:
    """1H, 4H (из закрытых 1H) и 1D любой монеты терминала; котировка — для спреда (издержки)."""
    from signal_desk import universe
    universe.register()
    now_ms = int(now_ms or time.time() * 1000)
    hit = _WIDE.get(symbol)
    if use_cache and hit and now_ms - hit["fetched_at_ms"] < WIDE_CACHE_SEC * 1000:
        return hit
    out = await _fetch(adapter, symbol, WIDE_FETCH, now_ms, with_quote=with_quote)
    _WIDE[symbol] = out
    return out


def adapter():
    return G.GeminiAdapter()


def run(coro):
    """Синхронный вызов из потока планировщика."""
    return asyncio.run(coro)
