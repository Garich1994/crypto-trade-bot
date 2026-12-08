"""AI Director: оценка отделов, недостающие данные, ограниченный план, идемпотентная подача, сводка владельцу."""
from __future__ import annotations

import tempfile
import unittest
from dataclasses import replace

from corp import ai_provider, director
from corp.http import Fetcher
from corp.orchestrator import TaskSpec
from corp.registry import CATALOG, AgentRegistry
from corp.runtime import Runtime
from tests.corp_fixtures import Clock, FakeNet

BANNED = tuple(ai_provider.FORBIDDEN) + ("покупай", "продавай", "входи", "сигнал", "testnet", "place_order")


def rt_mem(net=None, clock=None, **kw):
    clock = clock or Clock()
    net = net or FakeNet()
    rt = Runtime(memory=True, clock=clock, fetcher=Fetcher(clock=clock, sleep=lambda s: None, opener=net), **kw)
    return rt, net, clock


def run(rt, kind, owner=1, key=None):
    wf = rt.start(kind, owner_user_id=owner, idempotency_key=key)["workflow_id"]
    rt.drain(sleep=lambda s: None)
    return wf


def history(rt):
    """Успешный календарь и macro_brief, упавший из-за NY Fed (404 — без повтора)."""
    run(rt, "calendar")
    run(rt, "macro_brief")


class Assess(unittest.TestCase):
    def test_departments_from_task_history(self):
        rt, net, clock = rt_mem(net=FakeNet(fail={"newyorkfed": [404]}))
        history(rt)
        a = director.assess(rt)
        ag = {x["agent_id"]: x for x in a["agents"]}
        self.assertEqual(ag["data_center.nyfed_collector"]["state"], "failing")
        self.assertEqual(ag["data_center.nyfed_collector"]["tasks"]["failed"], 1)
        self.assertIsNotNone(ag["data_center.bls_collector"]["last_success_ms"])
        self.assertEqual(ag["data_center.bls_collector"]["state"], "working")
        self.assertGreaterEqual(ag["intelligence.macro_analyst"]["tasks"]["skipped"], 1)
        dep = {d["department_id"]: d for d in a["departments"]}
        self.assertEqual(dep["data_center"]["health"], "degraded")
        self.assertTrue(dep["data_center"]["reasons"])
        self.assertEqual(dep["regulatory"]["health"], "ok")
        self.assertEqual(dep["strategy_lab"]["health"], "idle")
        blocked = {r["agent_id"]: r for d in a["departments"] for r in d["blocked_roles"]}
        for aid in ("ai_management.ai_director", "intelligence.news_analyst"):   # пока роль не подключена
            if not rt.registry.runnable(aid):
                self.assertTrue(blocked[aid]["reason"])
        inactive = {a["agent_id"] for a in rt.registry.all() if a["operational_status"] != "active"} - {
            "market_research.strategy_researcher"}                                  # объединённая роль — merged
        self.assertEqual(set(blocked), inactive)
        self.assertTrue(all(r["reason"] for r in blocked.values()))
        self.assertEqual(a["workflows"]["macro_brief"]["last_status"], "failed")
        self.assertEqual(a["workflows"]["calendar"]["last_status"], "succeeded")
        self.assertTrue(any(e["agent_id"] == "data_center.nyfed_collector" for e in a["recent_errors"]))

    def test_stale_after_48h(self):
        rt, net, clock = rt_mem()
        run(rt, "calendar")
        clock.advance(3 * 86400)
        ag = {x["agent_id"]: x for x in director.assess(rt)["agents"]}
        self.assertEqual(ag["data_center.bls_collector"]["state"], "stale")
        clock.advance(8 * 86400)                                   # за пределами окна — простой, а не сбой
        ag = {x["agent_id"]: x for x in director.assess(rt)["agents"]}
        self.assertEqual(ag["data_center.bls_collector"]["state"], "idle")


