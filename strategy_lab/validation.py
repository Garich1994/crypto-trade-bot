"""Достоверность результатов исследований: блочный бутстреп, DSR по реальному числу испытаний, PBO, эффективный
размер выборки, минимальная выборка и карта использованных данных (Agent 5 «research integrity», 2026-12-09).

Модуль ДОПОЛНЯЕТ существующие проверки (`strategy_lab/stats.py`, `strategy_lab/overfit.py`, протокол
`brokers/mt5/research/protocol.py`) и ничего в них не меняет. Он только читает: CSV-ряды, реестр испытаний
(`mode=ro`) и журналы (`mode=ro`). Ордеров, допусков и записей в рабочие базы нет.

Методы (ссылки — в docs/RESEARCH_VALIDATION.md):

* `optimal_block_length` — автоматическая длина блока (Politis, White 2004; поправка Patton, Politis, White 2009):
  по автоковариациям ряда с «плоской вершиной» ядра. Длина блока не задаётся «на глаз».
* `block_indices`, `bootstrap_ci` — стационарный (Politis, Romano 1994) или круговой (Politis, Romano 1992) блочный
  бутстреп интервалов для среднего, Sharpe и profit factor. Для сделок ресэмплируются КЛАСТЕРЫ (сделки, открытые в
  один календарный период, — вместе), что сохраняет одновременную корреляцию инструментов и автокорреляцию.
* `dsr_report` — Deflated Sharpe Ratio (Bailey, López de Prado 2014) при реальном числе испытаний реестра
  (`registry_trials`: точки сеток + учёт испытаний вне реестра) и при размере собственной сетки.
* `pbo` — Probability of Backtest Overfitting через CSCV (Bailey, Borwein, López de Prado, Zhu 2017) — обёртка
  `overfit.cscv_pbo` с явной пометкой «неприменимо», если выбора между вариантами не было или ряд короткий.
* `neff_series`, `neff_trades`, `neff_assets`, `kish_neff` — эффективное число независимых наблюдений:
  долгосрочная дисперсия (автокорреляция), эффект плана для кластеров сделок (Kish 1965), корреляция инструментов.
* `min_trl`, `min_sample` — минимальная длина ряда: Minimum Track Record Length (Bailey, López de Prado 2012) и
  число независимых наблюдений, при котором наблюдаемое среднее отличимо от нуля (95 %, односторонне) с учётом
  текущей волатильности — вместо произвольных порогов «30/100 сделок».
* `usage_map`, `prospective_holdout` — какие календарные периоды истории ни разу не использовались для оценки
  результатов (по реестру), и с какого момента новые наблюдения считаются независимыми.
* `validate_returns`, `validate_trades`, `validate_dir` — сводная проверка рядов (дневные доходности gross/net или
  списки сделок) и отчёт JSON + таблица на русском.

Ни одно число здесь не является вероятностью прибыли в будущем.
"""
from __future__ import annotations

import csv
import json
import math
import os
import sqlite3
import time
from datetime import date, datetime, timezone
from pathlib import Path

import numpy as np

from strategy_lab import overfit as O

LEVEL = 0.95
ALPHA = 0.05
POWER = 0.80
N_BOOT = 2000
SEED = 7
DSR_PASS = 0.95          # DSR ≥ 0.95 — доверие 95 % к тому, что истинный Sharpe выше ожидаемого максимума шума
PBO_PASS = 0.5           # PBO > 0.5 — выбор «лучшего» варианта на истории чаще ошибается, чем нет
DAY_S = 86400


# ============================================================================================ автоковариации и блоки
def _acov(x: np.ndarray, max_lag: int) -> np.ndarray:
    n = len(x)
    xc = x - x.mean()
    return np.array([float(np.dot(xc[: n - k], xc[k:]) / n) for k in range(max_lag + 1)])


def _flat_top(t: np.ndarray) -> np.ndarray:
    a = np.abs(t)
    return np.where(a <= 0.5, 1.0, np.where(a <= 1.0, 2.0 * (1.0 - a), 0.0))


def _bandwidth(x: np.ndarray) -> tuple[int, np.ndarray]:
    """M = 2·m̂: m̂ — наименьший лаг, после которого K_n подряд автокорреляций незначимы (Politis 2003)."""
    n = len(x)
    kn = max(5, int(math.ceil(math.sqrt(math.log10(n)))))
    mmax = min(n - 1, int(math.ceil(math.sqrt(n))) + kn)
    ac = _acov(x, mmax)
    if ac[0] <= 0:
        return 1, ac
    rho = ac / ac[0]
    thr = 1.959963984540054 * math.sqrt(math.log10(n) / n)
    m_hat = None
    for m in range(0, mmax - kn + 1):
        if np.all(np.abs(rho[m + 1: m + kn + 1]) < thr):
            m_hat = m
            break
    if m_hat is None:
        m_hat = mmax
    return int(min(max(2 * m_hat, 1), mmax)), ac


def long_run_variance(x) -> dict:
    """Долгосрочная дисперсия (2π·f(0)) с ядром «плоская вершина»; γ0 — обычная дисперсия (делитель n)."""
    x = np.asarray(x, float)
    n = len(x)
    if n < 8:
        g0 = float(np.var(x)) if n else 0.0
        return {"gamma0": g0, "lrv": g0, "bandwidth": 0, "G": 0.0}
    m, ac = _bandwidth(x)
    k = np.arange(1, m + 1)
    w = _flat_top(k / m)
    g = float(ac[0] + 2 * np.sum(w * ac[1: m + 1]))
    big_g = float(2 * np.sum(w * k * ac[1: m + 1]))
    return {"gamma0": float(ac[0]), "lrv": g, "bandwidth": m, "G": big_g}


def optimal_block_length(x) -> dict:
    """Оптимальная средняя длина блока для стационарного и кругового бутстрепа (Politis–White 2004/2009).
    Нет автокорреляции → длина 1 (обычный бутстреп)."""
    x = np.asarray(x, float)
    n = len(x)
    if n < 8:
        return {"stationary": 1.0, "circular": 1.0, "n": n, "note": "меньше 8 наблюдений — блоки не оцениваются"}
    lr = long_run_variance(x)
    g, big_g = lr["lrv"], lr["G"]
    bmax = math.ceil(min(3 * math.sqrt(n), n / 3))
    if g <= 0 or big_g == 0:
        b_sb = b_cb = 1.0
    else:
        b_sb = (2 * big_g ** 2 / (2 * g ** 2)) ** (1 / 3) * n ** (1 / 3)
        b_cb = (2 * big_g ** 2 / (4 / 3 * g ** 2)) ** (1 / 3) * n ** (1 / 3)
    clip = lambda b: float(min(max(b, 1.0), bmax))  # noqa: E731
    return {"stationary": clip(b_sb), "circular": clip(b_cb), "n": n, "bandwidth": lr["bandwidth"], "b_max": bmax}


