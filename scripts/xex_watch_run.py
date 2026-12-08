"""Разовое наблюдение межбиржевого арбитража Gemini ↔ Binance.US (личный режим, изолированно).

    python scripts/xex_watch_run.py --polls 30 --interval 10 --out DIR [--owner ID]

Без --owner — изолированный идентификатор 9002 только для этого процесса. Цены и стаканы не сохраняются —
только расхождения в б.п., доли и длительности окон.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--polls", type=int, default=30)
    ap.add_argument("--interval", type=float, default=10.0)
    ap.add_argument("--max-base", type=float, default=None, help="предел размера в базовом активе")
    ap.add_argument("--owner", type=int, default=None)
    ap.add_argument("--out", required=True)
    a = ap.parse_args()
    if a.owner is None:
        os.environ.setdefault("OWNER_TELEGRAM_IDS", "9002")
    owner = a.owner or int(os.environ["OWNER_TELEGRAM_IDS"].split(",")[0])

    from economics.arbitrage import LegCosts
    from economics.tri_watch import to_book
    from economics.xex_watch import GEMINI_TAKER, watch
    from market_data import source_policy
    from market_data.adapters import binance_us
    from market_data.adapters.binance_us import BinanceUSAdapter
    from market_data.adapters.gemini import GeminiAdapter
    from market_data.private import PrivateMarketData

    syms = ("BTCUSD", "ETHUSD")
    costs = {s: {"gemini": LegCosts(taker_fee=GEMINI_TAKER), "binance_us": binance_us.leg_costs(s)} for s in syms}
    loop = asyncio.new_event_loop()
    gem = PrivateMarketData({"gemini": GeminiAdapter()})
    bus = BinanceUSAdapter()

    def fetch():
        async def go():
            out = {}
            with source_policy.owner_scope(owner):
                for s in syms:
                    g = await gem.orderbook(owner, s, 50)
                    out[s] = {"gemini": to_book("gemini", s, s[:-3], "USD", g.bids, g.asks, int(time.time() * 1000)),
                              "binance_us": await bus.arb_book(s)}
            return out
        return loop.run_until_complete(go())

    try:
        rep = watch(fetch, costs, polls=a.polls, interval_s=a.interval, max_base=a.max_base)
    finally:
        loop.run_until_complete(gem.aclose())
        if hasattr(getattr(bus, "t", None), "aclose"):
            loop.run_until_complete(bus.t.aclose())
        loop.close()
    rep["finished_utc"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    (out / "xex_watch.json").write_text(json.dumps(rep, ensure_ascii=False, indent=1), encoding="utf-8")
    print(json.dumps({k: rep[k] for k in ("polls", "poll_errors", "directions")}, ensure_ascii=False, indent=1))
    w = rep["windows"]
    print(json.dumps({k: w[k] for k in ("observations", "windows", "executable", "duration_ms", "max_net_bps", "label")},
                     ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
