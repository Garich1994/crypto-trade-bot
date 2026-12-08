"""Execution Engine: идемпотентность, машина состояний, риск до отправки, аварийная остановка, частичное исполнение,
восстановление после сбоя, сверка, закрытая реальная площадка. Только виртуальная площадка."""
from __future__ import annotations

import os
import shutil
import tempfile
import unittest
from unittest import mock

from execution import (ExecutionEngine, Fill, KillSwitch, LiveVenueGate, OrderIntent, OrderManager, OrderState,
                       PaperVenue, RiskEngine, RiskLimits)
from execution.oms import OmsError


def book(depth=1.0):
    return lambda sym: {"bids": [(99.9, depth), (99.8, depth)], "asks": [(100.0, depth), (100.1, depth)]}


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.ks = KillSwitch(os.path.join(self.dir, "kill.json"))
        self.oms = OrderManager(os.path.join(self.dir, "oms.db"))
        self.venue = PaperVenue(book(depth=5.0))
        self.eng = ExecutionEngine(self.oms, self.venue, RiskEngine(RiskLimits(), self.ks))

    def tearDown(self):
        self.oms._con.close()
        shutil.rmtree(self.dir, ignore_errors=True)

    def buy(self, qty=1.0, slot="d1", **kw):
        return OrderIntent("paper", "s", "BTCUSD", "buy", qty, slot=slot, reference_price=100.0, **kw)


class Flow(Base):
    def test_fill_and_idempotency(self):
        r = self.eng.submit(self.buy())
        self.assertEqual(r["status"], OrderState.FILLED)
        self.assertAlmostEqual(r["order"]["fees"], 1.2)                      # taker 1,2% от $100
        again = self.eng.submit(self.buy())                                  # тот же слот → та же заявка
        self.assertEqual(again["status"], "duplicate")
        self.assertEqual(len(self.venue.orders), 1)
        self.assertEqual(self.oms.positions("paper"), {"BTCUSD": 1.0})
        self.assertTrue(self.oms.reconcile("paper", self.venue.positions("paper"))["ok"])

    def test_partial_market_remainder_cancelled(self):
        self.venue.book_fn = book(depth=0.3)                                  # глубина 0,6 на два уровня
        r = self.eng.submit(self.buy(qty=1.0))
        self.assertEqual(r["status"], OrderState.CANCELLED)
        self.assertAlmostEqual(r["order"]["filled_qty"], 0.6)
        self.assertAlmostEqual(self.oms.positions("paper")["BTCUSD"], 0.6)

    def test_limit_rests_when_not_crossing(self):
        r = self.eng.submit(OrderIntent("paper", "s", "BTCUSD", "buy", 1.0, order_type="limit", limit_price=99.5,
                                        slot="x", reference_price=100.0))
        self.assertEqual(r["status"], OrderState.SUBMITTED)
        self.assertEqual(self.oms.positions("paper"), {})

    def test_state_machine_and_fill_dedup(self):
        o, _ = self.oms.create(self.buy(slot="m"), "paper")
        cid = o["client_order_id"]
        with self.assertRaises(OmsError):
            self.oms.move(cid, OrderState.FILLED)                            # new → filled нельзя
        self.oms.move(cid, OrderState.SUBMITTED)
        f = Fill("f1", cid, 0.4, 100.0, 0.48)
        self.oms.apply_fill(f)
        self.oms.apply_fill(f)                                               # повтор исполнения
        self.assertAlmostEqual(self.oms.get(cid)["filled_qty"], 0.4)
        with self.assertRaises(OmsError):
            self.oms.apply_fill(Fill("f2", cid, 0.7, 100.0, 0.1))           # больше заявки


