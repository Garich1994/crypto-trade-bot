"""Phase 07.1: регулярные процессы и устойчивость оркестрации (без сети, фикстуры официальных форматов)."""
from __future__ import annotations

import tempfile
import time
import unittest

from corp.http import Fetcher
from corp.journal import Viewer
from corp.orchestrator import QueueFull
from corp.runtime import Runtime
from corp.service import CorpService
from tests.corp_fixtures import Clock, FakeNet


def rt_mem(net=None, clock=None, **kw):
    clock = clock or Clock()
    net = net or FakeNet()
    rt = Runtime(memory=True, clock=clock, fetcher=Fetcher(clock=clock, sleep=lambda s: None, opener=net), **kw)
    return rt, net, clock


def run(rt, kind="macro_brief", owner=1, key=None):
    wf = rt.start(kind, owner_user_id=owner, idempotency_key=key)["workflow_id"]
    rt.drain(sleep=lambda s: None)
    return wf


class Changes(unittest.TestCase):
    def test_first_report_counts_then_revisions_listed_and_events(self):
        rt, net, clock = rt_mem()
        wf1 = run(rt)
        rep1 = rt.orch.result(wf1, "owner_report")
        self.assertTrue(rep1["sections"]["changes"]["first_collection"])
        self.assertIn("первый сбор", rep1["text"])
        self.assertFalse([e for e in rt.journal.query(Viewer(1), workflow=wf1, limit=1000)["events"]
                          if e["type"] == "data.changed"])
        net.bls_bump = 0.5                                   # BLS пересмотрел значение 2026-10
        clock.advance(86400)
        wf2 = run(rt)
        rep2 = rt.orch.result(wf2, "owner_report")
        ch = rep2["sections"]["changes"]
        self.assertFalse(ch["first_collection"])
        self.assertGreaterEqual(ch["counts"]["revision"], 1)
        self.assertIn("пересмотр: CPI-U", rep2["text"])
        ev = [e for e in rt.journal.query(Viewer(1), workflow=wf2, limit=1000)["events"] if e["type"] == "data.changed"]
        self.assertTrue(ev)
        self.assertTrue(all(e["owner_user_id"] == 1 and e["agent_id"] == "intelligence.macro_analyst" for e in ev))
        self.assertTrue(any(e["payload"]["kind"] == "revision" and e["payload"]["prev_value"] is not None for e in ev))
        checks = rt.orch.result(wf2, "independent_validation")["checks"]
        self.assertTrue(any(c["check"].startswith("изменения с прошлого отчёта") and c["passed"] for c in checks))
        clock.advance(3600)                                  # без новых данных — «изменений нет»
        rep3 = rt.orch.result(run(rt), "owner_report")
        self.assertEqual(rep3["sections"]["changes"]["counts"], {"new": 0, "revision": 0})
        self.assertIn("новых значений и пересмотров нет", rep3["text"])


class Calendar(unittest.TestCase):
    def test_calendar_workflow_light(self):
        rt, net, clock = rt_mem()
        wf = run(rt, "calendar")
        self.assertEqual(rt.orch.workflow(wf)["status"], "succeeded")
        self.assertEqual(len(net.calls), 1)                  # только ICS BLS; FOMC — без сети
        self.assertTrue(net.calls[0].endswith("bls.ics"))
        rep = rt.orch.result(wf, "calendar_report")
        titles = [e["title"] for e in rep["sections"]["upcoming"]]
        self.assertTrue(any("Consumer Price Index" in t for t in titles))
        self.assertTrue(any("FOMC" in t for t in titles))
        self.assertEqual(rep["trading_permission"], "none")


    def test_registry_declares_every_workflow_its_agents_run(self):
        rt, net, clock = rt_mem()
        for kind in ("macro_brief", "calendar"):
            w = rt.orch.workflow(run(rt, kind))
            for t in w["tasks"]:
                self.assertIn(kind, rt.registry.get(t["agent_id"]).supported_workflows, (kind, t["agent_id"]))

    def test_ics_crlf_and_lf_parse_the_same(self):
        from corp.collectors import bls
        from tests.corp_fixtures import BLS_ICS
        crlf = bls.parse_ics(BLS_ICS.decode())
        lf = bls.parse_ics(BLS_ICS.decode().replace("\r\n", "\n"))
        self.assertEqual(len(crlf), 2)                       # CPI и Employment Situation; «Other release» — нет
        self.assertEqual(crlf, lf)
        cpi = [e for e in crlf if e["kind"] == "cpi_release"][0]
        self.assertEqual(time.strftime("%Y-%m-%d %H:%M", time.gmtime(cpi["scheduled_ms"] / 1000)), "2026-12-10 13:30")


