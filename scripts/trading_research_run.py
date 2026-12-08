"""Реальный запуск workflow trading_research (личный режим, локально, изолированно).

    python scripts/trading_research_run.py --out DIR --history data/market_data.db --lab <КОПИЯ strategy_lab.db>

- рыночный отдел берёт публичные данные Gemini (личный режим), торговая команда — локальную дневную историю
  (Binance spot, вид использования research); реестр Strategy Lab — КОПИЯ (передаётся явно и копируется в DIR);
- все базы создаются в DIR; production, общие базы и data/ проекта не изменяются;
- виртуальное исполнение без потока котировок не выполняется (честный статус not_executed / nothing_to_execute);
- в stdout — только статусы шагов, счётчики событий и выводы без цен (ASCII JSON).
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def main(out: str | None, history: str, lab: str) -> dict:
    os.environ.setdefault("OWNER_TELEGRAM_IDS", "9002")
    os.environ.setdefault("SAFETY_MAX_DATA_AGE_SEC", "60")
    d = out or tempfile.mkdtemp(prefix="cp-trading-research-")
    os.makedirs(d, exist_ok=True)
    lab_copy = os.path.join(d, "strategy_lab.db")
    if not os.path.exists(lab_copy):
        shutil.copyfile(lab, lab_copy)
    os.environ["LAB_DB_PATH"] = lab_copy
    os.environ["PRIVATE_PAPER_DB_PATH"] = os.path.join(d, "paper.db")
    from core import roles
    from corp.journal import Viewer
    from corp.market_desk import MarketDesk
    from corp.runtime import Runtime
    from corp.trading_desk import LocalHistoryDaily, TradingDesk
    owner = sorted(roles.owner_ids())[0]
    desk = MarketDesk(store_path=os.path.join(d, "private_market.db"))
    trading = TradingDesk(market_desk=desk, daily=LocalHistoryDaily(history), lab_path=lab_copy)
    rt = Runtime(os.path.join(d, "corp"), market_desk=desk, trading_desk=trading)
    t0 = time.time()
    sub = rt.start("trading_research", owner_user_id=owner, idempotency_key=f"real-{int(t0)}")
    rt.drain()
    wid = sub["workflow_id"]
    wf = rt.orch.workflow(wid)
    rep = rt.orch.result(wid, "trading_report") or {}
    with open(os.path.join(d, "trading_report.txt"), "w", encoding="utf-8") as f:
        f.write(rep.get("text", "отчёт не построен") + "\n")
    with open(os.path.join(d, "trading_results.json"), "w", encoding="utf-8") as f:
        json.dump({t["name"]: rt.orch.result(wid, t["name"]) for t in wf["tasks"]}, f, ensure_ascii=False, indent=1,
                  default=str)
    evs = rt.journal.query(Viewer(owner, is_owner=True), since=0, limit=5000)["events"]
    types: dict[str, int] = {}
    for e in evs:
        if e.get("workflow_id") == wid:
            types[e["type"]] = types.get(e["type"], 0) + 1
    bt = rt.orch.result(wid, "backtest") or {}
    sk = rt.orch.result(wid, "skeptic_review") or {}
    pf = rt.orch.result(wid, "portfolio_plan") or {}
    pe = rt.orch.result(wid, "paper_execution") or {}
    fin = rt.orch.result(wid, "financial_control") or {}
    return {"dir": d, "workflow_id": wid, "status": wf["status"], "seconds": round(time.time() - t0, 1),
            "tasks": [(t["name"], t["agent_id"], t["status"], t.get("attempts")) for t in wf["tasks"]],
            "events": types, "study_id": bt.get("study_id"), "study_reused": bt.get("study_reused"),
            "results": [(r.get("family"), r.get("status"), (r.get("oos") or {}).get("sharpe"),
                         (r.get("benchmark") or {}).get("sharpe")) for r in bt.get("results", [])],
            "skeptic": [(v.get("family"), v.get("experimental_eligible")) for v in sk.get("verdicts", [])],
            "portfolio": pf.get("status"), "portfolio_reason": pf.get("reason"), "paper": pe.get("status"),
            "finance": fin.get("status")}


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--out")
    ap.add_argument("--history", required=True)
    ap.add_argument("--lab", required=True, help="КОПИЯ реестра Strategy Lab (оригинал не изменяется)")
    a = ap.parse_args()
    print(json.dumps(main(a.out, a.history, a.lab), indent=1, ensure_ascii=True))
