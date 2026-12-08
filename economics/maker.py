"""Моделирование лимитной (maker) заявки по барам. Исполнение НЕ гарантировано.

Консервативные правила:
- касание цены заявки не исполняет её: мы стоим в очереди, впереди `queue_ahead_qty`;
- исполнение возможно только при проходе цены сквозь уровень (buy: low < limit, sell: high > limit);
- объём, прошедший по нашей цене или лучше, оценивается как доля объёма бара, пропорциональная части
  диапазона бара за уровнем; сначала исполняется очередь перед нами, потом наша заявка (частично возможно);
- не исполненный за `max_bars` остаток отменяется;
- неблагоприятное движение (adverse selection): изменение цены через `adverse_bars` после исполнения,
  в пользу/против позиции — отдельной метрикой.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field


@dataclass
class MakerResult:
    side: str
    limit_price: float
    qty: float
    filled_qty: float
    avg_price: float | None
    unfilled_qty: float
    fee_usd: float
    status: str                         # filled | partial | unfilled
    fills: list = field(default_factory=list)   # (индекс бара, кол-во)
    adverse_move_bps: float | None = None       # >0 — цена ушла против позиции после исполнения

    def to_dict(self) -> dict:
        return {k: getattr(self, k) for k in ("side", "limit_price", "qty", "filled_qty", "avg_price",
                                               "unfilled_qty", "fee_usd", "status", "fills", "adverse_move_bps")}


def simulate_maker_order(side: str, limit_price: float, qty: float, bars, *, maker_fee: float,
                         queue_ahead_qty: float = 0.0, max_bars: int = 1, adverse_bars: int = 1) -> MakerResult:
    """bars — последовательность (open, high, low, close, volume) ПОСЛЕ выставления заявки."""
    if side not in ("buy", "sell"):
        raise ValueError("side: buy или sell")
    for name, v in (("limit_price", limit_price), ("qty", qty), ("queue_ahead_qty", queue_ahead_qty),
                    ("maker_fee", maker_fee)):
        if not math.isfinite(float(v)) or float(v) < 0 or (name in ("limit_price", "qty") and float(v) <= 0):
            raise ValueError(f"{name}: неверное значение")
    bars = list(bars)
    queue, left, fills = float(queue_ahead_qty), float(qty), []
    last_fill_bar = None
    for i, (o, h, l, c, vol) in enumerate(bars[:max_bars]):
        rng = h - l
        through = (l < limit_price) if side == "buy" else (h > limit_price)
        if not through or rng <= 0 or not (vol and vol > 0):
            continue
        frac = ((limit_price - l) / rng) if side == "buy" else ((h - limit_price) / rng)
        avail = max(0.0, min(1.0, frac)) * float(vol)
        eat_q = min(queue, avail)
        queue -= eat_q
        avail -= eat_q
        got = min(left, avail)
        if got > 0:
            fills.append((i, got))
            left -= got
            last_fill_bar = i
        if left <= 1e-12:
            left = 0.0
            break
    filled = qty - left
    status = "filled" if left == 0 else ("partial" if filled > 0 else "unfilled")
    adverse = None
    if filled > 0 and last_fill_bar is not None:
        k = min(len(bars) - 1, last_fill_bar + adverse_bars)
        ref = bars[k][3]
        move = (ref - limit_price) / limit_price * 1e4
        adverse = round(-move if side == "buy" else move, 3)
    return MakerResult(side, limit_price, qty, filled, limit_price if filled > 0 else None, left,
                       filled * limit_price * maker_fee, status, fills, adverse)
