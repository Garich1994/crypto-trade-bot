"""Пакет «новые классы активов» (brokers/mt5/research/xinst2.py): закреплённые правила и наборы, издержки площадки
в долях цены, разбор публичных данных, прогон на случайном блуждании без гипотез в реестре, решения."""
from __future__ import annotations

import calendar
import json
import tempfile
import unittest
from pathlib import Path

import numpy as np

from brokers.mt5 import desk as DESK
from brokers.mt5.research import features as F
from brokers.mt5.research import protocol as PR
from brokers.mt5.research import xinst as X
from brokers.mt5.research import xinst2 as X2
from brokers.mt5.research.costs import BASE, DAY, STRESS
from brokers.mt5.research.simulator import simulate
from strategy_lab.registry import Registry

ts = lambda *a: calendar.timegm(a + (0,) * (6 - len(a)))  # noqa: E731
FORBIDDEN = ("покупай", "продавай", "входи", "сигнал")


def walk(n, seed=1, p0=100.0, sigma=0.02, start=None):
    rng = np.random.default_rng(seed)
    t, p, rows = start or ts(2010, 1, 1), p0, []
    for _ in range(n):
        o = p
        c = o * float(np.exp(rng.normal(0, sigma)))
        h = max(o, c) * (1 + abs(rng.normal(0, sigma / 2)))
        lo = min(o, c) * (1 - abs(rng.normal(0, sigma / 2)))
        rows.append({"open_time_ms": t * 1000, "open": o, "high": h, "low": lo, "close": c, "spread_points": 0})
        p, t = c, t + DAY
    return rows


class Pinned(unittest.TestCase):
    def test_same_admitted_rules_as_xinst_and_new_classes_only(self):
        self.assertIs(X2.ADMITTED, X.ADMITTED)
        self.assertEqual(X2.ADMITTED["volatility_breakout"]["params"], {"k": 2.0, "rr": 2.5, "stop_atr": 1.5})
        self.assertEqual(X2.ADMITTED["supply_demand"]["params"], {"k": 2.0, "life": 60, "rr": 2.5, "stop_atr": 2.5})
        allsyms = [s for u in X2.UNIVERSES.values() for s in u["symbols"]]
        self.assertEqual(len(allsyms), len(set(allsyms)))
        self.assertFalse(set(allsyms) & (set(PR.UNIVERSE) | set(X.SYMBOLS)))
        self.assertEqual(sorted(X2.UNIVERSES), ["crypto", "us_etf", "us_stocks"])
        self.assertEqual(len(X2.definition_sha()), 16)
        text = (X2.CRITERIA + json.dumps(X2.UNIVERSES, ensure_ascii=False)).lower()
        for w in FORBIDDEN:
            self.assertNotIn(w, text)

    def test_sources_are_public_keyless_hosts(self):
        self.assertTrue(X2.binance_url("BTCUSDT", 0).startswith("https://data-api.binance.vision/api/v3/klines?"))
        self.assertTrue(X2.yahoo_url("SPY").startswith("https://query1.finance.yahoo.com/v8/finance/chart/SPY?"))
        for u in (X2.binance_url("BTCUSDT", 0), X2.yahoo_url("SPY")):
            self.assertNotIn("key", u.lower())


