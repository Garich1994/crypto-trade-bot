"""Простой терминал: монеты Gemini, обход 1H/4H/1D, демосделки по зарегистрированным правилам, настройки, API.

Рыночные данные синтетические (тест); живые данные Gemini не используются, реальных заявок нет.
"""
from __future__ import annotations

import os
import shutil
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from tests.helpers import fresh_env  # noqa: F401

from private_paper import PrivatePaper
from signal_desk import data, engine as E, overlay as OV, scanner as SC, universe as U
from signal_desk.scanner import Terminal
from signal_desk.store import Journal
from tests.test_signal_desk import NOW, OWNER, FakeAdapter, FakeMarket, run, up_rows

from signal_desk import risk as _RK  # noqa: E402

_TF_PATCH = mock.patch.object(_RK, "exec_block_reason", lambda tf, sym: None)  # механика терминала; политика — tests/test_risk_manager.py


def setUpModule():
    _TF_PATCH.start()


def tearDownModule():
    _TF_PATCH.stop()


def scen(status="LONG SETUP", strategy="trend_pullback", direction="long", entry=100.0, stop=97.0, take=106.0):
    return {"strategy": strategy, "version": "v1", "title": "Trend Pullback", "direction": direction, "fired": True,
            "status": status, "entry": entry, "stop": stop, "take": take, "rr": 2.0, "rr_net": 1.2, "why": "тест"}


def ana(last_close_ms=NOW - 60_000, atr=2.0):
    return {"last_close_ms": last_close_ms, "atr": atr, "costs": E.costs(5)}


class UniverseTests(unittest.TestCase):
    def test_symbols_and_liquidity(self):
        self.assertEqual(len(U.COINS), 71)
        self.assertEqual(len(set(U.COINS)), 71)
        self.assertEqual(U.LIVE, U.COINS[:20])
        self.assertEqual(U.symbol("btc"), "BTCUSD")
        self.assertEqual(U.symbol("ZEC/USD"), "ZECUSD")
        with self.assertRaises(ValueError):
            U.symbol("USDT")                                    # стейблкоинов нет
        rows = [[i, 1, 1, 1, 10.0, v] for i, v in enumerate([100, 200, 300, 400, 500])]
        self.assertEqual(U.liquidity_usd(rows), 3000.0)          # медиана close × объём
        self.assertIsNone(U.liquidity_usd(rows[:3]))             # мало дней — нет оценки, а не ноль

    def test_register_reference_only_for_live_coins(self):
        from market_data import private
        import private_paper.simulator as S
        U.register()
        U.register()                                            # идемпотентно
        self.assertIn("ZECUSD", private.PRIVATE_REFERENCE)
        self.assertEqual(private.PRIVATE_REFERENCE["ZECUSD"][0], "gemini")
        self.assertNotIn("UMAUSD", private.PRIVATE_REFERENCE)    # тонкие монеты — без эталона исполнения
        self.assertIn("ZECUSD", S.SYMBOLS)
        self.assertNotIn("UMAUSD", S.SYMBOLS)
        self.assertEqual(len(S.SYMBOLS), len(set(S.SYMBOLS)))
        self.assertEqual(private.PRIVATE_REFERENCE["BTCUSD"][2], "BTCUSD")   # прежние эталоны не тронуты


