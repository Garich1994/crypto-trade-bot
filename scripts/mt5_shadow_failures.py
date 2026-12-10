"""P2: почему внутридневные гипотезы MT5 (M5–H4) отклонены — разбор издержек. Только чтение реестра и истории.

Для каждой отклонённой гипотезы берётся ЛУЧШАЯ по in-sample точка сетки (как есть в реестре) и заново проигрывается
ТОЛЬКО на отрезке разработки (dev) этого же исследования: с базовыми издержками и без издержек (спред, проскальзывание,
комиссия, своп = 0). Разница — издержки в R на сделку. Финальная выборка (OOS) не открывается, параметры не
подбираются: это диагностика уже выполненных испытаний, а не новое испытание.

    C:/Users/apkar/cp-mt5-venv/Scripts/python.exe scripts/mt5_shadow_failures.py [--tf 4h ...]
Результат: ~/cp-private/mt5/shadow/intraday-failures-<время>.json и сводка в консоли.
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import time
from collections import defaultdict
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from brokers.mt5.history import MT5History  # noqa: E402
from brokers.mt5.research import protocol as PR  # noqa: E402
from brokers.mt5.research.costs import BASE, FX, CostScenario  # noqa: E402

ZERO = CostScenario("zero", spread_mult=0.0, slip_frac=0.0, commission_per_lot=0.0, swap_mult=0.0)
INTRADAY = ("5m", "15m", "30m", "1h", "4h")
PRIVATE = Path.home() / "cp-private" / "mt5"


def studies(db: Path, tfs) -> list[dict]:
    c = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True)
    c.row_factory = sqlite3.Row
    out = []
    for r in c.execute("SELECT s.study_id, s.tf, s.symbols, s.split, s.config, h.hypothesis_id, h.strategy, h.status "
                       "FROM studies s JOIN hypotheses h USING(study_id) WHERE s.source=? ORDER BY s.created_at",
                       (PR.SOURCE,)):
        if r["tf"] not in tfs:
            continue
        grid = [(json.loads(g["params"]), json.loads(g["metrics"])) for g in
                c.execute("SELECT params, metrics FROM is_grid WHERE study_id=?", (r["study_id"],))]
        out.append({**dict(r), "symbols": json.loads(r["symbols"]), "split": json.loads(r["split"]), "grid": grid})
    return out


def best_point(grid):
    ok = [(p, m) for p, m in grid if (m.get("trades") or 0) >= 30 and m.get("expectancy_r") is not None]
    return max(ok, key=lambda x: x[1]["expectancy_r"]) if ok else (None, None)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--tf", nargs="*", default=list(INTRADAY))
    ap.add_argument("--db", default=str(PRIVATE / "strategy_lab_mt5.db"))
    a = ap.parse_args()
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    t_start = time.time()
    rows = studies(Path(a.db), a.tf)
    hist = MT5History()
    fx = FX.from_history(hist)
    out, by_tf = [], defaultdict(list)
    for tf in a.tf:
        group = [s for s in rows if s["tf"] == tf]
        if not group:
            continue
        syms = sorted({x for s in group for x in s["symbols"]})
        t0 = time.time()
        data = PR.Data(hist, tf, syms, fx=fx)
        print(f"{tf}: {len(group)} гипотез, данные {len(data.bars)} инструментов за {time.time() - t0:.0f} с", flush=True)
        for s in group:
            grid_exp = [m["expectancy_r"] for _, m in s["grid"] if m.get("expectancy_r") is not None]
            p, m = best_point(s["grid"])
            rec = {"study_id": s["study_id"], "hypothesis_id": s["hypothesis_id"], "family": s["strategy"], "tf": tf,
                   "status": s["status"], "grid_points": len(s["grid"]),
                   "grid_positive_share": round(float(np.mean(np.array(grid_exp) > 0)), 3) if grid_exp else None,
                   "grid_median_expectancy_r": round(float(np.median(grid_exp)), 4) if grid_exp else None,
                   "best_params": p, "best_is_expectancy_r": None if m is None else round(m["expectancy_r"], 4),
                   "best_is_trades": None if m is None else m.get("trades")}
            if p is not None:
                d0, d1 = s["split"]["dev"]
                try:
                    base = PR.run(data, s["strategy"], p, t0=d0, t1=d1, scenario=BASE)
                    zero = PR.run(data, s["strategy"], p, t0=d0, t1=d1, scenario=ZERO)
                except Exception as e:  # noqa: BLE001
                    rec["error"] = f"{type(e).__name__}: {e}"[:200]
                    base = zero = []
                rb, rz = PR._r(base), PR._r(zero)
                if len(rb) and len(rz):
                    hold = [(PR._xt(t) - PR._et(t)) / 3600 for t in base]
                    rec.update({"dev_trades": int(len(rb)), "net_expectancy_r": round(float(rb.mean()), 4),
                                "frictionless_expectancy_r": round(float(rz.mean()), 4),
                                "cost_r_per_trade": round(float(rz.mean() - rb.mean()), 4),
                                "net_win_rate": round(float(np.mean(rb > 0)), 4),
                                "frictionless_win_rate": round(float(np.mean(rz > 0)), 4),
                                "median_hold_h": round(float(np.median(hold)), 2)})
            out.append(rec)
            by_tf[tf].append(rec)
            print(f"  {s['strategy']:24} IS лучшая {rec['best_is_expectancy_r']}  без издержек "
                  f"{rec.get('frictionless_expectancy_r')}  издержки {rec.get('cost_r_per_trade')} R  "
                  f"сделок {rec.get('dev_trades')}", flush=True)
    summ = {}
    for tf, recs in by_tf.items():
        ok = [r for r in recs if r.get("dev_trades")]
        summ[tf] = {"hypotheses": len(recs), "analysed": len(ok),
                    "frictionless_positive": sum(r["frictionless_expectancy_r"] > 0 for r in ok),
                    "frictionless_above_cost": sum(r["frictionless_expectancy_r"] > r["cost_r_per_trade"] for r in ok),
                    "median_cost_r": round(float(np.median([r["cost_r_per_trade"] for r in ok])), 4) if ok else None,
                    "median_frictionless_r": round(float(np.median([r["frictionless_expectancy_r"] for r in ok])), 4)
                    if ok else None,
                    "median_grid_positive_share": round(float(np.median([r["grid_positive_share"] for r in recs
                                                                         if r["grid_positive_share"] is not None])), 3)}
    rep = {"kind": "intraday_failure_analysis", "contour": "backtest", "segment": "dev_only (OOS не открывался)",
           "created_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "seconds": round(time.time() - t_start),
           "summary_by_tf": summ, "hypotheses": out,
           "note": "лучшая точка сетки in-sample заново проиграна только на отрезке разработки; без новых испытаний"}
    d = PRIVATE / "shadow"
    d.mkdir(parents=True, exist_ok=True)
    p = d / f"intraday-failures-{time.strftime('%Y%m%d-%H%M%S')}.json"
    p.write_text(json.dumps(rep, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    print(json.dumps(summ, ensure_ascii=False))
    print("файл:", p)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
