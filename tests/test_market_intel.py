"""Phase 06: Market Intelligence Engine. Все данные — размеченные синтетические ряды (label="synthetic")."""
from __future__ import annotations

import dataclasses
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path

import numpy as np

from backtest_engine.data import Series
from market_intel import (anomaly, correlation, director, exchanges as ex, hypotheses as hy, liquidity, macro,
                          news, onchain, pit, regime, roles, volatility)

ROOT = Path(__file__).resolve().parent.parent
H4 = 14_400_000
T0 = 1_700_000_000_000 - (1_700_000_000_000 % H4)


def synth(n=600, *, drift=0.0, vol=0.01, seed=1, symbol="AAAUSDT", tf="4h", label="synthetic", source="",
          shock_last=None, zero_vol_tail=0, start=T0, vol_tail=None):
    rng = np.random.default_rng(seed)
    r = rng.normal(drift, vol, n)
    if vol_tail:
        r[-vol_tail[0]:] = rng.normal(drift, vol_tail[1], vol_tail[0])
    if shock_last is not None:
        r[-1] = shock_last
    close = 100 * np.exp(np.cumsum(r))
    open_ = np.r_[100.0, close[:-1]]
    high = np.maximum(open_, close) * 1.002
    low = np.minimum(open_, close) * 0.998
    v = rng.uniform(900, 1100, n)
    if zero_vol_tail:
        v[-zero_vol_tail:] = 0.0
    t = start + np.arange(n, dtype=np.int64) * H4
    return Series(symbol, tf, t, open_, high, low, close, v, v * close, label=label, source=source)


def as_of_end(s):                      # момент сразу после закрытия последней свечи
    return int(s.open_time[-1]) + s.step


class PointInTime(unittest.TestCase):
    def test_open_candle_not_used(self):
        s = synth(300)
        last_open = int(s.open_time[-1])
        self.assertEqual(pit.closed_count(s, last_open + H4 - 1), 299)       # последняя ещё не закрыта
        self.assertEqual(pit.closed_count(s, last_open + H4), 300)

    def test_future_bars_do_not_change_results(self):
        s = synth(700, seed=3)
        cut = 600
        t = int(s.open_time[cut - 1]) + H4
        trunc = Series(s.symbol, s.tf, s.open_time[:cut], s.open[:cut], s.high[:cut], s.low[:cut], s.close[:cut],
                       s.volume[:cut], s.quote_volume[:cut], label="synthetic")
        for fn in (volatility.analyze, liquidity.analyze, regime.classify, anomaly.scan):
            a, b = fn(s, t), fn(trunc, t)
            a.pop("provenance", None), b.pop("provenance", None)
            self.assertEqual(a, b, fn.__module__)

    def test_stale_data_is_undetermined(self):
        s = synth(400)
        r = regime.classify(s, as_of_end(s) + 10 * H4)
        self.assertEqual(r["data_status"], "stale")
        self.assertEqual(r["regime"], "Undetermined")

    def test_incomplete_data(self):
        s = synth(50)
        self.assertEqual(volatility.analyze(s, as_of_end(s))["status"], "insufficient_data")
        self.assertEqual(regime.classify(s, as_of_end(s))["regime"], "Undetermined")
        self.assertEqual(anomaly.scan(s, as_of_end(s))["status"], "insufficient_data")
        self.assertEqual(volatility.analyze(s, int(s.open_time[0]))["data_status"], "no_data")


