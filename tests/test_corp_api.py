"""Phase 07: HTTP API и SSE-поток событий — авторизация, изоляция, возобновление, пульс, лимиты (без сети)."""
from __future__ import annotations

import asyncio
import json

from corp import api as corp_api
from corp.http import Fetcher
from corp.runtime import Runtime
from tests.corp_fixtures import Clock, FakeNet
from tests.test_http import A, B, OWNER, HttpBase, bearer


def _runtime():
    return Runtime(memory=True, fetcher=Fetcher(sleep=lambda s: None, opener=FakeNet()))


class CorpApiBase(HttpBase):
    extra_env = {"CORP_API_ENABLED": "1"}

    async def asyncSetUp(self):
        self._saved = (corp_api.RUNTIME_FACTORY, corp_api.POLL_S, corp_api.HEARTBEAT_S, corp_api.MAX_STREAM_S)
        corp_api.RUNTIME_FACTORY = _runtime
        corp_api.POLL_S, corp_api.HEARTBEAT_S, corp_api.MAX_STREAM_S = 0.02, 0.1, 1.5
        await super().asyncSetUp()
        self.rt = self.client.server.app["corp"]

    async def asyncTearDown(self):
        await super().asyncTearDown()
        corp_api.RUNTIME_FACTORY, corp_api.POLL_S, corp_api.HEARTBEAT_S, corp_api.MAX_STREAM_S = self._saved

    def emit(self, owner, etype="task.started", agent="data_center.bls_collector"):
        return self.rt.orch.emit(etype, agent, workflow_id="wf_t", task_id="tk_t", owner_user_id=owner,
                                 payload={"name": "t"})

    async def read_sse(self, path, headers=None, until=None, max_events=50, timeout=3.0):
        out = []
        async with self.client.get(path, headers=headers or {}) as r:
            self.assertEqual(r.status, 200, await r.text() if r.status != 200 else "")
            self.assertTrue(r.headers["Content-Type"].startswith("text/event-stream"))
            cur = {}

            async def loop():
                while len(out) < max_events:
                    line = (await r.content.readline()).decode()
                    if not line:
                        return
                    line = line.rstrip("\n")
                    if line == "":
                        if cur.get("event"):
                            out.append(dict(cur))
                            if until and until(out):
                                return
                        cur.clear()
                    elif line.startswith("event: "):
                        cur["event"] = line[7:]
                    elif line.startswith("id: "):
                        cur["id"] = int(line[4:])
                    elif line.startswith("data: "):
                        cur["data"] = json.loads(line[6:])
            try:
                await asyncio.wait_for(loop(), timeout)
            except asyncio.TimeoutError:
                pass
        return out


