"""Gemini Exchange — публичные рыночные данные спота (USD), без ключей и без торговых эндпоинтов.

Условия (прочитаны 2026-12-08): Market Data Agreement — лицензия «receive, download, store, and copy» для Permitted
Use: «personal and/or internal use… analysis of prices and markets»; запрещены финансовые продукты, бенчмарки
и индексы, распространение третьим лицам (коммерческое использование — bizdev@gemini.com). API Agreement
(12.10.2025): публичные рыночные данные без ключа, до 120 запросов/мин. Поэтому в Source Policy Gemini —
источник ТОЛЬКО личного режима владельца.

REST https://api.gemini.com: /v1/pubticker, /v2/candles, /v1/trades, /v1/book.
История свечей: 1m — около суток, 1hr — около 60 дней, 1day — около года; более глубокой истории сделок
публичный API не отдаёт (параметр since возвращает последние сделки) — история копится сбором вперёд.
WebSocket wss://ws.gemini.com: {symbol}@bookTicker (лучшие bid/ask в реальном времени), {symbol}@trade.
"""
from __future__ import annotations

from market_data.adapters.base import MarketDataAdapter, NotSupported, mark_closed
from market_data.errors import BadRequest, MarketDataError, SourceUnavailable
from market_data.models import Candle, OrderBook, Quote, Trade, _fin, tf_ms
from market_data.transport import SourceTransport

HOSTS = ("https://api.gemini.com",)
WS_URL = "wss://ws.gemini.com"
TF = {"1m": "1m", "5m": "5m", "15m": "15m", "1h": "1hr", "1d": "1day"}
#: Символы CryptoPilot → Gemini. Только рынки в USD (USD ≠ USDT ≠ USDC).
SYMBOLS = {"BTCUSD": "btcusd", "ETHUSD": "ethusd", "SOLUSD": "solusd"}


def classify(status: int, body, headers) -> MarketDataError | None:
    if isinstance(body, dict) and body.get("result") == "error":
        return SourceUnavailable(f"gemini: {str(body.get('reason') or '')[:40]} {str(body.get('message') or '')[:100]}")
    return None


def native(symbol: str) -> tuple[str, str, str]:
    s = symbol.upper().replace("/", "").replace("-", "")
    g = SYMBOLS.get(s)
    if g is None:
        raise BadRequest(f"gemini: символ {symbol} не поддерживается (доступны {', '.join(SYMBOLS)})")
    return g, s[:-3], "USD"


class GeminiAdapter(MarketDataAdapter):
    name = "gemini"
    version = "gemini-rest-1"
    capabilities = frozenset({("spot", "quote"), ("spot", "candles"), ("spot", "trades"), ("spot", "orderbook")})
    max_candles = 1440
    rate_limit_note = "публичный API: до 120 запросов/мин (API Agreement); адаптер — не больше 1 запроса/с"

    def __init__(self, transport: SourceTransport | None = None):
        super().__init__(transport or SourceTransport("gemini.spot", HOSTS, capacity=3, rate=1.0, classify=classify))

    async def quote(self, market: str, symbol: str, max_age: float | None = None) -> Quote:
        self._need(market, "quote")
        g, b, q = native(symbol)
        body, rcv = await self.t.get_json(f"/v1/pubticker/{g}", ttl=2, max_age=max_age)
        vol = (body or {}).get("volume") or {}
        return Quote(source=self.name, market="spot", symbol=f"{b}{q}", base=b, quote=q, last=_fin(body.get("last")),
                     bid=_fin(body.get("bid")), ask=_fin(body.get("ask")), volume_24h=_fin(vol.get(b)),
                     quote_volume_24h=_fin(vol.get(q)), change_24h_pct=None, exchange_ts=None, received_at=rcv)

    async def candles(self, market: str, symbol: str, tf: str, limit: int = 200,
                      start_ms: int | None = None, end_ms: int | None = None) -> list[Candle]:
        self._need(market, "candles")
        gtf = TF.get(tf)
        if gtf is None:
            raise NotSupported(f"gemini: таймфрейм {tf} не поддерживается")
        g, b, q = native(symbol)
        body, rcv = await self.t.get_json(f"/v2/candles/{g}/{gtf}", ttl=20)
        step, ref = tf_ms(tf), int(rcv * 1000)
        out = []
        for r in body or []:
            ot = int(r[0])
            o, h, lo, c, v = (_fin(x) for x in r[1:6])
            if None in (o, h, lo, c, v) or ot % step:
                continue
            if (start_ms is not None and ot < start_ms) or (end_ms is not None and ot > end_ms):
                continue
            out.append(Candle(self.name, "spot", f"{b}{q}", tf, ot, o, h, lo, c, v, None, mark_closed(ot, tf, ref)))
        out.sort(key=lambda x: x.open_time)
        return out[-max(1, min(int(limit), self.max_candles)):]

    async def candles_range(self, market: str, symbol: str, tf: str, start_ms: int, end_ms: int) -> list[Candle]:
        """Gemini отдаёт фиксированное окно последних свечей: один запрос, без перебора страниц."""
        rows = await self.candles(market, symbol, tf, limit=self.max_candles, start_ms=start_ms, end_ms=end_ms - 1)
        return [c for c in rows if start_ms <= c.open_time < end_ms]

    async def trades(self, market: str, symbol: str, limit: int = 500) -> list[Trade]:
        self._need(market, "trades")
        g, b, q = native(symbol)
        body, _ = await self.t.get_json(f"/v1/trades/{g}", {"limit_trades": max(1, min(int(limit), 500))}, ttl=5)
        out = [Trade(self.name, "spot", f"{b}{q}", int(r["timestampms"]), float(r["price"]), float(r["amount"]),
                     "buy" if r.get("type") == "buy" else "sell", str(r.get("tid"))) for r in body or []]
        out.sort(key=lambda t: t.ts)
        return out

    async def orderbook(self, market: str, symbol: str, depth: int = 50) -> OrderBook:
        self._need(market, "orderbook")
        g, b, q = native(symbol)
        n = max(1, min(int(depth), 500))
        body, rcv = await self.t.get_json(f"/v1/book/{g}", {"limit_bids": n, "limit_asks": n}, ttl=2)
        return OrderBook(self.name, "spot", f"{b}{q}",
                         [(float(x["price"]), float(x["amount"])) for x in body.get("bids", [])],
                         [(float(x["price"]), float(x["amount"])) for x in body.get("asks", [])],
                         exchange_ts=None, received_at=rcv)
