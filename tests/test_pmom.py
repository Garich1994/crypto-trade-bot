"""Пакет «портфельный моментум» (strategy_lab/pmom.py): разбор свечей, сегменты, издержки и свопы панели,
правила A/B/BLS/D на синтетических данных (без заглядывания вперёд), отбор крипто на дату, случайные контроли,
отбор пар загрузки. Сеть и реальные данные не используются."""
import importlib.util
import unittest
from pathlib import Path

import numpy as np

from strategy_lab import pmom as PM
from strategy_lab import pmom_def as D
from strategy_lab import portfolio as P

D0 = int(np.datetime64("2015-01-01", "D").astype(np.int64))


def _walk(rng, n, vol, drift=0.0, p0=100.0):
    return p0 * np.cumprod(1 + rng.normal(drift, vol, n))


def _synthetic_parts(seed=0):
    rng = np.random.default_rng(seed)
    days = np.arange(D0, D0 + 5 * 365)
    wk = days[((days + 4) % 7 >= 1) & ((days + 4) % 7 <= 5)]          # пн–пт
    spec = {"point": 0.0001, "trade_contract_size": 100000.0, "currency_profit": "USD", "swap_mode": 1,
            "swap_long": -1.0, "swap_short": 0.5, "swap_rollover3days": 3, "spread": 10}
    parts = {}
    for s, g in (("EURUSD", "fx"), ("GBPUSD", "fx"), ("AUDUSD", "fx"), ("XAUUSD", "metals")):
        parts[s] = {"cls": "mt5", "group": g, "days": wk, "close": _walk(rng, len(wk), 0.006, p0=1.2),
                    "spread": rng.integers(0, 30, len(wk)).astype(float), "spec": dict(spec)}
    for s, g in (("SPY", "equity"), ("EFA", "equity"), ("TLT", "bonds"), ("IEF", "bonds")):
        parts[s] = {"cls": "etf", "group": g, "days": wk, "close": _walk(rng, len(wk), 0.01, 0.0003)}
    for i in range(14):
        st = 200 + 40 * i
        d = days[st:]
        qv = np.full(len(d), 5e7) * (1 + i)
        if i == 3:
            qv[:] = 1e6                                               # неликвидная — не допускается
        if i == 5:
            d = d[: 500]                                              # снята с торгов
            qv = qv[: 500]
        parts[f"C{i}USDT"] = {"cls": "crypto", "group": "crypto", "days": d, "close": _walk(rng, len(d), 0.04, 0.001),
                              "qv": qv}
    return parts


class ParseTest(unittest.TestCase):
    def test_parse_klines_closed_only(self):
        page = [[0, "1", "1", "1", "2.0", "0", 86_399_999, "100", 1, "0", "0", "0"],
                [86_400_000, "1", "1", "1", "3.0", "0", 172_799_999, "50", 1, "0", "0", "0"],
                [172_800_000, "1", "1", "1", "0", "0", 259_199_999, "5", 1, "0", "0", "0"]]
        d, c, qv = PM.parse_klines([page], fetched_ms=172_799_999)
        self.assertEqual(d.tolist(), [0])                         # вторая свеча не закрыта к моменту загрузки
        d, c, qv = PM.parse_klines([page], fetched_ms=10 ** 13)
        self.assertEqual(d.tolist(), [0, 1])                      # нулевое закрытие отброшено
        self.assertEqual(qv.tolist(), [100.0, 50.0])

    def test_segments_split_on_gap(self):
        days = np.array([0, 1, 2, 10, 11, 30])
        self.assertEqual(PM.segments(days, 7), [(0, 3), (3, 5), (5, 6)])
        self.assertEqual(PM.segments(np.array([0, 3, 10]), 7), [(0, 3)])

    def test_nights_calendar_triple_wednesday(self):
        d_mon = int(np.datetime64("2024-01-01", "D").astype(np.int64))
        n = PM._nights_calendar(d_mon, d_mon + 6, 3)
        self.assertEqual(n.tolist(), [1, 1, 3, 1, 1, 0, 0])
        self.assertEqual(n.sum(), 7)


