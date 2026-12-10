"""Factor lab: единая проверка факторов и портфельных рядов (только чтение данных; ордеров и сети нет).

    PY=C:/Users/apkar/crypto-trade-bot/.venv/Scripts/python.exe
    $PY scripts/factor_lab.py check     ~/cp-private/research/factors/sec            # только форматы, без метрик
    $PY scripts/factor_lab.py prereg    ~/cp-private/research/factors/sec/prereg.json # записать предрегистрацию
    $PY scripts/factor_lab.py factor    ~/cp-private/research/factors/sec [--prereg FILE] [--only a,b]
    $PY scripts/factor_lab.py portfolio ~/cp-private/research/validation-input/core --control FILE [--fee-bps 0]

Реестр по умолчанию — ~/cp-private/mt5/strategy_lab_mt5.db (CP_MT5_REGISTRY): `prereg` и `factor` пишут в каталог
гипотез и учёт испытаний (с ожиданием блокировки), `portfolio` читает число испытаний (mode=ro). Отчёты —
validation.md и validation.json в ~/cp-private/research/validation/<имя>-<время UTC>/. Форматы и правила —
docs/FACTOR_LAB.md. Код возврата 2 — отказ (нет предрегистрации, бюджет исчерпан, неверный формат).
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import numpy as np  # noqa: E402

from strategy_lab import factor_lab as FL  # noqa: E402
from strategy_lab import portfolio_control as PC  # noqa: E402
from strategy_lab import validation as V  # noqa: E402
from strategy_lab.research_io import FormatError, read_panel, read_series  # noqa: E402


def cmd_check(a) -> dict:
    """Определение формата каждого CSV каталога: ряд, матрица, сделки или панель (размеры, даты, срез)."""
    p = Path(a.path).expanduser()
    if not p.is_dir():
        raise FormatError(f"каталог не найден: {p}")
    rows = {}
    for f in sorted(p.glob("*.csv")):
        try:
            d = read_series(f)
            if d["kind"] == "panel":
                role = "ret" if f.stem.lower().startswith("return") else "value"
                pn = read_panel(f, role=role)
                w = pn["wide"]
                n = w.notna().sum(axis=1)
                rows[f.name] = {"kind": "panel", "role": role, "format": pn["format"], "dates": int(w.shape[0]),
                                "assets": int(w.shape[1]), "first": str(w.index[0].date()),
                                "last": str(w.index[-1].date()), "median_cross_section": float(np.median(n)),
                                "min_cross_section": int(n.min()), "pit_checked": pn["pit_checked"],
                                "notes": pn["notes"]}
            elif d["kind"] == "series":
                rows[f.name] = {"kind": "series", "format": d["format"], "n": len(d["net"]),
                                "first": str(d["dates"][0].date()), "last": str(d["dates"][-1].date()),
                                "per_year": PC.per_year(d["dates"]), "notes": d["notes"]}
            elif d["kind"] == "matrix":
                rows[f.name] = {"kind": "matrix", "format": d["format"], "rows": int(d["matrix"].shape[0]),
                                "columns": int(d["matrix"].shape[1]), "first": str(d["dates"][0].date()),
                                "last": str(d["dates"][-1].date()), "notes": d["notes"]}
            else:
                rows[f.name] = {"kind": d["kind"], "format": d["format"], "n": int(len(d.get("r", [])))}
        except FormatError as e:
            rows[f.name] = {"kind": "error", "error": str(e)}
    other = sorted(x.name for x in p.iterdir() if x.is_file() and x.suffix.lower() != ".csv")
    rep = {"dir": str(p), "files": rows, "other_files": other}
    for k, v in rows.items():
        desc = v.get("error") or v["format"]
        extra = ""
        if v["kind"] == "panel":
            extra = (f" — {v['dates']} дат × {v['assets']} активов, {v['first']}…{v['last']}, срез: медиана "
                     f"{v['median_cross_section']:.0f}, минимум {v['min_cross_section']}"
                     + ("; available_at проверен" if v["pit_checked"] else ""))
        elif v["kind"] in ("series", "matrix"):
            extra = f" — {v.get('n', v.get('rows'))} строк, {v['first']}…{v['last']}"
        print(f"[{v['kind']}] {k}: {desc}{extra}")
    if other:
        print(f"[skip] не CSV: {', '.join(other)}")
    if a.json:
        print(json.dumps(V._jsonable(rep), ensure_ascii=False, indent=1))
    return rep


def cmd_prereg(a) -> dict:
    r = FL.register(Path(a.file).expanduser(), Path(a.registry).expanduser())
    print(json.dumps(r, ensure_ascii=False, indent=1))
    return r


def cmd_factor(a) -> dict:
    pdir = Path(a.path).expanduser()
    pre = Path(a.prereg).expanduser() if a.prereg else pdir / "prereg.json"
    only = [x.strip() for x in a.only.split(",") if x.strip()] if a.only else None
    rep = FL.run_package(pdir, pre, Path(a.registry).expanduser(), only=only, out=a.out, name=a.name, n_boot=a.n_boot)
    print(FL.markdown(rep))
    print(f"[ok] {rep.get('out')}")
    return rep


def cmd_portfolio(a) -> dict:
    reg = None if a.no_registry else Path(a.registry).expanduser()
    rep = PC.control_report(Path(a.path).expanduser(), Path(a.control).expanduser(), registry=reg, trials=a.trials,
                            fee_bps=a.fee_bps, n_boot=a.n_boot, out=a.out, name=a.name, include=a.include,
                            exclude=a.exclude)
    print(PC.markdown(rep))
    print(f"[ok] {rep.get('out')}")
    return rep


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--registry", default=str(V.default_registry()), help="реестр испытаний (SQLite)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("check", help="форматы CSV каталога без расчёта метрик")
    c.add_argument("path")
    c.add_argument("--json", action="store_true")
    r = sub.add_parser("prereg", help="записать предрегистрацию пакета факторов")
    r.add_argument("file")
    f = sub.add_parser("factor", help="оценить предрегистрированные факторы")
    f.add_argument("path")
    f.add_argument("--prereg", default=None, help="по умолчанию <каталог>/prereg.json")
    f.add_argument("--only", default=None, help="подмножество факторов через запятую")
    f.add_argument("--name", default=None)
    f.add_argument("--out", default=None)
    f.add_argument("--n-boot", type=int, default=FL.N_BOOT)
    p = sub.add_parser("portfolio", help="ряды каталога против контрольного ряда")
    p.add_argument("path")
    p.add_argument("--control", required=True, help="CSV контрольного ряда (date,ret)")
    p.add_argument("--trials", type=int, default=None, help="сколько вариантов перебрано при получении рядов")
    p.add_argument("--fee-bps", type=float, default=0.0, help="фиксированная плата за управление, б.п. в год")
    p.add_argument("--no-registry", action="store_true", help="не читать реестр (DSR только по каталогу)")
    p.add_argument("--include", action="append", help="шаблон имён рядов для сравнения (можно несколько)")
    p.add_argument("--exclude", action="append", help="шаблон имён рядов, которые не сравнивать (ref_*)")
    p.add_argument("--name", default=None)
    p.add_argument("--out", default=None)
    p.add_argument("--n-boot", type=int, default=PC.N_BOOT)
    a = ap.parse_args(argv)
    for s in (sys.stdout, sys.stderr):                     # консоль Windows (cp1252) не должна ронять отчёт
        if hasattr(s, "reconfigure") and (s.encoding or "").lower().replace("-", "") != "utf8":
            s.reconfigure(encoding="utf-8", errors="replace")
    try:
        {"check": cmd_check, "prereg": cmd_prereg, "factor": cmd_factor, "portfolio": cmd_portfolio}[a.cmd](a)
    except (FL.FactorLabError, FormatError) as e:
        print(f"[отказ] {e}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
