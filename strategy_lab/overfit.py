"""Статистика переобучения и множественного тестирования (директива QUANT INTELLIGENCE, P1).

Методы (каждый — с эталонными тестами в `tests/test_overfit.py` и ограничениями ниже):

* `psr`, `expected_max_sr`, `dsr` — Probabilistic и Deflated Sharpe Ratio (Bailey, López de Prado 2012, 2014).
  Sharpe — на одно наблюдение (не годовой). Ограничение: формула E[max SR] предполагает НЕЗАВИСИМЫЕ испытания;
  для коррелированных испытаний число N заменяется оценкой `n_effective` (эвристика по собственным числам
  корреляционной матрицы) — она даёт ориентир, а не точное число независимых испытаний. Поэтому отчёт хранит
  DSR и при полном N (консервативно), и при N_eff.
* `cscv_pbo` — Combinatorially Symmetric Cross-Validation и Probability of Backtest Overfitting (Bailey, Borwein,
  López de Prado, Zhu 2017): S блоков времени, все C(S, S/2) разбиений на «обучение/проверку», доля разбиений,
  где лучшая на обучении конфигурация оказалась на проверке ниже медианы. CSCV оценивает ПРОЦЕСС ВЫБОРА
  (перебор сетки), а не отдельную стратегию. Ограничение: блоки соседние по времени, без purge — подходит
  для недельных сумм R, где сделки короче блока.
* `cpcv_splits`, `cpcv_paths` — Combinatorial Purged Cross-Validation (López de Prado 2018, гл. 12): N групп,
  k групп в проверке, purge наблюдений обучения, чьи интервалы [вход, выход] пересекают проверку, и embargo
  после каждой проверочной группы; φ = k·C(N,k)/N путей. В отличие от CSCV даёт РАСПРЕДЕЛЕНИЕ
  результатов вне выборки по путям. Ограничение: для правил с малой сеткой «обучение» = выбор параметров.
* `stationary_indices` — стационарный бутстреп (Politis, Romano 1994) — общий генератор индексов
  (`backtest_engine.metrics.stationary_bootstrap`), строки ресэмплируются СОВМЕСТНО для всех стратегий,
  что сохраняет зависимость между ними и внутри ряда.
* `romano_wolf` — пошаговая поправка Romano–Wolf (2005) на t-статистиках с совместным бутстрепом; контролирует
  FWER с учётом зависимости испытаний (мощнее Бонферрони/Холма при коррелированных испытаниях).
* `hansen_spa` — Superior Predictive Ability (Hansen 2005): есть ли среди K стратегий хоть одна лучше эталона
  (по умолчанию 0 = «вне рынка»); p-значения consistent / lower / upper. Ограничение: нужен общий
  временной индекс доходностей всех стратегий (недельные суммы R) и T ≳ 100 наблюдений.

Ни один метод не заменяет существующие проверки протокола автоматически: результаты записываются в отчёт;
блокирующие правила допуска определены в `brokers/mt5/research/protocol.py` и описаны в docs.
"""
from __future__ import annotations

import itertools
import math

import numpy as np

from backtest_engine.metrics import stationary_bootstrap

EULER_GAMMA = 0.5772156649015329


