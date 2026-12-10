"""Малый набор операторов над панелями «дата × актив» (pandas) для сборки факторов (Agent 6, factor lab).

Набор намеренно маленький: `cs_rank`, `ts_zscore`, `ratio`, `rolling_mean`, `volatility`, `relative_strength`.
Языка выражений нет: фактор — это несколько строк Python из этих операторов, а результат сохраняется панелью
`date,asset,value` и проверяется `strategy_lab/factor_lab.py` по предрегистрации.

Соглашения (одни для всех операторов):

* панель — `pd.DataFrame`, индекс — даты (строго возрастающие, без повторов), столбцы — активы;
* причинность: значение в дату t использует только строки с датой ≤ t. Окна — «хвостовые» (заканчиваются на t),
  сдвигов в будущее нет. Неупорядоченный индекс отклоняется (`PanelError`): иначе скользящее окно незаметно
  захватило бы будущие строки;
* пропуск (NaN) не заполняется: окно с пропуском даёт NaN, если не задан `min_periods` меньше окна;
* `returns` — простые доходности периода (0.01 = +1 %), доходность в дату t — от закрытия t−1 до закрытия t.

`check_causal` проверяет причинность любого оператора: изменение данных после t не меняет значений до t.
"""
from __future__ import annotations

import numpy as np
import pandas as pd

__all__ = ["PanelError", "cs_rank", "ts_zscore", "ratio", "rolling_mean", "volatility", "relative_strength",
           "to_wide", "to_long", "check_causal"]


class PanelError(ValueError):
    pass


def _panel(x: pd.DataFrame, name: str = "panel") -> pd.DataFrame:
    if not isinstance(x, pd.DataFrame):
        raise PanelError(f"{name}: нужна pd.DataFrame (дата × актив)")
    if not x.index.is_unique:
        raise PanelError(f"{name}: повторяющиеся даты в индексе")
    if not x.index.is_monotonic_increasing:
        raise PanelError(f"{name}: даты не по возрастанию — скользящее окно захватило бы будущие строки")
    return x.astype(float)


def _window(window: int, min_periods: int | None) -> tuple[int, int]:
    w = int(window)
    if w < 1:
        raise PanelError("окно должно быть ≥ 1")
    mp = w if min_periods is None else int(min_periods)
    if not 1 <= mp <= w:
        raise PanelError("min_periods должен быть в [1, окно]")
    return w, mp


def cs_rank(x: pd.DataFrame, *, centered: bool = False) -> pd.DataFrame:
    """Межсекционный процентильный ранг в каждую дату: (0, 1], равные значения — средний ранг; NaN остаётся NaN.
    `centered=True` — ранг минус 0.5 среднего ранга даты (сумма по дате ≈ 0). Использует только дату t."""
    p = _panel(x).rank(axis=1, pct=True, method="average")
    if centered:
        p = p.sub(p.mean(axis=1), axis=0)
    return p


def rolling_mean(x: pd.DataFrame, window: int, *, min_periods: int | None = None) -> pd.DataFrame:
    """Скользящее среднее по окну [t−window+1, t] для каждого актива."""
    w, mp = _window(window, min_periods)
    return _panel(x).rolling(w, min_periods=mp).mean()


def ts_zscore(x: pd.DataFrame, window: int, *, min_periods: int | None = None) -> pd.DataFrame:
    """(x_t − среднее окна) / стандартное отклонение окна (ddof=1), окно [t−window+1, t] включает t.
    Нулевой разброс → NaN (не ±∞)."""
    w, mp = _window(window, min_periods)
    if w < 2:
        raise PanelError("ts_zscore: окно должно быть ≥ 2")
    p = _panel(x)
    r = p.rolling(w, min_periods=max(mp, 2))
    sd = r.std(ddof=1)
    return (p - r.mean()) / sd.where(sd > 0)