class Service(unittest.TestCase):
    def test_tick_idempotent_daily_limit_and_no_catch_up(self):
        rt, net, clock = rt_mem()
        svc = CorpService(rt)
        self.assertEqual(svc.tick(), {"macro_brief": "ok", "calendar": "ok"})
        n = len(rt.orch.workflows(is_owner=True))
        self.assertEqual(svc.tick(), {})                     # ещё не назначено
        self.assertEqual(len(rt.orch.workflows(is_owner=True)), n)
        clock.advance(5 * 86400)                             # простой 5 суток — один запуск, не пять
        self.assertEqual(svc.tick(), {"macro_brief": "ok", "calendar": "ok"})
        self.assertEqual(svc.tick(), {})
        st = {j["name"]: j for j in svc.status()["jobs"]}
        self.assertEqual(st["macro_brief"]["last_status"], "ok")
        self.assertFalse(svc.status()["enabled"])            # без CORP_SCHEDULER_ENABLED фонового цикла нет
        ev = rt.journal.query(Viewer(None, is_owner=True), etype="schedule.fired", limit=100)["events"]
        self.assertEqual(len(ev), 4)
        wfs = rt.orch.workflows(is_owner=True)
        self.assertTrue(all(w["owner_user_id"] is None for w in wfs))   # системные задания — видимость owner

    def test_failed_job_isolated(self):
        rt, net, clock = rt_mem(net=FakeNet(fail={"bls.ics": [503] * 10}))
        res = CorpService(rt).tick()
        self.assertEqual(res, {"macro_brief": "ok", "calendar": "ok"})   # отказ ICS не ломает задания
        wf = [w for w in rt.orch.workflows(is_owner=True) if w["kind"] == "calendar"][0]["workflow_id"]
        rep = rt.orch.result(wf, "calendar_report")
        self.assertEqual(rep["sections"]["unavailable"], ["collect_bls_calendar"])
        self.assertIn("Недоступно", rep["text"])


class Backup(unittest.TestCase):
    def test_backup_of_live_corp_dir_is_consistent_and_restorable(self):
        import os
        import shutil
        from scripts import db_backup
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
            src, dst, restored = (os.path.join(d, x) for x in ("corp", "bk", "restored"))
            clock = Clock()
            rt = Runtime(src, clock=clock, fetcher=Fetcher(clock=clock, sleep=lambda s: None, opener=FakeNet()))
            wf = run(rt)
            before = os.listdir(src)
            r = db_backup.create(src, dst)                   # процесс «работает»: WAL не перенесён в .db
            self.assertEqual(os.listdir(src), before)        # исходные файлы не тронуты
            self.assertIn("orchestrator.db", r["files"])
            self.assertGreater(r["files"]["agent_events.db"]["rows"]["agent_events"], 0)
            self.assertEqual(db_backup.verify(r["dest"])["problems"], [])
            os.makedirs(restored)
            for f in r["files"]:
                shutil.copy(os.path.join(r["dest"], f), restored)
            rt2 = Runtime(restored, clock=clock, fetcher=Fetcher(clock=clock, sleep=lambda s: None, opener=FakeNet()))
            self.assertEqual(rt2.orch.workflow(wf)["status"], "succeeded")
            self.assertEqual(rt2.journal.head_seq(), rt.journal.head_seq())
            with open(os.path.join(r["dest"], "orchestrator.db"), "ab") as fh:
                fh.write(b"x")                               # порча копии обнаруживается
            self.assertTrue(db_backup.verify(r["dest"])["problems"])


