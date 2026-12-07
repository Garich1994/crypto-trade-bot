"""Point-in-time признаки по закрытым свечам.

Правило: значение на баре t вычисляется ТОЛЬКО по барам 0..t (включительно; бар t закрыт).
EMA/RSI/ATR — рекурсивные (каузальные) фильтры, окна — только назад; свинг-уровни учитываются лишь после
подтверждения (через `swing_window` баров после экстремума). Автотест сравнивает признаки на полном ряду и
на ряду, обрезанном на t: они обязаны совпасть (`tests/test_strategy_lab.py::FeatureTests`).

Прогрев: EMA с периодом P «забывает» стартовую цену примерно за 3·P баров, поэтому бары до `warmup`
(по умолчанию 600 для EMA200) помечены как непригодные (QUANT_AUDIT #21).
"""
from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np
import pandas as pd

from agents.scanner_agent.scanner import score_setup
from agents.ta_agent import indicators as ind

DEFAULT_WARMUP = 600
SWING_WINDOW = 5
LEVEL_LOOKBACK = 200   # как в сканере: уровни по последним 200 барам


@dataclass
class Features:
    symbol: str
    tf: str
    open_time: np.ndarray
    open: np.ndarray
    high: np.ndarray
    low: np.ndarray
    close: np.ndarray
    volume: np.ndarray
    quote_volume: np.ndarray
    ema20: np.ndarray
    ema50: np.ndarray
    ema200: np.ndarray
    rsi: np.ndarray
    atr: np.ndarray
    vol_ratio: np.ndarray
    support: np.ndarray       # NaN — нет подтверждённой поддержки ниже цены
    resistance: np.ndarray    # NaN — нет подтверждённого сопротивления выше цены
    valid: np.ndarray         # bool: прогрев пройден, значения конечны
    warmup: int
    extra: dict = field(default_factory=dict)

    def __len__(self) -> int:
        return len(self.close)


def _confirmed_levels(high: np.ndarray, low: np.ndarray, close: np.ndarray, w: int,
                      lookback: int) -> tuple[np.ndarray, np.ndarray]:
    """Ближайшие подтверждённые свинг-уровни на каждом баре.

    Свинг на баре i подтверждён, когда известны бары i+1..i+w, т. е. начиная с бара i+w. На баре t
    используются только свинги i ∈ [t-lookback, t-w].
    """
    n = len(close)
    sh = np.zeros(n, bool)
    sl = np.zeros(n, bool)
    for i in range(w, n - w):
        seg_h = high[i - w:i + w + 1]
        seg_l = low[i - w:i + w + 1]
        sh[i] = high[i] == seg_h.max()
        sl[i] = low[i] == seg_l.min()
    sup = np.full(n, np.nan)
    res = np.full(n, np.nan)
    hi_idx = np.flatnonzero(sh)
    lo_idx = np.flatnonzero(sl)
    for t in range(n):
        a, b = t - lookback, t - w
        if b < 0:
            continue
        p = close[t]
        hs = high[hi_idx[(hi_idx >= a) & (hi_idx <= b)]]
        hs = hs[hs > p]
        if hs.size:
            res[t] = hs.min()
        ls = low[lo_idx[(lo_idx >= a) & (lo_idx <= b)]]
        ls = ls[ls < p]
        if ls.size:
            sup[t] = ls.max()
    return sup, res


def compute(candles, symbol: str = "", tf: str = "", warmup: int = DEFAULT_WARMUP,
            swing_window: int = SWING_WINDOW, level_lookback: int = LEVEL_LOOKBACK) -> Features:
    """Признаки по списку закрытых свечей (`market_data.models.Candle` или строки Binance)."""
    rows = []
    for c in candles:
        if hasattr(c, "open_time"):
            if getattr(c, "closed", True) is False:
                raise ValueError("незакрытая свеча в исследовательском ряду")
            rows.append((c.open_time, c.open, c.high, c.low, c.close, c.volume,
                         c.quote_volume if c.quote_volume is not None else np.nan))
        else:
            rows.append((int(c[0]), float(c[1]), float(c[2]), float(c[3]), float(c[4]), float(c[5]),
                         float(c[7]) if len(c) > 7 and c[7] is not None else np.nan))
    if not rows:
        raise ValueError("нет свечей")
    arr = np.array(rows, dtype=float)
    ot = arr[:, 0].astype(np.int64)
    if np.any(np.diff(ot) <= 0):
        raise ValueError("свечи не упорядочены по времени или есть дубли")
    o, h, l, c, v, qv = (arr[:, i] for i in range(1, 7))
    cs, hs, ls, vs = pd.Series(c), pd.Series(h), pd.Series(l), pd.Series(v)
    ema20 = ind.ema(cs, 20).to_numpy()
    ema50 = ind.ema(cs, 50).to_numpy()
    ema200 = ind.ema(cs, 200).to_numpy()
    rsi = ind.rsi(cs, 14).to_numpy()
    atr = ind.atr(hs, ls, cs, 14).to_numpy()
    avg_v = vs.rolling(20, min_periods=20).mean().to_numpy()   # как в сканере: 20 баров, включая текущий
    with np.errstate(divide="ignore", invalid="ignore"):
        vol_ratio = np.where(avg_v > 0, v / avg_v, 0.0)
    sup, res = _confirmed_levels(h, l, c, swing_window, level_lookback)
    idx = np.arange(len(c))
    valid = (idx >= warmup) & np.isfinite(ema200) & np.isfinite(rsi) & np.isfinite(atr) & (atr > 0) \
        & np.isfinite(avg_v)
    return Features(symbol=symbol, tf=tf, open_time=ot, open=o, high=h, low=l, close=c, volume=v,
                    quote_volume=qv, ema20=ema20, ema50=ema50, ema200=ema200, rsi=rsi, atr=atr,
                    vol_ratio=vol_ratio, support=sup, resistance=res, valid=valid, warmup=warmup)


