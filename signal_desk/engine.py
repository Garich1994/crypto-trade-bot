"""Движок решений: сводка по каждому таймфрейму и решение LONG / WAIT на 15M с контекстом старших таймфреймов.

Вход — закрытые свечи `{tf: [[open_ms, o, h, l, c, v], ...]}` на момент решения (без заглядывания вперёд).
Никаких баллов и «процентов уверенности»: решение — результат последовательных проверок, каждая видна в `checks`.

Правило `mtf15_pullback` v1 — ЭКСПЕРИМЕНТАЛЬНОЕ (не проверено на истории и вперёд):
1. Данные: хватает свечей на всех таймфреймах, последняя закрытая 15M не старше 2 интервалов.
2. Контекст 4H: тренд вверх (цена выше EMA50, EMA20 выше EMA50, EMA50 не падает); 1D не в нисходящем тренде.
   4H вниз — WAIT: короткая позиция на споте не моделируется (виртуального инструмента для short нет).
3. 1H: не нисходящий тренд и RSI < 70.
4. 15M, последняя закрытая свеча: возврат над EMA20, пробой максимума 20 свечей, бычье поглощение или молот
   над EMA50; гистограмма MACD положительная или растёт; объём не ниже 0.8 среднего за 20 свечей.
5. 5M: цена выше EMA20 и не дальше 1 ATR(5M) от неё (не догонять).
6. Уровни: стоп — под последним минимумом-свингом 15M (−0.2 ATR), в пределах 0.7…3 ATR(15M); цель — ближайшее
   сопротивление 1H/4H не ближе 1.5R (если сопротивление ближе — WAIT; если выше нет — 3R).
7. R:R до издержек ≥ лимита владельца (SAFETY_MIN_RR, по умолчанию 1.5) и цель покрывает издержки круга
   (комиссия Gemini taker базового уровня с двух сторон + половина спреда + задержка).
"""
from __future__ import annotations

import math
import os

import numpy as np
import pandas as pd

from agents.ta_agent import indicators as I
from agents.ta_agent.analyzer import _macd_state, _rsi_state, _trend_by_ema, _volatility_state, _volume_state
from agents.scanner_agent.scanner import _detect_structure

STRATEGY, VERSION = "mtf15_pullback", "v1"
VALIDATION = {"status": "experimental",
              "text": "ЭКСПЕРИМЕНТАЛЬНОЕ правило: не проверено на истории вне выборки и вперёд; результаты демоконтура "
                      "не подтверждают прибыльность"}
TFS = ("5m", "15m", "1h", "4h", "1d")
TF_MS = {"5m": 300_000, "15m": 900_000, "1h": 3_600_000, "4h": 14_400_000, "1d": 86_400_000}
MIN_BARS = {"5m": 120, "15m": 250, "1h": 250, "4h": 210, "1d": 210}
MAIN_TF = "15m"
VALID_MS = 10 * 60_000          # срок действия решения: столько же ждёт исполнение (desk.MAX_DECISION_AGE_MS)
LATENCY_BPS = 2.0                 # задержка решение → заявка (как ExecModel симулятора)
DEFAULT_SPREAD_BPS = 10.0         # если живой котировки нет
STRUCT_NAMES = {"20-day breakout": "пробой максимума 20 свечей", "bull flag": "бычий флаг",
                "MA20 reclaim": "возврат над SMA20", "oversold bounce": "отскок из перепроданности"}


def taker_fee() -> float:
    from economics.fees import GEMINI
    return float(GEMINI.base.taker)


def min_rr() -> float:
    try:
        v = float(os.environ.get("SAFETY_MIN_RR", "1.5"))
    except ValueError:
        return 1.5
    return v if math.isfinite(v) and v >= 1.5 else 1.5            # лимит владельца можно только ужесточить


def frame(rows: list) -> pd.DataFrame:
    df = pd.DataFrame([r[:6] for r in rows], columns=["t", "o", "h", "l", "c", "v"])
    return df.astype({"t": "int64", "o": float, "h": float, "l": float, "c": float, "v": float}).reset_index(drop=True)