class Regimes(unittest.TestCase):
    def test_bullish_bearish_sideways(self):
        up, down = synth(600, drift=0.004, vol=0.006, seed=5), synth(600, drift=-0.004, vol=0.006, seed=5)
        flat = synth(600, drift=0.0, vol=0.004, seed=11)
        self.assertEqual(regime.classify(up, as_of_end(up))["trend"], "Bullish")
        self.assertEqual(regime.classify(down, as_of_end(down))["trend"], "Bearish")
        self.assertEqual(regime.classify(flat, as_of_end(flat))["trend"], "Sideways")
        self.assertIn(regime.classify(up, as_of_end(up))["regime"], regime.REGIMES)

    def test_high_volatility_and_stress(self):
        hv = synth(600, vol=0.005, vol_tail=(30, 0.03), seed=7)
        r = regime.classify(hv, as_of_end(hv))
        self.assertIn(r["regime"], ("High Volatility", "Market Stress"))
        crash = synth(600, vol=0.005, vol_tail=(30, 0.03), drift=0.0, seed=7)
        c = crash.close.copy()
        c[-10:] = c[-11] * np.linspace(0.95, 0.75, 10)
        o = np.r_[c[0], c[:-1]]
        crash = Series("AAAUSDT", "4h", crash.open_time, o, np.maximum(o, c) * 1.001, np.minimum(o, c) * 0.999, c,
                       crash.volume, crash.quote_volume, label="synthetic")
        self.assertEqual(regime.classify(crash, as_of_end(crash))["regime"], "Market Stress")

    def test_low_liquidity(self):
        s = synth(600, zero_vol_tail=3, seed=9)
        r = regime.classify(s, as_of_end(s))
        self.assertTrue(r["regime"] == "Low Liquidity" or "Low Liquidity" in r["flags"])
        self.assertTrue(liquidity.analyze(s, as_of_end(s))["thin_market"])

    def test_order_book_not_simulated(self):
        s = synth(300)
        lq = liquidity.analyze(s, as_of_end(s))
        self.assertEqual(lq["order_book"]["status"], "not_available")
        ok = liquidity.analyze(s, as_of_end(s), book={"bids": [[99, 2], [98.5, 3]], "asks": [[101, 1]], "ts_ms": 1})
        self.assertAlmostEqual(ok["order_book"]["spread_bps"], 200.0)


class Anomalies(unittest.TestCase):
    def test_price_shock_flagged_not_removed(self):
        s = synth(400, shock_last=0.25, seed=2)
        before = s.close.copy()
        res = anomaly.scan(s, as_of_end(s))
        kinds = {a["kind"]: a for a in res["items"]}
        self.assertIn("price", kinds)
        self.assertIn(kinds["price"]["confidence"], ("medium", "high"))
        self.assertFalse(kinds["price"]["is_trading_signal"])
        np.testing.assert_array_equal(before, s.close)                       # данные не изменены

    def test_no_anomaly_in_quiet_series(self):
        s = synth(400, seed=4)
        self.assertEqual([a for a in anomaly.scan(s, as_of_end(s))["items"] if a["kind"] == "price"], [])

    def test_gap_lowers_confidence(self):
        s = synth(400, shock_last=0.25, seed=2)
        keep = np.ones(len(s), bool)
        keep[-50] = False
        g = s.drop(keep)
        res = anomaly.scan(g, as_of_end(g))
        self.assertTrue(any(a["kind"] == "data_quality" for a in res["items"]))
        self.assertTrue(all(a["confidence"] == "low" for a in res["items"]))

    def test_source_divergence_and_quote_mismatch(self):
        a = synth(300, seed=6, source="x")
        b = Series(a.symbol, a.tf, a.open_time, a.open, a.high * 1.02, a.low, a.close * 1.01, a.volume, a.quote_volume,
                   label="synthetic", source="y")
        self.assertEqual(anomaly.divergence(a, b, as_of_end(a), quote_a="USD", quote_b="USDT")["status"],
                         "not_comparable")
        d = anomaly.divergence(a, b, as_of_end(a), quote_a="USDT", quote_b="USDT")
        self.assertEqual(d["items"][0]["kind"], "source_divergence")


