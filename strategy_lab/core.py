"""CORE Portfolio Research: загрузка и стыковка данных, панель, прогон моделей A–F и HRP, метрики, добавка
относительно пассивного контроля, кризисы, режимы, сверка данных.

Определения — `strategy_lab/core_def.py` (предрегистрация, не меняется). Веса моделей — `strategy_lab/core_models.py`
(те же функции использует Alpaca Shadow). Движок — `strategy_lab/portfolio.py`. Достоверность — `strategy_lab/
validation.py` (блочный бутстреп, DSR, n_eff). Сеть не используется: данные — кэш xinst2 (Yahoo, до 2016), ответы пробы
Alpaca (sip, adjustment=all, с 2016) и файл кривой Treasury в каталоге пробы. Хеши файлов сверяются с manifest.json.
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import math
from datetime import datetime
from pathlib import Path

import numpy as np

from strategy_lab import core_def as D
from strategy_lab import core_models as CM
from strategy_lab import portfolio as P
from strategy_lab import validation as V

HOME = Path.home()
PROBE = HOME / "cp-private" / "research" / D.PROBE_DIR
SPLICE_DAY = "2016-01-04"
METHODOLOGY = "core-1"
_SRC = Path(__file__).resolve().parent


def code_hash() -> str:
    h = hashlib.sha256()
    for f in ("portfolio.py", "core.py", "core_def.py", "core_models.py", "validation.py"):
        h.update((_SRC / f).read_bytes().replace(b"\r\n", b"\n"))
    return h.hexdigest()[:16]


def day_of(s: str) -> int:
    return int(np.datetime64(s[:10], "D").astype(np.int64))


def iso(d: int) -> str:
    return str(np.datetime64(int(d), "D"))


# ============================================================================================ загрузка
def _manifest(probe: Path) -> dict:
    return {m["file"]: m for m in json.loads((probe / "data" / "manifest.json").read_text(encoding="utf-8"))}


def _read_verified(probe: Path, rel: str, man: dict) -> bytes:
    raw = (probe / "data" / rel).read_bytes()
    if hashlib.sha256(raw).hexdigest() != man[rel]["sha256"]:
        raise ValueError(f"хеш {rel} не совпадает с manifest.json")
    return raw


def load_alpaca(probe: Path = PROBE, symbols=D.UNIVERSE_CHECK, feed: str = "sip") -> dict:
    man = _manifest(probe)
    out = {}
    for s in symbols:
        rel = f"alpaca/bars/{s}-{feed}-all.json"
        if rel not in man:
            continue
        rows = json.loads(_read_verified(probe, rel, man))["bars"]
        out[s] = {"days": np.array([day_of(b["t"]) for b in rows], np.int64),
                  "close": np.array([float(b["c"]) for b in rows], float), "sha": man[rel]["sha256"][:24]}
    return out


def load_assets(probe: Path = PROBE) -> dict:
    man = _manifest(probe)
    out = {}
    for s in D.UNIVERSE_CHECK:
        rel = f"alpaca/assets/{s}.json"
        out[s] = json.loads(_read_verified(probe, rel, man)) if rel in man else {"error": "нет ответа"}
    return out


def load_yahoo(symbols=D.RISKY) -> dict:
    from strategy_lab import pmom
    return pmom.load_etf(symbols=symbols)


def load_tbill(probe: Path = PROBE) -> dict:
    """Кривая Treasury: {день: доходность «3 Mo», % годовых}."""
    man = _manifest(probe)
    rel = "treasury/daily_treasury_yield_curve_all.csv"
    txt = _read_verified(probe, rel, man).decode("utf-8-sig")
    rows = list(csv.reader(io.StringIO(txt)))
    head = [h.strip().upper() for h in rows[0]]
    j = head.index("3 MO")
    out = {}
    for r in rows[1:]:
        if len(r) > j and r[j].strip():
            out[day_of(datetime.strptime(r[0].strip(), "%m/%d/%Y").strftime("%Y-%m-%d"))] = float(r[j])
    return {"by_day": out, "sha": man[rel]["sha256"][:24]}


def splice(yahoo: dict, alpaca: dict, splice_day: str = SPLICE_DAY) -> dict:
    """Индекс полной доходности: Yahoo до splice_day включительно, далее — цепочка доходностей Alpaca."""
    sd = day_of(splice_day)
    out = {}
    for s, y in yahoo.items():
        m = y["days"] <= sd
        days, close = list(y["days"][m]), list(y["close"][m])
        a = alpaca.get(s)
        if a is not None:
            k = np.flatnonzero(a["days"] > sd)
            prev_i = np.flatnonzero(a["days"] <= sd)
            if len(prev_i) == 0:
                raise ValueError(f"{s}: у Alpaca нет свечи на {splice_day}")
            pa = a["close"][prev_i[-1]]
            for i in k:
                close.append(close[-1] * a["close"][i] / pa)
                days.append(int(a["days"][i]))
                pa = a["close"][i]
        out[s] = {"days": np.array(days, np.int64), "close": np.array(close, float)}
    return out


def cash_index(days: np.ndarray, tbill: dict) -> np.ndarray:
    """Индекс денег по датам панели: рост за (t−1, t] по ставке 3M на t−1 (последнее известное значение)."""
    by = tbill["by_day"]
    ks = np.array(sorted(by), np.int64)
    vs = np.array([by[k] for k in ks], float)
    idx = np.empty(len(days))
    idx[0] = 1.0
    for i in range(1, len(days)):
        j = np.searchsorted(ks, days[i - 1], side="right") - 1
        y = vs[j] if j >= 0 else vs[0]
        idx[i] = idx[i - 1] * (1.0 + y / 100.0) ** ((days[i] - days[i - 1]) / 365.0)
    return idx


def build(yahoo: dict, alpaca: dict, tbill: dict, *, scenario_costs=None) -> P.Panel:
    sp = splice(yahoo, alpaca)
    end = day_of(D.EVAL["end"])
    series = {s: (v["days"][v["days"] <= end], v["close"][v["days"] <= end]) for s, v in sp.items()}
    alld = np.unique(np.concatenate([d for d, _ in series.values()]))
    series[D.CASH] = (alld, cash_index(alld, tbill))
    names = list(series)
    cost = {"base": {}, "stress": {}}
    for s in names:
        d = series[s][0]
        one = 0.0 if s == D.CASH else D.COSTS["one_way"]
        st = 0.0 if s == D.CASH else D.COSTS["stress_one_way"]
        cost["base"][s] = (d, np.full(len(d), one))
        cost["stress"][s] = (d, np.full(len(d), st))
    return P.build_panel(series, cost=cost)


# ============================================================================================ модели на панели
def target_fn(model: str):
    def fn(panel: P.Panel, t: int) -> np.ndarray:
        px = panel.px[: t + 1]
        w = CM.target(model, panel.days[: t + 1], px, panel.assets, cash_col=D.CASH)
        out = np.zeros(panel.N)
        for s, v in w.items():
            out[panel.assets.index(s)] = v
        out[panel.assets.index(D.CASH)] = max(0.0, 1.0 - sum(w.values()))
        return out
    return fn


def start_index(panel: P.Panel) -> int:
    return int(np.searchsorted(panel.days, day_of(D.EVAL["start"])))


def run_model(panel: P.Panel, model: str, scenario: str = "base") -> tuple[P.SimResult, list]:
    return P.run(panel, target_fn(model), "M", start_index(panel), scenario=scenario)


def run_static(panel: P.Panel, weights: dict, scenario: str = "base") -> P.SimResult:
    """Покупка и удержание без пересмотра (одно решение перед началом окна)."""
    st = start_index(panel)
    w = np.zeros(panel.N)
    for s, v in weights.items():
        w[panel.assets.index(s)] = v
    return P.simulate(panel, [(st - 1, w)], start=st, scenario=scenario)


# ============================================================================================ метрики
def monthly_of(days, x) -> tuple[np.ndarray, np.ndarray]:
    return P.monthly(days, x)


def month_end_iso(keys: np.ndarray) -> list[str]:
    out = []
    for k in keys:
        m = np.datetime64(int(k), "M")
        out.append(str((m + 1).astype("datetime64[D]") - 1))
    return out


def series_metrics(days, net, cash_daily, *, cost=None, turnover=None, net_exp=None, cash_weight=None,
                   n_boot: int = 2000) -> dict:
    days = np.asarray(days)
    x = np.asarray(net, float)
    yrs = (int(days[-1]) - int(days[0]) + 1) / 365.25
    mk, m = monthly_of(days, x)
    _, mc = monthly_of(days, cash_daily)
    ex = m - mc
    sd = float(np.std(ex, ddof=1))
    dn = math.sqrt(float(np.mean(np.minimum(ex, 0.0) ** 2)))
    cagr = float(np.expm1(np.log1p(x).sum() / yrs))
    mdd = P.max_drawdown(x)
    bs = V.bootstrap_ci(ex, n_boot=n_boot, ann_factor=12)
    out = {"first": iso(days[0]), "last": iso(days[-1]), "months": int(len(m)), "years": round(yrs, 2),
           "cagr": cagr, "vol": float(np.std(m, ddof=1) * math.sqrt(12)),
           "sharpe": float(ex.mean() / sd * math.sqrt(12)) if sd > 0 else None,
           "sharpe_ci": bs.get("ci_sharpe_annual"), "sharpe_block": bs.get("block"),
           "sortino": float(ex.mean() * 12 / (dn * math.sqrt(12))) if dn > 0 else None,
           "max_dd": mdd, "calmar": cagr / abs(mdd) if mdd < 0 else None,
           "excess_mean_ann": float(ex.mean() * 12), "hit_months": float(np.mean(m > 0))}
    if cost is not None:
        out["cost_annual"] = float(np.sum(cost) / yrs)
    if turnover is not None:
        out["turnover_annual"] = float(np.sum(turnover) / yrs)
    if cash_weight is not None:
        out["avg_exposure"] = float(np.mean(1.0 - np.asarray(cash_weight)))
    return out


def beta(y: np.ndarray, x: np.ndarray) -> dict:
    x = np.asarray(x, float)
    y = np.asarray(y, float)
    vx = float(np.var(x, ddof=1))
    b = float(np.cov(x, y, ddof=1)[0, 1] / vx) if vx > 0 else None
    a = float((y.mean() - (b or 0) * x.mean()) * 12) if b is not None else None
    return {"beta": b, "alpha_ann": a, "corr": float(np.corrcoef(x, y)[0, 1])}


def add_on(m_model, m_ctrl, m_cash, *, n_boot: int = 2000) -> dict:
    """Добавка = модель − контроль (месячные), парный блочный бутстреп; также при равном риске (описательная
    нормировка избыточной доходности модели к волатильности контроля)."""
    m_model, m_ctrl, m_cash = (np.asarray(v, float) for v in (m_model, m_ctrl, m_cash))
    d = m_model - m_ctrl
    b = V.bootstrap_ci(d, n_boot=n_boot)
    sm, sc = float(np.std(m_model - m_cash, ddof=1)), float(np.std(m_ctrl - m_cash, ddof=1))
    k = sc / sm if sm > 0 else 1.0
    dv = (m_cash + k * (m_model - m_cash)) - m_ctrl
    bv = V.bootstrap_ci(dv, n_boot=n_boot)
    ann = lambda c: [c[0] * 12, c[1] * 12] if c else None  # noqa: E731
    return {"mean_ann": float(d.mean() * 12), "ci_ann": ann(b.get("ci_mean")), "p_le_0": b.get("p_value"),
            "block": b.get("block"), "volmatch_k": k, "volmatch_mean_ann": float(dv.mean() * 12),
            "volmatch_ci_ann": ann(bv.get("ci_mean")), "volmatch_p_le_0": bv.get("p_value"),
            "tracking_error": float(np.std(d, ddof=1) * math.sqrt(12)),
            "series": d, "series_volmatch": dv}


def dsr(x: np.ndarray, n_total: int, var_sr: float | None, n_grid: int) -> dict:
    ne = V.neff_series(x)
    rep = V.dsr_report(x, n_trials=n_total, var_sr=var_sr, n_grid=n_grid, t_eff=ne["n_eff"])
    if not rep.get("applicable"):
        return {"applicable": False, "reason": rep.get("reason")}
    return {"applicable": True, "n_eff": ne["n_eff"], "dsr_total": rep["total"]["dsr"],
            "dsr_grid": rep["grid"]["dsr"], "psr0": rep["total"]["psr0"], "sr0_total": rep["total"]["sr0"],
            "n_total": n_total, "var_sr_source": rep["var_sr_source"]}


def vol_matched_daily(net, cash_d, k) -> np.ndarray:
    return np.asarray(cash_d) + k * (np.asarray(net) - np.asarray(cash_d))


def crisis_table(days, series: dict) -> dict:
    out = {}
    for name, (a, b) in D.CRISES.items():
        m = (days > day_of(a)) & (days <= day_of(b))
        row = {}
        for k, x in series.items():
            xx = np.asarray(x)[m]
            row[k] = {"ret": float(np.expm1(np.log1p(xx).sum())) if len(xx) else None,
                      "max_dd": P.max_drawdown(xx) if len(xx) else None}
        out[name] = row
    return out


def year_table(days, series: dict) -> dict:
    yrs = np.asarray(days).astype("datetime64[D]").astype("datetime64[Y]").astype(int) + 1970
    out = {}
    for k, x in series.items():
        x = np.asarray(x)
        out[k] = {int(y): float(np.expm1(np.log1p(x[yrs == y]).sum())) for y in np.unique(yrs)}
    return out


def regime_table(mkeys, monthly: dict, spy_me: np.ndarray, spy_sma: np.ndarray, m_cash) -> dict:
    """Условные средние месячные доходности: SPY выше/ниже SMA 10 месяцев на конец ПРОШЛОГО месяца; до/с 2022."""
    above = np.r_[False, (spy_me > spy_sma)[:-1]]
    valid = np.r_[False, np.isfinite(spy_sma[:-1])]
    y2022 = np.asarray([int(str(np.datetime64(int(k), "M"))[:4]) >= 2022 for k in mkeys])
    out = {"months_above": int((above & valid).sum()), "months_below": int((~above & valid).sum()), "models": {}}
    for k, m in monthly.items():
        m = np.asarray(m)
        ex = m - m_cash

        def shp(z):
            return float(z.mean() / z.std(ddof=1) * math.sqrt(12)) if len(z) > 2 and z.std(ddof=1) > 0 else None
        out["models"][k] = {"above_mean_m": float(m[above & valid].mean()), "below_mean_m": float(m[~above & valid].mean()),
                            "pre2022_sharpe": shp(ex[~y2022]), "post2022_sharpe": shp(ex[y2022]),
                            "pre2022_ann": float(np.expm1(np.log1p(m[~y2022]).sum() * 12 / max(1, (~y2022).sum()))),
                            "post2022_ann": float(np.expm1(np.log1p(m[y2022]).sum() * 12 / max(1, y2022.sum())))}
    return out


def data_qa(yahoo: dict, alpaca: dict, tbill: dict) -> dict:
    """Сверка Yahoo и Alpaca sip (2016-01-05 … конец окна): корреляция дневных доходностей и разница годовой
    доходности; BIL (Alpaca) против ставки 3M."""
    lo, hi = day_of(SPLICE_DAY), day_of(D.EVAL["end"])
    out = {}
    for s in yahoo:
        if s not in alpaca:
            continue
        y, a = yahoo[s], alpaca[s]
        common = np.intersect1d(y["days"][(y["days"] >= lo) & (y["days"] <= hi)], a["days"])
        yc = y["close"][np.searchsorted(y["days"], common)]
        ac = a["close"][np.searchsorted(a["days"], common)]
        ry, ra = yc[1:] / yc[:-1] - 1, ac[1:] / ac[:-1] - 1
        yrs = (common[-1] - common[0]) / 365.25
        out[s] = {"days": int(len(common)), "corr": float(np.corrcoef(ry, ra)[0, 1]),
                  "ann_yahoo": float((yc[-1] / yc[0]) ** (1 / yrs) - 1), "ann_alpaca": float((ac[-1] / ac[0]) ** (1 / yrs) - 1),
                  "max_abs_diff_daily": float(np.max(np.abs(ry - ra))),
                  "days_abs_diff_gt_50bp": int(np.sum(np.abs(ry - ra) > 0.005))}
        out[s]["ann_diff"] = out[s]["ann_alpaca"] - out[s]["ann_yahoo"]
    if "BIL" in alpaca:
        a = alpaca["BIL"]
        m = (a["days"] >= lo) & (a["days"] <= hi)
        d, c = a["days"][m], a["close"][m]
        ci = cash_index(d, tbill)
        yrs = (d[-1] - d[0]) / 365.25
        out["BIL_vs_3M"] = {"ann_bil": float((c[-1] / c[0]) ** (1 / yrs) - 1),
                            "ann_3m": float((ci[-1] / ci[0]) ** (1 / yrs) - 1), "first": iso(d[0]), "last": iso(d[-1])}
        out["BIL_vs_3M"]["diff"] = out["BIL_vs_3M"]["ann_bil"] - out["BIL_vs_3M"]["ann_3m"]
    return out


def corr_table(panel: P.Panel, st: int, year: int | None = None) -> dict:
    days = panel.days[st:]
    names = [s for s in panel.assets]
    rets = panel.ret[st:]
    if year is not None:
        yrs = days.astype("datetime64[D]").astype("datetime64[Y]").astype(int) + 1970
        m = yrs == year
        days, rets = days[m], rets[m]
    mm = np.array([monthly_of(days, rets[:, j])[1] for j in range(len(names))]).T
    c = np.corrcoef(mm, rowvar=False)
    return {"names": names, "months": int(mm.shape[0]),
            "corr": [[round(float(v), 3) for v in row] for row in c]}
