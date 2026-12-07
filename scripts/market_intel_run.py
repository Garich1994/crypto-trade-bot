#!/usr/bin/env python3
"""Прогон Market Intelligence на локальной истории (research, оператор). Ничего не показывает пользователям.

  python scripts/market_intel_run.py --symbols BTCUSDT,ETHUSDT --tf 4h [--as-of 2026-12-07] [--bars 3000]

Источник — локальное хранилище MDE (`data/market_data.db`, Binance Vision spot), допускается только при разрешении
research в обеих Source Policy. Гипотезы записываются в `data/market_intel.db` (журнал оператора). Это НЕ проверка
гипотез: период истории не резервируется и не расходуется; проверка — только перспективная (≥ 90 дней).
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import datetime, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from backtest_engine.data import series_from_candles, tf_ms  # noqa: E402
from market_intel import director, hypotheses  # noqa: E402


def ms(s: str) -> int:
    fmt = "%Y-%m-%dT%H:%M" if "T" in s else "%Y-%m-%d"
    return int(datetime.strptime(s, fmt).replace(tzinfo=timezone.utc).timestamp() * 1000)


def owner_id() -> int:
    raw = os.environ.get("OWNER_TELEGRAM_IDS", "").split(",")[0].strip()
    return int(raw) if raw.isdigit() else 0


def compact(rep: dict) -> dict:
    out = {"as_of": datetime.fromtimestamp(rep["as_of_ms"] / 1000, timezone.utc).isoformat(), "tf": rep["tf"],
           "excluded": rep["excluded"], "trading_permission": rep["trading_permission"], "symbols": {}}
    for sym, row in rep["symbols"].items():
        v, lq, rg, an = (row.get(k, {}) for k in ("volatility", "liquidity", "regime", "anomalies"))
        out["symbols"][sym] = {
            "data_status": rg.get("data_status"), "regime": rg.get("regime"), "flags": rg.get("flags"),
            "trend": rg.get("trend"), "confidence": rg.get("confidence"),
            "rv_annual": v.get("realized_vol_annual"), "rv_percentile": v.get("rv_percentile"),
            "atr_pct": v.get("atr_pct"), "clustering": v.get("clustering"),
            "turnover_percentile": lq.get("turnover_percentile"), "amihud": lq.get("amihud_illiquidity"),
            "order_book": lq.get("order_book", {}).get("status"),
            "anomalies": [{k: a[k] for k in ("kind", "confidence", "z", "detail")} for a in an.get("items", [])]}
    c = rep["correlation"]
    out["correlation"] = {k: c.get(k) for k in ("status", "avg_corr", "avg_corr_prev", "market_factor_share",
                                                "clusters", "turnover_concentration_hhi", "largest_changes")}
    out["pattern_breaks"] = [{k: b[k] for k in ("symbol", "confidence", "detail")} for b in rep["pattern_breaks"]]
    out["macro"], out["news"], out["onchain"] = (rep[k].get("status") for k in ("macro", "news", "onchain"))
    out["hypotheses"] = rep["hypotheses"]
    out["hypothesis_family_size"] = rep.get("hypothesis_family_size")
    out["resources"] = rep["resources"]
    out["events"] = {"total": len(rep["events"]),
                     "by_type": {t: sum(1 for e in rep["events"] if e["type"] == t)
                                 for t in sorted({e["type"] for e in rep["events"]})}}
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--symbols", default="BTCUSDT,ETHUSDT,SOLUSDT,BNBUSDT,XRPUSDT,ADAUSDT")
    ap.add_argument("--tf", default="4h")
    ap.add_argument("--as-of", default=None, help="YYYY-MM-DD или YYYY-MM-DDTHH:MM (UTC); по умолчанию — сейчас")
    ap.add_argument("--bars", type=int, default=3000)
    a = ap.parse_args()
    from market_data import source_policy
    from market_data.history import HistoryStore
    source_policy.check("binance", "research", "spot")
    as_of = ms(a.as_of) if a.as_of else int(time.time() * 1000)
    start = as_of - (a.bars + 5) * tf_ms(a.tf)
    hs = HistoryStore(os.environ.get("MDE_DB_PATH") or os.path.join(ROOT, "data", "market_data.db"))
    ser = {}
    for sym in a.symbols.upper().split(","):
        candles = hs.query("binance", "spot", sym, a.tf, start, as_of, as_of_ms=as_of)
        if candles:
            ser[sym] = series_from_candles(candles, sym, a.tf, label="historical", source="binance")
        else:
            print(f"{sym}: нет данных в хранилище")
    book = hypotheses.HypothesisBook(os.environ.get("MI_DB_PATH") or os.path.join(ROOT, "data", "market_intel.db"))
    rep = director.run(ser, as_of_ms=as_of, owner_user_id=owner_id(), tf=a.tf, book=book,
                       limits=director.Limits(max_bars=a.bars))
    print(json.dumps(compact(rep), ensure_ascii=False, indent=1, default=str))
    return 0


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    sys.exit(main())
