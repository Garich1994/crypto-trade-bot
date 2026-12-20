"""Регрессия Chart Analysis к выпуску: замечания независимой проверки коммита 43833e7 и новый анализ по таймфреймам.

- ручной анализ свечи не мешает автоматическому циклу исполнить решение (анализ и исполнение — разные факты);
- актуальность, последовательность и полнота данных на всех таймфреймах (NO DATA);
- один срок действия решения в интерфейсе и в исполнении;
- стоп и цель — технические уровни решения, не смещаются за ценой исполнения; R:R и издержки — повторно по исполнению;
- replay не выдаёт текущий спред за исторический (модель издержек помечена как предположение);
- связь решения и демопозиции восстанавливается после аварийного завершения во время открытия;
- выключатель автоматического демоисполнения не останавливает анализ и закрытие открытых позиций;
- правило v1 не изменено задним числом; стратегии без заглядывания вперёд; SHORT — только аналитика;
- HTTP: только владелец, выключатель требует права управления и CSRF-заголовок.
Все свечи синтетические (тест); живые данные Gemini не используются.
"""
from __future__ import annotations

import asyncio
import json
import math
import os
import shutil
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from tests.helpers import fresh_env  # noqa: F401

from private_paper import PaperError, PrivatePaper

from signal_desk import risk as _RK  # noqa: E402

_TF_PATCH = mock.patch.object(_RK, "EXEC_TFS", ("15m", "4h", "1d"))  # механика исполнения на 15M; политика 4H/1D — tests/test_risk_manager.py


def setUpModule():
    _TF_PATCH.start()


def tearDownModule():
    _TF_PATCH.stop()
from signal_desk import data, engine as E, quality as Q, scanner, strategies as S, tfview
from signal_desk.desk import MAX_DECISION_AGE_MS, SignalDesk, planned_position_id
from signal_desk.store import Journal
from tests.test_signal_desk import BAR, NOW, OWNER, FakeAdapter, FakeMarket, frames, run, up_rows


class Base(unittest.TestCase):
    def setUp(self):
        fresh_env()
        self.tmp = Path(tempfile.mkdtemp())
        self._env = mock.patch.dict(os.environ, {"OWNER_TELEGRAM_IDS": str(OWNER), "SIGNAL_DESK_AUTO_EXEC": "1"})
        self._env.start()
        self.market = FakeMarket()
        self.journal = Journal(self.tmp / "sd.db")
        data.reset()

    def tearDown(self):
        self.journal.close()
        self._env.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def pp(self):
        p = PrivatePaper(self.market, path=self.tmp / "pp.db")
        self.addCleanup(p.close)
        return p

    def desk(self, rows=None, clock=None):
        return SignalDesk(OWNER, journal=self.journal, adapter=FakeAdapter(rows or up_rows()), paper_factory=self.pp,
                          clock=clock or (lambda: NOW / 1000))

    def open_positions(self):
        return self.pp().ledger(OWNER, "signals")["open_positions"]


class AnalysisVsExecution(Base):
    def test_manual_analysis_does_not_block_auto_execution(self):
        desk = self.desk()
        row = run(desk.analyze("BTC", trigger="manual"))
        self.assertEqual(row["action"], "LONG")
        self.assertIsNone(row["exec_status"])
        self.assertEqual(self.open_positions(), [])                       # ручной анализ сам не исполняет
        out = desk.cycle()
        self.assertEqual(out["symbols"]["BTCUSD"]["exec"]["status"], "opened", out["symbols"]["BTCUSD"])
        lat = self.journal.latest("BTCUSD")
        self.assertEqual((lat["trigger"], lat["exec_status"]), ("manual", "opened"))
        self.assertTrue(self.journal.auto_done(lat["decision_id"]))
        self.assertEqual(desk.cycle()["status"], "skipped")              # та же свеча второй раз не обрабатывается
        self.assertEqual(len(self.open_positions()), 3)                   # BTC, ETH, SOL — по одной позиции

    def test_lagging_source_is_retried_not_marked_done(self):
        rows = up_rows(bar=BAR - E.TF_MS["15m"])                          # площадка ещё не отдала последнюю свечу 15M
        desk = self.desk(rows, clock=lambda: (BAR + 30_000) / 1000)
        out = desk.cycle()
        self.assertTrue(out["symbols"]["BTCUSD"]["lagging"])
        self.assertFalse(self.journal.auto_done(f"BTCUSD:{E.STRATEGY}:{E.VERSION}:{BAR}"))


