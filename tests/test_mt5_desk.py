"""Торговый отдел MT5 (brokers/mt5/desk.py): допуски владельца, два режима, цепочка ролей, журнал решений.

Подменный терминал (tests/fake_mt5.py), без сети. Семейство правил подменяется тестовым, чтобы условие на
последнем закрытом баре задавалось явно (сами семейства проверяются в tests/test_mt5_research.py).
"""
from __future__ import annotations

import json
import math
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest import mock

import numpy as np

from brokers.mt5 import desk as D
from brokers.mt5.client import MT5Client, MT5Unavailable
from brokers.mt5.demo_engine import Ledger, MT5DemoEngine
from brokers.mt5.research import families as FAM
from execution.killswitch import KillSwitch
from tests.fake_mt5 import FakeMT5

FORBIDDEN = ("покупай", "продавай", "входи", "сигнал")
PIN = {"MT5_DEMO_ALLOWED_LOGIN": "5012345", "MT5_DEMO_EXECUTION": "1"}
GOOD = {"oos": {"expectancy_r": 0.09, "profit_factor": 1.15, "trades": 40},
        "oos_stress_costs": {"expectancy_r": 0.01}, "random_control": {"beats_random": False}}


def fx_sym(name, base, quote, bid, spread_pts, digits, tick_value):
    pt = 10.0 ** -digits
    return dict(name=name, path=f"Forex\\{name}", description=name, currency_base=base, currency_profit=quote,
                currency_margin=base, digits=digits, point=pt, trade_calc_mode=0, trade_mode=4,
                trade_contract_size=100000.0, trade_tick_size=pt, trade_tick_value=tick_value, volume_min=0.01,
                volume_max=500.0, volume_step=0.01, volume_limit=0.0, swap_mode=1, swap_long=-1.0, swap_short=0.5,
                swap_rollover3days=3, trade_stops_level=0, trade_freeze_level=0, filling_mode=1, order_mode=127,
                margin_initial=0.0, margin_maintenance=0.0, spread=spread_pts, spread_float=True, visible=True,
                exchange="", isin="", bid=bid, ask=round(bid + spread_pts * pt, digits))


def rows(sym, tf, now, base, amp, n=1000, closed_ago=60):
    """Закрытые часовые бары; последний закрылся `closed_ago` секунд назад."""
    out, prev = [], base
    for i in range(n):
        c = base + amp * math.sin(i / 5) + amp * 0.01 * i
        t = (now - closed_ago - (n - i) * 3600) * 1000
        out.append({"listing_id": f"{sym}@mt5:MetaQuotes-Demo", "tf": tf, "open_time_ms": t, "open": prev,
                    "high": max(prev, c) + amp / 4, "low": min(prev, c) - amp / 4, "close": c, "tick_volume": 100,
                    "spread_points": 2, "real_volume": 0, "closed": True})
        prev = c
    return out


BASES = {"USDJPY": (150.0, 0.2), "EURUSD": (1.08, 0.002), "AUDUSD": (0.65, 0.0015), "NZDUSD": (0.59, 0.0015)}


class Reg:
    def __init__(self, hyps, studies, perms=None):
        self.h, self.s, self.p = hyps, studies, perms or {}

    def hypotheses(self):
        return self.h

    def study(self, sid):
        return self.s.get(sid)

    def trading_permission(self, strategy, version):
        return self.p.get((strategy, version), "none")


def hyp(hid, study, status="not_confirmed", strategy="t_fam"):
    return {"hypothesis_id": hid, "study_id": study, "strategy": strategy, "strategy_version": "1.0.0",
            "status": status, "params": json.dumps({"n": 5, "stop_atr": 1.5, "rr": 2.0})}