class Correlations(unittest.TestCase):
    def test_market_factor_and_clusters(self):
        rng = np.random.default_rng(1)
        f = rng.normal(0, 0.01, 400)
        ser = {}
        for i, sym in enumerate(("BTCUSDT", "ETHUSDT", "XBT/USD", "ZZZUSDT")):
            idio = rng.normal(0, 0.003 if i < 3 else 0.02, 400)
            r = (f if i < 3 else 0) + idio
            c = 100 * np.exp(np.cumsum(r))
            o = np.r_[100.0, c[:-1]]
            t = T0 + np.arange(400, dtype=np.int64) * H4
            ser[sym] = Series(sym, "4h", t, o, np.maximum(o, c), np.minimum(o, c), c, np.ones(400), np.ones(400) * c,
                              label="synthetic")
        res = correlation.analyze(ser, int(ser["BTCUSDT"].open_time[-1]) + H4)
        self.assertEqual(res["status"], "ok")
        self.assertGreater(res["market_factor_share"], 0.5)
        self.assertIn(["BTCUSDT", "ETHUSDT", "XBT/USD"], res["clusters"])
        self.assertIn(["BTCUSDT", "XBT/USD"], res["same_economic_asset"])      # один экономический актив

    def test_insufficient(self):
        s = synth(50)
        self.assertEqual(correlation.analyze({"A": s}, as_of_end(s))["status"], "insufficient_data")


class Exchanges(unittest.TestCase):
    def test_server_region_never_changes_decision(self):
        for vid in ex.VENUES:
            for f in ("collect", "research", "display"):
                a = ex.access(vid, f, operator_jurisdiction="US", user_jurisdiction="DE", server_region="DE")
                b = ex.access(vid, f, operator_jurisdiction="US", user_jurisdiction="DE", server_region="US")
                self.assertEqual(a, b, (vid, f))

    def test_language_is_not_jurisdiction(self):
        self.assertIsNone(ex.user_jurisdiction({"lang": "ru", "locale": "ru-RU"}))
        self.assertEqual(ex.user_jurisdiction({"lang": "ru", "jurisdiction": "de"}), "DE")
        d = ex.access("binance_vision", "display", operator_jurisdiction="US",
                      user_jurisdiction=ex.user_jurisdiction({"lang": "ru"}))
        self.assertFalse(d)
        self.assertTrue(any("язык" in r for r in d.reasons))

    def test_trading_disabled_everywhere(self):
        for vid in ex.VENUES:
            for f in ex.TRADING_FUNCTIONS:
                self.assertFalse(ex.access(vid, f, operator_jurisdiction="US"))
        for row in ex.capability_matrix():
            for c in ex.CAPABILITIES:
                self.assertFalse(row[c]["trading"])

    def test_current_permissions(self):
        self.assertTrue(ex.access("binance_vision", "research", operator_jurisdiction="US"))
        self.assertFalse(ex.access("binance_vision", "display", operator_jurisdiction="US", user_jurisdiction="DE"))
        self.assertFalse(ex.access("binance_global", "collect", operator_jurisdiction="US"))
        self.assertFalse(ex.access("okx_global", "research", operator_jurisdiction="US"))
        self.assertFalse(ex.access("okx_us", "research", operator_jurisdiction="US"))     # права не подтверждены
        self.assertFalse(ex.access("bybit_eu", "diagnostic", operator_jurisdiction="US"))
        self.assertFalse(ex.access("binance_vision", "research", operator_jurisdiction="US", market="perpetuals"))
        for vid in ("bitget", "kucoin", "gateio", "mexc", "hyperliquid", "uniswap"):
            self.assertFalse(ex.access(vid, "research", operator_jurisdiction="US"))
        used = {r["venue_id"] for r in ex.capability_matrix() if r["spot"]["used_by_cryptopilot"]}
        self.assertEqual(used, {"binance_vision"})

    def test_dimensions_separate(self):
        okx = [v for v in ex.VENUES.values() if v.exchange == "okx"]
        self.assertEqual(len({v.operator_entity for v in okx}), 3)
        for v in ex.VENUES.values():
            self.assertTrue(v.terms or v.stage == "future", v.venue_id)


