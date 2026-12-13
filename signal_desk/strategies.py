"""Аналитические стратегии по одному таймфрейму: три направления и простое базовое правило для сравнения.

Все правила причинные: значение на свече i зависит только от закрытых свечей ≤ i (EMA, RSI, ATR — рекурсивные;
окна — только по прошлым свечам). `table(df)` считает признаки сразу по всей серии: последняя строка — анализ live,
каждая строка — шаг исторической проверки. Это одна и та же функция, поэтому проверка на истории и live не расходятся.

Параметры зафиксированы до исторической проверки (v1) и после неё не подбирались. Все стратегии — ЭКСПЕРИМЕНТАЛЬНЫЕ.
SHORT SETUP — аналитический сценарий: короткая позиция на споте не открывается, реального инструмента для неё нет.
"""
from __future__ import annotations

import math

import numpy as np
import pandas as pd

from agents.ta_agent import indicators as I

MAX_HOLD = 48                       # свечей: выход по закрытию, если ни стоп, ни цель не достигнуты
HORIZON = 12                        # свечей: горизонт оценки направления (качество прогноза)
MIN_BARS = 150                      # меньше — EMA50 не устоялась, анализ не строится
RISK_ATR = (0.5, 3.0)               # допустимая ширина стопа в ATR
MIN_RR = 1.5                        # минимальный R:R до издержек (лимит владельца не ниже 1.5)
MIN_RR_NET = 1.0                    # после издержек выигрыш при цели должен быть не меньше убытка при стопе

STRATEGIES = {
    "trend_pullback": {
        "version": "v1", "title": "Trend Pullback", "kind": "trend",
        "text": "Продолжение тренда после коррекции к EMA20",
        "long": ["тренд вверх: закрытие выше EMA50, EMA20 выше EMA50, EMA50 не ниже, чем 5 свечей назад",
                 "коррекция: минимум последних 3 свечей коснулся зоны EMA20 (не дальше 0.25 ATR над ней)",
                 "возобновление: свеча закрылась ростом, выше EMA20 и выше предыдущего закрытия",
                 "RSI(14) от 40 до 70"],
        "short": ["тренд вниз: закрытие ниже EMA50, EMA20 ниже EMA50, EMA50 не выше, чем 5 свечей назад",
                  "коррекция: максимум последних 3 свечей коснулся зоны EMA20 (не дальше 0.25 ATR под ней)",
                  "возобновление: свеча закрылась падением, ниже EMA20 и ниже предыдущего закрытия",
                  "RSI(14) от 30 до 60"],
        "levels": "стоп — за экстремумом последних 5 свечей ± 0.2 ATR; цель — 2R"},
    "breakout": {
        "version": "v1", "title": "Breakout", "kind": "breakout",
        "text": "Пробой значимого уровня (экстремум 20 свечей) с подтверждением объёмом и закрытием",
        "long": ["закрытие выше максимума 20 предыдущих свечей",
                 "объём свечи не ниже 1.5 среднего за 20 предыдущих",
                 "закрытие в верхних 30% диапазона свечи"],
        "short": ["закрытие ниже минимума 20 предыдущих свечей",
                  "объём свечи не ниже 1.5 среднего за 20 предыдущих",
                  "закрытие в нижних 30% диапазона свечи"],
        "levels": "стоп — за пробитым уровнем на 0.5 ATR; цель — 2R"},
    "range_reversal": {
        "version": "v1", "title": "Reversal / Range", "kind": "range",
        "text": "Отбой от границы диапазона при плоской EMA50",
        "long": ["боковик: EMA50 за 10 свечей сместилась не больше чем на 0.5 ATR",
                 "диапазон 40 свечей (без 2 последних) шириной не меньше 3 ATR",
                 "минимум свечи у нижней границы (не дальше 0.25 ATR), закрытие не ниже границы, свеча ростом",
                 "RSI(14) не выше 45"],
        "short": ["боковик: EMA50 за 10 свечей сместилась не больше чем на 0.5 ATR",
                  "диапазон 40 свечей (без 2 последних) шириной не меньше 3 ATR",
                  "максимум свечи у верхней границы (не дальше 0.25 ATR), закрытие не выше границы, свеча падением",
                  "RSI(14) не ниже 55"],
        "levels": "стоп — за границей и экстремумом свечи на 0.3 ATR; цель — середина диапазона"},
    "baseline_ema_cross": {
        "version": "v1", "title": "Базовое правило: пересечение EMA20/EMA50", "kind": "baseline", "baseline": True,
        "text": "Простое базовое правило для сравнения (не показывается как сценарий)",
        "long": ["EMA20 пересекла EMA50 снизу вверх на последней свече"],
        "short": ["EMA20 пересекла EMA50 сверху вниз на последней свече"],
        "levels": "стоп — 1.5 ATR; цель — 2R"},
}
SCENARIO_STRATEGIES = ("trend_pullback", "breakout", "range_reversal")
VALIDATION_TEXT = "ЭКСПЕРИМЕНТАЛЬНОЕ: параметры заданы до проверки; прибыльность не подтверждена"


