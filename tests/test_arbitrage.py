"""Arbitrage Analyst: расчёты на синтетических данных (реальные расхождения не показываются без двух разрешённых
источников). Проверяется: комиссии каждой ноги, проход по глубине, перевод, газ, буфер задержки, капитал."""
from __future__ import annotations

import unittest

from economics.arbitrage import (Book, LegCosts, Pool, cex_dex, cross_exchange, data_readiness, dex_dex,
                                 triangular, walk, walk_quote)


def book(venue, sym, bid, ask, qty=1.0, levels=5, step=0.001, synthetic=True):
    bids = tuple((bid * (1 - step * i), qty) for i in range(levels))
    asks = tuple((ask * (1 + step * i), qty) for i in range(levels))
    return Book(venue, sym, bids, asks, 0, "synthetic", synthetic)


FEE = LegCosts(taker_fee=0.012, withdraw_fee_base=0.0001, latency_s=0.5)
CHEAP = LegCosts(taker_fee=0.001, withdraw_fee_base=0.0, latency_s=0.2)


class Basics(unittest.TestCase):
    def test_walk(self):
        lv = ((100.0, 1.0), (101.0, 1.0))
        self.assertEqual(walk(lv, 1.5), (1.5, 150.5))
        self.assertEqual(walk(lv, 5), (2.0, 201.0))
        b, s = walk_quote(lv, 150.5)
        self.assertAlmostEqual(b, 1.5)
        self.assertAlmostEqual(s, 150.5)

    def test_book_validation(self):
        with self.assertRaises(ValueError):
            Book("x", "BTC/USD", ((101.0, 1.0),), ((100.0, 1.0),), 0, "s")       # перекрещен
        with self.assertRaises(ValueError):
            Book("x", "BTC/USD", ((99.0, 1.0), (100.0, 1.0)), ((101.0, 1.0),), 0, "s")   # порядок
        with self.assertRaises(ValueError):
            Book("x", "BTC/USD", ((float("nan"), 1.0),), ((101.0, 1.0),), 0, "s")


class CrossExchange(unittest.TestCase):
    def test_small_gap_is_eaten_by_fees(self):
        a, b = book("A", "BTC/USD", 99.9, 100.0), book("B", "BTC/USD", 100.5, 100.6)   # 0,5% разрыв
        r = cross_exchange(a, b, FEE, FEE, vol_per_s=0.0)
        self.assertEqual(r.status, "no_opportunity")                       # 2×1,2% комиссий > 0,5%
        self.assertIn("СИНТЕТИКА", r.label)

    def test_large_gap_with_cheap_fees_is_found_and_sized_by_depth(self):
        a, b = book("A", "BTC/USD", 99.9, 100.0), book("B", "BTC/USD", 101.0, 101.1)
        r = cross_exchange(a, b, CHEAP, CHEAP, vol_per_s=0.0)
        self.assertEqual(r.status, "opportunity")
        self.assertGreater(r.net_usd, 0)
        self.assertLessEqual(r.size_base, 5.0 + 1e-9)                       # не больше глубины
        self.assertAlmostEqual(r.gross_usd - r.fees_usd - r.transfer_usd - r.latency_buffer_usd, r.net_usd)
        self.assertGreater(r.capital_usd, r.legs[0]["quote"])               # капитал на обеих площадках

    def test_latency_buffer_can_remove_edge(self):
        a, b = book("A", "BTC/USD", 99.9, 100.0), book("B", "BTC/USD", 100.4, 100.5)
        calm = cross_exchange(a, b, CHEAP, CHEAP, vol_per_s=0.0)
        wild = cross_exchange(a, b, LegCosts(0.001, latency_s=5.0), CHEAP, vol_per_s=0.002)
        self.assertEqual(calm.status, "opportunity")
        self.assertEqual(wild.status, "no_opportunity")

    def test_transfer_fee_counts(self):
        a, b = book("A", "BTC/USD", 99.9, 100.0), book("B", "BTC/USD", 100.5, 100.6)
        free = cross_exchange(a, b, CHEAP, CHEAP, vol_per_s=0.0, max_base=1.0)
        costly = cross_exchange(a, b, LegCosts(0.001, withdraw_fee_base=0.01), CHEAP, vol_per_s=0.0, max_base=1.0)
        self.assertLess(costly.net_usd, free.net_usd)


