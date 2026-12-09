"""Исследование семейств правил на истории MT5 (протокол brokers/mt5/research/protocol.py).

    C:/Users/apkar/crypto-trade-bot/.venv/Scripts/python.exe scripts/mt5_research.py \
        [--families trend_ema,donchian_breakout] [--tfs 1h,4h,1d] [--symbols EURUSD,...] [--scratch]

Терминал не нужен: читается личное хранилище истории (~/cp-private/mt5/history.db). Ордеров нет.
Реестр гипотез: ~/cp-private/mt5/strategy_lab_mt5.db (MT5_LAB_DB_PATH). Флаг --scratch — временный реестр БЕЗ открытия OOS
(проверка кода; финальная выборка не открывается вовсе). Отчёт: ~/cp-private/mt5/research/report-*.json и .md.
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
from brokers.mt5.research import families as FAM  # noqa: E402
from brokers.mt5.research import protocol as PR  # noqa: E402
from brokers.mt5.research.costs import FX  # noqa: E402
from brokers.mt5.research.pipeline import KIND_NOTE, Journal  # noqa: E402
from brokers.mt5.research.report import markdown  # noqa: E402
from strategy_lab.registry import Registry  # noqa: E402

PRIVATE = Path(os.path.expanduser("~")) / "cp-private" / "mt5"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--families", default=",".join(list(FAM.FAMILIES) + [FAM.PAIR_FAMILY.name]))
    ap.add_argument("--tfs", default="5m,15m,30m,1h,4h,1d")
    ap.add_argument("--symbols", default=",".join(PR.UNIVERSE))
    ap.add_argument("--scratch", action="store_true")
    ap.add_argument("--repeat", default="", help="семейство|таймфрейм=обоснование;… — повтор уже исследованного "
                    "(база знаний: без обоснования ранее исследованное не повторяется)")
    ap.add_argument("--out", default=str(PRIVATE / "research"))
    a = ap.parse_args()
    reg_path = (Path(tempfile.mkdtemp()) / "scratch.db" if a.scratch
                else Path(os.environ.get("MT5_LAB_DB_PATH") or PRIVATE / "strategy_lab_mt5.db"))
    reg = Registry(reg_path)
    hist = MT5History()
    fx = FX.from_history(hist)
    journal = Journal()
    t0 = time.time()
    results = []
    skipped: list[dict] = []
    repeat = dict(x.split("=", 1) for x in a.repeat.split(";") if "=" in x)
    datasets = {}
    for tf in a.tfs.split(","):
        data = PR.Data(hist, tf, a.symbols.split(","), fx=fx)
        datasets[tf] = {"symbols": sorted(data.bars), "excluded": data.excluded,
                        "dev": [PR._iso(data.start), PR._iso(data.oos_start)] if data.bars else None,
                        "oos": [PR._iso(data.oos_start), PR._iso(data.end)] if data.bars else None}
        journal.add("market_research.market_scanner", f"{tf}: в исследовании {len(data.bars)} инструментов; "
                    f"исключено {len(data.excluded)}: " + "; ".join(f"{k} — {v}" for k, v in data.excluded.items()))
        if not data.bars:
            continue
        for fam in a.families.split(","):
            f = PR._family(fam)
            if not PR.tf_allowed(f, tf):
                continue
            key = f"{fam}|{tf}"
            prior = reg.prior_studies(fam, tf, PR.SOURCE) if not a.scratch else []
            if prior and key not in repeat:
                skipped.append({"key": key, "prior": len(prior), "last": prior[-1].get("decision")})
                continue
            if key in repeat:
                journal.add("market_research.quant_researcher", f"{key}: повтор с обоснованием — {repeat[key]}")
            r = PR.study(reg, data, fam, journal, allow_oos=not a.scratch)
            results.append(r)
            print(json.dumps({k: r.get(k) for k in ("family", "tf", "decision")} |
                             {"is": (r.get("in_sample") or {}).get("expectancy_r"),
                              "wf": (r.get("walk_forward") or {}).get("expectancy_r"),
                              "wf_n": (r.get("walk_forward") or {}).get("trades"),
                              "oos": (r.get("oos") or {}).get("expectancy_r"),
                              "sec": round(time.time() - t0)}, ensure_ascii=False), flush=True)
    if skipped:
        journal.add("market_research.quant_researcher", f"база знаний: пропущено уже исследованных сочетаний "
                    f"{len(skipped)} (повтор только с обоснованием --repeat)")
    results = PR.finalize(reg, results, journal)
    rep = {"skipped_known": skipped, "trials": reg.total_trials(),"generated_at": PR._iso(time.time()), "source": PR.SOURCE, "methodology": PR.METHODOLOGY,
           "code_hash": PR.code_hash(), "scratch": a.scratch, "registry": str(reg_path), "datasets": datasets,
           "agents_note": KIND_NOTE, "journal": journal.to_list(), "results": results,
           "summary": reg.summary(), "elapsed_s": round(time.time() - t0)}
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
    tag = "scratch-" if a.scratch else ""
    (out / f"report-{tag}{stamp}.json").write_text(json.dumps(rep, ensure_ascii=False, default=str, indent=1),
                                                   encoding="utf-8")
    (out / f"report-{tag}{stamp}.md").write_text(markdown(rep), encoding="utf-8")
    print(f"Готово за {rep['elapsed_s']} с; отчёт {out / f'report-{tag}{stamp}.md'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