def table(df: pd.DataFrame) -> pd.DataFrame:
    """Признаки и условия всех стратегий на каждой свече (только прошлое и текущая закрытая свеча)."""
    o, h, lo, c, v = (df[k].astype(float).reset_index(drop=True) for k in ("o", "h", "l", "c", "v"))
    e20, e50 = I.ema(c, 20), I.ema(c, 50)
    a = I.atr(h, lo, c)
    r = I.rsi(c)
    t = pd.DataFrame({"t": df["t"].astype("int64").to_numpy(), "o": o, "h": h, "l": lo, "c": c, "v": v,
                      "e20": e20, "e50": e50, "atr": a, "rsi": r})
    slope5, slope10 = e50 - e50.shift(5), e50 - e50.shift(10)
    hh20, ll20 = h.shift(1).rolling(20).max(), lo.shift(1).rolling(20).min()
    vavg = v.shift(1).rolling(20).mean()
    rng = (h - lo).replace(0, np.nan)
    pos = (c - lo) / rng
    low3, high3 = lo.rolling(3).min(), h.rolling(3).max()
    low5, high5 = lo.rolling(5).min(), h.rolling(5).max()
    sup, res = lo.shift(2).rolling(40).min(), h.shift(2).rolling(40).max()
    bull, bear = c > o, c < o
    # Trend Pullback
    t["tp_long"] = ((c > e50) & (e20 > e50) & (slope5 >= 0) & (low3 <= e20 + 0.25 * a) & bull & (c > e20)
                    & (c > c.shift(1)) & r.between(40, 70))
    t["tp_long_stop"] = low5 - 0.2 * a
    t["tp_short"] = ((c < e50) & (e20 < e50) & (slope5 <= 0) & (high3 >= e20 - 0.25 * a) & bear & (c < e20)
                     & (c < c.shift(1)) & r.between(30, 60))
    t["tp_short_stop"] = high5 + 0.2 * a
    # Breakout
    vol_ok = (vavg > 0) & (v >= 1.5 * vavg)
    t["bo_long"] = (c > hh20) & vol_ok & (pos >= 0.7)
    t["bo_long_stop"] = hh20 - 0.5 * a
    t["bo_short"] = (c < ll20) & vol_ok & (pos <= 0.3)
    t["bo_short_stop"] = ll20 + 0.5 * a
    # Reversal / Range
    flat = slope10.abs() <= 0.5 * a
    wide = (res - sup) >= 3 * a
    t["rr_long"] = flat & wide & (lo <= sup + 0.25 * a) & (c >= sup) & bull & (r <= 45)
    t["rr_long_stop"] = np.minimum(lo, sup) - 0.3 * a
    t["rr_short"] = flat & wide & (h >= res - 0.25 * a) & (c <= res) & bear & (r >= 55)
    t["rr_short_stop"] = np.maximum(h, res) + 0.3 * a
    t["rr_mid"] = (sup + res) / 2
    t["sup40"], t["res40"], t["hh20"], t["ll20"] = sup, res, hh20, ll20
    # базовое правило
    up_x = (e20 > e50) & (e20.shift(1) <= e50.shift(1))
    dn_x = (e20 < e50) & (e20.shift(1) >= e50.shift(1))
    t["bl_long"], t["bl_short"] = up_x, dn_x
    t["bl_long_stop"], t["bl_short_stop"] = c - 1.5 * a, c + 1.5 * a
    t.loc[: MIN_BARS - 1, [k for k in t.columns if k.endswith(("_long", "_short"))]] = False
    return t


