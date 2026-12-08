"""Market Data Acquisition: личный режим владельца, Chainlink, Uniswap v3, JSON-RPC транспорта — без сети."""
from __future__ import annotations

import asyncio
import math
import os
import time
import unittest
from unittest import mock

from tests.helpers import fresh_env  # noqa: F401 — изоляция окружения до импорта проекта

from market_data import source_policy as sp
from market_data.adapters import chainlink as cl
from market_data.adapters import evm
from market_data.adapters.gemini import GeminiAdapter
from market_data.adapters.uniswap import SWAP_TOPIC, UniswapV3Adapter
from market_data.errors import BadRequest, DataStale, RateLimited, SourceUnavailable
from market_data.private import PrivateMarketData
from market_data.transport import SourceTransport

OWNER = 9002


def run(coro):
    return asyncio.run(coro)


def enc(*vals: int) -> str:
    return "0x" + "".join(format(v % (1 << 256), "064x") for v in vals)


def enc_str(s: str) -> str:
    b = s.encode()
    return "0x" + format(32, "064x") + format(len(b), "064x") + b.hex().ljust(64 * ((len(b) + 31) // 32), "0")


class DummyT:
    async def aclose(self):
        pass


class FakeRpc:
    """Ответы по (адрес, селектор); раунды Chainlink — словарь round_id → (цена, updated_at)."""

    def __init__(self, calls=None, rounds=None, logs=None, head=1000, head_ts=None):
        self.calls, self.rounds, self.logs = calls or {}, rounds or {}, logs or []
        self.head, self.head_ts = head, head_ts or int(time.time())
        self.t = DummyT()
        self.n = 0

    def _call(self, to, data):
        self.n += 1
        if data.startswith(cl.SEL_ROUND):
            rid = int(data[10:], 16)
            if rid not in self.rounds:
                return enc(rid, 0, 0, 0, rid)
            price, upd = self.rounds[rid]
            return enc(rid, int(price * 1e8), upd, upd, rid)
        return self.calls[(to.lower(), data)]

    async def eth_call(self, to, data, *, ttl=0.0, max_age=None):
        return self._call(to, data), time.time()

    async def batch(self, calls, *, ttl=0.0):
        out = []
        for m, p in calls:
            if m == "eth_call":
                out.append(self._call(p[0]["to"], p[0]["data"]))
            elif m == "eth_getBlockByNumber":
                out.append({"number": hex(self.head), "timestamp": hex(self.head_ts)})
        return out

    async def block_number(self):
        return self.head

    async def get_logs(self, address, topics, a, b):
        return [lg for lg in self.logs if a <= int(lg["blockNumber"], 16) <= b]


def chainlink_rpc(price=50000.0, upd=None, desc="BTC / USD", answered_delta=0):
    addr = cl.FEEDS[("arbitrum", "BTCUSD")][0].lower()
    upd = upd if upd is not None else int(time.time()) - 5
    rid = (3 << 64) | 10
    return FakeRpc(calls={(addr, cl.SEL_DESC): enc_str(desc), (addr, cl.SEL_DEC): enc(8),
                          (addr, cl.SEL_LATEST): enc(rid, int(price * 1e8), upd, upd, rid - answered_delta)},
                   rounds={**{(3 << 64) | i: (price + i, 1_700_000_000 + i * 60) for i in range(1, 11)},
                           **{(2 << 64) | i: (price - 100 + i, 1_690_000_000 + i * 60) for i in range(1, 6)}})


USDC, WETH = "0x" + "a" * 40, "0x" + "b" * 40
POOL = "0x88e6A0c2dDD26FEEb64F039a2c41296FcB3f5640".lower()


def sqrt_for_eth(eth_usdc: float) -> int:
    return int(math.sqrt((1 / eth_usdc) * 10 ** 12) * 2 ** 96)


def uniswap_rpc(eth_price=2000.0, sym1="WETH", fee=500, logs=None, head=1000, head_ts=None):
    return FakeRpc(calls={(POOL, "0x0dfe1681"): enc(int(USDC, 16)), (POOL, "0xd21220a7"): enc(int(WETH, 16)),
                          (USDC, "0x95d89b41"): enc_str("USDC"), (USDC, "0x313ce567"): enc(6),
                          (WETH, "0x95d89b41"): enc_str(sym1), (WETH, "0x313ce567"): enc(18),
                          (POOL, "0xddca3f43"): enc(fee),
                          (POOL, "0x3850c7bd"): enc(sqrt_for_eth(eth_price), 0, 0, 0, 0, 0, 1)},
                   logs=logs, head=head, head_ts=head_ts)


def swap_log(block, idx, ts, usdc, weth, eth_price):
    return {"blockNumber": hex(block), "logIndex": hex(idx), "blockTimestamp": hex(ts), "removed": False,
            "topics": [SWAP_TOPIC], "data": enc(int(usdc * 1e6), int(weth * 1e18), sqrt_for_eth(eth_price), 1, 0)}


GEMINI_TICKER = {"bid": "47219.29", "ask": "47240.00", "last": "47219.29",
                 "volume": {"BTC": "12.5", "USD": "590000", "timestamp": 1}}


class FakeT:
    """Транспорт без сети: ответы по пути; ПЕРЕД ответом — та же проверка Source Policy, что у настоящего."""

    def __init__(self, bodies, age=0.0, source="gemini", market="spot"):
        self.bodies, self.age, self.source, self.market, self.n = bodies, age, source, market, 0

    async def get_json(self, path, params=None, *, ttl=0.0, cost=1.0, max_age=None, json_body=None):
        sp.check(self.source, sp.current_purpose(), self.market)
        self.n += 1
        return self.bodies[path], time.time() - self.age

    async def aclose(self):
        pass


class GeminiTests(unittest.TestCase):
    def setUp(self):
        self._env = mock.patch.dict(os.environ, {"OWNER_TELEGRAM_IDS": str(OWNER)})
        self._env.start()

    def tearDown(self):
        self._env.stop()

    def test_gemini_is_owner_only(self):
        ad = GeminiAdapter(FakeT({"/v1/pubticker/btcusd": GEMINI_TICKER}))
        with self.assertRaises(sp.PolicyDenied):
            run(ad.quote("spot", "BTCUSD"))
        with sp.owner_scope(OWNER):
            for pu in ("display", "reference", "research", "store"):
                self.assertFalse(sp.allowed("gemini", pu, "spot"), pu)
            self.assertTrue(sp.allowed("gemini", "private_reference", "spot"))

    def test_quote_candles_trades_parsing(self):
        now = int(time.time() * 1000)
        m0 = now - now % 60000
        ad = GeminiAdapter(FakeT({
            "/v1/pubticker/ethusd": {"bid": "1427.1", "ask": "1427.5", "last": "1427.3",
                                     "volume": {"ETH": "100", "USD": "142700", "timestamp": 1}},
            "/v2/candles/btcusd/1m": [[m0, 10, 12, 9, 11, 1.5], [m0 - 60000, 9, 10, 8, 10, 2.0], [m0 - 30000, 1, 1, 1, 1, 1]],
            "/v1/trades/btcusd": [{"timestampms": now, "tid": 2, "price": "11", "amount": "0.5", "type": "buy"},
                                  {"timestampms": now - 5, "tid": 1, "price": "10", "amount": "0.1", "type": "sell"}]}))
        with sp.owner_scope(OWNER):
            q = run(ad.quote("spot", "ETH/USD"))
            c = run(ad.candles("spot", "BTCUSD", "1m"))
            t = run(ad.trades("spot", "BTCUSD"))
        self.assertEqual((q.symbol, q.quote, q.bid, q.ask, q.volume_24h), ("ETHUSD", "USD", 1427.1, 1427.5, 100.0))
        self.assertEqual([x.open_time for x in c], [m0 - 60000, m0])          # невыровненная строка отброшена
        self.assertEqual((c[0].closed, c[1].closed), (True, False))
        self.assertEqual([x.trade_id for x in t], ["1", "2"])
        self.assertEqual(t[1].taker_side, "buy")
        with self.assertRaises(BadRequest):
            with sp.owner_scope(OWNER):
                run(ad.quote("spot", "BTCUSDT"))                              # USDT-пары нет: не подставляется


class PrivateScopeTests(unittest.TestCase):
    def setUp(self):
        self._env = mock.patch.dict(os.environ, {"OWNER_TELEGRAM_IDS": str(OWNER), "SAFETY_MAX_DATA_AGE_SEC": "60"})
        self._env.start()

    def tearDown(self):
        self._env.stop()

    def test_private_purposes_only_inside_owner_scope(self):
        self.assertFalse(sp.allowed("uniswap_v3", "private_research", "dex"))
        self.assertFalse(sp.allowed("chainlink", "collect", "oracle"))      # источник только для владельца
        with sp.owner_scope(OWNER):
            self.assertTrue(sp.allowed("uniswap_v3", "private_research", "dex"))
            self.assertTrue(sp.allowed("chainlink", "private_reference", "oracle"))
            self.assertTrue(sp.allowed("chainlink", "collect", "oracle"))
        self.assertFalse(sp.in_owner_scope())

    def test_owner_scope_rejects_non_owner_and_garbage(self):
        for uid in (123, None, "x", ""):
            with self.assertRaises(sp.PolicyDenied):
                with sp.owner_scope(uid):
                    pass
        with mock.patch.dict(os.environ, {"OWNER_TELEGRAM_IDS": ""}):
            with self.assertRaises(sp.PolicyDenied):
                with sp.owner_scope(OWNER):
                    pass

    def test_private_permission_never_grants_commercial_use(self):
        with sp.owner_scope(OWNER):
            for pu in ("display", "reference", "research", "store"):
                self.assertFalse(sp.allowed("chainlink", pu, "oracle"), pu)
            for pu in ("display", "reference"):
                self.assertFalse(sp.allowed("uniswap_v3", pu, "dex"), pu)
            # коммерческие решения прежних источников не изменились
            self.assertFalse(sp.allowed("binance", "display", "spot"))
            self.assertFalse(sp.allowed("binance", "reference", "spot"))
            self.assertFalse(sp.allowed("binance", "private_reference", "spot"))
            self.assertFalse(sp.allowed("coinbase", "private_research", "spot"))

    def test_private_only_source_cannot_get_commercial_permissions(self):
        with self.assertRaises(ValueError):
            sp.register(sp.SourcePolicy(source="x_private", status="approved", private_only=True,
                                        permissions=frozenset({"display"})))
        self.assertNotIn("x_private", sp.POLICIES)

    def test_env_deny_narrows_private_sources(self):
        with mock.patch.dict(os.environ, {"MDE_POLICY_DENY": "chainlink:*,uniswap_v3:private_reference"}):
            with sp.owner_scope(OWNER):
                self.assertFalse(sp.allowed("chainlink", "private_reference", "oracle"))
                self.assertFalse(sp.allowed("uniswap_v3", "private_reference", "dex"))
                self.assertTrue(sp.allowed("uniswap_v3", "private_research", "dex"))

    def test_host_whitelist(self):
        with sp.owner_scope(OWNER):
            self.assertTrue(sp.allowed("chainlink", "collect", "oracle", "https://arbitrum-one-rpc.publicnode.com"))
            self.assertFalse(sp.allowed("chainlink", "collect", "oracle", "https://mainnet.base.org"))


class ChainlinkTests(unittest.TestCase):
    def setUp(self):
        self._env = mock.patch.dict(os.environ, {"OWNER_TELEGRAM_IDS": str(OWNER)})
        self._env.start()

    def tearDown(self):
        self._env.stop()

    def test_quote_uses_round_time_and_usd(self):
        upd = int(time.time()) - 30
        q = run(cl.ChainlinkAdapter("arbitrum", rpc=chainlink_rpc(51234.5, upd)).quote("oracle", "BTC/USD"))
        self.assertEqual((q.source, q.market, q.symbol, q.quote), ("chainlink", "oracle", "BTCUSD", "USD"))
        self.assertAlmostEqual(q.last, 51234.5)
        self.assertIsNone(q.bid)
        self.assertGreaterEqual(q.price_age_sec(), 29)           # возраст — по раунду, а не по ответу узла

    def test_wrong_contract_description_is_rejected(self):
        with self.assertRaises(SourceUnavailable):
            run(cl.ChainlinkAdapter("arbitrum", rpc=chainlink_rpc(desc="ETH / USD")).quote("oracle", "BTCUSD"))

    def test_carried_over_answer_is_rejected(self):
        with self.assertRaises(SourceUnavailable):
            run(cl.ChainlinkAdapter("arbitrum", rpc=chainlink_rpc(answered_delta=1)).quote("oracle", "BTCUSD"))

    def test_unknown_feed(self):
        with self.assertRaises(BadRequest):
            run(cl.ChainlinkAdapter("arbitrum", rpc=chainlink_rpc()).quote("oracle", "DOGEUSD"))

    def test_rounds_cross_phase_boundary_in_order(self):
        rows = run(cl.ChainlinkAdapter("arbitrum", rpc=chainlink_rpc()).rounds("BTCUSD", count=13))
        self.assertEqual(len(rows), 13)
        ids = [r["round_id"] for r in rows]
        self.assertEqual(ids, sorted(ids))
        self.assertEqual(rows[0]["phase"], 2)                    # 3 последних раунда прошлой фазы
        self.assertEqual([r["agg_round"] for r in rows[:3]], [3, 4, 5])
        self.assertEqual(rows[-1]["agg_round"], 10)


class UniswapTests(unittest.TestCase):
    def test_pool_price_and_token_check(self):
        q = run(UniswapV3Adapter("ethereum", rpc=uniswap_rpc(2000.0)).quote("dex", "ETHUSDC"))
        self.assertEqual((q.symbol, q.base, q.quote, q.market), ("ETHUSDC", "ETH", "USDC", "dex"))
        self.assertAlmostEqual(q.last, 2000.0, delta=0.01)
        with self.assertRaises(SourceUnavailable):
            run(UniswapV3Adapter("ethereum", rpc=uniswap_rpc(sym1="WBTC")).quote("dex", "ETHUSDC"))
        with self.assertRaises(SourceUnavailable):
            run(UniswapV3Adapter("ethereum", rpc=uniswap_rpc(fee=3000)).quote("dex", "ETHUSDC"))

    def test_swap_decoding_side_qty_price(self):
        ad = UniswapV3Adapter("ethereum", rpc=uniswap_rpc())
        m = run(ad.meta("ETHUSDC"))
        buy = ad.parse_swap(m, swap_log(10, 1, 1_700_000_000, 2001.0, -1.0, 2001.0))   # пул отдал WETH
        sell = ad.parse_swap(m, swap_log(10, 2, 1_700_000_000, -999.0, 0.5, 1998.0))
        self.assertEqual((buy.taker_side, sell.taker_side), ("buy", "sell"))
        self.assertAlmostEqual(buy.qty, 1.0)
        self.assertAlmostEqual(sell.qty, 0.5)
        self.assertAlmostEqual(buy.price, 2001.0, delta=0.01)
        self.assertEqual(buy.trade_id, "10:1")
        self.assertEqual(buy.ts, 1_700_000_000_000)

    def test_candles_from_swaps_leave_gaps_and_mark_open_interval(self):
        t0 = 1_700_000_040 - 1_700_000_040 % 60
        logs = [swap_log(100, 0, t0 + 1, 2000, -1, 2000.0), swap_log(101, 0, t0 + 30, 2010, -1, 2010.0),
                swap_log(102, 0, t0 + 50, -995, 0.5, 1990.0),
                swap_log(110, 0, t0 + 185, 2005, -1, 2005.0)]                         # минута t0+180, пропуск 2 минут
        ad = UniswapV3Adapter("ethereum", rpc=uniswap_rpc(logs=logs, head=120, head_ts=t0 + 200))
        rows = run(ad.candles_range("dex", "ETHUSDC", "1m", t0 * 1000, (t0 + 240) * 1000))
        self.assertEqual([c.open_time // 1000 - t0 for c in rows], [0, 180])            # пропуски не выдуманы
        c = rows[0]
        self.assertEqual(tuple(round(x, 6) for x in (c.open, c.high, c.low, c.close)), (2000.0, 2010.0, 1990.0, 1990.0))
        self.assertAlmostEqual(c.volume, 2.5)
        self.assertTrue(c.closed)
        self.assertFalse(rows[1].closed)                                                 # интервал ещё идёт


class PrivateReferenceTests(unittest.TestCase):
    def setUp(self):
        self._env = mock.patch.dict(os.environ, {"OWNER_TELEGRAM_IDS": str(OWNER), "SAFETY_MAX_DATA_AGE_SEC": "60"})
        self._env.start()

    def tearDown(self):
        self._env.stop()

    def svc(self, upd_age=5, eth_head_age=3, gemini_age=0.0, live=True, book=None):
        lq = None
        if live:
            lq = live_quotes()
            now = time.time()
            lq.on_message(book or {"u": 1, "E": int((now - gemini_age) * 1e9), "s": "BTCUSD", "b": "47219.29",
                                   "B": "0.5", "a": "47240.0", "A": "0.4"}, now)
        return PrivateMarketData({
            "gemini": GeminiAdapter(FakeT({"/v1/pubticker/btcusd": GEMINI_TICKER}, age=gemini_age)),
            "chainlink": cl.ChainlinkAdapter("arbitrum", rpc=chainlink_rpc(50000.0, int(time.time()) - upd_age)),
            "uniswap_v3": UniswapV3Adapter("ethereum", rpc=uniswap_rpc(head_ts=int(time.time()) - eth_head_age))},
            live=lq)

    def test_fresh_reference_has_label_and_mode(self):
        r = run(self.svc().reference_quote(OWNER, "BTCUSD"))
        self.assertEqual((r["source"], r["market"], r["quote_asset"], r["mode"]),
                         ("gemini", "spot", "USD", "private_paper_trading"))
        self.assertEqual((r["bid"], r["ask"]), (47219.29, 47240.0))
        self.assertAlmostEqual(r["price"], (47219.29 + 47240.0) / 2)
        self.assertIn("Gemini", r["label"])
        self.assertIsNotNone(r["event_ts"])
        self.assertEqual(r["max_age_sec"], 60.0)
        r = run(self.svc().reference_quote(OWNER, "BTCUSD.ORACLE"))
        self.assertEqual((r["source"], r["quote_asset"]), ("chainlink", "USD"))
        self.assertIn("не котировка конкретной биржи", r["label"])
        r = run(self.svc().reference_quote(OWNER, "ETHUSDC"))
        self.assertEqual((r["source"], r["quote_asset"]), ("uniswap_v3", "USDC"))
        self.assertIn("DEX", r["label"])

    def test_stale_oracle_is_rejected_with_unchanged_safety_limit(self):
        with self.assertRaises(DataStale):
            run(self.svc(upd_age=300).reference_quote(OWNER, "BTCUSD.ORACLE"))
        with self.assertRaises(DataStale):
            run(self.svc(gemini_age=120).reference_quote(OWNER, "BTCUSD"))

    def test_non_owner_gets_nothing_and_no_rpc_call(self):
        s = self.svc()
        with self.assertRaises(sp.PolicyDenied):
            run(s.reference_quote(123, "BTCUSD"))
        self.assertEqual(s.adapters["chainlink"].rpc.n, 0)
        self.assertEqual(s.adapters["gemini"].t.n, 0)

    def test_no_reference_for_unknown_symbol_and_without_safety_limit(self):
        with self.assertRaises(SourceUnavailable):
            run(self.svc().reference_quote(OWNER, "BTCUSDT"))                 # USDT ≠ USD: эталон не подставляется
        with mock.patch.dict(os.environ, {"SAFETY_MAX_DATA_AGE_SEC": ""}):
            with self.assertRaises(SourceUnavailable):
                run(self.svc().reference_quote(OWNER, "BTCUSD"))

    # --- аудит §2: лимиты ---
    def test_max_age_cannot_exceed_safety_limit_or_be_invalid(self):
        s = self.svc()
        for bad in (61, 120, 1e9, math.inf, -math.inf, math.nan, 0, -5, "abc", "nan"):
            with self.subTest(max_age=bad), self.assertRaises(SourceUnavailable):
                run(s.reference_quote(OWNER, "BTCUSD", max_age=bad))
        self.assertEqual(run(s.reference_quote(OWNER, "BTCUSD", max_age=30))["max_age_sec"], 30.0)  # сужение — можно

    def test_invalid_safety_limit_in_env_refuses(self):
        for raw in ("nan", "inf", "-inf", "0", "-60", "abc", " "):
            with self.subTest(env=raw), mock.patch.dict(os.environ, {"SAFETY_MAX_DATA_AGE_SEC": raw}):
                with self.assertRaises(SourceUnavailable):
                    run(self.svc().reference_quote(OWNER, "BTCUSD"))

    def test_limit_checked_before_any_network_call(self):
        s = self.svc()
        with self.assertRaises(SourceUnavailable):
            run(s.reference_quote(OWNER, "BTCUSD.ORACLE", max_age=math.inf))
        self.assertEqual(s.adapters["chainlink"].rpc.n, 0)

    # --- аудит §2: REST-снимок не эталон ---
    def test_rest_snapshot_without_event_time_is_not_reference(self):
        s = self.svc(live=False)
        with self.assertRaises(SourceUnavailable):
            run(s.reference_quote(OWNER, "BTCUSD"))
        self.assertEqual(s.adapters["gemini"].t.n, 0)                       # REST даже не запрашивался

    def test_live_stream_stale_or_disconnected_refuses(self):
        s = self.svc()
        s.live.stream.stats.last_msg_at = time.time() - 120                # поток молчит
        with self.assertRaises(SourceUnavailable):
            run(s.reference_quote(OWNER, "BTCUSD"))
        s = self.svc()
        s.live.stream.connected = False
        with self.assertRaises(SourceUnavailable):
            run(s.reference_quote(OWNER, "BTCUSD"))

    def test_old_exchange_event_is_stale_even_if_received_now(self):
        with self.assertRaises(DataStale):
            run(self.svc(gemini_age=90).reference_quote(OWNER, "BTCUSD"))

    def test_symbol_without_live_event_refuses(self):
        with self.assertRaises(SourceUnavailable):
            run(self.svc().reference_quote(OWNER, "ETHUSD"))                # события книги ETH ещё не было

    # --- аудит §2: источник / рынок / символ / валюта / bid-ask / спред ---
    def _with_quote(self, **over):
        from market_data.models import Quote
        now = time.time()
        base = dict(source="gemini", market="spot", symbol="BTCUSD", base="BTC", quote="USD", last=None,
                    bid=100.0, ask=100.1, volume_24h=None, quote_volume_24h=None, change_24h_pct=None,
                    exchange_ts=int(now * 1000), received_at=now)
        base.update(over)
        q = Quote(**base)

        class Live:
            def quote(self, sym, max_age):
                return q

            async def stop(self):
                pass
        s = self.svc(live=False)
        s.live = Live()
        return s

    def test_mismatched_response_identity_refused(self):
        for over in ({"source": "kraken"}, {"market": "linear"}, {"symbol": "ETHUSD"}, {"quote": "USDT"},
                     {"fallback": True}):
            with self.subTest(**{k: str(v) for k, v in over.items()}), self.assertRaises(SourceUnavailable):
                run(self._with_quote(**over).reference_quote(OWNER, "BTCUSD"))

    def test_bad_bid_ask_and_spread_refused(self):
        cases = ({"bid": None}, {"ask": None}, {"bid": 0.0}, {"bid": -1.0}, {"ask": math.inf}, {"bid": math.nan},
                 {"bid": 101.0, "ask": 100.0}, {"bid": 100.0, "ask": 102.0}, {"exchange_ts": None})
        for over in cases:
            with self.subTest(**{k: str(v) for k, v in over.items()}):
                with self.assertRaises((SourceUnavailable, DataStale)):
                    run(self._with_quote(**over).reference_quote(OWNER, "BTCUSD"))
        r = run(self._with_quote().reference_quote(OWNER, "BTCUSD"))
        self.assertAlmostEqual(r["price"], 100.05)

    def test_future_event_time_refused(self):
        with self.assertRaises(SourceUnavailable):
            run(self._with_quote(exchange_ts=int((time.time() + 60) * 1000),
                                 received_at=time.time() + 60).reference_quote(OWNER, "BTCUSD"))


def live_quotes(**kw):
    """GeminiLiveQuotes без сети: поток помечен подключённым, события подаются в on_message."""
    from market_data.adapters.gemini import GeminiLiveQuotes

    async def no_connect(url):
        raise AssertionError("сеть не должна вызываться")
    lq = GeminiLiveQuotes(connect=no_connect, **kw)
    lq.stream.connected = True
    lq.stream.stats.last_msg_at = time.time()
    return lq


class GeminiLiveQuotesTests(unittest.TestCase):
    def book(self, u, b="100", a="101", s="BTCUSD", age=0.0, **extra):
        return {"u": u, "E": int((time.time() - age) * 1e9), "s": s, "b": b, "B": "1", "a": a, "A": "1", **extra}

    def test_event_time_in_ns_and_receive_time_kept_separately(self):
        lq = live_quotes()
        now = time.time()
        lq.on_message(self.book(1, age=2.0), now)
        q = lq.quote("BTCUSD", 60)
        self.assertAlmostEqual(q.exchange_ts / 1000, now - 2.0, delta=0.05)
        self.assertAlmostEqual(q.received_at, now, delta=0.001)
        self.assertGreaterEqual(q.field_age("bid"), 1.9)                     # возраст — по времени биржи

    def test_invalid_events_dropped_and_counted(self):
        lq = live_quotes()
        bad = [self.book(1, b="0"), self.book(2, a="-1"), self.book(3, b="nan"), self.book(4, b="inf"),
               self.book(5, b="102", a="101"), self.book(6, s="DOGEUSD"), {"u": 7, "s": "BTCUSD", "b": "1", "a": "2"},
               {**self.book(8), "u": "x"}, {"foo": 1}]
        for m in bad:
            lq.on_message(m, time.time())
        self.assertEqual(lq.counters["invalid"], 8)
        self.assertEqual(lq.counters["unknown"], 1)
        with self.assertRaises(SourceUnavailable):
            lq.quote("BTCUSD", 60)

    def test_sequence_out_of_order_and_duplicate_trades(self):
        lq = live_quotes()
        lq.on_message(self.book(10, b="100", a="101"), time.time())
        lq.on_message(self.book(9, b="1", a="2"), time.time())              # откат — отброшен
        lq.on_message(self.book(10, b="1", a="2"), time.time())             # повтор — отброшен
        self.assertEqual(lq.counters["out_of_order"], 2)
        self.assertEqual(lq.quote("BTCUSD", 60).bid, 100.0)
        tr = {"E": int(time.time() * 1e9), "s": "BTCUSD", "t": 5, "p": "100.5", "q": "0.1", "m": True}
        lq.on_message(tr, time.time())
        lq.on_message(tr, time.time())
        self.assertEqual((lq.counters["trade"], lq.counters["duplicate_trade"]), (1, 1))
        self.assertEqual(lq.quote("BTCUSD", 60).last, 100.5)

    def test_trade_does_not_refresh_book_age(self):
        lq = live_quotes()
        lq.on_message(self.book(1, age=90), time.time())
        lq.on_message({"E": int(time.time() * 1e9), "s": "BTCUSD", "t": 1, "p": "100.5", "q": "1"}, time.time())
        with self.assertRaises(DataStale):
            lq.quote("BTCUSD", 60)

    def test_issued_quote_is_a_snapshot(self):
        lq = live_quotes()
        lq.on_message(self.book(1), time.time())
        q = lq.quote("BTCUSD", 60)
        lq.on_message({"E": int(time.time() * 1e9), "s": "BTCUSD", "t": 1, "p": "555", "q": "1"}, time.time())
        self.assertIsNone(q.last)

    def test_disconnect_resets_state(self):
        lq = live_quotes()
        lq.on_message(self.book(5), time.time())
        lq._on_state("disconnected", {})
        self.assertEqual((lq.quotes, lq.last_u, lq.counters["resets"]), ({}, {}, 1))
        lq.on_message(self.book(1), time.time())                             # после переподключения u может начаться заново
        self.assertEqual(lq.quote("BTCUSD", 60).bid, 100.0)

    def test_reconnect_resubscribes_and_recovers_with_fake_socket(self):
        """Две сессии: первая обрывается, вторая получает событие; подписка повторяется; политика — только владелец."""
        import json as _json
        sent, sessions = [], []

        class Conn:
            def __init__(self, msgs):
                self.msgs = list(msgs)

            async def send_str(self, s):
                sent.append(_json.loads(s))

            async def receive_text(self, timeout):
                if self.msgs:
                    return self.msgs.pop(0)
                from market_data.ws import ConnectionClosed
                raise ConnectionClosed("closed")

            async def close(self):
                pass

        ack = _json.dumps({"id": "1", "status": 200})

        async def connect(url):
            self.assertEqual(url, "wss://ws.gemini.com")
            n = len(sessions)
            sessions.append(n)
            return Conn([ack, _json.dumps(self.book(100 if n == 0 else 1))])

        async def no_sleep(_):
            return None

        from market_data.adapters.gemini import GeminiLiveQuotes
        lq = GeminiLiveQuotes(("BTCUSD",), connect=connect, sleep=no_sleep)
        states = []
        orig = lq._on_state
        lq.stream.on_state = lambda st, info: (states.append(st), orig(st, info))

        async def go():
            with sp.owner_scope(OWNER):
                await lq.stream.run(max_sessions=2)
        with mock.patch.dict(os.environ, {"OWNER_TELEGRAM_IDS": str(OWNER)}):
            run(go())
            self.assertEqual(states, ["connected", "disconnected", "connected", "disconnected"])
            self.assertEqual(len(sent), 2)
            self.assertEqual(sent[0]["method"], "subscribe")
            self.assertEqual(sorted(sent[0]["params"]), ["btcusd@bookTicker", "btcusd@trade"])
            self.assertEqual(lq.counters["book"], 2)                        # второе событие (u=1) принято после сброса
            self.assertEqual(lq.counters["resets"], 2)
            self.assertEqual(lq.stream.stats.messages, 2)                    # ack подписки — не рыночное событие
            with self.assertRaises(sp.PolicyDenied):                         # вне личного режима — нет подключения
                run(GeminiLiveQuotes(("BTCUSD",), connect=connect, sleep=no_sleep).stream.run(max_sessions=1))
            self.assertEqual(len(sessions), 2)


class RpcTransportTests(unittest.TestCase):
    def test_rpc_error_classification(self):
        self.assertIsInstance(evm.classify(200, {"error": {"message": "Archive requests require a personal token"}},
                                           {}), evm.HistoryTooDeep)
        self.assertIsInstance(evm.classify(200, {"error": {"message": "Too many requests"}}, {}), RateLimited)
        self.assertIsInstance(evm.classify(200, [{"result": "0x"}, {"error": {"message": "execution reverted"}}], {}),
                              BadRequest)
        self.assertIsNone(evm.classify(200, {"result": "0x1"}, {}))

    def test_policy_checked_before_cache_and_network(self):
        t = SourceTransport("chainlink.oracle", (evm.CHAINS["arbitrum"],), capacity=1, rate=1,
                            session_factory=lambda: (_ for _ in ()).throw(AssertionError("сеть не должна вызываться")))
        with self.assertRaises(sp.PolicyDenied):
            run(t.post_json("/", {"jsonrpc": "2.0", "id": 1, "method": "eth_blockNumber", "params": []}))

    def test_post_uses_body_in_cache_key(self):
        calls = []

        class Resp:
            status, headers = 200, {}

            def __init__(self, body):
                self._b = body

            async def json(self, content_type=None):
                return self._b

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

        class Sess:
            closed = False

            def post(self, url, params=None, json=None):
                calls.append(json)
                return Resp({"jsonrpc": "2.0", "id": 1, "result": hex(len(calls))})

            async def close(self):
                pass

        t = SourceTransport("uniswap_v3.dex", (evm.CHAINS["ethereum"],), capacity=5, rate=5,
                            session_factory=Sess, classify=evm.classify)

        async def go():
            a = await t.post_json("/", {"method": "a"}, ttl=60)
            b = await t.post_json("/", {"method": "a"}, ttl=60)
            c = await t.post_json("/", {"method": "b"}, ttl=60)
            return a[0]["result"], b[0]["result"], c[0]["result"]
        self.assertEqual(run(go()), ("0x1", "0x1", "0x2"))
        self.assertEqual(len(calls), 2)


if __name__ == "__main__":
    unittest.main()


class PrivateStoreTests(unittest.TestCase):
    def setUp(self):
        import tempfile
        self._env = mock.patch.dict(os.environ, {"OWNER_TELEGRAM_IDS": str(OWNER), "MDE_DB_PATH": ""})
        self._env.start()
        self.dir = tempfile.mkdtemp()

    def tearDown(self):
        import shutil
        self._env.stop()
        shutil.rmtree(self.dir, ignore_errors=True)

    def _candles(self):
        from market_data.models import Candle
        t = 1_700_000_040_000 - 1_700_000_040_000 % 60000
        return [Candle("gemini", "spot", "BTCUSD", "1m", t + i * 60000, 10, 11, 9, 10, 1.0, None, True) for i in range(3)]

    def test_private_store_only_inside_owner_scope_and_never_in_common_store(self):
        from market_data.history import HistoryStore
        priv = HistoryStore(os.path.join(self.dir, "private.db"), store_purpose="private_store")
        common = HistoryStore(os.path.join(self.dir, "common.db"))
        with self.assertRaises(sp.PolicyDenied):
            priv.write(self._candles(), "t")                              # вне личного режима
        with sp.owner_scope(OWNER):
            self.assertEqual(priv.write(self._candles(), "t")["new"], 3)
            with self.assertRaises(sp.PolicyDenied):
                common.write(self._candles(), "t")                        # общее хранилище — нельзя
        with self.assertRaises(ValueError):
            HistoryStore(os.path.join(self.dir, "x.db"), store_purpose="display")

    def test_private_collect_refuses_common_store(self):
        from market_data.history import HistoryStore
        svc = PrivateMarketData({"gemini": GeminiAdapter(FakeT({}))})
        with self.assertRaises(sp.PolicyDenied):
            run(svc.collect(OWNER, HistoryStore(os.path.join(self.dir, "c.db")), "gemini", "spot", "BTCUSD", "1m", 0))
