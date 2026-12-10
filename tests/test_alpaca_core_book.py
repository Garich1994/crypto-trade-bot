"""Alpaca Shadow, профиль CORE: книги портфельных моделей (полные веса, дробные акции, деньги в BIL), дивиденды и
сплиты по корпоративным действиям, ожидание данных, сверка, аддитивная миграция журнала, изоляция от книг с
лимитами владельца и ЖЁСТКИЙ запрет заявок. Только временные базы и подменный Alpaca: без сети и ключей."""
from __future__ import annotations

import ast
import json
import math
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import numpy as np

from brokers.alpaca import core_book as CB
from brokers.alpaca import shadow_desk as SD
from brokers.mt5.demo_engine import OWNER_CAPS
from strategy_lab import core_models as CM
from tests.fake_alpaca_market import FakeMarket, at, sessions

ROOT = Path(__file__).resolve().parent.parent
DAYS = sessions("2025-06-02", "2027-01-29")
BPS = (2.0 + 3.0) / 1e4
CORE_SYMS = ("SPY", "EFA", "IEF", "TLT", "GLD", "VNQ", "BIL")


def market(seed: int = 11) -> FakeMarket:
    m = FakeMarket(DAYS)
    rng = np.random.default_rng(seed)
    base = {"SPY": 600.0, "EFA": 85.0, "IEF": 95.0, "TLT": 88.0, "GLD": 300.0, "VNQ": 90.0, "BIL": 91.5,
            "QQQ": 600.0, "IWM": 230.0}
    vol = {"SPY": 0.010, "EFA": 0.011, "IEF": 0.004, "TLT": 0.009, "GLD": 0.009, "VNQ": 0.013, "BIL": 0.0002,
           "QQQ": 0.012, "IWM": 0.014}
    for s, p in base.items():
        for d in DAYS:
            o = p * (1 + rng.normal(0, vol[s] / 3))
            p = p * (1 + rng.normal(0.0002, vol[s]))
            m.set_px(s, d, round(o, 4), round(p, 4))
    return m


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "shadow_desk.db"
        self.m = market()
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


