"""Исследовательская инфраструктура Order Flow (docs/ORDER_FLOW.md §5). Ничего не торгует и не подключается
к исполнителю. Гипотезы — PLANNED; параметры по накопленным данным не подбираются.

- `dataset`     — детерминированная выборка из хранилища + sha256 содержимого (воспроизводимость);
- `chrono_split` — хронологическое разделение обучение/проверка с эмбарго между ними;
- `long_returns` — метка: доходность long от ASK через 1 с после конца интервала до BID через h интервалов,
                   минус комиссия taker с обеих сторон (вход по цене, доступной ПОСЛЕ сигнала);
- `event_study`  — сравнение событий с плацебо (случайные интервалы той же выборки, фиксированный seed);
- `causality_check` — признаки на усечённых данных совпадают с признаками полной выборки (нет look-ahead).
"""
from __future__ import annotations

import hashlib
import sqlite3
from pathlib import Path

import numpy as np
import pandas as pd

from orderflow import metrics as M
from orderflow.archive import load_book

TAKER_FEE = 0.0025          # Alpaca tier 1 taker; база для проверки «после издержек»


def load_trades(con: sqlite3.Connection, symbol: str, t0: int, t1: int) -> pd.DataFrame:
    q = ("select coalesce(e_ns, rcv_ns) / 1e9 as t, price, qty, aggressor from trades "
         "where symbol=? and coalesce(e_ns, rcv_ns) >= ? and coalesce(e_ns, rcv_ns) < ? order by t, tid")
    return M.trades_frame(con.execute(q, (symbol, t0 * 10**9, t1 * 10**9)).fetchall())


def dataset(root: Path, symbol: str, interval: str, t0: int, t1: int) -> tuple[pd.DataFrame, str]:
    con = sqlite3.connect(f"file:{(root / 'flow.db').as_posix()}?mode=ro", uri=True)
    try:
        tr = load_trades(con, symbol, t0, t1)
        bk = M.book_frame(load_book(con, root, symbol, t0, t1))
    finally:
        con.close()
    f = M.features(tr, bk, interval, t0, t1)
    sha = hashlib.sha256(f.to_csv(float_format="%.10g").encode()).hexdigest()
    return f, sha


def chrono_split(df: pd.DataFrame, train_frac: float = 0.6, embargo: int = 60) -> tuple[pd.DataFrame, pd.DataFrame]:
    k = int(len(df) * train_frac)
    return df.iloc[:k], df.iloc[k + embargo:]


def long_returns(bk: pd.DataFrame, f: pd.DataFrame, sec: int, horizons=(1, 5, 15), fee: float = TAKER_FEE):
    """Для интервала, закрывшегося в t+sec: вход по ASK на секунде t+sec+1, выход по BID на t+sec+1+h·sec."""
    ok = bk[bk["ok"]] if not bk.empty else bk
    ask = ok["bt_ask"].fillna(ok["ask"]) if not ok.empty else pd.Series(dtype=float)
    bid = ok["bt_bid"].fillna(ok["bid"]) if not ok.empty else pd.Series(dtype=float)
    out = pd.DataFrame(index=f.index)
    t_in = f.index + sec + 1
    a_in = ask.reindex(t_in).to_numpy()
    for h in horizons:
        b_out = bid.reindex(t_in + h * sec).to_numpy()
        out[f"r{h}"] = (b_out * (1 - fee)) / (a_in * (1 + fee)) - 1
    return out


def event_study(ret: pd.Series, mask: pd.Series, *, n_placebo: int = 500, seed: int = 7) -> dict:
    r = ret[mask.fillna(False) & ret.notna()]
    pool = ret[ret.notna()].to_numpy()
    if len(r) == 0 or len(pool) <= len(r):
        return {"n": int(len(r)), "status": "insufficient"}
    rng = np.random.default_rng(seed)
    plac = np.array([rng.choice(pool, len(r), replace=False).mean() for _ in range(n_placebo)])
    m = float(r.mean())
    return {"n": int(len(r)), "mean": m, "median": float(r.median()), "hit": float((r > 0).mean()),
            "t": float(m / (r.std(ddof=1) / np.sqrt(len(r)))) if len(r) > 1 and r.std(ddof=1) > 0 else None,
            "placebo_pctl": float((plac < m).mean() * 100), "status": "descriptive"}


def causality_check(tr: pd.DataFrame, bk: pd.DataFrame, interval: str, t0: int, t1: int, cuts=5, seed=3) -> bool:
    full = M.features(tr, bk, interval, t0, t1)
    rng = np.random.default_rng(seed)
    sec = M.INTERVALS[interval]
    for c in sorted(rng.integers(t0 + 10 * sec, t1, cuts)):
        c = int(c - c % sec)
        part = M.features(tr[tr["t"] < c], bk[bk.index < c] if not bk.empty else bk, interval, t0, c)
        a = full.loc[full.index < c].select_dtypes(exclude="object")
        b = part.select_dtypes(exclude="object")
        if not np.allclose(a.to_numpy(dtype=float), b.to_numpy(dtype=float), equal_nan=True):
            return False
    return True


#: Гипотезы для будущих проверок (PLANNED; ни одна не проверена и не является стратегией).
HYPOTHESES = {
    "cvd_divergence": "новый максимум цены при CVD ниже предыдущего максимума (и наоборот) → откат",
    "obi_precedes_move": "устойчивый obi_d10/obi_d50 перед изменением mid в ту же сторону",
    "absorption": "absorb_sell/absorb_buy → движение против агрессоров",
    "large_trade_reaction": "реакция mid после интервалов с large_buy_vol/large_sell_vol",
    "vwap_reversion": "отклонение mid от VWAP сессии > k·σ → возврат",
    "sweep_reversal": "sweep_low/sweep_high → разворот",
    "breakout_flow_confirm": "пробой уровня с delta и ofi в сторону пробоя против пробоя без подтверждения",
    "flow_plus_ta": "фильтр существующих технических паттернов признаками потока",
}
