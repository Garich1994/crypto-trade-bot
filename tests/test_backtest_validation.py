"""Phase 05.1 — проверки исправлений движка: полнота протокола, критерии успеха, независимость данных, атомарное
резервирование подтверждающего периода и восстановление после аварии, walk-forward/purged k-fold в процессе
исследования, сверка учёта и воспроизводимость seed. Только синтетика/фиктивные ряды в памяти, без сети."""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import textwrap
import threading
import unittest
from pathlib import Path
from unittest import mock

import numpy as np

from backtest_engine import audit as au, criteria as cr, independence as ind, metrics as mx, protocol as px
from backtest_engine import prospective as fw, scenarios as sc, skeptic as sk, validation as vd
from backtest_engine.data import Instrument
from backtest_engine.engine import Engine, EngineConfig
from backtest_engine.execution import ExecutionConfig
from backtest_engine.risk import RiskConfig
from backtest_engine.runner import run_workflow
from backtest_engine.store import ReservationError, Store
from backtest_engine.strategies import FuncStrategy, LabStrategy
from strategy_lab.registry import Registry

ROOT = Path(__file__).resolve().parent.parent
H = 3_600_000
DAY = 86_400_000
FEE = ExecutionConfig(fee_rate=0.001, spread_bps=0.0, slippage_bps=0.0, impact_bps_at_full=0.0)


def hist(symbols=("AUSDT", "BUSDT"), n=400, tf="1h"):
    return [sc.gbm(s, n, seed=i + 1, tf=tf, label="historical") for i, s in enumerate(symbols)]


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / "bt.db")
        self.reg = Registry(Path(self.tmp.name) / "lab.db")
        self.data = hist()

    def tearDown(self):
        self.tmp.cleanup()

    def proto(self, strategies=None, data=None, **kw):
        d = data or self.data
        args = dict(title="t", strategies=strategies or [LabStrategy("donchian")], source="binance", market="spot",
                    symbols=[x.symbol for x in d], tf=d[0].tf, start_ms=int(min(x.open_time[0] for x in d)),
                    end_ms=int(max(x.open_time[-1] for x in d)) + d[0].step,
                    success_criteria={"all": [{"metric": "metrics.n_trades", "op": ">=", "value": 1}]},
                    execution=FEE, risk=RiskConfig(), n_boot=100, robustness=False)
        args.update(kw)
        p = px.make_protocol(**args)
        self.store.register_protocol(p, 1)
        return p

    def confirm(self, p, strategies=None, data=None, **kw):
        d = data or self.data
        args = dict(mode="confirmatory", owner_user_id=1, store=self.store, registry=self.reg, protocol=p,
                    execution=FEE, source=p.source, market=p.market, robustness=False, n_boot=100)
        args.update(kw)
        return run_workflow(lambda: d, strategies or [LabStrategy("donchian")], **args)


