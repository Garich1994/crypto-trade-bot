"""Портфельный моментум с ребалансировкой (предрегистрация: strategy_lab/pmom_def.py; описание: docs/RESEARCH_PORTFOLIO.md).

    C:/Users/apkar/crypto-trade-bot/.venv/Scripts/python.exe scripts/research_portfolio.py --download-crypto --out DIR
    C:/Users/apkar/crypto-trade-bot/.venv/Scripts/python.exe scripts/research_portfolio.py --dry-run --root ROOT
    C:/Users/apkar/crypto-trade-bot/.venv/Scripts/python.exe scripts/research_portfolio.py --dev --root ROOT
    C:/Users/apkar/crypto-trade-bot/.venv/Scripts/python.exe scripts/research_portfolio.py --final --root ROOT

ROOT — ~/cp-private/research/portfolio-<время> (данные в ROOT/data, отчёты в ROOT, ряды в ROOT/series).

`--download-crypto` — публичные свечи D1 всех пар к USDT (снимок exchangeInfo: TRADING и BREAK, без исключённых
по устройству актива) с публичного зеркала Binance data-api.binance.vision в НОВЫЙ пустой каталог; пауза ≥ 1.5 с
между запросами; сырые ответы, manifest.json (url, статус, sha256, время) и selection.json. Правила не
прогоняются, ключей нет, $0. Терминал MT5 не используется.
`--dry-run` — техническая проверка на реальных данных: панели, проверка решений на заглядывание вперёд, время
прогона; метрики доходности НЕ считаются и не выводятся (только размеры, число решений, время).
`--dev` — прогон 14 вариантов и контролей, метрики ТОЛЬКО на первых 70 %, выбор варианта в каждом семействе,
критерии 1–3, запись в реестр (серия, 14 исследований = 14 испытаний, журнал периодов dev). Один раз.
`--final` — повторный детерминированный расчёт (сверка с --dev), последние 30 % ТОЛЬКО для выбранных вариантов,
критерии 4–5, DSR, вердикт, ряды CSV и сводка JSON, завершение исследований в реестре (+4 внешние OOS-проверки).
Один раз. Ордеров нет; допуски, права, лимиты, настройки отдела и Alpaca не меняются.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from strategy_lab import pmom_def as D  # noqa: E402

import os  # noqa: E402
import subprocess  # noqa: E402

import numpy as np  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
UA = "Mozilla/5.0 (compatible; research-script)"
PAUSE_S = 1.5
BASE_URL = "https://data-api.binance.vision/api/v3"


def _get(url: str) -> tuple[int, bytes]:
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return r.status, r.read(40_000_000)
    except urllib.error.HTTPError as e:
        return e.code, e.read(10_000)
    except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
        return 0, str(e).encode()


def _safe(symbol: str) -> str:
    return symbol if symbol.isascii() and symbol.isalnum() else "u" + symbol.encode("utf-8").hex()


def select_symbols(exinfo: dict) -> tuple[list[str], dict[str, str]]:
    """Пары к USDT (TRADING/BREAK) без исключённых по устройству актива; причины исключения — в отчёт."""
    keep, excluded = [], {}
    for x in exinfo.get("symbols", []):
        if x.get("quoteAsset") != D.CRYPTO_QUOTE:
            continue
        s, base, status = x["symbol"], x.get("baseAsset", ""), x.get("status")
        groups = len((x.get("permissionSets") or [[]])[0])
        if status not in ("TRADING", "BREAK"):
            excluded[s] = f"status {status}"
        elif base in D.CRYPTO_EXCLUDE_BASES:
            excluded[s] = "stable/fiat/pegged/leveraged"
        elif status == "TRADING" and groups <= D.CRYPTO_TOKENIZED_MAX_GROUPS:
            excluded[s] = f"tokenized stock/ETF ({groups} groups)"
        else:
            keep.append(s)
    return sorted(keep), excluded


def download_crypto(out: Path, *, resume: bool = False) -> int:
    """resume: продолжить прерванную загрузку в том же каталоге — тот же снимок exchangeInfo и тот же отбор
    (selection.json), пары из manifest.json не загружаются повторно."""
    if resume:
        if not (out / "manifest.json").exists() or not (out / "selection.json").exists():
            print(f"[x] в {out} нет manifest.json/selection.json — продолжать нечего")
            return 2
        manifest: list[dict] = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
    else:
        if out.exists() and any(out.iterdir()):
            print(f"[x] каталог {out} не пуст — нужен новый пустой каталог")
            return 2
        out.mkdir(parents=True, exist_ok=True)
        manifest = []

    def save(rel: str, url: str, status: int, body: bytes, symbol: str | None = None):
        p = out / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(body)
        manifest.append({"file": rel, "url": url, "status": status, "bytes": len(body), "symbol": symbol,
                         "sha256": hashlib.sha256(body).hexdigest(), "fetched_ms": int(time.time() * 1000)})

    def get_retry(url: str) -> tuple[int, bytes]:
        for attempt in range(4):
            st, body = _get(url)
            if st in (418, 429) or st == 0 or st >= 500:
                time.sleep(60 * (attempt + 1))
                continue
            return st, body
        return st, body

    if resume:
        keep = json.loads((out / "selection.json").read_text(encoding="utf-8"))["keep"]
        done = {m["symbol"] for m in manifest if m.get("symbol")}
        print(f"продолжение: {len(done)} пар уже в manifest.json, осталось {len(keep) - len(done)}", flush=True)
    else:
        url = f"{BASE_URL}/exchangeInfo?permissions=SPOT"
        st, body = get_retry(url)
        save("exchangeInfo.json", url, st, body)
        if st != 200:
            print(f"[x] exchangeInfo: HTTP {st}")
            return 3
        keep, excluded = select_symbols(json.loads(body.decode("utf-8")))
        (out / "selection.json").write_text(json.dumps({"keep": keep, "excluded": excluded,
                                                        "definition_sha": D.definition_sha()}, ensure_ascii=False,
                                                       indent=1), encoding="utf-8")
        print(f"пар к USDT: {len(keep)} к загрузке, исключено {len(excluded)}", flush=True)
        done = set()
        time.sleep(PAUSE_S)
    for n, s in enumerate(keep):
        if s in done:
            continue
        start, page = 0, 0
        while True:                     # тикер может быть не ASCII (например, иероглифы) — кодируется в URL
            q = urllib.parse.urlencode({"symbol": s, "interval": "1d", "startTime": int(start), "limit": 1000})
            url = f"{BASE_URL}/klines?{q}"
            st, body = get_retry(url)
            save(f"crypto/{_safe(s)}-p{page}.json", url, st, body, symbol=s)
            time.sleep(PAUSE_S)
            if st != 200:
                print(f"[!] {s}: HTTP {st}", flush=True)
                break
            rows = json.loads(body)
            if not isinstance(rows, list) or len(rows) < 1000:
                break
            start, page = int(rows[-1][0]) + 86_400_000, page + 1
        if n % 25 == 0:
            print(f"{n + 1}/{len(keep)} {s}: {page + 1} стр.", flush=True)
            (out / "manifest.json").write_text(json.dumps(manifest, indent=1), encoding="utf-8")
    (out / "manifest.json").write_text(json.dumps(manifest, indent=1), encoding="utf-8")
    print(f"Готово: {len(manifest)} файлов в {out}")
    return 0


# ================================================================================================ прогон
PREREG_COMMIT = "dca8ba5"
PREREG_SHA = "dc0422a2d9f99282"
CODE_FILES = ("strategy_lab/pmom_def.py", "strategy_lab/pmom.py", "strategy_lab/portfolio.py",
              "scripts/research_portfolio.py")
REG_PATH = Path(os.environ.get("MT5_LAB_DB_PATH") or Path.home() / "cp-private" / "mt5" / "strategy_lab_mt5.db")
SRC = {"mt5": ("mt5:MetaQuotes-Demo", "mt5_cfd"), "etf": ("yahoo:chart", "us_etf"),
       "crypto": ("binance-vision:spot", "crypto_spot")}


def _git(*args) -> str:
    return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True, timeout=60).stdout.strip()


def preflight_common() -> list[str]:
    why = []
    if D.definition_sha() != PREREG_SHA:
        why.append(f"хеш определения {D.definition_sha()} ≠ предрегистрации {PREREG_SHA}")
    if _git("diff", "--name-only", PREREG_COMMIT, "--", "strategy_lab/pmom_def.py"):
        why.append("strategy_lab/pmom_def.py изменён после коммита предрегистрации")
    for f in CODE_FILES:
        if _git("status", "--porcelain", "--", f):
            why.append(f"{f} изменён и не закоммичен — прогон только по закоммиченному коду")
    return why


def _asset_src(panel, a: str) -> str:
    g = panel.groups.get(a)
    return "crypto" if g == "crypto" else ("mt5" if g in ("fx", "metals") else "etf")


def _symbol(a: str) -> str:
    return a.split("~")[0]


def _json(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, default=lambda o: o.tolist() if hasattr(o, "tolist") else str(o),
                      indent=1)


def independence(reg, panels: dict) -> dict:
    """Пересечения окон пакета с журналом периодов реестра (по источнику и инструментам)."""
    from strategy_lab import pmom as PM
    out = {}
    for key, (src, mkt) in SRC.items():
        syms, d0, d1 = set(), None, None
        for fam in ("A", "B", "D"):
            pan = panels[fam]
            w = PM.eval_window(pan, fam)
            for a in pan.assets:
                if _asset_src(pan, a) == key:
                    syms.add(_symbol(a))
                    d0 = w["d0"] if d0 is None else min(d0, w["d0"])
                    d1 = w["d1"] if d1 is None else max(d1, w["d1"])
        if not syms:
            continue
        ov = reg.overlaps(source=src, market=mkt, symbols=sorted(syms), start_ms=d0 * 86_400_000,
                          end_ms=(d1 + 1) * 86_400_000)
        notes = sorted({(o.get("note") or "").split("|")[-1] + ":" + o["tf"] + ":" + o["segment"] for o in ov})
        out[key] = {"symbols": len(syms), "overlapping_usage_records": len(ov),
                    "symbols_seen": len({o["symbol"] for o in ov}), "tags": notes[:40]}
    return out


REPS = D.RANDOM_REPS


def evaluate_all(root: Path, *, dev_only: bool, reps: int | None = None) -> dict:
    from strategy_lab import pmom as PM
    from strategy_lab import portfolio as P
    reps = reps or REPS
    t0 = time.time()
    built = PM.build_panels(root / "data")
    panels = built["panels"]
    vs = PM.variants()
    audit = PM.lookahead_audit(panels, vs)
    print(json.dumps({"lookahead_ok": all(a["ok"] for a in audit.values()), "sec": round(time.time() - t0)}),
          flush=True)
    runs, res = {}, {}
    for n, v in enumerate(vs):
        pan = panels[v.family]
        w = PM.eval_window(pan, v.family)
        r = PM.run_variant(pan, v, w, reps=reps, seed=D.RANDOM_SEED + n)
        runs[v.name] = (v, w, r)
        mk = PM.masks(r["base"], w)
        dev = PM.win_metrics(r["base"], 0, mk["dev"], PM.n_reb(pan, r["dec"], w, "dev"))
        res[v.name] = {"family": v.family, "params": v.params, "freq": v.freq,
                       "window": {k: P._iso_day(w[k]) for k in ("d0", "d1", "split")},
                       "dev": dev, "dev_stress": PM.win_metrics(r["stress"], 0, mk["dev"], None, boot=False),
                       "random_dev": PM.random_summary(r["random"], mk["dev"], dev.get("sharpe")),
                       "dev_subperiods": PM.sub_periods(r["base"], mk["dev"]), "dev_by_year": PM.by_year(r["base"], mk["dev"]),
                       "n_assets_panel": pan.N, "stale_events": r["base"].stale_events}
        print(json.dumps({"variant": v.name, "decisions": len(r["dec"]), "sec": round(time.time() - t0)}), flush=True)
    controls = {}
    for fam in ("A", "B", "D"):
        pan = panels[fam]
        w = PM.eval_window(pan, fam)
        cr = PM.control_runs(pan, fam, w, freqs=("M", "W"))
        for k, sim in cr.items():
            mk = PM.masks(sim, w)
            controls[f"{fam}:{k}"] = {"sim": sim, "w": w, "dev": PM.win_metrics(sim, 0, mk["dev"], None)}
    controls["BLS:ew"] = controls["B:ew"]
    return {"built": built, "audit": audit, "runs": runs, "res": res, "controls": controls,
            "elapsed_s": round(time.time() - t0)}


def select(res: dict, controls: dict) -> dict:
    sel = {}
    for fam in D.FAMILIES:
        names = [n for n, r in res.items() if r["family"] == fam]
        best = max(names, key=lambda n: (res[n]["dev"].get("sharpe") if res[n]["dev"].get("sharpe") is not None
                                         else -9, -names.index(n)))
        sel[fam] = best
    return sel


def dry_run(root: Path) -> int:
    from strategy_lab import pmom as PM
    t0 = time.time()
    built = PM.build_panels(root / "data")
    panels = built["panels"]
    out = {"build_s": round(time.time() - t0)}
    for fam in ("A", "B", "D"):
        pan = panels[fam]
        w = PM.eval_window(pan, fam)
        out[fam] = {"T": pan.T, "N": pan.N, "eval_start": w["start"], "d0": w["d0"], "d1": w["d1"],
                    "split": w["split"]}
    vs = PM.variants()
    audit = PM.lookahead_audit(panels, vs)
    out["lookahead"] = {k: [v["ok"], v["checked"], v["mismatches"]] for k, v in audit.items()}
    for v in (vs[1], vs[-2]):                       # недельные A и D — самые долгие
        pan = panels[v.family]
        w = PM.eval_window(pan, v.family)
        t1 = time.time()
        r = PM.run_variant(pan, v, w, reps=20, seed=1)
        out[f"timing_{v.name}_s"] = round(time.time() - t1, 1)
        out[f"decisions_{v.name}"] = len(r["dec"])
        out[f"finite_{v.name}"] = bool(np.isfinite(r["base"].net).all() and np.isfinite(r["random"].net).all())
    out["crypto"] = {k: (v if not isinstance(v, list) else len(v)) for k, v in built["meta"]["crypto"].items()
                     if k != "segments_split"}
    out["crypto_split_symbols"] = len(built["meta"]["crypto"].get("segments_split", {}))
    print(_json(out))
    return 0


def run_dev(root: Path) -> int:
    from strategy_lab import pmom as PM
    from strategy_lab.registry import Registry
    reg = Registry(REG_PATH)
    why = preflight_common()
    if any(s["title"] == D.TITLE for s in reg.series()):
        why.append("пакет уже прогонялся (серия есть в реестре) — повтор запрещён")
    if (root / "dev-report.json").exists():
        why.append("dev-report.json уже есть")
    if why:
        print("[x] прогон отклонён:\n  " + "\n  ".join(why))
        return 2
    commit = _git("rev-parse", "HEAD")
    ev = evaluate_all(root, dev_only=True)
    res, controls, runs, built = ev["res"], ev["controls"], ev["runs"], ev["built"]
    if not all(a["ok"] for a in ev["audit"].values()):
        print("[x] проверка решений на заглядывание вперёд не пройдена — прогон остановлен без записи в реестр")
        print(_json(ev["audit"]))
        return 3
    from strategy_lab import overfit as O
    srs = {n: O.moments(PM.P.monthly(runs[n][2]["base"].days[PM.masks(runs[n][2]["base"], runs[n][1])["dev"]],
                                     runs[n][2]["base"].net[0][PM.masks(runs[n][2]["base"], runs[n][1])["dev"]])[1])[0]
           for n in res}
    var_sr = float(np.var(list(srs.values()), ddof=1))
    sel = select(res, controls)
    fams = {}
    for fam, name in sel.items():
        r = res[name]
        s = {"family": fam, "selected": name, "dev": r["dev"], "random_dev": r["random_dev"],
             "ew_dev": controls[f"{fam}:ew"]["dev"]}
        if fam == "A":
            s["always_long_dev"] = controls[f"A:always_long_{r['freq']}"]["dev"]
        s["criteria_dev"] = PM.decide(s)
        fams[fam] = s
    indep = independence(reg, built["panels"])          # ДО записи этого пакета в журнал периодов
    reg_before = reg.total_trials()
    series_id = reg.create_series(D.TITLE, D.CRITERIA)
    studies = {}
    for name, r in res.items():
        v, w, rr = runs[name]
        pan = built["panels"][v.family]
        srcs = sorted({_asset_src(pan, a) for a in pan.assets})
        src = "+".join(SRC[k][0] for k in srcs)
        mkt = SRC[srcs[0]][1] if len(srcs) == 1 else "multi_asset"
        syms = sorted({_symbol(a) for a in pan.assets})
        sid = reg.create_study(
            title=f"{D.NOTE_TAG} {name}", tf=D.TF, source=src, market=mkt, symbols=syms,
            split={"dev": [r["window"]["d0"], r["window"]["split"]], "holdout": [r["window"]["split"], r["window"]["d1"]]},
            config={"family": v.family, "params": v.params, "freq": v.freq, "kind": "portfolio_rebalancing",
                    "batch": D.TITLE, "definition_sha": D.definition_sha(), "prereg_commit": PREREG_COMMIT,
                    "git_commit": commit, "costs": D.COSTS},
            datasets=[{"panel": v.family, "assets": pan.N, "first": PM.P._iso_day(pan.days[0]),
                       "last": PM.P._iso_day(pan.days[-1])}],
            code_version=PM.code_hash(), methodology_version=PM.METHODOLOGY)
        reg.record_grid(sid, f"pmom_{v.family}", PM.METHODOLOGY, {**v.params, "freq": v.freq},
                        {k: r["dev"].get(k) for k in ("sharpe", "ann_return", "ann_vol", "max_dd", "months",
                                                     "n_rebalances", "turnover_annual", "gross_sharpe")})
        for a in pan.assets:
            k = _asset_src(pan, a)
            reg.record_usage(source=SRC[k][0], market=SRC[k][1], symbol=_symbol(a), tf=D.TF, segment="dev",
                             start_ms=w["d0"] * 86_400_000, end_ms=w["split"] * 86_400_000, study_id=sid,
                             note=f"{name}|{D.TF}|{D.NOTE_TAG}")
        reg.link_study(sid, series_id)
        studies[name] = sid
    reg_after = reg.total_trials()
    rep = {"stage": "dev", "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "title": D.TITLE,
           "git_commit": commit, "prereg_commit": PREREG_COMMIT, "definition_sha": D.definition_sha(),
           "code_hash": PM.code_hash(), "root": str(root), "data_meta": built["meta"],
           "independence": indep, "lookahead_audit": ev["audit"],
           "variants": res, "controls_dev": {k: v["dev"] for k, v in controls.items()},
           "dev_monthly_sr": srs, "var_sr_dev": var_sr, "families": fams, "series_id": series_id, "studies": studies,
           "trials": {"before": reg_before, "after": reg_after}, "elapsed_s": ev["elapsed_s"]}
    (root / "dev-report.json").write_text(_json(rep), encoding="utf-8")
    for fam, s in fams.items():
        d = s["dev"]
        print(json.dumps({"family": fam, "selected": s["selected"], "dev_sharpe": d.get("sharpe"),
                          "dev_ci": (d.get("bootstrap") or {}).get("sharpe_ci"), "dev_ann": d.get("ann_return"),
                          "gross_sharpe": d.get("gross_sharpe"), "rand_p95": s["random_dev"].get("sharpe_p95"),
                          "ew": s["ew_dev"].get("sharpe"), "crit": s["criteria_dev"]}, ensure_ascii=False))
    print(f"dev готов: {root / 'dev-report.json'}; испытаний {reg_after['total_trials_lower_bound']}")
    return 0


def run_final(root: Path) -> int:
    from strategy_lab import pmom as PM
    from strategy_lab import portfolio as P
    from strategy_lab.registry import Registry
    reg = Registry(REG_PATH)
    why = preflight_common()
    devp = root / "dev-report.json"
    if not devp.exists():
        why.append("нет dev-report.json — сначала --dev")
    if (root / "final-report.json").exists():
        why.append("final-report.json уже есть — последние 30 % открываются один раз")
    if why:
        print("[x] прогон отклонён:\n  " + "\n  ".join(why))
        return 2
    dev = json.loads(devp.read_text(encoding="utf-8"))
    if any((reg.study(sid) or {}).get("report") for sid in dev["studies"].values()):
        print("[x] исследования пакета уже завершены в реестре — повтор запрещён")
        return 2
    if dev["code_hash"] != PM.code_hash():
        print("[x] код изменился после --dev — расчёт не воспроизводим")
        return 2
    commit = _git("rev-parse", "HEAD")
    ev = evaluate_all(root, dev_only=False)
    res, controls, runs, built = ev["res"], ev["controls"], ev["runs"], ev["built"]
    mism = [n for n in res if res[n]["dev"].get("sharpe") != dev["variants"][n]["dev"].get("sharpe")
            or res[n]["dev"].get("ann_return") != dev["variants"][n]["dev"].get("ann_return")]
    if mism:
        print(f"[x] повторный расчёт первых 70 % не совпал с --dev: {mism}")
        return 3
    tt = reg.total_trials()
    n_glob = max(1, tt["total_trials_lower_bound"])
    var_sr = dev["var_sr_dev"]
    fams = {}
    for fam, s0 in dev["families"].items():
        name = s0["selected"]
        v, w, r = runs[name]
        mk = PM.masks(r["base"], w)
        pan = built["panels"][v.family]
        s = dict(s0)
        s["holdout"] = PM.win_metrics(r["base"], 0, mk["holdout"], PM.n_reb(pan, r["dec"], w, "holdout"))
        s["full"] = PM.win_metrics(r["base"], 0, mk["full"], PM.n_reb(pan, r["dec"], w, "full"))
        s["stress_full"] = PM.win_metrics(r["stress"], 0, mk["full"], None, boot=False)
        s["random_holdout"] = PM.random_summary(r["random"], mk["holdout"], s["holdout"].get("sharpe"))
        s["random_full"] = PM.random_summary(r["random"], mk["full"], s["full"].get("sharpe"))
        ew = controls[f"{fam}:ew"]
        emk = PM.masks(ew["sim"], ew["w"])
        s["ew_holdout"] = PM.win_metrics(ew["sim"], 0, emk["holdout"], None)
        s["ew_full"] = PM.win_metrics(ew["sim"], 0, emk["full"], None)
        if fam == "A":
            al = controls[f"A:always_long_{v.freq}"]
            amk = PM.masks(al["sim"], al["w"])
            s["always_long_holdout"] = PM.win_metrics(al["sim"], 0, amk["holdout"], None)
            s["always_long_full"] = PM.win_metrics(al["sim"], 0, amk["full"], None)
            s["groups"] = group_attribution(pan, r, w)
        _, m_full = P.monthly(r["base"].days, r["base"].net[0])
        _, m_dev = P.monthly(r["base"].days[mk["dev"]], r["base"].net[0][mk["dev"]])
        _, m_ho = P.monthly(r["base"].days[mk["holdout"]], r["base"].net[0][mk["holdout"]])
        s["dsr"] = {"full_global": PM.dsr_block(m_full, n_glob, var_sr), "full_batch": PM.dsr_block(m_full, D.N_TRIALS, var_sr),
                    "dev_batch": PM.dsr_block(m_dev, D.N_TRIALS, var_sr), "holdout_psr0": PM.dsr_block(m_ho, 1, var_sr)}
        ewd = ew["sim"].net[0]
        x = r["base"].net[0]
        s["corr_with_ew_daily"] = round(float(np.corrcoef(x[mk["full"]], ewd[emk["full"]])[0, 1]), 4)
        s["full_by_year"] = PM.by_year(r["base"], mk["full"])
        crit = PM.decide(s)
        s["criteria"] = crit
        s["verdict"] = crit["verdict"]
        dglob = s["dsr"]["full_global"].get("dsr")
        s["dsr_note"] = ("не доказан против всего числа испытаний лаборатории" if (dglob or 0) < 0.95 else
                         "DSR ≥ 0.95 при N всех испытаний")
        fams[fam] = s
    # ---- ряды (после решения): все варианты и контроли, вся оценка
    sd = root / "series"
    sd.mkdir(exist_ok=True)
    paths = {}
    post = {}
    for name, (v, w, r) in runs.items():
        b = r["base"]
        f = sd / f"{name}.csv"
        P.write_series(f, b.days, b.gross[0], b.net[0], b.turnover[0])
        st = r["stress"]
        P.write_series(sd / f"{name}__stress.csv", st.days, st.gross[0], st.net[0], st.turnover[0])
        rm = r["random"]
        P.write_series(sd / f"random_{name}__mean.csv", rm.days, rm.gross.mean(axis=0), rm.net.mean(axis=0),
                       rm.turnover.mean(axis=0))
        mk_, mm = None, []
        for i in range(rm.net.shape[0]):
            mk_, m = P.monthly(rm.days, rm.net[i])
            mm.append(m)
        mm = np.array(mm)
        with open(sd / f"random_{name}__monthly_net.csv", "w", encoding="utf-8") as fh:
            fh.write("month," + ",".join(f"rep{i}" for i in range(mm.shape[0])) + "\n")
            for j, k in enumerate(mk_):
                fh.write(str(np.datetime64(int(k), "M")) + "," + ",".join(f"{x:.8g}" for x in mm[:, j]) + "\n")
        paths[name] = str(f)
        mkk = PM.masks(b, w)
        post[name] = {"full": PM.win_metrics(b, 0, mkk["full"], PM.n_reb(built["panels"][v.family], r["dec"], w, "full"),
                                             boot=False),
                      "holdout": PM.win_metrics(b, 0, mkk["holdout"], None, boot=False)}
    for key, c in controls.items():
        if key == "BLS:ew":
            continue
        sim = c["sim"]
        f = sd / f"control_{key.replace(':', '_')}.csv"
        P.write_series(f, sim.days, sim.gross[0], sim.net[0], sim.turnover[0])
        paths[f"control_{key}"] = str(f)
    days_any = runs[next(iter(runs))][2]["base"].days
    for fam in ("A", "B", "D"):
        w = PM.eval_window(built["panels"][fam], fam)
        dd = np.arange(w["d0"], w["d1"] + 1)
        P.write_series(sd / f"control_{fam}_cash.csv", dd, np.zeros(len(dd)), np.zeros(len(dd)), np.zeros(len(dd)))
    del days_any
    # ---- реестр
    for name, sid in dev["studies"].items():
        body = {"dev": dev["variants"][name]["dev"], "random_dev": dev["variants"][name]["random_dev"],
                "selected": any(s["selected"] == name for s in fams.values())}
        fam_s = next((s for s in fams.values() if s["selected"] == name), None)
        if fam_s:
            body.update({k: fam_s[k] for k in ("holdout", "full", "stress_full", "dsr", "criteria", "verdict")})
            body["decision"] = fam_s["verdict"]
        else:
            body["decision"] = "not_selected"
        reg.finish_study(sid, body, hashlib.sha256(_json(body).encode()).hexdigest()[:16])
    for fam, s in fams.items():
        v, w, r = runs[s["selected"]]
        pan = built["panels"][v.family]
        for a in pan.assets:
            k = _asset_src(pan, a)
            reg.record_usage(source=SRC[k][0], market=SRC[k][1], symbol=_symbol(a), tf=D.TF, segment="oos",
                             start_ms=w["split"] * 86_400_000, end_ms=(w["d1"] + 1) * 86_400_000,
                             study_id=dev["studies"][s["selected"]], note=f"{s['selected']}|{D.TF}|{D.NOTE_TAG}")
    reg.record_external_tests(len(fams), f"{time.strftime('%Y-%m-%d', time.gmtime())}: {D.TITLE} — последние 30 % "
                              f"выбранных вариантов {', '.join(s['selected'] for s in fams.values())} (без гипотез)")
    rep = {"stage": "final", "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "git_commit": commit,
           "definition_sha": D.definition_sha(), "code_hash": PM.code_hash(), "dev_report": str(devp),
           "trials_total_lower_bound": n_glob, "var_sr_dev": var_sr, "families": fams,
           "post_decision_descriptive": post, "controls": {k: {"dev": c["dev"]} for k, c in controls.items()},
           "series": paths, "series_dir": str(sd), "trials_after": reg.total_trials()}
    (root / "final-report.json").write_text(_json(rep), encoding="utf-8")
    summ = {"title": D.TITLE, "definition_sha": D.definition_sha(), "prereg_commit": PREREG_COMMIT,
            "run_commit": commit, "verdicts": {f: [s["selected"], s["verdict"]] for f, s in fams.items()},
            "selected": {f: {"dev": s["dev"], "holdout": s["holdout"], "full": s["full"], "stress_full": s["stress_full"],
                             "dsr": s["dsr"], "criteria": s["criteria"]} for f, s in fams.items()},
            "all_variants_dev": {n: dev["variants"][n]["dev"] for n in dev["variants"]},
            "all_variants_post_decision": post, "series": paths, "trials_total_lower_bound": n_glob}
    (sd / "summary.json").write_text(_json(summ), encoding="utf-8")
    for fam, s in fams.items():
        print(json.dumps({"family": fam, "selected": s["selected"], "verdict": s["verdict"],
                          "holdout_sharpe": s["holdout"].get("sharpe"), "holdout_ann": s["holdout"].get("ann_return"),
                          "full_sharpe": s["full"].get("sharpe"), "stress_full_sharpe": s["stress_full"].get("sharpe"),
                          "dsr_global": s["dsr"]["full_global"].get("dsr"), "crit": s["criteria"]}, ensure_ascii=False))
    print(f"final готов: {root / 'final-report.json'}; ряды {sd}")
    return 0


def group_attribution(pan, r: dict, w: dict) -> dict:
    """A: вклад групп (подпортфель с теми же весами группы, остальное — 0); описательно."""
    from strategy_lab import pmom as PM
    from strategy_lab import portfolio as P
    grp = np.array([pan.groups.get(a) for a in pan.assets])
    out = {}
    for g in sorted(set(grp)):
        m = (grp == g).astype(float)
        dec = [(t, np.asarray(x, float) * m) for t, x in r["dec"]]
        sim = P.simulate(pan, dec, start=w["start"])
        mk = PM.masks(sim, w)
        out[g] = {seg: {k: PM.win_metrics(sim, 0, mk[seg], None, boot=False).get(k)
                        for k in ("ann_return", "gross_ann_return", "sharpe", "cost_annual", "fin_annual")}
                  for seg in ("dev", "holdout")}
    return out


def alpaca_check(root: Path) -> int:
    """Только чтение (без заявок): спецификации ETF пакета в Alpaca Paper, снимок котировок IEX (одна биржа, не
    весь рынок США), список торгуемых крипто-пар. Ключи — существующим загрузчиком scripts/alpaca_probe.py, не
    печатаются; номер счёта не запрашивается."""
    import importlib.util

    from brokers.alpaca.data import PAPER_BASE, AlpacaData
    from brokers.alpaca.http import AlpacaHTTP, keys_from_env
    spec = importlib.util.spec_from_file_location("alpaca_probe", ROOT / "scripts" / "alpaca_probe.py")
    probe = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(probe)
    base = Path.home() / "cp-private"           # Проводник Windows прячет расширение: принимается и alpaca.env.txt
    env_file = base / "alpaca.env" if (base / "alpaca.env").exists() else base / "alpaca.env.txt"
    key, secret = keys_from_env({**os.environ, **probe.read_env_file(env_file)})
    h = AlpacaHTTP(key, secret)
    snaps = AlpacaData(h).snapshots(D.ETF_ALL)
    out = {"fetched_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "feed": "iex",
           "note": "IEX — одна биржа, не консолидированный рынок США; один снимок, не средний спред", "etf": {}}
    for s in D.ETF_ALL:
        a = h.call("GET", f"{PAPER_BASE}/v2/assets/{s}")
        q = (snaps.get(s) or {}).get("quote") or {}
        bid, ask = q.get("bid"), q.get("ask")
        spr = (ask - bid) / ((ask + bid) / 2) * 1e4 if bid and ask and ask > bid > 0 else None
        out["etf"][s] = {k: a.get(k) for k in ("tradable", "fractionable", "shortable", "easy_to_borrow", "marginable")}
        out["etf"][s]["iex_spread_bps"] = None if spr is None else round(spr, 2)
    cr = h.call("GET", f"{PAPER_BASE}/v2/assets", params={"asset_class": "crypto", "status": "active"})
    out["crypto_pairs"] = sorted(x["symbol"] for x in cr if x.get("tradable"))
    (root / "alpaca").mkdir(parents=True, exist_ok=True)
    (root / "alpaca" / "alpaca-etf-check.json").write_text(_json(out), encoding="utf-8")
    sp = sorted(v["iex_spread_bps"] for v in out["etf"].values() if v["iex_spread_bps"] is not None)
    print(_json({"etf": len(out["etf"]), "all_tradable_fractionable_shortable": all(
        v["tradable"] and v["fractionable"] and v["shortable"] for v in out["etf"].values()),
        "iex_spread_bps_median": sp[len(sp) // 2] if sp else None, "iex_spread_bps_max": sp[-1] if sp else None,
        "crypto_pairs": len(out["crypto_pairs"])}))
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--download-crypto", action="store_true")
    g.add_argument("--dry-run", action="store_true")
    g.add_argument("--dev", action="store_true")
    g.add_argument("--final", action="store_true")
    g.add_argument("--alpaca-check", action="store_true")
    ap.add_argument("--resume", action="store_true", help="с --download-crypto: продолжить прерванную загрузку")
    ap.add_argument("--out", default="")
    ap.add_argument("--root", default="")
    a = ap.parse_args()
    if a.download_crypto:
        if not a.out:
            print("[x] нужен --out (новый пустой каталог)")
            return 2
        return download_crypto(Path(a.out), resume=a.resume)
    if not a.root:
        print("[x] нужен --root")
        return 2
    root = Path(a.root)
    if a.alpaca_check:
        return alpaca_check(root)
    if a.dry_run:
        return dry_run(root)
    return run_dev(root) if a.dev else run_final(root)


if __name__ == "__main__":
    sys.exit(main())
