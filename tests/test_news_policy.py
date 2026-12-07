"""Source Policy для новостных лент (Phase 07, решение владельца 2026-12-07).

Проверяется РЕАЛЬНАЯ политика:
- CoinDesk и Cointelegraph отключены: ни одного сетевого запроса, пустой результат;
- сайт отдаёт 451 policy_disabled со статусом и обычными ссылками на официальные сайты, без материалов;
- клиент после запрета больше не запрашивает ленту и очищает показанные ранее материалы;
- бот и бриф показывают понятный статус; окружение не может включить ленту;
- модуль сохранён: после изменения политики (разрешение) лента снова работает.
"""
from __future__ import annotations

import os
import unittest
from pathlib import Path
from unittest import mock

from agents.coordinator_agent import pipeline
from agents.news_agent import get_crypto_news, get_news_for_symbol, news_status
from agents.news_agent import news as news_mod
from bot.formatting import format_brief, format_news
from core import data_policy
from tests.test_http import HttpBase

ROOT = Path(__file__).resolve().parents[1]


class _NoNetwork:
    def __init__(self, *a, **kw):
        raise AssertionError("сетевой запрос к отключённой новостной ленте")


def _enabled(source: str, host: str) -> data_policy.Policy:
    return data_policy.Policy(source=source, status="approved", permissions=frozenset({"collect", "display"}),
                              hosts=(host,), markets=frozenset({"news"}), basis="тест", reviewed="тест")


class NewsPolicyUnit(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._env = os.environ.pop("DATA_POLICY_DENY", None)

    def tearDown(self):
        os.environ.pop("DATA_POLICY_DENY", None)
        if self._env is not None:
            os.environ["DATA_POLICY_DENY"] = self._env

    def test_feeds_disabled_by_default(self):
        for src in ("coindesk", "cointelegraph"):
            self.assertFalse(data_policy.news_allowed(src), src)
            for pu in data_policy.PURPOSES:                    # даже диагностика оператора не запрашивает ленту
                self.assertFalse(data_policy.allowed(src, pu, "news"), (src, pu))
        st = news_status()
        self.assertFalse(st["enabled"])
        self.assertEqual(st["message"], data_policy.NEWS_MESSAGE)
        self.assertEqual({l["url"] for l in st["links"]},
                         {"https://www.coindesk.com/", "https://cointelegraph.com/"})

    def test_env_cannot_enable(self):
        os.environ["DATA_POLICY_DENY"] = ""
        self.assertFalse(news_status()["enabled"])
        os.environ["DATA_POLICY_DENY"] = "coindesk:none"
        self.assertFalse(data_policy.news_allowed("coindesk"))

    async def test_no_network_when_disabled(self):
        with mock.patch.object(news_mod.aiohttp, "ClientSession", _NoNetwork):
            self.assertEqual(await get_crypto_news(10), [])
            self.assertEqual(await get_news_for_symbol("BTCUSDT", 5), [])
            self.assertIsNone(await news_mod._fetch_raw(news_mod.FEEDS[0][1], "coindesk"))

    async def test_module_kept_and_reenabled_only_by_policy(self):
        calls = []

        async def fake_fetch(url, source):
            calls.append(source)
            return None

        with mock.patch.object(news_mod, "_fetch_raw", fake_fetch):
            with data_policy.override(_enabled("coindesk", "https://www.coindesk.com")):
                self.assertTrue(news_status()["enabled"])
                self.assertEqual(await get_crypto_news(5), [])
            self.assertEqual(calls, ["coindesk"])           # только разрешённая лента
            # запрет по окружению сильнее разрешения
            os.environ["DATA_POLICY_DENY"] = "coindesk:display"
            with data_policy.override(_enabled("coindesk", "https://www.coindesk.com")):
                self.assertFalse(news_status()["enabled"])
                await get_crypto_news(5)
            self.assertEqual(calls, ["coindesk"])

    def test_wrong_host_never_allowed(self):
        with data_policy.override(_enabled("coindesk", "https://www.coindesk.com")):
            self.assertFalse(data_policy.news_allowed("coindesk", host="https://evil.example"))
            self.assertTrue(data_policy.news_allowed("coindesk", host="https://www.coindesk.com"))

    def test_bot_and_brief_texts(self):
        text = format_news([], news_status())
        self.assertIn("временно отключена", text)
        self.assertIn("https://www.coindesk.com/", text)
        brief = format_brief({"generated_at": "2026-12-07T00:00:00+00:00", "timeframe": "1h", "market_summary": "x",
                              "news": [], "news_disabled": True, "ideas": [], "filtered_out": []})
        self.assertIn("Новости: лента временно отключена", brief)
        for word in ("покупай", "продавай", "входи", "сигнал"):
            self.assertNotIn(word, (text + data_policy.NEWS_MESSAGE).lower())

    async def test_brief_does_not_request_news(self):
        async def boom(n):
            raise AssertionError("бриф запросил отключённую ленту")

        async def no_scan(tf, n):
            return []

        with mock.patch.object(pipeline, "get_crypto_news", boom), mock.patch.object(pipeline, "scan", no_scan):
            brief = await pipeline.build_brief(top=1)
        self.assertEqual(brief["news"], [])
        self.assertTrue(brief["news_disabled"])


class NewsPolicyHttp(HttpBase):
    async def test_api_news_451_without_materials(self):
        with mock.patch.object(news_mod.aiohttp, "ClientSession", _NoNetwork):
            for path in ("/api/news", "/api/news?limit=10", "/api/news?symbol=BTCUSDT&limit=6"):
                r = await self.client.get(path)
                body = await r.json()
                self.assertEqual(r.status, 451, path)
                self.assertTrue(body["policy_disabled"] and body["permanent"], path)
                self.assertFalse(body["ok"])
                self.assertEqual(body["news"], [])
                self.assertEqual(body["error"], data_policy.NEWS_MESSAGE)
                self.assertEqual(len(body["links"]), 2)

    def test_index_blocks_and_clears_news(self):
        html = (ROOT / "miniapp" / "index.html").read_text(encoding="utf-8")
        strip = html[html.index("async function loadNewsStrip(){"):html.index("async function loadMarketIndex")]
        self.assertLess(strip.index("if(NEWS_BLOCKED)"), strip.index("await J('/api/news"))   # без повторов
        self.assertIn("if(d.policy_disabled){ newsBlock(d); return; }", strip)
        step = html[html.index("async function stepNews(){"):html.index("async function stepTimeMachine")]
        self.assertLess(step.index("if(NEWS_BLOCKED)"), step.index("await J(`/api/news"))
        self.assertIn("newsBlock(d)", step)
        block = html[html.index("function newsBlock(d){"):html.index("async function loadNewsStrip")]
        self.assertIn("s.innerHTML=newsBlockedHtml()", block)          # прежние материалы заменяются статусом
        self.assertEqual(html.count("NEWS_BLOCKED=false"), 1)          # только объявление: запрет не снимается


if __name__ == "__main__":
    unittest.main()
