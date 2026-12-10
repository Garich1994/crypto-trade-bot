"""Пакет «SEC EDGAR и фундаментальные факторы» (docs/FUNDAMENTAL_FACTORS.md) — без ордеров, ключей брокеров и сети,
кроме SEC по решению владельца.

    PY=C:/Users/apkar/crypto-trade-bot/.venv/Scripts/python.exe
    $PY scripts/factor_study.py status                    # настроен ли User-Agent для SEC, есть ли отказ (без вывода строки)
    $PY scripts/factor_study.py fetch-sec                 # только после решения владельца: ≤ 31 запроса, ≤ 2 в секунду
    $PY scripts/factor_study.py run --package price --record   # ценовые факторы (кэш цен), один официальный прогон
    $PY scripts/factor_study.py run --package sec --record     # фундаментальные — когда кэш companyfacts собран

Цены — только уже скачанный кэш ~/cp-private/mt5/research/ext-data/xinst2-20261209-141224 (новых загрузок нет).
Выходы: панели `date,asset,value` и доходности вперёд `date,asset,ret` — ~/cp-private/research/factors/sec/;
чистая месячная доходность верхнего квинтиля `date,ret` — ~/cp-private/research/validation-input/sec/;
испытания — в реестр ~/cp-private/mt5/strategy_lab_mt5.db (`Registry.record_trials`).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import numpy as np  # noqa: E402

from strategy_lab import fundamental_factors as F  # noqa: E402
from strategy_lab import sec_edgar as S  # noqa: E402
from strategy_lab import stats as ST  # noqa: E402
from strategy_lab import validation as V  # noqa: E402

HOME = Path(os.path.expanduser("~"))
PRIV = HOME / "cp-private"
PRICE_CACHE = PRIV / "mt5" / "research" / "ext-data" / "xinst2-20261209-141224"
OUT = PRIV / "research" / "factors" / "sec"
OUT_VALID = PRIV / "research" / "validation-input" / "sec"
REGISTRY = PRIV / "mt5" / "strategy_lab_mt5.db"

#: 30 акций Dow Jones — состав на ноябрь 2024 (нынешние члены индекса → ошибка выжившего, см. документ).
UNIVERSE = ("AAPL", "AMGN", "AMZN", "AXP", "BA", "CAT", "CRM", "CSCO", "CVX", "DIS", "GS", "HD", "HON", "IBM", "JNJ",
            "JPM", "KO", "MCD", "MMM", "MRK", "MSFT", "NKE", "NVDA", "PG", "SHW", "TRV", "UNH", "V", "VZ", "WMT")
MARKET = "SPY"

#: Предрегистрация (менять нельзя после прогона: хеш определения записывается в отчёт и в реестр).
DEFINITION = {
    "title": "SEC EDGAR и фундаментальные факторы — первый пакет (Dow 30, месяц)",
    "universe": {"assets": list(UNIVERSE), "rule": "30 акций Dow Jones, состав на ноябрь 2024",
                 "survivorship": "нынешние члены индекса за всю историю — ошибка выжившего и отбора задним числом"},
    "calendar": "торговые дни SPY; решение — закрытие последнего торгового дня месяца",
    "history_start": "2003-01-01",
    "period": "решения — с первого конца месяца после 253 торговых дней истории (с 2003-01-01) до последнего "
              "завершённого месяца; как и в пакете xinst2, история до 2003 года не используется",
    "horizon_months": 1, "rebalance": "ежемесячно", "skip_days": 1, "min_cross_section": 20, "quantiles": 5,
    "cost_per_side": 0.0011, "cost_note": "сборы 0.01 % + спред/проскальзывание 0.10 % на сторону (как us_stocks)",
    "stress_cost_mult": 2.0,
    "packages": {
        "price": {"factors": {"low_vol": "−σ дневных доходностей за 252 дня (≥ 200), до дня D−1",
                              "low_beta": "−β к SPY по дневным доходностям за 252 дня (≥ 200), до дня D−1"},
                  "trials": 2},
        "sec": {"factors": {"gp_assets": "валовая прибыль (год) / активы на конец того же года",
                            "roa": "чистая прибыль (год) / активы на конец года",
                            "roe": "чистая прибыль (год) / капитал на конец года (капитал > 0)",
                            "low_leverage": "−(обязательства / капитал), последний баланс (капитал > 0)",
                            "rev_growth": "выручка (год) / выручка (предыдущий год) − 1",
                            "fcf_yield": "(операционный поток − капзатраты) (год) / капитализация",
                            "book_to_market": "капитал (последний баланс) / капитализация (капитал > 0)",
                            "earnings_yield": "чистая прибыль (год) / капитализация"},
                "trials": 8, "pit": "первое поданное значение периода; известно с filed + 1 день; решение по D−1"},
    },
    "criteria": {"c1": "средний ранговый IC > 0 и t(Newey–West) ≥ 3.0",
                 "c2": "95 % ДИ (блочный бутстреп) средней чистой месячной разницы «верхний квинтиль − вселенная» > 0",
                 "c3": "средний IC > 0 во всех трёх равных подпериодах",
                 "c4": "p (двусторонний, t NW) с поправкой Холма по испытаниям пакета < 0.05",
                 "negative": "верхняя граница ДИ чистой разницы < 0",
                 "consequence": "выполнение всех — только «разведка»: проверка на вселенной без ошибки выжившего; "
                                "права торговли нет"},
    "trial_budget": 10,
}


def definition_sha() -> str:
    return hashlib.sha256(json.dumps(DEFINITION, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:16]


def _iso_day(day: int) -> str:
    return F._date(day).isoformat()


# =============================================================================== данные цен
def load_prices(cache: Path = PRICE_CACHE) -> dict:
    """Кэш графиков Yahoo с проверкой хешей manifest.json; бары дня загрузки отбрасываются."""
    man = {m["file"]: m for m in json.loads((cache / "manifest.json").read_text(encoding="utf-8"))}
    out, problems = {}, []
    for sym in UNIVERSE + (MARKET,):
        rel = f"us_stocks/{sym}.json" if sym != MARKET else f"us_etf/{sym}.json"
        m = man.get(rel)
        p = cache / rel
        if not m or not p.is_file():
            problems.append(f"{sym}: нет файла/записи manifest")
            continue
        if hashlib.sha256(p.read_bytes()).hexdigest() != m["sha256"]:
            problems.append(f"{sym}: хеш не совпадает с manifest")
            continue
        out[sym] = F.load_yahoo_chart(p, cutoff_s=int(m["fetched_ms"]) // 1000)
    return {"series": out, "problems": problems}


def price_frame(series: dict) -> dict:
    start = int(np.datetime64(DEFINITION["history_start"], "D").astype(np.int64))
    cal = series[MARKET]["days"]
    cal = cal[cal >= start]
    names = [s for s in UNIVERSE if s in series]
    P = F.align({k: series[k] for k in names}, cal, "adj")
    C = F.align({k: series[k] for k in names}, cal, "close")
    spy = F.align({MARKET: series[MARKET]}, cal, "adj")[:, 0]
    idx = [i for i in F.month_end_index(cal) if i >= 253]
    return {"cal": cal, "names": names, "P": P, "C": C, "R": F.daily_returns(P), "M": F.daily_returns(spy),
            "idx": idx, "dates": [_iso_day(cal[i]) for i in idx[:-1]], "ends": [_iso_day(cal[i]) for i in idx[1:]],
            "fwd": F.forward_returns(P, idx)}


# =============================================================================== панели факторов
def price_panels(fr: dict) -> dict:
    R, M = fr["R"], fr["M"]
    return {"low_vol": [F.low_volatility(R, i) for i in fr["idx"][:-1]],
            "low_beta": [F.low_beta(R, M, i) for i in fr["idx"][:-1]]}


def sec_panels(fr: dict, series: dict, facts_dir: Path) -> tuple[dict, dict]:
    tick = json.loads((facts_dir / "company_tickers.json").read_text(encoding="utf-8"))
    cik = S.ticker_map(tick)
    comp, missing = {}, []
    for a in fr["names"]:
        p = facts_dir / f"companyfacts-CIK{cik.get(a, 0):010d}.json"
        if a not in cik or not p.is_file():
            missing.append(a)
            continue
        comp[a] = S.company_from_facts(json.loads(p.read_text(encoding="utf-8")))
    panels = {k: [] for k in S.FUND_FACTORS}
    cov = {k: 0 for k in S.FUND_FACTORS}
    for i in fr["idx"][:-1]:
        d_prev = F._date(fr["cal"][i - 1])                      # всё — по состоянию на день D−1
        rows = {k: np.full(len(fr["names"]), np.nan) for k in S.FUND_FACTORS}
        for j, a in enumerate(fr["names"]):
            if a not in comp:
                continue
            f = S.fundamentals_asof(comp[a], d_prev)
            px = fr["C"][i - 1, j]
            mcap = S.market_cap(px, f["shares"], f["shares_end"], series[a]["splits"]) if np.isfinite(px) else None
            for k, v in S.factor_values(f, mcap).items():
                if v is not None and np.isfinite(v):
                    rows[k][j] = v
                    cov[k] += 1
        for k in S.FUND_FACTORS:
            panels[k].append(rows[k])
    return panels, {"missing_assets": missing, "values": cov}


# =============================================================================== оценка пакета
def evaluate(fr: dict, panels: dict, *, n_trials: float) -> dict:
    res = {}
    for name, panel in panels.items():
        ics, ic_dates = [], []
        for d, f, r in zip(fr["dates"], panel, fr["fwd"]):
            ic, _n = F.rank_ic(f, r, min_n=DEFINITION["min_cross_section"])
            if ic is not None:
                ics.append(ic)
                ic_dates.append(d)
        ic = F.ic_summary(ic_dates, ics)
        bt = F.quintile_backtest(fr["dates"], fr["ends"], panel, fr["fwd"], q=DEFINITION["quantiles"],
                                 cost_per_side=DEFINITION["cost_per_side"], min_n=DEFINITION["min_cross_section"])
        bt2 = F.quintile_backtest(fr["dates"], fr["ends"], panel, fr["fwd"], q=DEFINITION["quantiles"],
                                  cost_per_side=DEFINITION["cost_per_side"] * DEFINITION["stress_cost_mult"],
                                  min_n=DEFINITION["min_cross_section"])
        sm = F.summarize_backtest(bt, n_trials=n_trials) if len(bt["rows"]) >= 3 else {"n": len(bt["rows"])}
        sm2 = F.summarize_backtest(bt2, n_trials=n_trials) if len(bt2["rows"]) >= 3 else {}
        res[name] = {"ic": ic, "backtest": sm, "stress_excess_net": sm2.get("excess_net"), "rows": bt["rows"]}
    names = list(res)
    adj = ST.holm([res[k]["ic"].get("p_two_sided") for k in names])
    for k, p in zip(names, adj):
        res[k]["p_holm"] = p
        res[k]["verdict"] = F.verdict(res[k]["ic"], res[k]["backtest"], p_holm=p)
    return res


def write_outputs(pkg: str, fr: dict, panels: dict, res: dict) -> dict:
    files = {}
    n = F.write_panel(OUT / "fwd_ret_1m.csv", fr["dates"], fr["names"], fr["fwd"], col="ret")
    files["fwd_ret_1m.csv"] = n
    for k, panel in panels.items():
        files[f"{pkg}_{k}.csv"] = F.write_panel(OUT / f"{pkg}_{k}.csv", fr["dates"], fr["names"], panel)
        files[f"validation-input/{pkg}_{k}_top_quintile_net.csv"] = F.write_series(
            OUT_VALID / f"{pkg}_{k}_top_quintile_net.csv", res[k]["rows"], "top_net")
    return files


def _f(v, nd=3):
    return "—" if v is None else f"{v:+.{nd}f}"


def markdown(rep: dict) -> str:
    L = [f"# Пакет факторов «{rep['package']}» — {rep['created']}", "",
         f"Определение {rep['definition_sha']} (предрегистрация в docs/FUNDAMENTAL_FACTORS.md). Испытаний в реестре "
         f"до прогона: {rep['registry_trials_before']}; DSR — при {rep['n_trials_dsr']}.", "",
         "| Фактор | Дат | Средний IC | ICIR (год) | t NW (лаги) | n_eff IC | IC>0 по третям | Чистая разница/мес [95 % ДИ] | "
         "При издержках ×2 | Q5−Q1 до издержек | p Холма | Итог |", "|" + "---|" * 12]
    for k, r in rep["factors"].items():
        ic, bt = r["ic"], r["backtest"]
        ex = bt.get("excess_net") or {}
        st = r.get("stress_excess_net") or {}
        ci = ex.get("ci_mean")
        thirds = " / ".join(_f(p["mean_ic"]) for p in ic.get("subperiods", []))
        L.append(f"| {k} | {ic.get('n')} | {_f(ic.get('mean_ic'))} | {_f(ic.get('icir_annual'), 2)} | "
                 f"{_f(ic.get('t_nw'), 2)} ({ic.get('nw_lags')}) | {(ic.get('neff') or {}).get('n_eff', 0):.0f} | "
                 f"{thirds} | {_f(ex.get('mean'), 4)} [{_f(ci[0], 4) if ci else '—'}; {_f(ci[1], 4) if ci else '—'}] | "
                 f"{_f(st.get('mean'), 4)} | {_f((bt.get('q5_minus_q1_gross') or {}).get('mean'), 4)} | "
                 f"{_f(r.get('p_holm'), 3)} | {r['verdict']['label']} |")
    L += ["", f"Независимых бумаг в срезе (Kish, по месячным доходностям): {rep.get('assets_neff')}", "",
          "Вселенная — нынешние члены Dow Jones за всю историю: ошибка выжившего. Результат не является находкой для "
          "торговли и не даёт прав торговли."]
    return "\n".join(L) + "\n"


def cmd_run(pkg: str, record: bool) -> int:
    sha = definition_sha()
    lock = OUT / f"RUN-{pkg}-{sha}.json"
    if lock.exists():
        print(f"официальный прогон пакета {pkg} с определением {sha} уже был: {lock}")
        return 2
    data = load_prices()
    if data["problems"]:
        print("проблемы данных цен:", data["problems"])
        return 3
    fr = price_frame(data["series"])
    extra = {}
    if pkg == "price":
        panels = price_panels(fr)
    else:
        facts = S.default_cache_dir()
        if not (facts / "company_tickers.json").is_file():
            print("нет кэша SEC: нужен fetch-sec после решения владельца о контакте в User-Agent")
            return 4
        panels, extra = sec_panels(fr, data["series"], facts)
    before = V.registry_trials(REGISTRY)["total_trials_lower_bound"]
    n_new = DEFINITION["packages"][pkg]["trials"]
    res = evaluate(fr, panels, n_trials=before + n_new)
    files = write_outputs(pkg, fr, panels, res)
    rep = {"package": pkg, "created": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "definition_sha": sha,
           "definition": DEFINITION, "registry_trials_before": before, "n_trials_dsr": before + n_new,
           "assets": fr["names"], "rebalances": len(fr["dates"]), "first": fr["dates"][0], "last": fr["ends"][-1],
           "assets_neff": F.assets_neff(fr["fwd"]), "extra": extra, "files": files,
           "factors": {k: {kk: vv for kk, vv in r.items() if kk != "rows"} for k, r in res.items()}}
    stamp = time.strftime("%Y%m%d-%H%M%S")
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / f"report-{pkg}-{stamp}.json").write_text(json.dumps(V._jsonable(rep), ensure_ascii=False, indent=1),
                                                     encoding="utf-8")
    (OUT / f"report-{pkg}-{stamp}.md").write_text(markdown(rep), encoding="utf-8")
    lock.write_text(json.dumps({"stamp": stamp, "sha": sha}), encoding="utf-8")
    if record:
        from strategy_lab.registry import Registry
        reg = Registry(REGISTRY)
        verdicts = {k: r["verdict"]["code"] for k, r in res.items()}
        eid = reg.record_trials(f"factor_package_{pkg}", n_new,
                                f"Пакет факторов «{pkg}» (определение {sha}, docs/FUNDAMENTAL_FACTORS.md): "
                                f"{n_new} испытаний, Dow 30 (ошибка выжившего), месяц; итоги {verdicts}; "
                                f"отчёт report-{pkg}-{stamp}")
        for k, r in res.items():
            st = "promising" if r["verdict"]["code"] == "supported_exploratory" else "rejected"
            reg.catalog_upsert(f"factor:{pkg}:{k}:1M", family=f"factor_{k}", tf="1M",
                               rationale=DEFINITION["packages"][pkg]["factors"][k], status=st,
                               source="yahoo-cache+sec" if pkg == "sec" else "yahoo-cache", actor="factor_study",
                               reason=r["verdict"]["label"], note=f"report-{pkg}-{stamp}; ledger {eid}")
        rep["ledger_entry"] = eid
        print("реестр:", eid, V.registry_trials(REGISTRY)["total_trials_lower_bound"])
    print(markdown(rep))
    return 0


def cmd_status() -> int:
    try:
        ua = S.load_user_agent()
        print(f"User-Agent для SEC настроен владельцем (ua={S.ua_fingerprint(ua)})")
        c = S.SecClient(ua)
        b = c.blocked()
        print("отказ SEC для этого User-Agent:", b or "нет")
    except S.SecNotConfigured as e:
        print("SEC не настроен:", e)
    return 0


def cmd_fetch_sec() -> int:
    try:
        ua = S.load_user_agent()
    except S.SecNotConfigured as e:
        print("SEC не настроен:", e)
        return 4
    c = S.SecClient(ua)
    try:
        cik = S.ticker_map(c.company_tickers())
        for a in UNIVERSE:
            if a in cik:
                c.companyfacts(cik[a])
            else:
                print(f"{a}: нет CIK в company_tickers.json")
    except S.SecError as e:
        print("остановлено:", e)
        return 5
    print(f"запросов к SEC: {c.requests}; кэш: {c.cache}")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status")
    sub.add_parser("fetch-sec")
    sub.add_parser("definition")
    r = sub.add_parser("run")
    r.add_argument("--package", choices=("price", "sec"), required=True)
    r.add_argument("--record", action="store_true", help="записать испытания в реестр")
    a = ap.parse_args(argv)
    if a.cmd == "status":
        return cmd_status()
    if a.cmd == "fetch-sec":
        return cmd_fetch_sec()
    if a.cmd == "definition":
        print(definition_sha())
        print(json.dumps(DEFINITION, ensure_ascii=False, indent=1))
        return 0
    return cmd_run(a.package, a.record)


if __name__ == "__main__":
    raise SystemExit(main())