class ValidityWindow(Base):
    def test_ui_text_and_execution_use_one_window(self):
        d = E.decide("BTCUSD", frames(up_rows()), now_ms=NOW, spread_bps=5)
        self.assertEqual(MAX_DECISION_AGE_MS, E.VALID_MS)
        self.assertEqual(d["valid_until_ms"], d["bar_close_ms"] + E.VALID_MS)
        self.assertTrue(any(f"{E.VALID_MS // 60000} мин" in c for c in d["cancel"]), d["cancel"])
        self.assertFalse(any("2 свечи" in c for c in d["cancel"]))

    def test_inside_window_opens_after_window_expires(self):
        run(self.desk().analyze("BTC", trigger="manual"))
        run(self.desk().analyze("ETH", trigger="manual"))
        inside = self.desk(clock=lambda: (BAR + E.VALID_MS - 60_000) / 1000)
        late = self.desk(clock=lambda: (BAR + E.VALID_MS + 60_000) / 1000)
        self.assertEqual(run(inside.execute(self.journal.latest("BTCUSD")))["status"], "opened")
        self.assertEqual(run(late.execute(self.journal.latest("ETHUSD")))["status"], "expired")


class LevelsAfterFill(Base):
    def test_stop_and_take_are_decision_levels_not_shifted_by_fill(self):
        desk = self.desk()
        run(desk.analyze("BTC", trigger="manual"))
        row = self.journal.latest("BTCUSD")
        r = run(desk.execute(row))
        self.assertEqual(r["status"], "opened", r)
        pos = self.open_positions()[0]
        self.assertNotEqual(pos["entry_price"], row["entry"])              # исполнение по стакану, не по закрытию
        self.assertAlmostEqual(pos["stop_price"], row["stop"], places=9)
        self.assertAlmostEqual(pos["take_price"], row["take"], places=9)
        self.assertEqual(pos["position_id"], planned_position_id(row["decision_id"]))
        self.assertIn("R:R по исполнению", self.journal.latest("BTCUSD")["exec_detail"])

    def test_rr_rechecked_after_fill_rejects_without_position(self):
        desk = self.desk()
        run(desk.analyze("BTC", trigger="manual"))
        row = self.journal.latest("BTCUSD")
        self.assertEqual(row["rr_gross"], 3.0)                             # по закрытию свечи R:R ровно 3.0
        with mock.patch.object(E, "min_rr", return_value=3.0):            # по цене исполнения R:R чуть ниже 3.0
            r = run(desk.execute(row))
        self.assertEqual(r["status"], "rejected", r)
        self.assertIn("BLOCKED_BY_RISK", r["detail"])
        self.assertEqual(self.open_positions(), [])
        self.assertAlmostEqual(self.pp().ledger(OWNER, "signals")["cash_usd"], 10_000, places=6)

    def test_costs_rechecked_after_fill(self):
        desk = self.desk()
        run(desk.analyze("ETH", trigger="manual"))
        row = self.journal.latest("ETHUSD")
        row["body"]["costs"] = {**row["body"]["costs"], "fee_side": 0.1}   # издержки, которые цель не покрывает
        r = run(desk.execute(row))
        self.assertEqual(r["status"], "rejected", r)
        self.assertIn("BLOCKED_BY_COSTS", r["detail"])
        self.assertEqual(self.open_positions(), [])

    def test_simulator_refuses_fill_outside_levels_and_duplicate_id(self):
        p = self.pp()
        with mock.patch("market_data.source_policy.owner_scope_allowed", return_value=True):
            with self.assertRaises(PaperError) as e:
                run(p.open(OWNER, book="signals", strategy="x", version="v1", symbol="BTCUSD", usd=500,
                           stop_price=101.0, take_price=110.0))
            self.assertEqual(e.exception.code, "BAD_LEVEL")
            run(p.open(OWNER, book="signals", strategy="x", version="v1", symbol="BTCUSD", usd=500,
                       stop_price=95.0, take_price=110.0, position_id="pp_sd_test1"))
            with self.assertRaises(PaperError) as e:
                run(p.open(OWNER, book="signals", strategy="x", version="v1", symbol="BTCUSD", usd=500,
                           stop_price=95.0, take_price=110.0, position_id="pp_sd_test1"))
            self.assertEqual(e.exception.code, "DUPLICATE")


