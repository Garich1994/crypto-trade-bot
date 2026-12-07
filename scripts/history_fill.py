#!/usr/bin/env python3
"""Первичное наполнение хранилища истории (Phase 04.1 §3) — только разрешённые Source Policy источники.

  python scripts/history_fill.py [--db data/market_data.db] [--max-mb 1600] [--plan] [--rate 10]

Что делает:
- проверяет Source Policy (collect + store + research) ДО сети; источник — Binance spot через публичное зеркало
  data-api.binance.vision (основной api.binance.com и фьючерсы не используются);
- загружает ЗАКРЫТЫЕ свечи по фиксированному плану (символы × таймфреймы × период — не «всё подряд»);
- контролирует диск (жёсткий лимит --max-mb), запросы (свой бюджет ниже лимита биржи), время, память процесса;
- после загрузки пишет манифест набора данных: версия, контрольные суммы каждой серии (sha256 по строкам),
  происхождение (источник, хост, версия адаптера, решение политики, лицензия и атрибуция), покрытие режимов
  рынка по BTC (рост / падение / боковик / высокая волатильность — по кварталам, формальные пороги).

Повторный запуск догружает только пропуски (инкрементально); уже записанные свечи не перезаписываются.
Ограничение (честно): список символов — пары, торгующиеся СЕЙЧАС (ошибка выжившего); делистинг не учтён.
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import math
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("CRYPTOPILOT_NO_DOTENV", "1")

from market_data import source_policy  # noqa: E402
from market_data.adapters.binance import BinanceAdapter  # noqa: E402
from market_data.errors import MarketDataError  # noqa: E402
from market_data.history import HistoryStore, sync  # noqa: E402
from market_data.models import now_ms, tf_ms  # noqa: E402
from market_data.transport import SourceTransport  # noqa: E402

DATASET_VERSION = "hist-binance-spot-v1"
START_MS = 1546300800000          # 2019-01-01 00:00 UTC
#: 30 ликвидных USDT-пар с длинной историей (символы, торгующиеся на дату плана; см. ограничение в docstring).
SYMBOLS = ["BTCUSDT", "ETHUSDT", "BNBUSDT", "XRPUSDT", "ADAUSDT", "SOLUSDT", "DOGEUSDT", "LTCUSDT", "LINKUSDT",
           "DOTUSDT", "TRXUSDT", "XLMUSDT", "ETCUSDT", "BCHUSDT", "ATOMUSDT", "AVAXUSDT", "UNIUSDT", "FILUSDT",
           "NEARUSDT", "VETUSDT", "EOSUSDT", "ALGOUSDT", "XTZUSDT", "AAVEUSDT", "THETAUSDT", "NEOUSDT", "ZECUSDT",
           "DASHUSDT", "ICXUSDT", "ONTUSDT"]
PLAN = [(tf, SYMBOLS) for tf in ("1d", "4h", "1h")] + [("15m", ["BTCUSDT", "ETHUSDT", "SOLUSDT"])]
BYTES_PER_CANDLE = 135            # замер Phase 03 (WITHOUT ROWID + индекс PK)


def peak_rss_mb() -> float | None:
    """Пиковая резидентная память процесса (ОС, без накладных расходов tracemalloc): Linux — ru_maxrss,
    Windows — PeakWorkingSetSize. Не удалось — None (честно, без оценки)."""
    try:
        import resource  # noqa: PLC0415 — нет на Windows
        return round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024, 1)
    except ImportError:
        pass
    try:
        import ctypes  # noqa: PLC0415
        from ctypes import wintypes  # noqa: PLC0415

        class PMC(ctypes.Structure):
            _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD),
                        ("PeakWorkingSetSize", ctypes.c_size_t), ("WorkingSetSize", ctypes.c_size_t),
                        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t), ("QuotaPagedPoolUsage", ctypes.c_size_t),
                        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t), ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                        ("PagefileUsage", ctypes.c_size_t), ("PeakPagefileUsage", ctypes.c_size_t)]
        c = PMC()
        c.cb = ctypes.sizeof(PMC)
        k32 = ctypes.WinDLL("kernel32")
        k32.GetCurrentProcess.restype = wintypes.HANDLE
        psapi = ctypes.WinDLL("psapi")
        psapi.GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.POINTER(PMC), wintypes.DWORD]
        if psapi.GetProcessMemoryInfo(k32.GetCurrentProcess(), ctypes.byref(c), c.cb):
            return round(c.PeakWorkingSetSize / 2**20, 1)
    except Exception:  # noqa: BLE001
        pass
    return None


def estimate() -> dict:
    end = now_ms()
    rows = sum(len(syms) * (end - START_MS) // tf_ms(tf) for tf, syms in PLAN)
    return {"series": sum(len(s) for _, s in PLAN), "candles_upper_bound": rows,
            "mb_upper_bound": round(rows * BYTES_PER_CANDLE / 1e6), "requests_upper_bound": rows // 1000 + 1}


def series_digest(store: HistoryStore, sym: str, tf: str) -> dict:
    rows = store.query("binance", "spot", sym, tf, as_of_ms=now_ms())
    h = hashlib.sha256()
    for c in rows:
        h.update(f"{c.open_time},{c.open!r},{c.high!r},{c.low!r},{c.close!r},{c.volume!r}\n".encode())
    return {"symbol": sym, "tf": tf, "rows": len(rows), "first": rows[0].open_time if rows else None,
            "last": rows[-1].open_time if rows else None, "sha256": h.hexdigest()}


def regimes(store: HistoryStore) -> list[dict]:
    """Формальная разметка режимов по BTC 1d, по кварталам: доходность и годовая волатильность.
    Пороги фиксированы ДО просмотра результатов: рост > +15 %, падение < −15 %, иначе боковик;
    высокая волатильность — годовая волатильность дневных доходностей > 80 %."""
    rows = store.query("binance", "spot", "BTCUSDT", "1d", as_of_ms=now_ms())
    out, cur, bucket = [], None, []

    def close(b, key):
        if len(b) < 20:
            return
        ret = b[-1].close / b[0].open - 1
        lr = [math.log(b[i].close / b[i - 1].close) for i in range(1, len(b))]
        mu = sum(lr) / len(lr)
        vol = math.sqrt(sum((x - mu) ** 2 for x in lr) / (len(lr) - 1)) * math.sqrt(365)
        trend = "рост" if ret > 0.15 else "падение" if ret < -0.15 else "боковик"
        out.append({"quarter": key, "days": len(b), "return_pct": round(ret * 100, 1), "ann_vol_pct": round(vol * 100),
                    "regime": trend, "high_volatility": vol > 0.8})
    for c in rows:
        t = time.gmtime(c.open_time / 1000)
        key = f"{t.tm_year}Q{(t.tm_mon - 1) // 3 + 1}"
        if key != cur and bucket:
            close(bucket, cur)
            bucket = []
        cur = key
        bucket.append(c)
    close(bucket, cur)
    return out


async def main_async(a) -> dict:
    for pu in ("collect", "store", "research"):
        source_policy.check("binance", pu, "spot")        # до сети
    store = HistoryStore(a.db, max_mb=a.max_mb)
    t = SourceTransport("binance.spot", ("https://data-api.binance.vision",), capacity=max(2, a.rate), rate=a.rate)
    ad = BinanceAdapter(spot=t)
    t0, cpu0 = time.time(), time.process_time()
    log = []
    for tf, syms in PLAN:
        for sym in syms:
            if store.size_mb() >= a.max_mb * 0.97:
                log.append({"symbol": sym, "tf": tf, "status": "stopped_disk_limit"})
                continue
            s0 = time.time()
            try:
                r = await sync(store, ad, "spot", sym, tf, START_MS)
                log.append({"symbol": sym, "tf": tf, "status": "ok", "new": r.get("new"),
                            "rejected": r.get("rejected"), "conflicts": r.get("conflicts"),
                            "empty_ranges": r.get("empty"), "quality": r.get("quality_status"),
                            "sec": round(time.time() - s0, 1)})
            except MarketDataError as exc:
                log.append({"symbol": sym, "tf": tf, "status": "error", "error": f"{exc.code}: {exc}"[:200]})
            print(json.dumps(log[-1], ensure_ascii=False), flush=True)
    st = t.stats
    usage = {"wall_sec": round(time.time() - t0), "cpu_sec": round(time.process_time() - cpu0),
             "peak_rss_mb": peak_rss_mb(), "requests": getattr(st, "requests", None),
             "errors": dict(getattr(st, "errors", {}) or {}), "rate_budget_per_sec": a.rate,
             "size_mb": round(store.size_mb(), 1), "max_mb": a.max_mb}
    await t.aclose()
    series = [series_digest(store, s, tf) for tf, syms in PLAN for s in syms]
    whole = hashlib.sha256("".join(x["sha256"] for x in series).encode()).hexdigest()
    pol = source_policy.get("binance")
    manifest = {
        "dataset_version": DATASET_VERSION, "created_at": now_ms(), "dataset_sha256": whole,
        "provenance": {"source": "binance", "market": "spot", "host": "https://data-api.binance.vision",
                       "adapter_version": ad.version, "endpoint": "/api/v3/klines", "closed_candles_only": True,
                       "policy": {"status": pol.status, "permissions": sorted(pol.permissions),
                                  "reviewed": pol.reviewed},
                       "license": "Binance Vision Dataset Terms — CC BY-NC-SA 4.0, некоммерческое использование",
                       "attribution": "Market data: Binance Vision (CC BY-NC-SA 4.0)"},
        "plan": {"start_ms": START_MS, "timeframes": {tf: syms for tf, syms in PLAN}},
        "limitations": ["символы — торгующиеся на дату плана (ошибка выжившего)",
                        "пропуски биржи не заполняются; пустые интервалы фиксируются в empty_ranges"],
        "usage": usage, "series": series, "regimes_btc": regimes(store), "log": log,
    }
    return manifest


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:  # noqa: BLE001
        pass
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=os.path.join("data", "market_data.db"))
    ap.add_argument("--max-mb", type=float, default=1600)
    ap.add_argument("--rate", type=float, default=10.0, help="запросов в секунду (лимит Binance ~50 веса/с)")
    ap.add_argument("--plan", action="store_true", help="только оценка объёма, без сети")
    ap.add_argument("--manifest", default=None)
    a = ap.parse_args()
    est = estimate()
    print(json.dumps({"estimate": est}, ensure_ascii=False))
    if est["mb_upper_bound"] > a.max_mb:
        print("план превышает лимит диска — уменьшите план", file=sys.stderr)
        return 2
    if a.plan:
        return 0
    m = asyncio.run(main_async(a))
    path = a.manifest or (os.path.splitext(a.db)[0] + f".{DATASET_VERSION}.manifest.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(m, f, ensure_ascii=False, indent=1)
    print(json.dumps({"manifest": path, "usage": m["usage"], "dataset_sha256": m["dataset_sha256"]},
                     ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
