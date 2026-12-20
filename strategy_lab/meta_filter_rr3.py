"""Мета-фильтр для цели 1:3 (оффлайн-исследование, docs/META_FILTER_RESEARCH.md). Только чтение истории; в работе бота
не используется. Данные: публичные свечи Alpaca crypto/us в папке DATA ({BTC,ETH,SOL,XRP}_{15m,4h,1d}.json, строки
[open_ms, o, h, l, c, v]). Запуск: python -m strategy_lab.meta_filter_rr3 DATA cv, затем ... DATA holdout."""
import json, math, sys, pathlib
import numpy as np, pandas as pd
from signal_desk import engine, strategies as S
from agents.ta_agent import indicators as I

HERE = pathlib.Path(sys.argv[1]) if len(sys.argv) > 1 else pathlib.Path(".")
SYMS = {"BTC": 2.4, "ETH": 2.1, "SOL": 10.7, "XRP": 41.1}          # спред, б.п. (как в прошлом прогоне 15M)
TF_MS = {"15m": 900_000, "4h": 14_400_000, "1d": 86_400_000}
HOLD = {"15m": 48, "4h": 180, "1d": 60}
STOP_MAX = {"15m": 1.2, "4h": 3.0, "1d": 5.0}
HIGHER = {"15m": "4h", "4h": "1d"}
VWAP_N = {"15m": 96, "4h": 42, "1d": 30}
RR = 3
TAKER, MAKER = 0.0005, 0.0002
DAY = 86_400_000


def load(sym, tf):
    return json.loads((HERE / f"{sym}_{tf}.json").read_text())


def higher_trend(sym, tf):
    """Время закрытия свечи старшего ТФ → знак (закрытие − EMA50) на ней."""
    if tf == "1d":
        return None
    h = HIGHER[tf]; rows = load(sym, h); c = pd.Series([r[4] for r in rows], dtype=float)
    return np.array([r[0] + TF_MS[h] for r in rows]), np.sign(c - I.ema(c, 50)).to_numpy()


