"""JSON-RPC узла EVM-блокчейна (Ethereum, Arbitrum) через общий транспорт MDE: Source Policy, лимиты, повторы.

Только чтение публичного состояния (eth_call, eth_getLogs, eth_blockNumber, eth_getBlockByNumber); никаких ключей,
подписей и транзакций. Один транспорт — один блокчейн (у разных сетей разные хосты: переключение между ними
недопустимо). Хосты и права — в Source Policy источника (chainlink, uniswap_v3).
"""
from __future__ import annotations

from market_data.errors import BadRequest, MarketDataError, RateLimited, SourceUnavailable
from market_data.transport import SourceTransport

#: Публичные RPC PublicNode (условия: https://www.publicnode.com/terms).
CHAINS = {"ethereum": "https://ethereum-rpc.publicnode.com",
          "arbitrum": "https://arbitrum-one-rpc.publicnode.com"}


class HistoryTooDeep(BadRequest):
    """Узел отвечает только по недавним блокам; глубже — архивный доступ (ключ провайдера)."""
    code = "HISTORY_TOO_DEEP"


def _rpc_error(err) -> MarketDataError:
    msg = str((err or {}).get("message") if isinstance(err, dict) else err)[:160]
    low = msg.lower()
    if "archive" in low or "missing trie node" in low or "pruned" in low:
        return HistoryTooDeep(f"rpc: блоки глубже окна публичного узла ({msg})")
    if any(k in low for k in ("rate limit", "too many requests", "request limit", "capacity exceeded")):
        return RateLimited(f"rpc: лимит запросов ({msg})", 10.0)
    if "range" in low or "block range" in low or "query returned more than" in low:
        return BadRequest(f"rpc: слишком широкий диапазон ({msg})")
    if "execution reverted" in low or "invalid" in low:
        return BadRequest(f"rpc: {msg}")
    return SourceUnavailable(f"rpc: {msg}")


def classify(status: int, body, headers) -> MarketDataError | None:
    items = body if isinstance(body, list) else [body]
    for it in items:
        if not isinstance(it, dict):
            return SourceUnavailable("rpc: неожиданный формат ответа")
        if it.get("error") is not None:
            return _rpc_error(it["error"])
    return None


def words(hexdata: str) -> list[int]:
    h = (hexdata or "0x")[2:]
    return [int(h[i:i + 64], 16) for i in range(0, len(h) - len(h) % 64, 64)]


def signed(x: int, bits: int = 256) -> int:
    return x - (1 << bits) if x >> (bits - 1) else x


def abi_string(hexdata: str) -> str:
    w = (hexdata or "0x")[2:]
    if len(w) < 128:
        return ""
    off = int(w[:64], 16) * 2
    n = int(w[off:off + 64], 16)
    return bytes.fromhex(w[off + 64: off + 64 + n * 2]).decode("utf-8", "replace")


def u256(x: int) -> str:
    return format(x, "064x")


class EvmRpc:
    def __init__(self, source: str, market: str, chain: str, transport: SourceTransport | None = None,
                 rate: float = 2.0):
        if chain not in CHAINS:
            raise BadRequest(f"неизвестная сеть {chain}")
        self.chain = chain
        self.t = transport or SourceTransport(f"{source}.{market}", (CHAINS[chain],), capacity=5, rate=rate,
                                              timeout=20.0, classify=classify)

    async def call(self, method: str, params: list, *, ttl: float = 0.0, max_age: float | None = None):
        body, rcv = await self.t.post_json("/", {"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
                                           ttl=ttl, max_age=max_age)
        if not isinstance(body, dict) or "result" not in body:
            raise SourceUnavailable(f"rpc {self.chain}: нет результата {method}")
        return body["result"], rcv

    async def batch(self, calls: list[tuple[str, list]], *, ttl: float = 0.0) -> list:
        """Пакет JSON-RPC (одна HTTP-заявка, стоимость по числу вызовов). Порядок результатов — как в calls."""
        if not calls:
            return []
        req = [{"jsonrpc": "2.0", "id": i, "method": m, "params": p} for i, (m, p) in enumerate(calls)]
        body, _ = await self.t.post_json("/", req, ttl=ttl, cost=max(1.0, len(calls) / 10))
        if not isinstance(body, list) or len(body) != len(calls):
            raise SourceUnavailable(f"rpc {self.chain}: пакетный ответ неполный")
        by_id = {r.get("id"): r for r in body}
        return [by_id[i]["result"] for i in range(len(calls))]

    async def eth_call(self, to: str, data: str, *, ttl: float = 0.0, max_age: float | None = None):
        return await self.call("eth_call", [{"to": to, "data": data}, "latest"], ttl=ttl, max_age=max_age)

    async def block_number(self) -> int:
        res, _ = await self.call("eth_blockNumber", [], ttl=1.0)
        return int(res, 16)

    async def get_logs(self, address: str, topics: list, from_block: int, to_block: int) -> list[dict]:
        if to_block < from_block:
            return []
        res, _ = await self.call("eth_getLogs", [{"address": address, "topics": topics,
                                                  "fromBlock": hex(from_block), "toBlock": hex(to_block)}])
        return list(res or [])

    async def aclose(self) -> None:
        await self.t.aclose()
