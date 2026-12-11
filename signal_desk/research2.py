"""Исследование качества торговых решений (по предварительной регистрации docs/SIGNAL_QUALITY_PREREG.md).

Только BTC, ETH, SOL; архив Binance spot (Source Policy: research). Не live. Деление DEV / VAL / HOLD с очисткой
границ: событие учитывается в выборке, только если и свеча решения, и конец его метки лежат внутри выборки.
Параметры стратегий, гипотез и критериев зафиксированы в регистрации; здесь не подбираются.
"""
from __future__ import annotations

import math
import time
from datetime import datetime, timezone

import numpy as np
import pandas as pd

from signal_desk import strategies as S
from signal_desk.engine import TF_MS

COINS = {"BTC": "BTCUSDT", "ETH": "ETHUSDT", "SOL": "SOLUSDT"}
SIG_TFS = ("15m", "1h", "4h", "1d")
HORIZONS = (1, 4, 12, 24)
SLIP = 0.0007                                              # ПРЕДПОЛОЖЕНИЕ на сторону: ½ спреда 10 б.п. + 2 б.п.


def _ms(s: str) -> int:
    return int(datetime.fromisoformat(s).replace(tzinfo=timezone.utc).timestamp() * 1000)


SEGMENTS = (("DEV", None, _ms("2023-01-01")), ("VAL", _ms("2023-01-01"), _ms("2024-07-01")),
            ("HOLD", _ms("2024-07-01"), None))
#: комиссия на сторону; кроме Gemini taker — гипотетически, не подключено (проверка тарифов — economics/fees.py
#: 2026-12-08; Alpaca — docs.alpaca.markets/docs/crypto-fees, обновлено 2026-11-24; Coinbase — страница 403)
PROFILES = {
    "gemini_taker": (0.0120, "Gemini базовый taker 1,20% — профиль демосчёта"),
    "gemini_maker": (0.0060, "Gemini базовый maker 0,60% — гипотетически"),
    "kraken_taker": (0.0080, "Kraken Pro базовый taker 0,80% — гипотетически; условия ограничивают автоматизацию"),
    "bitstamp_taker": (0.0040, "Bitstamp базовый taker 0,40% — гипотетически; Source Policy не подтверждена"),
    "alpaca_taker": (0.0025, "Alpaca crypto уровень 1 taker 0,25% — гипотетически"),
    "alpaca_maker": (0.0015, "Alpaca crypto уровень 1 maker 0,15% — гипотетически"),
    "binance_us_taker": (0.0002, "Binance.US taker 0,02% (BTC/ETH USD) — гипотетически; Source Policy: только личные исследования"),
}
FILTERS = ("F1", "F2", "F3", "F4", "F5", "F12")


def seg_of(ts: np.ndarray) -> np.ndarray:
    out = np.full(len(ts), "", dtype=object)
    for name, a, b in SEGMENTS:
        m = np.ones(len(ts), bool)
        if a is not None:
            m &= ts >= a
        if b is not None:
            m &= ts < b
        out[m] = name
    return out


def seg_end(name: str, data_end: int) -> int:
    return {n: (b if b is not None else data_end + 1) for n, a, b in SEGMENTS}[name]


# ------------------------------------------------------------------ признаки старших ТФ (только подтверждённое)
class HTF:
    """Свинги ±5 (подтверждены закрытием 5-й свечи после свинга), ATR, тренд EMA, режим 1D — на момент ts."""

    def __init__(self, rows: list, tf: str, w: int = 5, lookback: int = 200):
        from agents.ta_agent import indicators as I
        a = np.asarray(rows, dtype=float)
        self.t, self.o, self.h, self.l, self.c = a[:, 0].astype(np.int64), a[:, 1], a[:, 2], a[:, 3], a[:, 4]
        self.step, self.lookback = TF_MS[tf], lookback
        self.ct = self.t + self.step
        h, lo = pd.Series(self.h), pd.Series(self.l)
        ph = (h == h.rolling(2 * w + 1, center=True).max()).to_numpy()
        pl = (lo == lo.rolling(2 * w + 1, center=True).min()).to_numpy()
        n = len(self.t)
        self.ph_idx = np.flatnonzero(ph[: n - w])
        self.pl_idx = np.flatnonzero(pl[: n - w])
        self.ph_conf, self.pl_conf = self.ct[self.ph_idx + w], self.ct[self.pl_idx + w]
        self.ph_val, self.pl_val = self.h[self.ph_idx], self.l[self.pl_idx]
        c = pd.Series(self.c)
        self.atr = I.atr(h, lo, c).to_numpy()
        self.e20, self.e50 = I.ema(c, 20).to_numpy(), I.ema(c, 50).to_numpy()

    def last(self, ts: int) -> int:
        return int(np.searchsorted(self.ct, ts, "right")) - 1

    def pivots(self, ts: int, kind: str) -> np.ndarray:
        idx, conf, val = (self.ph_idx, self.ph_conf, self.ph_val) if kind == "h" else (self.pl_idx, self.pl_conf, self.pl_val)
        m = int(np.searchsorted(conf, ts, "right"))
        k = self.last(ts)
        lo = int(np.searchsorted(idx, k - self.lookback))
        return val[lo:m] if m > lo else val[:0]


