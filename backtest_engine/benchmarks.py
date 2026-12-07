"""Бенчмарки на тех же периодах, капитале и издержках.

- Cash: капитал не меняется (0 %).
- Buy & Hold: равные доли во все инструменты, торгуемые в начале периода (point-in-time: инструменты, которые
  появятся позже, не покупаются — так же, как их не могла купить стратегия в начале); покупка по open первого
  бара с той же моделью исполнения (спред, проскальзывание, комиссия), продажа по close последнего известного бара
  (или при делистинге — по последней цене с тем же дисконтом). Ограничение ликвидности к B&H не применяется
  (покупка один раз) — это допущение в пользу B&H.
- Пассивный портфель с сопоставимым риском (ex post, только для сравнения, а не как торгуемая стратегия):
  * exposure-matched: доля w = средняя экспозиция стратегии в B&H, остальное — деньги (ежедневная ребалансировка
    без издержек — допущение в пользу бенчмарка);
  * vol-matched: w = min(1, σ_стратегии / σ_B&H) по дневным доходностям.

Правило вывода: стратегию нельзя назвать плохой только потому, что она заработала меньше B&H, если её риск
ниже. Сравнение идёт с бенчмарком сопоставимого риска и по риск-скорректированным метрикам.
"""
from __future__ import annotations

import numpy as np

from backtest_engine import metrics as mx
from backtest_engine.data import Instrument, Series
from backtest_engine.execution import ExecutionConfig


def buy_and_hold_curve(series: list[Series], capital: float, ex: ExecutionConfig,
                       instruments: dict[str, Instrument] | None = None) -> list[tuple[int, float, float]]:
    instruments = instruments or {}
    t0 = min(int(s.open_time[0]) for s in series)
    live = [s for s in series if (instruments.get(s.symbol) or Instrument(s.symbol)).listed(int(s.open_time[0]))
            and int(s.open_time[0]) <= t0 + s.step]
    if not live:
        return []
    per = capital / len(live)
    adj = ex.half_spread + ex.slip
    qty, cash = {}, 0.0
    for s in live:
        px = float(s.open[0]) * (1 + adj)
        q = per / (px * (1 + ex.fee_rate))
        qty[s.symbol] = q
        cash += per - q * px * (1 + ex.fee_rate)
    step = live[0].step
    times = sorted({int(t) + step for s in live for t in s.open_time})
    last = {s.symbol: float(s.open[0]) for s in live}
    ptr = {s.symbol: 0 for s in live}
    curve = []
    by = {s.symbol: s for s in live}
    for T in times:
        for sym, s in by.items():
            while ptr[sym] < len(s) and int(s.open_time[ptr[sym]]) + step <= T:
                last[sym] = float(s.close[ptr[sym]])
                ptr[sym] += 1
            inst = instruments.get(sym)
            if inst is not None and inst.listed_to is not None and T >= inst.listed_to and qty[sym] > 0:
                px = last[sym] * (1 - ex.delist_haircut)
                cash += qty[sym] * px * (1 - ex.fee_rate)
                qty[sym] = 0.0
        val = sum(qty[k] * last[k] for k in qty)
        curve.append((T, cash + val, val / (cash + val) if cash + val > 0 else 0.0))
    # продажа в конце с издержками
    final = cash + sum(qty[k] * last[k] * (1 - adj) * (1 - ex.fee_rate) for k in qty)
    curve[-1] = (curve[-1][0], final, 0.0)
    return curve


def _as_result(curve, capital: float) -> dict:
    return {"curve": [list(c) for c in curve], "initial_capital": capital,
            "final_equity": curve[-1][1] if curve else capital, "trades": [], "traded_notional": 0.0}


def _daily_r(curve, capital) -> np.ndarray:
    _, d = mx.daily_equity(curve)
    d = np.r_[capital, d]
    return d[1:] / d[:-1] - 1


