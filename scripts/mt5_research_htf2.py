"""Пакет «HTF2: сжатие, шок, выход R:R 3» (предрегистрация: brokers/mt5/research/htf2_batch.py) по протоколу mt5-2.

    C:/Users/apkar/crypto-trade-bot/.venv/Scripts/python.exe scripts/mt5_research_htf2.py --scratch [--only k1,k2]
    C:/Users/apkar/crypto-trade-bot/.venv/Scripts/python.exe scripts/mt5_research_htf2.py        # официальный, один раз

Порядок: серия и ВСЕ гипотезы пакета — в каталог реестра (`registered`) ДО первого теста → `discovery.run_cycle`
(IS, walk-forward, стабильность, единственная OOS, Holm внутри пакета, Бонферрони по реестру, Skeptic) для гипотез с
открываемой OOS; затем тот же цикл без OOS для `OOS_CLOSED` → привязка к серии → отчёт.

Данные: история хранилища без битых свечей брокера (`htf2_families.CleanHistory`). Дополнительно (предрегистрировано):
для наводок Shadow с открытой OOS — та же OOS без последних 90 дней (без перенастройки); исполнимость — риск до стопа
на минимальном лоте по ТЕКУЩЕМУ ATR каждого инструмента против $25.

`--scratch` — временный реестр, OOS не открывается; число точек сетки записывается в учёт испытаний ОСНОВНОГО
реестра (вид scratch). Терминал не нужен, ордеров нет; допуски, права и настройки отдела не меняются.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import numpy as np  # noqa: E402

from brokers.mt5.history import MT5History  # noqa: E402
from brokers.mt5.research import discovery as D  # noqa: E402
from brokers.mt5.research import features as F  # noqa: E402
from brokers.mt5.research import htf2_batch as HB  # noqa: E402
from brokers.mt5.research import htf2_families as H2  # noqa: E402
from brokers.mt5.research import protocol as PR  # noqa: E402
from brokers.mt5.research.pipeline import KIND_NOTE, Journal  # noqa: E402
from brokers.mt5.research.report import markdown  # noqa: E402
from strategy_lab import stats as st  # noqa: E402
from strategy_lab.registry import Registry  # noqa: E402

PRIVATE = Path(os.path.expanduser("~")) / "cp-private" / "mt5"
ROLE = "market_research.quant_researcher"
MAX_RISK_USD = 25.0


def preregister(reg: Registry, batch) -> str:
    done = [h.key for h in batch if reg.prior_studies(h.family, h.tf, PR.SOURCE)
            or (reg.catalog_item(h.key) or {}).get("status") not in (None, "registered")]
    if done:
        raise SystemExit(f"пакет уже исследовался ({len(done)}: {', '.join(done[:5])}) — повтор запрещён протоколом")
    sid = next((s["series_id"] for s in reg.series() if s["title"] == HB.SERIES_TITLE), None)
    if sid is None:
        sid = reg.create_series(HB.SERIES_TITLE, HB.SERIES_RATIONALE)
    for h in batch:
        reg.catalog_upsert(h.key, family=h.family, tf=h.tf, rationale=h.rationale, status="registered",
                           source="htf2_batch", actor=ROLE, reason="предрегистрация пакета до теста")
    return sid


def executability(data: PR.Data, stop_atr: float) -> dict:
    """Риск до стопа на минимальном лоте по ATR(14) последнего закрытого бара каждого инструмента, USD."""
    per = {}
    for s, b in data.bars.items():
        a = float(F.atr(b)[-1])
        c = data.costs(s)
        vmin = float(data.specs[s].get("volume_min") or 0.01)
        per[s] = round(float(c.usd((stop_atr * a + c.slip) * c.cs, int(b.t[-1]))) * vmin, 2)
    ok = [s for s, v in per.items() if v <= MAX_RISK_USD]
    return {"stop_atr": stop_atr, "max_risk_usd": MAX_RISK_USD, "min_lot_risk_usd": per,
            "executable": sorted(ok), "executable_share": round(len(ok) / len(per), 3) if per else None}


def lead_secondary(data: PR.Data, r: dict) -> dict:
    """OOS без последних LEAD_WINDOW_DAYS дней — те же параметры (предрегистрированная часть единственной OOS)."""
    t1 = data.end + 1 - HB.LEAD_WINDOW_DAYS * 86400
    tr = PR.run(data, r["family"], r["selected_params"], t0=data.oos_start, t1=t1)
    s = PR._brief(st.summarize(PR._r(tr), seed=19, n_boot=1000))
    return {"window": [PR._iso(data.oos_start), PR._iso(t1)], **s,
            "passes": bool((s.get("expectancy_r") or -1) > 0)}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--scratch", action="store_true")
    ap.add_argument("--only", default="", help="ключи пакета через запятую (для --scratch)")
    ap.add_argument("--out", default=str(PRIVATE / "research"))
    ap.add_argument("--max-hours", type=float, default=3.0)
    a = ap.parse_args()
    only = {x for x in a.only.split(",") if x}
    if only and not a.scratch:
        raise SystemExit("--only — только для --scratch: официальный прогон — весь предрегистрированный пакет")
    batch = tuple(h for h in HB.BATCH if not only or h.key in only)
    live_path = Path(os.environ.get("MT5_LAB_DB_PATH") or PRIVATE / "strategy_lab_mt5.db")
    reg_path = Path(tempfile.mkdtemp()) / "scratch.db" if a.scratch else live_path
    reg = Registry(reg_path)
    t0 = time.time()
    trials_before = reg.total_trials()
    series_id = preregister(reg, batch)
    j = Journal()
    j.add(ROLE, f"серия «{HB.SERIES_TITLE}»: предрегистрировано {len(batch)} гипотез, "
          f"{HB.grid_points(batch)} точек сетки; обоснование записано в реестр до теста")
    hist = H2.CleanHistory(MT5History())
    cache: dict = {}
    budget = D.Budget(max_studies=len(batch), max_seconds=int(a.max_hours * 3600), nice=False)
    open_b = tuple(h for h in batch if h.key not in HB.OOS_CLOSED)
    closed_b = tuple(h for h in batch if h.key in HB.OOS_CLOSED)
    outs = []
    if open_b:
        outs.append(D.run_cycle(reg, hist, catalog=open_b, budget=budget, allow_oos=not a.scratch, journal=j,
                                data_cache=cache))
    if closed_b:
        j.add(ROLE, f"без OOS по предрегистрации: {', '.join(h.key for h in closed_b)}")
        outs.append(D.run_cycle(reg, hist, catalog=closed_b, budget=budget, allow_oos=False, journal=j,
                                data_cache=cache))
    results = [r for o in outs for r in o["results"]]
    for r in results:
        reg.link_study(r["study_id"], series_id)
        key = f"{r['family']}|{r['tf']}"
        data = cache[r["tf"]]
        sp = (r.get("selected_params") or {}).get("stop_atr")
        if sp is not None:
            r["executability_now"] = executability(data, sp)
        if key in HB.LEADS and r.get("oos"):
            r["oos_without_lead_window"] = lead_secondary(data, r)
            if r.get("status") == "confirmed_oos" and not r["oos_without_lead_window"]["passes"]:
                r["lead_note"] = "OOS без последних 90 дней ≤ 0 — по предрегистрации не считается подтверждением"
        if key in HB.OOS_CLOSED and r.get("decision") == "passed_gate_no_oos":
            r["status"] = r["decision"] = "passed_gate_oos_closed"
    if a.scratch:
        n = HB.grid_points([h for h in batch if any(r["family"] == h.family and r["tf"] == h.tf for r in results)])
        Registry(live_path).record_trials(
            "scratch", n, f"{time.strftime('%Y-%m-%d', time.gmtime())}: проверка кода пакета «{HB.SERIES_TITLE}» во "
            f"временном реестре (--scratch): {len(results)} исследований, {n} точек сетки, OOS не открывался; "
            "те же сочетания входят в официальный прогон — учтены повторно (консервативно)")
    datasets = {tf: {"symbols": sorted(d.bars), "excluded": d.excluded,
                     "dev": [PR._iso(d.start), PR._iso(d.oos_start)] if d.bars else None,
                     "oos": [PR._iso(d.oos_start), PR._iso(d.end)] if d.bars else None} for tf, d in cache.items()}
    rep = {"generated_at": PR._iso(time.time()), "source": PR.SOURCE, "methodology": PR.METHODOLOGY,
           "code_hash": PR.code_hash(), "git_commit": PR.git_commit(), "scratch": a.scratch, "registry": str(reg_path),
           "series": {"series_id": series_id, "title": HB.SERIES_TITLE, "rationale": HB.SERIES_RATIONALE},
           "batch": [h.key for h in batch], "trials_before": trials_before, "trials": reg.total_trials(),
           "datasets": datasets, "dropped_broken_bars": hist.dropped, "agents_note": KIND_NOTE,
           "skipped": [k for o in outs for k in o["skipped"]], "remaining": [k for o in outs for k in o["remaining"]],
           "stopped": [o["stopped"] for o in outs if o["stopped"]], "proposals": [p for o in outs for p in o["proposals"]],
           "journal": j.to_list(), "results": results, "elapsed_s": round(time.time() - t0)}
    dst = Path(a.out)
    dst.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
    tag = ("scratch-" if a.scratch else "") + "htf2-"
    (dst / f"report-{tag}{stamp}.json").write_text(json.dumps(rep, ensure_ascii=False, default=str, indent=1),
                                                  encoding="utf-8")
    (dst / f"report-{tag}{stamp}.md").write_text(markdown(rep), encoding="utf-8")
    for r in results:
        print(json.dumps({"key": f"{r['family']}|{r['tf']}", "decision": r.get("status") or r.get("decision"),
                          "sel": r.get("selected_params"),
                          "is": (r.get("in_sample") or {}).get("expectancy_r"),
                          "is_n": (r.get("in_sample") or {}).get("trades"),
                          "wf": (r.get("walk_forward") or {}).get("expectancy_r"),
                          "wf_n": (r.get("walk_forward") or {}).get("trades"), "stab": r.get("param_stability"),
                          "grid_pos": r.get("grid_positive_share"),
                          "oos": (r.get("oos") or {}).get("expectancy_r"), "oos_n": (r.get("oos") or {}).get("trades"),
                          "p_holm": r.get("p_holm"),
                          "exec": (r.get("executability_now") or {}).get("executable_share")},
                         ensure_ascii=False, default=str), flush=True)
    print(f"Готово за {rep['elapsed_s']} с; испытаний в реестре {rep['trials']['total_trials_lower_bound']}; "
          f"отчёт {dst / f'report-{tag}{stamp}.md'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
