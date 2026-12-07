"""Binance — публичные рыночные данные (spot + USDT-M linear), без ключей.

Хосты spot: data-api.binance.vision (официальное публичное зеркало рыночных данных Binance) → api.binance.com.
Linear (USDT-M): fapi.binance.com — из США отвечает 451 (проверено), такой ответ = «недоступно из региона»,
ограничение не обходится. Лимит Binance spot — 6000 веса/мин на IP, USDT-M — 2400/мин; мы тратим ≤ 50 %.
"""
from __future__ import annotations

from market_data.adapters.base import MarketDataAdapter, mark_closed
from market_data.errors import BadRequest
from market_data.models import Candle, FundingRate, Instrument, OpenInterest, OrderBook, Quote, Trade, _fin
from market_data.symbols import norm_asset
from market_data.transport import SourceTransport

SPOT_HOSTS = ("https://data-api.binance.vision", "https://api.binance.com")
LINEAR_HOSTS = ("https://fapi.binance.com",)

_STATUS = {"TRADING": "trading", "BREAK": "halted", "HALT": "halted", "AUCTION_MATCH": "halted",
           "PRE_TRADING": "pre_trading", "POST_TRADING": "halted", "END_OF_DAY": "halted",
           "PENDING_TRADING": "pre_trading", "DELIVERING": "halted", "SETTLING": "halted",
           "CLOSE": "delisted", "DELIVERED": "delisted"}
_OI_PERIODS = {"5min": "5m", "15min": "15m", "30min": "30m", "1h": "1h", "4h": "4h", "1d": "1d"}


def _filters(f: list) -> dict:
    out: dict = {}
    for x in f or []:
        t = x.get("filterType")
        if t == "PRICE_FILTER":
            out["tick_size"] = _fin(x.get("tickSize"))
        elif t == "LOT_SIZE":
            out["step_size"] = _fin(x.get("stepSize"))
            out["min_qty"] = _fin(x.get("minQty"))
        elif t in ("NOTIONAL", "MIN_NOTIONAL"):
            out["min_notional"] = _fin(x.get("minNotional") or x.get("notional"))
    return out


