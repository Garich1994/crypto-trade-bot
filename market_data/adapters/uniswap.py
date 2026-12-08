"""Uniswap v3 — собственные рыночные данные из публичного блокчейна: цена пула, сделки (события Swap) и свечи,
построенные CryptoPilot. Доступ — публичный RPC (PublicNode), только чтение.

Рынок "dex". Цена — цена пула DEX в USDC (не USD и не котировка централизованной биржи).
- quote(): slot0 (текущая цена пула) + время последнего блока; ликвидность пула — в отчёте.
- trades(): события Swap за последние блоки: цена после сделки (sqrtPriceX96), объём в базовом активе,
  сторона агрессора (пул отдал базовый актив → покупка), id = блок:индекс лога.
- candles()/candles_range(): OHLCV из сделок; интервал без сделок НЕ заполняется (пропуск честно остаётся).
  Глубина ограничена окном публичного узла (~10 000 блоков Ethereum ≈ 33 ч за запрос; глубже — архивный ключ).
Токены пула сверяются с ожидаемыми при первом обращении (адрес из конфигурации не используется вслепую).
"""
from __future__ import annotations

import math
import time

from market_data.adapters.base import MarketDataAdapter, NotSupported, mark_closed
from market_data.adapters.evm import EvmRpc, HistoryTooDeep, abi_string, signed, words
from market_data.errors import BadRequest, SourceUnavailable
from market_data.models import Candle, Quote, Trade, tf_ms

SWAP_TOPIC = "0xc42079f94a6350d7e6235f29174924f928cc2ac818eb64fed8004e115fbcca67"
SEL = {"slot0": "0x3850c7bd", "liquidity": "0x1a686502", "token0": "0x0dfe1681", "token1": "0xd21220a7",
       "fee": "0xddca3f43", "symbol": "0x95d89b41", "decimals": "0x313ce567"}
#: (сеть, символ) → (адрес пула, базовый токен, котируемый токен, комиссия пула в долях 1e6)
POOLS = {
    ("ethereum", "ETHUSDC"): ("0x88e6A0c2dDD26FEEb64F039a2c41296FcB3f5640", "WETH", "USDC", 500),
    ("ethereum", "BTCUSDC"): ("0x99ac8cA7087fA4A2A1FB6357269965A2014ABc35", "WBTC", "USDC", 3000),
    ("arbitrum", "ETHUSDC"): ("0xC6962004f452bE9203591991D15f6b388e09E8D0", "WETH", "USDC", 500),
}
BASE_NAME = {"WETH": "ETH", "WBTC": "BTC"}
BLOCK_SEC = {"ethereum": 12.0, "arbitrum": 0.25}
LOG_CHUNK = {"ethereum": 2000, "arbitrum": 40}          # блоков на один eth_getLogs (окно узла Arbitrum мало)


def sqrt_price_to_price(sqrt_x96: int, dec0: int, dec1: int) -> float:
    """Цена token0 в token1 с учётом знаков после запятой."""
    return (sqrt_x96 / 2 ** 96) ** 2 * 10 ** (dec0 - dec1)


