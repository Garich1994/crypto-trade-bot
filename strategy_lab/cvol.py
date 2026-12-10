"""Пакет cvol: портфель BTC/ETH (только спот, без плеча) с управлением волатильностью — реализация определений.

Определения (данные, варианты, издержки, статистика, правило решения) — `strategy_lab/cvol_def.py`
(предрегистрация, не меняется). Движок — `strategy_lab/portfolio.py` (как в пакете pmom: решение по закрытию
даты периода, исполнение по закрытию следующего бара, дрейф весов, издержки на оборот). Здесь:

* загрузчик BTCUSDT/ETHUSDT из кэша pmom (хеши файлов сверяются с manifest.json, разбор `pmom.parse_klines`);
* EWMA-волатильность портфеля 50/50 — только по строкам панели ≤ t (проверка `portfolio.check_no_lookahead`);
* варианты: покупка и удержание, равные веса с ежемесячной ребалансировкой, управление волатильностью (VT);
* метрики, кризисы, календарные годы, парный блочный бутстреп разности рядов, DSR, правило решения.

Ордеров нет, сеть не используется, деривативов и плеча нет.
"""
from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path

import numpy as np

from strategy_lab import cvol_def as D
from strategy_lab import overfit as O
from strategy_lab import portfolio as P
from strategy_lab import validation as V

METHODOLOGY = "cvol-1"
_SRC = Path(__file__).resolve().parent
DEFAULT_CACHE = Path.home() / "cp-private" / "research" / "portfolio-20261209-165422" / "data"


def code_hash() -> str:
    h = hashlib.sha256()
    for f in ("portfolio.py", "cvol.py", "cvol_def.py"):
        h.update((_SRC / f).read_bytes().replace(b"\r\n", b"\n"))
    return h.hexdigest()[:16]


def day_of(date: str) -> int:
    return int(np.datetime64(date, "D").astype(np.int64))


# ============================================================================================== данные
def load(data_dir: Path = DEFAULT_CACHE, symbols=D.SYMBOLS) -> tuple[dict, dict]:
    """Свечи D1 из кэша pmom: {символ: (дни, закрытия)} и сведения (файлы, хеши, даты). Хеши сверяются."""
    from strategy_lab import pmom as PM                  # разбор свечей — как в пакете pmom
    data_dir = Path(data_dir)
    man = json.loads((data_dir / "manifest.json").read_text(encoding="utf-8"))
    out, info = {}, {"dir": str(data_dir), "symbols": {}}
    for s in symbols:
        files = sorted((m for m in man if m.get("symbol") == s),
                       key=lambda m: int(m["file"].rsplit("-p", 1)[1].split(".")[0]))
        if not files or any(m["status"] != 200 for m in files):
            raise ValueError(f"{s}: нет файлов или HTTP ≠ 200 в manifest.json")
        if any(not m["url"].startswith("https://data-api.binance.vision/") for m in files):
            raise ValueError(f"{s}: файл не с data-api.binance.vision — источник не разрешён пакетом")
        PM._verify(data_dir, files)
        pages = [json.loads((data_dir / m["file"]).read_bytes()) for m in files]
        d, c, _ = PM.parse_klines(pages, min(m["fetched_ms"] for m in files))
        if len(PM.segments(d)) != 1:
            raise ValueError(f"{s}: ряд разорван (разрыв > 7 дней) — пакет рассчитан на непрерывный ряд")
        out[s] = (d, c)
        info["symbols"][s] = {"files": [m["file"] for m in files], "sha256": [m["sha256"] for m in files],
                              "bars": int(len(d)), "first": P._iso_day(d[0]), "last": P._iso_day(d[-1])}
    return out, info


def build_panel(series: dict, *, end: str = D.EVAL_END) -> P.Panel:
    """Панель BTC/ETH с издержками на сторону: base 0.30 %, stress 0.60 % (cvol_def.COSTS)."""
    names = list(series)
    cost = {sc: {a: (series[a][0], np.full(len(series[a][0]), v)) for a in names}
            for sc, v in (("base", D.COSTS["one_way"]), ("stress", D.COSTS["stress_one_way"]))}
    return P.build_panel(series, cost=cost, groups={a: "crypto" for a in names}, end_day=day_of(end))


def eval_start(panel: P.Panel, date: str = D.EVAL_START) -> int:
    return int(np.searchsorted(panel.days, day_of(date)))


