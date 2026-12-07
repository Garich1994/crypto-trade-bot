"""Безопасный набор тестовых событий для 3D-офиса (docs/3d/sample_events.jsonl).

Источник — workflow «макро-бриф» на ФИКСТУРАХ (tests/corp_fixtures.py), без сети. Значения в payload — образец
структуры, а не реальные публикации. Идентификатор владельца — условный (1). Финансовых и торговых событий нет.
    python scripts/corp_sample_events.py
"""
from __future__ import annotations

import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from corp.http import Fetcher  # noqa: E402
from corp.journal import Viewer  # noqa: E402
from corp.runtime import Runtime  # noqa: E402
from tests.corp_fixtures import Clock, FakeNet  # noqa: E402


def main() -> int:
    clock = Clock()
    rt = Runtime(memory=True, clock=clock, fetcher=Fetcher(sleep=lambda s: None, opener=FakeNet(), clock=clock))
    rt.start_macro_brief(owner_user_id=1, idempotency_key="sample", require_owner_approval=True)
    rt.drain()
    wf = rt.orch.workflows(is_owner=True)[0]["workflow_id"]
    for t in rt.orch.workflow(wf)["tasks"]:
        if t["status"] == "awaiting_approval":
            rt.orch.approve(t["task_id"], actor_id=1)
    rt.drain()
    evs = rt.journal.query(Viewer(1, is_owner=True), limit=1000)["events"]
    out = os.path.join(ROOT, "docs", "3d", "sample_events.jsonl")
    with open(out, "w", encoding="utf-8", newline="\n") as f:
        for e in evs:
            f.write(json.dumps(e, ensure_ascii=False, sort_keys=True) + "\n")
    print(out, len(evs), sorted({e["type"] for e in evs}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
