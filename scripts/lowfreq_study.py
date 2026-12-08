"""Низкочастотное исследование (Strategy Lab, методология lf1) на локальной истории.

  python scripts/lowfreq_study.py --history data/market_data.db --registry <копия strategy_lab.db> --out <папка>

Источник данных — локальное хранилище истории (Binance spot, вид использования «research» по Source Policy);
площадка предполагаемого исполнения — Gemini (базовый уровень тарифа, оборот владельца не подтверждён).
Источник данных и площадка исполнения разные — это указано в отчёте. Цены в отчёт не выводятся.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from economics import Venue  # noqa: E402
from market_data import source_policy  # noqa: E402
from market_data.history import HistoryStore  # noqa: E402
from strategy_lab.lowfreq import LowFreqConfig, panel_from_candles, run_lowfreq_study  # noqa: E402
from strategy_lab.registry import Registry  # noqa: E402

CORE = ["BTCUSDT", "ETHUSDT", "SOLUSDT"]


def ms(d: str) -> int:
    return int(datetime.strptime(d, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp() * 1000)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--history", required=True)
    ap.add_argument("--registry", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--is-start", default="2019-01-01")
    ap.add_argument("--oos-start", default="2023-01-01")
    ap.add_argument("--end", default="2026-12-01")
    ap.add_argument("--band", type=float, default=0.0, help="v2: полоса без сделок (доля капитала)")
    ap.add_argument("--tag", default="")
    ap.add_argument("--auto", action="store_true", help="автогипотезы из каталога strategy_lab/autohyp.py")
    a = ap.parse_args()
    source_policy.check("binance", "research", "spot")
    st = HistoryStore(a.history)
    syms = st.symbols("binance", "spot", "1d")
    by = {s: st.query("binance", "spot", s, "1d", ms(a.is_start), ms(a.end)) for s in syms}
    by = {s: v for s, v in by.items() if v}
    panel = panel_from_candles(by, source="binance")
    cfg = LowFreqConfig(is_range=(ms(a.is_start), ms(a.oos_start)), oos_range=(ms(a.oos_start), ms(a.end)),
                        core=CORE, band=a.band)
    t0 = time.time()
    if a.auto:
        from strategy_lab.autohyp import run as auto_run
        rep = auto_run(panel, cfg, venue=Venue.of("gemini"), registry=Registry(a.registry), data_source="binance")
        if rep.get("status") == "nothing_new":
            print(rep["note"])
            return 0
    else:
        rep = run_lowfreq_study(panel, cfg, venue=Venue.of("gemini"), registry=Registry(a.registry),
                            title="Low-frequency lf1" + (f" v2 (no-trade band {a.band:.0%}, заявлено после v1; разведка)" if a.band else
                                                          ": trend / relative strength / rotation / regime (daily)"),
                            data_source="binance")
    rep["elapsed_s"] = round(time.time() - t0, 1)
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    (out / f"lowfreq_report{a.tag}.json").write_text(json.dumps(rep, ensure_ascii=False, indent=1, default=str),
                                             encoding="utf-8")
    for r in rep["results"]:
        o = r.get("oos") or {}
        print(r["family"], r["status"], r["params"], "OOS sharpe", o.get("sharpe"), "cagr", o.get("cagr"),
              "dd", o.get("max_drawdown"), "trades", o.get("trades"), "fees", o.get("fees_usd"))
    print("benchmarks", {k: (v.get("sharpe"), v.get("cagr"), v.get("max_drawdown")) for k, v in
                         rep["benchmarks_oos"].items()})
    print("study", rep["study_id"], "reused", rep["oos_reused"], "elapsed", rep["elapsed_s"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