# ============================================================================================== волатильность
def portfolio_logret(panel: P.Panel) -> np.ndarray:
    """Дневная лог-доходность портфеля 50/50 (ежедневно ребалансируемого); строка 0 — NaN."""
    r = panel.ret.mean(axis=1)
    out = np.log1p(r)
    out[0] = np.nan
    return out


def ewma_sigma(panel: P.Panel, lam: float, *, init_bars: int = D.VOL_INIT_BARS,
               ann_days: int = D.ANN_DAYS) -> np.ndarray:
    """Годовая EWMA-волатильность σ_t: σ²_t = λσ²_{t−1} + (1−λ)r_t², старт — средний квадрат первых init_bars
    доходностей (строки 1..init_bars). Значение в t зависит только от строк ≤ t; до старта — NaN."""
    key = ("ewma_sigma", float(lam), int(init_bars), int(ann_days))
    if key in panel.cache:
        return panel.cache[key]
    r = portfolio_logret(panel)
    T = len(r)
    s2 = np.full(T, np.nan)
    if T > init_bars:
        v = float(np.mean(r[1:init_bars + 1] ** 2))
        s2[init_bars] = v
        for t in range(init_bars + 1, T):
            v = lam * v + (1.0 - lam) * r[t] * r[t]
            s2[t] = v
    sig = np.sqrt(s2 * ann_days)
    panel.cache[key] = sig
    return sig


def vt_share(sigma: float, target: float) -> float:
    """Доля риска s = min(1, target/σ); при неизвестной σ — 0 (вне рынка, без плеча)."""
    if not (sigma is not None and math.isfinite(sigma) and sigma > 0):
        return 0.0
    return float(min(1.0, target / sigma))


# ============================================================================================== варианты
def variant(name: str) -> dict:
    for v in D.VARIANTS:
        if v["name"] == name:
            return v
    raise KeyError(name)


def target_fn(v: dict, assets: list):
    """Функция целей (panel, t) -> веса (N,) для варианта; читает только строки ≤ t."""
    n = len(assets)
    if v["kind"] == "equal_weight":
        return lambda panel, t: np.full(n, 1.0 / n)
    if v["kind"] == "vol_target":
        tgt, lam = float(v["target"]), float(v["lam"])

        def fn(panel, t):
            s = vt_share(float(ewma_sigma(panel, lam)[t]), tgt)
            return np.full(n, s / n)
        return fn
    raise ValueError(f"нет функции целей для {v['kind']}")


def simulate_variant(panel: P.Panel, v: dict, start: int, scenario: str = "base") -> tuple[P.SimResult, list]:
    if v["kind"] == "buy_hold":
        w = np.array([float(v["weights"].get(a, 0.0)) for a in panel.assets])
        dec = [(start - 1, w)]
        return P.simulate(panel, dec, start=start, scenario=scenario, stale_days=D.EXECUTION["stale_days"],
                          stale_cost_mult=D.EXECUTION["stale_cost_mult"]), dec
    return P.run(panel, target_fn(v, panel.assets), v["rebalance"], start, scenario=scenario,
                 stale_days=D.EXECUTION["stale_days"], stale_cost_mult=D.EXECUTION["stale_cost_mult"])


def lookahead_audit(panel: P.Panel, start: int) -> dict:
    out = {}
    for v in D.VARIANTS:
        if v["kind"] in ("vol_target", "equal_weight"):
            out[v["name"]] = P.check_no_lookahead(panel, target_fn(v, panel.assets), v["rebalance"], start,
                                                  n_sample=24)
    return out


# ============================================================================================== метрики
def month_end_iso(month_keys: np.ndarray) -> list[str]:
    """Ключ месяца (месяцы от 1970-01) → последний календарный день месяца (ISO)."""
    m = np.asarray(month_keys, np.int64).astype("datetime64[M]")
    return [str(x) for x in ((m + np.timedelta64(1, "M")).astype("datetime64[D]") - np.timedelta64(1, "D"))]


def monthly_series(res: P.SimResult, i: int = 0) -> tuple[list[str], np.ndarray]:
    mk, m = P.monthly(res.days, res.net[i])
    return month_end_iso(mk), m


def summarize(res: P.SimResult, n_rebalances: int | None = None, i: int = 0) -> dict:
    out = P.metrics(res.days, res.net[i], gross=res.gross[i], cost=res.cost[i], fin=res.fin[i],
                    turnover=res.turnover[i], gross_exp=res.gross_exp[i], net_exp=res.net_exp[i],
                    n_rebalances=n_rebalances, boot={"reps": D.BOOT["reps"], "seed": D.BOOT["seed"]})
    dd = out.get("max_dd")
    out["calmar"] = round(out["ann_return"] / abs(dd), 4) if dd else None
    return out


