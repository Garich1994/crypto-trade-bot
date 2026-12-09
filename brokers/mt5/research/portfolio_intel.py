"""Portfolio Intelligence (директива QUANT INTELLIGENCE, P3).

Вход — сделки нескольких стратегий (R на сделку, время входа/выхода, инструмент, сторона). Всё в R (1R = риск
сделки), поэтому стратегии сравнимы без размера позиции; лимиты владельца здесь не меняются.

* `daily_r` — дневной результат каждой стратегии (по дню выхода), рабочие дни;
* `correlation` / `covariance` — между стратегиями;
* `currency_exposure` — разложение позиций на валюты (лонг EURUSD = +EUR −USD; металл XAUUSD = +XAU −USD),
  средняя и максимальная одновременная экспозиция в R по каждой валюте;
* `concentration` — индекс Херфиндаля долей риска по стратегиям и инструментам;
* `benchmarks` — простые эталоны распределения: Equal Weight, Inverse Volatility (вес по волатильности ДО дня,
  без заглядывания), Volatility-Managed (Moreira, Muir 2017: масштаб = целевая / прошлая волатильность,
  ОГРАНИЧЕН СВЕРХУ 1 — только снижение риска, лимиты не увеличиваются);
* HRP не применяется, пока нет ≥ 5 стратегий с N_eff ≥ 4 (директива: не усложнять ради сложности).
"""
from __future__ import annotations

import math

import numpy as np

DAY = 86400
METALS = {"XAU", "XAG", "XPT", "XPD"}


def _biz_days(d0: int, d1: int) -> np.ndarray:
    days = np.arange(d0, d1 + 1)
    return days[((days + 3) % 7) < 5]