class Macro(unittest.TestCase):
    def test_vintages_no_lookahead(self):
        st = macro.VintageStore()
        st.add(macro.Obs("CPI", "2026-10", 3.0, 1000, "bls", label="synthetic"))
        st.add(macro.Obs("CPI", "2026-10", 3.2, 5000, "bls", label="synthetic"))          # пересмотр
        self.assertIsNone(st.value_as_of("CPI", "2026-10", 999))
        self.assertEqual(st.value_as_of("CPI", "2026-10", 4999)["value"], 3.0)
        self.assertEqual(st.value_as_of("CPI", "2026-10", 5000)["value"], 3.2)
        self.assertEqual(len(st.vintages("CPI", "2026-10")), 2)
        self.assertEqual(macro.surprise(st, "CPI", "2026-10", 2.9, 6000)["first_release"], 3.0)
        with self.assertRaises(sqlite3.DatabaseError):
            st._con.execute("UPDATE macro_obs SET value=0")
        with self.assertRaises(macro.MacroError):
            st.add(macro.Obs("CPI", "2026-10", 9.9, 5000, "bls", label="synthetic"))

    def test_source_terms_enforced(self):
        st = macro.VintageStore()
        with self.assertRaises(macro.MacroError):
            st.add(macro.Obs("UNRATE", "2026-10", 4.1, 1, "fred"))          # хранение FRED без согласия запрещено
        self.assertTrue(macro.allowed("bls", "store"))
        self.assertFalse(macro.allowed("ecb", "collect"))

    def test_alfred_parse_end_of_day_and_calendar(self):
        obs = macro.parse_alfred("UNRATE", {"observations": [
            {"date": "2026-09-01", "realtime_start": "2026-10-03", "realtime_end": "2026-11-06", "value": "4.1"},
            {"date": "2026-09-01", "realtime_start": "2026-11-07", "realtime_end": "9999-12-31", "value": "4.2"}]},
            label="synthetic")
        self.assertEqual(obs[0].period, "2026-09")
        self.assertEqual(obs[0].published_ms % 86_400_000, 86_400_000 - 1)
        st = macro.VintageStore()
        st.schedule("cpi-oct", "CPI", "2026-10", 10_000, "bls")
        cal = st.calendar(10_500)
        self.assertEqual(len(cal["pending_or_delayed"]), 1)                 # по плану вышло, факта нет
        st.mark_published("cpi-oct", "CPI", "2026-10", 10_200)
        self.assertEqual(len(st.calendar(10_500)["published"]), 1)


