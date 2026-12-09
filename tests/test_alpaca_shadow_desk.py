"""Alpaca Shadow Desk: виртуальные заявки и исполнения, лимиты владельца, свежесть данных, перезапуск, сверка и
ЖЁСТКИЙ запрет заявок. Только временные базы и подменный Alpaca (tests/fake_alpaca_market.py): без сети и ключей.
"""
from __future__ import annotations

import ast
import json
import math
import sqlite3
import tempfile
import unittest
from dataclasses import dataclass
from pathlib import Path
from unittest import mock

from brokers.alpaca import shadow_desk as SD
from brokers.alpaca.paper import AlpacaPaperEngine, PaperLimits
from brokers.guards import GuardDenied
from brokers.mt5.demo_engine import OWNER_CAPS
from tests.fake_alpaca_market import FakeMarket, at, sessions

ROOT = Path(__file__).resolve().parent.parent
DAYS = sessions("2026-11-02", "2027-01-29")
BPS = (2.0 + 3.0) / 1e4


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "shadow_desk.db"
        self.m = FakeMarket(DAYS)
        self.j = SD.ShadowJournal(self.path, clock=self.m.clock)

    def tearDown(self):
        self.j.close()
        self.tmp.cleanup()

    def desk(self, **kw) -> SD.ShadowDesk:
        return SD.ShadowDesk(SD.MarketSource(self.m.http(), env={}, clock=self.m.clock), self.j, env={},
                             clock=self.m.clock, **kw)

    def run_at(self, day: str, desk=None, hh=22, mm=30) -> dict:
        self.m.now = at(day, hh, mm)
        return (desk or self.desk()).run_once()

    def q(self, sql, args=()):
        return self.j.q(sql, args)

    def summary(self) -> dict:
        return SD.summarize(self.j.con, now=self.m.now)


