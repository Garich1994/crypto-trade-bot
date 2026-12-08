from __future__ import annotations

import os
import uuid
from typing import Protocol

from execution.models import Fill, OrderState


class VenueAdapter(Protocol):
    name: str
    is_live: bool

    def submit(self, order: dict) -> dict: ...          # → {"venue_order_id", "state", "fills": [Fill]}

    def query(self, order: dict) -> dict: ...           # для восстановления после перезапуска

    def cancel(self, order: dict) -> dict: ...

    def positions(self, account: str) -> dict[str, float]: ...


class PaperVenue:
    """Виртуальная площадка: рыночная заявка исполняется по переданной книге (проход по уровням), с комиссией;
    лимитная — только если книга пересекает цену. Сохраняет свои заявки, чтобы `query` работал после сбоя."""
    name, is_live = "paper", False

    def __init__(self, book_fn, *, taker_fee: float = 0.012, maker_fee: float = 0.006):
        self.book_fn, self.taker, self.maker = book_fn, taker_fee, maker_fee
        self.orders: dict[str, dict] = {}
        self.balances: dict[tuple[str, str], float] = {}
        self.fail_next = 0

    def _fills(self, order: dict) -> list[Fill]:
        book = self.book_fn(order["symbol"])
        levels = book["asks"] if order["side"] == "buy" else book["bids"]
        left, out = order["qty"], []
        for p, q in levels:
            if order["order_type"] == "limit" and ((order["side"] == "buy" and p > order["limit_price"]) or
                                                   (order["side"] == "sell" and p < order["limit_price"])):
                break
            take = min(q, left)
            if take <= 0:
                break
            fee = take * p * (self.taker if order["order_type"] == "market" else self.maker)
            out.append(Fill("pf_" + uuid.uuid4().hex[:12], order["client_order_id"], take, p, fee))
            left -= take
        return out

    def submit(self, order: dict) -> dict:
        if self.fail_next:
            self.fail_next -= 1
            raise ConnectionError("площадка недоступна (имитация)")
        cid = order["client_order_id"]
        if cid in self.orders:                               # площадка тоже защищена от дубля
            return self.orders[cid]
        fills = self._fills(order)
        filled = sum(f.qty for f in fills)
        state = (OrderState.FILLED if filled >= order["qty"] * (1 - 1e-9) else
                 OrderState.PARTIAL if filled > 0 else OrderState.SUBMITTED)
        if order["order_type"] == "market" and state == OrderState.PARTIAL:
            state = OrderState.PARTIAL                       # остаток рыночной заявки снимается движком
        res = {"venue_order_id": "pv_" + uuid.uuid4().hex[:12], "state": state, "fills": fills}
        self.orders[cid] = res
        sgn = 1 if order["side"] == "buy" else -1
        key = (order["account"], order["symbol"])
        self.balances[key] = self.balances.get(key, 0.0) + sgn * filled
        return res

    def query(self, order: dict) -> dict:
        return self.orders.get(order["client_order_id"], {"venue_order_id": None, "state": "unknown", "fills": []})

    def cancel(self, order: dict) -> dict:
        r = self.orders.get(order["client_order_id"])
        if r is not None:
            r["state"] = OrderState.CANCELLED
        return {"state": OrderState.CANCELLED}

    def positions(self, account: str) -> dict[str, float]:
        return {s: q for (a, s), q in self.balances.items() if a == account and abs(q) > 1e-12}


class LiveVenueGate:
    """Место подключения реальной площадки. Всегда отказывает: в системе нет адаптера, отправляющего реальные
    заявки, и нет торговых ключей. Активация — только отдельным решением владельца (BROKER_MODE=live + новый
    адаптер + ключи в .env + проверка на минимальной сумме)."""
    name, is_live = "live", True

    def __init__(self, venue: str):
        self.venue = venue

    def _refuse(self, *a, **k):
        mode = os.environ.get("BROKER_MODE", "").strip()
        why = ("BROKER_MODE=live задан, но адаптер реальной площадки не реализован — нужно решение владельца"
               if mode == "live" else "реальная торговля не активирована (BROKER_MODE≠live)")
        raise PermissionError(f"{self.venue}: {why}")

    submit = query = cancel = positions = _refuse
