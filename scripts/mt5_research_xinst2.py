"""Новые классы активов (предрегистрация: brokers/mt5/research/xinst2.py): допущенные правила D1 на крипто, ETF и акциях США.

    C:/Users/apkar/crypto-trade-bot/.venv/Scripts/python.exe scripts/mt5_research_xinst2.py --download --out DIR
    C:/Users/apkar/crypto-trade-bot/.venv/Scripts/python.exe scripts/mt5_research_xinst2.py --run --data-dir DIR

`--download` — публичные данные без ключей ($0) в НОВЫЙ пустой каталог: свечи D1 публичного зеркала Binance
(data-api.binance.vision) и график Yahoo; пауза ≥ 1.5 с между запросами; сырые ответы и manifest.json с хешами.
Правила НЕ прогоняются. Терминал MT5 не нужен.
`--run` — проверки (предрегистрация и этот скрипт закоммичены и не изменены; параметры гипотез реестра и
отпечатки правил совпадают; пакет ещё не прогонялся), затем один прогон фиксированных правил, решение по заранее
заданным критериям, учёт в реестре БЕЗ гипотез и отчёт в ~/cp-private/mt5/research/. Ордеров нет; допуски, права,
лимиты, настройки отдела и Alpaca не меняются.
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

from brokers.mt5 import desk as DESK  # noqa: E402
from brokers.mt5.research import protocol as PR  # noqa: E402
from brokers.mt5.research import xinst2 as X2  # noqa: E402
from strategy_lab.registry import Registry  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
PRIVATE = Path(os.path.expanduser("~")) / "cp-private" / "mt5"
PREREG_FILES = ("brokers/mt5/research/xinst2.py", "scripts/mt5_research_xinst2.py")
UA = "Mozilla/5.0 (compatible; research-script)"
PAUSE_S = 1.5


def _git(*args) -> str:
    return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True, timeout=30).stdout.strip()


# ------------------------------------------------------------------------------------------------ загрузка
def _get(url: str) -> tuple[int, bytes]:
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, r.read(5_000_000)
    except urllib.error.HTTPError as e:
        return e.code, e.read(10_000)


def download(out: Path) -> int:
    if out.exists() and any(out.iterdir()):
        print(f"[x] каталог {out} не пуст — нужен новый пустой каталог")
        return 2
    out.mkdir(parents=True, exist_ok=True)
    manifest = []

    def save(rel: str, url: str, status: int, body: bytes):
        p = out / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(body)
        manifest.append({"file": rel, "url": url, "status": status, "bytes": len(body),
                         "sha256": hashlib.sha256(body).hexdigest(), "fetched_ms": int(time.time() * 1000)})

    for s in X2.UNIVERSES["crypto"]["symbols"]:
        start, page = 0, 0
        while True:
            url = X2.binance_url(s, start)
            st, body = _get(url)
            save(f"crypto/{s}-p{page}.json", url, st, body)
            time.sleep(PAUSE_S)
            if st != 200:
                print(f"[!] {s}: HTTP {st}")
                break
            rows = json.loads(body)
            if not isinstance(rows, list) or not rows:
                break
            if len(rows) < 1000:
                break
            start, page = int(rows[-1][0]) + 86_400_000, page + 1
        print(f"crypto {s}: {page + 1} стр.", flush=True)
    for u in ("us_etf", "us_stocks"):
        for s in X2.UNIVERSES[u]["symbols"]:
            url = X2.yahoo_url(s)
            st, body = _get(url)
            save(f"{u}/{s}.json", url, st, body)
            print(f"{u} {s}: HTTP {st}, {len(body)} B", flush=True)
            time.sleep(PAUSE_S)
    (out / "manifest.json").write_text(json.dumps(manifest, indent=1), encoding="utf-8")
    print(f"Готово: {len(manifest)} файлов в {out}")
    return 0


def load(data_dir: Path) -> tuple[dict, dict]:
    """Сырые файлы → очищенные бары по наборам; отбор по заранее заданным критериям."""
    man = {m["file"]: m for m in json.loads((data_dir / "manifest.json").read_text(encoding="utf-8"))}
    for f, m in man.items():
        if hashlib.sha256((data_dir / f).read_bytes()).hexdigest() != m["sha256"]:
            raise SystemExit(f"[x] хеш {f} не совпадает с manifest.json")
    rows_by_u: dict = {}
    elig: dict = {}
    for u, cfg in X2.UNIVERSES.items():
        start_s = X2._date_s(cfg["start"])
        rows_by_u[u], elig[u] = {}, {}
        for s in cfg["symbols"]:
            files = sorted((f for f in man if f.startswith(f"{u}/{s}-p") or f == f"{u}/{s}.json"),
                           key=lambda f: int(f.rsplit("-p", 1)[1].split(".")[0]) if "-p" in f else 0)
            if not files or any(man[f]["status"] != 200 for f in files):
                elig[u][s] = {"ok": False, "reasons": ["нет данных (ошибка загрузки)"], "metrics": {}}
                continue
            try:
                if u == "crypto":
                    raw = X2.parse_binance([json.loads((data_dir / f).read_bytes()) for f in files],
                                           now_ms=min(man[f]["fetched_ms"] for f in files))
                else:
                    raw = X2.parse_yahoo(json.loads((data_dir / files[0]).read_bytes()),
                                         now_s=man[files[0]]["fetched_ms"] // 1000)
            except (KeyError, IndexError, TypeError, ValueError) as e:
                elig[u][s] = {"ok": False, "reasons": [f"формат ответа не разобран: {type(e).__name__}"], "metrics": {}}
                continue
            rows, qa = X2.clean_rows(raw, start_s)
            elig[u][s] = X2.eligibility(rows, qa)
            if elig[u][s]["ok"]:
                rows_by_u[u][s] = rows
    return rows_by_u, elig


# ------------------------------------------------------------------------------------------------ прогон
def preflight(reg: Registry) -> list[str]:
    why = []
    for f in PREREG_FILES:
        if _git("status", "--porcelain", "--", f):
            why.append(f"{f} изменён и не закоммичен — прогон только по закоммиченной предрегистрации")
    for fam, a in X2.ADMITTED.items():
        h = reg.hypothesis(a["hypothesis_id"])
        if h is None or h["strategy"] != fam or h["params"] != a["params"]:
            why.append(f"{fam}: параметры в реестре {None if h is None else h['params']} ≠ {a['params']}")
        rh = (DESK.rule_hash(fam) or "")[:16]
        if rh != a["rule_hash"]:
            why.append(f"{fam}: отпечаток правила {rh} ≠ {a['rule_hash']} (правило изменилось)")
    if any(s["title"] == X2.TITLE and s.get("studies") for s in reg.series()):
        why.append("пакет уже прогонялся (серия с исследованиями есть в реестре) — повтор запрещён")
    return why


def run(data_dir: Path, out: Path) -> int:
    reg = Registry(Path(os.environ.get("MT5_LAB_DB_PATH") or PRIVATE / "strategy_lab_mt5.db"))
    why = preflight(reg)
    if why:
        print("[x] прогон отклонён:\n  " + "\n  ".join(why))
        return 2
    t0 = time.time()
    commit = _git("rev-parse", "HEAD")
    rows_by_u, elig = load(data_dir)
    datas = {}
    for u, rows in rows_by_u.items():
        if len(rows) < 2:
            print(f"[x] набор {u}: прошли отбор {len(rows)} инструментов — прогон отклонён (без частичных результатов)")
            return 3
        datas[u] = X2.ExtData(u, rows)
    results = []
    for u, d in datas.items():
        for fam, adm in X2.ADMITTED.items():
            r = X2.evaluate(d, fam, adm["params"])
            results.append(r)
            print(json.dumps({"universe": u, "family": fam, "trades": r["primary"]["trades"],
                              "sec": round(time.time() - t0)}), flush=True)
    trials_before = reg.total_trials()
    fam_size = reg.global_family_size() + len(results)
    results = X2.decide(results, fam_size)
    series_id = reg.create_series(X2.TITLE, X2.CRITERIA)
    trials = X2.record(reg, results, datas, series_id=series_id, git_commit=commit)
    stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
    rep = {"generated_at": PR._iso(time.time()), "title": X2.TITLE, "git_commit": commit,
           "definition_sha": X2.definition_sha(), "definition": X2.definition(), "data_dir": str(data_dir),
           "methodology": PR.METHODOLOGY, "code_hash": PR.code_hash(),
           "rule_hash": {f: (DESK.rule_hash(f) or "")[:16] for f in X2.ADMITTED},
           "universes": {u: {"symbols": sorted(d.bars), "costs": d.venue_costs, "split_utc": PR._iso(d.oos_start),
                             "window_utc": [PR._iso(d.start), PR._iso(d.end)],
                             "excluded": {s: v["reasons"] for s, v in elig[u].items() if not v["ok"]},
                             "datasets": d.dataset_meta()} for u, d in datas.items()},
           "eligibility": elig, "trials": {"before": trials_before, "after": trials["after"]},
           "global_family_size": fam_size, "series_id": series_id, "results": results,
           "elapsed_s": round(time.time() - t0)}
    out.mkdir(parents=True, exist_ok=True)
    (out / f"report-xinst2-{stamp}.json").write_text(json.dumps(rep, ensure_ascii=False, default=str, indent=1),
                                                     encoding="utf-8")
    (out / f"report-xinst2-{stamp}.md").write_text(X2.markdown(rep), encoding="utf-8")
    for r in results:
        p = r["primary"]
        print(json.dumps({"universe": r["universe"], "family": r["family"], "status": r["status"],
                          "trades": p["trades"], "wr": p["win_rate"], "pf": p["profit_factor"],
                          "exp_r": p["expectancy_r"], "ci": p["ci_expectancy"],
                          "first70": [r["first70"]["trades"], r["first70"]["expectancy_r"]],
                          "last30": [r["last30"]["trades"], r["last30"]["expectancy_r"]],
                          "stress": p.get("stress_expectancy_r"), "p_holm": r["p_holm"]}, ensure_ascii=False))
    print(f"Готово за {rep['elapsed_s']} с; испытаний {trials['after']['total_trials_lower_bound']}; "
          f"отчёт {out / f'report-xinst2-{stamp}.md'}")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--download", action="store_true")
    g.add_argument("--run", action="store_true")
    ap.add_argument("--out", default="")
    ap.add_argument("--data-dir", default="")
    a = ap.parse_args()
    if a.download:
        if not a.out:
            print("[x] нужен --out (новый пустой каталог)")
            return 2
        return download(Path(a.out))
    if not a.data_dir:
        print("[x] нужен --data-dir")
        return 2
    return run(Path(a.data_dir), Path(a.out) if a.out else PRIVATE / "research")


if __name__ == "__main__":
    sys.exit(main())
