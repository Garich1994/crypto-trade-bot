"""CORE Portfolio Research — проверка доступности данных (ТОЛЬКО ЧТЕНИЕ, без заявок и без расчёта доходностей моделей).

    C:/Users/apkar/crypto-trade-bot/.venv/Scripts/python.exe scripts/research_core_probe.py [--out DIR]

Что делает (каждый запрос — GET):
  * Alpaca paper-api ``/v2/assets/{символ}`` — статус, tradable, fractionable (номер счёта не запрашивается);
  * Alpaca data-api ``/v2/stocks/bars`` (1Day, ``adjustment=all`` — поправка на сплиты и дивиденды) для фидов ``sip`` и
    ``iex`` с 2000-01-01: какой фид отдаёт историю на бесплатном плане и с какой даты (первая свеча);
  * ``adjustment=raw`` фида ``iex`` за последние 400 дней (сверка дивидендов, выводимых из отношения поправленной цены
    к сырой, с официальными корпоративными действиями ``/v1/corporate-actions``);
  * U.S. Treasury (home.treasury.gov, источник ``treasury`` в corp/sources.py, CC0): дневная кривая доходностей
    одним файлом за всю историю — ставка «3 Mo» для доходности денег в исследовании.

Ключи Paper — из ~/cp-private/alpaca.env(.txt) загрузчиком scripts/alpaca_probe.py; нигде не печатаются. Ответы
сохраняются как есть (вне git) с SHA-256 в manifest.json: ~/cp-private/research/core-<время>/data.
Yahoo не запрашивается (не утверждённый источник); история до 2016 — только существующий кэш xinst2.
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

from brokers.alpaca.data import DATA_BASE, PAPER_BASE  # noqa: E402
from brokers.alpaca.http import AlpacaHTTP, AlpacaHTTPError, AlpacaNetworkError, AlpacaNotConfigured, keys_from_env  # noqa: E402

SYMBOLS = ("SPY", "VEA", "EFA", "IEF", "TLT", "GLD", "VNQ", "BIL", "SHY", "AGG")
TREASURY_ALL = ("https://home.treasury.gov/resource-center/data-chart-center/interest-rates/daily-treasury-rates.csv/"
                "all/all?type=daily_treasury_yield_curve&field_tdr_date_value=all&page&_format=csv")


class GetOnly:
    """Только GET к хостам Alpaca (данные и paper); путь заявок/позиций/счёта — отказ до сети."""

    FORBIDDEN = ("/v2/orders", "/v2/positions", "/v2/account")

    def __init__(self, http: AlpacaHTTP):
        self.http = http
        self.calls = 0

    def get(self, url: str, params: dict | None = None):
        if any(url.split(".markets", 1)[-1].startswith(p) for p in self.FORBIDDEN):
            raise PermissionError("проба данных не читает счёт, заявки и позиции")
        self.calls += 1
        return self.http.call("GET", url, params=params, ok=(200,))


def _save(root: Path, rel: str, obj, man: list, url: str, status: int) -> None:
    raw = json.dumps(obj, ensure_ascii=False).encode() if not isinstance(obj, bytes) else obj
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(raw)
    man.append({"file": rel, "url": url, "status": status, "bytes": len(raw),
                "sha256": hashlib.sha256(raw).hexdigest(), "fetched_ms": int(time.time() * 1000)})


def bars_all(g: GetOnly, sym: str, feed: str, adjustment: str, start: str, end: str) -> dict:
    url = f"{DATA_BASE}/v2/stocks/bars"
    rows, token, pages = [], None, 0
    while True:
        d = g.get(url, {"symbols": sym, "timeframe": "1Day", "start": start, "end": end, "limit": 10000,
                        "feed": feed, "adjustment": adjustment, "sort": "asc", "page_token": token})
        rows += (d.get("bars") or {}).get(sym) or []
        token, pages = d.get("next_page_token"), pages + 1
        if not token or pages >= 20:
            break
    return {"symbol": sym, "feed": feed, "adjustment": adjustment, "start": start, "end": end, "pages": pages,
            "bars": rows}


def main(argv=None) -> int:
    for st in (sys.stdout, sys.stderr):
        if st is not None and hasattr(st, "reconfigure"):
            st.reconfigure(encoding="utf-8", errors="replace")
    from scripts.alpaca_probe import default_env_file, read_env_file
    ap = argparse.ArgumentParser()
    ap.add_argument("--env-file", default=str(default_env_file()))
    ap.add_argument("--out", default=None)
    ap.add_argument("--no-treasury", action="store_true")
    a = ap.parse_args(argv)
    stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
    root = Path(a.out) if a.out else Path.home() / "cp-private" / "research" / f"core-{stamp}"
    data = root / "data"
    if data.exists() and any(data.iterdir()):
        print(f"[x] каталог {data} не пуст — нужен новый")
        return 2
    data.mkdir(parents=True, exist_ok=True)
    env = {**os.environ, **read_env_file(Path(a.env_file))}
    try:
        key, secret = keys_from_env(env)
    except AlpacaNotConfigured as e:
        print(f"[x] {e}")
        return 2
    g = GetOnly(AlpacaHTTP(key, secret))
    man: list = []
    probe: dict = {"generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "assets": {}, "bars": {},
                   "corporate_actions": None, "treasury": None}
    end_hist = time.strftime("%Y-%m-%dT00:00:00Z", time.gmtime(time.time() - 86400))
    start_recent = time.strftime("%Y-%m-%dT00:00:00Z", time.gmtime(time.time() - 400 * 86400))
    try:
        for s in SYMBOLS:
            url = f"{PAPER_BASE}/v2/assets/{s}"
            try:
                x = g.get(url)
                keep = {k: x.get(k) for k in ("symbol", "name", "exchange", "class", "status", "tradable",
                                               "fractionable", "shortable", "marginable", "easy_to_borrow")}
                probe["assets"][s] = keep
                _save(data, f"alpaca/assets/{s}.json", keep, man, url, 200)
            except AlpacaHTTPError as e:
                probe["assets"][s] = {"error": f"HTTP {e.status}"}
            for feed in ("sip", "iex"):
                k = f"{s}:{feed}:all"
                try:
                    b = bars_all(g, s, feed, "all", "2000-01-01T00:00:00Z", end_hist)
                    rows = b["bars"]
                    probe["bars"][k] = {"n": len(rows), "first": rows[0]["t"][:10] if rows else None,
                                        "last": rows[-1]["t"][:10] if rows else None, "pages": b["pages"]}
                    _save(data, f"alpaca/bars/{s}-{feed}-all.json", b, man, f"{DATA_BASE}/v2/stocks/bars", 200)
                except AlpacaHTTPError as e:
                    probe["bars"][k] = {"error": f"HTTP {e.status}", "detail": str(e)[:160]}
            k = f"{s}:iex:raw_recent"
            try:
                b = bars_all(g, s, "iex", "raw", start_recent, end_hist)
                probe["bars"][k] = {"n": len(b["bars"]), "first": b["bars"][0]["t"][:10] if b["bars"] else None}
                _save(data, f"alpaca/bars/{s}-iex-raw-recent.json", b, man, f"{DATA_BASE}/v2/stocks/bars", 200)
            except AlpacaHTTPError as e:
                probe["bars"][k] = {"error": f"HTTP {e.status}", "detail": str(e)[:160]}
        url = f"{DATA_BASE}/v1/corporate-actions"
        try:
            ca = g.get(url, {"symbols": ",".join(SYMBOLS), "types": "cash_dividend,forward_split,reverse_split",
                             "start": start_recent[:10], "end": end_hist[:10], "limit": 1000})
            n = {k: len(v) for k, v in (ca.get("corporate_actions") or {}).items()} if isinstance(ca, dict) else None
            probe["corporate_actions"] = {"ok": True, "counts": n}
            _save(data, "alpaca/corporate_actions.json", ca, man, url, 200)
        except AlpacaHTTPError as e:
            probe["corporate_actions"] = {"ok": False, "error": f"HTTP {e.status}", "detail": str(e)[:160]}
    except AlpacaNetworkError as e:
        probe["network_error"] = type(e).__name__
    probe["alpaca_get_calls"] = g.calls
    if not a.no_treasury:
        from corp.http import FetchError, Fetcher, TemporaryFetchError
        f = Fetcher(str(root / "http_quota.db"))
        try:
            r = f.fetch("treasury", TREASURY_ALL, attempts=2)
            body = r["body"]
            _save(data, "treasury/daily_treasury_yield_curve_all.csv", body, man, TREASURY_ALL, r["status"])
            lines = body.decode("utf-8-sig", "replace").splitlines()
            probe["treasury"] = {"status": r["status"], "rows": max(0, len(lines) - 1),
                                 "header": lines[0][:200] if lines else None,
                                 "newest": lines[1][:10] if len(lines) > 1 else None,
                                 "oldest": lines[-1][:10] if len(lines) > 1 else None}
        except (FetchError, TemporaryFetchError) as e:
            probe["treasury"] = {"error": str(e)[:200]}
    (data / "manifest.json").write_text(json.dumps(man, ensure_ascii=False, indent=1), encoding="utf-8")
    (root / "probe.json").write_text(json.dumps(probe, ensure_ascii=False, indent=1), encoding="utf-8")
    print(json.dumps(probe, ensure_ascii=False, indent=1))
    print(f"Сохранено (вне git): {root}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