class Missing(unittest.TestCase):
    def test_empty_runtime(self):
        rt, net, clock = rt_mem()
        m = {(x["kind"], x["input"]) for x in director.missing_data(rt)}
        self.assertIn(("store_empty", "macro_store"), m)
        self.assertIn(("calendar_empty", "macro_events"), m)
        self.assertIn(("source_not_approved", "sec"), m)
        self.assertIn(("source_not_approved", "treasury_press"), m)
        if not rt.registry.runnable("intelligence.news_analyst"):           # до подключения интегратором
            self.assertIn(("role_blocked", "intelligence.news_analyst"), m)
        self.assertEqual(net.calls, [])                             # Директор сам в сеть не ходит

    def test_after_failures_and_staleness(self):
        rt, net, clock = rt_mem(net=FakeNet(fail={"newyorkfed": [404]}))
        history(rt)
        m = {(x["kind"], x["input"]) for x in director.missing_data(rt)}
        self.assertIn(("skipped_task", "intelligence.macro_analyst"), m)
        self.assertNotIn(("store_empty", "macro_store"), m)
        clock.advance(3 * 86400)
        m = {(x["kind"], x["input"]) for x in director.missing_data(rt)}
        self.assertIn(("stale_series", "bls"), m)


class Plan(unittest.TestCase):
    def test_priorities_and_budgets(self):
        rt, net, clock = rt_mem(net=FakeNet(fail={"newyorkfed": [404]}))
        history(rt)
        p = director.plan(rt)
        self.assertEqual(p["items"][0]["kind"], "macro_brief")
        self.assertEqual(p["items"][0]["priority"], 90)
        self.assertNotIn("calendar", [i["kind"] for i in p["items"]])       # свежий — не планируется
        for it in p["items"]:
            self.assertIn(it["kind"], director.SAFE_KINDS + ("journal_prune", "disk_space"))
            self.assertTrue({"http_requests", "timeout_s", "cpu_s"} <= set(it["budget"]))
        self.assertIn("news_scan", [i["kind"] for i in p["items"]])          # подключён к координатору — в плане
        self.assertIn("market_review", p["owner_only_kinds"])

    def test_hard_cap(self):
        rt, net, clock = rt_mem()
        self.assertEqual(director.plan(rt, cap=100)["cap"], director.MAX_TASKS_PER_DAY)
        p = director.plan(rt, cap=1)
        self.assertEqual(len(p["items"]), 1)
        self.assertEqual(len(p["dropped_by_cap"]), len(director.plan(rt, cap=5)["items"]) - 1)
        self.assertEqual(director.plan(rt, cap=0)["items"], [])
        self.assertEqual(director.plan(rt, cap=-3)["cap"], 0)

    def test_maintenance_item_not_submittable(self):
        rt, net, clock = rt_mem()
        run(rt, "calendar")
        rt.journal.max_rows = 5
        p = director.plan(rt)
        jp = [i for i in p["items"] if i["kind"] == "journal_prune"]
        self.assertEqual(len(jp), 1)
        self.assertFalse(jp[0]["submittable"])
        self.assertIsNone(jp[0]["idempotency_key"])
        res = director.submit_planned(rt, plan_result=p)
        self.assertEqual({r["kind"]: r["result"] for r in res["results"]}["journal_prune"], "not_submittable")


class Submit(unittest.TestCase):
    def test_idempotent_one_per_day_per_kind(self):
        rt, net, clock = rt_mem()
        r1 = director.submit_planned(rt)
        got = {r["kind"]: r["result"] for r in r1["results"]}
        self.assertEqual(got, {"calendar": "submitted", "macro_brief": "submitted", "news_scan": "submitted"})
        n = len(rt.orch.workflows(is_owner=True))
        r2 = director.submit_planned(rt)
        self.assertEqual({r["result"] for r in r2["results"]}, {"already_submitted_today"})
        self.assertEqual(len(rt.orch.workflows(is_owner=True)), n)
        keys = {r["idempotency_key"] for r in r1["results"]}
        self.assertEqual(keys, {"director:calendar:2026-12-07", "director:macro_brief:2026-12-07",
                                "director:news_scan:2026-12-07"})

    def test_coordinator_key_dedupes_even_without_journal_record(self):
        rt, net, clock = rt_mem()
        first = rt.coordinator.submit("calendar", owner_user_id=None, idempotency_key="director:calendar:2026-12-07")
        res = {r["kind"]: r for r in director.submit_planned(rt)["results"]}
        self.assertEqual(res["calendar"]["result"], "duplicate")
        self.assertEqual(res["calendar"]["workflow_id"], first["workflow_id"])

    def test_cap_respected_across_calls(self):
        rt, net, clock = rt_mem()
        r1 = director.submit_planned(rt, cap=1)                     # план сам урезан до 1 задачи
        self.assertEqual([r["result"] for r in r1["results"]], ["submitted"])
        full = director.plan(rt)                                     # полный план (3 вида), но предел подачи — 1
        r2 = director.submit_planned(rt, cap=1, plan_result=full)
        self.assertEqual(sorted(r["result"] for r in r2["results"]),
                         ["already_submitted_today"] + ["cap_reached"] * (len(full["items"]) - 1))
        r3 = director.submit_planned(rt, cap=99, plan_result=full)  # больше MAX_TASKS_PER_DAY не бывает
        self.assertEqual(r3["cap"], director.MAX_TASKS_PER_DAY)
        self.assertEqual(len(rt.orch.workflows(is_owner=True)), len(full["items"]))

    def test_next_day_new_key(self):
        rt, net, clock = rt_mem()
        director.submit_planned(rt)
        rt.drain(sleep=lambda s: None)
        clock.advance(3 * 86400)                                     # результаты устарели — новый день, новый ключ
        r = director.submit_planned(rt)
        self.assertTrue(all(x["idempotency_key"].endswith("2026-12-10") for x in r["results"]))
        self.assertEqual({x["result"] for x in r["results"]}, {"submitted"})


