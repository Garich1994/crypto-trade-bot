from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class RiskLimits:
    """По умолчанию — утверждённые лимиты виртуального счёта. Код их не расширяет."""
    max_order_usd: float = 1_000.0
    max_open_positions: int = 3
    daily_loss_usd: float = 100.0
    max_price_band_bps: float = 100.0        # цена лимитной заявки не дальше 1% от эталона
    max_orders_per_day: int = 50


class RiskDenied(Exception):
    def __init__(self, code: str, msg: str):
        super().__init__(msg)
        self.code = code


class RiskEngine:
    """Проверки до отправки. Любая неуверенность (нет эталонной цены) — отказ."""

    def __init__(self, limits: RiskLimits | None = None, killswitch=None):
        self.limits = limits or RiskLimits()
        self.killswitch = killswitch

    def check(self, intent, *, open_positions: int, daily_pnl_usd: float, orders_today: int,
              holding_qty: float) -> None:
        L = self.limits
        if self.killswitch is not None and self.killswitch.engaged:
            raise RiskDenied("KILL_SWITCH", "аварийная остановка включена — новые заявки запрещены")
        if intent.reference_price is None:
            raise RiskDenied("NO_REFERENCE", "нет эталонной цены — размер и полосу цены не проверить")
        notional = intent.qty * intent.reference_price
        if intent.side == "buy" and notional > L.max_order_usd + 1e-9:
            raise RiskDenied("ORDER_SIZE", f"заявка ${notional:.2f} > лимита ${L.max_order_usd:.0f}")
        if intent.side == "buy" and holding_qty <= 0 and open_positions >= L.max_open_positions:
            raise RiskDenied("OPEN_LIMIT", f"открыто {open_positions} позиций — лимит {L.max_open_positions}")
        if intent.side == "sell" and intent.qty > holding_qty + 1e-12:
            raise RiskDenied("NO_SHORT", "продажа больше позиции: короткие продажи запрещены")
        if daily_pnl_usd <= -L.daily_loss_usd:
            if self.killswitch is not None:
                self.killswitch.engage(f"дневной убыток ${-daily_pnl_usd:.2f} достиг лимита", by="risk_engine")
            raise RiskDenied("DAILY_LOSS", "дневной лимит убытка достигнут — включена аварийная остановка")
        if orders_today >= L.max_orders_per_day:
            raise RiskDenied("ORDER_RATE", "превышено число заявок за сутки")
        if intent.order_type == "limit":
            band = abs(intent.limit_price / intent.reference_price - 1) * 1e4
            if band > L.max_price_band_bps:
                raise RiskDenied("PRICE_BAND", f"цена заявки дальше {L.max_price_band_bps:.0f} б.п. от эталона")
