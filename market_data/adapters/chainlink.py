"""Chainlink Data Feeds — агрегированная цена оракула в USD, чтение публичных контрактов-прокси через RPC.

ТОЛЬКО личный режим владельца (Source Policy: private_only): условия Chainlink запрещают позволять третьим лицам
пользоваться сервисом. Рынок — "oracle": это НЕ котировка конкретной биржи (bid/ask нет, объёма нет).

- quote(): latestRoundData; момент цены = updatedAt раунда (возраст цены считается по нему, а не по времени
  ответа узла). Проверки: описание контракта совпадает с ожидаемым («BTC / USD»), цена > 0,
  answeredInRound ≥ roundId.
- rounds(): история раундов (getRoundData) — вне блокчейна, из текущего состояния контракта, архивный узел
  не нужен. roundId = (phaseId << 64) | номер раунда в фазе.
Адреса прокси — из официального каталога docs.chain.link (проверено 2026-12-08); описание сверяется при запросе.
"""
from __future__ import annotations

from market_data.adapters.base import MarketDataAdapter, NotSupported
from market_data.adapters.evm import EvmRpc, abi_string, signed, u256, words
from market_data.errors import BadRequest, SourceUnavailable
from market_data.models import Quote

#: (сеть, символ) → (адрес прокси, ожидаемое описание, отклонение %, heartbeat с)
FEEDS = {
    ("arbitrum", "BTCUSD"): ("0x6ce185860a4963106506C203335A2910413708e9", "BTC / USD", 0.05, 1755),
    ("arbitrum", "ETHUSD"): ("0x639Fe6ab55C921f74e7fac1ee960C0B6293ba612", "ETH / USD", 0.05, 1755),
    ("ethereum", "BTCUSD"): ("0xF4030086522a5bEEa4988F8cA5B36dbC97BeE88c", "BTC / USD", 0.5, 3600),
    ("ethereum", "ETHUSD"): ("0x5f4eC3Df9cbd43714FE2740f5E3616155c5b8419", "ETH / USD", 0.5, 3600),
}
SEL_LATEST, SEL_ROUND, SEL_DESC, SEL_DEC = "0xfeaf968c", "0x9a6fc8f5", "0x7284e416", "0x313ce567"
PHASE_SHIFT = 64


def parse_round(hexdata: str, decimals: int) -> dict:
    w = words(hexdata)
    if len(w) < 5:
        raise SourceUnavailable("chainlink: неполный ответ раунда")
    rid, ans, started, updated, answered = w[:5]
    return {"round_id": rid, "phase": rid >> PHASE_SHIFT, "agg_round": rid & ((1 << PHASE_SHIFT) - 1),
            "price": signed(ans) / 10 ** decimals, "started_at": started, "updated_at": updated,
            "answered_in_round": answered}