def study(symbols, report=GOOD, source=D.SOURCE, tf="1h"):
    return {"source": source, "tf": tf, "symbols": symbols, "report": report}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.f = FakeMT5()
        # 0.01 лота USDJPY ≈ 1000 USD — ровно лимит владельца; стоимость тика чуть ниже, чтобы номинал был < 1000
        self.f.syms["USDJPY"] = fx_sym("USDJPY", "USD", "JPY", 150.000, 2, 3, 0.6666)
        self.f.syms["AUDUSD"] = fx_sym("AUDUSD", "AUD", "USD", 0.65000, 2, 5, 1.0)
        self.f.syms["NZDUSD"] = fx_sym("NZDUSD", "NZD", "USD", 0.59000, 2, 5, 1.0)
        self.f.syms["EURUSD"]["spread"] = 2
        self.now0 = self.f.now
        self.c = MT5Client(self.f, clock=lambda: self.f.now, sleep=lambda s: None)
        self.c.connect()
        self.c.candles = self._candles
        self.side = {}                                   # символ → сторона условия на последнем баре
        fam = NS(label="Тестовое семейство", description="условие задаётся тестом")
        self.patch = mock.patch.dict(FAM.FAMILIES, {"t_fam": (fam, self._fn)})
        self.patch.start()
        self.store = D.DeskStore(Path(self.tmp.name) / "desk.db", clock=lambda: self.f.now)
        self.reg = Reg([hyp("h1", "s1")], {"s1": study(["USDJPY"])})

    def tearDown(self):
        self.patch.stop()
        self.store.close()
        for e in getattr(self, "engines", []):
            e.ledger._con.close()
        self.tmp.cleanup()

    def _candles(self, sym, tf, a, b):
        if sym not in BASES:
            raise MT5Unavailable(f"{sym}: символа нет на сервере")       # сосед по корреляции может отсутствовать
        return rows(sym, tf, self.now0, *BASES[sym])

    def _fn(self, b, p):
        lo, sh = np.zeros(len(b), bool), np.zeros(len(b), bool)
        s = self.side.get(b.symbol)
        if s == "buy":
            lo[-1] = True
        elif s == "sell":
            sh[-1] = True
        return lo, sh

    def desk(self, env=None):
        env = PIN if env is None else env
        self.eng = MT5DemoEngine(self.c, Ledger(Path(self.tmp.name) / "ledger.db", clock=lambda: self.f.now),
                                 KillSwitch(Path(self.tmp.name) / "ks.json"), env=env)
        self.engines = getattr(self, "engines", []) + [self.eng]
        return D.TradingDesk(self.c, self.eng, self.reg, self.store, env=env,
                             status_path=Path(self.tmp.name) / "desk_status.json")

    def admit(self, mode="experimental"):
        for c in D.candidates(self.reg):
            if c["eligible"][mode]:
                self.store.grant(c, mode, actor="owner")

    def switch_on(self):
        self.store.set_setting("execution", "experimental_on", actor="owner")


class Eligibility(Base):
    def test_experimental_and_validated_rules(self):
        bad = {**GOOD, "oos": {"expectancy_r": -0.05, "profit_factor": 0.9}}
        stress = {**GOOD, "oos_stress_costs": {"expectancy_r": -0.01}}
        self.reg = Reg([hyp("ok", "s1"), hyp("neg", "s2"), hyp("stress", "s3"), hyp("is", "s1", "insufficient_is"),
                        hyp("pair", "s1", strategy="pair_spread"), hyp("crypto", "s4"),
                        hyp("conf", "s1", "confirmed_oos")],
                       {"s1": study(["USDJPY"]), "s2": study(["USDJPY"], bad), "s3": study(["USDJPY"], stress),
                        "s4": study(["BTCUSDT"], source="binance")}, {("t_fam", "1.0.0"): "paper"})
        fw = {"conf": {"status": "passed", "trades": 31, "expectancy_r": 0.1}}
        c = {x["hypothesis_id"]: x for x in D.candidates(self.reg, forward_stats=fw.get)}
        self.assertNotIn("crypto", c)                                    # другой источник — не этот отдел
        self.assertEqual({k for k, v in c.items() if v["eligible"]["experimental"]}, {"ok", "conf"})
        self.assertEqual({k for k, v in c.items() if v["eligible"]["validated"]}, {"conf"})
        self.assertTrue(any("стресс" in w for w in c["stress"]["why_not"]["experimental"]))
        self.assertTrue(any("confirmed_oos" in w for w in c["ok"]["why_not"]["validated"]))
        for bad_fw in ({"status": "observing", "trades": 12, "expectancy_r": 0.4},     # мало сделок, срок не вышел
                       {"status": "failed", "trades": 40, "expectancy_r": -0.1}):
            fw["conf"] = bad_fw
            c = {x["hypothesis_id"]: x for x in D.candidates(self.reg, forward_stats=fw.get)}
            self.assertFalse(c["conf"]["eligible"]["validated"])
            self.assertTrue(c["conf"]["eligible"]["experimental"])

    def test_forward_stats_read_latest_evaluation(self):
        p = Path(self.tmp.name) / "forward.db"
        con = sqlite3.connect(p)
        con.execute("CREATE TABLE evaluations (hypothesis_id, at, last_bar_t, trades, expectancy_r, sum_r, win_rate, "
                    "trades_sha, body)")
        for at, st in ((1, "observing"), (2, "passed")):
            con.execute("INSERT INTO evaluations VALUES (?,?,?,?,?,?,?,?,?)",
                        ("h1", at, 0, 31, 0.1, 3.1, 0.5, "", json.dumps({"status": st, "trades": 31,
                                                                          "expectancy_r": 0.1})))
        con.commit()
        con.close()
        self.assertEqual(D.forward_stats_from(p)("h1")["status"], "passed")
        self.assertIsNone(D.forward_stats_from(Path(self.tmp.name) / "none.db")("h1"))

    def test_only_owner_grants_and_switches(self):
        c = D.candidates(self.reg)[0]
        with self.assertRaises(D.DeskError):
            self.store.grant(c, "experimental", actor="ai_director")
        with self.assertRaises(D.DeskError):
            self.store.grant(c, "validated", actor="owner")             # не проходит условия режима
        with self.assertRaises(D.DeskError):
            self.store.set_setting("execution", "experimental_on", actor="risk.risk_manager")
        self.store.grant(c, "experimental", actor="owner")
        self.switch_on()
        self.assertEqual([x["value"] for x in self.store.settings_log()], ["experimental_on"])
        self.store.revoke("h1", actor="owner")
        self.assertEqual(self.store.admissions(), [])
        with self.assertRaises(sqlite3.DatabaseError):
            self.store._con.execute("DELETE FROM admissions")


