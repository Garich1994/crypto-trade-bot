"""Консервативная симуляция Risk Engine для портфельного бэктеста.

Это модель для исследования; лимиты Paper Trading в production она НЕ меняет и не читает.

Проверки при каждом новом входе (в этом порядке; первая сработавшая — причина отказа):
1. HALT_DRAWDOWN — просадка от пика капитала ≥ max_drawdown_halt: новые входы остановлены до конца прогона
   (как аварийная остановка: автоматически не снимается);
2. HALT_DAILY_LOSS — убыток с начала суток UTC ≥ daily_loss_limit: новые входы до конца суток запрещены;
3. MAX_POSITIONS — открытых позиций уже max_positions;
4. CORRELATION — корреляция доходностей кандидата с уже открытым инструментом > max_corr (окно corr_window баров,
   только прошлые закрытые бары);
5. размер: риск на сделку (risk_per_trade капитала до стопа) и потолки — позиция (max_position_frac), актив
   (max_asset_frac), общая экспозиция (max_total_exposure), стратегия (allocations / max_strategy_frac),
   свободные деньги. Если после всех потолков сумма меньше минимальной — отказ с причиной самого жёсткого
   потолка (CAP_POSITION, CAP_ASSET, CAP_TOTAL, CAP_STRATEGY, NO_CASH — конкуренция стратегий за капитал).
Выходы (снижение риска) лимитами не блокируются.
"""
from __future__ import annotations

from collections import Counter
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone

import numpy as np


@dataclass(frozen=True)
class RiskConfig:
    initial_capital: float = 10_000.0
    risk_per_trade: float = 0.005        # 0,5 % капитала до стопа
    max_position_frac: float = 0.10
    max_asset_frac: float = 0.20
    max_total_exposure: float = 0.60
    max_positions: int = 5
    max_strategy_frac: float = 0.30
    allocations: dict | None = None      # {стратегия: доля капитала}; None — max_strategy_frac каждой
    max_corr: float = 0.80
    corr_window: int = 60
    max_drawdown_halt: float = 0.20
    daily_loss_limit: float = 0.03
    min_order_notional: float = 10.0

    def __post_init__(self):
        if self.initial_capital <= 0:
            raise ValueError("начальный капитал > 0")
        for k in ("risk_per_trade", "max_position_frac", "max_asset_frac", "max_total_exposure",
                  "max_strategy_frac", "max_drawdown_halt", "daily_loss_limit"):
            v = getattr(self, k)
            if not 0 < v <= 1:
                raise ValueError(f"{k} должен быть в (0, 1]")
        if self.max_total_exposure > 1:
            raise ValueError("без плеча: общая экспозиция ≤ 100 %")

    def strategy_cap(self, strategy: str) -> float:
        if self.allocations is not None:
            return float(self.allocations.get(strategy, 0.0))
        return self.max_strategy_frac

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class RiskState:
    peak: float
    day: str = ""
    day_start: float = 0.0
    halted_dd: bool = False
    halted_day: str = ""
    halts: list = field(default_factory=list)
    rejections: Counter = field(default_factory=Counter)
    corr_unknown: int = 0

    def to_dict(self) -> dict:
        d = asdict(self)
        d["rejections"] = dict(self.rejections)
        return d

    @classmethod
    def from_dict(cls, d: dict) -> "RiskState":
        d = dict(d)
        d["rejections"] = Counter(d.get("rejections") or {})
        return cls(**d)


def _utc_day(t_ms: int) -> str:
    return datetime.fromtimestamp(t_ms / 1000, timezone.utc).strftime("%Y-%m-%d")


def returns_corr(a_t: np.ndarray, a_c: np.ndarray, b_t: np.ndarray, b_c: np.ndarray, window: int) -> float | None:
    """Корреляция лог-доходностей по общим барам последних `window` (только переданное прошлое)."""
    common, ia, ib = np.intersect1d(a_t[-(window + 1):], b_t[-(window + 1):], return_indices=True)
    if len(common) < max(10, window // 2):
        return None
    ra = np.diff(np.log(a_c[-(window + 1):][ia]))
    rb = np.diff(np.log(b_c[-(window + 1):][ib]))
    if ra.std() == 0 or rb.std() == 0:
        return None
    return float(np.corrcoef(ra, rb)[0, 1])


class RiskManager:
    def __init__(self, cfg: RiskConfig, state: RiskState | None = None):
        self.cfg = cfg
        self.state = state or RiskState(peak=cfg.initial_capital)

    def update(self, t_ms: int, equity: float) -> None:
        s = self.state
        day = _utc_day(t_ms)
        if day != s.day:
            s.day, s.day_start = day, equity
        s.peak = max(s.peak, equity)
        dd = 1 - equity / s.peak if s.peak > 0 else 0.0
        if not s.halted_dd and dd >= self.cfg.max_drawdown_halt:
            s.halted_dd = True
            s.halts.append({"t": t_ms, "kind": "drawdown", "drawdown": round(dd, 6)})
        if s.day_start > 0 and s.halted_day != day and (equity - s.day_start) / s.day_start <= -self.cfg.daily_loss_limit:
            s.halted_day = day
            s.halts.append({"t": t_ms, "kind": "daily_loss", "day": day})

    def reject(self, reason: str) -> tuple[float, str]:
        self.state.rejections[reason] += 1
        return 0.0, reason

    def size_entry(self, *, strategy: str, symbol: str, price: float, stop: float | None, equity: float,
                   portfolio, history: dict) -> tuple[float, str | None]:
        """Сумма входа (в валюте котировки) или (0, причина). `history` — {символ: (times, closes)} прошлого."""
        c, s = self.cfg, self.state
        if s.halted_dd:
            return self.reject("HALT_DRAWDOWN")
        if s.halted_day == s.day:
            return self.reject("HALT_DAILY_LOSS")
        if len(portfolio.positions) >= c.max_positions:
            return self.reject("MAX_POSITIONS")
        held = {p.symbol for p in portfolio.positions.values() if p.symbol != symbol}
        if held and symbol in history:
            ct, cc = history[symbol]
            for h in sorted(held):
                if h not in history:
                    continue
                r = returns_corr(ct, cc, *history[h], c.corr_window)
                if r is None:
                    s.corr_unknown += 1
                elif r > c.max_corr:
                    return self.reject("CORRELATION")
        if stop is not None:
            dist = price - stop
            if dist <= 0:
                return self.reject("BAD_STOP")
            by_risk = equity * c.risk_per_trade / dist * price
        else:
            by_risk = equity * c.max_position_frac
        caps = {
            "CAP_POSITION": equity * c.max_position_frac,
            "CAP_ASSET": equity * c.max_asset_frac - portfolio.exposure(symbol=symbol),
            "CAP_TOTAL": equity * c.max_total_exposure - portfolio.exposure(),
            "CAP_STRATEGY": equity * c.strategy_cap(strategy) - portfolio.exposure(strategy=strategy),
            "NO_CASH": portfolio.cash,
        }
        notional = min(by_risk, *caps.values())
        if notional < c.min_order_notional:
            binding = min(caps, key=caps.get)
            return self.reject(binding if caps[binding] < by_risk else "RISK_TOO_SMALL")
        return notional, None
