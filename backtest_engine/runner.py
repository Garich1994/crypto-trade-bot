"""Полный рабочий процесс прогона: протокол → (резервирование) → данные → движок → сверка → метрики → портфель и
бенчмарки → устойчивость (стрессы, Монте-Карло, walk-forward, purged k-fold) → критерии → Скептик → неизменяемая
запись. Каждый шаг порождает реальное событие своей роли (backtest_engine.events).

Подтверждающий режим (Phase 05.1 §6.4): данные передаются НЕ списком, а загрузчиком. Сначала проверяется протокол,
затем период атомарно резервируется (store.reserve) и записывается в журнал периодов, и только потом вызывается
загрузчик. Любой сбой после резервирования (исключение, отмена, kill, выключение питания) оставляет период и
протокол израсходованными; незавершённые резервирования находит store.pending_reservations().

Исследовательский режим тоже записывает увиденный период в журнал (сегмент phase05_research): данные, которые
кто-то уже видел, потом нельзя выдать за независимую проверку.

Итог разделён (report["assessment"]): корректность выполнения, независимость выборки, критерии успеха, стрессы,
walk-forward/purged, вывод Скептика и право на торговлю (всегда «none»). Успешный независимый прогон ≠ успешная
стратегия. Неудачи тоже сохраняются (verdict «failed»/«cancelled»/«refused»): история не переписывается.
"""
from __future__ import annotations

import json
import time
import uuid
from typing import Callable

import numpy as np

from backtest_engine import ENGINE_VERSION, audit as au, benchmarks as bx, criteria as cr, independence as ind, \
    metrics as mx, protocol as px, resources, robustness as rb, skeptic as sk, validation as vd
from backtest_engine.engine import Cancelled, Engine, EngineConfig
from backtest_engine.events import Recorder
from backtest_engine.execution import ExecutionConfig
from backtest_engine.risk import RiskConfig
from backtest_engine.store import ReservationError

DEFAULT_SEED = 7


