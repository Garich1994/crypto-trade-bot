"""Рыночный отдел корпорации (workflow market_review): цепочка агентов, изоляция владельца, честный недостаток данных.

Свечи здесь синтетические (детерминированное случайное блуждание) — только для проверки механики; в отчётах
владельцу используются исключительно реальные данные Gemini.
"""
from __future__ import annotations

import os
import shutil
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest import mock

import numpy as np

from tests.helpers import fresh_env  # noqa: F401

from corp import market_desk
from corp.market_desk import MarketDesk
from corp.runtime import Runtime
from market_data.models import Candle

OWNER = 9002
NOW = float(int(time.time()))     # часы теста (реальное «сейчас»: хранилище отвергает свечи из будущего)


class FakeProvider:
    def __init__(self, bars=1416, missing=(), fail=()):
        self.bars, self.missing, self.fail = bars, set(missing), set(fail)
        self.calls = []

    def candles(self, owner, symbol, start_ms, end_ms):
        self.calls.append(("candles", owner, symbol))
        if symbol in self.fail:
            raise RuntimeError("источник недоступен")
        rng = np.random.default_rng(abs(hash(symbol)) % 2 ** 32)
        base = {"BTCUSD": 60000.0, "ETHUSD": 3000.0, "SOLUSD": 150.0}[symbol]
        n = min(self.bars, (end_ms - start_ms) // 3_600_000)
        out, p = [], base
        for i in range(n):
            t = end_ms - (n - i) * 3_600_000
            if symbol in self.missing and i % 3 == 0:
                continue
            r = rng.normal(0, 0.004)
            o, c = p, p * (1 + r)
            out.append(Candle("gemini", "spot", symbol, "1h", t, o, max(o, c) * 1.001, min(o, c) * 0.999, c,
                              10.0 + rng.random(), (10.0 + rng.random()) * c, True))
            p = c
        return out

    def orderbook(self, owner, symbol):
        self.calls.append(("book", owner, symbol))
        mid = {"BTCUSD": 60000.0, "ETHUSD": 3000.0, "SOLUSD": 150.0}[symbol]
        return SimpleNamespace(bids=[(mid * (1 - 0.0001 * (i + 1)), 2.0) for i in range(50)],
                               asks=[(mid * (1 + 0.0001 * (i + 1)), 2.0) for i in range(50)], received_at=NOW)


class MarketReviewTests(unittest.TestCase):
    def setUp(self):
        self._env = mock.patch.dict(os.environ, {"OWNER_TELEGRAM_IDS": str(OWNER), "SAFETY_MAX_DATA_AGE_SEC": "60"})
        self._env.start()
        self.dir = tempfile.mkdtemp()

    def tearDown(self):
        self._env.stop()
        shutil.rmtree(self.dir, ignore_errors=True)

    def rt(self, provider=None):
        desk = MarketDesk(store_path=os.path.join(self.dir, "private_market.db"), provider=provider or FakeProvider(),
                          clock=lambda: NOW)
        return Runtime(memory=True, clock=lambda: NOW, market_desk=desk), desk

    def run_wf(self, rt, owner=OWNER):
        sub = rt.start("market_review", owner_user_id=owner)
        rt.drain(sleep=lambda s: None)
        return rt.orch.workflow(sub["workflow_id"])

    def test_full_chain_runs_every_agent_in_order_and_reports(self):
        rt, desk = self.rt()
        wf = self.run_wf(rt)
        self.assertEqual(wf["status"], "succeeded", [(t["name"], t["status"], t.get("error")) for t in wf["tasks"]])
        self.assertEqual({t["name"] for t in wf["tasks"]}, set(market_desk.CHAIN))
        for t in wf["tasks"]:                         # каждый агент заявил этот workflow в реестре
            self.assertIn("market_review", rt.registry.get(t["agent_id"]).supported_workflows)
        order = sorted(wf["tasks"], key=lambda t: t["started_ms"] or 0)
        rep = rt.orch.result(wf["workflow_id"], "market_report")
        self.assertEqual(rep["trading_permission"], "none")
        self.assertEqual(rep["validation_verdict"], "pass")
        self.assertEqual(rep["usable_symbols"], ["BTCUSD", "ETHUSD", "SOLUSD"])
        for w in ("покупай", "продавай", "входи", "сигнал"):
            self.assertNotIn(w, rep["text"].lower())
        self.assertIn("не прогноз и не рекомендация", rep["text"])
        self.assertTrue(order)
        val = rt.orch.result(wf["workflow_id"], "market_validation")
        self.assertTrue(all(c["ok"] for c in val["checks"]))
        self.assertTrue(any("пересчитана независимо" in c["check"] for c in val["checks"]))

    def test_non_owner_cannot_start_and_no_data_access(self):
        prov = FakeProvider()
        rt, _ = self.rt(prov)
        for uid in (123, None):
            with self.assertRaises(PermissionError):
                rt.start("market_review", owner_user_id=uid)
        self.assertEqual(prov.calls, [])

    def test_insufficient_data_is_reported_not_concluded(self):
        rt, _ = self.rt(FakeProvider(missing={"SOLUSD"}, fail={"ETHUSD"}))
        wf = self.run_wf(rt)
        self.assertEqual(wf["status"], "succeeded")
        rep = rt.orch.result(wf["workflow_id"], "market_report")
        self.assertEqual(rep["usable_symbols"], ["BTCUSD"])
        miss = {m["symbol"]: m["reason"] for m in rep["missing_data"]}
        self.assertIn("покрытие", miss["SOLUSD"])
        self.assertEqual(miss["ETHUSD"], "нет данных")
        self.assertIn("ETHUSD: данных недостаточно", rep["text"])
        self.assertIn("Корреляции: данных недостаточно", rep["text"])

    def test_too_short_history_gives_insufficient_status(self):
        rt, _ = self.rt(FakeProvider(bars=120))
        wf = self.run_wf(rt)
        rep = rt.orch.result(wf["workflow_id"], "market_report")
        self.assertEqual(rep["usable_symbols"], [])              # 120 из ~1416 свечей — покрытие недостаточно

    def test_store_is_private_and_separate(self):
        rt, desk = self.rt()
        self.run_wf(rt)
        self.assertEqual(desk.store().store_purpose, "private_store")
        from market_data import source_policy as sp
        with self.assertRaises(sp.PolicyDenied):                  # вне личного режима записать нельзя
            desk.store().write([Candle("gemini", "spot", "BTCUSD", "1h", 0, 1, 1, 1, 1, 1, 1, True)], "x")

    def test_events_carry_no_prices(self):
        rt, _ = self.rt()
        wf = self.run_wf(rt)
        from corp.journal import Viewer
        evs = rt.journal.query(Viewer(OWNER, is_owner=True), since=0, limit=1000)["events"]
        mine = [e for e in evs if e.get("workflow_id") == wf["workflow_id"]]
        self.assertTrue(mine)
        blob = repr([e.get("payload") for e in mine])
        self.assertNotIn("60000", blob)
        self.assertNotIn("close", blob)

    def test_mode_off_blocks_workflow(self):
        rt, _ = self.rt()
        with mock.patch.dict(os.environ, {"PRIVATE_MODES_DENY": "private_market_intelligence"}):
            from market_data.rights import ModeDenied
            with self.assertRaises(ModeDenied):
                rt.start("market_review", owner_user_id=OWNER)


class CollectorJournalTests(MarketReviewTests):
    """Приложение берёт свечи из журнала сборщика 24/7 и не дублирует сбор; журнал только читается."""

    def journal(self, *, stale_hours=0, bars=1416):
        from backtest_engine.prospective import CandleJournal
        from corp.market_desk import CollectorJournalReader
        path = os.path.join(self.dir, "forward_journal.db")
        j = CandleJournal(type("S", (), {"path": path})())
        now = int(NOW * 1000)
        end = now - now % 3_600_000 - stale_hours * 3_600_000
        src = FakeProvider(bars=bars)
        for sym in ("BTCUSD", "ETHUSD", "SOLUSD"):
            rows = [[c.open_time, c.open, c.high, c.low, c.close, c.volume, c.open_time + 3_599_999, c.quote_volume]
                    for c in src.candles(OWNER, sym, end - bars * 3_600_000, end)]
            j.append(source="gemini", market="spot", symbol=sym, tf="1h", candles=rows, now_ms=now,
                     policy_check=lambda s, m: True)
        return CollectorJournalReader(path), path

    def rt_with(self, reader, provider):
        desk = MarketDesk(store_path=os.path.join(self.dir, "private_market.db"), provider=provider,
                          clock=lambda: NOW, journal=reader)
        return Runtime(memory=True, clock=lambda: NOW, market_desk=desk), desk

    def test_fresh_journal_replaces_rest_candles_and_stays_unchanged(self):
        import hashlib
        reader, path = self.journal()
        before = hashlib.sha256(open(path, "rb").read()).hexdigest()
        prov = FakeProvider()
        rt, _ = self.rt_with(reader, prov)
        wf = self.run_wf(rt)
        self.assertEqual(wf["status"], "succeeded")
        self.assertFalse([c for c in prov.calls if c[0] == "candles"])          # свечи не запрашивались повторно
        self.assertTrue([c for c in prov.calls if c[0] == "book"])              # стакан — живой, запрашивается
        col = next(t["result"] for t in wf["tasks"] if t["name"] == "collect_market")
        res = col.get("output", col)                                           # обёртка результата задачи
        self.assertEqual({v["origin"] for v in res["symbols"].values()}, {"collector_journal"})
        self.assertEqual(before, hashlib.sha256(open(path, "rb").read()).hexdigest())

    def test_stale_journal_falls_back_to_gemini(self):
        reader, _ = self.journal(stale_hours=3)
        prov = FakeProvider()
        rt, _ = self.rt_with(reader, prov)
        self.assertEqual(self.run_wf(rt)["status"], "succeeded")
        self.assertEqual(len([c for c in prov.calls if c[0] == "candles"]), 3)

    def test_short_journal_with_empty_store_falls_back(self):
        reader, _ = self.journal(bars=48)                                    # двое суток при окне 59 дней
        prov = FakeProvider()
        rt, _ = self.rt_with(reader, prov)
        self.assertEqual(self.run_wf(rt)["status"], "succeeded")
        self.assertEqual(len([c for c in prov.calls if c[0] == "candles"]), 3)

    def test_missing_journal_is_none(self):
        from corp.market_desk import CollectorJournalReader
        r = CollectorJournalReader(os.path.join(self.dir, "nope.db"))
        self.assertIsNone(r.candles("BTCUSD", 0, 10, fresh_until_ms=10))
        self.assertFalse(os.path.exists(os.path.join(self.dir, "nope.db")))   # чтение не создаёт файл


if __name__ == "__main__":
    unittest.main()
