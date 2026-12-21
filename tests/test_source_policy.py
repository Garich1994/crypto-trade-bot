"""Source Policy (Phase 04.1): явные разрешения источников, отсутствие обходов, эталон исполнения,
свежесть отдельных полей WS-котировки, адаптеры Coinbase и Kraken (разбор ответов, без сети).

Здесь проверяется РЕАЛЬНАЯ политика репозитория (market_data/source_policy.py), а не тестовая.
"""
from __future__ import annotations

import asyncio
import os
import shutil
import tempfile
import time
import unittest
from unittest import mock

from tests.helpers import fresh_env  # noqa: F401 — изоляция окружения до импорта проекта

from market_data import source_policy as sp
from market_data import transport as tr
from market_data.adapters.binance import BinanceAdapter
from market_data.adapters.coinbase import CoinbaseAdapter, native
from market_data.adapters.kraken import KrakenAdapter
from market_data.adapters.kraken import classify as kraken_classify
from market_data.adapters.base import NotSupported
from market_data.engine import MarketDataEngine, execution_reference
from market_data.errors import BadRequest, RateLimited, SourceRestricted, SourceUnavailable
from market_data.events import EventBus
from market_data.history import HistoryStore, sync
from market_data.models import Candle, Quote
from market_data.quality import check_quote
from market_data.ws import ManagedStream


def run(coro):
    return asyncio.run(coro)


class FakeResp:
    def __init__(self, status, body):
        self.status, self._body, self.headers = status, body, {}

    async def json(self, content_type=None):
        return self._body

    async def text(self):
        return str(self._body)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False


class FakeSession:
    def __init__(self, handler):
        self.handler, self.closed, self.calls = handler, False, []

    def get(self, url, params=None, timeout=None, headers=None):
        self.calls.append(url)
        return self.handler(url, params or {})

    async def close(self):
        self.closed = True


def transport(name, hosts, handler):
    sess = FakeSession(handler)
    t = tr.SourceTransport(name, hosts, session_factory=lambda: sess, capacity=1000, rate=1000, retries=0)
    return t, sess


