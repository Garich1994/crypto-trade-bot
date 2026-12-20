"""Разметка сделки на графике: что агент увидел, где вошёл, где вышел и почему.

Картина восстанавливается по закрытым свечам теми же правилами стратегий (`strategies.table`), что и при решении:
ничего не сохраняется заранее, поэтому открываются и старые сделки. Если правило на свече решения не повторяется
(у площадки изменились свечи), так и пишется — паттерн не выдумывается. Время свечей — время открытия, секунды.
"""
from __future__ import annotations

import math

import pandas as pd

from signal_desk import engine as E
from signal_desk import strategies as S
from signal_desk.futures import CLOSED, OPEN, scenario_tf

HISTORY = 400                  # свечей до решения: столько же берёт анализ, иначе EMA и ATR разойдутся
BEFORE, AFTER = 70, 30         # свечей на экране до решения и после выхода
MAX_SHOWN = 600
STOP_TOL = 0.004               # расхождение стопа с правилом, при котором стратегия ещё считается той же
GLITCH_TOL = 0.003             # цена выхода дальше 0,3% от диапазона свечи — сбой котировки
DEFAULT_TF = "4h"              # у сделки, открытой вручную, таймфрейма нет
REASON = {"stop": "стоп", "take": "цель", "liquidation": "ликвидация", "вручную": "закрыта вручную"}


def px(x) -> str:
    x = float(x)
    s = f"{x:,.2f}".replace(",", " ") if abs(x) >= 100 else f"{x:.5g}"
    return s.replace(".", ",")


def decision_open_ms(p: dict, step: int) -> int:
    """Открытие свечи решения: из ключа сценария, а если его нет — последняя свеча, закрытая к созданию сделки."""
    created = int(p["created_at_ms"])
    tail = str(p.get("scenario") or "").rsplit(":", 1)[-1]
    if tail.isdigit() and int(tail) % step == 0 and 0 <= created - int(tail) < 2 * step:
        return int(tail) - step
    return created // step * step - step


def window(p: dict, now_ms: int) -> tuple[str, int, int]:
    """(таймфрейм, начало, конец) запроса свечей для сделки."""
    tf = scenario_tf(p.get("scenario")) or DEFAULT_TF
    step = E.TF_MS[tf]
    end = int(p.get("closed_at_ms") or now_ms) + (AFTER + 1) * step
    return tf, decision_open_ms(p, step) - HISTORY * step, min(end, now_ms)


def _strategy(t: pd.DataFrame, i: int, p: dict) -> str | None:
    """Стратегия сделки. У старых сделок её не записывали: берётся та, чей стоп на этой свече совпадает."""
    if i < S.MIN_BARS - 1:
        return None
    known = p.get("strategy")
    for s in ((known,) if known in S.PREFIX else S.SCENARIO_STRATEGIES):
        if not bool(t[f"{S.PREFIX[s]}_{p['side']}"].iat[i]):
            continue
        lv = S.levels_at(t, i, s, p["side"])
        if lv and abs(lv[1] / float(p["stop_price"]) - 1) <= STOP_TOL:
            return s
    return None


def _calm(x: pd.Series, size: float) -> pd.Series:
    """Экстремумы без единичных выбросов котировки: свеча, ушедшая от соседей на 4 обычных размаха, вершиной не считается."""
    med = x.rolling(5, center=True, min_periods=1).median()
    return x.where((x - med).abs() <= 4 * size, med)


