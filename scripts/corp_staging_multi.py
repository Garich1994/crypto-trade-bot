"""Phase 07.1: изолированный локальный staging нескольких одновременных workflow на реальных официальных данных.

    python scripts/corp_staging_multi.py [--out docs/phase071_staging_run.json]

Что проверяет (настоящее aiohttp-приложение на 127.0.0.1, временная БД, тестовый бот-токен, без production):
1. Одновременно запускаются «макро-бриф» и «календарь» через POST /api/corp/research; повторный POST с тем же
   X-Idempotency-Key не создаёт второй workflow.
2. Поток владельца: hello → snapshot → события обоих workflow; порядок wf_seq внутри каждого workflow;
   повтор с курсора и продолжение по Last-Event-ID — без потерь и дублей; пользователь A и гость чужого не видят.
3. Отмена workflow в очереди — без сетевых запросов.
4. Планировщик (CorpService.tick, без фонового цикла): назначенные задания выполняются один раз; второй макро-бриф
   сообщает, что изменилось с прошлого отчёта (на реальных данных — честно, в том числе «изменений нет»).
5. «Перезапуск процесса»: новый Runtime на том же каталоге — нумерация журнала продолжается, зависших задач нет.
Сетевые запросы — только к источникам approved (corp/sources.py) в пределах суточных лимитов: BLS ≈ 5 запросов.
"""
from __future__ import annotations

import argparse
import asyncio
import ctypes
import json
import os
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from scripts.corp_staging import OWNER, USER_A, W, read_sse  # noqa: E402

TERMINAL = ("workflow.succeeded", "workflow.failed", "workflow.cancelled")


def rss_mb() -> float | None:
    """Рабочий набор процесса: /proc на Linux, GetProcessMemoryInfo на Windows (без psutil)."""
    try:
        with open("/proc/self/status", encoding="utf-8") as f:
            for line in f:
                if line.startswith("VmRSS:"):
                    return round(int(line.split()[1]) / 1024, 1)
    except OSError:
        pass
    if os.name == "nt":
        class PMC(ctypes.Structure):
            _fields_ = [("cb", ctypes.c_ulong), ("PageFaultCount", ctypes.c_ulong)] + \
                       [(n, ctypes.c_size_t) for n in ("PeakWorkingSetSize", "WorkingSetSize", "QuotaPeakPagedPoolUsage",
                                                       "QuotaPagedPoolUsage", "QuotaPeakNonPagedPoolUsage",
                                                       "QuotaNonPagedPoolUsage", "PagefileUsage", "PeakPagefileUsage")]
        c = PMC()
        c.cb = ctypes.sizeof(PMC)
        k = ctypes.windll.kernel32
        k.GetCurrentProcess.restype = ctypes.c_void_p
        ctypes.windll.psapi.GetProcessMemoryInfo.argtypes = [ctypes.c_void_p, ctypes.POINTER(PMC), ctypes.c_ulong]
        if ctypes.windll.psapi.GetProcessMemoryInfo(k.GetCurrentProcess(), ctypes.byref(c), c.cb):
            return round(c.WorkingSetSize / 2 ** 20, 1)
    return None


def db_sizes(d: str) -> dict:
    return {f: os.path.getsize(os.path.join(d, f)) for f in sorted(os.listdir(d)) if f.endswith((".db", ".db-wal"))}


