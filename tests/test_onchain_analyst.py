"""On-Chain Analyst: разбор событий пула Uniswap v3 и переводов, состояние пула (sqrtPrice → цена, tick),
аномалии потоков (робастная z) и падения ликвидности, активность сети, отсутствие атрибуции адресов,
честная деградация до «unavailable» (не владелец, Source Policy, ошибка узла). Без сети: синтетические логи."""
from __future__ import annotations

import json
import math
import os
import unittest
from types import SimpleNamespace
from unittest import mock

from tests.helpers import fresh_env  # noqa: F401

from corp import onchain as oc
from market_data.adapters.uniswap import SEL, SWAP_TOPIC
from market_data.errors import SourceUnavailable

OWNER = 9002
POOL = "0x88e6a0c2ddd26feeb64f039a2c41296fcb3f5640"
USDC = "0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48"
WETH = "0xc02aaa39b223fe8d0a0e5c4f27ead9083c756cc2"
#: как пул WETH/USDC 0.05 % в Ethereum: token0 = USDC (6), token1 = WETH (18) → базовый актив — token1
META = {"symbol": "ETHUSDC", "address": POOL, "base_is_token0": False, "dec0": 6, "dec1": 18, "base": "ETH",
        "quote": "USDC", "fee": 500}
L0 = 10 ** 22


def w(x: int) -> str:
    return format(x % (1 << 256), "064x")


def topic_addr(a: str) -> str:
    return "0x" + "0" * 24 + a[2:].lower()


def sqrt_for(price_eth_usdc: float) -> tuple[int, int]:
    """sqrtPriceX96 и tick для цены ETH в USDC (token0 = USDC, token1 = WETH)."""
    p01 = (1.0 / price_eth_usdc) * 10 ** (18 - 6)          # сырая цена token0 в token1
    return int(math.sqrt(p01) * 2 ** 96), math.floor(math.log(p01) / math.log(1.0001))


def swap_log(block, idx, eth_into_pool: float, price=3000.0, liq=L0, sender="0x" + "11" * 20,
             recipient="0x" + "22" * 20):
    sq, tick = sqrt_for(price)
    a1 = int(eth_into_pool * 1e18)
    a0 = -int(eth_into_pool * price * 1e6)
    return {"address": POOL, "blockNumber": hex(block), "logIndex": hex(idx), "transactionHash": f"0x{block:064x}",
            "topics": [SWAP_TOPIC, topic_addr(sender), topic_addr(recipient)],
            "data": "0x" + w(a0) + w(a1) + w(sq) + w(liq) + w(tick), "blockTimestamp": hex(1_700_000_000 + 12 * block)}


def mint_log(block, idx, eth: float, usdc: float, amount=10 ** 18, lp="0x" + "33" * 20):
    return {"address": POOL, "blockNumber": hex(block), "logIndex": hex(idx), "transactionHash": "0x01",
            "topics": [oc.MINT_TOPIC, topic_addr(lp), "0x" + w(-200000), "0x" + w(-190000)],
            "data": "0x" + w(int("44" * 20, 16)) + w(amount) + w(int(usdc * 1e6)) + w(int(eth * 1e18))}


def burn_log(block, idx, eth: float, usdc: float, amount=10 ** 18, lp="0x" + "55" * 20):
    return {"address": POOL, "blockNumber": hex(block), "logIndex": hex(idx), "transactionHash": "0x02",
            "topics": [oc.BURN_TOPIC, topic_addr(lp), "0x" + w(-200000), "0x" + w(-190000)],
            "data": "0x" + w(amount) + w(int(usdc * 1e6)) + w(int(eth * 1e18))}


def transfer_log(block, frm, to, eth: float):
    return {"address": WETH, "blockNumber": hex(block), "logIndex": "0x0", "transactionHash": "0x03",
            "topics": [oc.TRANSFER_TOPIC, topic_addr(frm), topic_addr(to)], "data": "0x" + w(int(eth * 1e18))}