class Lifecycle(Base):
    def test_register_plan_fill_full_weights_fractional_no_owner_caps(self):
        r = self.run_at("2026-11-30")
        core = r["core"]
        self.assertEqual(core["status"], "ok", core)
        books = {b["strategy_id"]: b for b in self.q("SELECT * FROM core_books")}
        self.assertEqual(set(books), {m.strategy_id for m in CB.CORE_MODELS})
        ctrl = self.j.book("control_ew_etf")
        for b in books.values():
            self.assertEqual((b["capital_usd"], b["capital_source"], b["start_session"]),
                             (ctrl["capital_usd"], "control_ew_etf_capital", "2026-11-30"))
        st = {x["strategy_id"]: x["state"] for x in core["rebalances"]}
        self.assertEqual(set(st.values()), {"planned"}, core["rebalances"])
        orders = self.q("SELECT * FROM core_orders WHERE strategy_id='core_ew6'")
        self.assertEqual({o["symbol"] for o in orders}, set(CM.RISKY), "6 позиций — лимит 3 позиций не применяется")
        self.assertTrue(any(o["qty"] != int(o["qty"]) for o in orders), "дробные акции")
        # исполнение по открытию следующей сессии + издержки; полные веса (≈ 1/6 капитала, а не ≤ 1000 USD)
        r2 = self.run_at("2026-12-01")
        self.assertGreater(r2["core"]["fills"], 0)
        f = {x["symbol"]: x for x in self.q("SELECT * FROM core_fills WHERE strategy_id='core_ew6'")}
        o, _ = self.m.oc("SPY", "2026-12-01")
        self.assertAlmostEqual(f["SPY"]["fill_px"], o * (1 + BPS))
        self.assertAlmostEqual(f["SPY"]["cost_usd"], f["SPY"]["qty"] * o * BPS)
        self.assertGreater(f["SPY"]["qty"] * f["SPY"]["fill_px"], OWNER_CAPS["max_position_usd"] * 10)
        mk = self.q("SELECT * FROM core_marks WHERE strategy_id='core_ew6' ORDER BY session")
        self.assertEqual([x["session"] for x in mk], ["2026-11-30", "2026-12-01"])
        w = json.loads(mk[-1]["weights"])
        self.assertEqual(set(w), set(CM.RISKY))
        self.assertAlmostEqual(sum(w.values()), 1.0, delta=0.002)
        b6040 = {x["symbol"]: x["qty"] for x in self.q("SELECT * FROM core_positions WHERE strategy_id='core_6040'")}
        self.assertEqual(set(b6040), {"SPY", "IEF"})
        self.assertTrue(r2["core"]["reconcile"]["ok"])
        # повтор в тот же вечер ничего не дублирует
        n = len(self.q("SELECT * FROM core_fills"))
        r3 = self.run_at("2026-12-01", mm=50)
        self.assertEqual((r3["core"]["fills"], r3["core"]["rebalances"]), (0, []))
        self.assertEqual(len(self.q("SELECT * FROM core_fills")), n)

    def test_cash_weight_goes_to_bil_and_month_end_rebalance(self):
        self.run_at("2026-11-30")
        self.run_at("2026-12-01")
        for x in self.q("SELECT * FROM core_rebalances"):
            w = json.loads(x["weights"])
            self.assertAlmostEqual(sum(w.values()), 1.0, places=6, msg=x["strategy_id"])
        vt = json.loads(self.q("SELECT weights FROM core_rebalances WHERE strategy_id='core_voltgt'")[0]["weights"])
        risky = sum(v for k, v in vt.items() if k != "BIL")
        self.assertAlmostEqual(vt.get("BIL", 0.0), 1 - risky, places=9)
        gem = json.loads(self.q("SELECT weights FROM core_rebalances WHERE strategy_id='core_gem'")[0]["weights"])
        self.assertEqual(len(gem), 1, "GEM — 100 % в одном фонде")
        r = self.run_at("2026-12-31")
        dec = {x["strategy_id"]: x["decision_session"] for x in r["core"]["rebalances"]}
        self.assertEqual(set(dec.values()), {"2026-12-31"})
        r = self.run_at("2027-01-04")
        self.assertGreater(r["core"]["fills"], 0)
        self.assertTrue(r["core"]["reconcile"]["ok"])

    def test_dividend_and_split_from_corporate_actions(self):
        self.run_at("2026-11-30")
        self.run_at("2026-12-01")
        q_spy = self.q("SELECT qty FROM core_positions WHERE strategy_id='core_ew6' AND symbol='SPY'")[0]["qty"]
        q_tlt = self.q("SELECT qty FROM core_positions WHERE strategy_id='core_ew6' AND symbol='TLT'")[0]["qty"]
        cash0 = self.q("SELECT cash_usd FROM core_books WHERE strategy_id='core_ew6'")[0]["cash_usd"]
        self.m.actions = [
            {"type": "cash_dividends", "id": "div-spy-1", "symbol": "SPY", "ex_date": "2026-12-03", "rate": 2.0,
             "payable_date": "2026-12-08"},
            {"type": "forward_splits", "id": "split-tlt-1", "symbol": "TLT", "ex_date": "2026-12-04", "new_rate": 2.0,
             "old_rate": 1.0}]
        r = self.run_at("2026-12-04")
        self.assertEqual((r["core"]["dividends"] >= 1, r["core"]["splits"] >= 1), (True, True))
        ca = {x["action_id"]: x for x in self.q("SELECT * FROM core_corp_actions WHERE strategy_id='core_ew6'")}
        self.assertAlmostEqual(ca["div-spy-1"]["cash_usd"], q_spy * 2.0)
        self.assertEqual(ca["div-spy-1"]["applied_session"], "2026-12-03")
        cash1 = self.q("SELECT cash_usd FROM core_books WHERE strategy_id='core_ew6'")[0]["cash_usd"]
        self.assertAlmostEqual(cash1 - cash0, q_spy * 2.0)
        q_tlt2 = self.q("SELECT qty FROM core_positions WHERE strategy_id='core_ew6' AND symbol='TLT'")[0]["qty"]
        self.assertAlmostEqual(q_tlt2, round(q_tlt * 2, 6))
        self.assertTrue(r["core"]["reconcile"]["ok"])
        # повтор не начисляет второй раз
        self.run_at("2026-12-04", mm=55)
        self.assertEqual(len(self.q("SELECT * FROM core_corp_actions WHERE strategy_id='core_ew6'")), 2)
        s = SD.summarize(self.j.con, now=self.m.now)["core"]
        bk = {b["strategy_id"]: b for b in s["books"]}
        self.assertAlmostEqual(bk["core_ew6"]["dividends_usd"], round(q_spy * 2.0, 2))

    def test_dividend_entitlement_is_position_before_ex_date_even_if_published_late(self):
        self.run_at("2026-11-30")
        # ex-date = сессия первого исполнения: на закрытие 11-30 позиции не было — права нет ни сейчас, ни позже
        self.m.actions = [{"type": "cash_dividends", "id": "div-ief-0", "symbol": "IEF", "ex_date": "2026-12-01",
                           "rate": 0.3}]
        self.run_at("2026-12-01")
        self.run_at("2026-12-02")
        self.assertEqual(self.q("SELECT * FROM core_corp_actions"), [])
        q_ief = self.q("SELECT qty FROM core_positions WHERE strategy_id='core_6040' AND symbol='IEF'")[0]["qty"]
        cash0 = self.q("SELECT cash_usd FROM core_books WHERE strategy_id='core_6040'")[0]["cash_usd"]
        # дивиденд с ex-date 12-02 опубликован с опозданием — виден только в проходе 12-03: начисляется один раз
        self.m.actions.append({"type": "cash_dividends", "id": "div-ief-1", "symbol": "IEF", "ex_date": "2026-12-02",
                               "rate": 0.25})
        r = self.run_at("2026-12-03")
        ca = self.q("SELECT * FROM core_corp_actions WHERE strategy_id='core_6040'")
        self.assertEqual([(x["action_id"], x["applied_session"]) for x in ca], [("div-ief-1", "2026-12-03")])
        self.assertAlmostEqual(ca[0]["eligible_qty"], q_ief)
        cash1 = self.q("SELECT cash_usd FROM core_books WHERE strategy_id='core_6040'")[0]["cash_usd"]
        self.assertAlmostEqual(cash1 - cash0, q_ief * 0.25)
        self.assertTrue(r["core"]["reconcile"]["ok"])

    def test_missing_fill_bar_waits_then_fills_later(self):
        self.run_at("2026-11-30")
        self.m.missing.add(("VNQ", "2026-12-01"))
        r = self.run_at("2026-12-01")
        pend = self.q("SELECT * FROM core_orders WHERE strategy_id='core_ew6' AND state='pending'")
        self.assertEqual(len(pend), 6, "сессия 12-01 книги ждёт свечу VNQ целиком (она ещё может прийти)")
        marks = [x["session"] for x in self.q("SELECT session FROM core_marks WHERE strategy_id='core_ew6'")]
        self.assertEqual(marks, ["2026-11-30"], "оценка ждёт свечу VNQ")
        self.assertEqual(r["core"]["status"], "ok")
        r = self.run_at("2026-12-02")                     # свеча 12-01 так и не пришла, 12-02 есть — разрыв окончательный
        f = self.q("SELECT * FROM core_fills WHERE strategy_id='core_ew6' AND symbol='VNQ'")
        self.assertEqual(f[0]["session"], "2026-12-02")
        others = {x["session"] for x in self.q("SELECT session FROM core_fills WHERE strategy_id='core_ew6' AND "
                                               "symbol<>'VNQ'")}
        self.assertEqual(others, {"2026-12-01"}, "остальные — по открытию своей сессии 12-01")
        o = self.q("SELECT reason FROM core_orders WHERE strategy_id='core_ew6' AND symbol='VNQ'")[0]
        self.assertIn("позже", o["reason"])
        self.assertTrue(r["core"]["reconcile"]["ok"])

    def test_reconcile_repairs_from_fills(self):
        self.run_at("2026-11-30")
        self.run_at("2026-12-01")
        with self.j.tx() as c:
            c.execute("UPDATE core_positions SET qty=qty+1 WHERE strategy_id='core_ew6' AND symbol='SPY'")
            c.execute("UPDATE core_books SET cash_usd=cash_usd-5 WHERE strategy_id='core_6040'")
        rep = self.desk().core.reconcile()
        self.assertFalse(rep["ok"])
        self.assertTrue(self.desk().core.reconcile()["ok"])

    def test_version_change_requires_new_book(self):
        self.run_at("2026-11-30")
        m2 = tuple(CB.CoreModel(m.model, m.strategy_id, m.role, m.rule, version="2", universe=m.universe,
                                lookback_sessions=m.lookback_sessions) if m.model == "A" else m for m in CB.CORE_MODELS)
        r = self.run_at("2026-12-01", desk=self.desk(core_models=m2))
        self.assertEqual(r["core"]["status"], "error")
        self.assertIn("новой книгой", r["core"]["detail"])

    def test_short_history_is_skipped_with_reason_not_guessed(self):
        self.m.days = sessions("2026-11-02", "2027-01-29")        # мало истории для GTAA/GEM/HRP
        r = self.run_at("2026-11-30")
        st = {x["strategy_id"]: x for x in r["core"]["rebalances"]}
        self.assertEqual(st["core_ew6"]["state"], "planned")
        for sid in ("core_gtaa5", "core_gem", "core_voltgt", "core_hrp6"):
            self.assertEqual(st[sid]["state"], "skipped", sid)
            self.assertIn("history", st[sid]["note"])


