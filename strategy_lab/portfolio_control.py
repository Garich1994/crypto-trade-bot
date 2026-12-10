"""Портфельный контроль (CORE и другие отделы): модель против явного контрольного ряда (Agent 6, factor lab).

Для каждого ряда каталога: CAGR, волатильность, Sharpe, Sortino, Calmar, максимальная просадка, оборот, стоимость
управления (издержки = gross − net в год и необязательная фиксированная плата `fee_bps` в год); 95 % ДИ среднего
(`validation.bootstrap_ci`); ПАРНЫЙ блочный бутстреп разницы «модель − контроль» по доходности и Sharpe на общих
датах (одни и те же блоки для обоих рядов — сохраняется их корреляция); DSR при ПОЛНОМ числе испытаний реестра
(`validation.registry_trials`, только чтение) плюс ряды каталога; эффективное число независимых рядов
(`validation.neff_assets`: похожие варианты — не независимые испытания); пометка «история, не OOS» для всех
наблюдений, решение по которым принято до начала проспективной выборки (2026-12-10T00:00Z). Матрицы случайных
портфелей (`month,rep0,…`) сводятся в распределение, и модель с тем же именем получает перцентиль в нём.

Sharpe/Sortino — без безрисковой ставки (rf = 0), годовые: × √(наблюдений в год). Только чтение.
"""
from __future__ import annotations

import fnmatch
import json
import math
import re
import time
from pathlib import Path

import numpy as np
import pandas as pd

from strategy_lab import overfit as O
from strategy_lab import validation as V
from strategy_lab.factor_lab import PROSPECTIVE_START, _epoch_s, _ts
from strategy_lab.research_io import FormatError, read_series, scan_series_dir

N_BOOT = 2000


def freq_class(dates: pd.DatetimeIndex) -> str:
    """D — дни (в т. ч. рабочие), W — недели, M — месяцы, Q — кварталы, X — иное (по медиане шага дат)."""
    if len(dates) < 2:
        return "X"
    med = float(np.median(np.diff(_epoch_s(dates)))) / 86400
    return "D" if med <= 4 else "W" if 5 <= med <= 9 else "M" if 25 <= med <= 35 else "Q" if 80 <= med <= 100 else "X"


def per_year(dates: pd.DatetimeIndex) -> float:
    """Наблюдений в год: месяц → 12, неделя → 52, квартал → 4, иначе по факту (252 или 365 — как в данных)."""
    fc = freq_class(dates)
    if fc in ("M", "W", "Q"):
        return {"M": 12.0, "W": 52.0, "Q": 4.0}[fc]
    return float(V._per_year(_epoch_s(dates), len(dates)) or 252.0) if len(dates) >= 2 else 252.0


def _aggregate(dates: pd.DatetimeIndex, r: np.ndarray, fc: str) -> pd.Series:
    """Сложить доходности в календарные периоды (W, M, Q) — для сравнения рядов разной частоты."""
    s = pd.Series(np.log1p(r), index=pd.DatetimeIndex(dates).to_period({"W": "W", "M": "M", "Q": "Q"}[fc]))
    return np.expm1(s.groupby(level=0).sum())


def align_pair(m_dates, m, c_dates, c) -> tuple[np.ndarray, np.ndarray, float, str, list]:
    """Общие наблюдения модели и контроля. Одинаковая частота — общие даты; разная — оба ряда сводятся к более
    редкой (W/M/Q) по календарным периодам. Иначе — пусто."""
    fm, fcl = freq_class(m_dates), freq_class(c_dates)
    if fm == fcl and fm != "X":
        a, b = pd.Series(m, index=m_dates), pd.Series(c, index=c_dates)
        common = a.index.intersection(b.index)
        return a.loc[common].to_numpy(float), b.loc[common].to_numpy(float), per_year(m_dates), "общие даты", \
            [str(common[0].date()), str(common[-1].date())] if len(common) else []
    order = "DWMQ"
    if fm in order and fcl in order:
        fc = max(fm, fcl, key=order.index)
        if fc == "D":
            return np.zeros(0), np.zeros(0), 252.0, "разные частоты", []
        a, b = _aggregate(m_dates, m, fc), _aggregate(c_dates, c, fc)
        common = a.index.intersection(b.index)
        return (a.loc[common].to_numpy(float), b.loc[common].to_numpy(float), {"W": 52.0, "M": 12.0, "Q": 4.0}[fc],
                f"оба ряда сведены к частоте {fc}", [str(common[0]), str(common[-1])] if len(common) else [])
    return np.zeros(0), np.zeros(0), 252.0, "частота не определена", []


