"""P0/P1: аудит возможностей торговли MT5 — ТОЛЬКО ЧТЕНИЕ терминала, заявок нет.

1. Таймфреймы M1…W1: глубина истории терминала, ATR, медианный спред, издержки в долях R, риск минимального лота.
2. Тики: поток за последний час, доступность истории тиков 90 дней назад; задержка вызова котировки.
3. Спецификации: независимая проверка стоимости тика (кроссы — через текущий курс).
4. Допущенные стратегии D1: сколько инструментов исполнимо при ДЕЙСТВУЮЩИХ лимитах (номинал ≤ $1000, риск ≈ $33)
   и при ЦЕЛЕВОЙ конфигурации Risk Engine v2 (уровни $10–$100, номинал не задаёт размер).

Результат — JSON в ~/cp-private/mt5/research (котировки и номер счёта в git и в вывод не попадают).
Запуск (venv с MetaTrader5): python scripts/mt5_p1_audit.py
"""
from __future__ import annotations

import json
import math
import sys
import time
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from brokers.mt5 import mtf as M  # noqa: E402
from brokers.mt5 import risk_engine as R  # noqa: E402

SYMS = ["AUDUSD", "EURGBP", "EURJPY", "EURUSD", "GBPJPY", "GBPUSD", "NZDUSD", "USDCAD", "USDCHF", "USDJPY",
        "XAGUSD", "XAUUSD", "XPDUSD", "XPTUSD"]
ADMITTED = {"volatility_breakout": {"stop_atr": 1.5, "rr": 2.5}, "supply_demand": {"stop_atr": 2.5, "rr": 2.5}}
CURRENT = {"risk_target_usd": round(min(1_000_000 * 0.5 / 100, 100 / 3), 2), "max_position_usd": 1000.0}


def atr(r, n=14):
    h, lo, c = r["high"], r["low"], r["close"]
    tr = np.maximum(h[1:] - lo[1:], np.maximum(abs(h[1:] - c[:-1]), abs(lo[1:] - c[:-1])))
    return float(np.mean(tr[-n:]))


def conv_to_usd(m, ccy: str) -> float | None:
    if ccy == "USD":
        return 1.0
    for s, inv in ((f"{ccy}USD", False), (f"USD{ccy}", True)):
        if m.symbol_select(s, True):
            t = m.symbol_info_tick(s)
            if t and t.bid > 0:
                mid = (t.bid + t.ask) / 2
                return 1 / mid if inv else mid
    return None


