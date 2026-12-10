"""Результаты для владельца в сводке MT5: позиции демо-счёта, Shadow, активность агентов — три контура раздельно.

Только подменные базы во временном каталоге: без терминала MT5, без сети и без заявок. Проверяется: причины открытия
и закрытия (причина сделки брокера, журнал событий, цена закрытия у прежних записей), время сделок брокера в UTC,
итоги по стратегиям (Win Rate, PF, R, доходность), Shadow только по контуру shadow, отсутствие цен, номера счёта,
имени сервера и тикетов в выгрузке, размер сводки.
"""
from __future__ import annotations

import calendar
import json
import os
import re
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path

from brokers.mt5 import desk as D
from brokers.mt5 import owner_results as R
from brokers.mt5 import sync as SY
from brokers.mt5.demo_engine import Decision, Ledger
from brokers.mt5.research import summary
from brokers.mt5.shadow.store import ShadowStore

LOGIN = 5551986
SERVER = "MetaQuotes-Demo"
DAY = calendar.timegm((2026, 12, 7, 0, 0, 0))         # зима: сервер = UTC+2
SRV = 2 * 3600 * 1000
HID = "hy_aaaaaaaaaaaaaaaa"


def did(sym: str, n: int, mode: str = "experimental") -> str:
    return f"desk:{mode}:{HID}:{sym}:{(DAY + n * 3600) * 1000}"


class Fixture:
    """Журнал исполнения, журнал решений отдела и статус шага — как на ПК, но с выдуманными числами."""

    def __init__(self, root: Path):
        self.root = root
        self.priv = root / "mt5"
        self.priv.mkdir(parents=True, exist_ok=True)
        (root / "brokers").mkdir(exist_ok=True)
        self.paths = {"status": root / "brokers" / "mt5_desk.json", "desk": self.priv / "trading_desk.db",
                      "ledger": root / "brokers" / "mt5_demo.db", "lab": self.priv / "strategy_lab_mt5.db"}
        self.led = Ledger(self.paths["ledger"], clock=lambda: DAY + 86400)
        self.store = D.DeskStore(self.paths["desk"], clock=lambda: DAY + 86400)
        self.n = 0
        self.ticket = 900000000

    def trade(self, sym, side, *, fill, sl, tp, risk, outs=(), state="closed", mode="experimental", reason_code=None,
              strategy="volatility_breakout", event=None, regime="trend/high_vol"):
        self.n += 1
        d = did(sym, self.n, mode)
        dec = Decision(d, sym, side, 0.1, sl, tp, f"{strategy}@1|{mode}",
                       f"{strategy}: условие на закрытии бара, стоп 1.5·ATR, цель 2R, риск ≈ ${risk}", ())
        self.led.insert(dec, {"risk_to_stop": risk, "equity": 10000})
        self.led.update(d, state=state, price=fill, position_ticket=self.ticket + self.n)
        self.store.log("c1", "execution", "risk.paper_execution", "open", "исполнение: open", mode=mode,
                       hypothesis_id=HID, strategy=strategy, tf="1d", symbol=sym, regime=regime, side=side,
                       decision_id=d, sl=sl, tp=tp)
        t0 = (DAY + self.n * 3600) * 1000 + SRV
        self._deal(dec.tag, sym, "in", side, fill, 0.0, -0.7, t0, None)
        for k, (px, profit) in enumerate(outs, 1):
            self._deal(dec.tag, sym, "out", "sell" if side == "buy" else "buy", px, profit, -0.7, t0 + k * 600_000,
                       reason_code)
        if event:
            self.led.event("close", {"decision": d, "reason": event, "retcode": 10009})
        return d

    def _deal(self, tag, sym, entry, side, px, profit, comm, t, reason):
        self.ticket += 1
        self.led.add_deal({"deal_ticket": self.ticket, "position_ticket": 1, "tag": tag, "symbol": sym, "entry": entry,
                           "side": side, "volume": 0.1, "price": px, "profit": profit, "commission": comm, "swap": 0.0,
                           "fee": 0.0, "time_ms": t, "reason": reason})

    def status(self, equity=10_000.0):
        st = {"ts_utc": "2026-12-08T00:00:00Z", "mode": "execute", "risk_engine": "v2", "errors": ["x"],
              "chain": list(D.CHAIN), "kill_switch": {"engaged": False},
              "account": {"mode": "demo", "server": SERVER, "login": LOGIN, "login_tail": "986", "equity": equity}}
        self.paths["status"].write_text(json.dumps(st), encoding="utf-8")
        return st

    def close(self):
        self.led.close()
        self.store.close()


