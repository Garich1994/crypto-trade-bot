"""Полный рабочий процесс прогона: протокол → движок → риск → метрики → портфель/бенчмарки → устойчивость →
Скептик → неизменяемая запись. Каждый шаг порождает реальное событие своей роли (backtest_engine.events).

Неудачи тоже сохраняются (verdict «failed»/«cancelled»): история не переписывается и не подчищается.
"""
from __future__ import annotations

import time
import uuid
from typing import Callable

from backtest_engine import ENGINE_VERSION, benchmarks as bx, metrics as mx, protocol as px, resources, \
    robustness as rb, skeptic as sk
from backtest_engine.engine import Cancelled, Engine, EngineConfig
from backtest_engine.events import Recorder
from backtest_engine.execution import ExecutionConfig
from backtest_engine.risk import RiskConfig


def _lean(result: dict) -> dict:
    """Результат без поштучных исполнений (они остаются в отчёте счётчиками) — запись не раздувается."""
    out = {k: v for k, v in result.items() if k not in ("fills", "curve")}
    curve = result.get("curve") or []
    stride = max(1, len(curve) // 2000)
    out["curve_sampled"] = curve[::stride] + ([curve[-1]] if curve and (len(curve) - 1) % stride else [])
    out["curve_points"] = len(curve)
    return out


def run_workflow(series, strategies, *, mode: str, owner_user_id: int, store, registry=None,
                 protocol: px.Protocol | None = None, execution: ExecutionConfig | None = None,
                 risk: RiskConfig | None = None, engine_cfg: EngineConfig | None = None, instruments=None,
                 source: str = "", market: str = "spot", robustness: bool = True,
                 strategy_factory: Callable[[dict], list] | None = None, sensitivity_grid: list[dict] | None = None,
                 claims: list[str] | None = None, bus=None, n_boot: int = 500, limits: resources.Limits | None = None,
                 checkpoint_path=None, on_engine: Callable[[Engine], None] | None = None,
                 code_version: str | None = None) -> dict:
    ex = execution or ExecutionConfig()
    rk = risk or RiskConfig()
    run_id = "bt_" + uuid.uuid4().hex[:16]
    rec = Recorder(bus, run_id=run_id, owner_user_id=owner_user_id)
    labels = sorted({s.label for s in series})
    symbols = sorted(s.symbol for s in series)
    t0 = time.time()
    rec.emit("ai_coordinator", "workflow.started", status="running",
             payload={"mode": mode, "symbols": len(symbols), "strategies": [s.name for s in strategies],
                      "labels": labels})
    report: dict = {"run_id": run_id, "engine_version": ENGINE_VERSION, "mode": mode, "labels": labels,
                    "symbols": symbols, "tf": series[0].tf if series else None, "source": source, "market": market}

    started = {"engine": False}

    def fail(kind: str, err: Exception, partial: dict | None = None) -> dict:
        rec.emit("ai_coordinator", f"workflow.{kind}", status=kind, error={"message": str(err)[:300]})
        verdict = kind if started["engine"] else "refused"
        report.update({"status": kind, "verdict": verdict, "error": str(err)[:500], **(partial or {}),
                       "events": rec.events})
        if started["engine"] and mode == "confirmatory" and usage.get("independent"):
            # движок уже видел данные периода — период и протокол считаются израсходованными
            px.record_confirmatory_usage(registry, source=source, market=market, symbols=symbols, tf=series[0].tf,
                                         start_ms=start, end_ms=end, protocol_hash=protocol.hash)
        store.record_run(owner_user_id=owner_user_id, mode=mode, labels=labels, report=report,
                         result_sha="-", protocol_hash=protocol.hash if protocol else None, independent=False,
                         verdict=verdict, code_version=code_version, run_id=run_id)
        return report

    try:
        res_info = resources.check(series, len(strategies), limits)
        resources.assert_allowed_here()
        start = min(int(s.open_time[0]) for s in series)
        end = max(int(s.open_time[-1]) + s.step for s in series)
        rec.handoff("ai_coordinator", "strategy_researcher", "постановка прогона")
        usage = px.check_mode(mode, labels=labels, registry=registry, protocol=protocol, store=store, source=source,
                              market=market, symbols=symbols, start_ms=start, end_ms=end, strategies=strategies,
                              execution=ex.to_dict(), risk=rk.to_dict(), owner_user_id=owner_user_id)
        rec.emit("strategy_researcher", "protocol.registered" if mode == "confirmatory" else "research.defined",
                 payload={"mode": mode, "protocol": protocol.hash if protocol else None,
                          "period_reused": usage["period_reused"], "independent": usage["independent"]})
    except (px.ProtocolError, resources.ResourceError, ValueError) as e:
        return fail("failed", e)

    rec.handoff("strategy_researcher", "backtesting_engine", "прогон")
    rec.emit("backtesting_engine", "backtest.started", status="running", payload=res_info)
    started["engine"] = True
    try:
        eng = Engine(series, strategies, instruments=instruments, execution=ex, risk=rk, config=engine_cfg,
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
    rec.emit("backtesting_engine", "backtest.finished",
             payload={"trades": len(result["trades"]), "fills": result["counters"].get("fills", 0),
                      "seconds": round(time.time() - t0, 2), "result_sha": result["result_sha"]})

    rec.handoff("backtesting_engine", "risk_manager", "сводка ограничений")
    rec.emit("risk_manager", "risk.summary", payload={"rejections": result["risk_rejections"],
                                                       "execution_rejections": result["execution_rejections"],
                                                       "halts": result["halts"]})
    rec.handoff("risk_manager", "quantitative_analyst", "метрики")
    m = mx.compute(result, n_boot=n_boot)
    rec.emit("quantitative_analyst", "metrics.computed",
             payload={k: m[k] for k in ("net_pnl", "total_return", "max_drawdown", "sharpe", "n_trades")})
    rec.handoff("quantitative_analyst", "portfolio_analyst", "портфель и бенчмарки")
    bench = bx.compare(result, series, ex, instruments)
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
    if robustness:
        rec.handoff("portfolio_analyst", "quantitative_analyst", "устойчивость")

        def rerun(ser, e2):
            return Engine(ser, strategies, instruments=instruments, execution=e2, risk=rk, config=engine_cfg,
                          audit=False).run()
        rob["monte_carlo"] = rb.monte_carlo(result, n_paths=min(1000, n_boot * 2))
        rob["stress"] = rb.stress(rerun, series, ex)
        rob["regimes"] = rb.regimes(result, series)
        if strategy_factory and sensitivity_grid:
            rob["sensitivity"] = rb.sensitivity(
                lambda p: Engine(series, strategy_factory(p), instruments=instruments, execution=ex, risk=rk,
                                 config=engine_cfg, audit=False).run(), sensitivity_grid)
        rec.emit("quantitative_analyst", "robustness.completed",
                 payload={"stress": list(rob["stress"]), "sensitivity": "sensitivity" in rob})

    rec.handoff("quantitative_analyst", "strategy_skeptic", "проверка выводов")
    review = sk.review(result, m, mode=mode, usage=usage, benchmarks=bench, stress=rob.get("stress"),
                       sensitivity=rob.get("sensitivity"), regimes=rob.get("regimes"), series=series, claims=claims)
    rec.emit("strategy_skeptic", "skeptic.reviewed",
             payload={"verdict": review["verdict"], "flags": [f["code"] for f in review["flags"]],
                      "trading_permission": "none"})
    if mode == "confirmatory" and usage.get("independent"):
        px.record_confirmatory_usage(registry, source=source, market=market, symbols=symbols, tf=series[0].tf,
                                     start_ms=start, end_ms=end, protocol_hash=protocol.hash)
    report.update({"status": "finished", "usage": usage, "result": _lean(result), "metrics": m,
                   "metric_formulas": mx.FORMULAS, "portfolio": portfolio, "robustness": rob, "skeptic": review,
                   "resources": {**res_info, "seconds": round(time.time() - t0, 2)},
                   "trading_permission": "none"})
    rec.emit("ai_coordinator", "workflow.finished", payload={"verdict": review["verdict"]})
    report["events"] = rec.events
    store.record_run(owner_user_id=owner_user_id, mode=mode, labels=labels, report=report,
                     result_sha=result["result_sha"], protocol_hash=protocol.hash if protocol else None,
                     independent=bool(usage.get("independent")), verdict=review["verdict"],
                     code_version=code_version, run_id=run_id)
    return report