# ------------------------------------------------------------------------------------------- 6.1 протокол
class ProtocolCompleteness(Base):
    def test_every_material_parameter_is_checked(self):
        p = self.proto()
        cases = {
            "seed": dict(seed=8),
            "methodology": dict(n_boot=200),
            "engine": dict(engine_cfg=EngineConfig(data_delay_ms=60_000)),
            "execution": dict(execution=FEE.with_(latency_ms=1000)),
            "risk": dict(risk=RiskConfig(max_positions=1)),
            "instruments": dict(instruments={"AUSDT": Instrument("AUSDT", tick_size=0.1)}),
        }
        for key, kw in cases.items():
            rep = self.confirm(p, **kw)
            self.assertEqual(rep["status"], "failed", key)
            self.assertEqual(rep["verdict"], "refused", key)          # данные не открывались
            self.assertIn(key, rep["error"], key)
        rep = self.confirm(p, strategies=[LabStrategy("donchian", {"rr": 3.0})])
        self.assertIn("strategies", rep["error"])
        rep = self.confirm(p, source="binance_us")
        self.assertIn("source", rep["error"])
        with mock.patch.object(px, "code_hash", return_value="другой-код"):
            rep = self.confirm(p)
        self.assertIn("code_hash", rep["error"])
        self.assertEqual(self.store.pending_reservations(), [])       # ни один отказ не зарезервировал период
        self.assertEqual(self.reg.usage(), [])

    def test_strategy_source_change_detected(self):
        a = FuncStrategy("f", lambda ctx: [], version="1")
        b = FuncStrategy("f", lambda ctx: [] if ctx else [], version="1")      # то же имя и версия, другой код
        self.assertNotEqual(px.strategies_spec([a])[0][3], px.strategies_spec([b])[0][3])
        p = self.proto(strategies=[a])
        rep = self.confirm(p, strategies=[b])
        self.assertIn("strategies", rep["error"])

    def test_timeframe_and_symbols_are_part_of_protocol(self):
        p = self.proto()
        rep = self.confirm(p, data=hist(tf="4h"))                     # загрузчик вернул не тот таймфрейм
        self.assertEqual(rep["status"], "failed")
        self.assertIn("таймфрейм", rep["error"])
        self.assertEqual(rep["verdict"], "failed")                    # данные открыты — период израсходован
        self.assertTrue(self.reg.overlaps(source="binance", market="spot", symbols=["AUSDT"], start_ms=p.start_ms,
                                          end_ms=p.end_ms))

    def test_data_hash_mismatch_consumes_period(self):
        hashes = px.data_hashes(self.data)
        hashes["AUSDT"] = "0" * 24
        p = self.proto(hashes=hashes)
        rep = self.confirm(p)
        self.assertEqual(rep["status"], "failed")
        self.assertIn("хеши данных", rep["error"])
        again = self.confirm(p)
        self.assertIn("повтор запрещён", again["error"])

    def test_invalid_criteria_rejected_at_registration(self):
        for bad in ({}, {"sharpe": 1}, {"all": [{"metric": "metrics.sharpe", "op": "~", "value": 1}]},
                    {"all": [{"metric": "metrics.sharpe", "op": ">=", "value": float("nan")}]}):
            with self.assertRaises(cr.CriteriaError):
                self.proto(success_criteria=bad)

    def test_unfinished_period_and_prospective_order(self):
        p = self.proto()
        rep = self.confirm(p, now_ms=p.end_ms - 1)
        self.assertIn("не завершён", rep["error"])
        p2 = self.proto(kind="prospective", notes="перспективный, зарегистрирован после начала")
        rep = self.confirm(p2)
        self.assertIn("ДО начала", rep["error"])
        p3 = self.proto(min_days=365, notes="минимум год")
        rep = self.confirm(p3)
        self.assertIn("минимума", rep["error"])

    def test_confirmatory_requires_loader(self):
        p = self.proto()
        rep = run_workflow(self.data, [LabStrategy("donchian")], mode="confirmatory", owner_user_id=1,
                           store=self.store, registry=self.reg, protocol=p, execution=FEE, source="binance",
                           robustness=False, n_boot=100)
        self.assertIn("загрузчик", rep["error"])
        self.assertEqual(rep["verdict"], "refused")