class DeskTrades(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.f = Fixture(Path(self.tmp.name))

    def tearDown(self):
        self.f.close()
        self.tmp.cleanup()

    def view(self):
        return R.desk_trades(self.f.paths["ledger"], self.f.store, self.f.status())

    def test_positions_reasons_times_and_strategy_totals(self):
        F = self.f
        tp = F.trade("EURUSD", "buy", fill=1.1000, sl=1.0950, tp=1.1100, risk=20.0, outs=[(1.1100, 41.4)],
                     reason_code=5)
        old_sl = F.trade("GBPUSD", "sell", fill=1.3000, sl=1.3050, tp=1.2900, risk=20.0, outs=[(1.3051, -18.6)])
        tm = F.trade("XAUUSD", "buy", fill=2000.0, sl=1990.0, tp=2020.0, risk=10.0, outs=[(2003.0, 3.4)],
                     reason_code=3, event="выход по времени: 20 баров (1d)")
        so = F.trade("USDJPY", "buy", fill=150.0, sl=149.0, tp=152.0, risk=10.0, outs=[(149.5, -6.0)], reason_code=6)
        op = F.trade("AUDUSD", "sell", fill=0.65, sl=0.655, tp=0.64, risk=15.0, state="open")
        F.led.insert(Decision("tech:probe", "EURUSD", "buy", 0.01, 1.0, 1.2, "probe", "техпроверка", ()), {})
        v = self.view()
        self.assertEqual(v["status"], "ok")
        self.assertEqual(v["contour"], "demo_exec")
        by = {p["symbol"]: p for p in v["positions"]}
        self.assertEqual(set(by), {"EURUSD", "GBPUSD", "XAUUSD", "USDJPY", "AUDUSD"}, "техпроверка не сделка отдела")
        self.assertEqual(v["positions"][0]["state"], "open", "открытые позиции — первыми")
        e = by["EURUSD"]
        self.assertEqual((e["close_code"], e["close_basis"]), ("tp", "broker"))
        self.assertEqual(e["result_usd"], 40.0)                       # 41.4 прибыли − 2 × 0.7 комиссии
        self.assertEqual(e["result_r"], 2.0)
        self.assertEqual(e["target_rr"], 2.0)
        self.assertEqual(e["risk_usd"], 20.0)
        self.assertEqual(e["opened_at"], "2026-12-07T01:00:00Z", "время сервера (UTC+2) переведено в UTC")
        self.assertEqual(e["closed_at"], "2026-12-07T01:10:00Z")
        self.assertIn("стоп 1.5·ATR", e["open_reason"])
        self.assertEqual((e["mode"], e["strategy"], e["tf"], e["regime"]),
                         ("experimental", "volatility_breakout", "1d", "trend/high_vol"))
        self.assertEqual((by["GBPUSD"]["close_code"], by["GBPUSD"]["close_basis"]), ("sl", "price"),
                         "прежняя запись без причины брокера — по цене закрытия")
        self.assertEqual((by["XAUUSD"]["close_code"], by["XAUUSD"]["close_basis"]), ("time", "journal"))
        self.assertIn("по времени", by["XAUUSD"]["close_reason"])
        self.assertEqual(by["USDJPY"]["close_code"], "stop_out")
        a = by["AUDUSD"]
        self.assertEqual((a["state"], a["result_usd"], a["result_r"], a.get("close_code")), ("open", None, None, None))
        self.assertEqual((v["open_total"], v["closed_total"]), (1, 4))
        m = v["by_mode"]["experimental"]
        nets = [40.0, -20.0, 2.0, -7.4]
        self.assertEqual((m["trades"], m["wins"], m["losses"]), (4, 2, 2))
        self.assertEqual(m["win_rate"], 0.5)
        self.assertEqual(m["profit_factor"], round(42.0 / 27.4, 3))
        self.assertEqual(m["net_usd"], round(sum(nets), 2))
        base = 10_000.0 - sum(nets)
        self.assertEqual(m["return_pct"], round(sum(nets) / base * 100, 4))
        self.assertEqual(m["open_positions"], 1)
        self.assertEqual(v["by_mode"]["validated"]["trades"], 0)
        (s,) = v["by_strategy"]
        self.assertEqual((s["strategy"], s["trades"], s["open_positions"]), ("volatility_breakout", 4, 1))
        self.assertEqual(s["net_r"], round(2.0 - 1.0 + 0.2 - 0.74, 3))
        for x in (tp, old_sl, tm, so, op):
            self.assertTrue(x.startswith("desk:"))

    def test_no_ledger_and_no_trades_are_honest(self):
        v = R.desk_trades(Path(self.tmp.name) / "nope.db", self.f.store, None)
        self.assertEqual((v["status"], v["positions"]), ("no_ledger", []))
        v = self.view()
        self.assertEqual((v["status"], v["positions"], v["by_mode"]["experimental"]["trades"]), ("ok", [], 0))
        self.assertIsNone(v["by_mode"]["experimental"]["win_rate"], "нет сделок — нет Win Rate, а не 0")

    def test_positions_capped_open_kept(self):
        for i in range(R.MAX_POSITIONS + 15):
            self.f.trade(f"S{i:03d}", "buy", fill=1.0, sl=0.9, tp=1.2, risk=5.0, outs=[(1.2, 10.0)], reason_code=5)
        self.f.trade("OPEN1", "buy", fill=1.0, sl=0.9, tp=1.2, risk=5.0, state="open")
        v = self.view()
        self.assertEqual(len(v["positions"]), R.MAX_POSITIONS)
        self.assertIn("OPEN1", {p["symbol"] for p in v["positions"]})
        self.assertEqual(v["by_mode"]["experimental"]["trades"], R.MAX_POSITIONS + 15, "итоги — по всем сделкам")

    def test_ledger_reads_only(self):
        self.f.trade("EURUSD", "buy", fill=1.1, sl=1.09, tp=1.12, risk=10.0, outs=[(1.12, 20.0)], reason_code=5)
        before = self.f.paths["ledger"].stat().st_mtime_ns, self.f.paths["ledger"].read_bytes()
        self.view()
        self.assertEqual(before, (self.f.paths["ledger"].stat().st_mtime_ns, self.f.paths["ledger"].read_bytes()))


class LedgerMigration(unittest.TestCase):
    def test_old_ledger_gets_reason_column_and_keeps_rows(self):
        with tempfile.TemporaryDirectory() as t:
            p = Path(t) / "old.db"
            con = sqlite3.connect(p)
            con.execute("CREATE TABLE deals (deal_ticket INTEGER PRIMARY KEY, position_ticket INTEGER, tag TEXT, "
                        "symbol TEXT, entry TEXT, side TEXT, volume REAL, price REAL, profit REAL, commission REAL, "
                        "swap REAL, fee REAL, time_ms INTEGER)")
            con.execute("INSERT INTO deals VALUES (1,1,'cp:x','EURUSD','out','sell',0.1,1.1,5,0,0,0,1000)")
            con.commit()
            con.close()
            led = Ledger(p)
            try:
                led.add_deal({"deal_ticket": 2, "position_ticket": 1, "tag": "cp:x", "symbol": "EURUSD", "entry": "out",
                              "side": "sell", "volume": 0.1, "price": 1.1, "profit": 1, "commission": 0, "swap": 0,
                              "fee": 0, "time_ms": 2000, "reason": 4})
                led.add_deal({"deal_ticket": 3, "position_ticket": 1, "tag": "cp:x", "symbol": "EURUSD", "entry": "in",
                              "side": "buy", "volume": 0.1, "price": 1.1, "profit": 0, "commission": 0, "swap": 0,
                              "fee": 0, "time_ms": 3000})
                self.assertEqual([d["reason"] for d in led.deals()], [None, 4, None])
            finally:
                led.close()
            Ledger(p).close()                                         # повторное открытие — без второй миграции


class Shadow(unittest.TestCase):
    def test_only_shadow_contour_aggregates_and_runs(self):
        now = DAY + 86400 + 3600
        with tempfile.TemporaryDirectory() as t:
            s = ShadowStore(Path(t) / "shadow.db", clock=lambda: now)
            spec = {"family": "trend_ema", "tf": "15m", "policy": "fixed_rr2", "params": {"rr": 2}, "version": "1"}
            v = s.register(spec, "shadow", DAY)
            vr = s.register(spec, "replay", DAY)
            rows = [{"symbol": "EURUSD", "signal_t": DAY + i * 900, "entry_t": DAY + i * 900 + 900, "status": "closed",
                     "r": r, "cluster": f"c{i}", "side": 1, "entry_px": 1.1, "stop": 1.09, "target": 1.12}
                    for i, r in enumerate((2.0, -1.0, -1.0))]
            rows.append({"symbol": "GBPUSD", "signal_t": DAY, "entry_t": DAY + 900, "status": "open", "cluster": "o",
                         "side": -1})
            s.record(v, rows)
            s.record(vr, [{**r, "r": 5.0} for r in rows])
            rid = s.start_run("shadow")
            s.finish_run(rid, json.dumps({"closed_trades_this_pass": 3}))
            out = R.shadow_view(Path(t) / "shadow.db", now=now)
        self.assertEqual((out["status"], out["contour"], out["virtual"]), ("ok", "shadow", True))
        T = out["totals"]
        self.assertEqual((T["closed_trades"], T["open_positions"], T["wins"], T["losses"]), (3, 1, 1, 2))
        self.assertEqual((T["profit_factor"], T["net_r"], T["effective_n"]), (1.0, 0.0, 3))
        self.assertEqual(T["expectancy_r"], 0.0)
        (row,) = out["top"]
        self.assertEqual((row["family"], row["tf"], row["policy"]), ("trend_ema", "15m", "fixed_rr2"))
        self.assertEqual((out["runs"]["passes_today"], out["runs"]["last_closed_this_pass"]), (1, 3))
        self.assertNotIn("1.09", json.dumps(out), "цены виртуальных сделок не выгружаются")

    def test_missing_journal(self):
        self.assertEqual(R.shadow_view(Path(tempfile.gettempdir()) / "no-such-shadow.db")["status"], "no_journal")


class Export(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.f = Fixture(Path(self.tmp.name))

    def tearDown(self):
        self.f.close()
        self.tmp.cleanup()

    def test_full_export_keeps_contours_apart_and_leaks_nothing(self):
        F = self.f
        F.trade("EURUSD", "buy", fill=1.1, sl=1.095, tp=1.11, risk=20.0, outs=[(1.11, 41.4)], reason_code=5)
        F.trade("AUDUSD", "sell", fill=0.65, sl=0.655, tp=0.64, risk=15.0, state="open")
        F.status()
        rep = F.priv / "research"
        rep.mkdir()
        (rep / "report-20261209-020053.json").write_text(json.dumps(
            {"generated_at": "2026-12-09T02:00Z", "trials": {"total_trials_lower_bound": 976},
             "results": [{"status": "rejected_in_sample"}]}), encoding="utf-8")
        (rep / "report-scratch-20261209-030000.json").write_text("{}", encoding="utf-8")
        sh = ShadowStore(F.priv / "shadow.db")
        sh.record(sh.register({"family": "f", "tf": "1h", "policy": "fixed_rr2", "params": {}, "version": "1"},
                              "shadow", DAY),
                  [{"symbol": "EURUSD", "signal_t": DAY, "entry_t": DAY, "status": "closed", "r": 1.5, "cluster": "c",
                    "side": 1, "entry_px": 1.23456}])
        out = SY.export_offline(F.priv, F.paths)
        txt = out.read_text(encoding="utf-8")
        s = json.loads(txt)
        self.assertEqual(s["contract"], summary.CONTRACT, "контракт прежний — старый сервер принимает сводку")
        self.assertEqual(s["desk"]["contract"], D.VIEW_CONTRACT)
        tr = s["desk"]["trades"]
        self.assertEqual((tr["contour"], tr["open_total"], tr["closed_total"]), ("demo_exec", 1, 1))
        self.assertEqual(s["shadow"]["contour"], "shadow")
        self.assertEqual(s["shadow"]["totals"]["closed_trades"], 1)
        ag = s["agents_activity"]
        self.assertEqual((ag["desk"]["mode"], ag["desk"]["cycle_errors"], ag["desk"]["risk_engine"]), ("execute", 1, "v2"))
        self.assertEqual(ag["research"]["trials_total"], 976)
        self.assertEqual(ag["research"]["reports_total"], 1, "черновые отчёты не считаются")
        self.assertEqual(ag["shadow"]["closed_trades"], 1)
        # редакция: ни номера счёта, ни его хвоста, ни имени сервера, ни цен и SL/TP, ни тикетов
        self.assertNotIn(str(LOGIN), txt)
        self.assertNotIn(SERVER, txt)
        self.assertIsNone(re.search(r"(?<![\d.])9000000\d\d(?!\d)", txt), "тикеты брокера")
        for px in ("1.095", "1.11,", "0.655", "1.23456"):
            self.assertNotIn(px, txt)
        bad = set()

        def walk(x):
            if isinstance(x, dict):
                bad.update(k for k in x if k in summary._FORBIDDEN_KEYS)
                for v in x.values():
                    walk(v)
            elif isinstance(x, list):
                for v in x:
                    walk(v)
        walk(s)
        self.assertEqual(bad, set())
        rx = (Path(__file__).resolve().parent.parent / "scripts" / "mt5_sync_receive.sh").read_text(encoding="utf-8")
        recv = set(re.findall(r'"(\w+)"', rx.split("FORBIDDEN = {", 1)[1].split("}", 1)[0]))
        self.assertTrue(recv <= summary._FORBIDDEN_KEYS, "выгрузка вычищает всё, что отвергает приёмник сервера")

    def test_payload_small_with_many_trades_and_shadow_rows(self):
        F = self.f
        for i in range(400):
            F.trade(f"S{i % 14:02d}", "buy", fill=1.0, sl=0.9, tp=1.2, risk=25.0, outs=[(1.2 if i % 3 else 0.9,
                                                                                          50.0 if i % 3 else -25.0)],
                    reason_code=5 if i % 3 else 4, strategy=f"fam{i % 9}")
        F.status()
        sh = ShadowStore(F.priv / "shadow.db")
        for fam in range(17):
            for tf in ("15m", "30m", "1h", "4h", "1d"):
                for pol in ("fixed_rr2", "fixed_rr3", "be1r_rr2", "be1r_rr3", "ladder_rr3", "atr_trail"):
                    v = sh.register({"family": f"fam{fam}", "tf": tf, "policy": pol, "params": {}, "version": "1"},
                                    "shadow", DAY)
                    sh.record(v, [{"symbol": f"S{k}", "signal_t": DAY + k, "entry_t": DAY + k, "status": "closed",
                                   "r": (-1.0 if k % 2 else 2.0), "cluster": f"{fam}{tf}{k}", "side": 1}
                                  for k in range(5)])
        out = SY.export_offline(F.priv, F.paths)
        size = out.stat().st_size
        s = json.loads(out.read_text(encoding="utf-8"))
        self.assertEqual(len(s["desk"]["trades"]["positions"]), R.MAX_POSITIONS)
        self.assertEqual(len(s["shadow"]["top"]), R.SHADOW_TOP)
        self.assertEqual(s["shadow"]["rows_total"], 17 * 5 * 6)
        self.assertLess(size, 300_000, size)

    def test_broken_shadow_journal_does_not_stop_export(self):
        F = self.f
        F.status()
        (F.priv / "shadow.db").write_bytes(b"not a database" * 100)
        s = json.loads(SY.export_offline(F.priv, F.paths).read_text(encoding="utf-8"))
        self.assertEqual(s["shadow"]["status"], "error")
        self.assertEqual(s["desk"]["trades"]["status"], "ok")

    def test_latest_report_by_write_time_not_name(self):
        rep = self.f.priv / "research"
        rep.mkdir()
        a, b = rep / "report-xinst-20261209-103336.json", rep / "report-20261210-020000.json"
        a.write_text(json.dumps({"generated_at": "old"}), encoding="utf-8")
        b.write_text(json.dumps({"generated_at": "new"}), encoding="utf-8")
        os.utime(a, (time.time() - 3600, time.time() - 3600))
        self.assertEqual(SY._latest_report(self.f.priv)["generated_at"], "new")


class ShadowVersions(unittest.TestCase):
    """Shadow по версиям модели: текущая — по умолчанию, прежняя — «устаревшая модель, ограниченная достоверность».
    Оба состояния журнала: с таблицей model_versions и без неё."""

    def fill(self, path: Path) -> None:
        old = ShadowStore(path, clock=lambda: DAY + 100)
        new = ShadowStore(path, clock=lambda: DAY + 5000)
        for store, ver, rs in ((old, "p2-shadow-1", (2.0, 2.0, -1.0)), (new, "p2-shadow-2", (-1.0, 1.5))):
            v = store.register({"family": "trend_ema", "tf": "1h", "policy": "fixed_rr2", "params": {"rr": 2},
                                "version": ver}, "shadow", DAY)
            store.record(v, [{"symbol": "EURUSD", "signal_t": DAY + i * 3600, "entry_t": DAY + i * 3600,
                              "exit_t": DAY + i * 3600 + 60, "status": "closed", "r": r, "cluster": f"{ver}{i}",
                              "side": 1, "entry_px": 1.0812} for i, r in enumerate(rs)])
        rid = new.start_run("shadow")
        new.finish_run(rid, json.dumps({"closed_trades_this_pass": 2}))

    def test_without_model_versions_table_newest_registration_is_current(self):
        with tempfile.TemporaryDirectory() as t:
            p = Path(t) / "shadow.db"
            self.fill(p)
            out = R.shadow_view(p, now=DAY + 6000)
        self.assertEqual(out["current_version"], "p2-shadow-2")
        self.assertFalse(out["model_versions_table"])
        cur, old = out["versions"]
        self.assertEqual((cur["version"], cur["current"], cur["label"]), ("p2-shadow-2", True, R.CURRENT_MODEL_LABEL))
        self.assertEqual((old["version"], old["current"], old["label"], old["reliability"]),
                         ("p2-shadow-1", False, "устаревшая модель, ограниченная достоверность", "limited"))
        self.assertIn("заглядывание вперёд", old["limitations"])
        self.assertEqual(out["totals"]["closed_trades"], 2, "прежние поля — текущая версия, версии не смешиваются")
        self.assertEqual((old["totals"]["closed_trades"], old["totals"]["net_r"]), (3, 3.0))
        self.assertEqual((cur["max_drawdown_r"], cur["net_usd_at_25"]), (1.0, 12.5))
        self.assertEqual(cur["by_family"][0]["family"], "trend_ema")
        self.assertNotIn("top", old, "у прежней версии — только итоги (размер сводки)")
        self.assertEqual(len(cur["top"]), 1)
        self.assertFalse(out["stale"])
        self.assertNotIn("1.0812", json.dumps(out))

    def test_model_versions_table_sets_current_and_limitations(self):
        with tempfile.TemporaryDirectory() as t:
            p = Path(t) / "shadow.db"
            self.fill(p)
            con = sqlite3.connect(p)                # схема журнала Shadow v2: version, introduced_at, status, limitations
            con.execute("INSERT INTO model_versions VALUES ('p2-shadow-1', 1, 'current', 'текст ограничений из журнала')")
            con.execute("INSERT INTO model_versions VALUES ('p2-shadow-2', 2, 'superseded', '')")
            con.commit()
            con.close()
            out = R.shadow_view(p, now=DAY + 6000)
        self.assertTrue(out["model_versions_table"])
        self.assertEqual(out["current_version"], "p2-shadow-1", "статус таблицы важнее времени регистрации")
        self.assertEqual(out["versions"][0]["limitations"], "текст ограничений из журнала")
        self.assertEqual(out["versions"][1]["label"], "устаревшая модель, ограниченная достоверность")

    def test_real_v2_journal_marks_old_model_superseded(self):
        """Таблицу ведёт сам журнал Shadow v2 (ensure_versions): текущая — p2-shadow-2, прежняя — устаревшая."""
        with tempfile.TemporaryDirectory() as t:
            p = Path(t) / "shadow.db"
            self.fill(p)
            ShadowStore(p, clock=lambda: DAY + 5500).ensure_versions("p2-shadow-2")
            out = R.shadow_view(p, now=DAY + 6000)
        self.assertTrue(out["model_versions_table"])
        self.assertEqual(out["current_version"], "p2-shadow-2")
        cur, old = out["versions"]
        self.assertEqual((cur["version"], cur["label"]), ("p2-shadow-2", R.CURRENT_MODEL_LABEL))
        self.assertEqual((old["version"], old["label"]), ("p2-shadow-1", "устаревшая модель, ограниченная достоверность"))
        self.assertEqual(out["totals"]["closed_trades"], 2, "версии не смешиваются")

    def test_stale_and_risk_constant(self):
        with tempfile.TemporaryDirectory() as t:
            p = Path(t) / "shadow.db"
            self.fill(p)
            self.assertTrue(R.shadow_view(p, now=DAY + 6000 + 2 * 3600)["stale"])
        from brokers.mt5.shadow import analytics
        self.assertEqual(R.SHADOW_RISK_USD, analytics.RISK_USD)


class DemoDrawdown(unittest.TestCase):
    def test_drawdown_from_closed_sequence(self):
        seq = [{"closed_at": "2026-12-01", "result_usd": 50.0}, {"closed_at": "2026-12-02", "result_usd": -30.0},
               {"closed_at": "2026-12-03", "result_usd": -40.0}, {"closed_at": "2026-12-04", "result_usd": 100.0}]
        d = R._drawdown(seq, 10_000.0)
        self.assertEqual(d["max_drawdown_usd"], 70.0)
        self.assertEqual(d["max_drawdown_pct"], round(70 / 10_050 * 100, 4))
        self.assertEqual(R._drawdown([], 10_000.0), {"max_drawdown_usd": None, "max_drawdown_pct": None})


if __name__ == "__main__":
    unittest.main()