class AssembleTest(unittest.TestCase):
    def setUp(self):
        self.pan = PM.assemble(_synthetic_parts())

    def test_costs(self):
        j = self.pan.assets.index("SPY")
        t = np.flatnonzero(self.pan.avail[:, j])[10]
        self.assertAlmostEqual(self.pan.cost["base"][t, j], 0.0006)
        self.assertAlmostEqual(self.pan.cost["stress"][t, j], 0.0012)
        c = self.pan.assets.index("C0USDT")
        tc = np.flatnonzero(self.pan.avail[:, c])[5]
        self.assertAlmostEqual(self.pan.cost["base"][tc, c], 0.003)
        e = self.pan.assets.index("EURUSD")
        te = np.flatnonzero(self.pan.avail[:, e])[50]
        self.assertGreater(self.pan.cost["stress"][te, e], self.pan.cost["base"][te, e])
        self.assertFalse(self.pan.cash_funded[e])
        self.assertTrue(self.pan.cash_funded[j])

    def test_swaps_by_server_nights(self):
        e = self.pan.assets.index("EURUSD")
        days = self.pan.days
        dow = (days + 4) % 7
        wed = int(np.flatnonzero(dow == 3)[20])
        px = self.pan.px[wed - 1, e]
        self.assertAlmostEqual(self.pan.fin_long["base"][wed, e], 3 * -1.0 * 0.0001 / px)
        self.assertAlmostEqual(self.pan.fin_short["base"][wed, e], 3 * 0.5 * 0.0001 / px)
        self.assertAlmostEqual(self.pan.fin_long["stress"][wed, e], 2 * 3 * -1.0 * 0.0001 / px)
        self.assertEqual(self.pan.fin_short["stress"][wed, e], 0.0)       # положительный своп в стрессе — 0
        sat = int(np.flatnonzero(dow == 6)[20])
        self.assertEqual(self.pan.fin_long["base"][sat, e], 0.0)

    def test_etf_short_borrow(self):
        j = self.pan.assets.index("TLT")
        t = 100
        dd = self.pan.days[t] - self.pan.days[t - 1]
        self.assertAlmostEqual(self.pan.fin_short["base"][t, j], -0.01 * dd / 365)


class RulesTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.pan = PM.assemble(_synthetic_parts(1))

    def _start(self):
        return int(np.searchsorted(self.pan.days, D0 + 800))

    def test_no_lookahead_all_families(self):
        for fam, params, freq in (("A", {"horizons": (30, 91, 182, 365)}, "W"), ("A", {"horizons": (365,)}, "M"),
                                  ("B", {"lookback_days": 182, "k": 3}, "M"), ("BLS", {"lookback_days": 182, "k": 2}, "M"),
                                  ("D", {"lookback_days": 28}, "W")):
            st = PM.Strategy(fam, params)
            chk = P.check_no_lookahead(self.pan, st.target, freq, self._start(), n_sample=8, seed=2)
            self.assertTrue(chk["ok"], (fam, chk))

    def test_a_rule_caps_and_crypto_long_flat(self):
        st = PM.Strategy("A", {"horizons": (30, 91, 182, 365)})
        cr = PM.is_crypto(self.pan)
        for t in P.decision_indices(self.pan.days, "M", self._start()):
            w = st.target(self.pan, int(t))
            self.assertLessEqual(np.abs(w).sum(), D.A_RULE["caps"]["gross"] + 1e-12)
            self.assertLessEqual(np.abs(w).max(), D.A_RULE["caps"]["asset_abs"] + 1e-12)
            self.assertTrue(np.all(w[cr] >= 0))
            self.assertLessEqual(int((w[cr] != 0).sum()), D.A_CRYPTO_TOP)

    def test_b_rule_top_k_positive_only(self):
        st = PM.Strategy("B", {"lookback_days": 182, "k": 3})
        for t in P.decision_indices(self.pan.days, "M", self._start())[:20]:
            w = st.target(self.pan, int(t))
            el, sc = st._scores_b(self.pan, int(t), 182)
            held = np.flatnonzero(w)
            self.assertTrue(np.allclose(w[held], 1 / 3))
            self.assertTrue(np.all(sc[held] > 0))
            if len(held):
                rest = np.setdiff1d(el, held)
                if len(held) == 3 and len(rest):
                    self.assertGreaterEqual(sc[held].min(), sc[rest].max())

    def test_bls_dollar_neutral(self):
        st = PM.Strategy("BLS", {"lookback_days": 182, "k": 2})
        t = int(P.decision_indices(self.pan.days, "M", self._start())[5])
        w = st.target(self.pan, t)
        self.assertAlmostEqual(w.sum(), 0.0)
        self.assertEqual(int((w > 0).sum()), 2)
        self.assertEqual(int((w < 0).sum()), 2)

    def test_d_universe_excludes_illiquid_and_delisted(self):
        cols = np.flatnonzero(PM.is_crypto(self.pan))
        ill = self.pan.assets.index("C3USDT")
        gone = self.pan.assets.index("C5USDT")
        last = int(np.flatnonzero(self.pan.avail[:, gone])[-1])
        for t in range(self._start(), self.pan.T, 30):
            u = PM.crypto_universe(self.pan, t, cols, 28, D.D_UNIVERSE_TOP)
            self.assertNotIn(ill, u)
            if t > last + 2:
                self.assertNotIn(gone, u)

    def test_simulation_runs_and_random_controls_match(self):
        v = PM.Variant("D", {"lookback_days": 28, "rebalance": "W"}, "W")
        w = {"start": self._start()}
        r = PM.run_variant(self.pan, v, w, reps=5, seed=1)
        self.assertTrue(np.isfinite(r["base"].net).all())
        self.assertEqual(r["random"].net.shape[0], 5)
        held = [len(r["strat"].infos[t]["held"]) for t, _ in r["dec"]]
        rt = PM.random_targets(r["strat"], r["dec"], self.pan.N, 5, 3)
        self.assertEqual([int((x[0] > 0).sum()) for _, x in rt], held)
        va = PM.Variant("A", {"horizons": (365,), "rebalance": "M"}, "M")
        ra = PM.run_variant(self.pan, va, w, reps=4, seed=2)
        self.assertTrue(np.isfinite(ra["random"].net).all())
        np.testing.assert_allclose(ra["base"].net[0], ra["base"].gross[0] + ra["base"].fin[0] - ra["base"].cost[0])

    def test_controls(self):
        w = {"start": self._start()}
        c = PM.control_runs(self.pan, "A", w, freqs=("M",))
        self.assertIn("ew", c)
        self.assertTrue(np.all(c["ew"].net_exp >= -1e-12))
        self.assertTrue(np.all(c["always_long_M"].net_exp >= -1e-12))


