"""Liquidity Analyst: оборот, аномалии объёма, неликвидность по Амихуду; спред и глубина — только из стакана.

Стакан по свечам НЕ моделируется: если снимка стакана нет, спред и глубина возвращаются со статусом
`not_available`. Свечной объём — это объём сделок, а не доступная ликвидность в стакане.
"""
from __future__ import annotations

import numpy as np

from market_intel import pit

WINDOW = 30
MIN_BARS = 3 * WINDOW


def _quote_volume(v) -> np.ndarray:
    qv = np.array(v.quote_volume, dtype=float)
    miss = ~np.isfinite(qv)
    qv[miss] = v.volume[miss] * v.close[miss]
    return qv


def book_metrics(book: dict | None) -> dict:
    """Спред и глубина из РЕАЛЬНОГО снимка стакана {'bids': [[price, qty]...], 'asks': [...], 'ts_ms': ...}."""
    if not book or not book.get("bids") or not book.get("asks"):
        return {"status": "not_available", "reason": "снимка стакана нет — по свечам стакан не моделируется"}
    bids = sorted(((float(p), float(q)) for p, q in book["bids"]), reverse=True)
    asks = sorted((float(p), float(q)) for p, q in book["asks"])
    bb, ba = bids[0][0], asks[0][0]
    if not (ba > bb > 0):
        return {"status": "invalid", "reason": "лучшая цена продажи не выше лучшей цены покупки"}
    mid = (bb + ba) / 2
    band = 0.01 * mid
    depth_bid = sum(p * q for p, q in bids if p >= mid - band)
    depth_ask = sum(p * q for p, q in asks if p <= mid + band)
    return {"status": "ok", "ts_ms": book.get("ts_ms"), "spread_bps": (ba - bb) / mid * 1e4,
            "depth_1pct_quote": {"bid": depth_bid, "ask": depth_ask}}


def analyze(s, as_of_ms: int, *, window: int = WINDOW, book: dict | None = None, max_bars: int | None = 5000) -> dict:
    v = pit.view(s, as_of_ms, max_bars=max_bars)
    base = {"module": "liquidity", "as_of_ms": int(as_of_ms), "data_status": v.status, "provenance": v.provenance,
            "bars": len(v), "order_book": book_metrics(book)}
    if v.status == "no_data" or len(v) < MIN_BARS:
        return {**base, "status": "insufficient_data", "min_bars": MIN_BARS}
    qv = _quote_volume(v)
    turnover = np.convolve(np.nan_to_num(qv), np.ones(window), mode="valid")       # оборот за окно
    now = float(turnover[-1])
    r = pit.log_returns(v.close)
    with np.errstate(divide="ignore", invalid="ignore"):
        amihud = np.abs(r) / qv[1:]
    am = amihud[-window:]
    am = am[np.isfinite(am)]
    lv = np.log(np.where(qv > 0, qv, np.nan))
    vz = pit.robust_z(lv[:-1], float(lv[-1])) if np.isfinite(lv[-1]) else None
    zero_bars = int(np.sum(qv[-window:] <= 0))
    return {
        **base, "status": "ok" if v.status == "ok" else "stale_data", "window": window,
        "quote": "валюта котировки ряда (USDT ≠ USD ≠ USDC)",
        "turnover_window": now,
        "turnover_percentile": pit.percentile_rank(turnover[:-1], now),
        "amihud_illiquidity": float(np.mean(am)) if len(am) else None,
        "last_volume_z": vz,
        "volume_anomaly": bool(vz is not None and abs(vz) >= 4.0),
        "zero_volume_bars": zero_bars,
        "thin_market": bool(zero_bars > 0 or (pit.percentile_rank(turnover[:-1], now) or 100.0) <= 10.0),
    }