def ratio(a: pd.DataFrame, b: pd.DataFrame) -> pd.DataFrame:
    """a / b поэлементно (та же дата, тот же актив; объединение индексов). b = 0 или нечисло → NaN."""
    pa, pb = _panel(a, "a"), _panel(b, "b")
    pa, pb = pa.align(pb, join="outer")
    out = pa / pb.where(pb != 0)
    return out.where(np.isfinite(out))


def volatility(returns: pd.DataFrame, window: int, *, min_periods: int | None = None,
               ann_factor: float | None = None) -> pd.DataFrame:
    """Стандартное отклонение доходностей по окну [t−window+1, t] (ddof=1); × √ann_factor — годовое."""
    w, mp = _window(window, min_periods)
    if w < 2:
        raise PanelError("volatility: окно должно быть ≥ 2")
    v = _panel(returns, "returns").rolling(w, min_periods=max(mp, 2)).std(ddof=1)
    return v * np.sqrt(ann_factor) if ann_factor else v


def relative_strength(returns: pd.DataFrame, window: int, *, skip: int = 0, relative: bool = True,
                      min_periods: int | None = None) -> pd.DataFrame:
    """Накопленная доходность за окно [t−skip−window+1, t−skip] (skip — пропуск последних периодов, например
    12-1 месяцев: window=11, skip=1 на месячных данных). `relative=True` — минус среднее по активам той же даты
    (равновзвешенно), т. е. сила относительно вселенной. Доходность ≤ −100 % отклоняется."""
    w, mp = _window(window, min_periods)
    if skip < 0:
        raise PanelError("skip должен быть ≥ 0")
    r = _panel(returns, "returns")
    if (r <= -1).to_numpy().any():
        raise PanelError("доходность ≤ −100 %: похоже на цены или проценты, нужны доли")
    lr = np.log1p(r).rolling(w, min_periods=mp).sum()
    out = np.expm1(lr.shift(skip)) if skip else np.expm1(lr)
    if relative:
        out = out.sub(out.mean(axis=1), axis=0)
    return out


# ============================================================================================ формат и проверки
def to_wide(long: pd.DataFrame, value: str = "value", *, date: str = "date", asset: str = "asset") -> pd.DataFrame:
    """Длинная таблица (date, asset, value) → панель дата × актив. Повтор пары (date, asset) — ошибка."""
    d = long[[date, asset, value]].copy()
    d[date] = pd.to_datetime(d[date], utc=True).dt.tz_localize(None)          # UTC без зоны
    if d.duplicated([date, asset]).any():
        raise PanelError(f"повтор пары (дата, актив) в столбце {value}")
    w = d.pivot(index=date, columns=asset, values=value).sort_index()
    w.columns = [str(c) for c in w.columns]
    return w.astype(float)


def to_long(wide: pd.DataFrame, value: str = "value") -> pd.DataFrame:
    """Панель → длинная таблица (date, asset, value) без NaN."""
    s = _panel(wide).stack()
    s.index.names = ["date", "asset"]
    return s.rename(value).reset_index()


def check_causal(fn, *panels: pd.DataFrame, at: int | None = None, seed: int = 0) -> bool:
    """True, если fn(*panels) в строках ≤ t не меняется при замене всех данных ПОСЛЕ t случайными числами.
    t по умолчанию — середина индекса. Проверка «наоборот» для заглядывания вперёд."""
    base = fn(*panels)
    n = len(base.index)
    t = n // 2 if at is None else int(at)
    rng = np.random.default_rng(seed)
    cut = base.index[t]
    noisy = []
    for p in panels:
        q = p.copy()
        after = q.index > cut
        q.loc[after] = rng.normal(0, 0.05, size=(int(after.sum()), q.shape[1]))
        noisy.append(q)
    alt = fn(*noisy)
    a = base.loc[base.index <= cut].to_numpy(float)
    b = alt.loc[alt.index <= cut].reindex(columns=base.columns).to_numpy(float)
    return bool(np.allclose(a, b, equal_nan=True))
