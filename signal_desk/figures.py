"""Графические фигуры по свечам: двойная вершина и дно, голова и плечи, треугольник, клин, канал, флаг, чашка с ручкой.

Фигура — это описание уже случившегося движения по точкам разворота, а не прогноз. Размеры заданы в ATR, поэтому
правила одинаковы для цен и для пикселей картинки. Ищутся только фигуры, которые ещё не отменены последними свечами.
"""
from __future__ import annotations

import numpy as np
import pandas as pd

TURN_ATR = 2.0                 # разворот — движение от экстремума не меньше 2 ATR
BREAK_ATR = 0.2                # закрытие за линией дальше 0,2 ATR — пробой
MIN_SPAN = 6                   # свечей между двумя вершинами
MAX_FIGURES = 2


def turns(h: np.ndarray, lo: np.ndarray, size: float) -> list[tuple[int, float, int]]:
    """Чередующиеся вершины (+1) и впадины (−1): (номер свечи, значение, сторона). Последняя точка — крайний экстремум."""
    out: list[tuple[int, float, int]] = []
    hi_i = lo_i = 0
    side = 0
    for i in range(1, len(h)):
        if side >= 0 and h[i] >= h[hi_i]:
            hi_i = i
        if side <= 0 and lo[i] <= lo[lo_i]:
            lo_i = i
        if side >= 0 and h[hi_i] - lo[i] >= size and i > hi_i:
            out.append((hi_i, float(h[hi_i]), 1))
            side, lo_i = -1, i
        elif side <= 0 and h[i] - lo[lo_i] >= size and i > lo_i:
            out.append((lo_i, float(lo[lo_i]), -1))
            side, hi_i = 1, i
    if side > 0:
        out.append((hi_i, float(h[hi_i]), 1))
    elif side < 0:
        out.append((lo_i, float(lo[lo_i]), -1))
    return out


def _at(p, q, i: float) -> float:
    """Значение прямой через точки p и q на свече i."""
    return p[1] + (q[1] - p[1]) * (i - p[0]) / (q[0] - p[0])


def _fig(key, title, status, points, lines, text, bias) -> dict:
    return {"key": key, "title": title, "status": status, "points": points, "lines": lines, "text": text, "bias": bias,
            "from": int(min(p[0] for ln in [points, *lines] for p in ln))}


def _reversal(tp, c: np.ndarray, h: np.ndarray, lo: np.ndarray, atr: float) -> dict | None:
    """Двойная вершина/дно и голова с плечами: последняя вершина фигуры — среди трёх последних разворотов."""
    n = len(c)
    best = None
    for s in (1, -1):                                    # 1 — вершины, −1 — то же самое в зеркале
        far = (h if s > 0 else lo) * s
        cl = c * s
        pts = [(i, v * s, d * s) for i, v, d in tp]
        for e in range(len(pts) - 1, max(-1, len(pts) - 4), -1):
            if pts[e][2] != 1:
                continue
            after = cl[pts[e][0] + 1:]
            if e >= 4:                                   # плечо, впадина, голова, впадина, плечо
                a, b, top, d, z = pts[e - 4:e + 1]
                height = top[1] - max(_at(b, d, top[0]), min(b[1], d[1]))
                if (top[1] - max(a[1], z[1]) >= 0.8 * atr and abs(a[1] - z[1]) <= 0.35 * height
                        and abs(b[1] - d[1]) <= 0.35 * height and height >= 3 * atr
                        and 0.4 <= (z[0] - top[0]) / max(1, top[0] - a[0]) <= 2.5
                        and (len(after) == 0 or far[z[0] + 1:].max() <= top[1])):
                    neck = _at(b, d, n - 1)
                    done = any(cl[i] < _at(b, d, i) - BREAK_ATR * atr for i in range(z[0] + 1, n))
                    if not (done and cl[-1] > z[1]):
                        best = best or _fig(
                            "head_shoulders", "Голова и плечи" if s > 0 else "Перевёрнутая голова и плечи",
                            "confirmed" if done else "forming", [(i, v * s) for i, v, _ in (a, b, top, d, z)],
                            [[(b[0], b[1] * s), (n - 1, neck * s)]],
                            {"line": neck * s, "line_name": "линия шеи", "cancel": top[1] * s, "goal": (neck - height) * s}, -s)
            if e >= 2 and best is None:
                a, b, z = pts[e - 2:e + 1]
                depth = min(a[1], z[1]) - b[1]
                before = pts[e - 3][1] if e >= 3 else cl[:a[0] + 1].min()
                if (abs(a[1] - z[1]) <= min(0.8 * atr, 0.2 * depth) and depth >= 2.5 * atr and z[0] - a[0] >= MIN_SPAN
                        and before <= b[1] + 0.3 * depth
                        and (len(after) == 0 or far[z[0] + 1:].max() <= max(a[1], z[1]) + BREAK_ATR * atr)):
                    done = len(after) > 0 and after.min() < b[1] - BREAK_ATR * atr
                    best = _fig("double", "Двойная вершина" if s > 0 else "Двойное дно", "confirmed" if done else "forming",
                                [(i, v * s) for i, v, _ in (a, b, z)], [[(a[0], b[1] * s), (n - 1, b[1] * s)]],
                                {"line": b[1] * s, "line_name": "линия шеи", "cancel": max(a[1], z[1]) * s,
                                 "goal": (b[1] - depth) * s}, -s)
            if best:
                return best
    return None


