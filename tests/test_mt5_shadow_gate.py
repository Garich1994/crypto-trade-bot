"""Ворота Shadow g1: статусы по заранее заданным критериям, независимое подтверждение, только чтение журнала."""
from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from pathlib import Path

import numpy as np

from brokers.mt5.shadow import gate as G

DAY = 86400
T0 = 1_796_000_000 - 1_796_000_000 % DAY     # полночь UTC


def trades(rs, *, family="liquidity_sweep", tf="15m", policy="fixed_rr2", start=T0, per_day=4, hours=(3, 9, 15, 19),
           symbol="EURUSD", regime="range/low_vol", cost=0.05):
    out = []
    for i, r in enumerate(rs):
        d, k = divmod(i, per_day)
        e = start + d * DAY + hours[k % len(hours)] * 3600
        out.append({"family": family, "tf": tf, "policy": policy, "symbol": symbol, "regime": regime, "r": float(r),
                    "entry_t": e, "exit_t": e + 1800, "cost_r": cost, "mfe_r": max(r, 0) + 0.3, "mae_r": -0.4,
                    "reason": "target" if r > 0 else "stop", "cluster": f"c{i}"})
    return out


def good(n, seed=0):
    pat = [2.0, -1.0, 2.0, -1.0, -1.0, 2.0, -1.0, -1.0, 2.0, -1.0]   # ожидание +0.2 R, PF 1.33, без случайности
    k = seed % len(pat)
    return [pat[(i + k) % len(pat)] for i in range(n)]


class Statuses(unittest.TestCase):
    def test_small_sample_is_observation(self):
        r = G.evaluate(trades(good(20)), family="liquidity_sweep", tf="15m")
        self.assertEqual(r["status"], "observe")

    def test_clearly_negative_is_rejected(self):
        r = G.evaluate(trades([-1.0] * 35 + [2.0] * 5), family="donchian_breakout", tf="30m")
        self.assertEqual(r["status"], "reject")

    def test_positive_in_both_windows_is_candidate(self):
        r = G.evaluate(trades(good(60)), family="liquidity_sweep", tf="15m")
        self.assertEqual(r["status"], "candidate", r.get("why"))
        self.assertTrue(all(r["checks"].values()))

    def test_second_window_negative_is_not_candidate(self):
        rs = good(30) + [-1.0] * 25 + [2.0] * 5
        r = G.evaluate(trades(rs), family="liquidity_sweep", tf="15m")
        self.assertNotEqual(r["status"], "candidate")
        self.assertIn("окно B: ожидание > 0", r["why"])

    def test_single_session_is_not_enough(self):
        r = G.evaluate(trades(good(60), hours=(9,)), family="liquidity_sweep", tf="15m")
        self.assertNotEqual(r["status"], "candidate")

    def test_costs_stress_blocks_thin_edge(self):
        rs = [1.0 if i % 2 == 0 else -0.85 for i in range(60)]           # +0.075 R при издержках 0.3 R
        r = G.evaluate(trades(rs, cost=0.3), family="liquidity_sweep", tf="15m")
        self.assertNotEqual(r["status"], "candidate")

    def test_revoked_rule_is_flagged(self):
        r = G.evaluate(trades(good(60), tf="1d", family="supply_demand"), family="supply_demand", tf="1d")
        self.assertTrue(r["flags"])

    def test_conditions_breakdown(self):
        c = G.conditions(trades(good(40)))
        self.assertEqual(set(c["session"]), {"asia", "london", "new_york"})
        self.assertIn("stops_after_1r_mfe", c)


class Confirmation(unittest.TestCase):
    def test_confirmation_only_on_trades_after_candidate_date(self):
        first = trades(good(60))
        rep, hist = G.review(first, now=T0 + 16 * DAY)
        key = "liquidity_sweep|15m|fixed_rr2"
        self.assertEqual(hist[key]["first_candidate_t"], T0 + 16 * DAY)
        later = trades(good(140, seed=7), start=T0 + 17 * DAY)
        rep2, hist2 = G.review(first + later, history=hist, now=T0 + 60 * DAY)
        r = next(x for x in rep2["results"] if x["variant"] == key)
        self.assertEqual(r["since_candidate"]["trades"], 140)                  # только после даты кандидата
        self.assertEqual(r["status"], "confirmed")
        self.assertEqual(hist2[key]["first_candidate_t"], T0 + 16 * DAY)      # дата не переписывается

    def test_noise_after_candidate_is_not_confirmed(self):
        first = trades(good(60))
        _, hist = G.review(first, now=T0 + 16 * DAY)
        rng = np.random.default_rng(3)
        noise = [1.0 if x < 0.5 else -1.0 for x in rng.random(140)]
        rep, _ = G.review(first + trades(noise, start=T0 + 17 * DAY), history=hist, now=T0 + 60 * DAY)
        r = rep["results"][0]
        self.assertNotEqual(r["status"], "confirmed")


class ReadOnly(unittest.TestCase):
    def test_run_reads_journal_without_changing_it(self):
        from brokers.mt5.shadow.store import ShadowStore
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "shadow.db"
            s = ShadowStore(p, clock=lambda: T0)
            s.ensure_versions("p2-shadow-2")
            before = hashlib.sha256(p.read_bytes()).hexdigest()
            rep = G.run(p, d, now=T0)
            self.assertEqual(hashlib.sha256(p.read_bytes()).hexdigest(), before)
            self.assertEqual(rep["model_version"], "p2-shadow-2")
            self.assertEqual(rep["variants"], 0)
            self.assertTrue((Path(d) / "shadow-gate.json").exists())
            self.assertEqual(json.loads((Path(d) / "shadow-gate-history.json").read_text(encoding="utf-8")),
                             {"p2-shadow-2": {}})

    def test_gate_code_has_no_order_or_terminal_path(self):
        src = Path(G.__file__).read_text(encoding="utf-8")
        for bad in ("order_send", "order_check", "MetaTrader5", "initialize(", "admit", "UPDATE ", "INSERT ", "DELETE "):
            self.assertNotIn(bad, src)


if __name__ == "__main__":
    unittest.main()
