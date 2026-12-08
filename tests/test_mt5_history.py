"""MT5: часовой пояс сервера с историческими переходами и хранилище истории (без терминала)."""
from __future__ import annotations

import calendar
import unittest

from brokers.mt5.client import MT5Client
from brokers.mt5.history import MT5History, quality
from brokers.mt5.servertime import ServerTZ, eu_summer, us_summer
from tests.fake_mt5 import FakeMT5

ts = lambda *a: calendar.timegm(a + (0,) * (6 - len(a)))  # noqa: E731


class ServerTime(unittest.TestCase):
    def test_eu_and_us_transitions(self):
        self.assertFalse(eu_summer(ts(2026, 3, 29, 0, 59)))
        self.assertTrue(eu_summer(ts(2026, 3, 29, 1, 0)))
        self.assertTrue(eu_summer(ts(2026, 10, 25, 0, 59)))
        self.assertFalse(eu_summer(ts(2026, 10, 25, 1, 0)))
        self.assertTrue(us_summer(ts(2026, 3, 9)))                     # США уже перешли (8 марта)
        self.assertFalse(eu_summer(ts(2026, 3, 9)))                    # ЕС ещё нет → «переходная» неделя

    def test_measured_markers_map_to_correct_utc(self):
        tz = ServerTZ("MetaQuotes-Demo")
        # открытие Nasdaq 9:30 по Нью-Йорку: зимой 14:30 UTC = 16:30 сервера; летом 13:30 UTC = 16:30 сервера;
        # в переходную неделю марта 2026 — 13:30 UTC = 15:30 сервера (как в истории сервера)
        self.assertEqual(tz.to_utc(ts(2026, 1, 15, 16, 30)), ts(2026, 1, 15, 14, 30))
        self.assertEqual(tz.to_utc(ts(2026, 7, 15, 16, 30)), ts(2026, 7, 15, 13, 30))
        self.assertEqual(tz.to_utc(ts(2026, 3, 16, 15, 30)), ts(2026, 3, 16, 13, 30))
        for u in (ts(2026, 1, 15, 14), ts(2026, 7, 15, 13), ts(2026, 3, 29, 3), ts(2026, 10, 25, 3)):
            self.assertEqual(tz.to_utc(tz.to_server(u)), u)
        with self.assertRaises(KeyError):
            ServerTZ("Unknown-Server")


def bar(t_s, o=1.0, h=1.1, lo=0.9, c=1.05, sp=2, closed=True):
    return {"open_time_ms": t_s * 1000, "open": o, "high": h, "low": lo, "close": c, "tick_volume": 10,
            "spread_points": sp, "real_volume": 0, "closed": closed, "tz_uncertain": False}


class History(unittest.TestCase):
    def test_write_rejects_bad_and_records_conflicts(self):
        now = ts(2026, 12, 8, 12)
        h = MT5History(":memory:", clock=lambda: now)
        rows = [bar(now - 7200), bar(now - 3600), bar(now - 3600 * 3, h=0.5),         # high < open — отказ
                bar(now + 3600), bar(now, closed=False)]                                 # из будущего; незакрытая
        r = h.write("EURUSD", "1h", rows)
        self.assertEqual((r["new"], r["rejected"], r["unclosed"]), (2, 2, 1))
        r = h.write("EURUSD", "1h", [bar(now - 7200, c=1.07)])
        self.assertEqual((r["new"], r["conflicts"]), (0, 1))
        self.assertEqual(h.bars("EURUSD", "1h")[0]["close"], 1.05)                     # хранится первое значение

    def test_quality_classifies_weekend_and_unexpected_gaps(self):
        start = ts(2026, 11, 2)                                                           # понедельник
        bars = []
        for d in range(12):
            day = start + d * 86400
            if time_wd(day) >= 5:
                continue
            for hh in range(24):
                if d == 3 and hh in (10, 11):                                             # неожиданный пропуск
                    continue
                bars.append(bar(day + hh * 3600))
        q = quality(bars, "1h", now_s=start + 30 * 86400)
        self.assertGreaterEqual(q["gaps"]["weekend"], 1)
        self.assertEqual(q["gaps"]["unexpected"], 1)
        self.assertEqual(q["non_monotonic"], 0)

    def test_import_from_terminal_uses_utc_and_logs_provenance(self):
        f = FakeMT5()
        c = MT5Client(f, clock=lambda: f.now, sleep=lambda s: None)
        c.connect()
        h = MT5History(":memory:", clock=lambda: f.now)
        r = h.import_series(c, "EURUSD", "1h", start_utc_s=f.now - 10 * 86400, chunk_bars=100)
        self.assertGreater(r["stored"], 0)
        with h._db() as con:
            log = con.execute("SELECT server, adapter, status FROM ingest_log").fetchall()
        self.assertEqual(log[0][0], "MetaQuotes-Demo")


def time_wd(t):
    import time
    return time.gmtime(t).tm_wday


if __name__ == "__main__":
    unittest.main()