def window_stats(res: P.SimResult, d0: str, d1: str, i: int = 0) -> dict:
    """Сложная доходность, просадка внутри окна [d0, d1) и средняя доля риска."""
    m = P.window(res.days, day_of(d0), day_of(d1))
    if not m.any():
        return {"days": 0}
    x = res.net[i][m]
    return {"days": int(m.sum()), "return": round(float(np.expm1(np.log1p(x).sum())), 5),
            "max_dd": round(P.max_drawdown(x), 5), "avg_exposure": round(float(res.gross_exp[i][m].mean()), 4)}


def by_year(res: P.SimResult, i: int = 0) -> dict:
    y = np.asarray(res.days, np.int64).astype("datetime64[D]").astype("datetime64[Y]").astype(int) + 1970
    return {int(k): round(float(np.expm1(np.log1p(res.net[i][y == k]).sum())), 4) for k in np.unique(y)}


def _maxdd_rows(x: np.ndarray) -> np.ndarray:
    eq = np.cumprod(1.0 + x, axis=1)
    peak = np.maximum.accumulate(np.concatenate([np.ones((x.shape[0], 1)), eq], axis=1), axis=1)[:, 1:]
    return np.min(eq / peak - 1.0, axis=1)


def _stats_rows(x: np.ndarray, ann: float) -> dict:
    mu = x.mean(axis=1)
    sd = x.std(axis=1, ddof=1)
    with np.errstate(divide="ignore", invalid="ignore"):
        sh = np.where(sd > 0, mu / np.where(sd > 0, sd, 1.0), np.nan) * math.sqrt(ann)
    return {"sharpe": sh, "mean": mu * ann, "vol": sd * math.sqrt(ann), "max_dd": _maxdd_rows(x)}


def paired_bootstrap(a, b, *, ann: float, n_boot: int = D.BOOT["reps"], seed: int = D.BOOT["seed"],
                     level: float = D.BOOT["level"], block: float | None = None) -> dict:
    """Парный стационарный блочный бутстреп разности рядов a − b (одни и те же индексы для обоих рядов):
    ΔSharpe (годовой), Δсреднее (год), Δволатильность (год), ΔMaxDD (путь ряда). Длина блока — Politis–White
    по ряду разностей (если не задана)."""
    a = np.asarray(a, float)
    b = np.asarray(b, float)
    if a.shape != b.shape or len(a) < 12:
        return {"applicable": False, "reason": "ряды разной длины или меньше 12 наблюдений"}
    n = len(a)
    if block is None:
        block = V.optimal_block_length(a - b)["stationary"]
    idx = V.block_indices(n, n_boot, block=block, method="stationary", seed=seed)
    pa = _stats_rows(a[None, :], ann)
    pb = _stats_rows(b[None, :], ann)
    sa = _stats_rows(a[idx], ann)
    sb = _stats_rows(b[idx], ann)
    lo, hi = (1 - level) / 2, 1 - (1 - level) / 2
    out = {"applicable": True, "n": n, "block": float(block), "n_boot": n_boot, "seed": seed, "level": level,
           "ann_factor": ann}
    for k in ("sharpe", "mean", "vol", "max_dd"):
        d = sa[k] - sb[k]
        d = d[np.isfinite(d)]
        out[f"d_{k}"] = {"point": float(pa[k][0] - pb[k][0]), "a": float(pa[k][0]), "b": float(pb[k][0]),
                         "ci": [float(np.quantile(d, lo)), float(np.quantile(d, hi))],
                         "share_le_0": float(np.mean(d <= 0))}
    return out


def dsr_primary(m_primary: np.ndarray, monthly_all: dict, n_trials: int) -> dict:
    """DSR основного варианта (месячные чистые) при N = все испытания реестра и N = размер пакета."""
    srs = [O.moments(np.asarray(x, float))[0] for x in monthly_all.values() if len(x) > 2]
    var_sr = float(np.var(srs, ddof=1)) if len(srs) >= 3 else None
    ne = V.neff_series(m_primary)
    rep = V.dsr_report(m_primary, n_trials=n_trials, var_sr=var_sr, n_grid=D.N_TRIALS, t_eff=ne["n_eff"])
    rep["neff"] = ne
    rep["var_sr_variants"] = var_sr
    return rep