class PolicyDecisionTests(unittest.TestCase):
    def setUp(self):
        os.environ.pop("MDE_POLICY_DENY", None)

    def test_every_known_source_is_documented(self):
        for src in ("binance", "bybit", "coinbase", "kraken"):
            p = sp.get(src)
            self.assertIsNotNone(p, src)
            self.assertTrue(p.basis and p.terms and p.reviewed, src)

    def test_unknown_source_denied(self):
        ok, why = sp.decision("someexchange", "collect")
        self.assertFalse(ok)
        self.assertIn("не описан", why)

    def test_binance_research_only_via_public_mirror(self):
        for pu in ("collect", "store", "research", "diagnostic"):
            self.assertTrue(sp.allowed("binance", pu, "spot"), pu)
        # показ пользователям и эталон исполнения не подтверждены → запрещены
        self.assertFalse(sp.allowed("binance", "display", "spot"))
        self.assertFalse(sp.allowed("binance", "reference", "spot"))
        # фьючерсы (fapi.binance.com) и основной API недоступны оператору из США — не используются
        self.assertFalse(sp.allowed("binance", "collect", "linear"))
        self.assertTrue(sp.allowed("binance", "collect", "spot", "https://data-api.binance.vision"))
        self.assertFalse(sp.allowed("binance", "collect", "spot", "https://api.binance.com"))

    def test_bybit_fully_disabled_even_diagnostic(self):
        for pu in sp.PURPOSES:
            self.assertFalse(sp.allowed("bybit", pu, "spot"), pu)
            self.assertFalse(sp.allowed("bybit", pu, "linear"), pu)

    def test_coinbase_diagnostic_only(self):
        self.assertTrue(sp.allowed("coinbase", "diagnostic", "spot"))
        for pu in ("collect", "store", "research", "display", "reference"):
            self.assertFalse(sp.allowed("coinbase", pu, "spot"), pu)

    def test_kraken_owner_only_since_owner_decision(self):
        """Решение владельца 2026-12-21: Kraken — личный режим (как Alpaca Crypto), без показа и коммерции."""
        p = sp.get("kraken")
        self.assertTrue(p.private_only)
        for pu in sp.PURPOSES:
            self.assertFalse(sp.allowed("kraken", pu, "spot"), pu)              # вне личного режима — ничего
        with mock.patch("core.roles.owner_ids", return_value={777}), sp.owner_scope(777):
            for pu in ("collect", "diagnostic", "private_research", "private_reference"):
                self.assertTrue(sp.allowed("kraken", pu, "spot", "https://api.kraken.com"), pu)
            for pu in ("store", "research", "display", "reference", "private_store"):
                self.assertFalse(sp.allowed("kraken", pu, "spot"), pu)
            self.assertFalse(sp.allowed("kraken", "collect", "linear"))
            self.assertFalse(sp.allowed("kraken", "collect", "spot", "https://futures.kraken.com"))
        with mock.patch.dict(os.environ, {"MDE_POLICY_DENY": "kraken"}), \
                mock.patch("core.roles.owner_ids", return_value={777}), sp.owner_scope(777):
            self.assertFalse(sp.allowed("kraken", "collect", "spot"))

    def test_env_can_only_tighten(self):
        with mock.patch.dict(os.environ, {"MDE_POLICY_DENY": "binance:research"}):
            self.assertFalse(sp.allowed("binance", "research", "spot"))
            self.assertTrue(sp.allowed("binance", "collect", "spot"))
        with mock.patch.dict(os.environ, {"MDE_POLICY_DENY": "binance"}):
            self.assertFalse(sp.allowed("binance", "collect", "spot"))
        # «разрешающих» значений у переменной нет: display остаётся запрещённым
        with mock.patch.dict(os.environ, {"MDE_POLICY_DENY": "kraken:display"}):
            self.assertFalse(sp.allowed("binance", "display", "spot"))

    def test_non_approved_status_cannot_grant_permissions(self):
        with self.assertRaises(ValueError):
            sp.register(sp.SourcePolicy(source="x", status="unconfirmed", permissions=frozenset({"display"})))
        with self.assertRaises(ValueError):
            sp.register(sp.SourcePolicy(source="x", status="approved", permissions=frozenset({"trade"})))

    def test_purpose_context(self):
        self.assertEqual(sp.current_purpose(), "collect")
        with sp.purpose("diagnostic"):
            self.assertEqual(sp.current_purpose(), "diagnostic")
        self.assertEqual(sp.current_purpose(), "collect")
        with self.assertRaises(ValueError):
            with sp.purpose("display"):
                pass

    def test_report_lists_effective_permissions(self):
        rep = {r["source"]: r for r in sp.report()}
        self.assertFalse(rep["binance"]["effective"]["display"])
        self.assertTrue(rep["binance"]["effective"]["research"])
        self.assertFalse(any(rep["bybit"]["effective"].values()))


