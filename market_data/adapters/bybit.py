"""Bybit V5 — публичные рыночные данные (spot + linear), без ключей и без торговых эндпоинтов.

Доступ: из США Bybit отвечает 403 (CloudFront geo-block, проверено фактически), Terms of Service Bybit
относят США к запрещённым юрисдикциям. Мы НЕ обходим это (никаких прокси/VPN/зеркал): источник работает
только там, где он доступен легально (сервер в Германии), и помечается `restricted` в остальных случаях.

Лимит: 600 запросов / 5 с на IP (превышение — 403 «access too frequent» и бан IP ~10 мин) →
бюджет CryptoPilot 60 запросов/с. Ликвидации в V5 доступны только через WebSocket (allLiquidation.*),
REST-эндпоинта нет — см. `market_data/ws.py`.
"""
from __future__ import annotations

from market_data.adapters.base import MarketDataAdapter, mark_closed
from market_data.errors import BadRequest, MarketDataError, RateLimited, SourceUnavailable
from market_data.models import (Candle, FundingRate, Instrument, OpenInterest, OrderBook, Quote, Trade,
                                _fin, tf_ms)
from market_data.symbols import norm_asset
from market_data.transport import SourceTransport

HOSTS = ("https://api.bybit.com", "https://api.bytick.com")
WS_URLS = {"spot": "wss://stream.bybit.com/v5/public/spot", "linear": "wss://stream.bybit.com/v5/public/linear"}

TF = {"1m": "1", "5m": "5", "15m": "15", "1h": "60", "4h": "240", "1d": "D"}
_STATUS = {"Trading": "trading", "PreLaunch": "pre_trading", "Delivering": "halted", "Closed": "delisted",
           "Settling": "halted", "Suspended": "halted"}
_OI_INTERVALS = ("5min", "15min", "30min", "1h", "4h", "1d")


def classify(status: int, body, headers) -> MarketDataError | None:
    """Bybit отвечает HTTP 200 и кодом ошибки внутри тела (retCode)."""
    if not isinstance(body, dict) or "retCode" not in body:
        return SourceUnavailable("bybit: неожиданный формат ответа")
    rc = body.get("retCode")
    if rc == 0:
        return None
    msg = str(body.get("retMsg") or "")
    if rc in (10006, 10018):
        return RateLimited(f"bybit: лимит запросов (retCode {rc})", 5.0)
    if rc in (10001, 10002, 10003, 110001) or "symbol" in msg.lower() or "param" in msg.lower():
        return BadRequest(f"bybit: {msg or 'неверный запрос'} (retCode {rc})")
    return SourceUnavailable(f"bybit: retCode {rc} {msg[:80]}")


def _cat(market: str) -> str:
    if market not in ("spot", "linear"):
        raise BadRequest(f"bybit: рынок {market} не поддерживается")
    return market


