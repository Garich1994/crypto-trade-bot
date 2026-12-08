"""Аудит качества данных MT5 для исследований (P0 директивы QUANT INTELLIGENCE).

Каждая проверка — функция над рядом баров (UTC, как в хранилище), воспроизводима и покрыта тестами
(`tests/test_mt5_quant_p0.py`). Котировки остаются в личном хранилище; в отчёт попадают только агрегаты.

Проверки:
* `ohlc_consistency` — high ≥ max(open, close), low ≤ min(open, close), цены > 0;
* `frozen_runs` — «замёрзшие» котировки: серии подряд идущих баров с нулевым диапазоном (o = h = l = c);
* `server_alignment` — бары D1/H4 начинаются на границе суток/4 часов СЕРВЕРНОГО времени (проверка перевода
  серверного времени в UTC с переходами на летнее время); бары D1 в субботу/воскресенье сервера;
* `weekly_open_hours` — час UTC первого бара недели по годам: открытие рынка в 17:00 Нью-Йорка даёт 21:00 или
  22:00 UTC; другой час в каком-то году означает, что модель часового пояса сервера для этого года неверна;
* `cross_tf` — старший таймфрейм совпадает с агрегатом младшего (H1 → D1 по серверным суткам): максимум,
  минимум и закрытие;
* `spread_profile` — медианный спред по часу серверного времени (по M5) и спред в баре ролловера 00:00;
* `rollover_entry` — как бы повёл себя отдел на открытии дневного бара (полночь сервера = ролловер):
  проходит ли фильтр спреда SPREAD_ANOMALY и через сколько минут спред нормализуется.

Ограничение MT5: спред бара — МИНИМАЛЬНЫЙ спред за бар, поэтому любые оценки спреда по барам занижены
(оптимистичны); фактический спред в момент ордера может быть только больше.
"""
from __future__ import annotations

import time

import numpy as np

from brokers.mt5.servertime import ServerTZ

DAY = 86400
TF_S = {"1m": 60, "5m": 300, "15m": 900, "30m": 1800, "1h": 3600, "4h": 14400, "1d": DAY, "1w": 7 * DAY}


