"""Проверка MT5 на Windows владельца: только чтение данных, никаких торговых операций.

Условия: установлен терминал MetaTrader 5, владелец САМ вошёл в демо-счёт (MetaQuotes-Demo), терминал запущен.
Пароль скрипту не нужен и не запрашивается.

    C:/Users/apkar/cp-mt5-venv/Scripts/python.exe scripts/mt5_probe.py [--out C:/Users/apkar/cp-private/mt5]

Что проверяется:
- счёт демонстрационный (иначе остановка);
- полный каталог символов со спецификациями (природа из режима расчёта, режим торговли, поток realtime/delayed);
- доступность классов: золото, серебро, нефть, газ, индексы, акции, валюты, криптовалюты — с честной природой
  (CFD сервера, биржевой фонд, акция; «нет на сервере» — тоже результат);
- котировки, спреды, свечи 1h/1d, тики за 10 минут, фактические сессии по 5-минутным свечам;
- измеренная задержка потока акций (во время сессии США);
- исполнимость минимального лота при лимитах владельца (номинал ≤ 1000 USD, возраст котировки ≤ 60 с).

Файлы — в личной папке вне git (котировки демо-сервера не публикуются). В консоль — счётчики, спреды в пунктах,
природа и выводы; цены не печатаются.
"""
from __future__ import annotations

import argparse
import json
import statistics
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from brokers.mt5.client import MT5Client, MT5Unavailable  # noqa: E402
from brokers.mt5.demo_engine import DemoLimits  # noqa: E402

#: классы, о которых спросил владелец: (подсказки CFD/спот у сервера, биржевые фонды-заменители)
CLASSES = {
    "gold": (("XAUUSD", "XAUEUR", "XAUAUD"), ("GLD", "IAU", "GLDM")),
    "silver": (("XAGUSD", "XAGEUR"), ("SLV", "SIVR")),
    "platinum_palladium": (("XPTUSD", "XPDUSD"), ("PPLT", "PALL")),
    "oil": (("XTIUSD", "XBRUSD", "USOIL", "UKOIL", "WTI", "BRENT", "CL"), ("USO", "BNO")),
    "gas": (("XNGUSD", "NATGAS", "NGAS"), ("UNG", "BOIL")),
    "crypto": (("BTCUSD", "ETHUSD", "LTCUSD", "XRPUSD", "SOLUSD"), ("IBIT", "FBTC", "ETHA", "ETHE")),
}
FX_FOCUS = ("EURUSD", "GBPUSD", "USDJPY", "USDCHF", "AUDUSD", "USDCAD", "NZDUSD", "EURGBP", "EURJPY")
STOCKS_FOCUS = ("NVDA", "AAPL", "TSLA", "MSFT", "AMZN", "META", "GOOGL")
INDEX_FOCUS = ("US500", "US30", "USTEC", "NAS100", "DE40", "UK100", "JP225", "AUS200", "FRA40", "ESP35", "HK50")


def group(spec: dict) -> str:
    return str(spec.get("path") or "").split("\\")[0]


def summarize_catalog(cat: list[dict]) -> dict:
    out: dict = {}
    for s in cat:
        g = out.setdefault(group(s), {"symbols": 0, "tradable": 0, "nature": {}, "feed": s["feed"]})
        g["symbols"] += 1
        g["tradable"] += bool(s["tradable"])
        g["nature"][s["nature"]] = g["nature"].get(s["nature"], 0) + 1
    return out


def min_lot_notional(spec: dict, price: float | None) -> float | None:
    ts, tv, vmin = spec.get("trade_tick_size"), spec.get("trade_tick_value"), spec.get("volume_min")
    if not (price and ts and tv and vmin):
        return None
    return price / ts * tv * vmin


