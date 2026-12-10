"""Выгрузка сделок пакета «новые классы активов» D1 (xinst2, ветка trading/research-xinst) в CSV для проверки
достоверности (`scripts/research_validation.py evidence --trades ИМЯ=CSV`). Только чтение данных; реестр не трогается.

    PY=C:/Users/apkar/crypto-trade-bot/.venv/Scripts/python.exe
    $PY scripts/research_export_xinst2_trades.py --root C:/Users/apkar/cp-xinst \
        --data-dir ~/cp-private/mt5/research/ext-data/xinst2-20261209-141224 --universe crypto \
        --family volatility_breakout --out ~/cp-private/research/validation/xinst2-crypto-vb.csv

Код пакета берётся из `--root` (checkout ветки trading/research-xinst): загрузка и очистка данных, издержки площадки
и прогон — те же функции, что дали отчёт; хеш сделок сверяется с отчётом (`--report`). Сделки — base, без издержек
(gross: тот же симулятор с нулевыми издержками площадки; полный список — файл `*-gross.csv`, т. к. без
издержек часть сделок другая) и стресс ×2.
"""
from __future__ import annotations

import argparse
import csv
import importlib.util
import json
import os
import sys
from pathlib import Path


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", required=True)
    ap.add_argument("--data-dir", required=True)
    ap.add_argument("--universe", default="crypto")
    ap.add_argument("--family", default="volatility_breakout")
    ap.add_argument("--report", default=None, help="отчёт xinst2 JSON для сверки хеша сделок")
    ap.add_argument("--out", required=True)
    a = ap.parse_args(argv)
    root = Path(a.root).resolve()
    sys.path.insert(0, str(root))
    from brokers.mt5.research import protocol as PR
    from brokers.mt5.research import xinst2 as X2
    from brokers.mt5.research.costs import STRESS
    spec = importlib.util.spec_from_file_location("xinst2_script", root / "scripts" / "mt5_research_xinst2.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    rows_by_u, _ = mod.load(Path(os.path.expanduser(a.data_dir)))
    data = X2.ExtData(a.universe, rows_by_u[a.universe])
    if a.family not in X2.ADMITTED:
        raise SystemExit("семейства нет в предрегистрации xinst2 (ADMITTED)")
    params = X2.ADMITTED[a.family]["params"]
    base = X2.run_family(data, a.family, params)
    stress = X2.run_family(data, a.family, params, scenario=STRESS)
    zero = {k: 0.0 for k in data.venue_costs}
    data_g = X2.ExtData(a.universe, rows_by_u[a.universe])
    data_g.venue_costs = zero
    gross = X2.run_family(data_g, a.family, params)
    sha = PR._sha([t.to_dict() for t in base])
    if a.report:
        rep = json.loads(Path(os.path.expanduser(a.report)).read_text(encoding="utf-8"))
        want = next((r.get("trades_sha") for r in rep["results"] if r.get("universe") == a.universe
                     and r.get("family") == a.family), None)
        print(f"хеш сделок: {'совпал' if want == sha else 'НЕ совпал'} ({sha[:12]}…)")
    gk = {(t.symbol, t.entry_t): t.r for t in gross}
    sk = {(t.symbol, t.entry_t): t.r for t in stress}
    out = Path(os.path.expanduser(a.out))
    out.parent.mkdir(parents=True, exist_ok=True)
    with open(out, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["entry_t", "exit_t", "symbol", "side", "r", "r_gross", "r_stress"])
        for t in base:
            w.writerow([t.entry_t, t.exit_t, t.symbol, t.side, f"{t.r:.6f}",
                        "" if (t.symbol, t.entry_t) not in gk else f"{gk[(t.symbol, t.entry_t)]:.6f}",
                        "" if (t.symbol, t.entry_t) not in sk else f"{sk[(t.symbol, t.entry_t)]:.6f}"])
    gout = out.with_name(out.stem + "-gross.csv")
    with open(gout, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["entry_t", "exit_t", "symbol", "side", "r"])
        for t in gross:
            w.writerow([t.entry_t, t.exit_t, t.symbol, t.side, f"{t.r:.6f}"])
    print(f"[ok] {len(base)} сделок (совпало с прогоном без издержек {sum((t.symbol, t.entry_t) in gk for t in base)}) "
          f"→ {out}; прогон без издержек ({len(gross)} сделок) → {gout}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