class CrashRecovery(Base):
    def _long_row(self):
        run(self.desk().analyze("BTC", trigger="manual"))
        return self.journal.latest("BTCUSD")

    def test_crash_after_open_restores_decision_position_link(self):
        row = self._long_row()
        pid = planned_position_id(row["decision_id"])
        self.assertTrue(self.journal.claim(row["decision_id"], NOW, pid))
        with mock.patch("market_data.source_policy.owner_scope_allowed", return_value=True):   # позиция записана,
            run(self.pp().open(OWNER, book="signals", strategy=row["strategy"], version=row["version"],  # а отметка
                               symbol="BTCUSD", usd=1000, stop_price=row["stop"], take_price=row["take"],  # в журнале
                               position_id=pid))                                                # решений — нет
        out = self.desk().cycle()
        self.assertEqual(out["recovered"], {"opened": 1, "interrupted": 0})
        lat = self.journal.get(row["decision_id"])
        self.assertEqual((lat["exec_status"], lat["position_id"]), ("opened", pid))
        self.assertEqual(len([p for p in self.open_positions() if p["position_id"] == pid]), 1)  # без второй позиции

    def test_crash_before_open_marks_interrupted_without_retry(self):
        row = self._long_row()
        self.assertTrue(self.journal.claim(row["decision_id"], NOW, planned_position_id(row["decision_id"])))
        rec = self.journal.recover(self.desk()._lookup_position)
        self.assertEqual(rec, {"opened": 0, "interrupted": 1})
        lat = self.journal.get(row["decision_id"])
        self.assertEqual(lat["exec_status"], "interrupted")
        self.assertIsNone(lat["position_id"])
        self.assertEqual(run(self.desk().execute(lat))["status"], "duplicate")
        self.assertEqual(self.open_positions(), [])


class KillSwitch(Base):
    def test_switch_off_keeps_analysis_and_blocks_only_new_openings(self):
        desk = self.desk()
        self.assertTrue(desk.auto_exec()["enabled"])
        desk.set_auto_exec(False, by="test")
        out = desk.cycle()
        self.assertEqual({v.get("action") for v in out["symbols"].values()}, {"LONG"})      # анализ продолжается
        self.assertEqual(self.journal.counts()["total"], len(data.ANALYSIS))
        self.assertEqual(self.journal.counts()["by_exec"].get("auto_off"), len(data.TRADABLE))
        self.assertEqual(self.open_positions(), [])

    def test_open_positions_still_close_when_switch_is_off(self):
        desk = self.desk()
        run(desk.analyze("BTC", trigger="manual"))
        self.assertEqual(run(desk.execute(self.journal.latest("BTCUSD")))["status"], "opened")
        desk.set_auto_exec(False)
        pos = self.open_positions()[0]
        self.market.bid, self.market.ask = pos["take_price"] * 1.001, pos["take_price"] * 1.0012
        res = run(self.pp().check_exits(OWNER, "signals"))
        self.assertEqual(res["closed"][0]["trigger"], "тейк-профит")

    def test_default_is_off_until_owner_enables(self):
        with mock.patch.dict(os.environ, {"SIGNAL_DESK_AUTO_EXEC": ""}):
            desk = self.desk()
            st = desk.auto_exec()
            self.assertEqual((st["enabled"], st["locked"], st["source"]), (False, False, "default"))
            out = desk.cycle()                                                # анализ и журнал работают
            self.assertEqual({v.get("action") for v in out["symbols"].values()}, {"LONG"})
            self.assertEqual(self.journal.counts()["by_exec"].get("auto_off"), len(data.TRADABLE))
            self.assertEqual(self.open_positions(), [])
            self.assertTrue(desk.set_auto_exec(True, by="owner")["enabled"])   # кнопка владельца включает

    def test_server_env_lock_cannot_be_overridden_from_ui(self):
        desk = self.desk()
        with mock.patch.dict(os.environ, {"SIGNAL_DESK_AUTO_EXEC": "0"}):
            st = desk.set_auto_exec(True)
            self.assertFalse(st["enabled"])
            self.assertTrue(st["locked"])


