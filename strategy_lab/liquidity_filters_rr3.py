"""Проверка фильтров A (сбор ликвидности у S1/R1) и B (подтверждение структурой), R:R 1:3, docs/LIQUIDITY_FILTER_RESEARCH.md."""
import json, math, sys, pathlib
import numpy as np, pandas as pd
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from signal_desk import engine, strategies as S, ta_core, figures, tfview

HERE = pathlib.Path(sys.argv[1]) if len(sys.argv) > 1 else pathlib.Path("liq")   # папка с data/ (fetch_bitstamp)
SYMS = {"BTC": 2.4, "ETH": 2.1, "SOL": 10.7, "XRP": 41.1}
TF_MS = {"15m": 900_000, "4h": 14_400_000, "1d": 86_400_000}
HOLD = {"15m": 48, "4h": 180, "1d": 60}
STOP_MAX = {"15m": 1.2, "4h": 3.0, "1d": 5.0}
RR, TAKER, MAKER = 3, 0.0005, 0.0002
SPLIT = 1672531200000          # 2023-01-01


def events(sym, tf):
    rows = json.loads((HERE / "data" / f"{sym}_{tf}.json").read_text())
    if len(rows) < 400:
        return []
    df_all = engine.frame(rows)
    t = S.table(df_all)
    sp = SYMS[sym]
    cost_assess = 0.0005 + (sp / 2 + 2) / 1e4
    cand = []
    for s in S.SCENARIO_STRATEGIES:
        for dr in ("long", "short"):
            for i in np.flatnonzero(t[f"{S.PREFIX[s]}_{dr}"].to_numpy()):
                if i + 1 >= len(rows):
                    continue
                lv = S.levels_at(t, i, s, dr)
                if lv is None:
                    continue
                e0, st, tk0 = lv
                if S.assess(e0, st, tk0, float(t["atr"].iat[i]), dr, cost_assess)["status"][-5:] == "SETUP":
                    cand.append((i, s, dr, st))
    cand.sort()
    win = 3 if tf == "15m" else 5
    out, busy = [], -1
    for i, s, dr, st in cand:
        if i <= busy:
            continue
        sgn = 1 if dr == "long" else -1
        entry = float(rows[i + 1][1]); risk = sgn * (entry - st)
        if risk <= 0:
            continue
        stop_pct = risk / entry * 100
        if stop_pct > STOP_MAX[tf] or sp / 1e4 * entry > 0.25 * risk:
            continue
        o = S.simulate(rows[i + 1:i + 1 + HOLD[tf]], dr, st, entry + sgn * RR * risk, max_hold=HOLD[tf])
        if o["outcome"] in ("pending", "no_entry"):
            continue
        busy = i + int(o["bars"])
        gross = S.r_multiple(dr, o["entry"], st, o["exit"])
        half = sp / 2 / 1e4
        net = gross - ((TAKER + half) * o["entry"] + (MAKER if o["outcome"] == "target" else TAKER + half) * o["exit"]) / risk
        # фильтры — только по свечам до сценария включительно
        w = df_all.iloc[max(0, i - 299):i + 1].reset_index(drop=True)
        atr = float(t["atr"].iat[i]); price = float(t["c"].iat[i])
        lvl = tfview.levels(w, price, atr, tf)
        sw = ta_core.sweeps(w, atr, win=win)
        pos = ta_core.position(price, lvl["supports"], lvl["resistances"], atr)["zone"]
        tp = figures.turns(w["h"].to_numpy(float), w["l"].to_numpy(float), figures.TURN_ATR * atr)
        stc = ta_core.structure(tp)["dir"]
        out.append({"sym": sym, "tf": tf, "strategy": s, "side": dr, "t": int(rows[i][0]), "win": int(o["outcome"] == "target"),
                    "gross": gross, "net": net,
                    "A": int(any(x["bias"] == sgn for x in sw) and pos == ("S1" if sgn > 0 else "R1")),
                    "B": int(stc == sgn), "sweep_any": int(any(x["bias"] == sgn for x in sw))})
    return out


def summ(name, d):
    if not len(d):
        return f"{name}: сделок 0"
    W = d.loc[d.win == 1, "net"].mean(); L = -d.loc[d.win == 0, "net"].mean()
    be = L / (W + L) * 100 if d.win.any() and (d.win == 0).any() else float("nan")
    return (f"{name}: сделок {len(d)}, win rate {d.win.mean()*100:.1f}% (безубыточность {be:.1f}%), "
            f"R до издержек {d.gross.mean():+.3f}, после {d.net.mean():+.3f}, сумма {d.net.sum():+.1f}R")


def boot(d, col, seed=7):
    rng = np.random.default_rng(seed); net = d.net.to_numpy(); m = d[col].to_numpy().astype(bool); diffs = []
    for _ in range(4000):
        k = rng.integers(0, len(d), len(d)); s = m[k]
        if s.any():
            diffs.append(net[k][s].mean() - net[k].mean())
    return np.quantile(diffs, [0.05, 0.95])


if __name__ == "__main__":
    f = HERE / "dataset.csv"
    if f.exists():
        df = pd.read_csv(f)
    else:
        rows = []
        for sym in SYMS:
            for tf in TF_MS:
                ev = events(sym, tf); rows += ev; print(sym, tf, "сделок", len(ev), flush=True)
        df = pd.DataFrame(rows).sort_values("t").reset_index(drop=True); df.to_csv(f, index=False)
    for part, d in (("TRAIN 2019–2022", df[df.t < SPLIT]), ("HOLDOUT 2023–2026", df[df.t >= SPLIT])):
        print("==", part)
        print(summ("база 1:3", d))
        for col, nm in (("A", "A: сбор ликвидности у S1/R1"), ("B", "B: подтверждение структурой"), ("sweep_any", "(справка) любой вынос в сторону сделки")):
            print(summ(nm, d[d[col] == 1]))
            if part.startswith("HOLD") and d[col].sum():
                lo, hi = boot(d, col)
                print(f"   разница среднего R {d[d[col]==1].net.mean() - d.net.mean():+.3f}, 90% интервал [{lo:+.3f}; {hi:+.3f}]")
        for tf in TF_MS:
            x = d[d.tf == tf]
            print(f"   {tf}: база {len(x)} / {x.net.mean():+.3f}R; A {int(x.A.sum())} / {x[x.A==1].net.mean():+.3f}R; B {int(x.B.sum())} / {x[x.B==1].net.mean():+.3f}R")
