"""Factor lab: фактор (а не только целая стратегия) как единица исследования с предрегистрацией (Agent 6).

Порядок работы (подробно — docs/FACTOR_LAB.md):

1. Предрегистрация (`register`): JSON с гипотезой, экономическим обоснованием, источником данных, правилом «точки во
   времени», горизонтами, вселенной, бюджетом испытаний пакета и критериями успеха записывается в каталог гипотез
   реестра (`hypothesis_catalog`, журнал `catalog_log` неизменяем) ДО оценки. Изменённый файл — другой sha256 и
   другая предрегистрация; бюджет при этом считается по имени пакета (перерегистрация не обнуляет счётчик).
2. Оценка (`run_package`): отказ, если предрегистрации нет, если она моложе запуска не была (время журнала) или если
   новых испытаний больше, чем осталось в бюджете. Каждое испытание (фактор × горизонт) записывается в учёт испытаний
   реестра `Registry.record_trials` ДО расчёта (повтор того же расчёта на тех же файлах нового испытания не создаёт);
   итог каждого — и отрицательный — записывается в каталог (статус `promising`/`rejected`/`blocked_data`, причина
   — в неизменяемом журнале каталога).
3. Метрики (`evaluate_factor`, чистая функция): Rank IC по датам (Спирмен), среднее, ICIR, t Ньюи–Уэста с лагом
   max(2(h−1), авто) ≥ h−1 для перекрывающихся доходностей, t по неперекрывающимся датам, эффективный размер выборки
   (перекрытие и межсекционная корреляция), квантили и разница крайних, топ-квантиль против равновзвешенной вселенной
   gross и net оборота, устойчивость по подпериодам и режимам рынка, прирост к существующим факторам (IC остатка
   межсекционной регрессии рангов), DSR при полном числе испытаний реестра. Слишком мало активов — IC не считается,
   и это прямо пишется в отчёт.

Только чтение данных, ордеров нет, сеть не нужна. Ни одно число не является вероятностью прибыли в будущем.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
import sqlite3
import time
import warnings
from pathlib import Path

import numpy as np
import pandas as pd

from strategy_lab import overfit as O
from strategy_lab import validation as V
from strategy_lab.research_io import FormatError, read_panel, sha256_file

PROSPECTIVE_START = "2026-12-10T00:00:00Z"
MIN_ASSETS = 10                 # меньше активов в дату — IC этой даты не считается
HARD_MIN_ASSETS = 5             # ниже нельзя даже в предрегистрации
MIN_DATES = 24                  # меньше дат с IC — оценки нет
QUANTILES = 5
COST_BPS = 10.0                 # издержки на единицу оборота (каждая сторона), б.п.
SUBPERIODS = 4
VOL_WINDOW = 63
LEDGER_KIND = "factor_eval"
NOTE_PREFIX = "factor_lab"
N_BOOT = 2000

REQUIRED = ("package", "hypothesis", "economic_rationale", "data_source", "point_in_time_rule", "horizons",
            "universe", "factors", "trial_budget", "success_criteria")
TEXT_MIN = {"hypothesis": 20, "economic_rationale": 20, "point_in_time_rule": 10, "data_source": 5, "universe": 3}
OPTIONS = {"min_assets": MIN_ASSETS, "quantiles": QUANTILES, "cost_bps": COST_BPS, "lag": 0, "ffill_limit": 0,
           "subperiods": SUBPERIODS, "baseline_factors": [], "periods_per_year": None, "returns_file": "returns.csv", "returns_kind": "period",
           "retest_reason": None, "notes": None, "created_by": None}
CRITERIA = {
    "min_mean_ic": "средний Rank IC (в заявленную сторону) ≥",
    "min_nw_t": "t Ньюи–Уэста среднего IC ≥",
    "min_nonoverlap_t": "t по неперекрывающимся датам ≥",
    "min_top_minus_ew_net_annual": "топ-квантиль минус равновзвешенная вселенная, net, в год ≥",
    "min_same_sign_subperiod_share": "доля подпериодов с IC заявленного знака ≥",
    "min_incremental_nw_t": "t остаточного IC сверх базовых факторов ≥",
    "min_dsr": "DSR (топ − вселенная, net) при полном числе испытаний реестра ≥",
}
_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


class FactorLabError(Exception):
    pass


class NotRegistered(FactorLabError):
    pass


class BudgetExceeded(FactorLabError):
    pass


# ============================================================================================ статистика
def auto_lag(n: int) -> int:
    """Автоматический лаг Ньюи–Уэста floor(4·(T/100)^(2/9))."""
    return int(math.floor(4 * (max(n, 1) / 100.0) ** (2 / 9)))


def nw_lag(n: int, horizon: int) -> int:
    """Лаг Бартлетта для перекрывающихся h-периодных доходностей: max(2(h−1), авто) — не меньше h−1. При лаге h−1 ядро
    Бартлетта занижает дисперсию суммы перекрывающихся доходностей примерно на треть, поэтому берётся 2(h−1)."""
    return max(2 * (int(horizon) - 1), auto_lag(n), 0)


def newey_west(x, *, horizon: int = 1, lag: int | None = None) -> dict:
    """Среднее, t Ньюи–Уэста (ядро Бартлетта), наивный t и эффективное число наблюдений T·γ0/LRV."""
    v = np.asarray(x, float)
    v = v[np.isfinite(v)]
    t = len(v)
    if t < 3:
        return {"n": t, "mean": float(v.mean()) if t else None, "applicable": False, "reason": "меньше 3 значений"}
    lg = min(nw_lag(t, horizon) if lag is None else int(lag), t - 1)
    u = v - v.mean()
    g0 = float(u @ u) / t
    s = g0
    for j in range(1, lg + 1):
        s += 2.0 * (1.0 - j / (lg + 1.0)) * float(u[j:] @ u[:-j]) / t
    s = max(s, 1e-300)
    se = math.sqrt(s / t)
    sd = float(v.std(ddof=1))
    naive = sd / math.sqrt(t) if sd > 0 else None
    m = float(v.mean())
    return {"applicable": g0 > 0, "n": t, "mean": m, "lag": lg, "se": se, "t": m / se if g0 > 0 else None,
            "naive_se": naive, "naive_t": (m / naive) if naive else None, "se_ratio": (se / naive) if naive else None,
            "n_eff": float(min(t, max(1.0, t * g0 / s))) if g0 > 0 else float(t),
            "p_one_sided": (1 - O.norm_cdf(m / se)) if g0 > 0 else None}


def forward_returns(ret: pd.DataFrame, horizon: int, lag: int = 0) -> pd.DataFrame:
    """Доходность в дату t за периоды t+1+lag … t+h+lag (только будущее относительно t; сама дата t не учитывается)."""
    h = int(horizon)
    if h < 1 or lag < 0:
        raise FactorLabError("горизонт ≥ 1, лаг ≥ 0")
    lr = np.log1p(ret.where(ret > -1))
    s = lr.rolling(h, min_periods=h).sum()
    return np.expm1(s.shift(-(h + int(lag))))


def _row_ranks(a: np.ndarray) -> np.ndarray:
    return pd.DataFrame(a).rank(axis=1, method="average").to_numpy(float)


def _row_corr(a: np.ndarray, b: np.ndarray) -> np.ndarray:
    with warnings.catch_warnings(), np.errstate(all="ignore"):
        warnings.simplefilter("ignore", RuntimeWarning)
        ac = a - np.nanmean(a, axis=1, keepdims=True)
        bc = b - np.nanmean(b, axis=1, keepdims=True)
        num = np.nansum(ac * bc, axis=1)
        den = np.sqrt(np.nansum(ac * ac, axis=1) * np.nansum(bc * bc, axis=1))
        return np.where(den > 0, num / den, np.nan)


def rank_ic(factor: pd.DataFrame, fwd: pd.DataFrame, *, min_assets: int = MIN_ASSETS) -> pd.DataFrame:
    """Rank IC (Спирмен) по датам на общих активах (оба значения конечны). Дата с числом активов < min_assets → NaN."""
    f, r = factor.align(fwd, join="inner")
    F, R = f.to_numpy(float), r.to_numpy(float)
    m = np.isfinite(F) & np.isfinite(R)
    n = m.sum(axis=1)
    ic = _row_corr(_row_ranks(np.where(m, F, np.nan)), _row_ranks(np.where(m, R, np.nan)))
    ic = np.where(n >= max(int(min_assets), 3), ic, np.nan)
    return pd.DataFrame({"ic": ic, "n": n}, index=f.index)


def _rank1d(v: np.ndarray) -> np.ndarray:
    return pd.Series(v).rank(method="average").to_numpy(float)


def _epoch_s(idx) -> np.ndarray:
    return np.asarray((pd.DatetimeIndex(idx) - pd.Timestamp(0)) // pd.Timedelta(seconds=1), np.int64)


def _ts(s: str) -> pd.Timestamp:
    t = pd.Timestamp(s)
    return t.tz_convert(None) if t.tzinfo is not None else t


def _per_year(idx) -> float | None:
    return V._per_year(_epoch_s(idx), len(idx))


def _sub(ic: pd.Series, mask, horizon: int) -> dict:
    x = ic[mask].dropna()
    nw = newey_west(x.to_numpy(), horizon=horizon)
    return {"n": int(len(x)), "mean_ic": float(x.mean()) if len(x) else None, "nw_t": nw.get("t"),
            "first": str(x.index[0].date()) if len(x) else None, "last": str(x.index[-1].date()) if len(x) else None}


# ============================================================================================ оценка фактора
def evaluate_factor(factor: pd.DataFrame, ret: pd.DataFrame, *, horizon: int, direction: int = 1, lag: int = 0,
                    quantiles: int = QUANTILES, cost_bps: float = COST_BPS, min_assets: int = MIN_ASSETS,
                    baselines: dict | None = None, ffill_limit: int = 0, subperiods: int = SUBPERIODS,
                    periods_per_year: float | None = None, n_trials_total: float | None = None,
                    n_boot: int = N_BOOT, seed: int = V.SEED, holdout: str = PROSPECTIVE_START) -> dict:
    """Полная оценка одного фактора на одном горизонте. `factor`, `ret` — панели дата × актив; календарь — даты
    доходностей. `direction` — заявленный знак связи (+1: больше значение → выше будущая доходность)."""
    if direction not in (1, -1):
        raise FactorLabError("direction должен быть +1 или −1")
    if min_assets < HARD_MIN_ASSETS:
        raise FactorLabError(f"min_assets < {HARD_MIN_ASSETS} — IC на таком срезе не оценивается")
    h, q = int(horizon), int(quantiles)
    ret = ret.sort_index()
    cal = ret.index
    off_cal = int((~factor.index.isin(cal)).sum())
    fcols = set(factor.columns)
    assets = [c for c in ret.columns if c in fcols]
    f = factor.reindex(index=cal, columns=assets)
    if ffill_limit:
        f = f.ffill(limit=int(ffill_limit))                       # только прошлые значения — причинно
    r = ret.reindex(columns=assets)
    fs = f * direction
    fwd = forward_returns(r, h, lag)
    ppy = periods_per_year or _per_year(cal) or 252.0
    out = {"horizon": h, "direction": direction, "lag": int(lag), "quantiles": q, "cost_bps": float(cost_bps),
           "min_assets": int(min_assets), "periods_per_year": float(ppy), "assets_common": len(assets),
           "assets_factor_only": int(len(set(factor.columns) - set(ret.columns))),
           "factor_dates_off_calendar": off_cal, "ffill_limit": int(ffill_limit)}
    icdf = rank_ic(fs, fwd, min_assets=min_assets)
    has_f = np.isfinite(fs.to_numpy(float)).sum(axis=1) > 0
    n_f = icdf["n"][has_f]
    ic = icdf["ic"]
    valid = ic.notna()
    out["dates"] = {"with_factor": int(has_f.sum()), "with_ic": int(valid.sum()),
                    "too_few_assets": int(((n_f > 0) & (n_f < min_assets)).sum()),
                    "median_assets": float(np.median(n_f)) if len(n_f) else 0.0,
                    "first": str(ic[valid].index[0].date()) if valid.any() else None,
                    "last": str(ic[valid].index[-1].date()) if valid.any() else None}
    if valid.sum() < MIN_DATES or out["dates"]["median_assets"] < min_assets:
        out["applicable"] = False
        out["reason"] = (f"IC не считается: дат с ≥ {min_assets} активами {int(valid.sum())} (нужно ≥ {MIN_DATES}), "
                         f"медиана активов в дату {out['dates']['median_assets']:.0f} — срез слишком мал")
        return out
    out["applicable"] = True
    x = ic[valid]
    nw = newey_west(x.to_numpy(), horizon=h)
    non = x.iloc[::h]
    nn = newey_west(non.to_numpy(), horizon=1, lag=0)
    sd = float(x.std(ddof=1))
    null_sd = float(np.sqrt(np.mean(1.0 / np.maximum(icdf["n"][valid].to_numpy(float) - 1, 1))))
    out["ic"] = {"mean": float(x.mean()), "sd": sd, "icir": float(x.mean()) / sd if sd > 0 else None,
                 "icir_annual": (float(x.mean()) / sd * math.sqrt(ppy / h)) if sd > 0 else None,
                 "hit_rate": float((x > 0).mean()), "nw": nw,
                 "nonoverlap": {"n": nn["n"], "mean": nn.get("mean"), "t": nn.get("t")},
                 "dispersion_vs_independent": sd / null_sd if null_sd > 0 else None}
    out["quantile"] = _quantiles(fs, fwd, valid.to_numpy(), q, h)
    port = _long_only(fs, r, h, lag, q, cost_bps, min_assets, ppy)
    out["long_only"] = port
    out["stability"] = _stability(ic, r, h, subperiods)
    out["incremental"] = _incremental(fs, baselines or {}, fwd, cal, assets, min_assets, h, ffill_limit)
    out["neff"] = _neff(nw, x, fwd, icdf, valid, h, port)
    hs = _ts(holdout)
    out["holdout"] = {"start": holdout, "seen_dates": int((x.index < hs).sum()),
                      "prospective_dates": int((x.index >= hs).sum()),
                      "note": "все даты до начала проспективной выборки — история, видимая при разработке (не OOS)"}
    ex = port.get("_excess_net")
    if ex is not None and len(ex) >= 3:
        neff_x = V.neff_series(ex)
        out["long_only"]["excess_bootstrap"] = V.bootstrap_ci(ex, n_boot=n_boot, seed=seed, ann_factor=ppy / h)
        out["dsr"] = V.dsr_report(ex, n_trials=max(1.0, float(n_trials_total or 1)), t_eff=neff_x["n_eff"])
        out["dsr"]["series"] = "топ-квантиль минус вселенная, net, неперекрывающиеся периоды"
    return out


def _quantiles(fs, fwd, valid, q, h) -> dict:
    F, R = fs.align(fwd, join="inner")
    Fa, Ra = F.to_numpy(float), R.to_numpy(float)
    m = np.isfinite(Fa) & np.isfinite(Ra) & valid[:, None]
    n = m.sum(axis=1)
    ok = n >= 2 * q
    rk = _row_ranks(np.where(m, Fa, np.nan))
    with np.errstate(all="ignore"):
        b = np.clip(np.ceil(rk / n[:, None] * q), 1, q)
    means = np.full((len(n), q), np.nan)
    for k in range(1, q + 1):
        mk = m & (b == k)
        c = mk.sum(axis=1)
        with np.errstate(all="ignore"):
            means[:, k - 1] = np.where(c > 0, np.where(mk, Ra, 0.0).sum(axis=1) / np.maximum(c, 1), np.nan)
    means = means[ok]
    if len(means) < 3:
        return {"applicable": False, "reason": f"меньше 3 дат с ≥ {2 * q} активами"}
    spread = means[:, -1] - means[:, 0]
    avg = np.nanmean(means, axis=0)
    mono = float(np.corrcoef(np.arange(q), _rank1d(avg))[0, 1]) if np.nanstd(avg) > 0 else None
    return {"applicable": True, "dates": int(ok.sum()), "mean_fwd_by_quantile": [float(v) for v in avg],
            "spread_mean": float(np.nanmean(spread)), "spread_nw": newey_west(spread, horizon=h),
            "monotonicity": mono, "note": f"средняя будущая доходность за {h} периодов; квантиль {q} — максимум "
                                          "фактора в заявленную сторону"}


def _long_only(fs, r, h, lag, q, cost_bps, min_assets, ppy) -> dict:
    """Неперекрывающаяся перебалансировка каждые h периодов: равные веса в верхнем квантиле против равных весов
    во всей допустимой вселенной (активы с фактором и доходностью в дату решения). Отбор использует только дату t;
    пропуск доходности в окне удержания = 0 (актив пропал — без знания будущего), доля пропусков в отчёте."""
    F, R = fs.to_numpy(float), r.to_numpy(float)
    T, N = R.shape
    lr = np.log1p(np.where(np.isfinite(R) & (R > -1), R, 0.0))
    C = np.vstack([np.zeros(N), np.cumsum(lr, axis=0)])           # C[k] — сумма по строкам < k
    miss = np.vstack([np.zeros(N), np.cumsum(~np.isfinite(R), axis=0)])
    elig_all = np.isfinite(F) & np.isfinite(R)
    cnt = elig_all.sum(axis=1)
    start = np.flatnonzero(cnt >= max(min_assets, q))
    if len(start) == 0:
        return {"applicable": False, "reason": "нет даты с достаточной вселенной"}
    rows = []
    w_top = np.zeros(N)
    w_ew = np.zeros(N)
    prev_R = np.zeros(N)
    miss_sh = []
    i = int(start[0])
    while i + h + lag <= T - 1:
        a, b = i + 1 + lag, i + h + lag                            # окно удержания (строки)
        Rp = np.expm1(C[b + 1] - C[a])
        el = elig_all[i]
        dt, de = _drift(w_top, prev_R), _drift(w_ew, prev_R)
        if el.sum() >= max(min_assets, q):
            rk = _rank1d(np.where(el, F[i], np.nan))
            bucket = np.ceil(rk / el.sum() * q)
            top = el & (bucket >= q)
            nt, ne = np.zeros(N), np.zeros(N)
            ne[el] = 1.0 / el.sum()
            if top.any():
                nt[top] = 1.0 / top.sum()
            else:                                                   # все значения равны — верхнего квантиля нет
                nt = dt
        else:
            nt, ne = dt, de                                         # срез мал — без сделок
        trade_t, trade_e = float(np.abs(nt - dt).sum()), float(np.abs(ne - de).sum())
        g_t, g_e = float(nt @ Rp), float(ne @ Rp)
        c_t, c_e = trade_t * cost_bps / 1e4, trade_e * cost_bps / 1e4
        held = nt > 0
        if held.any():
            miss_sh.append(float((miss[b + 1, held] - miss[a, held]).sum() / (held.sum() * h)))
        rows.append((i, g_t, g_t - c_t, g_e, g_e - c_e, trade_t / 2, trade_e / 2))
        w_top, w_ew, prev_R = nt, ne, Rp
        i += h
    if len(rows) < 3:
        return {"applicable": False, "reason": "меньше 3 периодов удержания"}
    a = np.array(rows)
    py = ppy / h
    res = {"applicable": True, "periods": len(rows), "periods_per_year": py, "rebalance_every": h,
           "first": str(fs.index[int(a[0, 0])].date()), "last": str(fs.index[int(a[-1, 0])].date()),
           "top_gross": _perf(a[:, 1], py), "top_net": _perf(a[:, 2], py), "ew_gross": _perf(a[:, 3], py),
           "ew_net": _perf(a[:, 4], py), "turnover_top_per_year": float(a[:, 5].mean() * py),
           "turnover_ew_per_year": float(a[:, 6].mean() * py),
           "cost_drag_top_per_year": float((a[:, 1] - a[:, 2]).mean() * py),
           "excess_gross_annual": float((a[:, 1] - a[:, 3]).mean() * py),
           "excess_net_annual": float((a[:, 2] - a[:, 4]).mean() * py),
           "missing_return_share_top": float(np.mean(miss_sh)) if miss_sh else 0.0,
           "turnover_note": "оборот в одну сторону (½Σ|Δw|) с учётом дрейфа весов; издержки = Σ|Δw| × б.п."}
    res["_excess_net"] = a[:, 2] - a[:, 4]
    return res


def _drift(w: np.ndarray, R: np.ndarray) -> np.ndarray:
    v = w * (1 + R)
    s = v.sum()
    return v / s if s > 0 else np.zeros_like(w)


def _perf(x: np.ndarray, py: float) -> dict:
    x = np.asarray(x, float)
    g = float(np.prod(1 + x))
    yrs = len(x) / py
    sd = float(x.std(ddof=1)) if len(x) > 1 else 0.0
    return {"mean_annual": float(x.mean() * py), "cagr": (g ** (1 / yrs) - 1) if g > 0 and yrs > 0 else -1.0,
            "vol_annual": sd * math.sqrt(py), "sharpe_annual": (float(x.mean()) / sd * math.sqrt(py)) if sd > 0 else None}


def _stability(ic: pd.Series, r: pd.DataFrame, h: int, k: int) -> dict:
    x = ic.dropna()
    chunks = np.array_split(np.arange(len(x)), max(1, int(k)))
    subs = []
    for c in chunks:
        if len(c) == 0:
            continue
        m = pd.Series(False, index=ic.index)
        m.loc[x.index[c]] = True
        subs.append(_sub(ic, m, h))
    sign = [s["mean_ic"] > 0 for s in subs if s["mean_ic"] is not None]
    ew = r.mean(axis=1, skipna=True)
    trend = np.log1p(ew.where(ew > -1)).rolling(h, min_periods=h).sum()           # прошлые h периодов, включая t
    vol = ew.rolling(VOL_WINDOW, min_periods=VOL_WINDOW).std()
    med = vol.expanding(min_periods=VOL_WINDOW).median()                         # только прошлое — причинно
    reg = {"рынок рос (прошлые h периодов)": trend > 0, "рынок падал (прошлые h периодов)": trend <= 0,
           "волатильность выше медианы прошлого": vol > med, "волатильность не выше медианы прошлого": vol <= med}
    return {"subperiods": subs, "same_sign_share": float(np.mean(sign)) if sign else None,
            "regimes": {k_: _sub(ic, m.reindex(ic.index, fill_value=False).astype(bool), h) for k_, m in reg.items()},
            "note": "подпериоды — равные по числу дат; режимы определяются по данным до даты t включительно"}


def _incremental(fs, baselines: dict, fwd, cal, assets, min_assets, h, ffill_limit) -> dict:
    if not baselines:
        return {"applicable": False, "reason": "базовые факторы не заданы (baseline_factors)"}
    bs = {}
    for name, b in baselines.items():
        w = b.reindex(index=cal, columns=assets)
        bs[name] = w.ffill(limit=int(ffill_limit)) if ffill_limit else w
    F, R = fs.to_numpy(float), fwd.reindex(columns=assets).to_numpy(float)
    B = [v.to_numpy(float) for v in bs.values()]
    k = len(B)
    corr = {}
    for name, b in zip(bs, B):
        m = np.isfinite(F) & np.isfinite(b)
        c = _row_corr(_row_ranks(np.where(m, F, np.nan)), _row_ranks(np.where(m, b, np.nan)))
        c = np.where(m.sum(axis=1) >= min_assets, c, np.nan)
        corr[name] = float(np.nanmean(c)) if np.isfinite(c).any() else None
    res = np.full(len(F), np.nan)
    for t in range(len(F)):
        m = np.isfinite(F[t]) & np.isfinite(R[t])
        for b in B:
            m &= np.isfinite(b[t])
        n = int(m.sum())
        if n < max(min_assets, k + 3):
            continue
        y = _rank1d(F[t][m])
        X = np.column_stack([np.ones(n)] + [_rank1d(b[t][m]) for b in B])
        beta, *_ = np.linalg.lstsq(X, y, rcond=None)
        e = y - X @ beta
        if e.std() < 1e-9:
            continue
        res[t] = float(np.corrcoef(_rank1d(e), _rank1d(R[t][m]))[0, 1])
    x = res[np.isfinite(res)]
    if len(x) < MIN_DATES:
        return {"applicable": False, "reason": f"дат с общим срезом фактора и базовых {len(x)} < {MIN_DATES}",
                "rank_corr_with_baselines": corr}
    nw = newey_west(x, horizon=h)
    return {"applicable": True, "baselines": list(bs), "dates": int(len(x)), "residual_mean_ic": float(x.mean()),
            "residual_nw": nw, "rank_corr_with_baselines": corr,
            "method": "в каждую дату ранги фактора регрессируются на ранги базовых (МНК с константой); Rank IC остатка"}


def _neff(nw, x, fwd, icdf, valid, h, port) -> dict:
    """Эффективный размер: по времени — T·γ0/LRV ряда IC (перекрытие), неперекрывающихся дат T/h; по активам —
    N/(1+(N−1)ρ̄), ρ̄ — средняя попарная корреляция будущих доходностей за вычетом среднего по дате (общее движение
    рынка не меняет ранги) на неперекрывающейся сетке."""
    n_med = float(np.median(icdf["n"][valid]))
    grid = fwd.loc[x.index[::h]]
    grid = grid.sub(grid.mean(axis=1), axis=0)
    cov = grid.notna().sum().sort_values(ascending=False)
    cols = cov.index[: min(200, len(cov))]
    rho = None
    if len(grid) >= 8 and len(cols) >= 3:
        c = grid[cols].corr(min_periods=max(8, len(grid) // 3)).to_numpy(float)
        iu = np.triu_indices(len(cols), 1)
        v = c[iu]
        rho = float(np.nanmean(v)) if np.isfinite(v).any() else None
    neff_cs = n_med / (1 + (n_med - 1) * max(rho or 0.0, 0.0))
    t_non = len(x) / h
    return {"time_neff_ic": nw.get("n_eff"), "dates_with_ic": int(len(x)), "nonoverlap_dates": float(t_non),
            "median_assets": n_med, "mean_pair_corr_demeaned": rho, "assets_neff": float(neff_cs),
            "panel_neff_info": float(min(nw.get("n_eff") or t_non, t_non * 1.0) * neff_cs),
            "note": "panel_neff_info — справочно: неперекрывающиеся даты × эффективное число активов"}


def check_criteria(res: dict, criteria: dict) -> dict:
    """Предрегистрированные критерии (знак уже учтён через direction). Неоценимое значение = не выполнено."""
    g = lambda *ks: _dig(res, ks)  # noqa: E731
    val = {"min_mean_ic": g("ic", "mean"), "min_nw_t": g("ic", "nw", "t"), "min_nonoverlap_t": g("ic", "nonoverlap", "t"),
           "min_top_minus_ew_net_annual": g("long_only", "excess_net_annual"),
           "min_same_sign_subperiod_share": g("stability", "same_sign_share"),
           "min_incremental_nw_t": g("incremental", "residual_nw", "t"), "min_dsr": g("dsr", "total", "dsr")}
    rows = {}
    for k, thr in criteria.items():
        v = val.get(k)
        rows[k] = {"threshold": thr, "value": v, "passed": bool(v is not None and v >= thr), "label": CRITERIA[k]}
    ok = bool(rows) and all(r["passed"] for r in rows.values()) and res.get("applicable", False)
    return {"passed": ok, "criteria": rows, "failed": [k for k, r in rows.items() if not r["passed"]]}


def _dig(d, ks):
    for k in ks:
        if not isinstance(d, dict) or d.get(k) is None:
            return None
        d = d[k]
    return d


# ============================================================================================ предрегистрация
def canonical_sha(d: dict) -> str:
    return hashlib.sha256(json.dumps(d, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def validate_prereg(d: dict) -> dict:
    """Проверка полей предрегистрации; возвращает нормализованную копию (значения по умолчанию подставлены)."""
    if not isinstance(d, dict):
        raise FactorLabError("предрегистрация — JSON-объект")
    if "horizon" in d and "horizons" not in d:
        d = {**d, "horizons": [d["horizon"]]}
        d.pop("horizon")
    miss = [k for k in REQUIRED if k not in d or d[k] in (None, "", [], {})]
    if miss:
        raise FactorLabError(f"в предрегистрации нет полей: {', '.join(miss)}")
    unknown = sorted(set(d) - set(REQUIRED) - set(OPTIONS))
    if unknown:
        raise FactorLabError(f"неизвестные поля предрегистрации: {', '.join(unknown)}")
    for k, n in TEXT_MIN.items():
        if not isinstance(d[k], str) or len(d[k].strip()) < n:
            raise FactorLabError(f"поле {k}: нужен текст не короче {n} символов")
    if not _NAME.match(str(d["package"])):
        raise FactorLabError("package: латиница, цифры, . _ - (до 64 символов)")
    hs = d["horizons"]
    if not isinstance(hs, list) or not all(isinstance(h, int) and h >= 1 for h in hs) or len(set(hs)) != len(hs):
        raise FactorLabError("horizons: список разных целых ≥ 1 (в периодах календаря доходностей)")
    fs = d["factors"]
    if not isinstance(fs, list):
        raise FactorLabError("factors: список объектов {name, definition, direction}")
    names = set()
    for f in fs:
        if not isinstance(f, dict) or not _NAME.match(str(f.get("name", ""))):
            raise FactorLabError(f"factors: неверное имя {f!r}")
        if not isinstance(f.get("definition"), str) or len(f["definition"].strip()) < 5:
            raise FactorLabError(f"factors.{f['name']}: нужно определение (definition)")
        if f.get("direction") not in (1, -1):
            raise FactorLabError(f"factors.{f['name']}: direction +1 или −1 (заявленный знак связи)")
        if f["name"] in names:
            raise FactorLabError(f"factors: повтор имени {f['name']}")
        names.add(f["name"])
    if not isinstance(d["trial_budget"], int) or d["trial_budget"] < 1:
        raise FactorLabError("trial_budget: целое ≥ 1 (испытание = фактор × горизонт)")
    sc = d["success_criteria"]
    if not isinstance(sc, dict) or not sc:
        raise FactorLabError("success_criteria: непустой объект")
    bad = sorted(set(sc) - set(CRITERIA))
    if bad:
        raise FactorLabError(f"success_criteria: неизвестные критерии {bad}; допустимы {sorted(CRITERIA)}")
    if not all(isinstance(v, (int, float)) and math.isfinite(v) for v in sc.values()):
        raise FactorLabError("success_criteria: значения — числа")
    out = {**OPTIONS, **d}
    if not isinstance(out["min_assets"], int) or out["min_assets"] < HARD_MIN_ASSETS:
        raise FactorLabError(f"min_assets: целое ≥ {HARD_MIN_ASSETS}")
    if not isinstance(out["quantiles"], int) or not 2 <= out["quantiles"] <= 10:
        raise FactorLabError("quantiles: 2…10")
    if not isinstance(out["lag"], int) or out["lag"] < 0 or not isinstance(out["ffill_limit"], int) or out["ffill_limit"] < 0:
        raise FactorLabError("lag и ffill_limit: целые ≥ 0")
    if not isinstance(out["cost_bps"], (int, float)) or out["cost_bps"] < 0:
        raise FactorLabError("cost_bps ≥ 0")
    bl = out["baseline_factors"]
    if not isinstance(bl, list) or not all(_NAME.match(str(b)) for b in bl) or set(bl) & names:
        raise FactorLabError("baseline_factors: список имён файлов существующих факторов (не из factors)")
    if out["returns_kind"] not in ("period", "forward_1"):
        raise FactorLabError("returns_kind: period (доходность периода, закончившегося в t) или forward_1 (доходность "
                             "следующего периода календаря, записанная в дату t)")
    if "min_incremental_nw_t" in sc and not bl:
        raise FactorLabError("критерий min_incremental_nw_t требует baseline_factors")
    return out


def load_prereg(path) -> tuple[dict, str, dict]:
    """(нормализованная предрегистрация, sha256 исходного содержимого, исходный объект)."""
    p = Path(path)
    if not p.is_file():
        raise FactorLabError(f"файл предрегистрации не найден: {p}")
    try:
        raw = json.loads(p.read_text(encoding="utf-8-sig"))
    except json.JSONDecodeError as e:
        raise FactorLabError(f"{p.name}: не JSON ({e})") from None
    return validate_prereg(raw), canonical_sha(raw), raw


def pairs(d: dict) -> list[tuple[dict, int]]:
    return [(f, h) for f in d["factors"] for h in d["horizons"]]


def pkg_key(package: str, sha: str) -> str:
    return f"factor_pkg:{package}:{sha[:16]}"


def item_key(package: str, factor: str, h: int) -> str:
    return f"factor:{package}:{factor}:h{h}"


def with_retry(fn, tries: int = 6):
    """Повтор записи при «database is locked/busy» (другие агенты пишут в реестр одновременно); поверх
    встроенного ожидания соединения реестра (timeout=30 с)."""
    for k in range(tries):
        try:
            return fn()
        except sqlite3.OperationalError as e:
            msg = str(e).lower()
            if ("locked" not in msg and "busy" not in msg) or k == tries - 1:
                raise
            time.sleep(min(8.0, 0.5 * 2 ** k))


def open_registry(path):
    from strategy_lab.registry import Registry
    p = Path(path)
    if not p.is_file():
        raise FactorLabError(f"реестр не найден: {p} (новый реестр здесь не создаётся)")
    return with_retry(lambda: Registry(p))


def registered_at(path, key: str) -> float | None:
    con = V.ro_connect(path)
    try:
        r = con.execute("SELECT MIN(created_at) FROM catalog_log WHERE hyp_key=? AND to_status='registered'",
                        (key,)).fetchone()
        return float(r[0]) if r and r[0] is not None else None
    finally:
        con.close()


def ledger_entries(path, package: str) -> list[dict]:
    """Испытания пакета в учёте реестра (kind=factor_eval, заметка начинается с factor_lab|<пакет>|)."""
    con = V.ro_connect(path)
    try:
        rows = con.execute("SELECT entry_id, trials_lower_bound, note, created_at FROM trial_ledger WHERE kind=?",
                           (LEDGER_KIND,)).fetchall()
    finally:
        con.close()
    out = []
    for r in rows:
        parts = (r["note"] or "").split("|")
        if len(parts) >= 6 and parts[0] == NOTE_PREFIX and parts[1] == package:
            out.append({"entry_id": r["entry_id"], "trials": int(r["trials_lower_bound"]), "key": "|".join(parts[:6]),
                        "created_at": r["created_at"]})
    return out


def register(prereg_path, registry_path) -> dict:
    """Записать предрегистрацию в каталог реестра (до оценки). Повтор с тем же содержимым — без изменений."""
    d, sha, _ = load_prereg(prereg_path)
    reg = open_registry(registry_path)
    key = pkg_key(d["package"], sha)
    if reg.catalog_item(key):
        return {"status": "already_registered", "key": key, "sha256": sha,
                "registered_at": registered_at(registry_path, key)}
    for f, h in pairs(d):
        it = reg.catalog_item(item_key(d["package"], f["name"], h))
        if it and it["status"] not in ("registered", "proposed") and not d.get("retest_reason"):
            raise FactorLabError(f"{f['name']} h={h} уже проверялся (статус {it['status']}) — повторная проверка "
                                 "только с обоснованием retest_reason (новые испытания войдут в общий счёт)")
    note = json.dumps({"sha256": sha, "trial_budget": d["trial_budget"], "pairs": len(pairs(d)),
                       "file": str(Path(prereg_path).resolve())}, ensure_ascii=False)
    tf = ",".join(f"h{h}" for h in d["horizons"])
    with_retry(lambda: reg.catalog_upsert(key, family="factor_package", tf=tf, rationale=d["economic_rationale"][:4000],
                                          status="registered", source="factor_lab", actor="factor_lab",
                                          reason=f"предрегистрация sha256={sha}", note=note))
    for f, h in pairs(d):
        ik = item_key(d["package"], f["name"], h)
        reason = f"предрегистрация пакета {sha[:16]}" + (f"; повтор: {d['retest_reason']}" if d.get("retest_reason") else "")
        with_retry(lambda ik=ik, f=f, h=h, reason=reason: reg.catalog_upsert(
            ik, family="factor", tf=f"h{h}", rationale=f"{f['definition']} | {d['hypothesis']}"[:4000],
            status="registered", source="factor_lab", actor="factor_lab", reason=reason,
            note=json.dumps({"package_sha": sha, "direction": f["direction"]}, ensure_ascii=False)))
    return {"status": "registered", "key": key, "sha256": sha, "registered_at": registered_at(registry_path, key),
            "pairs": len(pairs(d)), "trial_budget": d["trial_budget"]}


# ============================================================================================ запуск пакета
def run_package(panel_dir, prereg_path, registry_path, *, only: list[str] | None = None, out=None,
                name: str | None = None, n_boot: int = N_BOOT, write: bool = True, now: float | None = None) -> dict:
    """Оценка факторов предрегистрированного пакета (см. описание модуля). Возвращает отчёт; пишет
    validation.json и validation.md в ~/cp-private/research/validation/<имя>-<время UTC>/."""
    d, sha, raw = load_prereg(prereg_path)
    pdir = Path(panel_dir)
    if not pdir.is_dir():
        raise FactorLabError(f"каталог панелей не найден: {pdir}")
    reg = open_registry(registry_path)
    key = pkg_key(d["package"], sha)
    t_reg = registered_at(registry_path, key)
    now = time.time() if now is None else now
    if not reg.catalog_item(key) or t_reg is None:
        raise NotRegistered(f"пакет {d['package']} (sha {sha[:16]}) не предрегистрирован или файл изменён после "
                            "регистрации — сначала `factor_lab.py prereg` (изменение = новая предрегистрация)")
    if t_reg > now:
        raise NotRegistered("предрегистрация не раньше запуска оценки — порядок нарушен")
    sel = [f for f in d["factors"] if not only or f["name"] in only]
    if only and len(sel) != len(set(only)):
        raise FactorLabError(f"не из предрегистрации: {sorted(set(only) - {f['name'] for f in d['factors']})}")
    rp = pdir / d["returns_file"]
    files = {f["name"]: pdir / f"{f['name']}.csv" for f in sel}
    files.update({b: pdir / f"{b}.csv" for b in d["baseline_factors"]})
    missing = [str(p.name) for p in [rp, *files.values()] if not p.is_file()]
    if missing:
        raise FactorLabError(f"нет файлов: {', '.join(missing)} в {pdir}")
    rinfo = read_panel(rp, role="ret")
    if d["returns_kind"] == "forward_1":                 # доходность t→следующая дата переносится на следующую дату
        rinfo["wide"] = rinfo["wide"].shift(1)
        rinfo["format"] += "; forward_1 → доходности периода (последняя дата без продолжения не используется)"
    base = {b: read_panel(pdir / f"{b}.csv") for b in d["baseline_factors"]}
    finfo = {f["name"]: read_panel(files[f["name"]]) for f in sel}
    plan = []
    for f in sel:
        dsha = hashlib.sha256("|".join([finfo[f["name"]]["sha"], rinfo["sha"]] + [base[b]["sha"] for b in sorted(base)])
                              .encode()).hexdigest()[:12]
        for h in d["horizons"]:
            plan.append((f, h, f"{NOTE_PREFIX}|{d['package']}|{sha[:16]}|{f['name']}|h={h}|data={dsha}"))
    used = ledger_entries(registry_path, d["package"])
    done = {u["key"] for u in used}
    new = [p for p in plan if p[2] not in done]
    n_used = sum(u["trials"] for u in used)
    if n_used + len(new) > d["trial_budget"]:
        raise BudgetExceeded(f"бюджет пакета {d['package']}: {d['trial_budget']} испытаний, использовано {n_used}, "
                             f"запрошено новых {len(new)} — оценка не выполняется (новый бюджет — только новой "
                             "предрегистрацией, прошлые испытания остаются в общем счёте)")
    stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime(now))
    od = Path(out) if out else (Path.home() / "cp-private" / "research" / "validation" / f"{name or d['package']}-{stamp}")
    for f, h, note in new:                                            # учёт ДО расчёта: отрицательные тоже в счёте
        with_retry(lambda note=note: reg.record_trials(LEDGER_KIND, 1, f"{note}|{stamp}|out={od.name}"))
    after = sum(u["trials"] for u in ledger_entries(registry_path, d["package"]))
    if after > d["trial_budget"]:
        raise BudgetExceeded(f"параллельный запуск того же пакета: учтено {after} > бюджета {d['trial_budget']} — "
                             "оценка не выполняется (записанные испытания остаются в счёте)")
    total = V.registry_trials(registry_path)
    results = []
    for f, h, note in plan:
        r = {"factor": f["name"], "definition": f["definition"], "horizon": h, "direction": f["direction"],
             "ledger_key": note, "repeat": note in done, "file": files[f["name"]].name,
             "format": finfo[f["name"]]["format"], "pit_checked": finfo[f["name"]]["pit_checked"]}
        try:
            ev = evaluate_factor(finfo[f["name"]]["wide"], rinfo["wide"], horizon=h, direction=f["direction"],
                                 lag=d["lag"], quantiles=d["quantiles"], cost_bps=d["cost_bps"],
                                 min_assets=d["min_assets"], baselines={b: v["wide"] for b, v in base.items()},
                                 ffill_limit=d["ffill_limit"], subperiods=d["subperiods"],
                                 periods_per_year=d["periods_per_year"],
                                 n_trials_total=total["total_trials_lower_bound"], n_boot=n_boot)
            r.update(ev)
            r["criteria"] = check_criteria(ev, d["success_criteria"])
            status = ("blocked_data" if not ev.get("applicable") else
                      "promising" if r["criteria"]["passed"] else "rejected")
        except (FormatError, FactorLabError, ValueError) as e:
            r.update({"applicable": False, "reason": f"ошибка оценки: {e}"})
            status = "blocked_data"
        r["catalog_status"] = status
        summ = _summary(r)
        with_retry(lambda f=f, h=h, status=status, summ=summ: reg.catalog_upsert(
            item_key(d["package"], f["name"], h), family="factor", tf=f"h{h}", rationale=f["definition"][:4000],
            status=status, source="factor_lab", actor="factor_lab", reason=summ))
        results.append(r)
    with_retry(lambda: reg.catalog_upsert(key, family="factor_package", tf=",".join(f"h{h}" for h in d["horizons"]),
                                          rationale=d["economic_rationale"][:4000], status="tested",
                                          source="factor_lab", actor="factor_lab",
                                          reason=f"оценено {len(results)} пар, отчёт {od.name}"))
    unlisted = sorted(p.stem for p in pdir.glob("*.csv") if p.stem not in files and p != rp)
    rep = {"generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)), "kind": "factor_package",
           "panel_dir": str(pdir), "prereg": {k: raw.get(k) for k in raw}, "prereg_sha256": sha,
           "registered_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t_reg)), "registry": str(registry_path),
           "budget": {"declared": d["trial_budget"], "used_before": n_used, "new_now": len(new),
                      "used_after": after, "repeats": len(plan) - len(new)},
           "registry_trials_total": total, "returns": {"file": rp.name, "format": rinfo["format"],
                                                      "shape": list(rinfo["wide"].shape)},
           "baselines": {b: v["format"] for b, v in base.items()}, "not_in_prereg": unlisted,
           "holdout_start": PROSPECTIVE_START, "results": results}
    if write:
        od.mkdir(parents=True, exist_ok=True)
        (od / "validation.json").write_text(json.dumps(V._jsonable(_strip(rep)), ensure_ascii=False, indent=1),
                                            encoding="utf-8")
        (od / "validation.md").write_text(markdown(rep), encoding="utf-8")
        rep["out"] = str(od)
    return rep


def _strip(o):
    if isinstance(o, dict):
        return {k: _strip(v) for k, v in o.items() if not str(k).startswith("_")}
    if isinstance(o, list):
        return [_strip(v) for v in o]
    return o


def _summary(r: dict) -> str:
    if not r.get("applicable"):
        return f"не оценено: {r.get('reason')}"[:500]
    ic = r["ic"]
    lo = r.get("long_only") or {}
    return (f"IC {ic['mean']:+.4f}, t_NW {_f(ic['nw'].get('t'), 2)} (лаг {ic['nw'].get('lag')}), дат {ic['nw']['n']}, "
            f"топ−вселенная net {_f(lo.get('excess_net_annual'), 4)}/год; критерии: "
            f"{'выполнены' if r['criteria']['passed'] else 'не выполнены ' + ','.join(r['criteria']['failed'])}")[:500]


# ============================================================================================ отчёт
def _f(v, nd=3, sign=True) -> str:
    if v is None:
        return "—"
    if isinstance(v, float) and not math.isfinite(v):
        return "∞"
    return f"{v:+.{nd}f}" if sign else f"{v:.{nd}f}"


def markdown(rep: dict) -> str:
    p = rep["prereg"]
    b = rep["budget"]
    out = [f"# Factor lab: пакет {p.get('package')}", "",
           f"Создан {rep['generated_at']}; предрегистрация sha256 `{rep['prereg_sha256'][:16]}…` записана "
           f"{rep['registered_at']}; панели `{rep['panel_dir']}`.", "",
           f"**Это история, а не OOS.** Все даты до {rep['holdout_start']} уже были доступны при разработке; "
           "независимой проверкой будут только наблюдения проспективной выборки (решение в дату ≥ начала).", "",
           f"Бюджет испытаний пакета: {b['declared']}; использовано до запуска {b['used_before']}, новых "
           f"{b['new_now']}, повторов того же расчёта {b['repeats']}; всего по пакету {b['used_after']}. Испытаний "
           f"реестра (нижняя граница, для DSR): {rep['registry_trials_total']['total_trials_lower_bound']}.", "",
           f"Гипотеза: {p.get('hypothesis')}", "", f"Обоснование: {p.get('economic_rationale')}", "",
           f"Данные: {p.get('data_source')}; точка во времени: {p.get('point_in_time_rule')}; вселенная: "
           f"{p.get('universe')}.", "",
           "## Сводка", "",
           "| фактор | h | дат IC | медиана активов | средний IC | ICIR (год) | t NW [лаг] | t наивный | t без перекрытия | "
           "квантиль max−min | топ−вселенная gross / net, в год | оборот топ, в год | DSR | прирост к базовым, t | "
           "критерии | статус |", "|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|"]
    for r in rep["results"]:
        if not r.get("applicable"):
            out.append(f"| {r['factor']} | {r['horizon']} | — | {_f(_dig(r, ('dates', 'median_assets')), 0, False)} | "
                       f"не оценено: {r.get('reason')} | | | | | | | | | | — | {r['catalog_status']} |")
            continue
        ic, lo, q = r["ic"], r.get("long_only") or {}, r.get("quantile") or {}
        inc = r.get("incremental") or {}
        out.append(
            f"| {r['factor']} | {r['horizon']} | {ic['nw']['n']} | {r['dates']['median_assets']:.0f} | "
            f"{_f(ic['mean'], 4)} | {_f(ic.get('icir_annual'), 2)} | {_f(ic['nw'].get('t'), 2)} [{ic['nw'].get('lag')}] | "
            f"{_f(ic['nw'].get('naive_t'), 2)} | {_f(ic['nonoverlap'].get('t'), 2)} | {_f(q.get('spread_mean'), 4)} | "
            f"{_f(lo.get('excess_gross_annual'), 4)} / {_f(lo.get('excess_net_annual'), 4)} | "
            f"{_f(lo.get('turnover_top_per_year'), 2, False)} | {_f(_dig(r, ('dsr', 'total', 'dsr')), 3, False)} | "
            f"{_f(_dig(inc, ('residual_nw', 't')), 2) if inc.get('applicable') else 'н/п'} | "
            f"{'да' if r['criteria']['passed'] else 'нет'} | {r['catalog_status']} |")
    out += ["", "Знак IC приведён к заявленному направлению (direction). t NW — Ньюи–Уэст, лаг ≥ h−1; t наивный — без "
            "поправки на перекрытие (завышен при h > 1 и устойчивом факторе). DSR — при полном числе испытаний реестра "
            "на ряде «топ-квантиль минус вселенная, net».", ""]
    for r in rep["results"]:
        out.append(f"### {r['factor']}, h = {r['horizon']} — {r['catalog_status']}")
        out.append("")
        out.append(f"Определение: {r['definition']}. Файл `{r['file']}` ({r['format']}); точка во времени по столбцу "
                   f"available_at: {'проверена' if r.get('pit_checked') else 'столбца нет — на ответственности автора панели'}"
                   + ("; повтор того же расчёта (новое испытание не учтено)" if r.get("repeat") else ""))
        if not r.get("applicable"):
            out += [f"* не оценено: {r.get('reason')}", ""]
            continue
        ic, ne, st = r["ic"], r["neff"], r["stability"]
        out.append(f"* IC: среднее {_f(ic['mean'], 4)}, σ {ic['sd']:.4f}, доля дат с IC > 0 {ic['hit_rate']:.0%}; "
                   f"разброс IC / разброс при независимых активах = {_f(ic.get('dispersion_vs_independent'), 2, False)}")
        out.append(f"* эффективный размер: по времени {_f(ne['time_neff_ic'], 0, False)} из {ne['dates_with_ic']} дат "
                   f"(неперекрывающихся {ne['nonoverlap_dates']:.0f}); активов {ne['median_assets']:.0f}, средняя "
                   f"корреляция (без общего движения) {_f(ne['mean_pair_corr_demeaned'], 3)} → эффективно "
                   f"{ne['assets_neff']:.1f}")
        q = r.get("quantile") or {}
        if q.get("applicable"):
            out.append("* квантили (средняя будущая доходность): " + " / ".join(_f(v, 4) for v in q["mean_fwd_by_quantile"])
                       + f"; монотонность {_f(q.get('monotonicity'), 2)}; t NW разницы {_f(q['spread_nw'].get('t'), 2)}")
        lo = r.get("long_only") or {}
        if lo.get("applicable"):
            bs = lo.get("excess_bootstrap") or {}
            out.append(f"* топ-квантиль: CAGR gross {_f(lo['top_gross']['cagr'], 3)}, net {_f(lo['top_net']['cagr'], 3)}; "
                       f"вселенная net {_f(lo['ew_net']['cagr'], 3)}; разница net {_f(lo['excess_net_annual'], 4)}/год, "
                       f"95 % ДИ (в год) {_ci(bs.get('ci_mean'), (lo['periods_per_year']))}; издержки "
                       f"{_f(lo['cost_drag_top_per_year'], 4)}/год; пропусков доходности в окне {lo['missing_return_share_top']:.1%}")
        subs = "; ".join(f"{s['first']}…{s['last']}: {_f(s['mean_ic'], 4)} (t {_f(s['nw_t'], 2)})" for s in st["subperiods"])
        out.append(f"* подпериоды: {subs}; доля с IC > 0: {_f(st['same_sign_share'], 2, False)}")
        out.append("* режимы: " + "; ".join(f"{k} — {_f(v['mean_ic'], 4)} (t {_f(v['nw_t'], 2)}, n {v['n']})"
                                            for k, v in st["regimes"].items()))
        inc = r.get("incremental") or {}
        out.append(f"* прирост к базовым ({', '.join(inc.get('baselines', []))}): IC остатка {_f(inc.get('residual_mean_ic'), 4)}, "
                   f"t {_f(_dig(inc, ('residual_nw', 't')), 2)}; ранговая корреляция с базовыми {inc.get('rank_corr_with_baselines')}"
                   if inc.get("applicable") else f"* прирост к базовым: {inc.get('reason')}")
        ho = r.get("holdout") or {}
        out.append(f"* дат истории (не OOS) {ho.get('seen_dates')}, проспективных {ho.get('prospective_dates')}")
        for k, c in r["criteria"]["criteria"].items():
            out.append(f"* {'да' if c['passed'] else 'нет'} — {c['label']} {c['threshold']} (значение {_f(c['value'], 4)})")
        out.append("")
    if rep.get("not_in_prereg"):
        out += [f"Файлы вне предрегистрации (не оценивались): {', '.join(rep['not_in_prereg'])}.", ""]
    out.append("Ни одно число не является вероятностью прибыли в будущем; статус каталога «promising» означает только "
               "выполнение предрегистрированных критериев на истории.")
    return "\n".join(out) + "\n"


def _ci(c, py) -> str:
    return f"[{_f(c[0] * py, 4)}; {_f(c[1] * py, 4)}]" if c else "—"
