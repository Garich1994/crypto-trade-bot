"""Политики сопровождения позиции для виртуальных сделок поверх модели исполнения исследования.

Модель исполнения — та же, что в `research.simulator.simulate`: цены баров MT5 — bid; лонг открывается по ask
(bid + спред) и закрывается по bid, шорт — наоборот; условие известно на ЗАКРЫТИИ бара t, вход — на открытии бара
t+1 с проскальзыванием; разрыв через стоп — по открытию; при касании стопа и цели в одном баре — стоп (консервативно).
Политика `fixed` с издержками исследования воспроизводит `simulate` сделка в сделку (тест). Изменение стопа и
решение о выходе принимаются ПО ЗАКРЫТИЮ бара k и действуют с бара k+1 — без заглядывания внутрь бара.

Политики (каждая — отдельная версия стратегии; параметры не считаются оптимальными заранее):
* fixed        — стоп и цель неизменны; R:R любой (0.5, 1, 1.5, 2, 3 …);
* be1r         — после +1R (по максимуму/минимуму закрытого бара) стоп переносится в безубыток;
* ladder       — безубыток после +1R; после +2R стоп фиксирует +1R, цель снимается, стоп следует за закрытием на
                 stop_atr·ATR (сопровождение тренда);
* atr_trail    — цели нет, стоп следует за экстремумом закрытий на расстоянии stop_atr·ATR (chandelier);
* time_exit    — цели нет, защитный стоп; выход по закрытию N-го бара (N = max_bars варианта);
* reversal     — цели нет, защитный стоп; выход на открытии следующего бара, когда на закрытом баре выполнено
                 ПРОТИВОПОЛОЖНОЕ правило того же семейства;
* vol_regime   — цели нет, защитный стоп; выход на открытии следующего бара, когда ATR(14) закрытого бара опустился
                 ниже медианы ATR предыдущих VOL_MED_BARS баров (режим волатильности сменился на спокойный);
* dyn_tp       — объявлена, не реализована: ValueError.
Выход по времени — на закрытии max_bars-го бара у всех политик, как в исследовании.

Время выхода (`exit_t`) — момент закрытия бара выхода (открытие бара + длительность таймфрейма), у выхода на
открытии — время открытия бара. Оно не зависит от того, есть ли в ряду следующий бар (в p2-shadow-1 у сделки,
закрытой на последнем баре, оно менялось на следующем проходе). Свопы считаются по полуночам сервера строго до
момента выхода.
"""
from __future__ import annotations

import numpy as np
import pandas as pd

from brokers.mt5.mtf import TF_SECONDS
from brokers.mt5.research import features as F
from brokers.mt5.research.costs import SymbolCosts

POLICIES = ("fixed", "be1r", "ladder", "atr_trail", "time_exit", "reversal", "vol_regime")
DECLARED = POLICIES + ("dyn_tp",)
WITH_TARGET = ("fixed", "be1r", "ladder")
VOL_MED_BARS = 100


def latency_shift(long: np.ndarray, short: np.ndarray, bars: int) -> tuple[np.ndarray, np.ndarray]:
    """Задержка решения на `bars` баров: условие бара t исполняется на открытии бара t+1+bars (цикл отдела
    медленнее таймфрейма, например M1 при цикле 60 с → 1 бар)."""
    if bars <= 0:
        return long, short
    lo = np.zeros_like(long)
    sh = np.zeros_like(short)
    lo[bars:], sh[bars:] = long[:-bars], short[:-bars]
    return lo, sh


def slip_series(costs: SymbolCosts, n: int) -> np.ndarray:
    """Проскальзывание по барам (цена): причинная модель издержек даёт ряд, модель исследования — одно число."""
    s = getattr(costs, "slip_arr", None)
    return np.asarray(s, float) if s is not None else np.full(n, float(costs.slip))


def bar_close_t(b: F.Bars, x: int) -> int:
    """Момент закрытия бара x — по длительности таймфрейма, без следующего бара ряда."""
    tf_s = TF_SECONDS.get(b.tf)
    if tf_s:
        return int(b.t[x]) + int(tf_s)
    n = len(b)
    return int(b.t[x] + (b.t[min(x + 1, n - 1)] - b.t[x] if x + 1 < n else 0))


def vol_calm(b: F.Bars) -> np.ndarray:
    """True на баре k, если ATR(14)[k] ниже медианы ATR баров k−VOL_MED_BARS … k−1 (только прошлое)."""
    a = F.atr(b)
    med = pd.Series(a).shift(1).rolling(VOL_MED_BARS, min_periods=VOL_MED_BARS).median().to_numpy()
    with np.errstate(invalid="ignore"):
        return np.isfinite(med) & (a < med)