# ------------------------------------------------------------------------------------------- 6.2 критерии
class Criteria(Base):
    def test_evaluate_statuses(self):
        ctx = {"metrics": {"sharpe": 1.2, "n_trades": 150, "days": 400, "ci": {"sharpe": [-0.1, 2.0]}},
               "stress": {"liquidity_x0.25": {"net_pnl": 5.0}}}
        ok = cr.evaluate({"all": [{"metric": "metrics.sharpe", "op": ">=", "value": 1.0},
                                  {"metric": "stress.liquidity_x0.25.net_pnl", "op": ">", "value": 0}]}, ctx)
        self.assertEqual(ok["status"], "PASSED")
        bad = cr.evaluate({"all": [{"metric": "metrics.ci.sharpe.0", "op": ">", "value": 0}]}, ctx)
        self.assertEqual(bad["status"], "FAILED")
        self.assertEqual(bad["items"][0]["actual"], -0.1)
        na = cr.evaluate({"all": [{"metric": "metrics.sortino", "op": ">", "value": 0}]}, ctx)
        self.assertEqual(na["status"], "NOT_EVALUABLE")
        small = cr.evaluate({"sharpe_min": 1.0}, ctx, min_trades=200)
        self.assertEqual(small["status"], "INSUFFICIENT_SAMPLE")
        self.assertEqual(cr.normalize({"max_drawdown_max": 0.2}),
                         [{"metric": "metrics.max_drawdown", "op": "<=", "value": 0.2}])

    def test_assessment_separates_layers(self):
        p = self.proto(success_criteria={"all": [{"metric": "metrics.n_trades", "op": ">=", "value": 10 ** 6}]})
        rep = self.confirm(p)
        self.assertEqual(rep["status"], "finished", rep.get("error"))
        a = rep["assessment"]
        self.assertEqual(set(a), {"execution", "independence", "criteria", "stress", "validation", "skeptic",
                                  "trading_permission", "conclusion"})
        self.assertTrue(a["execution"]["ok"])
        self.assertTrue(a["independence"]["confirmatory_independent"])
        self.assertEqual(a["criteria"]["status"], "FAILED")           # выполнен корректно и независимо, но не прошёл
        self.assertEqual(a["trading_permission"], "none")
        self.assertEqual(a["validation"], {"walk_forward": "NOT_RUN", "purged_kfold": "NOT_RUN"})
        self.assertIn("критерии успеха: FAILED", a["conclusion"])
        events = [e["kind"] for e in self.store.reservation_events(rep["reservation_id"])]
        self.assertEqual(events, ["reserved", "journal_written", "data_opened", "completed"])

    def test_research_never_evaluates_success(self):
        rep = run_workflow(self.data, [LabStrategy("donchian")], mode="research", owner_user_id=1, store=self.store,
                           registry=self.reg, execution=FEE, source="binance", robustness=False, n_boot=100)
        self.assertEqual(rep["assessment"]["criteria"]["status"], "NOT_DEFINED")
        self.assertFalse(rep["assessment"]["independence"]["confirmatory_independent"])


# ------------------------------------------------------------------------------------------- 6.3 независимость
class Independence(Base):
    def test_assets_mapping(self):
        self.assertEqual(ind.assets("BTCUSDT"), {"BTC"})
        self.assertEqual(ind.assets("XBT/USD"), {"BTC"})
        self.assertEqual(ind.assets("BTC-PERP"), {"BTC"})
        self.assertEqual(ind.assets("BTCUSDC"), {"BTC"})
        self.assertEqual(ind.assets("ETHBTC"), {"ETH", "BTC"})
        self.assertEqual(ind.assets("1000PEPEUSDT"), {"PEPE"})
        self.assertEqual(ind.assets("WETH-USD"), {"ETH"})
        self.assertEqual(ind.assets("XBTUSD"), {"BTC"})                # не «XB» + TUSD
        self.assertIn("QQQ", ind.assets("QQQTUSD") | ind.assets("QQQT"))  # неизвестное — консервативно

    def test_same_asset_other_exchange_blocks_confirmation(self):
        d = hist(symbols=("BTCUSDT",))
        self.reg.record_usage(source="binance", market="spot", symbol="BTCUSDT", tf="1d", segment="oos",
                              start_ms=int(d[0].open_time[0]), end_ms=int(d[0].open_time[-1]))
        alias = [sc.gbm("BTCUSD", 400, seed=9, label="historical")]
        p = self.proto(data=alias, source="binance_us")
        rep = self.confirm(p, data=alias, source="binance_us")
        self.assertEqual(rep["verdict"], "refused")
        self.assertIn("те же рыночные события", rep["error"])

    def test_other_asset_overlap_allowed_but_flagged(self):
        self.reg.record_usage(source="binance", market="spot", symbol="ZZZUSDT", tf="1h", segment="oos",
                              start_ms=int(self.data[0].open_time[0]), end_ms=int(self.data[0].open_time[-1]))
        rep = self.confirm(self.proto())
        self.assertEqual(rep["status"], "finished", rep.get("error"))
        self.assertTrue(rep["assessment"]["independence"]["common_factor_overlap"])
        self.assertIn("COMMON_FACTOR_OVERLAP", {f["code"] for f in rep["skeptic"]["flags"]})

    def test_research_run_consumes_period_for_later_confirmation(self):
        run_workflow(self.data, [LabStrategy("donchian")], mode="research", owner_user_id=1, store=self.store,
                     registry=self.reg, execution=FEE, source="binance", robustness=False, n_boot=100)
        self.assertEqual({u["segment"] for u in self.reg.usage()}, {"phase05_research"})
        rep = self.confirm(self.proto())
        self.assertIn("уже использовался", rep["error"])

    def test_effective_sample_shrinks_with_autocorrelation(self):
        rng = np.random.default_rng(1)
        iid = rng.normal(0, 0.01, 500)
        ar = np.zeros(500)
        for i in range(1, 500):
            ar[i] = 0.7 * ar[i - 1] + rng.normal(0, 0.01)
        self.assertGreater(ind.effective_sample(iid)["n_eff"], ind.effective_sample(ar)["n_eff"] * 2)


