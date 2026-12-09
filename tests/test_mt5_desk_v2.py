"""P1b: Risk Engine v2 в торговом отделе MT5 — включение только настройкой владельца, размер по потолку режима,
атомарный резерв до отправки, исполнение/частичное исполнение/потеря ответа/отказ, миграция позиций v1, изменение
стопа у брокера, закрытие и убыток по дню исполнения, несовпадение настройки и исполнителя, команды владельца."""
from __future__ import annotations

import json
import time
import unittest
from pathlib import Path
from unittest import mock

from brokers.mt5 import autostart as AU
from brokers.mt5 import desk as D
from brokers.mt5 import risk_activation as RA
from brokers.mt5 import risk_engine as RE
from brokers.mt5.demo_engine import OWNER_CAPS, DemoLimits, Ledger, MT5DemoEngine
from execution.killswitch import KillSwitch
from tests import test_mt5_desk as T

FORBIDDEN = ("покупай", "продавай", "входи", "сигнал")


class V2Base(T.Base):
    def setUp(self):
        super().setUp()
        self.admit()
        self.switch_on()
        f = self.f                                       # маржа в валюте счёта (USD), как у настоящего терминала

        def margin(otype, sym, vol, price):
            s = f.syms[sym]
            per_unit = 1.0 if s["currency_base"] == "USD" else price
            return vol * s["trade_contract_size"] * per_unit / f.acc["leverage"]
        f.order_calc_margin = margin

    def desk_v2(self, env=None, *, book=True, limits_v2=True):
        env = T.PIN if env is None else env
        self.eng = MT5DemoEngine(self.c, Ledger(Path(self.tmp.name) / "ledger.db", clock=lambda: self.f.now),
                                 KillSwitch(Path(self.tmp.name) / "ks.json"), env=env,
                                 limits=DemoLimits.v2() if limits_v2 else DemoLimits.owner(env))
        self.engines = getattr(self, "engines", []) + [self.eng]
        self.rb = RE.RiskBook(Path(self.tmp.name) / "risk_v2.db", RE.RiskConfig(), clock=lambda: self.f.now) \
            if book else None
        return D.TradingDesk(self.c, self.eng, self.reg, self.store, env=env,
                             status_path=Path(self.tmp.name) / "desk_status.json", risk_book=self.rb)

    def v2_on(self):
        self.store.set_setting("risk_engine", "v2", actor="owner")

    def codes(self, rep):
        return [r["code"] for r in rep["refused"]]


