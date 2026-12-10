"""Shadow Trading (P2): нет пути к заявкам, нет заглядывания вперёд, дедупликация, модель издержек, контуры."""
from __future__ import annotations

import ast
import math
import tempfile
import unittest
from pathlib import Path

import numpy as np

from brokers.mt5.client import MT5Client
from brokers.mt5.research import families as FAM
from brokers.mt5.research import features as F
from brokers.mt5.research.costs import BASE, SymbolCosts
from brokers.mt5.research.simulator import simulate
from brokers.mt5.shadow import analytics as A
from brokers.mt5.shadow import engine as E
from brokers.mt5.shadow.feed import ReadOnlyFeed, ReadOnlyViolation
from brokers.mt5.shadow.policies import simulate_policy
from brokers.mt5.shadow.store import ShadowStore
from scripts import mt5_shadow_cycle as CYCLE
from tests.fake_mt5 import FakeMT5

ROOT = Path(__file__).resolve().parent.parent
SHADOW_FILES = sorted((ROOT / "brokers" / "mt5" / "shadow").glob("*.py")) + sorted(
    (ROOT / "scripts").glob("mt5_shadow*.py"))
TF_S = {1: 60, 5: 300, 15: 900, 30: 1800, 16385: 3600, 16388: 14400, 16408: 86400, 32769: 604800}


def _px(sym: str, t: np.ndarray) -> np.ndarray:
    base = 2650.0 if sym == "XAUUSD" else 1.08
    t = t.astype(float)
    return base * (1 + 0.04 * np.sin(t / 900_000) + 0.015 * np.sin(t / 97_000) + 0.004 * np.sin(t / 7_300)
                   + 0.002 * np.sin(t / 1_300 + (3 if sym == "XAUUSD" else 0)))


