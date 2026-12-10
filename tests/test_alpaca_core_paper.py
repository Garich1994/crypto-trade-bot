"""Alpaca CORE Paper: только paper-адрес, dry-run без записи, длинный портфель под лимитами CORE (вес бумаги, вложения,
запас денег, оборот, число заявок, без плеча), сверка, просадка, дубликаты, частичное исполнение, перезапуск,
аварийная остановка, одобрение владельца. Только временные файлы и подменный Alpaca (tests/fake_alpaca_core.py).
"""
from __future__ import annotations

import ast
import contextlib
import io
import json
import sqlite3
import tempfile
import unittest
from dataclasses import dataclass, fields
from pathlib import Path
from unittest import mock

from brokers.alpaca import portfolio_paper as CP
from brokers.guards import GuardDenied
from brokers.mt5.demo_engine import OWNER_CAPS
from execution.killswitch import KillSwitch
from tests.fake_alpaca_core import FakeCore

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "brokers" / "alpaca" / "portfolio_paper.py"
SCRIPT = ROOT / "scripts" / "alpaca_core_paper.py"
DOC = ROOT / "docs" / "OWNER_CORE_PAPER.md"
FULL = CP.CoreLimits(max_turnover=1.0)          # без ограничения оборота — портфель собирается за один проход


@dataclass(frozen=True)
class W:
    """Тестовая стратегия с фиксированными весами (интерфейс Strategy теневого отдела)."""
    w: tuple = ()
    strategy_id: str = "test_w"
    version: str = "1"
    kind: str = "candidate"
    universe: tuple = CP.CONTROL_UNIVERSE
    lookback_sessions: int = 1
    rebalance: str = "monthly"
    rule: str = "тест"

    def target_weights(self, panel) -> dict:
        return dict(self.w)


def px(p: float, spread: float = 0.02, age: float = 1.0) -> CP.Px:
    return CP.Px("X", p, p - spread / 2, p + spread / 2, "quote_mid", age, age)


ASSETS = {s: {"tradable": True, "status": "active", "fractionable": True} for s in CP.CONTROL_UNIVERSE}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)
        self.f = FakeCore()
        self.lim_path = self.d / "core_paper_limits.json"
        self.ks_path = self.d / "core_paper.killswitch.json"
        self.db = self.d / "core_paper.db"
        self._journals = []

    def tearDown(self):
        for j in self._journals:
            j.close()
        self.tmp.cleanup()

    def core(self, limits=None, *, strategy=None, readonly=False, env=None) -> CP.CorePaper:
        j = CP.CoreJournal(self.db, clock=self.f.clock, readonly=readonly)
        self._journals.append(j)
        reader = CP.CoreReader(self.f.http(), env=env or {}, clock=self.f.clock)
        return CP.CorePaper(reader, j, KillSwitch(self.ks_path), limits or CP.CoreLimits(), strategy=strategy,
                            clock=self.f.clock)

    def approve(self, limits=None, *, satellite_fp="sat-other-account") -> dict:
        c = self.core(limits, readonly=True)
        r = c.dry_run()
        return CP.approve_limits(self.lim_path, c.limits, account_fp=r["account_fingerprint"], satellite_fp=satellite_fp,
                                 plan=r["plan"], confirm=lambda: "ДА", clock=self.f.clock)

    def executor(self, limits=None, *, strategy=None, env=None) -> CP.CoreExecutor:
        return CP.CoreExecutor(self.core(limits, strategy=strategy, env=env), self.f.http(), self.lim_path,
                               env=env or {}, sleep=lambda s: None, settle_tries=2)

    def codes(self, r) -> list[str]:
        return [b["code"] for b in r["blocks"]]


