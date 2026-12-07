"""Инфраструктура проверки устойчивости (Phase 05 §9).

- walk_forward — последовательные окна «обучение → проверка» с purge (из обучения удаляются бары, чей горизонт
  сделки заходит в окно проверки) и embargo (после окна проверки — пауза, которая не используется в обучении
  следующих разбиений при `anchored=False`);
- purged_kfold — k блоков по времени, из обучения удалены бары в пределах горизонта до блока проверки и embargo после;
- monte_carlo — стационарный бутстреп блоков ДНЕВНЫХ доходностей (сохраняет автокорреляцию и кластеры
  волатильности) и бутстреп блоков последовательности сделок; распределения доходности, просадки, Sharpe;
- stress — повторные прогоны с ухудшенными условиями: комиссия ×2, спред ×2, проскальзывание ×3, задержка
  +1/+2 бара, ликвидность ×0.25, пропуски данных 5 %, всё вместе;
- sensitivity — соседние параметры: доля прибыльных вариантов, разброс Sharpe, «обрыв» около лучших параметров;
- regimes — разбивка сделок по режиму рынка на момент решения (только прошлые данные).
"""
from __future__ import annotations

import math
from dataclasses import replace

import numpy as np

from backtest_engine import metrics as mx
from backtest_engine.data import Series


# ------------------------------------------------------------------ разбиения
def walk_forward(n: int, *, train: int, test: int, purge: int = 0, embargo: int = 0, anchored: bool = False,
                 step: int | None = None) -> list[dict]:
    if min(train, test) <= 0 or purge < 0 or embargo < 0:
        raise ValueError("train, test > 0; purge, embargo ≥ 0")
    step = step or test
    out, start = [], 0
    while True:
        tr_a = 0 if anchored else start
        tr_b = start + train - purge                 # конец обучения с учётом purge (исключительная граница)
        te_a = start + train
        te_b = te_a + test
        if te_b > n:
            break
        if tr_b - tr_a > 0:
            out.append({"train": (tr_a, tr_b), "purged": (tr_b, te_a), "test": (te_a, te_b),
                        "embargo": (te_b, min(n, te_b + embargo))})
        start += step + embargo
    return out


def purged_kfold(n: int, k: int, *, horizon: int = 0, embargo: int = 0) -> list[dict]:
    if k < 2 or n < k:
        raise ValueError("k ≥ 2 и n ≥ k")
    bounds = np.linspace(0, n, k + 1).astype(int)
    out = []
    for i in range(k):
        a, b = int(bounds[i]), int(bounds[i + 1])
        keep = np.ones(n, bool)
        keep[max(0, a - horizon):min(n, b + embargo)] = False
        out.append({"test": (a, b), "train_idx": np.nonzero(keep)[0]})
    return out


# ------------------------------------------------------------------ Монте-Карло
def _maxdd(path: np.ndarray) -> float:
    peak = np.maximum.accumulate(path)
    return float((1 - path / peak).max())


def monte_carlo(result: dict, *, n_paths: int = 1000, seed: int = 21) -> dict:
    cap = float(result["initial_capital"])
    _, d = mx.daily_equity(result["curve"])
    d = np.r_[cap, d]
    r = d[1:] / d[:-1] - 1
    out = {"method": "stationary block bootstrap of daily returns", "paths": n_paths, "seed": seed}
    if len(r) < 30:
        out["note"] = "меньше 30 дней — Монте-Карло не выполняется"
        return out
    idx = mx.stationary_bootstrap(r, n_paths, seed)
    sims = 1 + r[idx]
    paths = np.cumprod(sims, axis=1)
    tot = paths[:, -1] - 1
    dds = np.array([_maxdd(np.r_[1.0, p]) for p in paths])
    sd = r[idx].std(axis=1, ddof=1)
    sh = np.where(sd > 0, r[idx].mean(axis=1) / np.where(sd > 0, sd, 1) * math.sqrt(mx.ANN), np.nan)
    def q(v):
        v = np.asarray(v, dtype=float)
        if not np.isfinite(v).any():
            return None
        return {p: float(np.nanquantile(v, p / 100)) for p in (5, 25, 50, 75, 95)}
    out.update({"total_return": q(tot), "max_drawdown": q(dds), "sharpe": q(sh),
                "prob_loss": float((tot <= 0).mean())})
    tr = np.array([t["pnl"] / t["equity_before"] for t in result["trades"] if t["equity_before"] > 0])
    if len(tr) >= 10:
        rng = np.random.default_rng(seed + 1)
        b = max(1, int(round(len(tr) ** (1 / 3))))
        dd_t = []
        for _ in range(n_paths):
            seq, k = [], 0
            while k < len(tr):
                s = rng.integers(len(tr))
                seq += [tr[(s + j) % len(tr)] for j in range(b)]
                k += b
            dd_t.append(_maxdd(np.r_[1.0, np.cumprod(1 + np.array(seq[:len(tr)]))]))
        out["trade_sequence_max_drawdown"] = q(np.array(dd_t))
    return out


# ------------------------------------------------------------------ стрессы
def drop_bars(series: list[Series], frac: float, seed: int) -> list[Series]:
    """Удалить долю баров случайно (первый и последний сохраняются) — стресс «пропуски данных»."""
    rng = np.random.default_rng(seed)
    out = []
    for s in series:
        keep = rng.random(len(s)) >= frac
        keep[0] = keep[-1] = True
        out.append(s.drop(keep, f"пропуски {frac:.0%} (seed {seed})"))
    return out