class AgentsAndEvents(CorpApiBase):
    async def test_disabled_by_default_flag(self):
        self.assertIn("corp", self.client.server.app)                 # в тесте включено флагом CORP_API_ENABLED

    async def test_snapshot_states_from_journal(self):
        r = await self.client.get("/api/agents")
        body = await r.json()
        self.assertEqual(r.status, 200)
        st = {a["agent_id"]: a for a in body["agents"]}
        self.assertEqual(st["intelligence.market_intelligence_director"]["operational_state"], "unavailable")
        self.assertEqual(st["ai_management.ai_director"]["operational_state"], "idle")
        self.assertEqual(st["data_center.bls_collector"]["operational_state"], "idle")
        self.assertTrue(all(a["agent_kind"] != "llm" for a in body["agents"]))
        self.emit(A)                                                   # задача пользователя A
        ta = await self.login(A)
        mine = {a["agent_id"]: a for a in (await (await self.client.get("/api/agents", headers=bearer(ta))).json())
                ["agents"]}
        self.assertEqual(mine["data_center.bls_collector"]["operational_state"], "running")
        self.assertEqual(mine["data_center.bls_collector"]["visual_state"], "at_desk_working")
        self.client.session.cookie_jar.clear()                         # гость: без cookie сессии
        guest = {a["agent_id"]: a for a in (await (await self.client.get("/api/agents")).json())["agents"]}
        self.assertEqual(guest["data_center.bls_collector"]["operational_state"], "idle")   # чужое не видно

    async def test_events_isolation_rest(self):
        self.emit(A)
        self.emit(B)
        ta, tb = await self.login(A), await self.login(B)
        ea = (await (await self.client.get("/api/events?since=0", headers=bearer(ta))).json())["events"]
        eb = (await (await self.client.get("/api/events?since=0&agent=data_center.bls_collector",
                                           headers=bearer(tb))).json())["events"]
        self.assertEqual({e["owner_user_id"] for e in ea}, {A})
        self.assertEqual({e["owner_user_id"] for e in eb}, {B})
        self.client.session.cookie_jar.clear()
        self.assertEqual((await (await self.client.get("/api/events")).json())["events"], [])   # гость
        r = await self.client.get("/api/events?agent=bad agent")
        self.assertEqual(r.status, 400)

    async def test_owner_only_endpoints(self):
        self.assertEqual((await self.client.get("/api/corp/overview")).status, 401)
        ta = await self.login(A)
        self.assertEqual((await self.client.get("/api/corp/overview", headers=bearer(ta))).status, 403)
        r = await self.client.post("/api/corp/research", headers=bearer(ta, write=True), json={})
        self.assertEqual(r.status, 403)
        to = await self.login(OWNER)
        ov = await (await self.client.get("/api/corp/overview", headers=bearer(to))).json()
        self.assertEqual(ov["costs"]["usd"], 0.0)
        self.assertIn("sources", ov)

    async def test_owner_runs_research_and_cancel_and_toggle(self):
        to = await self.login(OWNER)
        h = {**bearer(to, write=True), "X-Idempotency-Key": "k-1"}
        r = await self.client.post("/api/corp/research", headers=h, json={"kind": "macro_brief"})
        body = await r.json()
        self.assertEqual(r.status, 200, body)
        wf = body["workflow_id"]
        dup = await (await self.client.post("/api/corp/research", headers=h, json={})).json()
        self.assertTrue(dup["duplicate"])
        for _ in range(100):
            w = (await (await self.client.get(f"/api/corp/workflows/{wf}", headers=bearer(to))).json())["workflow"]
            if w["status"] != "running":
                break
            await asyncio.sleep(0.05)
        self.assertEqual(w["status"], "succeeded")
        ta = await self.login(A)
        self.assertEqual((await self.client.get(f"/api/corp/workflows/{wf}", headers=bearer(ta))).status, 404)
        r = await self.client.post("/api/corp/agents/risk.risk_manager/enabled", headers=bearer(to, write=True),
                                   json={"enabled": False})
        self.assertEqual(r.status, 409)                                 # критическую службу выключить нельзя
        r = await self.client.post("/api/corp/agents/data_center.eurostat_collector/enabled",
                                   headers=bearer(to, write=True), json={"enabled": False})
        self.assertEqual(r.status, 200)
        r = await self.client.post("/api/corp/research", headers=bearer(to, write=True), json={"kind": "trade"})
        self.assertEqual(r.status, 400)

    async def test_owner_button_does_not_start_same_job_twice(self):
        # двойной клик: у каждого клика свой ключ идемпотентности, но второе такое же задание не создаётся,
        # пока первое выполняется (раньше два trading_research работали параллельно)
        to = await self.login(OWNER)
        rt = self.client.server.app["corp"]
        from unittest import mock
        with mock.patch.object(rt, "drain", lambda *a, **k: None):        # первое задание остаётся «running»
            r1 = await (await self.client.post("/api/corp/research", json={"kind": "macro_brief"},
                                               headers={**bearer(to, write=True), "X-Idempotency-Key": "c-1"})).json()
            r2 = await (await self.client.post("/api/corp/research", json={"kind": "macro_brief"},
                                               headers={**bearer(to, write=True), "X-Idempotency-Key": "c-2"})).json()
            r3 = await (await self.client.post("/api/corp/research", json={"kind": "news_scan"},
                                               headers={**bearer(to, write=True), "X-Idempotency-Key": "c-3"})).json()
        self.assertFalse(r1["duplicate"])
        self.assertEqual((r2["duplicate"], r2["workflow_id"], r2["reason"]), (True, r1["workflow_id"], "already_running"))
        self.assertFalse(r3["duplicate"], "другой вид задания не блокируется")
        running = [w for w in rt.orch.workflows(is_owner=True) if w["kind"] == "macro_brief" and w["status"] == "running"]
        self.assertEqual(len(running), 1)

    async def test_agent_enabled_requires_json_boolean(self):
        # раньше bool("false") == True: строка "false" ВКЛЮЧАЛА агента. Теперь только true/false JSON.
        to = await self.login(OWNER)
        url = "/api/corp/agents/data_center.eurostat_collector/enabled"
        r = await self.client.post(url, headers=bearer(to, write=True), json={"enabled": False})
        self.assertEqual(r.status, 200)
        r = await self.client.post(url, headers=bearer(to, write=True), json={"enabled": "false"})
        self.assertEqual(r.status, 400)
        ag = {a["agent_id"]: a for a in (await (await self.client.get("/api/agents", headers=bearer(to))).json())["agents"]}
        self.assertFalse(ag["data_center.eurostat_collector"]["enabled"])  # агент остался выключенным

    async def test_owner_global_panel(self):
        self.assertEqual((await self.client.get("/api/owner/global")).status, 401)
        ta = await self.login(A)
        self.assertEqual((await self.client.get("/api/owner/global", headers=bearer(ta))).status, 403)
        to = await self.login(OWNER)
        r = await self.client.get("/api/owner/global", headers=bearer(to))
        body = await r.json()
        self.assertEqual(r.status, 200, body)
        self.assertEqual(r.headers["Cache-Control"], "no-store, private")
        m = body["markets"]
        self.assertEqual(m["equities"]["status"], "unavailable")              # нет источника — явная отметка
        self.assertTrue(m["indices"]["reason"])
        self.assertEqual(m["fixed_income"]["status"], "no_data")              # ещё не собирали
        self.assertEqual(body["intermarket"]["status"], "no_data")
        self.assertEqual(body["corporation"]["llm_agents"], 0)
        page = await self.client.get("/owner/global")
        html = await page.text()
        self.assertEqual(page.status, 200)
        self.assertIn("/api/owner/global", html)
        for w in ("покупай", "продавай", "входи", "сигнал"):
            self.assertNotIn(w, html.lower())

    async def test_3d_finance_read_only_owner_without_market_data(self):
        self.assertEqual((await self.client.get("/api/3d/finance")).status, 401)
        ta = await self.login(A)
        self.assertEqual((await self.client.get("/api/3d/finance", headers=bearer(ta))).status, 403)
        to = await self.login(OWNER)
        r = await self.client.get("/api/3d/finance", headers=bearer(to))
        body = await r.json()
        self.assertEqual(r.status, 200, body)
        self.assertEqual(body["contract"], "cp-3d-finance/1")
        self.assertEqual(body["trading_permission"], "none")
        self.assertEqual(body["staff"]["llm_agents"], 0)
        raw = json.dumps(body)
        for banned in ("entry_price", "exit_price", "series", "quotes", "bids", "asks", "\"symbol\""):
            self.assertNotIn(banned, raw)
        self.assertIn("arbitrage_watch", {c["kind"] for c in body["owner_commands"]})
        self.assertEqual([c["contour"] for c in body["contours"]],
                         ["internal_paper", "experimental", "mt5_demo", "alpaca_paper"])
        self.assertFalse(any(c["real_money"] for c in body["contours"]))
        self.assertEqual((await self.client.post("/api/3d/finance", headers=bearer(to, write=True))).status, 405)

    async def test_command_center_page(self):
        r = await self.client.get("/owner/command")
        self.assertEqual(r.status, 200)
        html = await r.text()
        self.assertIn("/api/events/stream", html)
        self.assertNotIn("http://", html.replace("http://www.w3.org", ""))
        for w in ("покупай", "продавай", "входи", "сигнал"):
            self.assertNotIn(w, html.lower())