# ============================================================================================== решение
def decide(s: dict) -> dict:
    """Правило решения cvol_def (C1–C5). `s` — {"base": {имя: метрики}, "stress": {имя: метрики},
    "crises": {имя: {кризис: окно}}, "paired_monthly": {...}, "dsr": {...}}."""
    base, stress, cr = s["base"], s["stress"], s["crises"]
    pv, bl = D.PRIMARY, D.BASELINE
    sh = lambda d, k: (d.get(k) or {}).get("sharpe")  # noqa: E731
    ge = lambda x, y: x is not None and y is not None and x >= y  # noqa: E731
    c = {}
    c["C1_sharpe_ge_ew"] = ge(sh(base, pv), sh(base, bl))
    dd_v, dd_b = base[pv].get("max_dd"), base[bl].get("max_dd")
    c["C2_maxdd_better_10pp"] = dd_v is not None and dd_b is not None and (dd_v - dd_b) >= D.C2_MIN_DD_IMPROVEMENT
    c["C3_stress_sharpe_ge_ew"] = ge(sh(stress, pv), sh(stress, bl))
    nb = sum(1 for n in D.NEIGHBOURS if ge(sh(base, n), sh(base, bl)))
    c["C4_neighbours_ge_ew"] = nb >= D.C4_MIN_NEIGHBOURS
    c["C5_crises_ge_ew"] = all(ge(cr[pv][k].get("return"), cr[bl][k].get("return")) for k in D.CRISES)
    pm = (s.get("paired_monthly") or {}).get("d_sharpe") or {}
    ci = pm.get("ci")
    dsr = (((s.get("dsr") or {}).get("total") or {}).get("dsr"))
    supported = bool(ci and ci[0] > 0 and dsr is not None and dsr >= 0.95)
    if (not c["C1_sharpe_ge_ew"] and not c["C2_maxdd_better_10pp"]) or (ci and ci[1] < 0):
        code = "rejected"
    elif all(c.values()):
        code = "benchmark-worthy"
    else:
        code = "research-only"
    return {"code": code, "criteria": c, "neighbours_ge_ew": nb, "sharpe_improvement_supported": supported,
            "failed": [k for k, v in c.items() if not v]}


# ============================================================================================== полный расчёт
def evaluate(data_dir: Path = DEFAULT_CACHE) -> dict:
    """Все варианты (база и стресс), метрики, кризисы, годы, месячные ряды, парный бутстреп основного VT против
    EW_M (месячные и дневные). Без записи в реестр (это делает скрипт)."""
    series, info = load(data_dir)
    panel = build_panel(series)
    start = eval_start(panel)
    out = {"data": info, "panel": {"T": panel.T, "first": P._iso_day(panel.days[0]),
                                   "last": P._iso_day(panel.days[-1]), "eval_first": P._iso_day(panel.days[start]),
                                   "assets": list(panel.assets)},
           "lookahead_audit": lookahead_audit(panel, start)}
    runs, base, stress, crises, years, monthly, exposure = {}, {}, {}, {}, {}, {}, {}
    for v in D.VARIANTS:
        rb, dec = simulate_variant(panel, v, start, "base")
        rs, _ = simulate_variant(panel, v, start, "stress")
        n_reb = len([t for t, _ in dec if t >= start - 1])
        runs[v["name"]] = (rb, rs)
        base[v["name"]] = summarize(rb, n_reb)
        stress[v["name"]] = summarize(rs, n_reb)
        crises[v["name"]] = {k: window_stats(rb, a, b) for k, (a, b) in D.CRISES.items()}
        years[v["name"]] = by_year(rb)
        dates, m = monthly_series(rb)
        monthly[v["name"]] = {"dates": dates, "ret": m}
        exposure[v["name"]] = {"avg": round(float(rb.gross_exp[0].mean()), 4),
                               "min": round(float(rb.gross_exp[0].min()), 4),
                               "share_days_capped": round(float(np.mean(rb.gross_exp[0] >= 0.999)), 4)}
    pr, bl = runs[D.PRIMARY][0], runs[D.BASELINE][0]
    out.update({"base": base, "stress": stress, "crises": crises, "years": years, "exposure": exposure,
                "monthly": monthly, "runs": runs, "start": start, "panel_obj": panel})
    out["paired_monthly"] = paired_bootstrap(monthly[D.PRIMARY]["ret"], monthly[D.BASELINE]["ret"], ann=12.0)
    out["paired_daily"] = paired_bootstrap(pr.net[0], bl.net[0], ann=P._ann_factor(pr.days))
    out["paired_monthly_neighbours"] = {
        n: paired_bootstrap(monthly[n]["ret"], monthly[D.BASELINE]["ret"], ann=12.0) for n in D.NEIGHBOURS}
    return out
