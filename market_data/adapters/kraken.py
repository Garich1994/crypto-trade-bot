"""Kraken — публичные рыночные данные (spot), без ключей и без торговых эндпоинтов.

REST: https://api.kraken.com/0/public/* (AssetPairs, Ticker, OHLC, Depth, Trades). Ошибки приходят в теле
(`error: [...]`) при HTTP 200.
Ограничение истории: OHLC отдаёт не более 720 последних интервалов независимо от `since` — глубокая история
у Kraken через этот эндпоинт недоступна (честно возвращаем то, что есть; candles_range не «додумывает»).
Изменение за 24 ч Kraken не даёт (поле `o` — открытие текущих суток UTC), поэтому change_24h_pct = None.
Активы нормализуются (XBT → BTC, XDG → DOGE, префиксы X/Z); USD ≠ USDT.
"""
from __future__ import annotations

from market_data.adapters.base import MarketDataAdapter, NotSupported, mark_closed
from market_data.errors import BadRequest, MarketDataError, RateLimited, SourceUnavailable
from market_data.models import Candle, Instrument, OrderBook, Quote, Trade, _fin, tf_ms
from market_data.symbols import norm_asset
from market_data.transport import SourceTransport

HOSTS = ("https://api.kraken.com",)
INTERVAL = {"1m": 1, "5m": 5, "15m": 15, "1h": 60, "4h": 240, "1d": 1440}
_STATUS = {"online": "trading", "cancel_only": "halted", "post_only": "halted", "limit_only": "halted",
           "reduce_only": "halted", "delisted": "delisted"}
#: Kraken именует некоторые активы иначе; обратное преобразование для запроса пары.
_TO_KRAKEN = {"BTC": "XBT", "DOGE": "XDG"}


def classify(status: int, body, headers) -> MarketDataError | None:
    if not isinstance(body, dict):
        return SourceUnavailable("kraken: неожиданный формат ответа")
    errs = [str(e) for e in body.get("error") or []]
    if not errs:
        return None
    msg = "; ".join(errs)[:160]
    if any("Rate limit" in e or "Too many requests" in e or "Throttled" in e for e in errs):
        return RateLimited(f"kraken: лимит запросов ({msg})", 10.0)
    if any(e.startswith(("EQuery", "EGeneral:Invalid")) for e in errs):
        return BadRequest(f"kraken: {msg}")
    return SourceUnavailable(f"kraken: {msg}")


def _norm(a: str) -> str:
    a = (a or "").upper()
    if len(a) == 4 and a[0] in "XZ" and a not in ("XTZ",) and norm_asset(a) == a:
        a = a[1:]
    return norm_asset(a)