# ============================================================================================ только paper
class PaperOnly(Base):
    def test_live_and_foreign_hosts_refused(self):
        for url in ("https://api.alpaca.markets", "http://paper-api.alpaca.markets", "https://example.com"):
            with self.assertRaises(GuardDenied):
                CP.paper_base(url, {})
            with self.assertRaises(GuardDenied):
                CP.CoreReader(self.f.http(), env={}, base_url=url)
        with self.assertRaises(GuardDenied):
            CP.paper_base(CP.PAPER_BASE, {"BROKER_MODE": "live"})
        self.assertEqual(CP.paper_base(CP.PAPER_BASE, {}), "https://paper-api.alpaca.markets")
        self.assertEqual(self.f.calls, [])

    def test_readonly_wrapper_refuses_writes_before_network(self):
        ro = CP.ReadOnlyCoreHTTP(self.f.http())
        for method, url in (("POST", "https://paper-api.alpaca.markets/v2/orders"),
                            ("DELETE", "https://paper-api.alpaca.markets/v2/orders/o1"),
                            ("GET", "https://api.alpaca.markets/v2/account"),
                            ("GET", "https://paper-api.alpaca.markets/v2/positions/SPY"),
                            ("GET", "https://paper-api.alpaca.markets/v2/account/configurations")):
            with self.assertRaises(CP.CoreWriteForbidden):
                ro.call(method, url)
        with self.assertRaises(CP.CoreWriteForbidden):
            ro.call("GET", "https://paper-api.alpaca.markets/v2/account", body={"x": 1})
        self.assertEqual(self.f.calls, [])

    def test_order_http_paper_only_and_shape(self):
        oh = CP.PaperOrderHTTP(self.f.http(), env={"BROKER_MODE": "live"})
        good = {"symbol": "SPY", "qty": "1", "side": "buy", "type": "limit", "limit_price": "700.00",
                "time_in_force": "day", "client_order_id": "core-r-20261201-SPY"}
        with self.assertRaises(GuardDenied):
            oh.submit(good)
        oh = CP.PaperOrderHTTP(self.f.http(), env={})
        for bad in ({**good, "order_class": "bracket"}, {**good, "type": "market"}, {**good, "client_order_id": "cp-1"},
                    {**good, "side": "sell_short"}, {**good, "extended_hours": True}, {**good, "qty": "0"}):
            with self.assertRaises(CP.CoreBlocked):
                oh.submit(bad)
        self.assertEqual(self.f.posts, [])


# ============================================================================================ dry-run
class DryRun(Base):
    def test_dry_run_reads_only_and_never_builds_executor(self):
        self.f.readonly = True
        boom = mock.Mock(side_effect=AssertionError("исполнитель в dry-run"))
        with mock.patch.object(CP.CoreExecutor, "__init__", boom), \
                mock.patch.object(CP.PaperOrderHTTP, "submit", boom), mock.patch.object(CP.PaperOrderHTTP, "cancel", boom):
            r = self.core(readonly=True).dry_run(approval_path=self.lim_path)
        self.assertEqual(r["mode"], "dry_run")
        self.assertEqual(r["orders_sent"], 0)
        self.assertEqual(self.f.writes, [])
        self.assertTrue(all(m == "GET" for m, _ in self.f.calls))
        self.assertFalse(boom.called)
        self.assertFalse(self.db.exists(), "dry-run не создаёт журнал")
        self.assertFalse(self.ks_path.exists())
        self.assertIn("NO_APPROVAL", self.codes(r))
        self.assertFalse(r["would_execute"])
        self.assertEqual(len(r["plan"]["orders"]), 6)                  # план есть, отправки нет

    def test_no_send_path_reachable_from_dry_run_code(self):
        tree = ast.parse(SRC.read_text(encoding="utf-8"))
        cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "CorePaper")
        bad = {"CoreExecutor", "PaperOrderHTTP", "submit", "cancel", "orders_http", "_submit"}
        names = {n.id for n in ast.walk(cls) if isinstance(n, ast.Name)} | \
                {n.attr for n in ast.walk(cls) if isinstance(n, ast.Attribute)}
        consts = {n.value for n in ast.walk(cls) if isinstance(n, ast.Constant) and isinstance(n.value, str)}
        self.assertFalse(names & bad, names & bad)
        self.assertFalse(consts & {"POST", "DELETE"})
        st = ast.parse(SCRIPT.read_text(encoding="utf-8"))
        fn = next(n for n in st.body if isinstance(n, ast.FunctionDef) and n.name == "cmd_dry_run")
        names = {n.id for n in ast.walk(fn) if isinstance(n, ast.Name)} | \
                {n.attr for n in ast.walk(fn) if isinstance(n, ast.Attribute)}
        self.assertFalse(names & (bad | {"run", "flatten", "cancel_open"}))
        self.assertIn("write=False", ast.unparse(fn))

    def test_script_default_command_is_dry_run_without_writes(self):
        from scripts import alpaca_core_paper as S
        env = self.d / "alpaca_core.env"
        env.write_text("ALPACA_API_KEY_ID=test\nALPACA_API_SECRET_KEY=test\n", encoding="utf-8")
        self.f.readonly = True
        out = io.StringIO()
        with mock.patch.object(S, "AlpacaHTTP", lambda k, s: self.f.http()), contextlib.redirect_stdout(out):
            rc = S.main(["--dir", str(self.d), "--env-file", str(env),
                         "--satellite-env-file", str(self.d / "missing.env")])
        self.assertEqual(rc, 0)
        text = out.getvalue()
        self.assertIn("режим: dry_run; заявок отправлено: 0", text)
        self.assertIn("core-r-20261201-SPY", text)
        self.assertNotIn("PA0CORE000", text)                            # номер счёта не печатается
        self.assertNotIn(CP.account_fingerprint({"id": self.f.acc_id}), text)
        self.assertNotIn("test", text.replace("тест", ""))              # ключи не печатаются
        self.assertEqual(self.f.writes, [])
        self.assertFalse(self.db.exists())

    def test_shared_account_flagged_in_dry_run(self):
        fp = CP.account_fingerprint({"id": self.f.acc_id})
        r = self.core(readonly=True).dry_run(satellite_fp=fp)
        self.assertIn("SHARED_ACCOUNT", self.codes(r))