class Summary(unittest.TestCase):
    def test_owner_summary_clean_and_honest(self):
        rt, net, clock = rt_mem(net=FakeNet(fail={"newyorkfed": [404]}))
        history(rt)
        s = director.owner_summary(rt)
        low = s["text"].lower()
        for w in BANNED:
            self.assertNotIn(w, low)
        for part in ("Отделы:", "Сделано за 24 ч:", "Не хватает данных:", "Приоритеты", "Ограничения:", "Ресурсы:"):
            self.assertIn(part, s["text"])
        self.assertIn("без языковой модели", s["text"])
        self.assertEqual(s["trading_permission"], "none")
        self.assertIsNone(s["paraphrase"])

    def test_optional_ai_hook(self):
        rt, net, clock = rt_mem()
        s = director.owner_summary(rt, ai=ai_provider.LimitedAI())
        self.assertEqual(s["paraphrase"]["produced_by"], "deterministic")

    def test_resources(self):
        rt, net, clock = rt_mem()
        r = director.resources(rt)
        self.assertIsNone(r["data_bytes"])
        self.assertIsInstance(r["queue"]["depth"], int)
        self.assertIn("rss_bytes", r["process"])
        with tempfile.TemporaryDirectory() as d:
            clock = Clock()
            rt2 = Runtime(d, clock=clock, fetcher=Fetcher(clock=clock, sleep=lambda s: None, opener=FakeNet()))
            r2 = director.resources(rt2)
            self.assertIn("agent_events.db", r2["db_bytes"])
            self.assertGreater(r2["data_bytes"], 0)
            self.assertIsNotNone(r2["disk"]["free_ratio"])
            for c in (rt2.journal, rt2.store, rt2.multi_store, rt2.registry, rt2.orch, rt2.scheduler, rt2.fetcher):
                c._con.close()


class Handler(unittest.TestCase):
    def test_director_as_orchestrator_agent(self):
        rt, net, clock = rt_mem()
        cat = tuple(replace(s, operational_status="active", enabled=True, implementation="corp.director:make_handler",
                            permissions=("events.write", "report.write", "data.read"))
                    if s.agent_id == director.AGENT else s for s in CATALOG)
        reg = AgentRegistry(catalog=cat)
        rt.registry = rt.orch.registry = rt.coordinator.registry = reg
        rt.orch.handlers[director.AGENT] = director.make_handler(rt)
        wf = rt.orch.submit("director_review", [TaskSpec("director_review", director.AGENT, max_attempts=1,
                                                         input={"submit": True})],
                            owner_user_id=None, idempotency_key="director_review:2026-12-07")["workflow_id"]
        rt.drain(sleep=lambda s: None)
        self.assertEqual(rt.orch.workflow(wf)["status"], "succeeded")
        out = rt.orch.result(wf, "director_review")
        self.assertEqual(out["trading_permission"], "none")
        self.assertEqual({r["result"] for r in out["submitted"]["results"]}, {"submitted"})
        kinds = {w["kind"]: w["status"] for w in rt.orch.workflows(is_owner=True)}
        self.assertEqual(kinds.get("calendar"), "succeeded")               # поданное Директором исполнено
        dep = {d["department_id"]: d for d in director.assess(rt)["departments"]}
        self.assertEqual(dep["ai_management"]["agents_working"], 2)
        with self.assertRaises(RuntimeError):
            director.h_director(object())


if __name__ == "__main__":
    unittest.main()
