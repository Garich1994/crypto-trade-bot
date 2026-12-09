"""Политики сопровождения позиции для виртуальных сделок (подготовка P3) поверх модели исполнения исследования.

Модель исполнения — та же, что в `research.simulator.simulate` (лонг по ask, шорт по bid, вход на открытии бара
t+1, проскальзывание, разрыв через стоп — по открытию, при касании стопа и цели в одном баре — стоп). Политика
`fixed` воспроизводит `simulate` сделка в сделку (тест). Изменение стопа решается ПО ЗАКРЫТИЮ бара k и действует с
бара k+1 — без заглядывания внутрь бара. Каждая политика — отдельная версия стратегии; параметры не считаются
оптимальными заранее (исследование — P3).

* fixed        — стоп и цель неизменны;
* be1r         — после +1R (по максимуму/минимуму закрытого бара) стоп переносится в безубыток (с учётом проскальзывания);
* ladder       — безубыток после +1R; после +2R стоп фиксирует +1R, цель снимается и стоп следует за
                 закрытием на расстоянии stop_atr·ATR (сопровождение тренда);
* atr_trail    — цели нет с первого бара, стоп следует за экстремумом закрытий на расстоянии stop_atr·ATR (chandelier);
* dyn_tp       — объявлена, не реализована (P3): ValueError.
Выход по времени — на закрытии max_bars-го бара, как в исследовании.
"""
from __future__ import annotations

import numpy as np

from brokers.mt5.research import features as F
from brokers.mt5.research.costs import SymbolCosts

POLICIES = ("fixed", "be1r", "ladder", "atr_trail")
DECLARED = POLICIES + ("dyn_tp",)


def latency_shift(long: np.ndarray, short: np.ndarray, bars: int) -> tuple[np.ndarray, np.ndarray]:
    """Задержка решения на `bars` баров: условие бара t исполняется на открытии бара t+1+bars (цикл отдела
    медленнее таймфрейма, например M1 при цикле 60 с → 1 бар)."""
    if bars <= 0:
        return long, short
    lo = np.zeros_like(long)
    sh = np.zeros_like(short)
    lo[bars:], sh[bars:] = long[:-bars], short[:-bars]
    return lo, sh


