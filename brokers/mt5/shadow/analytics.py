"""Аналитика виртуальных результатов — строго по одному контуру и одной версии модели за раз (replay и shadow,
p2-shadow-1 и p2-shadow-2 не смешиваются).

* срезы: таймфрейм × вариант; семейство × вариант; инструмент (для опорного варианта fixed_rr2);
* деньги: net R и net USD при риске $25 на сделку (потолок эксперимента Risk Engine v2);
* варианты одной сделки (R:R, сопровождение) НЕ независимы: эффективное число наблюдений — число кластеров
  «семейство, условие, инструмент, бар условия» (`effective_n`) и, строже, число пар «инструмент, сутки входа»
  (`effective_n_symbol_day`: условия разных семейств по одному инструменту в один день тоже зависимы); интервал
  ожидания — по средним кластеров; сравнение вариантов — парное по кластерам, где оба варианта открыли сделку.
"""
from __future__ import annotations

from collections import defaultdict

import numpy as np

from brokers.mt5.shadow import CONTOURS
from strategy_lab import stats as st

RISK_USD = 25.0
REF_VARIANT = "fixed_rr2"
PAIRS = (("fixed_rr2", "fixed_rr3"), ("fixed_rr2", "be1r_rr2"), ("fixed_rr3", "be1r_rr3"),
         ("fixed_rr3", "ladder_rr3"), ("fixed_rr3", "atr_trail"), ("fixed_rr2", "fixed_rr1"),
         ("fixed_rr2", "time_exit"), ("atr_trail", "reversal"), ("fixed_rr3", "reversal"),
         ("atr_trail", "vol_regime"))
TF_ORDER = ("15m", "30m", "1h", "4h", "1d")


def _nboot(n: int) -> int:
    """Память блочного бутстрепа ~ n·n_boot: при больших выборках повторов меньше (не меньше 100)."""
    return int(min(1000, max(100, 10_000_000 // max(n, 1))))


def _round(x, k=4):
    return round(x, k) if isinstance(x, float) else x


def block(trades: list[dict], *, ci: bool = True, seed: int = 19) -> dict:
    rs = np.array([t["r"] for t in trades], float)
    s = st.summarize(rs, seed=seed, n_boot=_nboot(len(rs)) if ci and len(rs) >= 2 else 0)
    mfe = [t["mfe_r"] for t in trades if t.get("mfe_r") is not None]
    mae = [t["mae_r"] for t in trades if t.get("mae_r") is not None]
    cost = [t["cost_r"] for t in trades if t.get("cost_r") is not None]
    pf = s["profit_factor"]
    n_cl = len({t.get("cluster") for t in trades})
    return {"trades": len(rs), "effective_n": n_cl, "sample_effective": st.sample_flag(n_cl),
            "wins": int((rs > 0).sum()), "losses": int((rs <= 0).sum()),
            "win_rate": _round(s["win_rate"]), "net_r": round(float(rs.sum()), 3),
            "net_usd_at_25": round(float(rs.sum()) * RISK_USD, 2), "profit_factor": _round(pf, 3),
            "expectancy_r": _round(s["expectancy_r"]),
            "ci_expectancy": [round(x, 4) for x in s["ci_expectancy"]] if s.get("ci_expectancy") else None,
            "max_drawdown_r": _round(s["max_drawdown_r"], 3),
            "mean_mfe_r": round(float(np.mean(mfe)), 3) if mfe else None,
            "mean_mae_r": round(float(np.mean(mae)), 3) if mae else None,
            "mean_cost_r": round(float(np.mean(cost)), 4) if cost else None, "sample": s["sample"]}


def effective(trades: list[dict]) -> dict:
    cl: dict[str, list[float]] = defaultdict(list)
    for t in trades:
        cl[t["cluster"]].append(t["r"])
    means = np.array([np.mean(v) for v in cl.values()], float)
    s = st.summarize(means, n_boot=_nboot(len(means)) if len(means) >= 2 else 0)
    sym_day = {(t["symbol"], int(t["entry_t"]) // 86400) for t in trades}
    return {"trades": len(trades), "effective_n": len(cl), "effective_n_symbol_day": len(sym_day),
            "sample": st.sample_flag(len(cl)),
            "variants_per_cluster": round(len(trades) / len(cl), 2) if cl else None,
            "cluster_expectancy_r": _round(s["expectancy_r"]),
            "cluster_ci": [round(x, 4) for x in s["ci_expectancy"]] if s.get("ci_expectancy") else None}


def paired(trades: list[dict], a: str, b: str) -> dict:
    """Разница вариантов b − a в R по кластерам, где сделку открыли оба (одно и то же условие)."""
    ra: dict[str, list[float]] = defaultdict(list)
    rb: dict[str, list[float]] = defaultdict(list)
    for t in trades:
        if t["policy"] == a:
            ra[t["cluster"]].append(t["r"])
        elif t["policy"] == b:
            rb[t["cluster"]].append(t["r"])
    common = sorted(set(ra) & set(rb))
    diff = np.array([np.mean(rb[c]) - np.mean(ra[c]) for c in common], float)
    s = st.summarize(diff, n_boot=_nboot(len(diff)) if len(diff) >= 2 else 0)
    return {"a": a, "b": b, "paired_clusters": len(common), "sample": st.sample_flag(len(common)),
            "mean_diff_r": _round(s["expectancy_r"]),
            "ci_diff": [round(x, 4) for x in s["ci_expectancy"]] if s.get("ci_expectancy") else None}


def report(trades: list[dict], contour: str, *, version: str | None = None) -> dict:
    """Отчёт по одному контуру и одной версии модели. version=None — в сделках должна быть ровно одна версия
    (или ни одной пометки версии — старые вызовы без журнала)."""
    if contour not in CONTOURS:
        raise ValueError(contour)
    bad = {t["contour"] for t in trades} - {contour}
    if bad:
        raise ValueError(f"смешение контуров запрещено: {sorted(bad)}")
    if version is not None:
        trades = [t for t in trades if t.get("version") == version]
    vers = {t.get("version") for t in trades if t.get("version") is not None}
    if len(vers) > 1:
        raise ValueError(f"смешение версий модели запрещено: {sorted(vers)} — укажите version")
    version = version or (next(iter(vers)) if vers else None)
    trades = sorted([t for t in trades if t.get("status") == "closed" and t.get("r") is not None],
                    key=lambda t: (t["entry_t"], t["symbol"]))
    out = {"contour": contour, "version": version, "closed_trades": len(trades), "effective": effective(trades),
           "by_tf": {},
           "note": "строки вариантов одной сделки коррелированы; независимость — по effective_n и парным сравнениям"}
    by_tf = defaultdict(list)
    for t in trades:
        by_tf[t["tf"]].append(t)
    for tf in sorted(by_tf, key=lambda x: TF_ORDER.index(x) if x in TF_ORDER else 9):
        ts = by_tf[tf]
        var, fam, sym = defaultdict(list), defaultdict(lambda: defaultdict(list)), defaultdict(list)
        for t in ts:
            var[t["policy"]].append(t)
            fam[t["family"]][t["policy"]].append(t)
            if t["policy"] == REF_VARIANT:
                sym[t["symbol"]].append(t)
        out["by_tf"][tf] = {"effective": effective(ts), "by_variant": {k: block(v) for k, v in sorted(var.items())},
                            "by_family": {f: {k: block(v) for k, v in sorted(d.items())} for f, d in sorted(fam.items())},
                            f"by_symbol_{REF_VARIANT}": {k: block(v) for k, v in sorted(sym.items())},
                            "paired": [paired(ts, a, b) for a, b in PAIRS]}
    return out