def synthetic_snapshot(*, spike_block=None, spike_eth=500.0, liq_drop_after=None, usd=3010.0, labels=True):
    logs = []
    for b in range(1000, 1300):
        if b % 3 == 0:
            liq = L0 // 2 if (liq_drop_after is not None and b > liq_drop_after) else L0
            size = 0.5 + (b % 7) * 0.2
            logs.append(swap_log(b, 0, size if b % 2 else -size, liq=liq))
    if spike_block is not None:
        logs.append(swap_log(spike_block, 5, spike_eth, sender="0x" + "ab" * 20))
    logs.append(mint_log(1100, 7, 2.0, 6000.0))
    logs.append(burn_log(1200, 7, 1.0, 3000.0))
    sq, tick = sqrt_for(3000.0)
    snap = {"chain": "ethereum", "pool": META,
            "pool_states": [{"block": 1299, "sqrt_price_x96": sq, "tick": tick, "liquidity": L0}],
            "logs": logs, "block_range": {"from_block": 1000, "to_block": 1299},
            "transfer_logs": [transfer_log(1250, "0x" + "ab" * 20, POOL, 400.0),
                              transfer_log(1251, POOL, "0x" + "cd" * 20, 0.1)],
            "blocks": [{"number": hex(n), "timestamp": hex(1_700_000_000 + 12 * n), "baseFeePerGas": hex(10 ** 9 * 8),
                        "gasUsed": hex(15_000_000), "gasLimit": hex(30_000_000),
                        "tx_count": 900 if n == 1295 else 150 + n % 5} for n in range(1290, 1300)],
            "usd_price": {"asset": "ETH", "price": usd, "source": "chainlink"} if usd else None}
    if labels:
        snap["labels"] = {"0x" + "ab" * 20: "Binance hot wallet", POOL: "Uniswap"}     # непроверенные метки
    return snap


def walk(o):
    if isinstance(o, dict):
        yield o
        for v in o.values():
            yield from walk(v)
    elif isinstance(o, (list, tuple)):
        for v in o:
            yield from walk(v)


def ctx(owner=OWNER, **inp):
    return SimpleNamespace(owner_user_id=owner, input=inp, inputs={}, limitations=[], workflow_id="wf", name="onchain")


class Parsing(unittest.TestCase):
    def test_pool_state_price_and_tick(self):
        sq, tick = sqrt_for(3000.0)
        s = oc.pool_state(META, sqrt_price_x96=sq, tick=tick, liquidity=L0)
        self.assertAlmostEqual(s["price"], 3000.0, delta=0.01)
        self.assertTrue(s["tick_consistent"])
        bad = oc.pool_state(META, sqrt_price_x96=sq, tick=tick + 500, liquidity=L0)
        self.assertFalse(bad["tick_consistent"])
        st = oc.state_from_rpc(META, "0x" + w(sq) + w(tick) + w(0) * 5, "0x" + w(L0), block=5)
        self.assertEqual(st["tick"], tick)
        self.assertEqual(st["liquidity"], L0)
        neg = oc.state_from_rpc(META, "0x" + w(sq) + w(-5) + w(0) * 5, "0x" + w(L0))   # int24 со знаком
        self.assertEqual(neg["tick"], -5)

    def test_swap_mint_burn_transfer(self):
        e = oc.parse_pool_log(swap_log(10, 1, 2.0), META)
        self.assertEqual(e["kind"], "swap")
        self.assertAlmostEqual(e["base_delta"], 2.0)
        self.assertAlmostEqual(e["quote_delta"], -6000.0)
        self.assertAlmostEqual(e["price"], 3000.0, delta=0.01)
        self.assertEqual(e["ts"], 1_700_000_000 + 120)
        m = oc.parse_pool_log(mint_log(11, 0, 2.0, 6000.0), META)
        self.assertEqual((m["kind"], m["base_delta"], m["quote_delta"]), ("mint", 2.0, 6000.0))
        self.assertEqual(m["tick_lower"], -200000)
        self.assertEqual(m["addresses"]["sender"]["address"], "0x" + "44" * 20)
        b = oc.parse_pool_log(burn_log(12, 0, 1.0, 3000.0), META)
        self.assertEqual((b["kind"], b["base_delta"]), ("burn", -1.0))
        self.assertLess(b["liquidity_delta"], 0)
        self.assertIsNone(oc.parse_pool_log({"topics": ["0x" + "99" * 32], "data": "0x", "blockNumber": "0x1"}, META))
        t = oc.parse_transfer(transfer_log(5, "0x" + "ab" * 20, POOL, 3.0), {"symbol": "ETH", "decimals": 18})
        self.assertEqual(t["amount"], 3.0)
        nft = transfer_log(5, "0x" + "ab" * 20, POOL, 1.0)
        nft["topics"] = nft["topics"] + ["0x" + w(7)]                              # ERC-721 — не разбирается
        self.assertIsNone(oc.parse_transfer(nft, {"symbol": "ETH", "decimals": 18}))

    def test_robust_z(self):
        z = oc.robust_z([1, 1, 1, 1, 1, 1, 1, 50])
        self.assertGreater(z[-1], oc.Z_THRESHOLD)
        self.assertEqual(oc.robust_z([2, 2, 2]), [0.0, 0.0, 0.0])
        self.assertEqual(oc.robust_z([]), [])