class _Ctx:
    def __init__(self, b, long, short, costs, *, stop_atr, rr, max_bars, policy, last_closed_i, stop_slip_spreads):
        if policy not in POLICIES:
            raise ValueError(f"политика {policy!r} не реализована (объявлены: {', '.join(DECLARED)})")
        self.b, self.long, self.short, self.costs = b, long, short, costs
        self.n = len(b)
        self.lc = self.n - 1 if last_closed_i is None else min(last_closed_i, self.n - 1)
        self.prospective = last_closed_i is not None
        self.stop_atr, self.rr, self.max_bars, self.policy = stop_atr, rr, max_bars, policy
        self.stop_slip_spreads = stop_slip_spreads
        self.a = F.atr(b)
        self.sp = costs.spread_pts * costs.pt
        self.slip = slip_series(costs, self.n)
        self.calm = vol_calm(b) if policy == "vol_regime" else None

    def commission(self, entry_px: float, entry_t: int) -> float:
        fn = getattr(self.costs, "commission_usd", None)
        return float(fn(entry_px, entry_t)) if fn else float(self.costs.commission_per_lot())


def _manage(cx: _Ctx, side: int, t: int, e: int, entry: float, d: float, *, target0=None, risk_usd=None) -> dict:
    """Сопровождение одной позиции с бара входа e до выхода или последнего закрытого бара."""
    b, sp, slip, costs = cx.b, cx.sp, cx.slip, cx.costs
    n, lc, policy = cx.n, cx.lc, cx.policy
    stop0 = entry - side * d
    has_target = policy in WITH_TARGET
    if target0 is None and has_target:
        target0 = entry + side * cx.rr * d
    stop, target = stop0, target0
    horizon = e + cx.max_bars - 1
    last = min(n - 1, horizon)
    mfe = mae = 0.0
    ext = entry                                   # экстремум закрытий в пользу позиции (для трейлинга)
    res = None                                    # (бар, цена, причина, выход на открытии)
    pending = None                                # решение по закрытию бара: выйти на открытии следующего
    for k in range(e, last + 1):
        if k > lc:
            break
        if pending:
            op = b.o[k] if side > 0 else b.o[k] + sp[k]
            px = op - side * slip[k]
            mfe, mae = max(mfe, side * (px - entry)), max(mae, side * (entry - px))
            res = (k, px, pending, True)
            break
        if side > 0:
            lo, hi, op = b.l[k], b.h[k], b.o[k]
            hit_s, hit_t = lo <= stop, has_target and hi >= target
            fav, adv = hi - entry, entry - lo
        else:
            lo, hi, op = b.l[k] + sp[k], b.h[k] + sp[k], b.o[k] + sp[k]
            hit_s, hit_t = hi >= stop, has_target and lo <= target
            fav, adv = entry - lo, hi - entry
        if hit_s:
            ss = slip[k] if cx.stop_slip_spreads is None else cx.stop_slip_spreads * sp[k]
            px = (min(op, stop) if side > 0 else max(op, stop)) - side * ss
            mae = max(mae, side * (entry - px))        # после выхода движение цены позиции не касается
            res = (k, px, "stop", False)
            break
        if hit_t:
            px = max(op, target) if side > 0 else min(op, target)
            mfe, mae = max(mfe, side * (px - entry)), max(mae, adv)   # adv < d: иначе стоп был бы первым
            res = (k, px, "target", False)
            break
        mfe, mae = max(mfe, fav), max(mae, adv)
        if k == last:
            break
        # решения по закрытию бара k — действуют со следующего бара
        close_k = b.c[k] if side > 0 else b.c[k] + sp[k]
        ext = max(ext, close_k) if side > 0 else min(ext, close_k)
        r_fav = mfe / d
        if policy in ("be1r", "ladder") and r_fav >= 1.0:
            be = entry + side * (slip[e] + 1e-12)
            stop = max(stop, be) if side > 0 else min(stop, be)
        if policy == "ladder" and r_fav >= 2.0:
            lock = entry + side * d
            stop = max(stop, lock) if side > 0 else min(stop, lock)
            has_target = False
            trail = close_k - side * cx.stop_atr * cx.a[k]
            stop = max(stop, trail) if side > 0 else min(stop, trail)
        if policy == "atr_trail":
            trail = ext - side * cx.stop_atr * cx.a[k]
            stop = max(stop, trail) if side > 0 else min(stop, trail)
        if policy == "reversal" and (cx.short[k] if side > 0 else cx.long[k]):
            pending = "reversal"
        if policy == "vol_regime" and cx.calm[k]:
            pending = "vol_calm"
    entry_t = int(b.t[e])
    if risk_usd is None:
        risk_usd = float(costs.usd((d + slip[e]) * costs.cs, entry_t))
    base = {"symbol": b.symbol, "side": side, "signal_i": int(t), "entry_i": int(e), "entry_t": entry_t,
            "entry_px": float(entry), "stop": float(stop0), "target": None if target0 is None else float(target0),
            "risk_usd": float(risk_usd), "stop_last": float(stop)}
    if res is None:
        if cx.prospective and horizon > lc:        # позиция ещё открыта на последнем закрытом баре
            return {**base, "status": "open", "mfe_r": mfe / d, "mae_r": mae / d}
        px = (b.c[last] if side > 0 else b.c[last] + sp[last]) - side * slip[last]
        res = (last, px, "time" if last == e + cx.max_bars - 1 else "end", False)
    x, px, reason, at_open = res
    exit_t = int(b.t[x]) if at_open else bar_close_t(b, x)
    gross = float(costs.usd(side * (px - entry) * costs.cs, exit_t))
    swap = costs.swap_per_lot_usd(side, entry_t, exit_t - 1)
    comm = cx.commission(entry, entry_t)
    pnl = gross + swap - comm
    cost = float(costs.usd((sp[e] + 2 * slip[e]) * costs.cs, entry_t)) + comm - swap
    return {**base, "exit_i": int(x), "exit_t": exit_t, "exit_px": float(px), "reason": reason, "status": "closed",
            "gross_usd": gross, "swap_usd": swap, "commission_usd": comm, "cost_usd": cost, "pnl_usd": pnl,
            "r": pnl / risk_usd if risk_usd > 0 else 0.0, "mfe_r": mfe / d, "mae_r": mae / d,
            "notional_usd": float(costs.usd(entry * costs.cs, entry_t))}


