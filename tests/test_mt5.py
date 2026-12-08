"""MT5: клиент данных и учебное исполнение на подменном терминале (без сети, без реального терминала)."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from brokers.guards import GuardDenied
from brokers.mt5.client import MT5Client, MT5Unavailable
from brokers.mt5.demo_engine import MAGIC, Decision, DemoBlocked, DemoLimits, Ledger, MT5DemoEngine
from brokers.normalize import ProvenanceError
from execution.killswitch import KillSwitch
from tests.fake_mt5 import ACCOUNT_TRADE_MODE_REAL, FakeMT5

ENV = {"MT5_DEMO_EXECUTION": "1", "MT5_DEMO_ALLOWED_LOGIN": "5012345"}


def client(fake=None):
    fake = fake or FakeMT5()
    c = MT5Client(fake, clock=lambda: fake.now)
    c.connect()
    return c, fake


class Data(unittest.TestCase):
    def test_terminal_missing_is_honest(self):
        with self.assertRaises(MT5Unavailable):
            MT5Client(FakeMT5(terminal_running=False)).connect()

    def test_status_hides_personal_data(self):
        c, _ = client()
        st = c.status()
        self.assertEqual(st["account"]["mode"], "demo")
        self.assertEqual(st["account"]["login_tail"], "345")
        self.assertNotIn("Owner Name", str(st))
        self.assertNotIn("5012345", str(st))

    def test_catalog_nature_from_calc_mode_not_name(self):
        c, _ = client()
        cat = {s["name"]: s for s in c.catalog()}
        self.assertEqual(cat["XAUUSD"]["nature"], "cfd")              # CFD сервера, не «спот золота»
        self.assertEqual(cat["XAUUSD"]["asset_class"], "precious_metals")
        self.assertEqual(cat["EURUSD"]["nature"], "forex_otc")
        self.assertEqual(cat["NVDA"]["nature"], "exchange_stock")
        self.assertEqual(cat["XAUUSD"]["listing_id"], "XAUUSD@mt5:MetaQuotes-Demo")
        for k in ("trade_contract_size", "trade_tick_value", "volume_min", "volume_step", "swap_long", "swap_short"):
            self.assertIsNotNone(cat["XAUUSD"][k])

    def test_quote_utc_and_provenance(self):
        c, f = client()
        q = c.quote("XAUUSD")
        self.assertEqual(c.server_clock.offset_s, 7200)
        self.assertEqual(q.ts_source_ms, f.now * 1000 + 123)              # сдвиг сервера вычтен
        self.assertEqual(q.price_nature, "executable_demo")
        self.assertAlmostEqual(q.spread, 0.25)
        with self.assertRaises(ProvenanceError):
            type(q)(**{**q.__dict__, "broker_id": ""})

    def test_candles_in_utc_and_closed_flag(self):
        c, f = client()
        bars = c.candles("EURUSD", "1h", f.now - 3 * 3600, f.now)
        self.assertEqual(bars[0]["open_time_ms"], (f.now - 3 * 3600) * 1000)
        self.assertTrue(bars[0]["closed"])
        self.assertFalse(bars[-1]["closed"] and bars[-1]["open_time_ms"] / 1000 + 3600 > f.now)

    def test_stale_tick_leaves_offset_unknown(self):
        f = FakeMT5()
        c = MT5Client(f, clock=lambda: f.now + 5000)                     # тик старше 80 минут — рынок закрыт
        c.connect()
        q = c.quote("EURUSD")
        self.assertIsNone(c.server_clock.offset_s)
        self.assertTrue(q.notes)
        with self.assertRaises(MT5Unavailable):
            c.candles("EURUSD", "1h", f.now - 7200, f.now)


class Engine(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.c, self.f = client()
        self.ks = KillSwitch(Path(self.tmp.name) / "ks.json")
        self.ledger = Ledger(":memory:", clock=lambda: self.f.now)
        self.eng = MT5DemoEngine(self.c, self.ledger, self.ks, env=dict(ENV))

    def tearDown(self):
        self.tmp.cleanup()

    def dec(self, did="d1", **kw):
        base = dict(decision_id=did, symbol="XAUUSD", side="buy", volume=0.10, sl=2640.0, tp=2680.0,
                    strategy="trend_v1", reason="тест: пробой", agents=("quant_researcher", "risk_manager"))
        return Decision(**{**base, **kw})

    def test_guards_block_everything_not_allowed(self):
        cases = [({}, "NOT_ENABLED"), ({**ENV, "MT5_DEMO_ALLOWED_LOGIN": ""}, "NO_ALLOWED_LOGIN"),
                 ({**ENV, "MT5_DEMO_ALLOWED_LOGIN": "999"}, "WRONG_LOGIN"), ({**ENV, "BROKER_MODE": "live"}, "LIVE_MODE")]
        for env, code in cases:
            eng = MT5DemoEngine(self.c, self.ledger, self.ks, env=env)
            with self.assertRaises(GuardDenied) as cm:
                eng.open(self.dec())
            self.assertEqual(cm.exception.code, code)
        self.f.acc["trade_mode"] = ACCOUNT_TRADE_MODE_REAL
        with self.assertRaises(GuardDenied) as cm:
            self.eng.open(self.dec())
        self.assertEqual(cm.exception.code, "NOT_DEMO")
        self.f.acc["trade_mode"] = self.f.ACCOUNT_TRADE_MODE_DEMO
        self.f.acc["server"] = "SomeBroker-Live"
        with self.assertRaises(GuardDenied) as cm:
            self.eng.open(self.dec())
        self.assertEqual(cm.exception.code, "WRONG_SERVER")
        self.f.acc["server"] = "MetaQuotes-Demo"
        self.f.term["trade_allowed"] = False
        with self.assertRaises(GuardDenied):
            self.eng.open(self.dec())
        self.assertEqual(self.f.sent, [])                                 # ничего не отправлено

    def test_open_close_reconcile_and_report(self):
        r = self.eng.open(self.dec())
        self.assertEqual(r["status"], "open")
        sent = self.f.sent[0]
        self.assertEqual((sent["magic"], sent["sl"], sent["tp"]), (MAGIC, 2640.0, 2680.0))
        self.assertTrue(sent["comment"].startswith("cp:") and len(sent["comment"]) <= 31)
        self.assertEqual(sent["type_filling"], self.f.ORDER_FILLING_IOC)
        self.assertLess(r["intent"]["price"], 3000)
        self.assertEqual(self.eng.open(self.dec())["status"], "duplicate")   # повтор решения — не новая сделка
        self.assertEqual(len(self.f.sent), 1)
        self.f.syms["XAUUSD"]["bid"] = 2660.0
        self.assertEqual(self.eng.close("d1", reason="тест")["status"], "closed")
        rep = self.eng.report()
        self.assertEqual(rep["open"], [])
        self.assertEqual(len(rep["closed_trades"]), 1)
        self.assertEqual(rep["closed_trades"][0]["strategy"], "trend_v1")
        self.assertAlmostEqual(rep["fees"], -7.0)
        self.assertFalse(rep["real_money"])

    def test_lost_reply_is_reconciled_not_resent(self):
        self.f.drop_reply = True
        r = self.eng.open(self.dec("d2"))
        self.assertEqual(r["status"], "unknown")
        self.assertEqual(self.ledger.get("d2")["state"], "open")         # сверка нашла позицию по метке
        self.f.drop_reply = False
        self.assertEqual(self.eng.open(self.dec("d2"))["status"], "duplicate")
        self.assertEqual(len(self.f.sent), 1)

    def test_symbol_and_risk_checks(self):
        for kw, code in (({"volume": 0.015}, "VOLUME_STEP"), ({"volume": 500.0}, "VOLUME_RANGE"),
                         ({"sl": None}, "NO_STOP"), ({"sl": 2660.0}, "SL_SIDE"), ({"sl": 2650.20}, "SL_TOO_CLOSE"),
                         ({"volume": 10.0, "sl": 2600.0}, "RISK_PER_TRADE"),
                         ({"symbol": "NVDA", "volume": 1.0, "sl": 130.0, "tp": 150.0}, "SYMBOL_TRADING_OFF")):
            with self.assertRaises(DemoBlocked) as cm:
                self.eng.open(self.dec(f"x-{code}", **kw))
            self.assertEqual(cm.exception.code, code)
        eng = MT5DemoEngine(self.c, self.ledger, self.ks, env=dict(ENV), limits=DemoLimits(max_leverage=0.1))
        with self.assertRaises(DemoBlocked) as cm:
            eng.open(self.dec("lev"))
        self.assertEqual(cm.exception.code, "LEVERAGE")
        self.assertEqual(self.f.sent, [])

    def test_open_positions_limit_and_broker_reject(self):
        for i in range(3):
            self.assertEqual(self.eng.open(self.dec(f"p{i}", volume=0.01, sl=2649.0, tp=2655.0))["status"], "open")
        with self.assertRaises(DemoBlocked) as cm:
            self.eng.open(self.dec("p3", volume=0.01, sl=2649.0, tp=2655.0))
        self.assertEqual(cm.exception.code, "OPEN_LIMIT")
        self.eng.emergency_stop("тест", close=True)
        self.f.reject_with = self.f.TRADE_RETCODE_NO_MONEY
        self.ks.release(by="owner")
        r = self.eng.open(self.dec("p4", volume=0.01, sl=2649.0, tp=2655.0))
        self.assertEqual(r["status"], "rejected")
        self.assertEqual(r["intent"]["retcode"], self.f.TRADE_RETCODE_NO_MONEY)

    def test_emergency_stop_closes_only_own_and_blocks_new(self):
        from types import SimpleNamespace as NS
        self.f.positions.append(NS(ticket=1, symbol="EURUSD", magic=0, comment="manual", type=0, volume=1.0,
                                   price_open=1.08, price_current=1.08, sl=0, tp=0))         # ручная позиция владельца
        self.eng.open(self.dec("e1"))
        res = self.eng.emergency_stop("проверка аварийной остановки")
        self.assertEqual(res["closed"], ["closed"])
        self.assertEqual([p.ticket for p in self.f.positions], [1])        # ручная не тронута
        with self.assertRaises(DemoBlocked) as cm:
            self.eng.open(self.dec("e2"))
        self.assertEqual(cm.exception.code, "KILL_SWITCH")
        self.assertTrue(KillSwitch(Path(self.tmp.name) / "ks.json").engaged)   # переживает перезапуск
        with self.assertRaises(PermissionError):
            self.ks.release(by="mt5_demo_engine")

    def test_recover_after_restart_uses_ledger_and_broker(self):
        self.eng.open(self.dec("r1"))
        eng2 = MT5DemoEngine(self.c, self.ledger, self.ks, env=dict(ENV))   # «перезапуск»: тот же журнал
        out = eng2.recover()
        self.assertEqual(out["foreign_positions"], 0)
        self.assertEqual(eng2.open(self.dec("r1"))["status"], "duplicate")


if __name__ == "__main__":
    unittest.main()
