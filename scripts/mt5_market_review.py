"""Первый обзор рынков по данным MT5 нашими агентами (только чтение; торговых операций нет).

    C:/Users/apkar/cp-mt5-venv/Scripts/python.exe scripts/mt5_market_review.py [--tf 1h] [--out ~/cp-private/mt5]

Результат (вне git): review-<время>.json и review-<время>.md — нейтральная сводка состояния по инструментам,
межрыночные корреляции, исполнимость при лимитах владельца, оговорки качества данных.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from brokers.mt5.analysis import review  # noqa: E402
from brokers.mt5.client import MT5Client, MT5Unavailable  # noqa: E402
from brokers.mt5.demo_engine import DemoLimits  # noqa: E402

UNIVERSE = ("XAUUSD", "XAGUSD", "XPTUSD", "XPDUSD",                                   # металлы (CFD сервера)
            "EURUSD", "GBPUSD", "USDJPY", "USDCHF", "AUDUSD", "USDCAD", "NZDUSD",       # валюты
            "US500", "AUS200", "ESP35",                                                  # индексы (только котировки)
            "NVDA", "MSFT", "AAPL", "TSLA", "AMZN",                                      # акции (поток задержан)
            "GLD", "SLV", "USO", "BNO", "UNG", "IBIT", "ETHE", "SPY", "QQQ")             # фонды (поток задержан)


def md(rep: dict) -> str:
    L = [f"# Обзор рынков MT5 ({rep['server']}) — {rep['generated_utc']}", "",
         "Только факты о состоянии индикаторов и данных. Не рекомендация и не прогноз. Демо-сервер: котировки этого "
         "сервера. Права на торговлю: нет.", "",
         "| Инструмент | Природа | Поток | Тренд (EMA) | RSI | Волатильность | Score long/short | Совпавшие правила | "
         "Исполнимо при лимитах |", "|---|---|---|---|---|---|---|---|---|"]
    for r in rep["results"]:
        if r.get("status") != "ok":
            L.append(f"| {r['symbol']} | {r['nature']} | {r['feed']} | {r.get('status')} ({r.get('bars')} баров) | | | | | |")
            continue
        ta, sc, rk = r["ta"], r["scanner"], r["risk"]
        L.append(f"| {r['symbol']} | {r['nature']} | {r['feed']} | {ta['trend']} | {ta['rsi']} ({ta['rsi_state']}) | "
                 f"{ta['volatility_state']} (ATR {ta['atr_pct']}%) | {sc['score_long']}/{sc['score_short']} | "
                 f"{', '.join(r['strategy_lab']['rules_matched_last_bar']) or '—'} | "
                 f"{'да' if rk['executable'] else 'нет: ' + '; '.join(rk['why_not'])} |")
    if rep["skipped"]:
        L += ["", "Не проанализировано: " + "; ".join(f"{s['symbol']} — {s['reason']}" for s in rep["skipped"])]
    im = rep["intermarket"]
    if im.get("status") == "ok":
        L += ["", f"## Межрыночные корреляции (дневные доходности, {im['days']} дней)", ""]
        L += [f"- {a} ↔ {b}: {c:+.2f}" for a, b, c in im["strongest"]]
        L += ["", im["note"]]
    return "\n".join(L) + "\n"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--tf", default="1h", choices=("1h", "4h", "1d"))
    ap.add_argument("--out", default=str(Path.home() / "cp-private" / "mt5"))
    a = ap.parse_args()
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    c = MT5Client()
    try:
        st = c.connect()
    except MT5Unavailable as e:
        print(f"[x] {e}")
        return 2
    if st.get("account", {}).get("mode") != "demo":
        print("[!] счёт не демонстрационный — обзор остановлен")
        return 3
    rep = review(c, list(UNIVERSE), tf=a.tf, limits=DemoLimits.owner())
    stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
    (out / f"review-{stamp}.json").write_text(json.dumps(rep, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    text = md(rep)
    (out / f"review-{stamp}.md").write_text(text, encoding="utf-8")
    print(text)
    print(f"Сохранено (вне git): {out / f'review-{stamp}.md'}")
    c.shutdown()
    return 0


if __name__ == "__main__":
    sys.exit(main())
