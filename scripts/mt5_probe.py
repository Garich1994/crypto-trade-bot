"""Проверка MT5 на Windows владельца (вариант A): только чтение данных, никаких торговых операций.

Условия: установлен терминал MetaTrader 5, владелец САМ вошёл в демо-счёт (MetaQuotes-Demo), терминал запущен.
Пароль скрипту не нужен и не запрашивается.

    C:/Users/apkar/cp-mt5-venv/Scripts/python.exe scripts/mt5_probe.py [--out C:/Users/apkar/cp-private/mt5]

Результат: полный каталог символов со спецификациями, проверка приоритетных инструментов (котировка, спред, свечи,
тики), состояние счёта без персональных данных. Файлы — в личной папке вне git (котировки демо-сервера не
публикуются и не коммитятся). В консоль — только счётчики, спреды в пунктах и природа инструментов.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from brokers.mt5.client import MT5Client, MT5Unavailable  # noqa: E402

PRIORITY = ("XAUUSD", "XAGUSD", "XPTUSD", "US500", "US500M", "US30", "NVDA", "AAPL", "TSLA", "MSFT", "AMZN",
            "EURUSD", "GBPUSD", "USDJPY", "USDCHF", "AUDUSD", "USDCAD")
OIL_GAS_HINTS = ("WTI", "BRENT", "UKOIL", "USOIL", "XTI", "XBR", "XNG", "NATGAS", "NGAS", "CL")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=str(Path.home() / "cp-private" / "mt5"))
    ap.add_argument("--path", default=None, help="путь к terminal64.exe, если терминалов несколько")
    a = ap.parse_args()
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    c = MT5Client(path=a.path)
    try:
        st = c.connect()
    except MT5Unavailable as e:
        print(f"[x] {e}")
        print("    Запустите MetaTrader 5, войдите в демо-счёт (Файл → Подключиться к торговому счёту) и повторите.")
        return 2
    acc = st.get("account", {})
    print(f"Терминал: сборка {st['terminal_build']}, подключён {st['connected']}, алготорговля {st['algo_trading_allowed']}")
    print(f"Счёт: …{acc.get('login_tail')} · {acc.get('server')} · {acc.get('company')} · режим {acc.get('mode')} · "
          f"{acc.get('currency')} · плечо 1:{acc.get('leverage')}")
    if acc.get("mode") != "demo":
        print("[!] Счёт НЕ демонстрационный — проверка остановлена (торговые функции в любом случае заблокированы).")
        return 3
    cat = c.catalog()
    by_nature, by_class = {}, {}
    for s in cat:
        by_nature[s["nature"]] = by_nature.get(s["nature"], 0) + 1
        by_class[s["asset_class"]] = by_class.get(s["asset_class"], 0) + 1
    print(f"Каталог: {len(cat)} символов; природа: {by_nature}; классы (по дереву сервера): {by_class}")
    names = {s["name"] for s in cat}
    oil = sorted(n for n in names if any(h in n.upper() for h in OIL_GAS_HINTS))
    targets = [s for s in PRIORITY if s in names] + oil[:6]
    missing = [s for s in PRIORITY if s not in names]
    now = int(time.time())
    checks = []
    for sym in targets:
        row = {"symbol": sym}
        try:
            q = c.quote(sym)
            spec = next(s for s in cat if s["name"] == sym)
            row.update(nature=q.nature, spread_points=spec["spread"], spread_bps=round(q.spread_bps or 0, 2),
                       quote_age_s=round(q.age_s(), 1), contract=spec["trade_contract_size"],
                       vol=(spec["volume_min"], spec["volume_step"], spec["volume_max"]),
                       swap=(spec["swap_long"], spec["swap_short"]))
            try:
                row["bars_1h_5d"] = len(c.candles(sym, "1h", now - 5 * 86400, now))
                row["ticks_10m"] = len(c.ticks(sym, now - 600, now))
            except MT5Unavailable as e:
                row["history"] = str(e)[:80]
        except MT5Unavailable as e:
            row["error"] = str(e)[:100]
        checks.append(row)
        print("  ", json.dumps(row, ensure_ascii=False))
    stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
    (out / f"catalog-{stamp}.json").write_text(json.dumps(cat, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    (out / f"probe-{stamp}.json").write_text(json.dumps({"status": st, "checks": checks, "missing": missing,
                                                         "oil_gas_candidates": oil}, ensure_ascii=False, indent=1,
                                                        default=str), encoding="utf-8")
    print(f"Нет на сервере: {missing or 'всё есть'}; нефть/газ-кандидаты: {oil[:10]}")
    print(f"Сохранено (вне git): {out}")
    c.shutdown()
    return 0


if __name__ == "__main__":
    sys.exit(main())
