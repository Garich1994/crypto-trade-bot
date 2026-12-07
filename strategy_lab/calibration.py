"""Калибровка score сканера по исходам (QUANT_AUDIT #17, §2 п.7).

На каждом баре-кандидате (long-сторона, прогрев пройден) считается score сканера point-in-time и исход
стандартной сделки (вход на следующем баре, стоп/тейк/время, издержки) — чистый R. Затем:
- средний R по корзинам score с блочным бутстреп-CI;
- ранговая корреляция Спирмена score ↔ R с бутстреп-CI.
Вывод «score упорядочивает исходы» делается только если средний R не убывает по корзинам И нижняя граница
CI корреляции > 0. Иначе score нельзя показывать как «силу» сетапа. Score — не вероятность.

Чтобы исходы соседних баров меньше перекрывались, кандидаты берутся с шагом `step` баров.
"""
from __future__ import annotations

import numpy as np

from strategy_lab import features as fx
from strategy_lab import stats as st
from strategy_lab.simulator import Costs, simulate

BUCKETS = ((0, 29), (30, 49), (50, 69), (70, 100))


def _outcome(f, t: int, params: dict, costs: Costs, end: int) -> float | None:
    m = np.zeros(len(f), bool)
    m[t] = True
    # сделка длится не дольше max_bars баров после входа (t+1) → дальше сегмент просматривать не нужно
    trades, _ = simulate(f, m, params, costs, start=t, end=min(end, t + int(params["max_bars"]) + 1))
    return trades[0].r_net if trades else None


def calibrate(feats: list, segments: dict, params: dict, costs: Costs, *, step: int = 24, seed: int = 19,
              n_boot: int = 1000) -> dict:
    """feats — список Features; segments[symbol] = (start_idx, end_idx)."""
    scores, rs, times = [], [], []
    for f in feats:
        a, b = segments[f.symbol]
        s = fx.score_series(f)
        for t in range(max(a, f.warmup), b - 1, step):
            if s[t] < 0:
                continue
            r = _outcome(f, t, params, costs, b)
            if r is None:
                continue
            scores.append(int(s[t]))
            rs.append(r)
            times.append(int(f.open_time[t]))
    order = np.argsort(times, kind="mergesort")
    scores = np.asarray(scores)[order] if scores else np.asarray([], int)
    rs = np.asarray(rs)[order] if rs else np.asarray([], float)
    buckets = []
    for lo, hi in BUCKETS:
        m = (scores >= lo) & (scores <= hi)
        sm = st.summarize(rs[m], seed=seed, n_boot=n_boot)
        buckets.append({"score": f"{lo}–{hi}", "n": int(m.sum()), "mean_r": sm["expectancy_r"],
                        "ci_mean_r": sm["ci_expectancy"], "win_rate": sm["win_rate"], "sample": sm["sample"]})
    rho = st.spearman(scores, rs)
    rho_ci = None
    if rho is not None and len(rs) >= st.MIN_TRADES:
        rng = np.random.default_rng(seed + 7)
        n, b = len(rs), st.block_len(len(rs))
        k = int(np.ceil(n / b))
        vals = []
        for _ in range(min(n_boot, 500)):
            starts = rng.integers(0, n - b + 1, size=k)
            idx = (starts[:, None] + np.arange(b)[None, :]).ravel()[:n]
            v = st.spearman(scores[idx], rs[idx])
            if v is not None:
                vals.append(v)
        if vals:
            rho_ci = [float(np.quantile(vals, 0.025)), float(np.quantile(vals, 0.975))]
    filled = [x["mean_r"] for x in buckets if x["n"] >= st.MIN_TRADES]
    monotone = len(filled) >= 2 and all(b2 >= b1 for b1, b2 in zip(filled, filled[1:]))
    ordered = bool(monotone and rho_ci is not None and rho_ci[0] > 0)
    return {"candidates": int(len(rs)), "step_bars": step, "exit_params": params,
            "buckets": buckets, "spearman": rho, "spearman_ci": rho_ci, "monotone_buckets": monotone,
            "score_orders_outcomes": ordered,
            "conclusion": ("score упорядочивает исходы на этой выборке (не вероятность успеха)" if ordered else
                           "связь score с исходами не подтверждена — score нельзя показывать как силу сетапа")}