# ============================================================================================ план и лимиты
class Plan(Base):
    def plan(self, weights, *, holdings=None, cash=10_000.0, prices=None, assets=None, limits=None, account_cash=None):
        prices = prices or {s: px(p) for s, p in (("SPY", 700.0), ("TLT", 90.0), ("GLD", 350.0), ("QQQ", 650.0),
                                                   ("IWM", 250.0), ("EFA", 100.0))}
        return CP.build_plan(weights, holdings=holdings or {}, cash=cash, prices=prices, assets=assets or ASSETS,
                             limits=limits or CP.CoreLimits(), account_cash=account_cash, session="2026-12-01")

    def test_initial_control_plan_caps_and_fractional(self):
        r = self.core(readonly=True).dry_run()
        p = r["plan"]
        self.assertEqual([b["code"] for b in p["binding"]], ["max_gross", "max_turnover"])
        self.assertAlmostEqual(p["gross_target"], 0.90)
        self.assertEqual({o["side"] for o in p["orders"]}, {"buy"})
        self.assertLessEqual(p["turnover_usd"], 0.30 * 10_000 + 0.01)
        self.assertFalse(p["complete"])
        spy = next(o for o in p["orders"] if o["symbol"] == "SPY")
        self.assertEqual(spy["client_order_id"], "core-r-20261201-SPY")
        self.assertAlmostEqual(spy["qty"], 500 / 700.0, places=5)          # дробные акции
        self.assertEqual(r["schedule"], {"due": True, "reason": "initial", "rebalance_id": "r-2026-12-01"})

    def test_concentration_cap(self):
        p = self.plan({"SPY": 0.5, "TLT": 0.3}, limits=FULL)
        self.assertEqual(p["rows"]["SPY"]["target_weight"], 0.20)
        self.assertEqual(p["rows"]["TLT"]["target_weight"], 0.20)
        self.assertEqual(p["binding"][0], {"code": "max_weight", "limit": 0.20, "symbols": ["SPY", "TLT"]})
        self.assertTrue(p["complete"])

    def test_long_only_weights(self):
        for w in ({"SPY": -0.1}, {"SPY": 0.6, "TLT": 0.6}, {"AAPL": 0.1}, {"SPY": float("nan")}):
            with self.assertRaises(CP.CoreBlocked) as e:
                self.plan(w)
            self.assertEqual(e.exception.code, "WEIGHTS")

    def test_gross_and_cash_floor(self):
        lim = CP.CoreLimits(max_turnover=1.0, max_weight=0.35, max_gross=1.0, cash_floor=0.25)
        p = self.plan({"SPY": 0.35, "TLT": 0.35, "GLD": 0.30}, limits=lim)
        self.assertEqual(p["binding"][0]["code"], "cash_floor")
        self.assertAlmostEqual(p["gross_target"], 0.75)
        self.assertGreaterEqual(p["cash_after_buys"], 0.25 * 10_000 - 0.01)

    def test_no_leverage_buys_only_from_cash(self):
        # деньги CORE 1500, позиция SPY 12 шт (8400 USD); цель — переложить в TLT: продажа SPY + покупка TLT
        p = self.plan({"TLT": 0.9}, holdings={"SPY": 12.0}, cash=1600.0, limits=FULL)
        buys = sum(o["est_usd"] for o in p["orders"] if o["side"] == "buy")
        self.assertLessEqual(buys, 1600.0 - 0.10 * 10_000 + 0.01)
        self.assertIn("cash_available", [b["code"] for b in p["binding"]])
        self.assertFalse(p["complete"])
        self.assertEqual(p["orders"][0]["side"], "sell")                    # сначала продажи
        p2 = self.plan({}, holdings={"SPY": 1.0}, cash=1000.0, limits=FULL, account_cash=-5.0)
        self.assertEqual([o["side"] for o in p2["orders"]], ["sell"])        # без денег у брокера — только продажи

    def test_sell_never_exceeds_holdings(self):
        p = self.plan({}, holdings={"SPY": 1.25}, cash=1000.0, limits=FULL)
        (o,) = p["orders"]
        self.assertEqual((o["side"], o["qty"], o["full_exit"]), ("sell", 1.25, True))
        p = self.plan({}, holdings={"SPY": 10.0}, cash=1000.0, limits=CP.CoreLimits(max_turnover=0.1))
        (o,) = p["orders"]
        self.assertLessEqual(o["qty"], 10.0)
        self.assertFalse(o["full_exit"])

    def test_integer_shares_when_not_fractionable(self):
        assets = {**ASSETS, "SPY": {**ASSETS["SPY"], "fractionable": False}}
        p = self.plan({"SPY": 0.15}, assets=assets, limits=FULL)
        (o,) = p["orders"]
        self.assertEqual((o["qty"], o["qty_str"]), (2.0, "2"))              # 1500 / 700 → 2 целые акции
        p = self.plan({"SPY": 0.05}, assets=assets, limits=FULL)            # 500 USD < 1 акции
        self.assertEqual(p["orders"], [])
        self.assertEqual(p["rows"]["SPY"]["skip"], "integer_shares")

    def test_not_tradable_and_missing_price(self):
        assets = {**ASSETS, "GLD": {**ASSETS["GLD"], "tradable": False}}
        p = self.plan({"GLD": 0.1, "SPY": 0.1}, assets=assets, limits=FULL)
        self.assertEqual(p["rows"]["GLD"]["skip"], "not_tradable")
        self.assertEqual([o["symbol"] for o in p["orders"]], ["SPY"])
        with self.assertRaises(CP.CoreBlocked) as e:
            self.plan({}, holdings={"AAPL": 1.0})
        self.assertEqual(e.exception.code, "NO_PRICE")

    def test_max_orders_per_run(self):
        p = self.plan({s: 0.15 for s in CP.CONTROL_UNIVERSE}, limits=CP.CoreLimits(max_turnover=1.0, max_orders_per_run=3))
        self.assertEqual(len(p["orders"]), 3)
        self.assertEqual(p["binding"][-1]["code"], "max_orders_per_run")
        self.assertFalse(p["complete"])

    def test_budget_caps_sizing_base(self):
        p = self.plan({"SPY": 0.2}, cash=20_000.0, limits=FULL)
        self.assertEqual(p["sizing_base"], 10_000.0)
        self.assertIn("budget_usd", [b["code"] for b in p["binding"]])

    def test_limit_price_from_mid_and_wide_spread(self):
        lim = CP.CoreLimits()
        q = CP.Px("SPY", 700.0, 699.99, 700.01, "quote_mid", 1.0, 1.0)
        self.assertEqual(CP.limit_price("buy", q, 50), 703.5)
        self.assertEqual(CP.limit_price("sell", q, 50), 696.5)
        self.assertTrue(CP.quote_ok(q, lim))
        self.assertFalse(CP.quote_ok(CP.Px("IWM", 270.0, 260.0, 280.0, "quote_mid", 1.0, 1.0), lim))
        self.assertFalse(CP.quote_ok(CP.Px("SPY", 700.0, 699.99, 700.01, "quote_mid", 120.0, 120.0), lim))

    def test_limits_validation_and_separation(self):
        for bad in ({"max_gross": 1.2}, {"max_weight": 0.5}, {"budget_usd": 200_000.0}, {"cash_floor": 1.0},
                    {"max_turnover": 0}, {"max_orders_per_run": 0}, {"universe": ("SPY", "SPY")}):
            with self.assertRaises(ValueError):
                CP.CoreLimits(**bad).validate()
        with self.assertRaises(ValueError):
            CP.CoreLimits.from_dict({"max_position_usd": 1000})
        self.assertFalse({f.name for f in fields(CP.CoreLimits)} & set(OWNER_CAPS))
        self.assertEqual(OWNER_CAPS, {"max_daily_loss_usd": 100.0, "max_position_usd": 1000.0,
                                      "max_open_positions": 3, "max_data_age_s": 60.0})
        tree = ast.parse(SRC.read_text(encoding="utf-8"))
        imported = {a.name for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) for a in n.names} | \
                   {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
        self.assertFalse(imported & {"OWNER_CAPS", "PaperLimits", "AlpacaPaperEngine", "brokers.alpaca.paper"})


# ============================================================================================ одобрение владельца
class Approval(Base):
    def test_executor_requires_approved_file(self):
        with self.assertRaises(CP.CoreBlocked) as e:
            self.executor()
        self.assertEqual(e.exception.code, "NO_APPROVAL")
        self.assertEqual(self.f.posts, [])

    def test_approve_requires_da_and_separate_account(self):
        c = self.core(readonly=True)
        r = c.dry_run()
        for answer in ("да", "yes", "", "ДА!"):
            with self.assertRaises(CP.CoreBlocked) as e:
                CP.approve_limits(self.lim_path, c.limits, account_fp=r["account_fingerprint"], satellite_fp="other",
                                  plan=r["plan"], confirm=lambda a=answer: a)
            self.assertEqual(e.exception.code, "NOT_CONFIRMED")
        with self.assertRaises(CP.CoreBlocked) as e:
            CP.approve_limits(self.lim_path, c.limits, account_fp=r["account_fingerprint"],
                              satellite_fp=r["account_fingerprint"], plan=r["plan"], confirm=lambda: "ДА")
        self.assertEqual(e.exception.code, "SHARED_ACCOUNT")
        with self.assertRaises(CP.CoreBlocked) as e:
            CP.approve_limits(self.lim_path, c.limits, account_fp=r["account_fingerprint"], satellite_fp=None,
                              plan=r["plan"], confirm=lambda: "ДА")
        self.assertEqual(e.exception.code, "SATELLITE_UNKNOWN")
        self.assertFalse(self.lim_path.exists())
        a = self.approve()
        self.assertEqual(a["limits"]["budget_usd"], 10_000.0)
        self.assertEqual(CP.load_approval(self.lim_path)["limits_obj"], CP.CoreLimits())

    def test_tampered_or_mismatched_approval_refused(self):
        self.approve()
        p = json.loads(self.lim_path.read_text(encoding="utf-8"))
        p["limits"]["budget_usd"] = 90_000.0
        self.lim_path.write_text(json.dumps(p), encoding="utf-8")
        with self.assertRaises(CP.CoreBlocked) as e:
            self.executor()
        self.assertEqual(e.exception.code, "APPROVAL_INVALID")
        self.approve()
        with self.assertRaises(CP.CoreBlocked) as e:
            self.executor(CP.CoreLimits(budget_usd=20_000.0))
        self.assertEqual(e.exception.code, "LIMITS_NOT_APPROVED")

    def test_other_account_blocked(self):
        self.approve()
        self.f.acc_id = "some-other-account"
        r = self.executor().run()
        self.assertEqual(r["status"], "blocked")
        self.assertIn("ACCOUNT_NOT_APPROVED", self.codes(r))
        self.assertEqual(self.f.posts, [])


# ============================================================================================ исполнение
class Execute(Base):
    def test_first_run_orders_shape_and_idempotent_rerun(self):
        self.approve()
        r = self.executor().run()
        self.assertEqual(r["status"], "done", r["blocks"])
        self.assertEqual(r["orders_sent"], 6)
        self.assertEqual(len(self.f.posts), 6)
        for b in self.f.posts:
            self.assertEqual((b["type"], b["time_in_force"], b["side"]), ("limit", "day", "buy"))
            self.assertTrue(b["client_order_id"].startswith("core-r-20261201-"))
            self.assertNotIn("order_class", b)
        self.assertTrue(all(m in ("GET", "POST") for m, _ in self.f.calls))
        self.assertTrue(r["after"]["reconciliation"]["ok"])
        r2 = self.executor().run()                                          # повтор в ту же сессию
        self.assertEqual(r2["schedule"]["reason"], "same_session")
        self.assertEqual(len(self.f.posts), 6)
        self.assertEqual({s["status"] for s in r2["submitted"]}, {"duplicate"})
        holdings, cost = self.executor().journal.positions()
        self.assertEqual(set(holdings), set(CP.CONTROL_UNIVERSE))
        self.assertAlmostEqual(cost, 3000.0, delta=1.0)

    def test_continuation_until_complete_then_monthly(self):
        self.approve()
        days = ["2026-12-01", "2026-12-02", "2026-12-03", "2026-12-04", "2026-12-07"]
        reasons = []
        for d in days:
            self.f.goto(d)
            r = self.executor().run()
            reasons.append((r["schedule"]["reason"], r["status"], r["plan"]["complete"], len(r["plan"]["orders"])))
        # 3 × 30 % = 90 %; округление долей вниз оставляет копейки — 4-й проход без заявок (меньше минимума) и полный
        self.assertEqual([x[0] for x in reasons[:4]], ["initial", "continuation", "continuation", "continuation"])
        self.assertEqual(reasons[3][2:], (True, 0), reasons)
        self.assertEqual(reasons[4][:2], ("not_due", "blocked"))
        holdings, cost = self.executor().journal.positions()
        self.assertAlmostEqual(cost, 9000.0, delta=1.0)
        n = len(self.f.posts)
        self.f.goto("2027-01-04")                                           # первая сессия месяца
        r = self.executor().run()
        self.assertEqual((r["schedule"]["reason"], r["status"]), ("monthly", "done"))
        self.assertEqual(len(self.f.posts), n)                              # цены не менялись — заявок нет
        st = CP.status(self.executor().journal, KillSwitch(self.ks_path), CP.CoreLimits())
        self.assertTrue(st["last_rebalance"]["complete"])

    def test_lost_reply_and_restart_recovery_without_duplicates(self):
        self.approve(FULL)
        self.f.drop_reply = True
        with mock.patch.object(CP.CoreExecutor, "_after", side_effect=RuntimeError("процесс упал")):
            with self.assertRaises(RuntimeError):                           # ответы потеряны, процесс упал
                self.executor(FULL).run()
        self.assertEqual(len(self.f.posts), 6)
        self.assertEqual({o["state"] for o in self.executor(FULL).journal.orders()}, {"unknown"})
        self.f.drop_reply = False
        ex = self.executor(FULL)                                            # «перезапуск»: новый объект, тот же журнал
        sync = ex.sync_orders()
        self.assertEqual(len(sync["changed"]), 6)
        r = ex.run()
        self.assertEqual(r["status"], "done", r["blocks"])
        self.assertEqual(len(self.f.posts), 6)                              # ни одной повторной заявки
        holdings, _ = ex.journal.positions()
        self.assertEqual({s: round(q, 6) for s, q in holdings.items()},
                         {s: round(q, 6) for s, q in self.f.positions.items()})

    def test_duplicate_at_broker_not_resent(self):
        self.approve(FULL)
        ex = self.executor(FULL)
        r = ex.core.assess(approval=ex.approval)
        o = r["plan"]["orders"][0]
        self.f.orders["x1"] = {"id": "x1", "client_order_id": o["client_order_id"], "symbol": o["symbol"],
                               "side": "buy", "qty": o["qty_str"], "status": "filled", "filled_qty": o["qty_str"],
                               "filled_avg_price": str(self.f.px[o["symbol"]])}
        self.f.positions[o["symbol"]] = o["qty"]
        res = ex._submit(o, "r-2026-12-01", {})
        self.assertEqual(res["status"], "duplicate_at_broker")
        self.assertEqual(self.f.posts, [])
        self.assertEqual(ex.journal.order(o["client_order_id"])["state"], "filled")

    def test_partial_fill_recorded_then_continued(self):
        self.approve(FULL)
        self.f.fill_mode, self.f.partial_ratio = "partial", 0.5
        r = self.executor(FULL).run()
        self.assertEqual(r["status"], "done")
        self.assertEqual(len(r["after"]["open_orders"]), 6)                 # частично исполнены, ждут
        r2 = self.executor(FULL).run()
        self.assertIn("PENDING_ORDERS", self.codes(r2))
        self.assertEqual(len(self.f.posts), 6)
        for o in list(self.f.orders.values()):
            self.f.expire(o["client_order_id"])                             # конец дня: остаток истёк
        ex = self.executor(FULL)
        ex.sync_orders()
        holdings, _ = ex.journal.positions()
        spy = next(o for o in self.f.orders.values() if o["symbol"] == "SPY")
        self.assertAlmostEqual(holdings["SPY"], float(spy["filled_qty"]), places=6)
        self.assertEqual(len(ex.journal.executions()), 6)                   # нарастающий объём не задваивается
        self.assertFalse(ex.core.last_complete(ex.journal.last_decision()))
        self.f.goto("2026-12-02")
        self.f.fill_mode = "full"
        r3 = ex.run()
        self.assertEqual((r3["schedule"]["reason"], r3["status"]), ("continuation", "done"))
        self.assertEqual(len(self.f.posts), 12)
        self.assertTrue(all(o["side"] == "buy" for o in self.f.posts[6:]))

    def test_market_closed_stale_quote_and_wide_spread_block(self):
        self.approve()
        self.f.is_open = False
        self.assertIn("MARKET_CLOSED", self.codes(self.executor().run()))
        self.f.is_open = True
        self.f.quote_age_s = 300
        self.assertIn("STALE_QUOTE", self.codes(self.executor().run()))
        self.f.quote_age_s, self.f.half_spread = 2.0, 5.0
        self.assertIn("STALE_QUOTE", self.codes(self.executor().run()))
        self.f.half_spread = 0.01
        self.f.goto("2026-12-01", 20, 50)                                   # 15:50 по Нью-Йорку
        self.assertIn("NEAR_CLOSE", self.codes(self.executor().run()))
        self.assertEqual(self.f.posts, [])

    def test_foreign_positions_orders_and_mismatch_block(self):
        self.approve(FULL)
        self.f.positions["AAPL"] = 3.0
        r = self.executor(FULL).run()
        self.assertIn("FOREIGN_POSITION", self.codes(r))
        self.f.positions.pop("AAPL")
        self.f.add_foreign_order()
        self.assertIn("FOREIGN_ORDER", self.codes(self.executor(FULL).run()))
        self.assertEqual(self.f.posts, [])
        self.f.orders.clear()
        self.assertEqual(self.executor(FULL).run()["status"], "done")
        self.f.positions["SPY"] += 1.0                                      # ручная сделка на счёте CORE
        self.f.goto("2026-12-02")
        r = self.executor(FULL).run()
        self.assertIn("LEDGER_MISMATCH", self.codes(r))
        self.assertEqual(len(self.f.posts), 6)


# ============================================================================================ просадка и остановка
class Risk(Base):
    def test_drawdown_freeze_then_owner_flatten_and_resume(self):
        self.approve(FULL)
        self.assertEqual(self.executor(FULL).run()["status"], "done")
        for s in self.f.px:
            self.f.px[s] *= 0.85                                            # −15 % по всем бумагам → NAV CORE −13,5 %
        self.f.goto("2026-12-02")
        r = self.executor(FULL).run()
        self.assertIn("DRAWDOWN_FREEZE", self.codes(r))
        self.assertGreaterEqual(r["ledger"]["drawdown_pct"], 10.0)
        n = len(self.f.posts)
        r = self.executor(FULL).run()
        self.assertIn("FROZEN", self.codes(r))                              # заморозка держится до решения владельца
        self.assertEqual(len(self.f.posts), n)
        f = self.executor(FULL).flatten()
        self.assertEqual(f["status"], "done", f.get("blocks"))
        self.assertEqual({p["side"] for p in self.f.posts[n:]}, {"sell"})
        self.assertEqual(self.f.positions, {})
        ex = self.executor(FULL)
        self.assertEqual(ex.journal.positions()[0], {})
        with self.assertRaises(CP.CoreBlocked):
            CP.resume(ex.journal, ex.core.ks, confirm=lambda: "нет")
        st = ex.core.ledger_state({})
        CP.resume(ex.journal, ex.core.ks, confirm=lambda: "ДА", state=st)
        st2 = ex.core.ledger_state({})
        self.assertFalse(st2["frozen"])
        self.assertEqual(st2["drawdown_pct"], 0.0)                          # пик отсчитывается заново

    def test_emergency_stop_own_file_and_cancels_only_core_orders(self):
        self.approve(FULL)
        self.f.fill_mode = "none"
        self.executor(FULL).run()
        foreign = self.f.add_foreign_order("DIA", "cp-satellite-xyz")
        sat_ks = self.d / "alpaca_paper.killswitch.json"
        ex = self.executor(FULL)
        CP.emergency_stop(ex.core.ks, ex.journal, "тест остановки")
        self.assertTrue(KillSwitch(self.ks_path).engaged)
        self.assertFalse(sat_ks.exists())                                   # файл SATELLITE не затронут
        out = ex.cancel_open("тест остановки")
        self.assertEqual(len(out["canceled"]), 6)
        self.assertEqual(self.f.orders[foreign["id"]]["status"], "new")     # чужая заявка не тронута
        self.f.orders.pop(foreign["id"])
        self.f.goto("2026-12-02")
        r = self.executor(FULL).run()
        self.assertIn("KILL_SWITCH", self.codes(r))
        self.assertEqual(len(self.f.posts), 6)


class Journal(Base):
    def test_executions_and_decisions_append_only(self):
        self.approve(FULL)
        ex = self.executor(FULL)
        ex.run()
        con = sqlite3.connect(str(self.db))
        try:
            for sql in ("UPDATE executions SET cum_qty=0", "DELETE FROM executions", "UPDATE decisions SET plan='{}'",
                        "DELETE FROM decisions", "DELETE FROM orders", "DELETE FROM events", "UPDATE nav SET nav=0"):
                with self.assertRaises(sqlite3.DatabaseError, msg=sql):
                    con.execute(sql)
        finally:
            con.close()
        ro = CP.CoreJournal(self.db, readonly=True)
        try:
            with self.assertRaises((CP.CoreWriteForbidden, sqlite3.DatabaseError)):
                ro.event("x", {})
        finally:
            ro.close()


class Docs(unittest.TestCase):
    def test_owner_doc_and_texts_wording(self):
        text = DOC.read_text(encoding="utf-8")
        for must in ("OWNER_CAPS", "не меняются", "эталон", "отдельн", "dry-run", "approve", "stop", "status", "ДА"):
            self.assertIn(must, text)
        for path in (DOC, SRC, SCRIPT, ROOT / "tests" / "fake_alpaca_core.py"):
            low = path.read_text(encoding="utf-8").lower()
            for w in ("покупай", "продавай", "входи", "сигнал"):
                self.assertNotIn(w, low, f"{path.name}: {w}")


if __name__ == "__main__":
    unittest.main()