def stress_scenarios() -> dict:
    """Сценарии ухудшения условий: имя → (функция (ExecutionConfig, шаг бара в мс) → ExecutionConfig,
    доля пропусков данных). Задержка задаётся в барах, поэтому функции получают шаг ряда."""
    return {
        "fees_x2": (lambda e, s: replace(e, fee_rate=e.fee_rate * 2), 0.0),
        "spread_x2": (lambda e, s: replace(e, spread_bps=e.spread_bps * 2), 0.0),
        "slippage_x3": (lambda e, s: replace(e, slippage_bps=e.slippage_bps * 3), 0.0),
        "latency_1bar": (lambda e, s: replace(e, latency_ms=e.latency_ms + s), 0.0),
        "latency_2bars": (lambda e, s: replace(e, latency_ms=e.latency_ms + 2 * s), 0.0),
        "liquidity_x0.25": (lambda e, s: replace(e, max_participation=e.max_participation * 0.25), 0.0),
        "missing_data_5pct": (lambda e, s: e, 0.05),
        "combined": (lambda e, s: replace(e, fee_rate=e.fee_rate * 2, spread_bps=e.spread_bps * 2,
                                          slippage_bps=e.slippage_bps * 3, latency_ms=e.latency_ms + s,
                                          max_participation=e.max_participation * 0.25), 0.05),
    }


def stress(run, series: list[Series], ex, *, seed: int = 31, only: list[str] | None = None) -> dict:
    """`run(series, execution) -> result` — тот же прогон с другими условиями. Возвращает метрики по сценариям."""
    step = series[0].step
    out = {}
    for name, (mod, drop) in stress_scenarios().items():
        if only and name not in only:
            continue
        ser = drop_bars(series, drop, seed) if drop else series
        res = run(ser, mod(ex, step))
        m = mx.compute(res, n_boot=200)
        out[name] = {"net_pnl": m["net_pnl"], "total_return": m["total_return"], "max_drawdown": m["max_drawdown"],
                     "sharpe": m["sharpe"], "n_trades": m["n_trades"], "profit_factor": m["profit_factor"],
                     "rejections": res.get("execution_rejections", {})}
    return out


# ------------------------------------------------------------------ чувствительность к параметрам
def sensitivity(run_params, grid: list[dict], *, base: dict | None = None) -> dict:
    """`run_params(params) -> result`. Стабильность: доля вариантов с прибылью, разброс Sharpe, обрыв у лучшего."""
    rows = []
    for p in grid:
        m = mx.compute(run_params(p), n_boot=100)
        rows.append({"params": p, "net_pnl": m["net_pnl"], "sharpe": m["sharpe"], "n_trades": m["n_trades"]})
    pnl = np.array([r["net_pnl"] for r in rows])
    sh = np.array([r["sharpe"] if r["sharpe"] is not None else np.nan for r in rows])
    best = int(np.nanargmax(sh)) if np.isfinite(sh).any() else int(np.argmax(pnl))
    med = float(np.nanmedian(sh)) if np.isfinite(sh).any() else None
    out = {"rows": rows, "share_profitable": float((pnl > 0).mean()) if len(pnl) else None,
           "sharpe_median": med, "sharpe_iqr": (float(np.nanquantile(sh, .75) - np.nanquantile(sh, .25))
                                                if np.isfinite(sh).sum() >= 2 else None),
           "best": rows[best]["params"] if rows else None}
    if med is not None and np.isfinite(sh[best]):
        out["best_vs_median_sharpe"] = float(sh[best] - med)
    if base is not None:
        out["base"] = base
    return out


# ------------------------------------------------------------------ режимы
def regime_at(s: Series, i: int, window: int) -> tuple[str, str]:
    """Режим на баре i по прошлым барам [i−window, i]: тренд ±10 % и волатильность выше 80-го перцентиля
    расширяющегося окна (только прошлое)."""
    if i < window + 2:
        return "unknown", "unknown"
    c = s.close
    ret = c[i] / c[i - window] - 1
    trend = "up" if ret > 0.10 else "down" if ret < -0.10 else "flat"
    lr = np.diff(np.log(c[: i + 1]))
    if len(lr) < 2 * window:
        return trend, "unknown"
    rv = np.array([lr[k - window:k].std() for k in range(window, len(lr) + 1, max(1, window // 4))])
    vol = "high" if rv[-1] > np.quantile(rv[:-1], 0.8) else "normal"
    return trend, vol


def regimes(result: dict, series: list[Series], *, window_days: float = 30.0) -> dict:
    by = {s.symbol: s for s in series}
    out: dict = {}
    for tr in result["trades"]:
        s = by.get(tr["symbol"])
        if s is None:
            continue
        i = int(np.searchsorted(s.open_time, tr["entry_time"])) - 1     # последний бар ДО входа
        w = max(5, int(window_days * 86_400_000 / s.step))
        trend, vol = regime_at(s, i, w)
        for key in (f"trend:{trend}", f"vol:{vol}"):
            d = out.setdefault(key, {"n": 0, "pnl": 0.0})
            d["n"] += 1
            d["pnl"] += tr["pnl"]
    return out
