"""Технический анализ на графике терминала: всё, что считают агенты, — линиями, зонами и отметками.

Только закрытые свечи источника (никаких догадок о будущем). Для графика отдаётся последние `shown` свечей,
индикаторы считаются по всей доступной истории, чтобы EMA200 и RSI не «разгонялись» с нуля на экране.

Состав:
- тренд: EMA 20/50/200, линии по последним двум минимумам и максимумам (с отметкой «пробита»),
  структура рынка — HH/HL/LH/LL на точках разворота;
- уровни: зоны поддержки и сопротивления из скоплений точек разворота (ширина и число касаний);
- ликвидность: профиль объёма периода (POC, зона стоимости 70%), равные максимумы/минимумы, ещё не снятые ценой
  (там обычно стоят стоп-заявки), максимум и минимум предыдущих суток / недели / месяца;
- средняя цена: VWAP периода (средняя цена, взвешенная по объёму) и VWAP текущих суток для 15M/1H;
- Bollinger 20/2, RSI 14, MACD 12/26/9;
- разворотные свечные модели на точках разворота (поглощение, молот, падающая звезда);
- прошлые сценарии стратегий по этой монете и таймфрейму и их итог (журнал live forward).
"""
from __future__ import annotations

import math

import numpy as np
import pandas as pd

from agents.ta_agent import indicators as I
from signal_desk import engine as E

SHOWN = 300
PROFILE_BINS = 48
VALUE_AREA = 0.70
ZONE_TOL_ATR = 1.0           # точки разворота в пределах 1 ATR — одна зона (ширина зоны ≤ 1 ATR)
ZONE_MIN_ATR = 0.2           # минимальная толщина зоны
EQUAL_TOL_ATR = 0.25         # «равные» максимумы/минимумы — в пределах 0,25 ATR
ZONES_EACH_SIDE = 2
ZONE_MIN_TOUCHES = 2         # одиночная точка разворота — ещё не зона
LIQ_MAX_ATR = 6.0            # ликвидность дальше 6 ATR от цены не показывается
LIQ_EACH_SIDE = 3            # равных экстремумов: по три ближайших к цене сверху и снизу
MAX_STRUCTURE = 5            # последних точек разворота с подписью HH/HL/LH/LL на каждую сторону
MAX_PATTERNS = 6
SHORT = {"бычье поглощение": "поглощение", "медвежье поглощение": "поглощение", "молот": "молот",
         "падающая звезда": "звезда"}
PERIOD_MS = {"5m": 86_400_000, "15m": 86_400_000, "1h": 86_400_000, "4h": 7 * 86_400_000, "1d": None}
OUTCOME = {"target": "цель", "stop": "стоп", "timeout": "48 свечей", "pending": "в работе"}


def _f(x, nd: int = 8):
    try:
        x = float(x)
    except (TypeError, ValueError):
        return None
    return round(x, nd) if math.isfinite(x) else None


def _sec(ms) -> int:
    return int(ms) // 1000


def _series(t: pd.Series, x: pd.Series, k0: int) -> list:
    out = []
    for i in range(k0, len(x)):
        v = _f(x.iat[i])
        if v is not None:
            out.append([_sec(t.iat[i]), v])
    return out


def _window(tf: str) -> int:
    return 3 if tf in ("5m", "15m") else 5


def volume_profile(df: pd.DataFrame, bins: int = PROFILE_BINS) -> dict | None:
    """Объём периода по ценовым корзинам: объём свечи делится поровну между корзинами её диапазона high–low."""
    lo, hi = float(df["l"].min()), float(df["h"].max())
    if not (hi > lo) or float(df["v"].sum()) <= 0:
        return None
    edges = np.linspace(lo, hi, bins + 1)
    vol = np.zeros(bins)
    for h, low, v in zip(df["h"].to_numpy(), df["l"].to_numpy(), df["v"].to_numpy()):
        if not (v > 0):
            continue
        a = min(max(int(np.searchsorted(edges, low, "right")) - 1, 0), bins - 1)
        b = min(max(int(np.searchsorted(edges, h, "right")) - 1, 0), bins - 1)
        vol[a:b + 1] += v / (b - a + 1)
    poc = int(vol.argmax())
    total, inside, a, b = vol.sum(), vol[poc], poc, poc
    while inside < VALUE_AREA * total and (a > 0 or b < bins - 1):
        up = vol[b + 1] if b < bins - 1 else -1.0
        dn = vol[a - 1] if a > 0 else -1.0
        if up >= dn:
            b += 1
            inside += up
        else:
            a -= 1
            inside += dn
    return {"bins": [[_f(edges[i]), _f(edges[i + 1]), _f(vol[i], 4)] for i in range(bins)],
            "poc": _f((edges[poc] + edges[poc + 1]) / 2), "val": _f(edges[a]), "vah": _f(edges[b + 1]),
            "value_area_pct": round(VALUE_AREA * 100)}