def arrays(rows: list[dict]) -> dict[str, np.ndarray]:
    return {"t": np.array([r["open_time_ms"] // 1000 for r in rows], dtype=np.int64),
            "o": np.array([r["open"] for r in rows], float), "h": np.array([r["high"] for r in rows], float),
            "l": np.array([r["low"] for r in rows], float), "c": np.array([r["close"] for r in rows], float),
            "sp": np.array([r.get("spread_points") or 0 for r in rows], float)}


def ohlc_consistency(a: dict) -> dict:
    o, h, lo, c = a["o"], a["h"], a["l"], a["c"]
    eps = 1e-9 * np.maximum(1.0, np.abs(c))
    return {"bars": int(len(c)),
            "high_below_body": int(np.sum(h + eps < np.maximum(o, c))),
            "low_above_body": int(np.sum(lo - eps > np.minimum(o, c))),
            "high_below_low": int(np.sum(h + eps < lo)),
            "non_positive": int(np.sum((o <= 0) | (h <= 0) | (lo <= 0) | (c <= 0)))}


def frozen_runs(a: dict, *, min_run: int = 5) -> dict:
    """Серии ≥ min_run подряд баров с нулевым диапазоном (котировка не менялась весь бар)."""
    flat = (a["h"] - a["l"]) <= 0
    runs, cur, longest = 0, 0, 0
    for f in flat:
        if f:
            cur += 1
        else:
            if cur >= min_run:
                runs += 1
            longest = max(longest, cur)
            cur = 0
    if cur >= min_run:
        runs += 1
    longest = max(longest, cur)
    return {"zero_range_bars": int(flat.sum()), "zero_range_share": round(float(flat.mean()), 6) if len(flat) else 0.0,
            "runs_ge_min": runs, "min_run": min_run, "longest_run": int(longest)}


def server_alignment(a: dict, tf: str, tz: ServerTZ) -> dict:
    step = TF_S[tf]
    srv = np.array([tz.to_server(int(x)) for x in a["t"]], dtype=np.int64)
    off = srv % step
    dow = ((srv // DAY) + 4) % 7                      # 0 = воскресенье (1970-01-01 — четверг)
    out = {"bars": int(len(srv)), "misaligned": int(np.sum(off != 0))}
    if tf == "1d":
        out["saturday_bars"] = int(np.sum(dow == 6))
        out["sunday_bars"] = int(np.sum(dow == 0))
    return out


def weekly_open_hours(a: dict) -> dict:
    """Час UTC первого бара после перерыва ≥ 36 ч (открытие недели), по годам."""
    t = a["t"]
    if len(t) < 2:
        return {}
    idx = np.flatnonzero(np.diff(t) >= 36 * 3600) + 1
    out: dict[int, dict[int, int]] = {}
    for i in idx:
        g = time.gmtime(int(t[i]))
        out.setdefault(g.tm_year, {}).setdefault(g.tm_hour, 0)
        out[g.tm_year][g.tm_hour] += 1
    return {y: dict(sorted(v.items())) for y, v in sorted(out.items())}


def weekly_open_unexpected(hours_by_year: dict, allowed=(21, 22)) -> dict:
    """Доля открытий недели не в 21/22 UTC по годам (ожидаемо 0; праздники могут дать единичные отклонения)."""
    out = {}
    for y, hs in hours_by_year.items():
        n = sum(hs.values())
        bad = sum(v for h, v in hs.items() if h not in allowed)
        out[y] = {"weeks": n, "unexpected": bad}
    return out


def cross_tf(lo: dict, hi: dict, tz: ServerTZ, *, hi_tf: str = "1d", lo_tf: str = "1h", tol_points: float = 0.0,
             point: float = 1e-5) -> dict:
    """Сравнить бары старшего таймфрейма с агрегатом младшего по тем же серверным периодам."""
    step = TF_S[hi_tf]
    srv_lo = np.array([tz.to_server(int(x)) for x in lo["t"]], dtype=np.int64) // step
    srv_hi = np.array([tz.to_server(int(x)) for x in hi["t"]], dtype=np.int64) // step
    first, last = srv_lo.min(initial=0), srv_lo.max(initial=-1)
    keys, start = np.unique(srv_lo, return_index=True)
    end = np.r_[start[1:], len(srv_lo)]
    agg_h = np.maximum.reduceat(lo["h"], start) if len(start) else np.array([])
    agg_l = np.minimum.reduceat(lo["l"], start) if len(start) else np.array([])
    agg_c = lo["c"][end - 1] if len(start) else np.array([])
    pos = {int(k): i for i, k in enumerate(keys)}
    tol = tol_points * point + 1e-9
    n = mh = ml = mc = 0
    worst = []
    for j, k in enumerate(srv_hi):
        k = int(k)
        if k <= first or k >= last or k not in pos:          # края ряда младшего ТФ неполные
            continue
        i = pos[k]
        n += 1
        dh = abs(hi["h"][j] - agg_h[i]) > tol
        dl = abs(hi["l"][j] - agg_l[i]) > tol
        dc = abs(hi["c"][j] - agg_c[i]) > tol
        mh, ml, mc = mh + dh, ml + dl, mc + dc
        if (dh or dl or dc) and len(worst) < 5:
            worst.append({"period_start_utc": time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime(int(hi["t"][j]))),
                          "d_high_pts": round(float((hi["h"][j] - agg_h[i]) / point), 1),
                          "d_low_pts": round(float((hi["l"][j] - agg_l[i]) / point), 1),
                          "d_close_pts": round(float((hi["c"][j] - agg_c[i]) / point), 1)})
    return {"compared": n, "high_mismatch": int(mh), "low_mismatch": int(ml), "close_mismatch": int(mc),
            "examples": worst}


def spread_profile(a: dict, tz: ServerTZ) -> dict:
    """Медианный спред (пункты, минимальный за бар) по часу сервера; бар 00:00 сервера — ролловер."""
    srv = np.array([tz.to_server(int(x)) for x in a["t"]], dtype=np.int64)
    hour = (srv % DAY) // 3600
    sp = a["sp"]
    by_h = {int(h): float(np.median(sp[hour == h])) for h in range(24) if np.any(hour == h)}
    roll = sp[(srv % DAY) == 0]
    med = float(np.median(sp)) if len(sp) else 0.0
    return {"median_all": med, "by_server_hour": by_h,
            "rollover_bar_median": float(np.median(roll)) if len(roll) else None,
            "rollover_bar_p90": float(np.quantile(roll, 0.9)) if len(roll) else None,
            "rollover_vs_median": round(float(np.median(roll)) / med, 2) if len(roll) and med > 0 else None}


def rollover_entry(d1: dict, intraday: dict, tz: ServerTZ, *, x: float = 3.0, window_s: int = 7200,
                   lookback: int = 500) -> dict:
    """Фильтр отдела: спред сейчас > x × медианы спредов последних `lookback` дневных баров → отказ.

    Для каждого дневного бара, открывшегося в полночь сервера T, по внутридневным барам [T, T + window_s):
    `first_bar_refused` — спред ПЕРВОГО внутридневного бара уже выше порога (отдел откажет на первом шаге и,
    по текущей логике, больше к этому бару не вернётся); `normal_after_min` — через сколько минут спред впервые
    не выше порога. Спред бара — минимальный за бар, поэтому оценка оптимистична."""
    ti, spi = intraday["t"], intraday["sp"]
    res = {"days": 0, "first_bar_refused": 0, "never_normal_in_window": 0, "delays_min": []}
    for j in range(lookback, len(d1["t"])):
        thr = x * float(np.median(d1["sp"][j - lookback:j]))
        T = int(d1["t"][j])
        a, b = np.searchsorted(ti, T), np.searchsorted(ti, T + window_s)
        if b - a < 2 or ti[a] != T:
            continue
        res["days"] += 1
        ok = np.flatnonzero(spi[a:b] <= thr)
        if spi[a] > thr:
            res["first_bar_refused"] += 1
        if len(ok) == 0:
            res["never_normal_in_window"] += 1
        else:
            res["delays_min"].append((int(ti[a + ok[0]]) - T) / 60)
    d = np.array(res.pop("delays_min"), float)
    res["delay_min_median"] = float(np.median(d)) if len(d) else None
    res["delay_min_p90"] = float(np.quantile(d, 0.9)) if len(d) else None
    res["first_bar_refused_share"] = round(res["first_bar_refused"] / res["days"], 3) if res["days"] else None
    return res
