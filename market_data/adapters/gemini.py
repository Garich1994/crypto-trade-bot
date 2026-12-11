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
#: Дополнительные спотовые рынки Gemini для треугольного арбитража внутри площадки (economics/tri_watch.py):
#: кросс-пары к BTC/ETH и USD-рынки их ног. Поток WebSocket по-прежнему только по SYMBOLS.
EXTRA = {"LTCUSD": ("ltcusd", "LTC", "USD"), "LINKUSD": ("linkusd", "LINK", "USD"),
         "ETHBTC": ("ethbtc", "ETH", "BTC"), "SOLBTC": ("solbtc", "SOL", "BTC"), "SOLETH": ("soleth", "SOL", "ETH"),
         "LTCBTC": ("ltcbtc", "LTC", "BTC"), "LINKBTC": ("linkbtc", "LINK", "BTC"),
         "LINKETH": ("linketh", "LINK", "ETH")}


def classify(status: int, body, headers) -> MarketDataError | None:
    if isinstance(body, dict) and body.get("result") == "error":
        return SourceUnavailable(f"gemini: {str(body.get('reason') or '')[:40]} {str(body.get('message') or '')[:100]}")
    return None


def native(symbol: str) -> tuple[str, str, str]:
    s = symbol.upper().replace("/", "").replace("-", "")
    g = SYMBOLS.get(s)
    if g is not None:
        return g, s[:-3], "USD"
    if s in EXTRA:
        return EXTRA[s]
    raise BadRequest(f"gemini: символ {symbol} не поддерживается (доступны {', '.join([*SYMBOLS, *EXTRA])})")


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


# ---------------------------------------------------------------- WebSocket: живые котировки с временем события
import math as _math  # noqa: E402
import time as _time  # noqa: E402

from market_data.errors import DataStale  # noqa: E402

_NATIVE_TO_SYMBOL = {v: k for k, v in SYMBOLS.items()}


def _pos(x) -> float | None:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if _math.isfinite(v) and v > 0 else None


