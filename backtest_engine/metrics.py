"""Метрики портфельного бэктеста. Каждая формула и её ограничения — в FORMULAS (и в docs/BACKTESTING_ENGINE.md).

Капитал оценивается по последним известным ценам закрытия (без заглядывания вперёд). Дневной ряд — последний
капитал каждых суток UTC; доходности дней — r_d = E_d / E_{d-1} − 1. Крипторынок торгуется 365 дней, поэтому
годовой множитель — 365. Безрисковая ставка принята равной 0 (явное допущение).
"""
from __future__ import annotations

import math

import numpy as np

DAY_MS = 86_400_000
ANN = 365.0

FORMULAS = {
    "net_pnl": "E_конец − E_начало (после комиссий, спреда, проскальзывания и влияния на цену)",
    "total_return": "E_конец / E_начало − 1",
    "cagr": "(E_конец / E_начало)^(365.25 / дней) − 1; при периоде < 90 дней не считается (неустойчиво)",
    "max_drawdown": "max по времени (1 − E_t / max_{s≤t} E_s), по всем точкам капитала (не только дневным)",
    "max_drawdown_days": "самая длинная просадка: время от пика до восстановления (или до конца периода)",
    "sharpe": "mean(r_d) / std(r_d, ddof=1) · √365; ставка 0; нужно ≥ 30 дней",
    "sortino": "mean(r_d) / √(mean(min(r_d, 0)²)) · √365",
    "calmar": "CAGR / |MaxDD|",
    "profit_factor": "Σ прибыльных сделок / |Σ убыточных|; нет убыточных — не определён (None), а не ∞",
    "expectancy": "средний результат сделки в валюте и в % от суммы входа",
    "win_rate": "доля сделок с pnl > 0",
    "avg_win_loss": "средняя прибыльная / средняя убыточная сделка; payoff = |avg_win / avg_loss|",
    "recovery_factor": "net_pnl / наибольшая просадка в валюте",
    "exposure": "средняя по времени доля капитала в позициях (взвешено по интервалам между точками)",
    "turnover": "Σ сумм сделок (покупки + продажи) / средний капитал, приведено к году",
    "cost_of_trading": "комиссии + спред + проскальзывание (с округлением) + влияние на цену; в валюте, % от "
                       "начального капитала и % от результата до издержек",
    "risk_of_ruin": "доля путей Монте-Карло (бутстреп блоков доходностей сделок к капиталу), где капитал хоть раз "
                    "опустился ниже (1 − ruin_drawdown) от начального за горизонт = число сделок; допущения: "
                    "размер позиций как в прогоне, зависимость — внутри блока, режим рынка не меняется",
    "ci": "доверительные интервалы — стационарный бутстреп блоков дневных доходностей (Politis–Romano), "
          "сохраняет автокорреляцию; уровень 95 %",
}


def daily_equity(curve) -> tuple[np.ndarray, np.ndarray]:
    if not curve:
        return np.array([], dtype=np.int64), np.array([])
    t = np.array([c[0] for c in curve], dtype=np.int64)
    e = np.array([c[1] for c in curve], dtype=float)
    day = t // DAY_MS
    last = np.r_[np.nonzero(np.diff(day))[0], len(day) - 1]
    return day[last], e[last]


def drawdown(eq: np.ndarray) -> tuple[float, float, np.ndarray]:
    if len(eq) == 0:
        return 0.0, 0.0, np.array([])
    peak = np.maximum.accumulate(eq)
    dd = 1 - eq / peak
    return float(dd.max()), float((peak - eq).max()), dd


def _dd_duration_days(t: np.ndarray, eq: np.ndarray) -> float:
    if len(eq) == 0:
        return 0.0
    peak_t, peak, longest = t[0], eq[0], 0
    for ti, ei in zip(t, eq):
        if ei >= peak:
            longest = max(longest, ti - peak_t)
            peak, peak_t = ei, ti
    longest = max(longest, t[-1] - peak_t) if eq[-1] < peak else longest
    return float(longest) / DAY_MS