class Isolation(Base):
    def test_owner_limit_books_identical_with_and_without_core(self):
        other = Path(self.tmp.name) / "plain.db"
        j2 = SD.ShadowJournal(other, clock=self.m.clock)
        try:
            for d in ("2026-11-30", "2026-12-01", "2026-12-31", "2027-01-04"):
                self.run_at(d)
                self.m.now = at(d, 22, 30)
                SD.ShadowDesk(SD.MarketSource(self.m.http(), env={}, clock=self.m.clock), j2, env={},
                              clock=self.m.clock, core=False).run_once()
            for t, cols in (("orders", "strategy_id, symbol, side, qty, fill_session, state"),
                            ("fills", "strategy_id, symbol, side, qty, session, fill_px, cost_usd"),
                            ("positions", "strategy_id, symbol, qty, cost_usd"), ("marks", "strategy_id, session, equity_usd"),
                            ("books", "strategy_id, version, capital_usd, cash_usd")):
                a = self.q(f"SELECT {cols} FROM {t} ORDER BY 1, 2")
                b = [dict(r) for r in j2.con.execute(f"SELECT {cols} FROM {t} ORDER BY 1, 2").fetchall()]
                self.assertEqual(a, b, t)
        finally:
            j2.close()

    def test_core_error_does_not_touch_owner_limit_books(self):
        with mock.patch.object(CB.CoreDesk, "step", side_effect=RuntimeError("сбой CORE")):
            r = self.run_at("2026-11-30")
        self.assertEqual(r["status"], "ok")
        self.assertEqual(r["core"]["status"], "error")
        self.assertEqual(len(self.q("SELECT * FROM orders")), 3)
        self.assertEqual(self.q("SELECT kind FROM events WHERE kind='core_error'")[0]["kind"], "core_error")
        s = SD.summarize(self.j.con, now=self.m.now)
        self.assertEqual(s["runs"]["core_last_status"], "error")

    def test_core_migration_or_import_failure_does_not_stop_owner_limit_books(self):
        other = Path(self.tmp.name) / "nomig.db"
        with mock.patch.object(CB, "migrate", side_effect=RuntimeError("сбой миграции")):
            j2 = SD.ShadowJournal(other, clock=self.m.clock)
        try:
            self.assertIn("сбой миграции", j2.core_error)
            self.m.now = at("2026-11-30", 22, 30)
            r = SD.ShadowDesk(SD.MarketSource(self.m.http(), env={}, clock=self.m.clock), j2, env={},
                              clock=self.m.clock).run_once()
            self.assertEqual((r["status"], r["core"]["status"]), ("ok", "error"))
            self.assertEqual(len(j2.q("SELECT * FROM orders")), 3)
            s = SD.summarize(j2.con, now=self.m.now)
            self.assertEqual((s["books"][0]["strategy_id"], s["core"]["status"]), ("control_ew_etf", "not_started"))
            with mock.patch.object(CB, "summarize_core", side_effect=KeyError("x")):
                s = SD.summarize(j2.con, now=self.m.now)
            self.assertEqual((s["books"][0]["strategy_id"], s["core"]["status"]), ("control_ew_etf", "error"))
            with mock.patch.object(CB, "CoreDesk", side_effect=ImportError("нет numpy")):
                d = SD.ShadowDesk(SD.MarketSource(self.m.http(), env={}, clock=self.m.clock), j2, env={},
                                  clock=self.m.clock)
            self.m.now = at("2026-12-01", 22, 30)
            r = d.run_once()
            self.assertEqual((r["status"], r["core"]["status"]), ("ok", "error"))
            self.assertIn("нет numpy", r["core"]["detail"])
        finally:
            j2.close()

    def test_owner_caps_unchanged(self):
        from brokers.alpaca.paper import PaperLimits
        L = PaperLimits.owner({})
        self.assertEqual((L.max_open_positions, L.max_position_usd), (OWNER_CAPS["max_open_positions"],
                                                                     OWNER_CAPS["max_position_usd"]))
        self.assertEqual((SD.CONTROL.strategy_id, SD.CONTROL.version, SD.CONTROL.universe),
                         ("control_ew_etf", "1", ("SPY", "TLT", "GLD", "QQQ", "IWM", "EFA")))


