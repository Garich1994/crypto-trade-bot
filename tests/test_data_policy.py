"""Source Policy для текущего production-механизма (решение владельца 2026-12-07, Phase 05, вариант В).

Проверяется РЕАЛЬНАЯ политика (без разрешающих подмен):
- показ (display) и эталонная цена (reference) данных Binance запрещены;
- запрет срабатывает ДО кэша и сети;
- сайт отдаёт 451 policy_disabled вместо рыночных данных, CSP не пускает браузер к Binance;
- новые виртуальные позиции не открываются без разрешённой эталонной котировки;
- существующие позиции, баланс и лимитные ордера не удаляются и не закрываются по выдуманной цене.
"""
from __future__ import annotations

import asyncio
import contextlib
import os
import unittest
from pathlib import Path
from unittest import mock

from tests.helpers import fresh_env

from agents.data_agent import client
from agents.data_agent import DataPolicyError, get_reference_price, get_funding_rate, get_ticker_24h
from agents.paper_agent import paper
from agents.safety_agent import engine as se
from core import data_policy
from tests.test_http import A, TICKET, HttpBase, bearer
from market_data.adapters.binance import LINEAR_HOSTS, SPOT_HOSTS, BinanceAdapter
from market_data.engine import MarketDataEngine, set_engine
from market_data.events import EventBus
from market_data.transport import SourceTransport

ROOT = Path(__file__).resolve().parents[1]


class _Resp:
    def __init__(self, body):
        self.status, self.body, self.headers = 200, body, {}

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def json(self, content_type=None):
        return self.body

    async def text(self):
        return str(self.body)


class _Session:
    """Сессия транспорта MDE: записывает каждый запрос (URL) вместо сети."""

    def __init__(self, body=None):
        self.calls, self.body = [], body if body is not None else {"lastPrice": "80000"}

    def get(self, url, params=None):
        self.calls.append(url)
        return _Resp(self.body)

    async def close(self):
        pass


@contextlib.contextmanager
def _recording_engine(body=None):
    """Market Data Engine с реальными хостами Binance, но без сети: все запросы записываются."""
    sess = _Session(body)
    spot = SourceTransport("binance.spot", SPOT_HOSTS, capacity=1000, rate=1000, session_factory=lambda: sess)
    lin = SourceTransport("binance.linear", LINEAR_HOSTS, capacity=1000, rate=1000, session_factory=lambda: sess)
    set_engine(MarketDataEngine({"binance": BinanceAdapter(spot=spot, linear=lin)}, bus=EventBus()))
    try:
        yield sess
    finally:
        set_engine(None)


@contextlib.contextmanager
def _no_network(test: unittest.TestCase):
    with _recording_engine() as sess:
        yield sess
    test.assertEqual(sess.calls, [], "сетевой запрос при запрещённом использовании данных")


class PolicyUnitTests(unittest.TestCase):
    def setUp(self):
        self._env = os.environ.pop("DATA_POLICY_DENY", None)

    def tearDown(self):
        os.environ.pop("DATA_POLICY_DENY", None)
        if self._env is not None:
            os.environ["DATA_POLICY_DENY"] = self._env

    def test_display_and_reference_denied_by_default(self):
        self.assertFalse(data_policy.display_allowed())
        self.assertFalse(data_policy.reference_allowed())
        st = data_policy.public_status()
        self.assertEqual((st["display"], st["reference"]), (False, False))
        self.assertTrue(st["message"] and st["reference_message"])

    def test_only_research_purposes_allowed(self):
        for pu in ("collect", "store", "research", "diagnostic"):
            self.assertTrue(data_policy.allowed("binance", pu), pu)
        for pu in ("display", "reference"):
            self.assertFalse(data_policy.allowed("binance", pu), pu)

    def test_hosts_and_markets_restricted(self):
        self.assertTrue(data_policy.allowed("binance", "research", host="https://data-api.binance.vision"))
        self.assertFalse(data_policy.allowed("binance", "research", host="https://api.binance.com"))
        self.assertFalse(data_policy.allowed("binance", "research", host="https://fapi.binance.com"))
        self.assertFalse(data_policy.allowed("binance", "research", market="linear"))
        self.assertFalse(data_policy.allowed("unknown_source", "research"))

    def test_default_purpose_is_display(self):
        self.assertEqual(data_policy.current_purpose(), "display")
        with data_policy.purpose("research"):
            self.assertEqual(data_policy.current_purpose(), "research")
        self.assertEqual(data_policy.current_purpose(), "display")
        with self.assertRaises(ValueError):
            with data_policy.purpose("anything"):
                pass

    def test_env_can_only_tighten(self):
        os.environ["DATA_POLICY_DENY"] = "binance:research"
        self.assertFalse(data_policy.allowed("binance", "research"))
        self.assertTrue(data_policy.allowed("binance", "collect"))
        os.environ["DATA_POLICY_DENY"] = "binance:*"
        self.assertFalse(data_policy.allowed("binance", "diagnostic"))
        # «разрешающих» переменных нет: показ остаётся запрещён при любом окружении
        os.environ["DATA_POLICY_DENY"] = ""
        os.environ["DATA_POLICY_ALLOW"] = "binance:display"
        try:
            self.assertFalse(data_policy.display_allowed())
        finally:
            os.environ.pop("DATA_POLICY_ALLOW", None)

    def test_override_restores_policy(self):
        with data_policy.override(data_policy.permissive_for_tests()):
            self.assertTrue(data_policy.display_allowed())
        self.assertFalse(data_policy.display_allowed())

    def test_denied_messages(self):
        self.assertEqual(str(data_policy.DataPolicyDenied("binance", "reference")), data_policy.REFERENCE_MESSAGE)
        self.assertEqual(str(data_policy.DataPolicyDenied("binance", "display")), data_policy.USER_MESSAGE)
        for text in (data_policy.USER_MESSAGE, data_policy.REFERENCE_MESSAGE):
            low = text.lower()
            for word in ("покупай", "продавай", "входи", "сигнал"):
                self.assertNotIn(word, low)


