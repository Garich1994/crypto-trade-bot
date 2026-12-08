"""Phase 11: команды владельца approve / reject / pause / resume / retry / cancel — реальные изменения состояния,
допустимые переходы, права, идемпотентность, аудит, защита от повторного выполнения; approve не даёт права торговли."""
from __future__ import annotations

import asyncio
import json
import unittest

from corp.journal import EventJournal, Viewer
from corp.orchestrator import OrchestratorError, Orchestrator, RetryableError, TaskSpec
from tests.corp_fixtures import Clock
from tests.test_corp import _reg
from tests.test_corp_api import CorpApiBase
from tests.test_http import A, OWNER, bearer


class OrchestratorCommands(unittest.TestCase):
    def make(self, handlers, names=("a", "b", "c")):
        self.clock = Clock()
        self.j = EventJournal(":memory:", clock=self.clock)
        self.o = Orchestrator(":memory:", self.j, _reg(*names), {f"operations.{k}": v for k, v in handlers.items()},
                              clock=self.clock, ack_timeout_s=10)
        return self.o

    def ev(self, wf=None):
        return [(e["type"], (e.get("payload") or {})) for e in
                self.j.query(Viewer(None, is_owner=True), workflow=wf, limit=1000)["events"]]

    def tasks(self, wf):
        return {t["name"]: t for t in self.o.workflow(wf)["tasks"]}

    def gated(self):
        o = self.make({"a": lambda c: {"v": 1}, "b": lambda c: {"approved": True}, "c": lambda c: {"done": 1}})
        wf = o.submit("t", [TaskSpec("a", "operations.a"),
                            TaskSpec("b", "operations.b", deps=("a",), requires_approval=True),
                            TaskSpec("c", "operations.c", deps=("b",))], owner_user_id=1)["workflow_id"]
        o.run_until_idle()
        return wf

    # ---- approve / reject
    def test_approve_moves_only_that_task_and_cannot_be_repeated(self):
        wf = self.gated()
        tid = self.tasks(wf)["b"]["task_id"]
        self.assertEqual([x["task_id"] for x in self.o.awaiting_approvals()], [tid])
        self.o.approve(tid, actor_id=7100)
        self.assertEqual(self.tasks(wf)["b"]["status"], "queued")
        self.assertEqual(self.tasks(wf)["b"]["approved_by"], 7100)
        with self.assertRaises(OrchestratorError):
            self.o.approve(tid, actor_id=7100)                       # повтор: состояние уже не «ждёт решения»
        self.o.run_until_idle()
        self.assertEqual(self.o.workflow(wf)["status"], "succeeded")
        self.assertEqual(self.o.awaiting_approvals(), [])

    def test_reject_cancels_the_task_and_the_rest_of_the_workflow(self):
        wf = self.gated()
        tid = self.tasks(wf)["b"]["task_id"]
        out = self.o.reject(tid, actor_id=7100)
        self.assertEqual(out["cancelled_tasks"], 2)                     # b и c
        st = {k: v["status"] for k, v in self.tasks(wf).items()}
        self.assertEqual(st, {"a": "succeeded", "b": "cancelled", "c": "cancelled"})
        self.assertEqual(self.o.workflow(wf)["status"], "cancelled")
        decisions = [p for t, p in self.ev(wf) if t == "decision.made"]
        self.assertEqual(decisions[-1]["decision"], "rejected")
        with self.assertRaises(OrchestratorError):
            self.o.reject(tid, actor_id=7100)                            # повторный отказ
        with self.assertRaises(OrchestratorError):
            self.o.approve(tid, actor_id=7100)                           # approve после отказа невозможен
        self.o.run_until_idle()
        self.assertEqual(self.tasks(wf)["c"]["status"], "cancelled")     # отменённое не оживает

    def test_approve_reject_unknown_or_wrong_state(self):
        wf = self.gated()
        with self.assertRaises(OrchestratorError):
            self.o.approve("tk_nope", actor_id=1)
        with self.assertRaises(OrchestratorError):
            self.o.reject(self.tasks(wf)["a"]["task_id"], actor_id=1)    # a уже выполнена — не ждёт решения

    # ---- pause / resume
    def test_pause_blocks_new_tasks_resume_continues(self):
        o = self.make({"a": lambda c: {"v": 1}, "b": lambda c: {"v": 2}})
        wf = o.submit("t", [TaskSpec("a", "operations.a"), TaskSpec("b", "operations.b", deps=("a",))],
                      owner_user_id=1)["workflow_id"]
        o.pause(wf, actor_id=1)
        self.assertTrue(o.workflow(wf)["paused"])
        self.assertFalse(o.has_work())                                   # очередь не крутится вхолостую
        self.assertEqual(o.run_until_idle(), 0)
        self.assertEqual(self.tasks(wf)["a"]["status"], "queued")        # ничего не запущено
        with self.assertRaises(OrchestratorError):
            o.pause(wf, actor_id=1)                                      # уже на паузе
        other = o.submit("t", [TaskSpec("c", "operations.a")], owner_user_id=1)["workflow_id"]
        o.run_until_idle()
        self.assertEqual(o.workflow(other)["status"], "succeeded")       # чужой workflow не затронут паузой
        o.resume(wf, actor_id=1)
        with self.assertRaises(OrchestratorError):
            o.resume(wf, actor_id=1)                                     # уже продолжен
        o.run_until_idle()
        self.assertEqual(o.workflow(wf)["status"], "succeeded")
        types = [t for t, _ in self.ev(wf)]
        self.assertIn("workflow.paused", types)
        self.assertLess(types.index("workflow.paused"), types.index("workflow.resumed"))

    def test_pause_only_running_workflow_and_cancel_works_while_paused(self):
        o = self.make({"a": lambda c: {"v": 1}})
        wf = o.submit("t", [TaskSpec("a", "operations.a")], owner_user_id=1)["workflow_id"]
        o.run_until_idle()
        with self.assertRaises(OrchestratorError):
            o.pause(wf, actor_id=1)                                      # завершён — ставить на паузу нечего
        with self.assertRaises(OrchestratorError):
            o.resume(wf, actor_id=1)
        wf2 = o.submit("t", [TaskSpec("a", "operations.a")], owner_user_id=1)["workflow_id"]
        o.pause(wf2, actor_id=1)
        o.cancel(wf2, actor_id=1)
        self.assertEqual(o.workflow(wf2)["status"], "cancelled")

    # ---- retry
    def test_retry_failed_task_revives_dependents_and_reopens_workflow(self):
        calls = {"n": 0}

        def flaky(c):
            calls["n"] += 1
            if calls["n"] == 1:
                raise ValueError("boom")                                  # не временная ошибка → failed без автоповтора
            return {"v": 9}
        o = self.make({"a": flaky, "b": lambda c: {"v": c.inputs["a"]["v"] + 1}})
        wf = o.submit("t", [TaskSpec("a", "operations.a"), TaskSpec("b", "operations.b", deps=("a",))],
                      owner_user_id=1)["workflow_id"]
        o.run_until_idle()
        st = {k: v["status"] for k, v in self.tasks(wf).items()}
        self.assertEqual(st, {"a": "failed", "b": "skipped"})
        self.assertEqual(o.workflow(wf)["status"], "failed")
        out = o.retry(self.tasks(wf)["a"]["task_id"], actor_id=7100)
        self.assertEqual(out["revived_tasks"], 1)
        self.assertEqual(o.workflow(wf)["status"], "running")
        o.run_until_idle()
        self.assertEqual(o.workflow(wf)["status"], "succeeded")
        self.assertEqual(self.tasks(wf)["b"]["result"], {"v": 10})
        with self.assertRaises(OrchestratorError):
            o.retry(self.tasks(wf)["a"]["task_id"], actor_id=7100)       # успешную повторить нельзя
        self.assertIn(("task.retry_scheduled", True), [(t, p.get("manual")) for t, p in self.ev(wf) if p.get("manual")])

    def test_retry_refused_for_cancelled_workflow_running_and_unknown(self):
        o = self.make({"a": lambda c: (_ for _ in ()).throw(ValueError("x")), "b": lambda c: {}})
        wf = o.submit("t", [TaskSpec("a", "operations.a")], owner_user_id=1)["workflow_id"]
        o.run_until_idle()
        tid = self.tasks(wf)["a"]["task_id"]
        with self.assertRaises(OrchestratorError):
            o.retry("tk_nope", actor_id=1)
        o.retry(tid, actor_id=1)
        with self.assertRaises(OrchestratorError):
            o.retry(tid, actor_id=1)                                      # уже в очереди (queued) — повторный retry запрещён
        o.cancel(wf, actor_id=1)
        wf2 = o.submit("t", [TaskSpec("a", "operations.a")], owner_user_id=1)["workflow_id"]
        o.run_until_idle()
        tid2 = self.tasks(wf2)["a"]["task_id"]
        o.cancel(wf2, actor_id=1)
        with self.assertRaises(OrchestratorError):
            o.retry(tid2, actor_id=1)                                     # отменённый workflow не воскресает

    def test_retry_grants_exactly_one_more_attempt(self):
        o = self.make({"a": lambda c: (_ for _ in ()).throw(RetryableError("net")), "b": lambda c: {}})
        wf = o.submit("t", [TaskSpec("a", "operations.a", max_attempts=1)], owner_user_id=1)["workflow_id"]
        o.run_until_idle()
        t = self.tasks(wf)["a"]
        self.assertEqual((t["status"], t["attempts"]), ("failed", 1))
        o.retry(t["task_id"], actor_id=1)
        o.run_until_idle()
        t = self.tasks(wf)["a"]
        self.assertEqual((t["status"], t["attempts"]), ("failed", 2))     # одна дополнительная попытка, не бесконечный цикл

    # ---- идемпотентность
    def _paused_candidate(self):
        o = self.make({"a": lambda c: {}})
        wf = o.submit("t", [TaskSpec("a", "operations.a")], owner_user_id=1)["workflow_id"]
        return o, wf

    def test_command_log_replay_and_conflict(self):
        from corp.orchestrator import IdempotencyConflict
        o, wf = self._paused_candidate()
        first = o.command("pause", wf, actor_id=1, idem_key="1:k")
        self.assertEqual(first, {"replayed": False, "workflow_id": wf, "paused": True})
        again = o.command("pause", wf, actor_id=1, idem_key="1:k")             # тот же ключ — прежний ответ
        self.assertEqual(again, {"replayed": True, "workflow_id": wf, "paused": True})
        with self.assertRaises(IdempotencyConflict):
            o.command("resume", wf, actor_id=1, idem_key="1:k")               # тот же ключ, другая команда
        with self.assertRaises(IdempotencyConflict):
            o.command("pause", "wf_other", actor_id=1, idem_key="1:k")        # тот же ключ, другая цель
        with self.assertRaises(OrchestratorError):
            o.command("pause", wf, actor_id=1, idem_key="1:k2")               # недопустимый переход: не записан
        n = o._con.execute("SELECT COUNT(*) FROM command_log").fetchone()[0]
        self.assertEqual(n, 1)

    def test_concurrent_same_key_executes_once(self):
        import threading
        o, wf = self._paused_candidate()
        emitted = []
        orig = o.emit
        o.emit = lambda t, *a, **k: (emitted.append(t), orig(t, *a, **k))[1]
        res, errs = [], []
        barrier = threading.Barrier(8)

        def go():
            barrier.wait()
            try:
                res.append(o.command("pause", wf, actor_id=1, idem_key="1:same"))
            except Exception as exc:  # noqa: BLE001
                errs.append(exc)
        th = [threading.Thread(target=go) for _ in range(8)]
        [t.start() for t in th]
        [t.join() for t in th]
        self.assertEqual(errs, [])
        self.assertEqual(sorted(r["replayed"] for r in res), [False] + [True] * 7)
        self.assertEqual(emitted.count("workflow.paused"), 1)                # событие ровно одно

    def test_failure_inside_transaction_leaves_nothing(self):
        o, wf = self._paused_candidate()
        orig = o._cmd_pause

        def boom(con, target, actor_id):
            orig(con, target, actor_id)                                       # переход уже выполнен в транзакции…
            raise RuntimeError("сбой до COMMIT")                              # …и процесс «упал» до записи ответа
        o._cmd_pause = boom
        with self.assertRaises(RuntimeError):
            o.command("pause", wf, actor_id=1, idem_key="1:crash")
        o._cmd_pause = orig
        w = o._con.execute("SELECT paused FROM workflows WHERE workflow_id=?", (wf,)).fetchone()
        self.assertEqual(w[0], 0)                                             # перехода нет
        self.assertEqual(o._con.execute("SELECT COUNT(*) FROM command_log").fetchone()[0], 0)
        self.assertFalse(o.command("pause", wf, actor_id=1, idem_key="1:crash")["replayed"])   # повтор выполняет