def aggregate(rows_1h: list, tf: str = "4h", now_ms: int | None = None) -> list:
    """Свечи 4H (UTC 00/04/08/…) из закрытых 1H: только полные интервалы (4 свечи подряд) и закрытые к now_ms."""
    step, out, cur = TF_MS[tf], [], None
    for r in sorted(rows_1h, key=lambda x: x[0]):
        b = int(r[0]) // step * step
        if cur is None or cur[0] != b:
            if cur is not None:
                out.append(cur)
            cur = [b, r[1], r[2], r[3], r[4], r[5], 1, int(r[0])]
        elif int(r[0]) == cur[7] + TF_MS["1h"]:
            cur[2], cur[3], cur[4], cur[5], cur[6], cur[7] = max(cur[2], r[2]), min(cur[3], r[3]), r[4], cur[5] + r[5], \
                cur[6] + 1, int(r[0])
        else:
            cur[6] = -99                                            # дыра внутри интервала — интервал неполный
    if cur is not None:
        out.append(cur)
    k = step // TF_MS["1h"]
    return [x[:6] for x in out if x[6] == k and (now_ms is None or x[0] + step <= now_ms)]


def swings(df: pd.DataFrame, window: int, lookback: int = 200) -> tuple[list, list]:
    """[(индекс, цена)] локальных максимумов и минимумов в окне ±window (та же логика, что indicators.swing_levels)."""
    d = df.tail(lookback)
    h, lo, base = d["h"].to_numpy(), d["l"].to_numpy(), len(df) - len(d)
    hs, ls = [], []
    for i in range(window, len(d) - window):
        if h[i] == h[i - window:i + window + 1].max():
            hs.append((base + i, float(h[i])))
        if lo[i] == lo[i - window:i + window + 1].min():
            ls.append((base + i, float(lo[i])))
    return hs, ls


def structure(df: pd.DataFrame, window: int) -> tuple[int, str]:
    hs, ls = swings(df, window, 150)
    if len(hs) < 2 or len(ls) < 2:
        return 0, "недостаточно свингов"
    hh, hl = hs[-1][1] > hs[-2][1], ls[-1][1] > ls[-2][1]
    if hh and hl:
        return 1, "восходящая (выше максимум и выше минимум)"
    if not hh and not hl:
        return -1, "нисходящая (ниже максимум и ниже минимум)"
    return 0, "смешанная"


def candle_patterns(df: pd.DataFrame) -> list[str]:
    if len(df) < 2:
        return []
    o1, c1 = df["o"].iat[-2], df["c"].iat[-2]
    o, h, lo, c = (df[k].iat[-1] for k in ("o", "h", "l", "c"))
    rng, body = h - lo, abs(c - o)
    out = []
    if rng <= 0:
        return out
    up_w, lo_w = h - max(o, c), min(o, c) - lo
    if c1 < o1 and c > o and o <= c1 and c >= o1:
        out.append("бычье поглощение")
    if c1 > o1 and c < o and o >= c1 and c <= o1:
        out.append("медвежье поглощение")
    if body <= 0.1 * rng:
        out.append("доджи")
    elif lo_w >= 2 * body and up_w <= body:
        out.append("молот")
    elif up_w >= 2 * body and lo_w <= body:
        out.append("падающая звезда")
    return out


def _iso(ms: int) -> str:
    import time as _t
    return _t.strftime("%Y-%m-%d %H:%M UTC", _t.gmtime(ms / 1000))


def _f(x, nd=6):
    try:
        x = float(x)
    except (TypeError, ValueError):
        return None
    return round(x, nd) if math.isfinite(x) else None


