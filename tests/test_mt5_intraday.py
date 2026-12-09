"""Пакет «intraday cost»: новые семейства (структурный стоп / стоп H4, недорогие инструменты, фильтр издержек),
симулятор с политиками сопровождения, отсутствие заглядывания вперёд (условия И расстояние стопа), неизменность
прежних правил, предрегистрация и прогон по протоколу на синтетической истории."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import numpy as np

from brokers.mt5 import desk
from brokers.mt5.research import discovery as D
from brokers.mt5.research import families as FAM
from brokers.mt5.research import features as F
from brokers.mt5.research import intraday as IC
from brokers.mt5.research import intraday_batch as IB
from brokers.mt5.research import protocol as PR
from brokers.mt5.research.costs import FX, SymbolCosts
from brokers.mt5.research.simulator import simulate
from strategy_lab.registry import Registry
from tests.test_mt5_quant_p0 import server_walk, ts

IC_NAMES = [k for k in FAM.FAMILIES if k.startswith("ic_")]
SPEC = {"name": "EURUSD", "point": 1e-5, "trade_contract_size": 100000.0, "currency_profit": "USD",
        "swap_mode": 1, "swap_long": -0.7, "swap_short": -1.0, "volume_min": 0.01, "volume_step": 0.01}


def uni(tf="1h", tf_s=3600, n=3000, sigma=0.0015):
    rng = np.random.default_rng(42)
    common = rng.normal(0, 0.0012, n + 10)
    out = {s: F.from_rows(s, tf, server_walk(n, tf_s=tf_s, seed=i + 3, common=common, p0=1.0 + 0.1 * i,
                                             sigma=sigma, start=ts(2019, 1, 7)))
           for i, s in enumerate(("EURUSD", "GBPUSD", "USDJPY", "XAUUSD", "NZDUSD"))}
    for b in out.values():
        b.cache["universe"] = out
    return out


def _norm(t) -> dict:
    return {k: (float(v) if isinstance(v, (int, float, np.integer, np.floating)) else v) for k, v in t.to_dict().items()}


def costs(b):
    return SymbolCosts(SPEC, b.spread, fx=FX({}))


class Registration(unittest.TestCase):
    def test_admitted_rule_hashes_unchanged(self):
        """Как на ПК владельца (CRLF); в CI (LF) те же байты — заменой окончаний строк."""
        import hashlib
        import inspect
        crlf, lf = bytes([13, 10]), bytes([10])
        for name, want in (("volatility_breakout", "7b14c79e57e1d719"), ("supply_demand", "ded264596f1a26a6")):
            fn = FAM.FAMILIES[name][1]
            self.assertFalse(hasattr(fn, "rule_deps"), name)
            h = hashlib.sha256(inspect.getsource(fn).encode())
            for f in ("features.py", "simulator.py", "costs.py"):
                h.update((desk._RESEARCH_DIR / f).read_bytes().replace(crlf, lf).replace(lf, crlf))
            self.assertEqual(h.hexdigest()[:16], want, name)

    def test_families_and_grids(self):
        self.assertEqual(len(IC_NAMES), 12)
        for name in IC_NAMES:
            fam, fn = FAM.FAMILIES[name]
            self.assertTrue(hasattr(fn, "ext_simulate"))
            self.assertEqual(fn.rule_deps, IC.RULE_DEPS)
            self.assertIsNotNone(desk.rule_hash(name))
            for c in FAM.combos(fam):
                self.assertIn(c["rr"], (2.0, 3.0))                        # R:R владельца не меньше 2
            self.assertLessEqual(len(FAM.combos(fam)), 8)

    def test_only_low_cost_symbols(self):
        u = uni()
        for name in IC_NAMES:
            p = FAM.combos(FAM.FAMILIES[name][0])[0]
            lo, sh, dist = FAM.FAMILIES[name][1].ext_rule(u["NZDUSD"], p)
            self.assertFalse(lo.any() or sh.any(), name)


class Simulator(unittest.TestCase):
    def test_fixed_matches_simulate(self):
        b = uni()["EURUSD"]
        lo, sh = FAM.donchian_breakout(b, {"n": 20})
        c = costs(b)
        for sa, rr in ((1.5, 2.0), (2.5, 3.0)):
            a = simulate(b, lo, sh, c, stop_atr=sa, rr=rr, max_bars=48)
            x = IC.simulate_ext(b, lo, sh, sa * F.atr(b), c, rr=rr, max_bars=48, max_cost_r=None)
            self.assertGreater(len(a), 20)
            self.assertEqual([_norm(t) for t in a], [_norm(t) for t in x])

    def test_policies(self):
        b = uni()["EURUSD"]
        lo, sh = FAM.donchian_breakout(b, {"n": 20})
        d = 1.5 * F.atr(b)
        c = costs(b)
        fx = IC.simulate_ext(b, lo, sh, d, c, rr=3.0, max_bars=48, max_cost_r=None)
        ts_ = IC.simulate_ext(b, lo, sh, d, c, rr=3.0, max_bars=48, policy="tstop", tstop_n=6, max_cost_r=None)
        pa = IC.simulate_ext(b, lo, sh, d, c, rr=3.0, max_bars=48, policy="partial", max_cost_r=None)
        self.assertTrue(any(t.reason == "tstop" for t in ts_))
        self.assertTrue(all(t.exit_i - t.entry_i <= 5 for t in ts_ if t.reason == "tstop"))
        self.assertTrue(any(t.reason.startswith("partial+") for t in pa))
        for t in pa:                                                       # после частичной фиксации стоп ≥ безубытка
            if t.reason == "partial+stop":
                self.assertGreater(t.r, 0.3)
        for t in fx + ts_ + pa:
            self.assertGreaterEqual(t.r, -1.6)
        with self.assertRaises(ValueError):
            IC.simulate_ext(b, lo, sh, d, c, rr=2.0, max_bars=4, policy="dyn")

    def test_cost_gate(self):
        b = uni()["EURUSD"]
        lo, sh = FAM.donchian_breakout(b, {"n": 20})
        c = costs(b)
        tiny = np.full(len(b), 2e-5)                                       # стоп 2 пункта — издержки > 5 % стопа
        self.assertEqual(IC.simulate_ext(b, lo, sh, tiny, c, rr=2.0, max_bars=10), [])
        self.assertTrue(IC.simulate_ext(b, lo, sh, 1.5 * F.atr(b), c, rr=2.0, max_bars=10))

    def test_truncation(self):
        """Сделки, закрытые до отсечения, на усечённой истории те же (все политики)."""
        b = uni()["EURUSD"]
        lo, sh = FAM.donchian_breakout(b, {"n": 20})
        d = 1.5 * F.atr(b)
        c = costs(b)
        for pol in IC.POLICIES:
            full = IC.simulate_ext(b, lo, sh, d, c, rr=2.0, max_bars=24, policy=pol, tstop_n=6)
            for k in (1500, 2222, 2900):
                bc = b.cut(k)
                part = IC.simulate_ext(bc, lo[:k], sh[:k], d[:k], SymbolCosts(SPEC, b.spread, fx=FX({})), rr=2.0,
                                       max_bars=24, policy=pol, tstop_n=6)
                a = [t.to_dict() for t in full if t.exit_i < k - 1]
                p = [t.to_dict() for t in part if t.exit_i < k - 1 and t.reason != "end"]
                self.assertEqual(a, p, (pol, k))


class NoLookahead(unittest.TestCase):
    def _check(self, tf, tf_s, n, names):
        u = uni(tf, tf_s, n)
        fired = 0
        for name in names:
            fn = FAM.FAMILIES[name][1]
            for p in FAM.combos(FAM.FAMILIES[name][0]):
                for s in ("EURUSD", "XAUUSD"):
                    b = u[s]
                    lo, sh, dist = fn.ext_rule(b, p)
                    fired += int(lo.sum() + sh.sum())
                    for k in (n // 2, n // 2 + 333, n - 401, n - 7):
                        cu = {x: v.cut(int(np.searchsorted(v.t, b.t[k - 1], side="right"))) for x, v in u.items()}
                        for v in cu.values():
                            v.cache["universe"] = cu
                        lo2, sh2, d2 = fn.ext_rule(cu[s], p)
                        np.testing.assert_array_equal(lo[:k], lo2, err_msg=f"{name} {p} {k}")
                        np.testing.assert_array_equal(sh[:k], sh2, err_msg=f"{name} {p} {k}")
                        np.testing.assert_array_equal(dist[:k], d2, err_msg=f"{name} {p} {k}")
                    g1 = IC.cost_gate(b, dist, 1e-5)
                    g2 = IC.cost_gate(b.cut(n - 400), dist[:n - 400], 1e-5)
                    np.testing.assert_array_equal(g1[:n - 400], g2)
        self.assertGreater(fired, 0)

    def test_m15(self):
        self._check("15m", 900, 6000, [k for k in IC_NAMES if "15m" in IC.SPECS[k]["tfs"]])

    def test_m30(self):
        self._check("30m", 1800, 5000, [k for k in IC_NAMES if "30m" in IC.SPECS[k]["tfs"]])

    def test_h1(self):
        self._check("1h", 3600, 3000, [k for k in IC_NAMES if "1h" in IC.SPECS[k]["tfs"]])

    def test_h4_from_working_bars(self):
        b = uni("1h", 3600, 2000)["EURUSD"]
        hb = IC.h4_bars(b)
        g = (b.t + FAM._server_offset(b.t)) // 14400
        for k, key in enumerate(np.unique(g)[:200]):
            m = g == key
            self.assertEqual(hb.h[k], b.h[m].max())
            self.assertEqual(hb.l[k], b.l[m].min())
            self.assertEqual(hb.c[k], b.c[m][-1])


class Batch(unittest.TestCase):
    def test_preregistration(self):
        self.assertEqual(len(IB.BATCH), 14)
        self.assertLessEqual(len(IB.BATCH), 16)
        self.assertEqual(len({h.key for h in IB.BATCH}), 14)
        self.assertEqual(IB.grid_points(), 84)
        for h in IB.BATCH:
            self.assertTrue(PR.tf_allowed(FAM.FAMILIES[h.family][0], h.tf), h.key)
        text = (IB.SERIES_RATIONALE + " ".join(h.rationale for h in IB.BATCH) + IB.__doc__ + IC.__doc__).lower()
        for w in ("покупай", "продавай", "входи", "сигнал"):
            self.assertNotIn(w, text)

    def test_cycle_on_synthetic_history(self):
        from tests.test_mt5_research import make_hist
        h = make_hist(n=6000, tf="1h")
        with tempfile.TemporaryDirectory() as d:
            reg = Registry(Path(d) / "lab.db")
            data = PR.Data(h, "1h", ["EURUSD", "GBPUSD"], fx=FX({}))
            cat = tuple(x for x in IB.BATCH if x.tf == "1h")[:3]
            out = D.run_cycle(reg, h, catalog=cat, budget=D.Budget(max_studies=3, nice=False),
                              data_cache={"1h": data})
            self.assertEqual(len(out["tested"]), 3)
            for r in out["results"]:
                self.assertEqual(len(reg.grid(r["study_id"])), len(FAM.combos(FAM.FAMILIES[r["family"]][0])))
            again, _ = D.select(reg, cat)
            self.assertEqual(again, [])

    def test_random_control_ext(self):
        u = uni()
        data = PR.Data.__new__(PR.Data)
        data.tf, data.bars, data.specs, data.fx = "1h", {"EURUSD": u["EURUSD"]}, {"EURUSD": SPEC}, FX({})
        p = {"n": 20, "stop_k": 1.5, "rr": 2.0}
        b = u["EURUSD"]
        tr = PR.run(data, "ic_h4stop_donchian", p, t0=int(b.t[300]), t1=int(b.t[-1]))
        self.assertTrue(tr)
        rc = PR.random_control(data, p, tr, t0=int(b.t[300]), t1=int(b.t[-1]), reps=5,
                               fam_name="ic_h4stop_donchian")
        self.assertEqual(rc["reps"], 5)
        # путь после допуска к OOS: профили капитала, режимы, разбивки — на сделках пакета
        from brokers.mt5.research import portfolio as P
        m = P.run(PR._trade_dicts(tr), {"EURUSD": SPEC}, P.PROFILES["owner_caps"])
        self.assertEqual(m["offered"], len(tr))
        self.assertTrue(PR.regimes(data, tr))
        self.assertTrue(PR.by_symbol(tr) and PR.by_year(tr))
        stress = PR.run(data, "ic_h4stop_donchian", p, t0=int(b.t[300]), t1=int(b.t[-1]), scenario=PR.STRESS)
        self.assertLess(np.mean([t.r for t in stress]), np.mean([t.r for t in tr]))


if __name__ == "__main__":
    unittest.main()
