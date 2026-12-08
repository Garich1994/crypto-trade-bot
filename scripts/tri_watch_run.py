"""Разовое наблюдение треугольного арбитража внутри Gemini на реальных стаканах (личный режим, изолированно).

    python scripts/tri_watch_run.py --polls 30 --interval 10 --out DIR [--owner ID]

Без --owner используется изолированный идентификатор 9002 только для этого процесса (как в других
исследовательских скриптах). Цены в отчёт не выводятся — только расхождения в б.п., доли и длительности.
Ничего не отправляется на биржу.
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
    ap.add_argument("--fee", type=float, default=0.012)
    ap.add_argument("--quote", type=float, default=100.0, help="размер цикла в USD")
    ap.add_argument("--owner", type=int, default=None)
    ap.add_argument("--out", required=True)
    a = ap.parse_args()
    if a.owner is None:
        os.environ.setdefault("OWNER_TELEGRAM_IDS", "9002")
    owner = a.owner or int(os.environ["OWNER_TELEGRAM_IDS"].split(",")[0])

    from economics.tri_watch import PAIRS, symbols_needed, to_book, watch
    from market_data.adapters.gemini import GeminiAdapter
    from market_data.private import PrivateMarketData

    syms = symbols_needed(PAIRS)
    loop = asyncio.new_event_loop()
    svc = PrivateMarketData({"gemini": GeminiAdapter()})

    def split(sym):
        for q in ("USD", "BTC", "ETH"):
            if sym.endswith(q) and len(sym) > len(q):
                return sym[:-len(q)], q
        raise ValueError(sym)

    def fetch():
        async def go():
            out = {}
            for s in syms:
                ob = await svc.orderbook(owner, s, 50)
                b, q = split(s)
                out[s] = to_book("gemini", s, b, q, ob.bids, ob.asks, int(time.time() * 1000))
            return out
        return loop.run_until_complete(go())

    try:
        rep = watch(fetch, polls=a.polls, interval_s=a.interval, fee=a.fee, start_quote=a.quote)
    finally:
        loop.run_until_complete(svc.aclose())
        loop.close()
    rep["symbols"] = syms
    rep["finished_utc"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    (out / "tri_watch.json").write_text(json.dumps(rep, ensure_ascii=False, indent=1), encoding="utf-8")
    print(json.dumps({k: rep[k] for k in ("polls", "poll_errors", "cycles")}, ensure_ascii=False, indent=1))
    print(json.dumps({k: rep["windows"][k] for k in ("observations", "windows", "label")}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