def daily_r(strategies: dict[str, list[dict]]) -> tuple[np.ndarray, list[str], np.ndarray]:
    names = sorted(strategies)
    allx = [t["exit_t"] // DAY for v in strategies.values() for t in v]
    if not allx:
        return np.zeros((0, len(names))), names, np.array([], np.int64)
    days = _biz_days(min(allx), max(allx))
    m = np.zeros((len(days), len(names)))
    for j, n in enumerate(names):
        for t in strategies[n]:
            i = min(int(np.searchsorted(days, t["exit_t"] // DAY)), len(days) - 1)
            m[i, j] += t["r"]
    return m, names, days


def correlation(m: np.ndarray) -> np.ndarray:
    keep = m.std(axis=0) > 0
    c = np.full((m.shape[1], m.shape[1]), np.nan)
    if keep.sum() >= 2:
        sub = np.corrcoef(m[:, keep], rowvar=False)
        idx = np.flatnonzero(keep)
        c[np.ix_(idx, idx)] = sub
    np.fill_diagonal(c, 1.0)
    return c


def legs(symbol: str) -> tuple[str, str] | None:
    s = symbol.upper()
    if len(s) == 6 and s.isalpha():
        return s[:3], s[3:]
    return None


def currency_exposure(strategies: dict[str, list[dict]], step_s: int = DAY) -> dict:
    """Экспозиция в R: +1R базовой валюты и −1R валюты котировки на лонг (зеркально на шорт), по сеткам времени."""
    trades = [t for v in strategies.values() for t in v if legs(t["symbol"])]
    if not trades:
        return {}
    t0 = min(t["entry_t"] for t in trades) // step_s
    t1 = max(t["exit_t"] for t in trades) // step_s
    grid = np.arange(t0, t1 + 1)
    exp: dict[str, np.ndarray] = {}
    for t in trades:
        b, q = legs(t["symbol"])
        side = t.get("side", 1)
        side = 1 if side in (1, "buy") or (isinstance(side, (int, float)) and side > 0) else -1
        a, z = np.searchsorted(grid, t["entry_t"] // step_s), np.searchsorted(grid, t["exit_t"] // step_s)
        for ccy, sgn in ((b, side), (q, -side)):
            exp.setdefault(ccy, np.zeros(len(grid)))[a:z + 1] += sgn
    return {c: {"mean_r": round(float(v.mean()), 3), "max_long_r": float(v.max()), "max_short_r": float(v.min()),
                "kind": "metal" if c in METALS else "currency"} for c, v in sorted(exp.items())}


def hhi(shares) -> float:
    s = np.asarray(shares, float)
    s = s[s > 0]
    if s.sum() == 0:
        return 0.0
    s = s / s.sum()
    return float((s ** 2).sum())


def concentration(strategies: dict[str, list[dict]]) -> dict:
    by_s = {n: float(sum(abs(t.get("risk_usd", 1.0)) for t in v)) for n, v in strategies.items()}
    by_sym: dict[str, float] = {}
    for v in strategies.values():
        for t in v:
            by_sym[t["symbol"]] = by_sym.get(t["symbol"], 0.0) + abs(t.get("risk_usd", 1.0))
    return {"hhi_strategies": round(hhi(list(by_s.values())), 4), "hhi_symbols": round(hhi(list(by_sym.values())), 4),
            "top_symbol": max(by_sym, key=by_sym.get) if by_sym else None,
            "top_symbol_share": round(max(by_sym.values()) / sum(by_sym.values()), 3) if by_sym else None}


def _stats(x: np.ndarray) -> dict:
    eq = np.cumsum(x)
    dd = float(np.max(np.maximum.accumulate(np.r_[0, eq])[1:] - eq)) if len(eq) else 0.0
    sd = x.std(ddof=1) if len(x) > 1 else 0.0
    return {"sum_r": round(float(x.sum()), 3), "sharpe_annual": round(float(x.mean() / sd * math.sqrt(252)), 3)
            if sd > 0 else None, "max_drawdown_r": round(dd, 3)}


def benchmarks(m: np.ndarray, *, lookback: int = 60, target_vol: float | None = None) -> dict:
    """Распределение между стратегиями: веса на день d считаются ТОЛЬКО по дням < d."""
    t, k = m.shape
    if t == 0 or k == 0:
        return {}
    ew = m.mean(axis=1)
    iv = np.zeros(t)
    vm = np.zeros(t)
    port_ew_hist = []
    tv = target_vol
    for d in range(t):
        past = m[max(0, d - lookback):d]
        if len(past) >= 20:
            vol = past.std(axis=0, ddof=1)
            w = np.where(vol > 0, 1 / np.where(vol > 0, vol, 1), 0)
            w = w / w.sum() if w.sum() > 0 else np.full(k, 1 / k)
        else:
            w = np.full(k, 1 / k)
        iv[d] = float(m[d] @ w)
        ph = np.array(port_ew_hist[-lookback:])
        if len(ph) >= 20 and ph.std(ddof=1) > 0:
            tv = tv if tv is not None else float(np.std(port_ew_hist[: max(20, len(port_ew_hist) // 2)], ddof=1))
            scale = min(1.0, tv / ph.std(ddof=1)) if tv and tv > 0 else 1.0
        else:
            scale = 1.0
        vm[d] = ew[d] * scale
        port_ew_hist.append(ew[d])
    return {"equal_weight": _stats(ew), "inverse_volatility": _stats(iv),
            "volatility_managed_cap1": _stats(vm),
            "note": "масштаб Volatility-Managed ограничен сверху 1 — только снижение риска"}


def report(strategies: dict[str, list[dict]], n_eff: float | None = None) -> dict:
    m, names, days = daily_r(strategies)
    c = correlation(m) if len(names) > 1 and len(m) else None
    cov = np.cov(m, rowvar=False).tolist() if len(names) > 1 and len(m) > 1 else None
    hrp_ok = len(names) >= 5 and (n_eff or 0) >= 4
    return {"strategies": names, "days": int(len(days)),
            "correlation": None if c is None else np.round(c, 3).tolist(), "covariance": cov,
            "currency_exposure": currency_exposure(strategies), "concentration": concentration(strategies),
            "benchmarks": benchmarks(m) if len(m) else {},
            "hrp": "применимо" if hrp_ok else f"не применяется: стратегий {len(names)}, N_eff {n_eff} (нужно ≥ 5 и ≥ 4)"}