def _corridor(tp, c: np.ndarray, atr: float) -> dict | None:
    """Треугольник, клин или канал: вершины лежат на одной прямой, впадины — на другой."""
    n = len(c)
    # последняя точка ещё не развернулась и может стоять посреди фигуры: второй проход — без неё
    for part in [t[-m:] for t in (tp, tp[:-1]) for m in range(min(9, len(t)), 4, -1)]:
        up, dn = [p for p in part if p[2] > 0], [p for p in part if p[2] < 0]
        if len(up) < 2 or len(dn) < 2 or part[-1][0] - part[0][0] < 12:
            continue
        ku, bu = np.polyfit([p[0] for p in up], [p[1] for p in up], 1)
        kd, bd = np.polyfit([p[0] for p in dn], [p[1] for p in dn], 1)
        top, low = (lambda i, k=ku, b=bu: k * i + b), (lambda i, k=kd, b=bd: k * i + b)
        if max([abs(p[1] - top(p[0])) for p in up] + [abs(p[1] - low(p[0])) for p in dn]) > 0.6 * atr:
            continue
        i0, i1 = part[0][0], part[-1][0]
        w0, w1 = top(i0) - low(i0), top(i1) - low(i1)
        if w0 < 2.5 * atr or w1 <= 0.5 * atr or top(n - 1) <= low(n - 1):
            continue
        idx = np.arange(i0, i1 + 1)
        body = c[i0:i1 + 1]
        if ((body > top(idx) + 0.5 * atr) | (body < low(idx) - 0.5 * atr)).any():
            continue
        span = i1 - i0
        du, dd = ku * span, kd * span                    # насколько сдвинулась каждая граница
        flat = 0.22 * w0
        if w1 <= 0.65 * w0:
            if abs(du) <= flat and dd > 0:
                key, title, bias = "triangle", "Восходящий треугольник", 1
            elif abs(dd) <= flat and du < 0:
                key, title, bias = "triangle", "Нисходящий треугольник", -1
            elif du < 0 < dd:
                key, title, bias = "triangle", "Симметричный треугольник", 0
            else:
                key, title, bias = "wedge", "Восходящий клин" if dd > 0 else "Нисходящий клин", -1 if dd > 0 else 1
        elif 0.75 <= w1 / w0 <= 1.33:
            move = (du + dd) / 2
            key = "channel"
            title, bias = (("Боковик", 0) if abs(move) <= 0.5 * w0 else
                           ("Восходящий канал", 1) if move > 0 else ("Нисходящий канал", -1))
        else:
            continue
        end_u, end_d = float(top(n - 1)), float(low(n - 1))
        last = c[-1]
        status = "up" if last > end_u + BREAK_ATR * atr else "down" if last < end_d - BREAK_ATR * atr else "inside"
        if status != "inside" and n - 1 - i1 > 15:
            continue                                     # давно пробитая фигура уже ничего не описывает
        return _fig(key, title, status, [], [[(i0, float(top(i0))), (n - 1, end_u)], [(i0, float(low(i0))), (n - 1, end_d)]],
                    {"top": end_u, "bottom": end_d}, bias)
    return None