class DataQuality(Base):
    def test_clean_rows_are_ok(self):
        q = Q.all_tfs(up_rows(), NOW, E.MIN_BARS)
        self.assertEqual({v["status"] for v in q.values()}, {"ok"}, {k: v["notes"] for k, v in q.items()})

    def _decision(self, rows):
        return run(self.desk(rows).analyze("BTC", trigger="manual"))

    def test_source_gap_defers_auto_decision_until_validity_ends(self):
        clean = up_rows()
        holed = dict(clean, **{"1h": clean["1h"][:-30] + clean["1h"][-25:]})
        desk = self.desk(holed)
        out = desk.cycle()
        self.assertIn("retry", out["symbols"]["BTCUSD"], out["symbols"]["BTCUSD"])
        self.assertIsNone(self.journal.latest("BTCUSD"))                   # NO DATA пока не зафиксировано
        desk.adapter.rows = clean                                           # источник отдал полную серию
        data.reset()
        out = desk.cycle()
        self.assertEqual(out["symbols"]["BTCUSD"]["status"], "LONG SETUP", out["symbols"]["BTCUSD"])
        self.assertEqual(self.journal.latest("BTCUSD")["action"], "LONG")
        # дыра не исчезла до конца окна действия решения — фиксируется NO DATA
        self.journal.close()
        self.journal = Journal(self.tmp / "sd2.db")
        data.reset()
        late = self.desk(holed, clock=lambda: (BAR + MAX_DECISION_AGE_MS) / 1000)
        out = late.cycle()
        self.assertNotIn("retry", out["symbols"]["BTCUSD"])
        lat = self.journal.latest("BTCUSD")
        self.assertEqual((lat["action"], lat["status"]), ("WAIT", "NO DATA"))

    def test_gap_closed_by_earlier_real_bars_of_same_source(self):
        clean = up_rows()
        holed = dict(clean, **{"1h": clean["1h"][:-30] + clean["1h"][-25:]})
        run(data.fetch(FakeAdapter(clean), "BTCUSD", now_ms=NOW, use_cache=False))   # ранее полученный полный ответ
        snap = run(data.fetch(FakeAdapter(holed), "BTCUSD", now_ms=NOW, use_cache=False))
        self.assertEqual(snap["rows"]["1h"], clean["1h"])                             # те же реальные свечи Gemini
        self.assertEqual(snap["retried"]["1h"]["from_earlier"], 5)
        self.assertEqual(snap["retried"]["1h"]["missing_in_response"], 5)
        self.assertEqual(snap["retried"]["1h"]["missing"], 0)
        other = run(data.fetch(FakeAdapter(holed), "ETHUSD", now_ms=NOW, use_cache=False))  # другой монете не подставляется
        self.assertEqual(data.missing(other["rows"]["1h"], "1h"), 5)

    def test_intermittent_source_gap_is_refetched_not_filled(self):
        clean = up_rows()
        holed = dict(clean, **{"1h": clean["1h"][:-30] + clean["1h"][-25:]})     # 5 часов пропало

        class Flaky(FakeAdapter):
            def __init__(self, seq):
                super().__init__(clean)
                self.seq = seq

            async def candles(self, market, symbol, tf, limit=200):
                if tf == "1h":
                    self.rows = self.seq.pop(0) if len(self.seq) > 1 else self.seq[0]
                return await super().candles(market, symbol, tf, limit)

        data.reset()
        snap = run(data.fetch(Flaky([holed, clean]), "BTCUSD", now_ms=NOW, use_cache=False))
        self.assertEqual(len(snap["rows"]["1h"]), len(clean["1h"]))
        self.assertEqual(snap["retried"]["1h"], {"requests": 2, "missing": 0})
        data.reset()
        snap = run(data.fetch(Flaky([holed]), "BTCUSD", now_ms=NOW, use_cache=False))   # дыра стабильна
        self.assertEqual(snap["retried"]["1h"], {"requests": data.RETRIES + 1, "missing": 5})
        self.assertEqual(len(snap["rows"]["1h"]), len(holed["1h"]))                     # ничего не достроено
        self.assertEqual(Q.assess(snap["rows"]["1h"], "1h", NOW, min_bars=E.MIN_BARS["1h"])["missing"], 5)

    def test_gap_in_window_is_no_data(self):
        rows = up_rows()
        rows["1h"] = rows["1h"][:-60] + rows["1h"][-50:]                 # 10 пропущенных часов
        d = self._decision(rows)
        self.assertEqual((d["action"], d["status"]), ("WAIT", "NO DATA"))
        self.assertIsNone(d["entry"])
        self.assertIn("пропущено", d["body"]["reasons"][0])

    def test_stale_higher_tf_is_no_data(self):
        rows = up_rows()
        rows["1d"] = rows["1d"][:-3]
        d = self._decision(rows)
        self.assertEqual(d["status"], "NO DATA")
        self.assertIn("устарели", d["body"]["reasons"][0])

    def test_out_of_order_and_no_trades(self):
        r = up_rows()["5m"]
        swapped = r[:-3] + [r[-2], r[-3], r[-1]]
        self.assertEqual(Q.assess(swapped, "5m", NOW, min_bars=120)["status"], "bad")
        thin = [x[:5] + [0.0 if i % 3 == 0 else 1.0] for i, x in enumerate(r)]
        q = Q.assess(thin, "5m", NOW, min_bars=120)
        self.assertEqual(q["status"], "bad")
        self.assertIn("без сделок", q["notes"][0])

    def test_previous_bar_accepted_only_within_publication_grace(self):
        r = up_rows()["15m"]
        self.assertEqual(Q.assess(r[:-1], "15m", BAR + 60_000, min_bars=250)["status"], "ok")
        self.assertEqual(Q.assess(r[:-1], "15m", BAR + 10 * 60_000, min_bars=250)["status"], "bad")


