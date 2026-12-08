"""Количественный аудит MT5 Strategy Lab (директива QUANT INTELLIGENCE, P0).

    python scripts/mt5_quant_audit.py data        # качество данных, время сервера, спреды, ролловер
    python scripts/mt5_quant_audit.py lookahead   # усечённая история vs полная по всем семействам на реальных барах
    python scripts/mt5_quant_audit.py recheck     # повторная проверка экспериментальных стратегий (вход после ролловера)

Читает личное хранилище ~/cp-private/mt5/history.db; отчёт JSON пишется в ~/cp-private/mt5/research/
(котировки в отчёт не попадают — только счётчики и медианы). Терминал не нужен, ордеров нет.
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

from brokers.mt5.history import MT5History as History  # noqa: E402
from brokers.mt5.research import dataaudit as DA  # noqa: E402
from brokers.mt5.research import protocol as PR  # noqa: E402
from brokers.mt5.servertime import ServerTZ  # noqa: E402

PRIVATE = Path(os.path.expanduser("~")) / "cp-private" / "mt5"


def data_audit(hist: History, symbols, tfs) -> dict:
    tz = ServerTZ(PR.SERVER)
    out: dict = {"symbols": {}, "server_tz": tz.to_dict()}
    for s in symbols:
        spec = hist.spec(s) or {}
        pt = float(spec.get("point") or 1e-5)
        rep: dict = {}
        cache = {}
        for tf in tfs:
            rows = hist.bars(s, tf)
            if len(rows) < 10:
                rep[tf] = {"bars": len(rows)}
                continue
            a = DA.arrays(rows)
            cache[tf] = a
            r = {"first": time.strftime("%Y-%m-%d", time.gmtime(int(a["t"][0]))), "bars": len(rows),
                 "ohlc": DA.ohlc_consistency(a),
                 "frozen": DA.frozen_runs(a, min_run=3 if tf in ("1d", "4h") else 5)}
            if tf in ("4h", "1d"):
                r["alignment"] = DA.server_alignment(a, tf, tz)
            if tf == "1h":
                r["weekly_open"] = DA.weekly_open_unexpected(DA.weekly_open_hours(a))
            rep[tf] = r
        if "1h" in cache and "1d" in cache:
            rep["cross_tf_h1_d1"] = DA.cross_tf(cache["1h"], cache["1d"], tz, point=pt)
        m5 = hist.bars(s, "5m")
        if m5:
            a5 = DA.arrays(m5)
            rep["spread_m5"] = DA.spread_profile(a5, tz)
            if "1d" in cache:
                rep["rollover_entry_m5"] = DA.rollover_entry(cache["1d"], a5, tz)
        m1 = hist.bars(s, "1m")
        if m1 and "1d" in cache:
            rep["rollover_entry_m1"] = DA.rollover_entry(cache["1d"], DA.arrays(m1), tz)
        out["symbols"][s] = rep
        print(s, "ok", flush=True)
    return out


EXPERIMENTAL = ("hy_c9a53c9f2f9d4e0e", "hy_6c6338eaa6374b86")   # volatility_breakout 1d, supply_demand 1d


def recheck(hist, hyp_ids=EXPERIMENTAL, record: bool = True) -> dict:
    """Те же параметры и тот же OOS-отрезок (без переоптимизации): исходная модель против входа по часовым
    барам через 0/1/2 ч после открытия дня (ролловер). Запись в реестр — сегмент `recheck_rollover_h1`."""
    from brokers.mt5.research import families as FAM
    from brokers.mt5.research import tca as T
    from brokers.mt5.research.costs import STRESS
    from strategy_lab import stats as st
    from strategy_lab.registry import Registry
    reg = Registry(PRIVATE / "strategy_lab_mt5.db")
    d1 = PR.Data(hist, "1d", PR.UNIVERSE)
    h1 = PR.Data(hist, "1h", list(d1.bars), fx=d1.fx)
    out = {"provenance": T.COST_PROVENANCE, "hypotheses": {}}
    for hid in hyp_ids:
        h = reg.hypothesis(hid)
        st_ = reg.study(h["study_id"])
        oos0, oos1 = st_["split"]["oos"]
        p = h["params"]
        fn = FAM.FAMILIES[h["strategy"]][1]
        sig_p = {k: v for k, v in p.items() if k not in ("stop_atr", "rr")}
        base = PR.run(d1, h["strategy"], p, t0=oos0, t1=oos1)
        row = {"strategy": h["strategy"], "params": p, "oos": [PR._iso(oos0), PR._iso(oos1)],
               "original_model": PR._brief(PR._summ(base))}
        for delay in (0, 3600, 7200):
            for scen_name, scen in (("base", None), ("stress", STRESS)):
                tr = []
                for s, b in d1.bars.items():
                    if s not in h1.bars:
                        continue
                    lo, sh = fn(b, sig_p)
                    c = h1.costs(s) if scen is None else h1.costs(s, scen)
                    tr += T.delayed_entry_d1(b, h1.bars[s], lo, sh, c, stop_atr=p["stop_atr"], rr=p["rr"],
                                             max_bars=FAM.MAX_BARS["1d"], delay_s=delay,
                                             start_i=d1.idx(s, oos0), end_i=d1.idx(s, oos1))
                summ = PR._brief(st.summarize(np.array([t["r"] for t in tr]), seed=19, n_boot=1000))
                summ["entry_spread_pts_median"] = float(np.median([t["entry_spread_pts"] for t in tr])) if tr else None
                row[f"h1_delay_{delay // 3600}h_{scen_name}"] = summ
        out["hypotheses"][hid] = row
        if record:
            try:
                reg.record_run(hid, "recheck_rollover_h1", 19, h1.dataset_meta(),
                               {k: v for k, v in row.items() if k.startswith(("h1_", "original"))},
                               PR._sha(row))
            except Exception as e:                         # повтор — прогон уже записан (неизменяем)
                row["registry_note"] = str(e)[:120]
        print(hid, json.dumps({k: (v.get("trades"), v.get("expectancy_r"), v.get("profit_factor"))
                               for k, v in row.items() if isinstance(v, dict) and "trades" in v}), flush=True)
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("what", choices=("data", "lookahead", "recheck"))
    ap.add_argument("--symbols", default=",".join(PR.UNIVERSE))
    ap.add_argument("--tfs", default="15m,30m,1h,4h,1d")
    a = ap.parse_args(argv)
    hist = History(PRIVATE / "history.db")
    syms = [x for x in a.symbols.split(",") if x]
    tfs = [x for x in a.tfs.split(",") if x]
    if a.what == "data":
        rep = data_audit(hist, syms, tfs)
    elif a.what == "recheck":
        rep = recheck(hist)
    else:
        from brokers.mt5.research import lookahead as LA
        rep = LA.real_data_check(hist, syms, tfs)
    out = PRIVATE / "research" / f"quant-audit-{a.what}-{time.strftime('%Y%m%d-%H%M%S')}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(rep, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    print(out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