class Observe(Base):
    def test_no_admission_is_idle_without_activity(self):
        self.side["USDJPY"] = "buy"
        rep = self.desk().step()
        self.assertIn("сделки ради активности не совершаются", rep["idle_reason"])
        self.assertEqual((rep["candidates"], self.f.sent), ([], []))

    def test_observe_logs_candidate_and_sends_nothing(self):
        self.admit()
        self.side["USDJPY"] = "buy"
        rep = self.desk().step()                                         # владелец не включил эксперимент
        self.assertEqual(rep["mode"], "observe")
        self.assertEqual(len(rep["candidates"]), 1)
        self.assertEqual((self.f.sent, rep["external_orders_sent"]), ([], 0))
        out = [d["outcome"] for d in self.store.decisions(symbol="USDJPY")]
        self.assertEqual(out, ["observed", "candidate"])
        cand = rep["candidates"][0]
        self.assertEqual((cand["mode"], cand["regime"].count("/")), ("experimental", 1))
        self.assertAlmostEqual(cand["volume"], 0.01)
        self.assertLessEqual(cand["risk"]["notional_usd"], 1000)
        saved = (Path(self.tmp.name) / "desk_status.json").read_text(encoding="utf-8")
        self.assertNotIn("5012345", saved)

    def test_switch_without_login_pin_or_wrong_account_stays_observe(self):
        self.admit()
        self.switch_on()
        self.side["USDJPY"] = "buy"
        self.assertEqual(self.desk(env={}).step()["mode"], "observe")
        self.assertEqual(self.desk(env={**PIN, "MT5_DEMO_ALLOWED_LOGIN": "7777903"}).step()["mode"], "observe")
        self.assertEqual(self.desk(env={**PIN, "MT5_DEMO_EXECUTION": ""}).step()["mode"], "observe")
        self.assertEqual(self.f.sent, [])

    def test_same_tail_other_full_login_stays_observe(self):
        self.admit()
        self.switch_on()
        self.side["USDJPY"] = "buy"
        self.assertEqual(self.desk(env={**PIN, "MT5_DEMO_ALLOWED_LOGIN": "9999345"}).step()["mode"], "observe")
        self.assertEqual(self.f.sent, [])

    def test_stale_admission_is_dropped(self):
        self.admit()
        self.reg.s["s1"] = study(["USDJPY"], {**GOOD, "oos": {"expectancy_r": -0.1, "profit_factor": 0.8}})
        self.side["USDJPY"] = "buy"
        rep = self.desk().step()
        self.assertEqual(rep["admitted"], [])
        self.assertEqual(self.store.decisions(code="ADMISSION_STALE")[0]["outcome"], "refused")

    def test_changed_rule_needs_new_check_and_new_grant(self):
        self.admit()
        self.side["USDJPY"] = "buy"
        fam = FAM.FAMILIES["t_fam"][0]

        def changed(b, p):                                               # «улучшенная» версия правила
            lo, sh = self._fn(b, p)
            return lo, sh
        FAM.FAMILIES["t_fam"] = (fam, changed)
        rep = self.desk().step()
        self.assertEqual((rep["admitted"], rep["candidates"]), ([], []))
        self.assertEqual(self.store.decisions(code="RULE_CHANGED")[0]["outcome"], "refused")


