"""Alpha Discovery Lab: база знаний, регистрация до теста, ограничения, отсутствие доступа к торговле."""
from __future__ import annotations

import inspect
import tempfile
import unittest
from pathlib import Path

from brokers.mt5.research import discovery as D
from brokers.mt5.research import protocol as PR
from brokers.mt5.research.costs import FX
from strategy_lab.registry import Registry
from tests.test_mt5_research import make_hist

CAT = (D.Hypothesis("donchian_breakout|4h", "donchian_breakout", "4h", "пробой канала", 1),
       D.Hypothesis("momentum|4h", "momentum", "4h", "импульс", 2),
       D.Hypothesis("carry|1d", "carry", "1d", "carry", 3, needs_data="нет истории свопов"))


class Discovery(unittest.TestCase):
    def setUp(self):
        self.h = make_hist(n=4000)
        self.d = tempfile.TemporaryDirectory()
        self.reg = Registry(Path(self.d.name) / "lab.db")
        self.cache = {"4h": PR.Data(self.h, "4h", ["EURUSD", "GBPUSD"], fx=FX({}))}

    def tearDown(self):
        self.d.cleanup()

    def test_cycle_registers_before_test_and_respects_knowledge(self):
        out = D.run_cycle(self.reg, self.h, catalog=CAT, budget=D.Budget(max_studies=1), data_cache=self.cache)
        self.assertEqual(len(out["tested"]), 1)
        self.assertEqual(out["remaining"], ["momentum|4h"])                     # бюджет: одно исследование
        log = [x for x in self.reg.catalog()]
        first = self.reg.catalog_item("donchian_breakout|4h")
        self.assertIn(first["status"], ("tested", "rejected", "promising"))
        self.assertEqual(self.reg.catalog_item("carry|1d")["status"], "blocked_data")
        self.assertTrue(any(k["key"] == "carry|1d" for k in out["skipped"]))
        self.assertTrue(log)
        # второй цикл: уже исследованное не повторяется, берётся следующее
        out2 = D.run_cycle(self.reg, self.h, catalog=CAT, budget=D.Budget(max_studies=3), data_cache=self.cache)
        self.assertEqual([t["family"] for t in out2["tested"]], ["momentum"])
        self.assertTrue(any(k["key"] == "donchian_breakout|4h" for k in out2["skipped"]))
        # третий: нечего тестировать — бесконечного перебора нет
        out3 = D.run_cycle(self.reg, self.h, catalog=CAT, data_cache=self.cache)
        self.assertEqual(out3["tested"], [])

    def test_rejected_needs_justification(self):
        self.reg.catalog_upsert("momentum|4h", family="momentum", tf="4h", rationale="r", status="rejected",
                                source="t", actor="t")
        todo, skipped = D.select(self.reg, CAT)
        self.assertNotIn("momentum|4h", [h.key for h in todo])
        todo2, _ = D.select(self.reg, CAT, justification={"momentum|4h": "новый вариант с фильтром режима"})
        self.assertIn("momentum|4h", [h.key for h in todo2])

    def test_budget_stops_on_time(self):
        b = D.Budget(max_seconds=0)
        b.started -= 10
        out = D.run_cycle(self.reg, self.h, catalog=CAT, budget=b, data_cache=self.cache)
        self.assertEqual(out["tested"], [])
        self.assertIn("лимит времени", out["stopped"])

    def test_no_access_to_trading_permissions_or_limits(self):
        src = inspect.getsource(D)
        for banned in ("desk", "activation", "set_trading_permission", "allowed_login", "BROKER_MODE",
                       "order_send", "limits", "grant"):
            self.assertNotIn(banned, src.replace("лимит", ""), banned)

    def test_catalog_grids_are_bounded_and_rationale_present(self):
        for h in D.CATALOG:
            self.assertTrue(h.rationale)
        todo, skipped = D.select(self.reg)
        for h in todo:
            fam = PR._family(h.family)
            self.assertLessEqual(len(PR.FAM.combos(fam)), D.MAX_GRID)


if __name__ == "__main__":
    unittest.main()