class ReplayCosts(Base):
    def test_replay_ignores_current_spread_and_labels_assumption(self):
        rows = up_rows()
        last = rows["15m"][-1][4]
        rows["15m"] = rows["15m"] + [[BAR + i * E.TF_MS["15m"], last * (1.01 ** i), last * (1.01 ** (i + 1)) * 1.001,
                                      last * (1.01 ** i) * 0.999, last * (1.01 ** (i + 1)), 10.0] for i in range(15)]
        desk = self.desk()
        a = desk.replay_from({"BTCUSD": {"rows": rows, "spread_bps": 1.0}}, days=0.5)
        b = desk.replay_from({"BTCUSD": {"rows": rows, "spread_bps": 80.0}}, days=0.5)
        self.assertTrue(a["trades"])
        self.assertEqual([t["entry"] for t in a["trades"]], [t["entry"] for t in b["trades"]])
        self.assertEqual(a["summary"]["net_pnl_usd"], b["summary"]["net_pnl_usd"])
        cm = a["params"]["cost_model"]
        self.assertEqual(cm["spread_source"], "assumption")
        self.assertTrue(cm["assumption"])
        self.assertIn("ПРЕДПОЛОЖЕНИЕ", cm["source"])
        t = a["trades"][0]
        dec = E.decide("BTCUSD", E.frames_asof(rows, t["decision_ms"]), now_ms=t["decision_ms"])
        self.assertAlmostEqual(t["stop"], dec["stop"], places=6)          # уровни решения, не сдвинутые за входом
        self.assertAlmostEqual(t["take"], dec["take"], places=6)

    def test_live_cost_model_says_where_spread_comes_from(self):
        self.assertEqual(E.costs(5.0)["spread_source"], "live")
        self.assertFalse(E.costs(None)["spread_known"])
        self.assertIn("ПРЕДПОЛОЖЕНИЕ", E.costs(None)["source"])


class V1Unchanged(unittest.TestCase):
    def test_registered_v1_rule_and_parameters_unchanged(self):
        d = E.decide("BTCUSD", frames(up_rows()), now_ms=NOW, spread_bps=5)
        self.assertEqual((d["strategy"], d["version"]), ("mtf15_pullback", "v1"))
        self.assertEqual((d["entry"], d["stop"], d["take"], d["rr_gross"], d["rr_net"]),
                         (100.0, 97.420802, 107.737594, 3.0, 1.04))       # те же значения, что у 43833e7
        self.assertEqual(E.MIN_BARS, {"5m": 120, "15m": 250, "1h": 250, "4h": 210, "1d": 210})
        self.assertEqual((E.LATENCY_BPS, E.DEFAULT_SPREAD_BPS, E.MAIN_TF), (2.0, 10.0, "15m"))
        self.assertEqual(d["status"], "LONG SETUP")