class Migration(unittest.TestCase):
    def test_old_journal_gets_only_new_tables(self):
        with tempfile.TemporaryDirectory() as t:
            p = Path(t) / "old.db"
            con = sqlite3.connect(p)
            con.executescript(SD.SCHEMA)
            con.execute("INSERT INTO meta VALUES ('desk_version', 'alpaca-shadow-1')")
            con.execute("INSERT INTO books VALUES ('control_ew_etf','1','control','[]','r',99999.97,'paper_equity_at_start',"
                        "99999.97,'2026-12-09',1,'{}')")
            con.execute("INSERT INTO orders VALUES ('o1','r1','control_ew_etf','SPY','buy',1,'2026-12-10','pending',NULL,1,1)")
            con.commit()
            before = {r[0]: r[1] for r in con.execute("SELECT name, sql FROM sqlite_master")}
            con.close()
            j = SD.ShadowJournal(p)
            after = {r[0]: r[1] for r in j.con.execute("SELECT name, sql FROM sqlite_master")}
            self.assertEqual({k: after[k] for k in before}, before, "старые таблицы и триггеры не изменены")
            self.assertTrue({"core_books", "core_orders", "core_fills", "core_positions", "core_marks",
                             "core_rebalances", "core_corp_actions"} <= set(after))
            self.assertEqual(j.q("SELECT * FROM orders")[0]["qty"], 1)
            self.assertEqual(j.q("SELECT v FROM meta WHERE k='desk_version'")[0]["v"], "alpaca-shadow-1")
            j.close()
            j = SD.ShadowJournal(p)                       # повторное открытие — без изменений и ошибок
            j.close()
            ro = sqlite3.connect(f"{p.resolve().as_uri()}?mode=ro", uri=True)
            s = SD.summarize(ro)
            ro.close()
            self.assertEqual((s["books"][0]["strategy_id"], s["core"]["status"], s["core"]["books"]),
                             ("control_ew_etf", "ok", []))

    def test_summary_of_unmigrated_readonly_journal(self):
        with tempfile.TemporaryDirectory() as t:
            p = Path(t) / "old.db"
            con = sqlite3.connect(p)
            con.executescript(SD.SCHEMA)
            con.commit()
            con.close()
            ro = sqlite3.connect(f"{p.resolve().as_uri()}?mode=ro", uri=True)
            self.assertEqual(SD.summarize(ro)["core"]["status"], "not_started")
            ro.close()


