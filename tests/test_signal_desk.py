"""Signal Desk: решения по нескольким таймфреймам, журнал, демоисполнение через private_paper, replay, цикл.

Все рыночные данные здесь синтетические (тест), живые данные Gemini не используются.
"""
from __future__ import annotations

import asyncio
import math
import os
import re
import shutil
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from tests.helpers import fresh_env  # noqa: F401

from private_paper import PrivatePaper
from signal_desk import data, engine as E
from signal_desk.desk import SignalDesk, replay_summary, replay_symbol
from signal_desk.store import Journal

from signal_desk import risk as _RK  # noqa: E402

_TF_PATCH = mock.patch.object(_RK, "EXEC_TFS", ("15m", "4h", "1d"))  # механика исполнения на 15M; политика 4H/1D — tests/test_risk_manager.py


def setUpModule():
    _TF_PATCH.start()


def tearDownModule():
    _TF_PATCH.stop()

OWNER = 9003
BAR = 1_797_000_000_000 // E.TF_MS["15m"] * E.TF_MS["15m"]     # закрытие последней свечи 15M
NOW = BAR + 60_000


def run(c):
    return asyncio.run(c)


def wave(tf, n, end_ms, drift, amp, period, rng, sign=1, end_price=100.0):
    """Синусоида с трендом; последняя свеча — на гребне волны. sign=-1 — зеркальный нисходящий ряд."""
    step = E.TF_MS[tf]
    off = period / 4 - (n - 1) % period
    vals = [math.exp(sign * drift * i) * (1 + sign * amp * math.sin(2 * math.pi * (i + off) / period)) for i in range(n)]
    sc = end_price / vals[-1]
    rows, prev = [], vals[0] * sc
    for i, v in enumerate(vals):
        c = v * sc
        rows.append([end_ms - (n - i) * step, prev, max(prev, c) * (1 + rng), min(prev, c) * (1 - rng), c, 10.0])
        prev = c
    return rows


def zigzag(tf, n, end_ms, drift, z, rng, end_price=100.0):
    step = E.TF_MS[tf]
    vals = [math.exp(drift * i) * (1 + z * (1 if (n - 1 - i) % 2 == 0 else -1)) for i in range(n)]
    sc = end_price / vals[-1]
    rows, prev = [], vals[0] * sc
    for i, v in enumerate(vals):
        c = v * sc
        rows.append([end_ms - (n - i) * step, prev, max(prev, c) * (1 + rng), min(prev, c) * (1 - rng), c, 10.0])
        prev = c
    return rows


def up_rows(bar=BAR, sign=1):
    end = lambda tf: bar // E.TF_MS[tf] * E.TF_MS[tf]             # noqa: E731
    r = {"5m": wave("5m", 400, end("5m"), 0.0004, 0.002, 12, 0.003, sign),
         "15m": wave("15m", 400, end("15m"), 0.0008, 0.006, 16, 0.005, sign),
         "4h": wave("4h", 300, end("4h"), 0.003, 0.01, 18, 0.004, sign),
         "1d": wave("1d", 300, end("1d"), 0.004, 0.02, 20, 0.01, sign)}
    r["1h"] = zigzag("1h", 1000, end("1h"), 0.0005 * sign, 0.002, 0.002)      # 4H в Signal Desk собирается из 1H
    return r


def frames(rows):
    return {tf: E.frame(v) for tf, v in rows.items()}


