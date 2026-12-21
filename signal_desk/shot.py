"""Технический анализ по скриншоту графика: прочитать свечи, найти тренд, уровни и фигуры, нарисовать их на картинке.

Без языковой модели и платных сервисов. Шкала цен на картинке не распознаётся: пока владелец не указал монету и
таймфрейм, уровни называются метками на картинке (R1, S1). С монетой и таймфреймом прочитанные свечи ищутся среди
настоящих свечей площадки, и только при точном совпадении подставляются цены. Картинка нигде не сохраняется.
"""
from __future__ import annotations

import io
import math
from functools import lru_cache
from pathlib import Path

import numpy as np
import pandas as pd
from PIL import Image, ImageDraw, ImageFont

from agents.ta_agent import indicators as I
from signal_desk import engine as E
from signal_desk import figures, overlay, shot_read, ta_core
from signal_desk.trade_story import px

MATCH_ROUGH_R = 0.95           # отбор похожих участков по всем свечам
MATCH_KEEP = 0.9               # десятая часть свечей может быть прочитана с помехами
MATCH_MIN_R = 0.995            # совпадение формы с настоящими свечами без этой десятой части
MATCH_MAX_ERR = 0.3            # и средняя ошибка меньше трети размаха свечи
MAX_PNG = 3_000_000
NOTE = ("Фигуры и уровни описывают уже прошедшее движение, это не прогноз: похожие фигуры часто встречаются и в случайных "
        "рядах. Не финансовый совет.")
STATUS = {"forming": "формируется, линия не пробита", "confirmed": "подтверждена: закрытие за линией",
          "inside": "цена внутри фигуры", "up": "закрытие выше верхней границы", "down": "закрытие ниже нижней границы"}


def frame(c: shot_read.Candles) -> pd.DataFrame:
    """Свечи подряд, номер строки = место на шаге; непрочитанное место (до 15%) соединяет соседние свечи."""
    d = pd.DataFrame({"o": c.o, "h": c.h, "l": c.l, "c": c.c}, index=c.k).reindex(range(int(c.k[-1]) + 1))
    prev, nxt = d["c"].ffill(), d["o"].bfill()
    d["o"], d["c"] = d["o"].fillna(prev), d["c"].fillna(nxt)
    d["h"], d["l"] = d["h"].fillna(d[["o", "c"]].max(axis=1)), d["l"].fillna(d[["o", "c"]].min(axis=1))
    d.insert(0, "t", np.arange(len(d)) * 1000)           # «время» — номер свечи: разметка возвращает его обратно
    d["v"] = 0.0
    return d.reset_index(drop=True)


def match(c: shot_read.Candles, rows: list) -> dict | None:
    """Прочитанный участок среди настоящих свечей: value = a·пиксель + b (для логарифмической шкалы — exp от неё).

    Последняя свеча скриншота могла быть ещё не закрыта, а у площадки её может не быть: второй проход — без неё."""
    return _match(c, rows, 0) or _match(c, rows, 1)


def _match(c: shot_read.Candles, rows: list, drop: int) -> dict | None:
    real = np.array([r[1:5] for r in rows], dtype=float)
    ks = c.k[:len(c.k) - drop]
    span = int(ks[-1]) + 1
    if len(real) < span or not (real > 0).all():
        return None
    mine = np.stack([c.o, c.h, c.l, c.c], axis=1)[:len(ks)]
    size = float(np.median(c.h - c.l)) or 1.0
    best = None
    for log in (False, True):
        src = np.log(real) if log else real
        for s in range(len(real) - span, -1, -1):
            t = src[s + ks]
            r = np.corrcoef(t[:, 3], mine[:, 3])[0, 1]
            if not r >= MATCH_ROUGH_R:
                continue
            a, b = np.polyfit(mine.ravel(), t.ravel(), 1)
            if a <= 0:
                continue
            good = np.argsort(np.abs((t - b) / a - mine).mean(axis=1))[:int(np.ceil(MATCH_KEEP * len(ks)))]
            a, b = np.polyfit(mine[good].ravel(), t[good].ravel(), 1)
            r = np.corrcoef(t[good, 3], mine[good, 3])[0, 1]
            if a <= 0 or r < MATCH_MIN_R or np.abs((t[good] - b) / a - mine[good]).mean() > MATCH_MAX_ERR * size:
                continue
            if best is None or r > best["r"]:
                best = {"r": float(r), "a": float(a), "b": float(b), "log": log, "end_ms": int(rows[s + span - 1][0])}
    return best