class Robustness(unittest.TestCase):
    def test_queue_full_rejects_instead_of_growing(self):
        rt, net, clock = rt_mem()
        rt.orch.max_active_workflows = 2
        rt.start("macro_brief", owner_user_id=1, require_owner_approval=True)
        rt.start("macro_brief", owner_user_id=1, require_owner_approval=True)
        with self.assertRaises(QueueFull):
            rt.start("macro_brief", owner_user_id=1)

    def test_concurrent_workflows_isolated(self):
        rt, net, clock = rt_mem()
        wfs = [rt.start("macro_brief", owner_user_id=u, idempotency_key=f"k{u}")["workflow_id"] for u in (1, 2, 3)]
        wfs.append(rt.start("calendar", owner_user_id=1)["workflow_id"])
        rt.drain(workers=4, sleep=lambda s: None)
        for wf in wfs:
            self.assertEqual(rt.orch.workflow(wf)["status"], "succeeded", wf)
        for u, wf in zip((1, 2, 3), wfs):
            ev = rt.journal.query(Viewer(u), workflow=wf, limit=1000)["events"]
            self.assertTrue(ev)
            self.assertEqual([e["wf_seq"] for e in ev], sorted(e["wf_seq"] for e in ev))
            self.assertEqual(sum(e["type"] == "handoff.ack" for e in ev), sum(e["type"] == "handoff.sent" for e in ev))
            other = rt.journal.query(Viewer(u), workflow=wfs[(u % 3)], limit=10)["events"]
            self.assertEqual(other, [])                      # чужой workflow не виден

    def test_disabled_employee_is_reported_not_faked(self):
        rt, net, clock = rt_mem()
        rt.registry.set_enabled("data_center.eurostat_collector", False, actor_id=1, ts="t")
        wf = run(rt)
        self.assertEqual(rt.orch.workflow(wf)["status"], "succeeded")
        rep = rt.orch.result(wf, "owner_report")
        self.assertIn("collect_eurostat: агент выключен", rep["text"])
        self.assertFalse(any("eurostat" in u for u in net.calls))
        self.assertFalse(any(t["agent_id"] == "data_center.eurostat_collector" for t in rt.orch.workflow(wf)["tasks"]))

    def test_restart_mid_workflow_recovers_without_duplicates(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
            clock = Clock()
            net = FakeNet()
            rt = Runtime(d, clock=clock, fetcher=Fetcher(clock=clock, sleep=lambda s: None, opener=net))
            wf = rt.start("macro_brief", owner_user_id=1)["workflow_id"]
            claimed = rt.orch.claim()                        # «процесс упал» посреди задачи: аренда не снята
            self.assertIsNotNone(claimed)
            rt.orch.run_until_idle(max_steps=2)
            del rt
            clock.advance(120)                               # аренда истекла, дедлайн workflow (600 с) — нет
            rt2 = Runtime(d, clock=clock, fetcher=Fetcher(clock=clock, sleep=lambda s: None, opener=net))
            rec = rt2.orch.recover()
            self.assertTrue(rec)
            rt2.drain(sleep=lambda s: None)
            w = rt2.orch.workflow(wf)
            self.assertEqual(w["status"], "succeeded", [(t["name"], t["status"]) for t in w["tasks"]])
            ev = rt2.journal.query(Viewer(1), workflow=wf, limit=2000)["events"]
            seqs = [e["server_seq"] for e in ev]
            self.assertEqual(len(seqs), len(set(seqs)))
            ids = [e["event_id"] for e in ev]
            self.assertEqual(len(ids), len(set(ids)))
            self.assertEqual(sum(e["type"] == "workflow.succeeded" for e in ev), 1)
            wfs = [e["wf_seq"] for e in ev]                  # нумерация внутри workflow продолжилась после перезапуска
            self.assertEqual(wfs, list(range(1, len(wfs) + 1)))

    def test_parallel_reads_share_connections_safely(self):
        """API читает реестр/журнал/квоты из пула потоков одновременно; соединения SQLite общие — нужен lock."""
        import threading
        rt, net, clock = rt_mem()
        run(rt)
        errors = []

        def reader():
            try:
                for _ in range(150):
                    rt.registry.all()
                    rt.fetcher.used_today("bls")
                    rt.journal.query(Viewer(None, is_owner=True), limit=50)
                    rt.orch.workflows(is_owner=True)
            except Exception as exc:  # noqa: BLE001
                errors.append(repr(exc))

        def toggler():
            try:
                for i in range(150):
                    rt.registry.set_enabled("data_center.eurostat_collector", bool(i % 2), actor_id=1, ts="t")
            except Exception as exc:  # noqa: BLE001
                errors.append(repr(exc))

        ts = [threading.Thread(target=reader) for _ in range(6)] + [threading.Thread(target=toggler)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        self.assertEqual(errors, [])

    def test_every_sqlite_call_is_locked(self):
        """Статическая проверка: вне __init__ обращения к общему соединению — только под lock, в _tx() или с con из _tx()."""
        import ast
        import pathlib
        bad = []
        for p in sorted(pathlib.Path(__file__).resolve().parents[1].joinpath("corp").glob("*.py")):
            tree = ast.parse(p.read_text(encoding="utf-8"))
            guarded = set()
            for n in ast.walk(tree):
                if isinstance(n, ast.FunctionDef) and (n.name in ("__init__", "_tx", "_bump")
                                                       or "con" in [a.arg for a in n.args.args]):  # con — из _tx()
                    guarded.update(id(m) for m in ast.walk(n))
                if isinstance(n, ast.With) and any(("lock" in ast.unparse(i.context_expr).lower()
                                                    or "_tx(" in ast.unparse(i.context_expr)
                                                    or "_new" in ast.unparse(i.context_expr)) for i in n.items):
                    guarded.update(id(m) for m in ast.walk(n))
            for n in ast.walk(tree):
                if (isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                        and n.func.attr in ("execute", "executescript", "executemany")
                        and "con" in ast.unparse(n.func.value) and id(n) not in guarded):
                    bad.append(f"{p.name}:{n.lineno}")
        self.assertEqual(bad, [])

    def test_all_sources_down_terminates_bounded(self):
        rt, net, clock = rt_mem(net=FakeNet(fail={"https://": [503] * 1000}))
        t0 = time.monotonic()
        wf = rt.start("macro_brief", owner_user_id=1)["workflow_id"]
        rt.drain(sleep=clock.advance)                        # паузы повторов идут по часам теста
        self.assertLess(time.monotonic() - t0, 30)           # без бесконечных циклов
        w = rt.orch.workflow(wf)
        self.assertIn(w["status"], ("failed", "succeeded"))
        self.assertTrue(all(t["attempts"] <= 3 for t in w["tasks"]))
        self.assertLessEqual(len(net.calls), 60)             # повторы ограничены


if __name__ == "__main__":
    unittest.main()
