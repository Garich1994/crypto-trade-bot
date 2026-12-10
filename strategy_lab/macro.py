"""Пакет macro: стресс-фильтры поверх базовых портфелей 60/40 и EW4 (определения — `strategy_lab/macro_def.py`).

* разбор загрузок: Treasury Par Yield Curve (CSV, разбор `corp.collectors.treasury.parse_csv`) и ставки CP ФРС
  (DDP CSV, разбор `corp.collectors.h10.parse_csv`) — сеть здесь не используется;
* индикаторы «на момент решения»: рыночные ряды — последнее наблюдение с датой СТРОГО раньше даты решения (лаг
  ≥ 1 рабочий день), не старше 10 дней; SPY — собственные закрытия ≤ даты решения;
* панель: ETF (кэш xinst2) + синтетический актив TBILL (начисление по ставке «3 Mo» с датой < t);
* правила: цели в дату решения — базовые веса или «акции × 0.5, остаток в TBILL»;
* оценка: метрики (CAGR, Sharpe, Sortino, Calmar, MaxDD, оборот, издержки), парный блочный бутстреп месячных
  разностей «фильтр − база», окна кризисов, DSR.

Ордеров нет. Ничего здесь не является рекомендацией.
"""
from __future__ import annotations

import hashlib
import math
from pathlib import Path

import numpy as np

from strategy_lab import macro_def as D
from strategy_lab import portfolio as P

METHODOLOGY = "macro-1"
_SRC = Path(__file__).resolve().parent
TREASURY_COLS = {"3 MO": "UST_3M", "10 YR": "UST_10Y"}
CP_SERIES = {"RIFSPPNA2P2D30_N.B": "CP_A2P2_30", "RIFSPPNAAD30_N.B": "CP_AA_30"}


def code_hash() -> str:
    h = hashlib.sha256()
    for f in ("portfolio.py", "macro.py", "macro_def.py"):
        h.update((_SRC / f).read_bytes().replace(b"\r\n", b"\n"))
    return h.hexdigest()[:16]


def day_of(date: str) -> int:
    return int(np.datetime64(date, "D").astype(np.int64))


def iso(day: int) -> str:
    return str(np.datetime64(int(day), "D"))


# ============================================================================================== разбор
def _series(points: list[tuple[str, str, float]]) -> dict:
    """[(ряд, 'YYYY-MM-DD', значение)] → {ряд: {"days", "value"}}; дубль даты с другим значением — ошибка."""
    by: dict[str, dict[int, float]] = {}
    for sid, day, v in points:
        d = day_of(day)
        cur = by.setdefault(sid, {})
        if d in cur and abs(cur[d] - v) > 1e-9:
            raise ValueError(f"{sid} {day}: разные значения в файлах ({cur[d]} и {v})")
        cur[d] = float(v)
    out = {}
    for sid, m in by.items():
        ds = np.array(sorted(m), np.int64)
        out[sid] = {"days": ds, "value": np.array([m[d] for d in ds.tolist()], float)}
    return out


def parse_treasury(raws: list[bytes]) -> dict:
    from corp.collectors import treasury as T
    pts = []
    for raw in raws:
        pts += T.parse_csv(raw, TREASURY_COLS)
    return _series(pts)


def parse_cp(raw: bytes) -> dict:
    from corp.collectors import h10
    return _series(h10.parse_csv(raw, CP_SERIES)["points"])


def spread(a: dict, b: dict) -> dict:
    """a − b на общих датах."""
    common, ia, ib = np.intersect1d(a["days"], b["days"], return_indices=True)
    return {"days": common, "value": a["value"][ia] - b["value"][ib]}


def macro_inputs(treasury: dict, cp: dict) -> dict:
    return {"curve": spread(treasury["UST_10Y"], treasury["UST_3M"]), "credit": spread(cp["CP_A2P2_30"], cp["CP_AA_30"]),
            "y3m": treasury["UST_3M"]}


def truncate(series: dict, before_day: int) -> dict:
    """Только наблюдения с датой < before_day (проверка отсутствия заглядывания вперёд)."""
    k = int(np.searchsorted(series["days"], before_day, side="left"))
    return {"days": series["days"][:k], "value": series["value"][:k]}


