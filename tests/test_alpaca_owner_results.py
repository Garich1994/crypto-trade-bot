"""Alpaca на панели владельца: «Alpaca Paper (внешняя демо-торговля)» и «Alpaca Shadow (виртуально)» раздельно.

Подменный Alpaca и временные каталоги: без сети, без ключей, без заявок. Проверяется: снимок paper-счёта только
чтением и без номера счёта/идентификаторов; нет ключей — «нет данных» без исключения и без сети; результат
технической проверки; итоги стратегий; книги теневого отдела; выгрузка в сводку без запрещённых полей и цен; размер.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from brokers.alpaca import owner_results as ALP
from brokers.alpaca import shadow_desk as SD
from brokers.alpaca.http import AlpacaHTTP, RateLimiter
from brokers.alpaca.paper import PaperDecision, PaperLedger
from brokers.mt5 import sync as SY
from brokers.mt5.research import summary
from tests.fake_alpaca import FakeAlpaca
from tests.fake_alpaca_market import FakeMarket, at, sessions
from tests.test_mt5_owner_results import Fixture

ROOT = Path(__file__).resolve().parent.parent
STAMP = "20261209-162850"


def http_for(transport) -> AlpacaHTTP:
    return AlpacaHTTP("test-key", "test-secret", transport=transport, limiter=RateLimiter(10**6))


class WithHistory:
    """FakeAlpaca + история средств счёта (portfolio/history)."""

    def __init__(self, fa: FakeAlpaca, equity: list):
        self.fa, self.equity = fa, equity

    def __call__(self, method, url, **kw):
        if url.endswith("/v2/account/portfolio/history"):
            self.fa.calls.append((method, url))
            return 200, {"equity": self.equity, "timestamp": [1796688000 + 86400 * i for i in range(len(self.equity))],
                         "profit_loss": [0] * len(self.equity), "base_value": 100000, "timeframe": "1D"}
        return self.fa(method, url, **kw)


def write_techtest(d: Path) -> None:
    d.mkdir(parents=True, exist_ok=True)
    names = ("preflight", "open_with_stops", "duplicate_blocked", "restart_recovery", "close_reconciled",
             "emergency_stop", "no_leftovers")
    checks = [{"name": n, "ok": True, "detail": ({"gross_pnl_usd": -0.06, "fees_usd": 0.0, "state": "closed"}
                                                 if n == "close_reconciled" else {"entry": 600.05, "risk": "x"})}
              for n in names]
    (d / f"techtest-{STAMP}.json").write_text(json.dumps(
        {"contour": "alpaca_paper_techtest", "symbol": "SPY", "stamp": STAMP, "checks": checks, "passed": True,
         "real_money": False, "latency_open_s": 3.243, "latency_close_s": 4.997}), encoding="utf-8")
    led = PaperLedger(d / "tech_exec.db")
    for n, (en, ex) in enumerate(((600.05, 599.99), (600.0, 600.03)), 1):
        did = f"tech_exec:SPY:{STAMP}:{n}"
        led.insert(PaperDecision(did, "SPY", "buy", 1, 597.0, 606.0, "tech_exec", "техпроверка"), {})
        led.update(did, state="closed", entry_price=en, exit_price=ex, exit_reason="manual")
    led.insert(PaperDecision("tech_exec:SPY:20261101-000000:1", "SPY", "buy", 1, 597.0, 606.0, "tech_exec", "x"), {})
    led._con.close()                                  # Windows: открытый файл не даёт удалить временный каталог


def shadow_journal(alpaca_dir: Path) -> None:
    m = FakeMarket(sessions("2026-11-02", "2026-12-31"))
    j = SD.ShadowJournal(alpaca_dir / "shadow_desk.db", clock=m.clock)
    try:
        d = SD.ShadowDesk(SD.MarketSource(m.http(), env={}, clock=m.clock), j, env={}, clock=m.clock)
        for day in ("2026-11-30", "2026-12-01"):
            m.now = at(day, 22, 30)
            d.run_once()
    finally:
        j.close()


class PaperSnapshot(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name) / "alpaca"

    def tearDown(self):
        self.tmp.cleanup()

    def test_read_only_redacted_with_day_change_and_drawdown(self):
        fa = FakeAlpaca()
        fa.acc.update(equity="100250.5", last_equity="100000", cash="99000")
        fa.move("SPY", 1)
        fa._order(symbol="SPY", qty="1", side="buy", type="limit", client_order_id="cp-x", status="new")
        snap = ALP.refresh_paper_snapshot(http_for(WithHistory(fa, [None, 100000, 101000, 99990, 100250.5])), self.dir,
                                          env={}, clock=lambda: 1796850000)
        self.assertEqual(snap["status"], "ok")
        self.assertEqual((snap["equity_usd"], snap["cash_usd"], snap["day_change_usd"]), (100250.5, 99000.0, 250.5))
        self.assertEqual(snap["day_change_pct"], 0.2505)
        self.assertEqual((snap["positions_open"], snap["orders_open"], snap["account_status"]), (1, 1, "ACTIVE"))
        self.assertEqual(snap["history"]["max_drawdown_pct"], round((101000 - 99990) / 101000 * 100, 4))
        self.assertEqual(snap["history"]["points"], 4)
        txt = (self.dir / ALP.SNAPSHOT).read_text(encoding="utf-8")
        self.assertNotIn("PA0000000", txt)
        self.assertNotIn('"id"', txt)
        self.assertNotIn("account_number", txt)
        self.assertEqual(fa.posts, [])
        self.assertTrue(all(m == "GET" for m, _ in fa.calls))

    def test_unavailable_and_no_history_are_honest(self):
        fa = FakeAlpaca()
        snap = ALP.refresh_paper_snapshot(http_for(fa), self.dir, env={})
        self.assertEqual(snap["history"]["status"], "unavailable")

        def down(method, url, **kw):
            from brokers.alpaca.http import AlpacaNetworkError
            raise AlpacaNetworkError("TimeoutError")
        snap = ALP.refresh_paper_snapshot(http_for(down), self.dir, env={})
        self.assertEqual(snap["status"], "unavailable")
        self.assertNotIn("equity_usd", snap)

    def test_no_keys_no_network_no_crash(self):
        env = {k: v for k, v in os.environ.items() if not k.startswith("ALPACA_")}
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch("scripts.alpaca_probe.default_env_file", return_value=Path(self.tmp.name) / "none.env"), \
                mock.patch("brokers.alpaca.http.AlpacaHTTP", side_effect=AssertionError("сеть без ключей")):
            snap = ALP.refresh_from_private(Path(self.tmp.name))
        self.assertEqual(snap["status"], "no_keys")
        v = ALP.paper_view(Path(self.tmp.name), env={})
        self.assertEqual(v["balance"]["status"], "no_keys")
        self.assertEqual(v["execution"], "not_activated")

    def test_live_mode_refused(self):
        from brokers.guards import GuardDenied
        with self.assertRaises(GuardDenied):
            ALP.refresh_paper_snapshot(http_for(FakeAlpaca()), self.dir, env={"BROKER_MODE": "live"})


class PaperView(unittest.TestCase):
    def test_techtest_strategies_freshness(self):
        with tempfile.TemporaryDirectory() as t:
            root = Path(t)
            write_techtest(root / "alpaca")
            (root / "alpaca" / ALP.SNAPSHOT).write_text(json.dumps({"fetched_at": "2026-12-09T20:00:00Z",
                                                                    "status": "ok", "equity_usd": 1.0}), "utf-8")
            v = ALP.paper_view(root, now=1796850000 + 7200, env={})
            tt = v["techtest"]
            self.assertEqual((tt["status"], tt["checks_ok"], tt["checks_total"], tt["symbol"]), ("passed", 7, 7, "SPY"))
            self.assertEqual((tt["close_check_gross_usd"], tt["fees_usd"], tt["tech_trades"]), (-0.06, 0.0, 2))
            self.assertEqual(tt["tech_trades_gross_usd"], round(-0.06 + 0.03, 2))
            self.assertEqual(tt["ran_at"], "2026-12-09T16:28:50Z")
            self.assertEqual(v["strategies"]["status"], "not_activated")
            self.assertTrue(v["stale"], "снимок счёта старше часа — данные устарели")
            self.assertEqual(v["contour"], "alpaca_paper")
            self.assertNotIn("600.05", json.dumps(v), "цены технических сделок не выгружаются")

    def test_strategy_ledger_excludes_tech_trades(self):
        with tempfile.TemporaryDirectory() as t:
            led = PaperLedger(Path(t) / "alpaca_paper.db")
            for did, strat, en, ex in (("a1", "etf_mom", 100.0, 103.0), ("a2", "etf_mom", 100.0, 99.0),
                                       ("tech_exec:SPY:x:1", "tech_exec", 600.0, 500.0)):
                led.insert(PaperDecision(did, "SPY", "buy", 2, 95.0, 110.0, strat, "r"), {})
                led.update(did, state="closed", entry_price=en, exit_price=ex)
            led.insert(PaperDecision("a3", "QQQ", "buy", 1, 95.0, 110.0, "etf_mom", "r"), {})
            led.update("a3", state="open", entry_price=100.0)
            led._con.close()
            v = ALP.strategies_view(Path(t) / "alpaca_paper.db")
        (s,) = v["by_strategy"]
        self.assertEqual((s["strategy"], s["trades"], s["wins"], s["losses"], s["open_positions"]), ("etf_mom", 2, 1, 1, 1))
        self.assertEqual((s["net_usd"], s["win_rate"], s["profit_factor"]), (4.0, 0.5, 3.0))


class ShadowView(unittest.TestCase):
    def test_books_and_freshness(self):
        with tempfile.TemporaryDirectory() as t:
            d = Path(t) / "alpaca"
            self.assertEqual(ALP.shadow_view(d / "shadow_desk.db")["status"], "no_journal")
            shadow_journal(d)
            v = ALP.shadow_view(d / "shadow_desk.db", now=at("2026-12-02", 1))
        self.assertEqual((v["status"], v["virtual"], v["contour"]), ("ok", True, "alpaca_shadow"))
        (b,) = v["books"]
        self.assertEqual((b["strategy_id"], b["kind"], b["open_total"]), ("control_ew_etf", "control", 3))
        self.assertEqual([x["code"] for x in b["rebalances"][0]["blockers"]],
                         ["max_open_positions", "max_position_pct", "max_position_usd"])
        self.assertFalse(v["stale"])
        self.assertEqual(v["limits"]["max_position_usd"], 1000.0)
        self.assertEqual([x["code"] for x in v["paper_transfer_blockers"]], ["stop_required", "risk_to_stop_undefined"])


class Export(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.f = Fixture(Path(self.tmp.name))

    def tearDown(self):
        self.f.close()
        self.tmp.cleanup()

    def test_sections_separate_no_forbidden_keys_no_prices_small(self):
        F = self.f
        F.status()
        ad = Path(self.tmp.name) / "alpaca"
        write_techtest(ad)
        shadow_journal(ad)
        fa = FakeAlpaca()
        fa.move("SPY", 1)
        ALP.refresh_paper_snapshot(http_for(fa), ad, env={})
        sec = ALP.section(Path(self.tmp.name), env={})
        bad = set()

        def walk(x):
            if isinstance(x, dict):
                bad.update(k for k in x if k in summary._FORBIDDEN_KEYS)
                [walk(v) for v in x.values()]
            elif isinstance(x, list):
                [walk(v) for v in x]
        walk(sec)
        self.assertEqual(bad, set(), "раздел Alpaca не опирается на вычистку: запрещённых полей в нём нет")
        out = SY.export_offline(F.priv, F.paths)
        txt = out.read_text(encoding="utf-8")
        s = json.loads(txt)
        a = s["alpaca"]
        self.assertEqual((a["paper"]["contour"], a["shadow"]["contour"]), ("alpaca_paper", "alpaca_shadow"))
        self.assertEqual(a["paper"]["balance"]["equity_usd"], 100000.0)
        self.assertEqual(a["paper"]["techtest"]["checks_ok"], 7)
        self.assertEqual(a["shadow"]["books"][0]["open_total"], 3)
        self.assertEqual(s["agents_activity"]["alpaca_shadow"]["books"], 1)
        self.assertNotIn("PA0000000", txt)
        for px in ("600.05", "599.99", "725.3625"):
            self.assertNotIn(px, txt)
        rx = (ROOT / "scripts" / "mt5_sync_receive.sh").read_text(encoding="utf-8")
        recv = set(re.findall(r'"(\w+)"', rx.split("FORBIDDEN = {", 1)[1].split("}", 1)[0]))
        found = set()

        def walk2(x):
            if isinstance(x, dict):
                found.update(k for k in x if k in recv)
                [walk2(v) for v in x.values()]
            elif isinstance(x, list):
                [walk2(v) for v in x]
        walk2(s)
        self.assertEqual(found, set(), "приёмник сервера примет сводку")
        size = len(json.dumps(a, ensure_ascii=False).encode("utf-8"))
        self.assertLess(size, 40_000, size)

    def test_absent_alpaca_files_mean_no_data(self):
        self.f.status()
        s = json.loads(SY.export_offline(self.f.priv, self.f.paths).read_text(encoding="utf-8"))
        self.assertEqual(s["alpaca"]["paper"]["balance"]["status"], "no_data")
        self.assertEqual(s["alpaca"]["paper"]["techtest"]["status"], "not_run")
        self.assertEqual(s["alpaca"]["shadow"]["status"], "no_journal")

    def test_broken_shadow_journal_does_not_stop_export(self):
        self.f.status()
        ad = Path(self.tmp.name) / "alpaca"
        ad.mkdir()
        (ad / "shadow_desk.db").write_bytes(b"not a database" * 100)
        s = json.loads(SY.export_offline(self.f.priv, self.f.paths).read_text(encoding="utf-8"))
        self.assertEqual(s["alpaca"]["shadow"]["status"], "error")
        self.assertEqual(s["desk"]["trades"]["status"], "ok")


class Wording(unittest.TestCase):
    FILES = ("brokers/alpaca/shadow_desk.py", "brokers/alpaca/owner_results.py", "scripts/alpaca_shadow_cycle.py",
             "brokers/mt5/owner_results.py", "miniapp/platform/js/sections/desk.js", "docs/ALPACA_SHADOW_DESK.md")

    def test_no_call_to_action_words(self):
        for rel in self.FILES:
            txt = (ROOT / rel).read_text(encoding="utf-8").lower()
            for w in ("покупай", "продавай", "входи", "сигнал"):
                self.assertNotIn(w, txt, f"{rel}: «{w}»")


class Timing(unittest.TestCase):
    def test_freshness(self):
        now = 1796850000.0
        iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 100))
        f = ALP.freshness(iso, 60, now)
        self.assertEqual((f["age_s"], f["stale"]), (100, True))
        self.assertTrue(ALP.freshness(None, 60, now)["stale"])
        self.assertFalse(ALP.freshness(iso, 3600, now)["stale"])


if __name__ == "__main__":
    unittest.main()