def perf(r, py: float, *, gross=None, turnover=None, fee_bps: float = 0.0) -> dict:
    """Метрики ряда доходностей (доли). MaxDD — от пика кривой капитала, начиная с 1."""
    x = np.asarray(r, float)
    n = len(x)
    out = {"n": n, "per_year": py, "years": n / py if py else None}
    if n < 2:
        return {**out, "note": "меньше 2 наблюдений"}
    eq = np.cumprod(1 + x)
    g = float(eq[-1])
    yrs = n / py
    cagr = g ** (1 / yrs) - 1 if g > 0 else -1.0
    sd = float(x.std(ddof=1))
    dd = 1 - eq / np.maximum.accumulate(np.concatenate([[1.0], eq]))[1:]
    mdd = float(dd.max())
    down = float(np.sqrt(np.mean(np.minimum(x, 0.0) ** 2)))
    out.update({"total_return": g - 1, "cagr": cagr, "vol_annual": sd * math.sqrt(py),
                "sharpe_annual": float(x.mean()) / sd * math.sqrt(py) if sd > 0 else None,
                "sortino_annual": float(x.mean()) / down * math.sqrt(py) if down > 0 else None,
                "max_drawdown": mdd, "calmar": cagr / mdd if mdd > 0 else None, "mean_annual": float(x.mean()) * py})
    if turnover is not None:
        out["turnover_per_year"] = float(np.mean(turnover)) * py
    if gross is not None:
        gg = np.asarray(gross, float)
        out["gross_cagr"] = float(np.prod(1 + gg)) ** (1 / yrs) - 1 if np.prod(1 + gg) > 0 else -1.0
        out["cost_drag_per_year"] = float(np.mean(gg - x)) * py
    if fee_bps:
        xf = x - fee_bps / 1e4 / py
        gf = float(np.prod(1 + xf))
        out["fee_bps_per_year"] = fee_bps
        out["cagr_after_fee"] = gf ** (1 / yrs) - 1 if gf > 0 else -1.0
    if gross is not None or fee_bps:
        out["management_cost_per_year"] = (out.get("cost_drag_per_year") or 0.0) + fee_bps / 1e4
    return out


def paired_bootstrap(m, c, py: float, *, n_boot: int = N_BOOT, seed: int = V.SEED, level: float = V.LEVEL,
                     method: str = "stationary", block: float | None = None) -> dict:
    """Парный блочный бутстреп разницы «модель − контроль» на общих датах: годовая средняя доходность и годовой
    Sharpe. Длина блока — Politis–White по ряду разницы. p — H0 «разница ≤ 0» (центрированный бутстреп)."""
    m, c = np.asarray(m, float), np.asarray(c, float)
    n = len(m)
    if n < 8 or len(c) != n:
        return {"applicable": False, "reason": "меньше 8 общих наблюдений"}
    d = m - c
    if block is None:
        bl = V.optimal_block_length(d)
        block = bl["stationary"] if method == "stationary" else bl["circular"]
    idx = V.block_indices(n, n_boot, block=block, method=method, seed=seed)
    M, C = m[idx], c[idx]

    def sharpe(a):
        sd = a.std(axis=-1, ddof=1)
        with np.errstate(all="ignore"):
            return np.where(sd > 0, a.mean(axis=-1) / sd, np.nan) * math.sqrt(py)

    dm = (M.mean(axis=1) - C.mean(axis=1)) * py
    ds = sharpe(M) - sharpe(C)
    pm = float((m.mean() - c.mean()) * py)
    ps = float(sharpe(m) - sharpe(c))
    a = (1 - level) / 2
    q = lambda v: [float(np.nanquantile(v, a)), float(np.nanquantile(v, 1 - a))]  # noqa: E731
    return {"applicable": True, "n": n, "block": float(block), "method": method, "n_boot": n_boot, "level": level,
            "diff_mean_annual": pm, "ci_diff_mean_annual": q(dm),
            "p_mean_le_0": float((np.sum(dm - pm >= pm) + 1) / (n_boot + 1)),
            "diff_sharpe_annual": ps, "ci_diff_sharpe_annual": q(ds[np.isfinite(ds)]),
            "p_sharpe_le_0": float((np.sum(ds[np.isfinite(ds)] - ps >= ps) + 1) / (np.isfinite(ds).sum() + 1)),
            "corr_model_control": float(np.corrcoef(m, c)[0, 1]) if m.std() > 0 and c.std() > 0 else None}