PREFIX = {"trend_pullback": "tp", "breakout": "bo", "range_reversal": "rr", "baseline_ema_cross": "bl"}


def levels_at(t: pd.DataFrame, i: int, strategy: str, direction: str) -> tuple[float, float, float] | None:
    """(вход-ориентир, стоп, цель) на свече i: вход — закрытие свечи, исполнение — по открытию следующей."""
    p = PREFIX[strategy]
    entry = float(t["c"].iat[i])
    stop = float(t[f"{p}_{direction}_stop"].iat[i])
    if not (math.isfinite(entry) and math.isfinite(stop)):
        return None
    risk = entry - stop if direction == "long" else stop - entry
    if risk <= 0:
        return None
    if strategy == "range_reversal":
        take = float(t["rr_mid"].iat[i])
    else:
        take = entry + 2 * risk if direction == "long" else entry - 2 * risk
    # цель и стоп обязаны быть положительными и по нужную сторону от входа; иначе сценария нет
    # (короткая позиция с широким стопом давала отрицательную цель, например TRUMP −0.569)
    if stop <= 0 or not math.isfinite(take) or take <= 0:
        return None
    if (take <= entry) if direction == "long" else (take >= entry):
        return None
    return entry, stop, take


def assess(entry: float, stop: float, take: float, atr: float, direction: str, cost_side: float) -> dict:
    """Проверка риска и издержек: статус SETUP / BLOCKED BY RISK / BLOCKED BY COSTS и R:R до и после издержек."""
    sgn = 1 if direction == "long" else -1
    risk, reward = sgn * (entry - stop), sgn * (take - entry)
    cost = cost_side * (entry + take)                     # круг: вход и выход (комиссия + проскальзывание)
    rr = reward / risk if risk > 0 else -math.inf
    rr_net = (reward - cost) / (risk + cost_side * (entry + stop)) if risk > 0 else -math.inf
    risk_atr = risk / atr if atr > 0 else math.inf
    setup = "LONG SETUP" if direction == "long" else "SHORT SETUP"
    if not (RISK_ATR[0] <= risk_atr <= RISK_ATR[1]):
        st, why = "BLOCKED BY RISK", f"стоп {risk_atr:.2f} ATR — вне допустимых {RISK_ATR[0]}…{RISK_ATR[1]} ATR"
    elif rr < MIN_RR:
        st, why = "BLOCKED BY RISK", f"R:R {rr:.2f} ниже {MIN_RR}"
    elif rr_net < MIN_RR_NET:
        st, why = "BLOCKED BY COSTS", (f"после издержек круга {2 * cost_side * 100:.2f}% R:R {rr_net:.2f} < "
                                       f"{MIN_RR_NET:.0f} — комиссии съедают преимущество")
    else:
        st, why = setup, f"R:R {rr:.2f} до издержек, {rr_net:.2f} после"
    return {"status": st, "why": why, "rr": _r(rr, 2), "rr_net": _r(rr_net, 2), "risk_atr": _r(risk_atr, 2),
            "risk_pct": _r(risk / entry * 100, 3), "reward_pct": _r(reward / entry * 100, 3)}


def _px(x, sig: int = 8):
    """Цена с 8 значащими цифрами. Округление до 6 знаков обнуляло цены долей цента (PEPE 3.65e-06 → 4e-06)."""
    try:
        x = float(x)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(x) or x == 0:
        return x if math.isfinite(x) else None
    return float(f"{x:.{sig}g}")


def _r(x, nd=6):
    try:
        x = float(x)
    except (TypeError, ValueError):
        return None
    return round(x, nd) if math.isfinite(x) else None


def evaluate_last(t: pd.DataFrame, cost_side: float, strategies=SCENARIO_STRATEGIES) -> list[dict]:
    """Сценарии на последней закрытой свече: для каждой стратегии и направления — статус, вход, отмена, цель."""
    i = len(t) - 1
    out = []
    if i < MIN_BARS - 1:
        return out
    atr = float(t["atr"].iat[i])
    for s in strategies:
        p, meta = PREFIX[s], STRATEGIES[s]
        for d in ("long", "short"):
            fired = bool(t[f"{p}_{d}"].iat[i])
            row = {"strategy": s, "version": meta["version"], "title": meta["title"], "direction": d,
                   "conditions": meta[d], "levels_rule": meta["levels"], "validation": VALIDATION_TEXT,
                   "fired": fired}
            if fired:
                lv = levels_at(t, i, s, d)
                if lv is None:
                    row.update(status="BLOCKED BY RISK",
                               why="уровни не построены: стоп или цель не с той стороны входа либо не положительны")
                else:
                    e, st, tk = _px(lv[0]), _px(lv[1]), _px(lv[2])     # уровни округляются до того, что сохраняется
                    row.update(entry=e, stop=st, take=tk, **assess(e, st, tk, atr, d, cost_side))
            else:
                row.update(status="WAIT", why="условия не выполнены на последней закрытой свече",
                           watch=_watch(t, i, s, d))
            out.append(row)
    return out


