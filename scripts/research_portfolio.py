"""Портфельный моментум с ребалансировкой (предрегистрация: strategy_lab/pmom_def.py; описание: docs/RESEARCH_PORTFOLIO.md).

    C:/Users/apkar/crypto-trade-bot/.venv/Scripts/python.exe scripts/research_portfolio.py --download-crypto --out DIR

`--download-crypto` — публичные свечи D1 всех пар к USDT (снимок exchangeInfo: TRADING и BREAK, без исключённых
по устройству актива) с публичного зеркала Binance data-api.binance.vision в НОВЫЙ пустой каталог; пауза ≥ 1.5 с
между запросами; сырые ответы, manifest.json (url, статус, sha256, время) и selection.json. Правила не
прогоняются, ключей нет, $0. Терминал MT5 не используется.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from strategy_lab import pmom_def as D  # noqa: E402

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


def download_crypto(out: Path) -> int:
    if out.exists() and any(out.iterdir()):
        print(f"[x] каталог {out} не пуст — нужен новый пустой каталог")
        return 2
    out.mkdir(parents=True, exist_ok=True)
    manifest: list[dict] = []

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
    time.sleep(PAUSE_S)
    for n, s in enumerate(keep):
        start, page = 0, 0
        while True:
            url = f"{BASE_URL}/klines?symbol={s}&interval=1d&startTime={int(start)}&limit=1000"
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


def main() -> int:
    ap = argparse.ArgumentParser()
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--download-crypto", action="store_true")
    ap.add_argument("--out", default="")
    a = ap.parse_args()
    if a.download_crypto:
        if not a.out:
            print("[x] нужен --out (новый пустой каталог)")
            return 2
        return download_crypto(Path(a.out))
    return 2


if __name__ == "__main__":
    sys.exit(main())