def _clusters(points: list, tol: float) -> list[list]:
    """Скопления по цене; ширина скопления не больше tol от его нижней точки (без «цепочек» на полграфика)."""
    out: list[list] = []
    for p in sorted(points, key=lambda x: x[1]):
        if out and p[1] - out[-1][0][1] <= tol:
            out[-1].append(p)
        else:
            out.append([p])
    return out


def zones(hs: list, ls: list, price: float, atr: float) -> list[dict]:
    """Зоны поддержки/сопротивления: скопления точек разворота; сильнее — больше касаний."""
    if not atr or atr <= 0:
        return []
    pts = [(i, p, "h") for i, p in hs] + [(i, p, "l") for i, p in ls]
    res = []
    for c in _clusters(pts, ZONE_TOL_ATR * atr):
        lo, hi = min(p for _, p, _ in c), max(p for _, p, _ in c)
        if hi - lo < ZONE_MIN_ATR * atr:
            mid = (hi + lo) / 2
            lo, hi = mid - ZONE_MIN_ATR * atr / 2, mid + ZONE_MIN_ATR * atr / 2
        kind = "support" if hi < price else "resistance" if lo > price else "current"
        res.append({"low": _f(lo), "high": _f(hi), "touches": len(c), "kind": kind,
                    "last_index": max(i for i, _, _ in c), "dist": min(abs(price - lo), abs(price - hi))})
    res = [z for z in res if z["touches"] >= ZONE_MIN_TOUCHES or z["kind"] == "current"]
    below = sorted([z for z in res if z["kind"] == "support"], key=lambda z: z["dist"])[:ZONES_EACH_SIDE]
    above = sorted([z for z in res if z["kind"] == "resistance"], key=lambda z: z["dist"])[:ZONES_EACH_SIDE]
    cur = [z for z in res if z["kind"] == "current"][:1]
    for z in below + above + cur:
        z.pop("dist", None)
    return sorted(below + above + cur, key=lambda z: z["low"])


def trend_lines(df: pd.DataFrame, hs: list, ls: list, k0: int, atr: float) -> list[dict]:
    """Линия по двум последним минимумам и по двум последним максимумам, продлённая до последней свечи."""
    out = []
    n, t, c = len(df), df["t"], df["c"]
    for pts, kind in ((ls, "lows"), (hs, "highs")):
        pts = [p for p in pts if p[0] >= k0]
        if len(pts) < 2:
            continue
        (i1, p1), (i2, p2) = pts[-2], pts[-1]
        if i2 <= i1:
            continue
        slope = (p2 - p1) / (i2 - i1)
        end = p2 + slope * (n - 1 - i2)
        if not (end > 0):
            continue
        last = float(c.iat[-1])
        tol = 0.25 * atr if atr else 0.0
        broken = last < end - tol if kind == "lows" else last > end + tol
        rising = p2 > p1
        title = ("линия минимумов" if kind == "lows" else "линия максимумов") + (" ↗" if rising else " ↘")
        out.append({"kind": kind, "rising": rising, "broken": bool(broken), "title": title + (" · пробита" if broken else ""),
                    "points": [[_sec(t.iat[i1]), _f(p1)], [_sec(t.iat[i2]), _f(p2)]]
                    + ([[_sec(t.iat[n - 1]), _f(end)]] if n - 1 > i2 else [])})
    return out


