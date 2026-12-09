"""Пакет «intraday cost» (2026-12-09, ветка trading/research-intraday): новые семейства, направленные на ИЗДЕРЖКИ.

Диагноз прошлых пакетов: на M15–H1 издержки 0.10–0.19 R на сделку при валовом преимуществе ≈ 0. Карта издержек
(`scripts/mt5_cost_map.py`, только отрезок разработки M15) показала: средние по вселенной тянут вверх XPDUSD/XPTUSD
(0.68–0.79 R при стопе 1.5·ATR M15) и широкие спреды EURGBP/NZDUSD/USDCHF/XAGUSD; у пяти инструментов
(EURUSD, GBPUSD, USDJPY, USDCAD, XAUUSD) издержки 0.03–0.08 R при стопе 1.5·ATR M15 и ≤ 0.037 R при стопе 1.5·ATR H1,
меньше всего — в 12–18 UTC (пересечение Лондона и Нью-Йорка).

Основание пакета: (1) только недорогие инструменты `LOW_COST`; (2) условия только в ликвидные часы `SESSION_UTC`;
(3) стоп СТРУКТУРНЫЙ или старшего таймфрейма (диапазон открытия, азиатский диапазон, диапазон дня, бар H4,
ATR H4) — больше R при том же спреде; (4) фильтр издержек `MAX_COST_R`: сделка пропускается, если оценка издержек
(спред бара + 2 проскальзывания, по причинной медиане спредов 500 баров) больше 5 % стопа; (5) варианты
сопровождения позиции (выход по времени, частичная фиксация на 1R) на лучшем прежнем внутридневном семействе.

Правила семейств — новые функции; прежние функции семейств, признаки, симулятор и модель издержек не меняются
(отпечатки допущенных правил прежние). Исполнение — `simulate_ext` (та же модель, что `simulator.simulate`:
вход на открытии t+1 по ask/bid с проскальзыванием, при касании стопа и цели в одном баре — стоп, разрыв — по
открытию), но стоп задаётся РАССТОЯНИЕМ, которое правило знает на закрытом баре t. При `policy="fixed"` и стопе
stop_atr·ATR без фильтра издержек сделки совпадают с `simulate` (тест).

Цель всегда R:R ≥ 2 (правило владельца), стоп ставится брокером (уровень известен при входе).
"""
from __future__ import annotations

import numpy as np
import pandas as pd

from brokers.mt5.research import families as FAM
from brokers.mt5.research import features as F
from brokers.mt5.research.costs import SymbolCosts
from brokers.mt5.research.simulator import Trade

LOW_COST = ("EURUSD", "GBPUSD", "USDJPY", "USDCAD", "XAUUSD")
SESSION_UTC = (7, 17)            # час закрытия бара условия: 07:00 ≤ t_close < 17:00 UTC
MAX_COST_R = 0.05
SPREAD_MED_N = 500
_H4 = 14400


# ---------------------------------------------------------------------------------------------- общие признаки
def _tf_s(b) -> int:
    return FAM.TF_SECONDS.get(b.tf) or 3600


def _lc(b) -> bool:
    return b.symbol in LOW_COST


