"""Автоматическое формирование ОГРАНИЧЕННОГО числа обоснованных гипотез (Strategy Lab, методология lf1).

Не перебор «всего подряд»: гипотеза берётся только из каталога шаблонов, у каждого шаблона записано
экономическое обоснование, заранее заданная сетка параметров (не больше MAX_GRID конфигураций) и критерии.
За один запуск — не больше MAX_NEW_PER_RUN новых гипотез; шаблон, уже зарегистрированный в реестре (та же
стратегия и версия), повторно не исследуется. Бюджет вычислений записывается до запуска и проверяется после.

Эталоны: пассивное удержание (как в lf1) и «без сделок» (деньги: доходность 0, просадка 0). Неудачные результаты
остаются в реестре навсегда. Ничего здесь не является прогнозом или рекомендацией.
"""
from __future__ import annotations

import time
from dataclasses import dataclass

import numpy as np

from strategy_lab.lowfreq import VERSION, Family, _rv, run_lowfreq_study

MAX_NEW_PER_RUN = 3
MAX_GRID = 4                               # конфигураций (параметры × частота ребаланса) на гипотезу
BUDGET_S_PER_CONFIG = 5.0                  # оценка времени на одну конфигурацию (in-sample + OOS + стресс)


def weights_vol_target(p, *, target: float, lookback: int = 30, anchor: str = "BTCUSDT", **_) -> np.ndarray:
    """Целевая волатильность: доля якоря (BTC) = min(1, цель / реализованная волатильность за lookback дней);
    остаток — деньги. Решение по закрытию t (волатильность до t включительно)."""
    j = p.symbols.index(anchor) if anchor in p.symbols else 0
    c = p.close[:, j:j + 1]
    rv = _rv(c, lookback).ravel()                   # _rv уже годовая (×√365) — повторно не умножать
    w = np.zeros_like(p.close)
    with np.errstate(divide="ignore", invalid="ignore"):
        w[:, j] = np.where(np.isfinite(rv) & (rv > 0), np.minimum(1.0, target / rv), 0.0)
    return w


def weights_inverse_vol(p, *, lookback: int = 60, **_) -> np.ndarray:
    """Обратная волатильность (risk parity без корреляций): доли ∝ 1/σ по доступным инструментам."""
    rv = np.column_stack([_rv(p.close[:, k:k + 1], lookback).ravel() for k in range(p.close.shape[1])])
    inv = np.where(np.isfinite(rv) & (rv > 0), 1.0 / rv, 0.0)
    s = inv.sum(axis=1, keepdims=True)
    return np.divide(inv, s, out=np.zeros_like(inv), where=s > 0)


def weights_risk_onoff(p, *, lookback: int, vol_pct: float = 0.5, anchor: str = "BTCUSDT", **_) -> np.ndarray:
    """Risk-on / risk-off: «включено», когда доходность якоря за lookback > 0 и его 30-дневная волатильность не
    выше заданного процентиля своей истории за предыдущий год (без заглядывания вперёд); иначе деньги."""
    j = p.symbols.index(anchor) if anchor in p.symbols else 0
    c = p.close[:, j]
    r = np.full_like(c, np.nan)
    r[lookback:] = c[lookback:] / c[:-lookback] - 1
    rv = _rv(p.close[:, j:j + 1], 30).ravel()
    thr = np.full_like(rv, np.nan)
    for t in range(365, len(rv)):
        thr[t] = np.nanquantile(rv[t - 365:t], vol_pct)
    on = (r > 0) & np.isfinite(thr) & (rv <= thr)
    avail = ~np.isnan(p.close)
    n = avail.sum(axis=1).clip(min=1)
    return (avail * on[:, None]) / n[:, None]


@dataclass(frozen=True)
class Template:
    family: Family
    rationale: str
    criteria: str = "lf1: Sharpe после издержек ≥ 0,5, выше эталона удержания, плюс при удвоенных издержках"


