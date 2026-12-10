"""Портфель BTC/ETH (спот) с управлением волатильностью — пакет cvol (предрегистрация: strategy_lab/cvol_def.py;
описание и результаты: docs/RESEARCH_CRYPTO_STRUCTURE.md).

    C:/Users/apkar/crypto-trade-bot/.venv/Scripts/python.exe scripts/research_crypto_vol.py --dry-run
    C:/Users/apkar/crypto-trade-bot/.venv/Scripts/python.exe scripts/research_crypto_vol.py --run

`--dry-run` — техническая проверка на реальных данных: хеши кэша, размеры панели, проверка решений на
заглядывание вперёд; доходности НЕ считаются и не выводятся.
`--run` — один раз: 8 вариантов (база и стресс), метрики, кризисы, парный бутстреп, запись в реестр
(`Registry.record_trials` + журнал периодов), DSR при N = все испытания реестра, правило решения; отчёты в
~/cp-private/research/cvol-<время>/, месячные чистые доходности `date,ret` в
~/cp-private/research/validation-input/crypto/. Сеть не используется (данные — кэш pmom), ордеров нет.
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import numpy as np  # noqa: E402

from strategy_lab import cvol_def as D  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
PREREG_SHA = "2716ef5e6ea46155"
PREREG_COMMIT = "a1fd706"
CODE_FILES = ("strategy_lab/cvol_def.py", "strategy_lab/cvol.py", "strategy_lab/portfolio.py",
              "strategy_lab/validation.py", "scripts/research_crypto_vol.py")
REG_PATH = Path(os.environ.get("MT5_LAB_DB_PATH") or Path.home() / "cp-private" / "mt5" / "strategy_lab_mt5.db")
OUT_ROOT = Path.home() / "cp-private" / "research"
VAL_DIR = OUT_ROOT / "validation-input" / "crypto"
SRC, MKT = "binance-vision:spot", "crypto_spot"
DAY_MS = 86_400_000


def _git(*args) -> str:
    return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True, timeout=60).stdout.strip()


def _json(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, indent=1,
                      default=lambda o: o.tolist() if hasattr(o, "tolist") else str(o))


def preflight() -> list[str]:
    why = []
    if D.definition_sha() != PREREG_SHA:
        why.append(f"хеш определения {D.definition_sha()} ≠ предрегистрации {PREREG_SHA}")
    if _git("diff", "--name-only", PREREG_COMMIT, "--", "strategy_lab/cvol_def.py"):
        why.append("strategy_lab/cvol_def.py изменён после коммита предрегистрации")
    for f in CODE_FILES:
        if _git("status", "--porcelain", "--", f):
            why.append(f"{f} изменён и не закоммичен — прогон только по закоммиченному коду")
    return why


def dry_run(cache: Path) -> int:
    from strategy_lab import cvol as C
    why = [w for w in preflight() if "не закоммичен" not in w]
    if why:
        print("[x] " + "\n[x] ".join(why))
        return 2
    t0 = time.time()
    series, info = C.load(cache)
    panel = C.build_panel(series)
    start = C.eval_start(panel)
    audit = C.lookahead_audit(panel, start)
    print(_json({"data": info, "T": panel.T, "eval_first": C.P._iso_day(panel.days[start]),
                 "eval_last": C.P._iso_day(panel.days[-1]), "lookahead_audit": audit,
                 "elapsed_s": round(time.time() - t0, 2)}))
    return 0 if all(a["ok"] for a in audit.values()) else 3


def _r(v, nd=2, pct=False, sign=True):
    if v is None:
        return "—"
    v = v * 100 if pct else v
    return f"{v:+.{nd}f}" if sign else f"{v:.{nd}f}"


def tables(rep: dict) -> str:
    b, s, cr, ex = rep["base"], rep["stress"], rep["crises"], rep["exposure"]
    L = ["### Все варианты, база (издержки 0.30 % на сторону), окно 2018-01-01 … 2026-11-30", "",
         "| Вариант | CAGR | Волат. | Sharpe мес. [95 % ДИ] | Sharpe дн. | Sortino | Calmar | MaxDD | Оборот/год | "
         "Издержки/год | Доля риска ср. | Стресс CAGR / Sharpe |", "|---|---|---|---|---|---|---|---|---|---|---|---|"]
    for n in b:
        m, st = b[n], s[n]
        ci = (m.get("bootstrap") or {}).get("sharpe_ci")
        L.append(f"| {n} | {_r(m['ann_return'], 1, True)} % | {_r(m['ann_vol'], 1, True, False)} % | "
                 f"{_r(m['sharpe'])} [{_r(ci[0]) if ci else '—'}; {_r(ci[1]) if ci else '—'}] | "
                 f"{_r(m['sharpe_daily'])} | {_r(m['sortino'])} | {_r(m['calmar'])} | {_r(m['max_dd'], 1, True)} % | "
                 f"{_r(m['turnover_annual'], 2, False, False)} | {_r(m['cost_annual'], 2, True, False)} % | "
                 f"{_r(ex[n]['avg'], 2, False, False)} | {_r(st['ann_return'], 1, True)} % / {_r(st['sharpe'])} |")
    L += ["", "### Кризисы (чистая сложная доходность / просадка внутри окна / средняя доля риска)", "",
          "| Вариант | " + " | ".join(D.CRISES) + " |", "|---|" + "---|" * len(D.CRISES)]
    for n in cr:
        L.append(f"| {n} | " + " | ".join(
            f"{_r(cr[n][k]['return'], 1, True)} % / {_r(cr[n][k]['max_dd'], 1, True)} % / "
            f"{_r(cr[n][k]['avg_exposure'], 2, False, False)}" for k in D.CRISES) + " |")
    yrs = sorted({y for v in rep["years"].values() for y in v})
    L += ["", "### Чистая доходность по календарным годам, %", "",
          "| Вариант | " + " | ".join(str(y) for y in yrs) + " |", "|---|" + "---|" * len(yrs)]
    for n, v in rep["years"].items():
        L.append(f"| {n} | " + " | ".join(_r(v.get(y), 0, True) for y in yrs) + " |")
    L += ["", "### Парный блочный бутстреп: вариант − EW_M (95 % ДИ)", "",
          "| Пара | Ряд | Блок | ΔSharpe [ДИ] | доля ≤ 0 | Δсреднее год [ДИ] | Δволат. [ДИ] | ΔMaxDD [ДИ] |",
          "|---|---|---|---|---|---|---|---|"]
    rows = [(f"{D.PRIMARY} − EW_M", "мес.", rep["paired_monthly"]), (f"{D.PRIMARY} − EW_M", "дн.", rep["paired_daily"])]
    rows += [(f"{n} − EW_M", "мес.", rep["paired_monthly_neighbours"][n]) for n in D.NEIGHBOURS]
    for name, kind, p in rows:
        if not p.get("applicable"):
            L.append(f"| {name} | {kind} | — | — | — | — | — | — |")
            continue
        f = lambda k, pct: (f"{_r(p[k]['point'], 2, pct)} [{_r(p[k]['ci'][0], 2, pct)}; "  # noqa: E731
                            f"{_r(p[k]['ci'][1], 2, pct)}]")
        L.append(f"| {name} | {kind} | {p['block']:.1f} | {f('d_sharpe', False)} | {p['d_sharpe']['share_le_0']:.3f} | "
                 f"{f('d_mean', True)} п.п. | {f('d_vol', True)} п.п. | {f('d_max_dd', True)} п.п. |")
    d = rep["dsr"]
    if d.get("applicable"):
        L += ["", f"DSR основного варианта (месячные чистые; T_eff = {d['t_used']:.0f} из {d['n']}; var(SR) — "
                  f"{d['var_sr_source']}): N = {d['total']['n_trials']} (все испытания реестра) → DSR "
                  f"{d['total']['dsr']:.3f}; N = {d['grid']['n_trials']} → {d['grid']['dsr']:.3f}; PSR(0) "
                  f"{d['total']['psr0']:.3f}."]
    dec = rep["decision"]
    L += ["", f"Решение: **{dec['code']}**; критерии: " + ", ".join(
        f"{k} {'✓' if v else '✗'}" for k, v in dec["criteria"].items()) +
        f"; соседей с Sharpe ≥ EW_M: {dec['neighbours_ge_ew']} из 4; улучшение Sharpe статистически подтверждено: "
        f"{'да' if dec['sharpe_improvement_supported'] else 'нет'}."]
    return "\n".join(L) + "\n"


def run(cache: Path) -> int:
    from strategy_lab import cvol as C
    from strategy_lab import portfolio as P
    from strategy_lab.registry import Registry
    why = preflight()
    reg = Registry(REG_PATH)
    if any(D.TITLE in (r.get("note") or "") for r in reg.trial_ledger()):
        why.append("пакет уже прогонялся (запись в учёте испытаний) — повтор запрещён")
    clash = [v["name"] for v in D.VARIANTS if (VAL_DIR / f"{v['name']}.csv").exists()]
    if clash:
        why.append(f"в {VAL_DIR} уже есть файлы {clash} — не перезаписываются")
    if why:
        print("[x] прогон отклонён:\n  " + "\n  ".join(why))
        return 2
    commit = _git("rev-parse", "HEAD")
    t0 = time.time()
    ev = C.evaluate(cache)
    if not all(a["ok"] for a in ev["lookahead_audit"].values()):
        print("[x] проверка решений на заглядывание вперёд не пройдена — без записи в реестр")
        print(_json(ev["lookahead_audit"]))
        return 3
    panel, start = ev["panel_obj"], ev["start"]
    d0, d1 = int(panel.days[start]), int(panel.days[-1]) + 1
    overlaps = reg.overlaps(source=SRC, market=MKT, symbols=list(D.SYMBOLS), start_ms=d0 * DAY_MS, end_ms=d1 * DAY_MS)
    indep = {"overlapping_usage_records": len(overlaps),
             "tags": sorted({(o.get("note") or "").split("|")[-1] + ":" + o["segment"] for o in overlaps})}
    before = reg.total_trials()
    note = (f"2026-12-10: {D.TITLE} — {D.N_TRIALS} вариантов (BH_BTC, BH_ETH, EW_M, VT основной + 4 соседа) на "
            f"увиденной истории BTCUSDT/ETHUSDT 2018-01…2026-11 (Binance Vision spot), без отложенной выборки; "
            f"определение {D.definition_sha()}, коммит {commit[:7]}; funding-варианты не проверялись (нет "
            f"разрешённых данных); docs/RESEARCH_CRYPTO_STRUCTURE.md")
    ledger_id = reg.record_trials("crypto_vol", D.N_TRIALS, note, oos_opened=0)
    for v in D.VARIANTS:
        for s in D.SYMBOLS:
            reg.record_usage(source=SRC, market=MKT, symbol=s, tf=D.TF, segment="dev", start_ms=d0 * DAY_MS,
                             end_ms=d1 * DAY_MS, note=f"{v['name']}|{D.TF}|{D.NOTE_TAG}")
    after = reg.total_trials()
    monthly = {n: np.asarray(m["ret"], float) for n, m in ev["monthly"].items()}
    dsr = C.dsr_primary(monthly[D.PRIMARY], monthly, after["total_trials_lower_bound"])
    rep = {k: ev[k] for k in ("data", "panel", "lookahead_audit", "base", "stress", "crises", "years", "exposure",
                              "paired_monthly", "paired_daily", "paired_monthly_neighbours")}
    rep["dsr"] = dsr
    rep["decision"] = C.decide(rep)
    rep.update({"stage": "run", "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "title": D.TITLE, "git_commit": commit, "prereg_commit": PREREG_COMMIT,
                "definition_sha": D.definition_sha(), "code_hash": C.code_hash(), "methodology": C.METHODOLOGY,
                "independence": indep, "registry": {"before": before, "after": after, "ledger_id": ledger_id},
                "not_tested": D.NOT_TESTED, "elapsed_s": round(time.time() - t0, 2)})
    out = OUT_ROOT / f"cvol-{time.strftime('%Y%m%d-%H%M%S', time.gmtime())}"
    (out / "series").mkdir(parents=True, exist_ok=False)
    for n, (rb, rs) in ev["runs"].items():
        P.write_series(out / "series" / f"{n}.csv", rb.days, rb.gross[0], rb.net[0], rb.turnover[0])
        P.write_series(out / "series" / f"{n}__stress.csv", rs.days, rs.gross[0], rs.net[0], rs.turnover[0])
    VAL_DIR.mkdir(parents=True, exist_ok=True)
    for n, m in ev["monthly"].items():
        with open(VAL_DIR / f"{n}.csv", "w", newline="", encoding="utf-8") as fh:
            w = csv.writer(fh)
            w.writerow(["date", "ret"])
            for dt, r in zip(m["dates"], m["ret"]):
                w.writerow([dt, f"{r:.10g}"])
    (VAL_DIR / "manifest.json").write_text(_json({
        "package": D.TITLE, "definition_sha": D.definition_sha(), "git_commit": commit,
        "variants": [v["name"] for v in D.VARIANTS], "primary": D.PRIMARY, "baseline": D.BASELINE,
        "series": "monthly NET returns after costs (0.30 % one-way), cash 0 %, date = month end",
        "window": [ev["panel"]["eval_first"], ev["panel"]["last"]], "n_trials_package": D.N_TRIALS,
        "registry_total_trials_after": after["total_trials_lower_bound"],
        "attribution": D.DATA["attribution"], "seen_history_not_oos": True, "report": str(out)}), encoding="utf-8")
    (out / "report.json").write_text(_json(rep), encoding="utf-8")
    (out / "tables.md").write_text(tables(rep), encoding="utf-8")
    pm = rep["paired_monthly"]["d_sharpe"]
    print(_json({"out": str(out), "decision": rep["decision"],
                 "primary": {k: rep["base"][D.PRIMARY].get(k) for k in ("ann_return", "ann_vol", "sharpe", "max_dd")},
                 "ew": {k: rep["base"][D.BASELINE].get(k) for k in ("ann_return", "ann_vol", "sharpe", "max_dd")},
                 "d_sharpe_monthly": pm, "dsr_total": (dsr.get("total") or {}).get("dsr"),
                 "trials": [before["total_trials_lower_bound"], after["total_trials_lower_bound"]]}))
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--dry-run", action="store_true")
    g.add_argument("--run", action="store_true")
    ap.add_argument("--cache", type=Path, default=None, help="каталог data кэша pmom (по умолчанию из cvol)")
    a = ap.parse_args()
    from strategy_lab import cvol as C
    cache = a.cache or C.DEFAULT_CACHE
    return dry_run(cache) if a.dry_run else run(cache)


if __name__ == "__main__":
    sys.exit(main())
