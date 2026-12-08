"""Наблюдение межбиржевого арбитража Gemini ↔ Binance.US на РЕАЛЬНЫХ стаканах (личный режим владельца).

Обе площадки разрешены только для личного использования владельца (market_data/source_policy.py): стаканы не
хранятся и не показываются, сохраняются только сводки — расхождение в б.п., окна, длительности.
Для каждого опроса и символа считаются оба направления (купить на A — продать на B и наоборот) двумя способами:
без комиссий (валовое расхождение) и с реальными комиссиями каждой площадки (Gemini base taker 1,2%,
Binance.US 0,02% для BTC/USD и ETH/USD), без перевода средств (капитал заранее на обеих площадках).
Ничего не отправляется на биржи.
"""
from __future__ import annotations

import time

import numpy as np

from economics.arb_windows import WindowTracker
from economics.arbitrage import LegCosts, cross_exchange

GEMINI_TAKER = 0.012


def evaluate(books: dict, costs: dict, *, max_base: float | None = None) -> dict:
    """books: {площадка: Book}, costs: {площадка: LegCosts}; ровно две площадки. → {направление: {...}}"""
    (va, a), (vb, b) = sorted(books.items())
    out = {}
    for name, buy, sell, cb, cs in ((f"buy_{va}_sell_{vb}", a, b, costs[va], costs[vb]),
                                    (f"buy_{vb}_sell_{va}", b, a, costs[vb], costs[va])):
        gross = cross_exchange(buy, sell, LegCosts(0.0), LegCosts(0.0), vol_per_s=0.0, max_base=max_base,
                               rebalance_by_transfer=False)
        net = cross_exchange(buy, sell, cb, cs, vol_per_s=0.0, max_base=max_base, rebalance_by_transfer=False)
        top = (sell.bids[0][0] - buy.asks[0][0]) / ((sell.bids[0][0] + buy.asks[0][0]) / 2) * 1e4
        out[name] = {"top_gap_bps": round(top, 2), "gross_bps": round(gross.net_bps, 2), "net_bps": round(net.net_bps, 2),
                     "status": net.status, "result": net}
    return out


def watch(fetch_books, costs: dict, *, polls: int, interval_s: float, max_base: float | None = None,
          sleep=time.sleep, clock=time.time) -> dict:
    """fetch_books() → {символ: {площадка: Book}}. Окна и статистика по (символ, направление)."""
    tracker = WindowTracker(max_gap_ms=int(interval_s * 1000 * 3))
    tops: dict[str, list] = {}
    errors = 0
    for i in range(polls):
        ts = int(clock() * 1000)
        try:
            snap = fetch_books()
        except Exception:  # noqa: BLE001 — сбой опроса = пропуск данных
            errors += 1
            snap = None
        for sym, books in (snap or {}).items():
            if len(books) != 2:
                continue
            for d, r in evaluate(books, costs[sym], max_base=max_base).items():
                key = f"{sym}:{d}"
                tracker.observe(key, ts, r["result"])
                tops.setdefault(key, []).append(r["top_gap_bps"])
        if i + 1 < polls:
            sleep(interval_s)
    tracker.finish()
    per = {k: {"polls": len(v), "top_gap_bps_p50": round(float(np.median(v)), 2),
               "top_gap_bps_max": round(float(np.max(v)), 2), "share_top_gap_positive": round(float(np.mean(np.array(v) > 0)), 4)}
           for k, v in tops.items()}
    return {"polls": polls, "interval_s": interval_s, "poll_errors": errors, "directions": per,
            "windows": tracker.summary(exec_latency_ms=int(interval_s * 1000)),
            "note": "снимки стакана REST без времени события биржи; без перевода средств; исполнение не гарантировано"}
