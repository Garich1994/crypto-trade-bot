"""CORE Portfolio Research — прогон предрегистрированного пакета (strategy_lab/core_def.py). Сеть не используется.

    C:/Users/apkar/crypto-trade-bot/.venv/Scripts/python.exe scripts/research_core.py --dry-run
    C:/Users/apkar/crypto-trade-bot/.venv/Scripts/python.exe scripts/research_core.py --run

--dry-run  только данные и проверки: размеры панели, сверка Yahoo/Alpaca, проверка решений без заглядывания вперёд
           (цели на панели, обрезанной сразу после даты решения, = цели на полной панели). Доходности моделей не
           считаются.
--run      ОДИН раз: все 7 моделей, контроли и справочные ряды, метрики, добавка, DSR, кризисы, режимы; запись в
           реестр (Registry.record_trials, kind core_portfolio, 7 испытаний); месячные чистые доходности моделей —
           CSV `date,ret` в ~/cp-private/research/validation-input/core/. Перед прогоном — сверка хеша определения и
           того, что код закоммичен.
"""
from __future__ import annotations

import argparse
import json
import math
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import numpy as np  # noqa: E402

from strategy_lab import core as C  # noqa: E402
from strategy_lab import core_def as D  # noqa: E402
from strategy_lab import portfolio as P  # noqa: E402

PREREG_SHA = "09a8f6d807a9ea07"
MODELS = ("A", "B", "C", "D", "E", "F", "HRP")
OUT_ROOT = Path.home() / "cp-private" / "research"
VALID_DIR = OUT_ROOT / "validation-input" / "core"
FILES = ("strategy_lab/core.py", "strategy_lab/core_def.py", "strategy_lab/core_models.py", "strategy_lab/portfolio.py",
         "strategy_lab/validation.py", "scripts/research_core.py")


def git(*a) -> str:
    return subprocess.run(["git", "-C", str(ROOT), *a], capture_output=True, text=True, check=True).stdout.strip()


def preflight(strict: bool = True) -> dict:
    sha = D.definition_sha()
    if sha != PREREG_SHA:
        raise SystemExit(f"[x] хеш определения {sha} ≠ предрегистрации {PREREG_SHA}")
    dirty = git("status", "--porcelain", "--", *FILES)
    if dirty and strict:
        raise SystemExit(f"[x] код пакета не закоммичен:\n{dirty}")
    return {"definition_sha": sha, "commit": git("rev-parse", "HEAD"), "code_hash": C.code_hash()}


def load():
    yahoo = C.load_yahoo()
    alpaca = C.load_alpaca()
    tbill = C.load_tbill()
    panel = C.build(yahoo, alpaca, tbill)
    return yahoo, alpaca, tbill, panel


def dry(args) -> int:
    pre = preflight(strict=False)
    yahoo, alpaca, tbill, panel = load()
    st = C.start_index(panel)
    rep = {"preflight": pre, "panel": {"T": panel.T, "assets": panel.assets, "first": C.iso(panel.days[0]),
                                       "eval_first": C.iso(panel.days[st]), "last": C.iso(panel.days[-1])},
           "yahoo": {s: {"first": C.iso(v["days"][0]), "last": C.iso(v["days"][-1]), "qa": v.get("qa")}
                     for s, v in yahoo.items()},
           "alpaca": {s: {"first": C.iso(v["days"][0]), "last": C.iso(v["days"][-1]), "n": len(v["days"])}
                      for s, v in alpaca.items()},
           "data_qa": C.data_qa(yahoo, alpaca, tbill), "lookahead": {}}
    t0 = time.time()
    for m in MODELS + ("EW5",):
        rep["lookahead"][m] = P.check_no_lookahead(panel, C.target_fn(m), "M", st, n_sample=12)
    rep["seconds"] = round(time.time() - t0, 1)
    print(json.dumps(rep, ensure_ascii=False, indent=1, default=str))
    return 0 if all(v["ok"] for v in rep["lookahead"].values()) else 1