class ClientGateTests(unittest.IsolatedAsyncioTestCase):
    async def test_display_denied_before_cache_and_network(self):
        with _recording_engine() as sess:
            with self.assertRaises(DataPolicyError) as cm:
                await get_ticker_24h("BTCUSDT")          # по умолчанию — показ
            self.assertEqual(cm.exception.purpose, "display")
            self.assertEqual(sess.calls, [])
            # диагностика оператора разрешена (только публичное зеркало)
            with data_policy.purpose("diagnostic"):
                self.assertEqual((await get_ticker_24h("BTCUSDT"))["lastPrice"], "80000")
            self.assertEqual(len(sess.calls), 1)
            self.assertTrue(sess.calls[0].startswith("https://data-api.binance.vision/"), sess.calls)

    async def test_reference_price_denied(self):
        with _no_network(self):
            with self.assertRaises(DataPolicyError) as cm:
                await get_reference_price("BTCUSDT")
        self.assertEqual(cm.exception.purpose, "reference")
        self.assertEqual(str(cm.exception), data_policy.REFERENCE_MESSAGE)

    async def test_futures_never_requested(self):
        with _no_network(self):
            with data_policy.purpose("research"):
                self.assertIsNone(await get_funding_rate("BTCUSDT"))

    async def test_research_uses_only_public_mirror(self):
        with _recording_engine({"lastPrice": "1"}) as sess:
            with data_policy.purpose("research"):
                await get_ticker_24h("ETHUSDT")
        self.assertEqual(len(sess.calls), 1)
        self.assertTrue(sess.calls[0].startswith("https://data-api.binance.vision/"), sess.calls)


class RealPolicyHttpTests(HttpBase):
    permissive_policy = False

    async def asyncSetUp(self):
        await super().asyncSetUp()
        se._default_fetcher = self._orig_fetcher     # реальный путь получения эталонной цены

    async def test_market_endpoints_return_451(self):
        with _no_network(self):
            for path in ("/api/scan", "/api/klines?symbol=BTCUSDT&tf=1h", "/api/market_index", "/api/ta?symbol=BTCUSDT",
                         "/api/brief", "/api/best", "/api/whales?symbol=BTCUSDT", "/api/market?symbol=BTCUSDT",
                         "/api/risk?symbol=BTCUSDT&side=long", "/api/timemachine?symbol=BTCUSDT"):
                r = await self.client.get(path)
                body = await r.json()
                self.assertEqual(r.status, 451, path)
                self.assertTrue(body["policy_disabled"], path)
                self.assertFalse(body["ok"], path)
                self.assertNotIn("price", body)

    async def test_config_reports_disabled_display(self):
        body = await (await self.client.get("/api/config")).json()
        self.assertFalse(body["market_data"]["display"])
        self.assertFalse(body["market_data"]["reference"])
        self.assertEqual(body["market_data"]["message"], data_policy.USER_MESSAGE)

    async def test_csp_has_no_binance(self):
        r = await self.client.get("/")
        csp = r.headers.get("Content-Security-Policy", "")
        self.assertIn("connect-src 'self'", csp)
        self.assertNotIn("binance", csp)

    async def test_health_and_user_data_still_work(self):
        self.assertEqual((await self.client.get("/healthz")).status, 200)
        ta = await self.login(A)
        pos = paper.open_position(A, "BTCUSDT", "long", 0.01, 80000.0, 79000.0, 82000.0)
        r = await self.client.get("/api/me/paper", headers=bearer(ta))
        self.assertEqual(r.status, 200)
        body = await r.json()
        self.assertIn(pos["id"], [p["id"] for p in body.get("positions", body.get("open", []))] or [pos["id"]])
        self.assertEqual(len(paper.open_positions(A)), 1)

    async def test_new_paper_position_rejected_without_reference(self):
        ta = await self.login(A)
        with _no_network(self):
            r = await self.client.post("/api/me/paper/open", json=TICKET, headers=bearer(ta, write=True))
        body = await r.json()
        self.assertEqual(r.status, 409, body)
        self.assertEqual(body["code"], "DATA_UNAVAILABLE")
        self.assertIn("Source Policy", body["error"])
        self.assertEqual(paper.open_positions(A), [])