class TransportPolicyTests(unittest.TestCase):
    def test_only_policy_hosts_are_contacted(self):
        t, sess = transport("binance.spot", ("https://data-api.binance.vision", "https://api.binance.com"),
                            lambda u, p: FakeResp(200, {"ok": True}))
        body, _ = run(t.get_json("/api/v3/time"))
        self.assertEqual(body, {"ok": True})
        self.assertTrue(all(u.startswith("https://data-api.binance.vision") for u in sess.calls))

    def test_disallowed_host_never_used_as_fallback(self):
        t, sess = transport("binance.spot", ("https://data-api.binance.vision", "https://api.binance.com"),
                            lambda u, p: FakeResp(503, {}))
        with self.assertRaises(SourceUnavailable):
            run(t.get_json("/x"))
        self.assertFalse(any("api.binance.com" in u and "data-api" not in u for u in sess.calls))

    def test_denied_market_makes_no_network_call(self):
        t, sess = transport("binance.linear", ("https://fapi.binance.com",), lambda u, p: FakeResp(200, {}))
        with self.assertRaises(sp.PolicyDenied):
            run(t.get_json("/fapi/v1/premiumIndex"))
        self.assertEqual(sess.calls, [])

    def test_denied_source_makes_no_network_call(self):
        for name in ("bybit", "coinbase.spot", "kraken.spot"):
            t, sess = transport(name, ("https://h",), lambda u, p: FakeResp(200, {}))
            with self.assertRaises(sp.PolicyDenied):
                run(t.get_json("/x"))
            self.assertEqual(sess.calls, [], name)

    def test_diagnostic_purpose_allows_only_listed_hosts(self):
        t, sess = transport("coinbase.spot", ("https://api.exchange.coinbase.com", "https://other.example"),
                            lambda u, p: FakeResp(200, {"ok": 1}))

        async def go():
            with sp.purpose("diagnostic"):
                return await t.get_json("/time")
        self.assertEqual(run(go())[0], {"ok": 1})
        self.assertTrue(all(u.startswith("https://api.exchange.coinbase.com") for u in sess.calls))

    def test_geo_block_is_final(self):
        hits = []

        def handler(u, p):
            hits.append(u)
            return FakeResp(451, {"code": 0, "msg": "Service unavailable from a restricted location"})
        t, _ = transport("binance.spot", ("https://data-api.binance.vision",), handler)
        for _ in range(3):
            with self.assertRaises(SourceRestricted):
                run(t.get_json("/x"))
        self.assertEqual(len(hits), 1)             # после первого 451 сеть больше не трогаем