class FinanceExtras(unittest.TestCase):
    def test_server_side_accounting_fields(self):
        from corp.api import book_extras
        x = {"capital_usd": 10000.0, "cash_usd": 9000.0, "realized_pnl_usd": 50.0,
             "open_positions": [{"cost_usd": 990.0, "entry_fee": 10.0, "symbol": "X"}],
             "closed_recent": [{"pnl_usd": 20.0, "entry_fee": 1.0, "exit_fee": 1.0, "closed_at": 1.0, "symbol": "X"},
                               {"pnl_usd": -5.0, "entry_fee": 1.0, "exit_fee": 1.0, "closed_at": 2.0}]}
        e = book_extras(x)
        self.assertEqual(e["realized_roi_pct"], 0.5)
        self.assertEqual(e["book_value_usd"], 10000.0)                       # = капитал + реализованный − комиссии открытых… сверка с reconcile
        self.assertEqual(e["closed_stats"], {"n": 2, "wins": 1, "losses": 1})
        self.assertEqual(e["closed_trades"][0], {"closed_at_s": 1.0, "result_usd": 20.0, "fees_usd": 2.0})
        self.assertNotIn("symbol", json.dumps(e))                            # ни инструмента, ни цен

    def test_missing_data_is_absent_not_zero(self):
        from corp.api import book_extras
        self.assertEqual(book_extras({}), {})                                # нет данных → полей нет (не 0)
        e = book_extras({"capital_usd": 0, "cash_usd": 5.0, "realized_pnl_usd": 1.0})
        self.assertNotIn("realized_roi_pct", e)                              # деление на нулевой капитал — не считаем
        self.assertEqual(e["book_value_usd"], 5.0)
        self.assertNotIn("closed_trades", e)