class Analysis(unittest.TestCase):
    def test_flow_anomaly_detected_on_synthetic_spike(self):
        rep = oc.analyze(synthetic_snapshot(spike_block=1180))
        self.assertEqual(rep["status"], "ok", rep["gaps"])
        fl = rep["anomalies"]["flagged"]
        self.assertTrue(any(f["metric"] == "volume_value" and f["bucket_from_block"] <= 1180 <= f["bucket_to_block"]
                            for f in fl), fl)
        self.assertEqual(rep["capital_flow"]["value_unit"], "USD")
        big = rep["large_flows"]
        self.assertEqual(big[0]["kind"], "swap")
        self.assertAlmostEqual(big[0]["value"], 500 * 3010.0, delta=1.0)          # по цене Chainlink
        self.assertTrue(any(b["kind"] == "transfer" and b["amount"] == 400.0 for b in big))
        self.assertFalse(any(b.get("amount") == 0.1 for b in big))               # ниже порога
        act = rep["dex_activity"]
        self.assertEqual(act["mints"], 1)
        self.assertEqual(act["burns"], 1)
        self.assertAlmostEqual(act["liquidity_added_value"], 2 * 3010.0 + 6000.0 / 3000.0 * 3010.0, delta=1.0)

    def test_no_anomaly_without_spike(self):
        rep = oc.analyze(synthetic_snapshot())
        self.assertFalse([f for f in rep["anomalies"]["flagged"] if f["metric"] == "volume_value"])

    def test_liquidity_drop_flagged(self):
        rep = oc.analyze(synthetic_snapshot(liq_drop_after=1150))
        liq = rep["liquidity"]
        self.assertTrue(liq["drops"])
        self.assertAlmostEqual(liq["max_drop_pct"], -50.0, delta=0.01)
        self.assertIn("liquidity_drops", rep["anomalies"])
        self.assertFalse(liq["drops"][0]["burn_between"])                         # причина не выдумывается
        self.assertEqual(liq["drops"][0]["tick_change"], 0)
        with_burn = oc.analyze(synthetic_snapshot(liq_drop_after=1201))["liquidity"]["drops"]
        self.assertTrue(with_burn[0]["burn_between"])                             # Burn (блок 1200) между наблюдениями

    def test_chain_activity(self):
        ca = oc.analyze(synthetic_snapshot())["chain_activity"]
        self.assertEqual(ca["status"], "ok")
        self.assertAlmostEqual(ca["block_time_mean_s"], 12.0)
        self.assertEqual(ca["base_fee_gwei_last"], 8.0)
        self.assertEqual(ca["gas_util_median"], 0.5)
        self.assertEqual([a["block"] for a in ca["tx_count_anomalies"]], [1295])

    def test_without_chainlink_values_in_pool_quote_not_usd(self):
        rep = oc.analyze(synthetic_snapshot(spike_block=1180, usd=None))
        self.assertEqual(rep["capital_flow"]["value_unit"], "USDC")
        self.assertEqual(rep["status"], "partial")
        self.assertTrue(any("Chainlink" in g for g in rep["gaps"]))

    def test_no_address_attribution(self):
        rep = oc.analyze(synthetic_snapshot(spike_block=1180))
        text = json.dumps(rep, ensure_ascii=False)
        self.assertNotIn("Binance", text)
        self.assertNotIn("Uniswap\"", text)
        self.assertEqual(rep["attribution"], "none")
        n = 0
        for d in walk(rep):
            if "address" in d and isinstance(d["address"], str) and d["address"].startswith("0x") \
                    and len(d["address"]) == 42 and set(d) >= {"address", "attribution"}:
                self.assertEqual(d["attribution"], "none")
                self.assertEqual(set(d), {"address", "attribution"})             # ни имени, ни биржи
                n += 1
        self.assertGreater(n, 0)
        for f in rep["large_flows"]:
            self.assertEqual(f["attribution"], "none")

    def test_bad_snapshot(self):
        with self.assertRaises(ValueError):
            oc.analyze({"logs": []})

    def test_task_spec_for_wiring(self):
        (t,) = oc.task_specs({"blocks": 300})
        self.assertEqual((t.name, t.agent_id, t.deps), ("onchain_analysis", oc.AGENT_ID, ()))


