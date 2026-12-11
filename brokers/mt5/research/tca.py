"""Transaction Cost Analysis (директива QUANT INTELLIGENCE, P0).

1. `COST_PROVENANCE` — что в модели издержек НАБЛЮДАЕТСЯ, а что ДОПУЩЕНИЕ (попадает в каждый отчёт).
2. `delayed_entry_d1` — дневные правила с реалистичным моментом входа: открытие дневного бара MT5 — полночь
   сервера = ролловер, когда спред в 10–25 раз выше обычного (аудит данных). Сделка моделируется по часовым
   барам: вход через `delay_s` после открытия дня по цене открытия часового бара с его спредом; стоп и цель —
   те же расстояния (ATR дневного бара с условием); выход по времени — конец того же дневного бара, что и в
   исходной модели. Так проверяется, переживает ли результат реальные условия входа.
   Окно входа — ровно как у отдела (`desk.ENTRY_WINDOW_S["1d"]` = 2 ч), отсчёт от закрытия бара с условием
   (время открытия бара + 86400 с, как `closed_at` отдела). Обычно это открытие следующего дневного бара; после
   выходных и праздников следующий бар открывается позже, отдел отказывает (ENTRY_LATE) — модель тоже пропускает.
   До исправления допускался вход до 6 ч после момента входа и после выходных (замечание аудита).
3. `execution_report` — сравнение ожидаемого и фактического исполнения демо-сделок (по журналу ордеров):
   спред, проскальзывание, задержка. Без фактических сделок — честное «нет данных».
"""
from __future__ import annotations

import numpy as np

from brokers.mt5.research import features as F
from brokers.mt5.research.costs import SymbolCosts

ENTRY_WINDOW_D1_S = 7200            # = brokers.mt5.desk.ENTRY_WINDOW_S["1d"] (сверяется тестом)
D1_S = 86400

COST_PROVENANCE = {
    "spread": {"kind": "observed", "detail": "спред бара MT5 (минимальный за бар) и медиана ненулевых спредов ряда; "
               "занижает спред в момент ордера, особенно на ролловере (полночь сервера)"},
    "rollover_spread": {"kind": "observed_profile", "detail": "профиль спреда по часам сервера из M5/M1 (аудит данных); "
                        "в базовой модели дневных правил НЕ учитывался — см. delayed_entry_d1"},
    "slippage": {"kind": "modelled", "detail": "slip_frac × медианный спред (база 0.25, стресс 0.5); фактические демо-"
                 "исполнения пока отсутствуют (0 ордеров)"},
    "commission": {"kind": "observed_conditions", "detail": "MetaQuotes-Demo: 0; стресс 7 USD/лот за круг — допущение "
                   "для ECN-счетов"},
    "swap": {"kind": "modelled", "detail": "ТЕКУЩИЕ swap_long/swap_short применены ко всей истории (исторических "
             "ставок MT5 не отдаёт); тройной своп по swap_rollover3days; стресс ×2"},
    "fx_conversion": {"kind": "observed", "detail": "закрытия пар к USD на момент пересчёта"},
}