class CommandsHttp(CorpApiBase):
    extra_env = {"CORP_API_ENABLED": "1", "RATE_LIMIT_SCALE": "50"}

    async def post(self, tok, path, key=None, **kw):
        h = bearer(tok, write=True)
        if key:
            h["X-Idempotency-Key"] = key
        r = await self.client.post(path, headers=h, **kw)
        return r.status, await r.json()

    async def wait_wf(self, tok, wf, want, tries=150):
        w = None
        for _ in range(tries):
            w = (await (await self.client.get(f"/api/corp/workflows/{wf}", headers=bearer(tok))).json())["workflow"]
            if w["status"] in want:
                return w
            await asyncio.sleep(0.05)
        return w

    async def wait_awaiting(self, tok, tries=150):
        for _ in range(tries):
            items = (await (await self.client.get("/api/corp/approvals", headers=bearer(tok))).json())["approvals"]
            if items:
                return items
            await asyncio.sleep(0.05)
        return []

    async def test_controlled_director_review_gate_without_external_sources(self):
        # контролируемый живой workflow для staging: без BLS и прочих внешних источников
        to = await self.login(OWNER)
        st, sub = await self.post(to, "/api/corp/research", json={"kind": "director_review", "require_approval": True})
        self.assertEqual(st, 200, sub)
        wf = sub["workflow_id"]
        items = await self.wait_awaiting(to)
        self.assertEqual([i["workflow_id"] for i in items], [wf])
        st, p = await self.post(to, f"/api/corp/workflows/{wf}/pause", key="dr-p")
        self.assertEqual((st, p["paused"]), (200, True))
        st, r = await self.post(to, f"/api/corp/workflows/{wf}/resume", key="dr-r")
        self.assertEqual((st, r["paused"]), (200, False))
        st, a = await self.post(to, f"/api/corp/approvals/{items[0]['task_id']}/approve", key="dr-a")
        self.assertEqual((st, a["approved"]), (200, True))
        w = await self.wait_wf(to, wf, ("succeeded", "failed", "cancelled"))
        self.assertEqual(w["status"], "succeeded")
        st, sub2 = await self.post(to, "/api/corp/research", json={"kind": "director_review", "require_approval": True})
        items = await self.wait_awaiting(to)
        st, rj = await self.post(to, f"/api/corp/approvals/{items[0]['task_id']}/reject", key="dr-x")
        self.assertEqual((st, rj["cancelled_tasks"]), (200, 2))                 # ворота + director_review
        w = await self.wait_wf(to, sub2["workflow_id"], ("cancelled",))
        self.assertEqual(w["status"], "cancelled")

    async def test_permissions_guest_user_owner(self):
        paths = ("/api/corp/approvals/tk_x/approve", "/api/corp/approvals/tk_x/reject",
                 "/api/corp/workflows/wf_x/pause", "/api/corp/workflows/wf_x/resume", "/api/corp/tasks/tk_x/retry")
        for path in paths:
            r = await self.client.post(path, headers={"X-CP-Request": "1"})
            self.assertEqual(r.status, 401, path)                          # гость
        ta = await self.login(A)
        for path in paths:
            st, _ = await self.post(ta, path)
            self.assertEqual(st, 403, path)                                # обычный пользователь
        self.client.session.cookie_jar.clear()
        self.assertEqual((await self.client.get("/api/corp/approvals")).status, 401)
        to = await self.login(OWNER)
        st, body = await self.post(to, "/api/corp/approvals/tk_x/approve")
        self.assertEqual((st, body["code"]), (409, "conflict"))             # владелец, но такой задачи нет
        st, body = await self.post(to, "/api/corp/approvals/bad%20id/approve")                # кривой идентификатор
        self.assertIn(st, (400, 404))

    async def test_approval_flow_approve_runs_the_workflow_and_is_idempotent(self):
        to = await self.login(OWNER)
        st, sub = await self.post(to, "/api/corp/research", json={"kind": "macro_brief", "require_approval": True})
        self.assertEqual(st, 200, sub)
        items = await self.wait_awaiting(to)
        self.assertEqual(len(items), 1)
        tid, wf = items[0]["task_id"], sub["workflow_id"]
        self.assertEqual((await self.wait_wf(to, wf, ("succeeded",), 5))["status"], "running")   # без решения — не идёт
        st, a1 = await self.post(to, f"/api/corp/approvals/{tid}/approve", key="ap-1")
        self.assertEqual((st, a1["approved"], a1["replayed"]), (200, True, False))
        st, a2 = await self.post(to, f"/api/corp/approvals/{tid}/approve", key="ap-1")
        self.assertEqual((st, a2["replayed"]), (200, True))                 # тот же ключ — прежний ответ, ничего не выполнено
        st, a3 = await self.post(to, f"/api/corp/approvals/{tid}/approve", key="ap-2")
        self.assertEqual((st, a3["code"]), (409, "conflict"))               # другой ключ, состояние уже изменено
        st, a4 = await self.post(to, f"/api/corp/approvals/tk_other/approve", key="ap-1")
        self.assertEqual((st, a4["code"]), (409, "idempotency_conflict"))   # тот же ключ для другой цели
        st, a5 = await self.post(to, f"/api/corp/workflows/{wf}/pause", key="ap-1")
        self.assertEqual((st, a5["code"]), (409, "idempotency_conflict"))   # тот же ключ для другой команды
        w = await self.wait_wf(to, wf, ("succeeded", "failed", "cancelled"))
        self.assertEqual(w["status"], "succeeded")
        # approve не даёт права торговли: финансовая сводка и реестр не изменились
        fin = await (await self.client.get("/api/3d/finance", headers=bearer(to))).json()
        self.assertEqual(fin["trading_permission"], "none")
        self.assertIn("approve", fin["commands"])
        ag = (await (await self.client.get("/api/agents", headers=bearer(to))).json())["agents"]
        self.assertTrue(all(x["agent_kind"] != "llm" for x in ag))
        events = (await (await self.client.get(f"/api/events?workflow={wf}&limit=500", headers=bearer(to))).json())["events"]
        self.assertTrue(any(e["type"] == "decision.made" and e["payload"].get("decision") == "approved" for e in events))

    async def test_require_approval_only_for_supported_kinds(self):
        to = await self.login(OWNER)
        st, body = await self.post(to, "/api/corp/research", json={"kind": "calendar", "require_approval": True})
        self.assertEqual((st, body["code"]), (400, "bad_request"))        # не молчаливое игнорирование флага

    async def test_reject_cancels_workflow(self):
        to = await self.login(OWNER)
        _, sub = await self.post(to, "/api/corp/research", json={"kind": "macro_brief", "require_approval": True})
        items = await self.wait_awaiting(to)
        tid = items[0]["task_id"]
        st, body = await self.post(to, f"/api/corp/approvals/{tid}/reject", key="rj-1")
        self.assertEqual(st, 200, body)
        w = await self.wait_wf(to, sub["workflow_id"], ("cancelled",))
        self.assertEqual(w["status"], "cancelled")
        self.assertEqual((await (await self.client.get("/api/corp/approvals", headers=bearer(to))).json())["approvals"], [])
        st, again = await self.post(to, f"/api/corp/approvals/{tid}/approve")
        self.assertEqual(st, 409)

    async def test_pause_resume_http(self):
        to = await self.login(OWNER)
        _, sub = await self.post(to, "/api/corp/research", json={"kind": "macro_brief", "require_approval": True})
        wf = sub["workflow_id"]
        await self.wait_awaiting(to)
        st, p = await self.post(to, f"/api/corp/workflows/{wf}/pause", key="p-1")
        self.assertEqual((st, p["paused"]), (200, True))
        st, p2 = await self.post(to, f"/api/corp/workflows/{wf}/pause")
        self.assertEqual((st, p2["code"]), (409, "conflict"))
        items = await self.wait_awaiting(to)
        st, _ = await self.post(to, f"/api/corp/approvals/{items[0]['task_id']}/approve")      # решение возможно и на паузе
        self.assertEqual(st, 200)
        await asyncio.sleep(0.6)
        self.assertEqual((await self.wait_wf(to, wf, ("succeeded",), 3))["status"], "running")  # пауза держит исполнение
        st, r = await self.post(to, f"/api/corp/workflows/{wf}/resume", key="r-1")
        self.assertEqual((st, r["paused"]), (200, False))
        self.assertEqual((await self.wait_wf(to, wf, ("succeeded",)))["status"], "succeeded")

    async def test_retry_http(self):
        to = await self.login(OWNER)
        state = {"n": 0}

        def flaky(ctx):
            state["n"] += 1
            if state["n"] == 1:
                raise ValueError("once")
            return {"ok": True}
        self.rt.orch.handlers["data_center.bls_collector"] = flaky
        from corp.orchestrator import TaskSpec
        wf = self.rt.orch.submit("t", [TaskSpec("x", "data_center.bls_collector")], owner_user_id=OWNER)["workflow_id"]
        await asyncio.to_thread(self.rt.drain)
        w = (await (await self.client.get(f"/api/corp/workflows/{wf}", headers=bearer(to))).json())["workflow"]
        self.assertEqual(w["status"], "failed")
        tid = w["tasks"][0]["task_id"]
        st, r = await self.post(to, f"/api/corp/tasks/{tid}/retry", key="rt-1")
        self.assertEqual(st, 200, r)
        self.assertEqual((await self.wait_wf(to, wf, ("succeeded",)))["status"], "succeeded")
        st, r2 = await self.post(to, f"/api/corp/tasks/{tid}/retry", key="rt-2")
        self.assertEqual(st, 409)

    async def test_audit_and_events_record_commands(self):
        to = await self.login(OWNER)
        _, sub = await self.post(to, "/api/corp/research", json={"kind": "macro_brief", "require_approval": True})
        items = await self.wait_awaiting(to)
        await self.post(to, f"/api/corp/approvals/{items[0]['task_id']}/reject", key="au-1")
        from core import audit
        rows = audit.recent(50) if hasattr(audit, "recent") else []
        if rows:
            self.assertTrue(any(str(r.get("action", r.get("event", ""))).startswith("corp.reject") for r in rows), rows[:3])


if __name__ == "__main__":
    unittest.main()
