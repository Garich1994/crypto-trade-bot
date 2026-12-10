"""Пакет cvol: EWMA без заглядывания вперёд, доля риска без плеча, издержки, парный бутстреп, правило решения.
Без сети: только синтетические ряды."""
from __future__ import annotations

import json
import hashlib
import math
import tempfile
import unittest
from pathlib import Path

import numpy as np

from strategy_lab import cvol as C
from strategy_lab import cvol_def as D
from strategy_lab import portfolio as P

D0 = int(np.datetime64("2017-08-17", "D").astype(np.int64))


def synth(n=700, seed=3, vol_jump=True):
    rng = np.random.default_rng(seed)
    days = np.arange(D0, D0 + n)
    sig = np.where(np.arange(n) > n // 2, 0.06, 0.02) if vol_jump else np.full(n, 0.03)
    out = {}
    for k, s in enumerate(D.SYMBOLS):
        r = rng.normal(0.0005, sig * (1 + 0.3 * k))
        out[s] = (days, 100.0 * np.exp(np.cumsum(r)))
    return out


def panel_of(series, end="2019-06-30"):
    return C.build_panel(series, end=end)


class EwmaTest(unittest.TestCase):
    def test_recursion_and_init(self):
        p = panel_of(synth())
        lam = 0.94
        sig = C.ewma_sigma(p, lam)
        r = C.portfolio_logret(p)
        self.assertTrue(np.all(np.isnan(sig[:D.VOL_INIT_BARS])))
        v = np.mean(r[1:D.VOL_INIT_BARS + 1] ** 2)
        self.assertAlmostEqual(sig[D.VOL_INIT_BARS], math.sqrt(v * 365), places=12)
        for t in range(D.VOL_INIT_BARS + 1, D.VOL_INIT_BARS + 6):
            v = lam * v + (1 - lam) * r[t] ** 2
            self.assertAlmostEqual(sig[t], math.sqrt(v * 365), places=12)

    def test_causal_prefix(self):
        p = panel_of(synth())
        full = C.ewma_sigma(p, 0.94)
        for t in (40, 200, 450):
            part = C.ewma_sigma(p.slice(0, t + 1), 0.94)
            self.assertAlmostEqual(full[t], part[t], places=14)

    def test_vol_jump_lowers_exposure(self):
        p = panel_of(synth())
        sig = C.ewma_sigma(p, 0.94)
        early, late = C.vt_share(sig[200], 0.5), C.vt_share(sig[-1], 0.5)
        self.assertGreater(early, late)


class ShareAndTargetsTest(unittest.TestCase):
    def test_share_capped_no_leverage(self):
        self.assertEqual(C.vt_share(0.10, 0.5), 1.0)
        self.assertAlmostEqual(C.vt_share(1.0, 0.5), 0.5)
        self.assertEqual(C.vt_share(float("nan"), 0.5), 0.0)
        self.assertEqual(C.vt_share(0.0, 0.5), 0.0)

    def test_vt_weights_equal_halves_sum_le_1(self):
        p = panel_of(synth())
        fn = C.target_fn(C.variant(D.PRIMARY), p.assets)
        for t in range(D.VOL_INIT_BARS, p.T):
            w = fn(p, t)
            self.assertLessEqual(w.sum(), 1.0 + 1e-12)
            self.assertTrue(np.all(w >= 0))
            self.assertAlmostEqual(w[0], w[1])

    def test_no_lookahead_audit(self):
        p = panel_of(synth())
        start = C.eval_start(p)
        audit = C.lookahead_audit(p, start)
        self.assertEqual(set(audit), {v["name"] for v in D.VARIANTS if v["kind"] != "buy_hold"})
        self.assertTrue(all(a["ok"] for a in audit.values()), audit)


class SimulationTest(unittest.TestCase):
    def test_buy_hold_matches_price_minus_entry_cost(self):
        s = synth()
        p = panel_of(s)
        start = C.eval_start(p)
        res, _ = C.simulate_variant(p, C.variant("BH_BTC"), start)
        i = list(p.assets).index("BTCUSDT")
        px = p.close[:, i]
        growth = np.prod(1 + res.net[0])
        expected = (1 - D.COSTS["one_way"]) * px[-1] / px[start]
        self.assertAlmostEqual(growth, expected, places=10)
        self.assertAlmostEqual(res.turnover[0].sum(), 1.0)

    def test_costs_equal_turnover_times_rate(self):
        p = panel_of(synth())
        start = C.eval_start(p)
        for sc, rate in (("base", D.COSTS["one_way"]), ("stress", D.COSTS["stress_one_way"])):
            res, _ = C.simulate_variant(p, C.variant(D.PRIMARY), start, sc)
            self.assertAlmostEqual(res.cost[0].sum(), res.turnover[0].sum() * rate, places=12)
            self.assertLessEqual(res.gross_exp[0].max(), 1.0 + 1e-9)
            self.assertGreaterEqual(res.net_exp[0].min(), -1e-12)

    def test_eval_start_and_end(self):
        p = panel_of(synth())
        self.assertEqual(P._iso_day(p.days[C.eval_start(p)]), D.EVAL_START)
        self.assertEqual(P._iso_day(p.days[-1]), "2019-06-30")

    def test_month_end_and_monthly(self):
        keys = np.array([np.datetime64("2018-01", "M").astype(np.int64), np.datetime64("2020-02", "M").astype(np.int64)])
        self.assertEqual(C.month_end_iso(keys), ["2018-01-31", "2020-02-29"])
        p = panel_of(synth())
        res, _ = C.simulate_variant(p, C.variant("EW_M"), C.eval_start(p))
        dates, m = C.monthly_series(res)
        self.assertEqual(dates[0], "2018-01-31")
        self.assertAlmostEqual(np.prod(1 + m), np.prod(1 + res.net[0]), places=10)

    def test_window_stats(self):
        p = panel_of(synth())
        res, _ = C.simulate_variant(p, C.variant("EW_M"), C.eval_start(p))
        w = C.window_stats(res, "2018-03-01", "2018-04-01")
        self.assertEqual(w["days"], 31)
        self.assertLessEqual(w["max_dd"], 0.0)


class PairedBootstrapTest(unittest.TestCase):
    def test_identical_series_zero_difference(self):
        x = np.random.default_rng(1).normal(0.01, 0.05, 120)
        pb = C.paired_bootstrap(x, x.copy(), ann=12.0, n_boot=300)
        for k in ("d_sharpe", "d_mean", "d_vol", "d_max_dd"):
            self.assertEqual(pb[k]["point"], 0.0)
            self.assertEqual(pb[k]["ci"], [0.0, 0.0])

    def test_constant_shift_in_mean(self):
        rng = np.random.default_rng(2)
        b = rng.normal(0.0, 0.05, 120)
        a = b + 0.002
        pb = C.paired_bootstrap(a, b, ann=12.0, n_boot=300)
        self.assertAlmostEqual(pb["d_mean"]["ci"][0], 0.024, places=10)
        self.assertAlmostEqual(pb["d_mean"]["ci"][1], 0.024, places=10)
        self.assertAlmostEqual(pb["d_vol"]["point"], 0.0, places=12)

    def test_short_series_not_applicable(self):
        self.assertFalse(C.paired_bootstrap(np.zeros(5), np.zeros(5), ann=12.0)["applicable"])


def _summary(sh_v=1.0, sh_b=0.9, dd_v=-0.5, dd_b=-0.7, st_v=0.9, st_b=0.85, nb=1.0, crisis_v=-0.3, crisis_b=-0.5,
             ci=(-0.2, 0.4), dsr=0.2):
    base = {D.PRIMARY: {"sharpe": sh_v, "max_dd": dd_v}, D.BASELINE: {"sharpe": sh_b, "max_dd": dd_b}}
    for n in D.NEIGHBOURS:
        base[n] = {"sharpe": nb}
    stress = {D.PRIMARY: {"sharpe": st_v}, D.BASELINE: {"sharpe": st_b}}
    cr = {D.PRIMARY: {k: {"return": crisis_v} for k in D.CRISES}, D.BASELINE: {k: {"return": crisis_b} for k in D.CRISES}}
    return {"base": base, "stress": stress, "crises": cr, "paired_monthly": {"d_sharpe": {"ci": list(ci)}},
            "dsr": {"total": {"dsr": dsr}}}


class DecisionTest(unittest.TestCase):
    def test_benchmark_worthy(self):
        d = C.decide(_summary())
        self.assertEqual(d["code"], "benchmark-worthy")
        self.assertFalse(d["sharpe_improvement_supported"])

    def test_supported_needs_ci_and_dsr(self):
        self.assertTrue(C.decide(_summary(ci=(0.05, 0.5), dsr=0.97))["sharpe_improvement_supported"])
        self.assertFalse(C.decide(_summary(ci=(0.05, 0.5), dsr=0.5))["sharpe_improvement_supported"])

    def test_research_only(self):
        d = C.decide(_summary(crisis_v=-0.6))
        self.assertEqual(d["code"], "research-only")
        self.assertIn("C5_crises_ge_ew", d["failed"])

    def test_rejected(self):
        self.assertEqual(C.decide(_summary(sh_v=0.5, dd_v=-0.65))["code"], "rejected")
        self.assertEqual(C.decide(_summary(ci=(-0.6, -0.1)))["code"], "rejected")

    def test_neighbour_rule(self):
        d = C.decide(_summary(nb=0.1))
        self.assertFalse(d["criteria"]["C4_neighbours_ge_ew"])
        self.assertEqual(d["neighbours_ge_ew"], 0)


class DefinitionTest(unittest.TestCase):
    def test_budget_and_names(self):
        names = [v["name"] for v in D.VARIANTS]
        self.assertEqual(D.N_TRIALS, 8)
        self.assertEqual(len(set(names)), 8)
        self.assertIn(D.PRIMARY, names)
        self.assertIn(D.BASELINE, names)
        self.assertEqual(len(D.NEIGHBOURS), 4)
        self.assertTrue(set(D.NEIGHBOURS) <= set(names))
        self.assertEqual(sum(1 for v in D.VARIANTS if v.get("primary")), 1)
        self.assertEqual(D.definition_sha(), "2716ef5e6ea46155")

    def test_spot_only_no_leverage(self):
        for v in D.VARIANTS:
            if v["kind"] == "buy_hold":
                self.assertAlmostEqual(sum(v["weights"].values()), 1.0)
            self.assertNotIn("leverage", v)
        self.assertIn("linear", D.DATA["not_used"])

    def test_no_forbidden_words(self):
        root = Path(__file__).resolve().parent.parent
        files = ["strategy_lab/cvol.py", "strategy_lab/cvol_def.py", "scripts/research_crypto_vol.py",
                 "docs/RESEARCH_CRYPTO_STRUCTURE.md"]
        for f in files:
            text = (root / f).read_text(encoding="utf-8").lower()
            for w in ("покупай", "продавай", "входи", "сигнал"):
                self.assertNotIn(w, text, f"{f}: {w}")

    def test_no_network_imports(self):
        root = Path(__file__).resolve().parent.parent
        for f in ("strategy_lab/cvol.py", "scripts/research_crypto_vol.py"):
            text = (root / f).read_text(encoding="utf-8")
            for mod in ("urllib", "requests", "httpx", "socket", "aiohttp"):
                self.assertNotIn(f"import {mod}", text, f)


class LoaderTest(unittest.TestCase):
    def _write_cache(self, d: Path, url_host="https://data-api.binance.vision", bad_hash=False):
        man = []
        for s in D.SYMBOLS:
            kl = [[(D0 + i) * 86_400_000, "1", "1", "1", str(100 + i), "1", (D0 + i + 1) * 86_400_000 - 1, "1000"]
                  for i in range(60)]
            (d / "crypto").mkdir(exist_ok=True)
            b = json.dumps(kl).encode()
            (d / "crypto" / f"{s}-p0.json").write_bytes(b)
            man.append({"file": f"crypto/{s}-p0.json", "url": f"{url_host}/api/v3/klines?symbol={s}", "status": 200,
                        "symbol": s, "sha256": "0" * 64 if bad_hash else hashlib.sha256(b).hexdigest(),
                        "fetched_ms": (D0 + 100) * 86_400_000})
        (d / "manifest.json").write_text(json.dumps(man), encoding="utf-8")

    def test_load_verifies_and_parses(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            self._write_cache(d)
            series, info = C.load(d)
            self.assertEqual(set(series), set(D.SYMBOLS))
            self.assertEqual(info["symbols"]["BTCUSDT"]["bars"], 60)

    def test_load_rejects_bad_hash_and_other_host(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            self._write_cache(d, bad_hash=True)
            with self.assertRaises(ValueError):
                C.load(d)
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            self._write_cache(d, url_host="https://fapi.binance.com")
            with self.assertRaises(ValueError):
                C.load(d)


def _full_cache(d: Path, n: int = 3400, seed: int = 11) -> None:
    """Синтетический кэш формата pmom (klines Binance) 2017-08-17 … ~2026-12 для сквозной проверки скрипта."""
    rng = np.random.default_rng(seed)
    man = []
    (d / "crypto").mkdir(parents=True, exist_ok=True)
    for k, s in enumerate(D.SYMBOLS):
        px = 100.0 * np.exp(np.cumsum(rng.normal(0.0004, 0.03 + 0.01 * k, n)))
        kl = [[(D0 + i) * 86_400_000, "1", "1", "1", f"{px[i]:.6f}", "1", (D0 + i + 1) * 86_400_000 - 1, "5e7"]
              for i in range(n)]
        b = json.dumps(kl).encode()
        (d / "crypto" / f"{s}-p0.json").write_bytes(b)
        man.append({"file": f"crypto/{s}-p0.json", "url": f"https://data-api.binance.vision/api/v3/klines?symbol={s}",
                    "status": 200, "symbol": s, "sha256": hashlib.sha256(b).hexdigest(),
                    "fetched_ms": (D0 + n + 1) * 86_400_000})
    (d / "manifest.json").write_text(json.dumps(man), encoding="utf-8")


class PipelineTest(unittest.TestCase):
    def test_run_once_records_trials_and_writes_monthly(self):
        import contextlib
        import importlib.util
        import io
        from unittest import mock
        from strategy_lab.registry import Registry
        root = Path(__file__).resolve().parent.parent
        spec = importlib.util.spec_from_file_location("research_crypto_vol", root / "scripts" / "research_crypto_vol.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            _full_cache(td / "data")
            reg_path = td / "reg.db"
            Registry(reg_path).record_trials("seed", 10, "earlier trials")
            val = td / "validation-input" / "crypto"
            buf = io.StringIO()
            with mock.patch.object(mod, "REG_PATH", reg_path), mock.patch.object(mod, "OUT_ROOT", td), \
                    mock.patch.object(mod, "VAL_DIR", val), mock.patch.object(mod, "preflight", lambda: []), \
                    contextlib.redirect_stdout(buf):
                self.assertEqual(mod.run(td / "data"), 0)
                self.assertEqual(mod.run(td / "data"), 2)            # повтор запрещён
            reg = Registry(reg_path)
            self.assertEqual(reg.total_trials()["total_trials_lower_bound"], 10 + D.N_TRIALS)
            self.assertEqual(len(reg.usage(symbol="BTCUSDT")), D.N_TRIALS)
            files = sorted(p.name for p in val.glob("*.csv"))
            self.assertEqual(files, sorted(f"{v['name']}.csv" for v in D.VARIANTS))
            rows = (val / f"{D.PRIMARY}.csv").read_text(encoding="utf-8").splitlines()
            self.assertEqual(rows[0], "date,ret")
            self.assertEqual(rows[1].split(",")[0], "2018-01-31")
            self.assertEqual(rows[-1].split(",")[0], "2026-11-30")
            self.assertEqual(len(rows) - 1, 107)
            out = next(td.glob("cvol-*"))
            rep = json.loads((out / "report.json").read_text(encoding="utf-8"))
            self.assertIn(rep["decision"]["code"], ("benchmark-worthy", "research-only", "rejected"))
            self.assertEqual(rep["dsr"]["total"]["n_trials"], 10 + D.N_TRIALS)
            self.assertTrue((out / "tables.md").exists())
            self.assertTrue((out / "series" / f"{D.PRIMARY}__stress.csv").exists())


if __name__ == "__main__":
    unittest.main()