class UniswapV3Adapter(MarketDataAdapter):
    name = "uniswap_v3"
    version = "uniswap-v3-logs-1"
    capabilities = frozenset({("dex", "quote"), ("dex", "trades"), ("dex", "candles")})
    max_candles = 2000
    rate_limit_note = "PublicNode: лимиты не опубликованы; eth_getLogs ≤ 10 000 блоков Ethereum за запрос"

    def __init__(self, chain: str = "ethereum", rpc: EvmRpc | None = None):
        self.chain = chain
        self.rpc = rpc or EvmRpc("uniswap_v3", "dex", chain)
        super().__init__(self.rpc.t)
        self._meta: dict[str, dict] = {}

    # ---------- конфигурация пула ----------
    def pool(self, symbol: str) -> tuple[str, str, str, int]:
        s = symbol.upper().replace("/", "").replace("-", "")
        p = POOLS.get((self.chain, s))
        if p is None:
            raise BadRequest(f"uniswap_v3: нет пула {symbol} в сети {self.chain}")
        return p

    async def meta(self, symbol: str) -> dict:
        addr, base_tok, quote_tok, fee = self.pool(symbol)
        if addr in self._meta:
            return self._meta[addr]
        t0 = "0x" + (await self.rpc.eth_call(addr, SEL["token0"], ttl=86400))[0][-40:]
        t1 = "0x" + (await self.rpc.eth_call(addr, SEL["token1"], ttl=86400))[0][-40:]
        res = await self.rpc.batch([("eth_call", [{"to": t, "data": SEL[f]}, "latest"])
                                    for t in (t0, t1) for f in ("symbol", "decimals")] +
                                   [("eth_call", [{"to": addr, "data": SEL["fee"]}, "latest"])], ttl=86400)
        sym0, dec0, sym1, dec1 = abi_string(res[0]), words(res[1])[0], abi_string(res[2]), words(res[3])[0]
        real_fee = words(res[4])[0]
        if {sym0, sym1} != {base_tok, quote_tok} or real_fee != fee:
            raise SourceUnavailable(f"uniswap_v3: пул {addr} содержит {sym0}/{sym1} (комиссия {real_fee}), "
                                    f"ожидался {base_tok}/{quote_tok} ({fee}) — не используется")
        m = {"address": addr, "base_is_token0": sym0 == base_tok, "dec0": dec0, "dec1": dec1,
             "base": BASE_NAME.get(base_tok, base_tok), "quote": quote_tok, "fee": fee}
        self._meta[addr] = m
        return m

    def _price(self, m: dict, sqrt_x96: int) -> float:
        p01 = sqrt_price_to_price(sqrt_x96, m["dec0"], m["dec1"])      # token0 в token1
        return p01 if m["base_is_token0"] else (1 / p01 if p01 > 0 else math.nan)

    # ---------- котировка ----------
    async def quote(self, market: str, symbol: str, max_age: float | None = None) -> Quote:
        self._need(market, "quote")
        m = await self.meta(symbol)
        res = await self.rpc.batch([("eth_call", [{"to": m["address"], "data": SEL["slot0"]}, "latest"]),
                                    ("eth_getBlockByNumber", ["latest", False])])
        sq = words(res[0])[0]
        blk_ts = int(res[1]["timestamp"], 16)
        price = self._price(m, sq)
        if not (price > 0 and math.isfinite(price)):
            raise SourceUnavailable("uniswap_v3: некорректная цена пула")
        return Quote(source=self.name, market="dex", symbol=f"{m['base']}{m['quote']}", base=m["base"],
                     quote=m["quote"], last=price, bid=None, ask=None, volume_24h=None, quote_volume_24h=None,
                     change_24h_pct=None, exchange_ts=blk_ts * 1000, received_at=time.time())

    # ---------- сделки ----------
    def parse_swap(self, m: dict, log: dict) -> Trade:
        a0, a1, sq = (signed(x) if i < 2 else x for i, x in enumerate(words(log["data"])[:3]))
        base_amt, quote_amt = (a0, a1) if m["base_is_token0"] else (a1, a0)
        bdec, qdec = (m["dec0"], m["dec1"]) if m["base_is_token0"] else (m["dec1"], m["dec0"])
        ts = int(log["blockTimestamp"], 16) * 1000 if log.get("blockTimestamp") else None
        if ts is None:
            raise SourceUnavailable("uniswap_v3: узел не вернул время блока для лога")
        return Trade(self.name, "dex", f"{m['base']}{m['quote']}", ts, self._price(m, sq),
                     abs(base_amt) / 10 ** bdec, "buy" if base_amt < 0 else "sell",
                     f"{int(log['blockNumber'], 16)}:{int(log['logIndex'], 16)}")

    async def swaps(self, symbol: str, from_block: int, to_block: int) -> list[Trade]:
        m = await self.meta(symbol)
        out: list[Trade] = []
        step = LOG_CHUNK[self.chain]
        b = from_block
        while b <= to_block:
            e = min(to_block, b + step - 1)
            logs = await self.rpc.get_logs(m["address"], [SWAP_TOPIC], b, e)
            out.extend(self.parse_swap(m, lg) for lg in logs if not lg.get("removed"))
            b = e + 1
        out.sort(key=lambda t: (t.ts, t.trade_id))
        return out

    async def trades(self, market: str, symbol: str, limit: int = 500) -> list[Trade]:
        self._need(market, "trades")
        head = await self.rpc.block_number()
        span = LOG_CHUNK[self.chain]
        return (await self.swaps(symbol, head - span + 1, head))[-limit:]

    # ---------- свечи ----------
    @staticmethod
    def build_candles(trades: list[Trade], tf: str, *, source: str, symbol: str, ref_ms: int) -> list[Candle]:
        """OHLCV из сделок; интервал без сделок — пропуск (свеча не выдумывается)."""
        step = tf_ms(tf)
        buckets: dict[int, list[Trade]] = {}
        for t in trades:
            buckets.setdefault(t.ts - t.ts % step, []).append(t)
        out = []
        for ot in sorted(buckets):
            ts = buckets[ot]
            px = [t.price for t in ts]
            vol = sum(t.qty for t in ts)
            qv = sum(t.qty * t.price for t in ts)
            out.append(Candle(source, "dex", symbol, tf, ot, px[0], max(px), min(px), px[-1], vol, qv,
                              mark_closed(ot, tf, ref_ms)))
        return out

    async def _block_range(self, start_ms: int, end_ms: int) -> tuple[int, int, int]:
        res = await self.rpc.batch([("eth_getBlockByNumber", ["latest", False])])
        head, head_ts = int(res[0]["number"], 16), int(res[0]["timestamp"], 16)
        back = max(0.0, head_ts - start_ms / 1000)
        first = head - int(back / BLOCK_SEC[self.chain] * 1.03) - 5       # с запасом на пропущенные слоты
        last = head if end_ms / 1000 >= head_ts else head - int((head_ts - end_ms / 1000) / BLOCK_SEC[self.chain]) + 5
        return max(0, first), min(head, last), head_ts

    async def candles_range(self, market: str, symbol: str, tf: str, start_ms: int, end_ms: int) -> list[Candle]:
        self._need(market, "candles")
        m = await self.meta(symbol)
        first, last, head_ts = await self._block_range(start_ms, end_ms)
        try:
            trades = await self.swaps(symbol, first, last)
        except HistoryTooDeep:
            raise
        trades = [t for t in trades if start_ms <= t.ts < end_ms]
        # Свеча, начатая до start_ms, неполна — её не отдаём; текущая — помечается незакрытой.
        rows = self.build_candles(trades, tf, source=self.name, symbol=f"{m['base']}{m['quote']}",
                                  ref_ms=head_ts * 1000)
        return [c for c in rows if c.open_time >= start_ms]

    async def candles(self, market: str, symbol: str, tf: str, limit: int = 200,
                      start_ms: int | None = None, end_ms: int | None = None) -> list[Candle]:
        self._need(market, "candles")
        limit = max(1, min(int(limit), self.max_candles))
        step = tf_ms(tf)
        now = int(time.time() * 1000)
        end = end_ms + 1 if end_ms is not None else now + step
        start = start_ms if start_ms is not None else (now - now % step) - step * (limit - 1)
        return (await self.candles_range(market, symbol, tf, start, end))[-limit:]

    async def orderbook(self, *a, **k):
        raise NotSupported("uniswap_v3: стакана нет (пул AMM)")