def _ndtri(p: float) -> float:
    """Обратная функция нормального распределения (Acklam), точность ~1e-9 после шага Ньютона."""
    if p <= 0:
        return -math.inf
    if p >= 1:
        return math.inf
    a = (-3.969683028665376e+01, 2.209460984245205e+02, -2.759285104469687e+02, 1.383577518672690e+02,
         -3.066479806614716e+01, 2.506628277459239e+00)
    b = (-5.447609879822406e+01, 1.615858368580409e+02, -1.556989798598866e+02, 6.680131188771972e+01,
         -1.328068155288572e+01)
    c = (-7.784894002430293e-03, -3.223964580411365e-01, -2.400758277161838e+00, -2.549732539343734e+00,
         4.374664141464968e+00, 2.938163982698783e+00)
    d = (7.784695709041462e-03, 3.224671290700398e-01, 2.445134137142996e+00, 3.754408661907416e+00)
    lo = 0.02425
    if p < lo:
        q = math.sqrt(-2 * math.log(p))
        x = (((((c[0] * q + c[1]) * q + c[2]) * q + c[3]) * q + c[4]) * q + c[5]) / \
            ((((d[0] * q + d[1]) * q + d[2]) * q + d[3]) * q + 1)
    elif p > 1 - lo:
        q = math.sqrt(-2 * math.log(1 - p))
        x = -(((((c[0] * q + c[1]) * q + c[2]) * q + c[3]) * q + c[4]) * q + c[5]) / \
            ((((d[0] * q + d[1]) * q + d[2]) * q + d[3]) * q + 1)
    else:
        q = p - 0.5
        r = q * q
        x = (((((a[0] * r + a[1]) * r + a[2]) * r + a[3]) * r + a[4]) * r + a[5]) * q / \
            (((((b[0] * r + b[1]) * r + b[2]) * r + b[3]) * r + b[4]) * r + 1)
    e = 0.5 * math.erfc(-x / math.sqrt(2)) - p                # шаг Ньютона
    return x - e * math.sqrt(2 * math.pi) * math.exp(x * x / 2)


def norm_cdf(x: float) -> float:
    return 0.5 * math.erfc(-x / math.sqrt(2))


def moments(x) -> tuple[float, float, float, int]:
    """(Sharpe на наблюдение, асимметрия, эксцесс НЕ избыточный — у нормального 3, T)."""
    x = np.asarray(x, float)
    t = len(x)
    if t < 3 or x.std(ddof=1) == 0:
        return 0.0, 0.0, 3.0, t
    m, s = x.mean(), x.std(ddof=1)
    z = (x - m) / x.std(ddof=0)
    return float(m / s), float(np.mean(z ** 3)), float(np.mean(z ** 4)), t


def psr(sr: float, t: int, skew: float = 0.0, kurt: float = 3.0, sr_star: float = 0.0) -> float | None:
    """P(истинный SR > sr_star) с поправкой на длину ряда, асимметрию и толстые хвосты."""
    if t < 2:
        return None
    den = 1 - skew * sr + (kurt - 1) / 4 * sr * sr
    if den <= 0:
        return None
    return norm_cdf((sr - sr_star) * math.sqrt(t - 1) / math.sqrt(den))


def expected_max_sr(n_trials: float, var_sr: float) -> float:
    """Ожидаемый максимум SR среди n НЕЗАВИСИМЫХ испытаний с нулевым истинным SR и дисперсией оценок var_sr."""
    if n_trials <= 1 or var_sr <= 0:
        return 0.0
    n = float(n_trials)
    return math.sqrt(var_sr) * ((1 - EULER_GAMMA) * _ndtri(1 - 1 / n) + EULER_GAMMA * _ndtri(1 - 1 / (n * math.e)))


def dsr(x, n_trials: float, var_sr: float) -> dict:
    """Deflated Sharpe Ratio ряда x при n_trials испытаниях (дисперсия SR между испытаниями var_sr)."""
    sr, sk, ku, t = moments(x)
    sr0 = expected_max_sr(n_trials, var_sr)
    return {"sr": round(sr, 5), "t": t, "skew": round(sk, 4), "kurtosis": round(ku, 4), "n_trials": n_trials,
            "var_sr": var_sr, "sr0": round(sr0, 5), "dsr": psr(sr, t, sk, ku, sr0), "psr0": psr(sr, t, sk, ku, 0.0)}


