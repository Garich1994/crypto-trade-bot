"""Причинные признаки по закрытым барам MT5 (bid).

Правило: значение на баре t вычисляется только по барам 0..t (бар t закрыт); решение по бару t исполняется
на открытии бара t+1. Скользящие окна — только назад; свинг-экстремум используется лишь после подтверждения
(w баров после него). Тест `tests/test_mt5_research.py::Causality` сравнивает признаки на полном ряду и на
ряду, обрезанном на t: они обязаны совпасть.
"""
from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np
import pandas as pd

WARMUP = 250


@dataclass
class Bars:
    symbol: str
    tf: str
    t: np.ndarray          # время открытия бара, UTC, с
    o: np.ndarray
    h: np.ndarray
    l: np.ndarray          # noqa: E741
    c: np.ndarray
    spread: np.ndarray     # спред бара в пунктах (как отдаёт сервер)
    cache: dict = field(default_factory=dict)

    def __len__(self) -> int:
        return len(self.c)

    def cut(self, n: int) -> "Bars":
        return Bars(self.symbol, self.tf, self.t[:n], self.o[:n], self.h[:n], self.l[:n], self.c[:n],
                    self.spread[:n])


def from_rows(symbol: str, tf: str, rows: list[dict]) -> Bars:
    a = np.array([(r["open_time_ms"] // 1000, r["open"], r["high"], r["low"], r["close"], r.get("spread_points") or 0)
                  for r in rows], dtype=float)
    if len(a) == 0:
        raise ValueError(f"{symbol} {tf}: нет баров")
    t = a[:, 0].astype(np.int64)
    if np.any(np.diff(t) <= 0):
        raise ValueError(f"{symbol} {tf}: бары не упорядочены или есть дубли")
    return Bars(symbol, tf, t, a[:, 1], a[:, 2], a[:, 3], a[:, 4], a[:, 5])


def _c(b: Bars, key: str, fn):
    if key not in b.cache:
        b.cache[key] = fn()
    return b.cache[key]


def ema(b: Bars, n: int) -> np.ndarray:
    return _c(b, f"ema{n}", lambda: pd.Series(b.c).ewm(span=n, adjust=False).mean().to_numpy())


def sma(b: Bars, n: int) -> np.ndarray:
    return _c(b, f"sma{n}", lambda: pd.Series(b.c).rolling(n, min_periods=n).mean().to_numpy())


def std(b: Bars, n: int) -> np.ndarray:
    return _c(b, f"std{n}", lambda: pd.Series(b.c).rolling(n, min_periods=n).std(ddof=0).to_numpy())


def rsi(b: Bars, n: int) -> np.ndarray:
    def calc():
        d = pd.Series(b.c).diff()
        up = d.clip(lower=0).ewm(alpha=1 / n, adjust=False).mean()
        dn = (-d.clip(upper=0)).ewm(alpha=1 / n, adjust=False).mean()
        with np.errstate(divide="ignore", invalid="ignore"):
            r = (100 - 100 / (1 + up / dn)).to_numpy(copy=True)
        r[:n] = np.nan
        return r
    return _c(b, f"rsi{n}", calc)


def atr(b: Bars, n: int = 14) -> np.ndarray:
    def calc():
        pc = np.r_[np.nan, b.c[:-1]]
        tr = np.nanmax(np.vstack([b.h - b.l, np.abs(b.h - pc), np.abs(b.l - pc)]), axis=0)
        a = pd.Series(tr).ewm(alpha=1 / n, adjust=False).mean().to_numpy(copy=True)
        a[:n] = np.nan
        return a
    return _c(b, f"atr{n}", calc)


def prev_max(x: np.ndarray, n: int) -> np.ndarray:
    """Максимум n ПРЕДЫДУЩИХ значений (бар t не учитывается)."""
    return pd.Series(x).shift(1).rolling(n, min_periods=n).max().to_numpy()


def prev_min(x: np.ndarray, n: int) -> np.ndarray:
    return pd.Series(x).shift(1).rolling(n, min_periods=n).min().to_numpy()


def roc(b: Bars, n: int) -> np.ndarray:
    return _c(b, f"roc{n}", lambda: b.c / np.r_[np.full(n, np.nan), b.c[:-n]] - 1)


def efficiency(b: Bars, n: int) -> np.ndarray:
    """Коэффициент эффективности Кауфмана: |c_t − c_{t−n}| / Σ|Δc| за n баров; ≈1 — направленное движение."""
    def calc():
        c = pd.Series(b.c)
        num = (c - c.shift(n)).abs()
        den = c.diff().abs().rolling(n, min_periods=n).sum()
        with np.errstate(divide="ignore", invalid="ignore"):
            return (num / den).to_numpy()
    return _c(b, f"er{n}", calc)


def swings(b: Bars, w: int = 3) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """Последний и предпоследний ПОДТВЕРЖДЁННЫЙ свинг-максимум и свинг-минимум на каждом баре.

    Экстремум на баре i подтверждается на баре i+w (известны w баров после него)."""
    def calc():
        n = len(b)
        h1 = np.full(n, np.nan); h2 = np.full(n, np.nan)   # noqa: E702
        l1 = np.full(n, np.nan); l2 = np.full(n, np.nan)   # noqa: E702
        lh = ph = ll = pl = np.nan
        for t in range(n):
            i = t - w
            if i - w >= 0:
                if b.h[i] == b.h[i - w:t + 1].max():
                    ph, lh = lh, b.h[i]
                if b.l[i] == b.l[i - w:t + 1].min():
                    pl, ll = ll, b.l[i]
            h1[t], h2[t], l1[t], l2[t] = lh, ph, ll, pl
        return h1, h2, l1, l2
    return _c(b, f"swings{w}", calc)


def daily_close_ema(b: Bars, n: int, day_offset_s: int = 0) -> np.ndarray:
    """EMA(n) дневных закрытий, известная на баре t: только по ПОЛНОСТЬЮ закрытым дням до дня бара t."""
    def calc():
        day = (b.t + day_offset_s) // 86400
        last_idx = np.flatnonzero(np.r_[day[1:] != day[:-1], True])   # последний бар каждого дня
        d_days = day[last_idx]
        d_close = b.c[last_idx]
        d_ema = pd.Series(d_close).ewm(span=n, adjust=False).mean().to_numpy(copy=True)
        d_ema[:n] = np.nan
        # на баре t известен EMA последнего ЗАВЕРШЁННОГО дня (< день бара t)
        pos = np.searchsorted(d_days, day, side="left") - 1
        out = np.full(len(b), np.nan)
        ok = pos >= 0
        out[ok] = d_ema[pos[ok]]
        # нужна и дневная цена закрытия того же завершённого дня
        dc = np.full(len(b), np.nan)
        dc[ok] = d_close[pos[ok]]
        return out, dc
    return _c(b, f"dema{n}_{day_offset_s}", calc)


def valid(b: Bars) -> np.ndarray:
    a = atr(b)
    return (np.arange(len(b)) >= WARMUP) & np.isfinite(a) & (a > 0)