class News(unittest.TestCase):
    ITEMS = [
        {"title": "SEC approves spot Bitcoin ETF options", "url": "https://x.test/a?utm_source=rss", "source": "m",
         "published": "Mon, 07 Dec 2026 10:00:00 +0000", "fetched_ms": 1_796_640_000_000, "label": "synthetic"},
        {"title": "SEC approves spot Bitcoin ETF options", "url": "https://x.test/a", "source": "m",
         "published": "Mon, 07 Dec 2026 10:00:00 +0000", "fetched_ms": 1_796_640_000_001, "label": "synthetic"},
        {"title": "Ethereum could rally if upgrade ships, analysts say", "url": "https://x.test/b", "source": "m",
         "published": "2026-12-07T09:00:00Z", "fetched_ms": 1_796_640_000_000, "label": "synthetic"},
        {"title": "Exchange hack: $40M drained from hot wallet", "url": "https://x.test/c", "source": "s",
         "published": "2026-12-07T09:30:00Z", "fetched_ms": 1_796_640_000_000, "label": "synthetic"},
        {"title": "Late item", "url": "https://x.test/d", "source": "m", "published": "2026-12-07T09:30:00Z",
         "fetched_ms": 1_796_650_000_000, "label": "synthetic"},
        {"title": "No label", "url": "https://x.test/e", "source": "m", "published": "2026-12-07T09:30:00Z",
         "fetched_ms": 1_796_640_000_000},
        {"title": "Chainlink LINK listing announced; link in bio", "url": "https://x.test/f", "source": "m",
         "published": "2026-12-07T09:30:00Z", "fetched_ms": 1_796_640_000_000, "label": "synthetic"},
    ]

    def test_pipeline(self):
        r = news.process(self.ITEMS, as_of_ms=1_796_645_000_000, source_tiers={"m": "media", "s": "social"})
        by = {i["title"]: i for i in r["items"]}
        self.assertEqual(len(r["duplicates"]), 1)                    # utm-хвост — тот же материал
        self.assertNotIn("Late item", by)                            # получен после as_of
        self.assertEqual(r["rejected"][0]["reason"], "нет метки данных")
        etf = by["SEC approves spot Bitcoin ETF options"]
        self.assertEqual((etf["category"], etf["fact_kind"], etf["assets"]), ("regulation", "fact", ["BTC"]))
        spec = by["Ethereum could rally if upgrade ships, analysts say"]
        self.assertEqual(spec["fact_kind"], "speculation")
        self.assertEqual(spec["assets"], ["ETH"])
        self.assertEqual(by["Exchange hack: $40M drained from hot wallet"]["category"], "security")
        self.assertLess(by["Exchange hack: $40M drained from hot wallet"]["credibility"], etf["credibility"])
        self.assertEqual(by["Chainlink LINK listing announced; link in bio"]["assets"], ["LINK"])
        self.assertTrue(all(not i["is_trading_signal"] for i in r["items"]))

    def test_rss_sources_not_enabled(self):
        self.assertTrue(all(s["status"] != "approved" for s in news.SOURCES.values()))
        self.assertEqual(news.categorize("Bank of Japan holds"), "other")          # «ban» ≠ «bank»


class Onchain(unittest.TestCase):
    P = onchain.USDC_WETH_005

    def _sqrt(self, price):
        raw = 10 ** (self.P.dec1 - self.P.dec0) / price
        return int(np.sqrt(raw) * onchain.Q96)

    def _log(self, block, li, a0, a1, price):
        def w(x):
            return format(x % 2 ** 256, "064x")
        data = "0x" + w(a0) + w(a1) + w(self._sqrt(price)) + w(10 ** 18) + w(-200000)
        return {"address": self.P.address, "topics": [onchain.SWAP_TOPIC], "data": data,
                "blockNumber": hex(block), "logIndex": hex(li), "transactionHash": f"0x{block:x}{li}"}

    def test_decode_and_candles(self):
        s = onchain.decode_swap(self._log(10, 0, 2_000 * 10 ** 6, -10 ** 18, 2000.0), self.P)
        self.assertAlmostEqual(s["price"], 2000.0, delta=1e-3)
        self.assertEqual(s["tick"], -200000)
        self.assertEqual(s["quote"], "USDC")
        logs = [self._log(b, 0, 1000 * 10 ** 6, -5 * 10 ** 17, p) for b, p in ((10, 2000), (11, 2010), (12, 1990),
                                                                               (13, 2005))]
        swaps = [onchain.decode_swap(x, self.P) for x in logs]
        ts = {10: 0, 11: 1000, 12: 2000, 13: 61_000}
        c = onchain.dex_candles(swaps, ts, tf_ms=60_000, as_of_ms=70_000, complete_to_ms=70_000, pool=self.P)
        self.assertEqual(len(c["candles"]), 1)                       # вторая свеча не закрыта
        self.assertEqual(c["incomplete_bars"], 1)
        k = c["candles"][0]
        self.assertAlmostEqual(k["high"], 2010, delta=1e-3)
        self.assertAlmostEqual(k["low"], 1990, delta=1e-3)
        self.assertEqual(k["swaps"], 3)
        self.assertIn("не котировка", c["note"])
        self.assertLess(onchain.swap_concentration(swaps)["hhi"], 0.3)

    def test_rights_and_bad_logs(self):
        with self.assertRaises(onchain.OnchainError):
            onchain.fetch_slot0(purpose="display")                   # без сети: отказ до запроса
        bad = self._log(1, 0, 1, 1, 2000.0)
        bad["topics"] = ["0x" + "0" * 64]
        with self.assertRaises(onchain.OnchainError):
            onchain.decode_swap(bad, self.P)
        sim = onchain.simulate_swap_cost(1000, pool=self.P, price=2000.0, liquidity_usd=None)
        self.assertFalse(sim["executes"])
        self.assertIsNone(sim["price_impact_estimate"])


