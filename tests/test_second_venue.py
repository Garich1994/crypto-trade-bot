"""Вторая площадка для межбиржевого арбитража: Source Policy Binance.US (личный режим) и Bitstamp (не подтверждён),
адаптер стакана Binance.US → economics.arbitrage.Book. Без сети: ответы — фикстуры.

Фикстура BUS_DEPTH_BTCUSD — настоящий ответ GET https://api.binance.us/api/v3/depth?symbol=BTCUSD&limit=5,
полученный один раз с машины владельца 2026-12-08T06:36:21Z (диагностика доступности). Второй стакан в тесте
арбитража — СИНТЕТИКА (synthetic=True) и так и помечается.
"""
from __future__ import annotations

import asyncio
import os
import time
import unittest
from unittest import mock

from tests.helpers import fresh_env  # noqa: F401 — изоляция окружения до импорта проекта

from economics.arb_windows import WindowTracker
from economics.arbitrage import Book, LegCosts, cross_exchange
from market_data import source_policy as sp
from market_data import transport as tr
from market_data.adapters import binance_us as bus
from market_data.errors import BadRequest, SourceRestricted, SourceUnavailable

OWNER = 9003

BUS_DEPTH_BTCUSD = {
    "lastUpdateId": 4810078931,
    "bids": [["47572.26000000", "0.00114000"], ["47567.60000000", "0.00040000"], ["47567.18000000", "0.00023000"],
             ["47564.24000000", "0.02133000"], ["47561.79000000", "0.13874000"]],
    "asks": [["47574.99000000", "0.10510000"], ["47575.00000000", "0.00550000"], ["47577.12000000", "0.00040000"],
             ["47577.98000000", "0.13874000"], ["47579.03000000", "0.06663000"]],
}


def run(coro):
    return asyncio.run(coro)


class FakeT:
    """Транспорт без сети; перед ответом — та же проверка Source Policy, что у настоящего (collect по умолчанию)."""

    def __init__(self, bodies, source="binance_us", market="spot"):
        self.bodies, self.source, self.market, self.calls = bodies, source, market, []

    async def get_json(self, path, params=None, *, ttl=0.0, cost=1.0, max_age=None, json_body=None):
        sp.check(self.source, sp.current_purpose(), self.market)
        self.calls.append((path, dict(params or {})))
        return self.bodies[path], 1_796_711_781.5

    async def aclose(self):
        pass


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


def real_transport(name, hosts, handler):
    sess = FakeSession(handler)
    return tr.SourceTransport(name, hosts, session_factory=lambda: sess, capacity=1000, rate=1000, retries=0), sess


class _OwnerEnv(unittest.TestCase):
    def setUp(self):
        self._env = mock.patch.dict(os.environ, {"OWNER_TELEGRAM_IDS": str(OWNER)})
        self._env.start()
        os.environ.pop("MDE_POLICY_DENY", None)

    def tearDown(self):
        self._env.stop()


class PolicyTests(_OwnerEnv):
    def test_entries_documented(self):
        for src in ("binance_us", "bitstamp"):
            p = sp.get(src)
            self.assertIsNotNone(p, src)
            self.assertTrue(p.basis and p.terms and p.reviewed and p.decided_by, src)
            self.assertTrue(all(t.startswith("https://") for t in p.terms), src)

    def test_binance_us_owner_only_minimal_permissions(self):
        p = sp.get("binance_us")
        self.assertEqual((p.status, p.private_only), ("approved", True))
        self.assertEqual(set(p.permissions), {"collect", "diagnostic", "private_research"})
        for pu in sp.PURPOSES:                                   # вне личного режима — ничего, даже диагностика
            self.assertFalse(sp.allowed("binance_us", pu, "spot"), pu)
        with sp.owner_scope(OWNER):
            for pu in ("collect", "diagnostic", "private_research"):
                self.assertTrue(sp.allowed("binance_us", pu, "spot"), pu)
            for pu in ("store", "research", "display", "reference", "private_store", "private_reference"):
                self.assertFalse(sp.allowed("binance_us", pu, "spot"), pu)
            self.assertFalse(sp.allowed("binance_us", "collect", "linear"))
            self.assertTrue(sp.allowed("binance_us", "collect", "spot", "https://api.binance.us"))
            self.assertFalse(sp.allowed("binance_us", "collect", "spot", "https://api.binance.com"))

    def test_env_can_switch_binance_us_off(self):
        with mock.patch.dict(os.environ, {"MDE_POLICY_DENY": "binance_us"}):
            with sp.owner_scope(OWNER):
                self.assertFalse(sp.allowed("binance_us", "collect", "spot"))
                self.assertFalse(sp.allowed("binance_us", "private_research", "spot"))

    def test_bitstamp_unconfirmed_diagnostic_only(self):
        p = sp.get("bitstamp")
        self.assertEqual(p.status, "unconfirmed")
        self.assertEqual(set(p.permissions), {"diagnostic"})
        self.assertTrue(sp.allowed("bitstamp", "diagnostic", "spot"))
        with sp.owner_scope(OWNER):
            for pu in set(sp.PURPOSES) - {"diagnostic"}:
                self.assertFalse(sp.allowed("bitstamp", pu, "spot"), pu)

    def test_commercial_research_still_closed_for_both(self):
        # data_readiness() арбитража смотрит на «research» — для обеих площадок оно закрыто (личный режим ≠ research)
        for src in ("binance_us", "bitstamp"):
            self.assertFalse(sp.decision(src, "research", "spot")[0], src)