# ============================================================================================== индикаторы
def asof_index(series: dict, t_day: int, *, max_age: int = D.PIT["max_age_days"]) -> int | None:
    """Индекс последнего наблюдения с датой СТРОГО раньше t_day и не старше max_age дней; иначе None."""
    i = int(np.searchsorted(series["days"], t_day, side="left")) - 1
    if i < 0 or t_day - int(series["days"][i]) > max_age:
        return None
    return i


def curve_state(series: dict, t_day: int) -> dict:
    i = asof_index(series, t_day)
    if i is None:
        return {"available": False, "stressed": False}
    v = float(series["value"][i])
    return {"available": True, "stressed": bool(v < 0), "value": v, "obs_day": iso(series["days"][i])}


def credit_state(series: dict, t_day: int) -> dict:
    i = asof_index(series, t_day)
    if i is None or i + 1 < D.FILTERS["credit"]["min_obs"]:
        return {"available": False, "stressed": False}
    v = series["value"]
    x = float(v[i - D.CREDIT_SMOOTH + 1: i + 1].mean())
    m = float(np.median(v[i - D.MEDIAN_WINDOW + 1: i + 1]))
    thr = D.STRESS_MULT * max(m, D.CREDIT_FLOOR)
    return {"available": True, "stressed": bool(x > thr), "value": x, "median": m, "threshold": thr,
            "obs_day": iso(series["days"][i])}


def realized_vol(closes: np.ndarray) -> np.ndarray:
    """RV21 на каждой дате, где есть 21 предыдущая лог-доходность (годовая, ddof=1)."""
    lr = np.diff(np.log(np.asarray(closes, float)))
    w = D.RV_WINDOW
    if len(lr) < w:
        return np.array([])
    win = np.lib.stride_tricks.sliding_window_view(lr, w)
    return win.std(axis=1, ddof=1) * math.sqrt(252)


def vol_state(panel: P.Panel, t: int, asset: str = "SPY") -> dict:
    j = panel.assets.index(asset)
    c = panel.close[: t + 1, j]
    c = c[np.isfinite(c)]
    if len(c) < D.FILTERS["vol"]["min_obs"]:
        return {"available": False, "stressed": False}
    rv = realized_vol(c[-(D.MEDIAN_WINDOW + D.RV_WINDOW):])        # ровно 252 значения RV21
    m = float(np.median(rv))
    return {"available": True, "stressed": bool(rv[-1] > D.STRESS_MULT * m), "value": float(rv[-1]), "median": m,
            "threshold": D.STRESS_MULT * m}


def state(kind: str, panel: P.Panel, t: int, mi: dict) -> dict:
    t_day = int(panel.days[t])
    if kind == "curve":
        return curve_state(mi["curve"], t_day)
    if kind == "credit":
        return credit_state(mi["credit"], t_day)
    if kind == "vol":
        return vol_state(panel, t)
    raise ValueError(f"неизвестный фильтр {kind}")


# ============================================================================================== панель
def tbill_series(days: np.ndarray, y3m: dict) -> tuple[np.ndarray, np.ndarray, int]:
    """Синтетический индекс векселей на датах days: r_t = y/100 × Δдней/365, y — «3 Mo» с датой < t.
    Возвращает (индекс, дневные доходности, число дат без ставки — доходность 0)."""
    days = np.asarray(days, np.int64)
    r = np.zeros(len(days))
    missing = 0
    for k in range(1, len(days)):
        i = asof_index(y3m, int(days[k]))
        if i is None:
            missing += 1
            continue
        r[k] = float(y3m["value"][i]) / 100.0 * float(days[k] - days[k - 1]) / 365.0
    return np.cumprod(1.0 + r), r, missing


def build(etf: dict, mi: dict, *, start: str = "2003-06-01", end: str = D.EVAL_END) -> tuple[P.Panel, dict]:
    """Панель SPY, EFA, IEF, GLD, TBILL (даты — объединение собственных баров ETF), издержки base/stress."""
    series = {a: (etf[a]["days"], etf[a]["close"]) for a in D.ETF}
    pan0 = P.build_panel(series, start_day=day_of(start), end_day=day_of(end))
    idx, tr, missing = tbill_series(pan0.days, mi["y3m"])
    close = np.column_stack([pan0.close, idx])
    assets = list(D.ETF) + [D.CASH]
    t, n = close.shape
    one = np.array([D.COSTS["etf_one_way"]] * len(D.ETF) + [D.COSTS["tbill_one_way"]])
    cost = {"base": np.tile(one, (t, 1)), "stress": np.tile(one * D.COSTS["stress_mult"], (t, 1))}
    pan = P.Panel(pan0.days, assets, close, cost=cost,
                  groups={a: ("equity" if a in D.EQUITY else "cash" if a == D.CASH else "defensive") for a in assets})
    return pan, {"tbill_daily": tr, "tbill_missing_days": missing}


