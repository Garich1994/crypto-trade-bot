"""Анализ рынков по данным MT5 существующими агентами — без новых «платформ» и без торговых формулировок.

Цепочка для каждого инструмента (только закрытые свечи, UTC):
  MT5 → `strategy_lab.features.compute` (те же признаки, что у Strategy Lab и сканера)
      → TA-агент: тренд по EMA, RSI, MACD, ATR, полосы Боллинджера, ближайшие уровни (нейтральные формулировки)
      → сканер: Score совпадения с правилами (`score_setup`, формула без изменений) и структура
      → Strategy Lab: какие исследовательские правила совпали на последнем закрытом баре (это НЕ допуск к торговле)
      → риск-менеджер: исполнимость минимального лота при лимитах владельца
      → скептик: оговорки качества данных (демо-сервер, CFD ≠ спот, тиковый объём, задержка потока).
Межрыночный блок: корреляции дневных доходностей между проанализированными инструментами.

Результат — факты и состояния. Цены демо-сервера в отчёте есть (личное использование владельца); в git и 3D не идут.
"""
from __future__ import annotations

import math
import time

import numpy as np
import pandas as pd

from agents.ta_agent import indicators as ind
from agents.ta_agent.analyzer import _macd_state, _rsi_state, _trend_by_ema, _volatility_state, _volume_state
from brokers.mt5.client import MT5Client, MT5Unavailable
from strategy_lab import features as fx
from strategy_lab import strategies as st

AGENTS = ("data_quality", "ta_agent", "scanner_agent", "strategy_lab", "risk_manager", "intermarket_analyst",
          "skeptic")
WARMUP_BARS = 600


def history_days(spec: dict, tf: str) -> int:
    """Сколько суток истории нужно, чтобы получить ≥ ~900 закрытых баров (EMA200 + прогрев)."""
    per_day = {"1h": 24, "4h": 6, "1d": 1}[tf]
    if str(spec.get("path", "")).startswith("Nasdaq"):
        per_day = {"1h": 7, "4h": 2, "1d": 1}[tf] * 5 / 7      # сессия США ~6.5 ч, 5 дней в неделю
    elif spec.get("nature") in ("forex_otc", "cfd"):
        per_day = per_day * 5 / 7
    return int(math.ceil(900 / per_day)) + 3


def _rows(bars: list[dict]) -> list[list]:
    return [[b["open_time_ms"], b["open"], b["high"], b["low"], b["close"], b["tick_volume"]] for b in bars if b["closed"]]


def analyze_symbol(c: MT5Client, spec: dict, *, tf: str = "1h", limits=None, now: int | None = None) -> dict:
    sym = spec["name"]
    now = now or int(c.clock())
    out = {"symbol": sym, "listing_id": spec["listing_id"], "nature": spec["nature"], "tf": tf, "feed": spec["feed"],
           "tradable_on_server": spec["tradable"], "agents": list(AGENTS)}
    bars = c.candles(sym, tf, now - history_days(spec, tf) * 86400, now)
    rows = _rows(bars)
    out["bars"] = len(rows)
    if len(rows) < WARMUP_BARS + 50:
        out["status"] = "insufficient_history"
        return out
    f = fx.compute(rows, sym, tf, warmup=WARMUP_BARS)
    t = len(f) - 1
    if not f.valid[t]:
        out["status"] = "not_warmed_up"
        return out
    close = pd.Series(f.close)
    price = float(f.close[t])
    ml, ma, mh = ind.macd(close, 12, 26, 9)
    bu, bm, bl = ind.bollinger(close, 20, 2.0)
    atr = float(f.atr[t])
    atr_pct = atr / price * 100
    avg_v = float(np.mean(f.volume[-20:]))
    sup = None if np.isnan(f.support[t]) else float(f.support[t])
    res = None if np.isnan(f.resistance[t]) else float(f.resistance[t])
    day_ago = int(np.searchsorted(f.open_time, f.open_time[t] - 86_400_000))
    out["status"] = "ok"
    out["last_bar_utc"] = time.strftime("%Y-%m-%d %H:%M", time.gmtime(f.open_time[t] / 1000))
    out["ta"] = {"close": price, "change_24h_pct": round((price / f.close[day_ago] - 1) * 100, 3) if day_ago < t else None,
                 "trend": _trend_by_ema(price, float(f.ema20[t]), float(f.ema50[t]), float(f.ema200[t])),
                 "rsi": round(float(f.rsi[t]), 1), "rsi_state": _rsi_state(float(f.rsi[t])),
                 "macd_state": _macd_state(float(ml.iloc[-1]), float(ma.iloc[-1]), float(mh.iloc[-1])),
                 "atr": atr, "atr_pct": round(atr_pct, 3),
                 "volatility_state": _volatility_state(atr_pct),          # пороги TA-агента (ATR% бара этого tf)
                 "bollinger": {"upper": float(bu.iloc[-1]), "middle": float(bm.iloc[-1]), "lower": float(bl.iloc[-1])},
                 "support": sup, "resistance": res,
                 "tick_volume_state": _volume_state(float(f.volume[t]), avg_v)}
    sc_long, _ = fx.scanner_score(f, t, "long")
    sc_short, _ = fx.scanner_score(f, t, "short")
    out["scanner"] = {"score_long": sc_long, "score_short": sc_short,
                      "structure": (f.extra.get("structure")[t] or None) if f.extra.get("structure") is not None else None,
                      "note": "баллы совпадения с правилами, не вероятность и не прогноз"}
    matched = []
    for name, s in st.STRATEGIES.items():
        try:
            if bool(s.mask(f, s.params())[t]):
                matched.append(name)
        except Exception:  # noqa: BLE001 — одно правило не ломает анализ
            continue
    out["strategy_lab"] = {"rules_matched_last_bar": matched,
                           "admission": "нет: правила не проверены на истории MT5 (нужно исследование вне выборки)"}
    out["risk"] = execution_feasibility(spec, price, atr, limits)
    out["skeptic"] = caveats(spec)
    return out