class BinanceAdapter(MarketDataAdapter):
    name = "binance"
    version = "binance-v3/fapi-v1#1"
    capabilities = frozenset({
        ("spot", "instruments"), ("spot", "quote"), ("spot", "quotes"), ("spot", "candles"),
        ("spot", "orderbook"), ("spot", "trades"),
        ("linear", "instruments"), ("linear", "quote"), ("linear", "candles"), ("linear", "orderbook"),
        ("linear", "trades"), ("linear", "funding"), ("linear", "open_interest"),
    })
    restricted_regions = ("US: api.binance.com и fapi.binance.com отвечают 451; data-api.binance.vision доступен",)
    max_candles = 1000
    rate_limit_note = "spot 6000 веса/мин, USDT-M 2400 веса/мин на IP; бюджет CryptoPilot ≤ 50 %"

    def __init__(self, spot: SourceTransport | None = None, linear: SourceTransport | None = None):
        spot = spot or SourceTransport("binance.spot", SPOT_HOSTS, capacity=600, rate=50)
        super().__init__(spot)
        self.lt = linear or SourceTransport("binance.linear", LINEAR_HOSTS, capacity=200, rate=20)

    def _tr(self, market: str) -> SourceTransport:
        return self.t if market == "spot" else self.lt

    def _p(self, market: str, spot_path: str, linear_path: str) -> str:
        return spot_path if market == "spot" else linear_path

    async def instruments(self, market: str) -> list[Instrument]:
        self._need(market, "instruments")
        body, _ = await self._tr(market).get_json(self._p(market, "/api/v3/exchangeInfo", "/fapi/v1/exchangeInfo"),
                                                  ttl=3600, cost=20 if market == "spot" else 1)
        out = []
        for s in (body or {}).get("symbols", []):
            if market == "linear":
                ct = s.get("contractType") or ""
                kind = "perpetual" if ct == "PERPETUAL" else ("futures" if ct else "unknown")
            else:
                kind = "spot"
            raw = str(s.get("status") or s.get("contractStatus") or "")
            out.append(Instrument(
                source=self.name, market=market, symbol=s["symbol"], base=norm_asset(s.get("baseAsset")),
                quote=norm_asset(s.get("quoteAsset")), kind=kind, status=_STATUS.get(raw, "unknown"),
                settle=norm_asset(s.get("marginAsset")) if market == "linear" else None, raw_status=raw,
                **_filters(s.get("filters"))))
        return out

    def _quote_from_24h(self, market: str, d: dict, received_at: float, base: str = "", quote: str = "") -> Quote:
        from market_data.symbols import split_symbol
        sp = split_symbol(d.get("symbol", "")) or (base, quote)
        return Quote(source=self.name, market=market, symbol=d.get("symbol", ""), base=sp[0], quote=sp[1],
                     last=_fin(d.get("lastPrice")), bid=_fin(d.get("bidPrice")), ask=_fin(d.get("askPrice")),
                     volume_24h=_fin(d.get("volume")), quote_volume_24h=_fin(d.get("quoteVolume")),
                     change_24h_pct=_fin(d.get("priceChangePercent")), high_24h=_fin(d.get("highPrice")),
                     low_24h=_fin(d.get("lowPrice")), exchange_ts=int(d["closeTime"]) if d.get("closeTime") else None,
                     received_at=received_at)

    async def quote(self, market: str, symbol: str, max_age: float | None = None) -> Quote:
        self._need(market, "quote")
        sym = symbol.upper()
        tr = self._tr(market)
        d, rcv = await tr.get_json(self._p(market, "/api/v3/ticker/24hr", "/fapi/v1/ticker/24hr"),
                                   {"symbol": sym}, ttl=5, cost=2, max_age=max_age)
        if not isinstance(d, dict):
            raise BadRequest(f"binance: неожиданный ответ тикера {sym}")
        q = self._quote_from_24h(market, d, rcv)
        if market == "linear":
            bt, _ = await tr.get_json("/fapi/v1/ticker/bookTicker", {"symbol": sym}, ttl=5, cost=2, max_age=max_age)
            pi, _ = await tr.get_json("/fapi/v1/premiumIndex", {"symbol": sym}, ttl=5, cost=1, max_age=max_age)
            q.bid, q.ask = _fin((bt or {}).get("bidPrice")), _fin((bt or {}).get("askPrice"))
            q.mark_price, q.funding_rate = _fin((pi or {}).get("markPrice")), _fin((pi or {}).get("lastFundingRate"))
        return q

    async def quotes(self, market: str) -> list[Quote]:
        self._need(market, "quotes")
        body, rcv = await self.t.get_json("/api/v3/ticker/24hr", ttl=30, cost=80)
        if not isinstance(body, list):
            raise BadRequest("binance: неожиданный ответ списка тикеров")
        return [self._quote_from_24h(market, d, rcv) for d in body if isinstance(d, dict)]

    async def raw_klines(self, market: str, symbol: str, tf: str, limit: int = 200,
                         start_ms: int | None = None, end_ms: int | None = None, ttl: float = 60):
        """Сырые строки Binance (совместимость со старым Data Agent) + время получения."""
        params: dict = {"symbol": symbol.upper(), "interval": tf, "limit": max(1, min(int(limit), 1000))}
        if start_ms is not None:
            params["startTime"] = int(start_ms)
        if end_ms is not None:
            params["endTime"] = int(end_ms)
        lim = params["limit"]
        cost = 1 if lim < 100 else 2 if lim < 500 else 5 if lim <= 1000 else 10
        return await self._tr(market).get_json(self._p(market, "/api/v3/klines", "/fapi/v1/klines"),
                                               params, ttl=ttl, cost=cost)

    async def candles(self, market: str, symbol: str, tf: str, limit: int = 200,
                      start_ms: int | None = None, end_ms: int | None = None) -> list[Candle]:
        self._need(market, "candles")
        rows, rcv = await self.raw_klines(market, symbol, tf, limit, start_ms, end_ms)
        ref = int(rcv * 1000)
        out = []
        for r in rows or []:
            o, h, l, c, v = (_fin(r[1]), _fin(r[2]), _fin(r[3]), _fin(r[4]), _fin(r[5]))
            if None in (o, h, l, c, v):
                continue
            out.append(Candle(self.name, market, symbol.upper(), tf, int(r[0]), o, h, l, c, v,
                              _fin(r[7]) if len(r) > 7 else None, mark_closed(int(r[0]), tf, ref)))
        return out

    async def orderbook(self, market: str, symbol: str, depth: int = 50) -> OrderBook:
        self._need(market, "orderbook")
        lim = 5 if depth <= 5 else 10 if depth <= 10 else 20 if depth <= 20 else 50 if depth <= 50 else 100
        d, rcv = await self._tr(market).get_json(self._p(market, "/api/v3/depth", "/fapi/v1/depth"),
                                                 {"symbol": symbol.upper(), "limit": lim}, ttl=2, cost=5)
        return OrderBook(self.name, market, symbol.upper(),
                         [(float(p), float(q)) for p, q in d.get("bids", [])],
                         [(float(p), float(q)) for p, q in d.get("asks", [])],
                         exchange_ts=d.get("T") or d.get("E"), received_at=rcv, update_id=d.get("lastUpdateId"))

    async def trades(self, market: str, symbol: str, limit: int = 500) -> list[Trade]:
        self._need(market, "trades")
        rows, _ = await self._tr(market).get_json(self._p(market, "/api/v3/aggTrades", "/fapi/v1/aggTrades"),
                                                  {"symbol": symbol.upper(), "limit": max(1, min(limit, 1000))},
                                                  ttl=10, cost=4 if market == "spot" else 20)
        return [Trade(self.name, market, symbol.upper(), int(r["T"]), float(r["p"]), float(r["q"]),
                      "sell" if r.get("m") else "buy", str(r.get("a"))) for r in rows or []]

    async def funding(self, symbol: str, limit: int = 50) -> list[FundingRate]:
        self._need("linear", "funding")
        rows, _ = await self.lt.get_json("/fapi/v1/fundingRate", {"symbol": symbol.upper(),
                                                                 "limit": max(1, min(limit, 1000))}, ttl=300, cost=1)
        return sorted((FundingRate(self.name, symbol.upper(), float(r["fundingRate"]), int(r["fundingTime"]))
                       for r in rows or []), key=lambda f: f.funding_time)

    async def open_interest(self, symbol: str, interval: str = "5min", limit: int = 50) -> list[OpenInterest]:
        self._need("linear", "open_interest")
        period = _OI_PERIODS.get(interval)
        if not period:
            raise BadRequest(f"binance: интервал OI {interval} не поддерживается")
        rows, _ = await self.lt.get_json("/futures/data/openInterestHist",
                                         {"symbol": symbol.upper(), "period": period, "limit": max(1, min(limit, 500))},
                                         ttl=60, cost=1)
        return sorted((OpenInterest(self.name, symbol.upper(), int(r["timestamp"]), float(r["sumOpenInterest"]),
                                    _fin(r.get("sumOpenInterestValue"))) for r in rows or []), key=lambda o: o.ts)