def _lean(result: dict) -> dict:
    """Результат без поштучных исполнений (они остаются в отчёте счётчиками) — запись не раздувается."""
    out = {k: v for k, v in result.items() if k not in ("fills", "curve")}
    curve = result.get("curve") or []
    stride = max(1, len(curve) // 2000)
    out["curve_sampled"] = curve[::stride] + ([curve[-1]] if curve and (len(curve) - 1) % stride else [])
    out["curve_points"] = len(curve)
    return out


def seeds(seed: int) -> dict:
    """Все случайные процедуры прогона выводятся из одного seed протокола (воспроизводимость)."""
    return {"metrics_ci": seed, "risk_of_ruin": seed + 2, "monte_carlo": seed + 101, "stress_missing_data": seed + 202}


def _conclusion(mode: str, exec_ok: bool, usage: dict, crit: dict, verdict: str) -> str:
    if not exec_ok:
        return "Прогон некорректен (сверка учёта не прошла) — результаты не использовать."
    if mode != "confirmatory" or not usage.get("independent"):
        return f"Режим {mode}: это не независимая проверка; выводы — только гипотезы для будущей проверки."
    if crit.get("status") == "PASSED" and verdict != "rejected":
        return ("Независимая проверка выполнена, все заранее заданные критерии пройдены. Это описание прошлого "
                "периода, а не доказательство будущей прибыльности и не разрешение на торговлю.")
    return f"Независимая проверка выполнена; критерии успеха: {crit.get('status')}; Скептик: {verdict}."


def run_workflow(series, strategies, *, mode: str, owner_user_id: int, store, registry=None,
                 protocol: px.Protocol | None = None, execution: ExecutionConfig | None = None,
                 risk: RiskConfig | None = None, engine_cfg: EngineConfig | None = None, instruments=None,
                 source: str = "", market: str = "spot", robustness: bool = True,
                 strategy_factory: Callable[[dict], list] | None = None, sensitivity_grid: list[dict] | None = None,
                 claims: list[str] | None = None, bus=None, n_boot: int = 500, limits: resources.Limits | None = None,
                 checkpoint_path=None, on_engine: Callable[[Engine], None] | None = None,
                 code_version: str | None = None, seed: int | None = None, validation: dict | None = None,
                 now_ms: int | None = None) -> dict:
    """`series` — список рядов (demo/research) или загрузчик `() -> list[Series]` (обязателен для confirmatory)."""
    ex = execution or ExecutionConfig()
    rk = risk or RiskConfig()
    cfg = engine_cfg or EngineConfig()
    if seed is None:
        seed = protocol.seed if (protocol is not None and mode == "confirmatory") else DEFAULT_SEED
    sd = seeds(seed)
    run_id = "bt_" + uuid.uuid4().hex[:16]
    rec = Recorder(bus, run_id=run_id, owner_user_id=owner_user_id)
    loader = series if callable(series) else None
    pre_syms = sorted(protocol.symbols) if (loader and protocol) else \
        (sorted(s.symbol for s in series) if not loader else [])
    rec.emit("ai_coordinator", "workflow.started", status="running",
             payload={"mode": mode, "symbols": len(pre_syms), "strategies": [s.name for s in strategies]})
    report: dict = {"run_id": run_id, "engine_version": ENGINE_VERSION, "code_hash": px.code_hash(), "mode": mode,
                    "source": source, "market": market, "seed": seed, "seeds": sd}
    st = {"engine": False, "reservation": None}
    usage: dict = {}
    labels: list[str] = []

    def fail(kind: str, err: Exception, partial: dict | None = None) -> dict:
        rec.emit("ai_coordinator", f"workflow.{kind}", status=kind, error={"message": str(err)[:300]})
        consumed = st["engine"] or st["reservation"] is not None
        verdict = kind if consumed else "refused"
        report.update({"status": kind, "verdict": verdict, "error": str(err)[:500], **(partial or {}),
                       "trading_permission": "none", "events": rec.events})
        if st["reservation"]:
            report["reservation_id"] = st["reservation"]
            store.reservation_event(st["reservation"], "failed", {"kind": kind, "error": str(err)[:300]})
        store.record_run(owner_user_id=owner_user_id, mode=mode, labels=labels or ["unknown"], report=report,
                         result_sha="-", protocol_hash=protocol.hash if protocol else None, independent=False,
                         verdict=verdict, code_version=code_version, run_id=run_id)
        return report

    # ----------------------------------------------------------------------------- постановка и данные
    try:
        if mode not in px.MODES:
            raise px.ProtocolError(f"режим должен быть одним из {px.MODES}")
        resources.assert_allowed_here()
        rec.handoff("ai_coordinator", "strategy_researcher", "постановка прогона")
        if mode == "confirmatory":
            if loader is None:
                raise px.ProtocolError("подтверждающий прогон принимает только загрузчик данных: период "
                                       "резервируется ДО доступа к проверочным данным")
            if protocol is None:
                raise px.ProtocolError("подтверждающая проверка без заранее зарегистрированного протокола запрещена")
            actual = {"strategies": [list(x) for x in px.strategies_spec(strategies)], "source": source,
                      "market": market, "symbols": list(protocol.symbols), "tf": protocol.tf,
                      "start_ms": protocol.start_ms, "end_ms": protocol.end_ms, "execution": ex.to_dict(),
                      "risk": rk.to_dict(), "engine": px.engine_spec(cfg),
                      "instruments": px.instruments_spec(instruments, protocol.symbols),
                      "dataset_version": (protocol.data or {}).get("dataset_version"), "code_hash": px.code_hash(),
                      "methodology": px.methodology(n_boot=n_boot, seed=seed, robustness=robustness,
                                                    validation=validation),
                      "seed": seed}
            usage = px.preflight_confirmatory(protocol, store=store, registry=registry, owner_user_id=owner_user_id,
                                              actual=actual, now_ms=now_ms)

            def conflicts():
                again = px.assess_period(registry, store, source=protocol.source, market=protocol.market,
                                         symbols=protocol.symbols, start_ms=protocol.start_ms, end_ms=protocol.end_ms)
                if not (again["technical_independent"] and again["economic_independent"]):
                    return "период занят другим резервированием или журналом (проверка под блокировкой)"
                return None
            st["reservation"] = store.reserve(protocol_hash=protocol.hash, owner_user_id=owner_user_id, run_id=run_id,
                                              source=protocol.source, market=protocol.market,
                                              symbols=list(protocol.symbols), tf=protocol.tf,
                                              start_ms=protocol.start_ms, end_ms=protocol.end_ms, conflicts=conflicts)
            report["reservation_id"] = st["reservation"]
            px.record_confirmatory_usage(registry, source=protocol.source, market=protocol.market,
                                         symbols=list(protocol.symbols), tf=protocol.tf, start_ms=protocol.start_ms,
                                         end_ms=protocol.end_ms, protocol_hash=protocol.hash,
                                         reservation_id=st["reservation"])
            store.reservation_event(st["reservation"], "journal_written")
            rec.emit("strategy_researcher", "protocol.reserved",
                     payload={"protocol": protocol.hash, "reservation": st["reservation"]})
            data = loader()
            labels = sorted({s.label for s in data})
            hashes = px.data_hashes(data)
            store.reservation_event(st["reservation"], "data_opened",
                                    {"hashes": hashes, "dataset_version": px.dataset_version(data)})
            problems = px.verify_loaded(protocol, data)
            if problems:
                raise px.ProtocolError("данные не соответствуют протоколу: " + "; ".join(problems))
            start, end = protocol.start_ms, protocol.end_ms
        else:
            data = loader() if loader else list(series)
            labels = sorted({s.label for s in data})
            hashes = px.data_hashes(data)
            start = min(int(s.open_time[0]) for s in data)
            end = max(int(s.open_time[-1]) + s.step for s in data)
            usage = px.check_mode(mode, labels=labels, registry=registry, store=store, source=source, market=market,
                                  symbols=[s.symbol for s in data], start_ms=start, end_ms=end)
            if mode == "research" and registry is not None and source:
                for s in data:      # увиденный период больше не может быть независимой проверкой
                    registry.record_usage(source=source, market=market, symbol=s.symbol, tf=s.tf,
                                          segment="phase05_research", start_ms=int(s.open_time[0]),
                                          end_ms=int(s.open_time[-1]) + s.step, note=f"run {run_id}")
        symbols = sorted(s.symbol for s in data)
        report.update({"labels": labels, "symbols": symbols, "tf": data[0].tf if data else None,
                       "data": {"hashes": hashes, "dataset_version": px.dataset_version(data)},
                       "protocol_hash": protocol.hash if protocol else None})
        res_info = resources.check(data, len(strategies), limits)
        rec.emit("strategy_researcher", "protocol.registered" if mode == "confirmatory" else "research.defined",
                 payload={"mode": mode, "protocol": protocol.hash if protocol else None,
                          "period_reused": usage["period_reused"], "independent": usage["independent"]})
    except (px.ProtocolError, resources.ResourceError, ReservationError, ValueError) as e:
        return fail("failed", e)
    except BaseException as e:          # KeyboardInterrupt/SystemExit после резервирования — период израсходован
        if st["reservation"]:
            store.reservation_event(st["reservation"], "failed", {"kind": type(e).__name__})
        raise

    # ----------------------------------------------------------------------------- прогон
    rec.handoff("strategy_researcher", "backtesting_engine", "прогон")
    rec.emit("backtesting_engine", "backtest.started", status="running", payload=res_info)
    st["engine"] = True
    t0 = time.time()
    try:
        eng = Engine(data, strategies, instruments=instruments, execution=ex, risk=rk, config=cfg,
                     checkpoint_path=checkpoint_path)
        if on_engine:
            on_engine(eng)
        if checkpoint_path:
            eng.resume()
        result = eng.run()
    except Cancelled as e:
        rec.emit("backtesting_engine", "backtest.cancelled", status="cancelled", payload={"cursor": e.cursor})
        return fail("cancelled", e)
    except Exception as e:  # noqa: BLE001 — сбой фиксируется в истории
        rec.emit("backtesting_engine", "backtest.failed", status="failed", error={"message": str(e)[:300]})
        return fail("failed", e)
    except BaseException as e:
        if st["reservation"]:
            store.reservation_event(st["reservation"], "failed", {"kind": type(e).__name__})
        raise
    rec.emit("backtesting_engine", "backtest.finished",
             payload={"trades": len(result["trades"]), "fills": result["counters"].get("fills", 0),
                      "seconds": round(time.time() - t0, 2), "result_sha": result["result_sha"]})

    # ----------------------------------------------------------------------------- анализ (сбой → тоже в историю)
    try:
        rec.handoff("backtesting_engine", "risk_manager", "сводка ограничений")
        rec.emit("risk_manager", "risk.summary", payload={"rejections": result["risk_rejections"],
                                                           "execution_rejections": result["execution_rejections"],
                                                           "halts": result["halts"]})
        rec.handoff("risk_manager", "quantitative_analyst", "метрики")
        m = mx.compute(result, n_boot=n_boot, seed=sd["metrics_ci"])
        checks = au.reconcile(result, m, fee_rate=ex.fee_rate, close_at_end=cfg.close_at_end)
        rec.emit("quantitative_analyst", "metrics.computed",
                 payload={**{k: m[k] for k in ("net_pnl", "total_return", "max_drawdown", "sharpe", "n_trades")},
                          "reconciled": checks["ok"]})
        rec.handoff("quantitative_analyst", "portfolio_analyst", "портфель и бенчмарки")
        bench = bx.compare(result, data, ex, instruments)
        by_sym: dict[str, float] = {}
        by_strat: dict[str, float] = {}
        for t in result["trades"]:
            by_sym[t["symbol"]] = by_sym.get(t["symbol"], 0.0) + t["pnl"]
            by_strat[t["strategy"]] = by_strat.get(t["strategy"], 0.0) + t["pnl"]
        portfolio = {"pnl_by_symbol": by_sym, "pnl_by_strategy": by_strat, "benchmarks": bench,
                     "open_at_end": result["open_at_end"], "delisted": result["delisted"]}
        rec.emit("portfolio_analyst", "portfolio.analyzed",
                 payload={"symbols_traded": len(by_sym), "strategies": len(by_strat), "exposure": m["exposure"]})

        rob: dict = {}
        variants: list[tuple[dict | None, dict]] = [(None, result)]
        if robustness:
            rec.handoff("portfolio_analyst", "quantitative_analyst", "устойчивость")

            def rerun(ser, e2):
                return Engine(ser, strategies, instruments=instruments, execution=e2, risk=rk, config=cfg,
                              audit=False).run()
            rob["monte_carlo"] = rb.monte_carlo(result, n_paths=min(1000, n_boot * 2), seed=sd["monte_carlo"])
            rob["stress"] = rb.stress(rerun, data, ex, seed=sd["stress_missing_data"])
            rob["regimes"] = rb.regimes(result, data)
            if strategy_factory and sensitivity_grid:
                cache: dict[str, dict] = {}
                for p in sensitivity_grid:
                    key = json.dumps(p, sort_keys=True)
                    cache[key] = Engine(data, strategy_factory(p), instruments=instruments, execution=ex, risk=rk,
                                        config=cfg, audit=False).run()
                    variants.append((p, cache[key]))
                rob["sensitivity"] = rb.sensitivity(lambda p: cache[json.dumps(p, sort_keys=True)], sensitivity_grid)
        valid = vd.run(variants, step_ms=data[0].step, cfg=validation, enabled=robustness)
        if robustness:
            rec.emit("quantitative_analyst", "robustness.completed",
                     payload={"stress": list(rob["stress"]), "sensitivity": "sensitivity" in rob,
                              "walk_forward": valid["walk_forward"]["status"],
                              "purged_kfold": valid["purged_kfold"]["status"]})

        _, deq = mx.daily_equity(result["curve"])
        eqd = np.r_[float(result["initial_capital"]), deq]
        dr = eqd[1:] / eqd[:-1] - 1
        usage["effective_sample"] = ind.effective_sample(dr)
        crit = {"status": "NOT_DEFINED", "detail": "критерии задаются только протоколом подтверждающего прогона"}
        if protocol is not None and mode == "confirmatory":
            ctx = {"metrics": m, "stress": rob.get("stress"), "benchmarks": bench, "monte_carlo": rob.get("monte_carlo"),
                   "validation": valid, "sensitivity": rob.get("sensitivity")}
            crit = cr.evaluate(protocol.success_criteria, ctx, min_trades=protocol.min_trades,
                               min_days=protocol.min_days)

        rec.handoff("quantitative_analyst", "strategy_skeptic", "проверка выводов")
        review = sk.review(result, m, mode=mode, usage=usage, benchmarks=bench, stress=rob.get("stress"),
                           sensitivity=rob.get("sensitivity"), regimes=rob.get("regimes"), series=data,
                           claims=claims, validation=valid, reconciliation=checks)
        rec.emit("strategy_skeptic", "skeptic.reviewed",
                 payload={"verdict": review["verdict"], "flags": [f["code"] for f in review["flags"]],
                          "trading_permission": "none"})
        comb = (rob.get("stress") or {}).get("combined")
        indep = usage.get("independence") or {}
        assessment = {
            "execution": {"status": "finished", "ok": checks["ok"], "checks": checks["checks"],
                          "result_sha": result["result_sha"]},
            "independence": {"confirmatory_independent": bool(mode == "confirmatory" and usage.get("independent")),
                             "technical": indep.get("technical_independent"),
                             "economic": indep.get("economic_independent"),
                             "common_factor_overlap": indep.get("common_factor_overlap"),
                             "statistical": usage["effective_sample"]},
            "criteria": crit,
            "stress": ({"status": "RUN", "combined_net_pnl": comb["net_pnl"], "survives_combined": comb["net_pnl"] > 0}
                       if comb else {"status": "NOT_RUN"}),
            "validation": {"walk_forward": valid["walk_forward"]["status"],
                           "purged_kfold": valid["purged_kfold"]["status"]},
            "skeptic": review["verdict"],
            "trading_permission": "none",
        }
        assessment["conclusion"] = _conclusion(mode, checks["ok"], usage, crit, review["verdict"])
        report.update({"status": "finished", "usage": usage, "result": _lean(result), "metrics": m,
                       "metric_formulas": mx.FORMULAS, "portfolio": portfolio, "robustness": rob, "validation": valid,
                       "skeptic": review, "assessment": assessment,
                       "resources": {**res_info, "seconds": round(time.time() - t0, 2)},
                       "trading_permission": "none"})
        rec.emit("ai_coordinator", "workflow.finished", payload={"verdict": review["verdict"]})
        report["events"] = rec.events
        store.record_run(owner_user_id=owner_user_id, mode=mode, labels=labels, report=report,
                         result_sha=result["result_sha"], protocol_hash=protocol.hash if protocol else None,
                         independent=bool(usage.get("independent")) and checks["ok"], verdict=review["verdict"],
                         code_version=code_version, run_id=run_id)
    except Exception as e:  # noqa: BLE001 — ошибка метрик/отчёта/сохранения: период израсходован, сбой в истории
        rec.emit("quantitative_analyst", "analysis.failed", status="failed", error={"message": str(e)[:300]})
        return fail("failed", e, {"result_sha": result.get("result_sha")})
    except BaseException as e:
        if st["reservation"]:
            store.reservation_event(st["reservation"], "failed", {"kind": type(e).__name__})
        raise
    if st["reservation"]:
        store.reservation_event(st["reservation"], "completed", {"run_id": run_id})
    return report
