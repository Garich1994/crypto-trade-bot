"""Скептик для портфельного бэктеста (расширение Strategy Skeptic, Phase 05 §11).

Детерминированные правила, без платных моделей ИИ. Скептик может ОТКЛОНИТЬ результат или ПОНИЗИТЬ уверенность.
Разрешение на торговлю он не выдаёт никогда: `trading_permission` всегда "none", высшая оценка — «умеренная
уверенность в описании прошлого», а не «стратегия работает».

Флаги (код → что проверяется):
- SYNTHETIC_DATA — данные синтетические/сценарные: о реальном рынке результат ничего не говорит;
- NOT_INDEPENDENT / OOS_REUSE — режим не подтверждающий или период уже использовался;
- SMALL_SAMPLE — мало сделок (< 30 — высокая, < 100 — средняя) или период < 1 года;
- NO_EDGE_AFTER_COSTS — после всех издержек результат ≤ 0;
- CI_INCLUDES_ZERO — 95 %-интервал средней дневной доходности содержит 0;
- SINGLE_COIN — > 60 % прибыли от одной монеты или без лучшей монеты результат ≤ 0;
- SINGLE_REGIME — вся прибыль в одном режиме рынка, в остальных убыток;
- FEW_BIG_TRADES — 5 лучших сделок дают > 50 % валовой прибыли и без них результат ≤ 0;
- CORRELATION — средняя корреляция дневных доходностей торгуемых монет > 0.7 (диверсификация мнимая);
- UNREALISTIC_EXECUTION — заметная доля частичных исполнений, исполнения без данных об объёме, «пыль»;
- FEE_SENSITIVITY — при комиссии ×2 результат становится ≤ 0;
- LIQUIDITY — при ликвидности ×0.25 результат меняет знак или много отказов по ликвидности;
- LATENCY_SENSITIVITY — задержка на 1 бар меняет знак результата;
- STRESS_COMBINED — при одновременном ухудшении всех условий результат ≤ 0;
- OVERFITTING — лучшие параметры заметно лучше медианы соседей (Sharpe +0.5 и больше) или IS ≫ OOS;
- PARAM_INSTABILITY — меньше половины соседних параметров прибыльны;
- EXECUTION_RECONCILIATION — сверка учёта не прошла (капитал ≠ Σ сделок, комиссии, Sharpe/просадка) → отклонение;
- COMMON_FACTOR_OVERLAP — подтверждающий период уже использовался для ДРУГИХ активов (общий рыночный фактор);
- WF_INSTABILITY — walk-forward: меньше половины окон проверки прибыльны или Sharpe вне выборки ≤ 0;
- VALIDATION_NOT_RUN — walk-forward/purged k-fold не выполнены (мало данных или выключены) — так и пишется;
- WRONG_CONCLUSION — утверждение не следует из данных (например, «лучше B&H» при интервале, содержащем 0,
  «стратегия плохая» только из-за меньшей доходности при меньшем риске, «подтверждено» без подтверждающего режима).
"""
from __future__ import annotations

import numpy as np

from backtest_engine import metrics as mx

SEV = {"high": 3, "medium": 2, "low": 1}


def _flag(code: str, severity: str, detail: str) -> dict:
    return {"code": code, "severity": severity, "detail": detail}


def _symbol_returns_corr(series, symbols) -> float | None:
    rets = []
    for s in series:
        if s.symbol in symbols and len(s) > 30:
            day = s.open_time // 86_400_000
            last = np.r_[np.nonzero(np.diff(day))[0], len(day) - 1]
            c = s.close[last]
            rets.append((day[last][1:], np.diff(np.log(c))))
    if len(rets) < 2:
        return None
    cs = []
    for i in range(len(rets)):
        for j in range(i + 1, len(rets)):
            common, a, b = np.intersect1d(rets[i][0], rets[j][0], return_indices=True)
            if len(common) > 20:
                x, y = rets[i][1][a], rets[j][1][b]
                if x.std() > 0 and y.std() > 0:
                    cs.append(np.corrcoef(x, y)[0, 1])
    return float(np.mean(cs)) if cs else None


