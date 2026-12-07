"""Walk-forward и purged k-fold в исследовательском процессе (Phase 05.1 §6.5).

Что проверяется. Есть набор вариантов стратегии (базовые параметры и, если задана сетка, соседние параметры).
Каждый вариант прогоняется движком ОДИН раз по всему периоду; стратегии причинные (аудит причинности движка), поэтому
дневная доходность варианта в день d зависит только от данных до d. Дальше дни делятся на окна:

- walk-forward: «обучение → проверка» последовательно во времени. На обучении выбирается вариант с лучшей
  заранее заданной целевой метрикой (Sharpe), на следующем окне проверки он оценивается. Между обучением и
  проверкой — purge (дни, которые может занимать открытая сделка), после проверки — embargo;
- purged k-fold: k блоков по времени; обучение — все дни, кроме блока проверки, purge-окна перед ним и embargo
  после; выбор варианта — только по дням обучения.

Если вариант один (параметры фиксированы), выбора нет: проверяется устойчивость результата по окнам (доля
прибыльных окон, разброс Sharpe). Это честно подписывается `selection: false`.

Статусы: RUN — выполнено; INSUFFICIENT_DATA — дней меньше, чем нужно для хотя бы двух окон проверки;
NOT_RUN — проверка выключена (с причиной). Ничего не выдаётся за выполненное, если не выполнялось.

Ограничение: позиции, открытые на границе окна, переносят результат через границу; purge по максимальной
длительности сделки это нейтрализует для выбора варианта, но окна проверки — части одного непрерывного прогона.
"""
from __future__ import annotations

import math

import numpy as np

from backtest_engine import metrics as mx
from backtest_engine import robustness as rb

DEFAULTS = {"train_days": 365, "test_days": 90, "embargo_days": 5, "purge_days": None, "k": 5,
            "objective": "sharpe", "min_folds": 2}


def config(cfg: dict | None = None) -> dict:
    out = dict(DEFAULTS)
    out.update(cfg or {})
    if out["objective"] != "sharpe":
        raise ValueError("целевая метрика выбора варианта: sharpe")
    return out


def purge_days_for(results: list[dict], step_ms: int) -> int:
    """Purge в днях: самая длинная сделка любого варианта (в барах × шаг), округление вверх, +1 день запаса."""
    bars = max((t.get("bars_held", 0) for r in results for t in r["trades"]), default=0)
    return int(math.ceil(bars * step_ms / mx.DAY_MS)) + 1


def daily_matrix(results: list[dict]) -> tuple[np.ndarray, np.ndarray]:
    """Дни (UTC) и матрица дневных доходностей: строки — дни, столбцы — варианты (капитал переносится вперёд)."""
    per = []
    for r in results:
        d, e = mx.daily_equity(r["curve"])
        per.append((d, e, float(r["initial_capital"])))
    days = np.unique(np.concatenate([p[0] for p in per])) if per else np.array([], dtype=np.int64)
    if len(days) == 0:
        return days, np.zeros((0, len(results)))
    R = np.zeros((len(days), len(per)))
    for j, (d, e, cap) in enumerate(per):
        idx = np.searchsorted(d, days, side="right") - 1
        eq = np.where(idx >= 0, e[np.clip(idx, 0, None)], cap)
        prev = np.r_[cap, eq[:-1]]
        R[:, j] = eq / prev - 1
    return days, R


def _stats(r: np.ndarray) -> dict:
    r = np.asarray(r, dtype=float)
    tot = float(np.prod(1 + r) - 1) if len(r) else 0.0
    return {"days": int(len(r)), "total_return": tot, "sharpe": mx.sharpe(r)}


def _objective(r: np.ndarray) -> float:
    s = mx.sharpe(r)
    if s is None:                    # < 30 дней — по средней доходности
        return float(np.mean(r)) if len(r) else -np.inf
    return s


def _select(R: np.ndarray, rows) -> int:
    if R.shape[1] == 1:
        return 0
    scores = [_objective(R[rows, j]) for j in range(R.shape[1])]
    return int(np.nanargmax(scores))