def eval_start(panel: P.Panel) -> int:
    return int(np.searchsorted(panel.days, day_of(D.EVAL_START), side="left"))


# ============================================================================================== правила
def base_weights(panel: P.Panel, base: str) -> np.ndarray:
    w = np.zeros(panel.N)
    for a, x in D.BASELINES[base].items():
        w[panel.assets.index(a)] = x
    return w


def stressed_weights(panel: P.Panel, base: str) -> np.ndarray:
    w = base_weights(panel, base)
    eq = [panel.assets.index(a) for a in D.EQUITY]
    released = float(w[eq].sum()) * (1.0 - D.EQUITY_MULT_STRESSED)
    w[eq] *= D.EQUITY_MULT_STRESSED
    w[panel.assets.index(D.CASH)] += released
    return w


def target_fn(base: str, kind: str | None, mi: dict, log: list | None = None):
    """Цели в дату решения t: только строки панели ≤ t и макроряды с датой < даты t."""
    def fn(panel: P.Panel, t: int) -> np.ndarray:
        if kind is None:
            return base_weights(panel, base)
        st = state(kind, panel, t, mi)
        if log is not None:
            log.append({"t": int(t), "day": iso(panel.days[t]), **st})
        return stressed_weights(panel, base) if st["stressed"] else base_weights(panel, base)
    return fn


def macro_lookahead_check(panel: P.Panel, mi: dict, kind: str, ts) -> dict:
    """Состояние на дату t по рядам, обрезанным до дат < t, совпадает с состоянием по полным рядам."""
    bad = []
    for t in ts:
        t_day = int(panel.days[t])
        cut = {k: truncate(v, t_day) for k, v in mi.items()}
        a, b = state(kind, panel, int(t), mi), state(kind, panel.slice(0, int(t) + 1), int(t), cut)
        if a.get("stressed") != b.get("stressed") or a.get("available") != b.get("available") or \
                not np.isclose(a.get("value", 0.0), b.get("value", 0.0), equal_nan=True):
            bad.append(iso(t_day))
    return {"ok": not bad, "checked": len(ts), "mismatches": len(bad), "examples": bad[:5]}


# ============================================================================================== метрики
def month_end(key: int) -> str:
    m = np.datetime64(int(key), "M")
    return str((m + np.timedelta64(1, "M")).astype("datetime64[D]") - np.timedelta64(1, "D"))


def cagr(m: np.ndarray, axis: int = -1) -> np.ndarray:
    m = np.asarray(m, float)
    n = m.shape[axis]
    return np.expm1(np.log1p(m).sum(axis=axis) * 12.0 / n)


def sharpe(m: np.ndarray, axis: int = -1) -> np.ndarray:
    m = np.asarray(m, float)
    sd = m.std(axis=axis, ddof=1)
    with np.errstate(divide="ignore", invalid="ignore"):
        return np.where(sd > 0, m.mean(axis=axis) / np.where(sd > 0, sd, 1.0) * math.sqrt(12), np.nan)


def max_dd(m: np.ndarray, axis: int = -1) -> np.ndarray:
    eq = np.cumprod(1.0 + np.asarray(m, float), axis=axis)
    peak = np.maximum(np.maximum.accumulate(eq, axis=axis), 1.0)
    return (eq / peak - 1.0).min(axis=axis)


def summarize(days: np.ndarray, sim: P.SimResult, i: int, tb_daily: np.ndarray) -> dict:
    """Метрики одного ряда (после издержек) + месячные ряды."""
    row = sim.row(i)
    met = P.metrics(days, row["net"], gross=row["gross"], cost=row["cost"], turnover=row["turnover"],
                    gross_exp=row["gross_exp"], net_exp=row["net_exp"])
    mk, m = P.monthly(days, row["net"])
    _, tb = P.monthly(days, tb_daily)
    ex = m - tb
    met["sharpe_excess"] = _r(float(sharpe(ex)))
    met["calmar"] = _r(met["ann_return"] / abs(met["max_dd"])) if met["max_dd"] < 0 else None
    met["ann_return_excess"] = _r(float(cagr(m) - cagr(tb)))
    return {"metrics": met, "months": mk, "monthly": m, "tbill_monthly": tb}


