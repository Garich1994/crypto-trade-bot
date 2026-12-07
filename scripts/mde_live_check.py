#!/usr/bin/env python3
"""Реальная read-only проверка Market Data Engine на публичных данных (без ключей, без записи в боевые БД).

  python scripts/mde_live_check.py [--sources binance,coinbase,kraken] [--ws-seconds 30] [--json]

Что делает: для каждого источника и рынка — список инструментов, котировка, свечи + проверка качества, стакан,
сделки, funding/OI; межбиржевое сравнение; WebSocket Bybit (тикеры + ликвидации) с принудительным разрывом
для замера восстановления; загрузка истории во ВРЕМЕННУЮ базу (замер скорости и размера).
Если источник недоступен из региона — это фиксируется как ограничение (обход не выполняется).

Phase 04.1: все запросы идут с целью diagnostic и подчиняются Source Policy — источник или рынок без разрешения
diagnostic не запрашивается (Bybit отключён полностью, Binance — только spot через data-api.binance.vision);
загрузка истории — только для источников с разрешением store; межбиржевое сравнение — только при разрешении display.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("CRYPTOPILOT_NO_DOTENV", "1")

from market_data import source_policy  # noqa: E402
from market_data.engine import MarketDataEngine  # noqa: E402
from market_data.errors import MarketDataError  # noqa: E402
from market_data.events import EventBus  # noqa: E402
from market_data.history import HistoryStore, sync  # noqa: E402
from market_data.models import now_ms  # noqa: E402
from market_data.quality import check_candles, check_quote  # noqa: E402


async def timed(coro):
    t0 = time.perf_counter()
    try:
        r = await coro
        return r, round((time.perf_counter() - t0) * 1000), None
    except MarketDataError as e:
        return None, round((time.perf_counter() - t0) * 1000), f"{e.code}: {e}"
    except Exception as e:  # noqa: BLE001
        return None, round((time.perf_counter() - t0) * 1000), f"{type(e).__name__}: {e}"


async def check_source(e: MarketDataEngine, name: str, out: dict) -> None:
    ad = e.adapter(name)
    for market in ("spot", "linear"):
        r: dict = {}
        out[f"{name}:{market}"] = r
        ok, why = source_policy.decision(name, "diagnostic", market)
        if not ok:
            r["skipped_by_policy"] = why
            continue
        if not ad.supports(market, "quote"):
            r["not_supported"] = True
            continue
        ins, ms, err = await timed(ad.instruments(market))
        r["instruments"] = {"ms": ms, "error": err, "count": len(ins or []),
                            "trading": sum(1 for i in ins or [] if i.status == "trading"),
                            "quotes": sorted({i.quote for i in ins or []})[:12]}
        if err and ("RESTRICTED" in err):
            r["restricted"] = True
            continue
        qt, ms, err = await timed(ad.quote(market, "BTCUSDT"))
        r["quote"] = {"ms": ms, "error": err}
        if qt:
            rep = check_quote(qt, max_age=60)
            r["quote"].update({"last": qt.last, "bid": qt.bid, "ask": qt.ask, "spread_pct": qt.spread_pct,
                               "age_sec": round(qt.age_sec(), 3), "quality": rep.status,
                               "funding_rate": qt.funding_rate, "open_interest": qt.open_interest})
        cs, ms, err = await timed(ad.candles(market, "BTCUSDT", "1h", 500))
        r["candles_1h"] = {"ms": ms, "error": err}
        if cs:
            rep = check_candles([c for c in cs if c.closed], "1h", expect_closed=True)
            r["candles_1h"].update({"n": len(cs), "unclosed": sum(1 for c in cs if not c.closed),
                                    "quality": rep.status, "issues": rep.to_dict()["issue_counts"]})
        ob, ms, err = await timed(ad.orderbook(market, "BTCUSDT", 50))
        r["orderbook"] = {"ms": ms, "error": err}
        if ob:
            d = ob.depth_quote(0.5)
            r["orderbook"].update({"levels": [len(ob.bids), len(ob.asks)],
                                   "depth_0.5pct_usdt": [round(d["bid"]), round(d["ask"])]})
        tr, ms, err = await timed(ad.trades(market, "BTCUSDT", 500))
        r["trades"] = {"ms": ms, "error": err, "n": len(tr or []),
                       "buy_share": round(sum(1 for t in tr if t.taker_side == "buy") / len(tr), 3) if tr else None}
        if market == "linear":
            fr, ms, err = await timed(ad.funding("BTCUSDT", 10))
            r["funding_history"] = {"ms": ms, "error": err, "n": len(fr or []),
                                    "last": fr[-1].rate if fr else None}
            oi, ms, err = await timed(ad.open_interest("BTCUSDT", "5min", 10))
            r["open_interest"] = {"ms": ms, "error": err, "n": len(oi or []), "last": oi[-1].value if oi else None}


async def ws_check(e: MarketDataEngine, seconds: float) -> dict:
    from market_data.ws import aiohttp_connect
    state = {"n": 0}

    async def flaky_connect(url):
        conn = await aiohttp_connect(url)
        state["n"] += 1
        if state["n"] == 1:          # первое подключение принудительно рвём через 8 с — замер восстановления
            async def killer():
                await asyncio.sleep(8)
                await conn._ws.close()
            asyncio.create_task(killer())
        return conn

    syms = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "XRPUSDT", "DOGEUSDT"]
    lin = e.start_bybit_stream("linear", syms, liquidations=True, connect=flaky_connect)
    spot = e.start_bybit_stream("spot", syms)
    await asyncio.sleep(seconds)
    res = {"linear": lin.stats.snapshot(), "spot": spot.stats.snapshot(),
           "ws_quotes": len(e.ws_quotes), "liquidations_seen": sum(len(v) for v in e.liquidations.values())}
    q = e.ws_quotes.get(("bybit", "linear", "BTCUSDT"))
    if q:
        res["btc_linear_ws"] = {"last": q.last, "funding_rate": q.funding_rate, "open_interest": q.open_interest,
                                "age_sec": round(q.age_sec(), 2)}
    await lin.stop()
    await spot.stop()
    return res


async def history_check(e: MarketDataEngine, names: list[str]) -> dict:
    out = {}
    with tempfile.TemporaryDirectory() as d:
        st = HistoryStore(os.path.join(d, "md.db"))
        start = now_ms() - 30 * 86_400_000
        for name in names:
            if not source_policy.allowed(name, "store", "spot"):
                out[name] = {"skipped_by_policy": source_policy.decision(name, "store", "spot")[1]}
                continue
            for tf in ("1h", "5m"):
                t0 = time.perf_counter()
                try:
                    r = await sync(st, e.adapter(name), "spot", "BTCUSDT", tf, start, bus=e.bus)
                    r2 = await sync(st, e.adapter(name), "spot", "BTCUSDT", tf, start)
                    out[f"{name}:{tf}"] = {"sec": round(time.perf_counter() - t0, 2), "new": r["new"],
                                           "quality": r["quality_status"], "empty_ranges": r["empty"],
                                           "incremental_new": r2["new"], "incremental_ranges": r2["requests_ranges"]}
                except MarketDataError as exc:
                    out[f"{name}:{tf}"] = {"error": f"{exc.code}: {exc}"}
        t0 = time.perf_counter()
        rows = st.query("binance", "spot", "BTCUSDT", "5m", as_of_ms=now_ms())
        out["query_5m_30d_ms"] = round((time.perf_counter() - t0) * 1000, 1)
        out["query_rows"] = len(rows)
        rep = st.storage_report()
        total = sum(s["candles"] for s in rep["series"])
        out["storage"] = {"size_mb": rep["size_mb"], "candles": total,
                          "bytes_per_candle": round(rep["size_mb"] * 1e6 / total, 1) if total else None}
    return out


async def main_async(sources: list[str], ws_seconds: float) -> dict:
    bus = EventBus(aggregate_sec=5)
    from market_data.engine import ADAPTERS
    out: dict = {"checked_at": now_ms(), "sources": {}, "policy": source_policy.report()}
    denied = {n: source_policy.decision(n, "diagnostic")[1] for n in sources
              if not source_policy.allowed(n, "diagnostic")}
    sources = [n for n in sources if n not in denied]
    out["skipped_by_policy"] = denied
    e = MarketDataEngine({n: ADAPTERS[n]() for n in sources}, bus=bus)
    for n in sources:
        await check_source(e, n, out["sources"])
    for mk in ("spot", "linear"):
        if any(source_policy.allowed(n, "display", mk) for n in sources):
            out[f"cross_check_{mk}"] = await e.cross_check("BTCUSDT", mk, max_pct=0.5)
        else:
            out[f"cross_check_{mk}"] = "не выполнено: показ/сравнение не разрешены Source Policy"
    reachable = [n for n in sources if not out["sources"].get(f"{n}:spot", {}).get("restricted")]
    if "bybit" in reachable and ws_seconds > 0 and source_policy.allowed("bybit", "diagnostic", "linear"):
        out["ws_bybit"] = await ws_check(e, ws_seconds)
    out["history"] = await history_check(e, reachable)
    bus.flush()
    out["events"] = {"total": len(bus.recent(2000)), "by_type": {}}
    for ev in bus.recent(2000):
        out["events"]["by_type"][ev["type"]] = out["events"]["by_type"].get(ev["type"], 0) + 1
    out["status"] = {k: {"state": v["state"], "transports": {t: {kk: vv for kk, vv in s.items()
                                                                if kk in ("requests", "errors", "latency_p50_ms",
                                                                          "latency_p95_ms", "restricted_hosts",
                                                                          "cache_hits", "dedup_hits")}
                                                            for t, s in v["transports"].items()}}
                     for k, v in e.status()["sources"].items()}
    await e.aclose()
    return out


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:  # noqa: BLE001
        pass
    ap = argparse.ArgumentParser()
    ap.add_argument("--sources", default="binance,coinbase,kraken")
    ap.add_argument("--ws-seconds", type=float, default=30)
    a = ap.parse_args()
    with source_policy.purpose("diagnostic"):
        r = asyncio.run(main_async([s.strip() for s in a.sources.split(",") if s.strip()], a.ws_seconds))
    print(json.dumps(r, ensure_ascii=False, indent=1, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