class ControlLifecycle(Base):
    def test_month_cycle_costs_caps_results_and_no_writes(self):
        r = self.run_at("2026-11-30")
        self.assertEqual(r["status"], "ok")
        self.assertEqual(r["last_session"], "2026-11-30")
        (rb,) = r["rebalances"]
        self.assertEqual((rb["decision_session"], rb["fill_session"], rb["state"]), ("2026-11-30", "2026-12-01", "planned"))
        self.assertEqual(rb["blockers"], ["max_open_positions", "max_position_pct", "max_position_usd"])
        orders = {o["symbol"]: o for o in self.q("SELECT * FROM orders")}
        self.assertEqual({k: (v["side"], v["qty"]) for k, v in orders.items()},
                         {"SPY": ("buy", 1), "TLT": ("buy", 11), "GLD": ("buy", 2)},
                         "6 ETF по 1/6 → лимит 3 позиции (приоритет SPY, TLT, GLD) и ≤ 1000 USD, целые акции")
        book = self.j.book("control_ew_etf")
        self.assertEqual((book["capital_usd"], book["capital_source"], book["start_session"]),
                         (100000.0, "paper_equity_at_start", "2026-11-30"))
        # повтор в тот же вечер ничего не дублирует
        r2 = self.run_at("2026-11-30", mm=45)
        self.assertEqual((r2["rebalances"], r2["fills"]), ([], 0))
        self.assertEqual(len(self.q("SELECT * FROM orders")), 3)
        # исполнение по открытию следующей сессии + издержки
        self.m.set_px("SPY", "2026-12-01", 726.0, 730.0)
        self.m.set_px("TLT", "2026-12-01", 90.5, 91.0)
        self.m.set_px("GLD", "2026-12-01", 381.0, 379.0)
        r3 = self.run_at("2026-12-01")
        self.assertEqual(r3["fills"], 3)
        f = {x["symbol"]: x for x in self.q("SELECT * FROM fills")}
        self.assertAlmostEqual(f["SPY"]["fill_px"], 726.0 * (1 + BPS))
        self.assertAlmostEqual(f["TLT"]["cost_usd"], 11 * 90.5 * BPS)
        cash = 100000 - 726.0 * (1 + BPS) - 11 * 90.5 * (1 + BPS) - 2 * 381.0 * (1 + BPS)
        self.assertAlmostEqual(self.j.book("control_ew_etf")["cash_usd"], cash, places=6)
        mk = {x["session"]: x["equity_usd"] for x in self.q("SELECT * FROM marks")}
        self.assertEqual(mk["2026-11-30"], 100000.0)
        self.assertAlmostEqual(mk["2026-12-01"], cash + 730.0 + 11 * 91.0 + 2 * 379.0, places=6)
        self.assertEqual(self.q("SELECT state FROM rebalances")[0]["state"], "executed")
        # конец месяца: TLT подорожал → 10 акций под лимит 1000 USD → продажа 1 (закрытая сделка)
        for d in DAYS:
            if "2026-12-02" <= d <= "2026-12-31":
                self.m.set_px("TLT", d, 95.0, 95.0)
        self.run_at("2026-12-15")
        r4 = self.run_at("2026-12-31")
        self.assertEqual([(x["decision_session"], x["fill_session"]) for x in r4["rebalances"]],
                         [("2026-12-31", "2027-01-04")])
        self.assertEqual([(o["symbol"], o["side"], o["qty"]) for o in self.q("SELECT * FROM orders WHERE state='pending'")],
                         [("TLT", "sell", 1)])
        self.m.set_px("TLT", "2027-01-04", 96.0, 96.0)
        self.run_at("2027-01-04")
        s = self.summary()
        (b,) = s["books"]
        realized = 96.0 * (1 - BPS) - 90.5 * (1 + BPS)
        self.assertEqual((b["closed_trades"], b["wins"], b["losses"], b["win_rate"]), (1, 1, 0, 1.0))
        self.assertEqual(b["closed"][0]["realized_usd"], round(realized, 2))
        self.assertIsNone(b["profit_factor"], "нет убыточных — PF не определён, а не бесконечность")
        self.assertEqual({p["symbol"]: p["qty"] for p in b["open_positions"]}, {"SPY": 1, "TLT": 10, "GLD": 2})
        self.assertAlmostEqual(b["net_pnl_usd"], round(b["equity_usd"] - 100000, 2), places=2)
        self.assertAlmostEqual(b["return_pct"], round(b["net_pnl_usd"] / 1000, 4), places=3)
        self.assertGreaterEqual(b["max_drawdown_pct"], 0.0)
        self.assertGreater(b["costs_usd"], 0)
        self.assertTrue(r4["reconcile"]["ok"])
        # ни одного запроса, кроме чтения, и только адреса белого списка
        self.assertEqual(self.m.writes, [])
        self.assertTrue(all(m == "GET" for m, _ in self.m.calls))
        self.assertTrue({u.split(".markets", 1)[1].split("?")[0] for _, u in self.m.calls} <= SD.DESK_READ_PATHS)

    def test_results_do_not_expose_share_prices(self):
        self.run_at("2026-11-30")
        self.m.set_px("SPY", "2026-12-01", 726.37, 731.13)
        self.m.set_px("TLT", "2026-12-01", 90.37, 91.37)
        self.run_at("2026-12-01")
        txt = json.dumps(self.summary())
        # цены открытия, исполнения и закрытия за акцию не выдаются (стоимость позиции в $ — показатель счёта)
        for px in ("726.37", "726.733", "90.37", "90.415", "91.37"):
            self.assertNotIn(px, txt)
        bad = set()

        def walk(x):
            if isinstance(x, dict):
                bad.update(k for k in x if k in {"price", "open", "close", "stop", "target", "sl", "tp", "bid", "ask",
                                                 "high", "low", "account", "ref_px", "fill_px", "last_px"})
                [walk(v) for v in x.values()]
            elif isinstance(x, list):
                [walk(v) for v in x]
        walk(self.summary())
        self.assertEqual(bad, set())


