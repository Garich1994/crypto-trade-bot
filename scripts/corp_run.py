"""Локальный запуск workflow «макро-бриф» на реальных официальных данных (Phase 07).

    python scripts/corp_run.py [--data-dir data/corp_local] [--approval]

Пишет журнал событий, очередь и версии макроданных в SQLite (data-dir), печатает отчёт, события и статистику.
Сетевые запросы — только к источникам со статусом approved (corp/sources.py), в пределах суточных лимитов.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from corp.journal import Viewer  # noqa: E402
from corp.runtime import Runtime  # noqa: E402

OWNER = 1  # условный идентификатор владельца в локальном прогоне (не Telegram id)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--data-dir", default=os.path.join("data", "corp_local"))
    ap.add_argument("--approval", action="store_true", help="добавить ворота подтверждения владельцем")
    ap.add_argument("--json", help="сохранить итог в файл")
    a = ap.parse_args()
    rt = Runtime(a.data_dir)
    t0, c0 = time.time(), time.process_time()
    sub = rt.start_macro_brief(owner_user_id=OWNER, require_owner_approval=a.approval)
    wf = sub["workflow_id"]
    rt.drain()
    if a.approval:
        for t in rt.orch.workflow(wf)["tasks"]:
            if t["status"] == "awaiting_approval":
                rt.orch.approve(t["task_id"], actor_id=OWNER)
        rt.drain()
    w = rt.orch.workflow(wf)
    rep = rt.orch.result(wf, "owner_report")
    ev = rt.journal.query(Viewer(OWNER), workflow=wf, limit=1000)
    print(f"workflow {wf}: {w['status']}")
    for t in w["tasks"]:
        print(f"  {t['name']:<24} {t['agent_id']:<46} {t['status']:<10} попыток {t['attempts']} cpu {t['cpu_ms']} мс")
    print()
    print(rep["text"] if rep else "отчёта нет")
    types = {}
    for e in ev["events"]:
        types[e["type"]] = types.get(e["type"], 0) + 1
    print("\nсобытия:", len(ev["events"]), types)
    print("журнал:", json.dumps(rt.journal.stats(), ensure_ascii=False))
    print("http-запросов в этом процессе:", rt.fetcher.requests_made, "; BLS сегодня:", rt.fetcher.used_today("bls"))
    print(f"время {time.time() - t0:.1f} с, CPU {time.process_time() - c0:.2f} с")
    if a.json:
        with open(a.json, "w", encoding="utf-8") as f:
            json.dump({"workflow": w, "report": rep, "events": ev["events"]}, f, ensure_ascii=False, indent=1,
                      default=str)
    return 0 if w["status"] == "succeeded" else 1


if __name__ == "__main__":
    raise SystemExit(main())
