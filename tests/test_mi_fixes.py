"""Phase 07 §13: исправления Market Intelligence — память, PIT на границе результата, Source Policy для новостей и
on-chain, provenance исторических рядов, разделение синтетики и истории, BH-поправка, единая изоляция модулей."""
from __future__ import annotations

import dataclasses
import unittest

from market_intel import correlation, director, hypotheses as hy, volatility
from tests.test_market_intel import H4, T0, as_of_end, synth


def _mixed():
    hist = dataclasses.replace(synth(500, seed=4, symbol="HIST1", label="historical", source="binance"),
                               dataset_id="ds_h1")
    hist2 = dataclasses.replace(synth(500, seed=6, symbol="HIST2", label="historical", source="binance"),
                                dataset_id="ds_h2")
    return {"HIST1": hist, "HIST2": hist2,
            "SYN1": synth(500, seed=1, symbol="SYN1", shock_last=0.2), "SYN2": synth(500, seed=2, symbol="SYN2")}


class Resources(unittest.TestCase):
    def test_memory_limit_checked_before_each_module(self):
        ser = {"A": synth(400, symbol="A"), "B": synth(400, seed=2, symbol="B")}
        rep = director.run(ser, as_of_ms=as_of_end(ser["A"]), owner_user_id=1,
                           limits=director.Limits(max_memory_mb=0.0))
        self.assertTrue(all(v == {"status": "skipped_memory"} for v in rep["symbols"].values()))
        self.assertEqual(rep["resources"]["stopped_by"], "skipped_memory")
        self.assertFalse(rep["resources"]["within_limits"])
        self.assertTrue(rep["skipped"])

    def test_budget_applies_to_macro_and_news(self):
        class Store:
            def calendar(self, t):
                raise AssertionError("не должно вызываться после исчерпания бюджета")

        items = [{"title": "t", "url": "https://x.test/a", "source": "m", "published": "2026-12-07T09:00:00Z",
                  "fetched_ms": T0, "label": "synthetic"}]
        rep = director.run({}, as_of_ms=T0 + H4, owner_user_id=1, macro_store=Store(), macro_series=("X",),
                           news_items=items, limits=director.Limits(time_budget_s=0.0))
        self.assertEqual(rep["macro"], {"status": "skipped_budget"})
        self.assertEqual(rep["news"], {"status": "skipped_budget"})


class PointInTimeBoundary(unittest.TestCase):
    def test_result_with_future_timestamp_is_discarded(self):
        s = synth(400, symbol="A")
        t = as_of_end(s)
        orig = volatility.analyze
        try:
            director.volatility.analyze = lambda *a, **k: {"status": "ok", "last_bar_ms": t + H4}
            rep = director.run({"A": s}, as_of_ms=t, owner_user_id=1)
        finally:
            director.volatility.analyze = orig
        self.assertEqual(rep["symbols"]["A"]["volatility"]["status"], "pit_violation")
        self.assertEqual(rep["symbols"]["A"]["liquidity"]["status"], "ok")

    def test_helper_ignores_durations(self):
        self.assertEqual(director.pit_violations({"tf_ms": 10 ** 15, "x": {"open_time": 5}}, 10), [])
        self.assertEqual(director.pit_violations({"x": [{"open_time": 10}]}, 10), ["x[0].open_time"])


class SourcePolicy(unittest.TestCase):
    def test_historical_without_dataset_id_is_excluded(self):
        s = synth(400, symbol="BIN", label="historical", source="binance")
        rep = director.run({"BIN": s}, as_of_ms=as_of_end(s), owner_user_id=1)
        self.assertIn("provenance", rep["excluded"]["BIN"])

    def test_news_from_unapproved_source_rejected(self):
        it = {"title": "x", "url": "https://x.test/a", "source": "coindesk", "source_key": "coindesk_rss",
              "published": "2026-12-07T09:00:00Z", "fetched_ms": T0, "label": "news"}
        rep = director.run({}, as_of_ms=T0 + H4, owner_user_id=1, news_items=[it])
        self.assertEqual(rep["news"]["status"], "source_policy")
        self.assertTrue(any(e["type"] == "data.unavailable" and (e.get("error") or {}).get("code") == "SOURCE_POLICY"
                            for e in rep["events"]))

    def test_onchain_rights_and_candles_after_as_of(self):
        t = T0 + 10 * H4
        candles = [{"open_time": T0 + i * H4, "close": 1.0 + i} for i in range(12)]
        bad = director.run({}, as_of_ms=t, owner_user_id=1,
                           onchain={"source": "unknown_rpc", "tf_ms": H4, "candles": candles})
        self.assertEqual(bad["onchain"]["status"], "source_policy")
        ok = director.run({}, as_of_ms=t, owner_user_id=1,
                          onchain={"source": "x", "label": "synthetic", "tf_ms": H4, "candles": candles})
        self.assertEqual(ok["onchain"]["closed_candles"], 10)            # закрылись к as_of
        self.assertEqual(ok["onchain"]["dropped_after_as_of"], 2)
        self.assertEqual(ok["onchain"]["last_close"], 10.0)


