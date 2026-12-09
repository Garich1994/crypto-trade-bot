"""Пакет C/E/F (предрегистрация: brokers/mt5/research/mrpairs.py): возврат к среднему ETF, ночь/день, пары.

    PY=C:/Users/apkar/crypto-trade-bot/.venv/Scripts/python.exe
    $PY scripts/research_mr_pairs.py --download-alpaca --out ~/cp-private/research/mr-pairs-<stamp>
    $PY scripts/research_mr_pairs.py --datacheck --out ~/cp-private/research/mr-pairs-<stamp>
    $PY scripts/research_mr_pairs.py --run --out ~/cp-private/research/mr-pairs-<stamp>

`--download-alpaca` — в НОВЫЙ пустой каталог: исторические аукционы SIP и дневные свечи SIP (raw и all) Alpaca
Market Data (бесплатный план, ключи Paper из личного файла через существующий загрузчик scripts/alpaca_probe.py,
только чтение, ключи не печатаются); сырые ответы и manifest.json с хешами. Правила не прогоняются.
`--datacheck` — только сверка цен (покрытие, официальные цены внутри свечи, множитель поправки против дивидендов и
сплитов Yahoo); доходности правил не считаются. Результат — datacheck.json в том же каталоге.
`--run` — один раз: проверки (предрегистрация закоммичена и не изменена, пакет ещё не прогонялся, проверка данных
есть), прогон 36 вариантов, решение по заранее заданным критериям, учёт в реестре БЕЗ гипотез, ряды
series/*.csv (date, gross_ret, net_ret), summary.json и отчёт. Ордеров нет; допуски, права, лимиты, настройки
отдела и Alpaca не меняются. Терминал MT5 не используется (история — только чтение history.db).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import time
import urllib.parse
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import numpy as np  # noqa: E402

from brokers.mt5.research import mrpairs as M  # noqa: E402
from brokers.mt5.research import protocol as PR  # noqa: E402
from brokers.mt5.research.costs import BASE, STRESS  # noqa: E402
from strategy_lab import overfit as O  # noqa: E402
from strategy_lab.registry import Registry  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
PRIVATE = Path(os.path.expanduser("~")) / "cp-private"
PREREG_FILES = ("brokers/mt5/research/mrpairs.py", "scripts/research_mr_pairs.py")
KINDS = ("auctions", "bars_raw", "bars_all")
BATCH = 10
PAUSE_S = 0.5


def _git(*args) -> str:
    return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True, timeout=30).stdout.strip()


def _out(st=None):
    for s in (sys.stdout, sys.stderr):
        if hasattr(s, "reconfigure"):
            s.reconfigure(encoding="utf-8", errors="replace")


def ext_dir() -> Path:
    return Path(os.path.expanduser(M.EXT_DATA["dir"]))


def e_symbols() -> list[str]:
    return [s for u in M.PKG_E["universes"].values() for s in u]


# ------------------------------------------------------------------------------------------------ загрузка Alpaca
def download_alpaca(out: Path) -> int:
    if out.exists() and any(out.iterdir()):
        print(f"[x] каталог {out} не пуст — нужен новый пустой каталог")
        return 2
    from brokers.alpaca.data import DATA_BASE
    from brokers.alpaca.http import AlpacaHTTP, AlpacaHTTPError, AlpacaNetworkError, keys_from_env
    from scripts.alpaca_probe import read_env_file
    env_file = PRIVATE / "alpaca.env"
    if not env_file.exists():
        env_file = PRIVATE / "alpaca.env.txt"
    h = AlpacaHTTP(*keys_from_env({**os.environ, **read_env_file(env_file)}))
    root = out / "alpaca"
    root.mkdir(parents=True, exist_ok=True)
    manifest = []
    syms = e_symbols()
    batches = [syms[i:i + BATCH] for i in range(0, len(syms), BATCH)]
    for kind in KINDS:
        path = "/v2/stocks/auctions" if kind == "auctions" else "/v2/stocks/bars"
        extra = {"feed": "sip"} if kind == "auctions" else {
            "timeframe": "1Day", "feed": "sip", "sort": "asc", "adjustment": "raw" if kind == "bars_raw" else "all"}
        for bi, batch in enumerate(batches):
            token, page = None, 0
            while True:
                params = {"symbols": ",".join(batch), "start": M.PKG_E["start"], "end": M.PKG_E["end"],
                          "limit": 10000, **extra}
                if token:
                    params["page_token"] = token
                url = f"{DATA_BASE}{path}?{urllib.parse.urlencode(params)}"
                try:
                    data, status = h.call("GET", DATA_BASE + path, params=params), 200
                except AlpacaHTTPError as e:
                    data, status = {"error": str(e)[:200]}, e.status
                except AlpacaNetworkError as e:
                    data, status = {"error": type(e).__name__}, 0
                body = json.dumps(data, separators=(",", ":")).encode()
                rel = f"alpaca/{kind}/b{bi:02d}-p{page:03d}.json"
                (out / rel).parent.mkdir(parents=True, exist_ok=True)
                (out / rel).write_bytes(body)
                manifest.append({"file": rel, "kind": kind, "symbols": batch, "url": url, "status": status,
                                 "bytes": len(body), "sha256": hashlib.sha256(body).hexdigest(),
                                 "fetched_ms": int(time.time() * 1000)})
                time.sleep(PAUSE_S)
                if status != 200:
                    print(f"[!] {kind} пакет {bi}: HTTP {status}")
                    break
                token, page = data.get("next_page_token"), page + 1
                if not token:
                    break
            print(f"{kind} пакет {bi}: {page} стр.", flush=True)
    (out / "alpaca" / "manifest.json").write_text(json.dumps(manifest, indent=1), encoding="utf-8")
    print(f"Готово: {len(manifest)} файлов в {root}")
    return 0


def load_alpaca(out: Path) -> dict:
    man = json.loads((out / "alpaca" / "manifest.json").read_text(encoding="utf-8"))
    docs = {k: [] for k in KINDS}
    bad = []
    for m in man:
        body = (out / m["file"]).read_bytes()
        if hashlib.sha256(body).hexdigest() != m["sha256"]:
            raise SystemExit(f"[x] хеш {m['file']} не совпадает с manifest.json")
        if m["status"] != 200:
            bad.append(m["file"])
            continue
        docs[m["kind"]].append(json.loads(body))
    return {"auctions": M.parse_auctions(docs["auctions"]), "raw": M.parse_bars(docs["bars_raw"]),
            "adj": M.parse_bars(docs["bars_all"]), "failed_files": bad, "files": len(man),
            "manifest_sha256": hashlib.sha256((out / "alpaca" / "manifest.json").read_bytes()).hexdigest()}


def yahoo_doc(sym: str) -> dict | None:
    d = ext_dir()
    for u in ("us_etf", "us_stocks"):
        p = d / u / f"{sym}.json"
        if p.exists():
            return json.loads(p.read_bytes())
    return None


def check_ext_manifest() -> None:
    p = ext_dir() / "manifest.json"
    if hashlib.sha256(p.read_bytes()).hexdigest() != M.EXT_DATA["manifest_sha256"]:
        raise SystemExit("[x] manifest.json кэша xinst2 не совпадает с предрегистрацией")


# ------------------------------------------------------------------------------------------------ проверка данных
def datacheck(out: Path) -> int:
    check_ext_manifest()
    al = load_alpaca(out)
    res = {"generated_at": PR._iso(time.time()), "git_commit": _git("rev-parse", "HEAD"),
           "definition_sha": M.definition_sha(), "criteria": M.PKG_E["data_check"],
           "alpaca_files": al["files"], "alpaca_failed_files": al["failed_files"],
           "alpaca_manifest_sha256": al["manifest_sha256"], "universes": {}}
    for u, syms in M.PKG_E["universes"].items():
        per = {}
        for s in syms:
            per[s] = M.check_symbol(al["auctions"].get(s, {}), al["raw"].get(s, {}), al["adj"].get(s, {}),
                                    yahoo_doc(s))
        passed = [s for s in syms if per[s]["ok"]]
        share = len(passed) / len(syms)
        res["universes"][u] = {"symbols": per, "passed": passed, "pass_share": round(share, 4),
                               "proceed": share >= M.PKG_E["data_check"]["min_pass_share"]}
        print(f"{u}: прошли {len(passed)}/{len(syms)}; дальше: {res['universes'][u]['proceed']}")
        for s in syms:
            r = per[s]
            if not r["ok"]:
                print(f"   {s}: {'; '.join(r['reasons'])}")
    (out / "datacheck.json").write_text(json.dumps(res, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    print(f"Сохранено: {out / 'datacheck.json'}")
    return 0


# ------------------------------------------------------------------------------------------------ прогон
def preflight(reg: Registry, out: Path) -> list[str]:
    why = []
    for f in PREREG_FILES:
        if _git("status", "--porcelain", "--", f):
            why.append(f"{f} изменён и не закоммичен — прогон только по закоммиченной предрегистрации")
    if any(s["title"] == M.TITLE and s.get("studies") for s in reg.series()):
        why.append("пакет уже прогонялся (серия с исследованиями есть в реестре) — повтор запрещён")
    if not (out / "datacheck.json").exists():
        why.append("нет datacheck.json — сначала --datacheck")
    return why


def _seen(reg: Registry, source: str, market: str, syms, t0: int, t1: int) -> dict:
    rows = reg.overlaps(source=source, market=market, symbols=list(syms), start_ms=t0 * 1000, end_ms=(t1 + 86400) * 1000)
    notes = sorted({(r.get("note") or "").split("|")[0] + "|" + r["tf"] + "|" + r["segment"] for r in rows})
    return {"source": source, "records": len(rows), "families_tf_segment": notes}


def _random_block(assets_or_pairs, trades, rng_seed, kind: str, costs=None, t0=None, ppy=252):
    rng = np.random.default_rng(rng_seed)
    stats, acc_g, acc_n, tt_ref = [], None, None, None
    for _ in range(M.RANDOM_REPS):
        if kind == "C":
            slots, tr = M.random_c(assets_or_pairs, trades, rng)
        else:
            slots, tr = M.random_pairs(assets_or_pairs, costs, trades, rng)
        tt, ser = M.portfolio(slots, t_from=t0)
        ds = M.daily_stats(ser["net"], ppy, n_boot=0)
        ts = M.trade_stats(tr)
        stats.append({"mean_net": ts.get("mean_net"), "sharpe": ds.get("sharpe")})
        if acc_g is None:
            acc_g, acc_n, tt_ref = np.zeros(len(tt)), np.zeros(len(tt)), tt
        acc_g += ser["gross"]
        acc_n += ser["net"]
    mean_ser = {"gross": acc_g / M.RANDOM_REPS, "net": acc_n / M.RANDOM_REPS}
    return M.control_summary(stats), [s["mean_net"] for s in stats], tt_ref, mean_ser


def _brief(res: dict) -> dict:
    """Короткая сводка сегмента для таблиц."""
    out = {}
    for seg in ("full", "dev", "holdout"):
        n, tr = res[seg]["net"], res[seg]["trades"]
        out[seg] = {"trades": tr.get("trades"), "clusters": tr.get("clusters"), "mean_net_trade": tr.get("mean_net"),
                    "mean_gross_trade": tr.get("mean_gross"), "pf": tr.get("profit_factor"),
                    "win": tr.get("win_rate"), "ann_return": n.get("ann_return"), "cagr": n.get("cagr"),
                    "sharpe": n.get("sharpe"), "ci_sharpe": n.get("ci_sharpe"), "ci_ann_return": n.get("ci_ann_return"),
                    "max_dd": n.get("max_dd"), "gross_sharpe": res[seg]["gross"].get("sharpe"),
                    "gross_ann_return": res[seg]["gross"].get("ann_return"),
                    "stress_ann_return": res[seg]["stress"].get("ann_return"), "exposure": res[seg].get("exposure")}
    return out


def run_package_c(data_rows, reg, series_dir: Path) -> dict:
    P = M.PKG_C
    assets = {s: M.asset_from_rows(s, data_rows["us_etf"][s]) for s in P["symbols"]}
    t0 = min(int(a.t[P["warmup"]]) for a in assets.values())
    t1 = max(int(a.t[-1]) for a in assets.values())
    split = M.split_point(t0, t1)
    out = {"window": [M.iso(t0), M.iso(t1)], "split": M.iso(split), "symbols": list(P["symbols"]), "variants": {},
           "seen_before": _seen(reg, P["source"], P["market"], P["symbols"], t0, t1),
           "datasets": [{"symbol": s, "bars": len(a), "first": M.iso(a.t[0]), "last": M.iso(a.t[-1]),
                         "sha256": hashlib.sha256(np.ascontiguousarray(np.c_[a.t, a.o, a.c]).tobytes()).hexdigest()[:24]}
                        for s, a in assets.items()]}
    for p in M.grid(P["grid"]):
        vid = M.variant_id("C", p)
        slots, trades = M.run_c(assets, p)
        tt, ser = M.portfolio(slots, t_from=t0)
        res = M.evaluate_series(tt, ser, trades, split=split, ppy=P["ppy"])
        res["params"] = p
        res["per_symbol"] = {s: M.trade_stats([r for r in trades if r["key"] == s]) for s in assets}
        res["reasons"] = {w: sum(1 for r in trades if r["reason"] == w) for w in ("recover", "cap", "time", "end")}
        ctl, ctl_means, ctt, cser = _random_block(assets, trades, M.SEED + len(out["variants"]), "C", t0=t0,
                                                  ppy=P["ppy"])
        res["random_control"] = ctl
        res["random_percentile_mean_net"] = M.percentile_of(res["full"]["trades"].get("mean_net"), ctl_means)
        M.write_series_csv(series_dir / f"{vid}.csv", tt, ser)
        M.write_series_csv(series_dir / f"{vid}__control_random_mean.csv", ctt, cser)
        res["_net_full"] = ser["net"]
        out["variants"][vid] = res
        print(json.dumps({"pkg": "C", "variant": vid, "trades": res["full"]["trades"]["trades"],
                          "dev_sharpe": res["dev"]["net"].get("sharpe")}), flush=True)
    pas = M.passive_slots(assets, P["warmup"])
    tt, ser = M.portfolio(pas, t_from=t0)
    out["passive_ew"] = {seg: M.daily_stats(ser["net"][m], P["ppy"], n_boot=0) for seg, m in
                         (("full", np.ones(len(tt), bool)), ("dev", tt < split), ("holdout", tt >= split))}
    out["passive_per_symbol"] = {}
    for s, sl in pas.items():
        m = sl.t >= t0
        out["passive_per_symbol"][s] = M.daily_stats(sl.net[m], P["ppy"], n_boot=0)
    M.write_series_csv(series_dir / "C__control_passive_ew.csv", tt, ser)
    out["selected"] = M.select(out["variants"])
    return out


def run_package_e(al, dc, reg, series_dir: Path) -> dict:
    P = M.PKG_E
    out = {"universes": {}}
    for u, syms in P["universes"].items():
        d = dc["universes"][u]
        if not d["proceed"]:
            out["universes"][u] = {"stopped_at_data_check": True, "pass_share": d["pass_share"]}
            continue
        passed = d["passed"]
        assets = {s: M.e_asset(s, al["auctions"][s], al["raw"][s], al["adj"][s]) for s in passed}
        cal, on, idr = M.e_panel(assets)
        t0, t1 = int(cal[1]), int(cal[-1])
        split = M.split_point(t0, t1)
        keep = cal >= t0
        cal, on, idr = cal[keep], on[keep], idr[keep]
        uo = {"symbols": passed, "excluded": [s for s in syms if s not in passed], "window": [M.iso(t0), M.iso(t1)],
              "split": M.iso(split), "variants": {},
              "seen_before_alpaca": _seen(reg, P["source"], P["markets"][u], passed, t0, t1),
              "seen_before_yahoo": _seen(reg, "yahoo:chart", P["markets"][u], passed, t0, t1),
              "datasets": [{"symbol": s, "days": len(a), "first": M.iso(a.t[0]), "last": M.iso(a.t[-1])}
                           for s, a in assets.items()]}
        for kind, mat in (("overnight", on), ("intraday", idr)):
            vid = f"E_{u}_{kind}"
            ser, ntr = M.e_series(cal, mat, P["cost_side"], P["stress_cost_side"])
            res = {}
            for seg, m in (("full", np.ones(len(cal), bool)), ("dev", cal < split), ("holdout", cal >= split)):
                res[seg] = {"net": M.daily_stats(ser["net"][m], P["ppy"]),
                            "gross": M.daily_stats(ser["gross"][m], P["ppy"], n_boot=0),
                            "stress": M.daily_stats(ser["stress"][m], P["ppy"], n_boot=0),
                            "trades": M.e_trade_stats(cal, mat, P["cost_side"], P["stress_cost_side"], m),
                            "exposure": float(ser["expo"][m].mean())}
            res["by_year_gross"] = M.by_year(cal, ser["gross"])
            res["by_year_net"] = M.by_year(cal, ser["net"])
            res["breakeven_cost_side"] = M.breakeven_side_cost(res["full"]["gross"].get("mean_daily") or 0.0)
            res["breakeven_cost_side_holdout"] = M.breakeven_side_cost(res["holdout"]["gross"].get("mean_daily") or 0.0)
            M.write_series_csv(series_dir / f"{vid}.csv", cal, ser)
            res["_net_full"] = ser["net"]
            uo["variants"][vid] = res
            print(json.dumps({"pkg": "E", "variant": vid, "trades": ntr}), flush=True)
        with np.errstate(invalid="ignore"):
            cc = (1 + on) * (1 + idr) - 1
        pser, _ = M.e_series(cal, cc, 0.0, 0.0)
        uo["passive_ew"] = {seg: M.daily_stats(pser["net"][m], P["ppy"], n_boot=0) for seg, m in
                            (("full", np.ones(len(cal), bool)), ("dev", cal < split), ("holdout", cal >= split))}
        M.write_series_csv(series_dir / f"E_{u}__control_passive_ew.csv", cal, pser)
        dec = M.per_symbol_decomp(cal, on, idr, passed, split, P["ppy"])
        uo["per_symbol"] = dec
        uo["persistence_spearman_overnight"] = M.spearman([dec[s]["overnight"]["dev_ann_mean"] for s in passed],
                                                          [dec[s]["overnight"]["holdout_ann_mean"] for s in passed])
        uo["persistence_spearman_intraday"] = M.spearman([dec[s]["intraday"]["dev_ann_mean"] for s in passed],
                                                         [dec[s]["intraday"]["holdout_ann_mean"] for s in passed])
        out["universes"][u] = uo
    return out


def _pairs_mt5():
    from brokers.mt5.research.protocol import Data
    hist = M.ReadOnlyHistory()
    syms = sorted({s for ab in M.PKG_F["sets"]["mt5"]["pairs"].values() for s in ab})
    data = Data(hist, "1d", syms)
    pairs, costs, meta = {}, {}, []
    for key, (sa, sb) in M.PKG_F["sets"]["mt5"]["pairs"].items():
        if sa not in data.bars or sb not in data.bars:
            continue
        ba, bb = data.bars[sa], data.bars[sb]
        A, B, ia, ib = M.align(M.Asset(sa, ba.t, ba.o, ba.c), M.Asset(sb, bb.t, bb.o, bb.c))
        pairs[key] = (A, B)
        sca, scb = data.costs(sa, BASE), data.costs(sb, BASE)
        sta, stb = data.costs(sa, STRESS), data.costs(sb, STRESS)
        costs[key] = (M.MT5Cost(sca, sca.spread_pts[ia]), M.MT5Cost(scb, scb.spread_pts[ib]),
                      M.MT5Cost(sta, sta.spread_pts[ia]), M.MT5Cost(stb, stb.spread_pts[ib]))
        meta += [{"symbol": s, "bars": len(data.bars[s]), "sha256": PR.data_sha(data.bars[s]),
                  "spec_swap": {k: data.specs[s].get(k) for k in ("swap_long", "swap_short", "swap_mode")}}
                 for s in (sa, sb)]
    return pairs, costs, meta, data.excluded


def _pairs_pct(rows_by_sym: dict, set_name: str):
    cfg = M.PKG_F["sets"][set_name]
    k = M.PKG_F["stress_mult"]
    pairs, costs, meta = {}, {}, []
    for key, (sa, sb) in cfg["pairs"].items():
        A, B, _, _ = M.align(M.asset_from_rows(sa, rows_by_sym[sa]), M.asset_from_rows(sb, rows_by_sym[sb]))
        pairs[key] = (A, B)
        base = dict(long_annual=cfg.get("long_annual", 0.0), short_annual=cfg.get("short_annual", 0.0))
        costs[key] = (M.PctCost(cfg["cost_side"], **base), M.PctCost(cfg["cost_side"], **base),
                      M.PctCost(cfg["cost_side"], mult=k, **base), M.PctCost(cfg["cost_side"], mult=k, **base))
        meta.append({"pair": key, "days": len(A), "first": M.iso(A.t[0]), "last": M.iso(A.t[-1])})
    return pairs, costs, meta, {}


def run_package_f(data_rows, reg, series_dir: Path) -> dict:
    P = M.PKG_F
    out = {"sets": {}}
    for set_name, cfg in P["sets"].items():
        if set_name == "mt5":
            pairs, costs, meta, excl = _pairs_mt5()
        else:
            src = data_rows["us_etf"] if set_name == "etf" else data_rows["crypto"]
            pairs, costs, meta, excl = _pairs_pct(src, set_name)
        filt = {}
        extras = {}
        for key, (A, B) in pairs.items():
            allow, brk, extra = M.pair_filters(A.c, B.c)
            filt[key], extras[key] = (allow, brk), extra
        t0 = min(int(A.t[P["warmup"]]) for A, _ in pairs.values())
        t1 = max(int(A.t[-1]) for A, _ in pairs.values())
        split = M.split_point(t0, t1)
        syms = sorted({s for ab in cfg["pairs"].values() for s in ab})
        so = {"pairs": {k: list(v) for k, v in cfg["pairs"].items()}, "window": [M.iso(t0), M.iso(t1)],
              "split": M.iso(split), "datasets": meta, "excluded": excl, "variants": {},
              "seen_before": _seen(reg, cfg["source"], cfg["market"], syms, t0, t1),
              "stability": {k: M.pair_stability(pairs[k][0], pairs[k][1], filt[k][0], extras[k], split) for k in pairs}}
        for i, p in enumerate(M.grid(P["grid"])):
            vid = M.variant_id(f"F_{set_name}", p)
            slots, trades = M.run_pairs(pairs, costs, p, filt)
            tt, ser = M.portfolio(slots, k=len(cfg["pairs"]), t_from=t0)
            res = M.evaluate_series(tt, ser, trades, split=split, ppy=cfg["ppy"])
            res["params"] = p
            res["per_pair"] = {k: M.trade_stats([r for r in trades if r["key"] == k]) for k in pairs}
            res["reasons"] = {w: sum(1 for r in trades if r["reason"] == w)
                              for w in ("revert", "stop", "time", "breakdown")}
            ctl, ctl_means, ctt, cser = _random_block(pairs, trades, M.SEED + 100 + i, "F", costs=costs, t0=t0,
                                                      ppy=cfg["ppy"])
            res["random_control"] = ctl
            res["random_percentile_mean_net"] = M.percentile_of(res["full"]["trades"].get("mean_net"), ctl_means)
            M.write_series_csv(series_dir / f"{vid}.csv", tt, ser)
            M.write_series_csv(series_dir / f"{vid}__control_random_mean.csv", ctt, cser)
            res["_net_full"] = ser["net"]
            so["variants"][vid] = res
            print(json.dumps({"pkg": "F", "set": set_name, "variant": vid,
                              "trades": res["full"]["trades"]["trades"],
                              "dev_sharpe": res["dev"]["net"].get("sharpe")}), flush=True)
        so["selected"] = M.select(so["variants"])
        out["sets"][set_name] = so
    return out


def _all_variants(rep: dict):
    """(пакет, набор, id, результат) по всем 36 вариантам."""
    for vid, r in rep["C"]["variants"].items():
        yield "C", "etf", vid, r
    for u, uo in rep["E"]["universes"].items():
        for vid, r in (uo.get("variants") or {}).items():
            yield "E", u, vid, r
    for sn, so in rep["F"]["sets"].items():
        for vid, r in so["variants"].items():
            yield "F", sn, vid, r


def record(reg: Registry, rep: dict, commit: str) -> dict:
    """Учёт без гипотез: серия, 5 исследований, 36 точек «сетки» (испытания), журнал периодов, внешние проверки."""
    before = reg.total_trials()
    series_id = reg.create_series(M.TITLE, M.CRITERIA)
    studies = {}

    def study(key, title, source, market, syms, split_s, t0, t1, cfg):
        sid = reg.create_study(title=f"{M.NOTE_TAG} {title}", tf=M.TF, source=source, market=market, symbols=sorted(syms),
                               split={"dev": [t0, split_s], "holdout": [split_s, t1 + 86400], "dev_share": M.DEV_SHARE},
                               config={"kind": "mr_overnight_pairs_batch", "batch": M.TITLE, "package": key, **cfg,
                                       "definition_sha": M.definition_sha(), "git_commit": commit},
                               datasets=[], code_version=PR.code_hash(), methodology_version=PR.METHODOLOGY)
        reg.link_study(sid, series_id)
        studies[key] = {"study_id": sid, "source": source, "market": market, "symbols": sorted(syms),
                        "split": split_s, "t0": t0, "t1": t1}
        return sid

    c = rep["C"]
    sid = study("C", "C etf_mr", M.PKG_C["source"], M.PKG_C["market"], M.PKG_C["symbols"],
                M.date_s(c["split"]), M.date_s(c["window"][0]), M.date_s(c["window"][1]), {"grid": M.PKG_C["grid"]})
    for vid, r in c["variants"].items():
        reg.record_grid(sid, "mrp_etf_mr", "mrp-1", r["params"], _grid_metrics(r))
    for u, uo in rep["E"]["universes"].items():
        if uo.get("stopped_at_data_check"):
            continue
        sid = study(f"E_{u}", f"E {u} overnight_intraday", M.PKG_E["source"], M.PKG_E["markets"][u], uo["symbols"],
                    M.date_s(uo["split"]), M.date_s(uo["window"][0]), M.date_s(uo["window"][1]),
                    {"variants": list(M.PKG_E["variants"])})
        for vid, r in uo["variants"].items():
            reg.record_grid(sid, "mrp_overnight_intraday", "mrp-1", {"variant": vid}, _grid_metrics(r))
    for sn, so in rep["F"]["sets"].items():
        cfg = M.PKG_F["sets"][sn]
        syms = sorted({s for ab in cfg["pairs"].values() for s in ab})
        sid = study(f"F_{sn}", f"F {sn} stat_arb_stable_pairs", cfg["source"], cfg["market"], syms,
                    M.date_s(so["split"]), M.date_s(so["window"][0]), M.date_s(so["window"][1]),
                    {"grid": M.PKG_F["grid"], "pairs": {k: list(v) for k, v in cfg["pairs"].items()}})
        for vid, r in so["variants"].items():
            reg.record_grid(sid, "mrp_stat_arb_stable_pairs", "mrp-1", {**r["params"], "set": sn}, _grid_metrics(r))
    after = reg.total_trials()
    return {"series_id": series_id, "studies": studies, "before": before, "after": after}


def _grid_metrics(r: dict) -> dict:
    f, d = r["full"], r["dev"]
    return {"trades": f["trades"].get("trades"), "clusters": f["trades"].get("clusters"),
            "mean_net_trade": f["trades"].get("mean_net"), "sharpe_net": f["net"].get("sharpe"),
            "dev_sharpe_net": d["net"].get("sharpe"), "profit_factor": f["trades"].get("profit_factor"),
            "p_value": f["net"].get("p_value")}


def finish(reg: Registry, rep: dict, rec: dict) -> None:
    for key, s in rec["studies"].items():
        for sym in s["symbols"]:
            reg.record_usage(source=s["source"], market=s["market"], symbol=sym, tf=M.TF, segment="dev",
                             start_ms=s["t0"] * 1000, end_ms=s["split"] * 1000, study_id=s["study_id"],
                             note=f"mrp_{key}|{M.TF}|{M.NOTE_TAG}")
            reg.record_usage(source=s["source"], market=s["market"], symbol=sym, tf=M.TF, segment="oos",
                             start_ms=s["split"] * 1000, end_ms=(s["t1"] + 86400) * 1000, study_id=s["study_id"],
                             note=f"mrp_{key}|{M.TF}|{M.NOTE_TAG}")
        body = {"package": key, "decisions": rep["decisions"].get(key), "definition_sha": M.definition_sha()}
        reg.finish_study(s["study_id"], body, PR._sha(body))
    n_ext = sum(1 for d in rep["decisions"].values() for v in d.values() if "dsr_registry" in v)
    reg.record_external_tests(n_ext, f"{time.strftime('%Y-%m-%d', time.gmtime())}: {M.TITLE} — {n_ext} проверок "
                                     "последних 30 % (выбранные варианты C и F, все варианты E), без гипотез в реестре")
    for key in rec["studies"]:
        d = rep["decisions"].get(key) or {}
        statuses = [v["status"] for v in d.values()]
        cat = "promising" if "shadow_candidate" in statuses else ("rejected" if all(s == "rejected" for s in statuses)
                                                                   else "tested")
        rationale = {"C": M.PKG_C["rationale"], "F": M.PKG_F["rationale"]}.get(key[0], M.PKG_E["rationale"])
        reg.catalog_upsert(f"mrp_{key}|1d", family=f"mrp_{key}", tf="1d", rationale=rationale[:500], status=cat,
                           source="mrpairs_batch", actor="research", reason=", ".join(statuses),
                           study_id=rec["studies"][key]["study_id"])


def decide(rep: dict, n_trials_registry: int) -> dict:
    nets = [r["_net_full"] for _, _, _, r in _all_variants(rep)]
    srs = [O.moments(x)[0] for x in nets]
    var_sr = float(np.var(srs, ddof=1)) if len(srs) > 1 else 0.0
    n_batch = len(nets)
    rep["dsr_inputs"] = {"var_sr_per_obs": var_sr, "n_trials_registry": n_trials_registry, "n_trials_batch": n_batch}
    decisions = {}

    def one(res, ctl_p95):
        d1 = M.dsr_block(res["_net_full"], n_trials_registry, var_sr)
        d2 = M.dsr_block(res["_net_full"], n_batch, var_sr)
        v = M.verdict(res, control_p95=ctl_p95, dsr=d1.get("dsr"))
        v.update({"dsr_registry": d1, "dsr_batch": d2})
        return v

    c = rep["C"]
    decisions["C"] = {}
    if c["selected"]:
        r = c["variants"][c["selected"]]
        decisions["C"][c["selected"]] = one(r, r["random_control"]["mean_net_trade"]["p95"])
    else:
        decisions["C"]["none"] = {"status": "inconclusive", "criteria": {"selection": "нет варианта с ≥ 30 сделок"}}
    for u, uo in rep["E"]["universes"].items():
        if uo.get("stopped_at_data_check"):
            decisions[f"E_{u}"] = {"none": {"status": "stopped_at_data_check"}}
            continue
        decisions[f"E_{u}"] = {vid: one(r, None) for vid, r in uo["variants"].items()}
    for sn, so in rep["F"]["sets"].items():
        key = f"F_{sn}"
        decisions[key] = {}
        if so["selected"]:
            r = so["variants"][so["selected"]]
            decisions[key][so["selected"]] = one(r, r["random_control"]["mean_net_trade"]["p95"])
        else:
            decisions[key]["none"] = {"status": "inconclusive", "criteria": {"selection": "нет варианта с ≥ 30 сделок"}}
    rep["decisions"] = decisions
    return decisions


def run(out: Path) -> int:
    reg = Registry(Path(os.environ.get("MT5_LAB_DB_PATH") or PRIVATE / "mt5" / "strategy_lab_mt5.db"))
    why = preflight(reg, out)
    if why:
        print("[x] прогон отклонён:\n  " + "\n  ".join(why))
        return 2
    t_start = time.time()
    commit = _git("rev-parse", "HEAD")
    check_ext_manifest()
    from scripts import mt5_research_xinst2 as XR
    rows_by_u, _ = XR.load(ext_dir())
    dc = json.loads((out / "datacheck.json").read_text(encoding="utf-8"))
    al = load_alpaca(out)
    series_dir = out / "series"
    series_dir.mkdir(parents=True, exist_ok=True)
    rep = {"title": M.TITLE, "generated_at": PR._iso(time.time()), "git_commit": commit,
           "definition_sha": M.definition_sha(), "definition": M.definition(), "out_dir": str(out),
           "alpaca_manifest_sha256": al["manifest_sha256"]}
    rep["C"] = run_package_c(rows_by_u, reg, series_dir)
    rep["E"] = run_package_e(al, dc, reg, series_dir)
    rep["F"] = run_package_f(rows_by_u, reg, series_dir)
    rec = record(reg, rep, commit)
    decide(rep, rec["after"]["total_trials_lower_bound"])
    finish(reg, rep, rec)
    rep["registry"] = {"series_id": rec["series_id"], "studies": {k: v["study_id"] for k, v in rec["studies"].items()},
                       "trials_before": rec["before"], "trials_after": reg.total_trials(),
                       "global_family_size": reg.global_family_size()}
    rep["elapsed_s"] = round(time.time() - t_start)
    for _, _, _, r in _all_variants(rep):
        r.pop("_net_full", None)
    stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
    (out / f"report-{stamp}.json").write_text(json.dumps(rep, ensure_ascii=False, indent=1, default=str),
                                              encoding="utf-8")
    summary = {"title": M.TITLE, "git_commit": commit, "definition_sha": M.definition_sha(),
               "series_dir": str(series_dir), "decisions": {k: {vid: {"status": v.get("status"),
                                                                     "criteria": v.get("criteria"),
                                                                     "dsr": (v.get("dsr_registry") or {}).get("dsr")}
                                                               for vid, v in d.items()}
                                                           for k, d in rep["decisions"].items()},
               "variants": {vid: {"package": pk, "set": st, **_brief(r)} for pk, st, vid, r in _all_variants(rep)},
               "registry": rep["registry"]}
    (out / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    print(json.dumps(summary["decisions"], ensure_ascii=False, indent=1, default=str))
    print(f"Готово за {rep['elapsed_s']} с; испытаний {rep['registry']['trials_after']['total_trials_lower_bound']}; "
          f"отчёт {out / f'report-{stamp}.json'}")
    return 0


def main() -> int:
    _out()
    ap = argparse.ArgumentParser()
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--download-alpaca", action="store_true")
    g.add_argument("--datacheck", action="store_true")
    g.add_argument("--run", action="store_true")
    ap.add_argument("--out", required=True)
    a = ap.parse_args()
    out = Path(os.path.expanduser(a.out))
    if a.download_alpaca:
        return download_alpaca(out)
    if a.datacheck:
        return datacheck(out)
    return run(out)


if __name__ == "__main__":
    sys.exit(main())