# ------------------------------------------------------------------ структурные условия (как в сканере)

def breakout(f: Features, lookback: int = 20) -> np.ndarray:
    """Закрытие выше максимума `lookback` предыдущих закрытий."""
    prev_max = pd.Series(f.close).shift(1).rolling(lookback, min_periods=lookback).max().to_numpy()
    with np.errstate(invalid="ignore"):
        return np.nan_to_num(f.close > prev_max, nan=False).astype(bool)


def bull_flag(f: Features, rise: float = 0.10, flag_range: float = 0.05) -> np.ndarray:
    """Рост > rise за 10 баров до последних 5, затем 5 закрытий в коридоре flag_range."""
    c = pd.Series(f.close)
    before, mid = c.shift(14), c.shift(4)
    seg_max = c.rolling(5, min_periods=5).max()
    seg_min = c.rolling(5, min_periods=5).min()
    ok = (before > 0) & ((mid - before) / before > rise) & (seg_min > 0) \
        & ((seg_max - seg_min) / seg_min < flag_range)
    return ok.fillna(False).to_numpy(bool)


def ma_reclaim(f: Features, period: int = 20) -> np.ndarray:
    """Предыдущее закрытие ниже SMA(period) на прошлом баре, текущее — выше SMA на текущем."""
    c = pd.Series(f.close)
    sma = c.rolling(period, min_periods=period).mean()
    ok = (c.shift(1) < sma.shift(1)) & (c > sma)
    return ok.fillna(False).to_numpy(bool)


def oversold_bounce(f: Features, level: float = 30.0) -> np.ndarray:
    """RSI на прошлом баре < level, текущий бар закрылся ростом."""
    r, c = pd.Series(f.rsi), pd.Series(f.close)
    ok = (r.shift(1) < level) & (c > c.shift(1))
    return ok.fillna(False).to_numpy(bool)


def structure(f: Features) -> np.ndarray:
    """Имя структуры сканера на каждом баре (приоритет как в `_detect_structure`), иначе ''."""
    out = np.full(len(f), "", dtype=object)
    for name, mask in (("oversold bounce", oversold_bounce(f)), ("MA20 reclaim", ma_reclaim(f)),
                       ("bull flag", bull_flag(f)), ("20-day breakout", breakout(f, 20))):
        out[mask] = name   # последний перезаписывает → итоговый приоритет: breakout > flag > reclaim > bounce
    return out


def scanner_score(f: Features, t: int, side: str | None = None) -> tuple[int, str]:
    """Score сканера (`score_setup`, без изменений формулы) на баре t по данным ≤ t."""
    price = float(f.close[t])
    sd = side or ("long" if price >= f.ema200[t] else "short")
    sup = None if np.isnan(f.support[t]) else float(f.support[t])
    res = None if np.isnan(f.resistance[t]) else float(f.resistance[t])
    st = f.extra.get("structure")
    if st is None:
        st = f.extra["structure"] = structure(f)
    score, _ = score_setup({"side": sd, "price": price, "ema20": float(f.ema20[t]),
                            "ema50": float(f.ema50[t]), "ema200": float(f.ema200[t]),
                            "vol_ratio": float(f.vol_ratio[t]), "rsi": float(f.rsi[t]),
                            "atr": float(f.atr[t]), "support": sup, "resistance": res,
                            "structure": st[t] or None})
    return int(score), sd


def score_series(f: Features) -> np.ndarray:
    """Score сканера для long-стороны на каждом баре (−1 — бар не long-стороны или не прогрет). Кэшируется."""
    s = f.extra.get("score_long")
    if s is None:
        s = np.full(len(f), -1, dtype=int)
        for t in np.flatnonzero(f.valid & (f.close >= f.ema200)):
            s[t] = scanner_score(f, int(t), "long")[0]
        f.extra["score_long"] = s
    return s
