"""Strategy Laboratory: исследование гипотез на реальных публичных данных (только чтение, без ключей).

Пример:
  python scripts/lab_study.py --symbols BTCUSDT,ETHUSDT,SOLUSDT --tf 1h --days 730 --out report.json

Данные загружаются в ОТДЕЛЬНОЕ хранилище истории (по умолчанию временный файл, удаляется после прогона;
--db — свой путь). Реестр гипотез — --lab-db (по умолчанию временный). Боевые базы не используются.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from market_data.engine import engine  # noqa: E402
from market_data.history import HistoryStore, sync  # noqa: E402
from market_data.models import now_ms, tf_ms  # noqa: E402
from strategy_lab import Costs, Registry, run_study  # noqa: E402


def _fmt(v, nd=3):
    return "—" if v is None else (f"{v:.{nd}f}" if isinstance(v, float) else str(v))


def print_report(rep: dict) -> None:
    print(f"\nИсследование {rep['study_id']} · {rep['tf']} · {', '.join(rep['symbols'])}")
    s = rep["split"]
    fmt = lambda ms: time.strftime("%Y-%m-%d", time.gmtime(ms / 1000))  # noqa: E731
    print(f"In-sample {fmt(s['in_sample'][0])} … {fmt(s['in_sample'][1])}; эмбарго {s['embargo_bars']} баров; "
          f"OOS {fmt(s['oos'][0])} … {fmt(s['oos'][1])}")
    print(f"Издержки: комиссия {rep['costs']['fee_rate']*100:.2f}%/сторона, проскальзывание "
          f"{rep['costs']['slippage_bps']} б.п.; seed {rep['seed']}")
    if rep["excluded"]:
        print("Исключены: " + "; ".join(f"{e['symbol']} ({e['reason']})" for e in rep["excluded"]))
    print(f"{'стратегия':<16}{'перебор':>8}{'IS сд.':>8}{'IS R':>8}{'OOS сд.':>9}{'OOS R':>8}"
          f"{'CI OOS R':>20}{'p Holm':>8}  вердикт")
    for r in rep["results"]:
        i, o = r.get("in_sample") or {}, r.get("oos") or {}
        ci = o.get("ci_expectancy")
        print(f"{r['strategy']:<16}{r['grid_size']:>8}{_fmt(i.get('trades')):>8}{_fmt(i.get('expectancy_r')):>8}"
              f"{_fmt(o.get('trades')):>9}{_fmt(o.get('expectancy_r')):>8}"
              f"{('[' + _fmt(ci[0]) + '; ' + _fmt(ci[1]) + ']') if ci else '—':>20}{_fmt(r.get('p_holm')):>8}  "
              f"{r['verdict']}")
    c = rep.get("calibration")
    if c:
        for seg in ("in_sample", "oos"):
            k = c[seg]
            b = ", ".join(f"{x['score']}: n={x['n']} R={_fmt(x['mean_r'], 2)}" for x in k["buckets"])
            print(f"Калибровка score ({seg}): {b}; Спирмен {_fmt(k['spearman'])} CI {k['spearman_ci']} → "
                  f"{k['conclusion']}")
    print(f"Итог: {rep['summary']}; result_sha {rep['result_sha'][:16]}; {rep['seconds']} с")
    print(rep["disclaimer"])


async def load(store: HistoryStore, source: str, symbols: list[str], tf: str, start: int, end: int) -> list[dict]:
    e = engine()
    out = []
    try:
        for sym in symbols:
            t = time.time()
            r = await sync(store, e.adapter(source), "spot", sym, tf, start, end)
            out.append({"symbol": sym, "new": r.get("new"), "requests": r.get("requests"),
                        "seconds": round(time.time() - t, 2), "quality": (r.get("quality") or {}).get("status")})
            print(f"  {sym}: +{r.get('new')} свечей за {out[-1]['seconds']} с")
    finally:
        await e.aclose()
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--symbols", required=True)
    ap.add_argument("--tf", default="1h")
    ap.add_argument("--days", type=int, default=730)
    ap.add_argument("--source", default="binance")
    ap.add_argument("--strategies", default="")
    ap.add_argument("--in-sample", type=float, default=0.7)
    ap.add_argument("--fee", type=float, default=0.001)
    ap.add_argument("--slippage-bps", type=float, default=5.0)
    ap.add_argument("--seed", type=int, default=19)
    ap.add_argument("--n-boot", type=int, default=2000)
    ap.add_argument("--db", default="", help="хранилище истории (по умолчанию временное)")
    ap.add_argument("--lab-db", default="", help="реестр гипотез (по умолчанию временный)")
    ap.add_argument("--offline", action="store_true", help="не загружать данные, только --db")
    ap.add_argument("--end-ms", type=int, default=0, help="конец периода (мс UTC); по умолчанию — последняя закрытая свеча")
    ap.add_argument("--out", default="")
    a = ap.parse_args()

    tmp = tempfile.TemporaryDirectory()
    db = a.db or os.path.join(tmp.name, "market_data.db")
    lab_db = a.lab_db or os.path.join(tmp.name, "strategy_lab.db")
    store = HistoryStore(db)
    step = tf_ms(a.tf)
    end = (a.end_ms or now_ms()) // step * step
    start = end - a.days * 86_400_000
    symbols = [s.strip().upper() for s in a.symbols.split(",") if s.strip()]
    if not a.offline:
        print(f"Загрузка {a.source} spot {a.tf} за {a.days} сут. …")
        asyncio.run(load(store, a.source, symbols, a.tf, start, end))
    rep = run_study(store, symbols=symbols, tf=a.tf, start_ms=start, end_ms=end, as_of_ms=end,
                    strategies=[s for s in a.strategies.split(",") if s] or None, source=a.source,
                    in_sample=a.in_sample, costs=Costs(a.fee, a.slippage_bps), seed=a.seed, n_boot=a.n_boot,
                    registry=Registry(lab_db), title=f"{a.tf} {','.join(symbols)}")
    print_report(rep)
    if a.out:
        Path(a.out).write_text(json.dumps(rep, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
        print(f"Отчёт: {a.out}")
    tmp.cleanup()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