def delayed_entry_d1(d1: F.Bars, h1: F.Bars, long: np.ndarray, short: np.ndarray, costs_h1: SymbolCosts, *,
                     stop_atr: float, rr: float, max_bars: int, delay_s: int, start_i: int = 0,
                     end_i: int | None = None, window_s: int = ENTRY_WINDOW_D1_S) -> list[dict]:
    n = len(d1)
    end_i = n if end_i is None else min(end_i, n)
    a = F.atr(d1)
    sp = costs_h1.spread_pts * costs_h1.pt
    slip = costs_h1.slip
    out = []
    free_from_t = -1
    for t in np.flatnonzero((long | short)[max(0, start_i - 1):max(0, end_i - 1)]) + max(0, start_i - 1):
        e = t + 1
        if e >= n or e < start_i or (long[t] and short[t]):
            continue
        side = 1 if long[t] else -1
        d = stop_atr * a[t]
        if not np.isfinite(d) or d <= 0:
            continue
        closed_at = int(d1.t[t]) + D1_S                        # как отдел: закрытие бара с условием
        if delay_s > ENTRY_WINDOW_D1_S:
            raise ValueError("задержка входа больше окна входа отдела")
        t_entry = int(d1.t[e]) + delay_s
        if t_entry < free_from_t:
            continue                                           # позиция по инструменту ещё открыта
        j = int(np.searchsorted(h1.t, t_entry))
        last_d1 = min(n - 1, e + max_bars - 1)
        t_end = int(d1.t[last_d1 + 1]) if last_d1 + 1 < n else int(d1.t[last_d1]) + D1_S
        if j >= len(h1) or h1.t[j] >= t_end or h1.t[j] - closed_at > window_s:
            continue                                           # отдел отказал бы: ENTRY_LATE (или нет баров)
        k_end = int(np.searchsorted(h1.t, t_end)) - 1
        entry = h1.o[j] + (sp[j] + slip if side > 0 else -slip)
        stop, target = entry - side * d, entry + side * rr * d
        js = slice(j, k_end + 1)
        if side > 0:
            lo, hi, op = h1.l[js], h1.h[js], h1.o[js]
            hit_s, hit_t = lo <= stop, hi >= target
        else:
            lo, hi, op = h1.l[js] + sp[js], h1.h[js] + sp[js], h1.o[js] + sp[js]
            hit_s, hit_t = hi >= stop, lo <= target
        hs = int(np.argmax(hit_s)) if hit_s.any() else None
        ht = int(np.argmax(hit_t)) if hit_t.any() else None
        if hs is not None and (ht is None or hs <= ht):
            k, reason = hs, "stop"
            px = (min(op[k], stop) if side > 0 else max(op[k], stop)) - side * slip
        elif ht is not None:
            k, reason = ht, "target"
            px = max(op[k], target) if side > 0 else min(op[k], target)
        else:
            k, reason = k_end - j, "time"
            px = (h1.c[k_end] if side > 0 else h1.c[k_end] + sp[k_end]) - side * slip
        x = j + k
        exit_t = int(h1.t[x]) + 3600
        gross = float(costs_h1.usd(side * (px - entry) * costs_h1.cs, exit_t))
        risk = float(costs_h1.usd((d + slip) * costs_h1.cs, t_entry))
        pnl = gross + costs_h1.swap_per_lot_usd(side, t_entry, exit_t) - costs_h1.commission_per_lot()
        out.append({"symbol": d1.symbol, "side": side, "entry_t": int(h1.t[j]), "exit_t": exit_t, "reason": reason,
                    "entry_spread_pts": float(costs_h1.spread_pts[j]), "pnl_usd": pnl, "risk_usd": risk,
                    "r": pnl / risk if risk > 0 else 0.0})
        free_from_t = exit_t
    return out


def execution_report(orders: list[dict]) -> dict:
    """orders: [{"expected_price", "fill_price", "side": "buy"|"sell", "point", "spread_at_send_pts",
    "model_spread_pts", "sent_at", "filled_at"}] — по журналу отдела. Положительное проскальзывание = хуже."""
    done = [o for o in orders if o.get("fill_price") is not None and o.get("expected_price") is not None]
    if not done:
        return {"orders": len(orders), "filled": 0, "note": "фактических демо-исполнений нет — сравнивать не с чем"}
    slip = np.array([((o["fill_price"] - o["expected_price"]) * (1 if o["side"] == "buy" else -1)) / o["point"]
                     for o in done])
    sp_gap = np.array([(o.get("spread_at_send_pts") or 0) - (o.get("model_spread_pts") or 0) for o in done])
    lat = np.array([(o["filled_at"] - o["sent_at"]) for o in done if o.get("filled_at") and o.get("sent_at")])
    return {"orders": len(orders), "filled": len(done),
            "slippage_pts_median": float(np.median(slip)), "slippage_pts_p90": float(np.quantile(slip, 0.9)),
            "spread_vs_model_pts_median": float(np.median(sp_gap)),
            "latency_s_median": float(np.median(lat)) if len(lat) else None}