def review(result: dict, metrics: dict, *, mode: str, usage: dict | None = None, benchmarks: dict | None = None,
           stress: dict | None = None, sensitivity: dict | None = None, regimes: dict | None = None,
           in_sample: dict | None = None, series=None, claims: list[str] | None = None,
           validation: dict | None = None, reconciliation: dict | None = None) -> dict:
    flags: list[dict] = []
    if reconciliation is not None and not reconciliation.get("ok", True):
        bad = [c["check"] for c in reconciliation.get("checks", []) if not c["ok"]]
        flags.append(_flag("EXECUTION_RECONCILIATION", "high", f"сверка учёта не прошла: {', '.join(bad)}"))
    indep = (usage or {}).get("independence") or {}
    if mode == "confirmatory" and indep.get("common_factor_overlap"):
        flags.append(_flag("COMMON_FACTOR_OVERLAP", "low", f"период использовался для других активов "
                                                           f"({indep.get('other_asset_overlaps')} записей): общий "
                                                           "рыночный фактор, независимость неполная"))
    if validation:
        wf = validation.get("walk_forward") or {}
        statuses = {k: (validation.get(k) or {}).get("status") for k in ("walk_forward", "purged_kfold")}
        miss = [k for k, v in statuses.items() if v != "RUN"]
        if miss:
            flags.append(_flag("VALIDATION_NOT_RUN", "low", ", ".join(f"{k}: {statuses[k]}" for k in miss)))
        if wf.get("status") == "RUN":
            oos_sh = (wf.get("oos") or {}).get("sharpe")
            share = wf.get("share_positive_folds") or 0.0
            if share < 0.5 or (oos_sh is not None and oos_sh <= 0):
                flags.append(_flag("WF_INSTABILITY", "medium", f"прибыльных окон {share:.0%}, "
                                                               f"Sharpe вне выборки {oos_sh}"))
            ism = wf.get("in_sample_sharpe_mean")
            if wf.get("selection") and ism and ism > 0 and oos_sh is not None and oos_sh < 0.5 * ism:
                flags.append(_flag("OVERFITTING", "high", f"walk-forward: Sharpe вне выборки {oos_sh:.2f} < половины "
                                                          f"in-sample {ism:.2f}"))
    trades = result["trades"]
    n = len(trades)
    labels = result.get("labels") or []
    if any(lb != "historical" for lb in labels):
        flags.append(_flag("SYNTHETIC_DATA", "high", "данные синтетические или сценарные — о реальном рынке "
                                                       "результат ничего не говорит"))
    if mode != "confirmatory" or not (usage or {}).get("independent"):
        flags.append(_flag("NOT_INDEPENDENT", "high", f"режим {mode}: результат не является независимой проверкой"))
    if (usage or {}).get("period_reused"):
        flags.append(_flag("OOS_REUSE", "high", f"период пересекается с уже использованными ({usage['overlaps']} "
                                                  "записей журнала)"))
    if n < 30:
        flags.append(_flag("SMALL_SAMPLE", "high", f"{n} сделок < 30"))
    elif n < 100:
        flags.append(_flag("SMALL_SAMPLE", "medium", f"{n} сделок < 100"))
    if metrics.get("days", 0) < 365:
        flags.append(_flag("SMALL_SAMPLE", "medium", f"период {metrics.get('days', 0):.0f} дн. < 1 года"))
    if metrics["net_pnl"] <= 0:
        flags.append(_flag("NO_EDGE_AFTER_COSTS", "high", f"результат после издержек {metrics['net_pnl']:.2f}"))
    ci = (metrics.get("ci") or {}).get("mean_daily")
    if ci and ci[0] <= 0 <= ci[1]:
        flags.append(_flag("CI_INCLUDES_ZERO", "medium", f"95 %-интервал средней дневной доходности {ci}"))
    # концентрация по монетам
    if trades:
        by_sym: dict[str, float] = {}
        for t in trades:
            by_sym[t["symbol"]] = by_sym.get(t["symbol"], 0.0) + t["pnl"]
        pos = {k: v for k, v in by_sym.items() if v > 0}
        total = sum(by_sym.values())
        if pos:
            top, val = max(pos.items(), key=lambda kv: kv[1])
            share = val / sum(pos.values())
            if (len(by_sym) > 1 and share > 0.6) or (total > 0 and total - val <= 0 and len(by_sym) > 1):
                flags.append(_flag("SINGLE_COIN", "high", f"{top}: {share:.0%} прибыли; без неё итог "
                                                           f"{total - val:.2f}"))
        pnl = np.sort(np.array([t["pnl"] for t in trades]))[::-1]
        gp = pnl[pnl > 0].sum()
        top5 = pnl[:5][pnl[:5] > 0].sum()
        if gp > 0 and top5 / gp > 0.5 and pnl.sum() - top5 <= 0:
            flags.append(_flag("FEW_BIG_TRADES", "high", f"5 лучших сделок — {top5 / gp:.0%} валовой прибыли; без "
                                                          f"них итог {pnl.sum() - top5:.2f}"))
    if regimes:
        tr = {k: v for k, v in regimes.items() if k.startswith("trend:") and k != "trend:unknown"}
        pos_r = [k for k, v in tr.items() if v["pnl"] > 0]
        if len(tr) >= 2 and len(pos_r) == 1 and all(v["pnl"] < 0 for k, v in tr.items() if k not in pos_r):
            flags.append(_flag("SINGLE_REGIME", "medium", f"прибыль только в режиме {pos_r[0]}"))
    if series is not None and trades:
        c = _symbol_returns_corr(series, {t["symbol"] for t in trades})
        if c is not None and c > 0.7:
            flags.append(_flag("CORRELATION", "medium", f"средняя корреляция дневных доходностей монет {c:.2f}"))
    cnt = result.get("counters") or {}
    fills = max(1, cnt.get("fills", 0))
    part = cnt.get("partial_entry", 0) + cnt.get("partial_exit", 0)
    if part / fills > 0.2 or cnt.get("unknown_volume_fills", 0) or cnt.get("dust_exits", 0) > 0.05 * fills:
        flags.append(_flag("UNREALISTIC_EXECUTION", "high",
                           f"частичных исполнений {part}/{fills}, без данных об объёме "
                           f"{cnt.get('unknown_volume_fills', 0)}, «пыль» {cnt.get('dust_exits', 0)}"))
    if stress:
        base = metrics["net_pnl"]
        for key, code, sev in (("fees_x2", "FEE_SENSITIVITY", "high"), ("liquidity_x0.25", "LIQUIDITY", "medium"),
                               ("latency_1bar", "LATENCY_SENSITIVITY", "medium"),
                               ("combined", "STRESS_COMBINED", "medium")):
            s = stress.get(key)
            if s and base > 0 and s["net_pnl"] <= 0:
                flags.append(_flag(code, sev, f"{key}: результат {s['net_pnl']:.2f} (база {base:.2f})"))
        liq = (stress.get("liquidity_x0.25") or {}).get("rejections", {})
        if liq.get("LIQUIDITY", 0) > 0.2 * max(1, n):
            flags.append(_flag("LIQUIDITY", "medium", f"отказов по ликвидности: {liq.get('LIQUIDITY')}"))
    if sensitivity:
        if (sensitivity.get("best_vs_median_sharpe") or 0) >= 0.5:
            flags.append(_flag("OVERFITTING", "high", f"лучшие параметры лучше медианы соседей на "
                                                       f"{sensitivity['best_vs_median_sharpe']:.2f} Sharpe"))
        if sensitivity.get("share_profitable") is not None and sensitivity["share_profitable"] < 0.5:
            flags.append(_flag("PARAM_INSTABILITY", "medium", f"прибыльны {sensitivity['share_profitable']:.0%} "
                                                               "соседних вариантов"))
    if in_sample and in_sample.get("sharpe") and metrics.get("sharpe") is not None:
        if metrics["sharpe"] < 0.5 * in_sample["sharpe"]:
            flags.append(_flag("OVERFITTING", "high", f"Sharpe вне выборки {metrics['sharpe']:.2f} < половины "
                                                       f"in-sample {in_sample['sharpe']:.2f}"))
    flags += check_claims(claims or [], metrics=metrics, benchmarks=benchmarks, mode=mode, usage=usage)
    worst = max((SEV[f["severity"]] for f in flags), default=0)
    critical = {"NO_EDGE_AFTER_COSTS", "UNREALISTIC_EXECUTION", "WRONG_CONCLUSION", "FEE_SENSITIVITY", "OVERFITTING",
                "EXECUTION_RECONCILIATION"}
    if any(f["code"] in critical and f["severity"] == "high" for f in flags):
        verdict = "rejected"
    elif worst >= 2:
        verdict = "low_confidence"
    else:
        verdict = "moderate_confidence"
    return {"verdict": verdict, "flags": flags, "trading_permission": "none",
            "note": "Скептик описывает надёжность вывода о ПРОШЛОМ. Разрешения на торговлю не выдаются; "
                    "даже «умеренная уверенность» не означает прибыльности в будущем."}