def summary(df: pd.DataFrame, tf: str) -> dict:
    """Сводка таймфрейма: тренд, EMA, RSI, MACD, ATR, волатильность, объём, уровни, структура, паттерны."""
    if len(df) < 30:
        return {"tf": tf, "status": "insufficient", "bars": len(df), "reason": f"мало закрытых свечей: {len(df)}"}
    c, h, lo, v = df["c"], df["h"], df["l"], df["v"]
    e20, e50, e200 = I.ema(c, 20), I.ema(c, 50), I.ema(c, 200)
    r = I.rsi(c)
    ml, al, hist = I.macd(c)
    a = I.atr(h, lo, c)
    price = float(c.iat[-1])
    atr_pct = float(a.iat[-1]) / price * 100 if price else 0.0
    avg_v = float(v.iloc[-21:-1].mean()) if len(v) > 21 else float(v.mean())
    slope50 = float(e50.iat[-1] - e50.iat[-6]) if len(e50) > 6 else 0.0
    up = price > e50.iat[-1] and e20.iat[-1] > e50.iat[-1] and slope50 >= 0
    dn = price < e50.iat[-1] and e20.iat[-1] < e50.iat[-1] and slope50 <= 0
    win = 3 if tf in ("5m", "15m") else 5
    hs, ls = swings(df, win)
    sup, res = I.nearest_support_resistance([x[1] for x in hs], [x[1] for x in ls], price)
    sdir, slabel = structure(df, win)
    patterns = candle_patterns(df)
    st = _detect_structure(c, r)
    if st:
        patterns.append(STRUCT_NAMES.get(st, st))
    if r.iat[-1] >= 70:
        patterns.append("RSI в зоне перекупленности")
    elif r.iat[-1] <= 30:
        patterns.append("RSI в зоне перепроданности")
    if avg_v > 0 and v.iat[-1] / avg_v >= 2:
        patterns.append("всплеск объёма ×2+")
    return {"tf": tf, "status": "ok", "bars": len(df), "last_open_ms": int(df["t"].iat[-1]),
            "last_close_ms": int(df["t"].iat[-1]) + TF_MS[tf], "price": _f(price),
            "trend_dir": 1 if up else (-1 if dn else 0),
            "trend": _trend_by_ema(price, e20.iat[-1], e50.iat[-1], e200.iat[-1]) if len(df) >= 200 else
            ("восходящий по EMA20/50" if up else "нисходящий по EMA20/50" if dn else "смешанный") + " (EMA200: мало свечей)",
            "ema": {"20": _f(e20.iat[-1]), "50": _f(e50.iat[-1]), "200": _f(e200.iat[-1]) if len(df) >= 200 else None},
            "rsi": _f(r.iat[-1], 2), "rsi_state": _rsi_state(float(r.iat[-1])),
            "macd": {"line": _f(ml.iat[-1]), "avg": _f(al.iat[-1]), "hist": _f(hist.iat[-1]),
                     "hist_prev": _f(hist.iat[-2]), "state": _macd_state(ml.iat[-1], al.iat[-1], hist.iat[-1])},
            "atr": _f(a.iat[-1]), "atr_pct": _f(atr_pct, 3), "volatility": _volatility_state(atr_pct),
            "volume_ratio": _f(v.iat[-1] / avg_v, 2) if avg_v > 0 else None,
            "volume": _volume_state(float(v.iat[-1]), avg_v),
            "support": _f(sup), "resistance": _f(res),
            "swing_highs": [_f(x[1]) for x in hs[-6:]], "swing_lows": [_f(x[1]) for x in ls[-6:]],
            "structure_dir": sdir, "structure": slabel, "patterns": patterns}


def costs(spread_bps: float | None, spread_source: str | None = None, *, fee: float | None = None,
          venue: str | None = None) -> dict:
    """Издержки круга. Спред: `live` — котировка площадки в момент решения; без котировки или в истории —
    ПРЕДПОЛОЖЕНИЕ (DEFAULT_SPREAD_BPS), исторического спреда у нас нет, и текущий спред за исторический не выдаётся.
    `fee`/`venue` — комиссия taker и название другой площадки (по умолчанию Gemini ActiveTrader, базовый уровень)."""
    fee = taker_fee() if fee is None else float(fee)
    known = spread_bps is not None and math.isfinite(spread_bps)
    sp = max(0.0, float(spread_bps)) if known else DEFAULT_SPREAD_BPS
    src = spread_source or ("live" if known else "assumption")
    slip = (sp / 2 + LATENCY_BPS) / 1e4
    return {"fee_side": fee, "slip_side": round(slip, 6), "round_trip": round(2 * (fee + slip), 6),
            "spread_bps": round(sp, 2), "spread_known": known and src == "live", "spread_source": src,
            "assumption": src != "live",
            "source": (venue or "Gemini ActiveTrader") + ", базовый уровень (taker); проскальзывание = ½ спреда + задержка 2 б.п." +
                      ("" if src == "live" else f"; спред {sp:g} б.п. — ПРЕДПОЛОЖЕНИЕ (исторического спреда нет)")}