class Integration(V2Base):
    def test_default_is_v1_and_reported(self):
        rep = self.desk().step()
        self.assertEqual(rep["risk_engine"], "v1")
        self.assertNotIn("risk_v2", rep)

    def test_opens_within_experimental_cap_and_commits_reservation(self):
        self.v2_on()
        self.side["USDJPY"] = "buy"
        rep = self.desk_v2().step()
        self.assertEqual((rep["mode"], rep["risk_engine"], rep["external_orders_sent"]), ("execute", "v2", 1))
        cand = rep["candidates"][0]
        self.assertLessEqual(cand["risk"]["risk_usd"], 25.0)
        self.assertGreaterEqual(cand["risk"]["gross_rr"], 2.0)
        r = self.rb.reservation(cand["decision_id"])
        self.assertEqual(r["status"], "committed")
        self.assertLessEqual(r["risk_usd"], 25.0 + 0.5)              # фактический риск по позиции брокера
        self.assertEqual(rep["risk_v2"]["positions"], 1)

    def test_notional_no_longer_limits_size_but_min_lot_risk_does(self):
        # прежний отказ MIN_LOT_ABOVE_CAP (номинал 0,01 лота EURUSD > $1000) — при v2 размер задаёт только риск
        self.reg = T.Reg([T.hyp("h2", "s2")], {"s2": T.study(["EURUSD"])})
        self.store.revoke("h1", actor="owner")
        self.admit()
        self.v2_on()
        self.side["EURUSD"] = "buy"
        rep = self.desk_v2().step()
        self.assertEqual(rep["external_orders_sent"], 1)
        # тот же инструмент, но потолок эксперимента $5 (строже утверждённого) — минимальный лот рискованнее
        self.side["EURUSD"] = "sell"
        self.f.now += 3600
        self.now0 += 3600
        d = self.desk_v2()
        d.rb = RE.RiskBook(Path(self.tmp.name) / "r5.db", RE.RiskConfig(mode_caps={"experimental": 0.5}),
                           clock=lambda: self.f.now)
        rep = d.step()
        self.assertIn("MIN_LOT_ABOVE_RISK", self.codes(rep))
        self.assertEqual(len(self.f.sent), 1)

    def test_rr_below_two_refused_without_changing_target(self):
        self.reg = T.Reg([dict(T.hyp("h1", "s1"), params=json.dumps({"n": 5, "stop_atr": 1.5, "rr": 1.5}))],
                         {"s1": T.study(["USDJPY"])})
        self.store.revoke("h1", actor="owner")
        self.admit()
        self.v2_on()
        self.side["USDJPY"] = "buy"
        rep = self.desk_v2().step()
        self.assertEqual(self.codes(rep), ["RR_TOO_LOW"])
        self.assertEqual(self.f.sent, [])

    def test_lost_reply_keeps_reservation_until_reconciled(self):
        self.v2_on()
        self.side["USDJPY"] = "buy"
        self.f.drop_reply = True
        d = self.desk_v2()
        with mock.patch.object(self.eng, "reconcile", lambda *a, **k: {"changed": []}):
            rep = d.step()
        did = rep["candidates"][0]["decision_id"]
        self.assertEqual(self.eng.ledger.get(did)["state"], "unknown")
        self.assertEqual(self.rb.reservation(did)["status"], "reserved")   # неизвестно — резерв держится
        self.f.drop_reply = False
        rep = self.desk_v2().step()                                     # сверка нашла позицию у брокера
        self.assertEqual(self.eng.ledger.get(did)["state"], "open")
        self.assertEqual(self.rb.reservation(did)["status"], "committed")
        self.assertEqual(len(self.f.sent), 1)

    def test_partial_fill_commits_actual_risk(self):
        self.v2_on()
        self.side["USDJPY"] = "buy"
        self.f.partial_volume = 0.01
        rep = self.desk_v2().step()
        did = rep["candidates"][0]["decision_id"]
        r = self.rb.reservation(did)
        self.assertEqual((r["status"], r["filled_volume"]), ("committed", 0.01))
        self.assertLess(r["risk_usd"], rep["candidates"][0]["risk"]["risk_usd"])

    def test_rejected_order_releases_reservation(self):
        self.v2_on()
        self.side["USDJPY"] = "buy"
        self.f.reject_with = 10019
        rep = self.desk_v2().step()
        did = rep["candidates"][0]["decision_id"]
        self.assertEqual(self.rb.reservation(did)["status"], "released")
        self.assertEqual(rep["risk_v2"]["open_risk"], 0.0)

    def test_migration_adopts_v1_position_then_tracks_close(self):
        self.side["USDJPY"] = "buy"
        self.desk().step()                                              # открыто по v1
        did = self.eng.ledger.intents()[0]["decision_id"]
        self.v2_on()
        rep = self.desk_v2().step()
        r = self.rb.reservation(did)
        self.assertEqual((r["status"], r["note"]), ("committed", "adopted from broker"))
        self.assertEqual(self.store.decisions(code="RISK_ADOPT")[0]["decision_id"], did)
        self.assertEqual(rep["risk_v2"]["positions"], 1)
        rep = self.desk_v2().step()                                     # перезапуск — без повторного учёта
        self.assertEqual(len(self.store.decisions(code="RISK_ADOPT")), 1)
        self.f.syms["USDJPY"]["bid"] -= 0.5
        self.f.syms["USDJPY"]["ask"] -= 0.5
        self.eng.close(did, reason="тест")
        rep = self.desk_v2().step()
        self.assertEqual(self.rb.reservation(did)["status"], "closed")
        self.assertEqual(rep["risk_v2"]["positions"], 0)
        self.assertGreater(rep["risk_v2"]["losses_today"], 0)          # убыток по сделке брокера

    def test_stop_moved_at_broker_updates_risk(self):
        self.v2_on()
        self.side["USDJPY"] = "buy"
        rep = self.desk_v2().step()
        did = rep["candidates"][0]["decision_id"]
        before = self.rb.reservation(did)["risk_usd"]
        p = self.f.positions[0]
        p.sl = p.price_open - (p.price_open - p.sl) / 2                 # стоп подтянут вдвое ближе
        self.desk_v2().step()
        self.assertLess(self.rb.reservation(did)["risk_usd"], before * 0.6)

    def test_setting_and_executor_mismatch_blocks_orders(self):
        self.side["USDJPY"] = "buy"
        self.v2_on()
        rep = self.desk().step()                                        # настройка v2, исполнитель без учёта v2
        self.assertEqual(rep["mode"], "observe")
        self.assertEqual(self.f.sent, [])
        self.assertTrue(self.store.decisions(code="RISK_ENGINE_MISMATCH"))
        self.store.set_setting("risk_engine", "v1", actor="owner")
        rep = self.desk_v2().step()                                     # настройка v1, исполнитель v2
        self.assertEqual((rep["mode"], self.f.sent), ("observe", []))

    def test_rate_limit_defers_then_executes_within_window(self):
        self.v2_on()
        self.side["USDJPY"] = "buy"
        d = self.desk_v2()
        orig = d.rb.reserve
        d.rb.reserve = lambda *a, **k: (_ for _ in ()).throw(RE.RiskRefused("RATE", "20 заявок в минуту"))
        rep = d.step()
        self.assertEqual((rep["refused"][0]["code"], rep["refused"][0]["final"]), ("RATE", False))
        self.assertEqual(self.f.sent, [])
        d.rb.reserve = orig
        rep = d.step()                                                  # лимит освободился — тот же бар исполняется
        self.assertEqual(rep["external_orders_sent"], 1)

    def test_shadow_never_executes(self):
        with self.assertRaises(RE.RiskRefused) as e:
            RE.risk_cap(RE.RiskConfig(), "shadow", None)
        self.assertEqual(e.exception.code, "SHADOW_NO_EXECUTION")