# ------------------------------------------------------------------------------------------- 6.4 аварии
CRASH_CHILD = textwrap.dedent("""
    import os, sys
    sys.path.insert(0, {root!r})
    from pathlib import Path
    from backtest_engine import protocol as px, scenarios as sc
    from backtest_engine.execution import ExecutionConfig
    from backtest_engine.risk import RiskConfig
    from backtest_engine.runner import run_workflow
    from backtest_engine.store import Store
    from backtest_engine.strategies import LabStrategy
    from strategy_lab.registry import Registry
    d = Path({tmp!r})
    store, reg = Store(d / "bt.db"), Registry(d / "lab.db")
    data = [sc.gbm(s, 400, seed=i + 1, label="historical") for i, s in enumerate(("AUSDT", "BUSDT"))]
    FEE = ExecutionConfig(fee_rate=0.001, spread_bps=0.0, slippage_bps=0.0, impact_bps_at_full=0.0)
    p = px.make_protocol(title="crash", strategies=[LabStrategy("donchian")], source="binance", market="spot",
                         symbols=["AUSDT", "BUSDT"], tf="1h", start_ms=int(data[0].open_time[0]),
                         end_ms=int(data[0].open_time[-1]) + 3600000,
                         success_criteria={{"sharpe_min": 1.0}}, execution=FEE, risk=RiskConfig(), n_boot=100,
                         robustness=False)
    store.register_protocol(p, 1)
    print(p.hash, flush=True)
    def loader():
        os._exit(7)          # «выключение питания» в момент открытия проверочных данных
    run_workflow(loader, [LabStrategy("donchian")], mode="confirmatory", owner_user_id=1, store=store, registry=reg,
                 protocol=p, execution=FEE, source="binance", robustness=False, n_boot=100)
""")