def regime_series(d1: HTF) -> np.ndarray:
    """Режим по закрытой дневной свече: 1 рост, -1 падение, 0 боковик."""
    s10 = np.full(len(d1.c), np.nan)
    s10[10:] = d1.e50[10:] - d1.e50[:-10]
    up = (d1.c > d1.e50) & (s10 > 0)
    dn = (d1.c < d1.e50) & (s10 < 0)
    r = np.zeros(len(d1.c), int)
    r[up], r[dn] = 1, -1
    r[:60] = 99                                             # недостаточно истории
    return r


# ------------------------------------------------------------------ симуляция (та же логика, что strategies.simulate)
def sim(O, H, L, C, j0, n, long, stop, take, max_hold):
    if j0 >= n:
        return None
    entry = O[j0]
    if (long and (entry <= stop or entry >= take)) or (not long and (entry >= stop or entry <= take)):
        return ("no_entry", entry, math.nan, j0)
    end = min(n, j0 + max_hold)
    for j in range(j0, end):
        o, h, lo = O[j], H[j], L[j]
        k = j - j0
        if long:
            if k and o <= stop:
                return ("stop", entry, o, j)
            if lo <= stop:
                return ("stop", entry, stop, j)
            if k and o >= take:
                return ("target", entry, o, j)
            if h >= take:
                return ("target", entry, take, j)
        else:
            if k and o >= stop:
                return ("stop", entry, o, j)
            if h >= stop:
                return ("stop", entry, stop, j)
            if k and o <= take:
                return ("target", entry, o, j)
            if lo <= take:
                return ("target", entry, take, j)
    if end - j0 >= max_hold:
        return ("time", entry, C[j0 + max_hold - 1], j0 + max_hold - 1)
    return None


def r_mult(long, entry, stop, exit_px, cs):
    if long:
        risk = entry - stop
        return (exit_px * (1 - cs) - entry * (1 + cs)) / risk
    risk = stop - entry
    return (entry * (1 - cs) - exit_px * (1 + cs)) / risk


