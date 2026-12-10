"""Пакет crypto_mtf — три MTF-гипотезы long-only на крипто-споте (предрегистрация: strategy_lab/crypto_mtf_def.py;
описание и результаты: docs/CRYPTO_MTF.md).

    C:/Users/apkar/crypto-trade-bot/.venv/Scripts/python.exe scripts/research_crypto_mtf.py --download
    C:/Users/apkar/crypto-trade-bot/.venv/Scripts/python.exe scripts/research_crypto_mtf.py --dry-run
    C:/Users/apkar/crypto-trade-bot/.venv/Scripts/python.exe scripts/research_crypto_mtf.py --run

`--download` — месячные zip свечей 1h/15m (и несколько 1d/4h для сверки агрегации) с data.binance.vision
(Source Policy: `binance`, collect, spot), ≤ 2 запросов/с, повторы с паузой, SHA-256 по .CHECKSUM; кэш вне git.
`--dry-run` — проверка кэша, пропусков, сверка агрегации 1h→4h/1d и аудит причинности на реальных данных;
результаты гипотез НЕ считаются.
`--run` — один раз: H1–H3 × IS/OOS × база/стресс, плацебо, DSR, правило решения; отчёт в
~/cp-private/research/crypto-mtf/run-<время>/. Сеть не используется, ордеров нет.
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

from strategy_lab import crypto_mtf_def as D  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
PREREG_SHA = "b96cb99074b91e25689a532a7b85ba69c40c6ebaafdf940b0fc7375c064dc3c6"
PREREG_COMMIT = "b4880de"
CODE_FILES = ("strategy_lab/crypto_mtf_def.py", "strategy_lab/crypto_mtf.py", "scripts/research_crypto_mtf.py")
REG_PATH = Path(os.environ.get("MT5_LAB_DB_PATH") or Path.home() / "cp-private" / "mt5" / "strategy_lab_mt5.db")
BASE = Path.home() / "cp-private" / "research" / "crypto-mtf"
CACHE = BASE / "cache"
HOST = "https://data.binance.vision"
MIN_INTERVAL_S = 0.55            # ≤ 2 запросов/с
UA = "research-client/1.0"
#: файлы для сверки агрегации 1h → 4h/1d (описательно): разные годы, включая формат с микросекундами (2025+)
VERIFY = (("BTCUSDT", "1d", "2020-03"), ("BTCUSDT", "4h", "2020-03"), ("ETHUSDT", "1d", "2021-05"),
          ("XRPUSDT", "4h", "2023-06"), ("SOLUSDT", "1d", "2025-02"), ("LINKUSDT", "4h", "2026-10"))


def _git(*args) -> str:
    return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True, timeout=60).stdout.strip()


def _json(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, indent=1,
                      default=lambda o: o.tolist() if hasattr(o, "tolist") else str(o))


# ============================================================================================ загрузка
def months(a: str, b: str) -> list[str]:
    y, m = map(int, a.split("-"))
    y1, m1 = map(int, b.split("-"))
    out = []
    while (y, m) <= (y1, m1):
        out.append(f"{y:04d}-{m:02d}")
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return out


class Fetcher:
    def __init__(self):
        self.last = 0.0
        self.n = 0

    def get(self, url: str, *, tries: int = 5) -> tuple[int, bytes]:
        from market_data import source_policy as sp
        sp.check("binance", "collect", "spot", url)
        delay = 2.0
        for k in range(tries):
            wait = MIN_INTERVAL_S - (time.time() - self.last)
            if wait > 0:
                time.sleep(wait)
            self.last = time.time()
            self.n += 1
            try:
                req = urllib.request.Request(url, headers={"User-Agent": UA})
                with urllib.request.urlopen(req, timeout=60) as r:
                    return r.status, r.read()
            except urllib.error.HTTPError as e:
                if e.code == 404:
                    return 404, b""
                if e.code not in (429, 500, 502, 503, 504) or k == tries - 1:
                    return e.code, b""
            except (urllib.error.URLError, TimeoutError, ConnectionError, OSError):
                if k == tries - 1:
                    return -1, b""
            time.sleep(delay)
            delay *= 2
        return -1, b""


def fetch_one(f: Fetcher, sym: str, tf: str, ym: str) -> dict:
    name = f"{sym}-{tf}-{ym}.zip"
    url = f"{HOST}/data/spot/monthly/klines/{sym}/{tf}/{name}"
    d = CACHE / sym / tf
    d.mkdir(parents=True, exist_ok=True)
    zp, cp = d / name, d / (name + ".CHECKSUM")
    rec = {"symbol": sym, "tf": tf, "month": ym, "url": url}
    if zp.exists() and cp.exists():
        want = cp.read_text(encoding="ascii").split()[0].strip().lower()
        got = hashlib.sha256(zp.read_bytes()).hexdigest()
        if want == got:
            rec.update({"status": "cached", "sha256": got, "bytes": zp.stat().st_size})
            return rec
    st, body = f.get(url + ".CHECKSUM")
    if st == 404:
        rec["status"] = "missing"
        return rec
    if st != 200:
        rec["status"] = f"checksum_http_{st}"
        return rec
    want = body.decode("ascii", "replace").split()[0].strip().lower()
    for attempt in range(3):
        st, z = f.get(url)
        if st != 200:
            rec["status"] = f"zip_http_{st}"
            return rec
        got = hashlib.sha256(z).hexdigest()
        if got == want:
            zp.write_bytes(z)
            cp.write_bytes(body)
            rec.update({"status": "ok", "sha256": got, "bytes": len(z)})
            return rec
    rec.update({"status": "sha_mismatch", "want": want, "got": got})
    return rec


def download() -> int:
    CACHE.mkdir(parents=True, exist_ok=True)
    f = Fetcher()
    recs = []
    t0 = time.time()
    jobs = [(s, tf, ym) for tf in D.DATA["download_tfs"] for s in D.SYMBOLS
            for ym in months(D.DOWNLOAD_FROM, D.DOWNLOAD_TO)] + list(VERIFY)
    for i, (s, tf, ym) in enumerate(jobs):
        r = fetch_one(f, s, tf, ym)
        recs.append(r)
        if r["status"] not in ("ok", "cached", "missing"):
            print("[!]", r, flush=True)
        if i % 50 == 0:
            print(f"{i}/{len(jobs)} requests={f.n} {time.time() - t0:.0f}s", flush=True)
    man = {"generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "host": HOST,
           "attribution": D.DATA["attribution"], "requests": f.n, "files": recs}
    (CACHE / "manifest.json").write_text(_json(man), encoding="utf-8")
    bad = [r for r in recs if r["status"] not in ("ok", "cached", "missing")]
    print(_json({"requests": f.n, "elapsed_s": round(time.time() - t0), "ok": sum(r["status"] == "ok" for r in recs),
                 "cached": sum(r["status"] == "cached" for r in recs),
                 "missing": [(r["symbol"], r["tf"], r["month"]) for r in recs if r["status"] == "missing"],
                 "bad": bad}))
    return 0 if not bad else 4


# ============================================================================================ прогон
def preflight() -> list[str]:
    why = []
    if D.definition_sha() != PREREG_SHA:
        why.append(f"хеш определения {D.definition_sha()} ≠ предрегистрации {PREREG_SHA}")
    if _git("diff", "--name-only", PREREG_COMMIT, "--", "strategy_lab/crypto_mtf_def.py"):
        why.append("strategy_lab/crypto_mtf_def.py изменён после коммита предрегистрации")
    for f in CODE_FILES:
        if _git("status", "--porcelain", "--", f):
            why.append(f"{f} изменён и не закоммичен — прогон только по закоммиченному коду")
    return why


def dry_run() -> int:
    from strategy_lab import crypto_mtf as C
    why = [w for w in preflight() if "не закоммичен" not in w]
    if why:
        print("[x] " + "\n[x] ".join(why))
        return 2
    t0 = time.time()
    data = C.load_all(CACHE)
    info = {s: C.data_info(data[s]) for s in data}
    ver = C.verify_aggregation(CACHE, data, VERIFY)
    db = C.crosscheck_db(Path.home() / "crypto-trade-bot" / "data" / "market_data.db", data)
    audit = C.causality_audit(data, n_checks=40)
    (BASE / "dry_run.json").write_text(_json({"data": info, "aggregation_check": ver, "db_crosscheck": db,
                                              "causality_audit": audit}), encoding="utf-8")
    print(_json({"data": info, "aggregation_check": ver, "db_crosscheck": db, "causality_audit": audit,
                 "elapsed_s": round(time.time() - t0, 1)}))
    return 0 if audit["ok"] else 3


def run() -> int:
    from strategy_lab import crypto_mtf as C
    from strategy_lab.registry import Registry
    why = preflight()
    reg = Registry(REG_PATH)
    led = [r for r in reg.trial_ledger() if D.TITLE in (r.get("note") or "")]
    if len(led) != 1:
        why.append(f"в учёте испытаний {len(led)} записей пакета (ожидается ровно 1 — запись предрегистрации)")
    done = sorted(BASE.glob("run-*/report.json"))
    if done:
        why.append(f"пакет уже прогонялся ({done[0].parent}) — повтор запрещён")
    if why:
        print("[x] прогон отклонён:\n  " + "\n  ".join(why))
        return 2
    commit = _git("rev-parse", "HEAD")
    t0 = time.time()
    data = C.load_all(CACHE)
    audit = C.causality_audit(data, n_checks=40)
    if not audit["ok"]:
        print("[x] аудит причинности не пройден")
        print(_json(audit))
        return 3
    trials = reg.total_trials()
    rep = C.evaluate(data, n_trials=trials["total_trials_lower_bound"])
    rep.update({"generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "title": D.TITLE,
                "git_commit": commit, "prereg_commit": PREREG_COMMIT, "definition_sha": D.definition_sha(),
                "code_hash": C.code_hash(), "registry": {"total": trials, "ledger_id": led[0]["entry_id"]},
                "data": {s: C.data_info(data[s]) for s in data}, "causality_audit": audit,
                "elapsed_s": round(time.time() - t0, 1)})
    d0 = C.ms(D.PERIODS["IS"][0])
    d1 = C.ms(D.PERIODS["OOS"][1])
    for h in D.HYPOTHESES:
        for s in D.SYMBOLS:
            for tf in ("1h", "15m") if h == "H1" else ("1h",):
                reg.record_usage(source=D.DATA["source"], market=D.DATA["market"], symbol=s, tf=tf, segment="dev",
                                 start_ms=d0, end_ms=d1, note=f"{h}|{tf}|{D.NOTE_TAG}")
    out = BASE / f"run-{time.strftime('%Y%m%d-%H%M%S', time.gmtime())}"
    out.mkdir(parents=True, exist_ok=False)
    C.write_trades(out, rep)
    rep_small = {k: v for k, v in rep.items() if k != "trades"}
    (out / "report.json").write_text(_json(rep_small), encoding="utf-8")
    md = C.markdown(rep)
    (out / "tables.md").write_text(md, encoding="utf-8")
    print(md)
    print(_json({"out": str(out), "decisions": rep["decisions"], "elapsed_s": rep["elapsed_s"]}))
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--download", action="store_true")
    g.add_argument("--dry-run", action="store_true")
    g.add_argument("--run", action="store_true")
    a = ap.parse_args()
    if a.download:
        return download()
    return dry_run() if a.dry_run else run()


if __name__ == "__main__":
    sys.exit(main())
