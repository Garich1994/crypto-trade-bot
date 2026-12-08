"""Торговая команда личной AI-корпорации: workflow `trading_research` (только владелец).

Цепочка (каждый шаг — агент реестра, вход и выход проверяемы, ошибки фиксируются оркестратором):
  рыночный отдел (Market Scanner → Market Intelligence, без итогового отчёта) → quant_research (Quant Researcher)
  → strategy_develop (Strategy Developer) → backtest (Backtesting Agent) → skeptic_review (Skeptic Agent)
  → strategy_risk (Risk Manager) → portfolio_plan (Portfolio Manager) → paper_execution (Experimental Paper
  Execution) → performance_review (Performance Analyst) → financial_control (Financial Controller)
  → trading_report (Координатор → владелец).

Правила:
- отсутствие торговой возможности — нормальный результат (`no_positions`), а не ошибка;
- исполнение только виртуальное, только в экспериментальном контуре для неподтверждённых стратегий
  (основной контур требует допуска владельца в реестре Strategy Lab — проверяет PrivatePaper);
- исполнение — только при выполнении условий: допуск Скептика и Риск-менеджера, лимиты, живая котировка;
- повторный запуск не регистрирует исследование заново: одинаковая конфигурация → те же гипотезы
  (иначе росло бы число проверок и риск подгонки);
- `trading_permission` всегда "none": реальных сделок, торговых ключей и тестовых бирж в системе нет.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import math
import os
import time
from datetime import datetime, timezone
from pathlib import Path

import numpy as np

from corp import portfolio_global
from corp.ai_provider import FORBIDDEN
from market_data import rights, source_policy

ROOT = Path(__file__).resolve().parent.parent
DAY_MS = 86_400_000
#: ВЕРХНЯЯ ГРАНИЦА и запасной вариант защитного стопа (доля от цены исполнения). Сам стоп — свойство инструмента:
#: `portfolio_global.stop_for_order` считает его от волатильности (market_risk); 10 % — только если волатильность
#: неизвестна (помечается fallback). Тейк-профит не ставится: он обрезал бы тренд.
PROTECTIVE_STOP_PCT = 0.10
PAPER_SYMBOLS = {"BTCUSDT": "BTCUSD", "ETHUSDT": "ETHUSD", "SOLUSDT": "SOLUSD",
                 "BTCUSD": "BTCUSD", "ETHUSD": "ETHUSD", "SOLUSD": "SOLUSD"}

AGENTS = {
    "quant_research": "market_research.quant_researcher",
    "strategy_develop": "strategy_lab.strategy_developer",
    "backtest": "strategy_lab.backtesting_engine",
    "skeptic_review": "strategy_lab.skeptic",
    "strategy_risk": "risk.risk_manager",
    "portfolio_plan": "risk.portfolio_manager",
    "paper_execution": "risk.paper_execution",
    "performance_review": "risk.performance_analyst",
    "financial_control": "finance.financial_controller",
    "trading_report": "ai_management.ai_coordinator",
}
CHAIN = tuple(AGENTS)
#: Зафиксированный план исследования (менять = новое исследование с новыми гипотезами, не «правка»)
STUDY_PLAN = {"is_start": "2019-01-01", "oos_start": "2023-01-01", "end": "2026-12-01", "band": 0.10,
              "core": ["BTCUSDT", "ETHUSDT", "SOLUSDT"], "spread_bps": 10.0, "slippage_bps": 5.0}
#: Условия допуска к ЭКСПЕРИМЕНТАЛЬНОМУ виртуальному исполнению (не к основному контуру и не к торговле)
EXPERIMENTAL_RULES = {"min_trades": 30, "min_oos_total_return": 0.0, "min_stress_total_return": 0.0,
                      "max_drawdown": 0.60, "reproducible": True}
MAX_EXPOSURE_HIGH_CORR = 2000.0          # при средней корреляции ≥ 0.8 — суммарная позиция не больше, $
HIGH_CORR = 0.8


def _ms(d: str) -> int:
    return int(datetime.strptime(d, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp() * 1000)


def _sha(obj) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True, default=str).encode()).hexdigest()[:16]


# ---------------------------------------------------------------------------------------------- данные
class LocalHistoryDaily:
    """Дневная история из локального хранилища (Binance spot, вид использования research по Source Policy)."""
    source = "binance"

    def __init__(self, path: str | None = None):
        # RESEARCH_DAILY_DB_PATH — отдельный пакет дневных свечей на сервере (scripts/export_research_daily.py),
        # чтобы не смешивать его с рабочим хранилищем MDE (MDE_DB_PATH).
        self.path = (path or os.environ.get("RESEARCH_DAILY_DB_PATH") or os.environ.get("MDE_DB_PATH")
                     or str(ROOT / "data" / "market_data.db"))

    def available(self) -> bool:
        return Path(self.path).exists() and source_policy.allowed("binance", "research")

    def panel(self, owner: int, start_ms: int, end_ms: int):
        from market_data.history import HistoryStore
        from strategy_lab.lowfreq import panel_from_candles
        source_policy.check("binance", "research", "spot")
        st = HistoryStore(self.path)
        syms = st.symbols("binance", "spot", "1d")
        by = {s: st.query("binance", "spot", s, "1d", start_ms, end_ms) for s in syms}
        return panel_from_candles({s: v for s, v in by.items() if v}, source="binance")


class TradingDesk:
    def __init__(self, *, market_desk, daily=None, lab_path: str | None = None, paper_factory=None,
                 clock=time.time):
        self.desk = market_desk
        self.daily = daily or LocalHistoryDaily()
        self.lab_path = lab_path
        self.paper_factory = paper_factory          # () -> PrivatePaper с живой котировкой, или None
        self.clock = clock

    # ------------------------------------------------------------------ общее
    @staticmethod
    def _owner(ctx) -> int:
        if ctx.owner_user_id is None or not source_policy.owner_scope_allowed(ctx.owner_user_id):
            raise source_policy.PolicyDenied("торговая команда работает только для владельца (личный режим)")
        rights.require("private_research")
        rights.require("local_agents")
        return int(ctx.owner_user_id)

    def _registry(self):
        from strategy_lab.registry import Registry
        return Registry(self.lab_path)

    # ------------------------------------------------------------------ Quant Researcher
    def h_quant(self, ctx) -> dict:
        """Повестка исследования из фактов рынка: при издержках больше часового движения — только низкая частота."""
        from strategy_lab.lowfreq import FAMILIES
        self._owner(ctx)
        risk = ctx.inputs["market_risk"]
        val = ctx.inputs["market_validation"]
        reg = ctx.inputs["regime_analysis"]["symbols"]
        corr = ctx.inputs["correlation_analysis"]
        cost_in_atr = {s: p.get("cost_in_atr") for s, p in risk["per_symbol"].items()}
        known = [v for v in cost_in_atr.values() if v is not None]
        high_cost = bool(known) and min(known) > 1
        findings = []
        if high_cost:
            findings.append("Издержки полного круга больше часового ATR по всем инструментам — внутридневные "
                            "гипотезы исключены; исследуются дневные данные и удержание от недели.")
        elif not known:
            findings.append("Оценки издержек к ATR нет — по умолчанию исследуются только низкочастотные гипотезы.")
        if corr.get("status") == "ok" and (corr.get("avg_corr") or 0) >= HIGH_CORR:
            findings.append(f"Средняя корреляция часовых доходностей {corr['avg_corr']:.2f} — диверсификация "
                            "между BTC/ETH/SOL ограничена; рассматривается и вариант «деньги».")
        regimes = {s: r.get("regime") for s, r in reg.items()}
        data_ok = self.daily.available()
        return {"validation_verdict": val.get("verdict"), "high_cost_regime": high_cost, "cost_in_atr": cost_in_atr,
                "regimes": regimes, "findings": findings, "timeframe": "1d", "holding": "от 7 дней",
                "families": [f.name for f in FAMILIES],
                "plan": dict(STUDY_PLAN),
                "data": {"source": self.daily.source, "available": data_ok,
                         "note": "источник исторических данных и площадка исполнения (Gemini) — разные"},
                "prior_lab_summary": self._registry().summary()}

    # ------------------------------------------------------------------ Strategy Developer
    def h_develop(self, ctx) -> dict:
        """Спецификации стратегий из каталога (без изобретения новых правил задним числом): код, версия, сетка."""
        from strategy_lab import lowfreq
        self._owner(ctx)
        q = ctx.inputs["quant_research"]
        specs = []
        for f in lowfreq.FAMILIES:
            if f.name not in q["families"]:
                continue
            specs.append({"family": f.name, "title": f.title, "version": f"{lowfreq.VERSION}b", "grid": list(f.grid),
                          "rebalance_days": list(f.rebalance_days), "universe": f.universe,
                          "implementation": f"strategy_lab.lowfreq:{f.fn.__name__}"})
        return {"specs": specs, "code_hash": lowfreq.code_hash(), "methodology": lowfreq.METHODOLOGY,
                "grid_size": sum(len(s["grid"]) * len(s["rebalance_days"]) for s in specs),
                "execution_rules": "решение на закрытии t, исполнение на t+1; полоса без сделок "
                                   f"{STUDY_PLAN['band']:.0%} капитала"}

    # ------------------------------------------------------------------ Backtesting Agent
    def _config_sha(self, dev: dict, plan: dict) -> str:
        return _sha({"plan": plan, "code": dev["code_hash"], "specs": [(s["family"], s["grid"], s["rebalance_days"])
                                                                        for s in dev["specs"]]})

    def _find_study(self, reg, sha: str) -> dict | None:
        for s in reg.studies(200):
            st = reg.study(s["study_id"])
            if st and (st.get("config") or {}).get("config_sha") == sha and st.get("report"):
                return st
        return None

    def h_backtest(self, ctx) -> dict:
        from economics import Venue
        from strategy_lab import lowfreq
        owner = self._owner(ctx)
        q, dev = ctx.inputs["quant_research"], ctx.inputs["strategy_develop"]
        plan = q["plan"]
        if not q["data"]["available"]:
            return {"status": "insufficient_data", "reason": "нет разрешённой дневной истории для исследования",
                    "results": []}
        reg = self._registry()
        sha = self._config_sha(dev, plan)
        prev = self._find_study(reg, sha)
        panel = self.daily.panel(owner, _ms(plan["is_start"]), _ms(plan["end"]))
        if prev is not None:
            rep, reused_study = prev["report"], True
        else:
            fams = tuple(f for f in lowfreq.FAMILIES if f.name in {s["family"] for s in dev["specs"]})
            cfg = lowfreq.LowFreqConfig(is_range=(_ms(plan["is_start"]), _ms(plan["oos_start"])),
                                        oos_range=(_ms(plan["oos_start"]), _ms(plan["end"])), core=plan["core"],
                                        band=plan["band"])
            orig = reg.create_study

            def create_study(**kw):                      # отпечаток конфигурации — в зарегистрированный config
                kw["config"] = {**kw["config"], "config_sha": sha}
                return orig(**kw)
            reg.create_study = create_study
            rep = lowfreq.run_lowfreq_study(panel, cfg, venue=Venue.of("gemini"), registry=reg,
                                            title="trading_research: lf1 v2 (дневные, полоса без сделок)",
                                            data_source=self.daily.source, spread_bps=plan["spread_bps"],
                                            slippage_bps=plan["slippage_bps"], families=fams)
            reused_study = False
        # текущие целевые доли по последним данным (для портфельного менеджера) — без цен
        current = {}
        for r in rep["results"]:
            fam = next(f for f in lowfreq.FAMILIES if f.name == r["family"])
            sub = panel.cols(plan["core"]) if fam.universe == "core" else panel
            prm = {k: v for k, v in r["params"].items() if k != "rebalance_days"}
            w = fam.fn(sub, **prm)
            last = int(np.max(np.where(~np.all(np.isnan(sub.close), axis=1))[0])) if len(sub.days) else None
            current[r["hypothesis_id"]] = {"as_of_ms": int(sub.days[last]) if last is not None else None,
                                           "weights": {s: round(float(w[last, j]), 4) for j, s in enumerate(sub.symbols)
                                                       if last is not None and w[last, j] > 0}}
        ctx.limitations = ["вселенная монет, существующих сегодня (ошибка выжившего)",
                           "данные Binance, площадка исполнения Gemini — ликвидность различается"]
        return {"status": "ok", "study_id": rep["study_id"], "study_reused": reused_study, "config_sha": sha,
                "data_source": rep["data_source"], "execution_venue": rep["execution_venue"],
                "costs": rep["costs"], "oos_reused": rep["oos_reused"], "split": rep["split"],
                "results": [{k: r.get(k) for k in ("family", "title", "hypothesis_id", "status", "params", "is", "oos",
                                                    "stress_x2", "maker_route", "benchmark", "reasons")}
                            for r in rep["results"]],
                "benchmarks_oos": rep["benchmarks_oos"], "current_targets": current,
                "family_size_global": rep["family_size_global"]}

    # ------------------------------------------------------------------ Skeptic Agent
    def h_skeptic(self, ctx) -> dict:
        """Независимая проверка: пересчёт OOS с нуля и сверка с записанным, правила допуска, отказ по умолчанию."""
        from economics import Venue
        from strategy_lab import lowfreq
        owner = self._owner(ctx)
        bt = ctx.inputs["backtest"]
        if bt.get("status") != "ok":
            return {"status": "nothing_to_review", "reason": bt.get("reason"), "verdicts": []}
        plan = STUDY_PLAN
        panel = self.daily.panel(owner, _ms(plan["is_start"]), _ms(plan["end"])).slice(
            _ms(plan["oos_start"]), _ms(plan["end"]))
        costs = lowfreq.ExecCosts(Venue.of("gemini"), plan["spread_bps"], plan["slippage_bps"])
        verdicts = []
        for r in bt["results"]:
            v = {"hypothesis_id": r["hypothesis_id"], "family": r["family"], "lab_status": r["status"], "checks": []}
            if r.get("oos") is None:
                v.update(experimental_eligible=False, confirmed=False)
                v["checks"].append({"check": "OOS-прогон есть", "ok": False})
                verdicts.append(v)
                continue
            fam = next(f for f in lowfreq.FAMILIES if f.name == r["family"])
            prm = {k: x for k, x in r["params"].items() if k != "rebalance_days"}
            again = lowfreq.run_config(panel, fam, prm, r["params"]["rebalance_days"], costs, core=plan["core"],
                                       band=plan["band"])
            o, s = r["oos"], r["stress_x2"]
            chk = [("пересчёт OOS совпадает с записанным", abs(again.get("total_return", 9) - o["total_return"]) < 1e-6),
                   (f"сделок ≥ {EXPERIMENTAL_RULES['min_trades']}", o["trades"] >= EXPERIMENTAL_RULES["min_trades"]),
                   ("результат OOS после издержек > 0", o["total_return"] > EXPERIMENTAL_RULES["min_oos_total_return"]),
                   ("результат при удвоенных издержках > 0", s["total_return"] > EXPERIMENTAL_RULES["min_stress_total_return"]),
                   (f"макс. просадка ≤ {EXPERIMENTAL_RULES['max_drawdown']:.0%}",
                    o["max_drawdown"] <= EXPERIMENTAL_RULES["max_drawdown"]),
                   ("Sharpe выше эталона «купить и держать»", o["sharpe"] > (r.get("benchmark") or {}).get("sharpe", 9)),
                   ("отложенный период не использовался раньше", not bt["oos_reused"])]
            v["checks"] = [{"check": c, "ok": bool(ok)} for c, ok in chk]
            hard = all(ok for c, ok in chk[:5])
            v["experimental_eligible"] = bool(hard)
            v["confirmed"] = r["status"] == "confirmed_oos" and all(ok for _, ok in chk)
            verdicts.append(v)
        return {"status": "ok", "verdicts": verdicts, "rules": EXPERIMENTAL_RULES,
                "family_size_global": bt.get("family_size_global"),
                "note": "Допуск к экспериментальному симулятору ≠ подтверждение стратегии и ≠ разрешение торговать."}

    # ------------------------------------------------------------------ Risk Manager (стратегии)
    def h_risk(self, ctx) -> dict:
        from private_paper import Limits
        self._owner(ctx)
        lim = Limits.approved()
        sk = ctx.inputs["skeptic_review"]
        approved, refused = [], []
        for v in sk.get("verdicts", []):
            (approved if v.get("experimental_eligible") else refused).append(
                {"hypothesis_id": v["hypothesis_id"], "family": v["family"],
                 "failed": [c["check"] for c in v.get("checks", []) if not c["ok"]]})
        return {"trading_permission": "none", "experimental_approved": approved, "refused": refused,
                "limits": lim.__dict__, "main_book_admissions": 0,
                "notes": ["Основной контур — только стратегии, допущенные владельцем в Strategy Lab (сейчас 0).",
                          "Экспериментальный контур — только виртуально, с пометкой «не подтверждено»."]}

    # ------------------------------------------------------------------ Portfolio Manager
    def h_portfolio(self, ctx) -> dict:
        """Распределение виртуального капитала экспериментального контура в пределах лимитов; пустой портфель —
        нормальный результат."""
        from private_paper import Limits, PrivatePaper
        owner = self._owner(ctx)
        lim = Limits.approved()
        risk, bt = ctx.inputs["strategy_risk"], ctx.inputs["backtest"]
        corr = ctx.inputs["correlation_analysis"]
        pp = PrivatePaper(market=None)
        try:
            led = pp.ledger(owner, "experimental")
        finally:
            pp.close()
        held = {(p["strategy"], p["symbol"]): p for p in led["open_positions"]}
        targets: dict[str, float] = {}
        sources: dict[str, list] = {}
        for a in risk["experimental_approved"]:
            cur = (bt.get("current_targets") or {}).get(a["hypothesis_id"]) or {}
            for sym, w in cur.get("weights", {}).items():
                ps = PAPER_SYMBOLS.get(sym)
                if ps is None:
                    continue
                targets[ps] = targets.get(ps, 0.0) + w * lim.capital_usd / max(len(risk["experimental_approved"]), 1)
                sources.setdefault(ps, []).append(a["family"])
        orders, notes = [], []
        avg_corr = corr.get("avg_corr") if corr.get("status") == "ok" else None
        cap_total = MAX_EXPOSURE_HIGH_CORR if (avg_corr is not None and avg_corr >= HIGH_CORR) else lim.capital_usd
        budget = min(cap_total, led["cash_usd"])
        for ps, usd in sorted(targets.items(), key=lambda x: -x[1]):
            fam = "+".join(sorted(set(sources[ps])))
            if any(sym == ps for (_, sym) in held):
                notes.append(f"{ps}: позиция уже открыта — новая не создаётся")
                continue
            size = min(usd, lim.max_position_usd, budget)
            if len(orders) + len(held) >= lim.max_open:
                notes.append(f"{ps}: лимит {lim.max_open} открытых позиций")
                continue
            if size < 10:
                notes.append(f"{ps}: доля меньше $10 — не исполняется")
                continue
            stop = portfolio_global.stop_for_order(ps, ctx.inputs.get("market_risk"))
            orders.append({"action": "open", "symbol": ps, "usd": round(size, 2), "strategy": fam,
                           "version": "lf1-2b", "book": "experimental",
                           "stop_pct": min(stop["stop_pct"], PROTECTIVE_STOP_PCT), "stop_policy": stop})
            budget -= size
        for (strat, sym), p in held.items():
            if sym not in targets:
                orders.append({"action": "close", "position_id": p["position_id"], "symbol": sym, "strategy": strat,
                               "book": "experimental"})
        status = "orders" if orders else "no_positions"
        reason = None if orders else ("нет стратегий, допущенных Скептиком и Риск-менеджером"
                                      if not risk["experimental_approved"] else "целевые доли равны нулю")
        return {"status": status, "reason": reason, "orders": orders, "notes": notes, "book": "experimental",
                "capital_usd": lim.capital_usd, "cash_usd": led["cash_usd"], "open_positions": len(held),
                "exposure_cap_usd": cap_total, "avg_corr": avg_corr,
                "allocation_rule": f"доля стратегии × капитал / число допущенных; позиция ≤ ${lim.max_position_usd:,.0f};"
                                   f" ≤ {lim.max_open} позиций; при корреляции ≥ {HIGH_CORR} суммарно ≤ "
                                   f"${MAX_EXPOSURE_HIGH_CORR:,.0f}"}

    # ------------------------------------------------------------------ Experimental Paper Execution
    def h_paper(self, ctx) -> dict:
        owner = self._owner(ctx)
        plan = ctx.inputs["portfolio_plan"]
        if not plan["orders"]:
            return {"status": "nothing_to_execute", "reason": plan.get("reason"), "executed": [], "refused": []}
        pp = self.paper_factory() if self.paper_factory else None
        if pp is None:
            return {"status": "not_executed", "executed": [],
                    "refused": [{**o, "reason": "нет живой котировки Gemini (поток WebSocket не запущен) — "
                                                 "по последней цене не исполняется"} for o in plan["orders"]]}
        from private_paper.simulator import PaperError

        async def go():
            done, bad = [], []
            for o in plan["orders"]:
                try:
                    if o["action"] == "open":
                        r = await pp.open(owner, book="experimental", strategy=o["strategy"], version=o["version"],
                                          symbol=o["symbol"], usd=o["usd"], reason=f"workflow {ctx.workflow_id}",
                                          stop_pct=o.get("stop_pct"), take_pct=o.get("take_pct"))
                    else:
                        r = await pp.close_position(owner, o["position_id"], reason=f"целевая доля 0 ({ctx.workflow_id})")
                    f = r.get("fill") or {}
                    done.append({"action": o["action"], "symbol": o["symbol"], "position_id": r.get("position_id"),
                                 "partial": f.get("partial"), "fee_usd": f.get("fee")})
                except PaperError as e:
                    bad.append({**o, "reason": f"{e.code}: {e}"})
            return done, bad
        try:
            done, bad = asyncio.run(go())
        finally:
            pp.close()
        return {"status": "executed" if done else "not_executed", "executed": done, "refused": bad,
                "label": "ЭКСПЕРИМЕНТАЛЬНЫЙ СИМУЛЯТОР — стратегия не подтверждена"}

    # ------------------------------------------------------------------ Performance Analyst
    def h_performance(self, ctx) -> dict:
        from private_paper import PrivatePaper
        owner = self._owner(ctx)
        pp = PrivatePaper(market=None)
        try:
            books = {b: pp.ledger(owner, b) for b in ("main", "experimental")}
        finally:
            pp.close()
        bt = ctx.inputs["backtest"]
        research = [{"family": r["family"], "status": r["status"],
                     "oos_cagr": (r.get("oos") or {}).get("cagr"), "oos_sharpe": (r.get("oos") or {}).get("sharpe"),
                     "oos_max_dd": (r.get("oos") or {}).get("max_drawdown"),
                     "oos_fees_usd": (r.get("oos") or {}).get("fees_usd"),
                     "benchmark_sharpe": (r.get("benchmark") or {}).get("sharpe")} for r in bt.get("results", [])]
        by_strategy: dict = {}
        for b in books.values():
            for p in b["closed_recent"]:
                k = f"{p['strategy']} v{p['version']}"
                by_strategy[k] = round(by_strategy.get(k, 0.0) + float(p.get("pnl_usd") or 0), 2)
        return {"books": {b: {k: v[k] for k in ("capital_usd", "cash_usd", "realized_pnl_usd", "today_realized_usd",
                                                 "fees_paid_usd", "max_drawdown_pct")} | {"open": len(v["open_positions"])}
                          for b, v in books.items()},
                "realized_by_strategy": by_strategy, "research": research,
                "execution": ctx.inputs["paper_execution"]["status"],
                "note": "Виртуальные результаты; без живой котировки нереализованный результат не оценивается."}

    # ------------------------------------------------------------------ Financial Controller
    def h_finance(self, ctx) -> dict:
        """Сверка виртуального учёта (деньги = капитал + реализованный результат − стоимость открытых позиций с
        комиссиями), соблюдение лимитов, расходы проекта."""
        from private_paper import Limits, PrivatePaper
        owner = self._owner(ctx)
        lim = Limits.approved()
        pp = PrivatePaper(market=None)
        try:
            checks, books = [], {}
            for b in ("main", "experimental"):
                led, rc = pp.ledger(owner, b), pp.reconcile(owner, b)
                checks += [{"book": b, "check": "деньги = капитал + реализованный − открытые (с комиссиями)",
                            "ok": abs(rc["diff_usd"]) < 0.01, "diff_usd": rc["diff_usd"]},
                           {"book": b, "check": f"открытых позиций ≤ {lim.max_open}",
                            "ok": rc["open_positions"] <= lim.max_open},
                           {"book": b, "check": f"каждая позиция ≤ ${lim.max_position_usd:,.0f}",
                            "ok": rc["oversized_positions"] == 0},
                           {"book": b, "check": f"дневной убыток < ${lim.daily_loss_usd:,.0f}",
                            "ok": rc["today_realized_usd"] > -lim.daily_loss_usd}]
                books[b] = {"fees_paid_usd": led["fees_paid_usd"], "realized_pnl_usd": led["realized_pnl_usd"],
                            "cash_usd": led["cash_usd"]}
        finally:
            pp.close()
        ok = all(c["ok"] for c in checks)
        if not ok:
            ctx.emit("finance.mismatch", payload={"failed": [c["check"] for c in checks if not c["ok"]]})
        return {"status": "ok" if ok else "mismatch", "checks": checks, "books": books,
                "project_costs": {"usd": 0.0, "llm_tokens": 0, "paid_services": 0, "budget_usd": 0.0,
                                  "note": "существующий сервер и публичные данные; новых расходов нет"},
                "real_money": {"accounts": 0, "trades": 0, "note": "реальные средства не используются"}}

    # ------------------------------------------------------------------ отчёт владельцу
    def build_report(self, ctx) -> dict:
        I = ctx.inputs
        q, bt, sk, rk = I["quant_research"], I["backtest"], I["skeptic_review"], I["strategy_risk"]
        pf, pe, perf, fin = I["portfolio_plan"], I["paper_execution"], I["performance_review"], I["financial_control"]
        L = ["Торговое исследование (личный режим) · дневные данные · исполнение — только виртуальное", ""]
        L += [f"• {x}" for x in q["findings"]]
        if bt.get("status") != "ok":
            L += ["", f"Исследование не проведено: {bt.get('reason')}"]
        else:
            L += ["", f"Исследование {bt['study_id']}" + (" (повтор: использованы ранее зарегистрированные гипотезы)"
                                                         if bt["study_reused"] else "") +
                  f"; данные: {bt['data_source']}, площадка исполнения: {bt['execution_venue']} (базовый тариф)."]
            if bt["oos_reused"]:
                L.append("Отложенный период уже использовался раньше — результаты только разведочные.")
            for r in bt["results"]:
                o = r.get("oos") or {}
                b = r.get("benchmark") or {}
                L.append(f"• {r['title']}: статус {r['status']}; после издержек — годовая доходность "
                         f"{(o.get('cagr') or 0) * 100:.1f}%, Sharpe {o.get('sharpe')}, просадка "
                         f"{(o.get('max_drawdown') or 0) * 100:.0f}%, сделок {o.get('trades')}; эталон Sharpe "
                         f"{b.get('sharpe')}.")
        el = [v["family"] for v in sk.get("verdicts", []) if v.get("experimental_eligible")]
        L += ["", "Скептик: допущено к экспериментальному симулятору — " + (", ".join(el) if el else "нет") + "."]
        L.append(f"Риск-менеджер: торговое разрешение — нет; допусков основного контура — {rk['main_book_admissions']}.")
        L.append("Портфель: " + ("заявок нет — " + (pf.get("reason") or "") if pf["status"] == "no_positions"
                                 else f"виртуальных заявок {len(pf['orders'])} (экспериментальный контур)") + ".")
        L.append("Виртуальное исполнение: " + {"nothing_to_execute": "нечего исполнять",
                                               "not_executed": "не выполнено (условия не выполнены)",
                                               "executed": "выполнено в экспериментальном симуляторе"}[pe["status"]] + ".")
        L.append("Финансовый контроль: " + ("учёт сходится, лимиты соблюдены" if fin["status"] == "ok"
                                            else "РАСХОЖДЕНИЕ — см. проверки") + "; расходы проекта $0.")
        L += ["", "Прошлое не гарантирует будущего. Это описание исследования и виртуального счёта, не прогноз "
                  "и не рекомендация. Реальных сделок нет."]
        text = "\n".join(L)
        low = text.lower()
        bad = [w for w in FORBIDDEN if w in low]
        if bad:
            raise ValueError(f"запрещённые формулировки в отчёте: {bad}")
        return {"report_kind": "trading_research", "text": text, "trading_permission": "none",
                "sections": {"quant": q, "skeptic": sk, "risk": rk, "portfolio": pf, "paper": pe, "performance": perf,
                             "finance": fin},
                "study_id": bt.get("study_id"), "experimental_eligible": el}

    def handlers(self) -> dict:
        return {"market_research.quant_researcher": self.h_quant,
                "strategy_lab.strategy_developer": self.h_develop,
                "strategy_lab.backtesting_engine": self.h_backtest,
                "strategy_lab.skeptic": self.h_skeptic,
                "risk.portfolio_manager": self.h_portfolio,
                "risk.paper_execution": self.h_paper,
                "risk.performance_analyst": self.h_performance,
                "finance.financial_controller": self.h_finance}


def task_specs(params: dict):
    from corp import market_desk
    from corp.orchestrator import TaskSpec
    base = [t for t in market_desk.task_specs(params) if t.name != "market_report"]
    deps = {"quant_research": ("market_validation", "market_risk", "regime_analysis", "correlation_analysis"),
            "strategy_develop": ("quant_research",),
            "backtest": ("strategy_develop", "quant_research"),
            "skeptic_review": ("backtest", "strategy_develop"),
            "strategy_risk": ("skeptic_review",),
            "portfolio_plan": ("strategy_risk", "backtest", "correlation_analysis", "market_risk"),
            "paper_execution": ("portfolio_plan",),
            "performance_review": ("paper_execution", "backtest"),
            "financial_control": ("performance_review",),
            "trading_report": ("financial_control", "performance_review", "paper_execution", "portfolio_plan",
                               "strategy_risk", "skeptic_review", "backtest", "quant_research")}
    timeouts = {"backtest": 600, "skeptic_review": 300}
    return base + [TaskSpec(n, AGENTS[n], deps=deps[n], priority=4, input=params, max_attempts=2, backoff_s=2.0,
                            timeout_s=timeouts.get(n, 120)) for n in CHAIN]
