"""Coinbase Exchange — публичные рыночные данные (spot), без ключей и без торговых эндпоинтов.

REST: https://api.exchange.coinbase.com (products, ticker, stats, candles, book, trades).
Свечи: гранулярности 60/300/900/3600/21600/86400 с; 4h у Coinbase нет — запрос 4h честно отклоняется
(NotSupported), агрегация из 1h не выполняется молча. До 300 свечей за запрос, ответ — по убыванию времени.
Котируемые активы — как у биржи (BTC-USD — это USD, НЕ USDT; см. market_data/symbols.py).
Символы внутри CryptoPilot — склейка base+quote (BTCUSD), родной идентификатор — BTC-USD.
"""
from __future__ import annotations

from datetime import datetime, timezone

from market_data.adapters.base import MarketDataAdapter, NotSupported, mark_closed
from market_data.errors import BadRequest
from market_data.models import Candle, Instrument, OrderBook, Quote, Trade, _fin, tf_ms
from market_data.symbols import norm_asset, split_symbol
from market_data.transport import SourceTransport

HOSTS = ("https://api.exchange.coinbase.com",)
GRANULARITY = {"1m": 60, "5m": 300, "15m": 900, "1h": 3600, "1d": 86400}


def native(symbol: str) -> str:
    """BTCUSD / BTC-USD / btc-usd → BTC-USD."""
    s = symbol.upper().replace("/", "-")
    if "-" in s:
        return s
    sp = split_symbol(s)
    if not sp:
        raise BadRequest(f"coinbase: не удалось разобрать символ {symbol}")
    return f"{sp[0]}-{sp[1]}"


def _iso_ms(v) -> int | None:
    if not v:
        return None
    try:
        return int(datetime.fromisoformat(str(v).replace("Z", "+00:00")).timestamp() * 1000)
    except ValueError:
        return None


def _iso(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class CoinbaseAdapter(MarketDataAdapter):
    name = "coinbase"
    version = "coinbase-exchange-v1#1"
    capabilities = frozenset({("spot", "instruments"), ("spot", "quote"), ("spot", "candles"),
                              ("spot", "orderbook"), ("spot", "trades")})
    restricted_regions = ()
    max_candles = 300
    rate_limit_note = "публичные эндпоинты: ~10 запросов/с на IP (официально); бюджет CryptoPilot 5/с"

    def __init__(self, transport: SourceTransport | None = None):
        super().__init__(transport or SourceTransport("coinbase.spot", HOSTS, capacity=10, rate=5))

    async def instruments(self, market: str) -> list[Instrument]:
        self._need(market, "instruments")
        body, _ = await self.t.get_json("/products", ttl=3600)
        out = []
        for p in body or []:
            raw = str(p.get("status") or "")
            st = ("halted" if p.get("trading_disabled") else
                  {"online": "trading", "offline": "halted", "delisted": "delisted"}.get(raw, "unknown"))
            base, quote = norm_asset(p.get("base_currency")), norm_asset(p.get("quote_currency"))
            out.append(Instrument(source=self.name, market="spot", symbol=f"{base}{quote}", base=base, quote=quote,
                                  kind="spot", status=st, tick_size=_fin(p.get("quote_increment")),
                                  step_size=_fin(p.get("base_increment")), min_notional=_fin(p.get("min_market_funds")),
                                  raw_status=raw))
        return out

    async def quote(self, market: str, symbol: str, max_age: float | None = None) -> Quote:
        self._need(market, "quote")
        pid = native(symbol)
        t, rcv = await self.t.get_json(f"/products/{pid}/ticker", ttl=5, max_age=max_age)
        s, _ = await self.t.get_json(f"/products/{pid}/stats", ttl=30)
        if not isinstance(t, dict) or "price" not in t:
            raise BadRequest(f"coinbase: неожиданный ответ тикера {pid}")
        base, quote = (norm_asset(x) for x in pid.split("-", 1))
        last = _fin(t.get("price"))
        op = _fin((s or {}).get("open"))
        vol = _fin((s or {}).get("volume"))
        return Quote(source=self.name, market="spot", symbol=f"{base}{quote}", base=base, quote=quote, last=last,
                     bid=_fin(t.get("bid")), ask=_fin(t.get("ask")), volume_24h=vol,
                     quote_volume_24h=(vol * last if vol is not None and last else None),
                     change_24h_pct=((last - op) / op * 100 if last and op else None),
                     high_24h=_fin((s or {}).get("high")), low_24h=_fin((s or {}).get("low")),
                     exchange_ts=_iso_ms(t.get("time")), received_at=rcv)

    async def candles(self, market: str, symbol: str, tf: str, limit: int = 200,
                      start_ms: int | None = None, end_ms: int | None = None) -> list[Candle]:
        self._need(market, "candles")
        g = GRANULARITY.get(tf)
        if g is None:
            raise NotSupported(f"coinbase: таймфрейм {tf} не поддерживается биржей (есть {', '.join(GRANULARITY)})")
        pid = native(symbol)
        step = tf_ms(tf)
        params: dict = {"granularity": g}
        n = max(1, min(int(limit), self.max_candles))
        if start_ms is not None or end_ms is not None:
            end = end_ms if end_ms is not None else start_ms + step * n
            start = start_ms if start_ms is not None else end - step * n
            end = min(end, start + step * n - 1)
            params.update({"start": _iso(start), "end": _iso(end)})
        rows, rcv = await self.t.get_json(f"/products/{pid}/candles", params, ttl=30)
        ref = int(rcv * 1000)
        base, quote = (norm_asset(x) for x in pid.split("-", 1))
        out = []
        for r in rows or []:
            # [time(сек), low, high, open, close, volume]
            ot = int(r[0]) * 1000
            lo, hi, o, c, v = (_fin(x) for x in r[1:6])
            if None in (lo, hi, o, c, v) or ot % step:
                continue
            out.append(Candle(self.name, "spot", f"{base}{quote}", tf, ot, o, hi, lo, c, v, None,
                              mark_closed(ot, tf, ref)))
        out.sort(key=lambda x: x.open_time)
        return out[-n:]

    async def orderbook(self, market: str, symbol: str, depth: int = 50) -> OrderBook:
        self._need(market, "orderbook")
        pid = native(symbol)
        d, rcv = await self.t.get_json(f"/products/{pid}/book", {"level": 2}, ttl=2)
        base, quote = (norm_asset(x) for x in pid.split("-", 1))
        return OrderBook(self.name, "spot", f"{base}{quote}",
                         [(float(p), float(q)) for p, q, *_ in (d or {}).get("bids", [])[:depth]],
                         [(float(p), float(q)) for p, q, *_ in (d or {}).get("asks", [])[:depth]],
                         exchange_ts=_iso_ms((d or {}).get("time")), received_at=rcv,
                         update_id=(d or {}).get("sequence"))

    async def trades(self, market: str, symbol: str, limit: int = 500) -> list[Trade]:
        self._need(market, "trades")
        pid = native(symbol)
        rows, _ = await self.t.get_json(f"/products/{pid}/trades", {"limit": max(1, min(limit, 1000))}, ttl=10)
        base, quote = (norm_asset(x) for x in pid.split("-", 1))
        # side у Coinbase — сторона мейкера: "buy" → агрессор продавал
        return sorted((Trade(self.name, "spot", f"{base}{quote}", _iso_ms(r.get("time")) or 0, float(r["price"]),
                             float(r["size"]), "sell" if r.get("side") == "buy" else "buy", str(r.get("trade_id")))
                       for r in rows or []), key=lambda t: t.ts)
