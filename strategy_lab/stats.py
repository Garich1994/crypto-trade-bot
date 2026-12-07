"""Статистика результатов гипотез: честные интервалы и поправка на множественное тестирование.

- Сделки одной стратегии коррелированы во времени (QUANT_AUDIT #24) → доверительные интервалы и p-value
  считаются БЛОЧНЫМ бутстрепом (moving block bootstrap, длина блока ≈ n^(1/3)), seed фиксирован и записан.
- p-value: односторонняя проверка H0 «средний R ≤ 0» бутстрепом центрированной выборки.
- Множественное тестирование: Holm (контроль FWER) и Benjamini–Hochberg (FDR) по семейству гипотез.
- Минимальная выборка: < 30 сделок — «недостаточно», 30–99 — «ограниченная», ≥ 100 — «достаточная».
Ни одно число здесь не является вероятностью прибыли в будущем.
"""
from __future__ import annotations

import math

import numpy as np

MIN_TRADES = 30
GOOD_TRADES = 100


def sample_flag(n: int) -> str:
    if n < MIN_TRADES:
        return "insufficient"
    if n < GOOD_TRADES:
        return "limited"
    return "ok"


def block_len(n: int) -> int:
    return max(1, int(round(n ** (1 / 3)))) if n > 0 else 1


def _block_bootstrap_means(x: np.ndarray, n_boot: int, seed: int, b: int | None = None,
                           stat=np.mean) -> np.ndarray:
    n = len(x)
    b = b or block_len(n)
    rng = np.random.default_rng(seed)
    k = int(math.ceil(n / b))
    starts = rng.integers(0, n - b + 1, size=(n_boot, k))
    idx = (starts[:, :, None] + np.arange(b)[None, None, :]).reshape(n_boot, -1)[:, :n]
    return stat(x[idx], axis=1)


def max_drawdown(rs) -> float:
    """Максимальная просадка кривой суммарного R (в R, ≥ 0)."""
    if len(rs) == 0:
        return 0.0
    eq = np.concatenate([[0.0], np.cumsum(rs)])
    return float(np.max(np.maximum.accumulate(eq) - eq))


def profit_factor(rs) -> float | None:
    rs = np.asarray(rs, float)
    gain, loss = rs[rs > 0].sum(), -rs[rs < 0].sum()
    if loss == 0:
        return None if gain == 0 else math.inf
    return float(gain / loss)


def summarize(rs, *, seed: int = 19, n_boot: int = 2000, ci: float = 0.95) -> dict:
    """Сводка по ряду R (в хронологическом порядке)."""
    x = np.asarray(list(rs), dtype=float)
    n = len(x)
    out = {"trades": n, "sample": sample_flag(n), "seed": seed, "n_boot": n_boot}
    if n == 0:
        out.update({"win_rate": None, "expectancy_r": None, "median_r": None, "sum_r": 0.0,
                    "profit_factor": None, "max_drawdown_r": 0.0, "ci_expectancy": None, "ci_win_rate": None,
                    "p_value": None, "block_len": None})
        return out
    pf = profit_factor(x)
    out.update({
        "win_rate": float(np.mean(x > 0)),
        "expectancy_r": float(np.mean(x)),
        "median_r": float(np.median(x)),
        "sum_r": float(np.sum(x)),
        "profit_factor": None if pf is None else (pf if math.isfinite(pf) else "inf"),
        "max_drawdown_r": max_drawdown(x),
        "block_len": block_len(n),
    })
    if n < 2 or n_boot <= 0:
        out.update({"ci_expectancy": None, "ci_win_rate": None, "p_value": None})
        return out
    a = (1 - ci) / 2
    means = _block_bootstrap_means(x, n_boot, seed)
    wins = _block_bootstrap_means((x > 0).astype(float), n_boot, seed + 1)
    null = _block_bootstrap_means(x - x.mean(), n_boot, seed + 2)
    out["ci_expectancy"] = [float(np.quantile(means, a)), float(np.quantile(means, 1 - a))]
    out["ci_win_rate"] = [float(np.quantile(wins, a)), float(np.quantile(wins, 1 - a))]
    # p = доля «нулевых» средних не меньше наблюдаемого (+1 в числителе и знаменателе — без p = 0)
    out["p_value"] = float((np.sum(null >= x.mean()) + 1) / (n_boot + 1))
    return out


def holm(pvals: list[float | None]) -> list[float | None]:
    """Поправка Holm–Bonferroni (FWER). None — гипотеза не проверялась и не включается в семейство."""
    idx = [i for i, p in enumerate(pvals) if p is not None]
    m = len(idx)
    out: list[float | None] = [None] * len(pvals)
    running = 0.0
    for rank, i in enumerate(sorted(idx, key=lambda i: pvals[i])):
        adj = min(1.0, (m - rank) * pvals[i])
        running = max(running, adj)
        out[i] = running
    return out


def benjamini_hochberg(pvals: list[float | None]) -> list[float | None]:
    """Поправка Benjamini–Hochberg (FDR)."""
    idx = [i for i, p in enumerate(pvals) if p is not None]
    m = len(idx)
    out: list[float | None] = [None] * len(pvals)
    order = sorted(idx, key=lambda i: pvals[i])
    running = 1.0
    for rank in range(m - 1, -1, -1):
        i = order[rank]
        running = min(running, pvals[i] * m / (rank + 1))
        out[i] = min(1.0, running)
    return out


