"""Живая проверка источников личного режима (Market Data Acquisition): Gemini, Chainlink, Uniswap v3.

    python scripts/market_data_live_check.py [--minutes 10] [--interval 10]

Только публичные данные, без ключей; запросы — через адаптеры MDE и Source Policy (личный режим владельца).
Если OWNER_TELEGRAM_IDS не задан, для этого процесса используется условный локальный id 9002 (локальная
проверка, не production). История пишется во ВРЕМЕННОЕ хранилище private_store и удаляется в конце.
Печатает JSON с метриками: задержки, свежесть, доля котировок не старше SAFETY_MAX_DATA_AGE_SEC, расхождения
между источниками, глубина истории, ошибки.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import statistics
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

LOCAL_OWNER = 9002


def _pct(a: float, b: float) -> float:
    return abs(a / b - 1) * 100


def _summ(xs: list[float], nd: int = 1) -> dict:
    if not xs:
        return {"n": 0}
    s = sorted(xs)
    return {"n": len(s), "p50": round(statistics.median(s), nd), "p95": round(s[max(0, int(len(s) * .95) - 1)], nd),
            "max": round(s[-1], nd)}


async def main(minutes: float, interval: float) -> dict:
    os.environ.setdefault("OWNER_TELEGRAM_IDS", str(LOCAL_OWNER))
    os.environ.setdefault("SAFETY_MAX_DATA_AGE_SEC", "60")
    from core import roles
    from market_data.history import HistoryStore
    from market_data.private import PrivateMarketData
    owner = sorted(roles.owner_ids())[0]
    max_age = float(os.environ["SAFETY_MAX_DATA_AGE_SEC"])
    from market_data import source_policy
    from market_data.adapters.gemini import GeminiLiveQuotes
    live = GeminiLiveQuotes(("BTCUSD", "ETHUSD", "SOLUSD"))
    with source_policy.owner_scope(owner):          # задача потока наследует личный режим владельца
        live.start()
    svc = PrivateMarketData(live=live)
    for _ in range(100):                            # до 10 с на подключение и первые события книги
        if len(live.quotes) >= 3:
            break
        await asyncio.sleep(0.1)
    syms = ("BTCUSD", "ETHUSD", "SOLUSD", "BTCUSD.ORACLE", "ETHUSD.ORACLE", "ETHUSDC", "BTCUSDC")
    lat = {s: [] for s in syms}
    ok = {s: 0 for s in syms}
    errors: dict[str, dict[str, int]] = {s: {} for s in syms}
    age = {s: [] for s in syms}
    div = {"BTC oracle-gemini": [], "ETH oracle-gemini": [], "ETH dex-gemini": [], "BTC dex-gemini": []}
    spread = {"BTCUSD": [], "ETHUSD": [], "SOLUSD": []}
    rounds = 0
    end = time.time() + minutes * 60
    while True:
        rounds += 1
        got = {}
        for s in syms:
            t0 = time.perf_counter()
            try:
                r = await svc.reference_quote(owner, s, max_age=max_age)
                lat[s].append((time.perf_counter() - t0) * 1000)
                ok[s] += 1
                age[s].append(r["age_sec"])
                got[s] = r
                if r.get("bid") and r.get("ask"):
                    spread[s].append((r["ask"] - r["bid"]) / ((r["ask"] + r["bid"]) / 2) * 100)
            except Exception as e:  # noqa: BLE001
                k = type(e).__name__
                errors[s][k] = errors[s].get(k, 0) + 1
        for name, a, b in (("BTC oracle-gemini", "BTCUSD.ORACLE", "BTCUSD"), ("ETH oracle-gemini", "ETHUSD.ORACLE", "ETHUSD"),
                           ("ETH dex-gemini", "ETHUSDC", "ETHUSD"), ("BTC dex-gemini", "BTCUSDC", "BTCUSD")):
            if a in got and b in got:
                div[name].append(_pct(got[a]["price"], got[b]["price"]))
        if time.time() >= end:
            break
        await asyncio.sleep(interval)

    rep: dict = {"window_min": minutes, "rounds": rounds, "max_age_s": max_age,
                 "note": "задержка — полный путь запроса через адаптер; свежесть — по метке источника"}
    for s in syms:
        rep[s] = {"ok": ok[s], "errors": errors[s], "share_ok": round(ok[s] / rounds, 3),
                  "latency_ms": _summ(lat[s], 0), "age_s": _summ(age[s])}
    rep["spread_pct"] = {k: _summ(v, 4) for k, v in spread.items()}
    rep["divergence_pct"] = {k: _summ(v, 4) for k, v in div.items()}
    st = live.status()
    rep["gemini_ws"] = {k: st[k] for k in ("connected", "stale", "book", "trade", "invalid", "out_of_order",
                                           "duplicate_trade", "resets", "unknown")}
    rep["gemini_ws"]["stream"] = {k: st["stream"][k] for k in ("connects", "disconnects", "messages", "parse_errors",
                                                               "last_latency_ms", "last_error")}

    # История: глубина и запись в отдельное временное хранилище личного режима.
    now = int(time.time() * 1000)
    hist: dict = {}
    for src, mk, sym, tf, back in (("gemini", "spot", "BTCUSD", "1d", 400 * 86400_000),
                                   ("gemini", "spot", "BTCUSD", "1h", 70 * 86400_000),
                                   ("gemini", "spot", "BTCUSD", "1m", 2 * 86400_000),
                                   ("uniswap_v3", "dex", "ETHUSDC", "1m", 6 * 3600_000)):
        t0 = time.perf_counter()
        try:
            rows = await svc.research_candles(owner, src, mk, sym, tf, now - back, now)
            hist[f"{src}:{sym}:{tf}"] = {"candles": len(rows), "first": time.strftime("%Y-%m-%d %H:%M", time.gmtime(rows[0].open_time / 1000)) if rows else None,
                                         "ms": round((time.perf_counter() - t0) * 1000)}
        except Exception as e:  # noqa: BLE001
            hist[f"{src}:{sym}:{tf}"] = {"error": f"{type(e).__name__}: {e}"[:160]}
    try:
        orc = await svc.oracle_history(owner, "BTCUSD", count=300)
        span_h = (orc[-1]["updated_at"] - orc[0]["updated_at"]) / 3600
        hist["chainlink:BTCUSD:rounds"] = {"rounds": len(orc), "span_h": round(span_h, 1),
                                           "rounds_per_h": round(len(orc) / span_h, 1) if span_h else None}
    except Exception as e:  # noqa: BLE001
        hist["chainlink:BTCUSD:rounds"] = {"error": f"{type(e).__name__}: {e}"[:160]}
    tmp = tempfile.mkdtemp(prefix="cp-private-")
    try:
        store = HistoryStore(os.path.join(tmp, "private_market.db"), store_purpose="private_store")
        for src, mk, sym, tf, back in (("gemini", "spot", "BTCUSD", "1h", 7 * 86400_000),
                                       ("uniswap_v3", "dex", "ETHUSDC", "5m", 3 * 3600_000)):
            res = await svc.collect(owner, store, src, mk, sym, tf, now - back)
            hist[f"collect {src}:{sym}:{tf}"] = {k: res[k] for k in ("new", "conflicts", "rejected", "empty", "quality_status")}
        hist["private_store_mb"] = round(store.size_mb(), 3)
    finally:
        await svc.aclose()
        shutil.rmtree(tmp, ignore_errors=True)
    rep["history"] = hist
    return rep


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--minutes", type=float, default=10)
    ap.add_argument("--interval", type=float, default=10)
    a = ap.parse_args()
    print(json.dumps(asyncio.run(main(a.minutes, a.interval)), indent=1, ensure_ascii=True))
