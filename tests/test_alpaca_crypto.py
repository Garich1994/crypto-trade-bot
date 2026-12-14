"""Вторая площадка терминала: Alpaca Paper (крипто). Только поддельный транспорт — сеть и настоящий счёт не нужны.

Проверяется: свечи (страницы, только закрытые), стакан, готовность исполнения (paper-ключ, выключатель, live
запрещён), заявки (намерение до отправки, идемпотентность, неизвестный исход → сверка без повтора), закрытие
удерживаемого количества, комиссия по тарифу или начисленная счётом, лимиты и правила демоторговли, стоп/цель/срок,
маршрутизация API по площадке, Source Policy и тариф.
"""
from __future__ import annotations

import calendar
import json
import os
import re
import shutil
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from tests.helpers import fresh_env  # noqa: F401

from brokers.alpaca import crypto as AC
from brokers.alpaca.http import AlpacaHTTP, AlpacaNetworkError
from brokers.guards import GuardDenied
from market_data import source_policy as SP
from signal_desk import alpaca_venue as AV
from signal_desk import scanner as SC
from signal_desk.store import Journal
from tests.test_signal_desk import NOW, OWNER, run, up_rows
from tests.test_terminal import ana, scen

KEYS = {"ALPACA_API_KEY_ID": "PKTESTKEY000", "ALPACA_API_SECRET_KEY": "secret-test"}
HOUR = 3_600_000


def iso(ms: int) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ms / 1000))


class FakeAlpaca:
    """Поддельные data.alpaca.markets и paper-api.alpaca.markets."""

    def __init__(self, clock_ms=lambda: NOW):
        self.clock_ms = clock_ms
        self.calls: list[tuple] = []
        self.orders: dict[str, dict] = {}
        self.positions: dict[str, float] = {}
        self.prices = {"BTC/USD": (99.9, 100.0)}
        self.fill = "filled"                    # filled | new | canceled
        self.post_error: Exception | None = None
        self.post_status = 200
        self.cfee: list[dict] = []
        self.bars: dict = {}                    # (символ, тф) → [[ms, o, h, l, c, v]]
        self.page = 2                           # свечей в странице (проверка next_page_token)
        self.fee_in_asset = 0.0                 # paper-счёт удерживает комиссию покупки монетой
        self.book_t = NOW - 5_000

    def __call__(self, method, url, *, headers, params=None, body=None, timeout=15.0):
        self.calls.append((method, url, dict(params or {}), body))
        assert not url.startswith("https://api.alpaca.markets"), "адрес реальной торговли"
        if url.startswith(AC.DATA_BASE):
            return self.data(url[len(AC.DATA_BASE):], params or {})
        assert url.startswith(AC.PAPER_BASE), url
        assert headers.get("APCA-API-KEY-ID", "").startswith("PK")
        path = url[len(AC.PAPER_BASE):]
        if path == "/v2/account":
            return 200, {"status": "ACTIVE", "crypto_status": "ACTIVE", "trading_blocked": False, "cash": "100000",
                         "equity": "100000"}
        if path == "/v2/orders" and method == "POST":
            if self.post_error:
                raise self.post_error
            if self.post_status != 200:
                return self.post_status, {"message": "insufficient balance"}
            return 200, self.new_order(body)
        if path == "/v2/orders:by_client_order_id":
            o = next((o for o in self.orders.values() if o["client_order_id"] == params["client_order_id"]), None)
            return (200, o) if o else (404, {"message": "order not found"})
        if path.startswith("/v2/orders/"):
            return 200, self.orders[path.split("/")[-1]]
        if path.startswith("/v2/positions/"):
            sym = path.split("/")[-1]
            q = self.positions.get(sym)
            return (200, {"symbol": sym, "qty": str(q), "qty_available": str(q)}) if q else (404, {"message": "no position"})
        if path == "/v2/account/activities/CFEE":
            return 200, self.cfee
        raise AssertionError(path)

    def new_order(self, body, oid=None):
        oid = oid or f"o{len(self.orders) + 1}"
        bid, ask = self.prices[body["symbol"]]
        o = {"id": oid, "client_order_id": body["client_order_id"], "symbol": body["symbol"], "side": body["side"],
             "status": "new", "filled_qty": "0", "filled_avg_price": None}
        if self.fill == "filled":
            px = ask if body["side"] == "buy" else bid
            qty = float(body["notional"]) / px if body.get("notional") else float(body["qty"])
            o.update(status="filled", filled_qty=str(qty), filled_avg_price=str(px))
            key = body["symbol"].replace("/", "")
            got = qty * (1 - self.fee_in_asset) if body["side"] == "buy" else -qty
            self.positions[key] = self.positions.get(key, 0.0) + got
        elif self.fill == "canceled":
            o["status"] = "canceled"
        self.orders[oid] = o
        return o

    def data(self, path, params):
        if path == "/latest/orderbooks":
            out = {}
            for s in params["symbols"].split(","):
                if s in self.prices:
                    b, a = self.prices[s]
                    out[s] = {"t": iso(self.book_t), "b": [{"p": b, "s": 1}], "a": [{"p": a, "s": 1}]}
            return 200, {"orderbooks": out}
        if path == "/bars":
            tf = {v[0]: k for k, v in AC.TF.items()}[params["timeframe"]]
            start = calendar.timegm(time.strptime(params["start"], "%Y-%m-%dT%H:%M:%SZ")) * 1000
            off = int(params.get("page_token") or 0)
            res, nxt = {}, None
            for s in params["symbols"].split(","):
                rows = [r for r in self.bars.get((s, tf), []) if r[0] >= start]
                chunk = rows[off:off + self.page]
                if len(rows) > off + self.page:
                    nxt = str(off + self.page)
                res[s] = [{"t": iso(r[0]), "o": r[1], "h": r[2], "l": r[3], "c": r[4], "v": r[5]} for r in chunk]
            return 200, {"bars": res, "next_page_token": nxt}
        raise AssertionError(path)