class Hypotheses(unittest.TestCase):
    def _obs(self):
        s = synth(400, shock_last=0.25, seed=2, symbol="AAAUSDT")
        return {"regime": {"AAAUSDT": regime.classify(s, as_of_end(s))},
                "anomalies": anomaly.scan(s, as_of_end(s))["items"]}

    def test_generation_fields_and_determinism(self):
        a, b = hy.generate(self._obs(), tf="4h"), hy.generate(self._obs(), tf="4h")
        self.assertTrue(a)
        self.assertEqual([h.hypothesis_id for h in a], [h.hypothesis_id for h in b])
        h = a[0]
        for f in ("observation_source", "regime", "pattern", "conditions", "horizon_bars", "test_criteria",
                  "failure_reasons", "required_data", "hypothesis_id", "lineage_id", "template_version"):
            self.assertTrue(getattr(h, f) is not None, f)
        self.assertFalse(h.is_trade_decision)
        self.assertGreaterEqual(h.test_criteria["min_days"], 90)
        self.assertGreaterEqual(h.test_criteria["min_trades"], 30)

    def test_book_family_versions_isolation(self):
        book = hy.HypothesisBook()
        h = hy.generate(self._obs(), tf="4h")[0]
        hid, new = book.add(h, owner_user_id=1)
        self.assertTrue(new)
        self.assertFalse(book.add(h, owner_user_id=1)[1])            # повтор не увеличивает семейство
        h2 = hy.Hypothesis(**{**h.__dict__, "conditions": {**h.conditions, "abs_return_z_min": 5.0}})
        hid2, _ = book.add(h2, owner_user_id=1)
        r1, r2 = book.get(hid, owner_user_id=1), book.get(hid2, owner_user_id=1)
        self.assertEqual((r1["version"], r2["version"]), (1, 2))
        self.assertEqual(r2["alpha"], r1["alpha"])                   # единый α семейства (объявленный размер)
        self.assertAlmostEqual(r1["alpha"], hy.ALPHA / hy.FAMILY_DECLARED)
        self.assertIsNone(book.get(hid, owner_user_id=2))            # изоляция пользователей
        self.assertEqual(book.list(owner_user_id=2), [])
        self.assertEqual(book.family_size(1), 2)
        with self.assertRaises(sqlite3.DatabaseError):
            book._con.execute("UPDATE mi_hypotheses SET material='{}'")
        with self.assertRaises(sqlite3.DatabaseError):
            book._con.execute("DELETE FROM mi_hypotheses")
        with self.assertRaises(hy.HypothesisError):
            book.add(hy.Hypothesis(**{**h.__dict__, "is_trade_decision": True}), owner_user_id=1)

    def test_lab_and_forward_integration(self):
        from strategy_lab.registry import Registry
        book = hy.HypothesisBook()
        # наблюдение на исторических данных (в тесте — та же синтетика, помеченная как historical-путь)
        h = hy.generate(self._obs(), tf="4h", data_labels=("historical",))[0]
        hid, _ = book.add(h, owner_user_id=1)
        with self.assertRaises(hy.HypothesisError):
            book.forward_spec(hid, owner_user_id=1, source="binance", market="spot")
        with tempfile.TemporaryDirectory() as d:
            reg = Registry(os.path.join(d, "lab.db"))
            sid = reg.create_study(title="t", tf="4h", source="binance", market="spot", symbols=["AAAUSDT"],
                                   split={}, config={}, datasets=[], code_version="test")
            lab_id = book.link_lab(hid, owner_user_id=1, registry=reg, study_id=sid, strategy="post_shock",
                                   version="0.1", code_hash="abc", params={"z": 4})
            self.assertIn(f"market_intel:{hid}", reg.hypothesis(lab_id)["note"])
            spec = book.forward_spec(hid, owner_user_id=1, source="binance", market="spot")
            self.assertGreaterEqual(spec["min_days"], 90)
            self.assertEqual(spec["lab_hypothesis_id"], lab_id)

    def test_missing_data_blocked(self):
        s = synth(600, zero_vol_tail=3, seed=9)
        hs = hy.generate({"regime": {"AAAUSDT": regime.classify(s, as_of_end(s))}}, tf="4h")
        low = [h for h in hs if h.template == "low_liquidity_costs"]
        self.assertTrue(low)
        book = hy.HypothesisBook()
        hid, _ = book.add(low[0], owner_user_id=1)
        self.assertEqual(book.get(hid, owner_user_id=1)["status"], "blocked_data")