def _watch(t: pd.DataFrame, i: int, s: str, d: str) -> str:
    """Что должно произойти для сценария (ориентир по текущим значениям, без прогноза)."""
    e20, a = float(t["e20"].iat[i]), float(t["atr"].iat[i])
    if s == "trend_pullback":
        return (f"тренд {'вверх' if d == 'long' else 'вниз'} по EMA20/50, откат к EMA20 ≈ {e20:.6g} и закрытие "
                f"{'ростом выше' if d == 'long' else 'падением ниже'} неё")
    if s == "breakout":
        lv = float(t["hh20" if d == "long" else "ll20"].iat[i])
        return (f"закрытие {'выше' if d == 'long' else 'ниже'} {lv:.6g} (экстремум 20 свечей) с объёмом ≥1.5 среднего")
    lv = float(t["sup40" if d == "long" else "res40"].iat[i])
    return (f"боковик и тест {'нижней' if d == 'long' else 'верхней'} границы ≈ {lv:.6g} (±{0.25 * a:.4g}) с "
            f"разворотной свечой")


# ---------------------------------------------------------------- исход по последующим закрытым свечам
def simulate(bars: list, direction: str, stop: float, take: float, max_hold: int = MAX_HOLD) -> dict:
    """Исход сценария по свечам ПОСЛЕ свечи сценария: вход по открытию первой, затем первое касание стопа или цели.
    Одна свеча касается обоих — считается стоп (консервативно); гэп за уровень — выход по открытию.
    Через max_hold свечей — выход по закрытию. bars: [[open_ms, o, h, l, c, v], ...]."""
    if not bars:
        return {"outcome": "pending"}
    long = direction == "long"
    entry = float(bars[0][1])
    if (long and (entry <= stop or entry >= take)) or (not long and (entry >= stop or entry <= take)):
        return {"outcome": "no_entry", "entry": entry, "why": "открытие следующей свечи уже за стопом или целью"}
    for k, b in enumerate(bars[:max_hold]):
        o, h, lo, c = float(b[1]), float(b[2]), float(b[3]), float(b[4])
        if long:
            if k and o <= stop:
                return _res(entry, o, "stop", b, k)
            if lo <= stop:
                return _res(entry, stop, "stop", b, k)
            if k and o >= take:
                return _res(entry, o, "target", b, k)
            if h >= take:
                return _res(entry, take, "target", b, k)
        else:
            if k and o >= stop:
                return _res(entry, o, "stop", b, k)
            if h >= stop:
                return _res(entry, stop, "stop", b, k)
            if k and o <= take:
                return _res(entry, o, "target", b, k)
            if lo <= take:
                return _res(entry, take, "target", b, k)
    if len(bars) >= max_hold:
        return _res(entry, float(bars[max_hold - 1][4]), "time", bars[max_hold - 1], max_hold - 1)
    return {"outcome": "pending", "entry": entry}


def _res(entry, exit_px, why, bar, k) -> dict:
    return {"outcome": why, "entry": entry, "exit": float(exit_px), "exit_bar_open_ms": int(bar[0]), "bars": k + 1}


def r_multiple(direction: str, entry: float, stop: float, exit_px: float, cost_side: float = 0.0) -> float:
    """Результат в R (риск = расстояние от фактического входа до стопа). cost_side > 0 — после издержек."""
    if direction == "long":
        risk = entry - stop
        return (exit_px * (1 - cost_side) - entry * (1 + cost_side)) / risk if risk > 0 else math.nan
    risk = stop - entry
    return (entry * (1 - cost_side) - exit_px * (1 + cost_side)) / risk if risk > 0 else math.nan
