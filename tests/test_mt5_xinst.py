"""Пакет «вне вселенной» (brokers/mt5/research/xinst.py): отбор, разбор издержек, курсы, фиксированные правила,
учёт в реестре без гипотез и решения по заранее заданным критериям."""
from __future__ import annotations

import calendar
import hashlib
import inspect
import json
import tempfile
import unittest
from pathlib import Path

import numpy as np

from brokers.mt5 import desk as DESK
from brokers.mt5.history import MT5History
from brokers.mt5.research import families as FAM
from brokers.mt5.research import features as F
from brokers.mt5.research import protocol as PR
from brokers.mt5.research import xinst as X
from brokers.mt5.research.costs import BASE, DAY, FX, CostScenario, SymbolCosts
from brokers.mt5.research.simulator import simulate
from strategy_lab.registry import Registry

ts = lambda *a: calendar.timegm(a + (0,) * (6 - len(a)))  # noqa: E731
SPEC = {"name": "AUDCAD", "currency_base": "AUD", "point": 1e-05, "trade_contract_size": 100000.0, "currency_profit": "CAD",
        "volume_min": 0.01, "volume_step": 0.01, "volume_max": 500.0, "swap_mode": 1, "swap_long": 6.4,
        "swap_short": -15.4, "swap_rollover3days": 3, "spread": 7, "server": "MetaQuotes-Demo", "tradable": True,
        "trade_mode_label": "full", "nature": "forex_otc", "trade_tick_size": 1e-05,
        "trade_tick_value": 1 / 1.40}