def execution_feasibility(spec: dict, price: float, atr: float, limits) -> dict:
    ts, tv, vmin = spec["trade_tick_size"], spec["trade_tick_value"], spec["volume_min"]
    notional = price / ts * tv * vmin if ts and tv else None
    stop_risk = 1.5 * atr / ts * tv * vmin if ts and tv else None
    why = []
    if not spec["tradable"]:
        why.append("торговля символом на сервере выключена")
    if spec["feed"] != "realtime":
        why.append("поток задержан — исполнение запрещено")
    if limits is not None and notional is not None and limits.max_position_usd is not None \
            and notional > limits.max_position_usd:
        why.append(f"минимальный лот {notional:.0f} USD > {limits.max_position_usd:.0f}")
    if limits is not None and stop_risk is not None and limits.max_daily_loss_usd is not None \
            and stop_risk > limits.max_daily_loss_usd:
        why.append(f"стоп 1.5×ATR на минимальном лоте {stop_risk:.0f} USD > {limits.max_daily_loss_usd:.0f}")
    return {"min_lot": vmin, "min_lot_notional_usd": round(notional, 2) if notional else None,
            "stop_1_5_atr_risk_usd": round(stop_risk, 2) if stop_risk else None, "executable": not why, "why_not": why}


def caveats(spec: dict) -> list[str]:
    out = ["цены демо-сервера MetaQuotes-Demo — котировки этого сервера, не рынка в целом"]
    if spec["nature"] == "cfd":
        out.append("CFD сервера: не спот и не фьючерс; своп за перенос через ночь")
    if spec["nature"] == "etf":
        out.append("биржевой фонд: не базовый актив (не индекс, не металл, не нефть)")
    if spec["nature"] in ("forex_otc", "cfd"):
        out.append("объём — тиковый (число изменений цены), не биржевой")
    if spec["feed"] != "realtime":
        out.append(f"поток задержан ≈{spec.get('feed_delay_s', 0) // 60} мин")
    return out


def intermarket(c: MT5Client, symbols: list[str], *, days: int = 120, now: int | None = None) -> dict:
    """Корреляции дневных доходностей (только общие закрытые дни)."""
    now = now or int(c.clock())
    series = {}
    for s in symbols:
        try:
            bars = [b for b in c.candles(s, "1d", now - days * 86400, now) if b["closed"]]
        except MT5Unavailable:
            continue
        if len(bars) >= 30:
            series[s] = pd.Series({time.strftime("%Y-%m-%d", time.gmtime(b["open_time_ms"] / 1000)): b["close"]
                                   for b in bars})
    if len(series) < 2:
        return {"status": "insufficient_data"}
    df = pd.DataFrame(series).dropna()
    rets = np.log(df).diff().dropna()
    corr = rets.corr().round(2)
    pairs = []
    cols = list(corr.columns)
    for i, a in enumerate(cols):
        for b in cols[i + 1:]:
            pairs.append((a, b, float(corr.loc[a, b])))
    pairs.sort(key=lambda x: -abs(x[2]))
    return {"status": "ok", "days": len(rets), "matrix": corr.to_dict(), "strongest": pairs[:10],
            "note": "корреляция прошлых дневных доходностей; не причинность и не прогноз"}


def review(c: MT5Client, symbols: list[str], *, tf: str = "1h", limits=None) -> dict:
    cat = {s["name"]: s for s in c.catalog()}
    now = int(c.clock())
    results, skipped = [], []
    for sym in symbols:
        spec = cat.get(sym)
        if spec is None:
            skipped.append({"symbol": sym, "reason": "нет на сервере"})
            continue
        try:
            r = analyze_symbol(c, spec, tf=tf, limits=limits, now=now)
        except MT5Unavailable as e:
            skipped.append({"symbol": sym, "reason": str(e)[:120]})
            continue
        results.append(r)
    ok = [r["symbol"] for r in results if r.get("status") == "ok"]
    return {"generated_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)), "server": c.server,
            "server_clock": vars(c.server_clock), "tf": tf, "results": results, "skipped": skipped,
            "intermarket": intermarket(c, ok, now=now), "agents": list(AGENTS),
            "trading_permission": "none", "real_money": False}