def main(out_dir: Path) -> dict:
    import MetaTrader5 as m
    tfs = {"1m": m.TIMEFRAME_M1, "5m": m.TIMEFRAME_M5, "15m": m.TIMEFRAME_M15, "30m": m.TIMEFRAME_M30,
           "1h": m.TIMEFRAME_H1, "4h": m.TIMEFRAME_H4, "1d": m.TIMEFRAME_D1, "1w": m.TIMEFRAME_W1}
    if not m.initialize():
        raise SystemExit("терминал MT5 недоступен")
    ti, ai = m.terminal_info(), m.account_info()
    if ai.trade_mode != 0:
        raise SystemExit("счёт не демонстрационный — аудит не выполняется")
    acct = R.Account(ai.currency, float(ai.equity), float(ai.margin), 0.0)
    rep = {"ts_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "orders_sent": 0,
           "terminal": {"maxbars": ti.maxbars, "build": ti.build, "ping_ms": round(ti.ping_last / 1000, 1)},
           "symbols": {}, "strategies": {}}
    lat = []
    for s in SYMS:
        m.symbol_select(s, True)
        info = m.symbol_info(s)
        t0 = time.perf_counter()
        tk = m.symbol_info_tick(s)
        lat.append((time.perf_counter() - t0) * 1000)
        mid = (tk.bid + tk.ask) / 2
        spec = R.SymbolSpec.from_mt5(info, m.order_calc_margin(m.ORDER_TYPE_BUY, s, 1.0, tk.ask) or 0.0)
        per_price = spec.tick_value / spec.tick_size
        row = {"volume_min": spec.volume_min, "volume_step": spec.volume_step,
               "notional_min_lot_usd": round(mid * per_price * spec.volume_min, 1),
               "margin_min_lot_usd": round(spec.margin_per_lot * spec.volume_min, 2),
               "tick_value_check": R.tick_value_check(spec, ai.currency, conv_to_usd(m, spec.currency_profit)),
               "tf": {}}
        d1_atr = None
        for tf, code in tfs.items():
            r = m.copy_rates_from_pos(s, code, 1, min(99_000, ti.maxbars - 1))     # с 1: незакрытый бар пропущен
            if r is None or len(r) < 30:
                row["tf"][M.MT5_NAME[tf]] = {"bars": 0 if r is None else len(r)}
                continue
            a = atr(r)
            sp = r["spread"][-500:]
            sp = sp[sp > 0]
            med = float(np.median(sp)) if len(sp) else None
            row["tf"][M.MT5_NAME[tf]] = {
                "bars": int(len(r)), "first": time.strftime("%Y-%m-%d", time.gmtime(int(r["time"][0]))),
                "atr_pts": round(a / spec.point, 1), "median_spread_pts": med,
                "spread_to_atr_pct": round(100 * med / (a / spec.point), 2) if med else None,
                "minlot_risk_1_5atr_usd": round(1.5 * a * per_price * spec.volume_min, 2)}
            if tf == "1d":
                d1_atr = a
        now = int(time.time())
        tks = m.copy_ticks_range(s, now - 3600, now, m.COPY_TICKS_ALL)
        old = m.copy_ticks_from(s, now - 90 * 86400, 10, m.COPY_TICKS_ALL)
        row["ticks_last_hour"] = 0 if tks is None else int(len(tks))
        row["ticks_90d_ago"] = bool(old is not None and len(old) > 0)
        rep["symbols"][s] = row
        # допущенные стратегии D1: действующие лимиты vs Risk Engine v2 (покупка по ask, стоп k·ATR D1)
        q = R.Quote(tk.bid, tk.ask, 0.0)
        for strat, p in ADMITTED.items():
            dist = p["stop_atr"] * d1_atr
            risk_lot, notional_lot = dist * per_price, tk.ask * per_price
            by = min(CURRENT["risk_target_usd"] / risk_lot, CURRENT["max_position_usd"] / notional_lot)
            vol_now = math.floor(by / spec.volume_step + 1e-9) * spec.volume_step
            cur = {"tradable": vol_now + 1e-12 >= spec.volume_min,
                   "binding": "номинал $1000" if CURRENT["max_position_usd"] / notional_lot < CURRENT["risk_target_usd"]
                   / risk_lot else "риск $33"}
            v2 = {}
            for mode in ("experimental", "validated"):
                req = R.TradeRequest(f"audit:{s}", s, "buy", tk.ask, tk.ask - dist, tk.ask + p["rr"] * dist, mode)
                try:
                    c = R.assess(R.RiskConfig(), req, spec, q, acct)
                    v2[mode] = {k: c[k] for k in ("cap_usd", "volume", "risk_usd", "gross_rr", "net_rr", "cost_in_r", "notional_usd")}
                except R.RiskRefused as e:
                    v2[mode] = {"refused": e.code, "minlot_risk_usd": e.detail.get("minlot_risk_usd")}
            rep["strategies"].setdefault(strat, {})[s] = {"current": cur, "v2": v2}
    m.shutdown()
    rep["tick_call_ms_median"] = round(float(np.median(lat)), 3)
    hist = {}
    probe = {"symbols": rep["symbols"]}
    rep["feasibility"] = M.feasibility_report(probe, hist)["counts"]
    rep["feasibility_detail"] = M.feasibility_report(probe, hist)["by_tf"]
    out_dir.mkdir(parents=True, exist_ok=True)
    p = out_dir / f"p1-audit-{time.strftime('%Y%m%d-%H%M%S')}.json"
    p.write_text(json.dumps(rep, ensure_ascii=False, indent=1), encoding="utf-8")
    rep["path"] = str(p)
    return rep


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    r = main(Path.home() / "cp-private" / "mt5" / "research")
    for strat, d in r["strategies"].items():
        now_ok = [s for s, v in d.items() if v["current"]["tradable"]]
        v2e = [s for s, v in d.items() if "volume" in v["v2"]["experimental"]]
        print(f"{strat}: действующие лимиты — исполнимы {len(now_ok)}/{len(d)}; Risk Engine v2 — {len(v2e)}/{len(d)}")
    print("пригодность таймфреймов:", json.dumps(r["feasibility"], ensure_ascii=False))
    print("заявок отправлено: 0; файл:", r["path"])