class Stream(CorpApiBase):
    async def test_snapshot_then_events_and_resume_without_duplicates(self):
        self.emit(A)
        ta = await self.login(A)
        got = await self.read_sse("/api/events/stream", bearer(ta), until=lambda o: len(o) >= 2)
        self.assertEqual([e["event"] for e in got[:2]], ["hello", "snapshot"])
        snap_seq = got[1]["id"]
        self.emit(A, "task.succeeded")
        self.emit(B)                                                    # чужое не должно прийти
        self.emit(A, "task.started")
        got = await self.read_sse(f"/api/events/stream?since={snap_seq}", bearer(ta),
                                  until=lambda o: sum(e["event"] == "agent_event" for e in o) >= 2)
        evs = [e for e in got if e["event"] == "agent_event"]
        self.assertEqual([e["data"]["type"] for e in evs], ["task.succeeded", "task.started"])
        self.assertTrue(all(e["data"]["owner_user_id"] == A for e in evs))
        last = evs[0]["id"]                                              # обрыв после первого события
        again = await self.read_sse("/api/events/stream", {**bearer(ta), "Last-Event-ID": str(last)},
                                    until=lambda o: any(e["event"] == "agent_event" for e in o))
        ids = [e["id"] for e in again if e["event"] == "agent_event"]
        self.assertEqual(ids, [evs[1]["id"]])                            # без потерь и без дублей

    async def test_explicit_since_zero_replays_from_start(self):
        self.emit(A)
        self.emit(A, "task.succeeded")
        ta = await self.login(A)
        got = await self.read_sse("/api/events/stream?since=0", bearer(ta),
                                  until=lambda o: sum(e["event"] == "agent_event" for e in o) >= 2)
        self.assertNotIn("snapshot", [e["event"] for e in got])         # курсор задан — снимка нет, только повтор
        self.assertEqual([e["data"]["type"] for e in got if e["event"] == "agent_event"],
                         ["task.started", "task.succeeded"])

    async def test_heartbeat_and_guest_public_only(self):
        self.emit(A)
        self.client.session.cookie_jar.clear()
        got = await self.read_sse("/api/events/stream?since=1", until=lambda o: any(e["event"] == "heartbeat"
                                                                                    for e in o))
        self.assertTrue(any(e["event"] == "heartbeat" for e in got))
        self.assertFalse(any(e["event"] == "agent_event" for e in got))   # гость не видит события пользователей
        hb = [e for e in got if e["event"] == "heartbeat"][0]["data"]
        self.assertGreaterEqual(hb["cursor"], 1)                          # курсор продвинулся через пропуски

    async def test_new_event_wakes_stream_before_poll_interval(self):
        """Запись в журнал будит поток сразу; опрос раз в POLL_S — только запасной путь."""
        import threading
        import time as _t
        corp_api.POLL_S = 5.0
        corp_api.HEARTBEAT_S = 30
        ta = await self.login(A)
        head = self.rt.journal.head_seq()
        sent = {}

        def later():
            _t.sleep(0.5)
            sent["t"] = _t.monotonic()
            self.emit(A)
        threading.Thread(target=later).start()
        got = await self.read_sse(f"/api/events/stream?since={head}", bearer(ta),
                                  until=lambda o: any(e["event"] == "agent_event" for e in o), timeout=4)
        self.assertTrue(any(e["event"] == "agent_event" for e in got))
        self.assertLess(_t.monotonic() - sent["t"], 2.0)

    async def test_hello_reports_protocol_and_scope(self):
        """Первое событие потока — hello: версия протокола и уровень доступа (истёкшая сессия = guest, видно сразу)."""
        self.client.session.cookie_jar.clear()
        got = await self.read_sse("/api/events/stream", until=lambda o: True)
        self.assertEqual(got[0]["event"], "hello")
        self.assertEqual(got[0]["data"]["protocol"], "cp-events/1")
        self.assertEqual(got[0]["data"]["scope"], "guest")
        self.assertIsNone(got[0]["data"]["since"])
        ta = await self.login(A)
        got = await self.read_sse("/api/events/stream?since=0", bearer(ta), until=lambda o: True)
        self.assertEqual((got[0]["data"]["scope"], got[0]["data"]["since"]), ("user", 0))
        to = await self.login(OWNER)
        got = await self.read_sse("/api/events/stream", bearer(to), until=lambda o: len(o) >= 2)
        self.assertEqual(got[0]["data"]["scope"], "owner")
        self.assertEqual((got[1]["event"], got[1]["data"]["scope"]), ("snapshot", "owner"))

    async def test_resync_after_retention(self):
        for _ in range(3):
            self.emit(A)
        self.rt.journal.max_rows = 1
        self.assertEqual(self.rt.journal.prune(), 2)
        ta = await self.login(A)
        got = await self.read_sse("/api/events/stream?since=1", bearer(ta), until=lambda o: o[-1]["event"] != "hello")
        self.assertEqual(got[0]["event"], "hello")
        self.assertEqual(got[1]["event"], "resync")

    async def test_stream_connection_limit(self):
        ta = await self.login(A)
        r1 = await self.client.get("/api/events/stream?since=0", headers=bearer(ta))
        r2 = await self.client.get("/api/events/stream?since=0", headers=bearer(ta))
        r3 = await self.client.get("/api/events/stream?since=0", headers=bearer(ta))
        self.assertEqual((r1.status, r2.status, r3.status), (200, 200, 429))
        r1.close()
        r2.close()
        r3.close()
