"""Correlation Analyst: корреляции, их динамика, общий рыночный фактор, кластеры, концентрация.

Ряды выравниваются по общим ЗАКРЫТЫМ к `as_of` свечам одного таймфрейма. Пары одного актива на разных площадках
(BTCUSDT и XBT/USD) — это один экономический актив (`backtest_engine.independence.assets`), а не диверсификация.
"""
from __future__ import annotations

import numpy as np

from backtest_engine import independence
from market_intel import pit

WINDOW = 60
CLUSTER_RHO = 0.7


def _aligned(series: dict, as_of_ms: int, max_bars: int | None):
    views = {k: pit.view(s, as_of_ms, max_bars=max_bars) for k, s in series.items()}
    usable = {k: v for k, v in views.items() if len(v) > 2}
    if len(usable) < 2:
        return views, None, None
    common = None
    for v in usable.values():
        t = set(v.open_time.tolist())
        common = t if common is None else common & t
    times = np.array(sorted(common), dtype=np.int64)
    rets = {}
    for k, v in usable.items():
        idx = np.searchsorted(v.open_time, times)
        rets[k] = pit.log_returns(v.close[idx])
    return views, times, rets


def _corr(m: np.ndarray) -> np.ndarray:
    with np.errstate(invalid="ignore", divide="ignore"):
        return np.corrcoef(m)


def _clusters(names: list[str], c: np.ndarray, rho: float) -> list[list[str]]:
    parent = list(range(len(names)))

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i
    for i in range(len(names)):
        for j in range(i + 1, len(names)):
            if np.isfinite(c[i, j]) and c[i, j] >= rho:
                parent[find(i)] = find(j)
    groups: dict[int, list[str]] = {}
    for i, n in enumerate(names):
        groups.setdefault(find(i), []).append(n)
    return sorted((sorted(g) for g in groups.values()), key=lambda g: (-len(g), g))


def analyze(series: dict, as_of_ms: int, *, window: int = WINDOW, max_bars: int | None = 5000) -> dict:
    views, times, rets = _aligned(series, as_of_ms, max_bars)
    base = {"module": "correlation", "as_of_ms": int(as_of_ms),
            "provenance": {k: v.provenance for k, v in views.items()},
            "data_status": {k: v.status for k, v in views.items()}}
    if rets is None or len(times) < 2 * window + 1:
        return {**base, "status": "insufficient_data", "min_common_bars": 2 * window + 1,
                "common_bars": 0 if times is None else int(len(times))}
    names = sorted(rets)
    m_now = np.vstack([rets[k][-window:] for k in names])
    m_prev = np.vstack([rets[k][-2 * window:-window] for k in names])
    c_now, c_prev = _corr(m_now), _corr(m_prev)
    iu = np.triu_indices(len(names), 1)
    avg_now = float(np.nanmean(c_now[iu])) if len(iu[0]) else None
    avg_prev = float(np.nanmean(c_prev[iu])) if len(iu[0]) else None
    ev = np.linalg.eigvalsh(np.nan_to_num(c_now))
    factor_share = float(ev[-1] / np.sum(ev)) if np.sum(ev) > 0 else None
    qv = {}
    for k in names:
        v = views[k]
        q = np.array(v.quote_volume[-window:], dtype=float)
        miss = ~np.isfinite(q)
        q[miss] = v.volume[-window:][miss] * v.close[-window:][miss]
        qv[k] = float(np.nansum(q))
    tot = sum(qv.values())
    hhi = float(sum((x / tot) ** 2 for x in qv.values())) if tot > 0 else None
    same_asset = []
    for i in range(len(names)):
        for j in range(i + 1, len(names)):
            if independence.assets(names[i]) & independence.assets(names[j]):
                same_asset.append([names[i], names[j]])
    changes = []
    for a, b in zip(*iu):
        d = c_now[a, b] - c_prev[a, b]
        if np.isfinite(d):
            changes.append({"pair": [names[a], names[b]], "now": float(c_now[a, b]), "prev": float(c_prev[a, b]),
                            "change": float(d)})
    changes.sort(key=lambda x: -abs(x["change"]))
    return {
        **base, "status": "ok", "window": window, "symbols": names, "common_bars": int(len(times)),
        "matrix": [[None if not np.isfinite(x) else float(x) for x in row] for row in c_now],
        "avg_corr": avg_now, "avg_corr_prev": avg_prev,
        "market_factor_share": factor_share,
        "clusters": _clusters(names, c_now, CLUSTER_RHO),
        "turnover_concentration_hhi": hhi,
        "largest_changes": changes[:5],
        "same_economic_asset": same_asset,
    }