class EngineTests(unittest.TestCase):
    def test_long_has_every_required_field(self):
        d = E.decide("BTCUSD", frames(up_rows()), now_ms=NOW, spread_bps=5)
        self.assertEqual(d["action"], "LONG", d["reasons"])
        for k in ("symbol", "tf", "created_at_ms", "bar_close_ms", "data", "entry", "entry_zone", "stop", "take",
                  "rr_gross", "rr_net", "costs", "reasons", "patterns", "cancel", "strategy", "version", "validation"):
            self.assertIsNotNone(d.get(k), k)
        self.assertLess(d["stop"], d["entry"])
        self.assertGreater(d["take"], d["entry"])
        self.assertGreaterEqual(d["rr_gross"], 1.5)
        self.assertLess(d["rr_net"], d["rr_gross"])                      # издержки учтены
        self.assertEqual(d["validation"]["status"], "experimental")
        self.assertEqual(set(d["context"]), set(E.TFS))
        self.assertEqual(d["data"]["tfs"]["4h"]["derived"], "собрано из закрытых 1H")
        self.assertTrue(all(c["ok"] for c in d["checks"]))

    def test_downtrend_is_wait_and_short_not_simulated_on_spot(self):
        d = E.decide("BTCUSD", frames(up_rows(sign=-1)), now_ms=NOW, spread_bps=5)
        self.assertEqual(d["action"], "WAIT")
        self.assertIsNone(d["entry"])
        self.assertIn("short", " ".join(d["reasons"]))
        self.assertNotIn(d["action"], ("SHORT",))

    def test_insufficient_and_stale_data_wait(self):
        rows = up_rows()
        rows["1d"] = rows["1d"][-50:]
        d = E.decide("BTCUSD", frames(rows), now_ms=NOW)
        self.assertEqual(d["action"], "WAIT")
        self.assertIn("Недостаточно данных", d["reasons"][0])
        d = E.decide("BTCUSD", frames(up_rows()), now_ms=NOW + 3 * E.TF_MS["15m"])
        self.assertEqual(d["action"], "WAIT")
        self.assertIn("устарели", d["reasons"][0])

    def test_costs_gate_blocks_target_below_round_trip(self):
        with mock.patch.object(E, "taker_fee", return_value=0.05):
            d = E.decide("BTCUSD", frames(up_rows()), now_ms=NOW, spread_bps=5)
        self.assertEqual(d["action"], "WAIT")
        self.assertIn("не покрывает издержки", d["reasons"][-1])

    def test_owner_min_rr_can_only_tighten(self):
        with mock.patch.dict(os.environ, {"SAFETY_MIN_RR": "1.0"}):
            self.assertEqual(E.min_rr(), 1.5)
        with mock.patch.dict(os.environ, {"SAFETY_MIN_RR": "4"}):
            self.assertEqual(E.min_rr(), 4.0)
            d = E.decide("BTCUSD", frames(up_rows()), now_ms=NOW, spread_bps=5)
            self.assertEqual(d["action"], "WAIT")

    def test_aggregate_4h_only_complete_closed_buckets(self):
        h = E.TF_MS["1h"]
        base = 1_797_000_000_000 // E.TF_MS["4h"] * E.TF_MS["4h"]
        rows = [[base + i * h, 1, 2, 0.5, 1.5, 1] for i in range(4)] + [[base + 4 * h, 1, 3, 1, 2, 1]]
        out = E.aggregate(rows, "4h", now_ms=base + 6 * h)
        self.assertEqual(len(out), 1)                                    # второй интервал неполный
        self.assertEqual(out[0][0], base)
        self.assertEqual(out[0][5], 4)
        gap = [r for i, r in enumerate(rows[:4]) if i != 2]
        self.assertEqual(E.aggregate(gap, "4h", now_ms=base + 6 * h), [])
        self.assertEqual(E.aggregate(rows[:4], "4h", now_ms=base + 3 * h), [])   # ещё не закрыт

    def test_no_lookahead_future_bars_do_not_change_decision(self):
        rows = up_rows()
        fut = dict(rows)
        last = rows["15m"][-1][4]
        fut["15m"] = rows["15m"] + [[BAR + i * E.TF_MS["15m"], last, last * 1.5, last * 0.5, last * 0.6, 99]
                                    for i in range(5)]
        a = E.decide("BTCUSD", E.frames_asof(rows, BAR), now_ms=NOW)
        b = E.decide("BTCUSD", E.frames_asof(fut, BAR), now_ms=NOW)
        self.assertEqual((a["action"], a["entry"], a["stop"], a["take"]), (b["action"], b["entry"], b["stop"], b["take"]))

    def test_candle_patterns(self):
        eng = E.frame([[0, 10, 10.2, 8.9, 9, 1], [1, 8.9, 11, 8.8, 10.5, 1]])
        self.assertIn("бычье поглощение", E.candle_patterns(eng))
        ham = E.frame([[0, 10, 10, 10, 10, 1], [1, 10, 10.2, 9.5, 10.15, 1]])
        self.assertIn("молот", E.candle_patterns(ham))

    def test_d1_rules_report_without_execution(self):
        r = E.d1_rules(up_rows()["1d"])
        self.assertEqual({x["rule"] for x in r}, {"vb_long_d1", "trend_sma100_d1"})
        self.assertTrue(all("подтверждения нет" in x["validation"] for x in r))


class FakeMarket:
    def __init__(self, bid=100.0, ask=100.02):
        self.bid, self.ask = bid, ask

    async def reference_quote(self, user_id, symbol, max_age=None):
        return {"bid": self.bid, "ask": self.ask, "event_ts": time.time(), "price": (self.bid + self.ask) / 2}

    async def orderbook(self, user_id, symbol, depth=50):
        return SimpleNamespace(asks=[(self.ask + i * 0.01, 100.0) for i in range(20)],
                               bids=[(self.bid - i * 0.01, 100.0) for i in range(20)])