class EnginePolicyTests(unittest.TestCase):
    def setUp(self):
        os.environ.pop("MDE_POLICY_DENY", None)
        os.environ.pop("MDE_SOURCES", None)

    def test_only_collect_allowed_sources_are_created(self):
        e = MarketDataEngine(bus=EventBus())
        self.assertEqual(set(e.adapters), {"binance"})
        self.assertEqual(set(e.skipped), {"bybit", "coinbase", "kraken"})
        self.assertIn("disabled", e.skipped["bybit"])

    def test_no_allowed_sources_is_explicit(self):
        with mock.patch.dict(os.environ, {"MDE_POLICY_DENY": "binance"}):
            e = MarketDataEngine(bus=EventBus())
            self.assertIsNone(e.primary)
            with self.assertRaises(SourceUnavailable) as cm:
                e.adapter()
            self.assertIn("Source Policy", str(cm.exception))
            with self.assertRaises(sp.PolicyDenied):
                run(e.quote("BTCUSDT"))
            st = e.status()
            self.assertIn("binance", st["skipped"])

    def test_display_denied_before_network(self):
        e = MarketDataEngine(bus=EventBus())
        ad = e.adapters["binance"]
        with mock.patch.object(ad, "quote", side_effect=AssertionError("сеть не должна вызываться")):
            with self.assertRaises(sp.PolicyDenied):
                run(e.quote("BTCUSDT"))
            with self.assertRaises(sp.PolicyDenied):
                run(e.candles("BTCUSDT", "1h"))

    def test_safety_quote_denied_when_reference_not_permitted(self):
        e = MarketDataEngine(bus=EventBus())
        with self.assertRaises(sp.PolicyDenied):
            run(e.safety_quote("BTCUSDT", max_age=60))

    def test_execution_reference_is_explicit_per_instrument(self):
        # USDC/USD-пары: эталон не задан → отказ (не подставляем котировку другой биржи или другого актива)
        for sym in ("BTCUSDC", "BTCUSD"):
            with self.assertRaises(SourceUnavailable):
                execution_reference(sym)
        with self.assertRaises(sp.PolicyDenied):       # эталон задан, но не разрешён политикой
            execution_reference("BTCUSDT")
        ok = sp.SourcePolicy(source="binance", status="approved", permissions=frozenset({"reference", "collect"}),
                             markets=frozenset({"spot"}), basis="тест")
        with sp.override(ok):
            self.assertEqual(execution_reference("BTCUSDT"), ("binance", "spot"))

    def test_fallback_filtered_by_policy(self):
        permissive = sp.SourcePolicy(source="binance", status="approved", permissions=frozenset(sp.PURPOSES),
                                     markets=frozenset({"spot"}), basis="тест")

        class Down(BinanceAdapter):
            async def quote(self, market, symbol, max_age=None):
                raise SourceUnavailable("down")
        called = []

        class Other(CoinbaseAdapter):
            async def quote(self, market, symbol, max_age=None):
                called.append(symbol)
                raise AssertionError("запрещённый источник не должен использоваться как резервный")
        with sp.override(permissive):
            e = MarketDataEngine({"binance": Down(), "coinbase": Other()}, bus=EventBus())
            with self.assertRaises(SourceUnavailable):
                run(e.quote("BTCUSDT", allow_fallback=True))
        self.assertEqual(called, [])

    def test_bybit_stream_start_denied(self):
        e = MarketDataEngine(bus=EventBus())
        with self.assertRaises(sp.PolicyDenied):
            e.start_bybit_stream("linear", ["BTCUSDT"])

    def test_managed_stream_checks_policy_before_connect(self):
        async def connect(url):
            raise AssertionError("подключения быть не должно")
        st = ManagedStream("bybit:linear", "wss://x", [], lambda m, r: None, connect=connect)
        with self.assertRaises(sp.PolicyDenied):
            run(st.run(max_sessions=1))
        self.assertIn("SOURCE_POLICY", st.stats.last_error)

    def test_data_agent_display_denied(self):
        from agents.data_agent import client
        with self.assertRaises(sp.PolicyDenied):
            run(client.get_klines("BTCUSDT", "1h", 10))


class HistoryPolicyTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.store = HistoryStore(os.path.join(self.dir, "md.db"))

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_store_denied_for_unapproved_source(self):
        c = Candle("coinbase", "spot", "BTCUSD", "1h", 0, 1, 2, 0.5, 1.5, 10, None, True)
        with self.assertRaises(sp.PolicyDenied):
            self.store.write([c], "coinbase-exchange-v1#1")

    def test_sync_denied_before_network(self):
        ad = KrakenAdapter()

        async def boom(*a, **k):
            raise AssertionError("сеть не должна вызываться")
        ad.candles_range = boom
        with self.assertRaises(sp.PolicyDenied):
            run(sync(self.store, ad, "spot", "BTCUSD", "1h", 0, 3_600_000 * 10))

    def test_binance_store_allowed(self):
        c = Candle("binance", "spot", "BTCUSDT", "1h", 0, 1, 2, 0.5, 1.5, 10, 15, True)
        res = self.store.write([c], "binance-test#1")
        self.assertEqual(res.get("new"), 1)


