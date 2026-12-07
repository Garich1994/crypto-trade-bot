"""Independent Strategy Skeptic (Phase 04.1 §7) — математические проверки результата гипотезы, без LLM.

Скептик получает итог проверки и ищет причины НЕ доверять ему. Каждая проверка — формальное правило с
порогом, заданным заранее; результат — список флагов {code, severity, detail}:
- severity «block» — гипотеза не может получить вердикт confirmed_oos (понижается до not_confirmed);
- severity «warn»  — ограничение, которое показывается рядом с результатом.

Скептик не повышает вердикт и не даёт права торговли. Его «пройдено» означает только «формальных причин
не доверять результату на этих данных не найдено».
"""
from __future__ import annotations

import numpy as np

from strategy_lab import stats as st

#: Пороги (заданы до просмотра результатов Phase 04.1; изменение — новая версия скептика).
VERSION = "1.0.0"
MAX_DD_WARN_R, MAX_DD_BLOCK_R = 10.0, 20.0
DEGRADATION_WARN = 0.5            # OOS-ожидание меньше половины in-sample
TOP_TRADES_SHARE = 0.05           # 5 % лучших сделок
GRID_POSITIVE_MIN = 0.5           # доля конфигураций перебора с положительным ожиданием
N_EFF_WARN = 0.5                  # эффективное число монет < половины фактического


def _flag(code: str, severity: str, detail: str) -> dict:
    return {"code": code, "severity": severity, "detail": detail}