class FakeRpc:
    def __init__(self, logs, transfers, fail_logs=False):
        self.logs, self.transfers, self.fail_logs, self.calls = logs, transfers, fail_logs, []

    async def eth_call(self, to, data, ttl=0.0, max_age=None):
        self.calls.append(("eth_call", data))
        return ("0x" + w(int(USDC, 16)) if data == SEL["token0"] else "0x" + w(int(WETH, 16))), 0.0

    async def batch(self, calls, ttl=0.0):
        out = []
        sq, tick = sqrt_for(3000.0)
        for m, p in calls:
            if m == "eth_call" and p[0]["data"] == SEL["slot0"]:
                out.append("0x" + w(sq) + w(tick) + w(0) * 5)
            elif m == "eth_call" and p[0]["data"] == SEL["liquidity"]:
                out.append("0x" + w(L0))
            elif m == "eth_getBlockByNumber":
                n = 1299 if p[0] == "latest" else int(p[0], 16)
                out.append({"number": hex(n), "timestamp": hex(1_700_000_000 + 12 * n), "baseFeePerGas": hex(10 ** 9),
                            "gasUsed": hex(10), "gasLimit": hex(20), "transactions": ["0xaa"] * 100})
        return out

    async def get_logs(self, address, topics, a, b):
        self.calls.append(("get_logs", address, a, b))
        if self.fail_logs:
            raise SourceUnavailable("rpc: узел не ответил")
        if address == POOL:
            return [lg for lg in self.logs if a <= int(lg["blockNumber"], 16) <= b]
        return [lg for lg in self.transfers if a <= int(lg["blockNumber"], 16) <= b
                and (topics[1] is None or lg["topics"][1] == topics[1]) and (len(topics) < 3 or lg["topics"][2] == topics[2])]


class FakeUniswap:
    def __init__(self, rpc):
        self.rpc = rpc

    async def meta(self, symbol):
        return dict(META)


class FakeChainlink:
    def __init__(self, fail=False):
        self.fail = fail

    async def quote(self, market, symbol, max_age=None):
        if self.fail:
            raise SourceUnavailable("chainlink: узел не ответил")
        return SimpleNamespace(last=3010.0, exchange_ts=1_700_000_000_000)