class FakeAdapter:
    max_candles = 1440

    def __init__(self, rows):
        self.rows, self.calls = rows, 0

    async def candles(self, market, symbol, tf, limit=200):
        self.calls += 1
        return [SimpleNamespace(open_time=r[0], open=r[1], high=r[2], low=r[3], close=r[4], volume=r[5], closed=True)
                for r in self.rows[tf]]

    async def quote(self, market, symbol):
        return SimpleNamespace(bid=99.99, ask=100.01, last=100.0, received_at=NOW / 1000)


class DeskTests(unittest.TestCase):
    def setUp(self):
        fresh_env()
        self.tmp = Path(tempfile.mkdtemp())
        self._env = mock.patch.dict(os.environ, {"OWNER_TELEGRAM_IDS": str(OWNER), "SIGNAL_DESK_AUTO_EXEC": "1"})
        self._env.start()
        self.market = FakeMarket()
        self.journal = Journal(self.tmp / "sd.db")
        data.reset()

    def tearDown(self):
        self.journal.close()
        self._env.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def pp(self):
        p = PrivatePaper(self.market, path=self.tmp / "pp.db")
        self.addCleanup(p.close)
        return p

    def desk(self, rows=None, clock=None):
        return SignalDesk(OWNER, journal=self.journal, adapter=FakeAdapter(rows or up_rows()), paper_factory=self.pp,
                          clock=clock or (lambda: NOW / 1000))

    def test_only_owner(self):
        with self.assertRaises(PermissionError):
            SignalDesk(12345, journal=self.journal)

    def test_journal_dedupe_claim_and_recover(self):
        d = E.decide("BTCUSD", frames(up_rows()), now_ms=NOW, spread_bps=5)
        r1, c1 = self.journal.record(d, "auto")
        r2, c2 = self.journal.record(d, "manual")
        self.assertTrue(c1)
        self.assertFalse(c2)
        self.assertEqual(r2["trigger"], "auto")
        self.assertTrue(self.journal.claim(d["decision_id"], NOW))
        self.assertFalse(self.journal.claim(d["decision_id"], NOW))
        self.assertEqual(self.journal.recover(), {"opened": 0, "interrupted": 1})
        self.assertEqual(self.journal.latest("BTCUSD")["exec_status"], "interrupted")

    def test_end_to_end_long_opens_demo_position_once_then_take_profit_closes(self):
        desk = self.desk()
        row = run(desk.analyze("BTC", trigger="test"))
        self.assertEqual(row["action"], "LONG")
        ex = run(desk.execute(self.journal.latest("BTCUSD")))
        self.assertEqual(ex["status"], "opened", ex)
        self.assertEqual(run(desk.execute(self.journal.latest("BTCUSD")))["status"], "duplicate")
        led = self.pp().ledger(OWNER, "signals")
        self.assertEqual(len(led["open_positions"]), 1)
        pos = led["open_positions"][0]
        self.assertEqual(pos["book"], "signals")
        self.assertGreater(pos["entry_fee"], 0)                          # комиссия Gemini учтена
        self.assertEqual(self.pp().ledger(OWNER, "experimental")["open_positions"], [])   # контуры не смешиваются
        self.market.bid, self.market.ask = pos["take_price"] * 1.001, pos["take_price"] * 1.0012
        with mock.patch("market_data.source_policy.owner_scope_allowed", return_value=True):
            res = run(self.pp().check_exits(OWNER, "signals"))
        self.assertEqual(res["closed"][0]["trigger"], "тейк-профит")
        led = self.pp().ledger(OWNER, "signals")
        self.assertEqual(led["open_positions"], [])
        self.assertGreater(led["fees_paid_usd"], 0)
        hist = self.pp().equity_history(OWNER, "signals")
        self.assertEqual(len(hist), 1)
        self.assertAlmostEqual(hist[0]["equity_usd"], 10_000 + led["realized_pnl_usd"], places=1)

    def test_stop_loss_closes_with_loss(self):
        desk = self.desk()
        run(desk.analyze("ETH", trigger="test"))
        self.assertEqual(run(desk.execute(self.journal.latest("ETHUSD")))["status"], "opened")
        pos = self.pp().ledger(OWNER, "signals")["open_positions"][0]
        self.market.bid, self.market.ask = pos["stop_price"] * 0.999, pos["stop_price"] * 0.9992
        res = run(self.pp().check_exits(OWNER, "signals"))
        self.assertEqual(res["closed"][0]["trigger"], "стоп-лосс")
        self.assertLess(self.pp().ledger(OWNER, "signals")["realized_pnl_usd"], 0)

    def test_analysis_only_expired_and_chasing_are_not_executed(self):
        desk = self.desk()
        run(desk.analyze("DOGE", trigger="test"))
        self.assertEqual(run(desk.execute(self.journal.latest("DOGEUSD")))["status"], "analysis_only")
        late = self.desk(clock=lambda: (NOW + 20 * 60_000) / 1000)
        run(desk.analyze("SOL", trigger="test"))
        self.assertEqual(run(late.execute(self.journal.latest("SOLUSD")))["status"], "expired")
        run(desk.analyze("BTC", trigger="test"))
        self.market.bid, self.market.ask = 150.0, 150.1                   # цена убежала вверх — не догонять
        r = run(desk.execute(self.journal.latest("BTCUSD")))
        self.assertEqual(r["status"], "cancelled")
        self.assertEqual(self.pp().ledger(OWNER, "signals")["open_positions"], [])

    def test_owner_limits_reject_fourth_position(self):
        desk = self.desk()
        for i, s in enumerate(("BTC", "ETH", "SOL")):
            run(desk.analyze(s, trigger="test"))
            self.assertEqual(run(desk.execute(self.journal.latest(s + "USD")))["status"], "opened")
        d = E.decide("BTCUSD", frames(up_rows()), now_ms=NOW, spread_bps=5)
        d["decision_id"] += ":second"
        row, _ = self.journal.record(d, "test")
        r = run(desk.execute(row))
        self.assertEqual(r["status"], "rejected")
        self.assertIn("LIMIT_OPEN", r["detail"])

    def test_cycle_records_all_coins_executes_once_and_skips_same_bar(self):
        desk = self.desk()
        out = desk.cycle()
        self.assertEqual(set(out["symbols"]), set(data.ANALYSIS))
        status = {s: (v.get("exec") or {}).get("status") for s, v in out["symbols"].items()}
        opened = sorted(s for s, st in status.items() if st == "opened")
        self.assertEqual(len(opened), 3)                                   # лимит Risk Manager: не больше трёх позиций
        self.assertEqual(sorted(s for s, st in status.items() if st == "rejected"), sorted(set(data.TRADABLE) - set(opened)))
        calls = desk.adapter.calls
        again = desk.cycle()
        self.assertEqual(again["status"], "skipped")
        self.assertEqual(desk.adapter.calls, calls)                       # без лишних запросов к источнику
        self.assertEqual(len(self.pp().ledger(OWNER, "signals")["open_positions"]), 3)
        self.assertEqual(self.journal.counts()["by_exec"].get("analysis_only"), 1)   # DOGE — только анализ

    def test_replay_enters_next_open_and_is_marked_replay(self):
        rows = up_rows()
        last = rows["15m"][-1][4]
        rows["15m"] = rows["15m"] + [[BAR + i * E.TF_MS["15m"], last * (1.01 ** i), last * (1.01 ** (i + 1)) * 1.001,
                                      last * (1.01 ** i) * 0.999, last * (1.01 ** (i + 1)), 10.0] for i in range(15)]
        r = replay_symbol("BTCUSD", rows, days=0.5, spread_bps=5)
        self.assertTrue(r["trades"])
        t = r["trades"][0]
        self.assertEqual(t["mode"], "replay")
        nxt = [x for x in rows["15m"] if x[0] == t["decision_ms"]][0]       # свеча, открывшаяся в момент решения
        self.assertAlmostEqual(t["entry"], nxt[1] * (1 + E.costs(5)["slip_side"]), places=6)
        self.assertGreater(t["exit_ms"], t["entry_ms"])
        self.assertIn(t["exit_reason"], ("тейк-профит", "стоп-лосс"))
        s = replay_summary(r["trades"], r["decisions"], 1000)
        self.assertEqual(s["mode"], "replay")
        self.assertEqual(s["verdict"], "insufficient_sample")

    def test_replay_saved_separately_from_live(self):
        desk = self.desk()
        rep = run(desk.replay(["BTC"], days=0.3))
        self.assertEqual(rep["mode"], "replay")
        self.assertEqual(self.journal.last_replay()["mode"], "replay")
        self.assertEqual(self.pp().ledger(OWNER, "signals")["open_positions"], [])   # replay не трогает демосчёт


class HygieneTests(unittest.TestCase):
    def test_no_call_to_action_words_in_signal_desk_texts(self):
        root = Path(__file__).resolve().parents[1]
        files = list((root / "signal_desk").glob("*.py")) + [root / "miniapp/platform/js/sections/analysis.js"]
        bad = re.compile(r"покупай|продавай|входи|сигнал", re.I)
        for f in files:
            if f.exists():
                self.assertIsNone(bad.search(f.read_text(encoding="utf-8")), f.name)


if __name__ == "__main__":
    unittest.main()