class Director(unittest.TestCase):
    def _series(self):
        return {"AAAUSDT": synth(500, seed=1, symbol="AAAUSDT", shock_last=0.2),
                "BBBUSDT": synth(500, seed=2, symbol="BBBUSDT"),
                "CCCUSDT": synth(500, seed=3, symbol="CCCUSDT")}

    def _strip(self, rep):
        rep = dict(rep)
        for k in ("events", "workflow_id", "resources"):
            rep.pop(k)
        return rep

    def test_reproducible_and_no_trading(self):
        ser = self._series()
        t = as_of_end(ser["AAAUSDT"])
        a = director.run(ser, as_of_ms=t, owner_user_id=1)
        b = director.run(ser, as_of_ms=t, owner_user_id=1)
        self.assertEqual(self._strip(a), self._strip(b))
        self.assertEqual(a["trading_permission"], "none")
        self.assertEqual(a["resources"]["api_requests"], 0)
        self.assertTrue(a["hypotheses"])
        self.assertEqual(a["contains_non_market_data"], ["AAAUSDT", "BBBUSDT", "CCCUSDT"])
        for sym in ser:
            for k in ("volatility", "liquidity", "regime"):
                self.assertEqual(a["symbols"][sym][k]["provenance"]["label"], "synthetic")

    def test_forbidden_sources_excluded(self):
        ser = self._series()
        ser["BYB"] = synth(500, symbol="BYB", label="historical", source="bybit")
        ser["CB"] = synth(500, symbol="CB", label="historical", source="coinbase")
        ser["UNK"] = synth(500, symbol="UNK", label="historical", source="")
        rep = director.run(ser, as_of_ms=as_of_end(ser["BYB"]), owner_user_id=1)
        self.assertEqual(set(rep["excluded"]), {"BYB", "CB", "UNK"})
        self.assertNotIn("BYB", rep["symbols"])
        codes = [e["error"]["code"] for e in rep["events"] if e["type"] == "data.unavailable" and e["error"]]
        self.assertGreaterEqual(codes.count("SOURCE_POLICY"), 3)
        ok = {"BIN": dataclasses.replace(synth(500, symbol="BIN", label="historical", source="binance"),
                                         dataset_id="ds_test")}
        self.assertIn("BIN", director.run(ok, as_of_ms=as_of_end(ok["BIN"]), owner_user_id=1)["symbols"])

    def test_no_fake_events_and_states(self):
        rep = director.run({}, as_of_ms=T0, owner_user_id=1)
        roles_with_tasks = {e["payload"]["role"] for e in rep["events"] if e["type"] == "task.started"}
        self.assertEqual(roles_with_tasks, {"market_intelligence_director"})   # без данных аналитики не «работают»
        for r in roles.ROLES:
            self.assertIn(roles.operational_state(rep["events"], r), ("idle",))
        started = {e["task_id"] for e in rep["events"] if e["type"] == "task.started"}
        done = {e["task_id"] for e in rep["events"] if e["type"] in ("task.succeeded", "task.failed")}
        self.assertEqual(started, done)
        self.assertEqual(roles.visual_state("running"), "at_desk_working")
        for e in rep["events"]:
            self.assertEqual(e["visibility"], "user")                 # прогон пользователя — его события
            self.assertEqual(e["owner_user_id"], 1)
            self.assertEqual(e["cost"]["llm_cost_usd"], 0.0)

    def test_limits_and_degradation(self):
        ser = self._series()
        t = as_of_end(ser["AAAUSDT"])
        rep = director.run(ser, as_of_ms=t, owner_user_id=1, limits=director.Limits(max_symbols=2))
        self.assertIn("лимит", rep["excluded"]["CCCUSDT"])
        ticks = iter([0.0] + [100.0] * 1000)
        rep = director.run(ser, as_of_ms=t, owner_user_id=1, clock=lambda: next(ticks))
        self.assertTrue(all(v == {"status": "skipped_budget"} for v in rep["symbols"].values()))
        self.assertFalse(rep["resources"]["within_limits"])
        orig = volatility.analyze
        try:
            volatility.analyze = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom"))
            director.volatility.analyze = volatility.analyze
            rep = director.run(ser, as_of_ms=t, owner_user_id=1)
        finally:
            volatility.analyze = orig
            director.volatility.analyze = orig
        self.assertEqual(rep["symbols"]["AAAUSDT"]["volatility"]["status"], "failed")
        self.assertEqual(rep["symbols"]["AAAUSDT"]["liquidity"]["status"], "ok")      # остальные модули работают
        self.assertEqual(rep["symbols"]["AAAUSDT"]["regime"]["status"], "failed")     # режим зависит от волатильности
        self.assertTrue(any(e["type"] == "task.failed" for e in rep["events"]))
        self.assertNotIn("boom", str([e["error"] for e in rep["events"] if e["error"]]))   # детали — не в событиях

    def test_user_isolation_in_book(self):
        ser = self._series()
        book = hy.HypothesisBook()
        t = as_of_end(ser["AAAUSDT"])
        director.run(ser, as_of_ms=t, owner_user_id=1, book=book)
        rep2 = director.run(ser, as_of_ms=t, owner_user_id=2, book=book)
        self.assertEqual(rep2["hypothesis_family_size"], len(book.list(owner_user_id=2)))
        self.assertTrue(all(h["owner_user_id"] == 1 for h in book.list(owner_user_id=1)))
        self.assertTrue(all(e["owner_user_id"] == 2 for e in rep2["events"]))

    def test_resource_footprint(self):
        ser = {f"S{i}USDT": synth(3000, seed=i, symbol=f"S{i}USDT") for i in range(10)}
        rep = director.run(ser, as_of_ms=as_of_end(ser["S0USDT"]), owner_user_id=1)
        self.assertLess(rep["resources"]["peak_mem_mb"], 256)
        self.assertLess(rep["resources"]["wall_s"], 60)


class Hygiene(unittest.TestCase):
    def test_no_forbidden_words_and_no_network_in_analytics(self):
        for p in (ROOT / "market_intel").glob("*.py"):
            text = p.read_text(encoding="utf-8").lower()
            for w in ("покупай", "продавай", "входи", "сигнал"):
                self.assertNotIn(w, text, p.name)
            if p.name not in ("onchain.py",):
                for mod in ("import urllib", "from urllib.request", "import requests", "import httpx", "aiohttp"):
                    self.assertNotIn(mod, text, p.name)


if __name__ == "__main__":
    unittest.main()
