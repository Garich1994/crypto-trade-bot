"""Расширенная техническая проверка исполнения и единственная команда включения эксперимента (подменный MT5)."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest import mock

from brokers.mt5 import activation as A
from brokers.mt5 import desk as D
from brokers.mt5 import techtest
from brokers.mt5.client import MT5Client
from brokers.mt5.research import families as FAM
from execution.killswitch import KillSwitch
from tests.fake_mt5 import FakeMT5
from tests.test_mt5_desk import GOOD, Reg, fx_sym, hyp, study


class Base(unittest.TestCase):
    login = 7000986

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.f = FakeMT5(login=self.login)
        self.f.syms["AUDUSD"] = fx_sym("AUDUSD", "AUD", "USD", 0.65000, 2, 5, 1.0)
        self.c = MT5Client(self.f, clock=lambda: self.f.now, sleep=lambda s: None)
        self.c.connect()
        self.store = D.DeskStore(self.dir / "desk.db", clock=lambda: self.f.now)
        self.ks = KillSwitch(self.dir / "desk.ks.json")
        fam = FAM.FAMILIES["volatility_breakout"]
        self.patch = mock.patch.dict(FAM.FAMILIES, {"t_fam": fam})
        self.patch.start()
        self.reg = Reg([hyp("h1", "s1")], {"s1": study(["AUDUSD"])})

    def tearDown(self):
        self.patch.stop()
        self.store.close()
        self.tmp.cleanup()

    def env(self):
        return {"MT5_DEMO_EXECUTION": "1", "MT5_DEMO_ALLOWED_LOGIN": str(self.login)}

    def activate(self, login=None, word="ДА"):
        login = str(self.login) if login is None else login
        return A.activate_experimental(self.c, self.store, self.reg, self.dir, typed_login=login, typed_word=word,
                                       env={}, killswitch=self.ks, clock=lambda: self.f.now)

    def techtest(self, **kw):
        return techtest.run(self.c, self.dir / "tech", symbol="AUDUSD", env=self.env(), clock=lambda: self.f.now,
                            sleep=lambda s: None, **kw)


class TechTest(Base):
    def test_all_mechanics_pass_and_nothing_left_open(self):
        r = self.techtest()
        self.assertTrue(r["passed"], r)
        self.assertEqual([x["check"] for x in r["checks"]],
                         ["preflight", "open_with_stops", "duplicate_blocked", "restart_recovery", "close_reconciled",
                          "emergency_stop", "no_leftovers"])
        self.assertEqual(self.f.positions, [])
        opens = [s for s in self.f.sent if not s.get("position")]
        self.assertEqual(len(opens), 2)                                  # дубликат не отправлен, после stop — ничего
        self.assertTrue(all(s["sl"] < s["price"] < s["tp"] for s in opens))
        self.assertFalse(KillSwitch(self.dir / "desk.ks.json").engaged)  # рабочая остановка отдела не тронута

    def test_failure_cleans_up_positions(self):
        orig = self.f.order_send

        def no_stops(req):                                              # брокер «теряет» SL/TP
            return orig({**req, "sl": 0.0, "tp": 0.0})
        self.f.order_send = no_stops
        r = self.techtest()
        self.assertFalse(r["passed"])
        self.assertEqual(r["failed_at"], "open_with_stops")
        self.assertEqual(self.f.positions, [])

    def test_only_small_fx_symbols(self):
        with self.assertRaises(ValueError):
            techtest.run(self.c, self.dir, symbol="XAUUSD", env=self.env())


class Activation(Base):
    def test_activation_grants_and_switches_on(self):
        out = self.activate()
        self.assertTrue(out["activated"])
        self.assertEqual([x["hypothesis_id"] for x in out["admitted"]], ["h1"])
        self.assertEqual(self.store.setting("execution"), "experimental_on")
        env = A.executor_env(self.store, {"MT5_DEMO_EXECUTION": "0"})
        self.assertEqual((env["MT5_DEMO_EXECUTION"], env["MT5_DEMO_ALLOWED_LOGIN"]), ("1", str(self.login)))
        saved = Path(out["report_path"]).read_text(encoding="utf-8")
        self.assertNotIn(str(self.login), saved)                         # полный номер в отчёт не пишется
        A.deactivate(self.store)
        self.assertNotIn("MT5_DEMO_EXECUTION", A.executor_env(self.store, {"MT5_DEMO_EXECUTION": "1"}))
        self.f.acc["login"] = 7111986                                    # другой счёт с тем же окончанием
        with self.assertRaises(A.ActivationRefused):
            self.activate(login="7111986")                              # смена счёта — только reset-account

    def test_wrong_confirmation_or_stop_or_nothing_eligible_refused(self):
        for bad in ("986", "1234986", "7000903", "70009860", ""):          # только полный номер подключённого счёта
            with self.assertRaises(A.ActivationRefused):
                self.activate(login=bad)
        with self.assertRaises(A.ActivationRefused):
            self.activate(word="да, наверное")
        self.ks.engage("тест", by="owner")
        with self.assertRaises(A.ActivationRefused):
            self.activate()
        self.ks.release(by="owner")
        self.reg.s["s1"] = study(["AUDUSD"], {**GOOD, "oos": {"expectancy_r": -0.1, "profit_factor": 0.8}})
        with self.assertRaises(A.ActivationRefused):
            self.activate()
        self.assertEqual((self.f.sent, self.store.setting("execution", "off")), ([], "off"))

    def test_failed_techtest_activates_nothing(self):
        self.f.reject_with = self.f.TRADE_RETCODE_NO_MONEY
        out = self.activate()
        self.assertFalse(out["activated"])
        self.assertEqual((self.store.admissions(), self.store.setting("execution", "off")), ([], "off"))


class Failures(Base):
    """Потеря ответа брокера, частичное исполнение, невозможность закрыть, остатки после аварийного завершения."""

    def wrap_send(self, fn):
        orig = self.f.order_send
        self.f.order_send = lambda req: fn(orig, req)

    def test_lost_reply_is_never_success_and_position_is_closed(self):
        n = {"i": 0}

        def lose_first(orig, req):
            n["i"] += 1
            if n["i"] == 1:
                self.f.drop_reply = True
                try:
                    return orig(req)
                finally:
                    self.f.drop_reply = False
            return orig(req)
        self.wrap_send(lose_first)
        r = self.techtest()
        self.assertFalse(r["passed"])
        self.assertEqual(r["failed_at"], "LOST_REPLY")                  # позиция нашлась сверкой — всё равно не успех
        self.assertTrue(r["cleanup"]["clean"])
        self.assertEqual(self.f.positions, [])

    def test_partial_fill_fails_and_is_closed(self):
        self.f.partial_volume = 0.005
        r = self.techtest()
        self.assertFalse(r["passed"])
        self.assertEqual(r["failed_at"], "PARTIAL_FILL")
        self.assertEqual(self.f.positions, [])

    def test_close_failure_reported_then_next_run_cleans_first(self):
        def refuse_close(orig, req):
            if req.get("position"):
                return NS(retcode=10006, order=0, deal=0, price=req["price"], volume=req["volume"], comment="Reject")
            return orig(req)
        orig = self.f.order_send
        self.wrap_send(refuse_close)
        r = self.techtest()
        self.assertFalse(r["passed"])
        self.assertEqual(r["failed_at"], "CLOSE_FAILED")
        self.assertIn("SL и TP", r["leftovers_note"])
        self.assertEqual(len(self.f.positions), 1)
        p = self.f.positions[0]
        self.assertTrue(p.sl and p.tp)                                    # риск ограничен стопом у брокера
        self.f.order_send = orig                                          # связь восстановилась
        self.f.now += 60
        r = self.techtest()
        self.assertEqual(r["checks"][0]["check"], "preflight")
        self.assertEqual(len(r["checks"][0]["detail"]["closed"]), 1)
        self.assertTrue(r["passed"], r)
        self.assertEqual(self.f.positions, [])

    def test_crash_leftover_closed_by_cleanup_command(self):
        from brokers.mt5.demo_engine import Decision, Ledger, MT5DemoEngine
        d = self.dir / "tech"
        d.mkdir()
        lg = Ledger(d / "tech_exec.db", clock=lambda: self.f.now)
        eng = MT5DemoEngine(self.c, lg, KillSwitch(d / "k.json"), env=self.env())
        eng.open(Decision("tech_exec:AUDUSD:1:1", "AUDUSD", "buy", 0.01, 0.647, 0.6555, "tech_exec", "тест"))
        lg.close()                                                        # процесс «упал», позиция осталась
        self.assertEqual(len(self.f.positions), 1)
        r = techtest.cleanup(self.c, d, env=self.env(), clock=lambda: self.f.now, sleep=lambda s: None)
        self.assertTrue(r["clean"])
        self.assertEqual(self.f.positions, [])


class Account903(Base):
    login = 5555903

    def test_account_903_is_never_used(self):
        chk = A.account_check(self.c)
        self.assertFalse(chk["ok"])
        self.assertIn("запрещено владельцем", chk["problems"][0])
        with self.assertRaises(A.ActivationRefused):
            self.activate(login=str(self.login))
        self.assertEqual(self.f.sent, [])


class OtherServer(Base):
    def test_other_server_refused(self):
        self.f.acc["server"] = "Other-Demo"
        self.assertFalse(A.account_check(self.c)["ok"])
        json.dumps(A.account_check(self.c))


if __name__ == "__main__":
    unittest.main()
