"""Локальная LLM (необязательная): выключена по умолчанию, только адрес обратной петли, никогда на production,
при любой ошибке — детерминированный результат. Сеть не используется: ответ модели подменяется."""
from __future__ import annotations

import io
import json
import os
import unittest
from unittest import mock

from corp.ai_provider import DeterministicProvider, LimitedAI, OllamaProvider, ProviderUnavailable

ON = {"CORP_LLM_ALLOWED": "1", "CORP_ENV": "dev"}


class FakeResp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def opener(text, seen=None):
    def _open(req, timeout=None):
        if seen is not None:
            seen.append((req.full_url, json.loads(req.data)))
        return FakeResp(json.dumps({"response": text}).encode())
    return _open


class LocalLLM(unittest.TestCase):
    def test_off_by_default(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("CORP_LLM_ALLOWED", None)
            p = OllamaProvider("http://127.0.0.1:11434", "qwen2.5:1.5b")
            self.assertFalse(p.available())
            with self.assertRaises(ProviderUnavailable):
                p.run("summarize_report", {})

    def test_loopback_only_and_never_production(self):
        with mock.patch.dict(os.environ, ON):
            for url in ("http://localhost.evil.com:11434", "https://127.0.0.1:11434", "http://10.0.0.5:11434",
                        "http://user:pw@127.0.0.1:11434", "http://127.0.0.1.nip.io"):
                self.assertFalse(OllamaProvider(url, "m").available(), url)
            for url in ("http://127.0.0.1:11434", "http://localhost:11434", "http://[::1]:11434"):
                self.assertTrue(OllamaProvider(url, "m").available(), url)
            with mock.patch.dict(os.environ, {"CORP_ENV": "production"}):
                self.assertFalse(OllamaProvider("http://127.0.0.1:11434", "m").available())

    def test_summary_through_limited_interface(self):
        seen = []
        with mock.patch.dict(os.environ, ON):
            p = OllamaProvider("http://127.0.0.1:11434", "m", opener=opener("Короткий пересказ фактов.", seen))
            out = LimitedAI([p]).run("summarize_report", {"observations": ["CPI вырос на 0,2%"], "missing_data": [],
                                                          "secret": "не должно уйти"})
        self.assertEqual(out["produced_by"], "ollama")
        self.assertEqual(out["text"], "Короткий пересказ фактов.")
        url, body = seen[0]
        self.assertEqual(url, "http://127.0.0.1:11434/api/generate")
        self.assertIn("CPI вырос", body["prompt"])
        self.assertNotIn("не должно уйти", body["prompt"])                  # только поля из белого списка

    def test_forbidden_or_broken_output_falls_back(self):
        with mock.patch.dict(os.environ, ON):
            for bad in (opener("Покупай сейчас!"), opener(""), opener("x" * 5000)):
                p = OllamaProvider("http://127.0.0.1:11434", "m", opener=bad)
                out = LimitedAI([p]).run("summarize_report", {"observations": ["факт"]})
                self.assertEqual(out["produced_by"], "deterministic")

            def down(req, timeout=None):
                raise OSError("connection refused")
            out = LimitedAI([OllamaProvider("http://127.0.0.1:11434", "m", opener=down)]).run(
                "summarize_report", {"observations": ["факт"]})
            self.assertEqual(out["produced_by"], "deterministic")              # ПК выключен — платформа работает

    def test_deterministic_always_available(self):
        self.assertTrue(DeterministicProvider().available())


if __name__ == "__main__":
    unittest.main()