def _flag(tp, c: np.ndarray, h: np.ndarray, lo: np.ndarray, atr: float) -> dict | None:
    """Флаг: резкое движение (древко) и короткая узкая пауза против него."""
    n = len(c)
    for a, b in list(zip(tp, tp[1:]))[-3:]:
        pole = abs(b[1] - a[1])
        rest = n - 1 - b[0]
        if not (2 <= b[0] - a[0] <= 14 and pole >= 5 * atr and 5 <= rest <= 24):
            continue
        s = 1 if b[1] > a[1] else -1
        hh, ll = h[b[0] + 1:], lo[b[0] + 1:]
        back = (b[1] - ll.min()) if s > 0 else (hh.max() - b[1])
        past = (hh.max() - b[1]) if s > 0 else (b[1] - ll.min())
        if back > 0.5 * pole or past > 0.5 * atr:
            continue
        x = np.arange(b[0] + 1, n)
        k = float(np.polyfit(x, c[b[0] + 1:], 1)[0])
        if k * s > 0.05 * atr:
            continue
        mid = c[b[0] + 1:] - k * x
        up, dn = float((hh - k * x).max()), float((ll - k * x).min())
        if up - dn > 0.5 * pole or not np.isfinite(mid).all():
            continue
        line = [[(int(x[0]), k * x[0] + e), (n - 1, k * (n - 1) + e)] for e in (up, dn)]
        return _fig("flag", "Бычий флаг" if s > 0 else "Медвежий флаг", "inside", [(a[0], a[1]), (b[0], b[1])], line,
                    {"top": line[0][1][1], "bottom": line[1][1][1]}, s)
    return None


def _cup(tp, c: np.ndarray, h: np.ndarray, lo: np.ndarray, atr: float) -> dict | None:
    """Чашка с ручкой: два края на одной высоте, округлое (не острое) дно посередине и короткий неглубокий откат
    (ручка) после правого края. Перевёрнутая чашка — зеркально, в пользу снижения."""
    n = len(c)
    for s in (1, -1):
        hi, low, cl = (h, lo, c) if s > 0 else (-lo, -h, -c)
        pts = [(i, v * s, d * s) for i, v, d in tp]
        for e in range(len(pts) - 1, max(1, len(pts) - 4), -1):
            if pts[e][2] != 1 or e < 2:
                continue
            a, b, z = pts[e - 2:e + 1]
            span = z[0] - a[0]
            depth = min(a[1], z[1]) - b[1]
            if span < 15 or depth < 3 * atr or abs(a[1] - z[1]) > 0.15 * depth:
                continue
            if not 0.3 <= (b[0] - a[0]) / span <= 0.7 or hi[a[0] + 1:z[0]].max(initial=-np.inf) > max(a[1], z[1]):
                continue
            if (low[a[0]:z[0] + 1] <= b[1] + depth / 4).mean() < 0.3:
                continue                                 # острое (V) дно: у нижней четверти мало свечей
            rest = n - 1 - z[0]
            if not 3 <= rest <= max(3, span // 2):
                continue
            drop = z[1] - low[z[0] + 1:].min()
            if not 0.5 * atr <= drop <= 0.4 * depth or hi[z[0] + 1:].max() > z[1] + 0.5 * atr and cl[-1] <= z[1]:
                continue
            rim = max(a[1], z[1])
            done = cl[-1] > rim + BREAK_ATR * atr
            hl = float(low[z[0] + 1:].min())
            return _fig("cup", "Чашка с ручкой" if s > 0 else "Перевёрнутая чашка с ручкой",
                        "confirmed" if done else "forming",
                        [(a[0], a[1] * s), (b[0], b[1] * s), (z[0], z[1] * s), (int(z[0] + 1 + low[z[0] + 1:].argmin()), hl * s)],
                        [[(a[0], rim * s), (n - 1, rim * s)]],
                        {"line": rim * s, "line_name": "линия краёв", "cancel": hl * s, "goal": (rim + depth) * s}, s)
    return None


def find(df: pd.DataFrame, atr: float) -> list[dict]:
    """Не больше MAX_FIGURES фигур, сначала самая определённая."""
    h, lo, c = (df[k].to_numpy(dtype=float) for k in ("h", "l", "c"))
    if len(c) < 20 or not atr or not np.isfinite(atr):
        return []
    tp = turns(h, lo, TURN_ATR * atr)
    rev, flag, cor = _reversal(tp, c, h, lo, atr), _flag(tp, c, h, lo, atr), _corridor(tp, c, atr)
    cup = _cup(tp, c, h, lo, atr)
    if rev and cor and rev["key"] == "double" and cor["title"] == "Боковик":
        rev = None                                       # ряд равных вершин — границы боковика, а не двойная вершина
    if cup and rev and rev["key"] == "double":
        rev = None                                       # края чашки — не двойная вершина
    out = [f for f in (rev, cup, flag, cor) if f]
    return out[:MAX_FIGURES]