CLAIMS = ("profitable", "beats_buy_and_hold", "beats_risk_matched", "worse_than_bh_so_bad", "confirmed")


def check_claims(claims: list[str], *, metrics: dict, benchmarks: dict | None, mode: str, usage: dict | None) -> list[dict]:
    out = []
    ci = (metrics.get("ci") or {}).get("mean_daily")
    tbl = (benchmarks or {}).get("table") or {}
    s, bh = tbl.get("strategy") or {}, tbl.get("buy_and_hold") or {}
    for c in claims:
        if c not in CLAIMS:
            out.append(_flag("WRONG_CONCLUSION", "medium", f"неизвестное утверждение «{c}» — не проверяется"))
        elif c == "profitable" and (metrics["net_pnl"] <= 0 or (ci and ci[0] <= 0)):
            out.append(_flag("WRONG_CONCLUSION", "high", "«прибыльна»: результат ≤ 0 или интервал содержит 0"))
        elif c in ("beats_buy_and_hold", "beats_risk_matched"):
            key = "buy_and_hold" if c == "beats_buy_and_hold" else "exposure_matched"
            b = tbl.get(key) or {}
            if not b or (s.get("total_return") or 0) <= (b.get("total_return") or 0) or (ci and ci[0] <= 0):
                out.append(_flag("WRONG_CONCLUSION", "high", f"«лучше {key}»: не подтверждается (доходность не выше "
                                                              "или интервал содержит 0)"))
        elif c == "worse_than_bh_so_bad" and s and bh and (s.get("max_drawdown") or 0) < (bh.get("max_drawdown") or 0):
            out.append(_flag("WRONG_CONCLUSION", "high", "«хуже B&H — значит плохая»: риск стратегии ниже, сравнивать "
                                                          "нужно с пассивным портфелем сопоставимого риска"))
        elif c == "confirmed" and not (mode == "confirmatory" and (usage or {}).get("independent")):
            out.append(_flag("WRONG_CONCLUSION", "high", "«подтверждено»: прогон не подтверждающий или период "
                                                          "уже использовался"))
    return out


__all__ = ["review", "check_claims", "CLAIMS", "mx"]
