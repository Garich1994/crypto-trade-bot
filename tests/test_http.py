"""HTTP-уровень: вход, сессии, изоляция двух пользователей, CSRF, роли, лимиты, ошибки.

Поднимается настоящее aiohttp-приложение (create_app) на временной БД; сеть не нужна —
котировки и тяжёлые расчёты подменяются. Боевых секретов нет (tests.helpers).
"""
from __future__ import annotations

import asyncio
import contextlib
import time
import unittest

from tests.helpers import fresh_env, fresh_price, sign_init_data, sign_widget

from aiohttp.test_utils import TestClient, TestServer

from agents.broker_agent import broker
from agents.alerts_agent import alerts
from agents.journal_agent import journal
from agents.paper_agent import paper
from agents.safety_agent import engine as se
from core import audit, auth, data_policy
from miniapp import server

server.AUTO_REFRESH = False

A, B, OWNER, ADMIN = 7001, 7002, 7100, 7200
W = {"X-CP-Request": "1"}  # заголовок, который шлёт наш фронтенд на изменяющие запросы


def bearer(tok: str, write: bool = False) -> dict:
    h = {"Authorization": f"Bearer {tok}"}
    if write:
        h.update(W)
    return h


TICKET = {"symbol": "BTCUSDT", "side": "long", "qty": 0.01, "entry": 80000,
          "stop": 79000, "take": 82000}


class HttpBase(unittest.IsolatedAsyncioTestCase):
    extra_env: dict = {}
    #: Старая функциональность проверяется при «разрешающей» политике (фикстуры, без сети); реальная политика
    #: прода (показ и эталон запрещены) проверяется отдельно в tests/test_data_policy.py.
    permissive_policy: bool = True

    async def asyncSetUp(self):
        self._policy = data_policy.override(data_policy.permissive_for_tests()) if self.permissive_policy             else contextlib.nullcontext()
        self._policy.__enter__()
        fresh_env(OWNER_TELEGRAM_IDS=str(OWNER), ADMIN_TELEGRAM_IDS=str(ADMIN),
                  **self.extra_env)
        self._orig_fetcher = se._default_fetcher
        se._default_fetcher = fresh_price(80000.0)
        server._TM_CACHE.clear()
        self.client = TestClient(TestServer(server.create_app()))
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()
        se._default_fetcher = self._orig_fetcher
        self._policy.__exit__(None, None, None)

    async def login(self, uid: int) -> str:
        r = await self.client.post("/api/auth/webapp", json={"init_data": sign_init_data(uid)},
                                   headers=W)
        self.assertEqual(r.status, 200, await r.text())
        body = await r.json()
        self.assertEqual(body["user"]["id"], uid)
        return body["token"]


# ------------------------------------------------------------------ вход и сессии