def block_indices(n: int, n_boot: int, *, block: float, method: str = "stationary", seed: int = SEED) -> np.ndarray:
    """Индексы бутстрепа n_boot × n. stationary: блоки геометрической длины со средним `block`;
    circular: блоки фиксированной длины round(block); оба — с переходом через конец ряда."""
    rng = np.random.default_rng(seed)
    if n <= 0:
        return np.zeros((n_boot, 0), np.int64)
    j = np.arange(n)
    if method == "circular":
        b = max(1, int(round(block)))
        k = int(math.ceil(n / b))
        starts = rng.integers(0, n, size=(n_boot, k))
        return ((starts[:, :, None] + np.arange(b)[None, None, :]).reshape(n_boot, -1)[:, :n]) % n
    if method != "stationary":
        raise ValueError(f"неизвестный метод бутстрепа {method}")
    p = 1.0 / max(1.0, float(block))
    new = rng.random((n_boot, n)) < p
    new[:, 0] = True
    starts = rng.integers(0, n, size=(n_boot, n))
    j0 = np.maximum.accumulate(np.where(new, j[None, :], 0), axis=1)          # начало текущего блока
    return (np.take_along_axis(starts, j0, axis=1) + (j[None, :] - j0)) % n


# ============================================================================================ бутстреп-интервалы
def _clusters(x: np.ndarray, cluster) -> tuple[np.ndarray, ...]:
    """Суммы по кластерам в порядке первого появления (ряд предполагается упорядоченным по времени)."""
    if cluster is None:
        return x, np.ones(len(x)), x * x, np.where(x > 0, x, 0.0), np.where(x < 0, -x, 0.0)
    cl = np.asarray(cluster)
    _, first, inv = np.unique(cl, return_index=True, return_inverse=True)
    order = np.argsort(first, kind="mergesort")             # кластеры по времени первого появления
    rank = np.empty(len(order), np.int64)
    rank[order] = np.arange(len(order))
    g = rank[inv]
    c = len(order)
    out = []
    for v in (x, np.ones(len(x)), x * x, np.where(x > 0, x, 0.0), np.where(x < 0, -x, 0.0)):
        s = np.zeros(c)
        np.add.at(s, g, v)
        out.append(s)
    return tuple(out)


def _point(x: np.ndarray) -> dict:
    n = len(x)
    m = float(x.mean()) if n else None
    sd = float(x.std(ddof=1)) if n > 1 else None
    gain, loss = float(x[x > 0].sum()), float(-x[x < 0].sum())
    pf = (gain / loss) if loss > 0 else (None if gain == 0 else math.inf)
    return {"n": n, "mean": m, "sd": sd, "sharpe": (m / sd) if sd else None, "profit_factor": pf}


