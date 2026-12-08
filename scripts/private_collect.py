"""Сбор истории для личного режима владельца в отдельное хранилище (data/private_market.db).

    python scripts/private_collect.py --owner <OWNER_TELEGRAM_ID> [--once]

Один проход догружает недостающие закрытые свечи (идемпотентно, без дублей): Gemini BTC/ETH/SOL-USD (1m, 1h, 1d)
и собственные свечи пула Uniswap v3 WETH/USDC и WBTC/USDC (1m). Без --once повторяет проход каждые 10 минут.
Запускать можно на машине владельца или (после решения владельца) на сервере — отдельно от production-бота.
Хранилище личное: путь PRIVATE_MDE_DB_PATH (по умолчанию data/private_market.db), запись только в личном режиме.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

PLAN = (("gemini", "spot", "BTCUSD", "1m", 1), ("gemini", "spot", "ETHUSD", "1m", 1), ("gemini", "spot", "SOLUSD", "1m", 1),
        ("gemini", "spot", "BTCUSD", "1h", 60), ("gemini", "spot", "ETHUSD", "1h", 60), ("gemini", "spot", "SOLUSD", "1h", 60),
        ("gemini", "spot", "BTCUSD", "1d", 365), ("gemini", "spot", "ETHUSD", "1d", 365), ("gemini", "spot", "SOLUSD", "1d", 365),
        ("uniswap_v3", "dex", "ETHUSDC", "1m", 1), ("uniswap_v3", "dex", "BTCUSDC", "1m", 1))


async def one_pass(owner: int, path: str) -> list[dict]:
    from core import roles
    from market_data.history import HistoryStore
    from market_data.private import PrivateMarketData
    if owner not in roles.owner_ids():                      # до создания хранилища и любых запросов
        return [{"error": "личный режим доступен только владельцу (OWNER_TELEGRAM_IDS)"}]
    store = HistoryStore(path, store_purpose="private_store")
    svc = PrivateMarketData()
    now = int(time.time() * 1000)
    out = []
    try:
        for src, mk, sym, tf, days in PLAN:
            try:
                r = await svc.collect(owner, store, src, mk, sym, tf, now - days * 86400_000)
                out.append({"series": f"{src}:{sym}:{tf}", **{k: r[k] for k in ("new", "empty", "rejected", "quality_status")}})
            except Exception as e:  # noqa: BLE001
                out.append({"series": f"{src}:{sym}:{tf}", "error": f"{type(e).__name__}: {e}"[:200]})
    finally:
        await svc.aclose()
    out.append({"store_mb": round(store.size_mb(), 2)})
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--owner", type=int, required=True, help="Telegram id владельца (должен быть в OWNER_TELEGRAM_IDS)")
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--every-min", type=float, default=10)
    a = ap.parse_args()
    path = os.environ.get("PRIVATE_MDE_DB_PATH") or os.path.join(os.path.dirname(os.path.dirname(
        os.path.abspath(__file__))), "data", "private_market.db")
    while True:
        print(json.dumps({"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                          "result": asyncio.run(one_pass(a.owner, path))}, ensure_ascii=True), flush=True)
        if a.once:
            return 0
        time.sleep(a.every_min * 60)


if __name__ == "__main__":
    raise SystemExit(main())
