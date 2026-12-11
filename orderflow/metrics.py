"""Метрики Order Flow (формулы, единицы, ограничения — docs/ORDER_FLOW.md §4).

Вход: сделки (`trades`: t [с, биржевое время], price, qty [базовый актив], aggressor buy/sell) и посекундные срезы
стакана (`book`: t_s, bid/ask, количества, глубина в полосах, крупнейшие уровни, bookTicker bt_*).
Выход: таблица по интервалам INTERVALS. Все скользящие пороги — только по ПРОШЛЫМ интервалам (shift(1)),
поэтому значение интервала i не зависит от данных после него (проверяется тестом усечения).

Факты (наблюдаемые): объёмы, дельта, VWAP, спред, глубина, изменения стакана.
Эвристики (не доказательства): крупная сделка ≠ «кит», «стена» может быть снята без исполнения,
поглощение/снятие ликвидности/режим — правила-описания, а не установленные намерения участников.
Это данные одной площадки (Gemini), а не всего рынка.
"""
from __future__ import annotations

import numpy as np
import pandas as pd

INTERVALS = {"1s": 1, "1m": 60, "5m": 300, "15m": 900, "1h": 3600}
LARGE_Q, LARGE_WINDOW, LARGE_MIN_USD = 0.99, 2000, 10_000.0
WALL_K, WALL_MIN_S = 10.0, 60
ABSORB_Z, ABSORB_RET_Z, Z_WINDOW = 2.0, 0.5, 120
SWEEP_N = 20
REGIME_N, REGIME_VOL_WINDOW = 24, 30 * 24
MIN_BOOK_COVERAGE = 0.5


def trades_frame(rows) -> pd.DataFrame:
    """rows: (t_s float, price, qty, aggressor). Знак: +1 покупатель-агрессор, −1 продавец-агрессор."""
    df = pd.DataFrame(list(rows), columns=["t", "price", "qty", "aggressor"])
    if df.empty:
        return df.assign(sign=pd.Series(dtype=float), notional=pd.Series(dtype=float), large=pd.Series(dtype=bool))
    df = df.sort_values("t", kind="mergesort").reset_index(drop=True)
    df["sign"] = np.where(df["aggressor"] == "buy", 1.0, -1.0)
    df["notional"] = df["price"] * df["qty"]
    # крупная сделка: ≥ max(LARGE_MIN_USD, квантиль 0.99 ПРЕДЫДУЩИХ LARGE_WINDOW сделок)
    thr = df["notional"].shift(1).rolling(LARGE_WINDOW, min_periods=200).quantile(LARGE_Q)
    df["large"] = df["notional"] >= np.maximum(thr.fillna(np.inf), LARGE_MIN_USD)
    return df


