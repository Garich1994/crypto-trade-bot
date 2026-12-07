"""Volatility Analyst: реализованная волатильность, ATR, перцентили, кластеры, аномальные изменения.

Все величины считаются по закрытым к `as_of` свечам (`pit.view`). Перцентиль текущей волатильности считается
относительно ПРОШЛЫХ значений того же ряда (без будущих баров).
"""
from __future__ import annotations

import numpy as np

from market_intel import pit

WINDOW = 30            # баров для реализованной волатильности
ATR_N = 14
MIN_BARS = 3 * WINDOW


def realized_vol(r: np.ndarray, step_ms: int) -> float | None:
    r = r[np.isfinite(r)]
    if len(r) < 2:
        return None
    return float(np.std(r, ddof=1) * np.sqrt(pit.bars_per_year(step_ms)))


def rolling_rv(r: np.ndarray, window: int, step_ms: int) -> np.ndarray:
    out = np.full(len(r), np.nan)
    k = np.sqrt(pit.bars_per_year(step_ms))
    for i in range(window - 1, len(r)):
        w = r[i - window + 1: i + 1]
        w = w[np.isfinite(w)]
        if len(w) >= 2:
            out[i] = np.std(w, ddof=1) * k
    return out


def atr(high: np.ndarray, low: np.ndarray, close: np.ndarray, n: int = ATR_N) -> float | None:
    """ATR по Уайлдеру."""
    if len(close) < n + 1:
        return None
    prev = close[:-1]
    tr = np.maximum(high[1:] - low[1:], np.maximum(np.abs(high[1:] - prev), np.abs(low[1:] - prev)))
    a = float(np.mean(tr[:n]))
    for x in tr[n:]:
        a = (a * (n - 1) + float(x)) / n
    return a


def analyze(s, as_of_ms: int, *, window: int = WINDOW, max_bars: int | None = 5000) -> dict:
    v = pit.view(s, as_of_ms, max_bars=max_bars)
    base = {"module": "volatility", "as_of_ms": int(as_of_ms), "data_status": v.status, "provenance": v.provenance,
            "bars": len(v)}
    if v.status == "no_data" or len(v) < max(MIN_BARS, window + 2):
        return {**base, "status": "insufficient_data", "min_bars": max(MIN_BARS, window + 2)}
    r = pit.log_returns(v.close)
    rv_series = rolling_rv(r, window, v.step)
    rv_now = float(rv_series[-1]) if np.isfinite(rv_series[-1]) else None
    hist = rv_series[:-1]
    rv_short = realized_vol(r[-max(5, window // 4):], v.step)
    a = atr(v.high, v.low, v.close)
    last = float(v.close[-1])
    abs_r = np.abs(r[np.isfinite(r)])
    cluster = None
    if len(abs_r) > 10:
        x, y = abs_r[:-1], abs_r[1:]
        if np.std(x) > 0 and np.std(y) > 0:
            cluster = float(np.corrcoef(x, y)[0, 1])            # автокорреляция |r|: кластеризация волатильности
    z_last = pit.robust_z(r[:-1], float(r[-1])) if len(r) > 11 else None
    return {
        **base, "status": "ok" if v.status == "ok" else "stale_data",
        "window": window,
        "realized_vol_annual": rv_now,
        "realized_vol_short_annual": rv_short,
        "rv_percentile": pit.percentile_rank(hist, rv_now) if rv_now is not None else None,
        "rv_ratio_short_long": (rv_short / rv_now) if (rv_short and rv_now) else None,
        "atr": a, "atr_pct": (a / last * 100.0) if (a and last > 0) else None,
        "abs_return_autocorr": cluster,
        "clustering": None if cluster is None else ("сильная" if cluster >= 0.3 else
                                                    "умеренная" if cluster >= 0.1 else "слабая"),
        "last_return_z": z_last,
        "anomalous_change": bool(z_last is not None and abs(z_last) >= 4.0),
    }