def sharpe(r: np.ndarray) -> float | None:
    if len(r) < 30 or np.std(r, ddof=1) == 0:
        return None
    return float(np.mean(r) / np.std(r, ddof=1) * math.sqrt(ANN))


def sortino(r: np.ndarray) -> float | None:
    if len(r) < 30:
        return None
    dd = math.sqrt(float(np.mean(np.minimum(r, 0.0) ** 2)))
    return None if dd == 0 else float(np.mean(r) / dd * math.sqrt(ANN))


def stationary_bootstrap(x: np.ndarray, n_boot: int, seed: int, mean_block: float | None = None) -> np.ndarray:
    """Индексы стационарного бутстрепа (Politis–Romano 1994): блоки случайной (геометрической) длины."""
    n = len(x)
    rng = np.random.default_rng(seed)
    b = mean_block or max(2.0, n ** (1 / 3))
    p = 1.0 / b
    idx = np.empty((n_boot, n), dtype=np.int64)
    for k in range(n_boot):
        i = rng.integers(n)
        for j in range(n):
            if j and rng.random() < p:
                i = rng.integers(n)
            idx[k, j] = i
            i = (i + 1) % n
    return idx


def ci_daily(r: np.ndarray, *, n_boot: int = 1000, seed: int = 11, level: float = 0.95) -> dict:
    if len(r) < 30:
        return {"mean_daily": None, "sharpe": None, "note": "меньше 30 дней — интервалы не считаются"}
    idx = stationary_bootstrap(r, n_boot, seed)
    sims = r[idx]
    means = sims.mean(axis=1)
    sd = sims.std(axis=1, ddof=1)
    sh = np.where(sd > 0, means / np.where(sd > 0, sd, 1) * math.sqrt(ANN), np.nan)
    a = (1 - level) / 2

    def q(v):
        v = np.asarray(v, dtype=float)
        if not np.isfinite(v).any():
            return None
        return [float(np.nanquantile(v, a)), float(np.nanquantile(v, 1 - a))]
    return {"mean_daily": q(means), "sharpe": q(sh), "level": level, "n_boot": n_boot,
            "method": "stationary block bootstrap"}


def risk_of_ruin(trade_rets: np.ndarray, *, ruin_drawdown: float = 0.5, n_paths: int = 2000, seed: int = 13,
                 block: int | None = None) -> dict:
    """trade_rets — результат сделки в долях капитала на момент входа."""
    n = len(trade_rets)
    if n < 10:
        return {"probability": None, "note": "меньше 10 сделок — оценка не делается"}
    b = block or max(1, int(round(n ** (1 / 3))))
    rng = np.random.default_rng(seed)
    ruined = 0
    floor = 1 - ruin_drawdown
    for _ in range(n_paths):
        eq, k = 1.0, 0
        hit = False
        while k < n:
            s = rng.integers(n)
            for j in range(b):
                if k >= n:
                    break
                eq *= 1 + trade_rets[(s + j) % n]
                k += 1
                if eq <= floor:
                    hit = True
                    break
            if hit:
                break
        ruined += hit
    return {"probability": ruined / n_paths, "ruin_drawdown": ruin_drawdown, "horizon_trades": n, "block": b,
            "paths": n_paths, "assumptions": FORMULAS["risk_of_ruin"]}


def sample_warnings(n_trades: int, days: float, n_days_returns: int) -> list[str]:
    w = []
    if n_trades < 30:
        w.append(f"мало сделок ({n_trades} < 30): метрики сделок статистически ненадёжны")
    elif n_trades < 100:
        w.append(f"ограниченная выборка ({n_trades} < 100 сделок): широкие доверительные интервалы")
    if days < 365:
        w.append(f"период {days:.0f} дн. < 1 года: годовые показатели (CAGR, Sharpe) неустойчивы")
    if n_days_returns < 30:
        w.append("меньше 30 дневных доходностей: Sharpe, Sortino и интервалы не считаются")
    return w


