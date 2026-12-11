"""research2: симуляция совпадает с strategies.simulate, деление и очистка границ выборок."""
import random
import unittest

import numpy as np

from signal_desk import research2 as R
from signal_desk import strategies as S


class SimParity(unittest.TestCase):
    def test_same_outcome_as_live_simulator(self):
        rnd = random.Random(7)
        for case in range(300):
            px, bars = 100.0, []
            for k in range(80):
                o = px
                c = o * (1 + rnd.gauss(0, 0.01))
                h, lo = max(o, c) * (1 + abs(rnd.gauss(0, 0.004))), min(o, c) * (1 - abs(rnd.gauss(0, 0.004)))
                bars.append([k * 60_000, o, h, lo, c, 1.0])
                px = c * (1 + rnd.gauss(0, 0.002))
            long = case % 2 == 0
            e = bars[0][1]
            stop, take = (e * 0.98, e * 1.04) if long else (e * 1.02, e * 0.96)
            ref = S.simulate(bars, "long" if long else "short", stop, take, max_hold=48)
            O, H, L, C = ([b[i] for b in bars] for i in (1, 2, 3, 4))
            got = R.sim(O, H, L, C, 0, len(bars), long, stop, take, 48)
            self.assertEqual(ref["outcome"], got[0])
            if ref["outcome"] in ("stop", "target", "time"):
                self.assertAlmostEqual(ref["exit"], got[2])
                self.assertAlmostEqual(S.r_multiple("long" if long else "short", ref["entry"], stop, ref["exit"], 0.003),
                                       R.r_mult(long, got[1], stop, got[2], 0.003))


class Segments(unittest.TestCase):
    def test_boundaries(self):
        ts = np.array([R._ms("2022-12-31"), R._ms("2023-01-01"), R._ms("2024-06-30"), R._ms("2024-07-01")])
        self.assertEqual(list(R.seg_of(ts)), ["DEV", "VAL", "VAL", "HOLD"])

    def test_segment_end_is_next_start(self):
        self.assertEqual(R.seg_end("DEV", 0), R._ms("2023-01-01"))
        self.assertEqual(R.seg_end("VAL", 0), R._ms("2024-07-01"))
        self.assertEqual(R.seg_end("HOLD", 123), 124)

    def test_busy_one_position(self):
        import pandas as pd
        df = pd.DataFrame({"coin": "BTC", "tf": "1h", "strategy": "x", "direction": "long", "variant": "base",
                           "seg": "VAL", "i": [1, 3, 6, 7], "exit_i": [5, 9, 8, 12]})
        self.assertEqual(sorted(R.busy(df)["i"]), [1, 6])


if __name__ == "__main__":
    unittest.main()
