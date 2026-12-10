"""Поперечные (cross-sectional) факторы акций: панели «дата × бумага», ранговый IC, Newey–West, квинтили с издержками.

Используется пакетом «SEC EDGAR и фундаментальные факторы» (docs/FUNDAMENTAL_FACTORS.md): ценовые факторы
(низкая волатильность, низкая бета) считаются по уже разрешённому кэшу дневных цен; фундаментальные — по
`strategy_lab/sec_edgar.py`, когда владелец объявит контакт для SEC.

Правила времени (без заглядывания вперёд):

* решение — на закрытии последнего торгового дня месяца D (календарь — торговые дни SPY);
* значения фактора — только по данным, известным к закрытию ПРЕДЫДУЩЕГО торгового дня (пропуск одного дня);
* доходность вперёд — от закрытия D до закрытия следующего дня решения (общая доходность: цена с поправкой на
  дивиденды и сплиты);
* в квинтильном портфеле веса между ребалансировками «дрейфуют» с ценами, оборот = Σ|целевой вес − вес после
  дрейфа|, издержки = оборот × ставка на сторону (вход из денег — оборот 1).

Ни одно число здесь не является рекомендацией или обещанием доходности.
"""
from __future__ import annotations

import csv
import json
import math
from datetime import date, datetime, timezone
from pathlib import Path

import numpy as np

from strategy_lab import stats as ST
from strategy_lab import validation as V

DAY = 86400