class NoOrders(Base):
    """Жёсткая граница: кодовый путь теневого отдела не может отправить заявку."""

    def test_read_only_wrapper_refuses_everything_but_whitelisted_get_before_network(self):
        seen = []
        http = mock.Mock()
        http.call.side_effect = lambda *a, **k: seen.append(a) or {}
        ro = SD.ReadOnlyHTTP(http)
        for method, url in (("POST", "https://paper-api.alpaca.markets/v2/orders"),
                            ("DELETE", "https://paper-api.alpaca.markets/v2/orders/x"),
                            ("PATCH", "https://paper-api.alpaca.markets/v2/orders/x"),
                            ("DELETE", "https://paper-api.alpaca.markets/v2/positions/SPY"),
                            ("GET", "https://paper-api.alpaca.markets/v2/orders"),
                            ("GET", "https://paper-api.alpaca.markets/v2/positions"),
                            ("GET", "https://api.alpaca.markets/v2/account"),
                            ("GET", "http://paper-api.alpaca.markets/v2/account")):
            with self.assertRaises(SD.ShadowOrderForbidden, msg=f"{method} {url}"):
                ro.call(method, url)
        with self.assertRaises(SD.ShadowOrderForbidden):
            ro.call("GET", "https://paper-api.alpaca.markets/v2/clock", body={"x": 1})
        self.assertEqual(seen, [], "отказ — до обращения к транспорту")
        ro.call("GET", "https://paper-api.alpaca.markets/v2/clock")
        self.assertEqual(len(seen), 1)

    def test_full_cycle_with_every_write_path_patched_to_raise(self):
        boom = AssertionError("запрещено: попытка исполнения")
        with mock.patch("brokers.alpaca.http.urllib_transport", side_effect=boom), \
                mock.patch.object(AlpacaPaperEngine, "open", side_effect=boom), \
                mock.patch.object(AlpacaPaperEngine, "close", side_effect=boom), \
                mock.patch.object(AlpacaPaperEngine, "emergency_stop", side_effect=boom):
            orig = self.m.__call__

            def guard(method, url, **kw):
                if method != "GET":
                    raise boom
                return orig(method, url, **kw)
            self.m.__class__ = type("Strict", (FakeMarket,), {"__call__": lambda s, method, url, **kw: guard(method, url, **kw)})
            for d in ("2026-11-30", "2026-12-01", "2026-12-31", "2027-01-04"):
                self.assertIn(self.run_at(d)["status"], ("ok", "stale_data"))
        self.assertEqual(self.m.writes, [])
        self.assertEqual(len(self.q("SELECT * FROM fills")), 3)

    def test_module_has_no_order_path(self):
        for rel in ("brokers/alpaca/shadow_desk.py", "scripts/alpaca_shadow_cycle.py"):
            src = (ROOT / rel).read_text(encoding="utf-8")
            tree = ast.parse(src)
            consts = [n.value for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, str)]
            for c in consts:
                for bad in ("/v2/orders", "/v2/positions"):
                    self.assertNotIn(bad, c, f"{rel}: адрес заявок/позиций в коде теневого отдела")
            calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call)]
            for n in calls:
                if n.args and isinstance(n.args[0], ast.Constant) and isinstance(n.args[0].value, str):
                    self.assertNotIn(n.args[0].value.upper(), ("POST", "DELETE", "PATCH", "PUT"), rel)
            for n in ast.walk(tree):
                if isinstance(n, ast.ImportFrom) and n.module == "brokers.alpaca.paper":
                    self.assertEqual({a.name for a in n.names}, {"PaperLimits"}, f"{rel}: только лимиты, не исполнитель")
                if isinstance(n, ast.ImportFrom) and n.module in ("brokers.alpaca.techtest", "brokers.mt5.demo_engine"):
                    self.fail(f"{rel}: импорт исполнителя")
            for word in ("AlpacaPaperEngine", "PaperDecision", "place_order", "submit_order", "testnet"):
                self.assertNotIn(word, src, rel)

    def test_live_mode_blocks_before_any_request(self):
        desk = SD.ShadowDesk(SD.MarketSource(self.m.http(), env={"BROKER_MODE": "live"}, clock=self.m.clock), self.j,
                             env={}, clock=self.m.clock)
        self.m.now = at("2026-11-30", 22, 30)
        with self.assertRaises(GuardDenied):
            desk.run_once()
        self.assertEqual(self.m.calls, [])
        self.assertEqual(self.q("SELECT status FROM runs")[0]["status"], "error")


