"""Бенчмарки и режимы рынка (Phase 04.1 §5).

Сравнение стратегии корректно, только если единицы одинаковы. R не сравнивается с доходностью «купить и
держать», поэтому для сравнения используется доходность капитала в процентах:
- стратегия: каждая сделка вкладывает весь капитал инструмента (одна позиция за раз), доходности сделок
  после издержек перемножаются; время вне позиции — без дохода (кэш);
- Buy & Hold: покупка по открытию первого бара сегмента и продажа по закрытию последнего (с теми же
  комиссией, спредом и проскальзыванием, по одному разу);
- «без торговли»: 0 %.
Экспозиция (доля баров в позиции) показывается рядом: стратегия с экспозицией 10 % и B&H со 100 % несут
разный риск, поэтому дополнительно приводится B&H × экспозиция (грубая поправка на долю времени в рынке).

Режимы рынка — point-in-time по самому инструменту на баре сигнала (только прошлые данные):
- тренд по доходности за окно W баров (≈ 30 суток): рост > +10 %, падение < −10 %, иначе боковик;
- высокая волатильность: реализованная волатильность за окно выше 80-го перцентиля, посчитанного ТОЛЬКО по
  прошлым барам (расширяющееся окно) — без заглядывания вперёд.
Пороги заданы до просмотра результатов.
"""
from __future__ import annotations



import numpy as np
import pandas as pd

from strategy_lab.features import Features
from strategy_lab.simulator import Costs

TREND_THR = 0.10
VOL_PCTL = 0.80


def _bars_per_day(f: Features) -> float:
    step = int(f.open_time[1] - f.open_time[0]) if len(f) > 1 else 86_400_000
    return 86_400_000 / step


def buy_and_hold(f: Features, a: int, b: int, costs: Costs) -> float | None:
    """Доходность B&H в сегменте баров [a, b) после издержек (доли)."""
    if b - a < 2:
        return None
    side = costs.half_spread + costs.slip
    buy = f.open[a] * (1 + side)
    sell = f.close[b - 1] * (1 - side)
    return float((sell * (1 - costs.fee_rate) - buy * (1 + costs.fee_rate)) / buy)


def strategy_return(trades) -> float:
    return float(np.prod([1 + t.ret_net for t in trades]) - 1) if trades else 0.0


def exposure(trades, a: int, b: int) -> float:
    if b <= a:
        return 0.0
    return float(sum(t.exit_bar - t.entry_bar + 1 for t in trades) / (b - a))


def compare(feats: list[Features], trades: list, segs: dict, costs: Costs) -> dict:
    """Сравнение со стратегиями-эталонами по каждому инструменту и в среднем (равные веса)."""
    rows = []
    for f in feats:
        a, b = segs[f.symbol]
        tr = [t for t in trades if t.symbol == f.symbol]
        bh = buy_and_hold(f, a, b, costs)
        ex = exposure(tr, a, b)
        rows.append({"symbol": f.symbol, "strategy_pct": round(strategy_return(tr) * 100, 2),
                     "buy_hold_pct": None if bh is None else round(bh * 100, 2),
                     "exposure": round(ex, 4),
                     "buy_hold_x_exposure_pct": None if bh is None else round(bh * ex * 100, 2),
                     "no_trade_pct": 0.0, "trades": len(tr)})
    ok = [r for r in rows if r["buy_hold_pct"] is not None]
    avg = (lambda k: round(float(np.mean([r[k] for r in ok])), 2) if ok else None)
    beat_bh = sum(r["strategy_pct"] > r["buy_hold_pct"] for r in ok)
    beat_cash = sum(r["strategy_pct"] > 0 for r in rows)
    return {"per_symbol": rows, "mean_strategy_pct": avg("strategy_pct"), "mean_buy_hold_pct": avg("buy_hold_pct"),
            "mean_exposure": avg("exposure"), "mean_buy_hold_x_exposure_pct": avg("buy_hold_x_exposure_pct"),
            "symbols_beating_buy_hold": beat_bh, "symbols_beating_no_trade": beat_cash, "symbols": len(rows),
            "method": "доходность капитала в %, одна позиция на инструмент, равные веса; не R"}


def regimes(f: Features, window_days: float = 30.0) -> tuple[np.ndarray, np.ndarray]:
    """(режим тренда: 'up'/'down'/'flat'/'' ; высокая волатильность: bool) на каждом баре, только по прошлому."""
    def calc():
        w = max(2, int(round(window_days * _bars_per_day(f))))
        c = pd.Series(f.close)
        ret = c / c.shift(w) - 1
        lr = np.log(c).diff()
        vol = lr.rolling(w, min_periods=w).std()
        thr = vol.expanding(min_periods=w).quantile(VOL_PCTL).shift(1)   # только прошлые значения
        trend = np.where(ret > TREND_THR, "up", np.where(ret < -TREND_THR, "down", "flat")).astype(object)
        trend[ret.isna().to_numpy()] = ""
        hv = (vol > thr).fillna(False).to_numpy(bool)
        return trend, hv
    key = f"regimes{window_days}"
    if key not in f.extra:
        f.extra[key] = calc()
    return f.extra[key]


def by_regime(feats: list[Features], trades) -> dict:
    """Средний чистый R по режиму на баре сигнала (setup_bar)."""
    fmap = {f.symbol: f for f in feats}
    buckets: dict[str, list[float]] = {}
    for t in trades:
        tr, hv = regimes(fmap[t.symbol])
        keys = [tr[t.setup_bar] or "unknown", "high_vol" if hv[t.setup_bar] else "normal_vol"]
        for k in keys:
            buckets.setdefault(k, []).append(t.r_net)
    return {k: {"trades": len(v), "expectancy_r": round(float(np.mean(v)), 4)} for k, v in sorted(buckets.items())}


def annualize(ret: float, days: float) -> float | None:
    if days <= 0 or ret <= -1:
        return None
    return float((1 + ret) ** (365.0 / days) - 1)


__all__ = ["buy_and_hold", "strategy_return", "exposure", "compare", "regimes", "by_regime", "annualize"]
