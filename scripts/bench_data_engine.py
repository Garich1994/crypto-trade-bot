#!/usr/bin/env python3
"""Бенчмарк Market Data Engine (read-only, публичные данные, без ключей, БД прода не трогает).

  python scripts/bench_data_engine.py [--cap 120] [--json]

Меряет: полный проход сканера (scan_all), число HTTP-запросов к бирже, промахи/попадания кэша,
задержки, CPU-время и пик RSS процесса. Один и тот же скрипт запускается на коде «до» и «после»
(счётчик запросов ставится обёрткой на aiohttp, поэтому не зависит от версии клиента).
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("CRYPTOPILOT_NO_DOTENV", "1")
os.environ.setdefault("BOT_TOKEN", "123456:bench")

import aiohttp  # noqa: E402

COUNT = {"http": 0, "sessions": 0, "status": {}}
LAT: list[float] = []

_orig_req = aiohttp.ClientSession._request
_orig_init = aiohttp.ClientSession.__init__


async def _counting_request(self, method, url, *a, **kw):
    COUNT["http"] += 1
    t0 = time.perf_counter()
    resp = await _orig_req(self, method, url, *a, **kw)
    LAT.append((time.perf_counter() - t0) * 1000)
    COUNT["status"][resp.status] = COUNT["status"].get(resp.status, 0) + 1
    return resp


def _counting_init(self, *a, **kw):
    COUNT["sessions"] += 1
    _orig_init(self, *a, **kw)


aiohttp.ClientSession._request = _counting_request
aiohttp.ClientSession.__init__ = _counting_init


def _rss_mb() -> float | None:
    try:
        import psutil  # type: ignore
        return psutil.Process().memory_info().rss / 1e6
    except Exception:  # noqa: BLE001
        pass
    try:
        import resource
        return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024
    except Exception:  # noqa: BLE001
        pass
    try:  # Windows: пиковый рабочий набор процесса
        import ctypes
        from ctypes import wintypes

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
        k32.K32GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.POINTER(PMC), wintypes.DWORD]
        if not k32.K32GetProcessMemoryInfo(k32.GetCurrentProcess(), ctypes.byref(c), c.cb):
            return None
        return c.PeakWorkingSetSize / 1e6
    except Exception:  # noqa: BLE001
        return None


async def main_async(cap: int) -> dict:
    from agents.scanner_agent import scanner
    from agents.data_agent import get_klines
    out: dict = {}
    cpu0, t0 = time.process_time(), time.perf_counter()
    res = await scanner.scan_all(timeframe="1h", cap=cap)
    out["scan_all"] = {"pairs_found": len(res), "cap": cap, "wall_s": round(time.perf_counter() - t0, 2),
                       "cpu_s": round(time.process_time() - cpu0, 2), "http": COUNT["http"],
                       "sessions": COUNT["sessions"], "status": dict(COUNT["status"])}
    # Повторный проход: сколько запросов уходит, если кэш тёплый
    h0 = COUNT["http"]
    t1 = time.perf_counter()
    await scanner.scan_all(timeframe="1h", cap=cap)
    out["scan_all_warm"] = {"wall_s": round(time.perf_counter() - t1, 2), "http": COUNT["http"] - h0}
    # Дедупликация: 20 одновременных одинаковых запросов свечей (чарт + ТА + сканер + ...)
    h0 = COUNT["http"]
    await asyncio.gather(*(get_klines("ETHUSDT", "4h", limit=211) for _ in range(20)))
    out["burst_20_same_klines"] = {"http": COUNT["http"] - h0}
    lat = sorted(LAT)
    if lat:
        out["latency_ms"] = {"p50": round(lat[len(lat) // 2]), "p95": round(lat[int(len(lat) * 0.95) - 1]),
                             "max": round(lat[-1]), "n": len(lat)}
    out["rss_mb"] = round(_rss_mb() or 0, 1)
    return out


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:  # noqa: BLE001
        pass
    ap = argparse.ArgumentParser()
    ap.add_argument("--cap", type=int, default=120)
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args()
    r = asyncio.run(main_async(a.cap))
    print(json.dumps(r, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
