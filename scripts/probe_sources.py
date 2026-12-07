#!/usr/bin/env python3
"""Read-only проверка доступности ПУБЛИЧНЫХ рыночных источников с текущей машины.

Только GET к публичным эндпоинтам, без ключей и без авторизации. Ничего не записывает.
Нужен только стандартный Python (запускается и на сервере, и локально):

  python3 scripts/probe_sources.py [--json]

Выводит по каждому эндпоинту: HTTP-код, задержку и короткую причину отказа (если есть).
Отказ по региону (403/451) — это ограничение, которое мы НЕ обходим.

Phase 04.1: проверяются только эндпоинты, разрешённые Source Policy для диагностики (market_data/source_policy.py):
Bybit, основной API Binance и фьючерсы Binance недоступны оператору из США и НЕ запрашиваются — в том числе
с сервера в Германии (это был бы обход ограничения). Остальные строки выводятся как «пропущено политикой».
"""
from __future__ import annotations

import json
import sys
import time
import urllib.error
import urllib.request

UA = "cryptopilot-probe/1.0"

PROBES = [
    # (источник, назначение, url)
    ("binance", "spot mirror ticker", "https://data-api.binance.vision/api/v3/ticker/bookTicker?symbol=BTCUSDT"),
    ("binance", "spot main ticker", "https://api.binance.com/api/v3/ticker/bookTicker?symbol=BTCUSDT"),
    ("binance", "usdm premiumIndex", "https://fapi.binance.com/fapi/v1/premiumIndex?symbol=BTCUSDT"),
    ("binance", "usdm openInterest", "https://fapi.binance.com/fapi/v1/openInterest?symbol=BTCUSDT"),
    ("binance_us", "spot ticker", "https://api.binance.us/api/v3/ticker/bookTicker?symbol=BTCUSDT"),
    ("coinbase", "spot ticker", "https://api.exchange.coinbase.com/products/BTC-USD/ticker"),
    ("kraken", "spot ticker", "https://api.kraken.com/0/public/Ticker?pair=XBTUSD"),
    ("bybit", "server time", "https://api.bybit.com/v5/market/time"),
    ("bybit", "spot ticker", "https://api.bybit.com/v5/market/tickers?category=spot&symbol=BTCUSDT"),
    ("bybit", "linear ticker (funding/OI)", "https://api.bybit.com/v5/market/tickers?category=linear&symbol=BTCUSDT"),
    ("bybit", "spot kline", "https://api.bybit.com/v5/market/kline?category=spot&symbol=BTCUSDT&interval=60&limit=3"),
    ("bybit", "linear orderbook", "https://api.bybit.com/v5/market/orderbook?category=linear&symbol=BTCUSDT&limit=5"),
    ("bybit", "linear recent-trade", "https://api.bybit.com/v5/market/recent-trade?category=linear&symbol=BTCUSDT&limit=5"),
    ("bybit", "linear open-interest", "https://api.bybit.com/v5/market/open-interest?category=linear&symbol=BTCUSDT&intervalTime=5min&limit=2"),
    ("bybit", "linear funding history", "https://api.bybit.com/v5/market/funding/history?category=linear&symbol=BTCUSDT&limit=2"),
    ("bybit", "spot instruments", "https://api.bybit.com/v5/market/instruments-info?category=spot&symbol=BTCUSDT"),
]


def _policy_filter():
    """(источник, рынок, хост) → разрешено ли diagnostic. Без политики скрипт не работает."""
    import os
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    from market_data import source_policy  # noqa: E402

    def ok(src: str, url: str) -> tuple[bool, str]:
        host = "/".join(url.split("/")[:3])
        market = "linear" if ("fapi." in url or "category=linear" in url) else "spot"
        return source_policy.decision(src, "diagnostic", market, host)
    return ok


def probe(url: str) -> dict:
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    t0 = time.perf_counter()
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            body = r.read(400_000)
            code = r.status
            hdr = {k.lower(): v for k, v in r.headers.items()}
    except urllib.error.HTTPError as e:
        body, code = e.read(2000), e.code
        hdr = {k.lower(): v for k, v in e.headers.items()}
    except Exception as e:  # noqa: BLE001
        return {"code": None, "ms": round((time.perf_counter() - t0) * 1000), "note": type(e).__name__ + ": " + str(e)[:120]}
    ms = round((time.perf_counter() - t0) * 1000)
    note = ""
    try:
        d = json.loads(body.decode("utf-8", "replace"))
        if isinstance(d, dict):
            if "retCode" in d:  # Bybit
                note = f"retCode={d.get('retCode')} {str(d.get('retMsg'))[:60]}"
            elif d.get("error"):
                note = str(d.get("error"))[:80]
            elif "msg" in d:
                note = str(d.get("msg"))[:80]
    except Exception:  # noqa: BLE001
        note = body[:80].decode("utf-8", "replace").replace("\n", " ")
    limits = {k: v for k, v in hdr.items() if "limit" in k or "used-weight" in k}
    return {"code": code, "ms": ms, "note": note, "limits": limits}


def main() -> int:
    for s in (sys.stdout,):
        try:
            s.reconfigure(encoding="utf-8", errors="replace")
        except Exception:  # noqa: BLE001
            pass
    out = []
    allowed = _policy_filter()
    for src, what, url in PROBES:
        ok, why = allowed(src, url)
        if not ok:
            out.append({"source": src, "what": what, "url": url, "code": None, "ms": 0,
                        "note": f"пропущено Source Policy: {why}"[:160]})
            continue
        r = probe(url)
        out.append({"source": src, "what": what, "url": url, **r})
    if "--json" in sys.argv:
        print(json.dumps(out, ensure_ascii=False, indent=1))
    else:
        for r in out:
            print(f"{r['source']:<11} {r['what']:<28} {str(r['code']):<5} {r['ms']:>5} мс  {r['note']}  {r.get('limits') or ''}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
