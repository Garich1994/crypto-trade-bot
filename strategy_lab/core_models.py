"""CORE: целевые веса моделей A–F и HRP — чистые функции, общие для исследования (`strategy_lab/core.py`) и
виртуальных книг Alpaca Shadow (`brokers/alpaca/core_book.py`). Определения и параметры — `strategy_lab/core_def.py`
(предрегистрация); здесь только их вычисление, без сети и без состояния.

Вход любой функции — история ДО И ВКЛЮЧАЯ сессию решения (последняя строка): даты сессий `days` (номер дня или
строка ISO — нужен только месяц) и матрица поправленных (полная доходность) закрытий `closes` (T × N, столбцы —
`names`; пропуски протянуты вперёд вызывающим кодом). Выход — {символ: вес}, вес ≥ 0, сумма ≤ 1; доля денег —
1 − сумма (в исследовании — ставка 3M, в Shadow — BIL). Недостаточно истории — ValueError (решение не принимается).
"""
from __future__ import annotations

import math

import numpy as np

RISKY = ("SPY", "EFA", "IEF", "TLT", "GLD", "VNQ")
GTAA = ("SPY", "EFA", "IEF", "VNQ", "GLD")
CASH = "CASH"

GTAA_SMA_MONTHS = 10
GEM_LOOKBACK_MONTHS = 12
INVVOL_SESSIONS = 63
VT_LAMBDA, VT_WINDOW, VT_INIT, VT_TARGET, VT_CAP = 0.94, 252, 21, 0.10, 1.0
HRP_SESSIONS = 252


class NotEnoughHistory(ValueError):
    pass


def _month(d) -> int:
    if isinstance(d, str):
        return int(d[:4]) * 12 + int(d[5:7])
    x = np.datetime64(int(d), "D").astype("datetime64[M]").astype(np.int64)
    return int(x)


def month_end_rows(days) -> np.ndarray:
    """Строки последних сессий каждого месяца; последняя строка (сессия решения) — всегда включена."""
    m = np.array([_month(d) for d in days])
    if len(m) == 0:
        return np.zeros(0, np.int64)
    idx = np.flatnonzero(m[1:] != m[:-1])
    return np.r_[idx, len(m) - 1].astype(np.int64)


def _col(names, closes, sym) -> np.ndarray:
    return np.asarray(closes, float)[:, list(names).index(sym)]


def _need(x: np.ndarray, n: int, what: str) -> None:
    if len(x) < n or not np.all(np.isfinite(x[-n:])) or np.any(x[-n:] <= 0):
        raise NotEnoughHistory(f"{what}: нужно {n} значений истории")


# ============================================================================================ A, B, EW5
def equal_weight(symbols) -> dict:
    return {s: 1.0 / len(symbols) for s in symbols}


def sixty_forty() -> dict:
    return {"SPY": 0.60, "IEF": 0.40}


# ============================================================================================ C. GTAA
def gtaa(days, closes, names, assets=GTAA, sma_months: int = GTAA_SMA_MONTHS) -> dict:
    """Faber: доля 1/K удерживается, если закрытие месяца > SMA последних `sma_months` закрытий месяца."""
    me = month_end_rows(days)
    out = {}
    for s in assets:
        x = _col(names, closes, s)[me]
        _need(x, sma_months, f"GTAA {s}")
        if x[-1] > float(np.mean(x[-sma_months:])):
            out[s] = 1.0 / len(assets)
    return out


# ============================================================================================ D. GEM
def gem(days, closes, names, cash_col: str = CASH, lookback: int = GEM_LOOKBACK_MONTHS,
        us: str = "SPY", intl: str = "EFA", bonds: str = "IEF") -> dict:
    """Antonacci GEM: абсолютный моментум SPY против денег, затем относительный SPY против EFA; иначе облигации."""
    me = month_end_rows(days)
    r = {}
    for s in (us, intl, cash_col):
        x = _col(names, closes, s)[me]
        _need(x, lookback + 1, f"GEM {s}")
        r[s] = x[-1] / x[-1 - lookback] - 1.0
    if r[us] > r[cash_col]:
        return {us if r[us] >= r[intl] else intl: 1.0}
    return {bonds: 1.0}


# ============================================================================================ E. обратная волатильность
def inverse_vol(closes, names, assets=RISKY, n: int = INVVOL_SESSIONS) -> dict:
    sig = {}
    for s in assets:
        x = _col(names, closes, s)
        _need(x, n + 1, f"invvol {s}")
        lr = np.diff(np.log(x[-(n + 1):]))
        sd = float(np.std(lr, ddof=1))
        if not (sd > 0 and math.isfinite(sd)):
            raise NotEnoughHistory(f"invvol {s}: нулевая волатильность")
        sig[s] = sd
    inv = {s: 1.0 / v for s, v in sig.items()}
    tot = sum(inv.values())
    return {s: v / tot for s, v in inv.items()}