def _trend(d: pd.DataFrame, tp: list, atr: float) -> tuple[int, list[str]]:
    c = d["c"]
    e20 = I.ema(c, 20)
    last, e = float(c.iat[-1]), float(e20.iat[-1])
    slope = (e - float(e20.iat[-11])) / atr if len(c) > 30 else 0.0
    hs, ls = [p[1] for p in tp if p[2] > 0], [p[1] for p in tp if p[2] < 0]
    s = 0
    lines = []
    if len(hs) >= 2 and len(ls) >= 2:
        up, dn = hs[-1] > hs[-2], ls[-1] > ls[-2]
        s = 1 if up and dn else -1 if not up and not dn else 0
        lines.append("Вершины " + ("растут" if up else "снижаются") + ", впадины " + ("растут" if dn else "снижаются"))
    lines.append(f"Цена {'выше' if last > e else 'ниже'} EMA20, средняя "
                 + ("растёт" if slope > 0.5 else "снижается" if slope < -0.5 else "почти горизонтальна"))
    score = s + (1 if last > e else -1) + (1 if slope > 0.5 else -1 if slope < -0.5 else 0)
    return (1 if score >= 2 else -1 if score <= -2 else 0), lines


def analyse(c: shot_read.Candles, cal: dict | None = None) -> dict:
    """Разбор в пикселях картинки; подписи — в ценах, если найдено соответствие `cal`."""
    d = frame(c)
    n = len(d)
    atr = float(I.atr(d["h"], d["l"], d["c"]).iloc[min(14, n - 1):].mean())
    last = float(d["c"].iat[-1])

    def price(v) -> str | None:
        if not cal:
            return None
        x = cal["a"] * float(v) + cal["b"]
        return px(math.exp(x) if cal["log"] else x)

    def named(tag: str, v) -> str:
        p = price(v)
        return f"{tag} {p}" if p else tag
    hs, ls = E.swings(d, 3 if n < 120 else 5, lookback=n)
    zones = overlay.zones(hs, ls, last, atr)
    above = [z for z in zones if z["kind"] == "resistance"]
    below = [z for z in zones if z["kind"] == "support"][::-1]
    # с той стороны, где уровней нет, ориентир — крайняя точка участка
    top, low = int(d["h"].argmax()), int(d["l"].argmin())
    hi, lo = float(d["h"].iat[top]), float(d["l"].iat[low])
    half = overlay.ZONE_MIN_ATR * atr / 2
    if not above and hi - last > 0.5 * atr:
        above = [{"kind": "resistance", "low": hi - half, "high": hi + half, "touches": 1, "at": top}]
    if not below and last - lo > 0.5 * atr:
        below = [{"kind": "support", "low": lo - half, "high": lo + half, "touches": 1, "at": low}]
    levels = []
    for side, zs in (("R", above), ("S", below)):
        for j, z in enumerate(zs, 1):
            first = z["at"] if "at" in z else min(i for i, v in hs + ls if z["low"] - 1e-6 <= v <= z["high"] + 1e-6)
            levels.append({"tag": f"{side}{j}", "kind": z["kind"], "low": z["low"], "high": z["high"], "touches": z["touches"],
                           "about": (("максимум" if side == "R" else "минимум") + " участка") if "at" in z else f"касаний {z['touches']}",
                           "from": int(first), "price": price((z["low"] + z["high"]) / 2)})
    mid = lambda z: (z["low"] + z["high"]) / 2           # noqa: E731
    ta = ta_core.read(d, atr, [mid(z) for z in below], [mid(z) for z in above], win=3 if n < 120 else 5)
    tp = ta["turns"]
    side, trend_lines = _trend(d, tp, atr)
    figs = ta["figures"]
    rsi = float(I.rsi(d["c"]).iat[-1]) if n >= 30 else None

    blocks = [{"title": "Тренд: " + {1: "восходящий", -1: "нисходящий", 0: "без выраженного направления"}[side], "lines": trend_lines}]
    name = {"resistance": "сопротивление", "support": "поддержка"}
    blocks.append({"title": "Уровни", "lines": [f"{named(x['tag'], (x['low'] + x['high']) / 2)} — {name[x['kind']]}, {x['about']}"
                                                for x in levels] or ["Уровней на этом участке не видно"]})
    for f in figs:
        t, lines = f["text"], ["Состояние: " + STATUS[f["status"]]]
        if "line" in t:
            f["goal"] = t["goal"]
            lines.append(f"Подтверждение — закрытие {'выше' if f['bias'] > 0 else 'ниже'}: {named(t['line_name'], t['line'])}")
            lines.append(f"Отмена — закрытие {'ниже' if f['bias'] > 0 else 'выше'}: {named('крайняя точка фигуры', t['cancel'])}")
            lines.append(named(f"Высота фигуры от {'линии краёв' if f['key'] == 'cup' else 'линии шеи'}: отметка «цель»", t["goal"]))
        else:
            lines.append(named("Верхняя граница", t["top"]) + " · " + named("нижняя граница", t["bottom"])
                         if cal else "Верхняя и нижняя границы — линии на картинке")
        blocks.append({"title": f["title"], "lines": lines})
    if not figs:
        blocks.append({"title": "Фигуры", "lines": [ta["figures_text"].capitalize()]})
    sw = ta["sweeps"]
    blocks.append({"title": "Выносы стопов", "lines": [ta_core.sweep_text(x, price if cal else None) for x in sw]
                   or ["На последних свечах выноса стопов нет"]})
    pos = ta["position"]
    where = pos["text"] + (f" {price(pos['level'])}" if pos["level"] is not None and cal else "")
    blocks.append({"title": "Положение цены", "lines": [where[0].upper() + where[1:]]})
    state = []
    if rsi is not None:
        state.append(f"RSI 14: {rsi:.0f}" + (" — зона перекупленности" if rsi >= 70 else " — зона перепроданности" if rsi <= 30 else " — середина диапазона"))
    cp = E.candle_patterns(d)
    if cp:
        state.append("Последняя свеча: " + ", ".join(cp))
    now = float(I.atr(d["h"], d["l"], d["c"]).iat[-1])
    state.append("Размах свечей: " + ("выше обычного" if now > 1.25 * atr else "ниже обычного" if now < 0.8 * atr else "обычный"))
    blocks.append({"title": "Состояние", "lines": state})
    plan = []
    for word, near, far, cancel in (("LONG", above, above[1:], below), ("SHORT", below, below[1:], above)):
        sign = word == "LONG"
        tag, opp = ("R", "S") if sign else ("S", "R")
        if not near:
            plan.append(f"{word}: {'сопротивлений выше' if sign else 'поддержек ниже'} цены на картинке нет, ориентира нет")
            continue
        edge = near[0]["high"] if sign else near[0]["low"]
        s = f"{word}: условие — закрытие {'выше' if sign else 'ниже'} {named(tag + '1', edge)}"
        if far:
            s += f", следующий уровень {named(tag + '2', far[0]['low'] if sign else far[0]['high'])}"
        if cancel:
            s += f"; отмена — закрытие {'ниже' if sign else 'выше'} {named(opp + '1', cancel[0]['low'] if sign else cancel[0]['high'])}"
        plan.append(s)
    blocks.append({"title": "Сценарии", "lines": plan})
    val = (lambda v: math.exp(cal["a"] * float(v) + cal["b"]) if cal["log"] else cal["a"] * float(v) + cal["b"]) if cal else None
    blocks.append({"title": "Как бы я зашёл в сделку",
                   "lines": entry_plan(side, ta, above, below, last, atr, float(I.ema(d["c"], 20).iat[-1]), val)})
    return {"n": len(c.k), "blocks": blocks, "levels": levels, "figures": figs, "last": last, "sweeps": sw,
            "ema20": [float(x) for x in I.ema(d["c"], 20)]}


