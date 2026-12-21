"""Phase 07: журнал событий, реестр агентов, оркестратор, протокол передач, координатор, планировщик, AI-провайдер.

Сеть не используется: Fetcher получает подменный сетевой вызов (tests/corp_fixtures.py), но проходит настоящие
Source Policy, суточные лимиты и повторы.
"""
from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path

from corp import ai_provider, analysts, regulatory, sources, validation
from corp.http import Fetcher, QuotaExceeded
from corp.journal import MAX_EVENT_BYTES, EventJournal, JournalError, Viewer
from corp.macro_store import MacroStore
from corp.orchestrator import Orchestrator, OrchestratorError, RetryableError, TaskSpec
from corp.registry import CATALOG, PERMISSIONS, AgentRegistry, AgentSpec, RegistryError
from corp.runtime import Runtime
from corp.scheduler import Scheduler
from tests.corp_fixtures import T_FETCH, Clock, FakeNet

ROOT = Path(__file__).resolve().parent.parent


def ev(etype="task.started", vis="public", owner=None, **kw):
    return {"type": etype, "visibility": vis, "owner_user_id": owner, "agent_id": kw.pop("agent", "operations.t"),
            **kw}


class Journal(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.j = EventJournal(":memory:", clock=self.clock)

    def test_monotonic_unique_dedup_append_only(self):
        a = self.j.append(ev())
        b = self.j.append(ev())
        self.assertEqual((a["server_seq"], b["server_seq"]), (1, 2))
        again = self.j.append({**ev(), "event_id": a["event_id"]})
        self.assertTrue(again["duplicate"])
        self.assertEqual(again["server_seq"], 1)
        self.assertEqual(self.j.head_seq(), 2)
        with self.assertRaises(sqlite3.DatabaseError):
            self.j._con.execute("UPDATE agent_events SET type='x'")

    def test_atomic_group_and_rejects_counted(self):
        with self.assertRaises(JournalError):
            self.j.append_many([ev(), ev("no.such.type")])
        self.assertEqual(self.j.head_seq(), 0)                       # ни одного из группы
        with self.assertRaises(JournalError):
            self.j.append(ev(payload={"blob": "x" * (MAX_EVENT_BYTES + 10)}))
        with self.assertRaises(JournalError):
            self.j.append(ev(vis="user", owner=None))                # пользовательское без владельца
        with self.assertRaises(JournalError):
            self.j.append(ev(vis="public", owner=5))                 # публичное с id пользователя
        self.assertEqual(self.j.stats()["rejected_total"], 4)

    def test_secrets_scrubbed(self):
        tok = "1234567890:AAH" + "x" * 33
        e = self.j.append(ev(payload={"token": "synthetic-token-Zq7", "note": f"bot {tok}", "nested": {"api_key": "k"},
                                      "h": "Bearer abcdefghijklmnop"}))
        body = json.dumps(self.j.query(Viewer(None, is_owner=True))["events"], ensure_ascii=False)
        # не «abc»: три hex-символа случайно встречаются в UUID события, и тест падал без причины
        for s in ("synthetic-token-Zq7", tok, '"k"', "abcdefghijklmnop"):
            self.assertNotIn(s, body)
        self.assertEqual(e["payload"]["token"], "[скрыто]")
        key, digest = "A1b2" * 16, "sha256:" + "ab12" * 16
        e = self.j.append(ev(payload={"note": f"key {key}", "result_hash": digest}))
        self.assertNotIn(key, json.dumps(e, ensure_ascii=False))           # голый 64-символьный ключ скрыт
        self.assertEqual(e["payload"]["result_hash"], digest)              # хеш содержимого — нет

    def test_isolation_and_pseudonyms(self):
        self.j.append(ev(vis="public"))
        self.j.append(ev(vis="user", owner=1))
        self.j.append(ev(vis="user", owner=2))
        self.j.append(ev(vis="owner"))
        guest = self.j.query(Viewer(None))["events"]
        self.assertEqual([e["visibility"] for e in guest], ["public"])
        a = self.j.query(Viewer(1))["events"]
        self.assertEqual({e.get("owner_user_id") for e in a}, {None, 1})
        b_since = self.j.query(Viewer(2), since=0, etype="task.started")["events"]
        self.assertNotIn(1, [e.get("owner_user_id") for e in b_since])
        own = self.j.query(Viewer(99, is_owner=True))["events"]
        self.assertEqual(len(own), 4)
        ids = [e["owner_user_id"] for e in own if e["visibility"] == "user"]
        self.assertTrue(all(isinstance(i, str) and i.startswith("u_") for i in ids))   # обезличено
        self.assertNotEqual(ids[0], ids[1])

    def test_cursor_skips_gaps_and_retention_resync(self):
        for i in range(5):
            self.j.append(ev(vis="user", owner=1 if i % 2 else 2))
        p = self.j.query(Viewer(1), since=0, limit=10)
        self.assertEqual([e["server_seq"] for e in p["events"]], [2, 4])
        self.assertEqual(p["next_since"], 5)                          # курсор проходит пропуски
        self.clock.advance(40 * 86400)
        self.j.append(ev())
        self.assertEqual(self.j.prune(), 5)
        self.assertTrue(self.j.query(Viewer(1), since=2)["resync_required"])
        self.assertEqual(self.j.append(ev())["server_seq"], 7)       # номера не переиспользуются

    def test_restart_keeps_events_and_sequence(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
            p = os.path.join(d, "ev.db")
            j = EventJournal(p)
            j.append(ev())
            j.append(ev())
            j.close()
            j2 = EventJournal(p)
            self.assertEqual(j2.recover(), {"integrity": "ok", "head_seq": 2, "pruned_through_seq": 0})
            self.assertEqual(j2.append(ev())["server_seq"], 3)
            j2.close()


class Registry(unittest.TestCase):
    def test_catalog_honest(self):
        reg = AgentRegistry()
        for a in reg.all():
            self.assertNotEqual(a["agent_kind"], "llm")                # LLM не подключены
            if a["operational_status"] in ("planned", "unavailable"):
                self.assertFalse(a["enabled"] or a["runnable"] or a["implementation"])
        self.assertFalse(any("trade" in p or "order" in p for p in PERMISSIONS))
        with self.assertRaises(RegistryError):
            reg.set_enabled("risk.risk_manager", False, actor_id=1, ts="t")
        with self.assertRaises(RegistryError):
            reg.set_enabled("intelligence.market_intelligence_director", True, actor_id=1, ts="t")
        reg.set_enabled("data_center.eurostat_collector", False, actor_id=1, ts="t")
        self.assertFalse(reg.runnable("data_center.eurostat_collector"))
        for bad in (dict(agent_kind="llm"), dict(permissions=("trade.execute",)),
                    dict(operational_status="planned")):
            spec = AgentSpec(**{**CATALOG[1].__dict__, **bad})
            with self.assertRaises(RegistryError):
                spec.validate()

    def test_upgrade_enables_new_roles_but_keeps_owner_choice(self):
        import tempfile
        from dataclasses import replace
        d = tempfile.mkdtemp()
        path = os.path.join(d, "reg.db")
        old = tuple(replace(s, operational_status="planned", enabled=False, implementation=None, permissions=())
                    if s.agent_id == "intelligence.onchain_analyst" else s for s in CATALOG)
        r1 = AgentRegistry(path, catalog=old)                          # прошлая версия: роль — вакансия
        self.assertFalse(r1.is_enabled("intelligence.onchain_analyst"))
        r1.set_enabled("data_center.eurostat_collector", False, actor_id=1, ts="t")   # выбор владельца
        r1._con.close()
        r2 = AgentRegistry(path)                                       # новая версия: роль реализована
        self.assertTrue(r2.runnable("intelligence.onchain_analyst"))
        self.assertFalse(r2.is_enabled("data_center.eurostat_collector"))
        r2._con.close()

    def test_every_active_agent_has_real_implementation(self):
        import importlib
        for s in CATALOG:
            if s.operational_status == "active":
                mod, _, attr = s.implementation.partition(":")
                obj = importlib.import_module(mod)
                for part in attr.split("."):                     # «Класс.метод» — тоже настоящая реализация
                    self.assertTrue(hasattr(obj, part), s.agent_id)
                    obj = getattr(obj, part)
                self.assertTrue(callable(obj), s.agent_id)


def _reg(*names):
    return AgentRegistry(catalog=tuple(
        AgentSpec(f"operations.{n}", "operations", n, n, "algorithmic", ("t",), ("events.write",),
                  implementation=f"tests:{n}", resource_limits={"timeout_s": 5}) for n in names) + (
        AgentSpec("ai_management.ai_coordinator", "ai_management", "c", "c", "coordinator", ("t",), (),
                  implementation="x:y"),))


class Orchestration(unittest.TestCase):
    def make(self, handlers, names=("a", "b", "c", "d")):
        self.clock = Clock()
        self.j = EventJournal(":memory:", clock=self.clock)
        self.o = Orchestrator(":memory:", self.j, _reg(*names), {f"operations.{k}": v for k, v in handlers.items()},
                              clock=self.clock, ack_timeout_s=10)
        return self.o

    def types(self, wf):
        return [(e["type"], (e.get("payload") or {}).get("name")) for e in
                self.j.query(Viewer(None, is_owner=True), workflow=wf, limit=1000)["events"]]

    def test_dependency_order_and_handoffs(self):
        order = []
        o = self.make({"a": lambda c: order.append("a") or {"v": 1},
                       "b": lambda c: order.append("b") or {"v": c.inputs["a"]["v"] + 1},
                       "c": lambda c: order.append("c") or {"v": c.inputs["b"]["v"] + c.inputs["a"]["v"]}})
        wf = o.submit("t", [TaskSpec("c", "operations.c", deps=("b", "a")), TaskSpec("a", "operations.a"),
                            TaskSpec("b", "operations.b", deps=("a",))], owner_user_id=1)["workflow_id"]
        o.run_until_idle(workers=1)
        self.assertEqual(order, ["a", "b", "c"])
        self.assertEqual(o.result(wf, "c"), {"v": 3})
        self.assertEqual(o.workflow(wf)["status"], "succeeded")
        t = [x[0] for x in self.types(wf)]
        self.assertEqual(t.count("handoff.sent"), 3)
        self.assertEqual(t.count("handoff.ack"), 3)                    # передача засчитана только с подтверждением
        self.assertLess(t.index("handoff.ack"), len(t))

    def test_parallel_independent_tasks(self):
        bar = threading.Barrier(2, timeout=3)
        o = self.make({"a": lambda c: bar.wait() or {}, "b": lambda c: bar.wait() or {}})
        wf = o.submit("t", [TaskSpec("a", "operations.a"), TaskSpec("b", "operations.b")],
                      owner_user_id=1)["workflow_id"]
        o.run_until_idle(workers=2)
        self.assertEqual(o.workflow(wf)["status"], "succeeded")          # барьер прошли только одновременно

    def test_retry_then_success_and_exhaustion_skips_dependents(self):
        n = {"a": 0}

        def flaky(c):
            n["a"] += 1
            if n["a"] < 2:
                raise RetryableError("HTTP 503")
            return {"ok": 1}

        o = self.make({"a": flaky, "b": lambda c: (_ for _ in ()).throw(RetryableError("503")),
                       "c": lambda c: {"never": 1}})
        wf = o.submit("t", [TaskSpec("a", "operations.a", backoff_s=0), TaskSpec("b", "operations.b", max_attempts=2,
                                                                                backoff_s=0),
                            TaskSpec("c", "operations.c", deps=("b",))], owner_user_id=1)["workflow_id"]
        for _ in range(5):
            o.run_until_idle()
        st = {t["name"]: (t["status"], t["attempts"]) for t in o.workflow(wf)["tasks"]}
        self.assertEqual(st["a"], ("succeeded", 2))
        self.assertEqual(st["b"], ("failed", 2))
        self.assertEqual(st["c"][0], "skipped")
        self.assertEqual(o.workflow(wf)["status"], "failed")
        self.assertIn("task.retry_scheduled", [x[0] for x in self.types(wf)])

    def test_timeout_and_late_result_ignored(self):
        o = self.make({"a": lambda c: time.sleep(0.4) or {"late": 1}})
        wf = o.submit("t", [TaskSpec("a", "operations.a", timeout_s=0.05, max_attempts=1)],
                      owner_user_id=1)["workflow_id"]
        o.run_until_idle()
        t = o.workflow(wf)["tasks"][0]
        self.assertEqual(t["status"], "timed_out")
        time.sleep(0.5)
        self.assertIsNone(o.workflow(wf)["tasks"][0]["result"])

    def test_crash_recovery_and_idempotency(self):
        o = self.make({"a": lambda c: {"ok": c.attempt}})
        sub = o.submit("t", [TaskSpec("a", "operations.a")], owner_user_id=1, idempotency_key="k1")
        self.assertTrue(o.submit("t", [TaskSpec("a", "operations.a")], owner_user_id=1,
                                 idempotency_key="k1")["duplicate"])
        claimed = o.claim()                                            # исполнитель «упал» после захвата
        self.assertIsNotNone(claimed)
        self.assertIsNone(o.claim())                                   # второй исполнитель задачу не берёт
        self.clock.advance(10)
        self.assertEqual(o.recover()["requeued"], 1)
        o.run_until_idle()
        self.assertEqual(o.result(sub["workflow_id"], "a"), {"ok": 2})
        self.assertEqual(o.execute(claimed), "stale")                  # поздний результат первой попытки не принят

    def test_expired_lease_reclaimed_without_restart_recover(self):
        # исполнитель прерван (перезапуск/зависание) после захвата; recover() при старте аренду ещё не видел —
        # обычный шаг оркестратора подбирает задачу после истечения аренды и запаса, workflow не висит вечно
        o = self.make({"a": lambda c: {"ok": c.attempt}})
        sub = o.submit("t", [TaskSpec("a", "operations.a", timeout_s=60)], owner_user_id=1)
        claimed = o.claim()
        self.assertIsNotNone(claimed)
        self.clock.advance(60 + 10)                                    # аренда истекла, запас ещё нет
        self.assertEqual(o.run_until_idle(), 0)
        self.clock.advance(30)
        self.assertEqual(o.run_until_idle(), 1)
        self.assertEqual(o.result(sub["workflow_id"], "a"), {"ok": 2})
        self.assertEqual(o.workflow(sub["workflow_id"])["status"], "succeeded")
        self.assertEqual(o.execute(claimed), "stale")

    def test_orphans_of_previous_process_reclaimed_at_start(self):
        o = self.make({"a": lambda c: {"ok": c.attempt}})
        sub = o.submit("t", [TaskSpec("a", "operations.a", timeout_s=600)], owner_user_id=1)
        self.assertIsNotNone(o.claim())                                # прежний процесс захватил и был остановлен
        self.clock.advance(5)                                          # быстрый перезапуск: аренда ещё действует
        self.assertEqual(o.recover()["requeued"], 0)                   # без признака старта — не трогаем
        self.assertEqual(o.recover(orphaned_before_ms=o._ms())["requeued"], 1)
        o.run_until_idle()
        self.assertEqual(o.workflow(sub["workflow_id"])["status"], "succeeded")

    def test_cancel_and_approval_gate(self):
        o = self.make({"a": lambda c: {}, "b": lambda c: {"approved": True}})
        wf = o.submit("t", [TaskSpec("a", "operations.a"), TaskSpec("b", "operations.b", deps=("a",),
                                                                   requires_approval=True)],
                      owner_user_id=1)["workflow_id"]
        o.run_until_idle()
        st = {t["name"]: t for t in o.workflow(wf)["tasks"]}
        self.assertEqual(st["b"]["status"], "awaiting_approval")
        o.approve(st["b"]["task_id"], actor_id=1)
        o.run_until_idle()
        self.assertEqual(o.workflow(wf)["status"], "succeeded")
        wf2 = o.submit("t", [TaskSpec("a", "operations.a"), TaskSpec("b", "operations.b", deps=("a",))],
                       owner_user_id=1)["workflow_id"]
        self.assertEqual(o.cancel(wf2, actor_id=1), 2)
        o.run_until_idle()
        self.assertEqual(o.workflow(wf2)["status"], "cancelled")

    def test_refusals_and_deadline(self):
        o = self.make({"a": lambda c: {}}, names=("a",))
        with self.assertRaises(OrchestratorError):
            o.submit("t", [TaskSpec("x", "intelligence.market_intelligence_director")], owner_user_id=1)   # не реализован
        with self.assertRaises(OrchestratorError):
            o.submit("t", [TaskSpec("a", "operations.a", deps=("b",)), TaskSpec("b", "operations.a", deps=("a",))],
                     owner_user_id=1)
        wf = o.submit("t", [TaskSpec("a", "operations.a", deadline_s=1)], owner_user_id=1)["workflow_id"]
        self.clock.advance(5)
        o.run_until_idle()
        self.assertEqual(o.workflow(wf)["tasks"][0]["status"], "timed_out")

    def test_handoff_dedup_redelivery_and_loss(self):
        o = self.make({"a": lambda c: {}})
        h = o.handoffs
        kw = dict(workflow_id="wf_x", task_id="tk_1", target_task_id="tk_2", source_agent="operations.a",
                  target_agent="operations.b", body={"x": 1}, owner_user_id=1, provenance=[])
        h.send(result_id="r1", **kw)
        self.assertTrue(h.send(result_id="r1", **kw)["duplicate"])
        with self.assertRaises(Exception):
            h.send(result_id="r1", **{**kw, "body": {"x": 2}})          # подмена содержимого
        for _ in range(3):
            self.clock.advance(11)
            h.redeliver()
        self.assertEqual(h.status("r1"), "lost")
        h.send(result_id="r2", **kw)
        r = h.receive("r2", receiver_agent="operations.b")
        self.assertFalse(r["duplicate"])
        self.assertTrue(h.receive("r2", receiver_agent="operations.b")["duplicate"])
        with self.assertRaises(Exception):
            h.receive("r2", receiver_agent="operations.c")             # чужой получатель
        evs = [e["type"] for e in self.j.query(Viewer(None, is_owner=True), workflow="wf_x")["events"]]
        self.assertEqual(evs.count("handoff.ack"), 1)                   # повторное получение — без новых событий
        self.assertIn("handoff.lost", evs)

    def test_no_fake_work(self):
        o = self.make({"a": lambda c: {}})
        o.run_until_idle()
        self.assertEqual(self.j.head_seq(), 0)                          # задач нет — событий нет


class MacroWorkflow(unittest.TestCase):
    def rt(self, net=None, clock=None):
        self.clock = clock or Clock()
        self.net = net or FakeNet()
        f = Fetcher(clock=self.clock, sleep=lambda s: None, opener=self.net)
        return Runtime(memory=True, clock=self.clock, fetcher=f)

    def test_end_to_end_real_chain(self):
        rt = self.rt()
        wf = rt.start_macro_brief(owner_user_id=1)["workflow_id"]
        rt.drain()
        w = rt.orch.workflow(wf)
        self.assertEqual(w["status"], "succeeded", [(t["name"], t["status"], t["error"]) for t in w["tasks"]])
        rep = rt.orch.result(wf, "owner_report")
        self.assertEqual(rep["trading_permission"], "none")
        text = rep["text"]
        self.assertIn("Инфляция CPI-U", text)
        self.assertIn("2025-10", text)                                  # пропуск объявлен, а не скрыт
        self.assertIn("crypto_quotes", text)
        self.assertIn("Source: U.S. Bureau of Labor Statistics", text)
        self.assertEqual(rep["sections"]["summary"]["validation_verdict"], "passed_with_limitations")
        for w_ in ("покупай", "продавай", "входи", "сигнал"):
            self.assertNotIn(w_, text.lower())
        hosts = {u.split("/")[2] for u in self.net.calls}
        self.assertTrue(hosts <= {"api.bls.gov", "www.bls.gov", "markets.newyorkfed.org", "ec.europa.eu",
                                  "www.federalreserve.gov"}, hosts)    # ЕЦБ, SEC, CFTC не запрашивались
        ev = rt.journal.query(Viewer(1), workflow=wf, limit=1000)["events"]
        self.assertEqual(sum(e["type"] == "handoff.ack" for e in ev), sum(e["type"] == "handoff.sent" for e in ev))
        self.assertTrue(all(e["visibility"] == "user" and e["owner_user_id"] == 1 for e in ev))
        self.assertEqual(rt.journal.query(Viewer(2), workflow=wf)["events"], [])

    def test_publication_time_unknown_and_revision_history(self):
        rt = self.rt()
        rt.start_macro_brief(owner_user_id=1)
        rt.drain()
        v = rt.store.history("CUUR0000SA0", "2026-10")
        self.assertEqual(len(v), 1)
        self.assertEqual(v[0]["publication_basis"], "unknown")
        self.assertIsNone(v[0]["publication_ms"])
        self.net.bls_bump = 0.5                                         # BLS пересмотрел значение
        self.clock.advance(3600)
        rt.start_macro_brief(owner_user_id=1)
        rt.drain()
        v = rt.store.history("CUUR0000SA0", "2026-10")
        self.assertEqual([x["vintage"] for x in v], [1, 2])
        self.assertLess(v[0]["known_by_ms"], v[1]["known_by_ms"])
        self.assertIsNone(rt.store.value_as_of("CUUR0000SA0", "2026-10", int(T_FETCH * 1000) - 1))  # PIT
        self.assertEqual(rt.store.value_as_of("CUUR0000SA0", "2026-10", int(T_FETCH * 1000))["vintage"], 1)
        with self.assertRaises(sqlite3.DatabaseError):
            rt.store._con.execute("DELETE FROM macro_vintages")

    def test_validator_is_independent(self):
        rt = self.rt()
        wf = rt.start_macro_brief(owner_user_id=1)["workflow_id"]
        rt.drain()
        macro = rt.orch.result(wf, "macro_analysis")
        mi = rt.orch.result(wf, "mi_coordination")
        bad = json.loads(json.dumps(macro))
        for i in bad["indicators"]:
            if i["id"] == "us_cpi_yoy":
                i["value"] += 0.5                                       # аналитик «ошибся»
        res = validation.validate(rt.store, bad, mi, macro["as_of_ms"])
        self.assertEqual(res["verdict"], "failed")
        self.assertEqual(res["validated_observations"], [])
        self.assertFalse(validation.risk_review(res)["publishable_to_owner"])
        early = analysts.macro_analyst(rt.store, int(T_FETCH * 1000) - 1)      # до получения данных
        self.assertTrue(all(i["status"] == "insufficient_data" for i in early["indicators"]))

    def test_retry_on_temporary_errors_and_quota(self):
        rt = self.rt(net=FakeNet(fail={"newyorkfed": [503, None]}))
        wf = rt.start_macro_brief(owner_user_id=1)["workflow_id"]
        rt.drain()
        self.assertEqual(rt.orch.workflow(wf)["status"], "succeeded")
        self.assertEqual(sum("newyorkfed" in u for u in self.net.calls), 3)
        f = Fetcher(clock=Clock(), sleep=lambda s: None, opener=FakeNet())
        for _ in range(25):
            f._take(sources.SOURCES["bls"])
        with self.assertRaises(QuotaExceeded):
            f.fetch("bls", "https://api.bls.gov/publicAPI/v1/timeseries/data/", data={})
        with self.assertRaises(sources.SourceDenied):
            f.fetch("ecb", "https://data-api.ecb.europa.eu/service/data/x")
        with self.assertRaises(sources.SourceDenied):
            f.fetch("bls", "https://evil.example/x")

    def test_regulatory_scan_official_only(self):
        net = FakeNet()
        f = Fetcher(clock=Clock(), sleep=lambda s: None, opener=net)
        res = regulatory.scan(f)
        self.assertEqual({u.split("/")[2] for u in net.calls}, {"www.federalreserve.gov"})
        self.assertFalse(res["legal_opinion"])
        crypto = [i for i in res["items"] if i["event_type"] == "crypto_assets"]
        self.assertTrue(crypto)
        for i in res["items"]:
            for k in ("regulator", "jurisdiction", "publication_ms", "event_type", "affected_assets",
                      "affected_exchanges", "original_link", "confirmation_status", "potential_significance"):
                self.assertIn(k, i)
            self.assertIn("не является юридическим заключением", i["classification_note"])
        self.assertEqual({s["key"] for s in res["skipped_regulators"]}, {"sec", "cftc", "ecb", "esma"})

    def test_regulatory_in_workflow_and_feed_failure_does_not_block_report(self):
        rt = self.rt()
        wf = rt.start_macro_brief(owner_user_id=1)["workflow_id"]
        rt.drain()
        rep = rt.orch.result(wf, "owner_report")
        reg = rep["sections"]["regulatory"]
        self.assertEqual(reg["status"], "ok")
        self.assertFalse(reg["legal_opinion"])
        self.assertIn("crypto-asset safekeeping", rep["text"])
        self.assertIn("не юридическое заключение", rep["text"])
        self.assertEqual(set(reg["skipped_regulators"]), {"sec", "cftc", "ecb", "esma"})
        rt2 = self.rt(net=FakeNet(fail={"press_all": [503] * 6}))
        wf2 = rt2.start_macro_brief(owner_user_id=1)["workflow_id"]
        rt2.drain()
        self.assertEqual(rt2.orch.workflow(wf2)["status"], "succeeded")
        rep2 = rt2.orch.result(wf2, "owner_report")
        self.assertEqual(rep2["sections"]["regulatory"]["status"], "unavailable")
        self.assertIn("лента недоступна", rep2["text"])
        self.assertTrue(rep2["sections"]["observations"])               # макро-часть не пострадала


class SchedulerTests(unittest.TestCase):
    def test_no_parallel_duplicates_lease_recovery_limits(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
            p = os.path.join(d, "s.db")
            clock = Clock()
            s1, s2 = Scheduler(p, clock=clock), Scheduler(p, clock=clock)
            s1.define("macro_brief", interval_s=3600, max_runs_per_day=2, lease_s=60)
            tok = s1.acquire("macro_brief")
            self.assertIsNotNone(tok)
            self.assertIsNone(s2.acquire("macro_brief"))              # второй процесс не берёт то же задание
            clock.advance(61)                                         # первый «упал», аренда истекла
            tok2 = s2.acquire("macro_brief")
            self.assertIsNotNone(tok2)
            self.assertFalse(s1.release("macro_brief", tok, status="ok"))   # поздний результат не записан
            self.assertTrue(s2.release("macro_brief", tok2, status="ok"))
            self.assertIsNone(s1.acquire("macro_brief"))              # следующий запуск — через интервал
            clock.advance(3600)
            self.assertIsNone(Scheduler(p, clock=clock).acquire("macro_brief"))   # лимит 2 запуска в сутки
            self.assertEqual(Scheduler(p, clock=clock).state()[0]["last_status"], "ok")   # состояние сохранено
            with self.assertRaises(ValueError):
                s1.define("x", interval_s=5, max_runs_per_day=1)

    def test_failure_isolated(self):
        s = Scheduler(clock=Clock())
        s.define("a", interval_s=60, max_runs_per_day=5)
        s.define("b", interval_s=60, max_runs_per_day=5)
        out = s.run_due({"a": lambda: 1 / 0, "b": lambda: None})
        self.assertEqual(out, {"a": "failed", "b": "ok"})


class AIProvider(unittest.TestCase):
    def test_only_deterministic_and_limited(self):
        st = {p["name"]: p["available"] for p in ai_provider.providers_status()}
        self.assertEqual(st, {"deterministic": True, "ollama": False, "remote": False})
        ai = ai_provider.LimitedAI()
        out = ai.run("summarize_report", {"observations": ["CPI 3%"], "missing_data": [1], "secret": "x"})
        self.assertEqual(out["produced_by"], "deterministic")
        with self.assertRaises(ai_provider.ProviderUnavailable):
            ai.run("place_order", {})

        class Bad:
            name, kind = "bad", "llm"

            def available(self):
                return True

            def run(self, task, data):
                return {"text": "Покупай сейчас"}

        self.assertEqual(ai_provider.LimitedAI([Bad()]).run("summarize_report", {})["produced_by"], "deterministic")


class Hygiene(unittest.TestCase):
    def test_no_trading_or_secrets_in_corp(self):
        for p in (ROOT / "corp").rglob("*.py"):
            text = p.read_text(encoding="utf-8")
            for bad in ("broker_agent", "paper_agent", "BINANCE_API", "place_order", "create_order", "testnet"):
                self.assertNotIn(bad, text, p.name)
            for w in ("покупай", "продавай", "входи", "сигнал"):
                if p.name not in ("validation.py", "ai_provider.py"):        # там — словари запретов
                    self.assertNotIn(w, text.lower(), p.name)


if __name__ == "__main__":
    unittest.main()