class CrashSafety(Base):
    def test_hard_kill_after_reservation_keeps_period_used(self):
        out = subprocess.run([sys.executable, "-c", CRASH_CHILD.format(root=str(ROOT), tmp=self.tmp.name)],
                             capture_output=True, text=True, timeout=120, cwd=str(ROOT))
        self.assertEqual(out.returncode, 7, out.stderr)
        h = out.stdout.strip().splitlines()[-1]
        pend = self.store.pending_reservations()
        self.assertEqual([r["protocol_hash"] for r in pend], [h])
        self.assertEqual(len(self.reg.usage()), 2)                  # журнал записан ДО данных
        # повтор того же протокола и новый протокол на том же периоде — отказ
        with self.assertRaises(ReservationError):
            self.store.reserve(protocol_hash=h, owner_user_id=1, run_id="x", source="binance", market="spot",
                               symbols=["AUSDT"], tf="1h", start_ms=0, end_ms=1)
        rep = self.confirm(self.proto(notes="после аварии"))
        self.assertIn("уже использовался", rep["error"])
        # восстановление: процесс мёртв → aborted_recovered, период остаётся израсходованным
        done = self.store.recover_reservations(self.reg, older_than_s=0)
        self.assertEqual(len(done), 1)
        self.assertFalse(done[0]["journal_written_now"])
        self.assertEqual(self.store.pending_reservations(), [])
        self.assertEqual(len(self.reg.usage()), 2)

    def test_crash_between_reservation_and_journal(self):
        p = self.proto()
        rid = self.store.reserve(protocol_hash=p.hash, owner_user_id=1, run_id="r", source="binance", market="spot",
                                 symbols=list(p.symbols), tf=p.tf, start_ms=p.start_ms, end_ms=p.end_ms)
        self.assertEqual(self.reg.usage(), [])
        rep = self.confirm(self.proto(notes="другой протокол на том же периоде"))
        self.assertIn("уже использовался", rep["error"])           # резервирование учитывается без журнала
        done = self.store.recover_reservations(self.reg, older_than_s=0, alive=lambda pid: False)
        self.assertEqual(done, [{"reservation_id": rid, "protocol_hash": p.hash, "journal_written_now": True}])
        self.assertEqual(len(self.reg.usage()), 2)

    def test_recovery_skips_live_process(self):
        p = self.proto()
        self.store.reserve(protocol_hash=p.hash, owner_user_id=1, run_id="r", source="binance", market="spot",
                           symbols=list(p.symbols), tf=p.tf, start_ms=p.start_ms, end_ms=p.end_ms)
        self.assertEqual(self.store.recover_reservations(self.reg, older_than_s=3600), [])     # слишком свежее
        self.assertEqual(len(self.store.pending_reservations()), 1)

    def test_errors_after_engine_are_recorded(self):
        for target in ("backtest_engine.metrics.compute", "backtest_engine.benchmarks.compare",
                       "backtest_engine.store.Store.record_run"):
            with self.subTest(target=target):
                p = self.proto(notes=target)
                calls = {"n": 0}
                if target.endswith("record_run"):
                    real = Store.record_run

                    def flaky(self_, **kw):
                        calls["n"] += 1
                        if calls["n"] == 1:
                            raise OSError("диск переполнен")
                        return real(self_, **kw)
                    ctx = mock.patch.object(Store, "record_run", flaky)
                else:
                    ctx = mock.patch(target, side_effect=RuntimeError("сбой анализа"))
                with ctx:
                    rep = self.confirm(p)
                self.assertEqual(rep["status"], "failed")
                self.assertEqual(rep["verdict"], "failed")
                kinds = [e["kind"] for e in self.store.reservation_events(rep["reservation_id"])]
                self.assertEqual(kinds[-1], "failed")
                self.assertIn("data_opened", kinds)
                # период израсходован: следующий протокол на нём не пройдёт
                self.assertIn("уже использовался", self.confirm(self.proto(notes=target + "-2"))["error"])
                self.tearDown()
                self.setUp()

    def test_keyboard_interrupt_after_reservation(self):
        p = self.proto()

        def loader():
            raise KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            run_workflow(loader, [LabStrategy("donchian")], mode="confirmatory", owner_user_id=1, store=self.store,
                         registry=self.reg, protocol=p, execution=FEE, source="binance", robustness=False, n_boot=100)
        rid = self.store.reservation_for(p.hash)["reservation_id"]
        self.assertEqual([e["kind"] for e in self.store.reservation_events(rid)],
                         ["reserved", "journal_written", "failed"])
        self.assertEqual(self.store.pending_reservations(), [])

    def test_concurrent_reservations_only_one_wins(self):
        p = self.proto()
        results = []

        def go(i):
            try:
                self.store.reserve(protocol_hash=p.hash, owner_user_id=1, run_id=f"r{i}", source="binance",
                                   market="spot", symbols=list(p.symbols), tf=p.tf, start_ms=p.start_ms,
                                   end_ms=p.end_ms)
                results.append("ok")
            except ReservationError:
                results.append("refused")
        th = [threading.Thread(target=go, args=(i,)) for i in range(6)]
        for t in th:
            t.start()
        for t in th:
            t.join()
        self.assertEqual(sorted(results), ["ok"] + ["refused"] * 5)

    def test_reservations_are_immutable(self):
        import sqlite3
        p = self.proto()
        self.store.reserve(protocol_hash=p.hash, owner_user_id=1, run_id="r", source="binance", market="spot",
                           symbols=list(p.symbols), tf=p.tf, start_ms=p.start_ms, end_ms=p.end_ms)
        con = sqlite3.connect(self.store.path)
        try:
            for q in ("DELETE FROM bt_reservations", "UPDATE bt_reservations SET end_ms=0",
                      "DELETE FROM bt_reservation_events"):
                with self.assertRaises(sqlite3.DatabaseError):
                    con.execute(q)
        finally:
            con.close()