class Provenance(unittest.TestCase):
    def test_historical_and_synthetic_never_mixed(self):
        ser = _mixed()
        rep = director.run(ser, as_of_ms=as_of_end(ser["HIST1"]), owner_user_id=1)
        self.assertEqual(rep["provenance_groups"], {"historical": ["HIST1", "HIST2"], "synthetic": ["SYN1", "SYN2"]})
        self.assertEqual(rep["correlation"]["provenance_label"], "historical")
        self.assertEqual(set(rep["correlation_by_label"]), {"historical", "synthetic"})
        for h in rep["hypotheses"]:
            self.assertEqual(len(h["data_labels"]), 1)
            syms = set(h["universe"])
            self.assertTrue(syms <= {"HIST1", "HIST2"} or syms <= {"SYN1", "SYN2"}, syms)
            self.assertEqual(h["confirmatory_allowed"], h["data_labels"] == ["historical"])

    def test_synthetic_hypothesis_cannot_be_confirmed(self):
        s = synth(600, shock_last=0.2)
        from market_intel import anomaly, regime
        obs = {"regime": {"AAAUSDT": regime.classify(s, as_of_end(s))},
               "anomalies": anomaly.scan(s, as_of_end(s))["items"]}
        h = hy.generate(obs, tf="4h", data_labels=("synthetic",))[0]
        book = hy.HypothesisBook()
        hid, _ = book.add(h, owner_user_id=1)
        with self.assertRaises(hy.HypothesisError):
            book.link_lab(hid, owner_user_id=1, registry=None, study_id="s", strategy="x", version="1",
                          code_hash="h", params={})


class Statistics(unittest.TestCase):
    def test_family_alpha_is_declared_in_advance(self):
        s = synth(600, shock_last=0.2)
        from market_intel import anomaly, regime
        obs = {"regime": {"AAAUSDT": regime.classify(s, as_of_end(s))},
               "anomalies": anomaly.scan(s, as_of_end(s))["items"]}
        hs = hy.generate(obs, tf="4h", data_labels=("historical",))
        self.assertTrue(hs)
        book = hy.HypothesisBook()
        alphas = {book.get(book.add(h, owner_user_id=1)[0], owner_user_id=1)["alpha"] for h in hs}
        self.assertEqual(alphas, {hy.ALPHA / hy.FAMILY_DECLARED})

    def test_bh_adjust(self):
        q = hy.bh_adjust([0.01, 0.04, 0.03, 0.2], m=4)
        self.assertEqual([round(x, 4) for x in q], [0.04, 0.0533, 0.0533, 0.2])
        self.assertGreater(hy.bh_adjust([0.01], m=50)[0], hy.bh_adjust([0.01], m=1)[0])   # объявленное семейство
        self.assertEqual(hy.bh_adjust([0.5, 0.9], m=1), hy.bh_adjust([0.5, 0.9], m=2))   # m ≥ числа p-значений


class Isolation(unittest.TestCase):
    def test_correlation_failure_is_isolated_like_other_modules(self):
        ser = {"A": synth(400, symbol="A"), "B": synth(400, seed=2, symbol="B")}
        orig = correlation.analyze
        try:
            director.correlation.analyze = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("secret detail"))
            rep = director.run(ser, as_of_ms=as_of_end(ser["A"]), owner_user_id=1)
        finally:
            director.correlation.analyze = orig
        self.assertEqual(rep["correlation"]["status"], "failed")
        self.assertEqual(rep["symbols"]["A"]["volatility"]["status"], "ok")
        self.assertNotIn("secret detail", str(rep["events"]))


if __name__ == "__main__":
    unittest.main()