class BybitAdapter(MarketDataAdapter):
    name = "bybit"
    version = "bybit-v5#1"
    capabilities = frozenset({
        ("spot", "instruments"), ("spot", "quote"), ("spot", "quotes"), ("spot", "candles"),
        ("spot", "orderbook"), ("spot", "trades"),
        ("linear", "instruments"), ("linear", "quote"), ("linear", "quotes"), ("linear", "candles"),
        ("linear", "orderbook"), ("linear", "trades"), ("linear", "funding"), ("linear", "open_interest"),
        ("linear", "liquidations_ws"),
    })
    restricted_regions = ("US (и др. юрисдикции из Terms of Service Bybit): HTTP 403 CloudFront — не обходится",)
    max_candles = 1000
    rate_limit_note = "600 запросов / 5 с на IP (бан ~10 мин при превышении); бюджет CryptoPilot 60/с"

    def __init__(self, transport: SourceTransport | None = None):
        super().__init__(transport or SourceTransport("bybit", HOSTS, capacity=120, rate=60, classify=classify))

    async def _get(self, path: str, params: dict, ttl: float, max_age: float | None = None):
        body, rcv = await self.t.get_json(path, params, ttl=ttl, max_age=max_age)
        return body.get("result") or {}, body.get("time"), rcv

    async def instruments(self, market: str) -> list[Instrument]:
        self._need(market, "instruments")
        out, cursor, pages = [], "", 0
        while True:
            params = {"category": _cat(market), "limit": 1000}
            if cursor:
                params["cursor"] = cursor
            res, _, _ = await self._get("/v5/market/instruments-info", params, ttl=3600)
            for s in res.get("list", []):
                lot, pf = s.get("lotSizeFilter") or {}, s.get("priceFilter") or {}
                ct = s.get("contractType") or ""
                kind = "spot" if market == "spot" else ("perpetual" if "Perpetual" in ct else "futures")
                out.append(Instrument(
                    source=self.name, market=market, symbol=s["symbol"], base=norm_asset(s.get("baseCoin")),
                    quote=norm_asset(s.get("quoteCoin")), kind=kind,
                    status=_STATUS.get(s.get("status", ""), "unknown"),
                    tick_size=_fin(pf.get("tickSize")),
                    step_size=_fin(lot.get("qtyStep") or lot.get("basePrecision")),
                    min_qty=_fin(lot.get("minOrderQty")),
                    min_notional=_fin(lot.get("minNotionalValue") or lot.get("minOrderAmt")),
                    settle=norm_asset(s.get("settleCoin")) if market == "linear" else None,
                    raw_status=s.get("status")))
            cursor, pages = res.get("nextPageCursor") or "", pages + 1
            if not cursor or pages >= 20:
                return out

    def _quote(self, market: str, d: dict, ts, rcv: float, base: str = "", quote: str = "") -> Quote:
        from market_data.symbols import split_symbol
        sp = split_symbol(d.get("symbol", "")) or (base, quote)
        pct = _fin(d.get("price24hPcnt"))
        return Quote(source=self.name, market=market, symbol=d.get("symbol", ""), base=sp[0], quote=sp[1],
                     last=_fin(d.get("lastPrice")), bid=_fin(d.get("bid1Price")), ask=_fin(d.get("ask1Price")),
                     volume_24h=_fin(d.get("volume24h")), quote_volume_24h=_fin(d.get("turnover24h")),
                     change_24h_pct=None if pct is None else pct * 100,   # Bybit отдаёт долю, приводим к %
                     high_24h=_fin(d.get("highPrice24h")), low_24h=_fin(d.get("lowPrice24h")),
                     exchange_ts=int(ts) if ts else None, received_at=rcv,
                     funding_rate=_fin(d.get("fundingRate")), open_interest=_fin(d.get("openInterest")),
                     mark_price=_fin(d.get("markPrice")))

    async def quote(self, market: str, symbol: str, max_age: float | None = None) -> Quote:
        self._need(market, "quote")
        res, ts, rcv = await self._get("/v5/market/tickers", {"category": _cat(market), "symbol": symbol.upper()},
                                       ttl=5, max_age=max_age)
        rows = res.get("list") or []
        if not rows:
            raise BadRequest(f"bybit: нет тикера {symbol.upper()} на рынке {market}")
        return self._quote(market, rows[0], ts, rcv)

    async def quotes(self, market: str) -> list[Quote]:
        self._need(market, "quotes")
        res, ts, rcv = await self._get("/v5/market/tickers", {"category": _cat(market)}, ttl=30)
        return [self._quote(market, d, ts, rcv) for d in res.get("list") or []]

    async def candles(self, market: str, symbol: str, tf: str, limit: int = 200,
                      start_ms: int | None = None, end_ms: int | None = None) -> list[Candle]:
        self._need(market, "candles")
        if tf not in TF:
            raise BadRequest(f"bybit: таймфрейм {tf} не поддерживается")
        params: dict = {"category": _cat(market), "symbol": symbol.upper(), "interval": TF[tf],
                        "limit": max(1, min(int(limit), 1000))}
        if start_ms is not None:
            params["start"] = int(start_ms)
        if end_ms is not None:
            params["end"] = int(end_ms)
        res, ts, rcv = await self._get("/v5/market/kline", params, ttl=60)
        ref = int(rcv * 1000)
        out = []
        for r in res.get("list") or []:   # Bybit: от новых к старым
            o, h, l, c, v = (_fin(r[1]), _fin(r[2]), _fin(r[3]), _fin(r[4]), _fin(r[5]))
            if None in (o, h, l, c, v):
                continue
            ot = int(r[0])
            out.append(Candle(self.name, market, symbol.upper(), tf, ot, o, h, l, c, v,
                              _fin(r[6]) if len(r) > 6 else None, mark_closed(ot, tf, ref)))
        out.sort(key=lambda c: c.open_time)
        return out

    async def orderbook(self, market: str, symbol: str, depth: int = 50) -> OrderBook:
        self._need(market, "orderbook")
        lim = max(1, min(depth, 200 if market == "spot" else 500))
        res, _, rcv = await self._get("/v5/market/orderbook",
                                      {"category": _cat(market), "symbol": symbol.upper(), "limit": lim}, ttl=2)
        return OrderBook(self.name, market, symbol.upper(),
                         [(float(p), float(q)) for p, q in res.get("b", [])],
                         [(float(p), float(q)) for p, q in res.get("a", [])],
                         exchange_ts=res.get("ts"), received_at=rcv, update_id=res.get("u"))

    async def trades(self, market: str, symbol: str, limit: int = 500) -> list[Trade]:
        self._need(market, "trades")
        lim = max(1, min(limit, 60 if market == "spot" else 1000))
        res, _, _ = await self._get("/v5/market/recent-trade",
                                    {"category": _cat(market), "symbol": symbol.upper(), "limit": lim}, ttl=10)
        out = [Trade(self.name, market, symbol.upper(), int(r["time"]), float(r["price"]), float(r["size"]),
                     "buy" if r.get("side") == "Buy" else "sell", r.get("execId")) for r in res.get("list") or []]
        return sorted(out, key=lambda t: t.ts)

    async def funding(self, symbol: str, limit: int = 50) -> list[FundingRate]:
        self._need("linear", "funding")
        res, _, _ = await self._get("/v5/market/funding/history",
                                    {"category": "linear", "symbol": symbol.upper(), "limit": max(1, min(limit, 200))},
                                    ttl=300)
        return sorted((FundingRate(self.name, symbol.upper(), float(r["fundingRate"]), int(r["fundingRateTimestamp"]))
                       for r in res.get("list") or []), key=lambda f: f.funding_time)

    async def open_interest(self, symbol: str, interval: str = "5min", limit: int = 50) -> list[OpenInterest]:
        self._need("linear", "open_interest")
        if interval not in _OI_INTERVALS:
            raise BadRequest(f"bybit: интервал OI {interval} не поддерживается")
        res, _, _ = await self._get("/v5/market/open-interest",
                                    {"category": "linear", "symbol": symbol.upper(), "intervalTime": interval,
                                     "limit": max(1, min(limit, 200))}, ttl=60)
        return sorted((OpenInterest(self.name, symbol.upper(), int(r["timestamp"]), float(r["openInterest"]))
                       for r in res.get("list") or []), key=lambda o: o.ts)


def tf_code(tf: str) -> str:
    tf_ms(tf)
    return TF[tf]