def holdout_split(dates: pd.DatetimeIndex, start: str = PROSPECTIVE_START) -> np.ndarray:
    """True — наблюдение проспективное: момент решения (предыдущая точка ряда) не раньше начала выборки.
    Первая точка ряда — всегда история."""
    hs = _ts(start)
    prev = np.concatenate([[False], np.asarray(dates[:-1] >= hs)]) if len(dates) else np.zeros(0, bool)
    return prev


def replicate_summary(name: str, d: dict, models: dict) -> dict:
    """Матрица случайных портфелей: распределение годовых Sharpe и CAGR по столбцам; модель с тем же именем
    (без префикса random_ и суффикса __…) — перцентиль на частоте матрицы."""
    mat, dates = d["matrix"], d["dates"]
    py = per_year(dates)
    sh, cg = [], []
    for j in range(mat.shape[1]):
        x = mat[:, j]
        x = x[np.isfinite(x)]
        p = perf(x, py) if len(x) >= 3 else {}
        sh.append(p.get("sharpe_annual"))
        cg.append(p.get("cagr"))
    sh_a = np.array([v for v in sh if v is not None], float)
    cg_a = np.array([v for v in cg if v is not None], float)
    qs = lambda a: [float(np.quantile(a, k)) for k in (0.05, 0.5, 0.95)] if len(a) else None  # noqa: E731
    out = {"file": d["file"], "columns": int(mat.shape[1]), "rows": int(mat.shape[0]), "per_year": py,
           "first": str(dates[0].date()), "last": str(dates[-1].date()),
           "sharpe_q05_q50_q95": qs(sh_a), "cagr_q05_q50_q95": qs(cg_a)}
    base = re.sub(r"__.*$", "", re.sub(r"^random_", "", name))
    if base in models and base != name:
        md = models[base]
        fc = freq_class(dates)
        if fc in ("W", "M", "Q") and freq_class(md["dates"]) != fc:
            ms = _aggregate(md["dates"], md["net"], fc)
            rep_idx = pd.DatetimeIndex(dates).to_period(fc)
            freq = f"модель сведена к частоте матрицы ({fc})"
        else:
            ms = pd.Series(md["net"], index=md["dates"])
            rep_idx = pd.DatetimeIndex(dates)
            freq = "та же частота"
        common = ms.index.intersection(rep_idx)
        mv = ms.loc[common].to_numpy(float)
        rows = pd.Series(np.arange(len(rep_idx)), index=rep_idx).loc[common].to_numpy()
        if len(mv) >= 12:
            sub = mat[rows]
            pm = perf(mv, py)
            full = [j for j in range(sub.shape[1]) if np.isfinite(sub[:, j]).all()]
            ps = [perf(sub[:, j], py) for j in full]
            rs = np.array([p["sharpe_annual"] for p in ps if p.get("sharpe_annual") is not None], float)
            rc = np.array([p["cagr"] for p in ps], float)
            msh = pm.get("sharpe_annual")
            out["model"] = {"name": base, "frequency": freq, "common_periods": int(len(mv)), "replicates_used": len(full),
                            "sharpe_annual": msh, "cagr": pm.get("cagr"),
                            "sharpe_percentile": float(np.mean(rs < msh)) if msh is not None and len(rs) else None,
                            "cagr_percentile": float(np.mean(rc < pm["cagr"])) if len(rc) else None,
                            "note": "доля случайных портфелей с меньшим значением на тех же периодах"}
    return out