def compute(result: dict, *, n_boot: int = 1000, seed: int = 11, ruin_drawdown: float = 0.5) -> dict:
    curve = result["curve"]
    e0 = float(result["initial_capital"])
    e1 = float(result["final_equity"])
    trades = result["trades"]
    t = np.array([c[0] for c in curve], dtype=np.int64) if curve else np.array([], dtype=np.int64)
    eq = np.array([c[1] for c in curve], dtype=float) if curve else np.array([])
    ex = np.array([c[2] for c in curve], dtype=float) if curve else np.array([])
    days = (t[-1] - t[0]) / DAY_MS if len(t) > 1 else 0.0
    _, deq = daily_equity(curve)
    deq = np.r_[e0, deq] if len(deq) else deq
    r = deq[1:] / deq[:-1] - 1 if len(deq) > 1 else np.array([])
    mdd, mdd_cur, _ = drawdown(np.r_[e0, eq]) if len(eq) else (0.0, 0.0, None)
    total = e1 / e0 - 1
    cagr = (e1 / e0) ** (365.25 / days) - 1 if days >= 90 and e1 > 0 else None
    pnl = np.array([x["pnl"] for x in trades], dtype=float)
    wins, losses = pnl[pnl > 0], pnl[pnl <= 0]
    gross_loss = -losses.sum()
    pf = float(wins.sum() / gross_loss) if gross_loss > 0 else None
    fees = sum(x["fees"] for x in trades)
    spread = sum(x["spread_cost"] for x in trades)
    slip = sum(x["slippage_cost"] for x in trades)
    impact = sum(x["impact_cost"] for x in trades)
    costs = fees + spread + slip + impact
    if len(t) > 1:
        w = np.diff(t).astype(float)
        exposure = float((ex[:-1] * w).sum() / w.sum())
        avg_eq = float((eq[:-1] * w).sum() / w.sum())
    else:
        exposure, avg_eq = 0.0, e0
    turnover = result["traded_notional"] / avg_eq * (365.0 / days) if days > 0 and avg_eq > 0 else None
    entry_notional = np.array([x["qty"] * x["entry_price"] for x in trades], dtype=float)
    tr_eq = np.array([x["pnl"] / x["equity_before"] for x in trades if x["equity_before"] > 0], dtype=float)
    gross = (e1 - e0) + costs
    out = {
        "net_pnl": e1 - e0,
        "total_return": total,
        "cagr": cagr,
        "max_drawdown": mdd,
        "max_drawdown_value": mdd_cur,
        "max_drawdown_days": _dd_duration_days(np.r_[t[0], t] if len(t) else t, np.r_[e0, eq] if len(eq) else eq),
        "sharpe": sharpe(r),
        "sortino": sortino(r),
        "calmar": (cagr / mdd) if (cagr is not None and mdd > 0) else None,
        "profit_factor": pf,
        "expectancy": float(pnl.mean()) if len(pnl) else None,
        "expectancy_pct": float((pnl / entry_notional).mean()) if len(pnl) else None,
        "win_rate": float((pnl > 0).mean()) if len(pnl) else None,
        "avg_win": float(wins.mean()) if len(wins) else None,
        "avg_loss": float(losses.mean()) if len(losses) else None,
        "payoff": float(abs(wins.mean() / losses.mean())) if len(wins) and len(losses) and losses.mean() != 0 else None,
        "recovery_factor": float((e1 - e0) / mdd_cur) if mdd_cur > 0 else None,
        "exposure": exposure,
        "turnover": turnover,
        "n_trades": int(len(pnl)),
        "days": days,
        "cost_of_trading": {"fees": fees, "spread": spread, "slippage": slip, "impact": impact, "total": costs,
                            "pct_of_capital": costs / e0,
                            "pct_of_gross": (costs / gross) if gross > 0 else None},
        "risk_of_ruin": risk_of_ruin(tr_eq, ruin_drawdown=ruin_drawdown, seed=seed + 2),
        "ci": ci_daily(r, n_boot=n_boot, seed=seed),
        "warnings": sample_warnings(len(pnl), days, len(r)),
        "daily_returns": len(r),
    }
    return out