def _aggregate(folds: list[dict], oos: list[np.ndarray], selection: bool, labels: list) -> dict:
    allr = np.concatenate(oos) if oos else np.array([])
    pos = sum(1 for f in folds if f["test"]["total_return"] > 0)
    sh = [f["test"]["sharpe"] for f in folds if f["test"]["sharpe"] is not None]
    is_sh = [f["train"]["sharpe"] for f in folds if f["train"]["sharpe"] is not None]
    out = {"folds": folds, "n_folds": len(folds), "oos": _stats(allr),
           "share_positive_folds": pos / len(folds) if folds else None,
           "fold_sharpe_median": float(np.median(sh)) if sh else None,
           "fold_sharpe_min": float(np.min(sh)) if sh else None,
           "selection": selection}
    if selection:
        chosen = [f["chosen"] for f in folds]
        out["distinct_choices"] = len(set(chosen))
        out["chosen_params"] = [labels[c] for c in chosen]
        if is_sh and out["oos"]["sharpe"] is not None:
            out["in_sample_sharpe_mean"] = float(np.mean(is_sh))
            out["degradation"] = float(np.mean(is_sh) - out["oos"]["sharpe"])
    return out


def walk_forward_eval(days: np.ndarray, R: np.ndarray, cfg: dict, labels: list) -> dict:
    n = len(days)
    tr, te, emb = cfg["train_days"], cfg["test_days"], cfg["embargo_days"]
    purge = cfg["purge_days"] or 0
    need = tr + cfg["min_folds"] * (te + emb)
    if n < need:
        return {"status": "INSUFFICIENT_DATA", "days": n, "needed_days": need,
                "detail": f"нужно ≥ {need} дней (обучение {tr} + {cfg['min_folds']}×(проверка {te} + embargo {emb}))"}
    splits = rb.walk_forward(n, train=tr, test=te, purge=purge, embargo=emb)
    folds, oos = [], []
    for sp in splits:
        a, b = sp["train"]
        c, d = sp["test"]
        j = _select(R, slice(a, b))
        folds.append({"train_days": [int(days[a]), int(days[b - 1])], "test_days": [int(days[c]), int(days[d - 1])],
                      "chosen": j, "train": _stats(R[a:b, j]), "test": _stats(R[c:d, j])})
        oos.append(R[c:d, j])
    if len(folds) < cfg["min_folds"]:
        return {"status": "INSUFFICIENT_DATA", "days": n, "folds": len(folds)}
    return {"status": "RUN", "method": "walk-forward (rolling), purge + embargo", "purge_days": purge,
            "embargo_days": emb, **_aggregate(folds, oos, R.shape[1] > 1, labels)}


def purged_kfold_eval(days: np.ndarray, R: np.ndarray, cfg: dict, labels: list) -> dict:
    n, k = len(days), cfg["k"]
    purge, emb = cfg["purge_days"] or 0, cfg["embargo_days"]
    min_fold = 30
    if n < k * min_fold:
        return {"status": "INSUFFICIENT_DATA", "days": n, "needed_days": k * min_fold,
                "detail": f"нужно ≥ {min_fold} дней в каждом из {k} блоков"}
    folds, oos = [], []
    for sp in rb.purged_kfold(n, k, horizon=purge, embargo=emb):
        a, b = sp["test"]
        idx = sp["train_idx"]
        j = _select(R, idx)
        folds.append({"test_days": [int(days[a]), int(days[b - 1])], "chosen": j,
                      "train": _stats(R[idx, j]), "test": _stats(R[a:b, j])})
        oos.append(R[a:b, j])
    return {"status": "RUN", "method": "purged k-fold (по времени), purge + embargo", "k": k, "purge_days": purge,
            "embargo_days": emb, **_aggregate(folds, oos, R.shape[1] > 1, labels),
            "note": "Блоки проверки идут не по порядку времени: обучение включает и будущие блоки. Это проверка "
                    "устойчивости выбора, а не имитация реальной торговли (для неё — walk-forward)."}


def run(variants: list[tuple[dict | None, dict]], *, step_ms: int, cfg: dict | None = None,
        enabled: bool = True) -> dict:
    """`variants` — [(параметры или None для базового варианта, результат движка), ...]; первый — базовый."""
    c = config(cfg)
    if not enabled:
        why = "устойчивость выключена для этого прогона"
        return {"walk_forward": {"status": "NOT_RUN", "detail": why}, "purged_kfold": {"status": "NOT_RUN", "detail": why},
                "config": c}
    results = [r for _, r in variants]
    labels = [p for p, _ in variants]
    if c["purge_days"] is None:
        c["purge_days"] = purge_days_for(results, step_ms)
    days, R = daily_matrix(results)
    return {"walk_forward": walk_forward_eval(days, R, c, labels), "purged_kfold": purged_kfold_eval(days, R, c, labels),
            "variants": len(variants), "config": c}
