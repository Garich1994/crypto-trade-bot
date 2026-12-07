"""On-chain Analyst (Ethereum / Uniswap v3): цена пула, swap-события, собственные DEX-свечи, концентрация.

Права: публичный RPC PublicNode — данные блокчейна можно использовать «в своих приложениях и сервисах»,
перепродажа доступа или данных запрещена (publicnode.com/terms, 2026-12-07). Это разрешает внутреннее исследование;
показ пользователям — отдельное решение. Поэтому `RIGHTS` = collect/research/diagnostic, без display/reference.

Принципы:
- цена пула DEX — НЕ котировка централизованной биржи и не эталон Paper Trading / Safety Engine;
- валюта котировки пула — токен (USDC ≠ USD ≠ USDT);
- свечи строятся только из фактических swap-событий; свеча закрыта, когда её интервал закончился к `as_of`
  и блоки за интервал полностью получены (`complete_to_ms`);
- модуль не подписывает транзакций и не содержит ключей. Будущая симуляция исполнения на DEX — только расчёт.
"""
from __future__ import annotations

import hashlib
import json
import urllib.request
from dataclasses import dataclass

RIGHTS = {"publicnode": ("collect", "research", "diagnostic")}
RPC = {"publicnode": "https://ethereum-rpc.publicnode.com"}
#: keccak256("Swap(address,address,int256,int256,uint160,uint128,int24)") — событие Swap пула Uniswap v3
SWAP_TOPIC = "0xc42079f94a6350d7e6235f29174924f928cc2ac818eb64fed8004e115fbcca67"
SLOT0 = "0x3850c7bd"
Q96 = 2 ** 96


class OnchainError(Exception):
    pass


@dataclass(frozen=True)
class Pool:
    address: str
    token0: str
    token1: str
    dec0: int
    dec1: int
    fee_bps: float

    @property
    def pool_id(self) -> str:
        return f"uniswap_v3:{self.address.lower()}"


USDC_WETH_005 = Pool("0x88e6A0c2dDD26FEEb64F039a2c41296FcB3f5640", "USDC", "WETH", 6, 18, 5.0)


def _int(word: str, signed: bool = False) -> int:
    v = int(word, 16)
    if signed and v >= 2 ** 255:
        v -= 2 ** 256
    return v


def price_token1_in_token0(sqrt_price_x96: int, pool: Pool) -> float:
    """Цена 1 token1 в единицах token0 (для USDC/WETH: USDC за 1 WETH)."""
    raw = (sqrt_price_x96 / Q96) ** 2                      # token1 (мин. ед.) за 1 мин. ед. token0
    if raw <= 0:
        raise OnchainError("нулевая цена пула")
    return 1.0 / (raw * 10 ** (pool.dec0 - pool.dec1))


def decode_swap(log: dict, pool: Pool) -> dict:
    """Лог Swap → сделка. amount0/amount1 — изменение баланса ПУЛА (знак: + в пул, − из пула)."""
    if (log.get("topics") or [None])[0] != SWAP_TOPIC:
        raise OnchainError("не событие Swap Uniswap v3")
    if (log.get("address") or "").lower() != pool.address.lower():
        raise OnchainError("событие другого пула")
    data = log["data"][2:]
    if len(data) != 5 * 64:
        raise OnchainError("неожиданная длина данных Swap")
    w = [data[i * 64:(i + 1) * 64] for i in range(5)]
    a0, a1 = _int(w[0], True), _int(w[1], True)
    sp = _int(w[2])
    return {"block": int(log["blockNumber"], 16) if isinstance(log["blockNumber"], str) else int(log["blockNumber"]),
            "log_index": int(log.get("logIndex", "0x0"), 16) if isinstance(log.get("logIndex"), str)
            else int(log.get("logIndex", 0)),
            "tx": log.get("transactionHash"), "amount0": a0 / 10 ** pool.dec0, "amount1": a1 / 10 ** pool.dec1,
            "price": price_token1_in_token0(sp, pool), "liquidity": _int(w[3]), "tick": _int(w[4], True),
            "quote": pool.token0}