class Strategies(unittest.TestCase):
    def test_no_lookahead_table_prefix_equals_full(self):
        df = E.frame(up_rows()["15m"])
        full = S.table(df)
        cols = [c for c in full.columns if c.endswith(("_long", "_short", "_stop")) or c in ("rr_mid",)]
        for k in (160, 250, 333, 399):
            part = S.table(df.iloc[:k])
            for c in cols:
                a, b = part[c].iat[-1], full[c].iat[k - 1]
                if isinstance(a, float) and math.isnan(a):
                    self.assertTrue(math.isnan(b), (k, c))
                else:
                    self.assertEqual(a, b, (k, c))

    def test_short_setup_is_analytic_only(self):
        df = E.frame(up_rows(sign=-1)["15m"])
        t = S.table(df)
        i = len(t) - 1
        t.loc[i, "tp_short"] = True
        t.loc[i, "tp_short_stop"] = float(t["c"].iat[i] + t["atr"].iat[i])
        rows = S.evaluate_last(t, cost_side=0.0)
        sh = [r for r in rows if r["strategy"] == "trend_pullback" and r["direction"] == "short"][0]
        self.assertEqual(sh["status"], "SHORT SETUP")
        self.assertLess(sh["take"], sh["entry"])
        self.assertGreater(sh["stop"], sh["entry"])
        self.assertIn("не открывается", tfview.SHORT_TEXT)

    def test_costs_block_and_risk_block(self):
        self.assertEqual(S.assess(100, 99, 102, 1.0, "long", 0.012)["status"], "BLOCKED BY COSTS")
        self.assertEqual(S.assess(100, 99, 102, 1.0, "long", 0.0)["status"], "LONG SETUP")
        self.assertEqual(S.assess(100, 90, 120, 1.0, "long", 0.0)["status"], "BLOCKED BY RISK")   # стоп 10 ATR
        self.assertEqual(S.assess(100, 101, 98, 1.0, "short", 0.0)["status"], "SHORT SETUP")

    def test_simulate_outcomes(self):
        b = lambda o, h, l, c: [0, o, h, l, c, 1]                         # noqa: E731
        self.assertEqual(S.simulate([b(100, 103, 99.5, 102.5)], "long", 98, 102)["outcome"], "target")
        self.assertEqual(S.simulate([b(100, 103, 97, 101)], "long", 98, 102)["outcome"], "stop")    # оба — стоп
        g = S.simulate([b(100, 100.5, 99, 99.5), b(96, 97, 95, 96)], "long", 98, 102)
        self.assertEqual((g["outcome"], g["exit"]), ("stop", 96.0))                                 # гэп — по открытию
        self.assertEqual(S.simulate([b(97, 99, 96, 98)], "long", 98, 102)["outcome"], "no_entry")
        self.assertEqual(S.simulate([b(100, 100.5, 99.5, 100)] * 3, "long", 98, 102, max_hold=3)["outcome"], "time")
        self.assertEqual(S.simulate([b(100, 101, 97, 97.5)], "short", 102, 98)["outcome"], "target")
        self.assertGreater(S.r_multiple("long", 100, 98, 102), S.r_multiple("long", 100, 98, 102, 0.012))


class ResearchMethod(unittest.TestCase):
    def _rows(self):
        rows = up_rows()["15m"] + []
        last = rows[-1]
        step = E.TF_MS["15m"]
        for i in range(300):                                               # продолжение: колебания с ростом объёма
            c = last[4] * (1 + 0.004 * math.sin(i / 3.0) + 0.0005 * i)
            o = rows[-1][4]
            rows.append([last[0] + (i + 1) * step, o, max(o, c) * 1.003, min(o, c) * 0.997, c, 10.0 + (i % 7) * 3])
        return rows

    def test_entry_next_open_split_and_cost_scenarios(self):
        from signal_desk import research as R
        rows = self._rows()
        trades, ref = R.trades_for_series(rows, "15m", "BTCUSD", "synthetic")
        done = [t for t in trades if t["outcome"] in ("target", "stop", "time")]
        self.assertTrue(done)
        opens = {r[0]: r for r in rows}
        step = E.TF_MS["15m"]
        for t in done:
            self.assertEqual(t["entry"], float(opens[t["t"] + step][1]))   # вход — открытие следующей свечи
        self.assertEqual({t["split"] for t in trades} <= {"train", "test"}, True)
        self.assertLess(ref["train"]["end"], ref["test"]["start"] + 1)
        res = R.run({("BTCUSD", "15m"): rows}, "synthetic")
        sc = res["params"]["fee_scenarios"]
        self.assertFalse(sc[0]["hypothetical"])
        self.assertAlmostEqual(sc[0]["fee_side"], E.taker_fee())
        self.assertTrue(all(x["hypothetical"] for x in sc[1:]))
        self.assertIn("предположение", res["params"]["note"])
        for row in res["results"]["table"]:
            if row["n"]:
                self.assertLess(row["avg_r_net_base"], row["avg_r_gross"])  # издержки уменьшают результат
                self.assertEqual(set(row["net"]), {x["id"] for x in sc})

    def test_verdict_needs_sample_and_net_edge(self):
        from signal_desk import research as R
        self.assertEqual(R.verdict({"n": 10}, {}), "недостаточно сделок")
        self.assertIn("после базовых издержек Gemini — минус",
                      R.verdict({"n": 50, "avg_r_gross": 0.3, "t_gross": 3, "net": {"gemini_base_taker": {"avg_r_net": -0.2}}},
                                {"avg_r_gross": 0.2}))


