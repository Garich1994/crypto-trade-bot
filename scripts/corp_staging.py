"""Изолированный локальный staging Phase 07: настоящее aiohttp-приложение + реальный workflow + проверка SSE.

    python scripts/corp_staging.py [--data-dir DIR] [--out docs/phase07_staging_run.json]

Что делает:
1. Поднимает create_app() на 127.0.0.1. БД — временная (tests.helpers.fresh_env), бот-токен — тестовый,
   production-секретов и production-базы нет. Corp API включён флагом CORP_API_ENABLED=1 только в этом процессе.
2. Владелец открывает SSE-поток (без курсора → snapshot) и через POST /api/corp/research запускает workflow
   «макро-бриф» на РЕАЛЬНЫХ официальных данных (BLS, NY Fed, Eurostat, Fed). События приходят в поток вживую.
3. Повтор (since=snapshot) должен дать те же события в том же порядке; продолжение по Last-Event-ID — без
   потерь и дублей; пользователь A не видит событий владельца; гость видит только heartbeat.
Сетевые запросы — только к источникам approved (corp/sources.py) в пределах суточных лимитов.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

OWNER, USER_A = 7100, 7001
W = {"X-CP-Request": "1"}


async def read_sse(client, path, headers, *, stop=None, timeout=10.0):
    out, cur = [], {}
    async with client.get(path, headers=headers) as r:
        if r.status != 200:
            return [{"event": "http_error", "status": r.status}]

        async def loop():
            while True:
                line = (await r.content.readline()).decode()
                if not line:
                    return
                line = line.rstrip("\n")
                if line == "":
                    if cur.get("event"):
                        out.append(dict(cur))
                        if stop and stop(out):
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


async def main(data_dir: str, out_path: str | None) -> int:
    os.environ.update({"CORP_DATA_DIR": data_dir, "CORP_SSE_POLL_S": "0.2", "CORP_SSE_HEARTBEAT_S": "1"})
    from tests.helpers import fresh_env, sign_init_data
    fresh_env(OWNER_TELEGRAM_IDS=str(OWNER), CORP_API_ENABLED="1")
    from aiohttp.test_utils import TestClient, TestServer
    from miniapp import server
    server.AUTO_REFRESH = False
    client = TestClient(TestServer(server.create_app(), host="127.0.0.1"))
    await client.start_server()
    res: dict = {"base_url": f"http://127.0.0.1:{client.server.port}", "data_dir": "временный каталог"}
    t0, c0 = time.time(), time.process_time()
    try:
        async def login(uid):
            r = await client.post("/api/auth/webapp", json={"init_data": sign_init_data(uid)}, headers=W)
            tok = (await r.json())["token"]
            client.session.cookie_jar.clear()
            return {"Authorization": f"Bearer {tok}"}
        ho, ha = await login(OWNER), await login(USER_A)

        guest = await (await client.get("/api/agents")).json()
        res["guest_agents"] = {"count": len(guest["agents"]),
                               "states": sorted({a["operational_state"] for a in guest["agents"]})}

        wf_holder: dict = {}

        def done(evs):
            wid = wf_holder.get("wf")
            return any(e["event"] == "agent_event" and e["data"]["type"].startswith("workflow.")
                       and e["data"]["type"] != "workflow.started" and e["data"]["workflow_id"] == wid for e in evs)

        live_task = asyncio.create_task(read_sse(client, "/api/events/stream", ho, stop=done, timeout=240))
        await asyncio.sleep(0.5)
        r = await client.post("/api/corp/research", json={"kind": "macro_brief"},
                              headers={**ho, **W, "X-Idempotency-Key": f"staging-{int(t0)}"})
        sub = await r.json()
        wf_holder["wf"] = wf = sub["workflow_id"]
        res["research_http_status"] = r.status
        for _ in range(1200):
            w = (await (await client.get(f"/api/corp/workflows/{wf}", headers=ho)).json())["workflow"]
            if w["status"] not in ("running", "pending"):
                break
            await asyncio.sleep(0.2)
        live = await live_task
        snap = next(e for e in live if e["event"] == "snapshot")       # первым идёт hello
        live_ev = [e for e in live if e["event"] == "agent_event"]
        res["workflow"] = {"id": wf, "status": w["status"],
                           "tasks": [{k: t[k] for k in ("name", "agent_id", "status", "attempts", "cpu_ms")}
                                     for t in w["tasks"]]}
        res["live_stream"] = {"first_event": snap["event"], "snapshot_seq": snap.get("id"),
                              "agent_events": len(live_ev),
                              "types": sorted({e["data"]["type"] for e in live_ev}),
                              "heartbeats": sum(e["event"] == "heartbeat" for e in live)}

        ids = [e["id"] for e in live_ev]
        replay = await read_sse(client, f"/api/events/stream?since={snap['id']}", ho,
                                stop=lambda o: sum(e["event"] == "agent_event" for e in o) >= len(ids), timeout=15)
        rids = [e["id"] for e in replay if e["event"] == "agent_event"]
        k = len(ids) // 2
        resume = await read_sse(client, "/api/events/stream", {**ho, "Last-Event-ID": str(ids[k])},
                                stop=lambda o: sum(e["event"] == "agent_event" for e in o) >= len(ids) - k - 1,
                                timeout=15)
        resids = [e["id"] for e in resume if e["event"] == "agent_event"]
        res["replay"] = {"same_ids_same_order": rids == ids, "events": len(rids),
                         "monotonic": all(b > a for a, b in zip(ids, ids[1:])),
                         "resume_from_id": ids[k], "resume_first_id": resids[0] if resids else None,
                         "resume_no_loss_no_dup": resids == ids[k + 1:]}

        ea = (await (await client.get("/api/events?since=0&limit=1000", headers=ha)).json())["events"]
        res["isolation"] = {"user_a_sees_owner_events": sum(e.get("owner_user_id") == OWNER for e in ea),
                            "user_a_events_total": len(ea)}
        g = await read_sse(client, "/api/events/stream?since=1", {}, timeout=3)
        res["guest_stream"] = {"agent_events": sum(e["event"] == "agent_event" for e in g),
                               "heartbeats": sum(e["event"] == "heartbeat" for e in g)}

        ov = await (await client.get("/api/corp/overview", headers=ho)).json()
        res["overview"] = {k: ov[k] for k in ("journal", "http_requests_today", "costs", "scheduler", "resources")}
        after = await (await client.get("/api/agents", headers=ho)).json()
        res["agents_after"] = {a["agent_id"]: [a["operational_state"], a["visual_state"]] for a in after["agents"]}
        rep = w.get("report") or {}
        res["report_text"] = (rep.get("text") if isinstance(rep, dict) else None) or \
            next((t.get("result", {}).get("text") for t in w["tasks"] if t["name"] == "owner_report"
                  and isinstance(t.get("result"), dict)), None)
        res["elapsed_s"] = round(time.time() - t0, 2)
        res["process_cpu_s"] = round(time.process_time() - c0, 2)
    finally:
        await client.close()
    print(json.dumps(res, ensure_ascii=False, indent=1, default=str))
    if out_path:
        with open(out_path, "w", encoding="utf-8") as f:
            json.dump(res, f, ensure_ascii=False, indent=1, default=str)
    ok = (res["workflow"]["status"] == "succeeded" and res["replay"]["same_ids_same_order"]
          and res["replay"]["resume_no_loss_no_dup"] and res["isolation"]["user_a_sees_owner_events"] == 0
          and res["guest_stream"]["agent_events"] == 0)
    print("STAGING:", "PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--data-dir")
    ap.add_argument("--out")
    a = ap.parse_args()
    d = a.data_dir or tempfile.mkdtemp(prefix="corp_staging_")
    raise SystemExit(asyncio.run(main(d, a.out)))