def trade_bars(tr: pd.DataFrame, sec: int, t0: int, t1: int) -> pd.DataFrame:
    """Интервалы [t0, t1) шага sec. Пустые интервалы: n=0, объёмы 0, цены и VWAP — NaN (без заполнения)."""
    idx = pd.Index(np.arange(t0 - t0 % sec, t1, sec), name="t")
    if tr.empty:
        out = pd.DataFrame(index=idx)
        for c in ("n", "volume", "buy_vol", "sell_vol", "delta", "notional", "large_n", "large_buy_vol",
                  "large_sell_vol"):
            out[c] = 0.0
        for c in ("open", "high", "low", "close", "vwap", "bs_ratio"):
            out[c] = np.nan
        out["cvd"] = 0.0
        return out
    b = (tr["t"] // sec * sec).astype(np.int64)
    g = tr.assign(b=b, buy=np.where(tr["sign"] > 0, tr["qty"], 0.0), sell=np.where(tr["sign"] < 0, tr["qty"], 0.0),
                  pq=tr["price"] * tr["qty"], lb=np.where(tr["large"] & (tr["sign"] > 0), tr["qty"], 0.0),
                  ls=np.where(tr["large"] & (tr["sign"] < 0), tr["qty"], 0.0)).groupby("b")
    out = pd.DataFrame({"n": g.size(), "volume": g["qty"].sum(), "buy_vol": g["buy"].sum(), "sell_vol": g["sell"].sum(),
                        "notional": g["notional"].sum(), "pq": g["pq"].sum(), "large_n": g["large"].sum(),
                        "large_buy_vol": g["lb"].sum(), "large_sell_vol": g["ls"].sum(),
                        "open": g["price"].first(), "high": g["price"].max(), "low": g["price"].min(),
                        "close": g["price"].last()}).reindex(idx)
    for c in ("n", "volume", "buy_vol", "sell_vol", "notional", "pq", "large_n", "large_buy_vol", "large_sell_vol"):
        out[c] = out[c].fillna(0.0)
    out["delta"] = out["buy_vol"] - out["sell_vol"]
    out["cvd"] = out["delta"].cumsum()
    out["vwap"] = np.where(out["volume"] > 0, out["pq"] / out["volume"].where(out["volume"] > 0), np.nan)
    out["bs_ratio"] = np.where(out["sell_vol"] > 0, out["buy_vol"] / out["sell_vol"].where(out["sell_vol"] > 0),
                               np.nan)
    return out.drop(columns="pq")


def book_frame(rows: list[dict]) -> pd.DataFrame:
    df = pd.DataFrame(rows)
    if df.empty:
        return df
    df = df.sort_values("t_s").drop_duplicates("t_s").set_index("t_s")
    ok = df["synced"].astype(bool) & df["bid"].notna() & df["ask"].notna()
    df["ok"] = ok
    bid, ask, bq, aq = df["bid"], df["ask"], df["bid_qty"], df["ask_qty"]
    df["mid"] = (bid + ask) / 2
    df["spread_bps"] = (ask - bid) / df["mid"] * 1e4
    df["microprice"] = (ask * bq + bid * aq) / (bq + aq)
    df["obi_l1"] = (bq - aq) / (bq + aq)
    for k in (10, 50, 100):
        b, a = df[f"bid_d{k}"], df[f"ask_d{k}"]
        df[f"obi_d{k}"] = (b - a) / (b + a)
    # OFI (Cont–Kukanov–Stoikov) по последовательным посекундным лучшим ценам (bookTicker, иначе L2)
    pb = df["bt_bid"].fillna(bid)
    pa = df["bt_ask"].fillna(ask)
    qb = df["bt_bid_qty"].fillna(bq)
    qa = df["bt_ask_qty"].fillna(aq)
    pb0, pa0, qb0, qa0 = pb.shift(1), pa.shift(1), qb.shift(1), qa.shift(1)
    e = ((pb >= pb0) * qb - (pb <= pb0) * qb0 - (pa <= pa0) * qa + (pa >= pa0) * qa0)
    contiguous = (pd.Series(df.index, index=df.index).diff() == 1) & ok & ok.shift(1, fill_value=False)
    df["ofi"] = e.where(contiguous)
    # «стена»: крупнейший уровень в ±1 % ≥ WALL_K × средний уровень в полосе, держится ≥ WALL_MIN_S секунд подряд
    for side in ("bid", "ask"):
        avg = df[f"{side}_d100"] / df[f"n_{side}_band"].where(df[f"n_{side}_band"] > 0)
        cand = (df[f"wall_{side}_q"] >= WALL_K * avg) & ok
        same = cand & (df[f"wall_{side}_p"] == df[f"wall_{side}_p"].shift(1))
        run = same.groupby((~same).cumsum()).cumsum()
        df[f"wall_{side}"] = cand & (run >= WALL_MIN_S - 1)
    return df


def book_bars(bk: pd.DataFrame, sec: int, t0: int, t1: int) -> pd.DataFrame:
    idx = pd.Index(np.arange(t0 - t0 % sec, t1, sec), name="t")
    cols = ["coverage", "spread_bps", "mid", "microprice", "obi_l1", "obi_d10", "obi_d50", "obi_d100",
            "depth_bid_d50", "depth_ask_d50", "ofi", "wall_bid_s", "wall_ask_s"]
    if bk.empty:
        return pd.DataFrame(np.nan, index=idx, columns=cols)
    d = bk[bk["ok"]].copy()
    d["b"] = (d.index // sec * sec)
    g = d.groupby("b")
    out = pd.DataFrame({"n_ok": g.size(), "spread_bps": g["spread_bps"].mean(), "mid": g["mid"].last(),
                        "microprice": g["microprice"].last(), "obi_l1": g["obi_l1"].mean(),
                        "obi_d10": g["obi_d10"].mean(), "obi_d50": g["obi_d50"].mean(),
                        "obi_d100": g["obi_d100"].mean(), "depth_bid_d50": g["bid_d50"].mean(),
                        "depth_ask_d50": g["ask_d50"].mean(), "ofi": g["ofi"].sum(min_count=1),
                        "wall_bid_s": g["wall_bid"].sum(), "wall_ask_s": g["wall_ask"].sum()}).reindex(idx)
    out["coverage"] = out["n_ok"].fillna(0) / sec
    low = out["coverage"] < MIN_BOOK_COVERAGE
    out.loc[low, [c for c in cols if c != "coverage"]] = np.nan
    return out[cols]


def _past_z(x: pd.Series, w: int) -> pd.Series:
    """z-оценка по ПРОШЛЫМ w интервалам (без текущего)."""
    m = x.shift(1).rolling(w, min_periods=max(10, w // 4)).mean()
    s = x.shift(1).rolling(w, min_periods=max(10, w // 4)).std()
    return (x - m) / s.where(s > 0)


def features(tr: pd.DataFrame, bk: pd.DataFrame, interval: str, t0: int, t1: int) -> pd.DataFrame:
    sec = INTERVALS[interval]
    f = trade_bars(tr, sec, t0, t1).join(book_bars(bk, sec, t0, t1))
    px = f["close"].where(f["close"].notna(), f["mid"])
    ret = np.log(px / px.ffill().shift(1))
    f["ret"] = ret
    zd, zr = _past_z(f["delta"], Z_WINDOW), _past_z(ret, Z_WINDOW)
    f["absorb_sell"] = (zd <= -ABSORB_Z) & (zr > -ABSORB_RET_Z)     # агрессивные продажи без падения цены
    f["absorb_buy"] = (zd >= ABSORB_Z) & (zr < ABSORB_RET_Z)        # агрессивные покупки без роста цены
    hi = f["high"].shift(1).rolling(SWEEP_N, min_periods=SWEEP_N).max()
    lo = f["low"].shift(1).rolling(SWEEP_N, min_periods=SWEEP_N).min()
    f["sweep_high"] = (f["high"] > hi) & (f["close"] < hi)          # прокол максимума и возврат
    f["sweep_low"] = (f["low"] < lo) & (f["close"] > lo)            # прокол минимума и возврат
    if interval == "1h":
        f["regime"] = regime(px)
    return f


def regime(px: pd.Series) -> pd.Series:
    """Эвристика режима на часовых барах: эффективность движения ER и процентиль реализованной волатильности
    (процентиль — относительно ПРОШЛЫХ значений). trend_up / trend_down / range / volatile / mixed / unknown."""
    p = px.ffill()
    chg = (p - p.shift(REGIME_N)).abs()
    path = p.diff().abs().rolling(REGIME_N, min_periods=REGIME_N).sum()
    er = chg / path.where(path > 0)
    rv = np.log(p).diff().rolling(REGIME_N, min_periods=REGIME_N).std()
    pct = rv.rolling(REGIME_VOL_WINDOW, min_periods=REGIME_N * 7).apply(
        lambda a: (a[:-1] < a[-1]).mean() if len(a) > 1 else np.nan, raw=True)
    up = p > p.shift(REGIME_N)
    out = pd.Series("mixed", index=px.index, dtype=object)
    out[er < 0.2] = "range"
    out[(er >= 0.4) & up] = "trend_up"
    out[(er >= 0.4) & ~up] = "trend_down"
    out[pct >= 0.8] = "volatile"
    out[er.isna()] = "unknown"
    return out