# ------------------------------------------------------------------------------------------- 6.5 walk-forward
class Validation(unittest.TestCase):
    def test_selection_uses_only_training_window(self):
        days = np.arange(800)
        R = np.zeros((800, 2))
        R[:400, 0], R[400:, 0] = 0.002, -0.002          # вариант 0 хорош в первой половине
        R[:400, 1], R[400:, 1] = -0.001, 0.003          # вариант 1 — во второй
        rng = np.random.default_rng(0)
        R += rng.normal(0, 0.001, R.shape)
        cfg = vd.config({"train_days": 200, "test_days": 100, "embargo_days": 0, "purge_days": 0})
        wf = vd.walk_forward_eval(days, R, cfg, [{"v": 0}, {"v": 1}])
        self.assertEqual(wf["status"], "RUN")
        for f in wf["folds"]:
            a, b = f["train_days"]
            best_train = int(np.argmax([mx.sharpe(R[a:b + 1, j]) for j in range(2)]))
            self.assertEqual(f["chosen"], best_train)
        self.assertTrue(wf["selection"])
        self.assertGreater(wf["degradation"], 0)        # смена режима → вне выборки хуже

    def test_insufficient_and_not_run(self):
        r = Engine(hist(n=300), [LabStrategy("donchian")], execution=FEE).run()
        out = vd.run([(None, r)], step_ms=H)
        self.assertEqual(out["walk_forward"]["status"], "INSUFFICIENT_DATA")
        self.assertEqual(out["purged_kfold"]["status"], "INSUFFICIENT_DATA")
        off = vd.run([(None, r)], step_ms=H, enabled=False)
        self.assertEqual(off["walk_forward"]["status"], "NOT_RUN")

    def test_research_workflow_runs_walk_forward_and_purged(self):
        data = [sc.gbm("AUSDT", 6 * 760, seed=3, tf="4h", sigma=0.02, label="historical")]
        with tempfile.TemporaryDirectory() as d:
            rep = run_workflow(data, [LabStrategy("donchian")], mode="research", owner_user_id=1,
                               store=Store(Path(d) / "b.db"), execution=FEE, n_boot=100,
                               strategy_factory=lambda p: [LabStrategy("donchian", p)],
                               sensitivity_grid=[{"rr": 1.5}, {"rr": 2.0}, {"rr": 3.0}])
        v = rep["validation"]
        self.assertEqual(v["walk_forward"]["status"], "RUN")
        self.assertEqual(v["purged_kfold"]["status"], "RUN")
        self.assertEqual(v["variants"], 4)
        self.assertTrue(v["walk_forward"]["selection"])
        self.assertGreaterEqual(v["walk_forward"]["n_folds"], 2)
        self.assertGreaterEqual(v["config"]["purge_days"], 1)
        self.assertEqual(rep["assessment"]["validation"], {"walk_forward": "RUN", "purged_kfold": "RUN"})

    def test_purge_from_longest_trade(self):
        r = {"trades": [{"bars_held": 13}, {"bars_held": 2}]}
        self.assertEqual(vd.purge_days_for([r], 4 * H), 4)        # 13·4 ч = 52 ч → 3 дня + 1