def _session(b) -> np.ndarray:
    hc = ((b.t + _tf_s(b) - 1) // 3600) % 24                 # час последней секунды бара (UTC)
    return (hc >= SESSION_UTC[0]) & (hc < SESSION_UTC[1])


def _none(b):
    z = np.zeros(len(b), bool)
    return z, z.copy(), np.full(len(b), np.nan)


def h4_bars(b) -> F.Bars:
    """Бары H4 из рабочих баров (H1/M30/M15) по серверному времени — границы как у H4 MetaQuotes-Demo (сутки
    сервера / 4 ч). Последний бар может быть незавершённым — индекс `_h4_closed` его не берёт."""
    key = "ic_h4"
    if key not in b.cache:
        g = (b.t + FAM._server_offset(b.t)) // _H4
        first = np.flatnonzero(np.r_[True, g[1:] != g[:-1]])
        last = np.r_[first[1:] - 1, len(b) - 1]
        b.cache[key] = F.Bars(b.symbol, "4h", FAM._server_to_utc(g[first] * _H4), b.o[first].copy(),
                              np.maximum.reduceat(b.h, first), np.minimum.reduceat(b.l, first), b.c[last].copy(),
                              np.zeros(len(first)))
    return b.cache[key]


def _closed_idx(b, hb, htf: str) -> np.ndarray:
    """Индекс последнего старшего бара, закрытого к закрытию рабочего бара (−1 — нет)."""
    from brokers.mt5 import mtf as M                        # mtf импортирует families — импорт при вызове
    return M.htf_index(b.t, b.tf, hb.t, htf)


def h4_atr(b, n: int = 14) -> np.ndarray:
    """ATR(n) последнего ЗАКРЫТОГО бара H4 на каждом рабочем баре."""
    key = f"ic_h4atr{n}"
    if key not in b.cache:
        hb = h4_bars(b)
        a = F.atr(hb, n)
        j = _closed_idx(b, hb, "4h")
        out = np.full(len(b), np.nan)
        ok = j >= 0
        out[ok] = a[j[ok]]
        b.cache[key] = out
    return b.cache[key]


def prior_day(b) -> dict:
    """Предыдущие ЗАКРЫТЫЕ серверные сутки на каждом рабочем баре: максимум, минимум, диапазон, ATR14(D1), признак
    NR4/NR7 (диапазон — наименьший из 4/7 последних закрытых суток), индекс текущих суток."""
    key = "ic_prior_day"
    if key not in b.cache:
        hb = FAM.htf_bars(b, "1d")
        j = _closed_idx(b, hb, "1d")
        rng = hb.h - hb.l
        a = F.atr(hb, 14)
        nr = {k: (pd.Series(rng).rolling(k, min_periods=k).min().to_numpy() == rng) for k in (4, 7)}
        ok = j >= 0
        jj = np.clip(j, 0, None)

        def pick(x, fill=np.nan):
            out = np.full(len(b), fill, dtype=float)
            out[ok] = x[jj[ok]]
            return out
        cur = np.searchsorted(hb.t, b.t, side="right") - 1      # текущие сутки (начало ≤ бара)
        b.cache[key] = {"h": pick(hb.h), "l": pick(hb.l), "rng": pick(rng), "atr": pick(a),
                        "nr4": pick(nr[4].astype(float), 0) > 0, "nr7": pick(nr[7].astype(float), 0) > 0,
                        "day": cur, "fresh": ok & (j == cur - 1)}   # закрытые сутки — именно вчерашние
    return b.cache[key]


def _session_open(b, session: str) -> np.ndarray:
    day = b.t // 86400
    days = np.unique(day)
    opens = FAM._session_open_utc(days * 86400, session)
    return opens[np.searchsorted(days, day)]


# ---------------------------------------------------------------------------------------------- семейства
# Каждое правило: (long, short, dist) — dist — расстояние стопа от закрытия бара условия (известно на баре t).

def _range_breakout(b, r0: np.ndarray, r1: np.ndarray, w1: np.ndarray):
    """Пробой диапазона [r0, r1) закрытием бара в окне [r1, w1); не более одного условия в день; стоп — за
    противоположной границей диапазона (расстояние от закрытия бара условия)."""
    n = len(b)
    long = np.zeros(n, bool)
    short = np.zeros(n, bool)
    dist = np.full(n, np.nan)
    tf_s = _tf_s(b)
    day = b.t // 86400
    in_rng = (b.t >= r0) & (b.t + tf_s <= r1)
    after = (b.t >= r1) & (b.t + tf_s <= w1)
    for d in np.unique(day[after]):
        sel = np.flatnonzero(day == d)
        r = sel[in_rng[sel]]
        span = int((r1[sel[0]] - r0[sel[0]]) // tf_s)
        if len(r) < max(1, span):
            continue                                          # диапазон неполный (выходной, пропуск данных)
        hi, lo = b.h[r].max(), b.l[r].min()
        for t in sel[after[sel]]:
            if b.c[t] > hi:
                long[t], dist[t] = True, b.c[t] - lo
                break
            if b.c[t] < lo:
                short[t], dist[t] = True, hi - b.c[t]
                break
    return long, short, dist


def ic_orb(b, p):
    """Пробой диапазона первых range_min минут сессии (Лондон/Нью-Йорк, DST каждой страны), окно 3 ч;
    стоп — противоположная граница диапазона."""
    if not _lc(b):
        return _none(b)
    o = _session_open(b, p["session"])
    return _range_breakout(b, o, o + p["range_min"] * 60, o + 3 * 3600)


def ic_asia_london(b, p):
    """Азиатский диапазон (7 ч до открытия Лондона) и его пробой в первые window_h часов Лондона; стоп —
    противоположная граница азиатского диапазона."""
    if not _lc(b):
        return _none(b)
    o = _session_open(b, "london")
    return _range_breakout(b, o - 7 * 3600, o, o + p["window_h"] * 3600)


def ic_nr_day(b, p):
    """Сжатие волатильности D1: вчерашние сутки — NR4/NR7. Сегодня в ликвидные часы — первое закрытие за
    вчерашним максимумом/минимумом; стоп = m × вчерашний диапазон."""
    if not _lc(b):
        return _none(b)
    pdy = prior_day(b)
    ok = pdy["fresh"] & pdy[f"nr{p['nr']}"] & _session(b) & F.valid(b)
    up = FAM._gt(b.c, pdy["h"]) & ok
    dn = FAM._lt(b.c, pdy["l"]) & ok
    long, short = _first_per_day(b, up, dn, pdy["day"])
    dist = np.where(long | short, p["m"] * pdy["rng"], np.nan)
    return long, short, dist


def _first_per_day(b, up, dn, day):
    """Только первое условие в сутках (по любой стороне)."""
    n = len(b)
    long = np.zeros(n, bool)
    short = np.zeros(n, bool)
    seen = set()
    for t in np.flatnonzero(up | dn):
        d = int(day[t])
        if d in seen:
            continue
        seen.add(d)
        if up[t] and not dn[t]:
            long[t] = True
        elif dn[t] and not up[t]:
            short[t] = True
    return long, short


def ic_h4_inside(b, p):
    """Сжатие H4: последний закрытый бар H4 — внутренний (mode=inside, уровни материнского бара) или NR4 среди
    баров H4 (mode=nr4, уровни самого бара). Пока этот бар H4 последний закрытый — первое закрытие рабочего бара
    за уровнем в ликвидные часы; стоп = m × диапазон уровней."""
    if not _lc(b):
        return _none(b)
    hb = h4_bars(b)
    j = _closed_idx(b, hb, "4h")
    rng = hb.h - hb.l
    if p["mode"] == "inside":
        flag = np.r_[False, (hb.h[1:] <= hb.h[:-1]) & (hb.l[1:] >= hb.l[:-1])]
        lv_h, lv_l = np.r_[np.nan, hb.h[:-1]], np.r_[np.nan, hb.l[:-1]]
    else:
        flag = pd.Series(rng).rolling(4, min_periods=4).min().to_numpy() == rng
        lv_h, lv_l = hb.h, hb.l
    ok = j >= 0
    jj = np.clip(j, 0, None)
    f = ok & flag[jj]
    H, L = np.where(f, lv_h[jj], np.nan), np.where(f, lv_l[jj], np.nan)
    live = f & _session(b) & F.valid(b)
    up = FAM._gt(b.c, H) & live
    dn = FAM._lt(b.c, L) & live
    long, short = _first_per_day(b, up, dn, j)                 # одно условие на каждый бар H4-источник
    dist = np.where(long | short, p["m"] * (H - L), np.nan)
    return long, short, dist


def ic_pdhl_reject(b, p):
    """Ложный пробой вчерашнего экстремума: бар вышел за вчерашний максимум и закрылся обратно ниже него —
    шорт (зеркально для минимума), в ликвидные часы, одно условие в сутки; стоп — за экстремумом
    сегодняшнего дня до бара включительно + buffer × ATR(D1)."""
    if not _lc(b):
        return _none(b)
    pdy = prior_day(b)
    ok = pdy["fresh"] & _session(b) & F.valid(b)
    day = pdy["day"]
    hod = pd.Series(b.h).groupby(day).cummax().to_numpy()      # максимум суток до бара t включительно
    lod = pd.Series(b.l).groupby(day).cummin().to_numpy()
    sh = ok & FAM._gt(b.h, pdy["h"]) & FAM._lt(b.c, pdy["h"])
    lo = ok & FAM._lt(b.l, pdy["l"]) & FAM._gt(b.c, pdy["l"])
    long, short = _first_per_day(b, lo, sh, day)
    buf = p["buffer"] * pdy["atr"]
    dist = np.where(short, hod + buf - b.c, np.where(long, b.c - (lod - buf), np.nan))
    return long, short, dist


def _h4stop(b, base, p):
    if not _lc(b):
        return _none(b)
    lo, sh = base
    live = _session(b)
    lo, sh = lo & live, sh & live
    dist = np.where(lo | sh, p["stop_k"] * h4_atr(b), np.nan)
    return lo, sh, dist


def ic_h4stop_donchian(b, p):
    """Пробой канала Дончиана (прежнее правило) на H1 в ликвидные часы, стоп = stop_k × ATR(H4)."""
    return _h4stop(b, FAM.donchian_breakout(b, {"n": p["n"]}), p)


def ic_h4stop_volbreak(b, p):
    """Широкий бар с закрытием у края (прежнее правило volatility_breakout, функция не меняется) на H1 в ликвидные
    часы, стоп = stop_k × ATR(H4)."""
    return _h4stop(b, FAM.volatility_breakout(b, {"k": p["k"]}), p)


def ic_h4stop_mtf(b, p):
    """Тренд D1 + откат RSI (прежнее правило mtf_trend, pull=35) на M30 в ликвидные часы, стоп = stop_k × ATR(H4)."""
    return _h4stop(b, FAM.mtf_trend(b, {"d_ema": p["d_ema"], "pull": 35}), p)


BB_PARAMS = {"n": 20, "k": 2.5}          # выбор прежнего исследования bollinger_reversion 1h (лучшее IS среди H1)


def ic_bb(b, p):
    """Прежнее bollinger_reversion (n=20, k=2.5) на недорогих инструментах; стоп = stop_atr × ATR рабочего
    таймфрейма (как в исходном исследовании). Варианты сопровождения — в политике выхода семейства."""
    if not _lc(b):
        return _none(b)
    lo, sh = FAM.bollinger_reversion(b, BB_PARAMS)
    dist = np.where(lo | sh, p.get("stop_atr", 1.5) * F.atr(b), np.nan)
    return lo, sh, dist


# ---------------------------------------------------------------------------------------------- исполнение
def spread_median_causal(b) -> np.ndarray:
    """Медиана ненулевых спредов (пункты) за последние 500 баров ДО бара t включительно."""
    key = "ic_spmed"
    if key not in b.cache:
        s = pd.Series(np.where(b.spread > 0, b.spread, np.nan))
        b.cache[key] = s.rolling(SPREAD_MED_N, min_periods=20).median().ffill().to_numpy()
    return b.cache[key]


def cost_gate(b, dist: np.ndarray, pt: float, max_cost_r: float = MAX_COST_R) -> np.ndarray:
    """True, если оценка издержек (спред бара условия, не меньше причинной медианы, + 2 × 0.25 медианы) ≤ max_cost_r
    стопа. Только данные по бар t включительно."""
    med = spread_median_causal(b)
    est = (np.maximum(b.spread, med) + 0.5 * med) * pt
    with np.errstate(invalid="ignore", divide="ignore"):
        return np.isfinite(est) & np.isfinite(dist) & (dist > 0) & (est / dist <= max_cost_r)


POLICIES = ("fixed", "tstop", "partial")


def simulate_ext(b: F.Bars, long: np.ndarray, short: np.ndarray, dist: np.ndarray, costs: SymbolCosts, *, rr: float,
                 max_bars: int, policy: str = "fixed", tstop_n: int | None = None, tstop_r: float = 0.5,
                 partial_r: float = 1.0, partial_frac: float = 0.5, max_cost_r: float | None = MAX_COST_R,
                 start_i: int = 0, end_i: int | None = None) -> list[Trade]:
    """Сделки с входом в [start_i, end_i); стоп = dist[t] от цены входа, цель = rr × dist[t].

    * fixed   — стоп и цель неизменны (как simulate);
    * tstop   — если к закрытию tstop_n-го бара позиции результат по закрытию < tstop_r R — выход по закрытию
                (рыночный, с проскальзыванием);
    * partial — partial_frac позиции фиксируется лимитом на +partial_r R (без проскальзывания); остаток — стоп в
                безубыток (вход ± проскальзывание) со СЛЕДУЮЩЕГО бара, цель прежняя. В баре касания и стопа, и
                уровня частичной фиксации — стоп (консервативно).
    R сделки = чистый результат (обе части) / риск до исходного стопа."""
    if policy not in POLICIES:
        raise ValueError(f"политика {policy!r} не реализована")
    n = len(b)
    end_i = n if end_i is None else min(end_i, n)
    sp = costs.spread_pts * costs.pt
    gate = cost_gate(b, dist, costs.pt, max_cost_r) if max_cost_r is not None else np.ones(n, bool)
    out: list[Trade] = []
    s0 = max(0, start_i - 1)
    sig = np.flatnonzero((long | short)[s0:max(0, end_i - 1)]) + s0
    free_from = 0
    for t in sig:
        e = t + 1
        if e < free_from or e >= n or e < start_i:
            continue
        if long[t] and short[t]:
            continue
        side = 1 if long[t] else -1
        d = float(dist[t])
        if not np.isfinite(d) or d <= 0 or not gate[t]:
            continue
        entry = b.o[e] + (sp[e] + costs.slip if side > 0 else -costs.slip)
        stop0 = entry - side * d
        stop, target = stop0, entry + side * rr * d
        p_lvl = entry + side * partial_r * d
        last = min(n - 1, e + max_bars - 1)
        part_done = False
        part_px = None
        res = None
        mae = 0.0
        for k in range(e, last + 1):
            if side > 0:
                lo, hi, op = b.l[k], b.h[k], b.o[k]
                hit_s, hit_t = lo <= stop, hi >= target
                hit_p = hi >= p_lvl
                adv = entry - lo
            else:
                lo, hi, op = b.l[k] + sp[k], b.h[k] + sp[k], b.o[k] + sp[k]
                hit_s, hit_t = hi >= stop, lo <= target
                hit_p = lo <= p_lvl
                adv = hi - entry
            mae = max(mae, adv)                                  # как simulate: худшая цена баров до выхода включительно
            if hit_s:
                px = (min(op, stop) if side > 0 else max(op, stop)) - side * costs.slip
                res = (k, px, "stop")
                break
            if policy == "partial" and not part_done and hit_p:
                part_done = True
                part_px = max(op, p_lvl) if side > 0 else min(op, p_lvl)
            if hit_t:
                px = max(op, target) if side > 0 else min(op, target)
                res = (k, px, "target")
                break
            if k == last:
                break
            # решения по закрытию бара k — действуют со следующего бара
            close_k = b.c[k] if side > 0 else b.c[k] + sp[k]
            if policy == "tstop" and k - e + 1 == tstop_n and side * (close_k - entry) < tstop_r * d:
                res = (k, close_k - side * costs.slip, "tstop")
                break
            if policy == "partial" and part_done:
                be = entry + side * (costs.slip + 1e-12)
                stop = max(stop, be) if side > 0 else min(stop, be)
        if res is None:
            px = (b.c[last] if side > 0 else b.c[last] + sp[last]) - side * costs.slip
            res = (last, px, "time" if last == e + max_bars - 1 else "end")
        x, px, reason = res
        exit_t = int(b.t[x] + (b.t[min(x + 1, n - 1)] - b.t[x] if x + 1 < n else 0))
        entry_t = int(b.t[e])
        move = side * (px - entry)
        if part_done:
            move = partial_frac * side * (part_px - entry) + (1 - partial_frac) * move
            reason = f"partial+{reason}"
        gross = float(costs.usd(move * costs.cs, exit_t))
        risk = float(costs.usd((d + costs.slip) * costs.cs, entry_t))
        swap = costs.swap_per_lot_usd(side, entry_t, exit_t)       # консервативно: на весь объём до выхода остатка
        comm = costs.commission_per_lot()
        pnl = gross + swap - comm
        mae_usd = float(costs.usd(max(0.0, mae) * costs.cs, exit_t))
        notional = float(costs.usd(entry * costs.cs, entry_t))
        out.append(Trade(b.symbol, side, int(e), int(x), entry_t, exit_t, float(entry), float(px), float(stop0), float(target),
                         reason, risk, gross, swap, comm, pnl, mae_usd, notional, pnl / risk if risk > 0 else 0.0))
        free_from = x + 1
    return out


# ---------------------------------------------------------------------------------------------- регистрация
_RR = (2.0, 3.0)
#: имя -> (функция, таймфреймы, сетка условий/стопа, политика, max_bars по таймфрейму, метка, описание)
SPECS: dict[str, dict] = {}


def _spec(name, fn, tfs, grid, *, policy="fixed", max_bars, label, desc, extra_exit=None):
    exit_grid = {"rr": _RR, **(extra_exit or {})}
    SPECS[name] = {"fn": fn, "tfs": tfs, "grid": grid, "policy": policy, "max_bars": max_bars, "label": label,
                   "desc": desc, "exit_grid": exit_grid}


_spec("ic_orb_london", ic_orb, ("15m",), {"session": ("london",), "range_min": (30, 60)}, max_bars={"15m": 40},
      label="Session ORB (structural stop)", desc="пробой диапазона открытия Лондона, стоп за диапазоном, недорогие")
_spec("ic_orb_newyork", ic_orb, ("15m",), {"session": ("newyork",), "range_min": (30, 60)}, max_bars={"15m": 40},
      label="Session ORB (structural stop)", desc="пробой диапазона открытия Нью-Йорка, стоп за диапазоном, недорогие")
_spec("ic_asia_london", ic_asia_london, ("15m",), {"window_h": (3, 5)}, max_bars={"15m": 40},
      label="Asian range breakout", desc="пробой азиатского диапазона в Лондоне, стоп за диапазоном, недорогие")
_spec("ic_nr_day", ic_nr_day, ("1h", "30m"), {"nr": (4, 7), "m": (0.5, 1.0)}, max_bars={"1h": 24, "30m": 48},
      label="D1 volatility contraction", desc="NR4/NR7-сутки → пробой вчерашнего экстремума, стоп m × диапазон дня")
_spec("ic_h4_inside", ic_h4_inside, ("1h",), {"mode": ("inside", "nr4"), "m": (0.5, 1.0)}, max_bars={"1h": 48},
      label="H4 inside/NR4 breakout", desc="внутренний/NR4 бар H4 → пробой на H1, стоп m × диапазон бара H4")
_spec("ic_pdhl_reject", ic_pdhl_reject, ("30m", "15m"), {"buffer": (0.1, 0.25)}, max_bars={"30m": 32, "15m": 48},
      label="Failed breakout at prior-day H/L", desc="ложный пробой вчерашнего экстремума, стоп за экстремумом дня")
_spec("ic_h4stop_donchian", ic_h4stop_donchian, ("1h",), {"n": (20, 55), "stop_k": (1.0, 1.5)},
      max_bars={"1h": 120}, label="Breakout, H4-ATR stop", desc="Дончиан на H1, стоп stop_k × ATR(H4), недорогие")
_spec("ic_h4stop_volbreak", ic_h4stop_volbreak, ("1h",), {"k": (2.0, 2.5), "stop_k": (1.0, 1.5)},
      max_bars={"1h": 120}, label="Volatility breakout, H4-ATR stop", desc="широкий бар на H1, стоп по ATR(H4)")
_spec("ic_h4stop_mtf", ic_h4stop_mtf, ("30m",), {"d_ema": (20, 50), "stop_k": (1.0, 1.5)},
      max_bars={"30m": 160}, label="MTF pullback, H4-ATR stop", desc="тренд D1 + откат RSI на M30, стоп по ATR(H4)")
_spec("ic_bb_fixed", ic_bb, ("1h",), {"stop_atr": (1.5, 2.5)}, max_bars={"1h": 48},
      label="Mean reversion, low-cost (control)", desc="bollinger_reversion 20/2.5 на недорогих, выходы неизменны")
_spec("ic_bb_tstop", ic_bb, ("1h",), {"stop_atr": (1.5, 2.5)}, policy="tstop", max_bars={"1h": 48},
      extra_exit={"tstop_n": (6, 12)}, label="Mean reversion + time stop",
      desc="то же + выход по времени: через N баров при результате < +0.5R")
_spec("ic_bb_partial", ic_bb, ("1h",), {"stop_atr": (1.5, 2.5)}, policy="partial", max_bars={"1h": 48},
      label="Mean reversion + partial 1R", desc="то же + 50 % на +1R, остаток — стоп в безубыток, цель прежняя")

EXIT_KEYS = ("rr", "tstop_n")
RULE_DEPS = ("brokers.mt5.research.intraday",)


def _make(name: str):
    sp = SPECS[name]

    def signals(b, p):
        lo, sh, _ = sp["fn"](b, p)
        return FAM._mask(b, lo, sh)
    signals.__name__ = name
    signals.rule_deps = RULE_DEPS

    def ext(b, params, costs, tf, *, start_i=0, end_i=None, lo=None, sh=None, dist=None):
        if lo is None:
            lo, sh, dist = sp["fn"](b, params)
            lo, sh = FAM._mask(b, lo, sh)
        return simulate_ext(b, lo, sh, dist, costs, rr=params["rr"], max_bars=sp["max_bars"][tf],
                            policy=sp["policy"], tstop_n=params.get("tstop_n"), start_i=start_i, end_i=end_i)
    signals.ext_simulate = ext
    signals.ext_rule = sp["fn"]
    signals.ext_spec = sp
    return signals


def register() -> None:
    for name, sp in SPECS.items():
        if name in FAM.FAMILIES:
            continue
        FAM._reg(FAM.Family(name, sp["label"], sp["desc"], dict(sp["grid"]), tfs=sp["tfs"],
                            exit_grid=sp["exit_grid"]), _make(name))


def random_trades(fn, b, params, costs, tf, rng, *, start_i, end_i, k: int, long_share: float) -> list:
    """Случайный контроль для семейств пакета: случайные бары в тех же ликвидных часах, та же доля лонгов, стоп —
    ATR рабочего таймфрейма × отношение «стоп/ATR», случайно взятое из условий правила на этом инструменте; те же
    цель, политика и фильтр издержек."""
    sp = fn.ext_spec
    lo, sh, dist = sp["fn"](b, params)
    a = F.atr(b)
    with np.errstate(invalid="ignore", divide="ignore"):
        ratio = (dist / a)[(lo | sh) & np.isfinite(dist) & (a > 0)]
    ratio = ratio[np.isfinite(ratio) & (ratio > 0)]
    if not len(ratio):
        return []
    ok = np.flatnonzero((F.valid(b) & _session(b))[start_i:end_i - 1]) + start_i
    if not len(ok):
        return []
    pick = rng.choice(ok, size=min(len(ok), k * 3), replace=False)
    side = rng.random(len(pick)) < long_share
    L = np.zeros(len(b), bool)
    S = np.zeros(len(b), bool)
    L[pick[side]] = True
    S[pick[~side]] = True
    D = np.full(len(b), np.nan)
    D[pick] = a[pick] * rng.choice(ratio, size=len(pick))
    return fn.ext_simulate(b, params, costs, tf, start_i=start_i, end_i=end_i, lo=L, sh=S, dist=D)
