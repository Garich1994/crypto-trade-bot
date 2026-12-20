"""Общий теханализ (ta_core): выносы стопов, структура, положение цены, чашка с ручкой, сводка для карточек."""
from __future__ import annotations

import json
import unittest

import numpy as np
import pandas as pd

from signal_desk import figures, ta_core


def frame(c, wick=0.3, v=1.0) -> pd.DataFrame:
    c = np.asarray(c, float)
    o = np.r_[c[0], c[:-1]]
    return pd.DataFrame({"o": o, "h": np.maximum(o, c) + wick, "l": np.minimum(o, c) - wick, "c": c, "v": v})


def with_last(d: pd.DataFrame, o, h, lo, c, v=1.0) -> pd.DataFrame:
    d = d.copy()
    d.loc[len(d)] = {"o": o, "h": h, "l": lo, "c": c, "v": v}
    return d


RANGE = list(np.r_[np.linspace(100, 95, 6), np.linspace(95, 100, 6)[1:], np.linspace(100, 97, 4)[1:], [98, 98.5]])
UP = np.linspace(80, 100, 12)
CUP = 92.5 + 7.5 * np.cos(np.linspace(0, 2 * np.pi, 40))
HANDLE = np.r_[np.linspace(100, 96.5, 5)[1:], np.linspace(96.5, 98, 4)[1:]]


class Sweeps(unittest.TestCase):
    def atr(self, d):
        return float((d.h - d.l).iloc[:-1].mean())

    def test_wick_under_prior_low_and_close_back_is_bullish_sweep(self):
        d = with_last(frame(RANGE, 0.2), 98.4, 98.8, 94.0, 98.3, v=5.0)
        s = ta_core.sweeps(d, self.atr(d))
        self.assertEqual(len(s), 1)
        self.assertEqual((s[0]["bias"], s[0]["age"], s[0]["volume"]), (1, 0, True))
        self.assertAlmostEqual(s[0]["level"], 94.8)
        json.dumps(s)                                        # уходит в снимок монеты

    def test_close_below_the_low_is_a_breakdown_not_a_sweep(self):
        d = with_last(frame(RANGE, 0.2), 98.4, 98.8, 94.0, 94.5)
        self.assertEqual(ta_core.sweeps(d, self.atr(d)), [])

    def test_short_wick_is_not_a_sweep(self):
        d = with_last(frame(RANGE, 0.2), 95.6, 98.0, 94.6, 97.9)     # тень 1 из 3,4 — меньше 40%
        self.assertEqual(ta_core.sweeps(d, self.atr(d)), [])

    def test_bearish_sweep_over_prior_high(self):
        mirror = [200 - x for x in RANGE]
        d = with_last(frame(mirror, 0.2), 101.6, 106.0, 101.2, 101.7)
        s = ta_core.sweeps(d, self.atr(d))
        self.assertEqual(s[0]["bias"], -1)
        self.assertIn("сверху", ta_core.sweep_text(s[0]))

    def test_without_volume_flag_is_unknown(self):
        d = with_last(frame(RANGE, 0.2, v=0.0), 98.4, 98.8, 94.0, 98.3, v=0.0)
        self.assertIsNone(ta_core.sweeps(d, self.atr(d))[0]["volume"])


class StructureAndPosition(unittest.TestCase):
    def test_structure(self):
        self.assertEqual(ta_core.structure([(0, 1, -1), (5, 5, 1), (9, 2, -1), (14, 6, 1)])["dir"], 1)
        self.assertEqual(ta_core.structure([(0, 9, 1), (5, 5, -1), (9, 8, 1), (14, 4, -1)])["dir"], -1)
        self.assertEqual(ta_core.structure([(0, 1, -1), (5, 5, 1)])["dir"], 0)

    def test_position_zones(self):
        self.assertEqual(ta_core.position(95.5, [95.0], [100.0], 1.0)["zone"], "S1")
        self.assertEqual(ta_core.position(99.6, [95.0], [100.0], 1.0)["zone"], "R1")
        mid = ta_core.position(97.5, [95.0], [100.0], 1.0)
        self.assertEqual(mid["zone"], "mid")
        self.assertIn("ждать", mid["text"])
        self.assertEqual(ta_core.position(97.5, [], [100.0], 1.0)["zone"], "open")


class Cup(unittest.TestCase):
    def names(self, c):
        d = frame(c)
        return [(f["title"], f["status"]) for f in figures.find(d, float((d.h - d.l).mean()))]

    def test_round_cup_with_handle(self):
        self.assertIn(("Чашка с ручкой", "forming"), self.names(np.r_[UP, CUP[1:], HANDLE]))

    def test_breakout_over_rims_confirms(self):
        self.assertIn(("Чашка с ручкой", "confirmed"), self.names(np.r_[UP, CUP[1:], HANDLE, [99.5, 101.5, 102.5]]))

    def test_v_bottom_is_not_a_cup(self):
        v = np.r_[UP, np.linspace(100, 85, 20)[1:], np.linspace(85, 100, 20)[1:], HANDLE]
        self.assertNotIn("Чашка с ручкой", [t for t, _ in self.names(v)])

    def test_inverted_cup(self):
        c = 200 - np.r_[UP, CUP[1:], HANDLE]
        self.assertIn("Перевёрнутая чашка с ручкой", [t for t, _ in self.names(c)])


class ReadAndShort(unittest.TestCase):
    def test_read_compact_short(self):
        d = with_last(frame(RANGE, 0.2), 98.4, 98.8, 94.0, 98.3, v=5.0)
        atr = float((d.h - d.l).iloc[:-1].mean())
        r = ta_core.read(d, atr, [94.8], [100.2])
        c = ta_core.compact(r, lambda x: f"{x:.1f}")
        json.dumps(c)
        self.assertEqual(c["sweep"]["bias"], 1)
        self.assertIn("94.8", c["sweep"]["text"])
        s = ta_core.short(c)
        self.assertIn("вынос стопов снизу", s)
        self.assertLessEqual(len(s), 80)
        self.assertIsNone(ta_core.short(None))

    def test_no_figure_text(self):
        d = frame(np.linspace(60, 100, 40))
        r = ta_core.read(d, float((d.h - d.l).mean()), [], [])
        self.assertTrue(r["figures_text"].startswith("явной фигуры нет"))

    def test_texts_have_no_banned_words(self):
        import inspect
        src = inspect.getsource(ta_core).lower()
        for w in ("покупай", "продавай", "входи", "сигнал"):
            self.assertNotIn(w, src)


if __name__ == "__main__":
    unittest.main()