async def main(data_dir: str, out_path: str | None, offline: bool = False) -> int:
    os.environ.update({"CORP_DATA_DIR": data_dir, "CORP_SSE_POLL_S": "0.2", "CORP_SSE_HEARTBEAT_S": "1"})
    os.environ.pop("CORP_SCHEDULER_ENABLED", None)                 # фоновый цикл не запускаем; tick — вручную
    from tests.helpers import fresh_env, sign_init_data
    fresh_env(OWNER_TELEGRAM_IDS=str(OWNER), CORP_API_ENABLED="1")
    from aiohttp.test_utils import TestClient, TestServer
    from corp.journal import Viewer
    from corp.runtime import Runtime
    from miniapp import server
    server.AUTO_REFRESH = False
    if offline:                                                      # отладка сценария на фикстурах, без сети
        from corp import api as corp_api
        from corp.http import Fetcher
        from tests.corp_fixtures import FakeNet
        corp_api.RUNTIME_FACTORY = lambda: Runtime(data_dir, fetcher=Fetcher(os.path.join(data_dir, "http_quota.db"),
                                                                              sleep=lambda s: None, opener=FakeNet()))
    app = server.create_app()
    client = TestClient(TestServer(app, host="127.0.0.1"))
    await client.start_server()
    res: dict = {"data_dir": "временный каталог", "mode": "offline-фикстуры" if offline else "реальные источники",
                 "rss_mb_start": rss_mb()}
    t0, c0 = time.time(), time.process_time()
    checks: dict[str, bool] = {}
    try:
        async def login(uid):
            r = await client.post("/api/auth/webapp", json={"init_data": sign_init_data(uid)}, headers=W)
            tok = (await r.json())["token"]
            client.session.cookie_jar.clear()
            return {"Authorization": f"Bearer {tok}"}
        ho, ha = await login(OWNER), await login(USER_A)
        rt = app["corp"]

        wf_ids: list[str] = []

        def all_done(evs):
            ends = {e["data"]["workflow_id"] for e in evs if e["event"] == "agent_event" and e["data"]["type"] in TERMINAL}
            return len(wf_ids) == 2 and set(wf_ids) <= ends

        live_task = asyncio.create_task(read_sse(client, "/api/events/stream", ho, stop=all_done, timeout=300))
        await asyncio.sleep(0.5)
        key = f"multi-{int(t0)}"
        posts = await asyncio.gather(
            client.post("/api/corp/research", json={"kind": "macro_brief"}, headers={**ho, **W, "X-Idempotency-Key": key}),
            client.post("/api/corp/research", json={"kind": "calendar"}, headers={**ho, **W,
                                                                                 "X-Idempotency-Key": key + "-cal"}))
        subs = [await p.json() for p in posts]
        wf_ids.extend(s["workflow_id"] for s in subs)
        dup = await (await client.post("/api/corp/research", json={"kind": "macro_brief"},
                                       headers={**ho, **W, "X-Idempotency-Key": key})).json()
        checks["idempotent_duplicate"] = dup.get("duplicate") is True and dup["workflow_id"] == wf_ids[0]
        live = await live_task
        kinds = {}
        for wid in wf_ids:
            w = (await (await client.get(f"/api/corp/workflows/{wid}", headers=ho)).json())["workflow"]
            kinds[w["kind"]] = w
        res["concurrent"] = {k: {"status": w["status"], "tasks": [[t["name"], t["status"], t["attempts"], t["cpu_ms"]]
                                                                   for t in w["tasks"]]} for k, w in kinds.items()}
        checks["both_succeeded"] = all(w["status"] == "succeeded" for w in kinds.values())

        names = [e["event"] for e in live]
        live_ev = [e for e in live if e["event"] == "agent_event"]
        hello = live[0]["data"] if live and live[0]["event"] == "hello" else {}
        checks["hello_then_snapshot"] = names[:2] == ["hello", "snapshot"] and hello.get("scope") == "owner"
        per_wf = {wid: [e["data"]["wf_seq"] for e in live_ev if e["data"].get("workflow_id") == wid] for wid in wf_ids}
        checks["wf_seq_ordered_per_workflow"] = all(s == sorted(s) and len(s) == len(set(s)) for s in per_wf.values())
        interleaved = [e["data"].get("workflow_id") for e in live_ev if e["data"].get("workflow_id") in wf_ids]
        res["live_stream"] = {"agent_events": len(live_ev), "per_workflow": {k: len(v) for k, v in per_wf.items()},
                              "switches_between_workflows": sum(a != b for a, b in zip(interleaved, interleaved[1:])),
                              "heartbeats": names.count("heartbeat")}

        snap_id = next(e["id"] for e in live if e["event"] == "snapshot")
        ids = [e["id"] for e in live_ev]
        replay = await read_sse(client, f"/api/events/stream?since={snap_id}", ho,
                                stop=lambda o: sum(e["event"] == "agent_event" for e in o) >= len(ids), timeout=20)
        rids = [e["id"] for e in replay if e["event"] == "agent_event"]
        k = len(ids) // 3
        resume = await read_sse(client, "/api/events/stream", {**ho, "Last-Event-ID": str(ids[k])},
                                stop=lambda o: sum(e["event"] == "agent_event" for e in o) >= len(ids) - k - 1,
                                timeout=20)
        resids = [e["id"] for e in resume if e["event"] == "agent_event"]
        checks["replay_same_order"] = rids == ids
        checks["resume_no_loss_no_dup"] = resids == ids[k + 1:]

        ea = (await (await client.get("/api/events?since=0&limit=1000", headers=ha)).json())["events"]
        checks["user_a_isolated"] = not any(e.get("owner_user_id") == OWNER for e in ea)
        ga = await read_sse(client, "/api/events/stream?since=0", {}, timeout=3)
        checks["guest_sees_nothing_private"] = (not any(e["event"] == "agent_event" for e in ga)
                                                and ga[0]["data"]["scope"] == "guest")
        foreign = await client.get(f"/api/corp/workflows/{wf_ids[0]}", headers=ha)
        checks["foreign_workflow_404"] = foreign.status == 404

        calls_before = sum(rt.fetcher.used_today(s) for s in ("bls", "nyfed", "eurostat", "fed_board"))
        sub = rt.start("calendar", owner_user_id=OWNER, idempotency_key=key + "-cancel")
        n = rt.orch.cancel(sub["workflow_id"], actor_id=OWNER)
        rt.drain()
        wc = rt.orch.workflow(sub["workflow_id"])
        calls_after = sum(rt.fetcher.used_today(s) for s in ("bls", "nyfed", "eurostat", "fed_board"))
        checks["cancel_queued_no_network"] = wc["status"] == "cancelled" and calls_after == calls_before and n >= 1

        tick1 = await asyncio.to_thread(app["corp_service"].tick)
        tick2 = await asyncio.to_thread(app["corp_service"].tick)
        checks["scheduler_runs_once_per_slot"] = tick1 == {"macro_brief": "ok", "calendar": "ok"} and tick2 == {}
        sched_wf = [w for w in rt.orch.workflows(is_owner=True) if w["owner_user_id"] is None and w["kind"] == "macro_brief"]
        rep2 = rt.orch.result(sched_wf[0]["workflow_id"], "owner_report") if sched_wf else {}
        ch = (rep2 or {}).get("sections", {}).get("changes", {})
        res["second_brief_changes"] = {"first_collection": ch.get("first_collection"), "counts": ch.get("counts"),
                                       "lines": [ln for ln in (rep2 or {}).get("text", "").splitlines()
                                                 if "пересмотр" in ln or "новое значение" in ln or "новых значений" in ln][:8]}
        checks["second_brief_reports_changes_honestly"] = ch.get("first_collection") is False and \
            isinstance(ch.get("counts"), dict)
        cal = [w for w in rt.orch.workflows(is_owner=True) if w["kind"] == "calendar" and w["status"] == "succeeded"]
        calrep = rt.orch.result(cal[0]["workflow_id"], "calendar_report") if cal else {}
        res["calendar_upcoming"] = [[e["date"], e["title"], e["source"]]
                                    for e in (calrep or {}).get("sections", {}).get("upcoming", [])][:10]
        res["calendar_unavailable"] = (calrep or {}).get("sections", {}).get("unavailable")

        ov = await (await client.get("/api/corp/overview", headers=ho)).json()
        res["overview"] = {k: ov[k] for k in ("journal", "http_requests_today", "http_limits", "costs", "staff", "storage")}
        res["overview"]["errors"] = len(ov["errors"])
        head1 = rt.journal.head_seq()

        rt2 = Runtime(data_dir)                                          # «перезапуск»: тот же каталог, новый процесс
        rec = rt2.orch.recover()
        stuck = [t for w in rt2.orch.workflows(is_owner=True) for t in (rt2.orch.workflow(w["workflow_id"]) or {}).get(
            "tasks", []) if t["status"] in ("running", "queued", "pending")]
        e = rt2.orch.emit("system.recover", "operations.scheduler", payload={"note": "staging restart"})
        checks["restart_continues_numbering"] = (e["server_seq"] == head1 + 1 and not stuck)
        res["restart"] = {"head_before": head1, "first_after": e["server_seq"], "recovered": rec,
                          "stuck_tasks": len(stuck), "workflows_visible": len(rt2.orch.workflows(is_owner=True))}
        checks["no_trading_permissions"] = all(
            (rt2.orch.result(w["workflow_id"], "owner_report") or {}).get("trading_permission", "none") == "none"
            for w in rt2.orch.workflows(is_owner=True) if w["kind"] == "macro_brief" and w["status"] == "succeeded")
        res["journal_events_total"] = rt2.journal.stats()
        res["db_bytes"] = db_sizes(data_dir)
        res["elapsed_s"] = round(time.time() - t0, 2)
        res["process_cpu_s"] = round(time.process_time() - c0, 2)
        res["rss_mb_end"] = rss_mb()
        _ = Viewer
    finally:
        await client.close()
    res["checks"] = checks
    ok = all(checks.values())
    print(json.dumps(res, ensure_ascii=False, indent=1, default=str))
    if out_path:
        with open(out_path, "w", encoding="utf-8") as f:
            json.dump(res, f, ensure_ascii=False, indent=1, default=str)
    print("STAGING-MULTI:", "PASS" if ok else "FAIL", [k for k, v in checks.items() if not v])
    return 0 if ok else 1


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--data-dir")
    ap.add_argument("--out")
    ap.add_argument("--offline", action="store_true", help="фикстуры вместо сети (отладка сценария)")
    a = ap.parse_args()
    d = a.data_dir or tempfile.mkdtemp(prefix="corp_staging_multi_")
    raise SystemExit(asyncio.run(main(d, a.out, a.offline)))