def review(*, oos: dict, in_sample: dict | None, trades: list, per_symbol: dict, regimes: dict | None,
           grid_metrics: list[dict], benchmark: dict | None, pooled: dict | None, reuse: list[dict],
           alpha: float = 0.05, p_global: float | None = None) -> dict:
    flags: list[dict] = []
    n = int(oos.get("trades") or 0)
    rs = np.array([t.r_net for t in trades], float)

    # 1. Недостаточная выборка
    if n < st.MIN_TRADES:
        flags.append(_flag("insufficient_sample", "block", f"{n} сделок OOS < {st.MIN_TRADES}"))
    elif n < st.GOOD_TRADES:
        flags.append(_flag("limited_sample", "warn", f"{n} сделок OOS < {st.GOOD_TRADES}"))

    # 2. Отрицательное ожидание
    e = oos.get("expectancy_r")
    if e is not None and e <= 0:
        flags.append(_flag("negative_expectancy", "block", f"средний чистый R OOS = {e:+.3f}"))

    # 3. Чрезмерная просадка
    dd = float(oos.get("max_drawdown_r") or 0.0)
    if dd >= MAX_DD_BLOCK_R:
        flags.append(_flag("excessive_drawdown", "block", f"макс. просадка {dd:.1f} R ≥ {MAX_DD_BLOCK_R:.0f} R"))
    elif dd >= MAX_DD_WARN_R:
        flags.append(_flag("large_drawdown", "warn", f"макс. просадка {dd:.1f} R ≥ {MAX_DD_WARN_R:.0f} R"))

    # 4. Переоптимизация: деградация IS → OOS
    ie = (in_sample or {}).get("expectancy_r")
    if ie is not None and e is not None and ie > 0:
        if e < 0:
            flags.append(_flag("overfit_sign_flip", "block", f"in-sample {ie:+.3f} R → OOS {e:+.3f} R"))
        elif e < DEGRADATION_WARN * ie:
            flags.append(_flag("overfit_degradation", "warn", f"OOS {e:+.3f} R < половины in-sample {ie:+.3f} R"))

    # 5. Зависимость от одной сделки / горстки сделок
    if n >= 2 and rs.sum() > 0:
        if rs.sum() - rs.max() <= 0:
            flags.append(_flag("single_trade_dependence", "block", "без лучшей сделки суммарный R ≤ 0"))
        k = max(1, int(np.ceil(TOP_TRADES_SHARE * n)))
        top = np.sort(rs)[-k:].sum()
        if top >= rs.sum():
            flags.append(_flag("top_trades_dependence", "warn",
                               f"{k} лучших сделок ({TOP_TRADES_SHARE:.0%}) дают ≥ 100 % суммарного R"))

    # 6. Зависимость от одной монеты
    syms = {s: v for s, v in (per_symbol or {}).items() if v.get("trades")}
    if len(syms) >= 2 and n >= 2 and rs.sum() > 0:
        by_sum = {s: float(rs[[t.symbol == s for t in trades]].sum()) for s in syms}
        best = max(by_sum, key=by_sum.get)
        rest = [t.r_net for t in trades if t.symbol != best]
        if not rest or float(np.mean(rest)) <= 0:
            flags.append(_flag("single_coin_dependence", "block", f"без {best} средний R ≤ 0"))
    elif len(syms) == 1:
        flags.append(_flag("single_coin", "warn", "результат по одной монете"))

    # 7. Зависимость от одного режима рынка
    if regimes and e is not None and e > 0:
        trend = {k: v for k, v in regimes.items() if k in ("up", "down", "flat") and v["trades"] >= 10}
        pos = [k for k, v in trend.items() if v["expectancy_r"] > 0]
        if len(trend) >= 2 and len(pos) == 1:
            flags.append(_flag("single_regime_dependence", "warn",
                               f"положительный результат только в режиме «{pos[0]}»"))

    # 8. Нестабильность параметров
    vals = [m.get("expectancy_r") for m in grid_metrics if m.get("trades", 0) >= st.MIN_TRADES
            and m.get("expectancy_r") is not None]
    if len(vals) >= 3 and ie is not None and ie > 0:
        share = float(np.mean([v > 0 for v in vals]))
        if share < GRID_POSITIVE_MIN:
            flags.append(_flag("parameter_instability", "warn",
                               f"положительное ожидание лишь у {share:.0%} конфигураций перебора — "
                               "выбран изолированный максимум"))

    # 9. Нет преимущества над эталонами
    if benchmark and benchmark.get("symbols"):
        ms, mb = benchmark.get("mean_strategy_pct"), benchmark.get("mean_buy_hold_x_exposure_pct")
        if ms is not None and ms <= 0:
            flags.append(_flag("no_edge_vs_cash", "block", f"средняя доходность {ms:+.2f} % ≤ «без торговли» (0 %)"))
        elif ms is not None and mb is not None and ms <= mb:
            flags.append(_flag("no_edge_vs_buy_hold", "warn",
                               f"доходность {ms:+.2f} % ≤ B&H×экспозиция {mb:+.2f} %"))

    # 10. Корреляция инструментов
    if pooled and pooled.get("n_eff") is not None and len(syms) >= 2:
        if pooled["n_eff"] < N_EFF_WARN * len(syms):
            flags.append(_flag("correlated_instruments", "warn",
                               f"эффективно независимых монет ≈ {pooled['n_eff']:.1f} из {len(syms)} "
                               f"(ρ̄ = {pooled.get('mean_pair_corr') or 0:.2f})"))

    # 11. Повторное использование отложенных данных
    if reuse:
        studies = sorted({r.get("study_id") or r.get("note") or "?" for r in reuse})
        flags.append(_flag("oos_reused", "block",
                           f"отложенный период уже использовался ({len(reuse)} записей журнала: "
                           f"{', '.join(map(str, studies[:3]))}) — проверка не независимая"))

    # 12. Неверная интерпретация
    if p_global is not None and p_global >= alpha and e is not None and e > 0:
        flags.append(_flag("not_significant_globally", "block",
                           f"p с поправкой на все проверки лаборатории = {p_global:.3f} ≥ {alpha}"))
    if pooled and pooled.get("ci_expectancy") and pooled["ci_expectancy"][0] <= 0 and e is not None and e > 0:
        flags.append(_flag("pooled_ci_includes_zero", "block",
                           "с учётом корреляции монет (календарные блоки) интервал среднего R включает 0"))

    blocks = [f for f in flags if f["severity"] == "block"]
    return {"version": VERSION, "passed": not blocks, "blocking": len(blocks), "warnings": len(flags) - len(blocks),
            "flags": flags,
            "note": "«Пройдено» = формальных причин не доверять результату не найдено. Не рекомендация и не "
                    "право торговли."}
