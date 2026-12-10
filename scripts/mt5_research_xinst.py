"""Пакет «вне вселенной» (предрегистрация: brokers/mt5/research/xinst.py): допущенные правила D1 на новых инструментах.

    C:/Users/apkar/crypto-trade-bot/.venv/Scripts/python.exe scripts/mt5_research_xinst.py --screen [--symbols A,B]
    C:/Users/apkar/crypto-trade-bot/.venv/Scripts/python.exe scripts/mt5_research_xinst.py --run   # официальный, один раз

`--screen` — только отбор по данным и спецификации (`xinst.eligibility`), правила НЕ прогоняются.
`--run` — проверки перед прогоном (файл предрегистрации закоммичен и не изменён; параметры гипотез реестра и
отпечатки правил `desk.rule_hash` совпадают с зафиксированными; пакет ещё не прогонялся), затем прогон фиксированных
правил, решение по заранее заданным критериям, учёт в реестре БЕЗ гипотез и отчёт в ~/cp-private/mt5/research/.
Терминал не нужен (личное хранилище истории); ордеров нет; допуски, права и лимиты не меняются.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from brokers.mt5 import desk as DESK  # noqa: E402
from brokers.mt5.history import MT5History  # noqa: E402
from brokers.mt5.research import protocol as PR  # noqa: E402
from brokers.mt5.research import xinst as X  # noqa: E402
from strategy_lab.registry import Registry  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
PRIVATE = Path(os.path.expanduser("~")) / "cp-private" / "mt5"
PREREG_FILE = "brokers/mt5/research/xinst.py"


def _git(*args) -> str:
    return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True, timeout=30).stdout.strip()


def preflight(reg: Registry) -> list[str]:
    """Причины отказа от прогона (пустой список — можно)."""
    why = []
    if _git("status", "--porcelain", "--", PREREG_FILE):
        why.append(f"{PREREG_FILE} изменён и не закоммичен — прогон только по закоммиченной предрегистрации")
    if not X.SYMBOLS:
        why.append("список инструментов пакета пуст")
    for fam, a in X.ADMITTED.items():
        h = reg.hypothesis(a["hypothesis_id"])
        if h is None or h["strategy"] != fam or h["params"] != a["params"]:
            why.append(f"{fam}: параметры в реестре {None if h is None else h['params']} ≠ зафиксированных {a['params']}")
        rh = (DESK.rule_hash(fam) or "")[:16]
        if rh != a["rule_hash"]:
            why.append(f"{fam}: отпечаток правила {rh} ≠ {a['rule_hash']} (правило изменилось)")
    if any(s["title"] == X.TITLE and s.get("studies") for s in reg.series()):
        why.append("пакет уже прогонялся (серия с исследованиями есть в реестре) — повтор запрещён")
    return why


def screen(hist: MT5History, symbols: list[str]) -> dict:
    fx = X.fx_extended(hist)
    now = time.time()
    return {s: X.eligibility(hist.spec(s), hist.bars(s, X.TF), fx, now_s=now) for s in symbols}


def main() -> int:
    ap = argparse.ArgumentParser()
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--screen", action="store_true")
    g.add_argument("--run", action="store_true")
    ap.add_argument("--symbols", default="")
    ap.add_argument("--out", default=str(PRIVATE / "research"))
    a = ap.parse_args()
    hist = MT5History()
    if a.screen:
        syms = [s for s in a.symbols.split(",") if s] or sorted(
            {x["symbol"] for x in hist.inventory() if x["tf"] == X.TF} - set(PR.UNIVERSE))
        out = screen(hist, syms)
        print(json.dumps(out, ensure_ascii=False, indent=1))
        print("eligible:", ",".join(s for s, v in out.items() if v["ok"]))
        return 0

    reg = Registry(Path(os.environ.get("MT5_LAB_DB_PATH") or PRIVATE / "strategy_lab_mt5.db"))
    why = preflight(reg)
    if why:
        print("[x] прогон отклонён:\n  " + "\n  ".join(why))
        return 2
    elig = screen(hist, list(X.SYMBOLS))
    bad = {s: v["reasons"] for s, v in elig.items() if not v["ok"]}
    if bad:
        print("[x] инструменты пакета больше не проходят отбор — прогон отклонён (без частичных результатов):", bad)
        return 3
    t0 = time.time()
    commit = _git("rev-parse", "HEAD")
    prereg_sha = hashlib.sha256((ROOT / PREREG_FILE).read_bytes()).hexdigest()[:16]
    data = PR.Data(hist, X.TF, list(X.SYMBOLS), fx=X.fx_extended(hist))
    if data.excluded:
        print("[x] протокол исключил инструменты при загрузке:", data.excluded)
        return 4
    indep = X.independence(reg, data)
    results = []
    for fam, adm in X.ADMITTED.items():
        r = X.evaluate_family(data, fam, adm["params"])
        r["oos_independence"] = indep
        results.append(r)
        print(json.dumps({"family": fam, "trades": r["primary"]["trades"], "exp_r": r["primary"]["expectancy_r"],
                          "sec": round(time.time() - t0)}), flush=True)
    trials_before = reg.total_trials()
    fam_size = reg.global_family_size() + len(results)          # эти проверки входят в глобальное семейство
    results = X.decide(results, fam_size)
    series_id = reg.create_series(X.TITLE, X.CRITERIA)
    trials = X.record(reg, results, data, series_id=series_id, git_commit=commit)
    assert reg.global_family_size() == fam_size
    for r in results:
        r.pop("_r", None)
    rep = {"generated_at": PR._iso(time.time()), "title": X.TITLE, "git_commit": commit, "prereg_file_sha": prereg_sha,
           "definition_sha": X.definition_sha(), "definition": X.batch_definition(), "source": PR.SOURCE,
           "methodology": PR.METHODOLOGY, "code_hash": PR.code_hash(),
           "rule_hash": {f: (DESK.rule_hash(f) or "")[:16] for f in X.ADMITTED}, "symbols": sorted(data.bars),
           "eligibility": elig, "excluded": X.EXCLUDED, "independence": indep,
           "segments_utc": {k: [PR._iso(v[0]) if v[0] else "history start",
                                PR._iso(v[1]) if v[1] < 2 ** 62 else "history end"]
                            for k, v in X.segment_bounds(data).items()},
           "datasets": data.dataset_meta(), "trials": {"before": trials_before, "after": trials["after"]},
           "global_family_size": fam_size, "series_id": series_id, "results": results,
           "elapsed_s": round(time.time() - t0)}
    dst = Path(a.out)
    dst.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
    (dst / f"report-xinst-{stamp}.json").write_text(json.dumps(rep, ensure_ascii=False, default=str, indent=1),
                                                    encoding="utf-8")
    (dst / f"report-xinst-{stamp}.md").write_text(X.markdown(rep), encoding="utf-8")
    for r in results:
        print(json.dumps({"family": r["family"], "status": r["status"], "trades": r["primary"]["trades"],
                          "exp_r": r["primary"]["expectancy_r"], "ci": r["primary"]["ci_expectancy"],
                          "pf": r["primary"]["profit_factor"], "p": r["primary"]["p_value"], "p_holm": r["p_holm"],
                          "p_global": r["p_global"], "candidates": r["candidates_for_owner"]}, ensure_ascii=False))
    print(f"Готово за {rep['elapsed_s']} с; испытаний в реестре {trials['after']['total_trials_lower_bound']}; "
          f"отчёт {dst / f'report-xinst-{stamp}.md'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
