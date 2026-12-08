"""Монте-Карло для портфельных исследований и консервативное ранжирование конфигураций.

- Сценарии строятся блочным бутстрепом дневных лог-доходностей (moving block bootstrap, блок ≈ n^(1/3)):
  сохраняется короткая автокорреляция, порядок длинных отрезков перемешивается. Seed фиксирован и записан.
- Сравнение с эталоном — ПАРНОЕ: в каждом сценарии для стратегии и эталона берутся одни и те же дни, поэтому
  общий рыночный фактор не создаёт ложного преимущества. Превышение относительное: (1+R)/(1+R эталона) − 1
  (−0,5 = к концу периода капитал вдвое меньше, чем у эталона).
- Ранжирование консервативное: по нижнему квантилю (5%) превышения над эталоном, затем по просадке.
  Число проверенных конфигураций записывается — выбор лучшей из многих сам по себе завышает результат.

Ни одно число здесь не является вероятностью прибыли в будущем: это разброс исторических сценариев.
"""
from __future__ import annotations

import numpy as np

from strategy_lab.stats import block_len

QUANTILES = (0.05, 0.25, 0.5, 0.75, 0.95)


def log_returns(equity) -> np.ndarray:
    eq = np.asarray(equity, dtype=float)
    eq = eq[~np.isnan(eq)]
    if len(eq) < 2 or np.any(eq <= 0):
        raise ValueError("нужен ряд капитала минимум из 2 положительных значений")
    return np.diff(np.log(eq))


def block_indices(n: int, n_paths: int, seed: int, b: int | None = None) -> np.ndarray:
    """Индексы дней для n_paths сценариев длины n (moving block bootstrap)."""
    b = b or block_len(n)
    rng = np.random.default_rng(seed)
    k = int(np.ceil(n / b))
    starts = rng.integers(0, n - b + 1, size=(n_paths, k))
    idx = (starts[:, :, None] + np.arange(b)[None, None, :]).reshape(n_paths, k * b)
    return idx[:, :n]


def _path_stats(lr_paths: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    cum = np.cumsum(lr_paths, axis=1)
    total = np.expm1(cum[:, -1])
    eq = np.exp(np.concatenate([np.zeros((cum.shape[0], 1)), cum], axis=1))
    dd = np.max(1 - eq / np.maximum.accumulate(eq, axis=1), axis=1)
    return total, dd


def _q(x: np.ndarray) -> dict:
    return {f"p{int(q * 100):02d}": round(float(np.quantile(x, q)), 4) for q in QUANTILES}


def mc_summary(equity, benchmark_equity=None, *, n_paths: int = 2000, seed: int = 23,
               block: int | None = None) -> dict:
    """Разброс итоговой доходности и максимальной просадки по сценариям; при наличии эталона — парное
    превышение и доля сценариев, где стратегия не лучше эталона."""
    lr = log_returns(equity)
    n = len(lr)
    b = block or block_len(n)
    idx = block_indices(n, n_paths, seed, b)
    total, dd = _path_stats(lr[idx])
    out = {"method": "moving_block_bootstrap", "seed": seed, "paths": n_paths, "block_days": b, "days": n,
           "total_return": _q(total), "max_drawdown": _q(dd),
           "note": "разброс исторических сценариев, не вероятность будущего результата"}
    if benchmark_equity is not None:
        blr = log_returns(benchmark_equity)
        if len(blr) != n:
            raise ValueError("ряды стратегии и эталона должны быть одной длины (одни и те же дни)")
        btotal, _ = _path_stats(blr[idx])
        # относительное превышение: (1+R)/(1+R эталона) − 1 — не раздувается в «бычьих» сценариях эталона и
        # сравнимо между семействами с разными эталонами
        excess = (1 + total) / (1 + btotal) - 1
        out["excess_vs_benchmark"] = _q(excess)
        out["share_not_better"] = round(float(np.mean(excess <= 0)), 4)
    return out


def rank(results: list[dict]) -> dict:
    """results: [{"id", "mc": mc_summary(..., benchmark_equity=...)}]. Сортировка по нижнему квантилю
    превышения (p05), затем по медианной просадке (меньше — лучше). Возвращает порядок и размер семейства."""
    usable = [r for r in results if r.get("mc", {}).get("excess_vs_benchmark")]
    ordered = sorted(usable, key=lambda r: (-r["mc"]["excess_vs_benchmark"]["p05"],
                                            r["mc"]["max_drawdown"]["p50"]))
    rows = [{"rank": i + 1, "id": r["id"], "excess_p05": r["mc"]["excess_vs_benchmark"]["p05"],
             "excess_p50": r["mc"]["excess_vs_benchmark"]["p50"],
             "max_drawdown_p50": r["mc"]["max_drawdown"]["p50"],
             "share_not_better": r["mc"]["share_not_better"],
             "robust": r["mc"]["excess_vs_benchmark"]["p05"] > 0} for i, r in enumerate(ordered)]
    return {"tested": len(results), "ranked": len(rows), "rows": rows,
            "any_robust": any(r["robust"] for r in rows),
            "note": (f"проверено конфигураций: {len(results)}; лучшая из многих завышена отбором — "
                     "устойчивой считается только та, у которой даже 5-й процентиль превышения > 0")}
