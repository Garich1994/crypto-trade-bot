"""Причинные (без заглядывания вперёд) данные и издержки Shadow Trading (модель p2-shadow-2).

Каждое число, относящееся к бару t, вычисляется только по барам, закрытым к моменту t, поэтому расчёт на
префиксе ряда (бары до k) и на всём ряде даёт одинаковые условия, издержки и закрытые сделки до k
(тест `tests/test_mt5_shadow_v2.py::PrefixInvariance`).

* `clean_rows` — фильтр ошибочных баров: решение по бару i — по его собственным OHLC, его спреду и медиане
  закрытий ПРЕДЫДУЩИХ `window` баров (в p2-shadow-1 медиана считалась и по следующим барам).
* `ref_spread_series` — опорный спред по барам: медиана последних ≤ REF_WINDOW ненулевых спредов, наблюдённых
  ДО открытия бара (у H4/D1 — по барам M15, закрытым к открытию бара; в p2-shadow-1 бралась медиана последних
  500 баров M15 на момент прохода и применялась ко всей истории).
* `CausalCosts` — издержки по барам: спред бара не ниже опорного спреда этого бара, проскальзывание — доля опорного
  спреда этого бара (в модели исследования — медиана спредов всего ряда, одно число). Комиссия $7 за лот за круг;
  у контрактов, где 1 лот стоит меньше COMM_FULL_LOT_NOTIONAL_USD (на MetaQuotes-Demo — XPTUSD и XPDUSD: лот —
  1 унция), — пропорционально стоимости лота.
Файлы правил исследования (`research/costs.py` и др.) не изменяются: класс наследует `SymbolCosts`.
"""
from __future__ import annotations

import numpy as np
import pandas as pd

from brokers.mt5.mtf import TF_SECONDS
from brokers.mt5.research.costs import CostScenario, SymbolCosts

REF_WINDOW = 500
SPIKE_X = 1.5
MAX_SPREAD_SHARE = 0.05
#: стоимость лота, от которой комиссия — полные $7 за лот (самый «лёгкий» лот форекс вселенной — NZDUSD ≈ $57k)
COMM_FULL_LOT_NOTIONAL_USD = 50_000.0


def clean_rows(rows: list[dict], window: int = 3, point: float | None = None) -> tuple[list[dict], int]:
    """Ошибочные бары терминала — вне данных: нулевая цена; максимум/минимум бара дальше чем в SPIKE_X раз от его
    же открытия/закрытия; открытие/закрытие дальше чем в SPIKE_X раз от медианы закрытий `window` ПРЕДЫДУЩИХ баров
    ряда; спред бара больше MAX_SPREAD_SHARE цены (XPTUSD 27.10.2026: спред в миллионы пунктов при нормальных
    ценах). Решение по бару не зависит от следующих баров. Настоящие резкие движения (серебро, январь 2026: −27 %
    за сутки) и широкий праздничный спред остаются; после настоящего сдвига уровня больше чем в SPIKE_X раз
    отбрасываются не более `window − 1` баров, дальше медиана предыдущих закрытий уже на новом уровне."""
    if not rows:
        return rows, 0
    o = np.array([r["open"] for r in rows], float)
    h = np.array([r["high"] for r in rows], float)
    lo = np.array([r["low"] for r in rows], float)
    c = np.array([r["close"] for r in rows], float)
    sp = np.array([r.get("spread_points") or 0 for r in rows], float)
    n = len(c)
    past = np.full((n, window), np.nan)                  # закрытия баров i−window … i−1 (только прошлое)
    for j in range(1, window + 1):
        past[j:, j - 1] = c[:-j]
    past[~(past > 0)] = np.nan
    ok = np.isfinite(past).any(axis=1)
    ref = c.copy()
    if ok.any():
        ref[ok] = np.nanmedian(past[ok], axis=1)
    hi_b, lo_b = np.maximum(o, c), np.minimum(o, c)
    bad = ((np.minimum.reduce([o, h, lo, c]) <= 0) | (h > hi_b * SPIKE_X) | (lo < lo_b / SPIKE_X)
           | (hi_b > ref * SPIKE_X) | (lo_b < ref / SPIKE_X))
    if point:
        bad |= sp * point > MAX_SPREAD_SHARE * c
    return [r for r, b in zip(rows, bad) if not b], int(bad.sum())


def _rolling_median_nz(t_known: np.ndarray, spread: np.ndarray, at: np.ndarray, window: int) -> np.ndarray:
    """Медиана последних ≤ window ненулевых спредов, известных к моменту at (t_known ≤ at); нет — NaN."""
    nz = spread > 0
    tk, sv = t_known[nz], spread[nz]
    out = np.full(len(at), np.nan)
    if len(sv) == 0:
        return out
    med = pd.Series(sv).rolling(window, min_periods=1).median().to_numpy()
    j = np.searchsorted(tk, at, side="right") - 1
    ok = j >= 0
    out[ok] = med[j[ok]]
    return out


def ref_spread_series(t_open: np.ndarray, spread: np.ndarray, tf: str, *, m15_t: np.ndarray | None = None,
                      m15_spread: np.ndarray | None = None, window: int = REF_WINDOW) -> np.ndarray:
    """Опорный спред (пункты) для каждого бара ряда — только по спредам, наблюдённым до открытия бара.

    Внутридневные ряды — по собственным предыдущим барам (спред бара известен на его закрытии). H4/D1 — по барам
    M15, закрытым к открытию бара (MT5 отдаёт у бара МИНИМАЛЬНЫЙ спред за бар — у D1/H4 это минимум за сутки/4 ч);
    где M15 ещё нет (начало ряда) — по собственным предыдущим барам. Нет ни одного наблюдения — спред самого бара."""
    t_open = np.asarray(t_open, np.int64)
    spread = np.asarray(spread, float)
    tf_s = TF_SECONDS[tf]
    own = _rolling_median_nz(t_open + tf_s, spread, t_open, window)
    ref = own
    if m15_t is not None and m15_spread is not None and len(m15_t):
        m = _rolling_median_nz(np.asarray(m15_t, np.int64) + TF_SECONDS["15m"], np.asarray(m15_spread, float),
                               t_open, window)
        ref = np.where(np.isfinite(m), m, own)
    return np.where(np.isfinite(ref), ref, spread)


class CausalCosts(SymbolCosts):
    """Издержки по барам без заглядывания вперёд (наследник модели исследования, сама она не меняется)."""

    def __init__(self, spec: dict, spreads: np.ndarray, ref_pts: np.ndarray, scenario: CostScenario, *, fx=None):
        spreads = np.asarray(spreads, float)
        super().__init__(spec, spreads, scenario, fx=fx)
        ref = np.asarray(ref_pts, float)
        ref = np.where(np.isfinite(ref) & (ref > 0), ref, spreads)
        self.ref_pts = ref
        self.med_spread = None                     # медиана всего ряда не используется (заглядывание вперёд)
        self.spread_pts = np.maximum(spreads, ref) * scenario.spread_mult
        self.slip_arr = scenario.slip_frac * ref * self.pt
        self.slip = None                           # одно число на весь ряд — только в модели исследования

    def commission_usd(self, entry_px: float, entry_t: int) -> float:
        """Комиссия за круг на 1 лот: $7; у «маленьких» контрактов — пропорционально стоимости лота в USD."""
        full = self.sc.commission_per_lot
        if not full:
            return 0.0
        notional = abs(float(self.usd(entry_px * self.cs, entry_t)))
        return float(full * min(1.0, notional / COMM_FULL_LOT_NOTIONAL_USD))
