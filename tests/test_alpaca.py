"""Alpaca: данные (IEX) и учебное исполнение paper на подменном API — без сети и без настоящих ключей."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from brokers.alpaca.data import INSTRUMENTS, AlpacaData, IexStream, StreamError, ts_ms
from brokers.alpaca.http import AlpacaHTTP, AlpacaNotConfigured, RateLimiter, keys_from_env
from brokers.alpaca.paper import AlpacaPaperEngine, PaperBlocked, PaperDecision, PaperLedger, PaperLimits
from brokers.guards import GuardDenied
from execution.killswitch import KillSwitch
from tests.fake_alpaca import FakeAlpaca

NOW = 1796742060.0                                 # 2026-12-08T15:01:00Z
ENV = {"ALPACA_PAPER_EXECUTION": "1"}


def http(fake):
    return AlpacaHTTP("PKTEST", "SECRETTEST", transport=fake, limiter=RateLimiter(per_min=10_000))


class Data(unittest.TestCase):
    def setUp(self):
        self.f = FakeAlpaca()
        self.d = AlpacaData(http(self.f), clock=lambda: NOW)

    def test_keys_only_from_env_and_never_printed(self):
        with self.assertRaises(AlpacaNotConfigured):
            keys_from_env({})
        self.assertEqual(keys_from_env({"ALPACA_API_KEY_ID": "k", "ALPACA_API_SECRET_KEY": "s"}), ("k", "s"))
        self.assertNotIn("SECRETTEST", repr(http(self.f)))
        self.assertNotIn("SECRETTEST", repr(IexStream("PKTEST", "SECRETTEST", ["NVDA"])))

    def test_rfc3339_nanoseconds(self):
        self.assertEqual(ts_ms("2026-12-08T15:00:00.123456789Z"), 1796742000123)
        self.assertEqual(ts_ms("2026-12-08T10:00:00-05:00"), 1796742000000)

    def test_latest_quotes_iex_provenance_and_etf_marked(self):
        qs = self.d.latest_quotes(["NVDA", "SPY", "GLD"])
        nv, spy, gld = qs["NVDA"], qs["SPY"], qs["GLD"]
        self.assertEqual((nv.broker_id, nv.server, nv.nature, nv.price_nature), ("alpaca", "iex", "exchange_stock",
                                                                                  "indicative"))
        self.assertEqual(nv.listing_id, "NVDA@alpaca:iex")
        self.assertTrue(any("не консолидированный" in n for n in nv.notes))
        self.assertEqual(spy.nature, "etf")
        self.assertTrue(any("фонд, не сам индекс" in n for n in spy.notes))
        self.assertIsNone(gld.ask)                                       # ap=0 → нет заявки, не цена 0
        self.assertEqual(nv.ts_source_ms, 1796742000123)

    def test_every_data_request_is_iex_explicitly(self):
        self.d.latest_quotes(["NVDA"])
        self.d.snapshots(["NVDA"])
        self.d.bars(["NVDA"], "1h", int(NOW) - 7200, int(NOW))
        self.assertTrue(all("data.alpaca.markets" in u for m, u in self.f.calls))   # проверка feed — в подмене

    def test_bars_paging_utc_and_closed_flag(self):
        r = self.d.bars("NVDA", "1h", int(NOW) - 7200, int(NOW))
        bars = r["bars"]["NVDA"]
        self.assertEqual(len(bars), 2)                                   # две страницы склеены
        self.assertEqual(bars[0]["open_time_ms"], 1796738400000)
        self.assertTrue(bars[0]["closed"])
        self.assertFalse(bars[1]["closed"])                              # 15:00–16:00 ещё идёт
        self.assertEqual(r["feed"], "iex")
        with self.assertRaises(ValueError):
            self.d.bars("NVDA", "2h", 0, 1)

    def test_asset_spec_from_paper_host_with_borrow_status(self):
        a = self.d.asset("SPY")
        self.assertTrue(a["is_etf"])
        self.assertEqual(a["borrow_status"], "easy_to_borrow")
        self.assertEqual(self.f.calls[-1][1], "https://paper-api.alpaca.markets/v2/assets/SPY")
        reg = {r["symbol"]: r for r in self.d.registry()}
        self.assertEqual(set(reg), set(INSTRUMENTS))
        self.assertIn("error", reg["UNG"])                               # нет в подмене — честная ошибка

    def test_stream_protocol(self):
        s = IexStream("k", "s", ["nvda", "SPY"], clock=lambda: NOW)
        self.assertEqual(json.loads(s.auth_message())["action"], "auth")
        s.feed('[{"T":"success","msg":"connected"}]')
        self.assertFalse(s.authenticated)
        s.feed('[{"T":"success","msg":"authenticated"}]')
        self.assertTrue(s.authenticated)
        self.assertEqual(json.loads(s.subscribe_message())["quotes"], ["NVDA", "SPY"])
        ev = s.feed('[{"T":"q","S":"NVDA","bp":140.0,"ap":140.1,"t":"2026-12-08T15:00:00Z"},'
                    '{"T":"t","S":"SPY","p":600.01,"s":5,"t":"2026-12-08T15:00:00Z"}]')
        self.assertEqual([e["type"] for e in ev], ["quote", "trade"])
        self.assertEqual(ev[0]["quote"].server, "iex")
        with self.assertRaises(StreamError) as cm:
            s.feed('[{"T":"error","code":406,"msg":"connection limit exceeded"}]')
        self.assertTrue(cm.exception.fatal)
        with self.assertRaises(ValueError):
            IexStream("k", "s", [f"S{i}" for i in range(31)])


class Paper(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.f = FakeAlpaca()
        h = http(self.f)
        self.ks = KillSwitch(Path(self.tmp.name) / "ks.json")
        self.ledger = PaperLedger(":memory:", clock=lambda: NOW)
        self.data = AlpacaData(h, clock=lambda: NOW)
        self.eng = AlpacaPaperEngine(h, self.ledger, self.ks, data=self.data, env=dict(ENV))

    def tearDown(self):
        self.tmp.cleanup()

    def dec(self, did="a1", **kw):
        base = dict(decision_id=did, symbol="NVDA", side="buy", qty=7, sl=137.0, tp=146.0, strategy="trend_v1",
                    reason="тест: пробой", agents=("quant_researcher", "risk_manager"))
        return PaperDecision(**{**base, **kw})

    def test_live_endpoint_and_disabled_contour_blocked_before_any_request(self):
        for base, env, code in (("https://api.alpaca.markets", ENV, "LIVE_ENDPOINT"),
                                ("https://paper-api.alpaca.markets", {}, "NOT_ENABLED"),
                                ("http://paper-api.alpaca.markets", ENV, "NOT_PAPER"),
                                ("https://paper-api.alpaca.markets", {**ENV, "BROKER_MODE": "live"}, "LIVE_MODE")):
            n = len(self.f.calls)
            eng = AlpacaPaperEngine(http(self.f), self.ledger, self.ks, data=self.data, env=env, base_url=base)
            with self.assertRaises(GuardDenied) as cm:
                eng.open(self.dec())
            self.assertEqual(cm.exception.code, code)
            self.assertEqual(len(self.f.calls), n)
        self.assertFalse(any("//api.alpaca.markets" in u for _, u in self.f.calls))

    def test_open_bracket_idempotent_and_take_profit_reconciled(self):
        r = self.eng.open(self.dec())
        self.assertEqual(r["status"], "open")
        self.assertEqual(r["intent"]["entry_price"], 140.10)
        o = self.f.by_coid(self.dec().client_order_id)
        self.assertEqual(o["order_class"], "bracket")
        self.assertLessEqual(len(o["client_order_id"]), 128)
        self.assertEqual(self.eng.open(self.dec())["status"], "duplicate")
        self.assertEqual(sum(1 for m, u in self.f.calls if m == "POST"), 1)
        self.f.fill_leg(self.dec().client_order_id, "take_profit", 146.0)
        self.eng.reconcile()
        rep = self.eng.report()
        self.assertEqual(rep["closed_trades"][0]["exit_reason"], "take_profit")
        self.assertAlmostEqual(rep["closed_trades"][0]["pnl"], (146.0 - 140.10) * 7, places=2)
        self.assertEqual(rep["closed_trades"][0]["agents"], ["quant_researcher", "risk_manager"])
        self.assertEqual(rep["fees"], 0.0)
        self.assertIn("не моделирует комиссии", rep["fees_note"])
        self.assertFalse(rep["real_money"])

    def test_lost_reply_is_reconciled_not_resent(self):
        self.f.drop_reply = True
        r = self.eng.open(self.dec("a2"))
        self.assertEqual((r["status"], r["reply_lost"]), ("open", True))  # сверка нашла заявку по client_order_id
        self.f.drop_reply = False
        self.assertEqual(self.eng.open(self.dec("a2"))["status"], "duplicate")
        self.assertEqual(sum(1 for m, u in self.f.calls if m == "POST"), 1)

    def test_checks_and_risk(self):
        for kw, code in (({"side": "sell", "sl": 143.0, "tp": 135.0}, "SHORT_OFF"), ({"qty": 0}, "QTY"),
                         ({"sl": 141.0}, "SL_TP_SIDE"), ({"qty": 300, "sl": 120.0, "tp": 175.0}, "RISK_PER_TRADE"),
                         ({"qty": 100, "sl": 139.9, "tp": 160.0}, "POSITION_SIZE"),
                         ({"symbol": "MSFT"}, "SYMBOL_TRADING_OFF")):
            with self.assertRaises(PaperBlocked) as cm:
                self.eng.open(self.dec(f"x-{code}", **kw))
            self.assertEqual(cm.exception.code, code)
        self.f.reject_status = 403
        r = self.eng.open(self.dec("rej"))
        self.assertEqual(r["status"], "rejected")
        self.assertEqual(sum(1 for m, u in self.f.calls if m == "POST"), 1)

    def test_daily_loss_engages_kill_switch(self):
        self.f.acc.update(equity="97500", last_equity="100000")
        with self.assertRaises(PaperBlocked) as cm:
            self.eng.open(self.dec("dl"))
        self.assertEqual(cm.exception.code, "DAILY_LOSS")
        self.assertTrue(self.ks.engaged)
        with self.assertRaises(PaperBlocked) as cm:
            self.eng.open(self.dec("dl2"))
        self.assertEqual(cm.exception.code, "KILL_SWITCH")

    # ---- абсолютные лимиты владельца (одни и те же для всех демо-контуров) ----
    def test_owner_absolute_caps_apply_on_large_paper_equity(self):
        lim = self.eng.limits
        self.assertEqual((lim.max_position_usd, lim.max_daily_loss_usd, lim.max_open_positions, lim.max_data_age_s,
                          lim.min_rr), (1000.0, 100.0, 3, 60.0, 1.5))
        # 8 акций ≈ 1120 USD: проценты счёта 100 000 USD это допускают, абсолютный лимит 1000 USD — нет
        with self.assertRaises(PaperBlocked) as cm:
            self.eng.open(self.dec("big", qty=8))
        self.assertEqual(cm.exception.code, "POSITION_SIZE")
        self.assertEqual(sum(1 for m, u in self.f.calls if m == "POST"), 0)
        self.assertEqual(self.eng.open(self.dec("ok", qty=7))["status"], "open")

    def test_absolute_daily_loss_100_usd_engages_kill_switch(self):
        self.f.acc.update(equity="99890", last_equity="100000")           # −110 USD (0,11%) — процентный лимит далеко
        with self.assertRaises(PaperBlocked) as cm:
            self.eng.open(self.dec("dl-abs"))
        self.assertEqual(cm.exception.code, "DAILY_LOSS")
        self.assertTrue(self.ks.engaged)

    def test_risk_must_fit_remaining_daily_loss(self):
        self.f.acc.update(equity="99950", last_equity="100000")           # осталось 50 USD; риск 7×3.1 ≈ 21.7 USD — можно
        self.assertEqual(self.eng.open(self.dec("fits"))["status"], "open")
        self.f.positions.clear()
        self.f.acc.update(equity="99910", last_equity="100000")           # осталось 10 USD; риск ≈ 15 USD — нельзя
        with self.assertRaises(PaperBlocked) as cm:
            self.eng.open(self.dec("nofit", symbol="SPY", qty=3, sl=595.0, tp=612.0))
        self.assertEqual(cm.exception.code, "RISK_PER_TRADE")

    def test_min_rr_and_stale_quote_block_before_any_order(self):
        with self.assertRaises(PaperBlocked) as cm:
            self.eng.open(self.dec("rr", sl=137.0, tp=142.0))             # R:R ≈ 0,6
        self.assertEqual(cm.exception.code, "RR_TOO_LOW")
        h = http(self.f)
        late = AlpacaPaperEngine(h, PaperLedger(":memory:", clock=lambda: NOW + 600), self.ks,
                                 data=AlpacaData(h, clock=lambda: NOW + 600), env=dict(ENV))
        with self.assertRaises(PaperBlocked) as cm:
            late.open(self.dec("stale"))
        self.assertEqual(cm.exception.code, "STALE_QUOTE")
        self.assertEqual(sum(1 for m, u in self.f.calls if m == "POST"), 0)

    def test_env_can_only_tighten_caps(self):
        self.assertEqual(PaperLimits.owner({"SAFETY_MAX_POSITION_USDT": "500"}).max_position_usd, 500.0)
        self.assertEqual(PaperLimits.owner({"SAFETY_MAX_POSITION_USDT": "9999"}).max_position_usd, 1000.0)
        self.assertEqual(PaperLimits.owner({"SAFETY_MAX_DAILY_LOSS_USDT": "5000"}).max_daily_loss_usd, 100.0)
        self.assertEqual(PaperLimits.owner({"SAFETY_MAX_OPEN_POSITIONS": "10"}).max_open_positions, 3)
        self.assertEqual(PaperLimits.owner({"SAFETY_MAX_DATA_AGE_SEC": "120"}).max_data_age_s, 60.0)

    def test_foreign_position_and_symbol_busy(self):
        self.f.positions["NVDA"] = {"symbol": "NVDA", "qty": "5", "unrealized_pl": "0"}
        with self.assertRaises(PaperBlocked) as cm:
            self.eng.open(self.dec("fp"))
        self.assertEqual(cm.exception.code, "FOREIGN_POSITION")
        self.f.positions.clear()
        self.eng.open(self.dec("b1"))
        with self.assertRaises(PaperBlocked) as cm:
            self.eng.open(self.dec("b2"))
        self.assertEqual(cm.exception.code, "SYMBOL_BUSY")

    def test_close_and_emergency_stop(self):
        self.eng.open(self.dec("c1"))
        self.assertEqual(self.eng.close("c1", reason="владелец")["status"], "closed")
        it = self.ledger.get("c1")
        self.assertEqual((it["exit_reason"], it["exit_price"]), ("manual", 140.0))
        self.f.positions.clear()
        self.eng.open(self.dec("c2", symbol="SPY", qty=1, sl=595.0, tp=610.0))
        res = self.eng.emergency_stop("проверка")
        self.assertEqual(res["closed"], ["closed"])
        self.assertTrue(KillSwitch(Path(self.tmp.name) / "ks.json").engaged)
        with self.assertRaises(PermissionError):
            self.ks.release(by="alpaca_paper_engine")

    def test_recover_after_restart(self):
        self.eng.open(self.dec("r1"))
        self.f.positions["TSLA"] = {"symbol": "TSLA", "qty": "1"}       # ручная позиция владельца
        eng2 = AlpacaPaperEngine(http(self.f), self.ledger, self.ks, data=self.data, env=dict(ENV))
        out = eng2.recover()
        self.assertEqual(out["foreign_positions"], 1)
        self.assertEqual(eng2.open(self.dec("r1"))["status"], "duplicate")


if __name__ == "__main__":
    unittest.main()
