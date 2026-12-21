"""HTTP виртуальных фьючерсов: владелец, котировки и журнал подменены; сети и реальных данных нет."""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from miniapp.security import ApiError
from signal_desk import futures_api as FA
from signal_desk.store import Journal

QUOTES = {s: {"bid": 99.9, "ask": 100.0} for s in ("BTC/USD", "ETH/USD", "SOL/USD", "XRP/USD")}
LONG_BTC = {"symbol": "BTC/USD", "side": "long", "leverage": 10, "size_mode": "usd", "size": 100,
            "stop": 95.0, "take": 110.0}


@web.middleware
async def _errors(request, handler):
    try:
        return await handler(request)
    except ApiError as exc:
        return web.json_response({"ok": False}, status=getattr(exc, "status", 500))


class FuturesApi(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = Path(tempfile.mkdtemp())
        path = tmp / "journal.db"
        env = mock.patch.dict(os.environ, {"PRIVATE_PAPER_DB_PATH": str(tmp / "none.db")})
        env.start()
        self.addCleanup(env.stop)
        for p in (mock.patch.object(FA, "Journal", lambda: Journal(path)),
                  mock.patch.object(FA, "_owner", lambda request, perm="corp.read": 1),
                  mock.patch.object(FA, "_quotes_sync", lambda syms, owner=None: dict(QUOTES))):
            p.start()
            self.addCleanup(p.stop)
        app = web.Application(middlewares=[_errors])
        FA.routes(app)
        self.client = TestClient(TestServer(app))
        await self.client.start_server()
        self.addCleanup(self.client.close)

    async def test_get_returns_account_and_options(self):
        r = await self.client.get("/api/owner/terminal/futures")
        self.assertEqual(r.status, 200)
        body = await r.json()
        self.assertTrue(body["ok"])
        self.assertTrue(body["quotes_ok"])
        self.assertEqual(body["leverages"], [1, 2, 3, 5, 10, 15, 20])
        self.assertEqual({p["key"] for p in body["profiles"]}, {"alpaca", "virtual"})
        self.assertEqual(body["account"]["capital_usd"], 10000.0)

    async def test_open_market_then_position_is_listed_with_mark(self):
        r = await self.client.post("/api/owner/terminal/futures/open", json=LONG_BTC)
        self.assertEqual(r.status, 200, await r.text())
        pid = (await r.json())["position_id"]
        self.assertTrue(pid.startswith("fut_"))
        body = await (await self.client.get("/api/owner/terminal/futures")).json()
        self.assertEqual([p["position_id"] for p in body["open"]], [pid])
        self.assertIsNotNone(body["open"][0]["unrealized_net_usd"])

    async def test_bad_leverage_is_400(self):
        r = await self.client.post("/api/owner/terminal/futures/open", json={**LONG_BTC, "leverage": 7})
        self.assertEqual(r.status, 400)

    async def test_position_over_notional_cap_is_409(self):
        r = await self.client.post("/api/owner/terminal/futures/open", json={**LONG_BTC, "size": 200})
        self.assertEqual(r.status, 409)

    async def test_cancel_of_market_position_is_400_and_close_works(self):
        pid = (await (await self.client.post("/api/owner/terminal/futures/open", json=LONG_BTC)).json())["position_id"]
        r = await self.client.post("/api/owner/terminal/futures/cancel", json={"position_id": pid})
        self.assertEqual(r.status, 400)
        r = await self.client.post("/api/owner/terminal/futures/close", json={"position_id": pid})
        self.assertEqual(r.status, 200, await r.text())
        self.assertEqual((await r.json())["event"], "вручную")

    async def test_live_trade_pnl_risk_and_reward(self):
        """Страница сделки: цена и PnL сейчас, результат при стопе и при цели — после комиссий профиля alpaca."""
        pid = (await (await self.client.post("/api/owner/terminal/futures/open", json=LONG_BTC)).json())["position_id"]
        r = await self.client.get("/api/owner/terminal/futures/live", params={"id": pid})
        self.assertEqual(r.status, 200)
        d = await r.json()
        lv = d["live"]
        self.assertEqual((lv["mark"], lv["price"]), (99.9, 99.95))         # лонг оценивается по BID
        self.assertAlmostEqual(lv["unrealized_net_usd"], -6.0, places=2)   # −1 цена − 2,5 вход − 2,4975 выход
        self.assertAlmostEqual(lv["roi_pct"], -6.0, places=2)              # к марже $100
        self.assertAlmostEqual(lv["to_stop_usd"], -54.88, delta=0.01)      # −50 − 2,5 − 2,375 taker
        self.assertAlmostEqual(lv["to_take_usd"], 95.85, delta=0.01)       # +100 − 2,5 − 1,65 maker
        self.assertTrue(d["quotes_ok"])
        self.assertEqual((await self.client.get("/api/owner/terminal/futures/live?id=нет")).status, 404)

    async def test_journal_lists_filled_trades_with_net_result(self):
        pid = (await (await self.client.post("/api/owner/terminal/futures/open", json=LONG_BTC)).json())["position_id"]
        lim = {**LONG_BTC, "symbol": "ETH/USD", "entry_mode": "limit", "limit_price": 90.0, "stop": 85.0, "take": 100.0}
        self.assertEqual((await self.client.post("/api/owner/terminal/futures/open", json=lim)).status, 200)
        rows = (await (await self.client.get("/api/owner/terminal/futures/journal")).json())["trades"]
        self.assertEqual([(t["position_id"], t["status"]) for t in rows], [(pid, "open")])   # заявка — ещё не сделка
        self.assertAlmostEqual(rows[0]["net_usd"], -6.0, places=2)
        self.assertEqual(rows[0]["mark"], 99.9)
        await self.client.post("/api/owner/terminal/futures/close", json={"position_id": pid})
        t = (await (await self.client.get("/api/owner/terminal/futures/journal")).json())["trades"][0]
        self.assertEqual((t["status"], t["exit_reason"]), ("closed", "вручную"))
        self.assertAlmostEqual(t["net_pct"], t["net_usd"] / 100 * 100, places=2)

    async def test_settings_roundtrip_and_validation(self):
        r = await self.client.post("/api/owner/terminal/futures/settings", json={"profile": "virtual"})
        self.assertEqual((await r.json())["settings"]["profile"], "virtual")
        r = await self.client.post("/api/owner/terminal/futures/settings", json={"timeout_min": 0})
        self.assertEqual(r.status, 400)
        r = await self.client.post("/api/owner/terminal/futures/settings", json={"profile": "binance"})
        self.assertEqual(r.status, 400)


class AutoRoute(FuturesApi):
    async def test_auto_rejects_unknown_fields(self):
        r = await self.client.post("/api/owner/terminal/futures/auto", json={"enabled": True, "drop_all": 1})
        self.assertEqual(r.status, 400)

    async def test_auto_sets_and_reports_state(self):
        r = await self.client.post("/api/owner/terminal/futures/auto", json={"enabled": True, "leverage": 5})
        self.assertEqual(r.status, 200)
        body = await (await self.client.get("/api/owner/terminal/futures")).json()
        self.assertTrue(body["auto"]["enabled"])
        self.assertEqual(body["auto"]["leverage"], 5)
        self.assertEqual(body["auto_log"], [])


class QuoteOwnerScope(unittest.TestCase):
    """Котировки фьючерсов — источник «только для владельца»: запрос обязан идти внутри owner_scope."""

    def _fake_crypto(self, seen):
        from market_data import source_policy

        class FakeCrypto:
            def orderbooks(self_inner, symbols):
                seen.append(source_policy.in_owner_scope())
                return {s: {"bid": 1.0, "ask": 1.1} for s in symbols}
        return FakeCrypto

    def test_quotes_fetched_inside_owner_scope(self):
        from brokers.alpaca import crypto as C
        seen = []
        with mock.patch.object(C, "CryptoData", self._fake_crypto(seen)), \
             mock.patch("core.roles.owner_ids", return_value={424242}):
            out = FA._quotes_sync(["BTC/USD"], 424242)
        self.assertEqual(seen, [True])
        self.assertEqual(out, {"BTC/USD": {"bid": 1.0, "ask": 1.1, "src": "alpaca"}})

    def test_background_loop_uses_configured_owner(self):
        from brokers.alpaca import crypto as C
        seen = []
        with mock.patch.object(C, "CryptoData", self._fake_crypto(seen)), \
             mock.patch("core.roles.owner_ids", return_value={424242}):
            out = FA._quotes_sync(["ETH/USD"])
        self.assertEqual(seen, [True])
        self.assertIn("ETH/USD", out)

    def test_no_owner_configured_means_no_quotes(self):
        from brokers.alpaca import crypto as C
        seen = []
        with mock.patch.object(C, "CryptoData", self._fake_crypto(seen)), \
             mock.patch("core.roles.owner_ids", return_value=set()):
            out = FA._quotes_sync(["BTC/USD"])
        self.assertEqual(out, {})
        self.assertEqual(seen, [])

    def test_policy_denial_returns_empty_not_error(self):
        from brokers.alpaca import crypto as C

        class Denied:
            def orderbooks(self_inner, symbols):
                raise PermissionError("PolicyDenied alpaca_crypto")
        with mock.patch.object(C, "CryptoData", Denied), \
             mock.patch("core.roles.owner_ids", return_value={424242}):
            self.assertEqual(FA._quotes_sync(["BTC/USD"], 424242), {})


class QuoteLogging(unittest.TestCase):
    """Пустые котировки не скрываются молча: нет владельца и ошибка запроса пишутся в лог."""

    def test_missing_owner_is_logged(self):
        with mock.patch("core.roles.owner_ids", return_value=set()), \
             self.assertLogs("signal_desk.futures_api", level="WARNING") as cm:
            out = FA._quotes_sync(["BTC/USD"])
        self.assertEqual(out, {})
        self.assertTrue(any("OWNER_TELEGRAM_IDS" in m for m in cm.output), cm.output)

    def test_fetch_error_is_logged_with_type(self):
        from brokers.alpaca import crypto as C

        class Broken:
            def orderbooks(self_inner, symbols):
                raise RuntimeError("сеть недоступна")

        with mock.patch.object(C, "CryptoData", Broken), \
             mock.patch("core.roles.owner_ids", return_value={424242}), \
             self.assertLogs("signal_desk.futures_api", level="WARNING") as cm:
            out = FA._quotes_sync(["BTC/USD"], 424242)
        self.assertEqual(out, {})
        self.assertTrue(any("RuntimeError" in m for m in cm.output), cm.output)


class NoQuotesThrottle(unittest.TestCase):
    def test_warning_repeats_at_most_every_five_minutes(self):
        state = {}
        self.assertTrue(FA.no_quotes_should_log(state, 1000.0))
        self.assertFalse(FA.no_quotes_should_log(state, 1015.0))
        self.assertFalse(FA.no_quotes_should_log(state, 1299.0))
        self.assertTrue(FA.no_quotes_should_log(state, 1300.0))


if __name__ == "__main__":
    unittest.main()