def pct(v, nd=1, sign=True):
    if v is None or (isinstance(v, float) and not math.isfinite(v)):
        return "—"
    return f"{v * 100:+.{nd}f} %" if sign else f"{v * 100:.{nd}f} %"


def num(v, nd=2, sign=True):
    if v is None or (isinstance(v, float) and not math.isfinite(v)):
        return "—"
    return f"{v:+.{nd}f}" if sign else f"{v:.{nd}f}"


def ci(c, f=num, **kw):
    return f"[{f(c[0], **kw)}; {f(c[1], **kw)}]" if c else "—"


def run(args) -> int:
    pre = preflight()
    stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
    out = Path(args.out) if args.out else OUT_ROOT / f"core-run-{stamp}"
    if (out / "report.json").exists():
        raise SystemExit("[x] отчёт уже есть — прогон выполняется один раз")
    out.mkdir(parents=True, exist_ok=True)
    yahoo, alpaca, tbill, panel = load()
    st = C.start_index(panel)
    ci_ = panel.assets.index(D.CASH)
    look = {m: P.check_no_lookahead(panel, C.target_fn(m), "M", st, n_sample=12) for m in MODELS + ("EW5",)}
    if not all(v["ok"] for v in look.values()):
        raise SystemExit(f"[x] проверка заглядывания вперёд не пройдена: {look}")
    res, dec, stress = {}, {}, {}
    for m in MODELS + ("EW5",):
        res[m], dec[m] = C.run_model(panel, m)
        stress[m], _ = C.run_model(panel, m, scenario="stress")
    res["SPY_BH"] = C.run_static(panel, {"SPY": 1.0})
    res["CASH"] = C.run_static(panel, {D.CASH: 1.0})
    days = res["A"].days
    cash_d = res["CASH"].net[0]
    mk, m_cash = C.monthly_of(days, cash_d)
    monthly = {k: C.monthly_of(days, r.net[0])[1] for k, r in res.items()}
    # --- метрики
    met = {}
    for k, r in res.items():
        cw = None
        if k in dec:
            cw = [float(np.asarray(w)[ci_]) for _, w in dec[k]]
        met[k] = C.series_metrics(days, r.net[0], cash_d, cost=r.cost[0], cash_weight=cw)
        if met[k].get("cost_annual") is not None:
            met[k]["turnover_annual"] = met[k]["cost_annual"] / D.COSTS["one_way"]
        if k in stress:
            sm = C.series_metrics(days, stress[k].net[0], cash_d, cost=stress[k].cost[0], n_boot=200)
            met[k]["stress_sharpe"], met[k]["stress_cagr"] = sm["sharpe"], sm["cagr"]
        ex = monthly[k] - m_cash
        met[k]["beta_spy"] = C.beta(ex, monthly["SPY_BH"] - m_cash)
        met[k]["beta_6040"] = C.beta(ex, monthly["B"] - m_cash)
    # --- реестр: одна запись на пакет, затем DSR при полном числе испытаний
    from strategy_lab.registry import Registry
    from strategy_lab.validation import default_registry
    rec_path = out / "registry-record.json"
    reg = Registry(default_registry())
    before = reg.total_trials()
    prior = [e for e in reg.trial_ledger() if e["kind"] == "core_portfolio" and pre["definition_sha"] in e["note"]]
    if prior:                                  # повтор после сбоя: испытания пакета уже учтены — второй записи нет
        eid = prior[0]["entry_id"]
        before = {**before, "total_trials_lower_bound": before["total_trials_lower_bound"] - D.N_TRIALS}
    else:
        eid = reg.record_trials("core_portfolio", D.N_TRIALS,
                                f"CORE portfolio package (core_def {pre['definition_sha']}, commit "
                                f"{pre['commit'][:12]}): A ew6, B 60/40, C GTAA5, D GEM, E invvol6, F voltgt10, HRP6 "
                                f"- 7 fixed rules, monthly, 2006-01..2026-11, no grid, no selection", oos_opened=0)
    after = reg.total_trials()
    rec_path.write_text(json.dumps({"entry_id": eid, "before": before, "after": after}, indent=1), encoding="utf-8")
    n_total = int(after["total_trials_lower_bound"])
    srs = [float(np.mean(monthly[k] - m_cash) / np.std(monthly[k] - m_cash, ddof=1)) for k in MODELS]
    var_sr = float(np.var(srs, ddof=1))
    dsr = {k: C.dsr(monthly[k] - m_cash, n_total, var_sr, D.N_TRIALS) for k in MODELS}
    # --- добавка относительно пассивного контроля и при волатильности 60/40
    adds, adds_dsr = {}, {}
    ctrl_map = {**D.PRIMARY_CONTROL, "B": "A"}
    for k, c in ctrl_map.items():
        a = C.add_on(monthly[k], monthly[c], m_cash)
        adds_dsr[k] = C.dsr(a["series"], n_total, None, D.N_TRIALS)
        adds[k] = {kk: v for kk, v in a.items() if not kk.startswith("series")}
        adds[k]["control"] = c
        adds[k]["vs_A"] = {kk: v for kk, v in C.add_on(monthly[k], monthly["A"], m_cash).items()
                           if not kk.startswith("series")} if c != "A" else None
        adds[k]["vs_B"] = {kk: v for kk, v in C.add_on(monthly[k], monthly["B"], m_cash).items()
                           if not kk.startswith("series")} if c != "B" else None
    sb = float(np.std(monthly["B"] - m_cash, ddof=1))
    at6040 = {}
    for k in MODELS + ("EW5", "SPY_BH"):
        sk = float(np.std(monthly[k] - m_cash, ddof=1))
        kk = sb / sk if sk > 0 else 1.0
        x = C.vol_matched_daily(res[k].net[0], cash_d, kk)
        mm = C.series_metrics(days, x, cash_d, n_boot=200)
        at6040[k] = {"k": kk, "cagr": mm["cagr"], "max_dd": mm["max_dd"], "vol": mm["vol"]}
    # --- кризисы, годы, режимы, корреляции
    daily = {k: r.net[0] for k, r in res.items()}
    crises = C.crisis_table(days, daily)
    years = C.year_table(days, daily)
    spy_px = panel.px[:, panel.assets.index("SPY")]
    me_rows = [int(np.flatnonzero(panel.days == d)[0]) for d in
               [days[np.flatnonzero(C.P.month_keys(days) == k)[-1]] for k in mk]]
    allme = C.CM.month_end_rows(panel.days)
    spy_me_all = spy_px[allme]
    sma_all = np.array([np.mean(spy_me_all[max(0, i - 9): i + 1]) if i >= 9 else np.nan for i in range(len(allme))])
    pos = [int(np.searchsorted(allme, r)) for r in me_rows]
    regimes = C.regime_table(mk, {k: monthly[k] for k in MODELS + ("EW5", "SPY_BH")}, spy_me_all[pos], sma_all[pos],
                             m_cash)
    corr = {"full": C.corr_table(panel, st), "2022": C.corr_table(panel, st, 2022)}
    qa = C.data_qa(yahoo, alpaca, tbill)
    assets = C.load_assets()
    implementable = all(a.get("status") == "active" and a.get("tradable") and a.get("fractionable")
                        for s, a in assets.items() if s in D.RISKY + ("BIL",))
    # --- вердикты по предрегистрированным критериям
    verdicts = {}
    spy_dd = met["SPY_BH"]["max_dd"]
    for k in MODELS:
        mt = met[k]
        a = adds.get(k) if k not in ("A", "B") else None
        rej = []
        if not (mt["sharpe"] and mt["sharpe"] > 0):
            rej.append("sharpe_le_0")
        if a and a["volmatch_ci_ann"] and a["volmatch_ci_ann"][1] < 0:
            rej.append("dominated_by_control_at_equal_risk")
        if not implementable:
            rej.append("not_implementable")
        bw = {"sharpe_ci_lower_gt_0": bool(mt["sharpe_ci"] and mt["sharpe_ci"][0] > 0),
              "cost_le_0_25pct": bool(mt["cost_annual"] <= 0.0025),
              "stress_sharpe_gt_0": bool(mt.get("stress_sharpe") and mt["stress_sharpe"] > 0),
              "maxdd_not_deeper_than_spy": bool(mt["max_dd"] >= spy_dd)}
        addon = None
        if a:
            addon = bool(a["ci_ann"] and a["ci_ann"][0] > 0 and a["volmatch_ci_ann"] and a["volmatch_ci_ann"][0] > 0
                         and adds_dsr[k].get("applicable") and adds_dsr[k]["dsr_total"] >= 0.95)
        code = "rejected" if rej else ("benchmark_worthy" if all(bw.values()) else "research_only")
        verdicts[k] = {"code": code, "rejected_by": rej, "benchmark_criteria": bw, "active_add_on_supported": addon}
    rep = {"generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "preflight": pre,
           "methodology": C.METHODOLOGY, "eval": D.EVAL, "panel_first": C.iso(panel.days[0]),
           "window": {"first": C.iso(days[0]), "last": C.iso(days[-1]), "months": int(len(mk))},
           "lookahead": look, "metrics": met, "add_on": adds, "add_on_dsr": adds_dsr, "dsr": dsr, "var_sr": var_sr,
           "at_6040_vol": at6040, "crises": crises, "years": years, "regimes": regimes, "corr": corr,
           "data_qa": qa, "assets": assets, "implementable": implementable, "verdicts": verdicts,
           "registry": {"entry_id": eid, "before": before["total_trials_lower_bound"], "after": n_total},
           "decisions_last": {k: {"day": C.iso(panel.days[dec[k][-1][0]]),
                                  "weights": {panel.assets[i]: round(float(v), 4)
                                              for i, v in enumerate(np.asarray(dec[k][-1][1])) if v > 1e-9}}
                              for k in dec}}
    (out / "report.json").write_text(json.dumps(rep, ensure_ascii=False, indent=1, default=float), encoding="utf-8")
    VALID_DIR.mkdir(parents=True, exist_ok=True)
    me = C.month_end_iso(mk)
    for k in MODELS + ("EW5", "SPY_BH", "CASH"):
        name = D.MODELS[k]["id"] if k in D.MODELS else {"EW5": "ref_ew5", "SPY_BH": "ref_spy_bh",
                                                        "CASH": "ref_cash_3m"}[k]
        with open(VALID_DIR / f"{name}.csv", "w", encoding="utf-8", newline="") as fh:
            fh.write("date,ret\n")
            for d, v in zip(me, monthly[k]):
                fh.write(f"{d},{v:.10g}\n")
    (out / "report.md").write_text(markdown(rep), encoding="utf-8")
    print(markdown(rep))
    print(f"\nотчёт: {out}\nряды для независимой проверки: {VALID_DIR}")
    return 0


