"""Общий технический разбор свечей — один и тот же для скриншотов (shot.py) и для живых агентов (tfview.py).

Что считается: структура (вершины и впадины), выносы стопов (liquidity sweep), фигуры (figures.py: двойная вершина
и дно, голова и плечи, флаг, треугольник, чашка с ручкой; не больше двух) и положение цены относительно S1/R1.
Всё описывает уже закрытые свечи, а не прогноз. Размеры заданы в ATR, поэтому правила одинаковы для цен и пикселей.
Без сети и платных сервисов.
"""
from __future__ import annotations

import math

import numpy as np
import pandas as pd

from signal_desk import figures

SWEEP_WICK = 0.4          # тень — не меньше 40% размаха свечи
SWEEP_RECENT = 3          # выносы ищутся среди трёх последних закрытых свечей
SWEEP_LOOKBACK = 60       # уровень, за которым стояли стопы, — свинг не старше 60 свечей
VOL_SPIKE = 1.5           # объём свечи не меньше 1,5 среднего за 20 предыдущих
NEAR_ATR = 0.5            # у уровня: ближе 0,5 ATR ...
NEAR_SHARE = 0.2          # ... или в крайней пятой части диапазона S1–R1


def _swings(h: np.ndarray, lo: np.ndarray, win: int) -> tuple[list, list]:
    hs, ls = [], []
    for i in range(win, len(h) - win):
        if h[i] == h[i - win:i + win + 1].max():
            hs.append((i, float(h[i])))
        if lo[i] == lo[i - win:i + win + 1].min():
            ls.append((i, float(lo[i])))
    return hs, ls


def sweeps(df: pd.DataFrame, atr: float, *, win: int = 3, recent: int = SWEEP_RECENT) -> list[dict]:
    """Выносы стопов на последних `recent` свечах, сначала самый свежий.

    Вынос сверху: верхняя тень ≥ 40% свечи, максимум выше прежнего локального максимума, который до этой свечи
    никто не пробивал, а закрытие — обратно ниже него. Вынос снизу — зеркально. bias: +1 — снизу (в пользу LONG),
    −1 — сверху (в пользу SHORT). volume: True — всплеск объёма, None — объёма нет (скриншот)."""
    o, h, lo, c = (df[k].to_numpy(dtype=float) for k in ("o", "h", "l", "c"))
    v = df["v"].to_numpy(dtype=float) if "v" in df else np.zeros(len(c))
    n = len(c)
    if n < 2 * win + 5 or not atr or not math.isfinite(atr):
        return []
    hs, ls = _swings(h, lo, win)
    out = []
    for i in range(n - 1, max(n - 1 - recent, 2 * win), -1):
        rng = h[i] - lo[i]
        if rng <= 0:
            continue
        upper, lower = h[i] - max(o[i], c[i]), min(o[i], c[i]) - lo[i]
        base = v[max(0, i - 20):i]
        vol = None if not base.size or base.mean() <= 0 or v[i] <= 0 else bool(v[i] >= VOL_SPIKE * base.mean())
        for s, wick, pts in ((-1, upper, hs), (1, lower, ls)):
            if wick < SWEEP_WICK * rng:
                continue
            best = None
            for j, p in pts:
                if not (i - SWEEP_LOOKBACK <= j and j + win < i):
                    continue
                between = h[j + 1:i] if s < 0 else lo[j + 1:i]
                if s < 0 and h[i] > p > c[i] and (between.size == 0 or between.max() <= p):
                    best = p if best is None else max(best, p)
                if s > 0 and lo[i] < p < c[i] and (between.size == 0 or between.min() >= p):
                    best = p if best is None else min(best, p)
            if best is not None:
                out.append({"index": i, "bias": s, "level": float(best), "extreme": float(h[i] if s < 0 else lo[i]),
                            "wick_share": round(float(wick / rng), 2), "volume": vol, "age": n - 1 - i})
    return out


def structure(tp: list) -> dict:
    """Структура по точкам разворота: растут ли вершины и впадины."""
    hs, ls = [p[1] for p in tp if p[2] > 0], [p[1] for p in tp if p[2] < 0]
    if len(hs) < 2 or len(ls) < 2:
        return {"dir": 0, "text": "разворотов мало, структура не определена"}
    up, dn = hs[-1] > hs[-2], ls[-1] > ls[-2]
    if up and dn:
        return {"dir": 1, "text": "вершины и впадины растут — восходящая структура"}
    if not up and not dn:
        return {"dir": -1, "text": "вершины и впадины снижаются — нисходящая структура"}
    return {"dir": 0, "text": "вершины " + ("растут" if up else "снижаются") + ", впадины " + ("растут" if dn else "снижаются")
            + " — структура смешанная"}


