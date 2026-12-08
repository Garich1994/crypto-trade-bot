from __future__ import annotations

import hashlib
import math
from dataclasses import asdict, dataclass

SIDES = ("buy", "sell")
TYPES = ("market", "limit")


class OrderState:
    NEW, SUBMITTED, PARTIAL, FILLED, CANCELLED, REJECTED = ("new", "submitted", "partially_filled", "filled",
                                                            "cancelled", "rejected")
    TERMINAL = (FILLED, CANCELLED, REJECTED)
    #: допустимые переходы машины состояний
    MOVES = {NEW: {SUBMITTED, REJECTED},
             SUBMITTED: {PARTIAL, FILLED, CANCELLED, REJECTED},
             PARTIAL: {PARTIAL, FILLED, CANCELLED}}


@dataclass(frozen=True)
class OrderIntent:
    """Намерение стратегии. `slot` — момент решения (напр. дата пересмотра): одинаковое намерение в том же слоте
    даёт тот же client_order_id, поэтому повтор после сбоя не создаёт вторую заявку."""
    account: str
    strategy: str
    symbol: str
    side: str
    qty: float
    order_type: str = "market"
    limit_price: float | None = None
    slot: str = ""
    reference_price: float | None = None

    def __post_init__(self):
        if self.side not in SIDES or self.order_type not in TYPES:
            raise ValueError("сторона buy/sell, тип market/limit")
        if not (isinstance(self.qty, (int, float)) and math.isfinite(self.qty) and self.qty > 0):
            raise ValueError("количество должно быть конечным и > 0")
        if self.order_type == "limit" and not (self.limit_price and math.isfinite(self.limit_price)
                                               and self.limit_price > 0):
            raise ValueError("лимитной заявке нужна цена > 0")

    @property
    def client_order_id(self) -> str:
        key = "|".join(str(x) for x in (self.account, self.strategy, self.symbol, self.side, round(self.qty, 12),
                                        self.order_type, self.limit_price, self.slot))
        return "cp-" + hashlib.sha256(key.encode()).hexdigest()[:24]

    def to_dict(self) -> dict:
        return {**asdict(self), "client_order_id": self.client_order_id}


@dataclass(frozen=True)
class Fill:
    fill_id: str
    client_order_id: str
    qty: float
    price: float
    fee: float
    fee_currency: str = "USD"
    ts_ms: int = 0