class Env(unittest.TestCase):
    def setUp(self):
        fresh_env()
        self.tmp = Path(tempfile.mkdtemp())
        self._env = mock.patch.dict(os.environ, {"OWNER_TELEGRAM_IDS": str(OWNER), "SIGNAL_DESK_AUTO_EXEC": "1",
                                                 "PRIVATE_PAPER_DB_PATH": str(self.tmp / "pp.db"), **KEYS})
        self._env.start()
        self.journal = Journal(self.tmp / "sd.db")
        self.fake = FakeAlpaca()
        self.now = NOW

    def tearDown(self):
        self.journal.close()
        self._env.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def paper(self, env=None):
        http = AlpacaHTTP(KEYS["ALPACA_API_KEY_ID"], KEYS["ALPACA_API_SECRET_KEY"], transport=self.fake)
        return AC.CryptoPaper(http, self.journal, fee_taker=0.0025, env=env if env is not None else dict(KEYS),
                              clock=lambda: self.now / 1000, sleep=lambda s: None, key=KEYS["ALPACA_API_KEY_ID"])

    def open(self, pp, pid="ap_1", usd=200.0, **kw):
        with SP.owner_scope(OWNER):
            return pp.open(position_id=pid, symbol="BTC/USD", usd=usd, stop=95.0, take=110.0, strategy="manual",
                           version="owner", **kw)