class AuthHttpTests(HttpBase):
    async def test_webapp_login_sets_httponly_cookie(self):
        r = await self.client.post("/api/auth/webapp",
                                   json={"init_data": sign_init_data(A)}, headers=W)
        self.assertEqual(r.status, 200)
        cookie = r.headers.get("Set-Cookie", "")
        self.assertIn("cp_session=", cookie)
        self.assertIn("HttpOnly", cookie)
        me = await (await self.client.get("/api/me")).json()  # cookie-jar клиента
        self.assertEqual((me["authenticated"], me["user_id"]), (True, A))

    async def test_widget_login(self):
        r = await self.client.post("/api/auth/telegram", json=sign_widget(B), headers=W)
        self.assertEqual(r.status, 200)
        self.assertEqual((await r.json())["user"]["id"], B)

    async def test_forged_init_data_rejected(self):
        forged = sign_init_data(A).replace("%22id%22%3A7001", "%22id%22%3A7100")  # → владелец
        r = await self.client.post("/api/auth/webapp", json={"init_data": forged}, headers=W)
        self.assertEqual(r.status, 401)
        self.assertEqual((await r.json())["code"], "bad_signature")
        self.assertTrue(audit.recent(5, "auth.fail"))

    async def test_forged_widget_rejected(self):
        d = sign_widget(A)
        d["id"] = str(OWNER)
        r = await self.client.post("/api/auth/telegram", json=d, headers=W)
        self.assertEqual(r.status, 401)

    async def test_expired_init_data_rejected(self):
        old = int(time.time()) - 3 * 86400
        r = await self.client.post("/api/auth/webapp",
                                   json={"init_data": sign_init_data(A, auth_date=old)},
                                   headers=W)
        self.assertEqual(r.status, 401)
        self.assertEqual((await r.json())["code"], "expired")

    async def test_frontend_user_id_is_ignored(self):
        """user_id из тела/параметров ничего не значит: личность — только из сессии."""
        r = await self.client.get("/api/me?user_id=7001")
        self.assertFalse((await r.json())["authenticated"])
        r = await self.client.get("/api/me/paper?user_id=7001")
        self.assertEqual(r.status, 401)

    async def test_forged_session_token(self):
        r = await self.client.get("/api/me/paper", headers=bearer("forged-token"))
        self.assertEqual(r.status, 401)

    async def test_expired_session_is_guest(self):
        tok = await self.login(A)
        with auth._con() as con:
            con.execute("UPDATE auth_sessions SET expires_at = ?", (time.time() - 1,))
        self.client.session.cookie_jar.clear()
        r = await self.client.get("/api/me/paper", headers=bearer(tok))
        self.assertEqual(r.status, 401)
        me = await (await self.client.get("/api/me", headers=bearer(tok))).json()
        self.assertFalse(me["authenticated"])

    async def test_logout_revokes_session(self):
        tok = await self.login(A)
        r = await self.client.post("/api/auth/logout", headers=bearer(tok, write=True))
        self.assertTrue((await r.json())["revoked"])
        self.client.session.cookie_jar.clear()
        r = await self.client.get("/api/me/paper", headers=bearer(tok))
        self.assertEqual(r.status, 401)
        self.assertTrue(audit.recent(5, "auth.logout"))

    async def test_bot_token_missing_is_503_not_open(self):
        import core.config as cfg
        cfg._BOT_TOKEN = ""
        import os
        os.environ.pop("BOT_TOKEN", None)
        try:
            r = await self.client.post("/api/auth/webapp",
                                       json={"init_data": sign_init_data(A)}, headers=W)
            self.assertEqual(r.status, 503)
        finally:
            from tests.helpers import TEST_BOT_TOKEN
            os.environ["BOT_TOKEN"] = TEST_BOT_TOKEN
            cfg._BOT_TOKEN = TEST_BOT_TOKEN


# ------------------------------------------------------------------ изоляция данных