CATALOG = (
    # r2: первая редакция (lf_vol_target) дважды переводила волатильность в годовую — доля BTC была ~в 19 раз
    # меньше задуманной. Её результат сохранён в реестре как есть; исправленная редакция — отдельная гипотеза.
    Template(Family("lf_vol_target_r2", "Volatility Targeting (BTC, целевая волатильность)", weights_vol_target,
                    tuple({"target": t} for t in (0.4, 0.6)), "core", (7, 28)),
             "Волатильность крипты кластеризуется; снижение доли в периоды высокой волатильности может уменьшить "
             "просадки при сопоставимой доходности (вопрос — перекрывает ли это издержки ребаланса)."),
    Template(Family("lf_inverse_vol", "Inverse Volatility (BTC/ETH/SOL)", weights_inverse_vol,
                    tuple({"lookback": l} for l in (30, 90)), "core", (28,)),
             "Диверсификация по риску вместо равных долей: проверка, даёт ли она лучшее соотношение доходности "
             "и просадки, чем равные доли, после издержек."),
    Template(Family("lf_risk_onoff", "Risk-on / Risk-off (тренд + спокойная волатильность BTC)", weights_risk_onoff,
                    tuple({"lookback": l, "vol_pct": q} for l in (28, 84) for q in (0.5,)), "core", (7,)),
             "Рисковые активы исторически хуже ведут себя при падающем тренде и высокой волатильности; выход в "
             "деньги в такие периоды может снизить просадку."),
)


def grid_size(f: Family) -> int:
    return len(f.grid) * len(f.rebalance_days)


def select(registry, catalog=CATALOG, *, cap: int = MAX_NEW_PER_RUN) -> tuple[list, list]:
    """Шаблоны, ещё не исследованные в этой версии (по реестру), не больше cap. → (выбранные, пропущенные)."""
    done = {(h.get("strategy"), str(h.get("strategy_version"))) for h in registry.hypotheses()}
    chosen, skipped = [], []
    for t in catalog:
        if grid_size(t.family) > MAX_GRID:
            skipped.append({"family": t.family.name, "reason": f"сетка {grid_size(t.family)} > {MAX_GRID}"})
        elif (t.family.name, VERSION) in done:
            skipped.append({"family": t.family.name, "reason": "уже исследован в этой версии — не повторяется"})
        elif len(chosen) >= cap:
            skipped.append({"family": t.family.name, "reason": f"лимит {cap} новых гипотез за запуск"})
        else:
            chosen.append(t)
    return chosen, skipped


def run(panel, cfg, *, venue, registry, data_source: str, catalog=CATALOG, cap: int = MAX_NEW_PER_RUN,
        clock=time.time) -> dict:
    """Предрегистрация (шаблоны, обоснования, сетки, критерии, бюджет) → lf1-исследование выбранных → отчёт."""
    chosen, skipped = select(registry, catalog, cap=cap)
    plan = {"max_new_per_run": cap, "max_grid": MAX_GRID,
            "budget_s": round(sum(grid_size(t.family) for t in chosen) * BUDGET_S_PER_CONFIG, 1),
            "templates": [{"family": t.family.name, "title": t.family.title, "rationale": t.rationale,
                           "grid": list(t.family.grid), "rebalance_days": list(t.family.rebalance_days),
                           "criteria": t.criteria} for t in chosen],
            "skipped": skipped}
    if not chosen:
        return {"status": "nothing_new", "plan": plan,
                "note": "все шаблоны каталога уже исследованы — новых гипотез без нового обоснования нет"}
    t0 = clock()
    rep = run_lowfreq_study(panel, cfg, venue=venue, registry=registry, data_source=data_source,
                            title="Auto-hypotheses lf1: " + ", ".join(t.family.name for t in chosen),
                            families=tuple(t.family for t in chosen))
    elapsed = round(clock() - t0, 1)
    rep["auto_plan"] = plan
    rep["budget"] = {"planned_s": plan["budget_s"], "elapsed_s": elapsed, "within": elapsed <= plan["budget_s"]}
    rep["benchmark_no_trade"] = {"title": "Без сделок (деньги)", "total_return": 0.0, "max_drawdown": 0.0,
                                 "sharpe": 0.0, "fees_usd": 0.0}
    return rep