class Performance(V2Base):
    def test_position_counted_once_with_partial_close_and_metrics(self):
        self.side["USDJPY"] = "buy"
        d = self.desk()
        d.step()
        it = self.eng.ledger.intents()[0]
        self.assertEqual(d.performance()["experimental"]["trades"], 0)          # открытая позиция не учитывается
        self.eng.close(it["decision_id"], reason="тест")
        con = self.eng.ledger._con                                               # частичное закрытие раньше полного
        con.execute("INSERT INTO deals (deal_ticket, tag, symbol, entry, side, volume, price, profit, commission, swap, "
                    "fee, time_ms) VALUES (999, ?, 'USDJPY', 'out', 'sell', 0.01, 150.1, 20.0, -1.0, 0, 0, 1)",
                    (it["tag"],))
        con.commit()
        p = d.performance(equity=1_000_000.0)["experimental"]
        self.assertEqual((p["trades"], p["wins"], p["losses"]), (1, 1, 0))
        self.assertAlmostEqual(p["net_usd"], -7.0 + 19.0, places=1)
        self.assertEqual(p["win_rate"], 1.0)
        self.assertIsNone(p["profit_factor"])                                    # убытков нет — PF не определён
        self.assertAlmostEqual(p["return_pct"], 12.0 / (1_000_000 - 12.0) * 100, places=4)


class DataAnomaly(V2Base):
    def test_broken_broker_bar_in_atr_window_refused(self):
        orig = self._candles

        def broken(sym, tf, a, b):
            rows = orig(sym, tf, a, b)
            rows[-10] = dict(rows[-10], high=rows[-10]["high"] * 300, low=0.001)   # как XPDUSD D1 2026-10-26
            return rows
        self.c.candles = broken
        self.side["USDJPY"] = "buy"
        rep = self.desk().step()
        self.assertEqual([r["code"] for r in rep["refused"]], ["DATA_ANOMALY"])
        self.assertEqual(self.f.sent, [])

    def test_clean_bars_not_flagged(self):
        import numpy as np
        from types import SimpleNamespace as NS
        b = NS(h=np.full(400, 1.02), l=np.full(400, 1.0), t=np.arange(400))
        self.assertIsNone(D.bar_anomaly(b, 330))
        b.h[300] = 1.02 + 0.02 * 25                                              # 25 медиан диапазона
        self.assertEqual(D.bar_anomaly(b, 330)["bar_ms"], 300 * 1000)
        self.assertIsNone(D.bar_anomaly(b, 299))                                 # причинно: будущее не видно
        self.assertIsNone(D.bar_anomaly(b, 300 + D.BAR_ANOMALY_LOOKBACK))        # вышла из окна ATR