class DataTests(Env):
    def test_bars_pages_closed_only_and_policy(self):
        step = HOUR
        b = (NOW // step) * step
        rows = [[b - k * step, 1, 2, 0.5, 1.5, 10] for k in range(5, 0, -1)] + [[b, 1, 2, 0.5, 1.5, 3]]   # последняя не закрыта
        rows.append([b - 5 * step + 1234, 1, 2, 0.5, 1.5, 1])                                          # вне сетки
        self.fake.bars[("BTC/USD", "1h")] = sorted(rows)
        d = AC.CryptoData(AC.PublicCaller(transport=self.fake), clock=lambda: NOW / 1000)
        with self.assertRaises(SP.PolicyDenied):
            d.bars(["BTC/USD"], "1h", b - 10 * step)                      # только личный режим владельца
        with SP.owner_scope(OWNER):
            got = d.bars(["BTC/USD"], "1h", b - 10 * step)["BTC/USD"]
        self.assertEqual([r[0] for r in got], [b - k * step for k in range(5, 0, -1)])
        pages = [c for c in self.fake.calls if c[1].endswith("/bars")]
        self.assertGreater(len(pages), 1)                                 # страницы разобраны
        self.assertTrue(all("APCA-API-KEY-ID" not in str(c) for c in self.fake.calls))

    def test_orderbook_spread_and_empty_book(self):
        self.fake.prices["ETH/USD"] = (0, 0)
        d = AC.CryptoData(AC.PublicCaller(transport=self.fake))
        with SP.owner_scope(OWNER):
            ob = d.orderbooks(["BTC/USD", "ETH/USD"])
        self.assertEqual(set(ob), {"BTC/USD"})
        self.assertAlmostEqual(ob["BTC/USD"]["spread_bps"], (100.0 - 99.9) / 99.95 * 1e4, places=1)

    def test_bar_store_backfills_progressively_then_syncs(self):
        st = AV.BarStore()
        rows = up_rows()
        for s in AV.SYMBOLS[:5]:
            for tf in ("1h", "4h", "1d"):
                self.fake.bars[(s, tf)] = rows[tf]
        self.fake.page = 10_000
        d = AC.CryptoData(AC.PublicCaller(transport=self.fake), clock=lambda: NOW / 1000)
        with SP.owner_scope(OWNER):
            out = st.refresh(d, NOW, backfill=2, symbols=AV.SYMBOLS[:5])
            self.assertEqual(out["backfilled"], ["BTC/USD", "ETH/USD"])
            self.assertEqual(st.ready(), ["BTC/USD", "ETH/USD"])
            self.assertTrue(st.rows("BTC/USD", "1d"))
            self.fake.calls.clear()
            st.refresh(d, NOW + 2 * HOUR, backfill=0, symbols=AV.SYMBOLS[:5])
        h = [c for c in self.fake.calls if c[2].get("timeframe") == "1Hour"]
        self.assertEqual(len(h), 1)                                         # догрузка — один запрос на все монеты
        self.assertEqual(h[0][2]["symbols"], "BTC/USD,ETH/USD")


class ExecTests(Env):
    def test_status_requires_paper_key_and_respects_lock(self):
        self.assertFalse(AC.status({})["configured"])
        self.assertIn("не настроено", AC.status({})["text"])
        self.assertTrue(AC.status(KEYS)["configured"])
        self.assertIn("NOT_PAPER_KEY", AC.status({**KEYS, "ALPACA_API_KEY_ID": "AKLIVE"})["text"])
        self.assertTrue(AC.status({**KEYS, "ALPACA_CRYPTO_DEMO": "0"})["locked"])
        self.assertFalse(AC.status({**KEYS, "BROKER_MODE": "live"})["configured"])
        with self.assertRaises(GuardDenied):
            AC.check_paper_key("AKXXXX")
        self.assertNotIn("PKTESTKEY", repr(self.paper()))

    def test_open_records_intent_first_and_computes_fee(self):
        pp = self.paper()
        seen = {}
        orig = self.fake.new_order

        def spy(body, oid=None):
            seen["row"] = self.journal.apos_get("ap_1")                    # намерение записано ДО отправки
            return orig(body, oid)
        self.fake.new_order = spy
        r = self.open(pp)
        self.assertEqual(seen["row"]["status"], "pending")
        self.assertEqual(r["status"], "open")
        post = [c for c in self.fake.calls if c[0] == "POST"][0][3]
        self.assertEqual((post["side"], post["type"], post["time_in_force"], post["notional"]), ("buy", "market", "gtc", "200.00"))
        self.assertEqual(post["client_order_id"], AC.coid("ap_1"))
        p = self.journal.apos_get("ap_1")
        self.assertAlmostEqual(p["qty"], 2.0)
        self.assertAlmostEqual(p["entry_fee"], 200.0 * 0.0025)
        self.assertEqual(p["fee_source"], "тариф")
        with self.assertRaises(AC.ExecBlocked):
            self.open(pp)                                                   # тот же id — вторая заявка не уходит
        self.assertEqual(len([c for c in self.fake.calls if c[0] == "POST"]), 1)

    def test_fee_withheld_in_coin_is_measured(self):
        self.fake.fee_in_asset = 0.0025                                     # как на paper-счёте 2026-12-11
        self.open(self.paper())
        p = self.journal.apos_get("ap_1")
        self.assertEqual(p["fee_source"], "удержано монетой")
        self.assertAlmostEqual(p["entry_fee"], 2.0 * 0.0025 * 100.0, places=6)
        self.assertAlmostEqual(p["qty"], 2.0 * 0.9975)                        # закрывается полученное количество

    def test_fee_charged_by_account_is_used(self):
        self.fake.cfee = [{"order_id": "o1", "qty": "-0.005", "price": "100", "net_amount": "0"}]
        self.open(self.paper())
        p = self.journal.apos_get("ap_1")
        self.assertEqual(p["fee_source"], "alpaca")
        self.assertAlmostEqual(p["entry_fee"], 0.5)

    def test_unknown_submission_is_reconciled_not_resent(self):
        pp = self.paper()
        self.fake.post_error = AlpacaNetworkError("Timeout")
        self.assertEqual(self.open(pp)["status"], "unknown")
        self.fake.post_error = None
        with SP.owner_scope(OWNER):
            self.assertEqual(pp.reconcile()["reconciled"], [])               # у брокера нет — ждём, не повторяем
            self.now += 200_000
            self.assertEqual(pp.reconcile()["reconciled"], [("ap_1", "rejected")])
        self.assertEqual(len([c for c in self.fake.calls if c[0] == "POST"]), 1)
        # заявка всё же дошла до брокера — сверка находит её по client_order_id
        self.fake.post_error = AlpacaNetworkError("Timeout")
        self.open(pp, pid="ap_2")
        self.fake.new_order({"symbol": "BTC/USD", "side": "buy", "notional": "200", "client_order_id": AC.coid("ap_2")})
        with SP.owner_scope(OWNER):
            self.assertIn(("ap_2", "open"), pp.reconcile()["reconciled"])

    def test_rejected_and_unfilled_orders(self):
        pp = self.paper()
        self.fake.post_status = 403
        with self.assertRaises(AC.ExecBlocked):
            self.open(pp)
        self.assertEqual(self.journal.apos_get("ap_1")["status"], "rejected")
        self.fake.post_status, self.fake.fill = 200, "canceled"
        self.assertEqual(self.open(pp, pid="ap_2")["status"], "rejected")

    def test_close_sells_held_quantity_and_books_net(self):
        pp = self.paper()
        self.open(pp)
        self.fake.prices["BTC/USD"] = (104.0, 104.1)
        self.fake.positions["BTCUSD"] = 1.5                                   # на счёте меньше, чем куплено
        with SP.owner_scope(OWNER):
            r = pp.close("ap_1", "цель")
        self.assertEqual(r["status"], "closed")
        sell = [c for c in self.fake.calls if c[0] == "POST"][-1][3]
        self.assertEqual((sell["side"], float(sell["qty"])), ("sell", 1.5))
        self.assertEqual(sell["client_order_id"], AC.coid("ap_1") + "-x")
        p = self.journal.apos_get("ap_1")
        self.assertAlmostEqual(p["gross_usd"], 1.5 * 4.0)
        self.assertAlmostEqual(p["net_usd"], 6.0 - 0.5 * 0.75 - 1.5 * 104.0 * 0.0025, places=6)
        with SP.owner_scope(OWNER), self.assertRaises(AC.ExecBlocked):
            pp.close("ap_1", "повтор")

    def test_close_network_unknown_then_reconcile(self):
        pp = self.paper()
        self.open(pp)
        self.fake.post_error = AlpacaNetworkError("Timeout")
        with SP.owner_scope(OWNER):
            self.assertEqual(pp.close("ap_1", "стоп")["status"], "closing_unknown")
            self.fake.post_error = None
            self.fake.new_order({"symbol": "BTC/USD", "side": "sell", "qty": "2", "client_order_id": AC.coid("ap_1") + "-x"})
            self.assertIn(("ap_1", "closed"), pp.reconcile()["reconciled"])

    def test_disabled_by_env(self):
        pp = self.paper(env={**KEYS, "ALPACA_CRYPTO_DEMO": "0"})
        with self.assertRaises(GuardDenied):
            self.open(pp)
        self.assertEqual(self.fake.calls, [])


class VenueTests(Env):
    def term(self, **kw):
        d = AC.CryptoData(AC.PublicCaller(transport=self.fake), clock=lambda: self.now / 1000)
        t = AV.AlpacaTerminal(OWNER, journal=self.journal, data=d, executor_=self.paper(), store=AV.BarStore(),
                              clock=lambda: self.now / 1000, **kw)
        with SP.owner_scope(OWNER):
            t._books = d.orderbooks(["BTC/USD"])
        return t

    def test_symbols_and_settings(self):
        self.assertEqual(len(AV.COINS), 32)
        self.assertNotIn("USDT", AV.COINS)
        self.assertNotIn("PAXG", AV.COINS)
        self.assertEqual(AV.symbol("btc"), "BTC/USD")
        self.assertEqual(AV.symbol("BTCUSD"), "BTC/USD")
        with self.assertRaises(ValueError):
            AV.symbol("ZEC")                                                # нет на Alpaca
        st = SC.settings(self.journal)
        self.assertEqual(st["alpaca_coins"], list(AV.COINS))
        st = SC.set_settings(self.journal, {"alpaca_coins": ["ETH", "BTC"]}, "t")
        self.assertEqual(st["alpaca_coins"], ["BTC", "ETH"])
        with self.assertRaises(ValueError):
            SC.set_settings(self.journal, {"alpaca_coins": ["ZEC"]}, "t")

    def test_rule_opens_real_paper_order_once(self):
        t = self.term()
        st = SC.settings(self.journal)
        r = run(t.execute_setup("BTC/USD", "4h", scen(), ana(), 1e6, st))
        self.assertEqual(r["status"], "opened", r)
        self.assertIn("Alpaca Paper", r["text"])
        p = self.journal.apos_list(AV.ACTIVE)[0]
        self.assertEqual((p["symbol"], p["strategy"], p["version"], p["usd"]), ("BTC/USD", "trend_pullback", "v1-4h", 1000.0))
        self.assertEqual(self.journal.demo_trades("opened", venue="alpaca")[0]["position_id"], p["position_id"])
        self.assertEqual(self.journal.demo_trades(venue="gemini"), [])
        again = run(t.execute_setup("BTC/USD", "4h", scen(), ana(), 1e6, st))
        self.assertEqual(again["status"], "skipped")

    def test_gates_limits_and_quotes(self):
        st = SC.settings(self.journal)
        t = self.term()
        self.assertIn("комиссию Alpaca", run(t.execute_setup("BTC/USD", "4h", scen(status="BLOCKED BY COSTS"), ana(), 1e6, st))["text"])
        self.assertIn("тонкий рынок", run(t.execute_setup("BTC/USD", "4h", scen(), ana(), 1000.0, st))["text"])
        self.assertIn("только анализ", run(t.execute_setup("BTC/USD", "1h", scen(), ana(), 1e6, st))["text"])   # 1H — не исполняется
        far = run(t.execute_setup("BTC/USD", "4h", scen(entry=90.0, stop=87.0, take=100.0), ana(), 1e6, st))
        self.assertEqual(far["status"], "cancelled")                        # цена ушла выше точки входа — не догонять
        self.fake.book_t = NOW - 10 * 60_000
        stale = self.term()
        self.assertIn("устарела", run(stale.execute_setup("BTC/USD", "4h", scen(entry=100.0), ana(), 1e6, st))["text"])
        none = AV.AlpacaTerminal(OWNER, journal=self.journal, store=AV.BarStore(), clock=lambda: NOW / 1000,
                                 env={"OWNER_TELEGRAM_IDS": str(OWNER)})
        self.assertIn("не настроено", run(none.execute_setup("BTC/USD", "4h", scen(), ana(), 1e6, st))["text"])
        self.assertEqual([c for c in self.fake.calls if c[0] == "POST"], [])

    def test_limits_max_open_and_daily_loss(self):
        st = SC.set_settings(self.journal, {"max_open": 1, "daily_loss": 10}, "t")
        t = self.term()
        self.open(self.paper())
        self.assertIn("лимит открытых", t.limits_reason(st, 100.0))
        self.journal.apos_update("ap_1", status="closed", net_usd=-12.0, gross_usd=-11.0, closed_at_ms=NOW)
        self.assertIn("дневной убыток", t.limits_reason(st, 100.0))

    def test_stop_take_and_deadline_exits(self):
        t = self.term()
        st = SC.settings(self.journal)
        run(t.execute_setup("BTC/USD", "4h", scen(), ana(), 1e6, st))
        self.fake.prices["BTC/USD"] = (98.0, 98.1)                             # выше стопа 97 — держим
        self.assertEqual(run(t.time_exits())["closed"], [])
        self.fake.prices["BTC/USD"] = (96.9, 97.0)
        out = run(t.time_exits())
        self.assertEqual(out["closed"][0][1], "closed")
        p = self.journal.apos_list(("closed",))[0]
        self.assertIn("стоп", p["exit_reason"])
        self.assertEqual(self.journal.demo_trades(venue="alpaca")[0]["status"], "closed")
        self.fake.prices["BTC/USD"] = (98.0, 98.1)
        self.open(t.executor(), pid="ap_d", deadline_ms=NOW - 1)              # срок вышел — выход по рынку
        out = run(t.time_exits())
        self.assertEqual(out["closed"], [("ap_d", "closed")])
        self.assertIn("срок", self.journal.apos_get("ap_d")["exit_reason"])
        self.fake.prices["BTC/USD"] = (111.0, 111.1)
        self.open(t.executor(), pid="ap_t")                                  # цель 110 по bid
        self.assertEqual(run(t.time_exits())["closed"], [("ap_t", "closed")])
        self.assertIn("цель", self.journal.apos_get("ap_t")["exit_reason"])

    def test_scan_records_setups_with_venue(self):
        rows = up_rows()
        for tf in ("1h", "4h", "1d"):
            self.fake.bars[("BTC/USD", tf)] = rows[tf]
        self.fake.page = 10_000
        t = self.term()
        with mock.patch.object(AV, "SYMBOLS", ("BTC/USD",)):
            out = run(t.scan(max_coins=1))
        self.assertEqual(out["venue"], "alpaca")
        self.assertIn("BTC/USD", out["coins"], out)
        c = self.journal.coins()["BTC/USD"]
        self.assertEqual((c["venue"], c["base"]), ("alpaca", "BTC"))
        ss = self.journal.setups(100, symbol="BTC/USD")
        self.assertTrue(all(s["venue"] == "alpaca" for s in ss))
        rt = c["tfs"]["4h"]["costs_round_trip_pct"]
        self.assertIsNotNone(rt)
        self.assertLess(rt, 1.0)                                            # комиссия Alpaca 0,25%, не Gemini 1,20%


class PolicyFeeTests(unittest.TestCase):
    @mock.patch.dict(os.environ, {"OWNER_TELEGRAM_IDS": str(OWNER)})
    def test_source_policy_private_only(self):
        p = SP.get("alpaca_crypto")
        self.assertTrue(p.private_only)
        self.assertEqual(p.status, "approved")
        self.assertFalse(SP.allowed("alpaca_crypto", "collect", "spot"))         # вне личного режима — нет
        with SP.owner_scope(OWNER):
            self.assertTrue(SP.allowed("alpaca_crypto", "collect", "spot", host=AC.DATA_BASE))
            self.assertFalse(SP.allowed("alpaca_crypto", "display", "spot"))
            self.assertFalse(SP.allowed("alpaca_crypto", "collect", "spot", host="https://api.alpaca.markets"))

    def test_fee_schedule(self):
        from economics.fees import ALPACA_CRYPTO, schedule
        s = schedule("alpaca_crypto")
        self.assertTrue(s.verified)
        self.assertEqual((s.base.maker, s.base.taker), (0.0015, 0.0025))
        self.assertEqual(len(ALPACA_CRYPTO.tiers), 1)                          # высшие уровни не проверены
        self.assertEqual(AV.fee_taker(), 0.0025)

    def test_texts_without_banned_words(self):
        root = Path(__file__).resolve().parents[1]
        for f in ("brokers/alpaca/crypto.py", "signal_desk/alpaca_venue.py", "miniapp/platform/js/venue.js"):
            text = (root / f).read_text(encoding="utf-8").lower()
            for w in ("покупай", "продавай", "входи", "сигнал"):
                self.assertNotIn(w, text, (f, w))


class MigrationTests(unittest.TestCase):
    def test_old_journal_gets_venue_column(self):
        import sqlite3
        tmp = Path(tempfile.mkdtemp())
        try:
            con = sqlite3.connect(tmp / "sd.db")
            con.execute("CREATE TABLE setups (setup_id TEXT PRIMARY KEY, strategy TEXT NOT NULL, version TEXT NOT NULL, "
                        "symbol TEXT NOT NULL, tf TEXT NOT NULL, bar_close_ms INTEGER NOT NULL, direction TEXT NOT NULL, "
                        "status TEXT NOT NULL, entry REAL NOT NULL, stop REAL NOT NULL, take REAL NOT NULL, rr REAL, "
                        "rr_net REAL, cost_side REAL NOT NULL, created_at_ms INTEGER NOT NULL, mode TEXT NOT NULL "
                        "DEFAULT 'live_forward', outcome TEXT NOT NULL DEFAULT 'pending', fill_entry REAL, exit REAL, "
                        "exit_ms INTEGER, bars INTEGER, r_gross REAL, r_net REAL, outcome_at_ms INTEGER)")
            con.execute("INSERT INTO setups (setup_id, strategy, version, symbol, tf, bar_close_ms, direction, status, "
                        "entry, stop, take, cost_side, created_at_ms) VALUES ('x','s','v1','BTCUSD','4h',1,'long',"
                        "'LONG SETUP',1,0.9,1.2,0.01,1)")
            con.commit()
            con.close()
            j = Journal(tmp / "sd.db")
            self.assertEqual(j.setups(10)[0]["venue"], "gemini")              # старые записи — площадка Gemini
            self.assertEqual(len(j.setup_stats_tf(venue="alpaca")), 0)
            j.close()
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class AlpacaHttp(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from tests import test_corp_api as tca
        self.dir = tempfile.mkdtemp()
        self.env = {"CORP_API_ENABLED": "1", "SIGNAL_DESK_DB_PATH": os.path.join(self.dir, "sd.db"),
                    "SIGNAL_DESK_AUTO_EXEC": "", "PRIVATE_PAPER_DB_PATH": os.path.join(self.dir, "pp.db"),
                    "ALPACA_API_KEY_ID": "", "ALPACA_API_SECRET_KEY": ""}
        os.environ.update(self.env)
        self.fake = FakeAlpaca(clock_ms=lambda: int(time.time() * 1000))
        self.fake.page = 10_000
        bar = int(time.time() * 1000)
        rows = up_rows(bar=bar)
        for tf in ("1h", "4h", "1d"):
            self.fake.bars[("BTC/USD", tf)] = rows[tf]
        self.fake.book_t = int(time.time() * 1000)
        self._p = mock.patch("signal_desk.terminal_api._alpaca_data",
                             lambda: AC.CryptoData(AC.PublicCaller(transport=self.fake)))
        self._p.start()
        AV.STORE.reset()
        self.base = type("B", (tca.CorpApiBase,), {"runTest": lambda s: None})()
        self.base.extra_env = {"CORP_API_ENABLED": "1", "RATE_LIMIT_SCALE": "50"}
        await self.base.asyncSetUp()
        self.client = self.base.client

    async def asyncTearDown(self):
        await self.base.asyncTearDown()
        self._p.stop()
        for k in self.env:
            os.environ.pop(k, None)
        AV.STORE.reset()
        shutil.rmtree(self.dir, ignore_errors=True)

    async def test_venue_routing(self):
        from tests.test_http import OWNER as HO, bearer
        to = await self.base.login(HO)
        for g in ("/api/owner/terminal/overview?venue=alpaca", "/api/owner/terminal/agents?venue=alpaca",
                  "/api/owner/terminal/demo?venue=alpaca", "/api/owner/terminal/settings"):
            r = await self.client.get(g, headers=bearer(to))
            self.assertEqual(r.status, 200, (g, await r.text()))
        ov = await (await self.client.get("/api/owner/terminal/overview?venue=alpaca", headers=bearer(to))).json()
        self.assertEqual((ov["venue"], ov["total"]), ("alpaca", 32))
        self.assertFalse(ov["venues"]["alpaca"]["configured"])                  # ключей нет — честно «не настроено»
        self.assertIn("не настроено", ov["venues"]["alpaca"]["text"])
        r = await self.client.get("/api/owner/terminal/overview?venue=binance", headers=bearer(to))
        self.assertEqual(r.status, 400)
        c = await self.client.get("/api/owner/terminal/chart?symbol=BTC&tf=4h&venue=alpaca", headers=bearer(to))
        self.assertEqual(c.status, 200, await c.text())
        c = await c.json()
        self.assertEqual((c["symbol"], c["venue"]), ("BTC/USD", "alpaca"))
        self.assertTrue(c["rows"])
        self.assertTrue(c["ta"]["ok"])
        self.assertIn("Alpaca", c["source"])
        self.assertEqual(c["tfs"], ["5m", "15m", "1h", "4h", "1d"])           # 5M/15M — просмотр основных монет
        step = 900_000
        last = int(time.time() * 1000) // step * step - step
        self.fake.bars[("BTC/USD", "15m")] = [[last - i * step, 100.0, 101.0, 99.0, 100.5, 3.0] for i in range(399, -1, -1)]
        r = await self.client.get("/api/owner/terminal/chart?symbol=BTC&tf=15m&venue=alpaca", headers=bearer(to))
        self.assertEqual(r.status, 200, await r.text())
        c15 = await r.json()
        self.assertEqual(c15["tf"], "15m")
        self.assertTrue(c15["rows"])
        self.assertIn("только просмотр", c15["source"])
        for bad in ("symbol=LINK&tf=15m", "symbol=BTC&tf=1m"):
            r = await self.client.get(f"/api/owner/terminal/chart?{bad}&venue=alpaca", headers=bearer(to))
            self.assertEqual(r.status, 400, bad)
        r = await self.client.post("/api/owner/terminal/open", json={"symbol": "BTC", "usd": 100, "stop": 90, "take": 120,
                                                                     "venue": "alpaca"}, headers=bearer(to, True))
        self.assertEqual(r.status, 503)
        self.assertIn("не настроено", (await r.json())["error"])
        self.assertEqual([c for c in self.fake.calls if c[0] == "POST"], [])
        r = await self.client.post("/api/owner/terminal/close", json={"position_id": "ap_x", "venue": "alpaca"},
                                   headers=bearer(to, True))
        self.assertEqual(r.status, 404)
        s = await (await self.client.get("/api/owner/terminal/settings", headers=bearer(to))).json()
        self.assertIn("alpaca", s["settings"]["venues"])
        self.assertTrue(re.search(r"0,25%|0.25", json.dumps(s["settings"]["venues"]["alpaca"], ensure_ascii=False)))