NAMES = {"A": "A core_ew6 (контроль)", "B": "B core_6040 (контроль)", "C": "C core_gtaa5", "D": "D core_gem",
         "E": "E core_invvol6", "F": "F core_voltgt", "HRP": "HRP core_hrp6 (сравнение)", "EW5": "EW5 (двойник C)",
         "SPY_BH": "SPY удержание", "CASH": "деньги 3M"}
VERDICT_RU = {"rejected": "отклонено", "benchmark_worthy": "эталон (benchmark-worthy)", "research_only": "только исследование"}


def markdown(r: dict) -> str:
    L = [f"Окно {r['window']['first']} … {r['window']['last']} ({r['window']['months']} мес.), определение "
         f"{r['preflight']['definition_sha']}, коммит {r['preflight']['commit'][:7]}. Испытаний реестра: "
         f"{r['registry']['before']} → {r['registry']['after']}.", "",
         "| Модель | CAGR | Волат. | Sharpe [95 % ДИ] | Sortino | MaxDD | Calmar | Оборот/год | Издержки/год | Экспоз. | β SPY | β 60/40 | Стресс Sharpe | DSR (N глоб.) |",
         "|---|---|---|---|---|---|---|---|---|---|---|---|---|---|"]
    for k in MODELS + ("EW5", "SPY_BH", "CASH"):
        m = r["metrics"][k]
        d = r["dsr"].get(k) or {}
        L.append(f"| {NAMES[k]} | {pct(m['cagr'])} | {pct(m['vol'], sign=False)} | {num(m['sharpe'])} "
                 f"{ci(m['sharpe_ci'])} | {num(m['sortino'])} | {pct(m['max_dd'])} | {num(m['calmar'])} | "
                 f"{num(m.get('turnover_annual'), 2, False)} | {pct(m.get('cost_annual'), 2, False)} | "
                 f"{pct(m.get('avg_exposure'), 0, False)} | {num(m['beta_spy']['beta'])} | {num(m['beta_6040']['beta'])} | "
                 f"{num(m.get('stress_sharpe'))} | {num(d.get('dsr_total'), 3, False) if d.get('applicable') else '—'} |")
    L += ["", "| Модель | Контроль | Добавка, год [95 % ДИ] | p(≤0) | При равном риске [95 % ДИ] | TE | DSR добавки | vs A | vs B |",
          "|---|---|---|---|---|---|---|---|---|"]
    for k, a in r["add_on"].items():
        dd = r["add_on_dsr"].get(k) or {}
        va = f"{pct(a['vs_A']['mean_ann'])} {ci(a['vs_A']['ci_ann'], pct)}" if a.get("vs_A") else "—"
        vb = f"{pct(a['vs_B']['mean_ann'])} {ci(a['vs_B']['ci_ann'], pct)}" if a.get("vs_B") else "—"
        L.append(f"| {NAMES[k]} | {a['control']} | {pct(a['mean_ann'])} {ci(a['ci_ann'], pct)} | {num(a['p_le_0'], 3, False)} | "
                 f"{pct(a['volmatch_mean_ann'])} {ci(a['volmatch_ci_ann'], pct)} | {pct(a['tracking_error'], 1, False)} | "
                 f"{num(dd.get('dsr_total'), 3, False) if dd.get('applicable') else '—'} | {va} | {vb} |")
    L += ["", "При волатильности 60/40 (описательно): " + "; ".join(
        f"{k} CAGR {pct(v['cagr'])}, MaxDD {pct(v['max_dd'])}" for k, v in r["at_6040_vol"].items()), "",
          "| Кризис | " + " | ".join(MODELS + ("EW5", "SPY_BH")) + " |", "|---|" + "---|" * (len(MODELS) + 2)]
    for name, row in r["crises"].items():
        L.append(f"| {name} | " + " | ".join(f"{pct(row[k]['ret'], 1)} / {pct(row[k]['max_dd'], 1)}"
                                             for k in MODELS + ("EW5", "SPY_BH")) + " |")
    L += ["", "| Вердикт | Модель | Отклонено по | Критерии эталона | Добавка подтверждена |", "|---|---|---|---|---|"]
    for k, v in r["verdicts"].items():
        L.append(f"| {VERDICT_RU[v['code']]} | {NAMES[k]} | {', '.join(v['rejected_by']) or '—'} | "
                 f"{', '.join(f'{c}={int(x)}' for c, x in v['benchmark_criteria'].items())} | "
                 f"{'—' if v['active_add_on_supported'] is None else ('да' if v['active_add_on_supported'] else 'нет')} |")
    return "\n".join(L)


def main(argv=None) -> int:
    for st in (sys.stdout, sys.stderr):
        if st is not None and hasattr(st, "reconfigure"):
            st.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser()
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--dry-run", action="store_true")
    g.add_argument("--run", action="store_true")
    ap.add_argument("--out", default=None)
    a = ap.parse_args(argv)
    return dry(a) if a.dry_run else run(a)


if __name__ == "__main__":
    raise SystemExit(main())
