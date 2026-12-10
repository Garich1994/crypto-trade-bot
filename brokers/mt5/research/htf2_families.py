"""Семейства пакета «HTF2: сжатие, шок, выход R:R 3» (2026-12-09, ветка trading/research-mtf).

Новые функции — отдельный модуль: исходники прежних семейств (`families.py`), признаков, симулятора и модели издержек
не меняются, отпечатки правил допущенных семейств (`desk.rule_hash`) остаются прежними. Регистрация в
`families.FAMILIES` — при импорте этого модуля (его импортирует `htf2_batch`).

Все правила причинны: условие на ЗАКРЫТОМ баре t использует только бары 0..t, вход — открытие t+1 (симулятор).

Защита данных (как DATA_ANOMALY отдела, ветка trading/p1b-desk-v2): условие на баре t не принимается, если в окне
ATR (последние 42 бара) есть свеча с диапазоном > 20 медиан диапазона за 200 баров или минимум ≤ 0 — отдел
отказался бы от такой сделки (стоп и объём искажены). Физически невозможные бары (битые свечи брокера) удаляются
до расчёта — `clean_rows` (применяет сценарий прогона).
"""
from __future__ import annotations

import numpy as np
import pandas as pd

from brokers.mt5.research import families as FAM
from brokers.mt5.research import features as F

ANOM_X = 20.0                 # как desk.BAR_ANOMALY_X
ANOM_LOOKBACK = 42            # как desk.BAR_ANOMALY_LOOKBACK
ANOM_WINDOW = 200
#: битая свеча: минимум ≤ 0, минимум ниже половины предыдущего закрытия или максимум выше двух предыдущих закрытий
#: (для валют и металлов за один бар H4/D1 невозможно; пример — XPDUSD/XPTUSD 2026-10-26/27)
BROKEN_LOW_FRAC = 0.5
BROKEN_HIGH_MULT = 2.0

EXIT_RR23 = {"stop_atr": (1.5, 2.5), "rr": (2.0, 3.0)}
EXIT_RR3 = {"stop_atr": (1.5, 2.5), "rr": (3.0,)}


def clean_rows(rows: list[dict]) -> tuple[list[dict], list[dict]]:
    """Убрать физически невозможные бары. Возвращает (оставшиеся, удалённые)."""
    keep, drop = [], []
    prev_c = None
    for r in rows:
        lo, hi = float(r["low"]), float(r["high"])
        bad = lo <= 0 or (prev_c is not None and (lo < BROKEN_LOW_FRAC * prev_c or hi > BROKEN_HIGH_MULT * prev_c))
        if bad:
            drop.append(r)
            continue
        keep.append(r)
        prev_c = float(r["close"])
    return keep, drop


class CleanHistory:
    """Обёртка хранилища истории: `bars()` без битых свечей; остальное — как у исходного объекта."""

    def __init__(self, hist):
        self._h = hist
        self.dropped: dict[str, list[int]] = {}

    def __getattr__(self, k):
        return getattr(self._h, k)

    def bars(self, symbol: str, tf: str, *a, **kw):
        rows, drop = clean_rows(self._h.bars(symbol, tf, *a, **kw))
        if drop:
            self.dropped[f"{symbol} {tf}"] = [int(r["open_time_ms"]) for r in drop]
        return rows


def anomaly_guard(b: F.Bars) -> np.ndarray:
    """True на баре t, если отдел отказал бы по DATA_ANOMALY: в последних 42 барах диапазон > 20 медиан диапазона
    окна [t−200, t] (не меньше 30 баров) или минимум ≤ 0. Только прошлые бары."""
    if "htf2_guard" not in b.cache:
        rng = pd.Series(b.h - b.l)
        med = rng.rolling(ANOM_WINDOW + 1, min_periods=30).median().to_numpy()
        mx = rng.rolling(ANOM_LOOKBACK, min_periods=1).max().to_numpy()
        mn = pd.Series(b.l).rolling(ANOM_LOOKBACK, min_periods=1).min().to_numpy()
        with np.errstate(invalid="ignore"):
            bad = ((med > 0) & (mx > ANOM_X * med)) | (mn <= 0)
        b.cache["htf2_guard"] = np.nan_to_num(bad, nan=0).astype(bool)
    return b.cache["htf2_guard"]


def _guarded(b, long, short):
    lo, sh = FAM._mask(b, long, short)
    g = anomaly_guard(b)
    return lo & ~g, sh & ~g


def _prev(x: np.ndarray, k: int = 1) -> np.ndarray:
    return np.r_[np.full(k, np.nan), x[:-k]]


