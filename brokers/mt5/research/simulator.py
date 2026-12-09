"""Проигрывание правил по барам MT5 с издержками (на 1 лот; размер позиции — в portfolio).

Вход: условие на закрытом баре t → вход по открытию бара t+1 (лонг по ask, шорт по bid) с проскальзыванием.
Стоп = вход ∓ stop_atr·ATR(t), цель = вход ± rr·stop_atr·ATR(t). Внутри бара: если задеты и стоп, и цель —
считается стоп (консервативно). Разрыв через стоп/цель — исполнение по открытию бара. Через max_bars —
выход по закрытию. Одна позиция на символ и правило: новое условие игнорируется, пока позиция открыта.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass

import numpy as np

from brokers.mt5.research import features as F
from brokers.mt5.research.costs import SymbolCosts


@dataclass
class Trade:
    symbol: str
    side: int               # +1 лонг, −1 шорт
    entry_i: int
    exit_i: int
    entry_t: int            # UTC, с
    exit_t: int
    entry_px: float
    exit_px: float
    stop: float
    target: float
    reason: str             # stop | target | time | end
    risk_usd: float         # убыток при срабатывании стопа на 1 лот, USD (с проскальзыванием выхода)
    gross_usd: float        # результат по цене на 1 лот, USD (bid/ask уже учтены)
    swap_usd: float
    commission_usd: float
    pnl_usd: float          # чистый результат на 1 лот
    mae_usd: float          # худшая плавающая на 1 лот
    notional_usd: float     # стоимость 1 лота в USD на входе
    r: float                # pnl / risk

    def to_dict(self) -> dict:
        return asdict(self)


def simulate(b: F.Bars, long: np.ndarray, short: np.ndarray, costs: SymbolCosts, *, stop_atr: float, rr: float,
             max_bars: int, start_i: int = 0, end_i: int | None = None) -> list[Trade]:
    """Сделки с входом в [start_i, end_i). Выход может быть и после end_i (позиция доживает своё),
    но условия за пределами отрезка не берутся."""
    n = len(b)
    end_i = n if end_i is None else min(end_i, n)
    a = F.atr(b)
    sp = costs.spread_pts * costs.pt
    out: list[Trade] = []
    sig = np.flatnonzero((long | short)[max(0, start_i - 1):max(0, end_i - 1)]) + max(0, start_i - 1)
    free_from = 0
    for t in sig:
        e = t + 1
        if e < free_from or e >= n or e < start_i:
            continue
        side = 1 if long[t] else -1
        if long[t] and short[t]:
            continue                                         # противоречивое условие — пропуск
        d = stop_atr * a[t]
        if not np.isfinite(d) or d <= 0:
            continue
        entry = b.o[e] + (sp[e] + costs.slip if side > 0 else -costs.slip)
        stop, target = entry - side * d, entry + side * rr * d
        last = min(n - 1, e + max_bars - 1)
        js = slice(e, last + 1)
        if side > 0:                                         # лонг закрывается по bid
            lo, hi, op = b.l[js], b.h[js], b.o[js]
            hit_s, hit_t = lo <= stop, hi >= target
            adverse = entry - lo
        else:                                                # шорт закрывается по ask
            lo, hi, op = b.l[js] + sp[js], b.h[js] + sp[js], b.o[js] + sp[js]
            hit_s, hit_t = hi >= stop, lo <= target
            adverse = hi - entry
        hs = int(np.argmax(hit_s)) if hit_s.any() else None
        ht = int(np.argmax(hit_t)) if hit_t.any() else None
        if hs is not None and (ht is None or hs <= ht):
            k = hs
            px = (min(op[k], stop) if side > 0 else max(op[k], stop)) - side * costs.slip
            reason = "stop"
        elif ht is not None:
            k = ht
            px = max(op[k], target) if side > 0 else min(op[k], target)
            reason = "target"
        else:
            k = last - e
            px = (b.c[last] if side > 0 else b.c[last] + sp[last]) - side * costs.slip
            reason = "time" if last == e + max_bars - 1 else "end"
        x = e + k
        exit_t = int(b.t[x] + (b.t[min(x + 1, n - 1)] - b.t[x] if x + 1 < n else 0))
        entry_t = int(b.t[e])
        gross = float(costs.usd(side * (px - entry) * costs.cs, exit_t))
        risk = float(costs.usd((d + costs.slip) * costs.cs, entry_t))   # убыток при стопе (спред уже в цене входа)
        swap = costs.swap_per_lot_usd(side, entry_t, exit_t)
        comm = costs.commission_per_lot()
        pnl = gross + swap - comm
        mae = float(costs.usd(max(0.0, float(np.max(adverse[:k + 1]))) * costs.cs, exit_t))
        notional = float(costs.usd(entry * costs.cs, entry_t))
        out.append(Trade(b.symbol, side, e, x, entry_t, exit_t, float(entry), float(px), float(stop), float(target),
                         reason, risk, gross, swap, comm, pnl, mae, notional, pnl / risk if risk > 0 else 0.0))
        free_from = x + 1
    return out


def align(a: F.Bars, b: F.Bars) -> tuple[np.ndarray, np.ndarray]:
    """Индексы общих по времени баров двух рядов."""
    common, ia, ib = np.intersect1d(a.t, b.t, return_indices=True)
    return ia, ib


def simulate_pair(a: F.Bars, b: F.Bars, ca: SymbolCosts, cb: SymbolCosts, *, n: int, z_in: float, z_out: float,
                  z_stop: float, max_bars: int, start_t: int = 0, end_t: int | None = None) -> list[dict]:
    """Статистический арбитраж: z-оценка log(A/B) за n баров (по барам ДО текущего включительно).
    z > z_in → шорт A / лонг B; z < −z_in → лонг A / шорт B; выход при |z| ≤ z_out, |z| ≥ z_stop или по
    времени. Ноги равны по стоимости в USD (1 лот A и соответствующая доля лота B); обе ноги платят
    спред, проскальзывание, комиссию и свопы. Результат — на «1 лот A»; исполнимость (мин. лот, шаг
    объёма обеих ног) проверяется в portfolio."""
    ia, ib = align(a, b)
    if len(ia) < n + 10:
        return []
    t = a.t[ia]
    lr = np.log(a.c[ia]) - np.log(b.c[ib])
    import pandas as pd
    s = pd.Series(lr)
    m = s.rolling(n, min_periods=n).mean().to_numpy()
    sd = s.rolling(n, min_periods=n).std(ddof=0).to_numpy()
    with np.errstate(invalid="ignore", divide="ignore"):
        z = (lr - m) / sd
    spa, spb = ca.spread_pts * ca.pt, cb.spread_pts * cb.pt
    out = []
    k = n
    end_t = end_t if end_t is not None else int(t[-1]) + 1
    N = len(t)
    while k < N - 1:
        if t[k] < start_t or not np.isfinite(z[k]) or abs(z[k]) < z_in:
            k += 1
            continue
        if t[k] >= end_t:
            break
        e = k + 1
        side_a = -1 if z[k] > 0 else 1
        ea, eb = ia[e], ib[e]
        pa = a.o[ea] + (spa[ea] + ca.slip if side_a > 0 else -ca.slip)
        pb = b.o[eb] + (spb[eb] + cb.slip if -side_a > 0 else -cb.slip)
        val_a = float(ca.usd(pa * ca.cs, int(t[e])))
        val_b1 = float(cb.usd(pb * cb.cs, int(t[e])))
        lots_b = val_a / val_b1                              # лотов B на 1 лот A (равная стоимость)
        x = e
        reason = "time"
        while x < min(N - 1, e + max_bars - 1):
            if abs(z[x]) <= z_out or np.sign(z[x]) != np.sign(z[k]):
                reason = "revert"
                break
            if abs(z[x]) >= z_stop:
                reason = "stop"
                break
            x += 1
        # решение по закрытию бара x исполняется на открытии бара x+1 (без заглядывания вперёд)
        x = min(x + 1, N - 1)
        xa, xb = ia[x], ib[x]
        qa = a.o[xa] + (spa[xa] if side_a < 0 else 0) - side_a * ca.slip
        qb = b.o[xb] + (spb[xb] if -side_a < 0 else 0) + side_a * cb.slip
        exit_t = int(t[x])
        ga = float(ca.usd(side_a * (qa - pa) * ca.cs, exit_t))
        gb = float(cb.usd(-side_a * (qb - pb) * cb.cs, exit_t)) * lots_b
        sw = ca.swap_per_lot_usd(side_a, int(t[e]), exit_t) + cb.swap_per_lot_usd(-side_a, int(t[e]), exit_t) * lots_b
        comm = ca.commission_per_lot() + cb.commission_per_lot() * lots_b
        out.append({"symbols": [a.symbol, b.symbol], "side_a": side_a, "entry_t": int(t[e]), "exit_t": exit_t,
                    "reason": reason, "z_entry": float(z[k]), "lots_b_per_lot_a": lots_b,
                    "gross_usd": ga + gb, "swap_usd": sw, "commission_usd": comm, "pnl_usd": ga + gb + sw - comm,
                    "notional_usd": val_a, "risk_usd": val_a * 0.01,     # условный 1R = 1% стоимости ноги A
                    "r": (ga + gb + sw - comm) / (val_a * 0.01)})
        k = x + 1
    return out
