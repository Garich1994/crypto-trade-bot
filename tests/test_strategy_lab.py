"""Strategy Laboratory (Phase 04): point-in-time, модель исполнения, статистика, реестр, исследование."""
from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest

import numpy as np
import pandas as pd

from agents.scanner_agent.scanner import _detect_structure
from agents.ta_agent import indicators as ind
from market_data.events import EventBus
from market_data.history import HistoryStore
from market_data.models import Candle, tf_ms
from strategy_lab import Costs, Registry, RegistryError, run_study, simulate
from strategy_lab import calibration, eligibility
from strategy_lab import features as fx
from strategy_lab import stats as st
from strategy_lab import strategies as sx

STEP = tf_ms("1h")
T0 = (1_700_000_000_000 // STEP) * STEP


def walk(n: int, seed: int = 0, drift: float = 0.0, vol: float = 0.01, sym: str = "AAAUSDT") -> list[Candle]:
    rng = np.random.default_rng(seed)
    p = 100 * np.exp(np.cumsum(rng.normal(drift, vol, n)))
    out = []
    for i in range(n):
        o = p[i - 1] if i else p[0]
        c = p[i]
        h = max(o, c) * (1 + abs(rng.normal(0, vol / 3)))
        lo = min(o, c) * (1 - abs(rng.normal(0, vol / 3)))
        v = float(rng.uniform(500, 1500))
        out.append(Candle("binance", "spot", sym, "1h", T0 + i * STEP, o, h, lo, c, v, v * c * 100, True))
    return out


def bars(rows: list[tuple]) -> fx.Features:
    """Признаки из (o,h,l,c); ATR фиксируется = 1 для простых расчётов."""
    cs = [Candle("binance", "spot", "TSTUSDT", "1h", T0 + i * STEP, o, h, lo, c, 1.0, 1.0, True)
          for i, (o, h, lo, c) in enumerate(rows)]
    f = fx.compute(cs, "TSTUSDT", "1h", warmup=0)
    f.atr = np.ones(len(cs))
    return f


class FeatureTests(unittest.TestCase):
    def setUp(self):
        self.c = walk(900, seed=3)
        self.full = fx.compute(self.c, "AAAUSDT", "1h", warmup=300)

    def test_point_in_time_no_lookahead(self):
        """Признаки, условия стратегий и score на баре t совпадают на полном и на обрезанном на t ряду."""
        for t in (320, 451, 600, 777, 899):
            part = fx.compute(self.c[:t + 1], "AAAUSDT", "1h", warmup=300)
            for name in ("ema20", "ema50", "ema200", "rsi", "atr", "vol_ratio", "support", "resistance"):
                a, b = getattr(self.full, name)[t], getattr(part, name)[t]
                self.assertTrue((np.isnan(a) and np.isnan(b)) or np.isclose(a, b, rtol=1e-12), (name, t, a, b))
            self.assertEqual(self.full.valid[t], part.valid[t])
            for s in sx.STRATEGIES.values():
                p = s.params()
                self.assertEqual(s.mask(self.full, p)[t], s.mask(part, p)[t], (s.name, t))
            self.assertEqual(fx.score_series(self.full)[t], fx.score_series(part)[t])

    def test_future_bar_does_not_change_past(self):
        c2 = list(self.c)
        x = c2[700]
        c2[700] = Candle(x.source, x.market, x.symbol, x.tf, x.open_time, x.open, x.high * 5, x.low, x.close * 4,
                         x.volume * 50, x.quote_volume, True)
        f2 = fx.compute(c2, "AAAUSDT", "1h", warmup=300)
        for name in ("ema200", "rsi", "atr", "support", "resistance", "vol_ratio"):
            np.testing.assert_array_equal(getattr(self.full, name)[:700], getattr(f2, name)[:700])

    def test_structure_matches_scanner(self):
        close = pd.Series(self.full.close)
        rsi = ind.rsi(close, 14)
        st_arr = fx.structure(self.full)
        for t in range(250, 900, 7):
            want = _detect_structure(close.iloc[:t + 1].reset_index(drop=True), rsi.iloc[:t + 1])
            self.assertEqual(st_arr[t] or None, want, t)

    def test_warmup_and_unclosed(self):
        self.assertFalse(self.full.valid[:300].any())
        self.assertTrue(self.full.valid[300:].all())
        x = self.c[-1]
        bad = self.c[:-1] + [Candle(x.source, x.market, x.symbol, x.tf, x.open_time, x.open, x.high, x.low, x.close,
                                    x.volume, x.quote_volume, False)]
        with self.assertRaises(ValueError):
            fx.compute(bad)

    def test_confirmed_swing_only(self):
        # минимум на баре 10 подтверждается только на баре 15 (окно 5)
        rows = [(10, 10.5, 9.5, 10)] * 10 + [(10, 10.5, 5.0, 10)] + [(10, 10.5, 9.5, 10)] * 10
        f = bars(rows)
        self.assertTrue(np.isnan(f.support[14]) or f.support[14] != 5.0)
        self.assertEqual(f.support[15], 5.0)


class SimulatorTests(unittest.TestCase):
    P = {"stop_atr": 1.0, "rr": 2.0, "max_bars": 5}
    NOCOST = Costs(0.0, 0.0)

    def run_(self, rows, setup_at=0, params=None, costs=None):
        f = bars(rows)
        m = np.zeros(len(rows), bool)
        m[setup_at] = True
        return simulate(f, m, params or self.P, costs or self.NOCOST)

    def test_next_bar_entry_and_take(self):
        tr, _ = self.run_([(100, 100, 100, 100), (101, 101, 100.5, 101), (101, 103.5, 100.5, 103)])
        t = tr[0]
        self.assertEqual((t.entry_bar, t.entry, t.stop, t.take), (1, 101.0, 100.0, 103.0))
        self.assertEqual((t.reason, t.exit, t.r_net), ("take", 103.0, 2.0))

    def test_same_bar_stop_and_take_is_stop(self):
        tr, _ = self.run_([(100, 100, 100, 100), (101, 101, 101, 101), (101, 104, 99, 101)])
        self.assertEqual((tr[0].reason, tr[0].r_net), ("stop", -1.0))

    def test_entry_bar_checked(self):
        tr, _ = self.run_([(100, 100, 100, 100), (101, 101.2, 99.5, 101)])
        self.assertEqual(tr[0].reason, "stop")
        self.assertEqual(tr[0].exit_bar, 1)

    def test_gap_through_stop_exits_at_open(self):
        tr, _ = self.run_([(100, 100, 100, 100), (101, 101, 100.6, 101), (98, 98.5, 97, 98)])
        self.assertEqual((tr[0].reason, tr[0].exit), ("gap_stop", 98.0))
        self.assertLess(tr[0].r_net, -1.0)

    def test_time_exit_and_open_at_end(self):
        flat = [(100, 100.4, 99.6, 100)] * 8
        tr, _ = self.run_(flat)
        self.assertEqual((tr[0].reason, tr[0].exit_bar), ("time", 5))
        tr2, stats2 = self.run_(flat[:4])
        # v2: сделка, открытая на конце сегмента, закрывается по close последнего бара (а не отбрасывается)
        self.assertEqual((stats2["open_at_end"], tr2[0].reason, tr2[0].exit_bar), (1, "segment_end", 3))

    def test_costs_reduce_r(self):
        rows = [(100, 100, 100, 100), (101, 101, 100.5, 101), (101, 103.5, 100.5, 103)]
        tr, _ = self.run_(rows, costs=Costs(0.001, 10))
        t = tr[0]
        self.assertAlmostEqual(t.entry, 101 * 1.001)
        risk = 101.0 - t.stop                    # v2: плановый риск от эталонной цены открытия
        self.assertAlmostEqual(risk, 1.0)
        self.assertAlmostEqual(t.r_net, (t.exit - t.entry - 0.001 * (t.entry + t.exit)) / risk)
        self.assertLess(t.r_net, t.r_gross)

    def test_one_position_at_a_time(self):
        rows = [(100, 100.4, 99.6, 100)] * 12
        f = bars(rows)
        m = np.ones(12, bool)
        tr, s = simulate(f, m, self.P, self.NOCOST)
        for a, b in zip(tr, tr[1:]):
            self.assertGreater(b.entry_bar, a.exit_bar)
        self.assertGreater(s["skipped_in_position"], 0)


class StatsTests(unittest.TestCase):
    def test_summary_values(self):
        s = st.summarize([1, -1, 2, -1], n_boot=0)
        self.assertEqual((s["win_rate"], s["expectancy_r"], s["profit_factor"], s["max_drawdown_r"]),
                         (0.5, 0.25, 1.5, 1.0))
        self.assertEqual(s["sample"], "insufficient")

    def test_bootstrap_deterministic_and_sensible(self):
        rng = np.random.default_rng(1)
        pos = rng.normal(0.5, 1, 200)
        a, b = st.summarize(pos, seed=5, n_boot=500), st.summarize(pos, seed=5, n_boot=500)
        self.assertEqual(a["ci_expectancy"], b["ci_expectancy"])
        self.assertGreater(a["ci_expectancy"][0], 0)
        self.assertLess(a["p_value"], 0.01)
        neg = st.summarize(rng.normal(-0.2, 1, 200), seed=5, n_boot=500)
        self.assertGreater(neg["p_value"], 0.5)
        self.assertEqual(a["sample"], "ok")

    def test_holm_and_bh(self):
        p = [0.01, 0.04, 0.03, 0.005, None]
        np.testing.assert_allclose(st.holm(p)[:4], [0.03, 0.06, 0.06, 0.02])
        np.testing.assert_allclose(st.benjamini_hochberg(p)[:4], [0.02, 0.04, 0.04, 0.02])
        self.assertIsNone(st.holm(p)[4])

    def test_spearman(self):
        self.assertAlmostEqual(st.spearman([1, 2, 3, 4], [10, 20, 30, 40]), 1.0)
        self.assertAlmostEqual(st.spearman([1, 2, 3, 4], [4, 3, 2, 1]), -1.0)
        self.assertIsNone(st.spearman([1, 1, 1], [1, 2, 3]))


def raw_sql(path, sql, args=()):
    con = sqlite3.connect(path)
    try:
        with con:
            con.execute(sql, args)
    finally:
        con.close()


class RegistryTests(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.TemporaryDirectory()
        self.r = Registry(os.path.join(self.d.name, "lab.db"))
        self.sid = self.r.create_study(title="t", tf="1h", source="binance", market="spot", symbols=["A"],
                                       split={}, config={}, datasets=[], code_version="x")

    def tearDown(self):
        self.d.cleanup()

    def test_params_frozen_and_oos_once(self):
        hid = self.r.register(self.sid, "breakout", "1.0.0", "h", {"lookback": 20})
        with self.assertRaises(sqlite3.DatabaseError):
            raw_sql(self.r.path, "UPDATE hypotheses SET params='{}' WHERE hypothesis_id=?", (hid,))
        self.r.record_run(hid, "oos", 1, [], {"trades": 0}, "-")
        with self.assertRaises(RegistryError):
            self.r.record_run(hid, "oos", 1, [], {"trades": 0}, "-")
        with self.assertRaises(sqlite3.DatabaseError):
            raw_sql(self.r.path, "DELETE FROM runs")

    def test_status_transitions(self):
        hid = self.r.register(self.sid, "breakout", "1.0.0", "h", {})
        self.r.set_status(hid, "confirmed_oos")
        with self.assertRaises(RegistryError):
            self.r.set_status(hid, "not_confirmed")
        h2 = self.r.register(self.sid, "breakout", "1.0.0", "h", {}, status="insufficient_is")
        with self.assertRaises(RegistryError):
            self.r.set_status(h2, "confirmed_oos")
        with self.assertRaises(RegistryError):
            self.r.record_run(h2, "oos", 1, [], {}, "-")
        self.assertEqual(self.r.summary()["confirmed_oos"], 1)

    def test_grid_immutable(self):
        self.r.record_grid(self.sid, "breakout", "1.0.0", {"a": 1}, {"trades": 3})
        with self.assertRaises(sqlite3.DatabaseError):
            raw_sql(self.r.path, "DELETE FROM is_grid")
        self.assertEqual(len(self.r.grid(self.sid)), 1)


class EligibilityTests(unittest.TestCase):
    def test_classify(self):
        self.assertTrue(eligibility.classify_symbol("BTCUSDT")[0])
        for s in ("USDCUSDT", "FDUSDUSDT", "PAXGUSDT", "XAUTUSDT", "BTCUPUSDT", "BTCUSDC", "BTCUSD"):
            self.assertFalse(eligibility.classify_symbol(s)[0], s)

    def test_liquidity_point_in_time(self):
        c = walk(24 * 40)
        before = c[24 * 35].open_time
        low = eligibility.liquidity(c, "1h", before, min_daily=1e12)
        self.assertFalse(low["ok"])
        rich = [Candle(x.source, x.market, x.symbol, x.tf, x.open_time, x.open, x.high, x.low, x.close, x.volume,
                       (1e12 if x.open_time >= before else x.quote_volume), True) for x in c]
        self.assertEqual(eligibility.liquidity(rich, "1h", before)["median_daily"],
                         eligibility.liquidity(c, "1h", before)["median_daily"])


class LabTests(unittest.TestCase):
    N = 4200

    def setUp(self):
        self.d = tempfile.TemporaryDirectory()
        self.store = HistoryStore(os.path.join(self.d.name, "md.db"))

    def tearDown(self):
        self.d.cleanup()

    def put(self, sym, **kw):
        self.store.write(walk(self.N, sym=sym, **kw), "test#1")

    def study(self, symbols, lab="lab.db", bus=None, **kw):
        return run_study(self.store, symbols=symbols, tf="1h", start_ms=T0, end_ms=T0 + self.N * STEP,
                         as_of_ms=T0 + (self.N + 1) * STEP, registry=Registry(os.path.join(self.d.name, lab)),
                         warmup=300, n_boot=300, bus=bus, **kw)

    def test_random_walk_not_confirmed_and_reproducible(self):
        self.put("AAAUSDT", seed=1)
        self.put("BBBUSDT", seed=2)
        self.put("USDCUSDT", seed=3)
        bus = EventBus()
        r1 = self.study(["AAAUSDT", "BBBUSDT", "USDCUSDT"], bus=bus)
        self.assertEqual(r1["summary"]["confirmed_oos"], 0)
        self.assertEqual([e["symbol"] for e in r1["excluded"]], ["USDCUSDT"])
        r2 = self.study(["AAAUSDT", "BBBUSDT", "USDCUSDT"], lab="lab2.db", bus=None)
        self.assertEqual(r1["result_sha"], r2["result_sha"])
        types = [e["type"] for e in bus.recent(500)] if hasattr(bus, "recent") else [e["type"] for e in bus.buffer]
        self.assertIn("hypothesis.created", types)
        self.assertIn("hypothesis.tested", types)
        lab_events = [e for e in bus.buffer if e["department_id"] == "strategy_lab"]
        self.assertTrue(all(e["agent_kind"] == "research_process" for e in lab_events))
        self.assertLess(len(lab_events), 5 * len(sx.STRATEGIES) + 5)   # события по действиям, не по барам

    def test_registry_records_everything(self):
        self.put("AAAUSDT", seed=4)
        rep = self.study(["AAAUSDT"], strategies=["breakout", "ma_reclaim"])
        reg = Registry(os.path.join(self.d.name, "lab.db"))
        st_ = reg.study(rep["study_id"])
        self.assertEqual(st_["result_sha"], rep["result_sha"])
        self.assertEqual(len(reg.grid(rep["study_id"], "breakout")), len(sx.get("breakout").param_grid()))
        for h in reg.hypotheses(rep["study_id"]):
            self.assertIn(h["status"], ("confirmed_oos", "not_confirmed", "insufficient_sample", "insufficient_is",
                                        "oos_reused"))
            if h["status"] != "insufficient_is":
                segs = {r["segment"] for r in reg.runs(h["hypothesis_id"])}
                self.assertEqual(segs, {"in_sample", "oos"})
        ds = rep["datasets"][0]
        self.assertTrue(ds["dataset_id"].startswith("ds_") and len(ds["sha256"]) == 64)

    def test_strong_drift_can_be_confirmed(self):
        """Сильный устойчивый рост: пробой вверх должен пройти OOS — механизм подтверждения работает."""
        self.put("AAAUSDT", seed=5, drift=0.003, vol=0.008)
        self.put("BBBUSDT", seed=6, drift=0.003, vol=0.008)
        rep = self.study(["AAAUSDT", "BBBUSDT"], strategies=["breakout", "breakout_trend"])
        self.assertGreaterEqual(rep["summary"]["confirmed_oos"], 1, rep["results"])

    def test_split_has_embargo_and_no_overlap(self):
        self.put("AAAUSDT", seed=7)
        rep = self.study(["AAAUSDT"], strategies=["breakout"], embargo_bars=10)
        s = rep["split"]
        self.assertEqual(s["oos"][0] - s["in_sample"][1], 10 * STEP)


class CalibrationTests(unittest.TestCase):
    def test_random_walk_not_ordered(self):
        f = fx.compute(walk(3000, seed=9), "AAAUSDT", "1h", warmup=300)
        res = calibration.calibrate([f], {"AAAUSDT": (300, 3000)}, sx.EXIT_DEFAULTS, Costs(), step=6, n_boot=200)
        self.assertGreater(res["candidates"], 100)
        self.assertEqual(len(res["buckets"]), 4)
        self.assertFalse(res["score_orders_outcomes"])


if __name__ == "__main__":
    unittest.main()
