"""Длительность арбитражных окон: открытие/закрытие, пропуск данных, исполнимость, симулятор (СИНТЕТИКА)."""
from __future__ import annotations

import unittest
from types import SimpleNamespace as NS

from economics.arb_windows import WindowTracker, run_synthetic


def opp(bps=10.0, usd=1.0, synth=True):
    return NS(status="opportunity", net_bps=bps, net_usd=usd, synthetic=synth)


NO = NS(status="no_opportunity", net_bps=-5.0, net_usd=-1.0, synthetic=True)


class Tracker(unittest.TestCase):
    def test_open_close_duration_and_peak(self):
        t = WindowTracker(max_gap_ms=1000)
        t.observe("k", 0, NO)
        t.observe("k", 250, opp(8))
        t.observe("k", 500, opp(12, 2.0))
        t.observe("k", 750, NO)
        self.assertEqual(len(t.closed), 1)
        w = t.closed[0]
        self.assertEqual((w.start_ms, w.end_ms, w.duration_ms, w.observations), (250, 750, 500, 2))
        self.assertEqual((w.max_net_bps, w.max_net_usd, w.closed_by), (12, 2.0, "no_opportunity"))

    def test_data_gap_is_not_counted_as_executable(self):
        t = WindowTracker(max_gap_ms=1000)
        t.observe("k", 0, opp())
        t.observe("k", 5000, opp())                     # пропуск 5 с: окно до пропуска закрыто как data_gap
        t.observe("k", 5250, NO)
        s = t.summary(exec_latency_ms=100)
        self.assertEqual((s["windows"], s["data_gap"], s["measured"]), (2, 1, 1))
        self.assertEqual(s["executable"], 1)            # только окно после пропуска (250 мс > 100 мс)

    def test_short_windows_not_executable_and_end_of_stream(self):
        t = WindowTracker()
        t.observe("k", 0, opp())
        t.observe("k", 200, NO)                          # 200 мс < задержки 500 мс
        t.observe("k", 400, opp())
        t.finish()
        s = t.summary(exec_latency_ms=500)
        self.assertEqual((s["executable"], s["end_of_stream"], s["executable_share"]), (0, 1, 0.0))
        self.assertIn("СИНТЕТИКА", s["label"])

    def test_time_must_increase(self):
        t = WindowTracker()
        t.observe("k", 1000, NO)
        with self.assertRaises(ValueError):
            t.observe("k", 500, NO)


class Simulator(unittest.TestCase):
    def test_deterministic_and_labelled(self):
        a = run_synthetic(seconds=300, seed=3)
        self.assertEqual(a, run_synthetic(seconds=300, seed=3))
        self.assertTrue(a["synthetic"])
        self.assertIn("СИНТЕТИКА", a["label"])

    def test_higher_fees_leave_fewer_windows(self):
        cheap = run_synthetic(seconds=600, fee=0.0002, seed=4)
        gemini_base = run_synthetic(seconds=600, fee=0.012, seed=4)     # базовый taker Gemini 1,2%
        self.assertGreater(cheap["windows"], 0)
        self.assertLessEqual(gemini_base["windows"], cheap["windows"])
        self.assertEqual(gemini_base["windows"], 0)     # 2,4% за круг не перекрыть расхождением ~15 б.п.
        self.assertTrue(gemini_base["synthetic"])       # без окон сводка всё равно помечена синтетикой
        self.assertIn("СИНТЕТИКА", gemini_base["label"])


if __name__ == "__main__":
    unittest.main()