def control_report(series_dir, control, *, registry=None, trials: int | None = None, fee_bps: float = 0.0,
                   n_boot: int = N_BOOT, seed: int = V.SEED, out=None, name: str | None = None, write: bool = True,
                   holdout: str = PROSPECTIVE_START, include: list[str] | None = None,
                   exclude: list[str] | None = None) -> dict:
    """Каталог рядов + явный контрольный ряд → отчёт (JSON + таблица на русском). `include`/`exclude` — шаблоны
    имён файлов (fnmatch, например `6040__*`, `ref_*`): какие ряды каталога сравнивать с этим контролем."""
    sd = Path(series_dir)
    scan = scan_series_dir(sd)
    cp = Path(control)
    if not cp.is_file():
        cand = sd / control
        if cand.is_file():
            cp = cand
        else:
            raise FormatError(f"контрольный файл не найден: {control}")
    ctrl = read_series(cp)
    if ctrl["kind"] != "series":
        raise FormatError(f"{cp.name}: контроль должен быть одним рядом доходностей, а не «{ctrl['format']}»")
    loaded = dict(scan["loaded"])
    if cp.resolve().parent == sd.resolve():
        loaded.pop(cp.stem, None)
    skipped = sorted(k for k, v in loaded.items()
                     if (include and not any(fnmatch.fnmatch(v["file"], g) for g in include))
                     or (exclude and any(fnmatch.fnmatch(v["file"], g) for g in exclude)))
    for k in skipped:
        loaded.pop(k)
    models = {k: v for k, v in loaded.items() if v["kind"] == "series"}
    mats = {k: v for k, v in loaded.items() if v["kind"] == "matrix"}
    k_series = len(models)
    lab = None
    errors = dict(scan["errors"])
    if registry:
        try:
            lab = V.registry_trials(registry)
        except Exception as e:                                       # реестр недоступен — отчёт всё равно строится
            errors["registry"] = str(e)[:200]
    n_dir = max(int(trials or 0), k_series, 1)
    n_total = (lab["total_trials_lower_bound"] if lab else 0) + n_dir
    srs = [O.moments(v["net"])[0] for v in models.values() if len(v["net"]) > 2]
    var_sr = float(np.var(srs, ddof=1)) if len(srs) >= 3 else None
    c_py = per_year(ctrl["dates"])
    ctrl_rep = {"name": cp.stem, "file": cp.name, "format": ctrl["format"], "first": str(ctrl["dates"][0].date()),
                "last": str(ctrl["dates"][-1].date()),
                "perf": perf(ctrl["net"], c_py, gross=ctrl.get("gross"), turnover=ctrl.get("turnover"), fee_bps=0.0)}
    results = []
    for nm, d in models.items():
        dates, x = d["dates"], d["net"]
        py = per_year(dates)
        r = {"name": nm, "file": d["file"], "format": d["format"], "notes": d.get("notes", []), "n": len(x),
             "first": str(dates[0].date()), "last": str(dates[-1].date()), "per_year": py,
             "perf": perf(x, py, gross=d.get("gross"), turnover=d.get("turnover"), fee_bps=fee_bps)}
        r["bootstrap"] = V.bootstrap_ci(x, n_boot=n_boot, seed=seed, ann_factor=py)
        r["neff"] = V.neff_series(x)
        r["dsr"] = V.dsr_report(x, n_trials=n_total, var_sr=var_sr, n_grid=n_dir, t_eff=r["neff"]["n_eff"])
        b = r["bootstrap"]["point"]
        r["min_sample"] = V.min_sample(b["mean"], b["sd"], neff_ratio=r["neff"]["ratio"], per_year=py, have=len(x))
        mv, cv, ppy, how, span = align_pair(dates, x, ctrl["dates"], ctrl["net"])
        r["vs_control"] = paired_bootstrap(mv, cv, ppy, n_boot=n_boot, seed=seed)
        r["vs_control"]["alignment"] = how
        if r["vs_control"].get("applicable"):
            r["vs_control"]["first"], r["vs_control"]["last"] = span
        pro = holdout_split(dates, holdout)
        r["holdout"] = {"seen": int((~pro).sum()), "prospective": int(pro.sum()), "start": holdout}
        if pro.sum() >= 3:
            r["holdout"]["prospective_perf"] = perf(x[pro], py)
        results.append(r)
    cross = {"series": k_series}
    if k_series >= 2:
        frame = pd.concat({k: pd.Series(v["net"], index=v["dates"]) for k, v in models.items()}, axis=1)
        inner = frame.dropna()
        use, how = (inner, "общие даты всех рядов") if len(inner) >= 30 else (frame.fillna(0.0), "объединение дат, пропуск = 0")
        cross.update({"neff_assets": V.neff_assets(use.to_numpy(float)), "rows": int(len(use)), "how": how})
    reps = {k: replicate_summary(k, v, models) for k, v in mats.items()}
    rep = {"generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "kind": "portfolio_control",
           "dir": str(sd), "control": ctrl_rep, "holdout_start": holdout, "formats": scan["formats"],
           "errors": errors, "ignored": scan["ignored"], "filtered_out": skipped, "include": include, "exclude": exclude,
           "lab_trials": lab, "n_trials_dir": n_dir,
           "n_trials_total": n_total, "var_sr": var_sr, "fee_bps": fee_bps, "results": results, "cross": cross,
           "replicates": reps}
    if write:
        stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
        od = Path(out) if out else (Path.home() / "cp-private" / "research" / "validation" / f"{name or sd.name}-{stamp}")
        od.mkdir(parents=True, exist_ok=True)
        (od / "validation.json").write_text(json.dumps(V._jsonable(rep), ensure_ascii=False, indent=1), encoding="utf-8")
        (od / "validation.md").write_text(markdown(rep), encoding="utf-8")
        rep["out"] = str(od)
    return rep