class FieldFreshnessTests(unittest.TestCase):
    def _engine(self):
        permissive = sp.SourcePolicy(source="binance", status="approved", permissions=frozenset(sp.PURPOSES),
                                     markets=frozenset({"spot"}), basis="тест")
        self._ov = sp.override(permissive)
        self._ov.__enter__()
        self.addCleanup(self._ov.__exit__, None, None, None)
        return MarketDataEngine({"binance": BinanceAdapter()}, bus=EventBus())

    def test_partial_update_does_not_refresh_old_price(self):
        e = self._engine()
        now = time.time()
        old = Quote("binance", "spot", "BTCUSDT", "BTC", "USDT", 80000.0, 79999.0, 80001.0, 1.0, 1.0, 0.1,
                    exchange_ts=int((now - 120) * 1000), received_at=now - 120)
        e.on_ws_objects("binance", "spot", [old])
        # свежее сообщение несёт только объём — цена и стакан остаются старыми
        delta = Quote("binance", "spot", "BTCUSDT", "BTC", "USDT", None, None, None, 2.0, 2.0, None,
                      exchange_ts=int(now * 1000), received_at=now)
        e.on_ws_objects("binance", "spot", [delta])
        q = e.ws_quotes[("binance", "spot", "BTCUSDT")]
        self.assertEqual(q.last, 80000.0)
        self.assertLess(q.age_sec(now), 1)                 # сообщение свежее…
        self.assertGreater(q.price_age_sec(now), 100)      # …но цена — нет
        r = check_quote(q, max_age=60, now=now)
        self.assertEqual(r.status, "rejected")
        self.assertIn("bid", r.stats["stale_fields"])

    def test_fresh_bid_ask_with_old_last(self):
        now = time.time()
        q = Quote("binance", "spot", "BTCUSDT", "BTC", "USDT", 80000.0, 80010.0, 80012.0, 1.0, 1.0, 0.1,
                  exchange_ts=int(now * 1000), received_at=now)
        q.field_ts.update({"last": now - 300, "bid": now, "ask": now})
        self.assertGreater(q.price_age_sec(now), 299)
        self.assertEqual(check_quote(q, max_age=60, now=now).status, "rejected")

    def test_rest_quote_unchanged(self):
        now = time.time()
        q = Quote("binance", "spot", "BTCUSDT", "BTC", "USDT", 80000.0, 79999.0, 80001.0, 1.0, 1.0, 0.1,
                  exchange_ts=int(now * 1000), received_at=now)
        self.assertAlmostEqual(q.price_age_sec(now), q.age_sec(now), places=3)
        self.assertEqual(check_quote(q, max_age=60, now=now).status, "ok")


class _StubTransport:
    """Транспорт-заглушка: путь → ответ; без сети и без политики (проверяется разбор форматов)."""

    def __init__(self, routes):
        self.routes, self.calls = routes, []

    async def get_json(self, path, params=None, ttl=0, max_age=None, cost=1):
        self.calls.append((path, dict(params or {})))
        for prefix, body in self.routes.items():
            if path.startswith(prefix):
                return (body(params or {}) if callable(body) else body), time.time()
        raise BadRequest(f"нет маршрута {path}")


class CoinbaseParsingTests(unittest.TestCase):
    def test_native_symbol(self):
        self.assertEqual(native("BTCUSD"), "BTC-USD")
        self.assertEqual(native("eth-usdc"), "ETH-USDC")

    def test_quote_candles_book_trades(self):
        now_s = int(time.time()) // 3600 * 3600
        t = _StubTransport({
            "/products/BTC-USD/ticker": {"price": "80000.5", "bid": "80000", "ask": "80001",
                                         "time": "2026-12-07T10:00:00.000Z"},
            "/products/BTC-USD/stats": {"open": "79000", "high": "81000", "low": "78000", "volume": "1000"},
            "/products/BTC-USD/candles": [[now_s - 3600, 79000, 80500, 79500, 80000, 12.5],
                                          [now_s - 7200, 78000, 79800, 78500, 79500, 10.0]],
            "/products/BTC-USD/book": {"bids": [["80000", "1.5", 3]], "asks": [["80001", "2", 1]], "sequence": 7},
            "/products/BTC-USD/trades": [{"time": "2026-12-07T10:00:01Z", "price": "80000", "size": "0.1",
                                          "side": "buy", "trade_id": 2}],
        })
        ad = CoinbaseAdapter(transport=t)
        q = run(ad.quote("spot", "BTCUSD"))
        self.assertEqual((q.base, q.quote, q.last), ("BTC", "USD", 80000.5))
        self.assertAlmostEqual(q.change_24h_pct, (80000.5 - 79000) / 79000 * 100)
        cs = run(ad.candles("spot", "BTCUSD", "1h", 10))
        self.assertEqual([c.open_time for c in cs], [(now_s - 7200) * 1000, (now_s - 3600) * 1000])  # по возрастанию
        self.assertEqual((cs[1].open, cs[1].high, cs[1].low, cs[1].close), (79500, 80500, 79000, 80000))
        ob = run(ad.orderbook("spot", "BTCUSD", 10))
        self.assertEqual(ob.bids[0], (80000.0, 1.5))
        tr_ = run(ad.trades("spot", "BTCUSD", 10))
        self.assertEqual(tr_[0].taker_side, "sell")          # side Coinbase — сторона мейкера

    def test_no_4h_granularity(self):
        with self.assertRaises(NotSupported):
            run(CoinbaseAdapter(transport=_StubTransport({})).candles("spot", "BTCUSD", "4h"))