class PerTimeframeAnalysis(Base):
    def test_each_tf_has_its_own_complete_analysis(self):
        rows = up_rows()
        seen = set()
        for tf in E.TFS:
            a = tfview.analyze("BTCUSD", tf, rows[tf] if tf != "4h" else E.aggregate(rows["1h"], "4h", NOW),
                               now_ms=NOW, spread_bps=5, spread_source="live")
            self.assertIn(a["status"], tfview.STATUSES)
            self.assertEqual(a["tf"], tf)
            if a["status"] == "NO DATA":
                continue
            for k in ("structure", "trend", "levels", "patterns", "scenarios", "strategies", "analyzed_at_ms",
                      "quality", "direction", "costs", "ta"):
                self.assertIsNotNone(a.get(k), (tf, k))
            # общий теханализ (тот же, что у скриншотов) — в снимке монеты
            self.assertEqual(set(scanner.tf_summary(a)["ta"]), {"structure", "structure_dir", "sweep", "figures",
                                                                 "figures_text", "position", "position_text"})
            self.assertEqual({s["direction"] for s in a["scenarios"]}, {"long", "short"})
            self.assertTrue(all("invalidation" in s and "targets" in s and "trigger" in s for s in a["scenarios"]))
            self.assertFalse(a["execution"]["allowed"])                    # анализ ТФ не исполняется
            self.assertNotIn("decision_id", a)                             # решение v1 15M сюда не подставляется
            seen.add(a["last_close_ms"])
        self.assertGreater(len(seen), 1)                                   # разные ТФ — разные свечи анализа

    def test_short_history_is_no_data(self):
        a = tfview.analyze("BTCUSD", "1h", up_rows()["1h"][-100:], now_ms=NOW)
        self.assertEqual(a["status"], "NO DATA")
        self.assertTrue(a["reasons"])

    def test_setups_journal_records_and_resolves_live_forward(self):
        desk = self.desk()
        fired = {"strategy": "breakout", "version": "v1", "title": "Breakout", "direction": "long", "fired": True,
                 "entry": 100.0, "stop": 99.0, "take": 102.0, "status": "LONG SETUP", "rr": 2.0, "rr_net": 1.5}
        fake = {"status": "LONG SETUP", "strategies": [fired], "baseline": [], "last_close_ms": BAR,
                "costs": {"fee_side": 0.012, "slip_side": 0.0007}}
        with mock.patch.object(desk, "tf_analysis", return_value=fake):
            r = desk.scan_setups("BTCUSD", {"rows": {"15m": []}})
        self.assertEqual(r["new_setups"], len(E.TFS))                     # по одному на ТФ (подменённый анализ)
        step = E.TF_MS["15m"]
        later = {"15m": [[BAR, 100.0, 100.5, 99.6, 100.2, 1], [BAR + step, 100.2, 102.5, 100.1, 102.3, 1]]}
        with mock.patch.object(desk, "tf_analysis", return_value={**fake, "status": "NO DATA"}):
            r = desk.scan_setups("BTCUSD", {"rows": later})
        self.assertEqual(r["outcomes"], 1)                                 # исход определился только для 15M
        st = [s for s in self.journal.setups() if s["tf"] == "15m"][0]
        self.assertEqual((st["outcome"], st["mode"]), ("target", "live_forward"))
        self.assertAlmostEqual(st["r_gross"], 2.0, places=6)
        self.assertLess(st["r_net"], st["r_gross"])
        stats = self.journal.setup_stats()[0]
        self.assertEqual((stats["strategy"], stats["targets"]), ("breakout", 1))