# ---------------------------------------------------------------------------------------------- семейства
def compression_breakout(b, p):
    """Сжатие → расширение (Crabel 1990): бар-основание — NR7 (самый узкий диапазон из 7 последних баров, бар t−1)
    или внутренний бар (t−1 внутри t−2; опорный диапазон — материнский бар t−2). Условие на баре t: закрытие выше
    максимума опорного диапазона — лонг, ниже минимума — шорт (только первый бар после основания)."""
    rng = b.h - b.l
    if p["kind"] == "nr7":
        r1 = _prev(rng)
        mn7 = pd.Series(rng).rolling(7, min_periods=7).min().to_numpy()
        with np.errstate(invalid="ignore"):
            setup = np.less_equal(r1, _prev(mn7))
        ref_h, ref_l = _prev(b.h), _prev(b.l)
    elif p["kind"] == "inside":
        h1, l1, h2, l2 = _prev(b.h), _prev(b.l), _prev(b.h, 2), _prev(b.l, 2)
        setup = FAM._lt(h1, h2) & FAM._gt(l1, l2)
        ref_h, ref_l = h2, l2
    else:
        raise ValueError(p["kind"])
    return _guarded(b, setup & FAM._gt(b.c, ref_h), setup & FAM._lt(b.c, ref_l))


def squeeze_breakout(b, p):
    """Многобарное сжатие (полосы Боллинджера): ширина 4·σ20/SMA20 на баре t−1 не выше квантиля q своих значений
    за 250 баров (по t−1 включительно); на баре t — закрытие за пределами канала Дончиана 20 (без бара t)."""
    m, s = F.sma(b, 20), F.std(b, 20)
    with np.errstate(invalid="ignore", divide="ignore"):
        bw = 4 * s / m
    qv = pd.Series(bw).rolling(250, min_periods=250).quantile(p["q"]).to_numpy()
    with np.errstate(invalid="ignore"):
        sq = np.nan_to_num(_prev(np.less_equal(bw, qv).astype(float)), nan=0).astype(bool)
    hi, lo = F.prev_max(b.h, 20), F.prev_min(b.l, 20)
    return _guarded(b, sq & FAM._gt(b.c, hi), sq & FAM._lt(b.c, lo))


def shock_reversion(b, p):
    """Возврат после шока: |закрытие t − закрытие t−1| ≥ k·ATR(14) бара t−1 — сделка против движения (премия за
    предоставление ликвидности после вынужденных сделок; Nagel 2012)."""
    a1 = _prev(F.atr(b))
    mv = b.c - _prev(b.c)
    return _guarded(b, FAM._lt(mv, -p["k"] * a1), FAM._gt(mv, p["k"] * a1))


def regime_switch_rr3(b, p):
    """Правило regime_switch без изменений; новое — только выход (R:R 3) и защита данных."""
    return _guarded(b, *FAM.regime_switch(b, p))


def donchian_rr3(b, p):
    """Правило donchian_breakout без изменений; новое — только выход (R:R 3) и защита данных."""
    return _guarded(b, *FAM.donchian_breakout(b, p))


_DEPS = tuple(f"brokers.mt5.research.htf2_families:{f}" for f in ("_guarded", "anomaly_guard", "_prev")) + (
    "brokers.mt5.research.families:_mask",)

#: семейство → (Family, функция, дополнительные зависимости правила)
SPECS = {
    "compression_breakout": FAM.Family(
        "compression_breakout", "Volatility Contraction", "NR7 или внутренний бар → закрытие за опорным диапазоном",
        {"kind": ("nr7", "inside")}, tfs=("4h", "1d"), exit_grid=EXIT_RR23),
    "squeeze_breakout": FAM.Family(
        "squeeze_breakout", "Volatility Contraction", "сжатие полос Боллинджера (квантиль q за 250 баров) → пробой "
        "Дончиана 20", {"q": (0.1, 0.2)}, tfs=("4h", "1d"), exit_grid=EXIT_RR23),
    "shock_reversion": FAM.Family(
        "shock_reversion", "Mean Reversion", "движение закрытие-закрытие ≥ k·ATR → против движения",
        {"k": (2.5, 3.0)}, tfs=("4h", "1d"), exit_grid=EXIT_RR23),
    "regime_switch_rr3": FAM.Family(
        "regime_switch_rr3", "Market Regime", "regime_switch с выходом R:R 3",
        {"er_n": (20, 50), "er_thr": (0.3, 0.4)}, tfs=("4h",), exit_grid=EXIT_RR3),
    "donchian_rr3": FAM.Family(
        "donchian_rr3", "Breakout", "donchian_breakout с выходом R:R 3", {"n": (20, 55, 100)}, tfs=("1d",),
        exit_grid=EXIT_RR3),
}
_FN = {"compression_breakout": compression_breakout, "squeeze_breakout": squeeze_breakout,
       "shock_reversion": shock_reversion, "regime_switch_rr3": regime_switch_rr3, "donchian_rr3": donchian_rr3}
_BASE_DEPS = {"regime_switch_rr3": ("brokers.mt5.research.families:regime_switch",
                                    "brokers.mt5.research.families:donchian_breakout",
                                    "brokers.mt5.research.families:mean_reversion_rsi"),
              "donchian_rr3": ("brokers.mt5.research.families:donchian_breakout",)}


def register() -> None:
    for name, fam in SPECS.items():
        fn = _FN[name]
        fn.rule_deps = _BASE_DEPS.get(name, ()) + _DEPS
        if name not in FAM.FAMILIES:
            FAM._reg(fam, fn)


register()