class Limits(unittest.TestCase):
    L = PaperLimits.owner({})

    def test_owner_limits_unchanged(self):
        self.assertEqual((self.L.max_open_positions, self.L.max_position_usd, self.L.max_daily_loss_usd,
                          self.L.max_data_age_s), (OWNER_CAPS["max_open_positions"], OWNER_CAPS["max_position_usd"],
                                                   OWNER_CAPS["max_daily_loss_usd"], OWNER_CAPS["max_data_age_s"]))
        self.assertEqual((self.L.max_position_pct, self.L.max_risk_pct, self.L.min_rr), (10.0, 0.5, 1.5))

    def test_infeasible_target_records_exact_caps(self):
        w = {s: 1 / 6 for s in SD.CONTROL_UNIVERSE}
        closes = {"SPY": 725.0, "TLT": 90.0, "GLD": 380.0, "QQQ": 610.0, "IWM": 240.0, "EFA": 95.0}
        p = SD.plan_portfolio(w, 100000.0, closes, {}, self.L, SD.CONTROL_UNIVERSE)
        b = {x["code"]: x for x in p["blockers"]}
        self.assertEqual(list(b), ["max_open_positions", "max_position_pct", "max_position_usd"])
        self.assertEqual((b["max_open_positions"]["limit"], b["max_open_positions"]["dropped"]),
                         (3, ["QQQ", "IWM", "EFA"]))
        self.assertEqual(b["max_position_usd"]["limit"], 1000.0)
        self.assertEqual(b["max_position_usd"]["max_wanted_usd"], round(100000 / 6, 2))
        self.assertEqual({s: r["qty"] for s, r in p["rows"].items()}, {"SPY": 1, "TLT": 11, "GLD": 2})
        self.assertEqual(p["planned_usd"], 725 + 990 + 760)
        self.assertEqual(p["deployable_pct"], round(2475 / 1000, 3))
        self.assertFalse(p["feasible"])
        # дороже лимита на одну акцию — позиция не открывается, причина записана
        p2 = SD.plan_portfolio({"SPY": 0.5}, 100000.0, {"SPY": 1200.0}, {}, self.L, ("SPY",))
        self.assertEqual([x["code"] for x in p2["blockers"]], ["max_position_pct", "max_position_usd", "integer_shares"])
        self.assertEqual(p2["orders"], [])
        # помещающийся портфель — без ограничений
        p3 = SD.plan_portfolio({"SPY": 0.005}, 100000.0, {"SPY": 100.0}, {}, self.L, ("SPY",))
        self.assertEqual((p3["blockers"], p3["feasible"], p3["orders"]), ([], True, [{"symbol": "SPY", "side": "buy",
                                                                                        "qty": 5}]))

    def test_weights_validation(self):
        with self.assertRaises(ValueError):
            SD.validate_weights(SD.CONTROL, {"SPY": -0.1})
        with self.assertRaises(ValueError):
            SD.validate_weights(SD.CONTROL, {"SPY": 0.7, "TLT": 0.6})
        with self.assertRaises(ValueError):
            SD.validate_weights(SD.CONTROL, {"NVDA": 0.1})
        self.assertEqual(SD.validate_weights(SD.CONTROL, {"SPY": 0.5, "TLT": 0}), {"SPY": 0.5})


class DataFreshness(Base):
    def test_missing_decision_bar_waits_then_skips_with_reason(self):
        self.m.missing.add(("GLD", "2026-11-30"))
        r = self.run_at("2026-11-30")
        self.assertEqual(r["status"], "stale_data")
        self.assertEqual(r["stale_symbols"], ["GLD"])
        self.assertEqual(r["waiting"][0]["stale_symbols"], ["GLD"])
        self.assertEqual(self.q("SELECT * FROM rebalances"), [], "решения на неполных данных нет")
        for d in ("2026-12-01", "2026-12-02"):
            self.run_at(d)
            self.assertEqual(self.q("SELECT * FROM rebalances"), [])
        self.run_at("2026-12-03")
        (rb,) = self.q("SELECT * FROM rebalances")
        self.assertEqual(rb["state"], "skipped")
        self.assertEqual(json.loads(rb["blockers"])[0]["code"], "stale_data")
        self.assertEqual(self.q("SELECT * FROM orders"), [])

    def test_missing_fill_bar_keeps_order_pending_and_marks_wait(self):
        self.run_at("2026-11-30")
        self.m.missing.add(("TLT", "2026-12-01"))
        r = self.run_at("2026-12-01")
        self.assertEqual(r["fills"], 2)
        self.assertEqual([o["symbol"] for o in self.q("SELECT * FROM orders WHERE state='pending'")], ["TLT"])
        self.assertEqual([m["session"] for m in self.q("SELECT session FROM marks")], ["2026-11-30"],
                         "сессия не оценивается, пока её заявка не исполнена")
        self.m.missing.clear()                                         # свеча пришла позже
        r = self.run_at("2026-12-02")
        self.assertEqual(r["fills"], 1)
        self.assertEqual([m["session"] for m in self.q("SELECT session FROM marks ORDER BY session")],
                         ["2026-11-30", "2026-12-01", "2026-12-02"])

    def test_fill_bar_never_arrives_cancels_with_reason(self):
        self.run_at("2026-11-30")
        for d in DAYS[:30]:
            self.m.missing.add(("TLT", d))
        for d in ("2026-12-01", "2026-12-02", "2026-12-03", "2026-12-04"):
            self.run_at(d)
        (o,) = self.q("SELECT * FROM orders WHERE symbol='TLT'")
        self.assertEqual(o["state"], "canceled")
        self.assertTrue(o["reason"].startswith("NO_DATA"))
        self.assertEqual(len(self.q("SELECT * FROM marks")), 5)