# ------------------------------------------------------------------------------------------- 6.6 аудит
class ResearchAudit(unittest.TestCase):
    def test_reconciliation_and_tamper_detection(self):
        ex = ExecutionConfig()
        r = Engine(hist(n=800), [LabStrategy("donchian")], execution=ex).run()
        m = mx.compute(r, n_boot=100)
        ok = au.reconcile(r, m, fee_rate=ex.fee_rate)
        self.assertTrue(ok["ok"], [c for c in ok["checks"] if not c["ok"]])
        self.assertGreater(len(r["trades"]), 0)
        self.assertEqual(r["open_after_close"], 0)
        bad = dict(r, trades=[dict(t) for t in r["trades"]])
        bad["trades"][0]["pnl"] += 1.0
        res = au.reconcile(bad, m, fee_rate=ex.fee_rate)
        self.assertFalse(res["ok"])
        review = sk.review(bad, m, mode="research", reconciliation=res)
        self.assertEqual(review["verdict"], "rejected")
        self.assertEqual(review["trading_permission"], "none")

    def test_seed_reproducibility(self):
        data = hist(n=1500)

        def run(seed):
            with tempfile.TemporaryDirectory() as d:
                return run_workflow(data, [LabStrategy("donchian")], mode="demo", owner_user_id=1,
                                    store=Store(Path(d) / "b.db"), execution=FEE, n_boot=100, seed=seed)
        a, b, c = run(3), run(3), run(4)
        self.assertEqual(a["metrics"]["ci"], b["metrics"]["ci"])
        self.assertEqual(a["robustness"]["monte_carlo"], b["robustness"]["monte_carlo"])
        self.assertEqual(a["robustness"]["stress"]["missing_data_5pct"], b["robustness"]["stress"]["missing_data_5pct"])
        self.assertEqual(a["metrics"]["risk_of_ruin"], b["metrics"]["risk_of_ruin"])
        self.assertEqual(a["result"]["result_sha"], c["result"]["result_sha"])     # seed не влияет на сам прогон
        self.assertNotEqual(a["metrics"]["ci"], c["metrics"]["ci"])                # но влияет на бутстреп

    def test_code_hash_ignores_line_endings(self):
        with tempfile.TemporaryDirectory() as d:
            r = Path(d)
            (r / "backtest_engine").mkdir()
            (r / "backtest_engine" / "a.py").write_bytes(b"x = 1\r\n")
            h1 = px.code_hash(r)
            (r / "backtest_engine" / "a.py").write_bytes(b"x = 1\n")
            self.assertEqual(h1, px.code_hash(r))
            (r / "backtest_engine" / "a.py").write_bytes(b"x = 2\n")
            self.assertNotEqual(h1, px.code_hash(r))