class KrakenParsingTests(unittest.TestCase):
    PAIRS = {"result": {"XXBTZUSD": {"altname": "XBTUSD", "wsname": "XBT/USD", "base": "XXBT", "quote": "ZUSD",
                                     "status": "online", "ordermin": "0.0001", "costmin": "0.5", "tick_size": "0.1"},
                        "XBTUSDT": {"altname": "XBTUSDT", "wsname": "XBT/USDT", "base": "XXBT", "quote": "USDT",
                                    "status": "online"},
                        "XXBTZUSD.d": {"altname": "XBTUSD.d"}}, "error": []}

    def test_pairs_quote_candles(self):
        now_s = int(time.time()) // 3600 * 3600
        t = _StubTransport({
            "/0/public/AssetPairs": self.PAIRS,
            "/0/public/Ticker": {"error": [], "result": {"XXBTZUSD": {
                "a": ["80001.0", "1", "1"], "b": ["80000.0", "1", "1"], "c": ["80000.5", "0.1"],
                "v": ["10", "100"], "p": ["79900", "79800"], "h": ["80500", "81000"], "l": ["79000", "78000"]}}},
            "/0/public/OHLC": {"error": [], "result": {"XXBTZUSD": [
                [now_s - 7200, "79000", "79800", "78500", "79500", "79300", "10", 100],
                [now_s - 3600, "79500", "80500", "79000", "80000", "79900", "12", 120],
                [now_s, "80000", "80100", "79900", "80050", "80000", "1", 5]], "last": now_s}},
        })
        ad = KrakenAdapter(transport=t)
        inst = run(ad.instruments("spot"))
        syms = {i.symbol for i in inst}
        self.assertEqual(syms, {"BTCUSD", "BTCUSDT"})          # USD ≠ USDT, «тёмный пул» исключён
        q = run(ad.quote("spot", "BTCUSD"))
        self.assertEqual((q.symbol, q.last, q.bid, q.ask), ("BTCUSD", 80000.5, 80000.0, 80001.0))
        self.assertIsNone(q.change_24h_pct)                    # Kraken не даёт изменение за 24 ч
        self.assertAlmostEqual(q.quote_volume_24h, 100 * 79800)
        cs = run(ad.candles("spot", "BTCUSD", "1h", 10))
        self.assertEqual(len(cs), 3)
        self.assertFalse(cs[-1].closed)                        # текущая свеча помечена незакрытой
        self.assertTrue(cs[0].closed)

    def test_error_array_classified(self):
        self.assertIsInstance(kraken_classify(200, {"error": ["EAPI:Rate limit exceeded"]}, {}), RateLimited)
        self.assertIsInstance(kraken_classify(200, {"error": ["EQuery:Unknown asset pair"]}, {}), BadRequest)
        self.assertIsNone(kraken_classify(200, {"error": [], "result": {}}, {}))


if __name__ == "__main__":
    unittest.main()