def bootstrap_ci(x, *, clusters=None, method: str = "stationary", block: float | None = None, n_boot: int = N_BOOT,
                 seed: int = SEED, level: float = LEVEL, ann_factor: float | None = None) -> dict:
    """Интервалы для среднего, Sharpe (на наблюдение; × √ann_factor — годовой) и profit factor.

    `clusters` — метка кластера каждого наблюдения (например, день входа сделки): ресэмплируются целые кластеры
    блоками соседних кластеров. Длина блока по умолчанию — `optimal_block_length` по остаткам сумм кластеров.
    p-значение — H0 «среднее ≤ 0» по центрированному бутстрепу (+1 в числителе и знаменателе)."""
    x = np.asarray(x, float)
    pt = _point(x)
    out = {"point": pt, "method": method, "n_boot": n_boot, "seed": seed, "level": level,
           "clustered": clusters is not None}
    if len(x) < 3 or not pt["sd"]:
        out.update({"ci_mean": None, "ci_sharpe": None, "ci_pf": None, "p_value": None,
                    "note": "меньше 3 наблюдений или нулевая дисперсия — интервалы не считаются"})
        return out
    s, cnt, sq, gn, ls = _clusters(x, clusters)
    c = len(s)
    mu = pt["mean"]
    if c < 3:
        out.update({"ci_mean": None, "ci_sharpe": None, "ci_pf": None, "p_value": None, "units": int(c),
                    "note": f"всего {c} кластер(а) — независимых единиц для бутстрепа нет, интервалы не считаются"})
        return out
    if block is None:
        bl = optimal_block_length(s - cnt * mu)
        block = bl["stationary"] if method == "stationary" else bl["circular"]
    out.update({"block": float(block), "units": int(c)})
    means, shs, pfs = [], [], []
    chunk = max(1, int(4_000_000 // max(c, 1)))
    for i in range(0, n_boot, chunk):
        k = min(chunk, n_boot - i)
        idx = block_indices(c, k, block=block, method=method, seed=seed + i)
        S, N, Q, G, L = (a[idx].sum(axis=1) for a in (s, cnt, sq, gn, ls))
        m = S / N
        var = np.maximum(Q - N * m * m, 0.0) / np.maximum(N - 1, 1)
        sd = np.sqrt(var)
        with np.errstate(divide="ignore", invalid="ignore"):
            means.append(m)
            shs.append(np.where(sd > 0, m / sd, np.nan))
            pfs.append(np.where(L > 0, G / L, np.inf))
    means, shs, pfs = np.concatenate(means), np.concatenate(shs), np.concatenate(pfs)
    a = (1 - level) / 2

    def q(v):
        v = v[np.isfinite(v)]
        return [float(np.quantile(v, a)), float(np.quantile(v, 1 - a))] if len(v) else None

    out["ci_mean"] = q(means)
    out["ci_sharpe"] = q(shs)
    big = np.where(np.isfinite(pfs), pfs, 1e300)                   # PF = ∞ (нет убытков) остаётся в распределении
    lo_hi = [float(np.quantile(big, a)), float(np.quantile(big, 1 - a))] if len(big) else None
    out["ci_pf"] = [v if v < 1e299 else math.inf for v in lo_hi] if lo_hi else None
    out["pf_infinite_share"] = float(np.mean(~np.isfinite(pfs)))
    out["p_value"] = float((np.sum(means - mu >= mu) + 1) / (n_boot + 1))
    if ann_factor:
        r = math.sqrt(ann_factor)
        out["sharpe_annual"] = pt["sharpe"] * r if pt["sharpe"] is not None else None
        out["ci_sharpe_annual"] = [v * r for v in out["ci_sharpe"]] if out["ci_sharpe"] else None
    return out


# ============================================================================================ эффективный размер
def kish_neff(weights) -> float:
    """Эффективный размер взвешенной выборки (Kish 1965): (Σw)² / Σw²."""
    w = np.asarray(weights, float)
    d = float(np.sum(w * w))
    return float(np.sum(w) ** 2 / d) if d > 0 else 0.0


def neff_series(x) -> dict:
    """n_eff = n·γ0 / долгосрочная дисперсия: сколько независимых наблюдений даёт ту же точность среднего.
    Отрицательная автокорреляция могла бы дать n_eff > n — ограничено n (консервативно)."""
    x = np.asarray(x, float)
    n = len(x)
    if n < 8:
        return {"n": n, "n_eff": float(n), "ratio": 1.0, "note": "меньше 8 наблюдений — без поправки"}
    lr = long_run_variance(x)
    if lr["gamma0"] <= 0:
        return {"n": n, "n_eff": float(n), "ratio": 1.0, "note": "нулевая дисперсия"}
    ne = n * lr["gamma0"] / lr["lrv"] if lr["lrv"] > 0 else float(n)
    ne = float(min(max(ne, 1.0), n))
    return {"n": n, "n_eff": ne, "ratio": ne / n, "bandwidth": lr["bandwidth"],
            "method": "долгосрочная дисперсия, ядро «плоская вершина»"}


def overlap_groups(entry_t, exit_t) -> int:
    """Число групп пересекающихся по времени удержания сделок (сделки одной группы несут общий рыночный риск)."""
    e = np.asarray(entry_t, np.int64)
    x = np.asarray(exit_t, np.int64)
    if len(e) == 0:
        return 0
    o = np.argsort(e, kind="mergesort")
    groups, end = 1, x[o[0]]
    for i in o[1:]:
        if e[i] >= end:
            groups += 1
            end = x[i]
        else:
            end = max(end, x[i])
    return int(groups)


def neff_trades(entry_t, r, *, period_s: int = DAY_S, exit_t=None) -> dict:
    """Эффективное число независимых сделок.

    1. Кластеры — сделки, открытые в один календарный период (`period_s`, по умолчанию сутки): эффект плана
       deff = Σ_c (S_c − m_c·μ)² / Σ_i (r_i − μ)² (кластерно-устойчивая дисперсия среднего), n_eff = n / deff.
    2. Автокорреляция между соседними кластерами — долгосрочная дисперсия остатков S_c − m_c·μ.
    Итог `n_eff` учитывает оба эффекта (ограничен n). `overlap_groups` — справочно: число групп пересекающихся
    удержаний (самая консервативная оценка «независимых ставок»)."""
    t = np.asarray(entry_t, np.int64)
    x = np.asarray(r, float)
    n = len(x)
    out = {"n": n, "period_s": period_s}
    if n < 3:
        out.update({"n_eff": float(n), "ratio": 1.0, "note": "меньше 3 сделок"})
        return out
    o = np.argsort(t, kind="mergesort")
    t, x = t[o], x[o]
    mu = x.mean()
    ss = float(np.sum((x - mu) ** 2))
    s, cnt, *_ = _clusters(x, t // period_s)
    e = s - cnt * mu
    c = len(s)
    if c < 3:                       # кластерная оценка не определена: каждая группа — одна независимая единица
        out.update({"clusters": int(c), "mean_cluster_size": float(n / c), "design_effect": None,
                    "n_eff_clusters": float(c), "n_eff": float(c), "ratio": c / n,
                    "note": f"всего {c} кластер(а) — n_eff принят равным числу кластеров"})
        return out
    deff = float(np.sum(e * e) / ss) if ss > 0 else 1.0
    ne_cl = float(min(n, n / deff)) if deff > 0 else float(n)
    lr = long_run_variance(e) if c >= 8 else {"lrv": float(np.mean(e * e)), "bandwidth": 0}
    sigma2 = ss / n
    ne = float(min(n, max(1.0, sigma2 * n * n / (c * lr["lrv"])))) if lr["lrv"] > 0 else ne_cl
    out.update({"clusters": int(c), "mean_cluster_size": float(n / c), "design_effect": deff,
                "n_eff_clusters": ne_cl, "n_eff": ne, "ratio": ne / n, "bandwidth": lr["bandwidth"]})
    if exit_t is not None:
        out["overlap_groups"] = overlap_groups(np.asarray(entry_t)[o], np.asarray(exit_t)[o])
    return out


def neff_assets(matrix) -> dict | None:
    """Корреляция K рядов (столбцы): средняя попарная ρ̄, k/(1+(k−1)ρ̄) и «участие» по собственным числам."""
    m = np.asarray(matrix, float)
    if m.ndim != 2 or m.shape[1] < 2 or m.shape[0] < 3:
        return None
    keep = m.std(axis=0) > 0
    m = m[:, keep]
    k = m.shape[1]
    if k < 2:
        return None
    c = np.corrcoef(m, rowvar=False)
    iu = np.triu_indices(k, 1)
    rho = float(np.nanmean(c[iu]))
    return {"k": int(k), "mean_pair_corr": rho, "n_eff_kish": float(k / (1 + (k - 1) * max(rho, 0.0))),
            "n_eff_eigen": float(O.n_effective(m))}


# ============================================================================================ минимальная выборка
def min_trl(sr: float | None, skew: float = 0.0, kurt: float = 3.0, *, sr_star: float = 0.0,
            alpha: float = ALPHA) -> float | None:
    """Minimum Track Record Length (Bailey, López de Prado 2012): сколько наблюдений нужно, чтобы PSR(sr_star) ≥ 1−α
    при наблюдаемых Sharpe (на наблюдение), асимметрии и эксцессе (не избыточном). None — Sharpe ≤ sr_star."""
    if sr is None or sr <= sr_star:
        return None
    z = O._ndtri(1 - alpha)
    den = 1 - skew * sr + (kurt - 1) / 4 * sr * sr
    if den <= 0:
        return None
    return float(1 + den * (z / (sr - sr_star)) ** 2)


def min_sample(mean: float | None, sd: float | None, *, alpha: float = (1 - LEVEL) / 2, power: float = POWER,
               neff_ratio: float = 1.0, per_year: float | None = None, have: int | None = None) -> dict:
    """Сколько НЕЗАВИСИМЫХ наблюдений нужно, чтобы наблюдаемое среднее было отличимо от нуля: нижняя граница
    ДВУСТОРОННЕГО 95 % интервала > 0 (то же правило, что в `verdict`; односторонний уровень α = 0.025).
    `n_ci` — при таком же среднем (мощность 50 %), `n_power` — с мощностью `power`.
    Пересчёт в «сырые» наблюдения делится на долю n_eff/n, в годы — по наблюдаемой частоте `per_year`."""
    if mean is None or sd is None or sd <= 0:
        return {"applicable": False, "reason": "нет оценки среднего или волатильности"}
    if mean <= 0:
        return {"applicable": False, "reason": f"наблюдаемое среднее {mean:+.4g} ≤ 0 — обнаруживать нечего"}
    za, zb = O._ndtri(1 - alpha), O._ndtri(power)
    n_ci = (za * sd / mean) ** 2
    n_pw = ((za + zb) * sd / mean) ** 2
    ratio = min(max(neff_ratio, 1e-9), 1.0)
    out = {"applicable": True, "alpha": alpha, "power": power, "mean": mean, "sd": sd,
           "n_independent_ci": math.ceil(n_ci), "n_independent_power": math.ceil(n_pw), "neff_ratio": ratio,
           "n_raw_ci": math.ceil(n_ci / ratio), "n_raw_power": math.ceil(n_pw / ratio)}
    if per_year:
        out["years_ci"] = out["n_raw_ci"] / per_year
        out["years_power"] = out["n_raw_power"] / per_year
        out["per_year"] = per_year
    if have is not None:
        out["have"] = have
        out["share_of_needed_ci"] = have / out["n_raw_ci"] if out["n_raw_ci"] else None
    return out


# ============================================================================================ DSR и испытания
def ro_connect(path) -> sqlite3.Connection:
    """Соединение ТОЛЬКО на чтение (`mode=ro`): рабочие базы не изменяются."""
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(p)
    con = sqlite3.connect(f"file:{p.as_posix()}?mode=ro", uri=True, timeout=30)
    con.row_factory = sqlite3.Row
    return con


def default_registry() -> Path:
    return Path(os.environ.get("CP_MT5_REGISTRY") or Path.home() / "cp-private" / "mt5" / "strategy_lab_mt5.db")


def registry_trials(path=None) -> dict:
    """Реальное число испытаний реестра (как `Registry.total_trials`, но только чтение)."""
    con = ro_connect(path or default_registry())
    try:
        one = lambda q: con.execute(q).fetchone()[0]  # noqa: E731
        grid = one("SELECT COUNT(*) FROM is_grid")
        led = con.execute("SELECT COALESCE(SUM(trials_lower_bound),0), COALESCE(SUM(oos_opened),0) "
                          "FROM trial_ledger").fetchone()
        oos = one("SELECT COUNT(*) FROM runs WHERE segment='oos'")
        ext = one("SELECT COALESCE(SUM(oos_tests),0) FROM external_tests")
        return {"is_grid_trials": int(grid), "outside_registry_lower_bound": int(led[0]),
                "total_trials_lower_bound": int(grid) + int(led[0]), "oos_tests": int(oos),
                "external_oos_tests": int(ext), "global_oos_family": int(oos) + int(ext),
                "studies": int(one("SELECT COUNT(*) FROM studies")), "source": str(path or default_registry())}
    finally:
        con.close()


def _dsr_t(x: np.ndarray, n_trials: float, var_sr: float, t: float) -> dict:
    """Как `overfit.dsr`, но с длиной ряда t (эффективное число независимых наблюдений вместо len(x))."""
    sr, sk, ku, _ = O.moments(x)
    sr0 = O.expected_max_sr(n_trials, var_sr)
    return {"sr": round(sr, 5), "t": round(float(t), 1), "skew": round(sk, 4), "kurtosis": round(ku, 4),
            "n_trials": int(round(n_trials)), "var_sr": var_sr, "sr0": round(sr0, 5),
            "dsr": O.psr(sr, int(round(t)), sk, ku, sr0), "psr0": O.psr(sr, int(round(t)), sk, ku, 0.0)}


def dsr_report(x, *, n_trials: float, var_sr: float | None = None, n_grid: float | None = None,
               extra_n: dict | None = None, t_eff: float | None = None) -> dict:
    """DSR ряда x при `n_trials` испытаниях (полное число испытаний — консервативно).

    PSR/DSR предполагают независимые наблюдения; при зависимых (одновременные сделки, автокорреляция) длина ряда
    заменяется эффективной `t_eff` (`neff_trades`/`neff_series`) — иначе уверенность завышается. Ключи с
    результатами («total», «grid», …) считаются при t_eff (если передан); «total_raw» — при T = len(x), справочно.

    Дисперсия Sharpe между испытаниями: max(переданная `var_sr` — например, разброс по сетке исследования;
    нулевая гипотеза 1/(T−1) — разброс оценок Sharpe чистого шума длины T). Берётся большая (консервативно):
    близкие варианты одной сетки дают малый разброс, но это не делает выбор менее случайным.
    `n_grid` — DSR при размере собственной сетки (нижняя граница поправки); `extra_n` — другие N с подписью
    (например, {"oos_family": 18} — число OOS-проверок, среди которых выбирались допущенные)."""
    x = np.asarray(x, float)
    n = len(x)
    if n < 3:
        return {"applicable": False, "reason": "меньше 3 наблюдений"}
    t = float(min(n, max(1.0, t_eff))) if t_eff else float(n)
    if t < 8:
        return {"applicable": False, "reason": f"независимых наблюдений ≈ {t:.0f} — DSR не оценивается", "t_used": t,
                "n": n}
    null = 1.0 / (t - 1)
    if var_sr is None or var_sr <= 0:
        var, src = null, "нулевая гипотеза 1/(T−1)"
    elif var_sr < null:
        var, src = null, f"нулевая гипотеза 1/(T−1) (разброс сетки {var_sr:.3g} меньше — берётся больший)"
    else:
        var, src = float(var_sr), "разброс Sharpe по сетке исследования"
    out = {"applicable": True, "var_sr": var, "var_sr_source": src, "t_used": t, "n": n,
           "total": _dsr_t(x, max(1.0, float(n_trials)), var, t),
           "total_raw": _dsr_t(x, max(1.0, float(n_trials)), max(float(var_sr or 0.0), 1.0 / (n - 1)), n)}
    if n_grid:
        out["grid"] = _dsr_t(x, max(1.0, float(n_grid)), var, t)
    for k, v in (extra_n or {}).items():
        if v:
            out[k] = _dsr_t(x, max(1.0, float(v)), var, t)
    sr, sk, ku, _ = O.moments(x)
    out["min_trl_vs_zero"] = min_trl(sr, sk, ku)
    out["min_trl_vs_sr0"] = min_trl(sr, sk, ku, sr_star=out["total"]["sr0"])
    out["min_trl_note"] = "MinTRL — в независимых наблюдениях"
    return out


# ============================================================================================ PBO
def pbo(matrix, *, s: int | None = None) -> dict:
    """PBO (CSCV) для матрицы T наблюдений × N вариантов (общий календарь). Неприменимо, если вариант один
    (выбора не было) или ряд короче 4·S."""
    m = np.asarray(matrix, float)
    if m.ndim != 2 or m.shape[1] < 2:
        return {"applicable": False, "reason": "один вариант — выбора между вариантами не было, PBO не определена"}
    t, n = m.shape
    if s is None:
        s = 10 if t >= 40 else max(4, (t // 4) // 2 * 2)
    if s < 4 or t < 2 * s or t < 16:
        return {"applicable": False, "reason": f"ряд слишком короткий для CSCV (T={t}, нужно ≥ 16 и ≥ 2·S)"}
    keep = m.std(axis=0) > 0
    if keep.sum() < 2:
        return {"applicable": False, "reason": "меньше двух вариантов с ненулевой дисперсией"}
    res = O.cscv_pbo(m[:, keep], s=s)
    res["applicable"] = res.get("pbo") is not None
    res["dropped_constant"] = int((~keep).sum())
    return res


# ============================================================================================ итоговые проверки
def _per_year(t_s: np.ndarray, n: int) -> float | None:
    if n < 2:
        return None
    span = (float(np.max(t_s)) - float(np.min(t_s))) / (365.25 * DAY_S)
    return n / span if span > 0 else None


def verdict(rep: dict) -> dict:
    """Решение по заранее заданным статистическим критериям (не по произвольным порогам числа сделок)."""
    net = rep["net"]
    crit = {}
    ci = net["bootstrap"].get("ci_mean")
    crit["net_ci_lower_gt_0"] = bool(ci and ci[0] > 0)
    if rep.get("gross"):
        crit["gross_mean_gt_0"] = bool((rep["gross"]["bootstrap"]["point"]["mean"] or 0) > 0)
    d = (rep.get("dsr") or {}).get("total") or {}
    crit["dsr_total_ge_0_95"] = bool(d.get("dsr") is not None and d["dsr"] >= DSR_PASS)
    p = rep.get("pbo") or {}
    if p.get("applicable"):
        crit["pbo_le_0_5"] = bool(p["pbo"] <= PBO_PASS)
    ms = rep.get("min_sample") or {}
    if ms.get("applicable"):
        crit["enough_independent_obs"] = bool(rep["neff"]["n_eff"] >= ms["n_independent_ci"])
    else:
        crit["enough_independent_obs"] = False
    if ci and ci[1] < 0:
        code = "negative"
    elif all(crit.values()):
        code = "supported"
    else:
        code = "not_proven"
    return {"code": code, "label": {"negative": "отрицательно", "supported": "подтверждено",
                                     "not_proven": "не доказано"}[code], "criteria": crit,
            "failed": [k for k, v in crit.items() if not v]}


def validate_returns(name: str, t_s, net, *, gross=None, turnover=None, n_trials: float = 1,
                     var_sr: float | None = None, n_boot: int = N_BOOT, seed: int = SEED) -> dict:
    """Дневной (или иной периодический) ряд доходностей: net обязателен, gross и turnover — если есть."""
    t = np.asarray(t_s, np.int64)
    o = np.argsort(t, kind="mergesort")
    t, x = t[o], np.asarray(net, float)[o]
    n = len(x)
    py = _per_year(t, n)
    rep = {"name": name, "kind": "returns", "n": n, "first": _iso(t[0]) if n else None,
           "last": _iso(t[-1]) if n else None, "per_year": py}
    rep["net"] = {"bootstrap": bootstrap_ci(x, n_boot=n_boot, seed=seed, ann_factor=py)}
    if gross is not None:
        g = np.asarray(gross, float)[o]
        rep["gross"] = {"bootstrap": bootstrap_ci(g, n_boot=n_boot, seed=seed + 1, ann_factor=py)}
        gm, nm = float(g.mean()), float(x.mean())
        rep["cost"] = {"gross_mean": gm, "net_mean": nm, "cost_mean": gm - nm,
                       "cost_share_of_gross": (gm - nm) / gm if gm > 0 else None}
        if turnover is not None:
            tv = np.asarray(turnover, float)[o]
            tot = float(tv.sum())
            rep["cost"]["turnover_mean"] = float(tv.mean())
            rep["cost"]["implied_cost_bps_per_turnover"] = (float((g - x).sum()) / tot * 1e4) if tot > 0 else None
    rep["neff"] = neff_series(x)
    rep["dsr"] = dsr_report(x, n_trials=n_trials, var_sr=var_sr, t_eff=rep["neff"]["n_eff"])
    b = rep["net"]["bootstrap"]["point"]
    rep["min_sample"] = min_sample(b["mean"], b["sd"], neff_ratio=rep["neff"]["ratio"], per_year=py, have=n)
    rep["verdict"] = verdict(rep)
    return rep


def validate_trades(name: str, entry_t, r, *, exit_t=None, r_gross=None, symbols=None, n_trials: float = 1,
                    var_sr: float | None = None, n_grid: float | None = None, grid_matrix=None,
                    extra_n: dict | None = None, gross_entry_t=None, period_s: int = DAY_S, n_boot: int = N_BOOT,
                    seed: int = SEED) -> dict:
    """Список сделок (R на сделку). Бутстреп по кластерам «день входа», n_eff — `neff_trades`.
    `r_gross` — те же сделки без издержек; если прогон без издержек дал ДРУГОЙ набор сделок, передайте их время
    входа в `gross_entry_t` (тогда gross оценивается по своим кластерам)."""
    t = np.asarray(entry_t, np.int64)
    o = np.argsort(t, kind="mergesort")
    t, x = t[o], np.asarray(r, float)[o]
    n = len(x)
    py = _per_year(t, n)
    cl = t // period_s
    rep = {"name": name, "kind": "trades", "n": n, "first": _iso(t[0]) if n else None,
           "last": _iso(t[-1]) if n else None, "per_year": py}
    rep["net"] = {"bootstrap": bootstrap_ci(x, clusters=cl, n_boot=n_boot, seed=seed)}
    if r_gross is not None:
        if gross_entry_t is not None:
            gt = np.asarray(gross_entry_t, np.int64)
            go = np.argsort(gt, kind="mergesort")
            g, gcl = np.asarray(r_gross, float)[go], gt[go] // period_s
        else:
            g, gcl = np.asarray(r_gross, float)[o], cl
        rep["gross"] = {"bootstrap": bootstrap_ci(g, clusters=gcl, n_boot=n_boot, seed=seed + 1), "n": int(len(g))}
        gm, nm = float(g.mean()), float(x.mean())
        rep["cost"] = {"gross_mean": gm, "net_mean": nm, "cost_mean": gm - nm,
                       "cost_share_of_gross": (gm - nm) / gm if gm > 0 else None}
    xt = None if exit_t is None else np.asarray(exit_t, np.int64)[o]
    rep["neff"] = neff_trades(t, x, period_s=period_s, exit_t=xt)
    if symbols is not None:
        sy = np.asarray(symbols)[o]
        rep["symbols"] = int(len(set(sy.tolist())))
    rep["dsr"] = dsr_report(x, n_trials=n_trials, var_sr=var_sr, n_grid=n_grid, extra_n=extra_n,
                            t_eff=rep["neff"]["n_eff"])
    rep["pbo"] = pbo(grid_matrix) if grid_matrix is not None else {
        "applicable": False, "reason": "нет матрицы вариантов (параметры фиксированы или сетка не передана)"}
    b = rep["net"]["bootstrap"]["point"]
    rep["min_sample"] = min_sample(b["mean"], b["sd"], neff_ratio=rep["neff"]["ratio"], per_year=py, have=n)
    rep["verdict"] = verdict(rep)
    return rep


# ============================================================================================ CSV и каталог
def _iso(t_s) -> str:
    return time.strftime("%Y-%m-%d", time.gmtime(int(t_s)))


def _parse_time(v: str) -> int:
    v = v.strip()
    if v.lstrip("-").isdigit():
        k = int(v)
        return k // 1000 if k > 10 ** 11 else k                    # миллисекунды → секунды
    if len(v) == 10:
        return int(datetime.combine(date.fromisoformat(v), datetime.min.time(), timezone.utc).timestamp())
    d = datetime.fromisoformat(v.replace("Z", "+00:00"))
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    return int(d.timestamp())


def _num(v) -> float | None:
    v = (v or "").strip()
    if v == "" or v.lower() in ("nan", "none", "null"):
        return None
    return float(v)


_TIME_COLS = ("date", "day", "t", "time")
_ENTRY_COLS = ("entry_t", "entry_time", "entry_ts", "signal_t")
_R_COLS = ("r_net", "r", "net_r")


def read_csv(path) -> dict:
    """CSV ряда доходностей (date, gross_ret, net_ret[, turnover]; краткая форма `date,ret` — ret = net_ret) или
    списка сделок (entry_t|entry_time, r|r_net[, exit_t, symbol, r_gross]). Тип определяется по заголовку."""
    with open(path, newline="", encoding="utf-8-sig") as f:
        rows = list(csv.DictReader(f))
    if not rows:
        return {"kind": "empty", "rows": 0}
    cols = {c.strip().lower(): c for c in rows[0].keys() if c}
    pick = lambda names: next((cols[c] for c in names if c in cols), None)  # noqa: E731
    if "net_ret" not in cols and "ret" in cols:
        cols["net_ret"] = cols["ret"]
    if "net_ret" in cols:
        tc = pick(_TIME_COLS)
        if tc is None:
            raise ValueError(f"{path}: нет столбца даты (date)")
        data = []
        skipped = 0
        for r in rows:
            nv = _num(r.get(cols["net_ret"]))
            if nv is None or not math.isfinite(nv):
                skipped += 1
                continue
            data.append((_parse_time(r[tc]), nv, _num(r.get(cols.get("gross_ret", ""), "")),
                         _num(r.get(cols.get("turnover", ""), ""))))
        data.sort(key=lambda z: z[0])
        t = np.array([d[0] for d in data], np.int64)
        if len(t) and np.any(np.diff(t) == 0):
            raise ValueError(f"{path}: повторяющиеся даты")
        out = {"kind": "returns", "t": t, "net": np.array([d[1] for d in data], float), "skipped": skipped}
        if "gross_ret" in cols and all(d[2] is not None for d in data):
            out["gross"] = np.array([d[2] for d in data], float)
        if "turnover" in cols and all(d[3] is not None for d in data):
            out["turnover"] = np.array([d[3] for d in data], float)
        return out
    ec, rc = pick(_ENTRY_COLS), pick(_R_COLS)
    if ec is None or rc is None:
        raise ValueError(f"{path}: не распознан формат (нужны net_ret+date или entry_t+r)")
    xc, sc, gc = pick(("exit_t", "exit_time", "exit_ts")), pick(("symbol",)), pick(("r_gross", "gross_r"))
    keep = [r for r in rows if _num(r.get(rc)) is not None]
    out = {"kind": "trades", "entry_t": np.array([_parse_time(r[ec]) for r in keep], np.int64),
           "r": np.array([_num(r[rc]) for r in keep], float), "skipped": len(rows) - len(keep)}
    if xc:
        out["exit_t"] = np.array([_parse_time(r[xc]) for r in keep], np.int64)
    if sc:
        out["symbol"] = np.array([r[sc] for r in keep])
    if gc and all(_num(r.get(gc)) is not None for r in keep):
        out["r_gross"] = np.array([_num(r[gc]) for r in keep], float)
    return out


def _aligned(series: dict[str, dict]) -> tuple[np.ndarray, np.ndarray, list[str]]:
    """Матрица дней × рядов по объединению дат; день без записи — 0 (вне рынка)."""
    names = sorted(series)
    days = np.unique(np.concatenate([series[k]["t"] // DAY_S for k in names]))
    pos = {d: i for i, d in enumerate(days.tolist())}
    m = np.zeros((len(days), len(names)))
    for j, k in enumerate(names):
        for d, v in zip((series[k]["t"] // DAY_S).tolist(), series[k]["net"].tolist()):
            m[pos[d], j] += v
    return days, m, names


def validate_dir(path, *, n_trials: int | None = None, registry=None, out=None, n_boot: int = N_BOOT,
                 seed: int = SEED, write: bool = True) -> dict:
    """Все CSV каталога (без подкаталогов). Число испытаний для DSR: max(объявленное `n_trials`, число рядов);
    при `registry` — дополнительно DSR при общем числе испытаний лаборатории (реестр + этот каталог)."""
    p = Path(path)
    files = sorted(f for f in p.glob("*.csv") if f.is_file())
    loaded, errors = {}, {}
    for f in files:
        try:
            d = read_csv(f)
            if d["kind"] != "empty":
                loaded[f.stem] = d
        except Exception as e:                                   # битый файл не останавливает проверку остальных
            errors[f.name] = str(e)[:200]
    k = len(loaded)
    trials = max(int(n_trials or 0), k, 1)
    lab = None
    if registry:
        try:
            lab = registry_trials(registry)
        except Exception as e:
            errors["registry"] = str(e)[:200]
    rets = {n: d for n, d in loaded.items() if d["kind"] == "returns"}
    var_sr = None
    if len(rets) >= 3:
        srs = [O.moments(d["net"])[0] for d in rets.values() if len(d["net"]) > 2]
        var_sr = float(np.var(srs, ddof=1)) if len(srs) >= 3 else None
    results = []
    for name, d in loaded.items():
        if d["kind"] == "returns":
            r = validate_returns(name, d["t"], d["net"], gross=d.get("gross"), turnover=d.get("turnover"),
                                 n_trials=trials, var_sr=var_sr, n_boot=n_boot, seed=seed)
            x = d["net"]
        else:
            r = validate_trades(name, d["entry_t"], d["r"], exit_t=d.get("exit_t"), r_gross=d.get("r_gross"),
                                symbols=d.get("symbol"), n_trials=trials, n_boot=n_boot, seed=seed)
            x = d["r"][np.argsort(d["entry_t"], kind="mergesort")]
        if r["dsr"].get("applicable") and r["dsr"]["var_sr_source"].startswith("разброс Sharpe по сетке"):
            r["dsr"]["var_sr_source"] = "разброс Sharpe между рядами каталога"
        if lab and r["dsr"].get("applicable"):
            r["dsr_lab"] = _dsr_t(np.asarray(x, float), lab["total_trials_lower_bound"] + trials,
                                  r["dsr"].get("var_sr") or 1.0, r["dsr"].get("t_used") or len(x))
        r["skipped_rows"] = d.get("skipped", 0)
        results.append(r)
    rep = {"generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "dir": str(p),
           "files": [f.name for f in files], "errors": errors, "series": k, "n_trials_used": trials,
           "n_trials_declared": n_trials, "var_sr": var_sr, "lab_trials": lab, "results": results}
    if len(rets) >= 2:
        days, m, names = _aligned(rets)
        rep["cross"] = {"names": names, "days": int(len(days)), "pbo": pbo(m), "neff_assets": neff_assets(m),
                        "note": "PBO оценивает выбор лучшего ряда каталога по истории; дни без записи = 0"}
    else:
        rep["cross"] = {"pbo": {"applicable": False, "reason": "меньше двух рядов доходностей — выбора не было"}}
    if write:
        od = Path(out) if out else (Path.home() / "cp-private" / "research" / "validation"
                                    / f"{p.name}-{time.strftime('%Y%m%d-%H%M%S', time.gmtime())}")
        od.mkdir(parents=True, exist_ok=True)
        (od / "validation.json").write_text(json.dumps(_jsonable(rep), ensure_ascii=False, indent=1),
                                            encoding="utf-8")
        (od / "validation.md").write_text(markdown(rep), encoding="utf-8")
        rep["out"] = str(od)
    return rep


def _jsonable(o):
    if isinstance(o, dict):
        return {str(k): _jsonable(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [_jsonable(v) for v in o]
    if isinstance(o, np.ndarray):
        return [_jsonable(v) for v in o.tolist()]
    if isinstance(o, (np.integer,)):
        return int(o)
    if isinstance(o, (np.floating, float)):
        v = float(o)
        return v if math.isfinite(v) else ("inf" if v > 0 else ("-inf" if v < 0 else None))
    if isinstance(o, np.bool_):
        return bool(o)
    return o


# ============================================================================================ отчёт
def _f(v, nd=3, sign=True) -> str:
    if v is None:
        return "—"
    if isinstance(v, float) and not math.isfinite(v):
        return "∞"
    return f"{v:+.{nd}f}" if sign else f"{v:.{nd}f}"


def _ci(c, nd=3) -> str:
    return f"[{_f(c[0], nd)}; {_f(c[1], nd)}]" if c else "—"


def row_md(r: dict) -> str:
    b = r["net"]["bootstrap"]
    pt = b["point"]
    g = (r.get("gross") or {}).get("bootstrap", {}).get("point", {}).get("mean")
    d = (r.get("dsr") or {}).get("total") or {}
    p = r.get("pbo") or {}
    ms = r.get("min_sample") or {}
    need = ms.get("n_raw_ci") if ms.get("applicable") else None
    unit = "R" if r["kind"] == "trades" else ""
    return (f"| {r['name']} | {r['n']} | {_f(g, 4)} | {_f(pt['mean'], 4)}{unit} | {_ci(b.get('ci_mean'), 4)} | "
            f"{_f(pt['sharpe'], 3)} {_ci(b.get('ci_sharpe'), 3)} | {_f(pt['profit_factor'], 2, False)} "
            f"{_ci(b.get('ci_pf'), 2)} | {_f(d.get('dsr'), 3, False)} (N={d.get('n_trials')}, T={_f(d.get('t'), 0, False)}) | "
            f"{_f(p.get('pbo'), 2, False) if p.get('applicable') else 'н/п'} | {_f(r['neff']['n_eff'], 0, False)} | "
            f"{need if need is not None else '—'} | **{r['verdict']['label']}** |")


HEAD = ("| ряд | наблюдений | gross, среднее | net, среднее | 95 % ДИ net | Sharpe на набл. [ДИ] | PF [ДИ] | DSR | PBO | "
        "n_eff | нужно набл. | итог |\n|---|---|---|---|---|---|---|---|---|---|---|---|")

CRIT_RU = {"net_ci_lower_gt_0": "нижняя граница 95 % ДИ net > 0",
           "gross_mean_gt_0": "среднее gross > 0 (есть преимущество до издержек)",
           "dsr_total_ge_0_95": "DSR ≥ 0.95 при полном числе испытаний",
           "pbo_le_0_5": "PBO ≤ 0.5 (выбор варианта не переобучен)",
           "enough_independent_obs": "n_eff ≥ нужного числа независимых наблюдений"}


def markdown(rep: dict) -> str:
    out = [f"# Проверка достоверности: {Path(rep['dir']).name}", "",
           f"Создан {rep['generated_at']}; каталог `{rep['dir']}`; рядов {rep['series']}; "
           f"испытаний для DSR {rep['n_trials_used']} (объявлено {rep['n_trials_declared'] or 'не указано'}).", ""]
    if rep.get("lab_trials"):
        out.append(f"Испытаний лаборатории (реестр, нижняя граница): {rep['lab_trials']['total_trials_lower_bound']}.")
        out.append("")
    out += ["## Сводка", "", HEAD] + [row_md(r) for r in rep["results"]] + [""]
    out.append("Обозначения: ДИ — 95 % интервал стационарного блочного бутстрепа (длина блока — Politis–White); "
               "Sharpe — на одно наблюдение; DSR — Deflated Sharpe Ratio; PBO — вероятность переобучения выбора "
               "(CSCV), н/п — неприменимо; n_eff — эффективное число независимых наблюдений; «нужно набл.» — сколько "
               "наблюдений этого ряда нужно, чтобы при той же волатильности нижняя граница 95 % ДИ стала > 0.")
    out.append("")
    for r in rep["results"]:
        v = r["verdict"]
        out.append(f"### {r['name']} — {v['label']}")
        out.append("")
        out.append(f"Период {r['first']} — {r['last']}; наблюдений в год ≈ {_f(r.get('per_year'), 1, False)}.")
        for k, ok in v["criteria"].items():
            out.append(f"* {'да' if ok else 'нет'} — {CRIT_RU.get(k, k)}")
        c = r.get("cost")
        if c:
            out.append(f"* издержки: gross {_f(c['gross_mean'], 5)} → net {_f(c['net_mean'], 5)}"
                       + (f"; доля издержек {c['cost_share_of_gross']:.0%} от gross" if c.get("cost_share_of_gross")
                          is not None else "")
                       + (f"; ≈ {c['implied_cost_bps_per_turnover']:.1f} б.п. на единицу оборота"
                          if c.get("implied_cost_bps_per_turnover") is not None else ""))
        ms = r.get("min_sample") or {}
        if ms.get("applicable"):
            yrs = f" (≈ {ms['years_ci']:.1f} лет при текущей частоте)" if ms.get("years_ci") is not None else ""
            out.append(f"* минимальная выборка: {ms['n_independent_ci']} независимых / {ms['n_raw_ci']} наблюдений "
                       f"этого ряда{yrs}; с мощностью 80 % — {ms['n_raw_power']}")
        else:
            out.append(f"* минимальная выборка: {ms.get('reason', '—')}")
        d = r.get("dsr") or {}
        if d.get("applicable"):
            z0, s0 = d.get("min_trl_vs_zero"), d.get("min_trl_vs_sr0")
            mt = ("MinTRL не определён (Sharpe ≤ 0)" if z0 is None else
                  f"MinTRL против нуля {_f(z0, 0, False)} наблюдений, против порога шума "
                  + (f"{_f(s0, 0, False)}" if s0 is not None else "не достижим (Sharpe ниже порога)"))
            out.append(f"* DSR: {_f(d['total']['dsr'], 3, False)} при N={d['total']['n_trials']} "
                       f"(дисперсия Sharpe: {d['var_sr_source']}); {mt}")
        if r.get("dsr_lab"):
            out.append(f"* DSR при всех испытаниях лаборатории (N={r['dsr_lab']['n_trials']}): "
                       f"{_f(r['dsr_lab']['dsr'], 3, False)}")
        out.append("")
    cr = rep.get("cross") or {}
    out.append("## Между рядами")
    out.append("")
    p = cr.get("pbo") or {}
    out.append(f"* PBO (выбор лучшего ряда каталога): {_f(p.get('pbo'), 2, False)} ({p.get('splits')} разбиений)"
               if p.get("applicable") else f"* PBO: неприменимо — {p.get('reason')}")
    na = cr.get("neff_assets")
    if na:
        out.append(f"* корреляция рядов: средняя ρ = {na['mean_pair_corr']:+.2f}; эффективно независимых рядов "
                   f"{na['n_eff_kish']:.1f} из {na['k']} (по собственным числам {na['n_eff_eigen']:.1f})")
    if rep.get("errors"):
        out.append(f"* не прочитаны: {rep['errors']}")
    out.append("")
    out.append("Ни одно число не является вероятностью прибыли в будущем. «Подтверждено» требует одновременно: "
               "нижняя граница ДИ net > 0, gross > 0, DSR ≥ 0.95 при полном числе испытаний, PBO ≤ 0.5 (если "
               "применимо) и достаточно независимых наблюдений.")
    return "\n".join(out) + "\n"


# ============================================================================================ карта данных
def _merge(iv: list[tuple[int, int]]) -> list[tuple[int, int]]:
    out: list[list[int]] = []
    for a, b in sorted(iv):
        if b <= a:
            continue
        if out and a <= out[-1][1]:
            out[-1][1] = max(out[-1][1], b)
        else:
            out.append([a, b])
    return [(a, b) for a, b in out]


def _subtract(span: tuple[int, int], used: list[tuple[int, int]]) -> list[tuple[int, int]]:
    a0, b0 = span
    out, cur = [], a0
    for a, b in _merge(used):
        if b <= cur or a >= b0:
            continue
        if a > cur:
            out.append((cur, min(a, b0)))
        cur = max(cur, b)
    if cur < b0:
        out.append((cur, b0))
    return out


def usage_map(inventory: list[dict], studies: list[dict], usage: list[dict], *, extra: list[dict] = (),
              min_days: float = 1.0) -> dict:
    """Чистая функция: какие периоды (symbol, tf) истории ни разу не использовались для оценки результатов.

    inventory: [{symbol, tf, first_s, last_s}] — что есть в хранилище;
    studies: [{study_id, source, tf, symbols, dev: [a, b] | None, oos: [a, b] | None, oos_opened: bool}];
    usage: строки журнала периодов [{source, symbol, tf, segment, start_s, end_s, note}];
    extra: прочие использования (например, Shadow replay) в том же формате, что usage.
    Использованным считается: отрезок разработки каждого исследования; OOS — только если он открыт; всё из журнала
    периодов и `extra`. Возвращает интервалы «нетронуто на этом таймфрейме» и «нетронуто ни на каком таймфрейме»."""
    used_tf: dict[tuple[str, str], list[tuple[int, int]]] = {}
    who: dict[tuple[str, str], set] = {}

    def add(sym, tf, a, b, tag):
        used_tf.setdefault((sym, tf), []).append((int(a), int(b)))
        who.setdefault((sym, tf), set()).add(tag)

    for s in studies:
        for sym in s["symbols"]:
            if s.get("dev"):
                add(sym, s["tf"], s["dev"][0], s["dev"][1], f"{s.get('family') or '?'}|{s['tf']}|dev")
            if s.get("oos") and s.get("oos_opened"):
                add(sym, s["tf"], s["oos"][0], s["oos"][1], f"{s.get('family') or '?'}|{s['tf']}|oos")
    for u in list(usage) + list(extra):
        add(u["symbol"], u["tf"], u["start_s"], u["end_s"], (u.get("note") or u.get("segment") or "?").split("|")[0]
            + "|" + u.get("segment", "?"))
    by_sym: dict[str, list[tuple[int, int]]] = {}
    for (sym, _tf), iv in used_tf.items():
        by_sym.setdefault(sym, []).extend(iv)
    rows = []
    for inv in inventory:
        key = (inv["symbol"], inv["tf"])
        span = (int(inv["first_s"]), int(inv["last_s"]) + 1)
        free_tf = [(a, b) for a, b in _subtract(span, used_tf.get(key, [])) if (b - a) / DAY_S >= min_days]
        free_any = [(a, b) for a, b in _subtract(span, by_sym.get(inv["symbol"], [])) if (b - a) / DAY_S >= min_days]
        rows.append({"symbol": inv["symbol"], "tf": inv["tf"], "first": _iso(span[0]), "last": _iso(span[1] - 1),
                     "used": [[_iso(a), _iso(b)] for a, b in _merge(used_tf.get(key, []))],
                     "used_by": sorted(who.get(key, set())),
                     "untouched_this_tf": [[_iso(a), _iso(b), round((b - a) / DAY_S)] for a, b in free_tf],
                     "untouched_any_tf": [[_iso(a), _iso(b), round((b - a) / DAY_S)] for a, b in free_any],
                     "_free_any_s": free_any, "_free_tf_s": free_tf})
    return {"rows": rows}


def shared_leg_usage(symbol: str, interval: tuple[int, int], usage: list[dict]) -> list[str]:
    """Инструменты с общей валютой/металлом, использованные в этом календарном интервале (экономическая
    независимость нарушена частично: общие факторы)."""
    legs = _legs(symbol)
    out = set()
    for u in usage:
        if u["symbol"] == symbol or not (legs & _legs(u["symbol"])):
            continue
        if u["start_s"] < interval[1] and u["end_s"] > interval[0]:
            out.add(f"{u['symbol']} ({(u.get('note') or '?').split('|')[0]})")
    return sorted(out)


#: один и тот же рыночный актив под разными именами (CFD на индекс и ETF на тот же индекс, металл и ETF на металл)
SAME_ASSET = {"US500": "SPX", "SPY": "SPX", "USTEC": "NDX", "QQQ": "NDX", "US30": "DJI", "DIA": "DJI",
              "GLD": "XAU", "SLV": "XAG"}


def _legs(sym: str) -> set:
    """Экономические «ноги» инструмента. USD не считается (общая нога почти всех пар — иначе связано всё)."""
    s = sym.upper()
    if s in SAME_ASSET:
        return {SAME_ASSET[s]}
    if len(s) == 6 and s.isalpha():
        if s[:2] in ("XA", "XP"):
            return {s[:3]}
        return {s[:3], s[3:]} - {"USD"}
    return {s}


def prospective_holdout(usage_rows: list[dict], *, now_s: float | None = None) -> dict:
    """Начало проспективной выборки: первая полночь UTC после конца ВСЕХ использованных интервалов (реестр,
    журнал периодов, Shadow replay). Наблюдения засчитываются, только если условие выполнилось на баре, открытом
    не раньше этого момента, по правилу, зафиксированному (хеш) до него."""
    ends = []
    for r in usage_rows:
        for a, b in r["used"]:
            ends.append(_parse_time(b))
    last = max(ends) if ends else int(now_s or time.time())
    start = (last // DAY_S + 1) * DAY_S
    return {"last_used_day": _iso(last), "holdout_start_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(start)),
            "holdout_start_s": int(start)}


def main(argv=None) -> int:
    import argparse
    ap = argparse.ArgumentParser(description="Проверка достоверности CSV-рядов каталога (JSON + таблица на русском)")
    ap.add_argument("dir")
    ap.add_argument("--trials", type=int, default=None, help="сколько вариантов перебрано при получении рядов")
    ap.add_argument("--registry", default=None, help="реестр испытаний (только чтение) для DSR всей лаборатории")
    ap.add_argument("--out", default=None)
    ap.add_argument("--n-boot", type=int, default=N_BOOT)
    a = ap.parse_args(argv)
    rep = validate_dir(a.dir, n_trials=a.trials, registry=a.registry, out=a.out, n_boot=a.n_boot)
    print(markdown(rep))
    print(f"[ok] {rep.get('out')}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