class Execute(Base):
    def setUp(self):
        super().setUp()
        self.admit()
        self.switch_on()

    def test_opens_with_stop_and_target_once_per_bar(self):
        self.side["USDJPY"] = "buy"
        d = self.desk()
        rep = d.step()
        self.assertEqual((rep["mode"], rep["external_orders_sent"]), ("execute", 1))
        s = self.f.sent[0]
        self.assertLess(s["sl"], s["price"])
        self.assertGreater(s["tp"], s["price"])
        self.assertAlmostEqual((s["tp"] - s["price"]) / (s["price"] - s["sl"]), 2.0, places=2)
        it = self.eng.ledger.intents()[0]
        self.assertTrue(it["strategy"].endswith("|experimental"))
        self.assertEqual(json.loads(it["agents"]), list(D.CHAIN))
        rep = d.step()                                                   # тот же бар — решение уже принято
        self.assertEqual((rep["candidates"], len(self.f.sent)), ([], 1))

    def test_short_side_levels(self):
        self.side["USDJPY"] = "sell"
        self.desk().step()
        s = self.f.sent[0]
        self.assertGreater(s["sl"], s["price"])
        self.assertLess(s["tp"], s["price"])

    def test_late_entry_refused(self):
        self.f.now = self.now0 + 3000                                    # бар закрылся 3060 с назад (> 900)
        self.side["USDJPY"] = "buy"
        rep = self.desk().step()
        self.assertEqual([r["code"] for r in rep["refused"]], ["ENTRY_LATE"])
        self.assertEqual(self.f.sent, [])

    def test_spread_anomaly_refused(self):
        self.f.syms["USDJPY"]["ask"] = 150.010                           # 10 п. при медиане 2
        self.side["USDJPY"] = "buy"
        rep = self.desk().step()
        self.assertEqual([r["code"] for r in rep["refused"]], ["SPREAD_ANOMALY"])
        self.assertEqual(self.f.sent, [])

    def test_spread_anomaly_is_deferred_not_final(self):
        """Ролловер: широкий спред откладывает вход; когда спред нормализовался в окне входа — исполнение."""
        self.f.syms["USDJPY"]["ask"] = 150.010
        self.side["USDJPY"] = "buy"
        d = self.desk()
        rep = d.step()
        self.assertEqual(rep["refused"][0]["final"], False)
        rep = d.step()                                                   # повтор: та же отсрочка, без новой записи
        self.assertEqual(sum(1 for r in self.store.decisions(200) if r["outcome"] == "deferred"), 1)
        self.f.syms["USDJPY"]["ask"] = self.f.syms["USDJPY"]["bid"] + 0.002   # спред вернулся к 2 п.
        d.step()
        self.assertEqual(len(self.f.sent), 1)

    def test_min_lot_above_owner_cap_refused(self):
        self.reg = Reg([hyp("h2", "s2")], {"s2": study(["EURUSD"])})     # 0.01 лота EURUSD ≈ 1080 USD > 1000
        self.store.revoke("h1", actor="owner")
        self.admit()
        self.side["EURUSD"] = "buy"
        rep = self.desk().step()
        self.assertEqual([r["code"] for r in rep["refused"]], ["MIN_LOT_ABOVE_CAP"])
        self.assertEqual(self.f.sent, [])

    def test_portfolio_overlap_same_symbol_and_correlated_peer(self):
        self.reg = Reg([hyp("h1", "s1"), hyp("h2", "s1"), hyp("a", "s2"), hyp("n", "s3")],
                       {"s1": study(["USDJPY"]), "s2": study(["AUDUSD"]), "s3": study(["NZDUSD"])})
        self.admit()
        self.side.update(USDJPY="buy", AUDUSD="buy", NZDUSD="buy")
        rep = self.desk().step()
        self.assertEqual(rep["external_orders_sent"], 2)                 # USDJPY и AUDUSD
        self.assertEqual(sorted(r["code"] for r in rep["refused"]), ["PORTFOLIO_OVERLAP"] * 2)
        self.assertEqual(sorted(s["symbol"] for s in self.f.sent), ["AUDUSD", "USDJPY"])

    def test_performance_separate_by_mode(self):
        self.side["USDJPY"] = "buy"
        d = self.desk()
        d.step()
        did = self.eng.ledger.intents()[0]["decision_id"]
        self.assertEqual(self.eng.close(did, reason="тест")["status"], "closed")
        p = d.performance()
        self.assertEqual((p["experimental"]["trades"], p["validated"]["trades"]), (1, 0))
        self.assertAlmostEqual(p["experimental"]["net_usd"], -7.0, places=1)     # две комиссии по 3.5
        self.assertIn("не является доказательством", p["experimental"]["note"])
        self.assertEqual(list(p["experimental"]["by_strategy"]), ["h1"])

    def test_unknown_order_state_blocks_new_orders(self):
        self.side["USDJPY"] = "buy"
        d = self.desk()
        from brokers.mt5.demo_engine import Decision
        self.eng.ledger.insert(Decision("desk:experimental:hX:NZDUSD:1", "NZDUSD", "buy", 0.01, 0.58, 0.6, "t", "r"), {})
        self.eng.ledger.update("desk:experimental:hX:NZDUSD:1", state="unknown")
        self.eng.reconcile = lambda *a, **k: {"changed": []}             # брокер пока не отвечает о судьбе заявки
        rep = d.step()
        self.assertEqual(rep["mode"], "observe")
        self.assertIn("неизвестно", rep["mode_reason"])
        self.assertEqual(self.f.sent, [])
        self.assertEqual(self.store.decisions(code="UNKNOWN_ORDER_STATE")[0]["outcome"], "blocked")

    def test_kill_switch_blocks_and_is_logged(self):
        self.side["USDJPY"] = "buy"
        d = self.desk()
        self.eng.ks.engage("тест", by="owner")
        rep = d.step()
        self.assertEqual([r["code"] for r in rep["refused"]], ["KILL_SWITCH"])
        self.assertEqual(self.f.sent, [])
        self.assertEqual(self.store.decisions(code="KILL_SWITCH")[0]["outcome"], "blocked")