def dex_candles(swaps: list[dict], block_ts_ms: dict, *, tf_ms: int, as_of_ms: int, complete_to_ms: int,
                pool: Pool) -> dict:
    """Собственные OHLCV-свечи пула из swap-событий. Закрытой считается свеча, чей интервал закончился и до
    as_of, и до момента, по который блоки получены полностью (complete_to_ms)."""
    cutoff = min(int(as_of_ms), int(complete_to_ms))
    rows = []
    for s in swaps:
        ts = block_ts_ms.get(s["block"])
        if ts is None:
            raise OnchainError(f"нет времени блока {s['block']}")
        if ts <= cutoff:
            rows.append((ts, s["block"], s["log_index"], s["price"], abs(s["amount0"])))
    rows.sort()
    bars: dict[int, list] = {}
    for ts, _b, _li, p, vol0 in rows:
        k = ts - ts % tf_ms
        b = bars.get(k)
        if b is None:
            bars[k] = [k, p, p, p, p, vol0, 1]
        else:
            b[2], b[3], b[4] = max(b[2], p), min(b[3], p), p
            b[5] += vol0
            b[6] += 1
    closed = [b for k, b in sorted(bars.items()) if k + tf_ms <= cutoff]
    open_ = [b for k, b in sorted(bars.items()) if k + tf_ms > cutoff]
    return {"pool_id": pool.pool_id, "quote": pool.token0, "base": pool.token1, "tf_ms": tf_ms,
            "as_of_ms": int(as_of_ms), "complete_to_ms": int(complete_to_ms),
            "candles": [{"open_time": b[0], "open": b[1], "high": b[2], "low": b[3], "close": b[4],
                         "quote_volume": b[5], "swaps": b[6]} for b in closed],
            "incomplete_bars": len(open_), "empty_intervals": "интервалы без swap-событий свечей не имеют",
            "label": "dex", "note": "цена DEX-пула, не котировка биржи"}


def swap_concentration(swaps: list[dict]) -> dict:
    """Концентрация объёма по транзакциям (HHI) и доля крупнейшей — признак «крупного участника»."""
    by_tx: dict[str, float] = {}
    for s in swaps:
        by_tx[s.get("tx") or f"{s['block']}:{s['log_index']}"] = by_tx.get(
            s.get("tx") or f"{s['block']}:{s['log_index']}", 0.0) + abs(s["amount0"])
    tot = sum(by_tx.values())
    if tot <= 0:
        return {"status": "no_data"}
    shares = sorted((v / tot for v in by_tx.values()), reverse=True)
    return {"status": "ok", "transactions": len(by_tx), "hhi": sum(x * x for x in shares), "top_share": shares[0]}


def simulate_swap_cost(amount_in_token0: float, *, pool: Pool, price: float, liquidity_usd: float | None) -> dict:
    """Оценка ТОЛЬКО комиссии пула и грубая оценка влияния на цену; без исполнения. Без данных ликвидности —
    влияние на цену не оценивается (не выдумывается)."""
    fee = amount_in_token0 * pool.fee_bps / 1e4
    impact = None if not liquidity_usd else min(1.0, amount_in_token0 / liquidity_usd)
    return {"fee_token0": fee, "price_impact_estimate": impact, "price": price, "executes": False,
            "note": "расчёт, не сделка; DEX-цена ≠ котировка биржи"}


def _rpc(source: str, method: str, params: list, *, purpose: str, timeout: float = 15.0) -> dict:
    if purpose not in RIGHTS.get(source, ()):
        raise OnchainError(f"{source}: «{purpose}» не разрешено условиями провайдера")
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
    req = urllib.request.Request(RPC[source], data=body, headers={"Content-Type": "application/json",
                                                                  "User-Agent": "research"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


def fetch_slot0(pool: Pool = USDC_WETH_005, *, source: str = "publicnode", purpose: str = "diagnostic") -> dict:
    """Один снимок цены пула (2 запроса). Ничего не сохраняет."""
    block = int(_rpc(source, "eth_blockNumber", [], purpose=purpose)["result"], 16)
    out = _rpc(source, "eth_call", [{"to": pool.address, "data": SLOT0}, hex(block)], purpose=purpose)
    if "result" not in out:
        raise OnchainError(str(out.get("error")))
    sp = int(out["result"][2:66], 16)
    return {"block": block, "pool_id": pool.pool_id, "price": price_token1_in_token0(sp, pool), "quote": pool.token0,
            "provenance": {"source": source, "method": "eth_call slot0",
                           "hash": hashlib.sha256(out["result"].encode()).hexdigest()[:16]}}