class SignalDeskHttp(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from tests import test_corp_api as tca
        self.dir = tempfile.mkdtemp()
        self.env = {"CORP_API_ENABLED": "1", "SIGNAL_DESK_DB_PATH": os.path.join(self.dir, "sd.db"), "SIGNAL_DESK_AUTO_EXEC": "",
                    "PRIVATE_PAPER_DB_PATH": os.path.join(self.dir, "pp.db")}
        os.environ.update(self.env)
        bar = int(time.time() * 1000) // E.TF_MS["15m"] * E.TF_MS["15m"]
        self._p = mock.patch("signal_desk.api._adapter", lambda: FakeAdapter(up_rows(bar=bar)))
        self._p.start()
        data.reset()
        self.base = type("B", (tca.CorpApiBase,), {"runTest": lambda s: None})()
        self.base.extra_env = {"CORP_API_ENABLED": "1"}
        await self.base.asyncSetUp()
        self.client = self.base.client

    async def asyncTearDown(self):
        await self.base.asyncTearDown()
        self._p.stop()
        for k in self.env:
            os.environ.pop(k, None)
        data.reset()
        shutil.rmtree(self.dir, ignore_errors=True)

    async def test_owner_only_per_tf_analysis_and_switch(self):
        from tests.test_http import A, OWNER as HO, W, bearer
        self.assertEqual((await self.client.get("/api/owner/analysis?symbol=BTC&tf=1h")).status, 401)
        ta = await self.base.login(A)
        self.assertEqual((await self.client.get("/api/owner/analysis?symbol=BTC&tf=1h", headers=bearer(ta))).status, 403)
        to = await self.base.login(HO)
        r = await self.client.get("/api/owner/analysis?symbol=BTC&tf=1h", headers=bearer(to))
        body = await r.json()
        self.assertEqual(r.status, 200, body)
        self.assertEqual(body["analysis"]["tf"], "1h")
        self.assertIn(body["analysis"]["status"], tfview.STATUSES)
        self.assertFalse(body["analysis"]["execution"]["allowed"])
        self.assertIn("не анализ выбранного таймфрейма", body["decision_scope"])
        self.assertFalse(body["auto_exec"]["enabled"])                     # по умолчанию выключено
        r = await self.client.post("/api/owner/analysis/auto-exec", json={"enabled": True}, headers=bearer(to, True))
        self.assertEqual(r.status, 200, await r.text())
        self.assertTrue((await r.json())["auto_exec"]["enabled"])           # владелец включает кнопкой
        r = await self.client.post("/api/owner/analysis/auto-exec", json={"enabled": False}, headers=bearer(to))
        self.assertEqual(r.status, 403)                                    # без CSRF-заголовка
        r = await self.client.post("/api/owner/analysis/auto-exec", json={"enabled": False}, headers=bearer(ta, True))
        self.assertEqual(r.status, 403)                                    # не владелец
        r = await self.client.post("/api/owner/analysis/auto-exec", json={"enabled": False}, headers=bearer(to, True))
        self.assertEqual(r.status, 200, await r.text())
        self.assertFalse((await r.json())["auto_exec"]["enabled"])
        d = await (await self.client.get("/api/owner/analysis/demo", headers=bearer(to))).json()
        self.assertFalse(d["auto_exec"]["enabled"])
        r = await self.client.post("/api/owner/analysis/run", json={"symbol": "ETH"}, headers=bearer(to, True))
        self.assertEqual(r.status, 200, await r.text())                    # анализ при выключенном исполнении работает
        j = await (await self.client.get("/api/owner/analysis/journal", headers=bearer(to))).json()
        self.assertEqual(j["counts"]["total"], 1)
        self.assertIn("setup_stats", j)
        rs = await (await self.client.get("/api/owner/analysis/research", headers=bearer(to))).json()
        self.assertEqual(set(rs["strategies"]), {"trend_pullback", "breakout", "range_reversal", "baseline_ema_cross"})
        tab = rs["research"]["results"]["table"]                          # итоги проверки до выпуска (без цен)
        self.assertTrue(tab)
        self.assertEqual({x["source"] for x in tab}, {"binance_archive"})
        self.assertNotIn('"entry"', json.dumps(rs["research"]))
        self.assertIsNone(W.get("Authorization"))


if __name__ == "__main__":
    unittest.main()
