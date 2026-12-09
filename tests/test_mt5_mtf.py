"""Multi-Timeframe (P1): закрытые бары, контекст старшего таймфрейма без look-ahead, пригодность таймфреймов."""
import unittest
from unittest import mock

import numpy as np

from brokers.mt5 import mtf as M
from brokers.mt5.research import families as FAM
from brokers.mt5.research import features as F


def rows(tf, n, start=1_700_000_000 // 86400 * 86400, drift=0.0):
    s = M.TF_SECONDS[tf]
    out, p = [], 1.0
    rng = np.random.default_rng(7)
    for i in range(n):
        o = p
        p = o * (1 + drift + rng.normal(0, 0.001))
        out.append({"open_time_ms": (start + i * s) * 1000, "open": o, "high": max(o, p) * 1.0005,
                    "low": min(o, p) * 0.9995, "close": p, "spread_points": 10})
    return out


class ClosedBars(unittest.TestCase):
    def test_unclosed_bar_dropped(self):
        r = rows("1h", 5)
        last_open = r[-1]["open_time_ms"] // 1000
        self.assertEqual(len(M.closed_rows(r, "1h", last_open + 3599)), 4)
        self.assertEqual(len(M.closed_rows(r, "1h", last_open + 3600)), 5)

    def test_htf_index_never_uses_unclosed_bar(self):
        h1 = np.arange(0, 48) * 3600
        d1 = np.array([0, 86400])
        idx = M.htf_index(h1, "1h", d1, "1d")
        self.assertTrue(np.all(idx[:23] == -1))           # до закрытия первого дня — контекста нет
        self.assertEqual(idx[23], 0)                       # H1 23:00–24:00 закрывается вместе с днём
        self.assertTrue(np.all(idx[24:47] == 0))           # второй день ещё не закрыт
        self.assertEqual(idx[47], 1)

    def test_htf_index_property_no_lookahead(self):
        rng = np.random.default_rng(1)
        m5 = np.sort(rng.choice(np.arange(0, 10_000), 500, replace=False)) * 300
        h4 = np.arange(0, 300) * 14400
        idx = M.htf_index(m5, "5m", h4, "4h")
        ok = idx >= 0
        self.assertTrue(np.all(h4[idx[ok]] + 14400 <= m5[ok] + 300))
        nxt = idx + 1
        later = nxt < len(h4)
        self.assertTrue(np.all(h4[nxt[later]] + 14400 > m5[later] + 300))   # следующий старший бар ещё открыт

    def test_trend_context_causal(self):
        b = F.from_rows("X", "1d", rows("1d", 400, drift=0.002))
        full = M.trend_context(b)
        part = M.trend_context(b.cut(300))
        self.assertTrue(np.array_equal(full[:300], part))   # будущие бары не меняют прошлый контекст
        self.assertEqual(full[-1], 1)


class Feasible(unittest.TestCase):
    probe = {"symbols": {"EURUSD": {"tf": {
        "M1": {"spread_to_atr_pct": 14.9, "minlot_risk_1_5atr_usd": 0.2},
        "M5": {"spread_to_atr_pct": 5.9, "minlot_risk_1_5atr_usd": 0.5},
        "H1": {"spread_to_atr_pct": 2.6, "minlot_risk_1_5atr_usd": 1.1},
        "D1": {"spread_to_atr_pct": 1.3, "minlot_risk_1_5atr_usd": 9.3},
        "W1": {}}},
        "XAUUSD": {"tf": {"D1": {"spread_to_atr_pct": 0.04, "minlot_risk_1_5atr_usd": 173.5}}}}}

    def test_verdicts(self):
        r = M.feasibility_report(self.probe, {"1m": 0.3, "5m": 1.7, "1h": 17, "1d": 26})
        e = r["by_tf"]
        self.assertEqual(e["1m"]["EURUSD"]["verdict"], "research_only")     # цикл 60 с, история 0,3 г.
        self.assertEqual(e["5m"]["EURUSD"]["verdict"], "research_only")     # спред 3,9 % R, но цикл 60 с > 30 с
        self.assertEqual(e["1h"]["EURUSD"]["verdict"], "execution_candidate")  # 1,7 % R, цикл 60 с ≤ 360 с
        self.assertEqual(e["1d"]["EURUSD"]["verdict"], "execution_candidate")
        self.assertEqual(e["1w"]["EURUSD"]["verdict"], "context")
        self.assertEqual(e["1d"]["XAUUSD"]["verdict"], "research_only")     # минимальный лот > $100
        self.assertTrue(any("минимальный лот" in w for w in e["1d"]["XAUUSD"]["why"]))

    def test_cost_threshold(self):
        f = M.Feasibility(loop_s=10)
        self.assertEqual(M.assess_tf("1h", {"spread_to_atr_pct": 2.6, "minlot_risk_1_5atr_usd": 1}, f, 17)["verdict"],
                         "execution_candidate")
        self.assertEqual(M.assess_tf("1m", {"spread_to_atr_pct": 30, "minlot_risk_1_5atr_usd": 1}, f, 1)["verdict"],
                         "infeasible")


class Scanner(unittest.TestCase):
    def test_scan_uses_closed_bars_and_context(self):
        data = {("EURUSD", "1d"): rows("1d", 800, drift=0.001), ("EURUSD", "1w"): rows("1w", 400, drift=0.005)}
        last = data[("EURUSD", "1d")][-1]["open_time_ms"] // 1000
        now = last + 3600                                  # последний D1 бар ещё не закрыт

        def candles(sym, tf, a, b_):
            return [r for r in data[(sym, tf)] if a <= r["open_time_ms"] // 1000 <= b_]

        sc = M.MTFScanner(candles, clock=lambda: now)
        b = sc.load("EURUSD", "1d")
        self.assertEqual(int(b.t[-1]), last - 86400)       # незакрытый бар не загружен
        obs = sc.scan([M.ScanSpec("trend_ema", "1d", {"fast": 20, "slow": 100})], ["EURUSD"])
        for o in obs:
            self.assertLessEqual(o["bar_close_s"], now)
            self.assertEqual(o["context_tf"], "1w")


class Cycles(unittest.TestCase):
    """Последовательные циклы: новая закрытая свеча видна, повтор того же бара не выдаётся, кэш не устаревает."""

    def setUp(self):
        always = (FAM.Family("_always", "Test", "условие на каждом баре", {}), lambda b, p: (
            np.ones(len(b), bool), np.zeros(len(b), bool)))
        self.p = mock.patch.dict(FAM.FAMILIES, {"_always": always})
        self.p.start()
        self.data = {("EURUSD", "1h"): rows("1h", 400), ("EURUSD", "1d"): rows("1d", 400)}
        self.calls = 0

    def tearDown(self):
        self.p.stop()

    def candles(self, sym, tf, a, b_):
        self.calls += 1
        return [r for r in self.data[(sym, tf)] if a <= r["open_time_ms"] // 1000 <= b_]

    def test_sequential_cycles_new_bar_and_dedup(self):
        first_h1 = self.data[("EURUSD", "1h")][0]["open_time_ms"] // 1000
        now = [first_h1 + 300 * 3600 + 1800]               # бар 300 ещё открыт, последний закрытый — 299
        sc = M.MTFScanner(self.candles, clock=lambda: now[0])
        spec = [M.ScanSpec("_always", "1h", {}, "1d")]
        o1 = sc.scan(spec, ["EURUSD"])
        self.assertEqual([o["bar_open_s"] for o in o1], [first_h1 + 299 * 3600])
        calls = self.calls
        self.assertEqual(sc.scan(spec, ["EURUSD"]), [])     # тот же бар — без повтора
        self.assertGreater(self.calls, calls)              # но данные перечитаны (кэш не переживает цикл)
        now[0] += 3600                                     # закрылся бар 300
        o3 = sc.scan(spec, ["EURUSD"])
        self.assertEqual([o["bar_open_s"] for o in o3], [first_h1 + 300 * 3600])
        sc2 = M.MTFScanner(self.candles, clock=lambda: now[0], seen=sc.seen)   # перезапуск с восстановлением
        self.assertEqual(sc2.scan(spec, ["EURUSD"]), [])

    def test_weekend_gap_context_is_last_closed_day(self):
        h1 = np.array([0, 3600, 4 * 86400, 4 * 86400 + 3600])        # пятница 00–02, затем понедельник 00–02
        d1 = np.array([0, 4 * 86400])                                # бары D1: пятница, понедельник
        idx = M.htf_index(h1, "1h", d1, "1d")
        self.assertEqual(list(idx), [-1, -1, 0, 0])        # в понедельник контекст — закрытая пятница, не понедельник


if __name__ == "__main__":
    unittest.main()