def n_effective(matrix: np.ndarray) -> float:
    """Эффективное число независимых испытаний: (Σλ)² / Σλ² по корреляционной матрице столбцов (участие).
    1 — все испытания одинаковы, K — независимы. Эвристика (см. ограничения в начале модуля)."""
    m = np.asarray(matrix, float)
    if m.ndim != 2 or m.shape[1] < 2:
        return float(m.shape[1]) if m.ndim == 2 else 1.0
    keep = m.std(axis=0) > 0
    m = m[:, keep]
    if m.shape[1] < 2:
        return 1.0
    c = np.corrcoef(m, rowvar=False)
    lam = np.clip(np.linalg.eigvalsh(np.nan_to_num(c)), 0, None)
    return float(lam.sum() ** 2 / (lam ** 2).sum())


# ---------------------------------------------------------------------------------------------- CSCV / PBO
def _sharpe_cols(m: np.ndarray) -> np.ndarray:
    sd = m.std(axis=0, ddof=1)
    with np.errstate(divide="ignore", invalid="ignore"):
        s = np.where(sd > 0, m.mean(axis=0) / sd, 0.0)
    return s


def _rank_avg(v: np.ndarray) -> np.ndarray:
    order = np.argsort(v, kind="mergesort")
    r = np.empty(len(v))
    r[order] = np.arange(1, len(v) + 1)
    for val in np.unique(v):                         # средний ранг для одинаковых значений
        idx = np.flatnonzero(v == val)
        if len(idx) > 1:
            r[idx] = r[idx].mean()
    return r