def _check(checks: list, step: str, ok: bool, text: str) -> bool:
    checks.append({"step": step, "ok": bool(ok), "text": text})
    return bool(ok)


def decide(symbol: str, frames: dict, *, now_ms: int, spread_bps: float | None = None, tradable: bool = True,
           spread_source: str | None = None) -> dict:
    """Решение по последней закрытой свече 15M. `frames[tf]` — DataFrame закрытых свечей на момент now_ms."""
    ctx = {tf: summary(frames[tf], tf) if tf in frames and len(frames[tf]) else
           {"tf": tf, "status": "missing", "bars": 0, "reason": "нет данных"} for tf in TFS}
    m = frames.get(MAIN_TF)
    bar_close = int(m["t"].iat[-1]) + TF_MS[MAIN_TF] if m is not None and len(m) else now_ms // TF_MS[MAIN_TF] * TF_MS[MAIN_TF]
    cst = costs(spread_bps, spread_source)
    out = {"decision_id": f"{symbol}:{STRATEGY}:{VERSION}:{bar_close}", "symbol": symbol, "tf": MAIN_TF,
           "strategy": STRATEGY, "version": VERSION, "validation": VALIDATION, "bar_close_ms": bar_close,
           "created_at_ms": int(now_ms), "valid_until_ms": bar_close + VALID_MS, "action": "WAIT",
           "status": "WAIT", "entry": None, "entry_zone": None, "stop": None,
           "take": None, "rr_gross": None, "rr_net": None, "costs": cst, "reasons": [], "cancel": [],
           "patterns": {tf: ctx[tf].get("patterns", []) for tf in TFS}, "short_setup": False, "tradable": tradable,
           "checks": [], "context": ctx,
           "data": {"source": "Gemini spot · личный режим владельца · только закрытые свечи",
                    "tfs": {tf: {"bars": ctx[tf].get("bars", 0), "last_close_ms": ctx[tf].get("last_close_ms"),
                                 "age_min": round((now_ms - ctx[tf]["last_close_ms"]) / 60000, 1)
                                 if ctx[tf].get("last_close_ms") else None,
                                 "derived": "собрано из закрытых 1H" if tf == "4h" else None} for tf in TFS}}}
    ch, why = out["checks"], out["reasons"]

    def wait(text: str, status: str = "WAIT") -> dict:
        why.append(text)
        out["status"] = status
        return out

    # 1. данные
    short = [f"{tf}: {ctx[tf].get('bars', 0)} < {MIN_BARS[tf]}" for tf in TFS if ctx[tf].get("bars", 0) < MIN_BARS[tf]]
    if not _check(ch, "данные", not short, "достаточно закрытых свечей на всех таймфреймах" if not short else
                  "недостаточно свечей: " + ", ".join(short)):
        return wait("Недостаточно данных: " + ", ".join(short) + " — решение не принимается", "NO DATA")
    age = now_ms - bar_close
    if not _check(ch, "актуальность", age <= 2 * TF_MS[MAIN_TF], f"последняя закрытая 15M — {age / 60000:.0f} мин назад"):
        return wait(f"Данные 15M устарели ({age / 60000:.0f} мин) — решение не принимается", "NO DATA")
    c4, c1d, c1h, c15, c5 = ctx["4h"], ctx["1d"], ctx["1h"], ctx["15m"], ctx["5m"]
    # 2. контекст
    if c4["trend_dir"] == -1:
        _check(ch, "контекст 4H", False, "4H: нисходящий тренд")
        bear15 = c15["trend_dir"] == -1 or "медвежье поглощение" in c15["patterns"] or "падающая звезда" in c15["patterns"]
        out["short_setup"] = bool(bear15)
        return wait("4H в нисходящем тренде" + (" и 15M подтверждает снижение" if bear15 else "") +
                    ": LONG против тренда не рассматривается; короткая позиция на споте не моделируется "
                    "(виртуального инструмента для short нет)")
    if not _check(ch, "контекст 4H", c4["trend_dir"] == 1, f"4H: {c4['trend']}"):
        return wait("Контекст 4H без выраженного восходящего тренда — нет преимущества для LONG")
    if not _check(ch, "контекст 1D", c1d["trend_dir"] != -1, f"1D: {c1d['trend']}"):
        return wait("1D в нисходящем тренде — LONG против дневного тренда не рассматривается")
    # 3. 1H
    if not _check(ch, "1H", c1h["trend_dir"] != -1 and (c1h["rsi"] or 0) < 70,
                  f"1H: {c1h['trend']}, RSI {c1h['rsi']}"):
        return wait("1H: нисходящий тренд или перегрев (RSI ≥ 70)")
    # 4. триггер 15M
    f15 = frames[MAIN_TF]
    e20 = I.ema(f15["c"], 20)
    close, prev = float(f15["c"].iat[-1]), float(f15["c"].iat[-2])
    trig = []
    if prev < e20.iat[-2] and close > e20.iat[-1]:
        trig.append("возврат над EMA20 (15M)")
    if close > float(f15["c"].iloc[-21:-1].max()):
        trig.append("пробой максимума 20 свечей (15M)")
    if close > (c15["ema"]["50"] or math.inf):
        trig += [p + " над EMA50 (15M)" for p in c15["patterns"] if p in ("бычье поглощение", "молот")]
    if not _check(ch, "триггер 15M", bool(trig), ", ".join(trig) if trig else "нет триггера на последней свече"):
        return wait("15M: нет триггера (возврат над EMA20, пробой 20 свечей, бычье поглощение или молот над EMA50)")
    mh, mhp = c15["macd"]["hist"] or 0, c15["macd"]["hist_prev"] or 0
    vr = c15["volume_ratio"] or 0
    if not _check(ch, "подтверждение 15M", (mh > 0 or mh > mhp) and vr >= 0.8,
                  f"гистограмма MACD {mh:+.4g} (было {mhp:+.4g}), объём ×{vr}"):
        return wait("15M: триггер без подтверждения (MACD не растёт или объём ниже 0.8 среднего)")
    # 5. 5M
    f5 = frames["5m"]
    e5, a5 = float(I.ema(f5["c"], 20).iat[-1]), float(I.atr(f5["h"], f5["l"], f5["c"]).iat[-1])
    c5p = float(f5["c"].iat[-1])
    if not _check(ch, "5M", c5p > e5, f"5M: цена {c5p:.6g}, EMA20 {e5:.6g}"):
        return wait("5M: цена ниже EMA20 — уточнение не подтверждает")
    if not _check(ch, "5M: не догонять", c5p - e5 <= a5, f"5M: отрыв от EMA20 {(c5p - e5) / a5 if a5 else 0:.2f} ATR"):
        return wait("5M: цена ушла от EMA20 дальше 1 ATR — ждать отката, не догонять")
    # 6. уровни
    a15 = float(I.atr(f15["h"], f15["l"], f15["c"]).iat[-1])
    entry = close
    _, lows = swings(f15, 3, 60)
    below = [p for i, p in lows if p < entry]
    stop = (below[-1] - 0.2 * a15) if below else entry - 1.5 * a15
    if entry - stop < 0.7 * a15:
        stop = entry - 1.0 * a15
    risk = entry - stop
    if not _check(ch, "стоп", risk <= 3 * a15, f"стоп {stop:.6g}: {risk / a15:.2f} ATR(15M), {risk / entry * 100:.2f}%"):
        return wait("Ближайший минимум-свинг 15M дальше 3 ATR — стоп слишком широкий", "BLOCKED BY RISK")
    res = sorted({x for tf in ("1h", "4h") for x in (ctx[tf].get("swing_highs") or []) if x and x > entry})
    blocking = [x for x in res if x < entry + 1.5 * risk]
    if not _check(ch, "сопротивление", not blocking,
                  f"ближайшее сопротивление 1H/4H {blocking[0]:.6g} ближе 1.5R" if blocking else
                  "до 1.5R сопротивлений 1H/4H нет"):
        return wait(f"Сопротивление {blocking[0]:.6g} ближе 1.5R — потенциал движения меньше риска")
    take = res[0] if res else entry + 3 * risk
    rr = (take - entry) / risk
    c = cst["round_trip"] * entry
    rr_net = (take - entry - c) / (risk + c)
    out.update(entry=_f(entry), entry_zone=[_f(max(stop + 0.5 * risk, min(entry, float(e20.iat[-1])))), _f(entry)],
               stop=_f(stop), take=_f(take), rr_gross=_f(rr, 2), rr_net=_f(rr_net, 2))
    out["cancel"] = [f"закрытие 15M ниже стопа {stop:.6g} до исполнения",
                     f"цена выше {entry + 0.5 * a15:.6g} до исполнения — не догонять",
                     f"решение действует {VALID_MS // 60000} мин после закрытия свечи (до " + _iso(bar_close + VALID_MS)
                     + "); позже не исполняется",
                     "4H сменил тренд на нисходящий"]
    if not _check(ch, "R:R до издержек", rr >= min_rr(), f"R:R {rr:.2f} (лимит владельца ≥ {min_rr():.1f})"):
        return wait(f"R:R {rr:.2f} ниже лимита владельца {min_rr():.1f}", "BLOCKED BY RISK")
    if not _check(ch, "издержки", take - entry > c,
                  f"цель {(take / entry - 1) * 100:.2f}% против издержек круга {cst['round_trip'] * 100:.2f}%; "
                  f"R:R после издержек {rr_net:.2f}"):
        return wait(f"Цель {(take / entry - 1) * 100:.2f}% не покрывает издержки круга {cst['round_trip'] * 100:.2f}% "
                    "(комиссия Gemini базового уровня с двух сторон и спред) — сделка заведомо убыточна", "BLOCKED BY COSTS")
    out["action"], out["status"] = "LONG", "LONG SETUP"
    why += [f"4H: {c4['trend']}; 1D: {c1d['trend']}", f"1H: {c1h['trend']}, RSI {c1h['rsi']}",
            "15M: " + ", ".join(trig), f"5M: цена над EMA20 в пределах 1 ATR",
            f"стоп под минимумом-свингом 15M, цель — " + ("сопротивление 1H/4H" if res else "3R (выше сопротивлений нет)")]
    if rr_net < 1:
        why.append(f"ВНИМАНИЕ: после издержек R:R {rr_net:.2f} < 1 — комиссии съедают большую часть преимущества")
    if not tradable:
        why.append("Монета только для анализа: демоисполнение — BTC, ETH, SOL")
    return out


