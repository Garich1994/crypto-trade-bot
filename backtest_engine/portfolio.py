"""Портфель: деньги, позиции по стратегиям, учёт каждой издержки. Только spot: без плеча, без шортов,
деньги не уходят в минус (покупка сверх свободных денег урезается до доступной суммы)."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field

from backtest_engine.execution import EPS, Fill


@dataclass
class Position:
    pid: str
    strategy: str
    symbol: str
    qty: float
    entry_price: float
    entry_time: int
    stop: float | None
    take: float | None
    max_bars: int | None
    entry_fee: float
    entry_costs: dict
    equity_before: float
    bars_held: int = 0
    pending_exit: str | None = None        # причина, если выход начат и не завершён (частичное исполнение)
    exit_qty: float = 0.0
    exit_value: float = 0.0                # Σ qty·price продаж
    exit_fees: float = 0.0
    exit_costs: dict = field(default_factory=lambda: {"spread": 0.0, "slippage": 0.0, "impact": 0.0})
    partial_exits: int = 0
    entry_partial: bool = False
    initial_qty: float = 0.0

    @property
    def cost_basis(self) -> float:
        return self.initial_qty * self.entry_price + self.entry_fee

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class TradeRecord:
    strategy: str
    symbol: str
    qty: float
    entry_time: int
    exit_time: int
    entry_price: float
    exit_price: float               # средняя цена продаж
    pnl: float                      # после всех комиссий; спред/проскальзывание/влияние уже в ценах
    ret: float                      # pnl / (сумма входа + комиссия входа)
    reason: str
    fees: float
    spread_cost: float
    slippage_cost: float
    impact_cost: float
    bars_held: int
    equity_before: float
    entry_partial: bool
    partial_exits: int

    def to_dict(self) -> dict:
        return asdict(self)


class Portfolio:
    def __init__(self, capital: float):
        if capital <= 0:
            raise ValueError("начальный капитал должен быть > 0")
        self.initial = float(capital)
        self.cash = float(capital)
        self.positions: dict[str, Position] = {}
        self.trades: list[TradeRecord] = []
        self.last_price: dict[str, float] = {}
        self.last_bar_time: dict[str, int] = {}
        self.traded_notional = 0.0
        self._n = 0

    # ---------------------------------------------------------------- оценка
    def exposure(self, symbol: str | None = None, strategy: str | None = None) -> float:
        tot = 0.0
        for p in self.positions.values():
            if (symbol is None or p.symbol == symbol) and (strategy is None or p.strategy == strategy):
                tot += p.qty * self.last_price.get(p.symbol, p.entry_price)
        return tot

    def equity(self) -> float:
        return self.cash + self.exposure()

    def holding(self, strategy: str, symbol: str) -> Position | None:
        for p in self.positions.values():
            if p.strategy == strategy and p.symbol == symbol:
                return p
        return None

    # ---------------------------------------------------------------- операции
    def open(self, fill: Fill, *, strategy: str, stop, take, max_bars, equity_before: float) -> Position:
        cost = fill.notional + fill.fee
        if cost > self.cash + 1e-9:
            raise ValueError("недостаточно денег: покупка в долг запрещена (spot, без плеча)")
        self.cash -= cost
        self.traded_notional += fill.notional
        self._n += 1
        pid = f"p{self._n}"
        pos = Position(pid, strategy, fill.symbol, fill.qty, fill.price, fill.time, stop, take, max_bars, fill.fee,
                       {"spread": fill.spread_cost, "slippage": fill.slippage_cost, "impact": fill.impact_cost},
                       equity_before, entry_partial=fill.partial, initial_qty=fill.qty)
        self.positions[pid] = pos
        return pos

    def reduce(self, pid: str, fill: Fill, reason: str, min_qty: float = 0.0) -> TradeRecord | None:
        """Продажа части или всей позиции. Возвращает запись сделки, когда позиция закрыта полностью.
        Остаток меньше шага количества (погрешность округления) продать невозможно — он списывается по цене
        продажи без выручки (консервативно), позиция закрывается."""
        pos = self.positions[pid]
        qty = min(fill.qty, pos.qty)
        if qty <= EPS:
            return None
        self.cash += qty * fill.price - fill.fee
        self.traded_notional += qty * fill.price
        pos.qty -= qty
        pos.exit_qty += qty
        pos.exit_value += qty * fill.price
        pos.exit_fees += fill.fee
        pos.exit_costs["spread"] += fill.spread_cost
        pos.exit_costs["slippage"] += fill.slippage_cost
        pos.exit_costs["impact"] += fill.impact_cost
        if pos.qty <= max(min_qty, pos.initial_qty * 1e-9):
            pos.qty = 0.0                                   # «пыль» после округления: списана
        if pos.qty > EPS:
            pos.partial_exits += 1
            pos.pending_exit = reason
            return None
        del self.positions[pid]
        fees = pos.entry_fee + pos.exit_fees
        pnl = pos.exit_value - pos.initial_qty * pos.entry_price - fees
        tr = TradeRecord(pos.strategy, pos.symbol, pos.initial_qty, pos.entry_time, fill.time, pos.entry_price,
                         pos.exit_value / pos.exit_qty, pnl, pnl / pos.cost_basis, reason, fees,
                         pos.entry_costs["spread"] + pos.exit_costs["spread"],
                         pos.entry_costs["slippage"] + pos.exit_costs["slippage"],
                         pos.entry_costs["impact"] + pos.exit_costs["impact"], pos.bars_held, pos.equity_before,
                         pos.entry_partial, pos.partial_exits)
        self.trades.append(tr)
        return tr

    # ---------------------------------------------------------------- контрольная точка
    def state(self) -> dict:
        return {"initial": self.initial, "cash": self.cash, "n": self._n, "traded_notional": self.traded_notional,
                "positions": {k: v.to_dict() for k, v in self.positions.items()},
                "trades": [t.to_dict() for t in self.trades], "last_price": self.last_price,
                "last_bar_time": self.last_bar_time}

    @classmethod
    def from_state(cls, st: dict) -> "Portfolio":
        p = cls(st["initial"])
        p.cash, p._n, p.traded_notional = st["cash"], st["n"], st["traded_notional"]
        p.positions = {k: Position(**v) for k, v in st["positions"].items()}
        p.trades = [TradeRecord(**t) for t in st["trades"]]
        p.last_price = dict(st["last_price"])
        p.last_bar_time = {k: int(v) for k, v in st["last_bar_time"].items()}
        return p