def check_symbol(c: MT5Client, spec: dict, limits: DemoLimits, now: int) -> dict:
    sym = spec["name"]
    row = {"symbol": sym, "nature": spec["nature"], "group": group(spec), "trade_mode": spec["trade_mode_label"],
           "feed": spec["feed"], "contract": spec["trade_contract_size"],
           "volume": (spec["volume_min"], spec["volume_step"], spec["volume_max"]),
           "swap_long_short": (spec["swap_long"], spec["swap_short"]), "stops_level": spec["trade_stops_level"],
           "currency_profit": spec["currency_profit"]}
    try:
        q = c.quote(sym)
    except MT5Unavailable as e:
        row["quote"] = f"нет: {e}"
        return row
    row.update(spread_points=spec["spread"], spread_bps=round(q.spread_bps or 0, 2), quote_age_s=round(q.age_s(now * 1000), 1),
               _bid=q.bid, _ask=q.ask)
    n = min_lot_notional(spec, q.ask)
    row["min_lot_notional_usd"] = round(n, 2) if n is not None else None
    reasons = []
    if not spec["tradable"]:
        reasons.append("торговля символом на сервере выключена (только котировки)")
    if spec["feed"] != "realtime":
        reasons.append("поток задержан")
    if n is not None and limits.max_position_usd is not None and n > limits.max_position_usd:
        reasons.append(f"минимальный лот {n:.0f} USD > лимита владельца {limits.max_position_usd:.0f}")
    row["executable_under_owner_limits"] = not reasons
    row["why_not"] = reasons
    try:
        row["bars_1h_30d"] = len(c.candles(sym, "1h", now - 30 * 86400, now))
        row["bars_1d_2y"] = len(c.candles(sym, "1d", now - 730 * 86400, now))
        row["ticks_10m"] = len(c.ticks(sym, now - 600, now))
    except MT5Unavailable as e:
        row["history"] = str(e)[:100]
    return row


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
    print(f"Терминал: сборка {st['terminal_build']}, подключён {st['connected']}, кнопка «Алготорговля» "
          f"{'включена' if st['algo_trading_allowed'] else 'выключена'}")
    print(f"Счёт: …{acc.get('login_tail')} · {acc.get('server')} · режим {acc.get('mode')} · {acc.get('currency')} · "
          f"плечо 1:{acc.get('leverage')}")
    if acc.get("mode") != "demo":
        print("[!] Счёт НЕ демонстрационный — проверка остановлена.")
        return 3
    clock = c.server_clock
    print(f"Часовой пояс сервера: UTC{clock.offset_s / 3600:+.1f} ч ({clock.basis})" if clock.offset_s is not None
          else "Часовой пояс сервера: неизвестен (рынок форекс закрыт?) — свечи не будут сохранены как UTC")
    limits = DemoLimits.owner()
    cat = c.catalog()
    by_name = {s["name"]: s for s in cat}
    groups = summarize_catalog(cat)
    print(f"Каталог: {len(cat)} символов")
    for g, v in sorted(groups.items(), key=lambda kv: -kv[1]["symbols"]):
        print(f"   {g:<10} {v['symbols']:>6} симв., торгуемых {v['tradable']:>6}, поток {v['feed']}, природа {v['nature']}")

    now = int(time.time())
    # доступность классов
    availability = {}
    for cls, (cfd_hints, etf_hints) in CLASSES.items():
        direct = [n for n in cfd_hints if n in by_name]
        funds = [n for n in etf_hints if n in by_name]
        availability[cls] = {"server_instruments": [(n, by_name[n]["nature"], by_name[n]["trade_mode_label"]) for n in direct],
                             "funds": [(n, by_name[n]["nature"], by_name[n]["feed"]) for n in funds]}
    idx = [s for s in cat if group(s) == "Indexes"]
    availability["indices"] = {"server_instruments": [(s["name"], s["nature"], s["trade_mode_label"]) for s in idx]}
    stocks = [s for s in cat if "\\stock\\" in "\\" + str(s["path"]).lower() + "\\"]
    availability["stocks"] = {"count": len(stocks), "tradable": sum(s["tradable"] for s in stocks),
                              "feed": sorted({s["feed"] for s in stocks})}
    fx = [s for s in cat if group(s) == "Forex"]
    availability["forex"] = {"count": len(fx), "tradable": sum(s["tradable"] for s in fx)}
    print("Доступность классов:")
    for k, v in availability.items():
        print(f"   {k:<18} {json.dumps(v, ensure_ascii=False)[:230]}")

    # котировки, спреды, история, исполнимость
    targets = (list(FX_FOCUS) + [n for _, (d, f) in CLASSES.items() for n in d + f] + list(STOCKS_FOCUS)
               + list(INDEX_FOCUS))
    seen, checks = set(), []
    for sym in targets:
        if sym in by_name and sym not in seen:
            seen.add(sym)
            row = check_symbol(c, by_name[sym], limits, now)
            checks.append(row)
            pub = {k: v for k, v in row.items() if not k.startswith("_")}
            print("  ", json.dumps(pub, ensure_ascii=False)[:400])

    # измеренная задержка потока акций (во время сессии США: 14:30–21:00 UTC)
    lags = []
    for sym in STOCKS_FOCUS:
        if sym in by_name:
            t = c.mt5.symbol_info_tick(sym)
            if t is not None and t.time and clock.offset_s is not None:
                lags.append(time.time() - (t.time - clock.offset_s))
    lag = {"median_s": round(statistics.median(lags)) if lags else None, "n": len(lags),
           "note": "во время сессии США; вне сессии — это возраст последней сделки, а не задержка"}
    print(f"Задержка потока акций (медиана по {lag['n']}): {lag['median_s']} с")

    sessions = {}
    for sym in ("EURUSD", "XAUUSD", "NVDA", "GLD", "USO"):
        if sym in by_name:
            try:
                sessions[sym] = c.observed_sessions(sym, days=10)
            except MT5Unavailable as e:
                sessions[sym] = {"error": str(e)[:100]}
    for sym, s in sessions.items():
        days = s.get("days") or []
        print(f"   сессии {sym}: " + "; ".join(f"{d['weekday']} {d['first_utc']}–{d['last_utc']}" for d in days[-5:]))

    executable = [r["symbol"] for r in checks if r.get("executable_under_owner_limits")]
    print(f"Исполнимо при лимитах владельца (номинал ≤ {limits.max_position_usd:.0f} USD, поток realtime): "
          f"{executable or 'ничего'}")
    stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
    (out / f"catalog-{stamp}.json").write_text(json.dumps(cat, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    (out / f"probe-{stamp}.json").write_text(json.dumps(
        {"status": st, "groups": groups, "availability": availability, "checks": checks, "stock_feed_lag": lag,
         "sessions": sessions, "owner_limits": vars(limits), "executable_under_owner_limits": executable},
        ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    print(f"Сохранено (вне git): {out}")
    c.shutdown()
    return 0


if __name__ == "__main__":
    sys.exit(main())