class Limits(unittest.TestCase):
    def test_v2_executor_limits_match_owner_config(self):
        L, O = DemoLimits.v2(), RE.OWNER_V2
        self.assertEqual((L.max_daily_loss_usd, L.max_trade_risk_usd, L.min_rr, L.max_open_positions, L.max_leverage,
                          L.min_margin_level, L.max_position_usd, L.daily_loss_pct, L.max_data_age_s),
                         (O["daily_risk_budget_usd"], 100.0, 2.0, 40, 5.0, 500.0, None, 100.0, 60.0))
        self.assertLessEqual(L.max_margin_use, RE.RiskConfig().effective_margin_fraction)

    def test_owner_caps_for_alpaca_and_v1_unchanged(self):
        self.assertEqual(OWNER_CAPS, {"max_daily_loss_usd": 100.0, "max_position_usd": 1000.0,
                                      "max_open_positions": 3, "max_data_age_s": 60.0})
        L = DemoLimits.owner({})
        self.assertEqual((L.max_daily_loss_usd, L.max_position_usd, L.max_open_positions, L.max_trade_risk_usd),
                         (100.0, 1000.0, 3, None))


class OwnerCommands(V2Base):
    def status(self, **kw):
        p = Path(self.tmp.name) / "st.json"
        p.write_text(json.dumps({"ts_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(1_000_000)), **kw}),
                     encoding="utf-8")
        return p

    def test_preflight(self):
        self.assertFalse(RA.preflight(Path(self.tmp.name) / "none.json")["ok"])
        self.assertIn("прежней версии", RA.preflight(self.status(mode="execute"), now=1_000_030)["why"])
        self.assertFalse(RA.preflight(self.status(risk_engine="v1"), now=1_000_900)["ok"])      # шаг давно
        self.assertTrue(RA.preflight(self.status(risk_engine="v1"), now=1_000_030)["ok"])

    def test_activate_needs_owner_word_and_preflight(self):
        ok = {"ok": True}
        with self.assertRaises(RA.RiskActivationRefused):
            RA.activate(self.store, typed_word="да, наверное", pre=ok)
        with self.assertRaises(RA.RiskActivationRefused):
            RA.activate(self.store, typed_word="ДА", pre={"ok": False, "why": "старый код"})
        self.assertEqual(self.store.setting("risk_engine", "v1"), "v1")
        RA.activate(self.store, typed_word="ДА", pre=ok)
        self.assertEqual(self.store.setting("risk_engine"), "v2")
        RA.deactivate(self.store)
        self.assertEqual(self.store.setting("risk_engine"), "v1")
        log = [x["value"] for x in self.store.settings_log() if x["key"] == "risk_engine"]
        self.assertEqual(log, ["v2", "v1"])

    def test_dry_run_sends_nothing(self):
        d = D.TradingDesk(self.c, None, self.reg, self.store)
        rows = RA.dry_run(d, [{"strategy": "t_fam", "tf": "1h", "mode": "experimental", "symbols": ["USDJPY"],
                               "params": {"stop_atr": 1.5, "rr": 2.5}}])
        self.assertEqual(len(rows), 1)
        self.assertLessEqual(rows[0]["risk_usd"], 25.0)
        self.assertEqual(self.f.sent, [])

    def test_restart_script(self):
        s = AU.restart_script()
        self.assertIn("mt5_demo_cycle.py", s)
        self.assertIn("Start-ScheduledTask -TaskName 'CryptoPilot MT5 Desk'", s)
        # PowerShell с этим скриптом не должен попасть под собственный фильтр (сбой 2026-12-09)
        self.assertIn("$_.ProcessId -ne $PID", s)
        self.assertIn("$_.Name -in @('python.exe','pythonw.exe')", s)
        self.assertLess(s.index("Stop-Process"), s.index("Start-ScheduledTask"))
        self.assertIn("-ne 'Running'", s)
        calls = []
        r = AU.restart(run=lambda *a, **k: calls.append(a) or type("R", (), {"returncode": 0, "stderr": ""})())
        self.assertTrue(r["ok"])
        self.assertEqual(len(calls), 1)

    def test_no_forbidden_words_in_new_texts(self):
        from scripts import mt5_trading as CLI
        root = Path(__file__).resolve().parent.parent
        texts = [CLI.RISK_V2_TEXT, CLI.__doc__] + [(root / f).read_text(encoding="utf-8") for f in (
            "brokers/mt5/risk_engine.py", "brokers/mt5/risk_activation.py", "brokers/mt5/mtf.py")]
        for t in texts:
            for w in FORBIDDEN:
                self.assertNotIn(w, t.lower())


if __name__ == "__main__":
    unittest.main()