def liquidity(df: pd.DataFrame, hs: list, ls: list, k0: int, atr: float, tf: str) -> list[dict]:
    """Ликвидность: равные максимумы/минимумы, ещё не снятые ценой, и экстремумы предыдущего периода."""
    out = []
    h, lo = df["h"].to_numpy(), df["l"].to_numpy()
    tol = EQUAL_TOL_ATR * atr if atr else 0.0
    for pts, kind in ((hs, "above"), (ls, "below")):
        pts = [p for p in pts if p[0] >= k0]
        for c in _clusters(pts, tol):
            if len(c) < 2:
                continue
            last_i = max(i for i, _ in c)
            if kind == "above":
                lvl = max(p for _, p in c)
                if last_i + 1 < len(h) and h[last_i + 1:].max() > lvl:
                    continue                                             # уже снята
                title, short = f"ликвидность над равными максимумами ×{len(c)}", f"ликв. max ×{len(c)}"
            else:
                lvl = min(p for _, p in c)
                if last_i + 1 < len(lo) and lo[last_i + 1:].min() < lvl:
                    continue
                title, short = f"ликвидность под равными минимумами ×{len(c)}", f"ликв. min ×{len(c)}"
            out.append({"price": _f(lvl), "kind": kind, "title": title, "short": short, "source": "equal"})
    last = float(df["c"].iat[-1])
    if atr:
        out = [x for x in out if x["price"] is not None and abs(x["price"] - last) <= LIQ_MAX_ATR * atr]
    above = sorted([x for x in out if x["price"] is not None and x["price"] >= last], key=lambda x: x["price"])
    below = sorted([x for x in out if x["price"] is not None and x["price"] < last], key=lambda x: -x["price"])
    out = above[:LIQ_EACH_SIDE] + below[:LIQ_EACH_SIDE]
    per = PERIOD_MS.get(tf)
    t = df["t"].to_numpy()
    if per is None:                                                       # 1D: предыдущий календарный месяц
        ts = pd.to_datetime(df["t"], unit="ms", utc=True)
        key = (ts.dt.year * 12 + ts.dt.month).to_numpy()
        names = ("максимум прошлого месяца", "минимум прошлого месяца")
        shorts = ("макс. мес.", "мин. мес.")
    elif per > 86_400_000:                                                # 4H: прошлая неделя (с понедельника, UTC)
        key = (t + 3 * 86_400_000) // per
        names = ("максимум прошлой недели", "минимум прошлой недели")
        shorts = ("макс. нед.", "мин. нед.")
    else:
        key = t // per
        names = ("максимум прошлых суток", "минимум прошлых суток")
        shorts = ("макс. сут.", "мин. сут.")
    prev = key[key < key[-1]]
    if len(prev):
        m = key == prev.max()
        out.append({"price": _f(h[m].max()), "kind": "above", "title": names[0], "short": shorts[0], "source": "period"})
        out.append({"price": _f(lo[m].min()), "kind": "below", "title": names[1], "short": shorts[1], "source": "period"})
    return out


def structure_marks(df: pd.DataFrame, hs: list, ls: list, k0: int) -> list[dict]:
    """HH/LH на максимумах и HL/LL на минимумах — структура рынка."""
    out, t = [], df["t"]
    for pts, top in ((hs, True), (ls, False)):
        side = []
        for (_, p0), (i, p) in zip(pts, pts[1:]):
            if i < k0:
                continue
            lab = ("HH" if p > p0 else "LH") if top else ("HL" if p > p0 else "LL")
            side.append({"time": _sec(t.iat[i]), "position": "aboveBar" if top else "belowBar", "kind": "structure",
                         "text": lab, "up": lab in ("HH", "HL")})
        out += side[-MAX_STRUCTURE:]
    return out


def pattern_marks(df: pd.DataFrame, hs: list, ls: list, k0: int) -> list[dict]:
    """Разворотные свечные модели — только у точек разворота (±1 свеча), иначе график шумит."""
    o, h, lo, c, t = (df[k].to_numpy() for k in ("o", "h", "l", "c", "t"))
    lows = {i for i, _ in ls}
    highs = {i for i, _ in hs}
    out = []
    for i in range(max(k0, 1), len(df)):
        near_low = any(j in lows for j in (i - 1, i, i + 1))
        near_high = any(j in highs for j in (i - 1, i, i + 1))
        if not (near_low or near_high):
            continue
        rng, body = h[i] - lo[i], abs(c[i] - o[i])
        if rng <= 0:
            continue
        up_w, lo_w = h[i] - max(o[i], c[i]), min(o[i], c[i]) - lo[i]
        name = None
        if near_low and c[i - 1] < o[i - 1] and c[i] > o[i] and o[i] <= c[i - 1] and c[i] >= o[i - 1]:
            name = "бычье поглощение"
        elif near_high and c[i - 1] > o[i - 1] and c[i] < o[i] and o[i] >= c[i - 1] and c[i] <= o[i - 1]:
            name = "медвежье поглощение"
        elif near_low and body > 0.1 * rng and lo_w >= 2 * body and up_w <= body:
            name = "молот"
        elif near_high and body > 0.1 * rng and up_w >= 2 * body and lo_w <= body:
            name = "падающая звезда"
        if name:
            bull = name in ("бычье поглощение", "молот")
            out.append({"time": _sec(t[i]), "position": "belowBar" if bull else "aboveBar", "kind": "pattern",
                        "text": SHORT[name], "name": name, "up": bull})
    return out[-MAX_PATTERNS:]


