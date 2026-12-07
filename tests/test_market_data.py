"""Тесты Market Data Engine (Phase 03). Полностью изолированы: без сети, временные БД, фиктивные ответы бирж.

Покрывают: нормализацию инструментов и свечей, USD/USDT/USDC, отказ и восстановление источника, WebSocket
reconnect, устаревшие котировки, пропуски/дубли/некорректные данные, лимиты API, переключение источников,
защиту от look-ahead, согласованность графиков и аналитики, совместимость с Safety Engine, события.
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import tempfile
import time
import unittest
from unittest import mock

from tests.helpers import fresh_env  # noqa: F401 — изоляция окружения до импорта проекта

from market_data import transport as tr
from market_data.adapters.base import MarketDataAdapter, NotSupported
from market_data.adapters.binance import BinanceAdapter
from market_data.adapters.bybit import BybitAdapter, classify
from market_data.engine import MarketDataEngine, set_engine
from market_data.errors import (BadRequest, DataStale, RateLimited, SourceRestricted, SourceUnavailable,
                                StorageLimit)
from market_data.events import EventBus
from market_data.history import HistoryStore, chronological_splits, sync
from market_data.models import Candle, Instrument, Quote, now_ms, tf_ms
from market_data.quality import check_candles, check_divergence, check_quote
from market_data.symbols import comparable, norm_asset, quote_kind, split_symbol
from market_data.universe import Universe
from market_data.ws import BybitBook, ConnectionClosed, ManagedStream, parse_binance, parse_bybit

H = 3_600_000


def run(coro):
    return asyncio.run(coro)


# ---------------- фиктивный HTTP ----------------

class FakeResp:
    def __init__(self, status=200, body=None, headers=None, exc=None):
        self.status, self.body, self.headers, self.exc = status, body, headers or {}, exc

    async def __aenter__(self):
        await asyncio.sleep(0)          # как у настоящей сети: ответ приходит не мгновенно
        if self.exc:
            raise self.exc
        return self

    async def __aexit__(self, *a):
        return False

    async def json(self, content_type=None):
        if isinstance(self.body, (dict, list)):
            return self.body
        raise ValueError("not json")

    async def text(self):
        return self.body if isinstance(self.body, str) else json.dumps(self.body)


class FakeSession:
    def __init__(self, handler):
        self.handler, self.calls, self.closed = handler, [], False

    def get(self, url, params=None):
        self.calls.append((url, dict(params or {})))
        return self.handler(url, dict(params or {}))

    async def close(self):
        self.closed = True


def transport(handler, name="t", hosts=("https://a",), **kw):
    sess = FakeSession(handler)
    kw.setdefault("capacity", 1000)
    kw.setdefault("rate", 1000)
    kw.setdefault("retries", 1)
    t = tr.SourceTransport(name, hosts, session_factory=lambda: sess, **kw)
    return t, sess


def no_backoff():
    return mock.patch.object(tr, "backoff_delay", lambda *a, **k: 0.0)


# ---------------- фиктивный адаптер для движка ----------------

class FakeAdapter(MarketDataAdapter):
    capabilities = frozenset({("spot", "quote"), ("spot", "candles"), ("linear", "quote")})

    def __init__(self, name, quotes=None, error=None, candles=None):
        self.name = name
        self.version = f"{name}-fake#1"
        self._quotes, self._error, self._candles = quotes or {}, error, candles or []
        self.t, _ = transport(lambda u, p: FakeResp(200, {}), name=name)
        self.quote_calls = 0

    async def quote(self, market, symbol, max_age=None):
        self.quote_calls += 1
        if self._error:
            raise self._error
        if symbol not in self._quotes:
            raise BadRequest("нет символа")
        return self._quotes[symbol]

    async def candles(self, market, symbol, tf, limit=200, start_ms=None, end_ms=None):
        step = tf_ms(tf)
        out = [c for c in self._candles if (start_ms is None or c.open_time >= start_ms)
               and (end_ms is None or c.open_time <= end_ms)]
        return out[:limit]


def q(source, symbol="BTCUSDT", last=80000.0, bid=79999.0, ask=80001.0, age=0.0, quote="USDT", market="spot"):
    t = time.time() - age
    return Quote(source, market, symbol, "BTC", quote, last, bid, ask, 10.0, 800000.0, 1.0,
                 exchange_ts=int(t * 1000), received_at=t)


def candle(t, o=100.0, h=101.0, l=99.0, c=100.5, v=10.0, closed=True, tf="1h", source="fake", sym="BTCUSDT"):
    return Candle(source, "spot", sym, tf, t, o, h, l, c, v, v * c, closed)


# Механика движка проверяется на РАЗРЕШАЮЩЕЙ тестовой политике; реальная политика источников —
# в tests/test_source_policy.py.
from market_data import source_policy as _sp  # noqa: E402

_PERMISSIVE = [_sp.SourcePolicy(source=s, status="approved", permissions=frozenset(_sp.PURPOSES),
                                markets=frozenset({"spot", "linear"}), basis="тест")
               for s in ("binance", "bybit", "fake", "src", "a", "b", "t", "coinbase", "kraken")]
_OVERRIDE = None
_LEGACY = None


def setUpModule():
    # Также разрешающая подмена production-политики фасада (`core/data_policy.py`): её реальные запреты
    # (показ и эталон Binance отключены) проверяются в tests/test_data_policy.py.
    global _OVERRIDE, _LEGACY
    from core import data_policy
    _OVERRIDE = _sp.override(*_PERMISSIVE, replace=True)
    _OVERRIDE.__enter__()
    _LEGACY = data_policy.override(data_policy.permissive_for_tests())
    _LEGACY.__enter__()


def tearDownModule():
    _LEGACY.__exit__(None, None, None)
    _OVERRIDE.__exit__(None, None, None)


# =====================================================================

class SymbolTests(unittest.TestCase):
    def test_usd_usdt_usdc_are_distinct(self):
        self.assertEqual(split_symbol("BTCUSDT"), ("BTC", "USDT"))
        self.assertEqual(split_symbol("BTCUSDC"), ("BTC", "USDC"))
        self.assertEqual(split_symbol("BTC-USD"), ("BTC", "USD"))
        self.assertEqual(quote_kind("USD"), "fiat")
        self.assertEqual(quote_kind("USDT"), "stablecoin")
        a = Instrument("binance", "spot", "BTCUSDT", "BTC", "USDT", "spot", "trading")
        b = Instrument("coinbase", "spot", "BTC-USD", "BTC", "USD", "spot", "trading")
        c = Instrument("binance", "spot", "BTCUSDC", "BTC", "USDC", "spot", "trading")
        self.assertFalse(comparable(a, b)[0])
        self.assertFalse(comparable(a, c)[0])
        ok, why = comparable(a, b, allow_cross_quote=True)
        self.assertTrue(ok)
        self.assertIn("поправка", why)

    def test_aliases(self):
        self.assertEqual(norm_asset("XBT"), "BTC")
        self.assertEqual(norm_asset("zusd"), "USD")
        self.assertIsNone(split_symbol("XYZ"))  # не угадываем


class NormalizationTests(unittest.TestCase):
    def test_binance_instruments(self):
        body = {"symbols": [
            {"symbol": "BTCUSDT", "status": "TRADING", "baseAsset": "BTC", "quoteAsset": "USDT", "filters": [
                {"filterType": "PRICE_FILTER", "tickSize": "0.01"},
                {"filterType": "LOT_SIZE", "stepSize": "0.00001", "minQty": "0.00001"},
                {"filterType": "NOTIONAL", "minNotional": "5"}]},
            {"symbol": "OLDUSDT", "status": "BREAK", "baseAsset": "OLD", "quoteAsset": "USDT", "filters": []}]}
        t, _ = transport(lambda u, p: FakeResp(200, body))
        ad = BinanceAdapter(spot=t)
        ins = run(ad.instruments("spot"))
        self.assertEqual(ins[0].tick_size, 0.01)
        self.assertEqual(ins[0].min_notional, 5.0)
        self.assertEqual(ins[0].status, "trading")
        self.assertEqual(ins[1].status, "halted")
        self.assertEqual(ins[1].raw_status, "BREAK")

    def test_bybit_instruments_paginated(self):
        pages = {"": {"retCode": 0, "result": {"list": [
            {"symbol": "BTCUSDT", "baseCoin": "BTC", "quoteCoin": "USDT", "status": "Trading",
             "contractType": "LinearPerpetual", "settleCoin": "USDT",
             "lotSizeFilter": {"qtyStep": "0.001", "minOrderQty": "0.001", "minNotionalValue": "5"},
             "priceFilter": {"tickSize": "0.10"}}], "nextPageCursor": "p2"}},
                 "p2": {"retCode": 0, "result": {"list": [
                     {"symbol": "ETHUSDC", "baseCoin": "ETH", "quoteCoin": "USDC", "status": "PreLaunch",
                      "contractType": "LinearFutures", "lotSizeFilter": {}, "priceFilter": {}}], "nextPageCursor": ""}}}
        t, sess = transport(lambda u, p: FakeResp(200, pages[p.get("cursor", "")]), classify=classify)
        ins = run(BybitAdapter(t).instruments("linear"))
        self.assertEqual([i.symbol for i in ins], ["BTCUSDT", "ETHUSDC"])
        self.assertEqual(ins[0].kind, "perpetual")
        self.assertEqual(ins[0].step_size, 0.001)
        self.assertEqual(ins[1].quote, "USDC")
        self.assertEqual(ins[1].status, "pre_trading")
        self.assertEqual(len(sess.calls), 2)

    def test_bybit_candles_sorted_and_closed_flags(self):
        now = now_ms()
        cur = now - now % H
        rows = [[str(cur), "3", "4", "2", "3.5", "10", "35"],           # текущая — незакрыта
                [str(cur - H), "2", "3", "1", "3", "10", "30"],
                [str(cur - 2 * H), "1", "2", "0.5", "2", "10", "20"]]
        t, _ = transport(lambda u, p: FakeResp(200, {"retCode": 0, "time": now, "result": {"list": rows}}),
                         classify=classify)
        cs = run(BybitAdapter(t).candles("spot", "BTCUSDT", "1h", 3))
        self.assertEqual([c.open_time for c in cs], [cur - 2 * H, cur - H, cur])
        self.assertEqual([c.closed for c in cs], [True, True, False])
        self.assertEqual(cs[0].quote_volume, 20.0)

    def test_binance_candles_and_compat_row(self):
        now = now_ms()
        cur = now - now % H
        rows = [[cur - H, "1", "2", "0.5", "1.5", "10", cur - 1, "15"], [cur, "1.5", "2", "1", "1.8", "5", cur + H - 1, "9"]]
        t, _ = transport(lambda u, p: FakeResp(200, rows))
        cs = run(BinanceAdapter(spot=t).candles("spot", "BTCUSDT", "1h", 2))
        self.assertEqual([c.closed for c in cs], [True, False])
        self.assertEqual(cs[0].row()[:6], [cur - H, "1.0", "2.0", "0.5", "1.5", "10.0"])

    def test_bybit_quote_percent_normalized(self):
        body = {"retCode": 0, "time": now_ms(), "result": {"list": [{
            "symbol": "BTCUSDT", "lastPrice": "80000", "bid1Price": "79999", "ask1Price": "80001",
            "price24hPcnt": "0.0123", "volume24h": "100", "turnover24h": "8000000",
            "fundingRate": "0.0001", "openInterest": "5000", "markPrice": "80002"}]}}
        t, _ = transport(lambda u, p: FakeResp(200, body), classify=classify)
        qt = run(BybitAdapter(t).quote("linear", "BTCUSDT"))
        self.assertAlmostEqual(qt.change_24h_pct, 1.23)
        self.assertEqual(qt.funding_rate, 0.0001)
        self.assertEqual(qt.open_interest, 5000.0)
        self.assertEqual((qt.base, qt.quote), ("BTC", "USDT"))

    def test_not_supported_is_explicit(self):
        t, _ = transport(lambda u, p: FakeResp(200, {}))
        ad = BinanceAdapter(spot=t, linear=t)
        with self.assertRaises(NotSupported):
            run(ad.quotes("linear"))           # список всех тикеров USDT-M через этот адаптер не реализован
        with self.assertRaises(NotSupported):
            run(FakeAdapter("x").funding("BTCUSDT"))


class TransportTests(unittest.TestCase):
    def test_single_flight_dedup_and_cache(self):
        async def go():
            calls = []

            def handler(u, p):
                calls.append(1)
                return FakeResp(200, [[1, "1"]])
            t, sess = transport(handler)
            res = await asyncio.gather(*(t.get_json("/k", {"s": "X"}, ttl=60) for _ in range(20)))
            again = await t.get_json("/k", {"s": "X"}, ttl=60)
            return res, again, len(sess.calls), t.stats
        res, again, n, st = run(go())
        self.assertEqual(n, 1)
        self.assertTrue(all(r[0] == res[0][0] for r in res))
        self.assertEqual(again[0], res[0][0])
        self.assertEqual(st.dedup_hits, 19)
        self.assertEqual(st.cache_hits, 1)

    def test_no_cache_context_keeps_cache_empty(self):
        """Постраничная загрузка истории не кладёт страницы в кэш (иначе — гигабайты памяти при наполнении)."""
        from market_data.transport import no_cache

        async def go():
            t, sess = transport(lambda u, p: FakeResp(200, [[1, "1"]]))
            with no_cache():
                await t.get_json("/k", {"s": "A"}, ttl=60)
                await t.get_json("/k", {"s": "B"}, ttl=60)
            inside = len(t._cache)
            await t.get_json("/k", {"s": "C"}, ttl=60)      # вне контекста кэш работает как раньше
            return inside, len(t._cache)
        self.assertEqual(run(go()), (0, 1))

    def test_max_age_bypasses_old_cache(self):
        async def go():
            t, sess = transport(lambda u, p: FakeResp(200, {"x": 1}))
            await t.get_json("/q", ttl=60)
            key = ("/q", ())
            exp, rcv, body = t._cache[key]
            t._cache[key] = (exp, rcv - 100, body)        # кэш «постарел» на 100 с
            await t.get_json("/q", ttl=60, max_age=30)
            return len(sess.calls)
        self.assertEqual(run(go()), 2)

    def test_network_outage_retries_then_breaker(self):
        import aiohttp

        async def go():
            t, sess = transport(lambda u, p: FakeResp(exc=aiohttp.ClientConnectionError("down")),
                                retries=1, breaker_threshold=2, breaker_cooldown=60)
            for _ in range(2):
                with self.assertRaises(SourceUnavailable):
                    await t.get_json("/x")
            n = len(sess.calls)
            with self.assertRaises(SourceUnavailable) as cm:   # предохранитель: без похода в сеть
                await t.get_json("/x")
            return n, len(sess.calls), str(cm.exception), t.paused_for()
        with no_backoff():
            n, n2, msg, paused = run(go())
        self.assertEqual(n, 4)            # 2 вызова × (1 попытка + 1 повтор)
        self.assertEqual(n2, n)
        self.assertIn("паузе", msg)
        self.assertGreater(paused, 50)

    def test_recovery_after_outage(self):
        import aiohttp
        state = {"down": True}

        def handler(u, p):
            return FakeResp(exc=aiohttp.ClientConnectionError()) if state["down"] else FakeResp(200, {"ok": 1})

        async def go():
            t, _ = transport(handler, retries=0, breaker_threshold=100)
            with self.assertRaises(SourceUnavailable):
                await t.get_json("/x")
            state["down"] = False
            body, _ = await t.get_json("/x")
            return body, t.stats.last_ok_at
        with no_backoff():
            body, ok_at = run(go())
        self.assertEqual(body, {"ok": 1})
        self.assertIsNotNone(ok_at)

    def test_rate_limit_pauses_source(self):
        async def go():
            t, sess = transport(lambda u, p: FakeResp(429, {"msg": "Too many requests"}, {"Retry-After": "120"}))
            with self.assertRaises(RateLimited) as cm:
                await t.get_json("/x")
            with self.assertRaises(SourceUnavailable):
                await t.get_json("/y")
            return cm.exception.retry_after, len(sess.calls), t.paused_for()
        ra, calls, paused = run(go())
        self.assertEqual(ra, 120.0)
        self.assertEqual(calls, 1)            # во время паузы биржу не трогаем
        self.assertGreater(paused, 100)

    def test_bybit_ret_code_rate_limit_and_bad_request(self):
        self.assertIsInstance(classify(200, {"retCode": 10006, "retMsg": "Too many visits!"}, {}), RateLimited)
        self.assertIsInstance(classify(200, {"retCode": 10001, "retMsg": "params error"}, {}), BadRequest)
        self.assertIsNone(classify(200, {"retCode": 0, "result": {}}, {}))

    def test_bybit_ip_ban_403_too_frequent(self):
        async def go():
            t, _ = transport(lambda u, p: FakeResp(403, "access too frequent"), classify=classify)
            with self.assertRaises(RateLimited) as cm:
                await t.get_json("/x")
            return cm.exception.retry_after
        self.assertEqual(run(go()), 600.0)    # документация Bybit: бан ~10 минут

    def test_geo_restriction_not_bypassed(self):
        async def go():
            hits = []

            def handler(u, p):
                hits.append(u)
                if u.startswith("https://main"):
                    return FakeResp(451, {"code": 0, "msg": "Service unavailable from a restricted location"})
                return FakeResp(200, {"ok": True})
            t, _ = transport(handler, hosts=("https://main", "https://mirror"))
            errs = []
            for path in ("/x", "/y"):
                try:
                    await t.get_json(path)
                except SourceRestricted as exc:
                    errs.append(exc)
            return errs, hits, t.stats.restricted_hosts
        errs, hits, restricted = run(go())
        # Phase 04.1: ответ «недоступно из региона» окончателен — зеркала не перебираются, повторов нет.
        self.assertEqual(len(errs), 2)
        self.assertEqual(hits, ["https://main/x"])
        self.assertEqual(restricted, {"https://main"})

    def test_cloudfront_403_is_restricted(self):
        async def go():
            t, sess = transport(lambda u, p: FakeResp(403, "The Amazon CloudFront distribution is configured to "
                                                           "block access from your country."), classify=classify)
            with self.assertRaises(SourceRestricted):
                await t.get_json("/x")
            return len(sess.calls)
        self.assertEqual(run(go()), 1)

    def test_bad_request_not_retried(self):
        async def go():
            t, sess = transport(lambda u, p: FakeResp(400, {"code": -1121, "msg": "Invalid symbol."}))
            with self.assertRaises(BadRequest):
                await t.get_json("/x")
            return len(sess.calls)
        self.assertEqual(run(go()), 1)

    def test_token_bucket_limits_rate(self):
        async def go():
            b = tr.TokenBucket(capacity=2, rate=20)
            t0 = time.monotonic()
            for _ in range(6):
                await b.acquire(1)
            return time.monotonic() - t0
        self.assertGreaterEqual(run(go()), 0.18)   # 4 токена сверх всплеска при 20/с ≈ 0.2 с

    def test_backoff_jitter_bounds(self):
        vals = [tr.backoff_delay(3, base=0.5, cap=30) for _ in range(200)]
        self.assertTrue(all(0 <= v <= 4.0 for v in vals))
        self.assertGreater(len(set(vals)), 100)
        self.assertLessEqual(tr.backoff_delay(20, base=1, cap=30, rnd=lambda: 1.0), 30)


class WebSocketTests(unittest.TestCase):
    def test_reconnect_resubscribe_and_recovery(self):
        sent_per_conn: list[list[str]] = []
        script = ["fail", "drop", "ok"]

        class Conn:
            def __init__(self, mode):
                self.mode, self.sent, self.n = mode, [], 0
                sent_per_conn.append(self.sent)

            async def send_str(self, s):
                self.sent.append(s)

            async def receive_text(self, timeout):
                self.n += 1
                if self.mode == "drop" and self.n > 1:
                    raise ConnectionClosed("drop")
                if self.mode == "ok" and self.n > 3:
                    stream._stop.set()
                    raise ConnectionClosed("end")
                return json.dumps({"topic": "tickers.BTCUSDT", "ts": now_ms(), "type": "snapshot",
                                   "data": {"symbol": "BTCUSDT", "lastPrice": "80000"}})

            async def close(self):
                pass

        async def connect(url):
            mode = script.pop(0)
            if mode == "fail":
                raise OSError("connect refused")
            return Conn(mode)

        got = []
        states = []

        async def nosleep(_):
            return None

        stream = ManagedStream("bybit:spot", "wss://x", ["tickers.BTCUSDT"],
                               lambda m, r: got.extend(parse_bybit("spot", m, r)), ping=lambda: '{"op":"ping"}',
                               ping_interval=0.0, connect=connect, sleep=nosleep,
                               on_state=lambda s, i: states.append(s))
        run(stream.run(max_sessions=3))
        self.assertEqual(stream.stats.connects, 2)
        self.assertEqual(stream.stats.disconnects, 2)
        self.assertEqual(states[:3], ["connect_failed", "connected", "disconnected"])
        # Подписка заново после каждого подключения
        self.assertTrue(all(any('"subscribe"' in s for s in sent) for sent in sent_per_conn))
        self.assertTrue(any('"ping"' in s for s in sent_per_conn[0]))
        self.assertEqual(len(stream.stats.recovery_sec), 2)
        self.assertTrue(got and got[0].last == 80000.0)
        self.assertTrue(stream.is_stale())         # поток остановлен — потребитель должен идти в REST

    def test_bybit_parsers(self):
        r = time.time()
        trades = parse_bybit("linear", {"topic": "publicTrade.BTCUSDT", "data": [
            {"T": 1, "s": "BTCUSDT", "S": "Sell", "v": "0.5", "p": "80000", "i": "t1"}]}, r)
        self.assertEqual(trades[0].taker_side, "sell")
        k = parse_bybit("spot", {"topic": "kline.60.BTCUSDT", "data": [
            {"start": 0, "open": "1", "high": "2", "low": "0.5", "close": "1.5", "volume": "3", "turnover": "4",
             "confirm": False}]}, r)
        self.assertEqual((k[0].tf, k[0].closed), ("1h", False))
        liq = parse_bybit("linear", {"topic": "allLiquidation.BTCUSDT", "data": [
            {"T": 5, "s": "BTCUSDT", "S": "Buy", "v": "0.1", "p": "79000"}]}, r)
        self.assertEqual(liq[0].side, "long")     # S=Buy — ликвидирован лонг (документация Bybit)

    def test_binance_parsers(self):
        r = time.time()
        k = parse_binance("spot", {"stream": "btcusdt@kline_1h", "data": {"e": "kline", "s": "BTCUSDT", "k": {
            "t": 0, "i": "1h", "o": "1", "h": "2", "l": "0.5", "c": "1.5", "v": "3", "q": "4", "x": True}}}, r)
        self.assertTrue(k[0].closed)
        t = parse_binance("spot", {"e": "aggTrade", "s": "BTCUSDT", "T": 1, "p": "1", "q": "2", "m": True, "a": 7}, r)
        self.assertEqual(t[0].taker_side, "sell")

    def test_orderbook_sequence_gap_invalidates(self):
        b = BybitBook("linear", "BTCUSDT")
        self.assertTrue(b.apply({"type": "snapshot", "ts": 1, "data": {"b": [["100", "1"]], "a": [["101", "2"]], "u": 10}}))
        self.assertTrue(b.apply({"type": "delta", "ts": 2, "data": {"b": [["100", "0"], ["99", "3"]], "a": [], "u": 11}}))
        self.assertEqual(b.snapshot().bids, [(99.0, 3.0)])
        self.assertFalse(b.apply({"type": "delta", "ts": 3, "data": {"b": [], "a": [], "u": 13}}))  # пропуск u=12
        self.assertIsNone(b.snapshot())
        self.assertTrue(b.apply({"type": "snapshot", "ts": 4, "data": {"b": [["98", "1"]], "a": [["99", "1"]], "u": 20}}))
        self.assertIsNotNone(b.snapshot())


class QualityTests(unittest.TestCase):
    def test_gaps_duplicates_invalid_and_anomaly_kept(self):
        base = 1_700_000_000_000 - 1_700_000_000_000 % H
        cs = [candle(base + i * H, c=100 + (i % 3) * 0.1) for i in range(30)]
        cs[10] = candle(base + 10 * H, o=100, h=99, l=98, c=100)          # high < open
        cs.append(candle(base + 5 * H))                                     # дубль
        del cs[20]                                                          # пропуск
        cs[25] = candle(base + 26 * H, o=100, h=150, l=99, c=149)           # аномальный скачок
        rep = check_candles(cs, "1h", now=base + 100 * H)
        codes = {i.code for i in rep.issues}
        self.assertTrue({"INVALID_OHLC", "DUPLICATE", "GAP", "ANOMALY_JUMP"} <= codes)
        self.assertEqual(rep.status, "rejected")
        self.assertIn("не является вероятностью", rep.to_dict()["note"])

    def test_future_and_misaligned_timestamps(self):
        now = now_ms()
        rep = check_candles([candle(now - now % H + 2 * H), candle(now - now % H - H + 7)], "1h", now=now)
        codes = {i.code for i in rep.issues}
        self.assertIn("FUTURE_TS", codes)
        self.assertIn("MISALIGNED_TS", codes)

    def test_quote_checks(self):
        self.assertEqual(check_quote(q("b", age=0.5), max_age=60).status, "ok")
        self.assertIn("STALE", {i.code for i in check_quote(q("b", age=120), max_age=60).issues})
        crossed = q("b", bid=80010, ask=80000)
        self.assertEqual(check_quote(crossed, max_age=60).status, "rejected")
        wide = q("b", bid=70000, ask=90000)
        self.assertIn("WIDE_SPREAD", {i.code for i in check_quote(wide, max_age=60).issues})

    def test_divergence_only_within_same_quote(self):
        rep = check_divergence([q("binance", last=80000), q("bybit", last=80800), q("coinbase", last=70000, quote="USD")],
                               max_pct=0.5)
        codes = [i.code for i in rep.issues]
        self.assertIn("DIVERGENCE", codes)
        self.assertIn("NOT_COMPARABLE", codes)
        self.assertTrue(all(p["quote"] == "USDT" for p in rep.stats["pairs"]))   # USD с USDT не сравнивался


class HistoryTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="mde-")
        self.store = HistoryStore(os.path.join(self.dir, "md.db"))

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_unclosed_never_stored_and_duplicates_ignored(self):
        base = 1_700_000_000_000 - 1_700_000_000_000 % H
        r1 = self.store.write([candle(base), candle(base + H), candle(base + 2 * H, closed=False)], "v1")
        self.assertEqual((r1["new"], r1["unclosed_skipped"]), (2, 1))
        r2 = self.store.write([candle(base), candle(base + H, c=100.9)], "v1")   # повтор + изменённая биржей свеча
        self.assertEqual((r2["new"], r2["conflicts"]), (0, 1))
        rows = self.store.query("fake", "spot", "BTCUSDT", "1h")
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[1].close, 100.5)          # сохранено первое значение (воспроизводимость)

    def test_invalid_rejected_not_stored(self):
        base = 1_700_000_000_000 - 1_700_000_000_000 % H
        r = self.store.write([candle(base), candle(base + H, h=1, l=200)], "v1")
        self.assertEqual((r["new"], r["rejected"]), (1, 1))

    def test_point_in_time_no_lookahead(self):
        base = 1_700_000_000_000 - 1_700_000_000_000 % H
        self.store.write([candle(base + i * H) for i in range(10)], "v1")
        as_of = base + 5 * H + 1800_000        # середина 6-й свечи
        rows = self.store.query("fake", "spot", "BTCUSDT", "1h", as_of_ms=as_of)
        self.assertEqual(len(rows), 5)          # свеча base+5H ещё не закрыта к as_of
        self.assertTrue(all(r.close_time <= as_of for r in rows))

    def test_snapshot_reproducible_and_tamper_detected(self):
        base = 1_700_000_000_000 - 1_700_000_000_000 % H
        self.store.write([candle(base + i * H) for i in range(10)], "v1")
        bus = EventBus()
        snap = self.store.create_snapshot("fake", "spot", "BTCUSDT", "1h", base, base + 10 * H, as_of_ms=base + 20 * H,
                                          purpose="test", bus=bus, requested_by="strategy_lab.test")
        self.assertEqual(snap["rows"], 10)
        self.assertEqual(len(self.store.load_snapshot(snap["dataset_id"])), 10)
        self.assertEqual(bus.recent(etype="handoff.sent")[0]["handoff"]["payload_ref"], f"dataset:{snap['dataset_id']}")
        with self.store._db() as con:
            con.execute("UPDATE candles SET close=1 WHERE open_time=?", (base,))
        with self.assertRaises(ValueError):
            self.store.load_snapshot(snap["dataset_id"])

    def test_chronological_splits_with_embargo(self):
        s = chronological_splits(0, 1000 * H, "1h", train=0.6, validation=0.2, embargo_bars=24)
        self.assertEqual(s["train"], (0, 600 * H))
        self.assertEqual(s["validation"][0], 624 * H)
        self.assertLess(s["train"][1], s["validation"][0])
        self.assertLess(s["validation"][1], s["test"][0])

    def test_sync_incremental_gap_fill_and_empty_ranges(self):
        now = now_ms()
        cur = now - now % H
        start = cur - 10 * H
        full = [candle(start + i * H, source="fake") for i in range(10)] + [candle(cur, closed=False)]
        del full[3]                                         # биржа не отдала свечу (простой)
        ad = FakeAdapter("fake", candles=full)
        bus = EventBus()
        r1 = run(sync(self.store, ad, "spot", "BTCUSDT", "1h", start, bus=bus))
        self.assertEqual(r1["new"], 9)
        self.assertGreaterEqual(r1["empty"], 1)            # пустой интервал запомнен
        r2 = run(sync(self.store, ad, "spot", "BTCUSDT", "1h", start))
        self.assertEqual((r2["new"], r2["requests_ranges"]), (0, 0))   # инкрементально: ничего не перезапрашиваем
        ev = bus.recent(etype="data.history_loaded")[0]
        self.assertEqual(ev["payload"]["new"], 9)
        self.assertEqual(ev["department_id"], "data_center")

    def test_storage_limit(self):
        st = HistoryStore(os.path.join(self.dir, "small.db"), max_mb=0.000001)
        with self.assertRaises(StorageLimit):
            st.write([candle(0)], "v1")

    def test_retention_prune(self):
        now = now_ms()
        st = HistoryStore(os.path.join(self.dir, "r.db"), retention_days={"1m": 1})
        old = now - 3 * 86_400_000
        st.write([candle(old - old % 60_000, tf="1m"), candle(now - now % 60_000 - 120_000, tf="1m")], "v1")
        self.assertEqual(st.prune(now)["1m"], 1)

    def test_universe_history(self):
        u = Universe(self.store)
        a = Instrument("bybit", "spot", "AAAUSDT", "AAA", "USDT", "spot", "trading")
        b = Instrument("bybit", "spot", "BBBUSDT", "BBB", "USDT", "spot", "trading")
        self.assertEqual(u.upsert("bybit", "spot", [a, b])["added"], 2)
        r = u.upsert("bybit", "spot", [Instrument("bybit", "spot", "AAAUSDT", "AAA", "USDT", "spot", "halted")])
        self.assertEqual((r["status_changed"], r["delisted"]), (1, 1))
        self.assertEqual(u.upsert("bybit", "spot", [])["delisted"], 0)    # пустой ответ ≠ делистинг всего
        self.assertEqual([h["event"] for h in u.history("bybit", "spot", "BBBUSDT")], ["listed", "delisted"])
        self.assertEqual(u.list(source="bybit", status=None)[0]["symbol"], "AAAUSDT")


class EngineTests(unittest.TestCase):
    def tearDown(self):
        set_engine(None)

    def test_fallback_only_when_allowed_and_marked(self):
        bus = EventBus()
        e = MarketDataEngine({"binance": FakeAdapter("binance", error=SourceUnavailable("down")),
                              "bybit": FakeAdapter("bybit", {"BTCUSDT": q("bybit")})}, bus=bus)
        with self.assertRaises(SourceUnavailable):
            run(e.quote("BTCUSDT"))
        got = run(e.quote("BTCUSDT", allow_fallback=True))
        self.assertEqual((got.source, got.fallback), ("bybit", True))
        types = [x["type"] for x in bus.recent()]
        self.assertIn("data.fallback", types)
        self.assertIn("data.source_disconnected", types)

    def test_fallback_rejects_different_quote_asset(self):
        e = MarketDataEngine({"binance": FakeAdapter("binance", error=SourceUnavailable("down")),
                              "other": FakeAdapter("other", {"BTCUSDT": q("other", quote="USD")})}, bus=EventBus())
        with self.assertRaises(SourceUnavailable):
            run(e.quote("BTCUSDT", allow_fallback=True))

    def test_safety_quote_rules(self):
        e = MarketDataEngine({"binance": FakeAdapter("binance", {"BTCUSDT": q("binance", age=0.5)}),
                              "bybit": FakeAdapter("bybit", {"BTCUSDT": q("bybit")})}, bus=EventBus())
        price, ts = run(e.safety_quote("BTCUSDT", max_age=60))
        self.assertEqual(price, 80000.0)
        self.assertLess(time.time() - ts, 5)
        stale = MarketDataEngine({"binance": FakeAdapter("binance", {"BTCUSDT": q("binance", age=300)})}, bus=EventBus())
        with self.assertRaises(DataStale):
            run(stale.safety_quote("BTCUSDT", max_age=60))
        crossed = MarketDataEngine({"binance": FakeAdapter("binance", {"BTCUSDT": q("binance", bid=81000, ask=80000)})},
                                   bus=EventBus())
        with self.assertRaises(SourceUnavailable):
            run(crossed.safety_quote("BTCUSDT", max_age=60))
        # Эталон недоступен → резерв (Bybit) НЕ используется для Safety Engine
        down = MarketDataEngine({"binance": FakeAdapter("binance", error=SourceUnavailable("down")),
                                 "bybit": FakeAdapter("bybit", {"BTCUSDT": q("bybit")})}, bus=EventBus())
        with self.assertRaises(SourceUnavailable):
            run(down.safety_quote("BTCUSDT", max_age=60))

    def test_safety_engine_uses_mde_and_rejects_stale(self):
        from agents.safety_agent import engine as se
        from tests.helpers import fresh_env as fe
        fe(with_limits=True)
        if True:
            set_engine(MarketDataEngine({"binance": FakeAdapter("binance", {"BTCUSDT": q("binance", age=500)})},
                                        bus=EventBus()))
            lim = se.load_limits()
            with self.assertRaises(se.Rejected) as cm:
                run(se._market_price("BTCUSDT", lim, None))
            self.assertEqual(cm.exception.code, se.DATA_STALE)
            set_engine(MarketDataEngine({"binance": FakeAdapter("binance", {"BTCUSDT": q("binance", age=1)})},
                                        bus=EventBus()))
            self.assertEqual(run(se._market_price("BTCUSDT", lim, None)), 80000.0)
            set_engine(MarketDataEngine({"binance": FakeAdapter("binance", error=SourceRestricted("451"))},
                                        bus=EventBus()))
            with self.assertRaises(se.Rejected) as cm:
                run(se._market_price("BTCUSDT", lim, None))
            self.assertEqual(cm.exception.code, se.DATA_UNAVAILABLE)

    def test_ws_quote_used_only_while_stream_fresh(self):
        ad = FakeAdapter("bybit", {"BTCUSDT": q("bybit", last=1.0)})
        e = MarketDataEngine({"bybit": ad}, primary="bybit", bus=EventBus())

        class S:
            stale = False

            def is_stale(self):
                return self.stale
        s = S()
        e.streams["bybit:spot"] = s
        e.on_ws_objects("bybit", "spot", [q("bybit", last=2.0)])
        self.assertEqual(run(e.quote("BTCUSDT", source="bybit")).last, 2.0)
        self.assertEqual(ad.quote_calls, 0)
        s.stale = True                      # поток «замолчал» → REST
        self.assertEqual(run(e.quote("BTCUSDT", source="bybit")).last, 1.0)
        self.assertEqual(ad.quote_calls, 1)

    def test_closed_only_candles_for_analysis(self):
        now = now_ms()
        cur = now - now % H
        ad = FakeAdapter("binance", candles=[candle(cur - H), candle(cur, closed=False)])
        e = MarketDataEngine({"binance": ad}, bus=EventBus())
        self.assertEqual(len(run(e.candles("BTCUSDT", "1h", limit=5))), 2)          # график: текущая свеча видна
        self.assertEqual([c.closed for c in run(e.candles("BTCUSDT", "1h", limit=5, closed_only=True))], [True])

    def test_status_reports_sources(self):
        e = MarketDataEngine({"binance": FakeAdapter("binance", {"BTCUSDT": q("binance")})}, bus=EventBus())
        run(e.quote("BTCUSDT"))
        st = e.status()["sources"]["binance"]
        self.assertEqual(st["state"]["spot"], "up")
        self.assertIn("transports", st)


class EventTests(unittest.TestCase):
    def test_ticks_aggregated_not_one_event_each(self):
        clock = [1000.0]
        bus = EventBus(aggregate_sec=30, clock=lambda: clock[0])
        for i in range(500):
            bus.received("bybit", "linear", "ws.quote", f"S{i % 7}", latency_ms=i % 50)
        self.assertEqual(bus.recent(), [])
        clock[0] += 31
        bus.received("bybit", "linear", "ws.quote", "S0")
        ev = bus.recent()
        self.assertEqual(len(ev), 1)
        p = ev[0]["payload"]
        self.assertEqual((p["messages"], p["instruments"], p["max_latency_ms"]), (501, 7, 49))
        self.assertEqual(ev[0]["visibility"], "public")
        self.assertEqual(ev[0]["agent_kind"], "system_service")

    def test_repeated_states_deduplicated(self):
        clock = [0.0]
        bus = EventBus(dedup_sec=60, clock=lambda: clock[0])
        for _ in range(10):
            bus.emit("stale", source="binance", key="BTCUSDT")
        self.assertEqual(len(bus.recent()), 1)
        self.assertEqual(bus.suppressed, 9)
        clock[0] = 61
        bus.emit("stale", source="binance", key="BTCUSDT")
        self.assertEqual(len(bus.recent()), 2)

    def test_envelope_ids_and_correlation(self):
        bus = EventBus()
        ev = bus.emit("history_loaded", source="bybit", agent_role="history", correlation_id="c-1", task_id="t-1",
                      payload={"symbol": "BTCUSDT"})
        for k in ("event_id", "seq", "ts", "type", "agent_id", "department_id", "task_id", "correlation_id"):
            self.assertIn(k, ev)
        self.assertEqual((ev["agent_id"], ev["correlation_id"], ev["task_id"]), ("data_center.history", "c-1", "t-1"))

    def test_sink_failure_does_not_break(self):
        bus = EventBus()
        bus.sinks.append(lambda e: (_ for _ in ()).throw(RuntimeError("sink down")))
        self.assertIsNotNone(bus.emit("validated", source="binance"))


class DataAgentCompatTests(unittest.TestCase):
    """Совместимость старого Data Agent: графики и аналитика получают одинаковые свечи одним запросом."""

    def tearDown(self):
        set_engine(None)

    def test_chart_and_ta_share_one_request(self):
        from agents.data_agent import client
        now = now_ms()
        cur = now - now % H
        rows = [[cur - H, "1", "2", "0.5", "1.5", "10", cur - 1, "15"], [cur, "1.5", "2", "1", "1.8", "5", cur + H - 1, "9"]]
        t, sess = transport(lambda u, p: FakeResp(200, rows))
        set_engine(MarketDataEngine({"binance": BinanceAdapter(spot=t)}, bus=EventBus()))

        async def go():
            return await asyncio.gather(client.get_klines("BTCUSDT", "1h", 200), client.get_klines("btcusdt", "1h", 200))
        chart, ta = run(go())
        self.assertEqual(chart, ta)
        self.assertEqual(len(sess.calls), 1)
        self.assertEqual(client.drop_unclosed(chart, "1h"), [rows[0]])

    def test_errors_still_data_agent_error(self):
        from agents.data_agent import DataAgentError, client
        t, _ = transport(lambda u, p: FakeResp(400, {"code": -1121, "msg": "Invalid symbol."}))
        set_engine(MarketDataEngine({"binance": BinanceAdapter(spot=t)}, bus=EventBus()))
        with self.assertRaises(DataAgentError) as cm:
            run(client.get_klines("NOPEUSDT", "1h"))
        self.assertIn("неизвестный тикер", str(cm.exception))
        with self.assertRaises(DataAgentError):
            run(client.get_klines("BTCUSDT", "2h"))


if __name__ == "__main__":
    unittest.main()
