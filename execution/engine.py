from __future__ import annotations

import logging

from execution.models import OrderState
from execution.risk import RiskDenied

logger = logging.getLogger(__name__)


class ExecutionEngine:
    """Намерение → аварийная остановка → риск → журнал (идемпотентно) → площадка → исполнения → журнал.

    - Повтор того же намерения (тот же client_order_id) не отправляет вторую заявку.
    - Сбой площадки при отправке оставляет заявку `new`; `recover()` после перезапуска спрашивает площадку
      (`query`) и доводит учёт, не отправляя заявку повторно вслепую.
    - Остаток рыночной заявки после частичного исполнения снимается (cancel), позиция учитывается по факту.
    """

    def __init__(self, oms, venue, risk, *, daily_pnl=lambda account: 0.0):
        self.oms, self.venue, self.risk, self.daily_pnl = oms, venue, risk, daily_pnl

    def submit(self, intent) -> dict:
        existing = self.oms.get(intent.client_order_id)
        if existing is not None:
            return {"status": "duplicate", "order": existing}
        pos = self.oms.positions(intent.account)
        try:
            self.risk.check(intent, open_positions=len([q for q in pos.values() if q > 0]),
                            daily_pnl_usd=self.daily_pnl(intent.account),
                            orders_today=self.oms.orders_today(intent.account),
                            holding_qty=pos.get(intent.symbol, 0.0))
        except RiskDenied as e:
            order, _ = self.oms.create(intent, self.venue.name)
            order = self.oms.move(order["client_order_id"], OrderState.REJECTED, note=f"{e.code}: {e}")
            return {"status": "rejected", "code": e.code, "order": order}
        order, created = self.oms.create(intent, self.venue.name)
        if not created:
            return {"status": "duplicate", "order": order}
        return self._send(order)

    def _send(self, order: dict) -> dict:
        try:
            res = self.venue.submit(order)
        except Exception as e:  # noqa: BLE001 — исход неизвестен: заявка остаётся new до recover()
            logger.warning("отправка %s не подтверждена: %s", order["client_order_id"], e)
            return {"status": "unknown", "order": self.oms.get(order["client_order_id"]), "error": type(e).__name__}
        return self._apply(order, res)

    def _apply(self, order: dict, res: dict) -> dict:
        cid = order["client_order_id"]
        cur = self.oms.get(cid)
        if cur["state"] == OrderState.NEW:
            self.oms.move(cid, OrderState.SUBMITTED, venue_order_id=res.get("venue_order_id"))
        for f in res.get("fills", []):
            self.oms.apply_fill(f)
        cur = self.oms.get(cid)
        if cur["state"] == OrderState.PARTIAL and cur["order_type"] == "market":
            self.venue.cancel(cur)
            cur = self.oms.move(cid, OrderState.CANCELLED, note="остаток рыночной заявки снят (нет глубины)")
        return {"status": cur["state"], "order": cur}

    def recover(self) -> list[dict]:
        """После перезапуска: для незавершённых заявок спросить площадку. Неизвестна площадке и не отправлена —
        отправить один раз (тот же client_order_id, площадка защищена от дубля)."""
        out = []
        for o in self.oms.open_orders():
            q = self.venue.query(o)
            if q.get("state") == "unknown":
                if o["state"] == OrderState.NEW:
                    out.append(self._send(o))
                continue
            out.append(self._apply(o, q))
        return out