def events(sym, tf):
    rows = load(sym, tf)
    t = S.table(engine.frame(rows))
    sp = SYMS[sym]
    cost_assess = 0.0005 + (sp / 2 + 2) / 1e4
    tp = (t["h"] + t["l"] + t["c"]) / 3
    vw = (tp * t["v"]).rolling(VWAP_N[tf]).sum() / t["v"].rolling(VWAP_N[tf]).sum().replace(0, np.nan)
    e200 = I.ema(t["c"], 200)
    ht = higher_trend(sym, tf)
    out = []
    for s in S.SCENARIO_STRATEGIES:
        for dr in ("long", "short"):
            col = t[f"{S.PREFIX[s]}_{dr}"].to_numpy()
            for i in np.flatnonzero(col):
                if i + 1 >= len(rows):
                    continue
                lv = S.levels_at(t, i, s, dr)
                if lv is None:
                    continue
                e0, st, tk0 = lv
                if S.assess(e0, st, tk0, float(t["atr"].iat[i]), dr, cost_assess)["status"][-5:] != "SETUP":
                    continue
                out.append((i, s, dr, st))
    out.sort()
    res, busy = [], -1
    for i, s, dr, st in out:
        if i <= busy:
            continue
        sgn = 1 if dr == "long" else -1
        entry = float(rows[i + 1][1])
        risk = sgn * (entry - st)
        if risk <= 0:
            continue
        stop_pct = risk / entry * 100
        if stop_pct > STOP_MAX[tf] or sp / 1e4 * entry > 0.25 * risk:
            continue
        take = entry + sgn * RR * risk
        o = S.simulate(rows[i + 1:i + 1 + HOLD[tf]], dr, st, take, max_hold=HOLD[tf])
        if o["outcome"] in ("pending", "no_entry"):
            continue
        busy = i + int(o["bars"])
        gross = S.r_multiple(dr, o["entry"], st, o["exit"])
        half = sp / 2 / 1e4
        c_in = (TAKER + half) * o["entry"]
        c_out = (MAKER if o["outcome"] == "target" else TAKER + half) * o["exit"]
        net = gross - (c_in + c_out) / risk
        sig_close = int(rows[i][0]) + TF_MS[tf]
        if ht is None:
            trend = float(np.sign(t["c"].iat[i] - e200.iat[i]))
        else:
            k = np.searchsorted(ht[0], sig_close, side="right") - 1
            trend = float(ht[1][k]) if k >= 0 else 0.0
        hour = (sig_close // 3_600_000) % 24
        atr = float(t["atr"].iat[i]); c = float(t["c"].iat[i])
        res.append({"sym": sym, "tf": tf, "strategy": s, "side": dr, "t_case": sig_close,
                    "t_exit": int(o["exit_bar_open_ms"]) + TF_MS[tf], "win": int(o["outcome"] == "target"),
                    "outcome": o["outcome"], "gross": gross, "net": net,
                    "f_logstop": math.log(stop_pct), "f_rsi": float(t["rsi"].iat[i]) / 100,
                    "f_vwap": sgn * (c - float(vw.iat[i])) / atr if atr > 0 and math.isfinite(vw.iat[i]) else 0.0,
                    "f_atrpct": atr / c * 100, "f_spread": sp, "f_trend": sgn * trend,
                    "f_hsin": 0.0 if tf == "1d" else math.sin(2 * math.pi * hour / 24),
                    "f_hcos": 0.0 if tf == "1d" else math.cos(2 * math.pi * hour / 24)})
    return res


def dataset():
    f = HERE / "dataset.csv"
    if f.exists():
        return pd.read_csv(f)
    rows = []
    for sym in SYMS:
        for tf in TF_MS:
            ev = events(sym, tf); rows += ev; print(sym, tf, "сделок", len(ev), flush=True)
    df = pd.DataFrame(rows).sort_values("t_case").reset_index(drop=True)
    df.to_csv(f, index=False)
    return df


def design(df):
    X = df[[c for c in df.columns if c.startswith("f_")]].copy()
    X["side_long"] = (df["side"] == "long").astype(float)
    for tf in ("4h", "1d"):
        X["tf_" + tf] = (df["tf"] == tf).astype(float)
    for s in ("breakout", "range_reversal"):
        X["st_" + s] = (df["strategy"] == s).astype(float)
    return X


def fit(X, y, C):
    """Логистическая регрессия с L2 (без штрафа на свободный член), метод Ньютона."""
    mu, sd = X.mean(0), X.std(0) + 1e-9
    Z = np.c_[np.ones(len(X)), (X - mu) / sd]
    w = np.zeros(Z.shape[1]); lam = 1.0 / C
    for _ in range(50):
        p = 1 / (1 + np.exp(-Z @ w))
        g = Z.T @ (p - y) / len(y); g[1:] += lam * w[1:] / len(y)
        H = (Z * (p * (1 - p))[:, None]).T @ Z / len(y) + np.diag([0] + [lam / len(y)] * (Z.shape[1] - 1))
        step = np.linalg.solve(H, g); w -= step
        if np.abs(step).max() < 1e-8:
            break
    return lambda Xn: 1 / (1 + np.exp(-(np.c_[np.ones(len(Xn)), (Xn - mu) / sd] @ w))), w


def logloss(p, y):
    p = np.clip(p, 1e-6, 1 - 1e-6)
    return float(-(y * np.log(p) + (1 - y) * np.log(1 - p)).mean())


def summary(name, d):
    n = len(d)
    if not n:
        return f"{name}: сделок 0"
    W = d.loc[d.win == 1, "net"].mean() if d.win.any() else float("nan")
    L = -d.loc[d.win == 0, "net"].mean() if (d.win == 0).any() else float("nan")
    be = L / (W + L) * 100 if W == W and L == L else float("nan")
    return (f"{name}: сделок {n}, win rate {d.win.mean() * 100:.1f}% (безубыточность {be:.1f}%), "
            f"средний R до издержек {d.gross.mean():+.3f}, после {d.net.mean():+.3f}, сумма {d.net.sum():+.1f}R")


def split(df):
    cut = df["t_case"].iloc[int(len(df) * 0.7)]
    tr = df[(df.t_case < cut) & (df.t_exit <= cut)].reset_index(drop=True)
    ho = df[df.t_case >= cut].reset_index(drop=True)
    return tr, ho, cut


def cv(tr):
    X, y = design(tr).to_numpy(), tr["win"].to_numpy()
    blocks = np.array_split(np.arange(len(tr)), 5)
    best = {}
    for C in (0.01, 0.1, 1, 10):
        preds = np.full(len(tr), np.nan); thr_rank = {q: [] for q in (0.3, 0.5, 0.7)}; ll = []
        keep = {q: np.zeros(len(tr), bool) for q in thr_rank}
        for b in blocks:
            t0, t1 = tr.t_case.iloc[b[0]], tr.t_case.iloc[b[-1]]
            m = np.ones(len(tr), bool); m[b] = False
            m &= ~((tr.t_exit >= t0 - DAY) & (tr.t_case <= t1 + DAY)).to_numpy()
            f, _ = fit(X[m], y[m], C)
            p = f(X[b]); preds[b] = p; ll.append(logloss(p, y[b]))
            ptr = f(X[m])
            for q in keep:
                keep[q][b] = p >= np.quantile(ptr, 1 - q)
        sel = {q: tr.net[keep[q]].mean() for q in keep}
        best[C] = (float(np.mean(ll)), sel, {q: int(keep[q].sum()) for q in keep})
        print(f"C={C}: log-loss {np.mean(ll):.4f}; средний R после издержек при доле "
              + ", ".join(f"{q:.0%}: {sel[q]:+.3f} ({best[C][2][q]})" for q in sel), flush=True)
    base_ll = logloss(np.full(len(tr), y.mean()), y)
    C = min(best, key=lambda c: best[c][0])
    q = max(best[C][1], key=lambda q: best[C][1][q])
    print(f"log-loss без признаков {base_ll:.4f}; выбрано C={C}, доля {q:.0%}")
    return C, q


if __name__ == "__main__":
    df = dataset()
    tr, ho, cut = split(df)
    print("всего сделок", len(df), "| train", len(tr), "| holdout", len(ho), "с",
          pd.to_datetime(cut, unit="ms").strftime("%Y-%m-%d"))
    print(summary("train, базовое правило 1:3", tr))
    for tf in TF_MS:
        print("  ", summary(f"train {tf}", tr[tr.tf == tf]))
    lock = HERE / "lock.json"
    if sys.argv[2:] == ["cv"]:
        C, q = cv(tr)
        lock.write_text(json.dumps({"C": C, "q": q}))
    elif sys.argv[2:] == ["holdout"]:
        L = json.loads(lock.read_text())
        X, y = design(tr).to_numpy(), tr["win"].to_numpy()
        f, w = fit(X, y, L["C"])
        thr = np.quantile(f(X), 1 - L["q"])
        p = f(design(ho).to_numpy()); sel = p >= thr
        print("веса:", dict(zip(["const"] + list(design(tr).columns), np.round(w, 3))))
        print(summary("HOLDOUT базовое правило 1:3", ho))
        print(summary("HOLDOUT с мета-фильтром", ho[sel]))
        for tf in TF_MS:
            print("  ", summary(f"holdout {tf} базовое", ho[ho.tf == tf]), "|",
                  summary("фильтр", ho[(ho.tf == tf).to_numpy() & sel]))
        rng = np.random.default_rng(7); diffs = []
        for _ in range(4000):
            k = rng.integers(0, len(ho), len(ho)); s = sel[k]
            if s.any():
                diffs.append(ho.net.to_numpy()[k][s].mean() - ho.net.to_numpy()[k].mean())
        lo, hi = np.quantile(diffs, [0.05, 0.95])
        print(f"разница среднего R фильтр − база: {ho.net[sel].mean() - ho.net.mean():+.3f}, 90% интервал [{lo:+.3f}; {hi:+.3f}]")
        auc_pairs = (p[y_ho := ho.win.to_numpy() == 1][:, None] > p[~y_ho][None, :]).mean()
        print(f"AUC на holdout {auc_pairs:.3f}")