# =============================================================================== цены из кэша (график Yahoo)
def load_yahoo_chart(path: str | Path, *, cutoff_s: int | None = None) -> dict:
    """Файл графика Yahoo (JSON, уже скачанный) → дни, цена с поправкой только на сплиты (`close`), цена с
    поправкой на дивиденды и сплиты (`adjclose`) и сплиты. Бары дня загрузки и позже (`cutoff_s`) отбрасываются —
    они могли быть незакрытыми. Недоверенные данные: только разбор JSON и проверка чисел."""
    doc = json.loads(Path(path).read_text(encoding="utf-8"))
    r = doc["chart"]["result"][0]
    ts = r.get("timestamp") or []
    q = r["indicators"]["quote"][0]
    adj = (r["indicators"].get("adjclose") or [{}])[0].get("adjclose") or [None] * len(ts)
    cut = (cutoff_s // DAY) if cutoff_s else None
    days, close, adjc = [], [], []
    for i, t in enumerate(ts):
        d = int(t) // DAY
        if cut is not None and d >= cut:
            continue
        c, a = q["close"][i], adj[i]
        if c is None or a is None:
            continue
        c, a = float(c), float(a)
        if not (math.isfinite(c) and math.isfinite(a)) or c <= 0 or a <= 0:
            continue
        if days and d <= days[-1]:
            days[-1], close[-1], adjc[-1] = d, c, a                     # дубль дня — последний
            continue
        days.append(d)
        close.append(c)
        adjc.append(a)
    splits = []
    for s in ((r.get("events") or {}).get("splits") or {}).values():
        try:
            num, den = float(s["numerator"]), float(s["denominator"])
            if num > 0 and den > 0:
                splits.append((datetime.fromtimestamp(int(s["date"]), timezone.utc).date(), num / den))
        except (KeyError, TypeError, ValueError):
            continue
    splits.sort()
    return {"days": np.array(days, np.int64), "close": np.array(close), "adj": np.array(adjc), "splits": splits,
            "symbol": (r.get("meta") or {}).get("symbol")}


def align(series: dict[str, dict], calendar: np.ndarray, field: str = "adj", ffill: int = 5) -> np.ndarray:
    """Матрица [дни календаря × бумаги]; пропуск внутри истории бумаги заполняется прошлым значением не дольше
    `ffill` дней (доходность за такой день = 0), до начала истории — NaN."""
    names = list(series)
    m = np.full((len(calendar), len(names)), np.nan)
    pos = {int(d): i for i, d in enumerate(calendar.tolist())}
    for j, k in enumerate(names):
        s = series[k]
        for d, v in zip(s["days"].tolist(), s[field].tolist()):
            i = pos.get(int(d))
            if i is not None:
                m[i, j] = v
        last, gap = np.nan, 0
        for i in range(len(calendar)):
            if np.isfinite(m[i, j]):
                last, gap = m[i, j], 0
            elif np.isfinite(last) and gap < ffill and calendar[i] <= s["days"][-1]:
                m[i, j] = last
                gap += 1
    return m


def month_end_index(calendar: np.ndarray) -> list[int]:
    """Индексы последнего торгового дня каждого месяца (последний месяц — только если он завершён: следующий
    торговый день календаря уже в новом месяце)."""
    ym = [(_date(d).year, _date(d).month) for d in calendar.tolist()]
    return [i for i in range(len(ym) - 1) if ym[i] != ym[i + 1]]


def _date(day: int) -> date:
    return datetime.fromtimestamp(int(day) * DAY, timezone.utc).date()


def daily_returns(prices: np.ndarray) -> np.ndarray:
    r = np.full(prices.shape, np.nan)
    with np.errstate(invalid="ignore", divide="ignore"):
        r[1:] = prices[1:] / prices[:-1] - 1.0
    return r


# =============================================================================== ценовые факторы
def low_volatility(rets: np.ndarray, i: int, *, window: int = 252, min_obs: int = 200) -> np.ndarray:
    """−σ дневных доходностей за `window` дней, закончившихся на дне i−1 (пропуск дня решения)."""
    w = rets[max(1, i - window): i]
    out = np.full(rets.shape[1], np.nan)
    for j in range(rets.shape[1]):
        x = w[:, j]
        x = x[np.isfinite(x)]
        if len(x) >= min_obs:
            out[j] = -float(np.std(x, ddof=1))
    return out


def low_beta(rets: np.ndarray, mkt: np.ndarray, i: int, *, window: int = 252, min_obs: int = 200) -> np.ndarray:
    """−β к рынку (SPY) по дневным доходностям за `window` дней, закончившихся на дне i−1."""
    w = rets[max(1, i - window): i]
    m = mkt[max(1, i - window): i]
    out = np.full(rets.shape[1], np.nan)
    for j in range(rets.shape[1]):
        ok = np.isfinite(w[:, j]) & np.isfinite(m)
        if ok.sum() >= min_obs:
            x, y = m[ok], w[ok, j]
            vx = float(np.var(x, ddof=1))
            if vx > 0:
                out[j] = -float(np.cov(x, y, ddof=1)[0, 1] / vx)
    return out


def forward_returns(prices: np.ndarray, idx: list[int]) -> list[np.ndarray]:
    """Доходность от закрытия idx[k] до закрытия idx[k+1] (у последней даты решения продолжения нет — она не учитывается)."""
    out = []
    for a, b in zip(idx[:-1], idx[1:]):
        with np.errstate(invalid="ignore", divide="ignore"):
            out.append(prices[b] / prices[a] - 1.0)
    return out


# =============================================================================== оценка
def rank_ic(f: np.ndarray, r: np.ndarray, *, min_n: int = 20) -> tuple[float | None, int]:
    ok = np.isfinite(f) & np.isfinite(r)
    n = int(ok.sum())
    if n < min_n:
        return None, n
    return ST.spearman(f[ok], r[ok]), n


def nw_lags(t: int, horizon: int = 1) -> int:
    """Число лагов Newey–West: floor(4·(T/100)^(2/9)), не меньше h−1 для перекрывающихся горизонтов h."""
    return max(int(math.floor(4 * (t / 100.0) ** (2 / 9))), horizon - 1, 0)


def newey_west(x, *, lags: int | None = None, horizon: int = 1) -> dict:
    """Среднее, HAC-ошибка (Newey–West, ядро Бартлетта) и t-статистика."""
    x = np.asarray(x, float)
    x = x[np.isfinite(x)]
    t = len(x)
    if t < 3:
        return {"n": t, "mean": float(x.mean()) if t else None, "se": None, "t": None, "lags": None}
    L = nw_lags(t, horizon) if lags is None else int(lags)
    e = x - x.mean()
    s = float(np.dot(e, e) / t)
    for k in range(1, min(L, t - 1) + 1):
        s += 2 * (1 - k / (L + 1)) * float(np.dot(e[k:], e[:-k]) / t)
    s = max(s, 0.0)
    se = math.sqrt(s / t) if s > 0 else None
    return {"n": t, "mean": float(x.mean()), "se": se, "t": (float(x.mean()) / se) if se else None, "lags": L}


def p_two_sided(t: float | None) -> float | None:
    if t is None:
        return None
    return float(math.erfc(abs(t) / math.sqrt(2)))


def ic_summary(dates: list[str], ics: list[float], *, horizon: int = 1, periods_per_year: int = 12,
               subperiods: int = 3) -> dict:
    x = np.asarray(ics, float)
    n = len(x)
    if n < 3:
        return {"n": n, "note": "меньше 3 дат"}
    nw = newey_west(x, horizon=horizon)
    sd = float(x.std(ddof=1))
    icir = float(x.mean() / sd) if sd > 0 else None
    parts = []
    for k, chunk in enumerate(np.array_split(np.arange(n), subperiods)):
        if len(chunk):
            parts.append({"part": k + 1, "first": dates[chunk[0]], "last": dates[chunk[-1]], "n": int(len(chunk)),
                          "mean_ic": float(x[chunk].mean()),
                          "t_nw": newey_west(x[chunk], horizon=horizon)["t"]})
    return {"n": n, "first": dates[0], "last": dates[-1], "mean_ic": float(x.mean()), "sd_ic": sd, "icir": icir,
            "icir_annual": icir * math.sqrt(periods_per_year) if icir is not None else None,
            "t_nw": nw["t"], "nw_lags": nw["lags"], "p_two_sided": p_two_sided(nw["t"]),
            "positive_share": float(np.mean(x > 0)), "neff": V.neff_series(x), "subperiods": parts}


def quintile_of(f: np.ndarray, q: int = 5) -> np.ndarray:
    """Квинтиль 0..q−1 по возрастанию фактора (связки — по порядку бумаг, детерминированно); NaN → −1."""
    out = np.full(len(f), -1, int)
    ok = np.where(np.isfinite(f))[0]
    if len(ok) == 0:
        return out
    order = ok[np.argsort(f[ok], kind="mergesort")]
    n = len(order)
    for rank, j in enumerate(order):
        out[j] = min(q - 1, rank * q // n)
    return out


class DriftBook:
    """Портфель с дрейфом весов: оборот и издержки на каждой ребалансировке."""

    def __init__(self, cost_per_side: float):
        self.cost = float(cost_per_side)
        self.w: dict[int, float] = {}

    def step(self, target: dict[int, float], rets: dict[int, float]) -> tuple[float, float, float]:
        """(доходность до издержек, издержки, оборот) периода, начинающегося с ребалансировки к `target`."""
        keys = set(target) | set(self.w)
        turnover = float(sum(abs(target.get(k, 0.0) - self.w.get(k, 0.0)) for k in keys))
        gross = float(sum(w * rets[k] for k, w in target.items()))
        grown = {k: w * (1 + rets[k]) for k, w in target.items()}
        tot = sum(grown.values())
        self.w = {k: v / tot for k, v in grown.items()} if tot > 0 else {}
        return gross, turnover * self.cost, turnover


def quintile_backtest(dates: list[str], end_dates: list[str], panel: list[np.ndarray], fwd: list[np.ndarray], *,
                      q: int = 5, cost_per_side: float, min_n: int = 20) -> dict:
    """Верхний квинтиль (наибольшие значения фактора) равными весами против всей допустимой вселенной равными
    весами; оба — с дрейфом весов и издержками. Плюс нижний квинтиль и разность Q5−Q1 до издержек (справочно)."""
    top, uni, bot = DriftBook(cost_per_side), DriftBook(cost_per_side), DriftBook(cost_per_side)
    rows = []
    for d, de, f, r in zip(dates, end_dates, panel, fwd):
        ok = np.isfinite(f) & np.isfinite(r)
        if ok.sum() < min_n:
            continue
        fx = np.where(ok, f, np.nan)
        qq = quintile_of(fx, q)
        rr = {int(j): float(r[j]) for j in np.where(ok)[0]}
        sel_t = [int(j) for j in np.where(qq == q - 1)[0]]
        sel_b = [int(j) for j in np.where(qq == 0)[0]]
        tg, tc, tt = top.step({j: 1 / len(sel_t) for j in sel_t}, rr)
        ug, uc, ut = uni.step({j: 1 / len(rr) for j in rr}, rr)
        bg, bc, bt = bot.step({j: 1 / len(sel_b) for j in sel_b}, rr)
        rows.append({"date": d, "end": de, "n": int(ok.sum()), "n_top": len(sel_t), "top_gross": tg,
                     "top_net": tg - tc, "top_turnover": tt, "univ_gross": ug, "univ_net": ug - uc,
                     "bottom_gross": bg, "excess_net": (tg - tc) - (ug - uc), "excess_gross": tg - ug,
                     "q5_minus_q1_gross": tg - bg})
    return {"rows": rows, "cost_per_side": cost_per_side, "q": q}


def summarize_backtest(bt: dict, *, n_trials: float, seed: int = 7, n_boot: int = 2000) -> dict:
    rows = bt["rows"]
    if len(rows) < 3:
        return {"n": len(rows), "note": "меньше 3 периодов"}
    col = lambda k: np.array([r[k] for r in rows], float)  # noqa: E731
    out = {"n": len(rows), "first": rows[0]["date"], "last": rows[-1]["end"],
           "mean_turnover_top": float(col("top_turnover").mean())}
    for k in ("top_gross", "top_net", "univ_net", "excess_net", "excess_gross", "q5_minus_q1_gross"):
        b = V.bootstrap_ci(col(k), n_boot=n_boot, seed=seed, ann_factor=12)
        out[k] = {"mean": b["point"]["mean"], "ci_mean": b["ci_mean"], "sharpe_annual": b.get("sharpe_annual"),
                  "p_value_le0": b.get("p_value"), "block": b.get("block")}
    t = np.array([V._parse_time(r["end"]) for r in rows], np.int64)
    rep = V.validate_returns("top_net", t, col("top_net"), gross=col("top_gross"), turnover=col("top_turnover"),
                             n_trials=n_trials, n_boot=n_boot, seed=seed)
    out["top_net_validation"] = {"verdict": rep["verdict"], "dsr_total": (rep.get("dsr") or {}).get("total"),
                                 "neff": rep["neff"], "min_sample": rep["min_sample"]}
    ex = V.validate_returns("excess_net", t, col("excess_net"), n_trials=n_trials, n_boot=n_boot, seed=seed)
    out["excess_net_validation"] = {"verdict": ex["verdict"], "dsr_total": (ex.get("dsr") or {}).get("total"),
                                    "neff": ex["neff"], "min_sample": ex["min_sample"]}
    for k, chunk in enumerate(np.array_split(np.arange(len(rows)), 3)):
        x = col("excess_net")[chunk]
        out.setdefault("excess_net_subperiods", []).append(
            {"part": k + 1, "first": rows[chunk[0]]["date"], "last": rows[chunk[-1]]["end"], "mean": float(x.mean()),
             "t_nw": newey_west(x)["t"]})
    return out


def assets_neff(fwd: list[np.ndarray]) -> dict | None:
    """Сколько независимых бумаг в поперечном срезе: средняя попарная корреляция месячных доходностей бумаг с
    полной историей и k/(1+(k−1)ρ̄) (Kish)."""
    m = np.array(fwd)
    if m.ndim != 2:
        return None
    full = np.all(np.isfinite(m), axis=0)
    return V.neff_assets(m[:, full]) if full.sum() >= 2 else None


# =============================================================================== критерии и запись
def verdict(ic: dict, bt: dict, *, p_holm: float | None, t_min: float = 3.0) -> dict:
    """Предрегистрированные критерии (docs/FUNDAMENTAL_FACTORS.md). Даже «выполнено» — разведочный результат на
    вселенной с ошибкой выжившего: права торговли он не даёт."""
    c = {}
    c["c1_mean_ic_pos_t_nw_ge_3"] = bool(ic.get("mean_ic", 0) > 0 and (ic.get("t_nw") or 0) >= t_min)
    ci = (bt.get("excess_net") or {}).get("ci_mean")
    c["c2_excess_net_ci_lower_gt_0"] = bool(ci and ci[0] > 0)
    c["c3_ic_positive_all_subperiods"] = bool(ic.get("subperiods") and all(p["mean_ic"] > 0 for p in ic["subperiods"]))
    c["c4_holm_p_lt_0_05"] = bool(p_holm is not None and p_holm < 0.05)
    if ci and ci[1] < 0:
        code = "negative"
    elif all(c.values()):
        code = "supported_exploratory"
    else:
        code = "not_proven"
    label = {"negative": "отрицательно", "supported_exploratory": "выполнено (разведка, ошибка выжившего)",
             "not_proven": "не доказано"}[code]
    return {"code": code, "label": label, "criteria": c, "failed": [k for k, v in c.items() if not v]}


def write_panel(path: Path, dates: list[str], names: list[str], panel: list[np.ndarray], col: str = "value") -> int:
    path.parent.mkdir(parents=True, exist_ok=True)
    n = 0
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["date", "asset", col])
        for d, row in zip(dates, panel):
            for a, v in zip(names, row.tolist()):
                if v is not None and math.isfinite(v):
                    w.writerow([d, a, f"{v:.10g}"])
                    n += 1
    return n


def write_series(path: Path, rows: list[dict], key: str) -> int:
    """`date,ret`: дата — конец периода (когда доходность реализована)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["date", "ret"])
        for r in rows:
            w.writerow([r["end"], f"{r[key]:.10g}"])
    return len(rows)
