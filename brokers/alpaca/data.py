"""Alpaca Market Data (бесплатный план Basic): акции и ETF США, поток IEX.

Честные ограничения, которые адаптер сохраняет в каждом результате:
* бесплатный план даёт в реальном времени только IEX — одну биржу, а не консолидированный рынок США (SIP);
  объёмы и котировки IEX — доля рынка, спред IEX может быть шире национального лучшего;
* `feed=iex` передаётся явно всегда (по умолчанию API использует `sip`, недоступный бесплатно для свежих данных);
* ETF — отдельные инструменты (фонды), а не индекс, металл или нефть: SPY ≠ S&P 500, GLD ≠ спотовое золото,
  USO/BNO/UNG — фонды на фьючерсы (контанго, ролловер), не цена барреля или газа;
* спецификации (торгуемость, дробные лоты, шорт, `borrow_status`) — с торгового хоста paper-api, не с хоста данных.
"""
from __future__ import annotations

import json
import re
import time
from datetime import datetime, timezone

from brokers.alpaca.http import AlpacaHTTP
from brokers.normalize import NormalizedQuote, listing_id

DATA_BASE = "https://data.alpaca.markets"
PAPER_BASE = "https://paper-api.alpaca.markets"
WS_URL = "wss://stream.data.alpaca.markets/v2/iex"
FEED = "iex"
SERVER = "iex"
ADAPTER_VERSION = "alpaca-data-1"
WS_SYMBOL_LIMIT = 30
IEX_NOTE = "IEX — одна биржа, не консолидированный рынок США (SIP недоступен на бесплатном плане)"
TIMEFRAMES = {"1m": ("1Min", 60), "5m": ("5Min", 300), "15m": ("15Min", 900), "1h": ("1Hour", 3600),
              "1d": ("1Day", 86400)}

#: приоритетные инструменты; природа задаётся явно, ETF помечены отдельно
INSTRUMENTS: dict[str, dict] = {
    "NVDA": {"nature": "exchange_stock", "name": "NVIDIA"},
    "AAPL": {"nature": "exchange_stock", "name": "Apple"},
    "TSLA": {"nature": "exchange_stock", "name": "Tesla"},
    "MSFT": {"nature": "exchange_stock", "name": "Microsoft"},
    "AMZN": {"nature": "exchange_stock", "name": "Amazon"},
    "SPY": {"nature": "etf", "name": "SPDR S&P 500 ETF", "tracks": "индекс S&P 500 (фонд, не сам индекс)"},
    "QQQ": {"nature": "etf", "name": "Invesco QQQ", "tracks": "индекс Nasdaq-100 (фонд, не сам индекс)"},
    "DIA": {"nature": "etf", "name": "SPDR Dow Jones ETF", "tracks": "индекс Dow Jones (фонд, не сам индекс)"},
    "GLD": {"nature": "etf", "name": "SPDR Gold Shares", "tracks": "золото в слитках (доля фонда, не спот XAU/USD)"},
    "SLV": {"nature": "etf", "name": "iShares Silver Trust", "tracks": "серебро (доля фонда, не спот XAG/USD)"},
    "USO": {"nature": "etf", "name": "United States Oil Fund", "tracks": "фьючерсы WTI (ролловер, не цена барреля)"},
    "BNO": {"nature": "etf", "name": "United States Brent Oil Fund", "tracks": "фьючерсы Brent (ролловер)"},
    "UNG": {"nature": "etf", "name": "United States Natural Gas Fund", "tracks": "фьючерсы на газ (ролловер)"},
}


_RFC = re.compile(r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.(\d+))?(Z|[+-]\d{2}:\d{2})$")


def ts_ms(rfc3339: str) -> int:
    """RFC-3339 с наносекундами и Z/смещением → миллисекунды UTC."""
    m = _RFC.match(rfc3339.strip())
    if not m:
        raise ValueError(f"время {rfc3339!r} не в формате RFC-3339")
    base, frac, tz = m.groups()
    dt = datetime.fromisoformat(base + ("+00:00" if tz == "Z" else tz))
    return int(dt.timestamp()) * 1000 + int(((frac or "") + "000")[:3])