class IsolationTests(HttpBase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.ta = await self.login(A)
        self.tb = await self.login(B)
        self.client.session.cookie_jar.clear()  # дальше — только явные токены
        # Данные пользователя A.
        paper.open_position(A, "ETHUSDT", "long", 1.0, 3000, 2900, 3300)
        tid = journal.add_trade(A, "ETHUSDT", "long", 3000, 2900, 3300, 1.0)
        journal.close_trade(A, tid, 3200)
        alerts.add_alert(A, "BTCUSDT", "price_above", 90000)

    async def test_own_data_visible(self):
        r = await self.client.get("/api/me/paper", headers=bearer(self.ta))
        pos = (await r.json())["portfolio"]["positions"]
        self.assertEqual(len(pos), 1)
        r = await self.client.get("/api/me/alerts", headers=bearer(self.ta))
        self.assertEqual(len((await r.json())["alerts"]), 1)
        r = await self.client.get("/api/me/journal", headers=bearer(self.ta))
        self.assertEqual(r.status, 200)

    async def test_journal_isolated(self):
        ra = await (await self.client.get("/api/me/journal", headers=bearer(self.ta))).json()
        rb = await (await self.client.get("/api/me/journal", headers=bearer(self.tb))).json()
        self.assertEqual((ra["stats"]["total"], rb["stats"]["total"]), (1, 0))
        # B не может закрыть чужую сделку из журнала A.
        with self.assertRaises(Exception):
            journal.close_trade(B, 1, 1)

    async def test_other_user_sees_only_own(self):
        r = await self.client.get("/api/me/paper", headers=bearer(self.tb))
        self.assertEqual((await r.json())["portfolio"]["positions"], [])
        r = await self.client.get("/api/me/alerts", headers=bearer(self.tb))
        self.assertEqual((await r.json())["alerts"], [])

    async def test_cannot_touch_foreign_objects_by_id(self):
        pos_a = paper.open_positions(A)[0]["id"]
        with self.assertRaises(Exception):
            paper.close_position(B, pos_a, 3100)
        self.assertEqual(len(paper.open_positions(A)), 1)
        alert_a = alerts.list_alerts(A)[0]["id"]
        with self.assertRaises(alerts.AlertError):
            alerts.remove_alert(B, alert_a)
        self.assertEqual(len(alerts.list_alerts(A)), 1)

    async def test_legacy_url_with_foreign_id_forbidden(self):
        for path in (f"/api/paper/{A}", f"/api/journal/{A}", f"/api/alerts/{A}"):
            r = await self.client.get(path, headers=bearer(self.tb))
            self.assertEqual(r.status, 403, path)
            self.assertNotIn("ETHUSDT", await r.text())
        ev = audit.recent(10, "access.denied")
        self.assertTrue(any(e["result"] == "idor_blocked" for e in ev))

    async def test_legacy_url_own_id_allowed(self):
        r = await self.client.get(f"/api/paper/{A}", headers=bearer(self.ta))
        self.assertEqual(r.status, 200)

    async def test_legacy_url_anonymous(self):
        for path in (f"/api/paper/{A}", f"/api/journal/{A}", f"/api/alerts/{A}"):
            r = await self.client.get(path)
            self.assertEqual(r.status, 401, path)

    async def test_open_on_foreign_id_forbidden(self):
        r = await self.client.post(f"/api/paper/{A}/open", json=TICKET,
                                   headers=bearer(self.tb, write=True))
        self.assertEqual(r.status, 403)
        self.assertEqual(len(paper.open_positions(A)), 1)  # у A ничего не добавилось

    async def test_body_user_id_injection_ignored(self):
        body = dict(TICKET, user_id=A)
        r = await self.client.post("/api/me/paper/open", json=body,
                                   headers=bearer(self.tb, write=True))
        self.assertEqual(r.status, 200, await r.text())
        self.assertEqual(len(paper.open_positions(B)), 1)
        self.assertEqual(len(paper.open_positions(A)), 1)

    async def test_rejections_are_per_user(self):
        await self.client.post("/api/me/paper/open", json=dict(TICKET, stop=None),
                               headers=bearer(self.ta, write=True))
        rb = await (await self.client.get("/api/me/rejections", headers=bearer(self.tb))).json()
        self.assertEqual(rb["rejections"], [])
        ra = await (await self.client.get("/api/me/rejections", headers=bearer(self.ta))).json()
        self.assertTrue(ra["rejections"])


# ------------------------------------------------------------------ CSRF и билет

class TicketHttpTests(HttpBase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.ta = await self.login(A)

    async def test_ticket_requires_login(self):
        self.client.session.cookie_jar.clear()
        r = await self.client.post("/api/me/paper/open", json=TICKET, headers=W)
        self.assertEqual(r.status, 401)

    async def test_csrf_header_required(self):
        r = await self.client.post("/api/me/paper/open", json=TICKET)  # cookie есть, заголовка нет
        self.assertEqual(r.status, 403)
        self.assertEqual((await r.json())["code"], "csrf")
        self.assertEqual(paper.open_positions(A), [])

    async def test_foreign_origin_rejected(self):
        r = await self.client.post("/api/me/paper/open", json=TICKET,
                                   headers=dict(W, Origin="https://evil.example"))
        self.assertEqual(r.status, 403)

    async def test_ticket_through_safety_engine(self):
        r = await self.client.post("/api/me/paper/open", json=dict(TICKET, entry=1),
                                   headers=bearer(self.ta, write=True))
        body = await r.json()
        self.assertEqual(r.status, 200, body)
        self.assertEqual(body["position"]["entry_price"], 80000.0)  # серверная цена

    async def test_duplicate_ticket_idempotent(self):
        t = dict(TICKET, idempotency_key="ticket-xyz")
        r1 = await self.client.post("/api/me/paper/open", json=t, headers=bearer(self.ta, True))
        r2 = await self.client.post("/api/me/paper/open", json=t, headers=bearer(self.ta, True))
        self.assertEqual((r1.status, r2.status), (200, 200))
        self.assertTrue((await r2.json())["replayed"])
        self.assertEqual(len(paper.open_positions(A)), 1)

    async def test_safety_rejection_is_409_with_reason(self):
        r = await self.client.post("/api/me/paper/open", json=dict(TICKET, stop=None),
                                   headers=bearer(self.ta, True))
        self.assertEqual(r.status, 409)
        body = await r.json()
        self.assertEqual(body["code"], se.STOP_REQUIRED)
        self.assertIn("Safety Engine", body["error"])

    async def test_quote_source_unavailable(self):
        from agents.data_agent import DataAgentError

        async def down(_):
            raise DataAgentError("Binance недоступен")
        se._default_fetcher = down
        r = await self.client.post("/api/me/paper/open", json=TICKET,
                                   headers=bearer(self.ta, True))
        self.assertEqual(r.status, 409)
        self.assertEqual((await r.json())["code"], se.DATA_UNAVAILABLE)

    async def test_bad_input_400(self):
        for bad in ({"qty": "nan"}, {"qty": -1}, {"symbol": "../../etc"}, {"side": "x"}):
            r = await self.client.post("/api/me/paper/open", json=dict(TICKET, **bad),
                                       headers=bearer(self.ta, True))
            self.assertEqual(r.status, 400, bad)

    async def test_non_json_body_400(self):
        r = await self.client.post("/api/me/paper/open", data="not json",
                                   headers=bearer(self.ta, True))
        self.assertEqual(r.status, 400)

    async def test_oversized_body_413(self):
        r = await self.client.post("/api/me/paper/open",
                                   json=dict(TICKET, pad="x" * 70_000),
                                   headers=bearer(self.ta, True))
        self.assertEqual(r.status, 413)


# ------------------------------------------------------------------ роли и права

class RoleTests(HttpBase):
    async def test_admin_endpoints_by_role(self):
        tu, ta, to = await self.login(A), await self.login(ADMIN), await self.login(OWNER)
        self.client.session.cookie_jar.clear()
        for path in ("/api/admin/limits", "/api/admin/audit", "/api/admin/rejections"):
            self.assertEqual((await self.client.get(path)).status, 401, path)
            self.assertEqual((await self.client.get(path, headers=bearer(tu))).status, 403, path)
            self.assertEqual((await self.client.get(path, headers=bearer(ta))).status, 200, path)
            self.assertEqual((await self.client.get(path, headers=bearer(to))).status, 200, path)

    async def test_role_reported_from_server(self):
        to = await self.login(OWNER)
        me = await (await self.client.get("/api/me", headers=bearer(to))).json()
        self.assertEqual(me["role"], "owner")

    def test_user_cannot_manage_broker(self):
        for fn in (lambda: broker.set_mode("testnet", actor_id=A),
                   lambda: broker.engage_killswitch(actor_id=A),
                   lambda: broker.set_mode("testnet", actor_id=ADMIN),
                   lambda: broker.engage_killswitch(actor_id=None)):
            with self.assertRaises(broker.BrokerPermissionError):
                fn()
        self.assertEqual(broker.current_mode(), "paper")
        self.assertFalse(broker.is_killed())
        self.assertTrue(any(e["result"] == "denied" for e in audit.recent(10, "access.denied")))

    def test_owner_can_manage_broker(self):
        self.assertEqual(broker.set_mode("testnet", actor_id=OWNER), "testnet")
        broker.engage_killswitch(actor_id=OWNER)
        self.assertTrue(broker.is_killed())

    def test_live_never_by_command(self):
        with self.assertRaises(broker.BrokerError):
            broker.set_mode("live", actor_id=OWNER)
        self.assertNotEqual(broker.current_mode(), "live")

    async def test_user_exchange_order_denied(self):
        broker._set_state("mode", "testnet")
        with self.assertRaises(broker.BrokerPermissionError):
            await broker.place_order(A, "BTCUSDT", "buy", 0.001, 79000, 82000)

    async def test_no_owner_configured_fail_closed(self):
        import os
        os.environ.pop("OWNER_TELEGRAM_IDS", None)
        with self.assertRaises(broker.BrokerPermissionError) as cm:
            broker.engage_killswitch(actor_id=OWNER)
        self.assertIn("OWNER_TELEGRAM_IDS", str(cm.exception))
        self.assertFalse(broker.is_killed())

    async def test_killswitch_blocks_web_ticket(self):
        broker.engage_killswitch(actor_id=OWNER)
        tok = await self.login(A)
        r = await self.client.post("/api/me/paper/open", json=TICKET, headers=bearer(tok, True))
        self.assertEqual(r.status, 409)
        self.assertEqual((await r.json())["code"], se.KILLSWITCH)

    async def test_paper_via_broker_requires_stop_and_limits(self):
        r = await broker.place_order(A, "BTCUSDT", "buy", 0.01, None, None)
        self.assertEqual((r["status"], r["code"]), ("blocked", se.STOP_REQUIRED))


# ------------------------------------------------------------------ нагрузка и ошибки

class LoadTests(HttpBase):
    TM = "/api/timemachine?symbol=BTCUSDT&tf=1h&side=long&entry=80000&stop=79000&target={t}"

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.calls = 0
        self._orig_tm = server.time_machine

        async def slow_tm(*a):
            self.calls += 1
            await asyncio.sleep(0.2)
            return {"fake": True, "args": list(a)}
        server.time_machine = slow_tm
        server._TM_GUARD.__init__(max_concurrent=2, max_queue=1)

    async def asyncTearDown(self):
        server.time_machine = self._orig_tm
        await super().asyncTearDown()

    async def test_identical_heavy_requests_computed_once(self):
        rs = await asyncio.gather(*[
            self.client.get(self.TM.format(t=82000), headers={"X-Forwarded-For": f"10.0.0.{i}"})
            for i in range(3)])
        self.assertEqual([r.status for r in rs], [200, 200, 200])
        self.assertEqual(self.calls, 1)
        r = await self.client.get(self.TM.format(t=82000), headers={"X-Forwarded-For": "10.0.0.9"})
        self.assertTrue((await r.json())["cached"])
        self.assertEqual(self.calls, 1)

    async def test_mass_distinct_heavy_requests_bounded(self):
        rs = await asyncio.gather(*[
            self.client.get(self.TM.format(t=82000 + i),
                            headers={"X-Forwarded-For": f"10.0.1.{i}"}) for i in range(8)])
        st = [r.status for r in rs]
        self.assertEqual(st.count(200), 3)        # 2 считаются + 1 в очереди
        self.assertEqual(st.count(503), 5)        # остальное — «сервер занят», без расчёта
        self.assertEqual(self.calls, 3)

    async def test_rate_limit_heavy_per_ip(self):
        st = []
        for i in range(6):
            r = await self.client.get(self.TM.format(t=83000 + i),
                                      headers={"X-Forwarded-For": "203.0.113.5"})
            st.append(r.status)
        self.assertIn(429, st)
        self.assertLessEqual(st.count(200), 3)    # всплеск 3
        r = [x for x in st if x == 429]
        self.assertTrue(r)
        self.assertTrue(audit.recent(5, "rate_limit"))

    async def test_rate_limit_auth(self):
        st = []
        for _ in range(8):
            r = await self.client.post("/api/auth/webapp", json={"init_data": "x"},
                                       headers=dict(W, **{"X-Forwarded-For": "198.51.100.7"}))
            st.append(r.status)
        self.assertIn(429, st)

    async def test_validation_400(self):
        for q in ("symbol=..%2Fetc&tf=1h", "symbol=BTCUSDT&tf=7y",
                  "symbol=BTCUSDT&tf=1h&side=long&entry=nan&stop=1&target=2"):
            path = "/api/timemachine?" + q if "entry" in q else "/api/ta?" + q
            r = await self.client.get(path)
            self.assertEqual(r.status, 400, q)
        self.assertEqual(self.calls, 0)

    async def test_internal_error_hides_details(self):
        orig = server.analyze

        async def boom(*a):
            raise RuntimeError("SECRET-internal-detail /path/to/file")
        server.analyze = boom
        try:
            r = await self.client.get("/api/ta?symbol=BTCUSDT&tf=1h")
        finally:
            server.analyze = orig
        self.assertEqual(r.status, 500)
        text = await r.text()
        self.assertNotIn("SECRET", text)
        self.assertIn("error_id", text)

    async def test_security_headers(self):
        r = await self.client.get("/api/me")
        self.assertEqual(r.headers.get("X-Content-Type-Options"), "nosniff")
        self.assertEqual(r.headers.get("Cache-Control"), "no-store")


if __name__ == "__main__":
    unittest.main()
