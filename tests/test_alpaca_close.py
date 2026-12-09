"""Alpaca Paper: закрытие без гонок — стоп во время отмены, неокончательная отмена, частичные исполнения, потеря ответа,
повторное закрытие, отсутствие нежелательной короткой позиции, блокировка новых операций до сверки."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from brokers.alpaca.data import AlpacaData
from brokers.alpaca.http import AlpacaHTTP, RateLimiter
from brokers.alpaca.paper import AlpacaPaperEngine, PaperBlocked, PaperDecision, PaperLedger
from execution.killswitch import KillSwitch
from tests.fake_alpaca import FakeAlpaca

NOW = 1796742060.0
ENV = {"ALPACA_PAPER_EXECUTION": "1"}


class CloseSafety(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.f = FakeAlpaca()
        h = AlpacaHTTP("PKTEST", "SECRETTEST", transport=self.f, limiter=RateLimiter(per_min=10_000))
        self.ks = KillSwitch(Path(self.tmp.name) / "ks.json")
        self.ledger = PaperLedger(":memory:", clock=lambda: NOW)
        self.eng = AlpacaPaperEngine(h, self.ledger, self.ks, data=AlpacaData(h, clock=lambda: NOW), env=dict(ENV),
                                     sleep=lambda s: None)

    def tearDown(self):
        self.tmp.cleanup()

    def dec(self, did="a1", **kw):
        base = dict(decision_id=did, symbol="NVDA", side="buy", qty=7, sl=137.0, tp=146.0, strategy="t",
                    reason="тест", agents=())
        return PaperDecision(**{**base, **kw})

    def closes(self):
        return [b for b in self.f.posts if b.get("order_class") != "bracket"]

    def no_short(self):
        self.assertFalse([p for p in self.f.positions.values() if p.get("side") == "short"], self.f.positions)

    def test_stop_fills_while_protective_orders_are_cancelled(self):
        self.eng.open(self.dec())
        coid = self.dec().client_order_id
        fired = []

        def stop_hits(o):
            if not fired:
                fired.append(1)
                self.f.fill_leg(coid, "stop_loss", 137.0)        # стоп исполнился между решением и отменой
        self.f.on_delete = stop_hits
        r = self.eng.close("a1", reason="владелец")
        self.assertEqual(r["status"], "closed")
        self.assertEqual(self.ledger.get("a1")["exit_reason"], "stop_loss")
        self.assertEqual(self.closes(), [])                      # закрывающая заявка не отправлялась
        self.assertEqual(self.f.positions, {})
        self.no_short()

    def test_cancel_not_final_holds_position_and_blocks_new_orders(self):
        self.eng.open(self.dec())
        self.f.cancel_pending = True
        r = self.eng.close("a1")
        self.assertEqual(r["status"], "closing_unknown")
        self.assertEqual(self.closes(), [])
        with self.assertRaises(PaperBlocked) as cm:
            self.eng.open(self.dec("b1", symbol="SPY", qty=1, sl=595.0, tp=612.0))
        self.assertEqual(cm.exception.code, "UNKNOWN_STATE")
        # брокер завершил отмену → сверка снимает блокировку, закрытие проходит ровно один раз
        self.f.cancel_pending = False
        for o in self.f.orders.values():
            if o["status"] == "pending_cancel":
                o["status"] = "canceled"
        self.eng.reconcile()
        self.assertEqual(self.ledger.get("a1")["state"], "open")
        self.assertEqual(self.eng.close("a1")["status"], "closed")
        self.assertEqual([b["qty"] for b in self.closes()], ["7"])
        self.assertEqual(self.f.positions, {})

    def test_partial_entry_closes_only_filled_quantity(self):
        self.f.entry_fill_qty = "3"
        r = self.eng.open(self.dec())
        self.assertEqual(r["status"], "open")
        self.assertEqual(self.eng.close("a1")["status"], "closed")
        self.assertEqual([b["qty"] for b in self.closes()], ["3"])          # не 7
        self.assertEqual(self.f.positions, {})
        self.no_short()
        rep = self.eng.report()
        self.assertAlmostEqual(rep["closed_trades"][0]["pnl"], (140.0 - 140.10) * 3, places=4)

    def test_lost_close_reply_is_reconciled_not_resent(self):
        self.eng.open(self.dec())
        self.f.drop_close_reply = True
        r = self.eng.close("a1")
        self.assertTrue(r["reply_lost"])
        self.assertEqual(r["status"], "closed")                             # найдено по client_order_id
        self.f.drop_close_reply = False
        self.assertEqual(self.eng.close("a1")["status"], "closed")
        self.assertEqual(len(self.closes()), 1)
        self.no_short()

    def test_partial_close_then_remainder_without_oversell(self):
        self.eng.open(self.dec())
        self.f.close_fill_qty = "4"
        self.assertEqual(self.eng.close("a1")["status"], "open")             # вышло 4 из 7
        self.assertEqual(float(self.f.positions["NVDA"]["qty"]), 3)
        self.f.close_fill_qty = None
        self.assertEqual(self.eng.close("a1")["status"], "closed")
        self.assertEqual([b["qty"] for b in self.closes()], ["7", "3"])
        self.assertEqual([b["client_order_id"].rsplit("-", 1)[1] for b in self.closes()], ["x", "x2"])
        self.assertEqual(self.f.positions, {})
        self.no_short()

    def test_repeated_close_is_idempotent(self):
        self.eng.open(self.dec())
        self.assertEqual(self.eng.close("a1")["status"], "closed")
        self.assertEqual(self.eng.close("a1")["status"], "closed")
        self.assertEqual(self.eng.emergency_stop("проверка")["closed"], [])
        self.assertEqual(len(self.closes()), 1)

    def test_never_sells_more_than_broker_holds(self):
        self.eng.open(self.dec())
        self.f.move("NVDA", -2)                                  # владелец вручную продал 2 из 7
        self.eng.close("a1")
        self.assertEqual([b["qty"] for b in self.closes()], ["5"])
        self.assertEqual(self.f.positions, {})
        self.no_short()
        r = self.eng.close("a1")                                 # позиции нет, а выход 5 < 7 — расхождение, не заявка
        self.assertEqual(r["status"], "closing_unknown")
        self.assertEqual(len(self.closes()), 1)

    def test_opposite_position_engages_kill_switch_and_sends_nothing(self):
        self.eng.open(self.dec())
        self.f.move("NVDA", -9)                                  # у брокера короткая −2
        r = self.eng.close("a1")
        self.assertEqual((r["status"], r["reason"]), ("closing_unknown", "opposite_position"))
        self.assertTrue(self.ks.engaged)
        self.assertEqual(self.closes(), [])


if __name__ == "__main__":
    unittest.main()
