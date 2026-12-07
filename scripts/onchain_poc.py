#!/usr/bin/env python3
"""Proof of concept (Phase 05.1 §5): цена пула Uniswap v3 прямо из блокчейна Ethereum. Только диагностика.

Один вызов `eth_call` → `slot0()` пула USDC/WETH 0,05 % через публичный RPC PublicNode (Allnodes). Ключи не нужны.
Условия PublicNode (publicnode.com/terms, прочитано 2026-12-07): возвращённые данные блокчейна можно использовать
«в своих приложениях и сервисах»; перепродавать доступ или данные как отдельный продукт нельзя; лимиты не
опубликованы. Это НЕ лицензия на показ пользователям, а цена DEX — НЕ котировка централизованной биржи и не эталон
Paper Trading. Результат печатается и нигде не сохраняется.

  python scripts/onchain_poc.py
"""
from __future__ import annotations

import json
import sys
import time
import urllib.request

RPC = "https://ethereum-rpc.publicnode.com"
POOL = "0x88e6A0c2dDD26FEEb64F039a2c41296FcB3f5640"     # Uniswap v3 USDC/WETH 0,05 % (token0=USDC 6, token1=WETH 18)
SLOT0 = "0x3850c7bd"                                      # keccak("slot0()")[:4]


def rpc(method: str, params: list) -> dict:
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
    req = urllib.request.Request(RPC, data=body, headers={"Content-Type": "application/json",
                                                           "User-Agent": "research-poc"})
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.loads(r.read())


def main() -> int:
    t0 = time.time()
    block = int(rpc("eth_blockNumber", [])["result"], 16)
    out = rpc("eth_call", [{"to": POOL, "data": SLOT0}, hex(block)])
    if "result" not in out:
        print(json.dumps({"ok": False, "error": out.get("error")}, ensure_ascii=False))
        return 1
    sqrt_p = int(out["result"][2:66], 16)
    raw = (sqrt_p / 2 ** 96) ** 2                 # WETH (wei) за 1 единицу USDC (1e-6)
    usdc_per_eth = 1 / (raw * 10 ** (6 - 18))
    print(json.dumps({"ok": True, "block": block, "pool": POOL, "usdc_per_weth": round(usdc_per_eth, 2),
                      "requests": 2, "seconds": round(time.time() - t0, 2),
                      "note": "цена пула DEX (USDC, не USD и не USDT); не котировка биржи и не эталон"},
                     ensure_ascii=False))
    return 0


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    sys.exit(main())