def _r(v, nd: int = 4):
    return None if v is None or not np.isfinite(v) else round(float(v), nd)


def paired_bootstrap(mf, mb, tb, *, reps: int = D.BOOT["reps"], seed: int = D.BOOT["seed"],
                     level: float = D.BOOT["level"], block: float | None = None) -> dict:
    """Парный стационарный блочный бутстреп месячных рядов: одни и те же индексы месяцев для фильтра, базы и
    векселей. Разности «фильтр − база»: CAGR, Sharpe (rf=0), Sharpe excess, волатильность, MaxDD (месячный)."""
    from strategy_lab import validation as V
    mf, mb, tb = (np.asarray(a, float) for a in (mf, mb, tb))
    d = mf - mb
    n = len(d)
    if block is None:
        block = V.optimal_block_length(d)["stationary"]
    idx = V.block_indices(n, reps, block=block, method="stationary", seed=seed)
    F, B, T = mf[idx], mb[idx], tb[idx]
    stats = {
        "cagr": lambda x, t: cagr(x),
        "sharpe": lambda x, t: sharpe(x),
        "sharpe_excess": lambda x, t: sharpe(x - t),
        "vol": lambda x, t: np.asarray(x).std(axis=-1, ddof=1) * math.sqrt(12),
        "max_dd": lambda x, t: max_dd(x),
        "mean_month": lambda x, t: np.asarray(x).mean(axis=-1),
    }
    a = (1 - level) / 2
    out = {"block": round(float(block), 3), "reps": reps, "seed": seed, "level": level, "months": n}
    for k, f in stats.items():
        point = float(f(mf, tb) - f(mb, tb))
        sims = f(F, T) - f(B, T)
        sims = sims[np.isfinite(sims)]
        out[k] = {"diff": _r(point, 5), "ci": [_r(np.quantile(sims, a), 5), _r(np.quantile(sims, 1 - a), 5)],
                  "p_le_0": _r(float(np.mean(sims <= 0)), 4)}
    return out


def window_return(months: np.ndarray, m: np.ndarray, d0: str, d1: str) -> float | None:
    k0 = int(np.datetime64(d0, "M").astype(np.int64))
    k1 = int(np.datetime64(d1, "M").astype(np.int64))
    sel = (months >= k0) & (months <= k1)
    return _r(float(np.prod(1.0 + m[sel]) - 1.0), 5) if sel.any() else None


def window_mdd(months: np.ndarray, m: np.ndarray, d0: str, d1: str) -> float | None:
    k0 = int(np.datetime64(d0, "M").astype(np.int64))
    k1 = int(np.datetime64(d1, "M").astype(np.int64))
    sel = (months >= k0) & (months <= k1)
    return _r(float(max_dd(m[sel])), 5) if sel.any() else None


def state_stats(log: list, months_eval: int) -> dict:
    st = [bool(x["stressed"]) for x in log]
    av = [bool(x["available"]) for x in log]
    sw = int(sum(1 for a, b in zip(st[:-1], st[1:]) if a != b))
    return {"decisions": len(log), "stressed": int(sum(st)), "share_stressed": _r(sum(st) / max(len(st), 1)),
            "unavailable": int(len(av) - sum(av)), "switches": sw, "months_eval": months_eval,
            "stressed_months": [x["day"][:7] for x in log if x["stressed"]]}


def decide(boot_base: dict, d_stress_sharpe_ex: float | None, dsr_diff: float | None) -> dict:
    """Правило решения из macro_def.DECISION."""
    ci = boot_base["sharpe_excess"]["ci"]
    c1 = bool(ci[0] is not None and ci[0] > 0)
    c2 = bool(d_stress_sharpe_ex is not None and d_stress_sharpe_ex > 0)
    c3 = bool(dsr_diff is not None and dsr_diff >= 0.95)
    if c1 and c2 and c3:
        code, label = "helps", "помогает (на виденной истории)"
    elif ci[1] is not None and ci[1] < 0:
        code, label = "hurts", "вредит"
    elif c1 and c2:
        code, label = "not_proven_vs_trials", "не доказано против числа испытаний лаборатории"
    else:
        code, label = "not_proven", "не доказано"
    return {"code": code, "label": label, "criteria": {"ci_dsharpe_ex_gt_0": c1, "stress_dsharpe_ex_gt_0": c2,
                                                        "dsr_diff_ge_0_95": c3}}