# ---------------------------------------------------------------- D1-правила Crypto Shadow (предрегистрация v2)
def d1_rules(rows_1d: list) -> list[dict]:
    """Состояние предрегистрированных D1-правил на последней закрытой дневной свече (только показ)."""
    try:
        from strategy_lab import crypto_shadow as cs
    except ImportError:
        return []
    b = [{"t": int(r[0]), "o": r[1], "h": r[2], "l": r[3], "c": r[4], "v": r[5]} for r in rows_1d]
    out = []
    for rule in cs.RULES:
        sig = cs._signals(rule, b) if len(b) > 120 else []
        last = sig[-1] if sig else None
        on_last = bool(last and last[0] == len(b) - 1)
        out.append({"rule": rule.name, "title": rule.title, "version": cs.VERSION,
                    "condition_on_last_bar": on_last,
                    "last_condition_ms": b[last[0]]["t"] + TF_MS["1d"] if last else None,
                    "stop_distance": _f(last[1]) if last else None,
                    "text": (f"условие LONG на закрытии последней дневной свечи: исполнение по открытию следующего дня, "
                             f"стоп на {last[1]:.6g} ниже входа") if on_last else "условия на последней дневной свече нет",
                    "validation": "предрегистрировано (Crypto Shadow v2); наблюдение вперёд с 2026-12-12; подтверждения нет"})
    return out


def frames_asof(rows: dict, now_ms: int) -> dict:
    """Срез закрытых свечей на момент now_ms (для replay): свеча берётся, если закрылась не позже now_ms."""
    out = {}
    for tf, rs in rows.items():
        k = [r for r in rs if int(r[0]) + TF_MS[tf] <= now_ms]
        out[tf] = frame(k[-400:]) if k else frame([])
    return out


def chart_levels(s: dict) -> list[dict]:
    lv = []
    if s.get("support"):
        lv.append({"price": s["support"], "kind": "support", "title": "поддержка"})
    if s.get("resistance"):
        lv.append({"price": s["resistance"], "kind": "resistance", "title": "сопротивление"})
    return lv


__all__ = ["decide", "summary", "aggregate", "frame", "frames_asof", "d1_rules", "costs", "TFS", "TF_MS", "VALID_MS", "np"]