def next_free_index(b: F.Bars, trade: dict) -> int:
    """Первый бар, на открытии которого возможен следующий вход после закрытой сделки (по времени выхода)."""
    return int(np.searchsorted(b.t, int(trade["exit_t"]), side="left"))


def simulate_policy(b: F.Bars, long: np.ndarray, short: np.ndarray, costs: SymbolCosts, *, stop_atr: float,
                    rr: float, max_bars: int, policy: str = "fixed", start_i: int = 0, end_i: int | None = None,
                    last_closed_i: int | None = None, stop_slip_spreads: float | None = None) -> list[dict]:
    """Виртуальные сделки с входом в [start_i, end_i). last_closed_i — последний закрытый бар: позиция, не
    закрывшаяся к нему, возвращается со статусом open (проспективный контур). stop_slip_spreads — проскальзывание
    выхода по стопу в спредах бара выхода (None — как в исследовании). Одна позиция одновременно."""
    cx = _Ctx(b, long, short, costs, stop_atr=stop_atr, rr=rr, max_bars=max_bars, policy=policy,
              last_closed_i=last_closed_i, stop_slip_spreads=stop_slip_spreads)
    n = cx.n
    end_i = n if end_i is None else min(end_i, n)
    out: list[dict] = []
    sig = np.flatnonzero((long | short)[max(0, start_i - 1):max(0, end_i - 1)]) + max(0, start_i - 1)
    free_from = 0
    for t in sig:
        e = t + 1
        if e < free_from or e >= n or e < start_i or e > cx.lc:
            continue
        if long[t] and short[t]:
            continue
        side = 1 if long[t] else -1
        d = stop_atr * cx.a[t]
        if not np.isfinite(d) or d <= 0:
            continue
        entry = b.o[e] + (cx.sp[e] + cx.slip[e] if side > 0 else -cx.slip[e])
        tr = _manage(cx, side, int(t), int(e), float(entry), float(d))
        out.append(tr)
        if tr["status"] == "open":
            break                                   # до закрытия — новых входов нет
        free_from = next_free_index(b, tr)
    return out


def continue_position(b: F.Bars, long: np.ndarray, short: np.ndarray, costs: SymbolCosts, row: dict, *,
                      stop_atr: float, rr: float, max_bars: int, policy: str, last_closed_i: int,
                      stop_slip_spreads: float | None = None) -> dict | None:
    """Продолжение записанной в журнале открытой позиции после перезапуска процесса: вход, начальный стоп, цель и
    риск берутся ИЗ ЗАПИСИ (не пересчитываются), сопровождение повторяется по барам от бара входа. Бара входа в
    данных нет — None (позиция остаётся как записана)."""
    e = int(np.searchsorted(b.t, int(row["entry_t"])))
    if e >= len(b) or int(b.t[e]) != int(row["entry_t"]):
        return None
    cx = _Ctx(b, long, short, costs, stop_atr=stop_atr, rr=rr, max_bars=max_bars, policy=policy,
              last_closed_i=last_closed_i, stop_slip_spreads=stop_slip_spreads)
    side, entry, stop0 = int(row["side"]), float(row["entry_px"]), float(row["stop"])
    d = side * (entry - stop0)
    if not d > 0:
        return None
    return _manage(cx, side, e - 1, e, entry, d, target0=row.get("target"), risk_usd=row.get("risk_usd"))