class Triangular(unittest.TestCase):
    def legs(self, eth_usd_bid):
        return [(book("V", "BTC/USD", 99.95, 100.0, qty=100), "buy"),
                (book("V", "ETH/BTC", 0.0499, 0.05, qty=1000), "buy"),
                (book("V", "ETH/USD", eth_usd_bid, eth_usd_bid * 1.001, qty=1000), "sell")]

    def test_consistent_prices_lose_fees(self):
        r = triangular(self.legs(5.0), 1000, LegCosts(0.006), vol_per_s=0.0)
        self.assertEqual(r.status, "no_opportunity")
        self.assertLess(r.net_bps, -150)                                    # ≈ 3 комиссии по 0,6%

    def test_mispricing_found_only_if_beats_three_fees(self):
        r = triangular(self.legs(5.2), 1000, LegCosts(0.001), vol_per_s=0.0)
        self.assertEqual(r.status, "opportunity")
        r2 = triangular(self.legs(5.2), 1000, LegCosts(0.02), vol_per_s=0.0)
        self.assertEqual(r2.status, "no_opportunity")

    def test_same_venue_and_depth(self):
        legs = self.legs(5.0)
        with self.assertRaises(ValueError):
            triangular([legs[0], (book("W", "ETH/BTC", 0.0499, 0.05), "buy"), legs[2]], 1000, CHEAP,
                       vol_per_s=0.0)
        thin = [(book("V", "BTC/USD", 99.95, 100.0, qty=0.01, levels=1), "buy")] + legs[1:]
        self.assertEqual(triangular(thin, 1000, CHEAP, vol_per_s=0.0).status, "insufficient_depth")


class Dex(unittest.TestCase):
    def test_amm_math(self):
        p = Pool("u", "ETH/USD", 1000.0, 2_000_000.0, fee=0.003, synthetic=True)
        self.assertAlmostEqual(p.mid, 2000.0)
        out = p.buy_base(2000.0)
        self.assertLess(out, 1.0 * 0.997 + 1e-9)                            # комиссия + сдвиг цены
        self.assertGreater(out, 0.99)

    def test_cex_dex_gas_matters(self):
        cex = book("C", "ETH/USD", 1999.0, 2001.0, qty=5, step=0.0005)
        pool = Pool("u", "ETH/USD", 1000.0, 2_040_000.0, fee=0.003, synthetic=True)   # пул дороже на 2%
        cheap_gas = cex_dex(cex, pool, CHEAP, LegCosts(0.0, gas_usd=2.0, latency_s=12), vol_per_s=0.0,
                            max_quote=5000)
        self.assertEqual(cheap_gas.status, "opportunity")
        self.assertEqual(cheap_gas.legs[0]["direction"], "cex→dex")
        dear_gas = cex_dex(cex, pool, CHEAP, LegCosts(0.0, gas_usd=500.0, latency_s=12), vol_per_s=0.0,
                           max_quote=5000)
        self.assertEqual(dear_gas.status, "no_opportunity")
        self.assertIn("СИНТЕТИКА", dear_gas.label)

    def test_dex_dex_atomic_cheaper(self):
        p1 = Pool("a", "ETH/USD", 1000.0, 2_000_000.0, synthetic=True)
        p2 = Pool("b", "ETH/USD", 1000.0, 2_030_000.0, synthetic=True)
        gas = LegCosts(0.0, gas_usd=20.0, latency_s=12)
        two = dex_dex(p1, p2, gas, gas, vol_per_s=0.0, max_quote=10_000)
        one = dex_dex(p1, p2, gas, gas, vol_per_s=0.0, max_quote=10_000, atomic=True)
        self.assertGreater(one.net_usd, two.net_usd)
        self.assertEqual(one.legs[0]["buy_pool"], "a")
        same = dex_dex(p1, Pool("c", "ETH/USD", 1000.0, 2_001_000.0, synthetic=True), gas, gas, vol_per_s=0.0,
                       max_quote=10_000)
        self.assertEqual(same.status, "no_opportunity")


class Readiness(unittest.TestCase):
    def test_not_ready_with_concrete_blocker(self):
        r = data_readiness()
        self.assertFalse(r["ready"])
        self.assertTrue(any("двух разрешённых" in b for b in r["blockers"]))
        self.assertFalse(r["venues"]["kraken"]["research"])


if __name__ == "__main__":
    unittest.main()