class Results(Base):
    def test_summary_no_prices_no_forbidden_keys_and_comparison(self):
        from brokers.mt5.research import summary
        self.m.set_px("SPY", "2026-12-01", 612.3457, 613.9753)
        self.m.set_px("SPY", "2026-12-02", 614.2591, 615.8137)
        for d in ("2026-11-30", "2026-12-01", "2026-12-02"):
            self.run_at(d)
        s = SD.summarize(self.j.con, now=self.m.now)
        core = s["core"]
        self.assertEqual(core["status"], "ok")
        bk = {b["strategy_id"]: b for b in core["books"]}
        self.assertEqual(bk["core_ew6"]["role"], "control")
        self.assertIn("benchmark / managed beta experiment", bk["core_gem"]["label"])
        self.assertIn("исследовательская модель", bk["core_gem"]["label"])
        self.assertIsNone(bk["core_ew6"]["vs_ew6_pp"])
        self.assertIsNotNone(bk["core_gem"]["vs_ew6_pp"])
        self.assertIsNotNone(bk["core_gem"]["vs_6040_pp"])
        self.assertAlmostEqual(sum(a["weight_pct"] for a in bk["core_ew6"]["allocation"]),
                               bk["core_ew6"]["exposure_pct"], delta=0.05)
        bad = set()

        def walk(x):
            if isinstance(x, dict):
                bad.update(k for k in x if k in summary._FORBIDDEN_KEYS | {"ref_px", "fill_px", "last_px"})
                [walk(v) for v in x.values()]
            elif isinstance(x, list):
                [walk(v) for v in x]
        walk(s)
        self.assertEqual(bad, set())
        txt = json.dumps(s)
        for px in ("612.3457", "613.9753", "614.2591", "615.8137", f"{612.3457 * (1 + BPS):.4f}"):
            self.assertNotIn(px, txt)
        self.assertLess(len(txt.encode()), 30_000)


    def test_owner_payload_has_core_group_within_size_and_receiver_rules(self):
        import re
        from brokers.alpaca import owner_results as ALP
        from brokers.mt5 import owner_results as R
        for d in ("2026-11-30", "2026-12-01", "2026-12-02", "2026-12-31", "2027-01-04"):
            self.run_at(d)
        self.j.close()
        v = ALP.shadow_view(self.path, now=self.m.now)
        self.j = SD.ShadowJournal(self.path, clock=self.m.clock)
        self.assertEqual(v["status"], "ok")
        self.assertEqual(len(v["core"]["books"]), len(CB.CORE_MODELS))
        self.assertEqual(v["books"][0]["strategy_id"], "control_ew_etf")
        rx = (ROOT / "scripts" / "mt5_sync_receive.sh").read_text(encoding="utf-8")
        recv = set(re.findall(r'"(\w+)"', rx.split("FORBIDDEN = {", 1)[1].split("}", 1)[0]))
        found = set()

        def walk(x):
            if isinstance(x, dict):
                found.update(k for k in x if k in recv)
                [walk(y) for y in x.values()]
            elif isinstance(x, list):
                [walk(y) for y in x]
        walk(v)
        self.assertEqual(found, set())
        self.assertLess(len(json.dumps(v, ensure_ascii=False).encode("utf-8")), 40_000)
        act = R.agents_activity(Path(self.tmp.name), None, None, alpaca_shadow=v)["alpaca_shadow"]
        self.assertEqual((act["books"], act["core_books"]), (1, len(CB.CORE_MODELS)))