class RecoveryAndReconcile(Base):
    def test_crash_mid_fill_then_restart_completes_without_duplicates(self):
        self.run_at("2026-11-30")
        real = SD.ShadowDesk._fill
        n = {"k": 0}

        def flaky(desk, o, b):
            n["k"] += 1
            if n["k"] == 2:
                raise OSError("обрыв процесса")
            return real(desk, o, b)
        with mock.patch.object(SD.ShadowDesk, "_fill", flaky):
            with self.assertRaises(OSError):
                self.run_at("2026-12-01")
        self.assertEqual(self.q("SELECT status FROM runs ORDER BY started_at DESC LIMIT 1")[0]["status"], "error")
        self.assertEqual(len(self.q("SELECT * FROM fills")), 1)
        self.j.close()
        self.j = SD.ShadowJournal(self.path, clock=self.m.clock)        # перезапуск процесса
        r = self.run_at("2026-12-01", mm=50)
        self.assertEqual(r["fills"], 2)
        self.assertEqual(len(self.q("SELECT * FROM fills")), 3)
        self.assertTrue(r["reconcile"]["ok"])
        r = self.run_at("2026-12-01", mm=55)
        self.assertEqual((r["fills"], len(self.q("SELECT * FROM fills"))), (0, 3))

    def test_interrupted_run_is_marked(self):
        self.m.now = at("2026-11-30", 22, 30)
        self.j.start_run()                                            # процесс умер, не завершив проход
        self.run_at("2026-11-30", mm=40)
        st = sorted(r["status"] for r in self.q("SELECT status FROM runs"))
        self.assertEqual(st, ["interrupted", "ok"])
        self.assertEqual(self.summary()["runs"]["interrupted_total"], 1)

    def test_reconcile_repairs_positions_and_cash_from_fills(self):
        self.run_at("2026-11-30")
        self.run_at("2026-12-01")
        with self.j.tx() as c:
            c.execute("UPDATE positions SET qty=5 WHERE symbol='SPY'")
            c.execute("UPDATE books SET cash_usd=cash_usd+1")
            c.execute("INSERT INTO positions (strategy_id, symbol, qty, cost_usd) VALUES ('control_ew_etf','EFA',3,300)")
        r = self.desk().reconcile()
        self.assertFalse(r["ok"])
        self.assertEqual(r["mismatches"][0]["items"], ["EFA", "SPY", "cash"])
        self.assertEqual(self.j.held("control_ew_etf"), {"SPY": 1, "TLT": 11, "GLD": 2})
        self.assertTrue(self.desk().reconcile()["ok"])
        self.assertEqual(self.summary()["books"][0]["reconcile_mismatches"], 1)
        with self.assertRaises(sqlite3.IntegrityError):
            with self.j.tx() as c:
                c.execute("UPDATE fills SET qty=99")

    def test_version_change_requires_new_book(self):
        self.run_at("2026-11-30")

        @dataclass(frozen=True)
        class V2(SD.ControlEqualWeight):
            version: str = "2"
        with self.assertRaises(ValueError):
            self.run_at("2026-12-01", desk=self.desk(strategies=(V2(),)))

    def test_missed_month_ends_are_recorded_as_skipped(self):
        days = sessions("2026-10-01", "2027-01-29")
        self.m.days = days
        self.run_at("2026-10-30")                                     # старт и первая ребалансировка
        self.run_at("2027-01-04")                                     # ПК был выключен два месяца
        st = [(r["decision_session"], r["state"]) for r in self.q("SELECT * FROM rebalances ORDER BY decision_session")]
        self.assertEqual([s for _, s in st][:2], ["executed", "skipped"])
        self.assertEqual(st[1][0], "2026-11-30")
        self.assertEqual(st[2][0], "2026-12-31")