# ============================================================================================ отчёт
_f = V._f


def _pc(v, nd=1, sign=True) -> str:
    return "—" if v is None else (f"{v * 100:+.{nd}f} %" if sign else f"{v * 100:.{nd}f} %")


def _share(v) -> str:
    return "—" if v is None else f"{v:.0%}"


def _ci(c, nd=3, pct=False) -> str:
    if not c:
        return "—"
    return f"[{_pc(c[0])}; {_pc(c[1])}]" if pct else f"[{_f(c[0], nd)}; {_f(c[1], nd)}]"


def markdown(rep: dict) -> str:
    c = rep["control"]
    cp = c["perf"]
    out = [f"# Портфельный контроль: {Path(rep['dir']).name}", "",
           f"Создан {rep['generated_at']}; каталог `{rep['dir']}`; контроль `{c['file']}` ({c['first']} … {c['last']}); "
           f"рядов-моделей {len(rep['results'])}.", "",
           f"**Это история, а не OOS.** Наблюдения, решение по которым принято до {rep['holdout_start']}, уже были "
           "видны при разработке; независимой проверкой будут только проспективные (столбец «проспект.»).", "",
           f"DSR — при полном числе испытаний: реестр "
           f"{rep['lab_trials']['total_trials_lower_bound'] if rep.get('lab_trials') else 'недоступен'} + рядов каталога "
           f"{rep['n_trials_dir']} = **{rep['n_trials_total']}**.", "",
           "## Сводка", "",
           "| ряд | набл. (проспект.) | CAGR | вол. | Sharpe | Sortino | Calmar | MaxDD | оборот/год | стоимость управления/год | "
           "модель − контроль: доходность/год [95 % ДИ] | Sharpe [95 % ДИ] | DSR | n_eff |",
           "|---|---|---|---|---|---|---|---|---|---|---|---|---|---|",
           f"| **контроль: {c['name']}** | {cp['n']} | {_pc(cp.get('cagr'))} | {_pc(cp.get('vol_annual'), sign=False)} | "
           f"{_f(cp.get('sharpe_annual'), 2)} | {_f(cp.get('sortino_annual'), 2)} | {_f(cp.get('calmar'), 2)} | "
           f"{_pc(cp.get('max_drawdown'), sign=False)} | {_f(cp.get('turnover_per_year'), 2, False)} | "
           f"{_pc(cp.get('management_cost_per_year'), 2)} | — | — | — | — |"]
    for r in rep["results"]:
        p, v = r["perf"], r["vs_control"]
        d = (r.get("dsr") or {}).get("total") or {}
        out.append(f"| {r['name']} | {r['n']} ({r['holdout']['prospective']}) | {_pc(p.get('cagr'))} | "
                   f"{_pc(p.get('vol_annual'), sign=False)} | {_f(p.get('sharpe_annual'), 2)} | {_f(p.get('sortino_annual'), 2)} | "
                   f"{_f(p.get('calmar'), 2)} | {_pc(p.get('max_drawdown'), sign=False)} | {_f(p.get('turnover_per_year'), 2, False)} | "
                   f"{_pc(p.get('management_cost_per_year'), 2)} | "
                   + (f"{_pc(v['diff_mean_annual'])} {_ci(v['ci_diff_mean_annual'], pct=True)} | "
                      f"{_f(v['diff_sharpe_annual'], 2)} {_ci(v['ci_diff_sharpe_annual'], 2)} | "
                      if v.get("applicable") else f"{v.get('reason')} | — | ")
                   + f"{_f(d.get('dsr'), 3, False)} | {_f(r['neff']['n_eff'], 0, False)} |")
    out += ["", "Sharpe, Sortino — годовые, без безрисковой ставки; стоимость управления — издержки (gross − net) в год"
            + (f" плюс фиксированная плата {rep['fee_bps']} б.п./год" if rep.get("fee_bps") else "")
            + "; разница с контролем — парный стационарный блочный бутстреп на общих датах (длина блока Politis–White); "
            "n_eff — эффективное число независимых наблюдений ряда.", ""]
    cr = rep.get("cross") or {}
    na = cr.get("neff_assets")
    if na:
        out.append(f"Эффективное число независимых рядов: {na['n_eff_kish']:.1f} из {na['k']} (средняя ρ = "
                   f"{na['mean_pair_corr']:+.2f}; по собственным числам {na['n_eff_eigen']:.1f}; {cr['how']}, {cr['rows']} "
                   "строк). Похожие варианты — не независимые подтверждения.")
        out.append("")
    if rep.get("replicates"):
        out += ["## Случайные портфели (матрицы)", "", "| файл | столбцов | период | Sharpe 5/50/95 % | CAGR 5/50/95 % | "
                "модель: Sharpe (перцентиль) | CAGR (перцентиль) |", "|---|---|---|---|---|---|---|"]
        for k, s in rep["replicates"].items():
            sq, cq = s.get("sharpe_q05_q50_q95"), s.get("cagr_q05_q50_q95")
            m = s.get("model") or {}
            out.append(f"| {s['file']} | {s['columns']} | {s['first']} … {s['last']} | "
                       f"{' / '.join(_f(v, 2) for v in sq) if sq else '—'} | {' / '.join(_pc(v) for v in cq) if cq else '—'} | "
                       + (f"{m['name']}: {_f(m['sharpe_annual'], 2)} ({_share(m['sharpe_percentile'])}) | {_pc(m['cagr'])} "
                          f"({_share(m['cagr_percentile'])}) |" if m else "— | — |"))
        out.append("")
    out += ["## Форматы файлов", ""]
    out += [f"* {k}: {v}" for k, v in sorted(rep["formats"].items())]
    if rep.get("errors"):
        out += ["", "**Не прочитаны:**"] + [f"* {k}: {v}" for k, v in sorted(rep["errors"].items())]
    if rep.get("ignored"):
        out += ["", f"Не CSV (пропущены): {', '.join(rep['ignored'])}."]
    if rep.get("filtered_out"):
        out += ["", f"Не сравнивались с этим контролем (фильтр include/exclude): {', '.join(rep['filtered_out'])}."]
    out += ["", "Ни одно число не является вероятностью прибыли в будущем."]
    return "\n".join(out) + "\n"
