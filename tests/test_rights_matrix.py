"""Матрица прав личной корпорации: неоднозначные режимы выключены, окружение может только сузить."""
from __future__ import annotations

import os
import unittest
from unittest import mock

from tests.helpers import fresh_env  # noqa: F401

from corp import ai_provider
from market_data import rights


class RightsMatrixTests(unittest.TestCase):
    def test_private_modes_on_ambiguous_off(self):
        for k in ("private_research", "private_market_intelligence", "private_paper_trading", "owner_display",
                  "local_agents"):
            self.assertTrue(rights.allowed(k), k)
        for k in ("third_party_ai", "future_proprietary_trading", "commercial_display", "benchmark_or_index"):
            self.assertFalse(rights.allowed(k), k)
            self.assertTrue(rights.MODES[k].needed, k)                      # указано, что нужно для включения
        self.assertFalse(rights.allowed("unknown_mode"))

    def test_env_can_only_narrow(self):
        with mock.patch.dict(os.environ, {"PRIVATE_MODES_DENY": "private_paper_trading"}):
            self.assertFalse(rights.allowed("private_paper_trading"))
            with self.assertRaises(rights.ModeDenied):
                rights.require("private_paper_trading")
        with mock.patch.dict(os.environ, {"PRIVATE_MODES_ENABLE": "third_party_ai", "PRIVATE_MODES_DENY": ""}):
            self.assertFalse(rights.allowed("third_party_ai"))             # включить через окружение нельзя

    def test_licensed_data_never_reaches_third_party_ai(self):
        with self.assertRaises(rights.ModeDenied):
            rights.guard_third_party_ai({"gemini"})
        rights.guard_third_party_ai({"bls", "fed"})                          # официальные открытые — можно

        class Remote:
            name, kind, third_party = "remote-test", "llm", True
            calls = 0

            def available(self):
                return True

            def run(self, task, data):
                Remote.calls += 1
                return {"text": "ok"}
        ai = ai_provider.LimitedAI([Remote()])
        out = ai.run("summarize_report", {"observations": ["x"]}, sources={"gemini"})
        self.assertEqual((out["produced_by"], Remote.calls), ("deterministic", 0))
        out = ai.run("summarize_report", {"observations": ["x"]}, sources={"bls"})
        self.assertEqual((out["produced_by"], Remote.calls), ("remote-test", 1))

    def test_matrix_is_reportable(self):
        m = rights.matrix()
        self.assertEqual(len(m), len(rights.MODES))
        self.assertTrue(all(r["basis"] for r in m))


if __name__ == "__main__":
    unittest.main()
