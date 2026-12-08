"""Треугольный арбитраж внутри Gemini: циклы, валовое и чистое расхождение, безубыточная комиссия, окна."""
from __future__ import annotations

import unittest

from economics.tri_watch import cycles, evaluate, symbols_needed, to_book, watch


def books(eth_btc_mid=0.05, hs=0.0001):
    def b(sym, base, quote, mid):
        h = mid * hs
        return to_book("gemini", sym, base, quote, [(mid - h, 100.0), (mid - 2 * h, 100.0)],
                       [(mid + h, 100.0), (mid + 2 * h, 100.0)], 0)
    return {"BTCUSD": b("BTCUSD", "BTC", "USD", 100_000.0), "ETHUSD": b("ETHUSD", "ETH", "USD", 5_000.0),
            "ETHBTC": b("ETHBTC", "ETH", "BTC", eth_btc_mid)}


class Cycles(unittest.TestCase):
    def test_symbols_and_directions(self):
        names = [n for n, _ in cycles((("BTC", "ETH"),))]
        self.assertEqual(names, ["USD>BTC>ETH>USD", "USD>ETH>BTC>USD"])
        self.assertEqual(symbols_needed((("BTC", "ETH"),)), ["BTCUSD", "ETHBTC", "ETHUSD"])

    def test_fair_prices_lose_spread_and_fees(self):
        r = evaluate(books(), pairs=(("BTC", "ETH"),))
        for v in r.values():
            self.assertLess(v["gross_bps"], 0)                  # честные цены: валовой цикл отдаёт только спред
            self.assertEqual(v["status"], "no_opportunity")
            self.assertIsNone(v["breakeven_fee_per_leg"])

    def test_mispricing_shows_gross_edge_but_base_fees_kill_it(self):
        r = evaluate(books(eth_btc_mid=0.0495), pairs=(("BTC", "ETH"),))   # ETH дёшев в BTC на ~1%
        fwd = r["USD>BTC>ETH>USD"]
        self.assertGreater(fwd["gross_bps"], 50)
        self.assertEqual(fwd["status"], "no_opportunity")       # 3 × 1,2% не перекрыть
        self.assertAlmostEqual(fwd["breakeven_fee_per_leg"], fwd["gross_bps"] / 3 / 1e4, places=6)
        cheap = evaluate(books(eth_btc_mid=0.0495), fee=0.0005, pairs=(("BTC", "ETH"),))
        self.assertEqual(cheap["USD>BTC>ETH>USD"]["status"], "opportunity")

    def test_missing_book_is_unavailable(self):
        bk = books()
        del bk["ETHBTC"]
        r = evaluate(bk, pairs=(("BTC", "ETH"),))
        self.assertEqual({v["status"] for v in r.values()}, {"unavailable"})


class Watch(unittest.TestCase):
    def test_watch_counts_errors_and_labels_real_data(self):
        seq = iter([books(), RuntimeError("сбой"), books(eth_btc_mid=0.0495), books()])

        def fetch():
            x = next(seq)
            if isinstance(x, Exception):
                raise x
            return x
        t = {"now": 1000.0}
        out = watch(fetch, polls=4, interval_s=5, fee=0.0005, pairs=(("BTC", "ETH"),),
                    sleep=lambda s: t.__setitem__("now", t["now"] + s), clock=lambda: t["now"])
        self.assertEqual(out["poll_errors"], 1)
        self.assertEqual(out["cycles"]["USD>BTC>ETH>USD"]["polls"], 3)
        self.assertFalse(out["windows"]["synthetic"])
        self.assertEqual(out["windows"]["windows"], 1)          # одно окно на опросе с перекосом цены


if __name__ == "__main__":
    unittest.main()