def position(price: float, supports: list, resistances: list, atr: float) -> dict:
    """Где цена: у S1, у R1 или в середине диапазона («ждать»). supports/resistances — от ближнего к дальнему."""
    s1 = next((x for x in supports if x is not None and x < price), None)
    r1 = next((x for x in resistances if x is not None and x > price), None)
    span = (r1 - s1) if s1 is not None and r1 is not None else None
    near = max(NEAR_ATR * atr, NEAR_SHARE * span) if span else NEAR_ATR * atr
    if s1 is not None and price - s1 <= near and (r1 is None or price - s1 <= r1 - price):
        return {"zone": "S1", "level": s1, "text": "у поддержки S1"}
    if r1 is not None and r1 - price <= near:
        return {"zone": "R1", "level": r1, "text": "у сопротивления R1"}
    if span:
        return {"zone": "mid", "level": None, "text": "в середине диапазона S1–R1 — ждать"}
    return {"zone": "open", "level": None,
            "text": "уровня " + ("выше" if r1 is None else "ниже") + " цены нет — ориентир по ближнему уровню"}


def read(df: pd.DataFrame, atr: float, supports: list, resistances: list, *, win: int = 3) -> dict:
    """Полный разбор: структура, выносы, фигуры, положение цены. df — столбцы o, h, l, c (v — если есть)."""
    h, lo = df["h"].to_numpy(dtype=float), df["l"].to_numpy(dtype=float)
    tp = figures.turns(h, lo, figures.TURN_ATR * atr) if atr and math.isfinite(atr) else []
    st = structure(tp)
    figs = figures.find(df, atr)
    price = float(df["c"].iat[-1])
    out = {"structure": st, "sweeps": sweeps(df, atr, win=win), "figures": figs,
           "position": position(price, supports, resistances, atr), "turns": tp}
    out["figures_text"] = ("; ".join(f["title"] for f in figs) if figs else
                           "явной фигуры нет" + (", боковик" if st["dir"] == 0 else ""))
    return out


def sweep_text(s: dict, fmt=None) -> str:
    """«Вынос стопов снизу под 45 800 (тень 62%, всплеск объёма)». fmt — формат цены; None — без цены."""
    where = "снизу под" if s["bias"] > 0 else "сверху над"
    lvl = f" {fmt(s['level'])}" if fmt else " локальным " + ("минимумом" if s["bias"] > 0 else "максимумом")
    extra = [f"тень {s['wick_share'] * 100:.0f}%"]
    if s["volume"]:
        extra.append("всплеск объёма")
    ago = "на последней свече" if s["age"] == 0 else f"{s['age']} св. назад"
    return f"Вынос стопов {where}{lvl}, закрытие вернулось в диапазон ({', '.join(extra)}; {ago})"


def compact(r: dict, fmt) -> dict:
    """Короткая сводка для снимка монеты (без индексов свечей)."""
    return {"structure": r["structure"]["text"], "structure_dir": r["structure"]["dir"],
            "sweep": ({"bias": r["sweeps"][0]["bias"], "level": r["sweeps"][0]["level"],
                       "text": sweep_text(r["sweeps"][0], fmt)} if r["sweeps"] else None),
            "figures": [{"title": f["title"], "status": f["status"], "bias": f["bias"]} for f in r["figures"]],
            "figures_text": r["figures_text"], "position": r["position"]["zone"],
            "position_text": r["position"]["text"]}


def short(c: dict | None) -> str | None:
    """Одна короткая строка сводки (до 80 знаков) для карточки агента."""
    if not c:
        return None
    parts = [{1: "структура ↑", -1: "структура ↓"}.get(c.get("structure_dir"), "структура смешанная")]
    if c.get("sweep"):
        parts.append("вынос стопов " + ("снизу" if c["sweep"]["bias"] > 0 else "сверху"))
    if c.get("figures"):
        parts.append(c["figures"][0]["title"].lower())
    parts.append({"S1": "у S1", "R1": "у R1", "mid": "середина S1–R1 — ждать"}.get(c.get("position"), ""))
    out = ", ".join(p for p in parts if p)
    return out if len(out) <= 80 else out[:79] + "…"
