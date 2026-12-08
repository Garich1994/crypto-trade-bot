"""Межбиржевое наблюдение Gemini ↔ Binance.US: направления, валовое/чистое расхождение, окна, ошибки опроса."""
from __future__ import annotations

import unittest

from economics.arbitrage import LegCosts
from economics.tri_watch import to_book
from economics.xex_watch import evaluate, watch


def bk(venue, mid, hs=0.5):
    return to_book(venue, "BTCUSD", "BTC", "USD", [(mid - hs, 1.0), (mid - 2 * hs, 1.0)],
                   [(mid + hs, 1.0), (mid + 2 * hs, 1.0)], 0)


COSTS = {"gemini": LegCosts(taker_fee=0.012), "binance_us": LegCosts(taker_fee=0.0002)}


class Evaluate(unittest.TestCase):
    def test_gap_visible_gross_but_fees_dominate(self):
        r = evaluate({"gemini": bk("gemini", 100_100.0), "binance_us": bk("binance_us", 100_000.0)}, COSTS)
        d = r["buy_binance_us_sell_gemini"]
        self.assertGreater(d["top_gap_bps"], 9)              # ~10 б.п. по верху стакана
        self.assertGreater(d["gross_bps"], 0)
        self.assertEqual(d["status"], "no_opportunity")      # 1,2% + 0,02% не перекрыть
        self.assertLess(r["buy_gemini_sell_binance_us"]["top_gap_bps"], 0)

    def test_cheap_fees_open_window(self):
        cheap = {"gemini": LegCosts(taker_fee=0.0001), "binance_us": LegCosts(taker_fee=0.0001)}
        r = evaluate({"gemini": bk("gemini", 100_100.0), "binance_us": bk("binance_us", 100_000.0)}, cheap)
        self.assertEqual(r["buy_binance_us_sell_gemini"]["status"], "opportunity")


class Watch(unittest.TestCase):
    def test_errors_counted_and_real_label(self):
        snaps = iter([None, {"BTCUSD": {"gemini": bk("gemini", 100_000.0), "binance_us": bk("binance_us", 100_000.0)}}])

        def fetch():
            s = next(snaps)
            if s is None:
                raise ConnectionError("нет сети")
            return s
        t = {"now": 0.0}
        out = watch(fetch, {"BTCUSD": COSTS}, polls=2, interval_s=5, sleep=lambda s: t.__setitem__("now", t["now"] + s),
                    clock=lambda: t["now"])
        self.assertEqual(out["poll_errors"], 1)
        self.assertEqual(out["directions"]["BTCUSD:buy_gemini_sell_binance_us"]["polls"], 1)
        self.assertFalse(out["windows"]["synthetic"])


if __name__ == "__main__":
    unittest.main()