class VenueCostModel(unittest.TestCase):
    def setUp(self):
        self.rows = walk(400, seed=3)
        self.b = F.from_rows("TEST", "1d", self.rows)
        self.cfg = {"fee_side": 0.0025, "spread_slip_side": 0.0005, "financing_annual": 0.10}

    def _one(self, side, scenario=BASE, i=300):
        c = X2.VenueCosts(self.b, self.cfg, scenario)
        lo = np.zeros(len(self.b), bool)
        sh = np.zeros(len(self.b), bool)
        (lo if side > 0 else sh)[i] = True
        tr = simulate(self.b, lo, sh, c, stop_atr=1.5, rr=2.5, max_bars=20, start_i=i, end_i=i + 2)
        self.assertEqual(len(tr), 1)
        return tr[0], c

    def test_round_trip_and_financing_are_charged_once(self):
        for side in (1, -1):
            t, c = self._one(side)
            rt = 2 * (0.0025 + 0.0005)
            self.assertAlmostEqual(c.rt, rt)
            e, x = t.entry_i, t.exit_i
            if side > 0:
                self.assertAlmostEqual(t.entry_px, self.b.o[e] * (1 + rt))
            else:
                self.assertAlmostEqual(t.entry_px, self.b.o[e])
            fin = 0.10 * (t.exit_t - t.entry_t) / DAY / 365 * self.b.o[e]
            self.assertAlmostEqual(t.swap_usd, -fin)
            self.assertEqual(t.commission_usd, 0.0)
            self.assertAlmostEqual(t.pnl_usd, t.gross_usd - fin)
            self.assertAlmostEqual(t.r, t.pnl_usd / t.risk_usd)
            # разбор издержек пакета xinst работает и с этой моделью: спред — круг по цене бара входа/выхода
            k = X.trade_costs(t, c)
            self.assertAlmostEqual(k["spread_usd"], rt * self.b.o[e if side > 0 else x])
            self.assertEqual(k["slip_usd"], 0.0)

    def test_stress_doubles_every_component(self):
        b, s = X2.VenueCosts(self.b, self.cfg, BASE), X2.VenueCosts(self.b, self.cfg, STRESS)
        self.assertAlmostEqual(s.rt, 2 * b.rt)
        self.assertAlmostEqual(s.fin, 2 * b.fin)
        self.assertAlmostEqual(s.swap_per_lot_usd(1, ts(2010, 6, 1), ts(2010, 6, 11)),
                               2 * b.swap_per_lot_usd(1, ts(2010, 6, 1), ts(2010, 6, 11)))

    def test_costs_lower_net_result_than_zero_cost(self):
        zero = {"fee_side": 0.0, "spread_slip_side": 0.0, "financing_annual": 0.0}
        p = {"k": 2.0, "rr": 2.5, "stop_atr": 1.5}
        fam = PR.FAM.FAMILIES["volatility_breakout"][1]
        lo, sh = fam(self.b, {"k": 2.0})
        a = simulate(self.b, lo, sh, X2.VenueCosts(self.b, zero), stop_atr=p["stop_atr"], rr=p["rr"], max_bars=20)
        c = simulate(self.b, lo, sh, X2.VenueCosts(self.b, self.cfg), stop_atr=p["stop_atr"], rr=p["rr"], max_bars=20)
        if a and c:
            self.assertLess(sum(t.pnl_usd for t in c), sum(t.pnl_usd for t in a))


class Parsing(unittest.TestCase):
    def test_binance_drops_unclosed_candle(self):
        d0 = ts(2020, 1, 1) * 1000
        page = [[d0 + i * 86_400_000, "1", "2", "0.5", "1.5", "10", d0 + (i + 1) * 86_400_000 - 1] for i in range(3)]
        rows = X2.parse_binance([page], now_ms=d0 + 2 * 86_400_000 + 5)
        self.assertEqual([r["t"] for r in rows], [ts(2020, 1, 1), ts(2020, 1, 2)])
        self.assertEqual(rows[0]["h"], 2.0)

    def test_yahoo_adjusts_whole_bar_and_drops_today(self):
        t1, t2, t3 = ts(2020, 1, 2, 14, 30), ts(2020, 1, 3, 14, 30), ts(2020, 1, 6, 14, 30)
        doc = {"chart": {"result": [{"timestamp": [t1, t2, t3],
                                     "indicators": {"quote": [{"open": [10, None, 12], "high": [11, 12, 13],
                                                               "low": [9, 10, 11], "close": [10, 11, 12]}],
                                                    "adjclose": [{"adjclose": [5, 5.5, 6]}]}}]}}
        rows = X2.parse_yahoo(doc, now_s=ts(2020, 1, 6, 15))
        self.assertEqual([r["t"] for r in rows], [ts(2020, 1, 2), ts(2020, 1, 3)])
        self.assertAlmostEqual(rows[0]["o"], 5.0)
        self.assertAlmostEqual(rows[0]["h"], 5.5)
        self.assertTrue(np.isnan(rows[1]["o"]))
        clean, qa = X2.clean_rows(rows)
        self.assertEqual(len(clean), 1)
        self.assertEqual(qa["dropped"], 1)

    def test_clean_repairs_high_low_and_respects_start(self):
        rows = [{"t": ts(2002, 12, 31), "o": 1, "h": 1, "l": 1, "c": 1},
                {"t": ts(2003, 1, 2), "o": 2.0, "h": 1.9, "l": 1.5, "c": 1.8},
                {"t": ts(2003, 1, 3), "o": 0.0, "h": 1, "l": 1, "c": 1}]
        clean, qa = X2.clean_rows(rows, X2._date_s("2003-01-01"))
        self.assertEqual(len(clean), 1)
        self.assertEqual((clean[0]["high"], clean[0]["low"]), (2.0, 1.5))
        self.assertEqual((qa["raw"], qa["dropped"], qa["repaired"]), (2, 1, 1))
        self.assertFalse(X2.eligibility(clean, qa)["ok"])
        ok = X2.eligibility(walk(1900), {"bad_share": 0.0})
        self.assertTrue(ok["ok"], ok)


