"""Управляемые WebSocket-потоки рыночных данных (одно подключение на поток, а не на пользователя).

`ManagedStream`:
- подключение → подписка → чтение сообщений;
- heartbeat: свой ping каждые `ping_interval` с (Bybit требует ~20 с); тишина дольше `stale_after` = разрыв;
- задержка: разница «время биржи в сообщении → время получения»;
- переподключение с экспоненциальным backoff и полным jitter, повторная подписка после восстановления;
- статистика: подключения, разрывы, время восстановления, последняя задержка, счётчик сообщений;
- `is_stale()` — потребитель (Engine) переходит на REST, пока поток не восстановлен.

Парсеры `parse_bybit` / `parse_binance` переводят сообщения в нормализованные модели. Книга заявок Bybit
ведётся по snapshot/delta с контролем номера обновления: при нарушении последовательности книга
сбрасывается и помечается недействительной до нового snapshot (а не «чинится» догадками).
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

from market_data import source_policy
from market_data.models import Candle, Liquidation, OrderBook, Quote, Trade, _fin
from market_data.symbols import split_symbol
from market_data.transport import backoff_delay

log = logging.getLogger("cryptopilot.mde.ws")

_BYBIT_TF = {"1": "1m", "5": "5m", "15": "15m", "60": "1h", "240": "4h", "D": "1d"}


class ConnectionClosed(Exception):
    pass


class AiohttpConn:
    """Обёртка aiohttp WebSocket под минимальный протокол потока (для подмены в тестах)."""

    def __init__(self, session, ws):
        self._s, self._ws = session, ws

    async def send_str(self, s: str) -> None:
        await self._ws.send_str(s)

    async def receive_text(self, timeout: float) -> str:
        import aiohttp
        msg = await self._ws.receive(timeout=timeout)
        if msg.type == aiohttp.WSMsgType.TEXT:
            return msg.data
        if msg.type in (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.CLOSING, aiohttp.WSMsgType.ERROR,
                        aiohttp.WSMsgType.CLOSE):
            raise ConnectionClosed(str(msg.type))
        return ""

    async def close(self) -> None:
        try:
            await self._ws.close()
        finally:
            await self._s.close()


async def aiohttp_connect(url: str) -> AiohttpConn:
    import aiohttp
    s = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=None, sock_connect=10))
    try:
        ws = await s.ws_connect(url, heartbeat=None, autoping=True, max_msg_size=4 * 1024 * 1024)
    except BaseException:
        await s.close()
        raise
    return AiohttpConn(s, ws)


@dataclass
class StreamStats:
    connects: int = 0
    disconnects: int = 0
    messages: int = 0
    parse_errors: int = 0
    last_msg_at: float | None = None
    last_latency_ms: float | None = None
    connected_since: float | None = None
    last_disconnect_at: float | None = None
    last_recovery_sec: float | None = None
    recovery_sec: list = field(default_factory=list)
    last_error: str | None = None

    def snapshot(self) -> dict:
        r = sorted(self.recovery_sec[-50:])
        return {"connects": self.connects, "disconnects": self.disconnects, "messages": self.messages,
                "parse_errors": self.parse_errors, "last_msg_at": self.last_msg_at,
                "last_latency_ms": self.last_latency_ms, "connected_since": self.connected_since,
                "last_recovery_sec": self.last_recovery_sec,
                "recovery_p50_sec": r[len(r) // 2] if r else None, "last_error": self.last_error}


class ManagedStream:
    def __init__(self, name: str, url: str, subscribe: list[str], on_message: Callable[[dict, float], Any],
                 *, ping: Callable[[], str] | None = None, ping_interval: float = 20.0,
                 stale_after: float = 60.0, connect: Callable[[str], Awaitable[Any]] = aiohttp_connect,
                 on_state: Callable[[str, dict], Any] | None = None, max_backoff: float = 60.0,
                 sleep: Callable[[float], Awaitable[None]] = asyncio.sleep):
        self.name, self.url, self.subscribe = name, url, list(subscribe)
        self.on_message, self.ping, self.ping_interval = on_message, ping, ping_interval
        self.stale_after, self._connect, self.on_state = stale_after, connect, on_state
        self.max_backoff, self._sleep = max_backoff, sleep
        self.stats = StreamStats()
        self.connected = False
        self._stop = asyncio.Event()
        self._task: asyncio.Task | None = None

    def is_stale(self, now: float | None = None) -> bool:
        now = time.time() if now is None else now
        return (not self.connected) or self.stats.last_msg_at is None or now - self.stats.last_msg_at > self.stale_after

    def start(self) -> asyncio.Task:
        self._task = asyncio.create_task(self.run(), name=f"ws:{self.name}")
        return self._task

    async def stop(self) -> None:
        self._stop.set()
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass

    def _state(self, state: str, **info) -> None:
        if self.on_state:
            try:
                self.on_state(state, {"stream": self.name, **info})
            except Exception:  # noqa: BLE001 — уведомление не должно ронять поток
                log.exception("on_state")

    async def run(self, max_sessions: int | None = None) -> None:
        attempt, sessions = 0, 0
        src, _, mk = self.name.partition(":")
        while not self._stop.is_set():
            # Source Policy проверяется перед КАЖДЫМ подключением (политика могла быть сужена на ходу).
            ok, why = source_policy.decision(src, "collect", mk or None)
            if not ok:
                self.stats.last_error = f"SOURCE_POLICY: {why}"[:200]
                self._state("disconnected", reason="source_policy", detail=why)
                raise source_policy.PolicyDenied(why)
            sessions += 1
            t_try = time.time()
            conn = None
            try:
                conn = await self._connect(self.url)
                for i in range(0, len(self.subscribe), 10):   # Bybit spot: ≤ 10 аргументов за запрос
                    await conn.send_str(self._sub_msg(self.subscribe[i:i + 10]))
                self.connected = True
                self.stats.connects += 1
                self.stats.connected_since = time.time()
                if self.stats.last_disconnect_at is not None:
                    rec = round(time.time() - self.stats.last_disconnect_at, 3)
                    self.stats.last_recovery_sec = rec
                    self.stats.recovery_sec.append(rec)
                    self.stats.last_disconnect_at = None
                self._state("connected", attempt=attempt, recovery_sec=self.stats.last_recovery_sec)
                attempt = 0
                await self._read_loop(conn)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                self.stats.last_error = f"{type(exc).__name__}: {exc}"[:200]
            finally:
                if conn is not None:
                    try:
                        await conn.close()
                    except Exception:  # noqa: BLE001
                        pass
            if self.connected:
                self.stats.disconnects += 1
                self.stats.last_disconnect_at = time.time()
                self._state("disconnected", error=self.stats.last_error)
            else:
                if self.stats.last_disconnect_at is None:   # время восстановления считаем от первого сбоя
                    self.stats.last_disconnect_at = t_try
                self._state("connect_failed", error=self.stats.last_error, attempt=attempt)
            self.connected = False
            if max_sessions is not None and sessions >= max_sessions:
                return
            if self._stop.is_set():
                return
            await self._sleep(backoff_delay(attempt, base=1.0, cap=self.max_backoff))
            attempt += 1

    def _sub_msg(self, args: list[str]) -> str:
        if "gemini" in self.url:
            return json.dumps({"id": str(int(time.time() * 1000)), "method": "subscribe", "params": args})
        if "binance" in self.url:
            return json.dumps({"method": "SUBSCRIBE", "params": args, "id": int(time.time())})
        return json.dumps({"op": "subscribe", "args": args})

    async def _read_loop(self, conn) -> None:
        next_ping = time.monotonic() + self.ping_interval
        while not self._stop.is_set():
            timeout = max(0.1, min(self.stale_after, next_ping - time.monotonic()))
            try:
                text = await conn.receive_text(timeout)
            except asyncio.TimeoutError:
                text = None
            now_m = time.monotonic()
            if self.ping and now_m >= next_ping:
                await conn.send_str(self.ping())
                next_ping = now_m + self.ping_interval
            if text is None:
                if self.stats.last_msg_at and time.time() - self.stats.last_msg_at > self.stale_after:
                    raise ConnectionClosed(f"нет данных {self.stale_after:.0f} с")
                continue
            if not text:
                continue
            rcv = time.time()
            try:
                msg = json.loads(text)
            except ValueError:
                self.stats.parse_errors += 1
                continue
            self.stats.last_msg_at = rcv
            if not isinstance(msg, dict) or msg.get("op") in ("pong", "subscribe", "ping") or "result" in msg:
                continue
            if "id" in msg and "status" in msg:          # Gemini: ответ на subscribe (а не рыночное событие)
                if msg.get("status") != 200:
                    self.stats.last_error = f"подписка отклонена: {str(msg)[:160]}"
                continue
            self.stats.messages += 1
            data = msg.get("data")
            ts = msg.get("ts") or msg.get("E") or (data.get("E") if isinstance(data, dict) else None)
            if ts:
                ts_ms = float(ts) / 1e6 if float(ts) > 1e15 else float(ts)   # Gemini: наносекунды
                self.stats.last_latency_ms = round(rcv * 1000 - ts_ms, 1)
            try:
                self.on_message(msg, rcv)
            except Exception:  # noqa: BLE001
                self.stats.parse_errors += 1
                log.exception("ws %s: ошибка обработки сообщения", self.name)


def bybit_ping() -> str:
    return json.dumps({"op": "ping"})


# ---------------- парсеры ----------------

class BybitBook:
    """Локальная книга заявок Bybit по snapshot/delta с проверкой последовательности."""

    def __init__(self, market: str, symbol: str):
        self.market, self.symbol = market, symbol
        self.bids: dict[float, float] = {}
        self.asks: dict[float, float] = {}
        self.u: int | None = None
        self.valid = False
        self.ts: int | None = None

    def apply(self, msg: dict) -> bool:
        d = msg.get("data") or {}
        u = d.get("u")
        if msg.get("type") == "snapshot" or u == 1:
            self.bids = {float(p): float(q) for p, q in d.get("b", [])}
            self.asks = {float(p): float(q) for p, q in d.get("a", [])}
            self.valid = True
        elif msg.get("type") == "delta":
            if not self.valid or self.u is None or u is None or u != self.u + 1:
                self.valid = False          # разрыв последовательности — ждём новый snapshot
                self.u = u
                return False
            for side, book in (("b", self.bids), ("a", self.asks)):
                for p, q in d.get(side, []):
                    p, q = float(p), float(q)
                    if q == 0:
                        book.pop(p, None)
                    else:
                        book[p] = q
        self.u, self.ts = u, msg.get("ts")
        return self.valid

    def snapshot(self, depth: int = 50) -> OrderBook | None:
        if not self.valid:
            return None
        return OrderBook("bybit", self.market, self.symbol,
                         sorted(self.bids.items(), key=lambda x: -x[0])[:depth],
                         sorted(self.asks.items(), key=lambda x: x[0])[:depth], exchange_ts=self.ts,
                         update_id=self.u)


def parse_bybit(market: str, msg: dict, rcv: float) -> list:
    """Сообщение Bybit V5 public → список нормализованных объектов (Quote/Trade/Candle/Liquidation)."""
    topic = str(msg.get("topic") or "")
    data = msg.get("data")
    out: list = []
    if topic.startswith("tickers."):
        d = data or {}
        sym = d.get("symbol") or topic.split(".", 1)[1]
        sp = split_symbol(sym) or ("", "")
        pct = _fin(d.get("price24hPcnt"))
        out.append(Quote("bybit", market, sym, sp[0], sp[1], _fin(d.get("lastPrice")), _fin(d.get("bid1Price")),
                         _fin(d.get("ask1Price")), _fin(d.get("volume24h")), _fin(d.get("turnover24h")),
                         None if pct is None else pct * 100, _fin(d.get("highPrice24h")), _fin(d.get("lowPrice24h")),
                         exchange_ts=msg.get("ts"), received_at=rcv, funding_rate=_fin(d.get("fundingRate")),
                         open_interest=_fin(d.get("openInterest")), mark_price=_fin(d.get("markPrice"))))
    elif topic.startswith("publicTrade."):
        for t in data or []:
            out.append(Trade("bybit", market, t["s"], int(t["T"]), float(t["p"]), float(t["v"]),
                             "buy" if t.get("S") == "Buy" else "sell", t.get("i")))
    elif topic.startswith("kline."):
        _, code, sym = topic.split(".", 2)
        tf = _BYBIT_TF.get(code)
        for k in data or []:
            if tf:
                out.append(Candle("bybit", market, sym, tf, int(k["start"]), float(k["open"]), float(k["high"]),
                                  float(k["low"]), float(k["close"]), float(k["volume"]), _fin(k.get("turnover")),
                                  bool(k.get("confirm"))))
    elif topic.startswith("allLiquidation."):
        for x in data or []:
            # S = сторона позиции: "Buy" — ликвидирован лонг (по документации Bybit)
            out.append(Liquidation("bybit", x["s"], int(x["T"]), "long" if x.get("S") == "Buy" else "short",
                                   float(x["v"]), float(x["p"])))
    return out


def parse_binance(market: str, msg: dict, rcv: float) -> list:
    """Сообщение Binance (raw или combined stream) → нормализованные объекты."""
    d = msg.get("data") if "stream" in msg else msg
    if not isinstance(d, dict):
        return []
    e = d.get("e")
    if e == "aggTrade":
        return [Trade("binance", market, d["s"], int(d["T"]), float(d["p"]), float(d["q"]),
                      "sell" if d.get("m") else "buy", str(d.get("a")))]
    if e == "kline":
        k = d["k"]
        return [Candle("binance", market, d["s"], k["i"], int(k["t"]), float(k["o"]), float(k["h"]), float(k["l"]),
                       float(k["c"]), float(k["v"]), _fin(k.get("q")), bool(k.get("x")))]
    if e == "forceOrder":
        o = d["o"]
        # Ордер ликвидации SELL закрывает лонг
        return [Liquidation("binance", o["s"], int(o["T"]), "long" if o.get("S") == "SELL" else "short",
                            float(o["q"]), float(o.get("ap") or o["p"]))]
    if "b" in d and "a" in d and "s" in d and "u" in d and e is None:   # bookTicker
        sp = split_symbol(d["s"]) or ("", "")
        return [Quote("binance", market, d["s"], sp[0], sp[1], None, _fin(d["b"]), _fin(d["a"]), None, None, None,
                      exchange_ts=d.get("E") or d.get("T"), received_at=rcv)]
    return []