class Handler(unittest.TestCase):
    def setUp(self):
        self._env = mock.patch.dict(os.environ, {"OWNER_TELEGRAM_IDS": str(OWNER)})
        self._env.start()
        os.environ.pop("MDE_POLICY_DENY", None)
        os.environ.pop("PRIVATE_MODES_DENY", None)

    def tearDown(self):
        self._env.stop()

    def analyst(self, **kw):
        snap = synthetic_snapshot(spike_block=1180)
        rpc = FakeRpc(snap["logs"], snap["transfer_logs"], fail_logs=kw.pop("fail_logs", False))
        cl = FakeChainlink(fail=kw.pop("cl_fail", False))
        self.rpc = rpc
        return oc.OnchainAnalyst(lambda params: oc.RpcCollector(uniswap=FakeUniswap(rpc), chainlink=cl, **params))

    def test_snapshot_mode(self):
        out = oc.OnchainAnalyst(lambda p: self.fail("сеть не должна использоваться")).h_onchain(
            ctx(snapshot=synthetic_snapshot(spike_block=1180)))
        self.assertEqual(out["mode"], "snapshot")
        self.assertEqual(out["status"], "ok")
        self.assertEqual(out["trading_permission"], "none")

    def test_live_mode_with_fake_adapters_inside_owner_scope(self):
        a = self.analyst()
        out = a.h_onchain(ctx(blocks=300))
        self.assertEqual(out["mode"], "live")
        self.assertEqual(out["status"], "ok", out.get("gaps"))
        self.assertEqual(out["block_range"], {"from_block": 1000, "to_block": 1299})
        self.assertEqual(out["usd_price"]["source"], "chainlink")
        self.assertTrue(any(f["kind"] == "transfer" for f in out["large_flows"]))   # перевод в пул 400 ETH
        self.assertEqual(out["chain_activity"]["tx_per_block_median"], 100)
        # переводы запрашиваются только с пулом в роли отправителя/получателя
        tl = [c for c in self.rpc.calls if c[0] == "get_logs" and c[1] == WETH]
        self.assertEqual(len(tl), 2)
        again = a.h_onchain(ctx(blocks=300))                                        # состояние из прошлого запуска
        self.assertEqual(again["pool_states_observed"], 1)                          # тот же блок не дублируется

    def test_partial_when_chainlink_or_logs_fail(self):
        out = self.analyst(cl_fail=True).h_onchain(ctx())
        self.assertEqual(out["status"], "partial")
        self.assertEqual(out["capital_flow"]["value_unit"], "USDC")
        out2 = self.analyst(fail_logs=True).h_onchain(ctx())
        self.assertEqual(out2["status"], "partial")
        self.assertTrue(any("события пула" in g for g in out2["gaps"]))
        self.assertEqual(out2["dex_activity"]["swaps"], 0)                         # ничего не выдумано

    def test_chainlink_denied_by_policy_is_gap_not_error(self):
        with mock.patch.dict(os.environ, {"MDE_POLICY_DENY": "chainlink:*"}):
            out = self.analyst().h_onchain(ctx())
        self.assertEqual(out["status"], "partial")
        self.assertTrue(any("Chainlink недоступна" in g for g in out["gaps"]))

    def test_unavailable_paths(self):
        a = self.analyst()
        for owner in (None, 123):
            r = a.h_onchain(ctx(owner=owner, snapshot=synthetic_snapshot()))
            self.assertEqual(r["status"], "unavailable")
            self.assertIn("владелец", r["reason"])
        self.assertEqual(a.h_onchain(ctx(live=False))["status"], "unavailable")
        with mock.patch.dict(os.environ, {"MDE_POLICY_DENY": "uniswap_v3:*"}):      # отказ ДО сети
            r = oc.OnchainAnalyst().h_onchain(ctx())
        self.assertEqual(r["status"], "unavailable")
        self.assertIn("Source Policy", r["reason"])

        class Down:
            async def collect(self):
                raise SourceUnavailable("rpc: узел не ответил")
        r = oc.OnchainAnalyst(lambda p: Down()).h_onchain(ctx())
        self.assertEqual(r["status"], "unavailable")
        self.assertIn("узел", r["reason"])
        with mock.patch.dict(os.environ, {"PRIVATE_MODES_DENY": "private_research"}):
            self.assertEqual(a.h_onchain(ctx(snapshot=synthetic_snapshot()))["status"], "unavailable")
        r = a.h_onchain(ctx(snapshot={"logs": []}))
        self.assertEqual(r["status"], "unavailable")
        self.assertEqual(r["attribution"], "none")

    def test_previous_states_give_liquidity_diff(self):
        sq, tick = sqrt_for(3100.0)
        prev = [{"block": 900, "sqrt_price_x96": sq, "tick": tick, "liquidity": 3 * L0}]
        snap = synthetic_snapshot()
        snap["logs"] = []
        out = oc.OnchainAnalyst().h_onchain(ctx(snapshot=snap, previous_states=prev))
        self.assertEqual(out["pool_states_observed"], 2)
        self.assertAlmostEqual(out["liquidity"]["change_pct"], (1 / 3 - 1) * 100, places=3)
        self.assertTrue(out["liquidity"]["drops"])


if __name__ == "__main__":
    unittest.main()