def _pattern(t: pd.DataFrame, i: int, s: str, side: str) -> dict:
    """Фигура на графике: ломаная движения, зона и подписи."""
    long = side == "long"
    sec = [int(x) // 1000 for x in t["t"]]
    h, lo, c = t["h"], t["l"], t["c"]
    e20, e50, atr = float(t["e20"].iat[i]), float(t["e50"].iat[i]), float(t["atr"].iat[i])
    if s == "trend_pullback":
        a = max(0, i - 40)
        size = float((h - lo).iloc[a:i + 1].median())
        top_of, low_of = _calm(h, size), _calm(lo, size)
        if long:                                          # откат ищется у свечи решения, начало тренда — до него
            dip = int(lo.iloc[i - 3:i + 1].idxmin())
            base = int(low_of.iloc[a:dip - 1].idxmin())
            top = int(top_of.iloc[base:dip].idxmax())
            pts = [(base, lo.iat[base]), (top, h.iat[top]), (dip, lo.iat[dip]), (i, c.iat[i])]
        else:
            dip = int(h.iloc[i - 3:i + 1].idxmax())
            base = int(top_of.iloc[a:dip - 1].idxmax())
            low = int(low_of.iloc[base:dip].idxmin())
            pts = [(base, h.iat[base]), (low, lo.iat[low]), (dip, h.iat[dip]), (i, c.iat[i])]
        z = [e20, float((lo if long else h).iloc[i - 2:i + 1].agg("min" if long else "max"))]
        boxes = [{"from": sec[i - 2], "to": sec[i], "low": min(z), "high": max(z), "text": ""}]
        labels = ["", "тренд вверх" if long else "тренд вниз", "откат", ""]
        title = "Откат в тренде"
        facts = [f"Тренд {'вверх' if long else 'вниз'}: закрытие {px(c.iat[i])} {'выше' if long else 'ниже'} EMA50 {px(e50)}",
                 f"Откат дошёл до EMA20 {px(e20)}",
                 f"Свеча решения закрылась {'ростом выше' if long else 'падением ниже'} EMA20, RSI {t['rsi'].iat[i]:.0f}"]
        stop_rule = f"за {'минимумом' if long else 'максимумом'} последних 5 свечей"
    elif s == "breakout":
        hi20, lo20 = float(t["hh20"].iat[i]), float(t["ll20"].iat[i])
        level = hi20 if long else lo20
        pts = [(i - 20, level), (i, level)]
        boxes = [{"from": sec[i - 20], "to": sec[i - 1], "low": lo20, "high": hi20, "text": "диапазон 20 свечей"}]
        labels = ["", "пробой"]
        title = "Пробой уровня"
        avg = float(t["v"].iloc[i - 20:i].mean())
        facts = [f"Закрытие {px(c.iat[i])} {'выше' if long else 'ниже'} уровня {px(level)} — экстремума 20 свечей"]
        if avg > 0:
            facts.append(f"Объём свечи в {t['v'].iat[i] / avg:.1f} раза больше среднего".replace(".", ","))
        stop_rule = "за пробитым уровнем"
    else:
        sup, res = float(t["sup40"].iat[i]), float(t["res40"].iat[i])
        edge = sup if long else res
        pts = [(i - 41, edge), (i, edge)]
        boxes = [{"from": sec[i - 41], "to": sec[i], "low": sup, "high": res, "text": "боковик"}]
        labels = ["", "отбой от границы"]
        title = "Отбой от границы боковика"
        facts = [f"Боковик {px(sup)} – {px(res)}",
                 f"Свеча коснулась {'нижней' if long else 'верхней'} границы и закрылась {'ростом' if long else 'падением'}, "
                 f"RSI {t['rsi'].iat[i]:.0f}"]
        stop_rule = "за границей боковика"
    out, seen = [], set()
    for (k, price), text in zip(pts, labels):
        if k in seen:                                     # две вершины на одной свече линия не рисует
            continue
        seen.add(k)
        out.append({"time": sec[k], "price": float(price), "text": text})
    return {"key": s, "title": title, "points": out, "boxes": boxes, "facts": facts, "stop_rule": stop_rule,
            "atr": atr if math.isfinite(atr) else None}


def build(p: dict, rows: list, tf: str) -> dict:
    """Разметка сделки `p` по свечам `rows` таймфрейма `tf`."""
    step = E.TF_MS[tf]
    out = {"tf": tf, "rows": [], "ema20": [], "ema50": [], "pattern": None, "decision": None, "entry": None,
           "exit": None, "steps": [], "warning": None}
    if not rows:
        return {**out, "warning": "Свечи за время сделки недоступны: разметка не построена."}
    t = S.table(E.frame(rows))
    times = [int(x) for x in t["t"]]
    at = decision_open_ms(p, step)
    i = next((k for k in range(len(times) - 1, -1, -1) if times[k] <= at), None)
    agent = p.get("source") == "agent"
    long = p["side"] == "long"
    name = "LONG" if long else "SHORT"
    steps = []
    if agent and i is not None:
        s = _strategy(t, i, p)
        out["decision"] = {"time": times[i] // 1000, "price": float(t["c"].iat[i])}
        if s:
            out["pattern"] = _pattern(t, i, s, p["side"])
            steps.append({"title": out["pattern"]["title"], "lines": out["pattern"]["facts"]})
        else:
            out["warning"] = "Условия стратегии на этой свече по нынешним данным не повторяются: паттерн не нарисован."
    elif not agent:
        steps.append({"title": "Открыта вручную", "lines": ["Паттерна агента у этой сделки нет"]})
    entry, filled = p.get("entry_price"), p.get("filled_at_ms")
    stop, take = float(p["stop_price"]), float(p["take_price"])
    if filled and entry is not None:
        entry = float(entry)
        risk, gain = abs(entry - stop), abs(take - entry)
        out["entry"] = {"time": int(filled) // step * step // 1000, "price": entry, "at_ms": int(filled)}
        rule = f", {out['pattern']['stop_rule']}" if out["pattern"] else ""
        steps.append({"title": f"Вход {name} по {px(entry)}", "at_ms": int(filled),
                      "lines": [f"Стоп {px(stop)} ({risk / entry * 100:.2f}%{rule})".replace(".", ","),
                                f"Цель {px(take)} ({gain / entry * 100:.2f}%), в {gain / risk:.1f} раза дальше стопа"
                                .replace(".", ",") if risk > 0 else f"Цель {px(take)}"]})
        end = int(p.get("closed_at_ms") or times[-1] + step)
        held = t[(t["t"] >= int(filled) // step * step) & (t["t"] < end)]
        if len(held):
            best = (held["h"].max() / entry - 1) if long else (1 - held["l"].min() / entry)
            worst = (held["l"].min() / entry - 1) if long else (1 - held["h"].max() / entry)
            steps.append({"title": "Движение", "lines": [
                f"В сторону сделки до {max(0.0, best) * 100:.2f}%, против — до {abs(min(0.0, worst)) * 100:.2f}%".replace(".", ",")]})
    elif p.get("limit_price") is not None:
        steps.append({"title": f"Лимитная заявка {name} по {px(p['limit_price'])}", "at_ms": int(p["created_at_ms"]),
                      "lines": ["Цена до заявки не дошла, сделки не было" if p["status"] not in (OPEN, "pending_limit")
                                else "Ждёт, пока цена дойдёт до уровня"]})
    if p["status"] == CLOSED and p.get("exit_price") is not None:
        x, bar = float(p["exit_price"]), int(p["closed_at_ms"]) // step * step
        out["exit"] = {"time": bar // 1000, "price": x, "at_ms": int(p["closed_at_ms"]), "reason": p["exit_reason"]}
        steps.append({"title": f"Выход по {px(x)}: {REASON.get(p['exit_reason'], p['exit_reason'])}",
                      "at_ms": int(p["closed_at_ms"]), "lines": []})
        k = next((k for k in range(len(times)) if times[k] == bar), None)
        if k is not None and not (float(t["l"].iat[k]) * (1 - GLITCH_TOL) <= x <= float(t["h"].iat[k]) * (1 + GLITCH_TOL)):
            out["warning"] = (f"Цены {px(x)} на рынке не было: свеча выхода прошла {px(t['l'].iat[k])} – {px(t['h'].iat[k])}. "
                              "Это сбой котировки, а не движение цены. От таких закрытий теперь стоит защита.")
    elif p["status"] == OPEN:
        steps.append({"title": "Позиция открыта", "lines": ["Ждёт стопа или цели"]})
    last = int(p.get("closed_at_ms") or times[-1]) + AFTER * step
    keep = [k for k, x in enumerate(times) if at - BEFORE * step <= x <= last][:MAX_SHOWN]
    out["rows"] = [[times[k], *(float(t[c].iat[k]) for c in ("o", "h", "l", "c", "v"))] for k in keep]
    for key, col in (("ema20", "e20"), ("ema50", "e50")):
        out[key] = [[times[k] // 1000, float(t[col].iat[k])] for k in keep if math.isfinite(float(t[col].iat[k]))]
    out["steps"] = steps
    return out