class NoOrders(unittest.TestCase):
    def test_core_module_has_no_order_path(self):
        rel = "brokers/alpaca/core_book.py"
        src = (ROOT / rel).read_text(encoding="utf-8")
        tree = ast.parse(src)
        for n in ast.walk(tree):
            if isinstance(n, ast.Constant) and isinstance(n.value, str):
                for bad in ("/v2/orders", "/v2/positions"):
                    self.assertNotIn(bad, n.value)
            if isinstance(n, ast.Call) and n.args and isinstance(n.args[0], ast.Constant) \
                    and isinstance(n.args[0].value, str):
                self.assertNotIn(n.args[0].value.upper(), ("POST", "DELETE", "PATCH", "PUT"))
            if isinstance(n, (ast.Import, ast.ImportFrom)):
                mod = getattr(n, "module", None) or ""
                names = {a.name for a in n.names}
                self.assertFalse(mod in ("brokers.alpaca.paper", "brokers.alpaca.techtest", "brokers.mt5.demo_engine")
                                 or "brokers.alpaca.paper" in names, f"{rel}: импорт исполнителя")
        for word in ("AlpacaPaperEngine", "PaperDecision", "place_order", "submit_order", "testnet", "http.call(\"POST"):
            self.assertNotIn(word, src)

    def test_only_whitelisted_get_requests_in_full_cycle(self):
        with tempfile.TemporaryDirectory() as t:
            m = market()
            j = SD.ShadowJournal(Path(t) / "x.db", clock=m.clock)
            try:
                for d in ("2026-11-30", "2026-12-01", "2026-12-31", "2027-01-04"):
                    m.now = at(d, 22, 30)
                    r = SD.ShadowDesk(SD.MarketSource(m.http(), env={}, clock=m.clock), j, env={}, clock=m.clock).run_once()
                    self.assertEqual(r["core"]["status"], "ok", r["core"])
            finally:
                j.close()
        self.assertEqual(m.writes, [])
        self.assertTrue(all(x == "GET" for x, _ in m.calls))
        self.assertTrue({u.split(".markets", 1)[1].split("?")[0] for _, u in m.calls} <= SD.DESK_READ_PATHS)
        self.assertIn("/v1/corporate-actions", {u.split(".markets", 1)[1].split("?")[0] for _, u in m.calls})

    def test_wording(self):
        for rel in ("brokers/alpaca/core_book.py", "strategy_lab/core.py", "scripts/research_core.py"):
            txt = (ROOT / rel).read_text(encoding="utf-8").lower()
            for w in ("покупай", "продавай", "входи", "сигнал"):
                self.assertNotIn(w, txt, f"{rel}: «{w}»")


if __name__ == "__main__":
    unittest.main()
