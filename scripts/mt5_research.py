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
    ap.add_argument("--tfs", default="15m,1h,4h,1d")
    ap.add_argument("--symbols", default=",".join(PR.UNIVERSE))
    ap.add_argument("--scratch", action="store_true")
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
            if f.intraday_only and tf not in PR.INTRADAY_TFS:
                continue
            if not f.intraday_only and not f.pair and tf not in PR.TFS:
                continue
            if f.pair and tf not in ("1h", "4h", "1d"):
                continue
            r = PR.study(reg, data, fam, journal, allow_oos=not a.scratch)
            results.append(r)
            print(json.dumps({k: r.get(k) for k in ("family", "tf", "decision")} |
                             {"is": (r.get("in_sample") or {}).get("expectancy_r"),
                              "wf": (r.get("walk_forward") or {}).get("expectancy_r"),
                              "wf_n": (r.get("walk_forward") or {}).get("trades"),
                              "oos": (r.get("oos") or {}).get("expectancy_r"),
                              "sec": round(time.time() - t0)}, ensure_ascii=False), flush=True)
    results = PR.finalize(reg, results, journal)
    rep = {"generated_at": PR._iso(time.time()), "source": PR.SOURCE, "methodology": PR.METHODOLOGY,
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