class Terminal(FakeMT5):
    """Тестовый терминал: детерминированные свечи (цена — функция времени, одинакова в любом окне запроса)."""

    def __init__(self, **kw):
        super().__init__(**kw)
        self.checks = 0
        self.rate_calls = 0

    def copy_rates_range(self, sym, tf, frm, to):
        self.rate_calls += 1
        step = TF_S[tf]
        a, b = int(frm.timestamp()), min(int(to.timestamp()), self.now + self.off)
        t = np.arange(a - a % step, b + 1, step, dtype=np.int64)
        o, c = _px(sym, t), _px(sym, t + step)
        wig = np.abs(_px(sym, t + step // 2) - (o + c) / 2) + (0.3 if sym == "XAUUSD" else 0.00004)
        pt = 0.01 if sym == "XAUUSD" else 1e-5
        return [{"time": int(x), "open": float(oo), "high": float(max(oo, cc) + w), "low": float(min(oo, cc) - w),
                 "close": float(cc), "tick_volume": 10, "spread": 25 if pt == 0.01 else 2, "real_volume": 0}
                for x, oo, cc, w in zip(t, o, c, wig)]

    def order_check(self, req):
        self.checks += 1
        return super().order_check(req)


def _run(term: Terminal, db: Path, *argv: str) -> int:
    return CYCLE.main(list(argv) + ["--pause", "0"], module=term, store_path=db, clock=lambda: term.now,
                      sleep=lambda s: None)


class SourceSafety(unittest.TestCase):
    def test_shadow_code_has_no_order_path(self):
        self.assertTrue(SHADOW_FILES)
        for p in SHADOW_FILES:
            src = p.read_text(encoding="utf-8")
            for bad in ("order_send", "order_check", "positions_get", "orders_get", "TRADE_ACTION",
                        "demo_engine", "DemoEngine"):
                self.assertNotIn(bad, src, f"{p.name}: {bad}")
            for node in ast.walk(ast.parse(src)):
                if isinstance(node, (ast.Import, ast.ImportFrom)):
                    mod = getattr(node, "module", None) or ""
                    names = [n.name for n in node.names]
                    self.assertFalse(any("demo_engine" in x or "executor" in x for x in [mod, *names]), p.name)

    def test_forbidden_words_absent(self):
        words = ("поку" + "пай", "прода" + "вай", "вхо" + "ди", "сиг" + "нал")   # собраны из частей: файл чист
        files = SHADOW_FILES + [ROOT / "tests" / "test_mt5_shadow.py", ROOT / "tests" / "test_mt5_shadow_v2.py",
                                ROOT / "docs" / "SHADOW_TRADING_P2.md"]
        for p in files:
            if p.exists():
                low = p.read_text(encoding="utf-8").lower()
                for w in words:
                    self.assertFalse(w in low, f"{p.name}: {w}")

    def test_feed_is_read_only(self):
        term = Terminal()
        feed = ReadOnlyFeed(MT5Client(term, clock=lambda: term.now, sleep=lambda s: None), pause_s=0)
        for name in ("order_send", "order_check", "send", "close_position", "mt5"):
            with self.assertRaises(ReadOnlyViolation):
                getattr(feed, name)
        with self.assertRaises(ReadOnlyViolation):
            feed.pause_s = 0

    def test_feed_paces_terminal_calls(self):
        waits, clock = [], [0.0]
        feed = ReadOnlyFeed(type("C", (), {"status": lambda self: {}})(), pause_s=0.25,
                            sleep=waits.append, clock=lambda: clock[0])
        feed.status()
        feed.status()
        self.assertEqual(len(waits), 1)
        self.assertAlmostEqual(waits[0], 0.25)
        self.assertEqual(feed.calls, 2)


def _bars(n=900, seed=3, symbol="EURUSD", tf="1h", spread=2):
    rng = np.random.default_rng(seed)
    c = 1.08 * np.exp(np.cumsum(rng.normal(0, 0.002, n)))
    o = np.r_[c[0], c[:-1]]
    h = np.maximum(o, c) * (1 + np.abs(rng.normal(0, 0.001, n)))
    lo = np.minimum(o, c) * (1 - np.abs(rng.normal(0, 0.001, n)))
    t = 1_700_000_000 + np.arange(n) * 3600
    rows = [{"open_time_ms": int(x) * 1000, "open": a, "high": b, "low": d, "close": e, "spread_points": spread}
            for x, a, b, d, e in zip(t, o, h, lo, c)]
    return F.from_rows(symbol, tf, rows)


SPEC = {"name": "EURUSD", "point": 1e-5, "trade_contract_size": 100000.0, "currency_profit": "USD",
        "swap_mode": 1, "swap_long": 0.0, "swap_short": 0.0, "swap_rollover3days": 3, "volume_min": 0.01}


class FrozenFamilies(unittest.TestCase):
    def test_new_research_families_do_not_enter_model(self):
        from brokers.mt5.shadow import engine as E
        self.assertEqual(len(E.SHADOW_FAMILIES), 18)
        self.assertTrue(set(E.SHADOW_FAMILIES) <= set(FAM.FAMILIES))       # ни одно семейство модели не пропало
        fams = {s["family"] for s in E.specs()}
        self.assertTrue(fams <= set(E.SHADOW_FAMILIES))
        self.assertFalse(any(f.startswith("htf_") for f in fams))          # обёртки пакета MTF — только исследование


class CostModel(unittest.TestCase):
    def test_fixed_policy_equals_research_simulator(self):
        for seed in (1, 2, 3):
            b = _bars(seed=seed)
            c = SymbolCosts(SPEC, b.spread, BASE)
            for fam, p in (("donchian_breakout", {"n": 20}), ("mean_reversion_rsi", {"level": 10}),
                           ("volatility_breakout", {"k": 1.5})):
                lo, sh = FAM.FAMILIES[fam][1](b, p)
                ref = simulate(b, lo, sh, c, stop_atr=1.5, rr=2.0, max_bars=48, start_i=300)
                got = simulate_policy(b, lo, sh, c, stop_atr=1.5, rr=2.0, max_bars=48, start_i=300)
                self.assertEqual(len(ref), len(got))
                for x, y in zip(ref, got):
                    self.assertEqual((x.entry_i, x.exit_i, x.reason), (y["entry_i"], y["exit_i"], y["reason"]))
                    self.assertAlmostEqual(x.r, y["r"], places=9)

    def test_entry_spread_stop_slippage_and_commission(self):
        n = 400
        b = _bars(n=n, seed=5, spread=10)
        b.o[301:] = 1.10
        b.h[301:] = 1.1005
        b.l[301:] = 1.0995
        b.c[301:] = 1.10
        b.l[303] = 1.05                                 # пробой стопа на баре 303
        lo = np.zeros(n, bool)
        lo[300] = True
        sh = np.zeros(n, bool)
        c = E.costs_for(SPEC, b, scenario=E.SHADOW)
        tr = simulate_policy(b, lo, sh, c, stop_atr=1.5, rr=2.0, max_bars=48, policy="fixed",
                             stop_slip_spreads=E.STOP_SLIP_SPREADS)
        t = tr[0]
        sp = 10 * 1e-5
        self.assertAlmostEqual(t["entry_px"], 1.10 + sp + c.slip_arr[301])  # лонг по ask + проскальзывание бара
        self.assertEqual(t["reason"], "stop")
        self.assertAlmostEqual(t["exit_px"], t["stop"] - sp)                 # стоп хуже на 1 спред бара
        self.assertEqual(t["commission_usd"], 7.0)
        self.assertAlmostEqual(t["pnl_usd"], t["gross_usd"] + t["swap_usd"] - 7.0)
        self.assertLess(t["r"], -1.0)                                        # с издержками убыток больше 1R
        self.assertGreater(t["cost_usd"], 7.0)

    def test_policies_change_only_management(self):
        b = _bars(seed=11)
        c = SymbolCosts(SPEC, b.spread, BASE)
        lo, sh = FAM.FAMILIES["donchian_breakout"][1](b, {"n": 20})
        entries = {}
        for pol in ("fixed", "be1r", "ladder", "atr_trail"):
            tr = simulate_policy(b, lo, sh, c, stop_atr=1.5, rr=3.0, max_bars=48, policy=pol)
            entries[pol] = tr[0]["entry_px"]
            self.assertTrue(all(t["status"] == "closed" for t in tr))
            if pol == "atr_trail":
                self.assertTrue(all(t["target"] is None for t in tr))
        self.assertEqual(len(set(entries.values())), 1)
        with self.assertRaises(ValueError):
            simulate_policy(b, lo, sh, c, stop_atr=1.5, rr=3.0, max_bars=48, policy="dyn_tp")


class NoLookahead(unittest.TestCase):
    def test_prefix_results_do_not_change_with_future_bars(self):
        b = _bars(n=900, seed=7)
        c = SymbolCosts(SPEC, b.spread, BASE)
        lo, sh = FAM.FAMILIES["donchian_breakout"][1](b, {"n": 20})
        full = simulate_policy(b, lo, sh, c, stop_atr=1.5, rr=2.0, max_bars=48, policy="be1r", last_closed_i=899)
        cut = 700
        bp = F.from_rows("EURUSD", "1h", [{"open_time_ms": int(b.t[i]) * 1000, "open": b.o[i], "high": b.h[i],
                                           "low": b.l[i], "close": b.c[i], "spread_points": 2} for i in range(cut)])
        lp, sp = FAM.FAMILIES["donchian_breakout"][1](bp, {"n": 20})
        part = simulate_policy(bp, lp, sp, SymbolCosts(SPEC, bp.spread, BASE), stop_atr=1.5, rr=2.0, max_bars=48,
                               policy="be1r", last_closed_i=cut - 1)
        closed = [t for t in part if t["status"] == "closed"]
        self.assertTrue(closed)
        for t in closed:                                   # закрытое на префиксе не меняется от будущих баров
            m = [x for x in full if x["entry_i"] == t["entry_i"]]
            self.assertEqual(len(m), 1)
            self.assertEqual((m[0]["exit_i"], m[0]["reason"]), (t["exit_i"], t["reason"]))
            self.assertAlmostEqual(m[0]["r"], t["r"], places=9)
        for t in part:                                     # ничего не закрыто «будущим» баром
            if t["status"] == "closed":
                self.assertLess(t["exit_i"], cut)
        opened = [t for t in part if t["status"] == "open"]
        self.assertTrue(all(t["entry_i"] <= cut - 1 for t in opened))

    def test_unclosed_bar_is_dropped(self):
        term = Terminal()
        client = MT5Client(term, clock=lambda: term.now, sleep=lambda s: None)
        client.connect()
        rows = E.fetch(ReadOnlyFeed(client, pause_s=0), ["EURUSD"], ["1h"], term.now, since_s={})
        last = rows[("EURUSD", "1h")][-1]
        self.assertLessEqual(last["open_time_ms"] // 1000 + 3600, term.now)

    def test_w1_context_uses_closed_weeks_only(self):
        b = _bars(n=900, seed=9)
        w_rows = [{"open_time_ms": (int(b.t[0]) - 70 * 604800 + k * 604800) * 1000, "open": 1.0, "high": 1.1,
                   "low": 0.9, "close": 1.0 + 0.001 * k, "spread_points": 2} for k in range(80)]
        w = F.from_rows("EURUSD", "1w", w_rows)
        ctx = E.w1_trend(b, w)
        idx = np.searchsorted(w.t + 604800, b.t + 3600, side="right") - 1
        self.assertTrue(np.all(w.t[idx] + 604800 <= b.t + 3600))
        self.assertEqual(len(ctx), len(b))


class CycleOnFakeTerminal(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "shadow.db"

    def tearDown(self):
        self.tmp.cleanup()

    def test_replay_then_shadow_never_sends_orders_and_dedups(self):
        term = Terminal()
        self.assertEqual(_run(term, self.db, "--replay", "--days", "20", "--tf", "1h", "4h"), 0)
        st = ShadowStore(self.db)
        n1 = len(st.trades("replay", status=None))
        self.assertGreater(n1, 0)
        self.assertEqual(_run(term, self.db, "--replay", "--days", "20", "--tf", "1h", "4h"), 0)
        self.assertEqual(len(st.trades("replay", status=None)), n1)          # продолжение, не дубли и не стирание
        self.assertEqual(st.corrections(), [])
        # shadow: первый проход регистрирует варианты — условий после регистрации ещё нет
        self.assertEqual(_run(term, self.db, "--once", "--tf", "1h", "4h"), 0)
        self.assertEqual(st.trades("shadow", status=None), [])
        reg = {v["variant_id"]: v["start_t"] for v in st.variants("shadow")}
        term.now += 6 * 86400
        self.assertEqual(_run(term, self.db, "--once", "--tf", "1h", "4h"), 0)
        sh = st.trades("shadow", status=None)
        self.assertGreater(len(sh), 0)
        self.assertTrue(all(t["signal_t"] >= reg[t["variant_id"]] for t in sh))   # только после регистрации
        self.assertTrue(all(t["contour"] == "shadow" for t in sh))
        n2 = len(sh)
        self.assertEqual(_run(term, self.db, "--once", "--tf", "1h", "4h"), 0)    # тот же момент — без дублей
        self.assertEqual(len(st.trades("shadow", status=None)), n2)
        keys = [(t["variant_id"], t["symbol"], t["signal_t"]) for t in st.trades("shadow", status=None)]
        self.assertEqual(len(keys), len(set(keys)))
        term.now += 3 * 86400                                                       # позиции закрываются позже
        self.assertEqual(_run(term, self.db, "--once", "--tf", "1h", "4h"), 0)
        self.assertGreaterEqual(len(st.trades("shadow")), len([t for t in sh if t["status"] == "closed"]))
        self.assertEqual(term.sent, [])
        self.assertEqual(term.checks, 0)
        self.assertEqual(st.corrections(), [])                 # сверка с пересчётом с начала: расхождений нет
        for t in st.trades("shadow", status=None):
            self.assertIsNotNone(t["created_at"])
        self.assertEqual(_run(term, self.db, "--report"), 0)
        self.assertEqual(_run(term, self.db, "--report", "--version", "all"), 0)

    def test_not_demo_refused(self):
        term = Terminal(mode=2)
        with self.assertRaises(SystemExit):
            _run(term, self.db, "--once", "--tf", "1d")
        self.assertEqual(term.sent, [])


class Analytics(unittest.TestCase):
    def _t(self, policy, cluster, r, contour="replay"):
        return {"contour": contour, "status": "closed", "r": r, "policy": policy, "cluster": cluster, "tf": "1h",
                "family": "f", "symbol": "EURUSD", "entry_t": 1, "mfe_r": 1.0, "mae_r": 0.5, "cost_r": 0.1}

    def test_variants_are_grouped_not_independent(self):
        tr = [self._t("fixed_rr2", f"c{i}", 1.0 if i % 2 else -1.0) for i in range(10)]
        tr += [self._t("fixed_rr3", f"c{i}", 2.0 if i % 2 else -1.0) for i in range(10)]
        rep = A.report(tr, "replay")
        self.assertEqual(rep["closed_trades"], 20)
        self.assertEqual(rep["effective"]["effective_n"], 10)
        p = rep["by_tf"]["1h"]["paired"][0]
        self.assertEqual((p["a"], p["b"], p["paired_clusters"]), ("fixed_rr2", "fixed_rr3", 10))
        self.assertAlmostEqual(p["mean_diff_r"], 0.5)
        b = rep["by_tf"]["1h"]["by_variant"]["fixed_rr2"]
        self.assertEqual((b["trades"], b["wins"], b["losses"]), (10, 5, 5))
        self.assertAlmostEqual(b["net_usd_at_25"], 0.0)
        self.assertEqual(b["sample"], "insufficient")

    def test_contours_never_mixed(self):
        with self.assertRaises(ValueError):
            A.report([self._t("fixed_rr2", "a", 1.0), self._t("fixed_rr2", "b", 1.0, contour="shadow")], "replay")
        with tempfile.TemporaryDirectory() as d:
            st = ShadowStore(Path(d) / "s.db")
            with self.assertRaises(ValueError):
                st.reset("shadow")
            with self.assertRaises(ValueError):
                st.register(E.specs()[0], "live", 0)

    def test_specs_cover_families_tfs_and_variants(self):
        sp = E.specs()
        self.assertEqual({s["tf"] for s in sp}, set(E.TFS))
        self.assertEqual({s["policy"] for s in sp},
                         {"fixed_rr2", "fixed_rr3", "be1r_rr2", "be1r_rr3", "ladder_rr3", "atr_trail", "fixed_rr1",
                          "time_exit", "reversal", "vol_regime"})
        fams = {s["family"] for s in sp}
        self.assertTrue({"trend_ema", "tsmom", "xsmom", "session_orb", "correlation_divergence"} <= fams)
        self.assertNotIn("1w", {s["tf"] for s in sp})
        self.assertTrue(all(s["params"]["rr"] in (0.0, 1.0, 2.0, 3.0) and not math.isnan(s["params"]["stop_atr"])
                            for s in sp))
        self.assertTrue(all(s["version"] == E.VERSION == "p2-shadow-2" for s in sp))



class DataQuality(unittest.TestCase):
    def test_spike_bar_is_dropped(self):
        rows = [{"open_time_ms": i * 60000, "open": 1532.0, "high": 1533.0, "low": 1531.0, "close": 1532.0}
                for i in range(20)]
        rows[10] = {**rows[10], "high": 3_584_746.9}
        rows[12] = {**rows[12], "low": 0.0}
        rows[15] = {**rows[15], "low": 0.003}
        rows[17] = {**rows[17], "spread_points": 358_000_000}
        rows[3] = {**rows[3], "spread_points": 213}               # праздничный широкий спред — настоящий
        out, bad = E.clean_rows(rows, point=0.01)
        self.assertEqual(bad, 4)
        self.assertEqual(len(out), 16)
        self.assertTrue(all(r["high"] < 2000 and r["low"] > 1000 for r in out))

    def test_real_crash_bar_is_kept(self):
        closes = [116.8, 116.7, 115.7, 84.7, 79.2, 77.8, 77.4]       # серебро D1, январь 2026
        rows = [{"open_time_ms": i * 86_400_000, "open": c0, "high": max(c0, c1) * 1.02, "low": min(c0, c1) * 0.87,
                 "close": c1} for i, (c0, c1) in enumerate(zip([117.0] + closes[:-1], closes))]
        out, bad = E.clean_rows(rows)
        self.assertEqual(bad, 0)


class Watchdog(unittest.TestCase):
    def test_stalled_pass_exits(self):
        import threading
        from unittest import mock
        hit = threading.Event()
        with mock.patch.object(CYCLE.os, "_exit", side_effect=lambda code: hit.set()):
            CYCLE.watchdog(0.05)
            self.assertTrue(hit.wait(2.0))
        t = CYCLE.watchdog(0.05)
        t.cancel()


if __name__ == "__main__":
    unittest.main()