class OverlayTests(unittest.TestCase):
    def test_chart_layers_are_consistent_with_candles(self):
        rows = up_rows()
        for tf in ("15m", "1h", "4h", "1d"):
            o = OV.build(rows[tf], tf)
            self.assertTrue(o["ok"], tf)
            times = {r[0] // 1000 for r in rows[tf][-OV.SHOWN:]}
            for m in o["markers"]:
                self.assertIn(m["time"], times, (tf, m))                     # отметки — только на существующих свечах
            for key in ("rsi",):
                self.assertLessEqual(len(o[key]), OV.SHOWN)
                self.assertTrue({t for t, _ in o[key]} <= times)
            for z in o["zones"]:
                self.assertLessEqual(z["low"], z["high"])
                self.assertLessEqual(z["high"] - z["low"], max(OV.ZONE_TOL_ATR, OV.ZONE_MIN_ATR) * o["atr"] + 1e-9)
                self.assertTrue(z["touches"] >= OV.ZONE_MIN_TOUCHES or z["kind"] == "current")
            for x in [y for y in o["liquidity"] if y["source"] == "equal"]:     # экстремумы прошлого периода — всегда
                self.assertLessEqual(abs(x["price"] - o["price"]), OV.LIQ_MAX_ATR * o["atr"] + 1e-9, (tf, x))
            pr = o["profile"]
            self.assertLessEqual(pr["val"], pr["poc"])
            self.assertLessEqual(pr["poc"], pr["vah"])
            self.assertEqual(len(pr["bins"]), OV.PROFILE_BINS)
            vw = o["vwap"]["period"]
            self.assertTrue(vw)
            lo = min(r[3] for r in rows[tf][-OV.SHOWN:])
            hi = max(r[2] for r in rows[tf][-OV.SHOWN:])
            self.assertTrue(lo <= vw[-1][1] <= hi)                           # средняя цена — внутри диапазона периода
            self.assertEqual(bool(o["vwap"].get("day")), tf in ("15m", "1h"))
            for tl in o["trend_lines"]:
                self.assertEqual([p[0] for p in tl["points"]], sorted({p[0] for p in tl["points"]}))
            self.assertIn("average", o["text"])

    def test_past_setups_marked_on_their_bar(self):
        rows = up_rows()["4h"]
        step = E.TF_MS["4h"]
        bar_open = rows[-10][0]
        st = [{"status": "LONG SETUP", "direction": "long", "strategy": "trend_pullback", "bar_close_ms": bar_open + step,
               "outcome": "target", "r_gross": 1.6},
              {"status": "WAIT", "direction": "long", "strategy": "breakout", "bar_close_ms": bar_open + step}]
        o = OV.build(rows, "4h", setups=st)
        marks = [m for m in o["markers"] if m["kind"] == "setup"]
        self.assertEqual(len(marks), 1)
        self.assertEqual(marks[0]["time"], bar_open // 1000)
        self.assertIn("цель", marks[0]["text"])

    def test_too_few_candles(self):
        self.assertFalse(OV.build(up_rows()["4h"][:10], "4h")["ok"])


class Base(unittest.TestCase):
    auto = "1"

    def setUp(self):
        fresh_env()
        self.tmp = Path(tempfile.mkdtemp())
        self._env = mock.patch.dict(os.environ, {"OWNER_TELEGRAM_IDS": str(OWNER), "SIGNAL_DESK_AUTO_EXEC": self.auto,
                                                 "PRIVATE_PAPER_DB_PATH": str(self.tmp / "pp.db")})
        self._env.start()
        self.market = FakeMarket()
        self.journal = Journal(self.tmp / "sd.db")
        data.reset()

    def tearDown(self):
        self.journal.close()
        self._env.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def pp(self):
        p = PrivatePaper(self.market, path=self.tmp / "pp.db")
        self.addCleanup(p.close)
        return p

    def term(self, clock=None, rows=None):
        return Terminal(OWNER, journal=self.journal, adapter=FakeAdapter(rows or up_rows()), paper_factory=self.pp,
                        clock=clock or (lambda: NOW / 1000))


class SettingsTests(Base):
    def test_defaults_are_approved_limits_and_only_tightening_is_allowed(self):
        st = SC.settings(self.journal)
        self.assertEqual((st["usd"], st["max_open"], st["daily_loss"]), (1000.0, 3, 100.0))
        self.assertEqual(st["cost_filter"], "gemini")
        self.assertEqual(st["coins"], list(U.LIVE))
        with self.assertRaises(ValueError):
            SC.set_settings(self.journal, {"max_open": 10}, "t")          # выше утверждённого — отказ
        with self.assertRaises(ValueError):
            SC.set_settings(self.journal, {"usd": 5000}, "t")
        with self.assertRaises(ValueError):
            SC.set_settings(self.journal, {"cost_filter": "none"}, "t")
        with self.assertRaises(ValueError):
            SC.set_settings(self.journal, {"coins": ["UMA"]}, "t")         # тонкая монета — не в списке
        with self.assertRaises(ValueError):
            SC.set_settings(self.journal, {"max_open": True}, "t")
        self.assertEqual(SC.settings(self.journal)["max_open"], 3)        # отказ ничего не записал
        st = SC.set_settings(self.journal, {"usd": 300, "max_open": 2, "daily_loss": 50, "cost_filter": "analysis",
                                            "coins": ["ETH", "BTC"]}, "t")
        self.assertEqual((st["usd"], st["max_open"], st["daily_loss"], st["cost_filter"]), (300.0, 2, 50.0, "analysis"))
        self.assertEqual(st["coins"], ["BTC", "ETH"])
        lim = SC.book_limits(self.journal)
        self.assertEqual((lim.max_open, lim.daily_loss_usd, lim.max_position_usd), (2, 50.0, 1000.0))

    def test_env_safety_limits_cap_owner_settings(self):
        with mock.patch.dict(os.environ, {"SAFETY_MAX_OPEN_POSITIONS": "2"}):
            self.assertEqual(SC.settings(self.journal)["max_open"], 2)
            with self.assertRaises(ValueError):
                SC.set_settings(self.journal, {"max_open": 3}, "t")


class ScanTests(Base):
    def test_scan_walks_coins_by_liquidity_in_batches_then_skips(self):
        t = self.term()
        out = run(t.run(max_coins=3))
        self.assertEqual(list(out["coins"]), ["BTCUSD", "ZECUSD", "ETHUSD"])
        st = self.journal.coins()
        self.assertEqual(set(st["BTCUSD"]["tfs"]), {"1h", "4h", "1d"})
        self.assertFalse(st["BTCUSD"]["lagging"])
        self.assertIsNotNone(st["BTCUSD"]["liq_usd"])
        self.assertEqual(st["BTCUSD"]["base"], "BTC")
        out2 = run(self.term().run(max_coins=3))
        self.assertEqual(list(out2["coins"]), ["SOLUSD", "XRPUSD", "LINKUSD"])
        run(self.term().run(max_coins=100))
        self.assertEqual(len(self.journal.coins()), 71)
        self.assertEqual(run(self.term().run())["status"], "skipped")        # все монеты этого часа разобраны
        self.assertTrue(self.journal.setups(500))                            # сценарии записаны в live forward

    def test_lagging_source_is_retried_limited_times(self):
        rows = up_rows()
        rows["1h"] = rows["1h"][:-1]                                     # площадка ещё не отдала последнюю свечу
        t = self.term(rows=rows)
        run(t.run(max_coins=1))
        self.assertTrue(self.journal.coins()["BTCUSD"]["lagging"])
        self.assertEqual(t.due(NOW)[0], "BTCUSD")
        run(self.term(rows=rows).run(max_coins=1))
        run(self.term(rows=rows).run(max_coins=1))
        self.assertEqual(self.journal.coins()["BTCUSD"]["attempts"], 3)
        self.assertNotIn("BTCUSD", self.term(rows=rows).due(NOW))           # после 3 попыток — до следующего часа


class DemoTests(Base):
    def test_registered_rule_opens_once_with_levels_and_fees(self):
        t = self.term()
        st = SC.settings(self.journal)
        r = run(t.execute_setup("ZECUSD", "4h", scen(), ana(), 1e6, st))
        self.assertEqual(r["status"], "opened", r)
        led = self.pp().ledger(OWNER, "signals")
        self.assertEqual(len(led["open_positions"]), 1)
        p = led["open_positions"][0]
        self.assertEqual((p["symbol"], p["strategy"], p["version"]), ("ZECUSD", "trend_pullback", "v1-4h"))
        self.assertEqual((p["stop_price"], p["take_price"]), (97.0, 106.0))
        self.assertGreater(p["entry_fee"], 0)
        self.assertEqual(p["cost_usd"] <= 1000.0, True)
        again = run(t.execute_setup("ZECUSD", "4h", scen(), ana(), 1e6, st))
        self.assertEqual(again["status"], "skipped")                       # одна позиция на монету
        self.assertEqual(self.journal.demo_trades("opened")[0]["position_id"], p["position_id"])

    def test_gates(self):
        t = self.term()
        st = SC.settings(self.journal)
        cases = [
            (scen(status="BLOCKED BY COSTS"), ana(), 1e6, "не окупает комиссию"),
            (scen(status="BLOCKED BY RISK"), ana(), 1e6, "тест"),
            (scen(), ana(), 1000.0, "тонкий рынок"),
            (scen(), ana(last_close_ms=NOW - 31 * 60_000), 1e6, "давно"),
        ]
        for s, a, liq, why in cases:
            r = run(t.execute_setup("BTCUSD", "4h", s, a, liq, st))
            self.assertEqual(r["status"], "skipped", (why, r))
            self.assertIn(why, r["text"])
        st2 = SC.set_settings(self.journal, {"coins": ["ETH"]}, "t")
        self.assertIn("не в списке", run(t.execute_setup("BTCUSD", "4h", scen(), ana(), 1e6, st2))["text"])
        self.assertEqual(self.pp().ledger(OWNER, "signals")["open_positions"], [])
        self.assertEqual(self.journal.demo_trades(), [])                    # пропуски не создают попыток

    def test_analysis_mode_opens_cost_blocked_but_keeps_min_rr(self):
        t = self.term()
        st = SC.set_settings(self.journal, {"cost_filter": "analysis"}, "t")
        r = run(t.execute_setup("BTCUSD", "4h", scen(status="BLOCKED BY COSTS"), ana(), 1e6, st))
        self.assertEqual(r["status"], "opened", r)
        self.assertEqual(self.journal.demo_trades("opened")[0]["cost_filter"], "analysis")
        bad = scen(entry=100.0, stop=99.0, take=100.5)                     # R:R по исполнению < 1.5 — отказ всегда
        r = run(t.execute_setup("ETHUSD", "4h", bad, ana(), 1e6, st))
        self.assertEqual(r["status"], "rejected")
        self.assertIn("BLOCKED_BY_RISK", r["text"])

    def test_chasing_is_cancelled_and_limits_apply(self):
        t = self.term()
        st = SC.settings(self.journal)
        self.market.bid, self.market.ask = 110.0, 110.02                   # цена ушла выше входа + 0.5 ATR
        r = run(t.execute_setup("BTCUSD", "4h", scen(), ana(), 1e6, st))
        self.assertEqual(r["status"], "cancelled")
        self.market.bid, self.market.ask = 100.0, 100.02
        SC.set_settings(self.journal, {"max_open": 1}, "t")
        st = SC.settings(self.journal)
        self.assertEqual(run(t.execute_setup("ETHUSD", "4h", scen(), ana(), 1e6, st))["status"], "opened")
        r = run(t.execute_setup("SOLUSD", "4h", scen(), ana(), 1e6, st))
        self.assertEqual(r["status"], "rejected")
        self.assertIn("LIMIT_OPEN", r["text"])

    def test_time_exit_and_sync_with_stop_take(self):
        t = self.term()
        st = SC.settings(self.journal)
        self.assertEqual(run(t.execute_setup("BTCUSD", "4h", scen(), ana(), 1e6, st))["status"], "opened")
        self.assertEqual(run(t.execute_setup("ETHUSD", "1d", scen(), ana(), 1e6, st))["status"], "opened")
        later = NOW + 49 * E.TF_MS["4h"]                                   # 4H-сценарий просрочен, 1D — ещё нет
        res = run(self.term(clock=lambda: later / 1000).time_exits())
        self.assertEqual(len(res["time_exit"]), 1)
        open_ = self.pp().ledger(OWNER, "signals")["open_positions"]
        self.assertEqual([p["symbol"] for p in open_], ["ETHUSD"])
        eth = open_[0]
        self.market.bid, self.market.ask = eth["take_price"] * 1.001, eth["take_price"] * 1.0012
        run(self.pp().check_exits(OWNER, "signals"))
        res = run(self.term().time_exits())
        self.assertEqual(res["synced"], 1)
        self.assertEqual(self.journal.demo_trades("opened"), [])


class AutoOffTests(Base):
    auto = "0"

    def test_switch_off_blocks_new_demo_trades_but_scan_runs(self):
        t = self.term()
        r = run(t.execute_setup("BTCUSD", "4h", scen(), ana(), 1e6, SC.settings(self.journal)))
        self.assertEqual(r["status"], "skipped")
        self.assertIn("выключена", r["text"])
        out = run(t.run(max_coins=2))
        self.assertEqual(len(out["coins"]), 2)
        self.assertEqual(self.pp().ledger(OWNER, "signals")["open_positions"], [])


class TerminalHttp(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from tests import test_corp_api as tca
        self.dir = tempfile.mkdtemp()
        self.env = {"CORP_API_ENABLED": "1", "SIGNAL_DESK_DB_PATH": os.path.join(self.dir, "sd.db"),
                    "SIGNAL_DESK_AUTO_EXEC": "", "PRIVATE_PAPER_DB_PATH": os.path.join(self.dir, "pp.db")}
        os.environ.update(self.env)
        bar = int(time.time() * 1000) // E.TF_MS["15m"] * E.TF_MS["15m"]
        self._p = mock.patch("signal_desk.api._adapter", lambda: FakeAdapter(up_rows(bar=bar)))
        self._p.start()
        self._p2 = mock.patch("signal_desk.terminal_api._adapter", lambda: FakeAdapter(up_rows(bar=bar)))
        self._p2.start()
        data.reset()
        self.base = type("B", (tca.CorpApiBase,), {"runTest": lambda s: None})()
        self.base.extra_env = {"CORP_API_ENABLED": "1", "RATE_LIMIT_SCALE": "50"}   # много проверок записи подряд
        await self.base.asyncSetUp()
        self.client = self.base.client

    async def asyncTearDown(self):
        await self.base.asyncTearDown()
        self._p.stop()
        self._p2.stop()
        for k in self.env:
            os.environ.pop(k, None)
        data.reset()
        shutil.rmtree(self.dir, ignore_errors=True)

    async def test_owner_only_and_settings_validation(self):
        from tests.test_http import A, OWNER as HO, bearer
        gets = ("/api/owner/terminal/overview", "/api/owner/terminal/chart?symbol=ZEC&tf=4h", "/api/owner/terminal/agents",
                "/api/owner/terminal/demo", "/api/owner/terminal/settings")
        for g in gets:
            self.assertEqual((await self.client.get(g)).status, 401, g)         # без входа
        ta = await self.base.login(A)
        for g in gets:
            self.assertEqual((await self.client.get(g, headers=bearer(ta))).status, 403, g)
        for path, body in (("/api/owner/terminal/settings", {"usd": 100}),
                           ("/api/owner/terminal/open", {"symbol": "BTC", "usd": 100, "stop": 1, "take": 2}),
                           ("/api/owner/terminal/close", {"position_id": "pp_x"})):
            self.assertEqual((await self.client.post(path, json=body, headers=bearer(ta, True))).status, 403, path)
        to = await self.base.login(HO)
        for g in gets:
            r = await self.client.get(g, headers=bearer(to))
            self.assertEqual(r.status, 200, (g, await r.text()))
        c = await (await self.client.get("/api/owner/terminal/chart?symbol=ZEC&tf=4h", headers=bearer(to))).json()
        self.assertEqual(c["symbol"], "ZECUSD")
        self.assertTrue(c["rows"])
        self.assertNotIn("15m", c["tfs"])                                     # 15M — только у пяти монет анализа
        self.assertTrue(c["ta"]["ok"])                                        # разметка технического анализа
        self.assertIn("profile", c["ta"])
        r = await self.client.get("/api/owner/terminal/chart?symbol=ZEC&tf=15m", headers=bearer(to))
        self.assertEqual(r.status, 400)
        r = await self.client.get("/api/owner/terminal/chart?symbol=USDT&tf=4h", headers=bearer(to))
        self.assertEqual(r.status, 400)
        r = await self.client.post("/api/owner/terminal/settings", json={"max_open": 9}, headers=bearer(to, True))
        self.assertEqual(r.status, 400)
        self.assertIn("Safety Engine", (await r.json())["error"])
        r = await self.client.post("/api/owner/terminal/settings", json={"max_open": 2, "cost_filter": "analysis"},
                                   headers=bearer(to, True))
        self.assertEqual(r.status, 200, await r.text())
        s = (await r.json())["settings"]
        self.assertEqual((s["max_open"], s["cost_filter"]), (2, "analysis"))
        r = await self.client.post("/api/owner/terminal/open", json={"symbol": "BTC", "usd": 100, "stop": 90, "take": 120},
                                   headers=bearer(to, True))
        self.assertEqual(r.status, 503)                                       # нет потока котировок — честный отказ
        r = await self.client.post("/api/owner/terminal/open", json={"symbol": "UMA", "usd": 100, "stop": 1, "take": 2},
                                   headers=bearer(to, True))
        self.assertEqual(r.status, 400)                                       # тонкая монета — без демосделок
        r = await self.client.post("/api/owner/terminal/close", json={"position_id": "pp_nope"}, headers=bearer(to, True))
        self.assertEqual(r.status, 404)
        ov = await (await self.client.get("/api/owner/terminal/overview", headers=bearer(to))).json()
        self.assertEqual(ov["total"], 71)
        self.assertFalse(ov["auto_exec"]["enabled"])                          # по умолчанию выключено

    async def test_agents_filters_and_shape(self):
        from tests.test_http import OWNER as HO, bearer
        to = await self.base.login(HO)
        ag = await (await self.client.get("/api/owner/terminal/agents", headers=bearer(to))).json()
        self.assertEqual(set(ag), {"ok", "cards", "news", "venue", "hidden_count", "note",       # форма ответа сохранена
                                   "live", "futures_auto", "futures_source"})                  # + живой статус, фьючерсы и их источник
        self.assertEqual((ag["venue"], ag["hidden_count"], ag["cards"]), ("gemini", 0, []))     # пустой журнал
        self.assertEqual((ag["live"], ag["futures_auto"]), ([], False))
        ag = await (await self.client.get("/api/owner/terminal/agents?scope=all&status=all", headers=bearer(to))).json()
        self.assertEqual(ag["hidden_count"], 0)
        for q in ("scope=some", "status=wait"):
            r = await self.client.get(f"/api/owner/terminal/agents?{q}", headers=bearer(to))
            self.assertEqual(r.status, 400, q)
        r = await self.client.get("/api/owner/terminal/agents?venue=alpaca&scope=main", headers=bearer(to))
        self.assertEqual(r.status, 200, await r.text())
        self.assertEqual((await r.json())["venue"], "alpaca")

    async def test_agents_coin_without_scenario_does_not_crash(self):
        # регрессия (PR #49 → #50): монета без сценария давала 500 (UnboundLocalError) на /agents
        from unittest import mock
        from tests.test_http import OWNER as HO, bearer
        from signal_desk.store import Journal
        to = await self.base.login(HO)
        coins = {"BTC/USD": {"symbol": "BTC/USD", "base": "BTC", "price": 100.0, "chg24h_pct": 1.0,
                             "bar_1h_ms": 1_797_000_000_000, "tfs": {"4h": {}, "1d": {}, "1h": {}}}}
        with mock.patch.object(Journal, "coins", lambda self: coins):
            r = await self.client.get("/api/owner/terminal/agents?venue=alpaca&scope=all&status=all",
                                      headers=bearer(to))
        self.assertEqual(r.status, 200, await r.text())
        self.assertIn("cards", await r.json())


if __name__ == "__main__":
    unittest.main()