def spearman(x, y) -> float | None:
    """Ранговая корреляция Спирмена (средние ранги для связок)."""
    x, y = np.asarray(x, float), np.asarray(y, float)
    if len(x) < 3:
        return None

    def ranks(v):
        order = np.argsort(v, kind="mergesort")
        r = np.empty(len(v))
        r[order] = np.arange(1, len(v) + 1)
        for val in np.unique(v):         # связки → средний ранг
            m = v == val
            if m.sum() > 1:
                r[m] = r[m].mean()
        return r

    rx, ry = ranks(x), ranks(y)
    if rx.std() == 0 or ry.std() == 0:
        return None
    return float(np.corrcoef(rx, ry)[0, 1])


# ------------------------------------------------------------------ v2: объединение монет и глобальное семейство

def calendar_block_summary(entry_times, rs, symbols, *, block_ms: int, seed: int = 19, n_boot: int = 2000,
                           ci: float = 0.95) -> dict:
    """Интервалы и p-value для объединённых сделок многих монет с учётом их корреляции (методология v2).

    Сделки группируются в календарные блоки (по времени входа, `block_ms`, например неделя). Бутстреп
    переставляет ЦЕЛЫЕ блоки (все монеты одной недели вместе) движущимися окнами из ~m^(1/3) соседних
    блоков — так сохраняется и одновременная корреляция монет, и автокорреляция во времени. В v1 сделки
    разных монет считались независимыми, что занижало ширину интервала.

    Дополнительно: средняя попарная корреляция недельных сумм R между монетами и «эффективное число
    независимых монет» n_eff = k / (1 + (k − 1)·ρ̄).
    """
    t = np.asarray(entry_times, dtype=np.int64)
    x = np.asarray(rs, dtype=float)
    syms = np.asarray(symbols)
    out = {"block_ms": int(block_ms), "trades": int(len(x)), "seed": seed, "n_boot": n_boot}
    if len(x) == 0:
        out.update({"blocks": 0, "ci_expectancy": None, "p_value": None, "mean_pair_corr": None, "n_eff": None})
        return out
    blk = t // int(block_ms)
    keys = np.unique(blk)
    sums = np.array([x[blk == k].sum() for k in keys])
    cnts = np.array([(blk == k).sum() for k in keys], dtype=float)
    m = len(keys)
    out["blocks"] = int(m)
    # корреляция монет по недельным суммам R (0, если в неделе у монеты нет сделок)
    uniq = sorted(set(syms.tolist()))
    corr = None
    if len(uniq) >= 2 and m >= 3:
        mat = np.zeros((len(uniq), m))
        pos = {k: i for i, k in enumerate(keys)}
        for s_i, s in enumerate(uniq):
            sel = syms == s
            for b, r in zip(blk[sel], x[sel]):
                mat[s_i, pos[b]] += r
        ok = mat.std(axis=1) > 0
        if ok.sum() >= 2:
            cm = np.corrcoef(mat[ok])
            iu = np.triu_indices(cm.shape[0], 1)
            corr = float(np.nanmean(cm[iu]))
    out["mean_pair_corr"] = corr
    k = len(uniq)
    out["n_eff"] = (float(k / (1 + (k - 1) * max(corr, 0.0))) if corr is not None else float(k))
    if m < 2 or n_boot <= 0:
        out.update({"ci_expectancy": None, "p_value": None})
        return out
    b = block_len(m)
    rng = np.random.default_rng(seed)
    kk = int(math.ceil(m / b))
    starts = rng.integers(0, m - b + 1, size=(n_boot, kk))
    idx = (starts[:, :, None] + np.arange(b)[None, None, :]).reshape(n_boot, -1)[:, :m]
    tot_r, tot_n = sums[idx].sum(axis=1), cnts[idx].sum(axis=1)
    means = tot_r / np.maximum(tot_n, 1)
    mu = x.mean()
    null_sums = sums - mu * cnts                     # центрирование: H0 «средний R = 0»
    null = null_sums[idx].sum(axis=1) / np.maximum(tot_n, 1)
    a = (1 - ci) / 2
    out["ci_expectancy"] = [float(np.quantile(means, a)), float(np.quantile(means, 1 - a))]
    out["p_value"] = float((np.sum(null >= mu) + 1) / (n_boot + 1))
    out["block_len"] = int(b)
    return out


def bonferroni_global(p: float | None, family_size: int) -> float | None:
    """Поправка по ГЛОБАЛЬНОМУ семейству (все OOS-проверки в реестре, включая прошлые исследования).

    Holm внутри одного исследования не учитывает, что повторные исследования наращивают семейство: каждая
    новая проверка — ещё одна попытка найти «удачу». Бонферрони по глобальному числу проверок — консервативная
    верхняя граница (FWER по всей истории лаборатории)."""
    if p is None or family_size <= 0:
        return None
    return float(min(1.0, p * family_size))
