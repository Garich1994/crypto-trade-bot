"""Простая барная модель исполнения для проверки гипотез (не событийный движок — это этап 3).

Правила (все — в пользу консервативности):
- условие сетапа на закрытии бара t → вход по ОТКРЫТИЮ бара t+1 плюс проскальзывание;
- стоп = вход − stop_atr·ATR(t), тейк = вход + rr·(вход − стоп); ATR берётся с бара t (известен к входу);
- стоп и тейк проверяются начиная с бара входа; оба задеты в одном баре → стоп;
- гэп через стоп → выход по открытию (хуже стопа); гэп через тейк → выход по тейку (не лучше);
- стоп исполняется с проскальзыванием, тейк (лимитный) — без; выход по времени — по закрытию с проскальзыванием;
- комиссия fee_rate с каждой стороны; R считается от плановой дистанции до стопа, ЧИСТЫМ после издержек;
- одна позиция на инструмент: следующий вход — не раньше бара после выхода;
- сделка, не закрытая к концу сегмента, НЕ учитывается (считается отдельно), чтобы сегменты не смешивались.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass

import numpy as np

from strategy_lab.features import Features


@dataclass
class Trade:
    symbol: str
    setup_bar: int
    entry_bar: int
    exit_bar: int
    entry_time: int
    exit_time: int
    entry: float
    stop: float
    take: float
    exit: float
    reason: str          # stop | take | time | gap_stop
    r_gross: float
    r_net: float

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class Costs:
    fee_rate: float = 0.001        # 0,1 % на сторону (QUANT_AUDIT §2 п.4)
    slippage_bps: float = 5.0      # 0,05 % на рыночный вход/стоп/выход по времени

    @property
    def slip(self) -> float:
        return self.slippage_bps / 10_000.0


def simulate(f: Features, mask: np.ndarray, params: dict, costs: Costs, start: int = 0,
             end: int | None = None) -> tuple[list[Trade], dict]:
    """Прогнать условие `mask` в сегменте баров [start, end). Вернуть сделки и счётчики."""
    n = len(f)
    end = n if end is None else min(end, n)
    stop_atr, rr, max_bars = float(params["stop_atr"]), float(params["rr"]), int(params["max_bars"])
    if stop_atr <= 0 or rr <= 0 or max_bars < 1:
        raise ValueError("stop_atr, rr > 0 и max_bars ≥ 1")
    o, h, lo, c, atr = f.open, f.high, f.low, f.close, f.atr
    slip, fee = costs.slip, costs.fee_rate
    trades: list[Trade] = []
    stats = {"setups": 0, "skipped_in_position": 0, "open_at_end": 0, "no_entry_bar": 0}
    t = max(start, 0)
    while t < end:
        if not mask[t]:
            t += 1
            continue
        stats["setups"] += 1
        e = t + 1
        if e >= end:
            stats["no_entry_bar"] += 1
            break
        entry = o[e] * (1 + slip)
        risk = stop_atr * atr[t]
        if not np.isfinite(risk) or risk <= 0 or risk >= entry:
            t += 1
            continue
        stop = entry - risk
        take = entry + rr * risk
        exit_px = None
        reason = ""
        last = min(e + max_bars - 1, end - 1)
        j = e
        while j <= last:
            if j > e and o[j] <= stop:
                exit_px, reason = o[j] * (1 - slip), "gap_stop"
                break
            if j > e and o[j] >= take:
                exit_px, reason = take, "take"
                break
            if lo[j] <= stop:                       # в т.ч. когда задеты оба уровня → стоп
                exit_px, reason = stop * (1 - slip), "stop"
                break
            if h[j] >= take:
                exit_px, reason = take, "take"
                break
            if j == e + max_bars - 1:
                exit_px, reason = c[j] * (1 - slip), "time"
                break
            j += 1
        if exit_px is None:                         # конец сегмента раньше выхода
            stats["open_at_end"] += 1
            break
        r_gross = (exit_px - entry) / risk
        r_net = (exit_px - entry - fee * (entry + exit_px)) / risk
        trades.append(Trade(f.symbol, int(t), int(e), int(j), int(f.open_time[e]), int(f.open_time[j]),
                            float(entry), float(stop), float(take), float(exit_px), reason,
                            float(r_gross), float(r_net)))
        stats["skipped_in_position"] += int(mask[t + 1:j].sum())  # сетапы, пока позиция открыта
        t = j  # условие на баре выхода допустимо: вход будет на следующем баре, после выхода
    return trades, stats
