#!/usr/bin/env python3
"""Backtesting Engine (Phase 05) из командной строки. Запускать на КОМПЬЮТЕРЕ РАЗРАБОТКИ, не на сервере.

  python scripts/backtest_run.py demo [--bars 4000] [--out report.json]
      демонстрация на синтетике (метка synthetic; о реальном рынке ничего не говорит)

  python scripts/backtest_run.py research --symbols BTCUSDT,ETHUSDT --tf 4h --start 2021-01-01 --end 2023-01-01 \
      [--strategies donchian,rsi_mr] [--grid neighbors] [--out report.json]
      исследование на разрешённой истории (Source Policy: binance spot, research). Период почти наверняка уже
      использовался — отчёт так и подписывается; это НЕ независимая проверка. Увиденный период записывается в
      журнал периодов (сегмент phase05_research). --grid neighbors — заранее заданные соседние параметры
      (rr 1.5/2.0/2.5 × stop_atr 1.0/1.5/2.0 для всех стратегий): чувствительность, walk-forward и purged k-fold
      с выбором варианта только на окнах обучения. Это проверка устойчивости, а не подбор параметров.

  python scripts/backtest_run.py list
      история прогонов оператора (неизменяемая).

Подтверждающие (confirmatory) прогоны из CLI не запускаются: для них нужен заранее зарегистрированный протокол
и неиспользованный период (docs/BACKTESTING_ENGINE.md §8).

Хранилище истории — MDE_DB_PATH (data/market_data.db), журнал периодов — LAB_DB_PATH (data/strategy_lab.db),
история прогонов — BACKTEST_DB_PATH (data/backtests.db).
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("CRYPTOPILOT_NO_DOTENV", "1")
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")       # консоль Windows (cp1252) не падает на русском тексте

from backtest_engine import resources, scenarios as sc  # noqa: E402
from backtest_engine.data import series_from_candles  # noqa: E402
from backtest_engine.execution import ExecutionConfig  # noqa: E402
from backtest_engine.risk import RiskConfig  # noqa: E402
from backtest_engine.runner import run_workflow  # noqa: E402
from backtest_engine.store import Store  # noqa: E402
from backtest_engine.strategies import LabStrategy  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def ms(d: str) -> int:
    return int(datetime.strptime(d, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp() * 1000)


def owner_id() -> int:
    """Оператор: первый OWNER_TELEGRAM_IDS (если задан), иначе 0 — «оператор без Telegram»."""
    raw = os.environ.get("OWNER_TELEGRAM_IDS", "").split(",")[0].strip()
    return int(raw) if raw.isdigit() else 0


def summary(rep: dict) -> dict:
    if rep.get("status") != "finished":
        return {"status": rep.get("status"), "verdict": rep.get("verdict"), "error": rep.get("error")}
    m = rep["metrics"]
    return {"run_id": rep["run_id"], "mode": rep["mode"], "labels": rep["labels"],
            "period_reused": rep["usage"]["period_reused"], "independent": rep["usage"]["independent"],
            "trades": m["n_trades"], "net_pnl": round(m["net_pnl"], 2), "total_return": round(m["total_return"], 4),
            "max_drawdown": round(m["max_drawdown"], 4), "sharpe": m["sharpe"], "exposure": round(m["exposure"], 3),
            "costs": round(m["cost_of_trading"]["total"], 2), "warnings": m["warnings"],
            "benchmarks": rep["portfolio"]["benchmarks"]["table"],
            "skeptic": {"verdict": rep["skeptic"]["verdict"], "flags": [f["code"] for f in rep["skeptic"]["flags"]]},
            "validation": {k: {kk: vv for kk, vv in (rep["validation"].get(k) or {}).items() if kk != "folds"}
                           for k in ("walk_forward", "purged_kfold")},
            "assessment": {k: v for k, v in rep["assessment"].items() if k != "execution"} |
                          {"execution_ok": rep["assessment"]["execution"]["ok"]},
            "trading_permission": rep["trading_permission"], "resources": rep["resources"]}


NEIGHBORS = [{"rr": rr, "stop_atr": sa} for rr in (1.5, 2.0, 2.5) for sa in (1.0, 1.5, 2.0)
             if not (rr == 2.0 and sa == 1.5)]          # базовый вариант (2.0, 1.5) прогоняется отдельно


def main() -> int:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    d = sub.add_parser("demo")
    d.add_argument("--bars", type=int, default=4000)
    d.add_argument("--out")
    r = sub.add_parser("research")
    r.add_argument("--symbols", required=True)
    r.add_argument("--tf", default="4h")
    r.add_argument("--start", required=True)
    r.add_argument("--end", required=True)
    r.add_argument("--strategies", default="donchian,rsi_mr")
    r.add_argument("--spread-bps", type=float, default=10.0)
    r.add_argument("--grid", choices=("none", "neighbors"), default="none")
    r.add_argument("--out")
    sub.add_parser("list")
    a = ap.parse_args()

    resources.assert_allowed_here()
    store = Store(os.environ.get("BACKTEST_DB_PATH") or os.path.join(ROOT, "data", "backtests.db"))
    if a.cmd == "list":
        print(json.dumps(store.runs(owner_id()), ensure_ascii=False, indent=1))
        return 0
    lock = os.path.join(ROOT, "data", "backtest.lock")
    with resources.single_run(lock):
        if a.cmd == "demo":
            ser = [sc.gbm(s, a.bars, sigma=0.01, seed=i + 1) for i, s in enumerate(("SYNAUSDT", "SYNBUSDT", "SYNCUSDT"))]
            rep = run_workflow(ser, [LabStrategy("donchian"), LabStrategy("rsi_mr")], mode="demo",
                               owner_user_id=owner_id(), store=store, n_boot=500)
        else:
            from market_data import source_policy
            from market_data.history import HistoryStore
            from strategy_lab.registry import Registry
            source_policy.check("binance", "research", "spot")            # Source Policy: исследование разрешено явно
            hs = HistoryStore(os.environ.get("MDE_DB_PATH") or os.path.join(ROOT, "data", "market_data.db"))
            reg = Registry(os.environ.get("LAB_DB_PATH") or os.path.join(ROOT, "data", "strategy_lab.db"))
            start, end = ms(a.start), ms(a.end)
            ser = []
            for sym in a.symbols.upper().split(","):
                candles = hs.query("binance", "spot", sym, a.tf, start, end, as_of_ms=end)   # только закрытые
                if len(candles) < 300:
                    print(f"{sym}: мало истории ({len(candles)} свечей) — пропущен")
                    continue
                ser.append(series_from_candles(candles, sym, a.tf, label="historical", source="binance"))
            if not ser:
                print("нет данных")
                return 1
            names = a.strategies.split(",")
            strategies = [LabStrategy(n) for n in names]
            grid = NEIGHBORS if a.grid == "neighbors" else None
            t0 = time.time()
            rep = run_workflow(ser, strategies, mode="research", owner_user_id=owner_id(), store=store, registry=reg,
                               execution=ExecutionConfig(spread_bps=a.spread_bps), risk=RiskConfig(),
                               source="binance", market="spot", n_boot=500,
                               strategy_factory=(lambda p: [LabStrategy(n, p) for n in names]) if grid else None,
                               sensitivity_grid=grid)
            print(f"время прогона: {time.time() - t0:.1f} с")
    if a.out:
        with open(a.out, "w", encoding="utf-8") as fh:
            json.dump(rep, fh, ensure_ascii=False, default=str, indent=1)
    print(json.dumps(summary(rep), ensure_ascii=False, default=str, indent=1))
    return 0 if rep.get("status") == "finished" else 1


if __name__ == "__main__":
    sys.exit(main())