def blend_curve(bh_curve, capital: float, w: float) -> list[tuple[int, float, float]]:
    """w в B&H, (1−w) в деньгах, ежедневная ребалансировка без издержек (в пользу бенчмарка)."""
    if not bh_curve:
        return []
    out, eq = [], capital
    prev = capital
    for t, v, _ in bh_curve:
        r = v / prev - 1
        eq *= 1 + w * r
        prev = v
        out.append((t, eq, w))
    return out


def compare(result: dict, series: list[Series], ex: ExecutionConfig,
            instruments: dict[str, Instrument] | None = None) -> dict:
    cap = float(result["initial_capital"])
    strat = mx.compute(result, n_boot=300)
    bh = buy_and_hold_curve(series, cap, ex, instruments)
    cash_curve = [(c[0], cap, 0.0) for c in result["curve"]]
    bh_m = mx.compute(_as_result(bh, cap), n_boot=300) if bh else None
    exp_w = float(strat["exposure"])
    rs, rb = _daily_r(result["curve"], cap), _daily_r(bh, cap) if bh else np.array([])
    vol_w = float(min(1.0, rs.std(ddof=1) / rb.std(ddof=1))) if len(rs) > 2 and len(rb) > 2 and rb.std() > 0 else None
    em = mx.compute(_as_result(blend_curve(bh, cap, exp_w), cap), n_boot=300) if bh else None
    vm = mx.compute(_as_result(blend_curve(bh, cap, vol_w), cap), n_boot=300) if bh and vol_w is not None else None
    keep = ("total_return", "cagr", "max_drawdown", "sharpe", "sortino", "calmar", "exposure")
    pick = lambda m: None if m is None else {k: m.get(k) for k in keep}  # noqa: E731
    table = {"strategy": pick(strat), "cash": pick(mx.compute(_as_result(cash_curve, cap), n_boot=50)),
             "buy_and_hold": pick(bh_m), "exposure_matched": pick(em), "vol_matched": pick(vm)}
    return {"table": table, "weights": {"exposure_matched": exp_w, "vol_matched": vol_w},
            "conclusion": conclusion(table), "same_period_capital_costs": True,
            "notes": ["Ребалансировка пассивных смесей — без издержек (в пользу бенчмарка).",
                      "Смеси подобраны ex post — это сравнение, а не торгуемая заранее стратегия."]}


def conclusion(table: dict) -> list[str]:
    """Аккуратные формулировки сравнения (без «стратегия плохая, потому что меньше B&H»)."""
    s, bh, rm = table.get("strategy"), table.get("buy_and_hold"), table.get("exposure_matched")
    out = []
    if not s:
        return out
    if s["total_return"] is not None and s["total_return"] <= 0:
        out.append("Стратегия не заработала за период после всех издержек.")
    if bh and s["total_return"] is not None and bh["total_return"] is not None:
        if s["total_return"] < bh["total_return"] and (s["max_drawdown"] or 0) < (bh["max_drawdown"] or 0):
            out.append("Доходность ниже B&H, но и риск (просадка) ниже — сравнивать нужно с пассивным портфелем "
                       "сопоставимого риска, а не с B&H напрямую.")
    for key, title in (("exposure_matched", "с той же средней экспозицией"),
                       ("vol_matched", "с той же волатильностью")):
        b = table.get(key)
        if not b or s["total_return"] is None or b["total_return"] is None:
            continue
        ret = "выше" if s["total_return"] > b["total_return"] else "не выше"
        sh = ""
        if s.get("sharpe") is not None and b.get("sharpe") is not None:
            sh = f", Sharpe {'выше' if s['sharpe'] > b['sharpe'] else 'не выше'}"
        dd = ""
        if s.get("max_drawdown") is not None and b.get("max_drawdown") is not None:
            dd = f", просадка {'меньше' if s['max_drawdown'] < b['max_drawdown'] else 'не меньше'}"
        out.append(f"Против пассивного портфеля {title}: доходность {ret}{sh}{dd} "
                   "(без проверки значимости — см. Скептика).")
    return out