class TransportTests(_OwnerEnv):
    def test_no_network_outside_owner_scope(self):
        t, sess = real_transport("binance_us.spot", bus.HOSTS, lambda u, p: FakeResp(200, BUS_DEPTH_BTCUSD))
        with self.assertRaises(sp.PolicyDenied):
            run(t.get_json("/api/v3/depth", {"symbol": "BTCUSD", "limit": 5}))
        self.assertEqual(sess.calls, [])

    def test_bitstamp_collect_denied_before_network(self):
        t, sess = real_transport("bitstamp.spot", ("https://www.bitstamp.net",), lambda u, p: FakeResp(200, {}))
        with sp.owner_scope(OWNER):
            with self.assertRaises(sp.PolicyDenied):
                run(t.get_json("/api/v2/order_book/btcusd/"))
        self.assertEqual(sess.calls, [])

    def test_owner_scope_reaches_only_policy_host(self):
        t, sess = real_transport("binance_us.spot", ("https://api.binance.us", "https://api.binance.com"),
                                 lambda u, p: FakeResp(200, BUS_DEPTH_BTCUSD))
        with sp.owner_scope(OWNER):
            body, _ = run(t.get_json("/api/v3/depth", {"symbol": "BTCUSD", "limit": 5}))
        self.assertEqual(body["lastUpdateId"], 4810078931)
        self.assertTrue(sess.calls and all(u.startswith("https://api.binance.us") for u in sess.calls))

    def test_geo_block_is_final(self):
        hits = []

        def handler(u, p):
            hits.append(u)
            return FakeResp(451, {"code": 0, "msg": "Service unavailable from a restricted location"})
        t, _ = real_transport("binance_us.spot", bus.HOSTS, handler)
        with sp.owner_scope(OWNER):
            for _ in range(3):
                with self.assertRaises(SourceRestricted):
                    run(t.get_json("/api/v3/depth", {"symbol": "BTCUSD", "limit": 5}))
        self.assertEqual(len(hits), 1)