class KrakenAdapter(MarketDataAdapter):
    name = "kraken"
    version = "kraken-rest-0#1"
    capabilities = frozenset({("spot", "instruments"), ("spot", "quote"), ("spot", "candles"),
                              ("spot", "orderbook"), ("spot", "trades")})
    restricted_regions = ()
    max_candles = 720
    rate_limit_note = "публичные эндпоинты: ~1 запрос/с на IP (официально); OHLC — только 720 последних интервалов"

    def __init__(self, transport: SourceTransport | None = None):
        super().__init__(transport or SourceTransport("kraken.spot", HOSTS, capacity=3, rate=0.8,
                                                      classify=classify))
        self._pairs: dict[str, dict] = {}     # BTCUSD → {altname, base, quote, wsname, status}

    async def _pair_map(self) -> dict[str, dict]:
        if not self._pairs:
            await self.instruments("spot")
        return self._pairs

    async def _pair(self, symbol: str) -> tuple[str, str, str]:
        """(altname для запроса, base, quote) по символу CryptoPilot (BTCUSD / XBTUSD / BTC/USD)."""
        s = symbol.upper().replace("/", "").replace("-", "")
        pm = await self._pair_map()
        p = pm.get(s)
        if p is None:
            for k, v in pm.items():
                if v["altname"] == s:
                    p = v
                    break
        if p is None:
            raise BadRequest(f"kraken: неизвестная пара {symbol}")
        return p["altname"], p["base"], p["quote"]

    async def instruments(self, market: str) -> list[Instrument]:
        self._need(market, "instruments")
        body, _ = await self.t.get_json("/0/public/AssetPairs", ttl=3600)
        out = []
        pairs: dict[str, dict] = {}
        for key, p in ((body or {}).get("result") or {}).items():
            if key.endswith(".d"):
                continue                         # «тёмный пул» — не публичный стакан
            ws = str(p.get("wsname") or "")
            if "/" in ws:
                b, q = (norm_asset(x) for x in ws.split("/", 1))
            else:
                b, q = _norm(p.get("base")), _norm(p.get("quote"))
            raw = str(p.get("status") or "online")
            sym = f"{b}{q}"
            pairs[sym] = {"altname": p.get("altname") or key, "base": b, "quote": q, "status": raw}
            out.append(Instrument(source=self.name, market="spot", symbol=sym, base=b, quote=q, kind="spot",
                                  status=_STATUS.get(raw, "unknown"), tick_size=_fin(p.get("tick_size")),
                                  min_qty=_fin(p.get("ordermin")), min_notional=_fin(p.get("costmin")),
                                  raw_status=raw))
        if pairs:
            self._pairs = pairs
        return out

    async def quote(self, market: str, symbol: str, max_age: float | None = None) -> Quote:
        self._need(market, "quote")
        alt, b, q = await self._pair(symbol)
        body, rcv = await self.t.get_json("/0/public/Ticker", {"pair": alt}, ttl=5, max_age=max_age)
        res = (body or {}).get("result") or {}
        if not res:
            raise BadRequest(f"kraken: нет тикера {alt}")
        d = next(iter(res.values()))
        last = _fin((d.get("c") or [None])[0])
        v24 = _fin((d.get("v") or [None, None])[1])
        vwap = _fin((d.get("p") or [None, None])[1])
        return Quote(source=self.name, market="spot", symbol=f"{b}{q}", base=b, quote=q, last=last,
                     bid=_fin((d.get("b") or [None])[0]), ask=_fin((d.get("a") or [None])[0]), volume_24h=v24,
                     quote_volume_24h=(v24 * vwap if v24 is not None and vwap else None), change_24h_pct=None,
                     high_24h=_fin((d.get("h") or [None, None])[1]), low_24h=_fin((d.get("l") or [None, None])[1]),
                     exchange_ts=None, received_at=rcv)

    async def candles(self, market: str, symbol: str, tf: str, limit: int = 200,
                      start_ms: int | None = None, end_ms: int | None = None) -> list[Candle]:
        self._need(market, "candles")
        iv = INTERVAL.get(tf)
        if iv is None:
            raise NotSupported(f"kraken: таймфрейм {tf} не поддерживается")
        alt, b, q = await self._pair(symbol)
        params: dict = {"pair": alt, "interval": iv}
        if start_ms is not None:
            params["since"] = int(start_ms // 1000) - 1
        body, rcv = await self.t.get_json("/0/public/OHLC", params, ttl=30)
        res = (body or {}).get("result") or {}
        rows = next((v for k, v in res.items() if k != "last"), [])
        ref = int(rcv * 1000)
        step = tf_ms(tf)
        out = []
        for r in rows:
            # [time(сек), open, high, low, close, vwap, volume, count]
            ot = int(r[0]) * 1000
            o, h, lo, c, vw, v = (_fin(x) for x in r[1:7])
            if None in (o, h, lo, c, v) or ot % step:
                continue
            if start_ms is not None and ot < start_ms or end_ms is not None and ot > end_ms:
                continue
            out.append(Candle(self.name, "spot", f"{b}{q}", tf, ot, o, h, lo, c, v,
                              (v * vw if vw else None), mark_closed(ot, tf, ref)))
        out.sort(key=lambda x: x.open_time)
        return out[-max(1, min(int(limit), self.max_candles)):]

    async def candles_range(self, market: str, symbol: str, tf: str, start_ms: int, end_ms: int) -> list[Candle]:
        """Kraken не отдаёт историю глубже 720 интервалов: один запрос, без перебора окон."""
        rows = await self.candles(market, symbol, tf, limit=self.max_candles, start_ms=start_ms, end_ms=end_ms - 1)
        return [c for c in rows if start_ms <= c.open_time < end_ms]

    async def orderbook(self, market: str, symbol: str, depth: int = 50) -> OrderBook:
        self._need(market, "orderbook")
        alt, b, q = await self._pair(symbol)
        body, rcv = await self.t.get_json("/0/public/Depth", {"pair": alt, "count": max(1, min(depth, 500))}, ttl=2)
        d = next(iter(((body or {}).get("result") or {"": {}}).values()))
        return OrderBook(self.name, "spot", f"{b}{q}", [(float(p), float(v)) for p, v, *_ in d.get("bids", [])],
                         [(float(p), float(v)) for p, v, *_ in d.get("asks", [])], exchange_ts=None, received_at=rcv)

    async def trades(self, market: str, symbol: str, limit: int = 500) -> list[Trade]:
        self._need(market, "trades")
        alt, b, q = await self._pair(symbol)
        body, _ = await self.t.get_json("/0/public/Trades", {"pair": alt, "count": max(1, min(limit, 1000))}, ttl=10)
        res = (body or {}).get("result") or {}
        rows = next((v for k, v in res.items() if k != "last"), [])
        # [price, volume, time(сек, дробн.), side b/s (агрессор), type, misc, trade_id]
        return [Trade(self.name, "spot", f"{b}{q}", int(float(r[2]) * 1000), float(r[0]), float(r[1]),
                      "buy" if r[3] == "b" else "sell", str(r[6]) if len(r) > 6 else None) for r in rows]