def daily(n, seed=1, start=None, sigma=0.006, p0=0.92, spread=12):
    rng = np.random.default_rng(seed)
    t, p, rows = start or ts(2000, 1, 3, 22), p0, []
    while len(rows) < n:
        if (t // DAY + 3) % 7 < 5:
            o = p
            c = o * float(np.exp(rng.normal(0, sigma)))
            h = max(o, c) * (1 + abs(rng.normal(0, sigma / 2)))
            lo = min(o, c) * (1 - abs(rng.normal(0, sigma / 2)))
            rows.append({"open_time_ms": t * 1000, "open": o, "high": h, "low": lo, "close": c, "tick_volume": 1,
                         "spread_points": spread, "real_volume": 0, "closed": True, "tz_uncertain": False})
            p = c
        t += DAY
    return rows


def cad_fx(rate=1.40):
    return FX({"USDCAD": (np.array([ts(1999, 1, 1)]), np.array([rate]))})


def rule_hash_eol(fam: str, eol: bytes) -> str:
    """desk.rule_hash с заданными концами строк файлов (он побайтовый: рабочая копия Windows — CRLF, CI на Linux —
    LF; inspect.getsource от концов строк не зависит)."""
    h = hashlib.sha256(inspect.getsource(FAM.FAMILIES[fam][1]).encode())
    for f in ("features.py", "simulator.py", "costs.py"):
        b = (Path(F.__file__).parent / f).read_bytes().replace(b"\r\n", b"\n")
        h.update(b.replace(b"\n", eol))
    return h.hexdigest()[:16]


class Pinned(unittest.TestCase):
    def test_admitted_params_and_rule_hash_are_pinned(self):
        self.assertEqual(X.ADMITTED["volatility_breakout"]["params"], {"k": 2.0, "rr": 2.5, "stop_atr": 1.5})
        self.assertEqual(X.ADMITTED["supply_demand"]["params"], {"k": 2.0, "life": 60, "rr": 2.5, "stop_atr": 2.5})
        for fam, a in X.ADMITTED.items():
            # зафиксированы значения рабочей копии отдела (Windows, CRLF); на LF-копии тот же код даёт другой хеш
            self.assertEqual(rule_hash_eol(fam, b"\r\n"), a["rule_hash"], fam)
            self.assertIn(DESK.rule_hash(fam)[:16], (rule_hash_eol(fam, b"\r\n"), rule_hash_eol(fam, b"\n")), fam)
            grid = FAM.combos(FAM.FAMILIES[fam][0])
            self.assertIn(a["params"], grid)                     # одна точка исходной сетки, новых значений нет

    def test_batch_is_out_of_universe_and_groups_cover_it(self):
        self.assertFalse(set(X.SYMBOLS) & set(PR.UNIVERSE))
        grouped = [s for g in X.GROUPS.values() for s in g]
        self.assertEqual(sorted(grouped), sorted(X.SYMBOLS))
        self.assertEqual(len(grouped), len(set(grouped)))
        self.assertEqual(len(X.definition_sha()), 16)
        for w in ("покупай", "продавай", "входи", "сигнал"):
            self.assertNotIn(w, (X.CRITERIA + json.dumps(X.EXCLUDED, ensure_ascii=False)).lower())


class Eligibility(unittest.TestCase):
    def setUp(self):
        self.rows = daily(1600)
        self.now = self.rows[-1]["open_time_ms"] / 1000 + DAY

    def test_good_g8_cross_passes(self):
        r = X.eligibility(SPEC, self.rows, cad_fx(), now_s=self.now)
        self.assertTrue(r["ok"], r["reasons"])
        self.assertLess(r["metrics"]["tick_value_err"], 0.001)

    def test_each_criterion_rejects(self):
        cases = {"trade_mode_label": "disabled", "swap_mode": 5, "currency_profit": "SEK", "nature": "exchange_stock",
                 "trade_tick_value": 1.0, "name": "EURUSD", "currency_base": "TRY"}
        for k, v in cases.items():
            r = X.eligibility({**SPEC, k: v}, self.rows, cad_fx(), now_s=self.now)
            self.assertFalse(r["ok"], k)
        self.assertFalse(X.eligibility(SPEC, self.rows[:1000], cad_fx(), now_s=self.now)["ok"])      # < 5 лет
        wide = daily(1600, spread=3000)
        r = X.eligibility(SPEC, wide, cad_fx(), now_s=self.now)
        self.assertFalse(r["ok"])
        self.assertTrue(any("спред" in x for x in r["reasons"]))
        self.assertFalse(X.eligibility(None, self.rows, cad_fx(), now_s=self.now)["ok"])


class ExtendedFX(unittest.TestCase):
    def test_daily_before_hourly_and_close_time_is_end_of_bar(self):
        h = MT5History(":memory:", clock=lambda: ts(2030, 1, 1))
        d1 = [{"open_time_ms": ts(2010, 1, 4 + i, 22) * 1000, "open": 1.0, "high": 9.0, "low": 0.9, "close": 1.0 + i,
               "tick_volume": 1, "spread_points": 1, "real_volume": 0, "closed": True} for i in range(5)]
        h1 = [{"open_time_ms": ts(2010, 1, 7, 10 + i) * 1000, "open": 50.0, "high": 60.0, "low": 0.9, "close": 50.0 + i,
               "tick_volume": 1, "spread_points": 1, "real_volume": 0, "closed": True} for i in range(3)]
        self.assertEqual(h.write("EURUSD", "1d", d1)["new"], 5)
        self.assertEqual(h.write("EURUSD", "1h", h1)["new"], 3)
        fx = X.fx_extended(h, pairs=["EURUSD"])
        t, px = fx.series["EURUSD"]
        self.assertTrue(np.all(np.diff(t) > 0))
        # D1-бар 2010-01-04 22:00 закрывается 2010-01-05 22:00: до этого момента его курс неизвестен
        self.assertAlmostEqual(fx.usd_per_unit("EUR", ts(2010, 1, 5, 21)), 1.0)      # (клип к первому значению)
        self.assertAlmostEqual(fx.usd_per_unit("EUR", ts(2010, 1, 5, 22)), 1.0)
        self.assertAlmostEqual(fx.usd_per_unit("EUR", ts(2010, 1, 6, 22)), 2.0)
        self.assertAlmostEqual(fx.usd_per_unit("EUR", ts(2010, 1, 7, 11)), 50.0)     # дальше — часовые закрытия
        self.assertAlmostEqual(fx.usd_per_unit("EUR", ts(2010, 1, 7, 13)), 52.0)
        self.assertFalse((px == 3.0).any())                                         # D1 после начала H1 не берётся


class TradeCosts(unittest.TestCase):
    """gross_usd + (спред + проскальзывание) = движение bid за сделку — разбор совпадает с симулятором."""

    def bars(self, prices, spread=20):
        rows = [{"open_time_ms": (ts(2026, 3, 2) + i * DAY) * 1000, "open": o, "high": h, "low": lo, "close": c,
                 "spread_points": spread} for i, (o, h, lo, c) in enumerate(prices)]
        return F.from_rows("AUDCAD", "1d", rows)

    def setUp(self):
        self.flat = [(0.9200, 0.9210, 0.9190, 0.9200)] * 30 + [(0.9200, 0.9230, 0.9195, 0.9220)] * 8

    def check(self, side, stop_atr, max_bars):
        b = self.bars(self.flat)
        c = SymbolCosts(SPEC, b.spread, BASE, fx=cad_fx())
        lo, sh = np.zeros(len(b), bool), np.zeros(len(b), bool)
        (lo if side > 0 else sh)[29] = True
        t = simulate(b, lo, sh, c, stop_atr=stop_atr, rr=50.0, max_bars=max_bars)[0]
        k = X.trade_costs(t, c)
        slip_x = c.slip if t.reason != "target" else 0.0
        exit_bid = t.exit_px + slip_x if side > 0 else t.exit_px - c.spread_pts[t.exit_i] * c.pt - slip_x
        move = side * (exit_bid - b.o[t.entry_i]) * c.cs / 1.40
        self.assertAlmostEqual(t.gross_usd + k["spread_usd"] + k["slip_usd"], move, places=6)
        self.assertAlmostEqual(k["total_usd"], k["spread_usd"] + k["slip_usd"] - t.swap_usd + t.commission_usd)
        self.assertAlmostEqual(k["total_r"], k["total_usd"] / t.risk_usd)
        return t, k

    def test_long_time_exit(self):
        t, k = self.check(1, 50.0, 3)
        self.assertEqual(t.reason, "time")
        self.assertGreater(k["spread_r"], 0)
        self.assertGreater(k["slip_r"], 0)
        self.assertLess(k["swap_r"], 0)                       # положительный своп лонга — доход, издержка < 0

    def test_short_time_exit_pays_spread_at_exit(self):
        t, k = self.check(-1, 50.0, 3)
        self.assertEqual(t.reason, "time")

    def test_long_stop_exit(self):
        t, _ = self.check(1, 0.05, 5)
        self.assertEqual(t.reason, "stop")

    def test_zero_cost_scenario_difference_matches_breakdown_when_path_identical(self):
        b = self.bars(self.flat)
        zero = CostScenario("zero", spread_mult=0.0, slip_frac=0.0, commission_per_lot=0.0, swap_mult=0.0)
        lo = np.zeros(len(b), bool)
        lo[29] = True
        cb, cz = SymbolCosts(SPEC, b.spread, BASE, fx=cad_fx()), SymbolCosts(SPEC, b.spread, zero, fx=cad_fx())
        tb = simulate(b, lo, ~lo & False, cb, stop_atr=50.0, rr=50.0, max_bars=4)[0]
        tz = simulate(b, lo, ~lo & False, cz, stop_atr=50.0, rr=50.0, max_bars=4)[0]
        self.assertEqual((tb.entry_i, tb.exit_i), (tz.entry_i, tz.exit_i))
        self.assertAlmostEqual(tz.pnl_usd - tb.pnl_usd, X.trade_costs(tb, cb)["total_usd"], places=6)


def make_hist(symbols=("AUDCAD", "EURCHF", "XAUEUR"), n=2200):
    rows = {s: daily(n, seed=i + 5, p0=(0.92, 1.05, 1800.0)[i]) for i, s in enumerate(symbols)}
    last = max(r[-1]["open_time_ms"] for r in rows.values()) // 1000
    h = MT5History(":memory:", clock=lambda: last + 5 * DAY)
    ccy = {"AUDCAD": "CAD", "EURCHF": "CHF", "XAUEUR": "EUR"}
    for s in symbols:
        spec = {**SPEC, "name": s, "currency_profit": ccy[s]}
        if s == "XAUEUR":
            spec.update(point=0.01, trade_contract_size=100.0, trade_tick_size=0.01)
        h.save_spec(spec)
        h.write(s, "1d", rows[s])
    for p, px in (("USDCAD", 1.40), ("USDCHF", 0.90), ("EURUSD", 1.10)):
        h.write(p, "1d", [{**r, "open": px, "high": px * 1.001, "low": px * 0.999, "close": px}
                          for r in daily(n, seed=99)])
    return h


class Batch(unittest.TestCase):
    def test_end_to_end_on_random_walk_records_without_hypotheses(self):
        h = make_hist()
        groups = {"g8_crosses": ("AUDCAD", "EURCHF"), "metal_crosses": ("XAUEUR",)}
        fx = X.fx_extended(h)
        data = PR.Data(h, "1d", list(groups["g8_crosses"] + groups["metal_crosses"]), fx=fx)
        self.assertEqual(data.excluded, {})
        res = []
        for fam, a in X.ADMITTED.items():
            r = X.evaluate_family(data, fam, a["params"], groups=groups, random_reps=10)
            r["oos_independence"] = {"class": "first_use"}
            res.append(r)
        # отрезки — разбиение тех же сделок по времени входа
        for r in res:
            seg = r["segments"]
            self.assertEqual(seg["full"]["trades"], r["primary"]["trades"])
            self.assertEqual(seg["early"]["trades"] + seg["protocol_dev"]["trades"] + seg["protocol_oos"]["trades"],
                             r["primary"]["trades"])
            self.assertEqual(sum(v["trades"] for v in r["by_symbol"].values()), r["primary"]["trades"])
            self.assertEqual(sum(v["trades"] for v in r["by_group"].values()), r["primary"]["trades"])
            self.assertIn("owner_caps", r["profiles"])
            if r["primary"]["trades"]:
                c = r["primary"]["costs"]
                self.assertGreater(c["mean_spread_r"], 0)
                self.assertAlmostEqual(c["mean_total_r"], c["mean_spread_r"] + c["mean_slip_r"] + c["mean_swap_r"]
                                       + c["mean_commission_r"], places=4)
        res = X.decide(res, global_family_size=8)
        for r in res:
            self.assertIn(r["status"], ("confirmed_xinst", "positive_not_confirmed", "rejected_negative",
                                        "insufficient_sample"))
            self.assertNotEqual(r["status"], "confirmed_xinst")                    # случайное блуждание
            self.assertEqual(r["candidates_for_owner"], [])
        with tempfile.TemporaryDirectory() as d:
            reg = Registry(Path(d) / "lab.db")
            before = reg.total_trials()
            self.assertEqual(X.independence(reg, data)["class"], "first_use")
            out = X.record(reg, res, data, series_id=reg.create_series(X.TITLE, "t"), git_commit="x")
            self.assertEqual(out["after"]["total_trials_lower_bound"] - before["total_trials_lower_bound"], 2)
            self.assertEqual(reg.global_family_size(), 2)
            self.assertEqual(reg.hypotheses(), [])                               # гипотез нет → не кандидаты отдела
            self.assertEqual(DESK.candidates(reg), [])
            self.assertEqual(X.independence(reg, data)["class"], "shared_holdout")  # данные теперь увидены
            notes = {u["note"] for u in reg.usage(PR.SOURCE)}
            self.assertEqual(notes, {f"{f}|1d|xinst" for f in X.ADMITTED})
            # обычный протокол этого семейства на этих инструментах теперь видит использованный отрезок
            self.assertTrue(reg.prior_studies("volatility_breakout", "1d", PR.SOURCE))
        text = X.markdown({"generated_at": "t", "symbols": sorted(data.bars), "trials": out, "results": res,
                           "excluded": {"x": "y"}, "segments_utc": {}})
        for w in ("покупай", "продавай", "входи", "сигнал"):
            self.assertNotIn(w, text.lower())
        json.dumps([{k: v for k, v in r.items() if not k.startswith("_")} for r in res], default=str)

    def test_decide_confirms_only_with_all_block_rules_and_recent_segment(self):
        base = {"family": "volatility_breakout", "symbols": ["AUDCAD"], "regimes": {"trend": {"expectancy_r": 0.2},
                                                                                   "range": {"expectancy_r": 0.1}},
                "by_year": {2020: {"sum_r": 5.0, "trades": 50}}, "profiles": {"owner_caps": {}},
                "random_control": {"p95": 0.05}, "by_symbol": {"AUDCAD": {"trades": 400, "sum_r": 80.0}},
                "by_group": {"g8_crosses": {"expectancy_r": 0.2}}}
        good = {**base, "primary": {"trades": 400, "expectancy_r": 0.2, "profit_factor": 1.4, "p_value": 0.001,
                                    "stress_expectancy_r": 0.15},
                "segments": {"protocol_oos": {"expectancy_r": 0.1}}}
        groups, X.GROUPS = X.GROUPS, {"g8_crosses": ("AUDCAD",)}
        try:
            r = X.decide([json.loads(json.dumps(good))], 8)[0]
            self.assertEqual(r["status"], "confirmed_xinst")
            self.assertEqual(r["candidates_for_owner"], ["AUDCAD"])
            recent_neg = json.loads(json.dumps(good))
            recent_neg["segments"]["protocol_oos"]["expectancy_r"] = -0.01
            self.assertEqual(X.decide([recent_neg], 8)[0]["status"], "positive_not_confirmed")
            weak = json.loads(json.dumps(good))
            weak["primary"]["p_value"] = 0.01                                      # 0.01 × 8 = 0.08 ≥ 0.05
            self.assertEqual(X.decide([weak], 8)[0]["status"], "positive_not_confirmed")
            neg = json.loads(json.dumps(good))
            neg["primary"]["expectancy_r"] = -0.05
            self.assertEqual(X.decide([neg], 8)[0]["status"], "rejected_negative")
            few = json.loads(json.dumps(good))
            few["primary"]["trades"] = 12
            self.assertEqual(X.decide([few], 8)[0]["status"], "insufficient_sample")
            for r in (recent_neg, weak, neg, few):
                self.assertEqual(r["candidates_for_owner"], [])
        finally:
            X.GROUPS = groups


if __name__ == "__main__":
    unittest.main()
