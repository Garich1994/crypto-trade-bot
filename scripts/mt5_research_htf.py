"""Пакет «HTF-фильтр» (предрегистрация: brokers/mt5/research/htf_batch.py) по протоколу mt5-2.

    C:/Users/apkar/crypto-trade-bot/.venv/Scripts/python.exe scripts/mt5_research_htf.py --scratch [--only k1,k2]
    C:/Users/apkar/crypto-trade-bot/.venv/Scripts/python.exe scripts/mt5_research_htf.py        # официальный, один раз

Порядок: серия и ВСЕ гипотезы пакета записываются в каталог реестра (`registered`, с обоснованием) ДО первого
теста → существующий цикл `discovery.run_cycle` (база знаний, IS, walk-forward, стабильность, единственная OOS,
Holm внутри пакета, Бонферрони по реестру, Skeptic) → исследования привязываются к серии → отчёт.

`--scratch` — временный реестр, OOS не открывается (проверка кода). Число прогнанных в нём точек сетки
записывается в учёт испытаний ОСНОВНОГО реестра (`trial_ledger`, вид scratch) — консервативно, даже если те же
сочетания затем проходят официальный прогон. Терминал не нужен, ордеров нет; допуски и права не меняются.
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

from brokers.mt5.history import MT5History  # noqa: E402
from brokers.mt5.research import discovery as D  # noqa: E402
from brokers.mt5.research import htf_batch as HB  # noqa: E402
from brokers.mt5.research import protocol as PR  # noqa: E402
from brokers.mt5.research.pipeline import KIND_NOTE, Journal  # noqa: E402
from brokers.mt5.research.report import markdown  # noqa: E402
from strategy_lab.registry import Registry  # noqa: E402

PRIVATE = Path(os.path.expanduser("~")) / "cp-private" / "mt5"
ROLE = "market_research.quant_researcher"


def preregister(reg: Registry, batch) -> str:
    """Серия и все гипотезы пакета — в реестр ДО первого теста. Повторный прогон запрещён (база знаний)."""
    done = [h.key for h in batch if reg.prior_studies(h.family, h.tf, PR.SOURCE)
            or (reg.catalog_item(h.key) or {}).get("status") not in (None, "registered")]
    if done:
        raise SystemExit(f"пакет уже исследовался ({len(done)}: {', '.join(done[:5])}) — повтор запрещён протоколом")
    sid = next((s["series_id"] for s in reg.series() if s["title"] == HB.SERIES_TITLE), None)
    if sid is None:
        sid = reg.create_series(HB.SERIES_TITLE, HB.SERIES_RATIONALE)
    for h in batch:
        reg.catalog_upsert(h.key, family=h.family, tf=h.tf, rationale=h.rationale, status="registered",
                           source="htf_batch", actor=ROLE, reason="предрегистрация пакета до теста")
    return sid


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--scratch", action="store_true")
    ap.add_argument("--only", default="", help="ключи пакета через запятую (для --scratch)")
    ap.add_argument("--out", default=str(PRIVATE / "research"))
    ap.add_argument("--max-hours", type=float, default=6.0)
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
    cache: dict = {}
    out = D.run_cycle(reg, MT5History(), catalog=batch,
                      budget=D.Budget(max_studies=len(batch), max_seconds=int(a.max_hours * 3600), nice=False),
                      allow_oos=not a.scratch, journal=j, data_cache=cache)
    for r in out["results"]:
        reg.link_study(r["study_id"], series_id)
    if a.scratch:
        n = HB.grid_points([h for h in batch if any(r["family"] == h.family and r["tf"] == h.tf
                                                    for r in out["results"])])
        Registry(live_path).record_trials(
            "scratch", n, f"{time.strftime('%Y-%m-%d', time.gmtime())}: проверка кода пакета «{HB.SERIES_TITLE}» во "
            f"временном реестре (--scratch): {len(out['results'])} исследований, {n} точек сетки, OOS не открывался; "
            "те же сочетания входят в официальный прогон — учтены повторно (консервативно)")
    datasets = {tf: {"symbols": sorted(d.bars), "excluded": d.excluded,
                     "dev": [PR._iso(d.start), PR._iso(d.oos_start)] if d.bars else None,
                     "oos": [PR._iso(d.oos_start), PR._iso(d.end)] if d.bars else None} for tf, d in cache.items()}
    rep = {"generated_at": PR._iso(time.time()), "source": PR.SOURCE, "methodology": PR.METHODOLOGY,
           "code_hash": PR.code_hash(), "git_commit": PR.git_commit(), "scratch": a.scratch, "registry": str(reg_path),
           "series": {"series_id": series_id, "title": HB.SERIES_TITLE, "rationale": HB.SERIES_RATIONALE},
           "batch": [h.key for h in batch], "trials_before": trials_before, "trials": reg.total_trials(),
           "datasets": datasets, "agents_note": KIND_NOTE, "skipped": out["skipped"], "remaining": out["remaining"],
           "stopped": out["stopped"], "proposals": out["proposals"], "journal": out["journal"],
           "results": out["results"], "elapsed_s": round(time.time() - t0)}
    dst = Path(a.out)
    dst.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
    tag = ("scratch-" if a.scratch else "") + "htf-"
    (dst / f"report-{tag}{stamp}.json").write_text(json.dumps(rep, ensure_ascii=False, default=str, indent=1),
                                                  encoding="utf-8")
    (dst / f"report-{tag}{stamp}.md").write_text(markdown(rep), encoding="utf-8")
    for r in out["results"]:
        print(json.dumps({"key": f"{r['family']}|{r['tf']}", "decision": r.get("status") or r.get("decision"),
                          "is": (r.get("in_sample") or {}).get("expectancy_r"),
                          "wf": (r.get("walk_forward") or {}).get("expectancy_r"),
                          "wf_n": (r.get("walk_forward") or {}).get("trades"), "stab": r.get("param_stability"),
                          "oos": (r.get("oos") or {}).get("expectancy_r"), "oos_n": (r.get("oos") or {}).get("trades")},
                         ensure_ascii=False), flush=True)
    print(f"Готово за {rep['elapsed_s']} с; испытаний в реестре {rep['trials']['total_trials_lower_bound']}; "
          f"отчёт {dst / f'report-{tag}{stamp}.md'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