class ChainlinkAdapter(MarketDataAdapter):
    name = "chainlink"
    version = "chainlink-feeds-1"
    capabilities = frozenset({("oracle", "quote"), ("oracle", "rounds")})
    max_candles = 0
    rate_limit_note = "PublicNode: лимиты не опубликованы; адаптер ограничен 2 запросами/с на сеть"

    def __init__(self, chain: str = "arbitrum", rpc: EvmRpc | None = None):
        self.chain = chain
        self.rpc = rpc or EvmRpc("chainlink", "oracle", chain)
        super().__init__(self.rpc.t)
        self._meta: dict[str, tuple[str, int]] = {}

    def feed(self, symbol: str) -> tuple[str, str, float, int]:
        s = symbol.upper().replace("/", "").replace("-", "").replace(" ", "")
        f = FEEDS.get((self.chain, s))
        if f is None:
            raise BadRequest(f"chainlink: нет фида {symbol} в сети {self.chain}")
        return f

    async def _decimals(self, symbol: str) -> int:
        addr, want, *_ = self.feed(symbol)
        if addr not in self._meta:
            desc = abi_string((await self.rpc.eth_call(addr, SEL_DESC, ttl=86400))[0])
            if desc != want:
                raise SourceUnavailable(f"chainlink: описание контракта «{desc}» ≠ «{want}» — адрес не используется")
            dec = words((await self.rpc.eth_call(addr, SEL_DEC, ttl=86400))[0])[0]
            self._meta[addr] = (desc, dec)
        return self._meta[addr][1]

    async def quote(self, market: str, symbol: str, max_age: float | None = None) -> Quote:
        self._need(market, "quote")
        addr, *_ = self.feed(symbol)
        dec = await self._decimals(symbol)
        raw, rcv = await self.rpc.eth_call(addr, SEL_LATEST, ttl=5, max_age=max_age)
        r = parse_round(raw, dec)
        if r["price"] <= 0 or r["updated_at"] <= 0:
            raise SourceUnavailable("chainlink: некорректный раунд (цена или время)")
        if r["answered_in_round"] < r["round_id"]:
            raise SourceUnavailable("chainlink: ответ раунда из предыдущего раунда — цена не подтверждена")
        base = symbol.upper().replace("/", "").replace("-", "").replace(" ", "")[:-3]
        return Quote(source=self.name, market="oracle", symbol=f"{base}USD", base=base, quote="USD", last=r["price"],
                     bid=None, ask=None, volume_24h=None, quote_volume_24h=None, change_24h_pct=None,
                     exchange_ts=r["updated_at"] * 1000, received_at=rcv)

    async def rounds(self, symbol: str, count: int = 100, before_round: int | None = None) -> list[dict]:
        """До `count` раундов, предшествующих `before_round` (или последнему), по возрастанию времени.
        Переход между фазами: если в текущей фазе раунды кончились, история продолжается в предыдущей фазе."""
        addr, *_ = self.feed(symbol)
        dec = await self._decimals(symbol)
        out: list[dict] = []
        if before_round is None:
            latest = parse_round((await self.rpc.eth_call(addr, SEL_LATEST))[0], dec)
            out.append(latest)
            cur = latest["round_id"] - 1
        else:
            cur = before_round - 1
        while len(out) < count:
            phase, agg = cur >> PHASE_SHIFT, cur & ((1 << PHASE_SHIFT) - 1)
            if agg == 0:                                   # начало фазы — продолжаем в предыдущей
                if phase <= 1:
                    break
                prev = await self._last_round_of_phase(addr, phase - 1, dec)
                if prev is None:
                    break
                cur = prev
                continue
            batch = [cur - i for i in range(min(count - len(out), 50, agg))]
            res = await self.rpc.batch([("eth_call", [{"to": addr, "data": SEL_ROUND + u256(i)}, "latest"])
                                        for i in batch])
            for raw in res:
                r = parse_round(raw, dec)
                if r["updated_at"] > 0 and r["price"] > 0:
                    out.append(r)
            cur = batch[-1] - 1
        out.sort(key=lambda r: r["round_id"])
        return out[-count:]

    async def _last_round_of_phase(self, addr: str, phase: int, dec: int) -> int | None:
        """Последний раунд фазы: двоичный поиск по номеру (раунды фазы идут подряд с 1)."""
        lo, hi = 1, 1 << 40
        base = phase << PHASE_SHIFT
        try:
            first = parse_round((await self.rpc.eth_call(addr, SEL_ROUND + u256(base | 1)))[0], dec)
        except BadRequest:
            return None
        if first["updated_at"] == 0:
            return None
        while lo < hi:
            mid = (lo + hi + 1) // 2
            try:
                r = parse_round((await self.rpc.eth_call(addr, SEL_ROUND + u256(base | mid)))[0], dec)
                ok = r["updated_at"] > 0
            except BadRequest:
                ok = False
            lo, hi = (mid, hi) if ok else (lo, mid - 1)
        return base | lo

    async def candles(self, *a, **k):
        raise NotSupported("chainlink: свечей нет — цена оракула публикуется раундами (см. rounds)")
