"""Пакет macro: стресс-фильтр поверх 60/40 и EW4 (предрегистрация: strategy_lab/macro_def.py; описание: docs/RESEARCH_MACRO.md).

    PY=C:/Users/apkar/crypto-trade-bot/.venv/Scripts/python.exe
    $PY scripts/research_macro.py --download            # новый каталог ~/cp-private/research/macro/macro-<время>
    $PY scripts/research_macro.py --alpaca  --root ROOT # дневные бары Alpaca (GET, iex, adjustment=all)
    $PY scripts/research_macro.py --dry-run --root ROOT # панели, проверки заглядывания вперёд; без доходностей
    $PY scripts/research_macro.py --run     --root ROOT # 6 вариантов + 2 базы, бутстреп, DSR, реестр, ряды CSV
    $PY scripts/research_macro.py --robustness --root ROOT  # после прогона, описательно: блоки 6/12, DSR баз

`--download` — только официальные источники в статусе approved (corp/sources.py): Treasury Daily Par Yield Curve
(CSV) и ставки CP Совета ФРС (DDP, пакет Rates); пауза ≥ 3 с между запросами; 403/451 — окончательно (без обходов);
сырые ответы и manifest.json (url, статус, sha256, время). FRED/ALFRED и Yahoo НЕ запрашиваются.
`--alpaca` — ключи читаются существующим загрузчиком scripts/alpaca_probe.py из ~/cp-private/alpaca.env(.txt) и не
печатаются; только GET дневных баров; заявок нет.
Ордеров нет; допуски, права, лимиты и настройки отделов не меняются.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import numpy as np  # noqa: E402

from strategy_lab import macro as M  # noqa: E402
from strategy_lab import macro_def as D  # noqa: E402
from strategy_lab import portfolio as P  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
HOME = Path.home()
OUT_BASE = HOME / "cp-private" / "research" / "macro"
VALIDATION_DIR = HOME / "cp-private" / "research" / "validation-input" / "macro"
REG_PATH = HOME / "cp-private" / "mt5" / "strategy_lab_mt5.db"
ETF_DIR = HOME / "cp-private" / "mt5" / "research" / "ext-data" / D.ETF_CACHE
PREREG_SHA = "b1390d39d857e8fa"
PREREG_COMMIT = "699b91ed04fcee06b7dea4240fa9f233b3c861bf"
CODE_FILES = ("strategy_lab/macro_def.py", "strategy_lab/macro.py", "strategy_lab/portfolio.py",
              "scripts/research_macro.py")
UA = "research-client/1.0"
PAUSE_S = 3.0
TREASURY_ALL = ("https://home.treasury.gov/resource-center/data-chart-center/interest-rates/daily-treasury-rates.csv/"
                "all/all?type=daily_treasury_yield_curve&field_tdr_date_value=all&page&_format=csv")
CP_URL = ("https://www.federalreserve.gov/datadownload/Output.aspx?rel=CP&series=593ce926936cbd64b3c79b960a792b85"
          "&lastobs=&from=01/01/2003&to=12/31/2026&filetype=csv&label=include&layout=seriescolumn&type=package")
LEDGER_KIND = "macro_filter"


def _git(*args) -> str:
    return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True, timeout=60).stdout.strip()


def _json(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, indent=1,
                      default=lambda o: o.tolist() if hasattr(o, "tolist") else str(o))


def preflight(*, code: bool = True) -> list[str]:
    why = []
    if D.definition_sha() != PREREG_SHA:
        why.append(f"хеш определения {D.definition_sha()} ≠ предрегистрации {PREREG_SHA}")
    if _git("diff", "--name-only", PREREG_COMMIT, "--", "strategy_lab/macro_def.py"):
        why.append("strategy_lab/macro_def.py изменён после коммита предрегистрации")
    if code:
        for f in CODE_FILES:
            if _git("status", "--porcelain", "--", f):
                why.append(f"{f} изменён и не закоммичен — прогон только по закоммиченному коду")
    return why


# ============================================================================================== загрузка
def _get(url: str) -> tuple[int, bytes]:
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "text/csv,*/*"})
    try:
        with urllib.request.urlopen(req, timeout=90) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def download(out: Path) -> int:
    from corp.collectors.treasury import URL as TREASURY_YEAR
    from corp.sources import check
    out.mkdir(parents=True, exist_ok=False)
    man, last = [], [0.0]

    def fetch(key: str, url: str, rel: str) -> tuple[int, bytes]:
        check(key, "collect", url)
        check(key, "store", url)
        check(key, "research", url)
        wait = PAUSE_S - (time.monotonic() - last[0])
        if wait > 0:
            time.sleep(wait)
        for attempt in range(3):                 # сервер ФРС изредка отвечает 200 с пустым телом — до 2 повторов
            if attempt:
                time.sleep(10.0)
            try:
                st, body = _get(url)
            except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
                st, body = -1, f"{type(e).__name__}: {e}".encode()
            if not (st == 200 and not body.strip()):
                break
        if st == 200 and not body.strip():
            st = -2                                                        # пустой ответ — не данные
        last[0] = time.monotonic()
        (out / rel).parent.mkdir(parents=True, exist_ok=True)
        (out / rel).write_bytes(body)
        man.append({"source": key, "file": rel, "url": url, "status": st, "bytes": len(body),
                    "sha256": hashlib.sha256(body).hexdigest(), "fetched_ms": int(time.time() * 1000)})
        print(f"{key:9} {st} {len(body):>9} B  {rel}")
        return st, body

    st, body = fetch("treasury", TREASURY_ALL, "treasury/all.csv")
    ok_all = False
    if st == 200:
        try:
            tr = M.parse_treasury([body])
            ok_all = int(tr["UST_10Y"]["days"][0]) <= M.day_of("2004-01-02")
        except Exception as e:                                                   # формат «all» не подошёл
            print(f"treasury all: разбор не удался ({type(e).__name__}: {str(e)[:120]}) — загрузка по годам")
    if st in (403, 451):
        print("treasury: доступ закрыт (403/451) — окончательно, обходов нет")
    elif not ok_all:
        for y in range(D.SOURCES["treasury"]["years"][0], D.SOURCES["treasury"]["years"][1] + 1):
            s2, _ = fetch("treasury", TREASURY_YEAR.format(year=y, kind="daily_treasury_yield_curve"),
                          f"treasury/{y}.csv")
            if s2 in (403, 451):
                print("treasury: доступ закрыт (403/451) — окончательно")
                break
    s3, _ = fetch("fed_board", CP_URL, "cp/rates.csv")
    if s3 in (403, 451):
        print("fed_board: доступ закрыт (403/451) — окончательно")
    meta = {"created_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "definition_sha": D.definition_sha(),
            "treasury_mode": "all" if ok_all else "years", "note": "недоверенные данные; FRED/ALFRED/Yahoo не запрашивались",
            "files": man}
    (out / "manifest.json").write_text(_json(meta), encoding="utf-8")
    print(f"каталог: {out}")
    return 0


def load_macro(root: Path) -> tuple[dict, dict]:
    meta = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
    files = [f for f in meta["files"] if f["status"] == 200]
    for f in files:
        if hashlib.sha256((root / f["file"]).read_bytes()).hexdigest() != f["sha256"]:
            raise ValueError(f"хеш {f['file']} не совпадает с manifest.json")
    want = "treasury/all.csv" if meta["treasury_mode"] == "all" else None
    tr_files = [f for f in files if f["source"] == "treasury" and (want is None or f["file"] == want)
                and (want is not None or f["file"] != "treasury/all.csv")]
    tr = M.parse_treasury([(root / f["file"]).read_bytes() for f in tr_files])
    cp_files = [f for f in files if f["source"] == "fed_board"]
    if not cp_files:
        raise ValueError("нет файла ставок CP")
    cp = M.parse_cp((root / cp_files[0]["file"]).read_bytes())
    info = {k: {"first": M.iso(v["days"][0]), "last": M.iso(v["days"][-1]), "n": int(len(v["days"]))}
            for k, v in {**tr, **cp}.items()}
    info["files"] = [{k: f[k] for k in ("file", "url", "sha256", "fetched_ms")} for f in files]
    return M.macro_inputs(tr, cp), info


def load_etf() -> dict:
    from strategy_lab import pmom as PM
    return PM.load_etf(ETF_DIR, symbols=D.ETF)


# ============================================================================================== Alpaca (только GET)
def alpaca(root: Path) -> int:
    import importlib.util

    from brokers.alpaca.data import AlpacaData
    from brokers.alpaca.http import AlpacaHTTP, keys_from_env
    spec = importlib.util.spec_from_file_location("alpaca_probe", ROOT / "scripts" / "alpaca_probe.py")
    probe = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(probe)
    base = HOME / "cp-private"
    env_file = base / "alpaca.env" if (base / "alpaca.env").exists() else base / "alpaca.env.txt"
    key, secret = keys_from_env({**os.environ, **probe.read_env_file(env_file)})
    d = AlpacaData(AlpacaHTTP(key, secret))
    s0 = M.day_of(D.ALPACA["start"]) * 86400
    s1 = (M.day_of(D.ALPACA["end"]) + 1) * 86400
    res = d.bars(list(D.ETF), "1d", s0, s1, adjustment=D.ALPACA["adjustment"])
    out = {"fetched_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), **{k: res[k] for k in
                                                                                ("feed", "note", "timeframe")},
           "adjustment": D.ALPACA["adjustment"], "bars": res["bars"]}
    (root / "alpaca").mkdir(parents=True, exist_ok=True)
    body = _json(out).encode("utf-8")
    (root / "alpaca" / "bars.json").write_bytes(body)
    (root / "alpaca" / "bars.sha256").write_text(hashlib.sha256(body).hexdigest(), encoding="utf-8")
    print(_json({s: len(v) for s, v in res["bars"].items()}))
    return 0


def load_alpaca(root: Path) -> dict | None:
    p = root / "alpaca" / "bars.json"
    if not p.exists():
        return None
    body = p.read_bytes()
    if hashlib.sha256(body).hexdigest() != (root / "alpaca" / "bars.sha256").read_text(encoding="utf-8").strip():
        raise ValueError("хеш alpaca/bars.json не совпадает")
    raw = json.loads(body)
    out = {}
    for s, rows in raw["bars"].items():
        rows = [r for r in rows if r.get("closed")]
        days = np.array([r["open_time_ms"] // 86_400_000 for r in rows], np.int64)
        close = np.array([r["c"] for r in rows], float)
        i0 = PM_segments(days)[-1][0] if len(days) else 0           # только последний непрерывный отрезок
        out[s] = {"days": days[i0:], "close": close[i0:], "dropped_before_gap": int(i0)}
    return out


def PM_segments(days: np.ndarray) -> list:
    from strategy_lab import pmom as PM
    return PM.segments(days, gap=7)


# ============================================================================================== прогон
def simulate_all(panel: P.Panel, mi: dict, start: int, scenarios=("base", "stress")) -> dict:
    sims = {}
    for b in D.BASELINES:
        for f in (None, *D.FILTERS):
            name = f"{b}__{f}" if f else f"{b}__base"
            for sc in scenarios:
                log = [] if sc == scenarios[0] else None
                sim, _ = P.run(panel, M.target_fn(b, f, mi, log), "M", start, scenario=sc,
                               stale_days=D.EXECUTION["stale_days"], stale_cost_mult=D.EXECUTION["stale_cost_mult"])
                sims[(name, sc)] = sim
                if log is not None:
                    sims[(name, "log")] = log
    return sims


def dry_run(root: Path) -> int:
    t0 = time.time()
    mi, info = load_macro(root)
    etf = load_etf()
    panel, extra = M.build(etf, mi)
    start = M.eval_start(panel)
    ts = P.decision_indices(panel.days, "M", start)
    checks = {}
    for b in D.BASELINES:
        for f in (None, *D.FILTERS):
            checks[f"{b}__{f or 'base'}"] = P.check_no_lookahead(panel, M.target_fn(b, f, mi), "M", start, n_sample=24)
    macro_chk = {k: M.macro_lookahead_check(panel, mi, k, ts) for k in D.FILTERS}
    avail = {k: int(sum(M.state(k, panel, int(t), mi)["available"] for t in ts)) for k in D.FILTERS}
    rep = {"stage": "dry-run", "panel": {"T": panel.T, "assets": panel.assets, "first": M.iso(panel.days[0]),
                                         "last": M.iso(panel.days[-1]), "eval_first": M.iso(panel.days[start])},
           "decisions": int(len(ts)), "indicator_available": avail, "tbill_missing_days": extra["tbill_missing_days"],
           "macro": info, "lookahead_panel": checks, "lookahead_macro": macro_chk, "seconds": round(time.time() - t0, 1)}
    (root / "dry-run.json").write_text(_json(rep), encoding="utf-8")
    print(_json({k: rep[k] for k in ("panel", "decisions", "indicator_available", "tbill_missing_days", "seconds")}))
    print("lookahead:", all(c["ok"] for c in checks.values()), all(c["ok"] for c in macro_chk.values()))
    return 0


def record_trials_once(commit: str) -> dict:
    from strategy_lab.registry import Registry
    reg = Registry(REG_PATH)
    tag = f"definition_sha={D.definition_sha()}"
    prior = [r for r in reg.trial_ledger() if r["kind"] == LEDGER_KIND and tag in (r["note"] or "")]
    if prior:
        return {"recorded": False, "ledger_id": prior[0]["entry_id"], "note": "уже записано"}
    note = (f"{D.TITLE}; {tag}; prereg {PREREG_COMMIT[:12]}; run commit {commit[:12]}; 6 вариантов "
            f"({', '.join(D.VARIANTS)}) — 3 стресс-фильтра × 2 базовых портфеля на виденной истории 2005-01…2026-11; "
            "все результаты (в т. ч. отрицательные) учтены; OOS не открывался (история виденная)")
    eid = reg.record_trials(LEDGER_KIND, D.N_TRIALS, note)
    return {"recorded": True, "ledger_id": eid}


def _write_monthly(path: Path, months: np.ndarray, m: np.ndarray) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", newline="", encoding="utf-8") as fh:
        fh.write("date,ret\n")
        for k, v in zip(months.tolist(), m.tolist()):
            fh.write(f"{M.month_end(k)},{v:.10g}\n")


def evaluate(panel: P.Panel, mi: dict, extra: dict, start: int, *, boot: bool = True) -> dict:
    sims = simulate_all(panel, mi, start)
    days = panel.days[start:]
    tb_daily = extra["tbill_daily"][start:]
    res = {}
    for b in D.BASELINES:
        for f in ("base", *D.FILTERS):
            name = f"{b}__{f}"
            res[name] = {sc: M.summarize(days, sims[(name, sc)], 0, tb_daily) for sc in ("base", "stress")}
            if f != "base":
                res[name]["state"] = M.state_stats(sims[(name, "log")], len(res[name]["base"]["months"]))
                res[name]["log"] = sims[(name, "log")]
    if boot:
        for v in D.VARIANTS:
            b = v.split("__")[0]
            fb, bb = res[v]["base"], res[f"{b}__base"]["base"]
            res[v]["boot"] = M.paired_bootstrap(fb["monthly"], bb["monthly"], fb["tbill_monthly"])
            fs, bs = res[v]["stress"], res[f"{b}__base"]["stress"]
            res[v]["stress_d_sharpe_excess"] = M._r(fs["metrics"]["sharpe_excess"] - bs["metrics"]["sharpe_excess"])
    return res


def run(root: Path) -> int:
    why = preflight()
    if why:
        print("прогон остановлен:\n  " + "\n  ".join(why))
        return 2
    from strategy_lab import validation as V
    commit = _git("rev-parse", "HEAD")
    t0 = time.time()
    mi, info = load_macro(root)
    etf = load_etf()
    panel, extra = M.build(etf, mi)
    start = M.eval_start(panel)
    res = evaluate(panel, mi, extra, start)
    rec = record_trials_once(commit)
    lab = V.registry_trials(REG_PATH)
    n_total = lab["total_trials_lower_bound"]
    srs = [float(np.mean(res[v]["base"]["monthly"]) / np.std(res[v]["base"]["monthly"], ddof=1)) for v in D.VARIANTS]
    diffs = {v: res[v]["base"]["monthly"] - res[f"{v.split('__')[0]}__base"]["base"]["monthly"] for v in D.VARIANTS}
    dsr_d = [float(np.mean(x) / np.std(x, ddof=1)) if np.std(x, ddof=1) > 0 else 0.0 for x in diffs.values()]
    var_sr, var_sr_d = float(np.var(srs, ddof=1)), float(np.var(dsr_d, ddof=1))
    months = res[D.VARIANTS[0]]["base"]["months"]
    for v in D.VARIANTS:
        x = res[v]["base"]["monthly"]
        res[v]["dsr"] = V.dsr_report(x, n_trials=n_total, var_sr=var_sr, n_grid=D.N_TRIALS,
                                     t_eff=V.neff_series(x)["n_eff"])
        d = diffs[v]
        res[v]["dsr_diff"] = V.dsr_report(d, n_trials=n_total, var_sr=var_sr_d, n_grid=D.N_TRIALS,
                                          t_eff=V.neff_series(d)["n_eff"])
        dd = res[v]["dsr_diff"]
        res[v]["decision"] = M.decide(res[v]["boot"], res[v]["stress_d_sharpe_excess"],
                                      dd["total"]["dsr"] if dd.get("applicable") else None)
    # кризисы и половины
    crises = {}
    for name, (a, z) in D.CRISES.items():
        crises[name] = {k: {"ret": M.window_return(months, res[k]["base"]["monthly"], a, z),
                            "mdd": M.window_mdd(months, res[k]["base"]["monthly"], a, z)}
                        for k in (*(f"{b}__base" for b in D.BASELINES), *D.VARIANTS)}
    halves = {}
    for a, z in D.HALVES:
        k0, k1 = (int(np.datetime64(x, "M").astype(np.int64)) for x in (a, z))
        sel = (months >= k0) & (months <= k1)
        halves[f"{a[:7]}…{z[:7]}"] = {k: {"sharpe_excess": M._r(float(M.sharpe(
            res[k]["base"]["monthly"][sel] - res[k]["base"]["tbill_monthly"][sel]))),
            "cagr": M._r(float(M.cagr(res[k]["base"]["monthly"][sel])))}
            for k in (*(f"{b}__base" for b in D.BASELINES), *D.VARIANTS)}
    # ряды для проверки достоверности: date,ret (варианты — в корне, базы и разности — в подкаталогах)
    for v in D.VARIANTS:
        _write_monthly(VALIDATION_DIR / f"{v}.csv", months, res[v]["base"]["monthly"])
        _write_monthly(VALIDATION_DIR / "diff" / f"{v}__minus_base.csv", months, diffs[v])
    for b in D.BASELINES:
        _write_monthly(VALIDATION_DIR / "controls" / f"{b}__base.csv", months, res[f"{b}__base"]["base"]["monthly"])
    _write_monthly(VALIDATION_DIR / "controls" / "TBILL.csv", months, res[D.VARIANTS[0]]["base"]["tbill_monthly"])
    alp = alpaca_compare(root, etf, mi)
    out = {"stage": "run", "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "git_commit": commit,
           "prereg_commit": PREREG_COMMIT, "definition_sha": D.definition_sha(), "code_hash": M.code_hash(),
           "methodology": M.METHODOLOGY, "macro": info, "registry": {"record": rec, "after": lab,
                                                                     "var_sr_variants": var_sr, "var_sr_diff": var_sr_d},
           "eval": {"first": M.iso(panel.days[start]), "last": M.iso(panel.days[-1]), "months": int(len(months))},
           "results": {k: {kk: (vv["metrics"] if isinstance(vv, dict) and "metrics" in vv else vv)
                           for kk, vv in r.items() if kk != "log"} for k, r in res.items()},
           "state_logs": {k: r["log"] for k, r in res.items() if "log" in r},
           "crises": crises, "halves": halves, "alpaca": alp, "validation_dir": str(VALIDATION_DIR),
           "seconds": round(time.time() - t0, 1)}
    (root / "report.json").write_text(_json(out), encoding="utf-8")
    print(_json(compact(out)))
    return 0


def robustness(root: Path) -> int:
    """ДОБАВЛЕНО ПОСЛЕ прогона, описательно, решение не меняет: (1) парный бутстреп с фиксированными блоками 6 и 12
    месяцев (Politis–White дал блок 1 — для путевых статистик вроде MaxDD это слишком коротко); (2) DSR самих
    базовых портфелей при том же N, что в report.json (чтобы отделить вклад фильтра от вклада владения активами)."""
    why = preflight()
    if why:
        print("остановлено:\n  " + "\n  ".join(why))
        return 2
    from strategy_lab import validation as V
    rep = json.loads((root / "report.json").read_text(encoding="utf-8"))
    n_total = rep["registry"]["after"]["total_trials_lower_bound"]
    mi, _ = load_macro(root)
    etf = load_etf()
    panel, extra = M.build(etf, mi)
    start = M.eval_start(panel)
    res = evaluate(panel, mi, extra, start, boot=False)
    for v in D.VARIANTS:                                               # детерминированность: те же метрики
        if abs(res[v]["base"]["metrics"]["sharpe_excess"] - rep["results"][v]["base"]["sharpe_excess"]) > 1e-9:
            raise SystemExit(f"{v}: расчёт не совпал с report.json")
    out = {"stage": "robustness (post hoc, descriptive)", "git_commit": _git("rev-parse", "HEAD"),
           "n_trials": n_total, "boot_fixed_blocks": {}, "baseline_dsr": {}}
    for v in D.VARIANTS:
        b = v.split("__")[0]
        fb, bb = res[v]["base"], res[f"{b}__base"]["base"]
        out["boot_fixed_blocks"][v] = {str(bl): {k: x for k, x in M.paired_bootstrap(
            fb["monthly"], bb["monthly"], fb["tbill_monthly"], block=float(bl)).items()
            if k in ("sharpe_excess", "sharpe", "cagr", "max_dd")} for bl in (6, 12)}
    for b in D.BASELINES:
        x = res[f"{b}__base"]["base"]["monthly"]
        d = V.dsr_report(x, n_trials=n_total, var_sr=rep["registry"]["var_sr_variants"], n_grid=D.N_TRIALS,
                         t_eff=V.neff_series(x)["n_eff"])
        out["baseline_dsr"][b] = {"dsr_total": d["total"]["dsr"], "dsr_grid": d["grid"]["dsr"],
                                  "sharpe_excess": res[f"{b}__base"]["base"]["metrics"]["sharpe_excess"]}
    (root / "robustness.json").write_text(_json(out), encoding="utf-8")
    print(_json(out))
    return 0


def compact(rep: dict) -> dict:
    out = {}
    for k, r in rep["results"].items():
        m = r["base"]
        row = {x: m.get(x) for x in ("ann_return", "ann_vol", "sharpe", "sharpe_excess", "sortino", "calmar",
                                     "max_dd", "turnover_annual", "cost_annual")}
        if "boot" in r:
            row["d_sharpe_ex"] = r["boot"]["sharpe_excess"]
            row["d_cagr"] = r["boot"]["cagr"]
            row["d_mdd"] = r["boot"]["max_dd"]
            row["stress_d_sharpe_ex"] = r["stress_d_sharpe_excess"]
            row["share_stressed"] = r["state"]["share_stressed"]
            row["switches"] = r["state"]["switches"]
            row["dsr"] = (r["dsr"].get("total") or {}).get("dsr")
            row["dsr_diff"] = (r["dsr_diff"].get("total") or {}).get("dsr")
            row["decision"] = r["decision"]["code"]
        out[k] = row
    return out


def alpaca_compare(root: Path, etf: dict, mi: dict) -> dict | None:
    """Описательно: сверка месячных доходностей Alpaca (iex, adjustment=all) и Yahoo; повтор 8 портфелей."""
    al = load_alpaca(root)
    if not al:
        return None
    cmp = {}
    k0 = int(np.datetime64(D.ALPACA["start"], "M").astype(np.int64))
    k1 = int(np.datetime64(D.ALPACA["end"], "M").astype(np.int64))
    for s in D.ETF:
        if s not in al or not len(al[s]["days"]):
            cmp[s] = {"error": "нет баров"}
            continue
        out = []
        for src in (al[s], etf[s]):
            r = np.r_[0.0, src["close"][1:] / src["close"][:-1] - 1.0]
            mk, m = P.monthly(src["days"], r)
            kf = int(np.datetime64(int(al[s]["days"][0]), "D").astype("datetime64[M]").astype(np.int64))
            sel = (mk > max(k0, kf)) & (mk <= k1)     # первый месяц Alpaca неполный — не сравнивается
            out.append(dict(zip(mk[sel].tolist(), m[sel].tolist())))
        common = sorted(set(out[0]) & set(out[1]))
        a = np.array([out[0][k] for k in common])
        y = np.array([out[1][k] for k in common])
        cmp[s] = {"months": len(common), "corr": M._r(float(np.corrcoef(a, y)[0, 1]), 5),
                  "mean_abs_diff": M._r(float(np.mean(np.abs(a - y))), 6),
                  "max_abs_diff": M._r(float(np.max(np.abs(a - y))), 6),
                  "max_diff_month": M.month_end(common[int(np.argmax(np.abs(a - y)))])[:7],
                  "first_bar": M.iso(al[s]["days"][0]), "dropped_before_gap": al[s]["dropped_before_gap"]}
    rerun = None
    if all(s in al and len(al[s]["days"]) for s in D.ETF):
        panel, extra = M.build(al, mi, start=D.ALPACA["start"])
        j = panel.assets.index("SPY")
        own = np.cumsum(np.isfinite(panel.close[:, j]))
        first = int(np.searchsorted(own, D.FILTERS["vol"]["min_obs"]))      # индикатор vol доступен
        k = P.period_key(panel.days, "M")
        start = int(np.flatnonzero(k > k[first])[0])                         # начало следующего месяца
        res = evaluate(panel, mi, extra, start, boot=False)
        rerun = {"first": M.iso(panel.days[start]), "last": M.iso(panel.days[-1]),
                 "rows": {n: {x: r["base"]["metrics"].get(x) for x in ("ann_return", "sharpe_excess", "max_dd")}
                          for n, r in res.items()}}
        for v in D.VARIANTS:
            b = v.split("__")[0]
            rerun["rows"][v]["d_sharpe_excess"] = M._r(res[v]["base"]["metrics"]["sharpe_excess"]
                                                       - res[f"{b}__base"]["base"]["metrics"]["sharpe_excess"])
    return {"compare_monthly": cmp, "rerun": rerun, "note": "описательно; IEX — одна биржа, закрытие ≠ официальному"}


def latest_root() -> Path:
    c = sorted(p for p in OUT_BASE.glob("macro-*") if p.is_dir())
    if not c:
        raise SystemExit("нет каталога загрузки — сначала --download")
    return c[-1]


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser()
    g = ap.add_mutually_exclusive_group(required=True)
    for a in ("--download", "--alpaca", "--dry-run", "--run", "--robustness"):
        g.add_argument(a, action="store_true")
    ap.add_argument("--root")
    a = ap.parse_args()
    if a.download:
        why = preflight(code=False)
        if why:
            print("остановлено:\n  " + "\n  ".join(why))
            return 2
        return download(OUT_BASE / f"macro-{time.strftime('%Y%m%d-%H%M%S', time.gmtime())}")
    root = Path(a.root) if a.root else latest_root()
    if a.alpaca:
        return alpaca(root)
    if a.dry_run:
        return dry_run(root)
    if a.robustness:
        return robustness(root)
    return run(root)


if __name__ == "__main__":
    sys.exit(main())
