"""Аудит сотрудников: полнота, честная классификация, связи из реальных цепочек, синхронность с docs/3d."""
from __future__ import annotations

import json
import unittest
from pathlib import Path

from corp.agent_audit import AUDIT, MERGED, NATURES, REGISTRY_3D_V1, audit, interactions
from corp.registry import AgentRegistry

ROOT = Path(__file__).resolve().parent.parent


class AuditTests(unittest.TestCase):
    def setUp(self):
        self.reg = AgentRegistry(":memory:")
        self.rows = audit(self.reg)

    def test_every_employee_audited_and_ids_stable(self):
        ids = {a["agent_id"] for a in self.reg.all()}
        self.assertEqual(ids, set(AUDIT))
        self.assertTrue(set(REGISTRY_3D_V1) <= ids)                      # ID из 3D v1 не потеряны
        self.assertEqual(len(ids) - len(MERGED), 36)              # +1: сборщик глобальных рынков

    def test_honest_classification(self):
        for r in self.rows:
            self.assertIn(r["nature"], NATURES)
            self.assertFalse(r["is_llm"], r["agent_id"])                  # ни один модуль не называется LLM
            if r["level"] != "working":
                self.assertTrue(r["blocker"], r["agent_id"])              # у неработающих — конкретный блокер
            else:
                self.assertEqual(r["status"], "active")
                self.assertTrue(r["implementation"])

    def test_interactions_from_real_chains(self):
        links = interactions()
        chain = ["market_research.quant_researcher", "strategy_lab.strategy_developer", "strategy_lab.backtesting_engine",
                 "strategy_lab.skeptic", "risk.risk_manager", "risk.portfolio_manager", "risk.paper_execution",
                 "risk.performance_analyst", "finance.financial_controller", "ai_management.ai_coordinator"]
        for a, b in zip(chain, chain[1:]):
            self.assertIn(b, links[a]["to"], f"{a} → {b}")
        self.assertIn("market_research.quant_researcher", links["market_research.market_scanner"]["to"]
                      + links["intelligence.regime_analyst"]["to"])

    def test_kit_registry_v2_is_current(self):
        kit = json.loads((ROOT / "docs" / "3d" / "registry_v2.json").read_text(encoding="utf-8"))
        self.assertEqual({e["agent_id"] for e in kit["employees"]}, {r["agent_id"] for r in self.rows},
                         "registry_v2.json устарел: python scripts/build_3d_kit.py")
        self.assertEqual(kit["summary"]["roles"], 36)
        self.assertEqual(kit["summary"]["llm_agents"], 0)
        by = {e["agent_id"]: e for e in kit["employees"]}
        self.assertEqual(by["market_research.strategy_researcher"]["merged_into"], "market_research.quant_researcher")
        self.assertEqual(by["market_research.strategy_researcher"]["desk"], "vacancy")


if __name__ == "__main__":
    unittest.main()
