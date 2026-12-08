"""Сборщик 24/7 (подготовлен, не установлен) и предрегистрация перспективных проверок в личном режиме."""
from __future__ import annotations

import asyncio
import importlib.util
import os
import shutil
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from tests.helpers import fresh_env  # noqa: F401

from market_data.models import Candle

OWNER = 9002
ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("private_collector", ROOT / "scripts" / "private_collector.py")
pc = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(pc)


def fake_fetch_factory(now_ms, fail=(), drop=()):
    calls = []

    async def fetch(sym, tf, start, end):
        calls.append((sym, tf))
        if (sym, tf) in fail:
            raise RuntimeError("source down")
        step = pc.TFS[tf]
        out = []
        t = start - start % step
        while t + step <= end + step:                    # включая незакрытую текущую свечу — журнал её отбросит
            if (sym, tf, t) not in drop:
                closed = t + step <= now_ms
                out.append(Candle("gemini", "spot", sym, tf, t, 100, 101, 99, 100.5, 1.0, 100.5, closed))
            t += step
        return [c for c in out if c.open_time >= start]
    fetch.calls = calls
    return fetch


class CollectorTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self._env = mock.patch.dict(os.environ, {"OWNER_TELEGRAM_IDS": str(OWNER),
                                                 "PRIVATE_FORWARD_DB_PATH": os.path.join(self.dir, "fw.db"),
                                                 "PRIVATE_COLLECTOR_MIN_FREE_MB": "1"})
        self._env.start()

    def tearDown(self):
        self._env.stop()
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_collects_closed_candles_without_duplicates_and_records_collection_start(self):
        now = int(time.time() * 1000)
        now -= now % 60_000
        f = fake_fetch_factory(now)
        r1 = asyncio.run(pc.collect_once(OWNER, fetch=f, now_ms=now))
        self.assertTrue(r1["ok"], r1)
        self.assertEqual(len(f.calls), 9)                                  # 3 символа × 3 таймфрейма
        s = r1["series"]["BTCUSD:1m"]
        self.assertEqual(s["added"], 20 * 60)                               # 20 ч закрытых минутных, без текущей
        self.assertEqual(s["missing_48h"], 0)
        r2 = asyncio.run(pc.collect_once(OWNER, fetch=f, now_ms=now))
        self.assertEqual(r2["series"]["BTCUSD:1m"]["added"], 0)
        self.assertEqual(r2["series"]["BTCUSD:1m"]["duplicates"], 20 * 60)
        con = sqlite3.connect(os.environ["PRIVATE_FORWARD_DB_PATH"])
        n = con.execute("SELECT COUNT(*) FROM fw_collection").fetchone()[0]
        self.assertEqual(n, 9)
        with self.assertRaises(sqlite3.DatabaseError):
            con.execute("UPDATE fw_collection SET started_at=0")             # начало сбора неизменяемо
        con.close()

    def test_gap_is_reported_and_one_series_failure_does_not_stop_others(self):
        now = int(time.time() * 1000)
        now -= now % 60_000
        asyncio.run(pc.collect_once(OWNER, fetch=fake_fetch_factory(now - 3_600_000), now_ms=now - 3_600_000))
        hole = now - 30 * 60_000
        hole -= hole % 60_000
        f = fake_fetch_factory(now, fail={("ETHUSD", "1h")}, drop={("BTCUSD", "1m", hole)})
        r = asyncio.run(pc.collect_once(OWNER, fetch=f, now_ms=now))
        self.assertEqual(r["status"], "partial")
        self.assertIn("error", r["series"]["ETHUSD:1h"])
        self.assertEqual(r["series"]["BTCUSD:1m"]["missing_48h"], 1)
        self.assertEqual(r["series"]["BTCUSD:1m"]["first_missing"], [hole])
        st = pc.write_status(r)
        self.assertEqual(st["consecutive_failures"], 1)

    def test_non_owner_refused_before_any_fetch(self):
        f = fake_fetch_factory(int(time.time() * 1000))
        r = None
        from market_data import source_policy as sp
        with self.assertRaises(sp.PolicyDenied):
            r = asyncio.run(pc.collect_once(123, fetch=f))
        self.assertIsNone(r)
        self.assertEqual(f.calls, [])

    def test_disk_limit_stops_writing(self):
        with mock.patch.dict(os.environ, {"PRIVATE_COLLECTOR_MIN_FREE_MB": str(10 ** 12)}):
            r = asyncio.run(pc.collect_once(OWNER, fetch=fake_fetch_factory(int(time.time() * 1000))))
        self.assertEqual(r["status"], "disk_limit")

    def test_single_instance_lock(self):
        a, b = pc.Lock(Path(self.dir) / "x.lock"), pc.Lock(Path(self.dir) / "x.lock")
        self.assertTrue(a.acquire())
        self.assertFalse(b.acquire())
        a.release()
        self.assertTrue(b.acquire())
        b.release()

    def test_daily_backup_with_integrity_and_rotation(self):
        db = Path(self.dir) / "fw.db"
        sqlite3.connect(db).execute("CREATE TABLE t(x)").connection.commit()
        dest = Path(self.dir) / "bk"
        for d in range(9):
            self.assertEqual(pc.backup(db, dest, keep=7, now=1_800_000_000 + d * 86400)["status"], "ok")
        self.assertEqual(pc.backup(db, dest, keep=7, now=1_800_000_000 + 8 * 86400)["status"], "exists")
        self.assertEqual(len(list(dest.glob("forward-*.db"))), 7)

    def test_watchdog_alerts_once_per_state_change(self):
        sent = []
        sender = lambda owner, text: sent.append(text) or True             # noqa: E731
        pc.write_status({"ts": 1000.0, "ok": True, "status": "ok"})
        self.assertEqual(pc.check(OWNER, stale_min=20, now=1000 + 60, sender=sender)["state"], "ok")
        self.assertEqual(pc.check(OWNER, stale_min=20, now=1000 + 3600, sender=sender)["state"], "stopped")
        pc.check(OWNER, stale_min=20, now=1000 + 7200, sender=sender)       # повтор — без нового оповещения
        self.assertEqual(len(sent), 1)
        self.assertIn("остановлен", sent[0])
        pc.write_status({"ts": 9000.0, "ok": True, "status": "ok"})
        pc.check(OWNER, stale_min=20, now=9000 + 10, sender=sender)
        self.assertEqual(len(sent), 2)
        self.assertIn("восстановлен", sent[1])

    def test_alerts_disabled_by_default(self):
        self.assertFalse(pc.send_alert(OWNER, "x"))


class ForwardRegistrationTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self._env = mock.patch.dict(os.environ, {"OWNER_TELEGRAM_IDS": str(OWNER)})
        self._env.start()

    def tearDown(self):
        self._env.stop()
        shutil.rmtree(self.dir, ignore_errors=True)

    def _proto(self, start_ms, now_ms):
        from backtest_engine import prospective as pv
        from backtest_engine.strategies import LabStrategy
        return pv.make_forward_protocol(start_ms=start_ms, min_days=90, min_trades=30, now_ms=now_ms,
                                        title="t", strategies=[LabStrategy("ema_trend")], source="gemini",
                                        market="spot", symbols=["BTCUSD"], tf="1h",
                                        success_criteria={"all": [{"metric": "metrics.n_trades", "op": ">=",
                                                                   "value": 30}]})

    def test_private_source_journal_only_in_owner_scope(self):
        from backtest_engine import prospective as pv
        from market_data import source_policy as sp
        j = pv.CandleJournal(type("S", (), {"path": Path(self.dir) / "fw.db"})())
        now = int(time.time() * 1000)
        t = now - now % 3_600_000 - 2 * 3_600_000
        row = [[t, 1, 2, 0.5, 1.5, 1, t, 1]]
        with self.assertRaises(pv.ForwardError):
            j.append(source="gemini", market="spot", symbol="BTCUSD", tf="1h", candles=row)
        with sp.owner_scope(OWNER):
            self.assertEqual(j.append(source="gemini", market="spot", symbol="BTCUSD", tf="1h", candles=row)["added"],
                             1)
        self.assertIsNotNone(j.collection_start("gemini", "spot", "BTCUSD", "1h"))

    def test_registration_never_retroactive_and_times_kept_separately(self):
        from backtest_engine import prospective as pv
        from backtest_engine.store import Store
        store = Store(Path(self.dir) / "bt.db")
        j = pv.CandleJournal(type("S", (), {"path": Path(self.dir) / "fw.db"})())
        now = int(time.time() * 1000)
        start = now - now % 3_600_000 + 2 * 3_600_000
        p = self._proto(start, now)
        reg = pv.register_forward(store, j, p, owner_user_id=OWNER, now_ms=now)
        self.assertEqual(reg["registered_at_ms"], now)
        self.assertEqual(reg["collection_started"], {"BTCUSD": None})       # сбор ещё не начат — отмечено отдельно
        with self.assertRaises(pv.ForwardError):                             # позже начала — регистрация запрещена
            pv.register_forward(store, j, p, owner_user_id=OWNER, now_ms=start + 1)
        with self.assertRaises(pv.ForwardError):
            self._proto(now - now % 3_600_000, now)                           # начало в прошлом
        st = j.status(p, now_ms=now)
        self.assertEqual(st["state"], "registered")
        self.assertIn("collection_started", st)


if __name__ == "__main__":
    unittest.main()