# ============================================================================================ F. таргет волатильности
def ewma_vol(r: np.ndarray, lam: float = VT_LAMBDA, init: int = VT_INIT) -> float:
    """EWMA (RiskMetrics): σ²_t = λσ²_{t−1} + (1−λ) r_t²; старт — выборочная дисперсия первых `init`; годовая ×√252."""
    r = np.asarray(r, float)
    var = float(np.var(r[:init], ddof=1))
    for x in r[init:]:
        var = lam * var + (1.0 - lam) * x * x
    return math.sqrt(var * 252.0)


def vol_target(closes, names, assets=RISKY, window: int = VT_WINDOW, target: float = VT_TARGET,
               cap: float = VT_CAP) -> dict:
    m = []
    for s in assets:
        x = _col(names, closes, s)
        _need(x, window + 1, f"voltgt {s}")
        m.append(x[-(window + 1):])
    m = np.array(m).T
    base = np.mean(m[1:] / m[:-1] - 1.0, axis=1)               # дневная доходность базы с весами 1/N
    sig = ewma_vol(base)
    e = min(cap, target / sig) if sig > 0 else cap
    return {s: e / len(assets) for s in assets}


def vol_target_exposure(closes, names, assets=RISKY, window: int = VT_WINDOW, target: float = VT_TARGET) -> float:
    return sum(vol_target(closes, names, assets, window, target).values())


# ============================================================================================ HRP
def _single_linkage(dist: np.ndarray) -> list[tuple[int, int]]:
    """Одиночная связь: слияния (a, b) по возрастанию расстояния; новые кластеры — N, N+1, …; меньший номер первым;
    равенство расстояний — меньшая пара номеров."""
    n = dist.shape[0]
    members = {i: [i] for i in range(n)}
    merges, nxt = [], n
    while len(members) > 1:
        ids = sorted(members)
        best = None
        for ia, a in enumerate(ids):
            for b in ids[ia + 1:]:
                d = min(dist[i, j] for i in members[a] for j in members[b])
                if best is None or d < best[0] - 1e-15:
                    best = (d, a, b)
        _, a, b = best
        merges.append((a, b))
        members[nxt] = members.pop(a) + members.pop(b)
        nxt += 1
    return merges


def _quasi_diag(merges: list[tuple[int, int]], n: int) -> list[int]:
    order = [n + len(merges) - 1]
    while any(c >= n for c in order):
        out = []
        for c in order:
            out += list(merges[c - n]) if c >= n else [c]
        order = out
    return order


def _cluster_var(cov: np.ndarray, idx: list[int]) -> float:
    c = cov[np.ix_(idx, idx)]
    ivp = 1.0 / np.diag(c)
    ivp /= ivp.sum()
    return float(ivp @ c @ ivp)


def hrp(closes, names, assets=RISKY, n: int = HRP_SESSIONS) -> dict:
    m = []
    for s in assets:
        x = _col(names, closes, s)
        _need(x, n + 1, f"HRP {s}")
        m.append(x[-(n + 1):])
    m = np.array(m).T
    r = m[1:] / m[:-1] - 1.0
    cov = np.cov(r, rowvar=False, ddof=1)
    sd = np.sqrt(np.diag(cov))
    corr = np.clip(cov / np.outer(sd, sd), -1.0, 1.0)
    d = np.sqrt(np.clip(0.5 * (1.0 - corr), 0.0, None))
    dd = np.sqrt(((d[:, None, :] - d[None, :, :]) ** 2).sum(axis=2))      # расстояние между столбцами d
    order = _quasi_diag(_single_linkage(dd), len(assets))
    w = np.ones(len(assets))
    clusters = [order]
    while clusters:
        clusters = [c[j:k] for c in clusters for j, k in ((0, len(c) // 2), (len(c) // 2, len(c))) if len(c) > 1]
        for i in range(0, len(clusters), 2):
            c0, c1 = clusters[i], clusters[i + 1]
            v0, v1 = _cluster_var(cov, c0), _cluster_var(cov, c1)
            a = 1.0 - v0 / (v0 + v1)
            w[c0] *= a
            w[c1] *= 1.0 - a
    w = w / w.sum()
    return {s: float(w[i]) for i, s in enumerate(assets)}


# ============================================================================================ диспетчер
MODEL_UNIVERSE = {"A": RISKY, "B": ("SPY", "IEF"), "C": GTAA, "D": ("SPY", "EFA", "IEF"), "E": RISKY, "F": RISKY,
                  "HRP": RISKY, "EW5": GTAA}
#: сколько сессий истории нужно модели (с запасом на 12 закрытий месяца для GEM и 252 доходности для F/HRP)
LOOKBACK_SESSIONS = {"A": 1, "B": 1, "C": 230, "D": 275, "E": 70, "F": 260, "HRP": 260, "EW5": 1}


def target(model: str, days, closes, names, cash_col: str = CASH) -> dict:
    """Целевые веса модели по истории до и включая последнюю строку."""
    if model == "A":
        return equal_weight(RISKY)
    if model == "B":
        return sixty_forty()
    if model == "EW5":
        return equal_weight(GTAA)
    if model == "C":
        return gtaa(days, closes, names)
    if model == "D":
        return gem(days, closes, names, cash_col=cash_col)
    if model == "E":
        return inverse_vol(closes, names)
    if model == "F":
        return vol_target(closes, names)
    if model == "HRP":
        return hrp(closes, names)
    raise KeyError(model)