def cscv_pbo(matrix: np.ndarray, s: int = 10, metric=_sharpe_cols) -> dict:
    """matrix: T наблюдений × N конфигураций (например, недельные суммы R каждой точки сетки)."""
    m = np.asarray(matrix, float)
    t, n = m.shape
    if n < 2 or s % 2 or t < 2 * s:
        return {"pbo": None, "reason": f"нужно ≥ 2 конфигураций и ≥ {2 * s} наблюдений (T={t}, N={n})"}
    blocks = np.array_split(np.arange(t), s)
    lam, is_best, oos_best, loss = [], [], [], 0
    for comb in itertools.combinations(range(s), s // 2):
        tr = np.concatenate([blocks[i] for i in comb])
        te = np.concatenate([blocks[i] for i in range(s) if i not in comb])
        mi, mo = metric(m[tr]), metric(m[te])
        k = int(np.argmax(mi))
        w = _rank_avg(mo)[k] / (n + 1)
        lam.append(math.log(w / (1 - w)))
        is_best.append(mi[k])
        oos_best.append(mo[k])
        loss += mo[k] < 0
    lam = np.array(lam)
    slope = float(np.polyfit(is_best, oos_best, 1)[0]) if len(set(is_best)) > 1 else None
    return {"pbo": float(np.mean(lam <= 0)), "splits": int(len(lam)), "s": s, "n_configs": n, "t": t,
            "logit_median": float(np.median(lam)), "prob_oos_loss": float(loss / len(lam)),
            "degradation_slope": slope}


# ---------------------------------------------------------------------------------------------- CPCV
def cpcv_splits(entry_t, exit_t, n_groups: int, k: int, *, embargo_s: int = 0, t0: int | None = None,
                t1: int | None = None) -> list[dict]:
    """Разбиения CPCV по наблюдениям с интервалами [entry_t, exit_t]. Группы — равные отрезки календаря
    [t0, t1). Возвращает для каждого из C(N,k) разбиений проверочные группы, маски проверки и обучения
    (обучение очищено purge и embargo)."""
    e = np.asarray(entry_t, np.int64)
    x = np.asarray(exit_t, np.int64)
    t0 = int(e.min()) if t0 is None else t0
    t1 = int(x.max()) + 1 if t1 is None else t1
    edges = np.linspace(t0, t1, n_groups + 1).astype(np.int64)
    grp = np.clip(np.searchsorted(edges, e, side="right") - 1, 0, n_groups - 1)
    out = []
    for comb in itertools.combinations(range(n_groups), k):
        test = np.isin(grp, comb)
        train = ~test
        for g in comb:
            a, b = int(edges[g]), int(edges[g + 1])
            train &= ~((e < b) & (x >= a))                     # purge: интервал пересекает проверочную группу
            train &= ~((e >= b) & (e < b + embargo_s))         # embargo после группы
        out.append({"test_groups": comb, "test": test, "train": train})
    return out


def cpcv_paths(n_groups: int, k: int) -> list[list[int]]:
    """Пути: для каждой группы g j-й путь берёт j-е разбиение, где g в проверке. Число путей k·C(N,k)/N."""
    combs = list(itertools.combinations(range(n_groups), k))
    per_group = {g: [i for i, c in enumerate(combs) if g in c] for g in range(n_groups)}
    n_paths = len(per_group[0])
    return [[per_group[g][j] for g in range(n_groups)] for j in range(n_paths)]


def cpcv_select(configs: list[dict], n_groups: int = 6, k: int = 2, *, embargo_s: int = 0, min_trades: int = 30,
                t0: int | None = None, t1: int | None = None) -> dict:
    """CPCV для выбора параметров правила. configs: [{"params", "entry_t", "exit_t", "r"}] — сделки КАЖДОЙ
    точки сетки на одном отрезке. На обучении выбирается точка с лучшей t-статистикой (≥ min_trades), её сделки
    на проверочных группах собираются в пути. Итог — распределение ожидания R по путям."""
    allx = np.concatenate([np.asarray(c["exit_t"]) for c in configs if len(c["r"])] or [np.array([0])])
    alle = np.concatenate([np.asarray(c["entry_t"]) for c in configs if len(c["r"])] or [np.array([0])])
    t0 = int(alle.min()) if t0 is None else t0
    t1 = int(allx.max()) + 1 if t1 is None else t1
    combs = list(itertools.combinations(range(n_groups), k))
    edges = np.linspace(t0, t1, n_groups + 1).astype(np.int64)
    split_cfg = []
    per = [cpcv_splits(c["entry_t"], c["exit_t"], n_groups, k, embargo_s=embargo_s, t0=t0, t1=t1)
           if len(c["r"]) else None for c in configs]
    for si in range(len(combs)):
        best, best_sc = None, -math.inf
        for ci, c in enumerate(configs):
            if per[ci] is None:
                continue
            r = np.asarray(c["r"], float)[per[ci][si]["train"]]
            if len(r) < min_trades or r.std(ddof=1) == 0:
                continue
            sc = r.mean() / r.std(ddof=1) * math.sqrt(len(r))
            if sc > best_sc:
                best, best_sc = ci, sc
        split_cfg.append(best)
    paths = cpcv_paths(n_groups, k)
    res = []
    for path in paths:
        rs = []
        for g, si in enumerate(path):
            ci = split_cfg[si]
            if ci is None:
                continue
            c = configs[ci]
            e = np.asarray(c["entry_t"], np.int64)
            in_g = (e >= edges[g]) & (e < edges[g + 1])
            rs += list(np.asarray(c["r"], float)[in_g])
        res.append({"trades": len(rs), "expectancy_r": float(np.mean(rs)) if rs else None})
    ex = np.array([p["expectancy_r"] for p in res if p["expectancy_r"] is not None])
    return {"n_groups": n_groups, "k": k, "splits": len(combs), "paths": len(paths), "embargo_s": embargo_s,
            "path_expectancy": res, "share_paths_positive": float(np.mean(ex > 0)) if len(ex) else None,
            "median_path_expectancy": float(np.median(ex)) if len(ex) else None,
            "selected_per_split": [configs[i]["params"] if i is not None else None for i in split_cfg]}


# ---------------------------------------------------------------------------------------------- бутстреп-тесты
def stationary_indices(t: int, n_boot: int, seed: int, mean_block: float | None = None) -> np.ndarray:
    return stationary_bootstrap(np.zeros(t), n_boot, seed, mean_block)


def romano_wolf(x: np.ndarray, *, n_boot: int = 1000, seed: int = 31, mean_block: float | None = None) -> dict:
    """x: T × K доходностей (против эталона 0). H0_k: μ_k ≤ 0. Скорректированные p-значения (stepdown)."""
    x = np.asarray(x, float)
    t, k = x.shape
    mu, sd = x.mean(0), x.std(0, ddof=1)
    sd = np.where(sd > 0, sd, np.inf)
    stat = math.sqrt(t) * mu / sd
    idx = stationary_indices(t, n_boot, seed, mean_block)
    boot = np.empty((n_boot, k))
    for b in range(n_boot):
        xb = x[idx[b]]
        sdb = xb.std(0, ddof=1)
        sdb = np.where(sdb > 0, sdb, np.inf)
        boot[b] = math.sqrt(t) * (xb.mean(0) - mu) / sdb       # центрировано: распределение при H0
    order = np.argsort(-stat)
    p_adj = np.empty(k)
    prev = 0.0
    for j, h in enumerate(order):
        rest = order[j:]
        mx = boot[:, rest].max(axis=1)
        p = float(np.mean(mx >= stat[h]))
        prev = max(prev, p)
        p_adj[h] = prev
    raw = np.array([float(np.mean(boot[:, h] >= stat[h])) for h in range(k)])
    return {"t_stat": stat.tolist(), "p_raw": raw.tolist(), "p_adjusted": p_adj.tolist(), "n_boot": n_boot,
            "seed": seed, "T": t, "K": k}


def hansen_spa(x: np.ndarray, *, n_boot: int = 1000, seed: int = 37, mean_block: float | None = None) -> dict:
    """x: T × K относительных доходностей (стратегия − эталон). H0: ни одна стратегия не лучше эталона."""
    x = np.asarray(x, float)
    t, k = x.shape
    d = x.mean(0)
    idx = stationary_indices(t, n_boot, seed, mean_block)
    bm = np.array([x[i].mean(0) for i in idx])                 # n_boot × K
    omega = np.sqrt(t) * bm.std(0, ddof=1)
    omega = np.where(omega > 0, omega, np.inf)
    t_spa = max(float(np.max(math.sqrt(t) * d / omega)), 0.0)
    thr = -math.sqrt(2 * math.log(math.log(t))) if t > 15 else -math.inf
    # μ̂ — оценка средних при H0 (μ ≤ 0): upper = 0 (наименее благоприятная, консервативно), lower = min(d̄, 0),
    # consistent = d̄ только у явно худших эталона (√T·d̄/ω ≤ −√(2 ln ln T)), иначе 0
    g = {"consistent": np.where(math.sqrt(t) * d / omega <= thr, d, 0.0),
         "lower": np.minimum(d, 0.0), "upper": np.zeros_like(d)}
    out = {"t_spa": t_spa, "T": t, "K": k, "n_boot": n_boot, "seed": seed}
    for name, mu in g.items():
        z = math.sqrt(t) * (bm - d + mu) / omega                 # Z* = √T(d̄* − d̄ + μ̂)/ω
        ts = np.maximum(z.max(axis=1), 0.0)
        out[f"p_{name}"] = float(np.mean(ts >= t_spa))
    return out


def weekly_matrix(series: list[tuple[np.ndarray, np.ndarray]], t0: int, t1: int, week_s: int = 7 * 86400) -> np.ndarray:
    """[(exit_t, r)] для K испытаний → матрица недель × K (сумма R сделок, закрытых в неделю; 0 — нет сделок)."""
    w0 = t0 // week_s
    nw = int(t1 // week_s - w0 + 1)
    m = np.zeros((max(nw, 0), len(series)))
    for j, (xt, r) in enumerate(series):
        if len(r) == 0:
            continue
        w = np.asarray(xt, np.int64) // week_s - w0
        ok = (w >= 0) & (w < nw)
        np.add.at(m[:, j], w[ok], np.asarray(r, float)[ok])
    return m
