"""MT5: клиент данных и учебное исполнение на подменном терминале (без сети, без реального терминала)."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS

from brokers.guards import GuardDenied
from brokers.mt5.client import MT5Client, MT5Unavailable
from brokers.mt5.demo_engine import MAGIC, Decision, DemoBlocked, DemoLimits, Ledger, MT5DemoEngine
from brokers.normalize import ProvenanceError
from execution.killswitch import KillSwitch
from tests.fake_mt5 import ACCOUNT_TRADE_MODE_REAL, FakeMT5

ENV = {"MT5_DEMO_EXECUTION": "1", "MT5_DEMO_ALLOWED_LOGIN": "5012345"}
#: механика движка проверяется без абсолютных лимитов владельца (их отдельно проверяет OwnerCaps)
RELAXED = DemoLimits(max_position_usd=None, max_daily_loss_usd=None)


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
        f = FakeMT5(server="Unverified-Demo")                            # сервер без проверенной модели времени
        c = MT5Client(f, clock=lambda: f.now + 5000)                     # тик старше 80 минут — рынок закрыт
        c.connect()
        q = c.quote("EURUSD")
        self.assertIsNone(c.server_clock.offset_s)
        self.assertTrue(q.notes)
        with self.assertRaises(MT5Unavailable):
            c.candles("EURUSD", "1h", f.now - 7200, f.now)
        f2 = FakeMT5()                                                    # MetaQuotes-Demo: модель с переходами
        c2 = MT5Client(f2, clock=lambda: f2.now + 5000)
        c2.connect()
        self.assertEqual(c2.candles("EURUSD", "1h", f2.now - 7200, f2.now)[0]["open_time_ms"], (f2.now - 7200) * 1000)


class Engine(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.c, self.f = client()
        self.ks = KillSwitch(Path(self.tmp.name) / "ks.json")
        self.ledger = Ledger(":memory:", clock=lambda: self.f.now)
        self.eng = MT5DemoEngine(self.c, self.ledger, self.ks, env=dict(ENV), limits=RELAXED)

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
        eng = MT5DemoEngine(self.c, self.ledger, self.ks, env=dict(ENV), limits=DemoLimits(max_leverage=0.1,
                                                                                            max_position_usd=None))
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
        eng2 = MT5DemoEngine(self.c, self.ledger, self.ks, env=dict(ENV), limits=RELAXED)   # «перезапуск»
        out = eng2.recover()
        self.assertEqual(out["foreign_positions"], 0)
        self.assertEqual(eng2.open(self.dec("r1"))["status"], "duplicate")


class AccountModes(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.c, self.f = client()
        self.ks = KillSwitch(Path(self.tmp.name) / "ks.json")
        self.eng = MT5DemoEngine(self.c, Ledger(":memory:", clock=lambda: self.f.now), self.ks, env=dict(ENV),
                                 limits=RELAXED)

    def tearDown(self):
        self.tmp.cleanup()

    def test_netting_never_touches_manual_position(self):
        self.f.acc["margin_mode"] = self.f.ACCOUNT_MARGIN_MODE_RETAIL_NETTING
        self.f.positions.append(NS(ticket=1, symbol="XAUUSD", magic=0, comment="manual", type=0, volume=1.0,
                                   price_open=2600.0, price_current=2650.0, sl=0, tp=0))
        with self.assertRaises(DemoBlocked) as cm:
            self.eng.open(Decision("n1", "XAUUSD", "buy", 0.01, 2649.0, 2655.0, "s", "r"))
        self.assertEqual(cm.exception.code, "NETTING_FOREIGN_POSITION")
        self.f.positions.clear()
        self.assertEqual(self.eng.open(Decision("n2", "XAUUSD", "buy", 0.01, 2649.0, 2655.0, "s", "r"))["status"], "open")
        with self.assertRaises(DemoBlocked) as cm:
            self.eng.open(Decision("n3", "XAUUSD", "buy", 0.01, 2649.0, 2655.0, "s", "r"))
        self.assertEqual(cm.exception.code, "NETTING_SYMBOL_BUSY")
        self.assertEqual(len(self.f.sent), 1)

    def test_hedging_keeps_manual_position_separate(self):
        self.f.positions.append(NS(ticket=1, symbol="XAUUSD", magic=0, comment="manual", type=1, volume=1.0,
                                   price_open=2600.0, price_current=2650.0, sl=0, tp=0))
        self.assertEqual(self.eng.open(Decision("h1", "XAUUSD", "buy", 0.01, 2649.0, 2655.0, "s", "r"))["status"], "open")
        self.eng.emergency_stop("тест")
        self.assertEqual([p.ticket for p in self.f.positions], [1])        # ручная позиция не закрыта

    def test_partial_fill_recorded(self):
        self.f.partial_volume = 0.05
        r = self.eng.open(Decision("p1", "XAUUSD", "buy", 0.10, 2640.0, 2680.0, "s", "r"))
        self.assertEqual(r["status"], "open")
        self.assertIn("частичное", r["intent"]["error"])
        self.assertIn("partial_fill", [e["kind"] for e in self.eng.ledger.events()])
        self.assertEqual(self.f.positions[-1].volume, 0.05)                 # у брокера — исполненная часть

    def test_risk_budget_counts_open_risk_and_floating_loss(self):
        eng = MT5DemoEngine(self.c, Ledger(":memory:", clock=lambda: self.f.now), self.ks, env=dict(ENV),
                            limits=DemoLimits(max_position_usd=None))                    # дневной лимит 100 USD
        self.assertEqual(eng.open(Decision("b1", "XAUUSD", "buy", 0.10, 2645.0, 2700.0, "s", "r"))["status"], "open")
        b = eng.risk_budget()
        self.assertAlmostEqual(b["open_risk_to_stops"], (2650.25 - 2645.0) / 0.01 * 0.1, places=2)   # 52.5
        self.f.positions[-1].profit = -30.0                                                       # плавающий убыток
        with self.assertRaises(DemoBlocked) as cm:          # 100 − 30 − 52.5 = 17.5 < 52.5
            eng.open(Decision("b2", "XAUUSD", "buy", 0.10, 2645.0, 2700.0, "s", "r"))
        self.assertEqual(cm.exception.code, "RISK_BUDGET")


class OwnerCaps(unittest.TestCase):
    """Лимиты владельца (SAFETY_*) — потолок и для демо: окружение может только ужесточить."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.c, self.f = client()
        self.ks = KillSwitch(Path(self.tmp.name) / "ks.json")

    def tearDown(self):
        self.tmp.cleanup()

    def eng(self, env=None, clock_shift=0.0):
        led = Ledger(":memory:", clock=lambda: self.f.now + clock_shift)
        return MT5DemoEngine(self.c, led, self.ks, env={**ENV, **(env or {})})

    def test_defaults_equal_owner_values_and_env_only_tightens(self):
        L = DemoLimits.owner({})
        self.assertEqual((L.max_daily_loss_usd, L.max_position_usd, L.max_open_positions, L.max_data_age_s),
                         (100.0, 1000.0, 3, 60.0))
        L = DemoLimits.owner({"SAFETY_MAX_POSITION_USDT": "5000", "SAFETY_MAX_DAILY_LOSS_USDT": "50",
                              "SAFETY_MAX_OPEN_POSITIONS": "10", "SAFETY_MAX_DATA_AGE_SEC": "x"})
        self.assertEqual((L.max_position_usd, L.max_daily_loss_usd, L.max_open_positions, L.max_data_age_s),
                         (1000.0, 50.0, 3, 60.0))

    def test_position_notional_risk_rr_and_stale_quote_blocked(self):
        e = self.eng()
        cases = ((dict(symbol="EURUSD", volume=0.01, sl=1.0790, tp=1.0830), "POSITION_SIZE"),      # 1080 > 1000
                 (dict(symbol="XAUUSD", volume=0.01, sl=2649.0, tp=2651.0), "POSITION_SIZE"))
        for i, (kw, code) in enumerate(cases):
            with self.assertRaises(DemoBlocked) as cm:
                e.open(Decision(f"c{i}", side="buy", strategy="s", reason="r", **kw))
            self.assertEqual(cm.exception.code, code)
        relaxed_pos = MT5DemoEngine(self.c, Ledger(":memory:", clock=lambda: self.f.now), self.ks, env=dict(ENV),
                                    limits=DemoLimits(max_position_usd=None))
        with self.assertRaises(DemoBlocked) as cm:          # убыток до стопа 102.5 > 100
            relaxed_pos.open(Decision("c3", "XAUUSD", "buy", 0.10, 2640.0, 2700.0, "s", "r"))
        self.assertEqual(cm.exception.code, "RISK_PER_TRADE")
        with self.assertRaises(DemoBlocked) as cm:          # R:R 0.5 < 1.5
            relaxed_pos.open(Decision("c4", "XAUUSD", "buy", 0.01, 2649.0, 2650.8, "s", "r"))
        self.assertEqual(cm.exception.code, "MIN_RR")
        self.f.tick_shift = 120
        with self.assertRaises(DemoBlocked) as cm:          # котировка старше 60 с
            relaxed_pos.open(Decision("c5", "XAUUSD", "buy", 0.01, 2649.0, 2655.0, "s", "r"))
        self.assertEqual(cm.exception.code, "STALE_DATA")
        self.f.tick_shift = -30                             # метка из будущего и тик не меняется — не «свежая»
        with self.assertRaises(DemoBlocked) as cm:
            relaxed_pos.open(Decision("c6", "XAUUSD", "buy", 0.01, 2649.0, 2655.0, "s", "r"))
        self.assertEqual(cm.exception.code, "STALE_DATA")
        self.assertIn("future_stamp_no_update", str(cm.exception))
        self.assertEqual(self.f.sent, [])

    def test_delayed_feed_group_never_executes(self):
        self.f.syms["NVDA"].update(path="Nasdaq\\Stock\\NVDA", trade_mode=self.f.SYMBOL_TRADE_MODE_FULL)
        q = self.c.quote("NVDA")
        self.assertEqual(q.feed, "delayed")
        e = MT5DemoEngine(self.c, Ledger(":memory:", clock=lambda: self.f.now), self.ks, env=dict(ENV), limits=RELAXED)
        with self.assertRaises(DemoBlocked) as cm:
            e.open(Decision("n1", "NVDA", "buy", 1.0, 130.0, 160.0, "s", "r"))
        self.assertEqual(cm.exception.code, "DELAYED_FEED")

    def test_empty_index_tick_is_unavailable_not_crash(self):
        self.f.syms["US500"] = {**self.f.syms["EURUSD"], "name": "US500", "path": "Indexes\\US500",
                                "trade_mode": self.f.SYMBOL_TRADE_MODE_DISABLED, "bid": 0.0, "ask": 0.0}
        orig = self.f.symbol_info_tick
        self.f.symbol_info_tick = lambda s: (NS(time=0, bid=0.0, ask=0.0, last=0.0, time_msc=0) if s == "US500"
                                             else orig(s))
        with self.assertRaises(MT5Unavailable):
            self.c.quote("US500")
        cat = {s["name"]: s for s in self.c.catalog()}
        self.assertFalse(cat["US500"]["tradable"])
        self.assertEqual(cat["US500"]["trade_mode_label"], "disabled")

    def test_etf_nature_and_clock_from_realtime_reference(self):
        self.f.syms["GLD"] = {**self.f.syms["NVDA"], "name": "GLD", "path": "Nasdaq\\ETF\\GLD"}
        cat = {s["name"]: s for s in self.c.catalog()}
        self.assertEqual(cat["GLD"]["nature"], "etf")
        self.assertEqual((cat["GLD"]["feed"], cat["EURUSD"]["feed"]), ("delayed", "realtime"))
        self.assertEqual(self.c.server_clock.offset_s, 7200)            # откалибровано при подключении по форексу


if __name__ == "__main__":
    unittest.main()