class DownloadSelectionTest(unittest.TestCase):
    def test_select_symbols(self):
        spec = importlib.util.spec_from_file_location(
            "research_portfolio", Path(__file__).resolve().parent.parent / "scripts" / "research_portfolio.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        g = lambda n: [["SPOT", "MARGIN"] + [f"TRD_GRP_{i:03d}" for i in range(n)]]  # noqa: E731
        ex = {"symbols": [
            {"symbol": "BTCUSDT", "baseAsset": "BTC", "quoteAsset": "USDT", "status": "TRADING", "permissionSets": g(222)},
            {"symbol": "USDCUSDT", "baseAsset": "USDC", "quoteAsset": "USDT", "status": "TRADING", "permissionSets": g(222)},
            {"symbol": "AAPLBUSDT", "baseAsset": "AAPLB", "quoteAsset": "USDT", "status": "TRADING",
             "permissionSets": g(205)},
            {"symbol": "BCCUSDT", "baseAsset": "BCC", "quoteAsset": "USDT", "status": "BREAK", "permissionSets": [[]]},
            {"symbol": "ETHBTC", "baseAsset": "ETH", "quoteAsset": "BTC", "status": "TRADING", "permissionSets": g(222)},
            {"symbol": "BULLUSDT", "baseAsset": "BULL", "quoteAsset": "USDT", "status": "BREAK"}]}
        keep, excl = mod.select_symbols(ex)
        self.assertEqual(keep, ["BCCUSDT", "BTCUSDT"])
        self.assertIn("USDCUSDT", excl)
        self.assertIn("AAPLBUSDT", excl)
        self.assertIn("BULLUSDT", excl)


if __name__ == "__main__":
    unittest.main()


class PipelineTest(unittest.TestCase):
    """Стадии --dev и --final на синтетических панелях и временном реестре: запись, отказ повтора, файлы."""

    def test_dev_final_pipeline(self):
        import json
        import tempfile
        from unittest import mock

        from strategy_lab.registry import Registry
        spec = importlib.util.spec_from_file_location(
            "research_portfolio_pipe", Path(__file__).resolve().parent.parent / "scripts" / "research_portfolio.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        rng = np.random.default_rng(7)
        d0 = int(np.datetime64("2002-01-01", "D").astype(np.int64))
        days = np.arange(d0, int(np.datetime64("2021-01-01", "D").astype(np.int64)))
        wk = days[((days + 4) % 7 >= 1) & ((days + 4) % 7 <= 5)]
        spec_fx = {"point": 0.0001, "trade_contract_size": 100000.0, "currency_profit": "USD", "swap_mode": 1,
                   "swap_long": -1.0, "swap_short": 0.5, "swap_rollover3days": 3, "spread": 10}
        mt5 = {s: {"cls": "mt5", "group": g, "days": wk, "close": _walk(rng, len(wk), 0.006, p0=1.2),
                   "spread": np.full(len(wk), 12.0), "spec": dict(spec_fx)}
               for s, g in (("EURUSD", "fx"), ("GBPUSD", "fx"), ("XAUUSD", "metals"))}
        etf = {s: {"cls": "etf", "group": g, "days": wk, "close": _walk(rng, len(wk), 0.01, 0.0003)}
               for s, g in (("SPY", "equity"), ("EFA", "equity"), ("TLT", "bonds"), ("IEF", "bonds"), ("GLD", "etf"),
                            ("QQQ", "etf"), ("IWM", "etf"), ("EEM", "etf"), ("XLE", "etf"), ("XLF", "etf"),
                            ("XLK", "etf"))}
        cd = days[days >= int(np.datetime64("2016-01-01", "D").astype(np.int64))]
        cry = {f"C{i}USDT": {"cls": "crypto", "group": "crypto", "days": cd, "close": _walk(rng, len(cd), 0.04),
                             "qv": np.full(len(cd), 2e7 * (i + 1))} for i in range(12)}
        pa = PM.assemble(mt5 | {k: v for k, v in etf.items() if v["group"] != "etf"} | cry)
        pb = PM.assemble({k: {**v, "group": "etf"} for k, v in etf.items()})
        pd_ = PM.assemble(cry)
        built = {"panels": {"A": pa, "B": pb, "BLS": pb, "D": pd_}, "meta": {"crypto": {}, "mt5": {}, "etf": {}},
                 "crypto_names": {}}
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            reg_path = root / "reg.db"
            with mock.patch.object(mod, "REG_PATH", reg_path), mock.patch.object(mod, "REPS", 6), \
                    mock.patch.object(mod, "preflight_common", lambda: []), \
                    mock.patch.object(PM, "build_panels", lambda *a, **k: built):
                self.assertEqual(mod.run_dev(root), 0)
                reg = Registry(reg_path)
                self.assertEqual(reg.total_trials()["is_grid_trials"], D.N_TRIALS)
                dev = json.loads((root / "dev-report.json").read_text(encoding="utf-8"))
                self.assertEqual(set(dev["families"]), {"A", "B", "BLS", "D"})
                self.assertEqual(mod.run_dev(root), 2)                       # повтор запрещён
                self.assertEqual(mod.run_final(root), 0)
                fin = json.loads((root / "final-report.json").read_text(encoding="utf-8"))
                for s in fin["families"].values():
                    self.assertIn(s["verdict"], ("candidate", "rejected", "inconclusive", "research_positive"))
                    self.assertIn("dsr", s)
                self.assertEqual(mod.run_final(root), 2)                     # последние 30 % — один раз
                self.assertEqual(reg.global_family_size(), 4)
                self.assertTrue(all((reg.study(sid) or {}).get("report") for sid in dev["studies"].values()))
                files = sorted(p.name for p in (root / "series").iterdir())
                self.assertEqual(sum(1 for f in files if f.startswith(("A_", "B_", "BLS_", "D_"))
                                     and not f.endswith("__stress.csv")), D.N_TRIALS)
                self.assertIn("summary.json", files)
                self.assertIn("control_A_cash.csv", files)


class DecideTest(unittest.TestCase):
    def _sel(self, **kw):
        base = {"family": "B", "dev": {"sharpe": 0.8, "bootstrap": {"sharpe_ci": [0.1, 1.4]}},
                "random_dev": {"sharpe_p95": 0.5}, "ew_dev": {"sharpe": 0.6}, "stress_full": {"sharpe": 0.4},
                "holdout": {"sharpe": 0.3, "ann_return": 0.02}}
        base.update(kw)
        return base

    def test_verdicts(self):
        self.assertEqual(PM.decide(self._sel())["verdict"], "candidate")
        self.assertEqual(PM.decide(self._sel(family="BLS"))["verdict"], "research_positive")
        self.assertEqual(PM.decide(self._sel(holdout={"sharpe": -0.1, "ann_return": -0.01}))["verdict"], "rejected")
        self.assertEqual(PM.decide(self._sel(ew_dev={"sharpe": 0.9}))["verdict"], "inconclusive")
        self.assertEqual(PM.decide(self._sel(family="A", ew_dev={"sharpe": 0.9}))["verdict"], "candidate")

    def test_zero_is_not_replaced_by_default(self):
        d = PM.decide(self._sel(random_dev={"sharpe_p95": 0.0}))
        self.assertTrue(d["c2_beats_random_p95"])
        d = PM.decide(self._sel(ew_dev={"sharpe": 0.0}))
        self.assertTrue(d["c3_beats_ew"])
        self.assertEqual(PM.decide(self._sel(dev={"sharpe": 0.0, "bootstrap": {}}))["verdict"], "rejected")


class DownloadResumeTest(unittest.TestCase):
    """Продолжение прерванной загрузки: те же пары из selection.json, уже загруженные пропускаются,
    тикер не ASCII кодируется в URL (раньше загрузка падала с UnicodeEncodeError)."""

    def test_resume_skips_done_and_encodes_symbol(self):
        import json
        import tempfile
        from unittest import mock
        spec = importlib.util.spec_from_file_location(
            "research_portfolio_dl", Path(__file__).resolve().parent.parent / "scripts" / "research_portfolio.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        calls = []

        def fake_get(url):
            calls.append(url)
            url.encode("ascii")                                  # как http.client: URL только ASCII
            return 200, json.dumps([[0, "1", "1", "1", "2", "0", 86_399_999, "10", 1, "0", "0", "0"]]).encode()

        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            (out / "selection.json").write_text(json.dumps({"keep": ["AUSDT", "币安人生USDT"]}, ensure_ascii=False),
                                                encoding="utf-8")
            (out / "manifest.json").write_text(json.dumps([{"file": "crypto/AUSDT-p0.json", "symbol": "AUSDT",
                                                            "status": 200}]), encoding="utf-8")
            with mock.patch.object(mod, "_get", fake_get), mock.patch.object(mod, "PAUSE_S", 0):
                self.assertEqual(mod.download_crypto(out, resume=True), 0)
            self.assertEqual(len(calls), 1)
            self.assertIn("symbol=%E5%B8%81", calls[0])
            man = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual([m["symbol"] for m in man], ["AUSDT", "币安人生USDT"])
            self.assertTrue((out / man[1]["file"]).exists())
            self.assertEqual(mod.download_crypto(out), 2)       # без resume непустой каталог не принимается
