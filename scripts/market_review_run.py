"""Реальный запуск workflow market_review (личный режим владельца, данные Gemini) в изолированной среде.

    python scripts/market_review_run.py --out DIR

- все базы корпорации и личное хранилище свечей создаются в DIR (по умолчанию — новая временная папка);
  production, общие базы и data/ проекта не затрагиваются;
- если OWNER_TELEGRAM_IDS не задан, для этого процесса используется условный локальный id 9002;
- отчёт (с ценами Gemini — лицензия «personal/internal use») сохраняется только в DIR/market_report.txt и
  НЕ кладётся в репозиторий; в stdout — только статусы шагов (ASCII JSON).
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def main(out: str | None) -> dict:
    os.environ.setdefault("OWNER_TELEGRAM_IDS", "9002")
    os.environ.setdefault("SAFETY_MAX_DATA_AGE_SEC", "60")
    d = out or tempfile.mkdtemp(prefix="cp-market-review-")
    os.makedirs(d, exist_ok=True)
    from core import roles
    from corp.market_desk import MarketDesk
    from corp.runtime import Runtime
    owner = sorted(roles.owner_ids())[0]
    desk = MarketDesk(store_path=os.path.join(d, "private_market.db"))
    rt = Runtime(os.path.join(d, "corp"), market_desk=desk)
    t0 = time.time()
    sub = rt.start("market_review", owner_user_id=owner, idempotency_key=f"real-{int(t0)}")
    rt.drain()
    wf = rt.orch.workflow(sub["workflow_id"])
    rep = rt.orch.result(sub["workflow_id"], "market_report") or {}
    with open(os.path.join(d, "market_report.txt"), "w", encoding="utf-8") as f:
        f.write(rep.get("text", "отчёт не построен") + "\n")
    with open(os.path.join(d, "market_report.json"), "w", encoding="utf-8") as f:
        json.dump({k: rt.orch.result(sub["workflow_id"], k) for k in [t["name"] for t in wf["tasks"]]}, f,
                  ensure_ascii=False, indent=1, default=str)
    return {"dir": d, "workflow_id": sub["workflow_id"], "status": wf["status"], "seconds": round(time.time() - t0, 1),
            "tasks": [(t["name"], t["agent_id"], t["status"], (t.get("error") or "")[:120]) for t in wf["tasks"]],
            "usable": rep.get("usable_symbols"), "verdict": rep.get("validation_verdict"),
            "missing": rep.get("missing_data")}


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--out")
    print(json.dumps(main(ap.parse_args().out), indent=1, ensure_ascii=True))