def normalize_quote(sym: str, q: dict, now_ms: int, last: float | None = None) -> NormalizedQuote:
    meta = INSTRUMENTS.get(sym, {"nature": "unknown"})
    notes = [IEX_NOTE]
    if meta.get("tracks"):
        notes.append(f"ETF: {meta['tracks']}")
    bid, ask = q.get("bp") or None, q.get("ap") or None              # 0 = нет активной заявки
    if bid and ask and ask < bid:                                     # перекрёст на одной площадке — не котировка
        bid = ask = None
        notes.append("перекрёстная котировка IEX отброшена")
    return NormalizedQuote(listing_id(sym, "alpaca", SERVER), "alpaca", SERVER, sym, meta["nature"], bid, ask,
                           last or None, ts_ms(q["t"]), now_ms, "indicative", "realtime", ADAPTER_VERSION, "USD",
                           tuple(notes))


def _iso(ts_s: int | float) -> str:
    return datetime.fromtimestamp(ts_s, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class AlpacaData:
    def __init__(self, http: AlpacaHTTP, *, clock=time.time):
        self.http, self.clock = http, clock

    # ------------------------------------------------------------------ свечи
    def bars(self, symbols, tf: str, start_s: int, end_s: int, *, adjustment: str = "raw",
             max_pages: int = 50) -> dict:
        if tf not in TIMEFRAMES:
            raise ValueError(f"таймфрейм {tf!r} не из {tuple(TIMEFRAMES)}")
        code, sec = TIMEFRAMES[tf]
        syms = [s.upper() for s in ([symbols] if isinstance(symbols, str) else symbols)]
        out: dict[str, list] = {s: [] for s in syms}
        token, pages, now = None, 0, self.clock()
        while True:
            data = self.http.call("GET", f"{DATA_BASE}/v2/stocks/bars", params={
                "symbols": ",".join(syms), "timeframe": code, "start": _iso(start_s), "end": _iso(end_s),
                "limit": 10000, "feed": FEED, "adjustment": adjustment, "sort": "asc", "page_token": token})
            for sym, rows in (data.get("bars") or {}).items():
                for b in rows:
                    t = ts_ms(b["t"])
                    out.setdefault(sym, []).append({"open_time_ms": t, "o": b["o"], "h": b["h"], "l": b["l"],
                                                    "c": b["c"], "v": b["v"], "n": b.get("n"), "vw": b.get("vw"),
                                                    "closed": t / 1000 + sec <= now})
            token, pages = data.get("next_page_token"), pages + 1
            if not token:
                break
            if pages >= max_pages:
                raise RuntimeError(f"свечи: больше {max_pages} страниц — сузьте период")
        return {"feed": FEED, "note": IEX_NOTE, "timeframe": tf, "bars": out}

    # ------------------------------------------------------------------ котировки
    def _quote(self, sym: str, q: dict, last: float | None = None) -> NormalizedQuote:
        return normalize_quote(sym, q, int(self.clock() * 1000), last)

    def latest_quotes(self, symbols) -> dict[str, NormalizedQuote]:
        syms = [s.upper() for s in symbols]
        data = self.http.call("GET", f"{DATA_BASE}/v2/stocks/quotes/latest",
                              params={"symbols": ",".join(syms), "feed": FEED})
        return {s: self._quote(s, q) for s, q in (data.get("quotes") or {}).items()}

    def snapshots(self, symbols) -> dict[str, dict]:
        syms = [s.upper() for s in symbols]
        data = self.http.call("GET", f"{DATA_BASE}/v2/stocks/snapshots",
                              params={"symbols": ",".join(syms), "feed": FEED})
        out = {}
        for s, snap in (data or {}).items():
            if not isinstance(snap, dict):
                continue
            trade = snap.get("latestTrade") or {}
            q = snap.get("latestQuote")
            out[s] = {"quote": self._quote(s, q, trade.get("p")).to_dict() if q else None,
                      "daily": snap.get("dailyBar"), "prev_daily": snap.get("prevDailyBar"),
                      "minute": snap.get("minuteBar"), "feed": FEED}
        return out

    # ------------------------------------------------------------------ спецификации
    def asset(self, symbol: str) -> dict:
        a = self.http.call("GET", f"{PAPER_BASE}/v2/assets/{symbol.upper()}")
        meta = INSTRUMENTS.get(a["symbol"], {})
        nature = meta.get("nature") or ("exchange_stock" if a.get("class") == "us_equity" else "unknown")
        return {"listing_id": listing_id(a["symbol"], "alpaca", SERVER), "symbol": a["symbol"], "name": a.get("name"),
                "nature": nature, "is_etf": nature == "etf", "tracks": meta.get("tracks"), "class": a.get("class"),
                "exchange": a.get("exchange"), "status": a.get("status"), "tradable": a.get("tradable"),
                "fractionable": a.get("fractionable"), "shortable": a.get("shortable"),
                "marginable": a.get("marginable"), "borrow_status": a.get("borrow_status"),
                "attributes": a.get("attributes") or [], "currency": "USD", "contract_size": 1,
                "sessions": "NYSE/Nasdaq 09:30–16:00 ET (основная сессия); расширенные часы — отдельно"}

    def registry(self) -> list[dict]:
        """Реестр приоритетных инструментов со спецификациями; недоступные — с причиной, без выдумок."""
        rows = []
        for sym in INSTRUMENTS:
            try:
                rows.append(self.asset(sym))
            except Exception as e:                    # noqa: BLE001 — сохраняем причину, не прерываем реестр
                rows.append({"symbol": sym, "error": type(e).__name__, "nature": INSTRUMENTS[sym]["nature"]})
        return rows


# ---------------------------------------------------------------------------------------------------- WebSocket
class StreamError(RuntimeError):
    def __init__(self, code: int, msg: str):
        super().__init__(f"{code}: {msg}")
        self.code = code
        #: 406 — превышен лимит подключений: второе подключение не открывать, переподключение без спешки
        self.fatal = code in (402, 405, 406, 409, 410)


class IexStream:
    """Протокол потока IEX без привязки к сетевой библиотеке: сообщения → нормализованные события.

    Порядок: подключение → `auth_message()` (в течение 10 с) → `subscribe_message()` → `feed(text)` для каждого
    входящего кадра. Одно подключение на ключ; не более 30 символов на бесплатном плане.
    """

    def __init__(self, key: str, secret: str, symbols, *, clock=time.time):
        syms = sorted({s.upper() for s in symbols})
        if len(syms) > WS_SYMBOL_LIMIT:
            raise ValueError(f"бесплатный план: не более {WS_SYMBOL_LIMIT} символов в потоке")
        self._key, self._secret, self.symbols, self.clock = key, secret, syms, clock
        self.authenticated = False
        self.subscribed: dict = {}

    def __repr__(self) -> str:
        return f"IexStream(symbols={len(self.symbols)}, keys=***)"

    def auth_message(self) -> str:
        return json.dumps({"action": "auth", "key": self._key, "secret": self._secret})

    def subscribe_message(self) -> str:
        return json.dumps({"action": "subscribe", "quotes": self.symbols, "trades": self.symbols,
                           "bars": self.symbols})

    def feed(self, text: str) -> list[dict]:
        events = []
        for m in json.loads(text):
            t = m.get("T")
            if t == "success":
                self.authenticated = self.authenticated or m.get("msg") == "authenticated"
            elif t == "error":
                raise StreamError(int(m.get("code", 0)), str(m.get("msg", "")))
            elif t == "subscription":
                self.subscribed = {k: v for k, v in m.items() if k != "T"}
            elif t == "q":
                events.append({"type": "quote", "symbol": m["S"],
                               "quote": normalize_quote(m["S"], m, int(self.clock() * 1000))})
            elif t == "t":
                events.append({"type": "trade", "symbol": m["S"], "price": m["p"], "size": m.get("s"),
                               "ts_ms": ts_ms(m["t"]), "feed": FEED})
            elif t in ("b", "u"):
                events.append({"type": "bar" if t == "b" else "bar_update", "symbol": m["S"],
                               "open_time_ms": ts_ms(m["t"]), "o": m["o"], "h": m["h"], "l": m["l"], "c": m["c"],
                               "v": m["v"], "feed": FEED})
        return events


async def run_stream(stream: IexStream, on_events, *, session=None, stop=None, max_backoff_s: int = 300) -> None:
    """Поток через aiohttp с переподключением (экспоненциальная пауза). Фатальные ошибки (406 и др.) — остановка."""
    import asyncio

    import aiohttp

    own = session is None
    session = session or aiohttp.ClientSession()
    backoff = 2
    try:
        while not (stop and stop.is_set()):
            try:
                async with session.ws_connect(WS_URL, heartbeat=30) as ws:
                    await ws.send_str(stream.auth_message())
                    sent_sub = False
                    async for msg in ws:
                        if msg.type != aiohttp.WSMsgType.TEXT:
                            break
                        events = stream.feed(msg.data)
                        if stream.authenticated and not sent_sub:
                            await ws.send_str(stream.subscribe_message())
                            sent_sub, backoff = True, 2
                        if events:
                            on_events(events)
                        if stop and stop.is_set():
                            return
            except StreamError as e:
                if e.fatal:
                    raise
            except (aiohttp.ClientError, asyncio.TimeoutError):
                pass
            stream.authenticated = False
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, max_backoff_s)
    finally:
        if own:
            await session.close()
