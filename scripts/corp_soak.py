"""Phase 07.1: нагрузочная и длительная проверка корпорации локально (фикстуры, без сети, без production).

    python scripts/corp_soak.py [--workflows 300] [--streams 10] [--events 600] [--out docs/phase071_soak.json]

1. Длительность и утечки: N workflow подряд (макро-бриф и календарь, по 4 одновременно). Каждые 25 — рабочий набор
   процесса после gc, размер БД (с WAL), строки журнала. Утечка — устойчивый рост памяти во второй половине прогона.
2. SSE под нагрузкой: `streams` пользователей × 2 потока + владелец; события пользователям с заданной частотой.
   Задержка доставки (p50/p95/max), полнота, отсутствие чужих событий, CPU процесса.
3. Очистка журнала: prune() на 100 000 строк — время и освобождение.
Число событий на workflow и байт на событие пересчитываются в прогноз роста при штатном расписании.
"""
from __future__ import annotations

import argparse
import asyncio
import gc
import json
import os
import statistics
import sys
import tempfile
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from scripts.corp_staging import W, read_sse  # noqa: E402
from scripts.corp_staging_multi import db_sizes, rss_mb  # noqa: E402

OWNER = 7100
DAY = [0]


def soak(rt, n: int) -> dict:
    samples, t0 = [], time.perf_counter()
    done = 0
    kinds = ("macro_brief", "calendar")
    while done < n:
        batch = min(4, n - done)
        for i in range(batch):
            rt.start(kinds[(done + i) % 2], owner_user_id=1 + (done + i) % 5, idempotency_key=f"soak-{done + i}")
        rt.drain(workers=4, sleep=lambda s: None)
        done += batch
        DAY[0] += 1
        if done % 25 == 0 or done == n:
            gc.collect()
            sizes = db_sizes(rt.data_dir)
            samples.append({"workflows": done, "rss_mb": rss_mb(), "db_mb": round(sum(sizes.values()) / 2 ** 20, 2),
                            "journal_rows": rt.journal.stats()["rows"], "elapsed_s": round(time.perf_counter() - t0, 1)})
    wfs = rt.orch.workflows(is_owner=True, limit=100000)
    st = {}
    for w in wfs:
        st[w["status"]] = st.get(w["status"], 0) + 1
    half = samples[len(samples) // 2:]
    growth = (half[-1]["rss_mb"] - half[0]["rss_mb"]) if half and half[0]["rss_mb"] else None
    per_wf = (samples[-1]["elapsed_s"] / n) if samples else None
    rows = samples[-1]["journal_rows"] if samples else 0
    db_bytes = sum(os.path.getsize(os.path.join(rt.data_dir, f)) for f in os.listdir(rt.data_dir) if f.endswith(".db"))
    return {"workflows": n, "statuses": st, "samples": samples, "seconds_per_workflow": round(per_wf, 4),
            "rss_growth_second_half_mb": None if growth is None else round(growth, 1),
            "events_per_workflow": round(rows / n, 1), "db_files_bytes_excl_wal": db_bytes,
            "bytes_per_event_all_dbs": round(db_bytes / max(rows, 1))}


async def sse_load(app, client, users: int, events: int, rate: float) -> dict:
    from tests.helpers import sign_init_data
    rt = app["corp"]

    async def login(uid):
        r = await client.post("/api/auth/webapp", json={"init_data": sign_init_data(uid)}, headers=W)
        tok = (await r.json())["token"]
        client.session.cookie_jar.clear()
        return {"Authorization": f"Bearer {tok}"}
    uids = [8000 + i for i in range(users)]
    hdr = {u: await login(u) for u in uids}
    ho = await login(OWNER)
    start_seq = rt.journal.head_seq()
    recv: dict[tuple, list] = {}
    per_user = {u: 0 for u in uids}
    for i in range(events):
        per_user[uids[i % users]] += 1

    def collector(key, headers):
        async def run():
            out, cur, t_recv = [], {}, []
            async with client.get(f"/api/events/stream?since={start_seq}", headers=headers) as r:
                async def loop():
                    while True:
                        line = (await r.content.readline()).decode()
                        if not line:
                            return
                        line = line.rstrip("\n")
                        if line == "":
                            if cur.get("event") == "agent_event":
                                out.append(cur["data"])
                                t_recv.append(time.time())
                                if key[0] != OWNER and len(out) >= per_user[key[0]]:
                                    return
                            cur.clear()
                        elif line.startswith("event: "):
                            cur["event"] = line[7:]
                        elif line.startswith("data: "):
                            cur["data"] = json.loads(line[6:])
                try:
                    await asyncio.wait_for(loop(), events / rate + 10)
                except asyncio.TimeoutError:
                    pass
            recv[key] = list(zip(out, t_recv))
        return run()

    tasks = [asyncio.create_task(collector((u, k), hdr[u])) for u in uids for k in (0, 1)]
    tasks.append(asyncio.create_task(collector((OWNER, 0), ho)))
    await asyncio.sleep(1.0)
    c0 = time.process_time()

    def emitter():
        for i in range(events):
            u = uids[i % users]
            rt.orch.emit("task.progress", "intelligence.macro_analyst", owner_user_id=u,
                         payload={"sent": time.time(), "i": i})
            time.sleep(1 / rate)
    th = threading.Thread(target=emitter)
    t_emit = time.time()
    th.start()
    await asyncio.to_thread(th.join)
    await asyncio.gather(*tasks)
    cpu = time.process_time() - c0
    lat, complete, leaks = [], True, 0
    for (u, k), items in recv.items():
        if u == OWNER:
            continue
        mine = [d for d, _ in items]
        leaks += sum(d.get("owner_user_id") != u for d in mine)
        complete &= len(mine) == per_user[u]
        lat += [(t - d["payload"]["sent"]) * 1000 for d, t in items]
    lat.sort()
    own = len(recv.get((OWNER, 0), []))
    return {"user_streams": users * 2, "owner_streams": 1, "events": events, "rate_per_s": rate,
            "poll_s": float(os.environ.get("CORP_SSE_POLL_S", 1.0)),
            "latency_ms": {"p50": round(statistics.median(lat)), "p95": round(lat[int(len(lat) * 0.95) - 1]),
                           "max": round(lat[-1])} if lat else None,
            "all_streams_complete": complete, "foreign_events_delivered": leaks, "owner_received": own,
            "process_cpu_s": round(cpu, 2), "wall_s": round(time.time() - t_emit, 1)}


def prune_bench(n: int) -> dict:
    from corp.journal import EventJournal
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
        j = EventJournal(os.path.join(d, "j.db"))
        t0 = time.perf_counter()
        base = {"type": "task.progress", "visibility": "owner", "agent_id": "operations.scheduler", "schema_version": 1,
                "payload": {"x": "y" * 200}}
        for k in range(0, n, 1000):
            j.append_many([{**base, "event_id": f"e{k + i}", "ts": "2026-11-01T00:00:00.000Z"} for i in range(1000)])
        ins = time.perf_counter() - t0
        size_before = sum(os.path.getsize(os.path.join(d, f)) for f in os.listdir(d) if f.startswith("j.db"))
        t1 = time.perf_counter()
        removed = j.prune()
        pr = time.perf_counter() - t1
        q0 = time.perf_counter()
        from corp.journal import Viewer
        j.query(Viewer(None, is_owner=True), since=0, limit=1000)
        q = time.perf_counter() - q0
        return {"rows_inserted": n, "insert_s": round(ins, 2), "db_mb": round(size_before / 2 ** 20, 1),
                "pruned_rows": removed, "prune_s": round(pr, 2), "query_1000_after_prune_ms": round(q * 1000, 1),
                "note": "события датированы 2026-11-01 — старше 30 дней, поэтому prune удаляет их по сроку"}


async def main(a) -> int:
    d = tempfile.mkdtemp(prefix="corp_soak_")
    # все тестовые пользователи входят с одного IP: лимит входов (10/мин на IP) поднят только в этом процессе
    os.environ.update({"CORP_DATA_DIR": d, "CORP_SSE_PER_USER": "2", "CORP_SSE_TOTAL": "50"})
    from tests.helpers import fresh_env
    fresh_env(OWNER_TELEGRAM_IDS=str(OWNER), CORP_API_ENABLED="1", RATE_LIMIT_SCALE="10")
    from aiohttp.test_utils import TestClient, TestServer
    from corp import api as corp_api
    from corp.http import Fetcher
    from corp.runtime import Runtime
    from miniapp import server
    from tests.corp_fixtures import FakeNet
    # суточные квоты источников — не предмет нагрузочного теста: часы сборщика сдвигаются на сутки на каждую партию
    rt = Runtime(d, fetcher=Fetcher(os.path.join(d, "http_quota.db"), sleep=lambda s: None, opener=FakeNet(),
                                    clock=lambda: time.time() + 86400 * DAY[0]))
    corp_api.RUNTIME_FACTORY = lambda: rt
    res = {"mode": "локально, фикстуры без сети", "python": sys.version.split()[0], "platform": sys.platform,
           "rss_mb_start": rss_mb()}
    res["soak"] = await asyncio.to_thread(soak, rt, a.workflows)
    server.AUTO_REFRESH = False
    app = server.create_app()
    client = TestClient(TestServer(app, host="127.0.0.1"))
    await client.start_server()
    try:
        res["sse"] = await sse_load(app, client, a.streams, a.events, a.rate)
        gc.collect()
        res["rss_mb_after_sse"] = rss_mb()
    finally:
        await client.close()
    res["prune"] = await asyncio.to_thread(prune_bench, a.prune_rows)
    s = res["soak"]
    daily_events = s["events_per_workflow"] * 3                 # штатное расписание: 1 бриф/сутки + 2 календаря
    res["projection"] = {"scheduled_workflows_per_day": 3, "events_per_day_approx": round(daily_events),
                         "journal_rows_30d_retention": round(daily_events * 30),
                         "db_mb_30d_approx": round(daily_events * 30 * s["bytes_per_event_all_dbs"] / 2 ** 20, 1),
                         "note": "оценка по среднему на workflow из этого прогона; макро-хранилище растёт только "
                                 "на новые значения и пересмотры"}
    print(json.dumps(res, ensure_ascii=False, indent=1))
    if a.out:
        with open(a.out, "w", encoding="utf-8") as f:
            json.dump(res, f, ensure_ascii=False, indent=1)
    sse = res["sse"]
    ok = (s["statuses"].get("succeeded") == a.workflows and sse["all_streams_complete"]
          and sse["foreign_events_delivered"] == 0 and (s["rss_growth_second_half_mb"] or 0) < 30)
    print("SOAK:", "PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--workflows", type=int, default=300)
    ap.add_argument("--streams", type=int, default=10)
    ap.add_argument("--events", type=int, default=600)
    ap.add_argument("--rate", type=float, default=50.0)
    ap.add_argument("--prune-rows", type=int, default=100000)
    ap.add_argument("--out")
    raise SystemExit(asyncio.run(main(ap.parse_args())))