# ------------------------------------------------------------------ события одной серии
def events_for(coin: str, tf: str, rows: list, h1: HTF, h4: HTF, d1: HTF, reg: np.ndarray) -> tuple[pd.DataFrame, dict, pd.DataFrame]:
    from signal_desk.engine import frame
    df = frame(rows)
    t = S.table(df)
    n, step = len(t), TF_MS[tf]
    T = t["t"].to_numpy(np.int64)
    O, H, L, C, V = (t[k].to_numpy(float) for k in ("o", "h", "l", "c", "v"))
    Ol, Hl, Ll, Cl = O.tolist(), H.tolist(), L.tolist(), C.tolist()
    data_end = int(T[-1] + step)
    ts_all = T + step
    seg_all = seg_of(ts_all)
    # базовые частоты направления (все свечи выборки, метка внутри выборки)
    base = {}
    for h in HORIZONS:
        j = np.arange(0, n - h)
        ok = np.zeros(n, bool)
        lab_end = T[j + h] + step
        ends = np.array([seg_end(s, data_end) if s else 0 for s in seg_all[j]])
        ok[j] = lab_end < ends
        up = np.full(n, np.nan)
        up[j] = (C[j + h] > O[np.minimum(j + 1, n - 1)]).astype(float)
        ret = np.full(n, np.nan)
        ret[j] = C[j + h] / O[np.minimum(j + 1, n - 1)] - 1
        for s in ("DEV", "VAL", "HOLD"):
            m = ok & (seg_all == s) & ~np.isnan(up)
            m[: S.MIN_BARS] = False
            base[(coin, tf, s, h)] = {"n": int(m.sum()), "up": float(np.nanmean(up[m])) if m.any() else None,
                                      "ret_bps": float(np.nanmean(ret[m]) * 1e4) if m.any() else None,
                                      "absret_bps": float(np.nanmean(np.abs(ret[m])) * 1e4) if m.any() else None}
    # свечные паттерны и объём на свече решения
    o1, c1 = np.roll(O, 1), np.roll(C, 1)
    rng = H - L
    body = np.abs(C - O)
    up_w, lo_w = H - np.maximum(O, C), np.minimum(O, C) - L
    doji = body <= 0.1 * rng
    bull_eng = (c1 < o1) & (C > O) & (O <= c1) & (C >= o1)
    bear_eng = (c1 > o1) & (C < O) & (O >= c1) & (C <= o1)
    hammer = ~doji & (lo_w >= 2 * body) & (up_w <= body)
    star = ~doji & ~hammer & (up_w >= 2 * body) & (lo_w <= body)
    vavg = pd.Series(V).shift(1).rolling(20).mean().to_numpy()
    vol_ok = (vavg > 0) & (V >= 1.5 * vavg)
    atr_sig = t["atr"].to_numpy(float)
    recs, dirs = [], []
    for s, p in S.PREFIX.items():
        for d in ("long", "short"):
            lg = d == "long"
            fired = np.flatnonzero(t[f"{p}_{d}"].to_numpy(bool))
            fired = fired[fired < n - 1]
            stops = t[f"{p}_{d}_stop"].to_numpy(float)
            for i in fired:
                ts = int(T[i] + step)
                sg = seg_all[i]
                if not sg:
                    continue
                lv = S.levels_at(t, int(i), s, d)
                if lv is None:
                    continue
                e_ref, stop, take = lv
                a = float(atr_sig[i])
                risk_ok = S.assess(e_ref, stop, take, a, d, 0.0)["status"] != "BLOCKED BY RISK"
                send = seg_end(sg, data_end)
                # старшие ТФ на момент решения
                k1, k4, kd = h1.last(ts), h4.last(ts), d1.last(ts)
                if k1 < 60 or k4 < 60 or kd < 0:
                    continue
                rg = int(reg[kd])
                atr1 = float(h1.atr[k1])
                phs, pls = h1.pivots(ts, "h"), h1.pivots(ts, "l")
                if lg:
                    f1 = bool(np.any((pls <= e_ref) & (e_ref <= pls + atr1)))
                    f2 = len(phs) >= 2 and len(pls) >= 2 and phs[-1] > phs[-2] and pls[-1] > pls[-2]
                    f4 = bool(bull_eng[i] or hammer[i])
                    f5 = h4.e20[k4] > h4.e50[k4] and h4.c[k4] > h4.e50[k4]
                else:
                    f1 = bool(np.any((phs >= e_ref) & (e_ref >= phs - atr1)))
                    f2 = len(phs) >= 2 and len(pls) >= 2 and phs[-1] < phs[-2] and pls[-1] < pls[-2]
                    f4 = bool(bear_eng[i] or star[i])
                    f5 = h4.e20[k4] < h4.e50[k4] and h4.c[k4] < h4.e50[k4]
                f3 = bool(vol_ok[i])
                # направление на горизонтах (все обнаруженные условия)
                drow = {"coin": coin, "tf": tf, "strategy": s, "direction": d, "seg": sg, "risk_ok": risk_ok,
                        "regime": rg, "e_ref": e_ref, "stop": stop, "take": take, "atr": a}
                for h in HORIZONS:
                    if i + h < n and T[i + h] + step < send:
                        r = C[i + h] / O[i + 1] - 1
                        drow[f"hit{h}"] = float((r > 0) if lg else (r < 0))
                        drow[f"ret{h}"] = float(r if lg else -r) * 1e4
                    else:
                        drow[f"hit{h}"] = drow[f"ret{h}"] = np.nan
                dirs.append(drow)
                variants = [("base", stop, take, S.MAX_HOLD)]
                if tf == "15m" and s in ("trend_pullback", "breakout") and risk_ok:
                    R = (e_ref - stop) if lg else (stop - e_ref)
                    for name, hx, mh in (("h1", h1, 96), ("h4", h4, 192)):
                        piv = hx.pivots(ts, "h" if lg else "l")
                        cand = piv[(piv >= e_ref + 1.5 * R) & (piv <= e_ref + 6 * R)] if lg else \
                            piv[(piv <= e_ref - 1.5 * R) & (piv >= e_ref - 6 * R)]
                        if len(cand):
                            tgt = float(cand.min() if lg else cand.max())
                            variants.append((f"{name}_target", stop, tgt, mh))
                            variants.append((f"{name}_ctrl2R", stop, take, S.MAX_HOLD))   # та же выборка, 2R/48
                for vname, vs, vt, mh in variants:
                    res = sim(Ol, Hl, Ll, Cl, int(i) + 1, n, lg, vs, vt, mh)
                    if res is None:
                        continue
                    out, entry, exit_px, jx = res
                    if out != "no_entry" and T[jx] + step >= send:
                        continue                                     # метка за границей выборки — очищено
                    recs.append({"coin": coin, "tf": tf, "strategy": s, "direction": d, "variant": vname,
                                 "i": int(i), "exit_i": int(jx), "seg": sg, "outcome": out, "entry": entry,
                                 "e_ref": e_ref, "stop": vs, "take": vt, "atr": a, "exit": exit_px,
                                 "risk_ok": risk_ok, "regime": rg, "F1": f1, "F2": bool(f2), "F3": f3, "F4": f4,
                                 "F5": bool(f5), "F12": bool(f1 and f2)})
    return pd.DataFrame(recs), base, pd.DataFrame(dirs)


