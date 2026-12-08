"""Workflow arbitrage_watch: только владелец, реальная схема наблюдения на подменных стаканах, только сводки."""
from __future__ import annotations

import json
import unittest

from tests.helpers import fresh_env  # noqa: F401

from corp.arbitrage_desk import XEX_SYMBOLS, ArbitrageDesk
from corp.http import Fetcher
from corp.runtime import Runtime
from economics.tri_watch import PAIRS, symbols_needed, to_book
from tests.corp_fixtures import Clock

OWNER = 9002


def _book(venue, sym, mid, hs):
    b, q = (sym[:-3], sym[-3:])
    return to_book(venue, sym, b, q, [(mid - hs, 5.0), (mid - 2 * hs, 5.0)], [(mid + hs, 5.0), (mid + 2 * hs, 5.0)], 0)


def fake_fetchers(owner, fail_xex=False):
    closed = {"n": 0}

    def fx():
        if fail_xex:
            raise ConnectionError("нет сети")
        return {s: {"gemini": _book("gemini", s, 100_000.0, 5.0), "binance_us": _book("binance_us", s, 100_010.0, 1.0)}
                for s in XEX_SYMBOLS}

    def ft():
        mids = {"BTCUSD": 100_000.0, "ETHUSD": 3_000.0, "SOLUSD": 150.0, "LTCUSD": 80.0, "LINKUSD": 15.0,
                "ETHBTC": 0.03, "SOLBTC": 0.0015, "SOLETH": 0.05, "LTCBTC": 0.0008, "LINKBTC": 0.00015,
                "LINKETH": 0.005}
        out = {}
        for s in symbols_needed(PAIRS):
            m = mids[s]
            for q in ("USD", "BTC", "ETH"):
                if s.endswith(q):
                    out[s] = to_book("gemini", s, s[:-len(q)], q, [(m * 0.999, 100.0)], [(m * 1.001, 100.0)], 0)
                    break
        return out
    return fx, ft, lambda: closed.__setitem__("n", closed["n"] + 1)


def rt_with(desk):
    clock = Clock()
    rt = Runtime(memory=True, clock=clock, fetcher=Fetcher(clock=clock, sleep=lambda s: None, opener=None))
    rt.arbitrage = desk
    rt.orch.handlers["market_research.arbitrage_analyst"] = desk.h_watch
    return rt


class ArbitrageWatch(unittest.TestCase):
    def setUp(self):
        fresh_env(OWNER_TELEGRAM_IDS=str(OWNER))

    def test_owner_workflow_summaries_without_prices(self):
        rt = rt_with(ArbitrageDesk(fetchers=fake_fetchers, sleep=lambda s: None))
        wf = rt.start("arbitrage_watch", owner_user_id=OWNER)["workflow_id"]
        rt.drain(sleep=lambda s: None)
        w = rt.orch.workflow(wf)
        self.assertEqual(w["status"], "succeeded")
        r = w["tasks"][0]["result"]
        self.assertEqual(r["status"], "ok")
        self.assertEqual(r["trading_permission"], "none")
        self.assertEqual(r["cross_exchange"]["polls"], 6)
        self.assertEqual(r["triangular"]["polls"], 3)
        # Gemini 1,2% taker — расхождение 10 б.п. не перекрывает комиссии
        self.assertEqual(r["cross_exchange"]["windows"]["windows"], 0)
        self.assertIn("Окон с чистой выгодой", r["text"])
        self.assertNotIn("100000", json.dumps(r))                       # цены не сохраняются

    def test_non_owner_refused_and_network_failure_honest(self):
        rt = rt_with(ArbitrageDesk(fetchers=fake_fetchers, sleep=lambda s: None))
        with self.assertRaises(PermissionError):
            rt.start("arbitrage_watch", owner_user_id=555)
        desk = ArbitrageDesk(fetchers=lambda o: fake_fetchers(o, fail_xex=True), sleep=lambda s: None)
        rt2 = rt_with(desk)
        wf = rt2.start("arbitrage_watch", owner_user_id=OWNER)["workflow_id"]
        rt2.drain(sleep=lambda s: None)
        r = rt2.orch.workflow(wf)["tasks"][0]["result"]
        self.assertEqual(r["status"], "partial")                       # межбиржевые опросы упали, треугольные — нет
        self.assertEqual(r["cross_exchange"]["poll_errors"], 6)


if __name__ == "__main__":
    unittest.main()