class AdapterTests(_OwnerEnv):
    def test_parse_real_fixture(self):
        ob = bus.parse_depth(BUS_DEPTH_BTCUSD, "BTC/USD", 1_796_711_781.5)
        self.assertEqual((ob.source, ob.market, ob.symbol, ob.update_id), ("binance_us", "spot", "BTCUSD", 4810078931))
        self.assertEqual(ob.bids[0], (47572.26, 0.00114))
        self.assertEqual(ob.asks[0], (47574.99, 0.1051))
        self.assertEqual(len(ob.bids), 5)
        self.assertIsNone(ob.exchange_ts)                    # REST-стакан без времени биржи — не выдумывается

    def test_orderbook_request_and_depth_clamp(self):
        t = FakeT({"/api/v3/depth": BUS_DEPTH_BTCUSD})
        ad = bus.BinanceUSAdapter(t)
        with sp.owner_scope(OWNER):
            run(ad.orderbook("spot", "BTCUSD", depth=7))
            run(ad.orderbook("spot", "btc-usd", depth=5000))
        self.assertEqual(t.calls, [("/api/v3/depth", {"symbol": "BTCUSD", "limit": 10}),
                                   ("/api/v3/depth", {"symbol": "BTCUSD", "limit": 100})])  # вес ≤ 5

    def test_unsupported_symbols_refused(self):
        for s in ("BTCUSDT", "BTCUSDC", "SOLUSD"):
            with self.assertRaises(BadRequest):
                bus.native(s)

    def test_classify(self):
        self.assertIsInstance(bus.classify(200, {"code": -1121, "msg": "Invalid symbol."}, {}), BadRequest)
        self.assertIsNone(bus.classify(200, BUS_DEPTH_BTCUSD, {}))
        self.assertIsInstance(bus.classify(200, [], {}), SourceUnavailable)

    def test_missing_sides_is_error(self):
        with self.assertRaises(SourceUnavailable):
            bus.parse_depth({"lastUpdateId": 1}, "BTCUSD", time.time())

    def test_to_book(self):
        ob = bus.parse_depth(BUS_DEPTH_BTCUSD, "BTCUSD", 1_796_711_781.5)
        b = bus.to_book(ob)
        self.assertIsInstance(b, Book)
        self.assertEqual((b.venue, b.symbol, b.base, b.quote, b.synthetic), ("binance_us", "BTC/USD", "BTC", "USD",
                                                                             False))
        self.assertEqual(b.ts_ms, 1_796_711_781_500)
        self.assertEqual(b.asks[0], (47574.99, 0.1051))

    def test_zero_levels_dropped_and_crossed_book_rejected(self):
        body = {"lastUpdateId": 2, "bids": [["100", "0"], ["99", "1"]], "asks": [["101", "2"]]}
        self.assertEqual(bus.parse_depth(body, "ETHUSD", 1.0).bids, [(99.0, 1.0)])
        crossed = {"lastUpdateId": 3, "bids": [["102", "1"]], "asks": [["101", "1"]]}
        with self.assertRaises(ValueError):
            bus.to_book(bus.parse_depth(crossed, "ETHUSD", 1.0))

    def test_fees_match_official_schedule(self):
        from economics.fees import schedule
        s = schedule("binance_us")
        for sym in bus.SYMBOLS:
            self.assertAlmostEqual(bus.TAKER_FEE[sym], s.base.taker)
            self.assertEqual(bus.MAKER_FEE[sym], s.base.maker)
        c = bus.leg_costs("ETH/USD", latency_s=0.3)
        self.assertEqual((c.taker_fee, c.withdraw_fee_base, c.latency_s), (0.0002, 0.0, 0.3))

    def test_arb_book_checks_private_research_before_network(self):
        t = FakeT({"/api/v3/depth": BUS_DEPTH_BTCUSD})
        ad = bus.BinanceUSAdapter(t)
        with self.assertRaises(sp.PolicyDenied):
            run(ad.arb_book("BTCUSD"))
        self.assertEqual(t.calls, [])
        with mock.patch.dict(os.environ, {"MDE_POLICY_DENY": "binance_us:private_research"}):
            with sp.owner_scope(OWNER):
                with self.assertRaises(sp.PolicyDenied):
                    run(ad.arb_book("BTCUSD"))
        self.assertEqual(t.calls, [])
        with sp.owner_scope(OWNER):
            b = run(ad.arb_book("BTCUSD", depth=5))
        self.assertEqual((b.venue, b.symbol, len(b.bids)), ("binance_us", "BTC/USD", 5))


class ArbitrageWiringTests(_OwnerEnv):
    def test_cross_exchange_with_synthetic_counterpart_is_labelled(self):
        real = bus.to_book(bus.parse_depth(BUS_DEPTH_BTCUSD, "BTCUSD", 1_796_711_781.5))
        other = Book("synthetic_b", "BTC/USD", ((47600.0, 0.05), (47590.0, 0.2)), ((47610.0, 0.05),),
                     real.ts_ms, source="synthetic", synthetic=True)
        r = cross_exchange(real, other, bus.leg_costs("BTCUSD"), LegCosts(taker_fee=0.012), vol_per_s=0.0,
                           max_base=0.01, rebalance_by_transfer=False)
        self.assertTrue(r.synthetic)
        self.assertIn("СИНТЕТИКА", r.label)
        self.assertEqual(r.legs[0]["venue"], "binance_us")
        # комиссия Binance.US в расчёте — 0,02 % от стоимости покупки
        self.assertGreater(r.fees_usd, 0)
        w = WindowTracker(max_gap_ms=5000)
        w.observe("buy_binance_us_sell_b", real.ts_ms, r)
        w.finish()
        self.assertTrue(w.summary(exec_latency_ms=500)["synthetic"])


if __name__ == "__main__":
    unittest.main()