def simulate_policy(b: F.Bars, long: np.ndarray, short: np.ndarray, costs: SymbolCosts, *, stop_atr: float,
                    rr: float, max_bars: int, policy: str = "fixed", start_i: int = 0, end_i: int | None = None,
                    last_closed_i: int | None = None, stop_slip_spreads: float | None = None) -> list[dict]:
    """Виртуальные сделки с входом в [start_i, end_i). last_closed_i — последний закрытый бар: позиция, не
    закрывшаяся к нему, возвращается со статусом open (проспективный контур). stop_slip_spreads — проскальзывание
    выхода по стопу в спредах бара выхода (None — как в исследовании: costs.slip)."""
    if policy not in POLICIES:
        raise ValueError(f"политика {policy!r} не реализована (объявлены: {', '.join(DECLARED)})")
    n = len(b)
    end_i = n if end_i is None else min(end_i, n)
    lc = n - 1 if last_closed_i is None else min(last_closed_i, n - 1)
    a = F.atr(b)
    sp = costs.spread_pts * costs.pt
    out: list[dict] = []
    sig = np.flatnonzero((long | short)[max(0, start_i - 1):max(0, end_i - 1)]) + max(0, start_i - 1)
    free_from = 0
    for t in sig:
        e = t + 1
        if e < free_from or e >= n or e < start_i or e > lc:
            continue
        if long[t] and short[t]:
            continue
        side = 1 if long[t] else -1
        d = stop_atr * a[t]
        if not np.isfinite(d) or d <= 0:
            continue
        entry = b.o[e] + (sp[e] + costs.slip if side > 0 else -costs.slip)
        stop, target = entry - side * d, entry + side * rr * d
        has_target = policy != "atr_trail"
        horizon = e + max_bars - 1
        last = min(n - 1, horizon)
        mfe = mae = 0.0
        ext = entry                                   # экстремум закрытий в пользу позиции (для трейлинга)
        res = None
        for k in range(e, last + 1):
            if k > lc:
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
                ss = costs.slip if stop_slip_spreads is None else stop_slip_spreads * sp[k]
                px = (min(op, stop) if side > 0 else max(op, stop)) - side * ss
                mae = max(mae, side * (entry - px))        # после выхода движение цены позиции не касается
                res = (k, px, "stop")
                break
            if hit_t:
                px = max(op, target) if side > 0 else min(op, target)
                mfe, mae = max(mfe, side * (px - entry)), max(mae, adv)   # adv < d: иначе стоп был бы первым
                res = (k, px, "target")
                break
            mfe, mae = max(mfe, fav), max(mae, adv)
            if k == last:
                break
            # решение о стопе по закрытию бара k — действует со следующего бара
            close_k = b.c[k] if side > 0 else b.c[k] + sp[k]
            ext = max(ext, close_k) if side > 0 else min(ext, close_k)
            r_fav = mfe / d
            if policy in ("be1r", "ladder") and r_fav >= 1.0:
                be = entry + side * (costs.slip + 1e-12)
                stop = max(stop, be) if side > 0 else min(stop, be)
            if policy == "ladder" and r_fav >= 2.0:
                lock = entry + side * d
                stop = max(stop, lock) if side > 0 else min(stop, lock)
            if policy == "ladder" and r_fav >= 2.0:
                has_target = False
                trail = close_k - side * stop_atr * a[k]
                stop = max(stop, trail) if side > 0 else min(stop, trail)
            if policy == "atr_trail":
                has_target = False
                trail = ext - side * stop_atr * a[k]
                stop = max(stop, trail) if side > 0 else min(stop, trail)
        if res is None:
            if last_closed_i is not None and horizon > lc:   # позиция ещё открыта на последнем закрытом баре
                out.append({"symbol": b.symbol, "side": side, "signal_i": int(t), "entry_i": e, "entry_t": int(b.t[e]),
                            "entry_px": float(entry), "stop": float(stop), "target": float(target) if has_target
                            else None, "status": "open", "mfe_r": mfe / d, "mae_r": mae / d})
                free_from = n                          # до закрытия — новых входов нет
                continue
            px = (b.c[last] if side > 0 else b.c[last] + sp[last]) - side * costs.slip
            res = (last, px, "time" if last == e + max_bars - 1 else "end")
        x, px, reason = res
        exit_t = int(b.t[x] + (b.t[min(x + 1, n - 1)] - b.t[x] if x + 1 < n else 0))
        entry_t = int(b.t[e])
        gross = float(costs.usd(side * (px - entry) * costs.cs, exit_t))
        risk = float(costs.usd((d + costs.slip) * costs.cs, entry_t))
        swap = costs.swap_per_lot_usd(side, entry_t, exit_t)
        comm = costs.commission_per_lot()
        pnl = gross + swap - comm
        cost = float(costs.usd((sp[e] + 2 * costs.slip) * costs.cs, entry_t)) + comm - swap
        out.append({"symbol": b.symbol, "side": side, "signal_i": int(t), "entry_i": e, "exit_i": int(x),
                    "entry_t": entry_t, "exit_t": exit_t, "entry_px": float(entry), "exit_px": float(px),
                    "stop": float(stop), "target": float(target) if has_target else None, "reason": reason,
                    "status": "closed", "risk_usd": risk, "gross_usd": gross, "swap_usd": swap,
                    "commission_usd": comm, "cost_usd": cost, "pnl_usd": pnl, "r": pnl / risk if risk > 0 else 0.0,
                    "mfe_r": mfe / d, "mae_r": mae / d,
                    "notional_usd": float(costs.usd(entry * costs.cs, entry_t))})
        free_from = x + 1
    return out