class DailyLossCap(Base):
    def test_crash_day_flags_cap_and_cancels_next_buy(self):
        self.run_at("2026-11-30")
        self.run_at("2026-12-01")
        for s, (o, c) in {"SPY": (725, 652.5), "TLT": (90, 81.0), "GLD": (380, 342.0)}.items():
            self.m.set_px(s, "2026-12-31", o, c)
            self.m.set_px(s, "2027-01-04", c, c)
        self.run_at("2026-12-31")
        ev = [e for e in self.q("SELECT * FROM events WHERE kind='daily_loss_cap'")]
        self.assertEqual(len(ev), 1)
        self.assertEqual(json.loads(ev[0]["payload"])["limit_usd"], 100.0)
        buys = self.q("SELECT * FROM orders WHERE state='pending' AND side='buy'")
        self.assertTrue(buys)
        self.run_at("2027-01-04")
        for o in self.q("SELECT * FROM orders WHERE side='buy' AND fill_session='2027-01-04'"):
            self.assertEqual(o["state"], "canceled")
            self.assertTrue(o["reason"].startswith("DAILY_LOSS"))
        self.assertEqual(self.summary()["books"][0]["daily_loss_cap_days"], 1)


class CandidateSlot(Base):
    def test_candidate_gets_own_book_and_panel_without_future(self):
        seen = []

        @dataclass(frozen=True)
        class Mom:
            strategy_id: str = "cand_test_momentum"
            version: str = "1"
            kind: str = "candidate"
            universe: tuple = ("SPY", "TLT")
            lookback_sessions: int = 20
            rebalance: str = "monthly"
            rule: str = "тестовый кандидат"

            def target_weights(self, panel):
                seen.append((panel.asof, max(b.day for rows in panel.bars.values() for b in rows)))
                best = max(self.universe, key=lambda s: panel.closes(s)[-1] / panel.closes(s)[0])
                return {best: 0.005}
        self.assertEqual(SD.CANDIDATES, (), "ни один кандидат не допущен")
        self.m.set_px("TLT", "2026-11-20", 90.0, 99.0)
        desk = self.desk(strategies=(SD.CONTROL, Mom()))
        self.m.set_px("SPY", "2026-12-01", 800.0, 800.0)                # «будущее» относительно решения
        self.run_at("2026-11-30", desk=desk)
        self.assertEqual(seen, [("2026-11-30", "2026-11-30")])
        books = {b["strategy_id"]: b for b in self.q("SELECT * FROM books")}
        self.assertEqual(set(books), {"control_ew_etf", "cand_test_momentum"})
        (o,) = self.q("SELECT * FROM orders WHERE strategy_id='cand_test_momentum'")
        self.assertEqual((o["symbol"], o["qty"]), ("TLT", 5))
        self.assertEqual(self.summary()["books"][0]["kind"], "control", "контроль — первым")


class Calendar(unittest.TestCase):
    def test_eastern_close_to_utc_including_dst(self):
        self.assertEqual(SD._ms_et("2026-12-09", "16:00") // 1000, int(at("2026-12-09", 21)))
        self.assertEqual(SD._ms_et("2026-07-09", "09:30") // 1000, int(at("2026-07-09", 13, 30)))
        self.assertEqual(SD._ms_et("2026-11-27", "13:00") // 1000, int(at("2026-11-27", 18)), "короткий день")

    def test_no_sessions_yet(self):
        m = FakeMarket(sessions("2026-12-01", "2026-12-31"))
        with tempfile.TemporaryDirectory() as t:
            j = SD.ShadowJournal(Path(t) / "x.db", clock=m.clock)
            try:
                m.now = at("2026-12-01", 15)
                d = SD.ShadowDesk(SD.MarketSource(m.http(), env={}, clock=m.clock), j, env={}, clock=m.clock)
                self.assertEqual(d.run_once()["status"], "no_sessions")
                self.assertEqual(j.q("SELECT * FROM books"), [])
            finally:
                j.close()


if __name__ == "__main__":
    unittest.main()