class GeminiLiveQuotes:
    """Постоянный поток wss://ws.gemini.com: {symbol}@bookTicker и {symbol}@trade.

    - время события — поле E (наносекунды), время получения — наше; возраст цены консервативно по старшей метке;
    - последовательность: update id `u` книги и id сделки `t` должны расти; повтор/откат — отбрасывается и считается;
    - некорректные события (нет полей, не число, ≤ 0, bid > ask, неизвестный символ) — отбрасываются и считаются;
    - heartbeat/тишина/переподключение — `ManagedStream` (backoff с jitter, повторная подписка);
    - восстановление состояния: при разрыве все котировки сбрасываются — после переподключения котировка снова
      появится только из нового события (старое состояние не выдаётся за актуальное);
    - Source Policy проверяется перед каждым подключением: поток запускается только в личном режиме владельца.
    """

    def __init__(self, symbols=("BTCUSD", "ETHUSD", "SOLUSD"), *, connect=None, stale_after: float = 30.0,
                 sleep=None):
        from market_data.ws import ManagedStream, aiohttp_connect
        self.symbols = [s.upper() for s in symbols]
        self._n2s = {}
        for s in self.symbols:
            g, b, q = native(s)
            if q != "USD":
                raise BadRequest(f"gemini ws: только рынки к USD ({s})")
            self._n2s[g] = s
        subs = [f"{g}@{k}" for g in self._n2s for k in ("bookTicker", "trade")]
        kw = {"sleep": sleep} if sleep else {}
        self.stream = ManagedStream("gemini:spot", WS_URL, subs, self.on_message, ping=None, ping_interval=3600,
                                    stale_after=stale_after, connect=connect or aiohttp_connect,
                                    on_state=self._on_state, **kw)
        self.quotes: dict[str, Quote] = {}
        self.last_u: dict[str, int] = {}
        self.last_t: dict[str, int] = {}
        self.counters = {"book": 0, "trade": 0, "invalid": 0, "out_of_order": 0, "duplicate_trade": 0,
                         "resets": 0, "unknown": 0}

    # --- обработка событий ---
    def on_message(self, msg: dict, rcv: float) -> None:
        sym = self._n2s.get(str(msg.get("s", "")).lower())
        if "b" in msg and "a" in msg:
            self._book(sym, msg, rcv)
        elif "p" in msg and "q" in msg and "t" in msg:
            self._trade(sym, msg, rcv)
        else:
            self.counters["unknown"] += 1

    def _event_ms(self, msg: dict) -> int | None:
        try:
            e = int(msg.get("E"))
        except (TypeError, ValueError):
            return None
        return e // 1_000_000 if e > 10 ** 15 else (e if e > 10 ** 11 else None)

    def _book(self, sym, msg, rcv) -> None:
        bid, ask, ev = _pos(msg.get("b")), _pos(msg.get("a")), self._event_ms(msg)
        try:
            u = int(msg.get("u"))
        except (TypeError, ValueError):
            u = None
        if sym is None or bid is None or ask is None or ev is None or u is None or bid > ask:
            self.counters["invalid"] += 1
            return
        if u <= self.last_u.get(sym, -1):
            self.counters["out_of_order"] += 1
            return
        self.last_u[sym] = u
        self.counters["book"] += 1
        prev = self.quotes.get(sym)
        last = _pos(msg.get("c")) or (prev.last if prev else None)
        b = sym[:-3]
        ets = ev / 1000.0
        fts = {"bid": min(rcv, ets), "ask": min(rcv, ets)}
        if prev and prev.last is not None and "last" in prev.field_ts and _pos(msg.get("c")) is None:
            fts["last"] = prev.field_ts["last"]
        elif last is not None:
            fts["last"] = min(rcv, ets)
        self.quotes[sym] = Quote(source="gemini", market="spot", symbol=sym, base=b, quote="USD", last=last,
                                 bid=bid, ask=ask, volume_24h=None, quote_volume_24h=None, change_24h_pct=None,
                                 exchange_ts=ev, received_at=rcv, field_ts=fts)

    def _trade(self, sym, msg, rcv) -> None:
        price, qty, ev = _pos(msg.get("p")), _pos(msg.get("q")), self._event_ms(msg)
        try:
            tid = int(msg.get("t"))
        except (TypeError, ValueError):
            tid = None
        if sym is None or price is None or qty is None or ev is None or tid is None:
            self.counters["invalid"] += 1
            return
        if tid <= self.last_t.get(sym, -1):
            self.counters["duplicate_trade"] += 1
            return
        self.last_t[sym] = tid
        self.counters["trade"] += 1
        q = self.quotes.get(sym)
        if q is not None:                    # обновляем только last; bid/ask сохраняют СВОИ метки времени
            q.last = price
            q.field_ts["last"] = min(rcv, ev / 1000.0)

    def _on_state(self, state: str, info: dict) -> None:
        if state in ("disconnected", "connect_failed"):
            if self.quotes:
                self.counters["resets"] += 1
            self.quotes.clear()              # состояние после разрыва не считается актуальным
            self.last_u.clear()
            self.last_t.clear()

    # --- выдача ---
    def quote(self, symbol: str, max_age: float) -> Quote:
        sym = symbol.upper().replace("/", "")
        if self.stream.is_stale():
            raise SourceUnavailable("gemini ws: поток не подключён или молчит — котировка не выдаётся")
        q = self.quotes.get(sym)
        if q is None:
            raise SourceUnavailable(f"gemini ws: нет события книги для {sym} после подключения")
        if max(q.field_age("bid"), q.field_age("ask")) > max_age:
            raise DataStale(f"gemini ws: событие книги {sym} старше {max_age:.0f} с")
        import dataclasses
        return dataclasses.replace(q, field_ts=dict(q.field_ts))   # снимок: поток не меняет выданную котировку

    def status(self) -> dict:
        now = _time.time()
        return {"connected": self.stream.connected, "stale": self.stream.is_stale(), **self.counters,
                "stream": self.stream.stats.snapshot(),
                "age_sec": {s: round(max(q.field_age("bid", now), q.field_age("ask", now)), 2)
                            for s, q in self.quotes.items()}}

    def start(self):
        return self.stream.start()

    async def stop(self) -> None:
        await self.stream.stop()
