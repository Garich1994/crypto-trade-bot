"""Синтетические ряды с известным результатом и явно помеченные сценарии.

Всё, что создаётся здесь, имеет метку `synthetic` или `scenario` — в отчёте и Скептиком такие прогоны
никогда не выдаются за реальный рынок. Генераторы детерминированы (seed).
"""
from __future__ import annotations

import numpy as np

from backtest_engine.data import Series, tf_ms

T0 = 1_577_836_800_000   # 2020-01-01T00:00Z — условное начало синтетики


def from_closes(symbol: str, closes, *, tf: str = "1h", t0: int = T0, spread: float = 0.002,
                quote_volume: float = 1e7, label: str = "synthetic") -> Series:
    """Бары с open = close предыдущего, high/low = ±spread вокруг max/min(open, close)."""
    c = np.asarray(closes, dtype=float)
    o = np.r_[c[0], c[:-1]]
    h = np.maximum(o, c) * (1 + spread)
    lo = np.minimum(o, c) * (1 - spread)
    step = tf_ms(tf)
    t = t0 + step * np.arange(len(c), dtype=np.int64)
    qv = np.full(len(c), float(quote_volume))
    return Series(symbol, tf, t, o, h, lo, c, qv / c, qv, label=label, source="synthetic")


def bars(symbol: str, ohlc: list[tuple[float, float, float, float]], *, tf: str = "1h", t0: int = T0,
         quote_volume: float | list = 1e7, label: str = "synthetic", times: list[int] | None = None) -> Series:
    """Ряд из явно заданных баров (open, high, low, close) — для тестов с ручным расчётом."""
    a = np.array(ohlc, dtype=float)
    step = tf_ms(tf)
    t = np.array(times, dtype=np.int64) if times is not None else t0 + step * np.arange(len(a), dtype=np.int64)
    qv = np.asarray(quote_volume, dtype=float) * np.ones(len(a))
    return Series(symbol, tf, t, a[:, 0], a[:, 1], a[:, 2], a[:, 3], qv / a[:, 3], qv, label=label,
                  source="synthetic")


def gbm(symbol: str, n: int, *, mu: float = 0.0, sigma: float = 0.01, s0: float = 100.0, seed: int = 1,
        tf: str = "1h", quote_volume: float = 5e6, label: str = "synthetic") -> Series:
    """Геометрическое броуновское движение (без предсказуемости: любая «прибыль» на нём — случайность)."""
    rng = np.random.default_rng(seed)
    r = rng.normal(mu - sigma ** 2 / 2, sigma, n)
    c = s0 * np.exp(np.cumsum(r))
    o = np.r_[s0, c[:-1]]
    wig = np.abs(rng.normal(0, sigma / 2, n))
    h = np.maximum(o, c) * (1 + wig)
    lo = np.minimum(o, c) * (1 - wig)
    step = tf_ms(tf)
    t = T0 + step * np.arange(n, dtype=np.int64)
    qv = quote_volume * np.exp(rng.normal(0, 0.3, n))
    return Series(symbol, tf, t, o, h, lo, c, qv / c, qv, label=label, source="synthetic")


def crash(symbol: str, n: int, *, at: int, drop: float = 0.4, seed: int = 3, tf: str = "1h") -> Series:
    """Сценарий: обычный рынок, затем обвал на `drop` за один бар (гэп), затем низкая ликвидность."""
    s = gbm(symbol, n, sigma=0.008, seed=seed, tf=tf, label="scenario")
    o, h, lo, c, qv = s.open.copy(), s.high.copy(), s.low.copy(), s.close.copy(), s.quote_volume.copy()
    k = 1 - drop
    o[at:] *= k
    h[at:] *= k
    lo[at:] *= k
    c[at:] *= k
    qv[at:] *= 0.2
    return Series(symbol, tf, s.open_time, o, h, lo, c, qv / c, qv, label="scenario", source="scenario",
                  meta={"scenario": f"crash {drop:.0%} at bar {at}"})