# ------------------------------------------------------------------------------------------- 7 перспективная проверка
class Prospective(Base):
    def _plan(self, start, **kw):
        args = dict(title="forward", strategies=[LabStrategy("donchian")], source="binance", market="spot",
                    symbols=["AUSDT"], tf="1h", start_ms=start, min_days=90, min_trades=30,
                    success_criteria={"all": [{"metric": "metrics.sharpe", "op": ">=", "value": 0.5}]},
                    execution=FEE, risk=RiskConfig(), n_boot=100, robustness=False)
        args.update(kw)
        return fw.make_forward_protocol(**args)

    def _rows(self, start, n, seed=1):
        s = sc.gbm("AUSDT", n, seed=seed, label="historical")
        return [[int(start + i * H), s.open[i], s.high[i], s.low[i], s.close[i], s.volume[i], 0, s.quote_volume[i]]
                for i in range(n)]

    def test_registration_rules(self):
        import time as _t
        now = int(_t.time() * 1000)
        future = now - now % H + 2 * DAY
        with self.assertRaises(fw.ForwardError):
            self._plan(now - now % H - DAY)                     # начало в прошлом
        with self.assertRaises(fw.ForwardError):
            self._plan(future, min_days=7)                      # несколько дней — не выборка
        with self.assertRaises(fw.ForwardError):
            self._plan(future, min_trades=5)
        with self.assertRaises(fw.ForwardError):
            self._plan(future + 1)                              # не на границе бара
        p = self._plan(future)
        self.assertEqual(p.kind, "prospective")
        self.assertEqual(p.end_ms - p.start_ms, 90 * DAY)       # конец фиксирован при регистрации

    def test_journal_policy_closed_only_and_immutable(self):
        j = fw.CandleJournal(self.store)
        with self.assertRaises(fw.ForwardError):
            j.append(source="unknown_source", market="spot", symbol="AUSDT", tf="1h", candles=[])
        with self.assertRaises(fw.ForwardError):                # Source Policy: фьючерсы не разрешены
            j.append(source="binance", market="linear", symbol="AUSDT", tf="1h", candles=[])
        t0 = sc.T0
        rows = self._rows(t0, 10)
        r = j.append(source="binance", market="spot", symbol="AUSDT", tf="1h", candles=rows, now_ms=t0 + 9 * H + 1)
        self.assertEqual((r["added"], r["unclosed_or_off_grid"]), (9, 1))   # последняя ещё не закрыта
        changed = [list(x) for x in rows[:2]]
        changed[0][5] *= 1.01                                   # другой объём за ту же свечу
        r2 = j.append(source="binance", market="spot", symbol="AUSDT", tf="1h", candles=changed, now_ms=t0 + 20 * H)
        self.assertEqual((r2["added"], r2["duplicates"], r2["conflicts"]), (0, 1, 1))   # первая версия сохранена
        self.assertTrue(j.verify_chain("binance", "spot", "AUSDT", "1h"))
        import sqlite3
        con = sqlite3.connect(self.store.path)
        try:
            with self.assertRaises(sqlite3.DatabaseError):
                con.execute("UPDATE fw_candles SET c = 1")
        finally:
            con.close()

    def test_full_cycle_status_without_results_then_evaluate(self):
        import time as _t
        now = int(_t.time() * 1000)
        start = now - now % H + 2 * H
        p = self._plan(start)
        self.store.register_protocol(p, 1)
        j = fw.CandleJournal(self.store)
        self.assertEqual(j.status(p, now)["state"], "registered")
        early = fw.evaluate(j, p, [LabStrategy("donchian")], now_ms=start + 10 * DAY, owner_user_id=1,
                            store=self.store, registry=self.reg, execution=FEE, source="binance", market="spot",
                            robustness=False, n_boot=100)
        self.assertEqual(early["status"], "NOT_READY")          # до конца периода — без доступа к данным
        self.assertEqual(self.store.pending_reservations(), [])
        n = (p.end_ms - p.start_ms) // H
        j.append(source="binance", market="spot", symbol="AUSDT", tf="1h", candles=self._rows(start - 5 * H, n + 5),
                 now_ms=p.end_ms + H, policy_check=lambda s, m: True)
        st = j.status(p, p.end_ms + H)
        self.assertEqual(st["state"], "ready")
        self.assertNotIn("close", json.dumps(st))               # статус без цен
        rep = fw.evaluate(j, p, [LabStrategy("donchian")], now_ms=p.end_ms + H, owner_user_id=1, store=self.store,
                          registry=self.reg, execution=FEE, source="binance", market="spot", robustness=False,
                          n_boot=100)
        self.assertEqual(rep["status"], "finished", rep.get("error"))
        self.assertTrue(rep["usage"]["independent"])
        self.assertIn(rep["assessment"]["criteria"]["status"], ("PASSED", "FAILED", "INSUFFICIENT_SAMPLE"))
        self.assertEqual(rep["assessment"]["trading_permission"], "none")
        again = fw.evaluate(j, p, [LabStrategy("donchian")], now_ms=p.end_ms + H, owner_user_id=1, store=self.store,
                            registry=self.reg, execution=FEE, source="binance", market="spot", robustness=False,
                            n_boot=100)
        self.assertEqual(again["verdict"], "refused")


if __name__ == "__main__":
    unittest.main()
