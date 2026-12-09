"""Перепроверка двух допущенных правил MT5 и качество выходов (предрегистрация: docs/MT5_RECHECK_EXITS.md).

    C:/Users/apkar/crypto-trade-bot/.venv/Scripts/python.exe scripts/mt5_recheck_exits.py [--record-trials]

Только чтение `~/cp-private/mt5/history.db` (mode=ro). Отчёт (агрегаты, без котировок) —
`~/cp-private/mt5/research/recheck-exits-<время>.json` и `.md`. `--record-trials` — запись числа испытаний в учёт
основного реестра (`trial_ledger`, вид exit_study). Терминал не нужен, ордеров нет; допуски, права, настройки и
лимиты отдела не меняются; `trading_desk.db` и `risk_v2.db` не открываются.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import numpy as np  # noqa: E402

from brokers.mt5.research import protocol as PR  # noqa: E402
from brokers.mt5.research import recheck as RC  # noqa: E402
from brokers.mt5.research.costs import FX  # noqa: E402

PRIVATE = Path(os.path.expanduser("~")) / "cp-private" / "mt5"
HORIZONS = {"1d": (1, 2, 5, 10, 20), "4h": (1, 3, 6, 12, 30)}
TRIALS = 40


def seg_split(trades: list[dict], tf: str) -> dict[str, list[dict]]:
    return {k: [t for t in trades if RC.in_seg(t["entry_t"], seg)] for k, seg in RC.SPLITS[tf].items()}


def reproduce(hist, cond: dict) -> dict:
    """Контроль: протокол mt5-1 на тех же данных обязан дать числа реестра."""
    data = PR.Data(hist, cond["tf"], PR.UNIVERSE)
    sp = RC.SPLITS[cond["tf"]]
    p = {**cond["params"], "stop_atr": cond["stop_atr"], "rr": cond["rr"]}
    out = {"split_check": {"start": data.start, "oos_start": data.oos_start, "end_plus_1": data.end + 1}}
    for name in ("is", "oos"):
        tr = PR.run_single(data, cond["family"], p, t0=sp[name][0], t1=sp[name][1])
        out[name] = PR._brief(PR._summ(tr))
    return out


def decide(s: dict) -> dict:
    """Критерии раздела 5 предрегистрации (записаны до прогона)."""
    e = {k: (s[k]["mean_r"] if s[k].get("trades") else None) for k in ("pre", "is", "oos")}
    ci_all = s["all_pre_is_oos"].get("ci95")
    a1 = e["is"] is not None and e["oos"] is not None and e["is"] <= 0 and e["oos"] <= 0
    a2 = bool(ci_all) and ci_all[1] < 0
    n_io, cl_io = s["is_oos"]["trades"], s["is_oos"].get("clusters", 0)
    k = {"K1_oos_pos": (e["oos"] or -1) > 0, "K2_is_pos": (e["is"] or -1) > 0,
         "K3_oos_x1.5_pos": (s["oos_x1.5"].get("mean_r") or -1) > 0,
         "K4_pre": (s["pre"]["trades"] < 30) or (e["pre"] or -1) > 0,
         "K5_sample": n_io >= 30 and cl_io >= 20}
    if a1 or a2:
        d = "archive"
    elif all(k.values()):
        d = "keep_experimental"
    else:
        d = "shadow_only"
    desk_flag = (s["oos"].get("mean_r") or 0) > 0 and (s["desk_oos"].get("mean_r") or 0) <= 0
    return {"decision": d, "A1": a1, "A2": a2, **k, "desk_mode_flag": desk_flag}


def task1(syms: dict, hist) -> dict:
    out = {}
    for name, cond in RC.CONDITIONS.items():
        if not cond["admitted"]:
            continue
        res = {"hypothesis_id": cond["hid"], "params": cond["params"], "stop_atr": cond["stop_atr"], "rr": cond["rr"],
               "registered_model_reproduction": reproduce(hist, cond)}
        by_mode = {}
        for mode in ("session", "desk"):
            ents, skipped = {}, {}
            for s, sym in syms.items():
                ents[s], sk = RC.entries(sym, cond, entry_mode=mode)
                for kk, v in sk.items():
                    skipped[kk] = skipped.get(kk, 0) + v
            by_cm = {}
            for cm in ((1.0, 1.5, 2.0) if mode == "session" else (1.0,)):
                tr = []
                for s, sym in syms.items():
                    tr += RC.run(sym, cond, "rr2.5", cm=cm, entry_mode=mode, ents=ents[s])
                by_cm[cm] = tr
            by_mode[mode] = (by_cm, skipped)
        base, skipped = by_mode["session"]
        segs = seg_split(base[1.0], "1d")
        S = {k: RC.summary(v, RC.SPLITS["1d"][k]) for k, v in segs.items()}
        S["is_oos"] = RC.summary(segs["is"] + segs["oos"])
        S["all_pre_is_oos"] = RC.summary(segs["pre"] + segs["is"] + segs["oos"])
        for cm in (1.5, 2.0):
            sc = seg_split(base[cm], "1d")
            for k in ("is", "oos"):
                S[f"{k}_x{cm:g}"] = RC.summary(sc[k], RC.SPLITS["1d"][k])
        dsk = seg_split(by_mode["desk"][0][1.0], "1d")
        for k in ("is", "oos"):
            S[f"desk_{k}"] = RC.summary(dsk[k], RC.SPLITS["1d"][k])
        res.update({"summary": S, "skipped_session": skipped, "skipped_desk": by_mode["desk"][1],
                    "by_symbol_oos": RC.by_symbol(segs["oos"]), "by_symbol_is": RC.by_symbol(segs["is"]),
                    "by_symbol_pre": RC.by_symbol(segs["pre"]),
                    "post_admission": {"trades": len(segs["post"]),
                                       "note": "допуск 2026-12-09 08:07Z; последний бар D1 в хранилище 2026-12-06 "
                                               "22:00Z — после допуска данных нет"},
                    "decision": decide(S)})
        out[name] = res
    return out


def sets() -> list[tuple[str, dict, str | None, str]]:
    out = []
    for name, cond in RC.CONDITIONS.items():
        if cond["cls"] == "split":
            out += [(f"{name}:trend", cond, "trend", "trend"), (f"{name}:range", cond, "range", "mr")]
        else:
            out.append((name, cond, None, cond["cls"]))
    return out


def signal_quality(syms: dict, cond: dict, branch: str | None, ents: dict) -> dict:
    tf = cond["tf"]
    rows = {k: [] for k in RC.SPLITS[tf]}
    for s, sym in syms.items():
        for i, side, k, br in ents[s]:
            if branch is not None and br != branch:
                continue
            fp = RC.forward_path(sym, i, side, k)
            if not fp:
                continue
            fp["entry_t"] = int(sym.h1.t[k])
            for seg, rng in RC.SPLITS[tf].items():
                if RC.in_seg(fp["entry_t"], rng):
                    rows[seg].append(fp)
    out = {}
    for seg, rr in rows.items():
        if not rr:
            out[seg] = {"n": 0}
            continue
        ts = [x["entry_t"] for x in rr]
        fwd = {}
        for h in HORIZONS[tf]:
            v = [x["fwd"][h - 1] for x in rr]
            fwd[h] = {"mean_atr": round(float(np.mean(v)), 4),
                      "ci95": [round(x, 4) for x in (RC.block_ci(ts, v) or [])] or None}
        mfe = np.array([x["mfe"] for x in rr])
        mae = np.array([x["mae"] for x in rr])
        out[seg] = {"n": len(rr), "fwd": fwd,
                    "mfe_q25_50_75": [round(float(np.quantile(mfe, q)), 3) for q in (0.25, 0.5, 0.75)],
                    "mae_q25_50_75": [round(float(np.quantile(mae, q)), 3) for q in (0.25, 0.5, 0.75)],
                    "cost_atr_mean": round(float(np.mean([x["cost_atr"] for x in rr])), 4)}
    return out


def decompose(syms: dict, hist) -> dict:
    """Описательное разложение (к критериям не относится): чистое R = «без издержек» − издержки, в модели допуска (mt5-1)
    и в исправленной; опора спреда по инструментам (модель допуска: медиана всего ряда D1, исправленная: медиана
    причинной опоры H1 на входах); доля комиссии и свопа в R."""
    from brokers.mt5.research.costs import CostScenario, SymbolCosts
    zero = CostScenario("zero", spread_mult=0.0, slip_frac=0.0, commission_per_lot=0.0, swap_mult=0.0)
    data = PR.Data(hist, "1d", PR.UNIVERSE)
    out = {}
    for name, cond in RC.CONDITIONS.items():
        if not cond["admitted"]:
            continue
        p = {**cond["params"], "stop_atr": cond["stop_atr"], "rr": cond["rr"]}
        res = {}
        for seg in ("is", "oos"):
            a, z = RC.SPLITS["1d"][seg]
            orig_net = PR._r(PR.run_single(data, cond["family"], p, t0=a, t1=z))
            orig_zero = PR._r(PR.run_single(data, cond["family"], p, t0=a, t1=z, scenario=zero))
            net, gross0, comm, swap, spr = [], [], [], [], []
            for sname, sym in syms.items():
                ents = RC.entries(sym, cond)[0]
                for t0_, t1_ in ((RC.run(sym, cond, "rr2.5", cm=1.0, ents=ents), RC.run(sym, cond, "rr2.5", cm=0.0,
                                                                                           ents=ents)),):
                    for x in t0_:
                        if RC.in_seg(x["entry_t"], (a, z)):
                            net.append(x["r"])
                            comm.append(x["comm_usd"] / x["risk_usd"])
                            swap.append(x["swap_usd"] / x["risk_usd"])
                            spr.append(float(x["entry_spread_pts"]) * sym.pt * sym.cs
                                       * float(sym.costs.usd(1.0, x["entry_t"])) / x["risk_usd"])
                    gross0 += [x["r"] for x in t1_ if RC.in_seg(x["entry_t"], (a, z))]
            res[seg] = {"registered_model": {"net": round(float(np.mean(orig_net)), 4),
                                             "no_costs": round(float(np.mean(orig_zero)), 4), "trades": len(orig_net)},
                        "corrected_model": {"net": round(float(np.mean(net)), 4),
                                            "no_costs": round(float(np.mean(gross0)), 4), "trades": len(net),
                                            "entry_spread_r": round(float(np.mean(spr)), 4),
                                            "commission_r": round(float(np.mean(comm)), 4),
                                            "swap_r": round(float(np.mean(swap)), 4)}}
        out[name] = res
    floors = {}
    for sname, sym in syms.items():
        d1 = np.array([r.get("spread_points") or 0 for r in hist.bars(sname, "1d")], float)
        orig = SymbolCosts(sym.spec, d1).med_spread
        a, z = RC.SPLITS["1d"]["oos"]
        m = (sym.h1.t >= a) & (sym.h1.t < z)
        floors[sname] = {"registered_floor_pts_all_history_d1": orig,
                         "causal_ref_pts_oos_median_h1": round(float(np.nanmedian(sym.h1.ref[m])), 1)}
    out["spread_floors"] = floors
    return out


def task2(syms_by_tf: dict) -> dict:
    out = {}
    for name, cond, branch, cls in sets():
        tf = cond["tf"]
        syms = syms_by_tf[tf]
        ents = {s: RC.entries(sym, cond, entry_mode="session")[0] for s, sym in syms.items()}
        res = {"class": cls, "branch": branch, "stop_atr": cond["stop_atr"],
               "signal_quality": signal_quality(syms, cond, branch, ents), "exits": {}}
        trades = {}
        for ex in RC.CLASS_EXITS[cls]:
            for cm in (1.0, 1.5):
                tr = []
                for s, sym in syms.items():
                    tr += RC.run(sym, cond, ex, cm=cm, one_position=False, branch=branch, ents=ents[s])
                trades[(ex, cm)] = seg_split(tr, tf)
        for ex in RC.CLASS_EXITS[cls]:
            r = {}
            for seg in ("pre", "is", "oos"):
                rng = RC.SPLITS[tf][seg]
                r[seg] = RC.summary(trades[(ex, 1.0)][seg], rng)
                r[f"{seg}_x1.5"] = {"mean_r": RC.summary(trades[(ex, 1.5)][seg]).get("mean_r")}
                if ex != RC.BASELINE_EXIT:
                    r[f"{seg}_vs_rr2"] = RC.paired(trades[(ex, 1.0)][seg], trades[(RC.BASELINE_EXIT, 1.0)][seg], rng)
            res["exits"][ex] = r
        cand = [(ex, v["is"]["mean_r"]) for ex, v in res["exits"].items() if v["is"].get("trades", 0) >= 30]
        sel = max(cand, key=lambda x: x[1])[0] if cand else None
        res["selected_on_is"] = sel
        res["proposal_check"] = proposal_check(res, sel, cls)
        out[name] = res
    return out


def proposal_check(res: dict, sel: str | None, cls: str) -> dict:
    """Критерии P1–P6 предрегистрации для предложения R:R < 2."""
    if cls != "mr":
        return {"eligible": False, "why": "класс пробой/тренд: R:R < 2 не проверяется (не согласован с механизмом)"}
    if sel is None or not sel.startswith("rr") or float(sel[2:]) >= 2:
        return {"eligible": False, "why": f"на IS выбран {sel} — не фиксированный R:R < 2"}
    x, b = res["exits"][sel], res["exits"][RC.BASELINE_EXIT]
    ci = (x["oos_vs_rr2"] or {}).get("ci95")
    pre = x.get("pre_vs_rr2") or {}
    chk = {"P1": (x["is"].get("mean_r") or -1) > 0,
           "P2": x["oos"].get("trades", 0) >= 30 and (x["oos"].get("mean_r") or -1) > 0
           and (x["oos"].get("mean_r") or -1) > (b["oos"].get("mean_r") or 9),
           "P3": bool(ci) and ci[0] > 0,
           "P4": (x["oos_x1.5"].get("mean_r") or -1) > 0,
           "P5": (x["oos"].get("max_dd_r") or 9e9) <= (b["oos"].get("max_dd_r") or 0),
           "P6": pre.get("pairs", 0) < 30 or (pre.get("mean_diff_r") or -1) > 0}
    return {"eligible": all(chk.values()), "selected": sel, **chk}


def main() -> int:
    for st_ in (sys.stdout, sys.stderr):
        if st_ is not None and hasattr(st_, "reconfigure"):
            st_.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=str(PRIVATE / "history.db"))
    ap.add_argument("--lab", default=str(PRIVATE / "strategy_lab_mt5.db"))
    ap.add_argument("--record-trials", action="store_true")
    ap.add_argument("--only", choices=("task1", "task2"), default=None)
    a = ap.parse_args()
    t_start = time.time()
    hist = RC.ROHistory(a.db)
    fx = FX.from_history(hist)
    h1 = {s: RC.load_h1(hist, s) for s in PR.UNIVERSE}
    syms_by_tf = {tf: {s: x for s in PR.UNIVERSE if (x := RC.load_symbol(hist, s, tf, fx, h1[s])) is not None}
                  for tf in ("1d", "4h")}
    report = {"generated_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "git_commit": PR.git_commit(),
              "prereg": "docs/MT5_RECHECK_EXITS.md", "symbols": {tf: sorted(v) for tf, v in syms_by_tf.items()},
              "dropped_bars": {f"{s} {tf}": v for s, sym in syms_by_tf["1d"].items() for tf, v in sym.dropped.items()
                               if v} | {f"{s} 4h": sym.dropped["4h"] for s, sym in syms_by_tf["4h"].items()
                                        if sym.dropped.get("4h")}}
    if a.only in (None, "task1"):
        report["task1"] = task1(syms_by_tf["1d"], hist)
        report["task1_decomposition"] = decompose(syms_by_tf["1d"], hist)
    if a.only in (None, "task2"):
        report["task2"] = task2(syms_by_tf)
    report["runtime_s"] = round(time.time() - t_start, 1)
    out_dir = PRIVATE / "research"
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
    path = out_dir / f"recheck-exits-{stamp}.json"
    path.write_text(json.dumps(report, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    if a.record_trials:
        from strategy_lab.registry import Registry
        reg = Registry(a.lab)
        eid = reg.record_trials("exit_study", TRIALS, "2026-12-09: перепроверка volatility_breakout/supply_demand 1d "
                                "исправленной моделью исполнения (4) + качество условий (6) + выходы по механизму (30) "
                                "— docs/MT5_RECHECK_EXITS.md; OOS для отбора не открывался (выбор выхода на IS)",
                                oos_opened=0)
        report["trial_ledger_entry"] = eid
        report["trials_total_after"] = reg.total_trials()
        path.write_text(json.dumps(report, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    print(json.dumps({"report": str(path), "runtime_s": report["runtime_s"],
                      "trial_ledger_entry": report.get("trial_ledger_entry")}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