class Risk(Base):
    def test_limits(self):
        self.assertEqual(self.eng.submit(self.buy(qty=20))["code"], "ORDER_SIZE")
        self.assertEqual(self.eng.submit(OrderIntent("paper", "s", "BTCUSD", "sell", 1, slot="y",
                                                     reference_price=100.0))["code"], "NO_SHORT")
        self.assertEqual(self.eng.submit(OrderIntent("paper", "s", "BTCUSD", "buy", 1, slot="z"))["code"],
                         "NO_REFERENCE")
        self.assertEqual(self.eng.submit(OrderIntent("paper", "s", "BTCUSD", "buy", 1, order_type="limit",
                                                     limit_price=110, slot="w", reference_price=100.0))["code"],
                         "PRICE_BAND")
        for i, sym in enumerate(("BTCUSD", "ETHUSD", "SOLUSD")):
            self.assertEqual(self.eng.submit(OrderIntent("paper", "s", sym, "buy", 1, slot=f"o{i}",
                                                         reference_price=100.0))["status"], OrderState.FILLED)
        self.assertEqual(self.eng.submit(OrderIntent("paper", "s", "XRPUSD", "buy", 1, slot="o4",
                                                     reference_price=100.0))["code"], "OPEN_LIMIT")

    def test_daily_loss_engages_kill_switch_until_owner_releases(self):
        eng = ExecutionEngine(self.oms, self.venue, RiskEngine(RiskLimits(), self.ks), daily_pnl=lambda a: -150.0)
        self.assertEqual(eng.submit(self.buy())["code"], "DAILY_LOSS")
        self.assertTrue(self.ks.engaged)
        self.assertEqual(self.eng.submit(self.buy(slot="d2"))["code"], "KILL_SWITCH")
        with self.assertRaises(PermissionError):
            self.ks.release(by="system")
        self.ks.release(by="owner")
        self.assertEqual(self.eng.submit(self.buy(slot="d3"))["status"], OrderState.FILLED)

    def test_corrupt_kill_switch_file_means_engaged(self):
        with open(self.ks.path, "w") as f:
            f.write("{bad")
        self.assertTrue(self.ks.engaged)


class Recovery(Base):
    def test_venue_down_then_recover_sends_once(self):
        self.venue.fail_next = 1
        r = self.eng.submit(self.buy())
        self.assertEqual(r["status"], "unknown")
        self.assertEqual(r["order"]["state"], OrderState.NEW)
        oms2 = OrderManager(os.path.join(self.dir, "oms.db"))                # перезапуск процесса
        eng2 = ExecutionEngine(oms2, self.venue, RiskEngine(RiskLimits(), self.ks))
        out = eng2.recover()
        self.assertEqual(out[0]["status"], OrderState.FILLED)
        self.assertEqual(len(self.venue.orders), 1)
        self.assertEqual(eng2.recover(), [])                                 # больше нечего восстанавливать
        oms2._con.close()

    def test_response_lost_after_venue_accepted(self):
        o, _ = self.oms.create(self.buy(slot="lost"), "paper")
        self.venue.submit(o)                                                  # площадка исполнила, ответ «потерян»
        out = self.eng.recover()
        self.assertEqual(out[0]["status"], OrderState.FILLED)
        self.assertEqual(len(self.venue.orders), 1)                           # повторной отправки не было
        self.assertTrue(self.oms.reconcile("paper", self.venue.positions("paper"))["ok"])

    def test_reconcile_reports_difference(self):
        self.eng.submit(self.buy())
        rep = self.oms.reconcile("paper", {"BTCUSD": 0.5})
        self.assertFalse(rep["ok"])
        self.assertAlmostEqual(rep["differences"][0]["diff"], -0.5)


class Live(unittest.TestCase):
    def test_live_venue_always_refuses(self):
        g = LiveVenueGate("gemini")
        for mode in ("", "paper", "live"):
            with mock.patch.dict(os.environ, {"BROKER_MODE": mode}):
                with self.assertRaises(PermissionError):
                    g.submit({})
        self.assertTrue(g.is_live)


if __name__ == "__main__":
    unittest.main()
