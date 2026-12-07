#!/usr/bin/env python3
"""Очередь Strategy Laboratory из командной строки (Phase 04.1).

  python scripts/lab_queue.py seed-phase04                 # записать в журнал данные, уже использованные в Phase 04
  python scripts/lab_queue.py submit --symbols BTCUSDT,ETHUSDT --tf 4h --start 2019-01-01 --end 2024-11-30 \
         [--strategies a,b] [--spread-bps 10] [--priority 0] [--title ...]
  python scripts/lab_queue.py run [--max-jobs 5]            # выполнить задания очереди (по одному)
  python scripts/lab_queue.py list

Хранилище истории — MDE_DB_PATH (по умолчанию data/market_data.db), реестр и очередь — LAB_DB_PATH.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("CRYPTOPILOT_NO_DOTENV", "1")

from market_data.events import EventBus  # noqa: E402
from market_data.history import HistoryStore  # noqa: E402
from strategy_lab.jobs import JobQueue, study_runner  # noqa: E402
from strategy_lab.registry import Registry  # noqa: E402

#: Что фактически использовала Phase 04 (реестр Phase 04: 4 исследования, 24 OOS-проверки — 1h ×3, включая
#: повтор для проверки воспроизводимости и прогон без издержек, и 4h ×1). Период и инструменты — из отчётов.
PHASE04 = {"symbols": ["BTCUSDT", "ETHUSDT", "SOLUSDT", "XRPUSDT", "BNBUSDT", "DOGEUSDT", "ADAUSDT", "AVAXUSDT",
                       "LINKUSDT", "LTCUSDT"],
           "tfs": ["1h", "4h"], "start_ms": 1733572800000, "end_ms": 1796652000000, "oos_tests": 24,
           "note": "Phase 04 (9ed8ffa): 4 исследования, 24 OOS-проверки, 2024-12-07…2026-12-07"}


def ms(d: str) -> int:
    return int(datetime.strptime(d, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp() * 1000)


def seed(reg: Registry) -> dict:
    if any(u.get("note") == PHASE04["note"] for u in reg.usage()):
        return {"seeded": False, "reason": "уже записано"}
    for s in PHASE04["symbols"]:
        for tf in PHASE04["tfs"]:
            reg.record_usage(source="binance", market="spot", symbol=s, tf=tf, segment="in_sample+oos",
                             start_ms=PHASE04["start_ms"], end_ms=PHASE04["end_ms"], note=PHASE04["note"])
    reg.record_external_tests(PHASE04["oos_tests"], PHASE04["note"])
    return {"seeded": True, "family_size_global": reg.global_family_size()}


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:  # noqa: BLE001
        pass
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("seed-phase04")
    s = sub.add_parser("submit")
    s.add_argument("--symbols", required=True)
    s.add_argument("--tf", required=True)
    s.add_argument("--start", required=True)
    s.add_argument("--end", required=True)
    s.add_argument("--strategies", default="")
    s.add_argument("--in-sample", type=float, default=0.7)
    s.add_argument("--fee", type=float, default=0.001)
    s.add_argument("--slippage-bps", type=float, default=5.0)
    s.add_argument("--spread-bps", type=float, default=0.0)
    s.add_argument("--n-boot", type=int, default=2000)
    s.add_argument("--seed", type=int, default=19)
    s.add_argument("--priority", type=int, default=0)
    s.add_argument("--title", default="")
    r = sub.add_parser("run")
    r.add_argument("--max-jobs", type=int, default=5)
    r.add_argument("--out-dir", default="")
    sub.add_parser("list")
    a = ap.parse_args()
    reg, q = Registry(), JobQueue()
    if a.cmd == "seed-phase04":
        print(json.dumps(seed(reg), ensure_ascii=False))
    elif a.cmd == "submit":
        p = {"symbols": a.symbols.split(","), "tf": a.tf, "start_ms": ms(a.start), "end_ms": ms(a.end),
             "in_sample": a.in_sample, "fee_rate": a.fee, "slippage_bps": a.slippage_bps, "spread_bps": a.spread_bps,
             "n_boot": a.n_boot, "seed": a.seed, "title": a.title}
        if a.strategies:
            p["strategies"] = a.strategies.split(",")
        job = q.submit(p, priority=a.priority, requested_by="owner:cli")
        print(json.dumps({k: job[k] for k in ("job_id", "status", "deduplicated")}, ensure_ascii=False))
    elif a.cmd == "run":
        store = HistoryStore()
        runner = study_runner(store, reg, bus=EventBus())
        for _ in range(a.max_jobs):
            job = q.run_next(runner)
            if job is None:
                break
            print(json.dumps({k: job.get(k) for k in ("job_id", "status", "error", "study_id", "summary")},
                             ensure_ascii=False), flush=True)
            if a.out_dir and job.get("study_id"):
                os.makedirs(a.out_dir, exist_ok=True)
                with open(os.path.join(a.out_dir, f"{job['study_id']}.json"), "w", encoding="utf-8") as f:
                    json.dump(reg.study(job["study_id"])["report"], f, ensure_ascii=False, indent=1, default=str)
    else:
        for j in q.list(50):
            print(json.dumps({k: j.get(k) for k in ("job_id", "status", "priority", "attempts", "study_id", "error")},
                             ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
