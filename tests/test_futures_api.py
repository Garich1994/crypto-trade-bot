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
                  mock.patch.object(FA, "_quotes_sync", lambda syms: dict(QUOTES))):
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
        self.assertEqual(body["leverages"], [1, 2, 3, 5, 10])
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

    async def test_settings_roundtrip_and_validation(self):
        r = await self.client.post("/api/owner/terminal/futures/settings", json={"profile": "virtual"})
        self.assertEqual((await r.json())["settings"]["profile"], "virtual")
        r = await self.client.post("/api/owner/terminal/futures/settings", json={"timeout_min": 0})
        self.assertEqual(r.status, 400)
        r = await self.client.post("/api/owner/terminal/futures/settings", json={"profile": "binance"})
        self.assertEqual(r.status, 400)


if __name__ == "__main__":
    unittest.main()
