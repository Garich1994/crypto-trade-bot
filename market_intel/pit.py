"""Point-in-time доступ к свечам: вывод на момент `as_of` видит только свечи, ЗАКРЫТЫЕ к этому моменту.

Свеча с началом `open_time` закрывается в `open_time + step`. Если `as_of` попадает внутрь свечи, эта свеча
ещё не закрыта и не используется.
"""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np

from backtest_engine.data import Series

#: Данные считаются устаревшими, если последняя закрытая свеча закрылась раньше, чем `STALE_BARS` шагов до as_of.
STALE_BARS = 2


@dataclass(frozen=True)
class View:
    """Окно ряда до момента as_of (копии массивов только для чтения)."""
    symbol: str
    tf: str
    step: int
    as_of_ms: int
    open_time: np.ndarray
    open: np.ndarray
    high: np.ndarray
    low: np.ndarray
    close: np.ndarray
    volume: np.ndarray
    quote_volume: np.ndarray
    status: str                 # ok | stale | no_data
    provenance: dict

    def __len__(self) -> int:
        return len(self.close)

    @property
    def last_close_ms(self) -> int | None:
        return int(self.open_time[-1]) + self.step if len(self) else None


def provenance(s: Series) -> dict:
    return {"symbol": s.symbol, "tf": s.tf, "source": s.source or None, "label": s.label,
            "dataset_id": s.dataset_id}


def closed_count(s: Series, as_of_ms: int) -> int:
    """Сколько свечей ряда закрыто к моменту as_of (open_time + step <= as_of)."""
    return int(np.searchsorted(s.open_time + s.step, int(as_of_ms), side="right"))


def view(s: Series, as_of_ms: int, *, max_bars: int | None = None) -> View:
    n = closed_count(s, as_of_ms)
    lo = 0 if max_bars is None else max(0, n - int(max_bars))

    def ro(a):
        v = np.array(a[lo:n], copy=True)
        v.flags.writeable = False
        return v

    if n == 0:
        status = "no_data"
    elif int(as_of_ms) - (int(s.open_time[n - 1]) + s.step) > STALE_BARS * s.step:
        status = "stale"
    else:
        status = "ok"
    return View(s.symbol, s.tf, s.step, int(as_of_ms), ro(s.open_time), ro(s.open), ro(s.high), ro(s.low),
                ro(s.close), ro(s.volume), ro(s.quote_volume), status, provenance(s))


def log_returns(close: np.ndarray) -> np.ndarray:
    c = np.asarray(close, dtype=float)
    if len(c) < 2:
        return np.array([], dtype=float)
    with np.errstate(divide="ignore", invalid="ignore"):
        r = np.diff(np.log(c))
    return r


def bars_per_year(step_ms: int) -> float:
    return 365.0 * 86_400_000 / float(step_ms)


def percentile_rank(history: np.ndarray, value: float) -> float | None:
    """Доля прошлых значений, не превышающих value (0..100). Пусто или NaN → None."""
    h = np.asarray(history, dtype=float)
    h = h[np.isfinite(h)]
    if not len(h) or not np.isfinite(value):
        return None
    return float(100.0 * np.mean(h <= value))


def robust_z(history: np.ndarray, value: float) -> float | None:
    """Робастный z-score через медиану и MAD (устойчив к самим аномалиям в истории)."""
    h = np.asarray(history, dtype=float)
    h = h[np.isfinite(h)]
    if len(h) < 10 or not np.isfinite(value):
        return None
    med = float(np.median(h))
    mad = float(np.median(np.abs(h - med))) * 1.4826
    if mad <= 0:
        return None
    return (float(value) - med) / mad