class TimeExitAndPending(Base):
    """Выход по времени — по закрытым барам (как в исследовании), отложенные ордера отдела блокируют новые заявки."""
    def setUp(self):
        super().setUp()
        self.admit()
        self.switch_on()

    def _open_one(self):
        self.side["USDJPY"] = "buy"
        d = self.desk()
        rep = d.step()
        self.assertEqual(rep["external_orders_sent"], 1)
        self.side.clear()
        return d

    def test_bars_held_counts_closed_bars_not_calendar_days(self):
        d = self._open_one()
        day = 86400
        fri = 1_765_497_600 - 3 * day                    # дневной бар условия
        bars, t = [], fri
        while len(bars) < 14:                            # 20 календарных дней ≈ 14 торговых баров (без выходных)
            t += day
            if time_gmt_weekday(t) < 5:
                bars.append({"open_time_ms": t * 1000, "closed": True})
        bars.append({"open_time_ms": (t + day) * 1000, "closed": False})   # текущий незакрытый бар не считается
        self.c.candles = lambda sym, tf, a, b: [{"open_time_ms": fri * 1000, "closed": True}] + bars
        self.assertEqual(d.bars_held("USDJPY", "1d", fri * 1000), 14)

    def test_time_exit_only_after_max_bars_closed(self):
        d = self._open_one()
        mx = FAM.MAX_BARS["1h"]
        with mock.patch.object(D.TradingDesk, "bars_held", return_value=mx - 1):
            self.desk().step()
        self.assertEqual(len(self.f.positions), 1, "до max_bars баров позиция не закрывается")
        with mock.patch.object(D.TradingDesk, "bars_held", return_value=mx):
            self.desk().step()
        self.assertEqual(len(self.f.positions), 0, "на max_bars-м закрытом баре — выход по времени")

    def test_history_unavailable_does_not_close_early(self):
        self._open_one()
        with mock.patch.object(D.TradingDesk, "bars_held", side_effect=MT5Unavailable("нет истории")):
            rep = self.desk().step()
        self.assertEqual(len(self.f.positions), 1)
        self.assertTrue(any("выход по времени" in e for e in rep["errors"]))

    def test_own_pending_order_blocks_new_orders(self):
        from brokers.mt5.demo_engine import MAGIC
        self.f.pending_orders = [NS(ticket=77, magic=MAGIC, symbol="USDJPY")]
        self.side["USDJPY"] = "buy"
        rep = self.desk().step()
        self.assertEqual((rep["mode"], rep["external_orders_sent"]), ("observe", 0))
        self.assertEqual(self.f.sent, [])
        codes = [r["code"] for r in self.store.decisions(limit=100)]
        self.assertIn("UNKNOWN_PENDING_ORDER", codes)

    def test_foreign_orders_and_positions_are_reported_not_touched(self):
        self.f.pending_orders = [NS(ticket=5, magic=0, symbol="EURUSD")]
        self.f.positions.append(NS(ticket=9, symbol="EURUSD", magic=0, comment="", type=0, volume=0.01,
                                   price_open=1.08, price_current=1.08, sl=0.0, tp=0.0))
        self.side["USDJPY"] = "buy"
        rep = self.desk().step()
        self.assertEqual(rep["external_orders_sent"], 1)
        self.assertEqual(len(rep.get("warnings") or []), 2)
        self.assertFalse(any(s.get("position") == 9 for s in self.f.sent))