def setup_marks(setups: list[dict], first_ms: int, tf_ms: int) -> list[dict]:
    """Прошлые сценарии стратегий (журнал live forward) и их итог."""
    out = []
    for s in setups:
        if s.get("status") not in ("LONG SETUP", "SHORT SETUP") or int(s["bar_close_ms"]) < first_ms:
            continue
        long = s["direction"] == "long"
        res = OUTCOME.get(s.get("outcome") or "pending", s.get("outcome"))
        r = s.get("r_gross")
        out.append({"time": _sec(int(s["bar_close_ms"]) - tf_ms), "position": "belowBar" if long else "aboveBar", "kind": "setup",
                    "text": f"{'LONG' if long else 'SHORT'} → {res}" + (f" {r:+.1f}R" if r is not None else ""),
                    "strategy": s["strategy"],
                    "up": long, "outcome": s.get("outcome")})
    return out


def build(rows: list, tf: str, *, setups: list[dict] | None = None, shown: int = SHOWN) -> dict:
    df = E.frame(rows)
    n = len(df)
    if n < 30:
        return {"ok": False, "reason": f"мало закрытых свечей для разметки: {n}"}
    k0 = max(0, n - shown)
    t, o, h, lo, c, v = (df[k] for k in ("t", "o", "h", "l", "c", "v"))
    atr = float(I.atr(h, lo, c).iat[-1])
    price = float(c.iat[-1])
    win = _window(tf)
    hs, ls = E.swings(df, win, lookback=n)
    ema = {str(p): _series(t, I.ema(c, p), max(k0, p - 1)) for p in (20, 50, 200) if n >= p}
    mid, sd = c.rolling(20).mean(), c.rolling(20).std(ddof=0)
    ml, al, hist = I.macd(c)
    tp = (h + lo + c) / 3
    w = df.iloc[k0:]
    cv = w["v"].cumsum()
    vwap = (tp.iloc[k0:] * w["v"]).cumsum() / cv.where(cv > 0)
    out = {
        "ok": True, "tf": tf, "price": _f(price), "atr": _f(atr),
        "ema": ema,
        "bb": {"upper": _series(t, mid + 2 * sd, k0), "mid": _series(t, mid, k0), "lower": _series(t, mid - 2 * sd, k0)},
        "rsi": _series(t, I.rsi(c), k0),
        "macd": {"line": _series(t, ml, k0), "avg": _series(t, al, k0), "hist": _series(t, hist, k0)},
        "vwap": {"period": [[_sec(w["t"].iat[i]), _f(vwap.iat[i])] for i in range(len(w)) if _f(vwap.iat[i]) is not None]},
        "zones": zones(hs, ls, price, atr),
        "trend_lines": trend_lines(df, hs, ls, k0, atr),
        "liquidity": liquidity(df, hs, ls, k0, atr, tf),
        "profile": volume_profile(w),
        "markers": sorted(structure_marks(df, hs, ls, k0) + pattern_marks(df, hs, ls, k0)
                          + setup_marks(setups or [], int(df["t"].iat[k0]) + E.TF_MS[tf], E.TF_MS[tf]),
                          key=lambda m: m["time"]),
    }
    if tf in ("5m", "15m", "1h"):                                         # VWAP текущих суток (UTC)
        day = df["t"] // 86_400_000
        cur = df[day == day.iat[-1]]
        if len(cur):
            dv = cur["v"].cumsum()
            dvw = (((cur["h"] + cur["l"] + cur["c"]) / 3) * cur["v"]).cumsum() / dv.where(dv > 0)
            out["vwap"]["day"] = [[_sec(cur["t"].iat[i]), _f(dvw.iat[i])] for i in range(len(cur)) if _f(dvw.iat[i]) is not None]
    vp = out["vwap"]["period"][-1][1] if out["vwap"]["period"] else None
    out["text"] = describe(out, price, vp)
    return out


def describe(o: dict, price: float, vwap: float | None) -> dict:
    """Короткие строки для экрана «Рынок»: то же, что нарисовано."""
    px = (lambda x: (f"{x:,.2f}".replace(",", " ") if x >= 100 else f"{x:.6g}").replace(".", ","))
    avg = None
    if vwap:
        avg = f"VWAP периода {px(vwap)} — цена {'выше' if price > vwap else 'ниже'} средней на {abs(price / vwap - 1) * 100:.1f}%"
    liq = [f"{x['title']} {px(x['price'])}" for x in o["liquidity"] if x.get("price")]
    pr = o.get("profile")
    prof = f"POC {px(pr['poc'])} · зона стоимости {px(pr['val'])}–{px(pr['vah'])}" if pr else None
    tl = [x["title"] for x in o["trend_lines"]]
    name = {"support": "поддержка", "resistance": "сопротивление", "current": "цена в зоне"}
    zs = [f"{name[z['kind']]} {px(z['low'])}–{px(z['high'])} (касаний {z['touches']})" for z in o["zones"]]
    return {"average": avg, "liquidity": "; ".join(liq[:4]) or None, "profile": prof, "trend_lines": ", ".join(tl) or None,
            "zones": "; ".join(zs) or None}