class Batch(unittest.TestCase):
    def test_end_to_end_on_random_walk_records_without_hypotheses(self):
        datas = {u: X2.ExtData(u, {s: walk(1500 + 100 * i, seed=11 + i + 7 * k, p0=50.0 + i)
                                   for i, s in enumerate(cfg["symbols"][:3])})
                 for k, (u, cfg) in enumerate(X2.UNIVERSES.items())}
        res = []
        for d in datas.values():
            self.assertLess(d.start, d.oos_start)
            self.assertLess(d.oos_start, d.end)
            for fam, a in X2.ADMITTED.items():
                r = X2.evaluate(d, fam, a["params"], random_reps=5)
                p = r["primary"]
                self.assertEqual(r["first70"]["trades"] + r["last30"]["trades"], p["trades"])
                self.assertEqual(r["longs"]["trades"] + r["shorts"]["trades"], p["trades"])
                self.assertEqual(sum(v["trades"] for v in r["by_symbol"].values()), p["trades"])
                if p["trades"]:
                    self.assertGreater(p["costs"]["mean_spread_r"], 0)
                    self.assertGreater(p["costs"]["mean_swap_r"], 0)
                    self.assertLessEqual(p["stress_expectancy_r"], p["expectancy_r"] + 0.05)
                res.append(r)
        self.assertEqual(len(res), 6)
        res = X2.decide(res, global_family_size=14)
        with tempfile.TemporaryDirectory() as td:
            reg = Registry(Path(td) / "lab.db")
            before = reg.total_trials()
            out = X2.record(reg, res, datas, series_id=reg.create_series(X2.TITLE, "t"), git_commit="x")
            self.assertEqual(out["after"]["total_trials_lower_bound"] - before["total_trials_lower_bound"], 6)
            self.assertEqual(reg.global_family_size(), 6)
            self.assertEqual(reg.hypotheses(), [])
            self.assertEqual(DESK.candidates(reg), [])
            self.assertEqual({u["note"] for u in reg.usage("yahoo:chart")}, {f"{f}|1d|xinst2" for f in X2.ADMITTED})
        rep = {"generated_at": "t", "git_commit": "x", "definition_sha": X2.definition_sha(), "data_dir": "d",
               "trials": out, "global_family_size": 14, "results": res,
               "universes": {u: {"symbols": sorted(d.bars), "costs": d.venue_costs, "split_utc": PR._iso(d.oos_start),
                                 "excluded": {}} for u, d in datas.items()}}
        text = X2.markdown(rep).lower()
        for w in FORBIDDEN:
            self.assertNotIn(w, text)
        json.dumps(res, default=str)

    def test_decide_criteria(self):
        def mk(n, e, ci_lo, f, la, stress, p=0.01):
            s = lambda k, x: {"trades": k, "expectancy_r": x}  # noqa: E731
            return {"symbols": ["A", "B"], "random_control": {"p95": 0.0},
                    "primary": {"trades": n, "expectancy_r": e, "ci_expectancy": [ci_lo, e + 0.1], "p_value": p,
                                "stress_expectancy_r": stress},
                    "first70": s(*f), "last30": s(*la)}
        r = X2.decide([mk(200, 0.2, 0.05, (140, 0.2), (60, 0.2), 0.1),       # A
                       mk(200, 0.1, -0.02, (140, 0.1), (60, 0.05), 0.02),     # только B
                       mk(200, 0.1, -0.02, (140, 0.1), (20, 0.3), 0.02),      # последние 30 %: < 30 сделок
                       mk(200, 0.2, 0.05, (140, 0.2), (60, 0.2), -0.01),      # ×2 ≤ 0
                       mk(200, -0.1, -0.3, (140, -0.1), (60, -0.1), -0.2),
                       mk(10, 0.5, None, (7, 0.5), (3, 0.5), 0.4)], global_family_size=20)
        self.assertEqual([x["status"] for x in r], ["candidate_A", "candidate_B", "positive_not_confirmed",
                                                     "positive_not_confirmed", "rejected_negative",
                                                     "insufficient_sample"])
        self.assertEqual(r[0]["candidate_symbols"], ["A", "B"])
        self.assertEqual(r[2]["candidate_symbols"], [])


if __name__ == "__main__":
    unittest.main()