# ------------------------------------------------------------------ отбор позиций и метрики
def busy(df: pd.DataFrame) -> pd.DataFrame:
    """Одна позиция на (монета, ТФ, стратегия, сторона, вариант) внутри выборки."""
    keep = []
    for _, g in df.sort_values("i").groupby(["coin", "tf", "strategy", "direction", "variant", "seg"], sort=False):
        last = -1
        for idx, i, ex in zip(g.index, g["i"].to_numpy(), g["exit_i"].to_numpy()):
            if i <= last:
                continue
            keep.append(idx)
            last = ex
    return df.loc[keep]


def add_r(df: pd.DataFrame) -> pd.DataFrame:
    df = df[df["outcome"].isin(["target", "stop", "time"])].copy()
    lg = (df["direction"] == "long").to_numpy()
    e, s, x = df["entry"].to_numpy(), df["stop"].to_numpy(), df["exit"].to_numpy()
    risk = np.where(lg, e - s, s - e)
    df = df[risk > 0]
    lg, e, s, x = lg[risk > 0], e[risk > 0], s[risk > 0], x[risk > 0]
    risk = risk[risk > 0]
    df["r_gross"] = np.where(lg, x - e, e - x) / risk
    for k, (fee, _) in PROFILES.items():
        cs = fee + SLIP
        df[f"r_{k}"] = np.where(lg, x * (1 - cs) - e * (1 + cs), e * (1 - cs) - x * (1 + cs)) / risk
        # фильтр издержек по плановым уровням (как strategies.assess): R:R после издержек ≥ 1
        er, st, tk = df["e_ref"].to_numpy(), df["stop"].to_numpy(), df["take"].to_numpy()
        rsk, rew = np.where(lg, er - st, st - er), np.where(lg, tk - er, er - tk)
        rr_net = (rew - cs * (er + tk)) / (rsk + cs * (er + st))
        df[f"pass_{k}"] = rr_net >= S.MIN_RR_NET
    return df


def stats(g: pd.DataFrame) -> dict:
    n = len(g)
    if not n:
        return {"n": 0}
    rg = g["r_gross"].to_numpy()
    sd = rg.std(ddof=1) if n > 2 else 0
    tg = (g["outcome"] == "target").sum()
    stp = (g["outcome"] == "stop").sum()
    out = {"n": int(n), "hit": round(float(tg / (tg + stp)), 4) if tg + stp else None,
           "time_share": round(float((g["outcome"] == "time").mean()), 4),
           "avg_r": round(float(rg.mean()), 4), "t": round(float(rg.mean() / (sd / math.sqrt(n))), 2) if sd > 0 else None}
    for k in PROFILES:
        out[f"net_{k}"] = round(float(g[f"r_{k}"].mean()), 4)
    return out


def welch(a: np.ndarray, b: np.ndarray) -> float | None:
    if len(a) < 3 or len(b) < 3:
        return None
    va, vb = a.var(ddof=1) / len(a), b.var(ddof=1) / len(b)
    return round(float((a.mean() - b.mean()) / math.sqrt(va + vb)), 2) if va + vb > 0 else None


def load(path: str) -> dict:
    from market_data import source_policy
    from market_data.history import HistoryStore
    source_policy.check("binance", "research", "spot")
    hs = HistoryStore(path)
    out = {}
    for coin, sym in COINS.items():
        for tf in ("15m", "1h", "4h", "1d"):
            out[(coin, tf)] = [[c.open_time, c.open, c.high, c.low, c.close, c.volume] for c in hs.query("binance", "spot", sym, tf)]
    return out


def run(series: dict) -> dict:
    t0 = time.time()
    ev, dirs, base = [], [], {}
    for coin in COINS:
        h1, h4, d1 = HTF(series[(coin, "1h")], "1h"), HTF(series[(coin, "4h")], "4h"), HTF(series[(coin, "1d")], "1d")
        reg = regime_series(d1)
        for tf in SIG_TFS:
            e, b, dr = events_for(coin, tf, series[(coin, tf)], h1, h4, d1, reg)
            ev.append(e)
            dirs.append(dr)
            base.update(b)
            print(coin, tf, len(e), "событий", round(time.time() - t0, 1), "с", flush=True)
    ev = add_r(pd.concat(ev, ignore_index=True))
    return {"events": ev, "dirs": pd.concat(dirs, ignore_index=True), "base": base, "seconds": round(time.time() - t0, 1)}