@lru_cache(maxsize=8)
def _font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont:
    import matplotlib                                    # шрифт с кириллицей уже стоит вместе с библиотекой графиков
    name = "DejaVuSans-Bold.ttf" if bold else "DejaVuSans.ttf"
    return ImageFont.truetype(str(Path(matplotlib.get_data_path()) / "fonts" / "ttf" / name), size)


def _dashed(d: ImageDraw.ImageDraw, a, b, fill, width: int, dash: float) -> None:
    length = math.dist(a, b)
    for i in range(0, max(1, int(length / dash)), 2):
        t0, t1 = i * dash / length if length else 0, min(1.0, (i + 1) * dash / length) if length else 0
        d.line([(a[0] + (b[0] - a[0]) * t0, a[1] + (b[1] - a[1]) * t0), (a[0] + (b[0] - a[0]) * t1, a[1] + (b[1] - a[1]) * t1)],
               fill=fill, width=width)


def render(img: Image.Image, c: shot_read.Candles, a: dict) -> tuple[bytes, str]:
    """Та же картинка с разметкой: уровни, линии фигур, EMA20 и подписи, которые не накрывают друг друга."""
    big_w, big_h = img.size
    s = max(1.0, min(big_w, 1.6 * big_h) / 1100)
    lw, fs = max(2, round(2 * s)), max(12, round(13 * s))
    pal = ({"res": (255, 159, 67), "sup": (84, 160, 255), "fig": (255, 221, 87), "ema": (190, 130, 255), "box": (12, 14, 18), "tx": (240, 242, 245)}
           if c.dark else
           {"res": (196, 92, 0), "sup": (20, 92, 200), "fig": (150, 40, 160), "ema": (120, 90, 200), "box": (255, 255, 255), "tx": (20, 22, 26)})
    layer = Image.new("RGBA", img.size, (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)
    right = min(big_w - 1, c.x(int(c.k[-1])) + 4 * c.step)
    y = lambda v: big_h - float(v)                       # noqa: E731
    clip = lambda v: min(max(v, -2 * big_h), 3 * big_h)  # noqa: E731
    labels = []                                          # (x, y, текст, цвет, предпочтение: над или под)
    for z in a["levels"]:
        col = pal["res"] if z["kind"] == "resistance" else pal["sup"]
        x0, y0, y1 = c.x(z["from"]), y(z["high"]), y(z["low"])
        d.rectangle([x0, y0, right, max(y1, y0 + lw)], fill=col + (48,))
        d.line([(x0, (y0 + y1) / 2), (right, (y0 + y1) / 2)], fill=col + (230,), width=max(1, lw // 2))
        labels.append((c.x(0), (y0 + y1) / 2, z["tag"] + (f" {z['price']}" if z["price"] else "") + f" · {z['about']}", col, True))
    pts = [(c.x(i), y(v)) for i, v in enumerate(a["ema20"]) if i >= 10]
    d.line(pts, fill=pal["ema"] + (210,), width=max(1, lw - 1), joint="curve")
    labels.append((*pts[len(pts) // 3], "EMA20", pal["ema"], False))
    for f in a["figures"]:
        col = pal["fig"]
        if f["points"]:
            p = [(c.x(i), y(v)) for i, v in f["points"]]
            d.line(p, fill=col + (255,), width=lw + 1, joint="curve")
            for q in p:
                d.ellipse([q[0] - 2 * lw, q[1] - 2 * lw, q[0] + 2 * lw, q[1] + 2 * lw], fill=col + (255,))
        for (i0, v0), (i1, v1) in f["lines"]:
            _dashed(d, (c.x(i0), clip(y(v0))), (c.x(i1), clip(y(v1))), col + (255,), lw, 5 * lw)
        g = f.get("goal")
        if g is not None and 0 < y(g) < big_h:
            _dashed(d, (c.x(f["lines"][0][0][0]), y(g)), (right, y(g)), col + (170,), max(1, lw // 2), 3 * lw)
            labels.append((right - 4 * c.step, y(g), "цель", col, False))
        head = [(i, v) for i, v in f["points"]] or [f["lines"][0][0]]
        i, v = max(head, key=lambda q: q[1]) if f["bias"] <= 0 or not f["points"] else min(head, key=lambda q: q[1])
        labels.append((c.x(i), y(v), f["title"], col, f["bias"] <= 0 or not f["points"]))
    for sw in a.get("sweeps", []):
        col = pal["sup"] if sw["bias"] > 0 else pal["res"]
        x, yl, ye = c.x(sw["index"]), y(sw["level"]), y(sw["extreme"])
        _dashed(d, (x - 6 * c.step, yl), (x + 2 * c.step, yl), col + (255,), lw, 2 * lw)
        k = 3 * lw * (1 if sw["bias"] > 0 else -1)       # треугольник у кончика тени, остриём к нему
        d.polygon([(x, ye + k * 0.4), (x - 2 * lw, ye + k * 1.6), (x + 2 * lw, ye + k * 1.6)], fill=col + (255,))
        labels.append((x, ye, "вынос стопов", col, sw["bias"] < 0))
    out = Image.alpha_composite(img.convert("RGBA"), layer)
    d = ImageDraw.Draw(out)
    font, pad, busy = _font(fs, True), round(4 * s), []
    for x, yy, text, col, over in sorted(labels, key=lambda q: -len(q[2])):
        l, t, r, b = d.textbbox((0, 0), text, font=font)  # noqa: E741
        w, h = r - l + 2 * pad, b - t + 2 * pad
        x = min(max(2, x), big_w - w - 2)
        tries = [k * (h + 2) for k in range(0, 8)]
        spot = None
        for off in tries:
            for sign in ((-1, 1) if over else (1, -1)):
                top = yy - h - 2 * lw - off if sign < 0 else yy + 2 * lw + off
                box = (x, top, x + w, top + h)
                if top >= 0 and box[3] <= big_h and not any(box[0] < q[2] and q[0] < box[2] and box[1] < q[3] and q[1] < box[3] for q in busy):
                    spot = box
                    break
            if spot:
                break
        if not spot:
            continue
        busy.append(spot)
        d.rounded_rectangle(spot, radius=pad, fill=pal["box"] + (255,), outline=col + (255,), width=max(1, lw // 2))
        d.text((spot[0] + pad - l, spot[1] + pad - t), text, font=font, fill=col + (255,))
    out = out.convert("RGB")
    buf = io.BytesIO()
    out.save(buf, "PNG")
    if buf.tell() <= MAX_PNG:
        return buf.getvalue(), "image/png"
    buf = io.BytesIO()
    out.save(buf, "JPEG", quality=90)
    return buf.getvalue(), "image/jpeg"


STOP_PAD_ATR = 0.3            # стоп — за краем зоны уровня с запасом в долю ATR
PLAN_RR = 3


def entry_plan(trend: int, ta: dict, above: list, below: list, last: float, atr: float, ema20: float, val=None) -> list[str]:
    """Основной сценарий от ближайшего сильного уровня: лимитная заявка у S1 (LONG) или R1 (SHORT), стоп за зоной,
    цель 1 — R:R 1:3, цель 2 — следующий уровень за целью 1. `val` переводит координату картинки в цену (None — монета
    не указана: план словами, без цифр). Направление: тренд, затем структура, затем вынос стопов, затем положение цены."""
    st, sw, pos = ta["structure"]["dir"], ta["sweeps"], ta["position"]["zone"]
    side = trend or st or (sw[-1]["bias"] if sw else 0)
    if not side:
        side = 1 if pos == "S1" else -1 if pos == "R1" else 0
    if not side and below and above:
        side = 1 if last - below[0]["high"] <= above[0]["low"] - last else -1
    if side > 0 and not below and above:
        side = -1
    if side < 0 and not above and below:
        side = 1
    zones = below if side > 0 else above
    if not side or not zones:
        return ["Ориентиров для заявки на картинке нет: ни поддержки ниже цены, ни сопротивления выше — ждать"]
    long = side > 0
    word, tag, z = ("LONG", "S1", zones[0]) if long else ("SHORT", "R1", zones[0])
    inside = z["low"] <= last <= z["high"] or pos == tag
    entry = last if inside else (z["high"] if long else z["low"])
    stop = z["low"] - STOP_PAD_ATR * atr if long else z["high"] + STOP_PAD_ATR * atr
    opposite = above if long else below
    head = (f"Основной сценарий: {word} от {tag} — " + ("цена уже у уровня, заявка по текущей цене" if inside else
            "лимитная заявка на уровне, по рынку не догонять"))
    why = ["Тренд " + ("восходящий" if trend > 0 else "нисходящий" if trend < 0 else "без выраженного направления")
           + "; " + ta["structure"]["text"],
           f"{tag} — {'поддержка' if long else 'сопротивление'}"
           + (f", касаний {z['touches']}" if z.get("touches", 1) > 1 else ", крайняя точка участка")
           + f": стоп за {'нижним' if long else 'верхним'} краем зоны с запасом {STOP_PAD_ATR:g} ATR".replace(".", ","),
           f"Цена {'выше' if last > ema20 else 'ниже'} EMA20"
           + (" — средняя на стороне сценария" if (last > ema20) == long else " — средняя против сценария, нужен разворот у уровня")]
    if any(x["bias"] == side for x in sw):
        why.append("Вынос стопов " + ("снизу" if long else "сверху") + " на последних свечах — в сторону сценария")
    figs = [f["title"].lower() for f in ta["figures"] if f["bias"] == side]
    if figs:
        why.append("Фигура в сторону сценария: " + ", ".join(figs))
    if pos == "mid":
        why.append("Цена в середине диапазона S1–R1: заявка ждёт уровень, а не открывается посередине")
    out = [head]
    if val is None:
        out += [f"Точка входа: {'верхний' if long else 'нижний'} край {tag} (линия на картинке)",
                f"Стоп-лосс: за {'нижним' if long else 'верхним'} краем {tag} с запасом",
                f"Цель 1 (1:{PLAN_RR}): в {PLAN_RR} раза дальше от входа, чем стоп",
                "Цель 2 (следующий уровень): " + (("R1" if long else "S1") if opposite else "уровня на картинке нет"),
                "Цифры появятся, если выбрать монету и таймфрейм картинки"]
    else:
        e, s_ = val(entry), val(stop)
        risk = e - s_ if long else s_ - e
        if risk <= 0:
            return [head, "Стоп не получается поставить за уровнем — план не строится, ждать"]
        t1 = e + PLAN_RR * risk if long else e - PLAN_RR * risk
        lv = [val((x["low"] + x["high"]) / 2) for x in opposite]
        beyond = [k for k, x in enumerate(lv) if (x > t1 if long else x < t1)]
        tag2 = ("R" if long else "S") + str(beyond[0] + 1) if beyond else ""
        out += [f"Точка входа: {px(e)}",
                f"Стоп-лосс: {px(s_)} (−{risk / e * 100:.2f}% от входа)".replace(".", ","),
                f"Цель 1 (1:{PLAN_RR}): {px(t1)}",
                "Цель 2 (следующий уровень): " + (f"{tag2} {px(lv[beyond[0]])}" if beyond else "уровня за целью 1 на картинке нет")]
        near = [x for x in lv if (e < x < t1 if long else t1 < x < e)]
        if near:
            why.append(f"{'Сопротивление' if long else 'Поддержка'} {px(near[0])} ближе цели 1 — у этого уровня часть позиции разумно закрыть")
    out.append("Почему именно так:")
    out += ["• " + w for w in why]
    out.append(f"Отмена: закрытие {'ниже' if long else 'выше'} стопа — сценарий не действует")
    return out


def run(data: bytes, rows: list | None = None) -> dict:
    """Вся работа с одной картинкой. `rows` — настоящие свечи указанной монеты и таймфрейма, если они есть."""
    img = shot_read.decode(data)
    c = shot_read.read(img)
    cal = match(c, rows) if rows else None
    a = analyse(c, cal)
    pic, mime = render(img, c, a)
    return {"candles": a["n"], "blocks": a["blocks"], "matched": bool(cal), "end_ms": cal["end_ms"] if cal else None,
            "note": NOTE, "image": pic, "mime": mime}