def time_gmt_weekday(t):
    import time as _t
    return _t.gmtime(t).tm_wday


class Memory(Base):
    def test_journal_is_immutable_and_proposals_never_apply(self):
        self.admit()
        self.side["USDJPY"] = "buy"
        d = self.desk()
        d.step()
        with self.assertRaises(sqlite3.DatabaseError):
            self.store._con.execute("UPDATE decisions SET outcome='x'")
        with self.assertRaises(sqlite3.DatabaseError):
            self.store._con.execute("DELETE FROM decisions")
        perf = {m: {"by_strategy": {}, "by_regime": {}} for m in D.MODES}
        perf["experimental"]["by_strategy"]["h1"] = {"trades": 30, "expectancy_r": -0.2}
        perf["experimental"]["by_regime"]["range/low_vol"] = {"trades": 25, "expectancy_r": -0.3}
        self.assertEqual(sorted(d._propose(perf)), ["restudy_regime_filter:range/low_vol", "revoke_admission:h1"])
        self.assertEqual(d._propose(perf), [])                           # одно предложение — один раз
        self.assertEqual(len(self.store.admissions()), 1)                # допуск не отозван автоматически
        self.assertEqual({p["status"] for p in self.store.proposals()}, {"proposed"})

    def test_no_forbidden_words(self):
        self.admit()
        self.side["USDJPY"] = "buy"
        rep = self.desk().step()
        text = (json.dumps(rep, ensure_ascii=False) + json.dumps(self.store.decisions(), ensure_ascii=False)
                + Path(D.__file__).read_text(encoding="utf-8")).lower()
        for w in FORBIDDEN:
            self.assertNotIn(w, text)

    def test_owner_view_and_3d_counts_have_no_prices_or_login(self):
        from brokers.mt5.research import summary
        self.admit()
        self.switch_on()
        self.side["USDJPY"] = "buy"
        rep = self.desk().step()
        view = D.owner_view(self.store, rep)
        self.assertEqual([e["role"] for e in view["employees"]], list(D.CHAIN))
        self.assertTrue(all(e["kind"] == "algorithm" for e in view["employees"]))
        pm = next(e for e in view["employees"] if e["role"] == "risk.portfolio_manager")
        self.assertEqual(pm["by_outcome"], {"candidate": 1})
        cand = next(d for d in view["decisions"] if d["outcome"] == "candidate")
        self.assertIn("риск ≈ $", cand["reason"])
        self.assertEqual(cand["risk"]["remaining_daily_budget_usd"], 100.0)
        self.assertEqual(view["orders_sent_total"], 1)
        s = summary.build(None, rep, [], None, desk=view)
        text = json.dumps(s, ensure_ascii=False)
        for k in ('"sl"', '"tp"', '"price"', '"bid"', '"ask"', "5012345"):
            self.assertNotIn(k, text)
        c3 = summary.counts_3d(s)
        self.assertEqual(c3["external_orders"], 1)                       # фактическое число, не константа
        self.assertEqual(c3["desk"]["admitted"], {"experimental": 1, "validated": 0})
        self.assertNotIn("USDJPY", json.dumps(c3))

    def test_non_demo_stops(self):
        self.f.acc["trade_mode"] = self.f.ACCOUNT_TRADE_MODE_REAL
        rep = self.desk().step()
        self.assertIn("не демонстрационный", rep["stopped"])


if __name__ == "__main__":
    unittest.main()
