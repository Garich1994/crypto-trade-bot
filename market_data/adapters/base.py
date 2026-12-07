"""Базовый интерфейс адаптера рыночных данных биржи.

Адаптер — это ТОЛЬКО публичные рыночные данные: никаких ключей, подписей и торговых эндпоинтов.
Метод, который биржа не поддерживает, бросает NotSupported (а не возвращает выдуманные данные).
"""
from __future__ import annotations

from typing import ClassVar

from market_data.errors import MarketDataError
from market_data.models import TIMEFRAMES, Candle, now_ms, tf_ms
from market_data.transport import SourceTransport


class NotSupported(MarketDataError):
    code = "NOT_SUPPORTED"
    retryable = False


class MarketDataAdapter:
    #: Имя источника (используется в ключах, событиях и provenance).
    name: ClassVar[str] = "base"
    #: Версия адаптера/API — пишется в историю (versioning источника).
    version: ClassVar[str] = "0"
    #: Какие данные адаптер реально даёт: {(market, capability)}.
    capabilities: ClassVar[frozenset] = frozenset()
    #: Известные ограничения доступа (для документации и статуса; проверяются фактически).
    restricted_regions: ClassVar[tuple[str, ...]] = ()
    #: Максимум свечей за запрос.
    max_candles: ClassVar[int] = 1000
    #: Ориентир официального лимита (для отчёта).
    rate_limit_note: ClassVar[str] = ""

    def __init__(self, transport: SourceTransport):
        self.t = transport

    def supports(self, market: str, cap: str) -> bool:
        return (market, cap) in self.capabilities

    def _need(self, market: str, cap: str) -> None:
        if not self.supports(market, cap):
            raise NotSupported(f"{self.name}: {cap} для рынка {market} не поддерживается")

    # --- интерфейс (реализуется наследниками) ---
    async def instruments(self, market: str): raise NotSupported(self.name)
    async def quote(self, market: str, symbol: str, max_age: float | None = None): raise NotSupported(self.name)
    async def quotes(self, market: str): raise NotSupported(self.name)
    async def candles(self, market: str, symbol: str, tf: str, limit: int = 200,
                      start_ms: int | None = None, end_ms: int | None = None) -> list[Candle]:
        raise NotSupported(self.name)
    async def orderbook(self, market: str, symbol: str, depth: int = 50): raise NotSupported(self.name)
    async def trades(self, market: str, symbol: str, limit: int = 500): raise NotSupported(self.name)
    async def funding(self, symbol: str, limit: int = 50): raise NotSupported(self.name)
    async def open_interest(self, symbol: str, interval: str = "5min", limit: int = 50): raise NotSupported(self.name)

    # --- общая пагинация истории вперёд по времени ---
    async def candles_range(self, market: str, symbol: str, tf: str, start_ms: int, end_ms: int) -> list[Candle]:
        """Все свечи с open_time в [start_ms, end_ms) — постранично, без дублей, по возрастанию."""
        step = tf_ms(tf)
        out: dict[int, Candle] = {}
        cur = start_ms - start_ms % step
        while cur < end_ms:
            page_end = min(end_ms, cur + step * self.max_candles)
            page = await self.candles(market, symbol, tf, limit=self.max_candles, start_ms=cur, end_ms=page_end - 1)
            got = [c for c in page if cur <= c.open_time < end_ms]
            for c in got:
                out[c.open_time] = c
            if not got:
                cur = page_end            # пустое окно (пара ещё не торговалась / пропуск) — дальше
            else:
                cur = max(c.open_time for c in got) + step
        return [out[k] for k in sorted(out)]


def mark_closed(open_time: int, tf: str, ref_ms: int | None = None) -> bool:
    """Свеча закрыта, если её интервал полностью в прошлом относительно ref_ms (время ответа)."""
    if tf not in TIMEFRAMES:
        return False
    return open_time + tf_ms(tf) <= (ref_ms if ref_ms is not None else now_ms())