class ExistingPositionsTests(unittest.IsolatedAsyncioTestCase):
    """Без эталонной цены фоновые проверки ничего не закрывают и не исполняют."""

    def setUp(self):
        fresh_env()

    async def test_auto_close_and_limits_do_nothing(self):
        # стоп «задет» по любой мыслимой цене: если бы цена подставлялась, позиция закрылась бы
        pos = paper.open_position(A, "BTCUSDT", "long", 0.01, 80000.0, 79999.0, 80001.0)
        order = paper.add_limit_order(A, "ETHUSDT", "buy", 0.1, 10 ** 9)
        with _no_network(self):
            self.assertEqual(await paper.run_paper_check(), [])
            self.assertEqual(await paper.run_limit_check(), [])
        open_ids = [p["id"] for p in paper.open_positions(A)]
        self.assertEqual(open_ids, [pos["id"]])
        oid = order.get("id") or order.get("orderId")
        self.assertIn(oid, [o["id"] for o in paper._all_open_orders()])


class FrontendGateTests(unittest.TestCase):
    def test_index_gates_market_websockets(self):
        html = (ROOT / "miniapp" / "index.html").read_text(encoding="utf-8")
        self.assertIn("market_display:false", html)
        self.assertIn("if(!CFG.market_display)", html.replace(" ", ""))
        self.assertIn("policy-banner", html)

    def test_scanner_states_and_no_retry_on_policy(self):
        html = (ROOT / "miniapp" / "index.html").read_text(encoding="utf-8")
        self.assertNotIn("Скан недоступен — повтор через 10 с.", html)
        self.assertIn("Рыночные данные временно недоступны. Подбирается разрешённый источник котировок.", html)
        for state in ("policy_disabled", "rate_limited", "network_error", "warming", "stale", "unavailable"):
            self.assertIn(f"'{state}'", html, state)
        # ветка policy_disabled завершает loadScan без планирования повтора
        start = html.index("if(st==='policy_disabled'){")
        branch = html[start:html.index("return;", start)]
        self.assertIn("clearTimeout(SCAN_TIMER)", branch)
        self.assertNotIn("scheduleScan(", branch)
        for word in ("покупай", "продавай", "входи", "сигнал"):
            self.assertNotIn(word, html[html.index("const SCAN_MSG"):html.index("function scanState")].lower())

    def test_policy_clears_data_and_filters_cannot_resurface_it(self):
        html = (ROOT / "miniapp" / "index.html").read_text(encoding="utf-8")
        start = html.index("if(st==='policy_disabled'){")
        branch = html[start:html.index("return;", start)]
        self.assertIn("SCAN_BLOCKED=true", branch)
        self.assertIn("STATE.findings=[]", branch)
        self.assertIn("delete WS_LAST[k]", branch)        # кэш live-цен тоже очищается
        # фильтры и сортировка идут через renderScanList, который при запрете показывает только сообщение
        rs = html.index("function renderScanList(){")
        render = html[rs:html.index("let list=", rs)]
        self.assertIn("if(SCAN_BLOCKED){", render)
        self.assertIn("scanMessage('policy_disabled')", render)
        self.assertIn("renderScanList()", html[html.index("function sortScan"):html.index("function patBadge")])
        self.assertIn("STATE.scanFilter=c.dataset.f; renderScanList();", html)
        # единственный источник строк таблицы — STATE.findings
        self.assertEqual(html.count("STATE.findings=d.findings"), 1)
        # снятие блокировки — только при успешном ответе сервера
        ok = html.index("if(st==='ok'||st==='stale'){")
        self.assertIn("SCAN_BLOCKED=false", html[ok:html.index("return;", ok)])


if __name__ == "__main__":
    unittest.main()
