"""Эксплуатация: резервные копии, хранение, ограничение журнала, healthcheck, CSP,
восстановление после перезапуска."""
from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from tests.helpers import fresh_env, fresh_price, sign_init_data

from aiohttp.test_utils import TestClient, TestServer

from agents.alerts_agent import alerts as al
from agents.broker_agent import broker
from agents.paper_agent import paper
from agents.safety_agent import engine as se
from core import audit, auth, backup, data_policy, health, maintenance
from core.db import CORE_DB
from miniapp import security, server

server.AUTO_REFRESH = False
W = {"X-CP-Request": "1"}
T0 = datetime(2026, 12, 1, 3, 0, 0, tzinfo=timezone.utc)


def _mkdb(path: Path, rows: int = 3) -> Path:
    con = sqlite3.connect(path)
    con.execute("create table t (id integer primary key, v text)")
    con.executemany("insert into t (v) values (?)", [(f"row{i}",) for i in range(rows)])
    con.commit()
    con.close()
    return path


class BackupTests(unittest.TestCase):
    def setUp(self):
        self.d = Path(tempfile.mkdtemp(prefix="cp-bk-"))
        self.db = _mkdb(self.d / "j.db")
        self.dest = self.d / "backups"

    def test_create_and_verify(self):
        info = backup.create_backup(self.db, self.dest, "daily", T0)
        self.assertTrue(Path(info["path"]).is_file())
        self.assertEqual(info["tables"], {"t": 3})
        self.assertTrue(backup.verify_backup(info["path"])["ok"])
        self.assertTrue(Path(info["path"] + ".sha256").is_file())
        self.assertEqual(list(self.dest.glob(".*.partial")), [])

    def test_two_backups_in_same_second_do_not_collide(self):
        a = backup.create_backup(self.db, self.dest, "predeploy", T0)
        b = backup.create_backup(self.db, self.dest, "predeploy", T0)
        self.assertNotEqual(a["path"], b["path"])
        self.assertTrue(backup.verify_backup(a["path"])["ok"])
        self.assertTrue(backup.verify_backup(b["path"])["ok"])
        self.assertEqual(len(backup.list_backups(self.dest, "predeploy")), 2)

    def test_copy_is_consistent_snapshot_of_live_db(self):
        con = sqlite3.connect(self.db)
        con.execute("insert into t (v) values ('late')")     # незакоммиченная запись
        info = backup.create_backup(self.db, self.dest, "daily", T0)
        con.rollback()
        con.close()
        self.assertEqual(info["tables"]["t"], 3)

    def test_corrupted_backup_detected_by_checksum_and_integrity(self):
        info = backup.create_backup(self.db, self.dest, "daily", T0)
        p = Path(info["path"])
        data = bytearray(p.read_bytes())
        data[len(data) // 2] ^= 0xFF
        p.write_bytes(bytes(data))
        r = backup.verify_backup(p)
        self.assertFalse(r["ok"])
        self.assertIn("контрольная сумма", r["error"])
        p.with_suffix(".db.sha256").unlink()                  # без суммы — ловит integrity/формат
        p.write_bytes(b"not a sqlite file" * 100)
        self.assertFalse(backup.verify_backup(p)["ok"])

    def test_corrupt_source_never_produces_a_good_looking_backup(self):
        bad = self.d / "bad.db"
        bad.write_bytes(b"garbage" * 200)
        with self.assertRaises(backup.BackupError):
            backup.create_backup(bad, self.dest, "daily", T0)
        self.assertEqual(backup.list_backups(self.dest), [])
        self.assertEqual(list(self.dest.glob(".*.partial")), [])

    # ------------------------------------------------------------ наборы всех остальных баз (Phase 07.2)
    def _live_wal_db(self, path: Path, rows: int) -> sqlite3.Connection:
        path.parent.mkdir(parents=True, exist_ok=True)
        con = sqlite3.connect(path, isolation_level=None)
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("PRAGMA wal_autocheckpoint=0")              # свежие записи остаются только в WAL
        con.execute("create table e (id integer primary key, v text)")
        con.executemany("insert into e (v) values (?)", [(f"x{i}",) for i in range(rows)])
        return con

    def test_set_covers_all_other_dbs_consistently_including_wal(self):
        live = self._live_wal_db(self.d / "corp" / "agent_events.db", 50)   # «работающий процесс»
        _mkdb(self.d / "market_data.db", 7)
        (self.d / "notes.db").write_bytes(b"not sqlite" * 10)            # не SQLite — пропускается
        self.dest.mkdir()
        _mkdb(self.dest / "predeploy-old.db", 1)                          # сами копии — исключены
        info = backup.create_set(self.d, self.dest, "predeploy", exclude=(self.db, self.dest), now=T0)
        live.close()
        src = {f["source"]: f for f in info["files"]}
        self.assertEqual(set(src), {"corp/agent_events.db", "market_data.db"})
        self.assertEqual(src["corp/agent_events.db"]["tables"], {"e": 50})  # данные из WAL попали в копию
        self.assertEqual(src["market_data.db"]["tables"], {"t": 7})
        d = Path(info["dir"])
        self.assertFalse(list(d.glob("*-wal")))
        con = sqlite3.connect(d / "corp__agent_events.db")
        self.assertEqual(con.execute("PRAGMA journal_mode").fetchone()[0], "delete")
        con.close()
        self.assertTrue(backup.verify_set(d)["ok"])

    def test_set_corruption_detected_and_restore_roundtrip(self):
        live = self._live_wal_db(self.d / "lab" / "lab.db", 5)
        info = backup.create_set(self.d, self.dest, "predeploy", exclude=(self.db, self.dest), now=T0)
        live.execute("insert into e (v) values ('after-backup')")
        live.close()
        restored = backup.restore_set(info["dir"], self.d)
        self.assertEqual(restored["restored"], ["lab/lab.db"])
        self.assertEqual(restored["quarantined"], [])                      # частичный набор ничего не переносит
        con = sqlite3.connect(self.d / "lab" / "lab.db")
        self.assertEqual(con.execute("select count(*) from e").fetchone()[0], 5)   # состояние набора
        self.assertEqual(con.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        con.close()
        f = Path(info["dir"]) / "lab__lab.db"
        data = bytearray(f.read_bytes())
        data[len(data) // 2] ^= 0xFF
        f.write_bytes(bytes(data))
        v = backup.verify_set(info["dir"])
        self.assertFalse(v["ok"])
        self.assertIn("контрольная сумма", v["problems"][0])
        with self.assertRaises(backup.BackupError):
            backup.restore_set(info["dir"], self.d)                       # битый набор не восстанавливается

    def test_set_retention_and_daily_set_status(self):
        _mkdb(self.d / "mi.db", 2)
        for i in range(5):
            backup.create_set(self.d, self.dest, "predeploy", exclude=(self.db, self.dest),
                              now=T0 + timedelta(hours=i))
        r = backup.apply_set_retention(self.dest, keep=3)
        self.assertEqual(len(backup.list_sets(self.dest, "predeploy")), 3)
        self.assertEqual(len(r["deleted"]), 2)
        out = backup.run_daily_set(self.d, self.dest, exclude=(self.db, self.dest), now=T0)
        self.assertTrue(out["ran"])
        self.assertFalse(backup.run_daily_set(self.d, self.dest, exclude=(self.db, self.dest),
                                              now=T0 + timedelta(hours=1))["ran"])    # ещё не пора
        st = backup.read_status(self.dest)
        self.assertIsNone(st["sets"]["last_error"])
        self.assertTrue(st["sets_last_verify_ok"])

    # ------------------------------------------------------------ Phase 07.3: один момент, сбой, новые базы
    def _pair_dbs(self):
        root = self.d / "data"
        a = self._live_wal_db(root / "a_parent.db", 0)
        b = self._live_wal_db(root / "lab" / "b_child.db", 0)
        n = [0]

        def write_pair():           # приложение: сначала строка в A, затем ссылка на неё в B
            n[0] += 1
            a.execute("insert into e (id, v) values (?, 'p')", (n[0],))
            b.execute("insert into e (v) values (?)", (str(n[0]),))
        return root, a, b, write_pair

    def test_set_is_one_point_in_time_across_dbs(self):
        root, a, b, write_pair = self._pair_dbs()
        for _ in range(10):
            write_pair()
        orig = backup._schema_sig

        def busy_sig(con):          # пока копируются базы, приложение продолжает писать в обе
            for _ in range(5):
                write_pair()
            return orig(con)
        backup._schema_sig = busy_sig
        try:
            info = backup.create_set(root, root / "backups", "predeploy", exclude=(root / "backups",), now=T0)
        finally:
            backup._schema_sig = orig
        a.close()
        b.close()
        src = {f["source"]: f for f in info["files"]}
        self.assertEqual(src["a_parent.db"]["tables"], {"e": 10})            # ровно момент снимка
        self.assertEqual(src["lab/b_child.db"]["tables"], {"e": 10})
        man = json.loads((Path(info["dir"]) / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(man["consistency"], "single-point")
        self.assertTrue(man["complete"])
        self.assertEqual(man["exclude"], ["backups"])
        self.assertIn("schema_sha256", man["files"][0])
        con = sqlite3.connect(Path(info["dir"]) / "a_parent.db")
        ids = {r[0] for r in con.execute("select id from e")}
        con.close()
        con = sqlite3.connect(Path(info["dir"]) / "lab__b_child.db")
        refs = [int(r[0]) for r in con.execute("select v from e")]
        con.close()
        self.assertEqual([x for x in refs if x not in ids], [])                # нет ссылок в пустоту

    def test_freeze_waits_for_writer_and_fails_cleanly(self):
        root = self.d / "data"
        root.mkdir()
        _mkdb(root / "x.db", 2)
        hold = sqlite3.connect(root / "x.db", isolation_level=None)
        hold.execute("BEGIN IMMEDIATE")                                       # «зависшая» запись приложения
        old = backup.FREEZE_TIMEOUT_SEC
        backup.FREEZE_TIMEOUT_SEC = 0.3
        try:
            with self.assertRaises(backup.BackupError):
                backup.create_set(root, root / "backups", "predeploy", exclude=(root / "backups",), now=T0)
        finally:
            backup.FREEZE_TIMEOUT_SEC = old
            hold.execute("ROLLBACK")
            hold.close()
        self.assertEqual(backup.list_sets(root / "backups"), [])
        self.assertEqual(list((root / "backups" / "sets").glob(".*.partial")), [])

    def test_interrupted_restore_is_detected_and_resumed(self):
        root, a, b, write_pair = self._pair_dbs()
        for _ in range(4):
            write_pair()
        info = backup.create_set(root, root / "backups", "predeploy", exclude=(root / "backups",), now=T0)
        for _ in range(3):
            write_pair()
        a.close()
        b.close()
        real, calls = os.replace, [0]

        def crash(s, t):            # «сбой питания» на второй базе
            calls[0] += 1
            if calls[0] == 2:
                raise OSError("имитация сбоя")
            return real(s, t)
        backup.os.replace = crash
        try:
            with self.assertRaises(OSError):
                backup.restore_set(info["dir"], root)
        finally:
            backup.os.replace = real
        st = backup.restore_status(root)
        self.assertIsNotNone(st)                                               # сбой виден
        self.assertEqual(st["set"], Path(info["dir"]).name)
        r = backup.restore_set(info["dir"], root)                              # повтор доводит до конца
        self.assertEqual(r["resumed_from"], Path(info["dir"]).name)
        self.assertIsNone(backup.restore_status(root))
        for rel in ("a_parent.db", "lab/b_child.db"):
            con = sqlite3.connect(root / rel)
            self.assertEqual(con.execute("select count(*) from e").fetchone()[0], 4)
            self.assertEqual(con.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            con.close()
        self.assertEqual(list(root.rglob("*.restoring")), [])

    def test_restore_preparation_failure_changes_nothing(self):
        root, a, b, write_pair = self._pair_dbs()
        write_pair()
        info = backup.create_set(root, root / "backups", "predeploy", exclude=(root / "backups",), now=T0)
        write_pair()
        a.close()
        b.close()
        import shutil as _sh
        real, calls = _sh.copyfile, [0]

        def fail_second(s, t):
            calls[0] += 1
            if calls[0] == 2:
                raise OSError("диск заполнен")
            return real(s, t)
        _sh.copyfile = fail_second
        try:
            with self.assertRaises(backup.BackupError):
                backup.restore_set(info["dir"], root)
        finally:
            _sh.copyfile = real
        self.assertIsNone(backup.restore_status(root))
        self.assertEqual(list(root.rglob("*.restoring")), [])
        con = sqlite3.connect(root / "a_parent.db")
        self.assertEqual(con.execute("select count(*) from e").fetchone()[0], 2)   # текущие данные на месте
        con.close()

    def test_restore_of_older_full_set_handles_new_db_and_new_schema(self):
        root, a, b, write_pair = self._pair_dbs()
        write_pair()
        a.close()
        b.close()
        info = backup.create_set(root, root / "backups", "predeploy", exclude=(root / "backups",), now=T0)
        # «деплой новой фазы»: новая база и новая колонка в существующей
        _mkdb(root / "strategy_lab.db", 14)
        con = sqlite3.connect(root / "a_parent.db")
        con.execute("alter table e add column phase04 text default 'x'")
        con.commit()
        con.close()
        r = backup.restore_set(info["dir"], root, now=T0 + timedelta(hours=1))
        self.assertEqual(r["quarantined"], ["strategy_lab.db"])
        self.assertFalse((root / "strategy_lab.db").exists())
        q = Path(r["quarantine_dir"]) / "strategy_lab.db"
        self.assertTrue(q.is_file())                                           # не удалена, а перенесена
        con = sqlite3.connect(q)
        self.assertEqual(con.execute("select count(*) from t").fetchone()[0], 14)
        con.close()
        con = sqlite3.connect(root / "a_parent.db")
        cols = [row[1] for row in con.execute("pragma table_info(e)")]
        con.close()
        self.assertNotIn("phase04", cols)                                       # схема — как в наборе
        self.assertTrue(backup.verify_set(info["dir"])["ok"])

    def test_partial_set_never_moves_other_dbs(self):
        root, a, b, write_pair = self._pair_dbs()
        a.close()
        b.close()
        info = backup.create_set(root, root / "backups", "predeploy",
                                 exclude=(root / "a_parent.db", root / "backups"), now=T0)
        self.assertFalse(info["complete"])
        _mkdb(root / "new.db", 1)
        r = backup.restore_set(info["dir"], root)
        self.assertEqual(r["quarantined"], [])
        self.assertTrue((root / "new.db").exists())
        self.assertTrue((root / "a_parent.db").exists())

    def test_set_with_no_other_dbs_is_empty_but_valid(self):
        info = backup.create_set(self.d, self.dest, "predeploy", exclude=(self.db, self.dest), now=T0)
        self.assertEqual(info["files"], [])
        self.assertTrue(backup.verify_set(info["dir"])["ok"])
        self.assertEqual(backup.run_daily_set(self.d, self.dest, exclude=(self.db, self.dest))["note"],
                         "других баз нет")

    def test_missing_source_and_bad_kind(self):
        with self.assertRaises(backup.BackupError):
            backup.create_backup(self.d / "nope.db", self.dest, "daily", T0)
        with self.assertRaises(backup.BackupError):
            backup.create_backup(self.db, self.dest, "weird", T0)

    def test_check_db(self):
        self.assertTrue(backup.check_db(self.db)["ok"])
        self.assertTrue(backup.check_db(self.d / "absent.db")["ok"])   # чистая установка
        (self.d / "x.db").write_bytes(b"zzz" * 300)
        self.assertFalse(backup.check_db(self.d / "x.db")["ok"])

    def test_is_due(self):
        self.assertTrue(backup.is_due(self.dest, 24, T0))
        backup.create_backup(self.db, self.dest, "daily", T0)
        self.assertFalse(backup.is_due(self.dest, 24, T0 + timedelta(hours=23)))
        self.assertTrue(backup.is_due(self.dest, 24, T0 + timedelta(hours=24, seconds=1)))

    def test_run_daily_writes_status_and_is_idempotent(self):
        r = backup.run_daily(self.db, self.dest, now=T0)
        self.assertTrue(r["ran"])
        r2 = backup.run_daily(self.db, self.dest, now=T0 + timedelta(hours=1))
        self.assertFalse(r2["ran"])
        st = backup.read_status(self.dest)
        self.assertTrue(st["last_verify_ok"])
        self.assertIsNone(st["last_error"])
        self.assertEqual(len(backup.list_backups(self.dest)), 1)

    def test_run_daily_failure_recorded_not_raised(self):
        (self.d / "bad.db").write_bytes(b"garbage" * 200)
        r = backup.run_daily(self.d / "bad.db", self.dest, now=T0)
        self.assertFalse(r["ran"])
        st = backup.read_status(self.dest)
        self.assertTrue(st["last_error"])
        self.assertEqual(st["consecutive_failures"], 1)

    def test_corruption_of_latest_detected_on_next_run(self):
        backup.run_daily(self.db, self.dest, now=T0)
        latest = backup.list_backups(self.dest)[0]["path"]
        Path(latest).write_bytes(b"rotten" * 100)
        backup.run_daily(self.db, self.dest, now=T0 + timedelta(hours=1))
        st = backup.read_status(self.dest)
        self.assertFalse(st["last_verify_ok"])
        self.assertIn("проверка свежей копии", st["last_error"])


class RetentionTests(unittest.TestCase):
    def setUp(self):
        self.d = Path(tempfile.mkdtemp(prefix="cp-ret-"))
        self.db = _mkdb(self.d / "j.db")
        self.dest = self.d / "backups"

    def _make(self, days_ago: int, kind: str = "daily"):
        return backup.create_backup(self.db, self.dest, kind, T0 - timedelta(days=days_ago))

    def test_keeps_7_daily_plus_weekly(self):
        for i in range(60):
            self._make(i)
        res = backup.apply_retention(self.dest, keep_daily=7, keep_weekly=4, max_total_mb=500)
        left = backup.list_backups(self.dest, "daily")
        self.assertLessEqual(len(left), 7 + 4)
        self.assertGreaterEqual(len(left), 8)
        newest = left[0]["at"]
        self.assertEqual(newest, T0)                              # свежая — на месте
        self.assertEqual(sum(1 for i in left if (newest - i["at"]).days < 7), 7)
        self.assertEqual(res["kept"], len(left))
        # sidecar удалён вместе с файлом
        self.assertEqual(len(list(self.dest.glob("*.sha256"))), len(left))

    def test_predeploy_limit_separate(self):
        for i in range(9):
            self._make(i, "predeploy")
        self._make(0, "daily")
        backup.apply_retention(self.dest, keep_predeploy=5)
        self.assertEqual(len(backup.list_backups(self.dest, "predeploy")), 5)
        self.assertEqual(len(backup.list_backups(self.dest, "daily")), 1)

    def test_size_cap_deletes_oldest_but_keeps_latest_of_each_kind(self):
        for i in range(5):
            self._make(i)
        self._make(0, "predeploy")
        one = backup.list_backups(self.dest, "daily")[0]["size"]
        cap_mb = (one * 2.5) / 1048576
        res = backup.apply_retention(self.dest, keep_daily=7, max_total_mb=cap_mb)
        daily = backup.list_backups(self.dest, "daily")
        self.assertLessEqual(len(daily), 3)
        self.assertEqual(daily[0]["at"], T0)                      # свежая не удалена
        self.assertEqual(len(backup.list_backups(self.dest, "predeploy")), 1)
        self.assertGreater(len(res["deleted"]), 0)

    def test_cap_too_small_warns_but_never_deletes_latest(self):
        self._make(0)
        res = backup.apply_retention(self.dest, max_total_mb=0.000001)
        self.assertEqual(len(backup.list_backups(self.dest, "daily")), 1)
        self.assertTrue(res["warning"])

    def test_ignores_foreign_files_and_cleans_stale_partials(self):
        self._make(0)
        (self.dest / "notes.txt").write_text("keep me", encoding="utf-8")
        stale = self.dest / ".daily-20200101T000000Z.db.partial"
        stale.write_bytes(b"x")
        old = time.time() - 7200
        os.utime(stale, (old, old))
        backup.apply_retention(self.dest)
        self.assertTrue((self.dest / "notes.txt").exists())
        self.assertFalse(stale.exists())


class PruneAndMaintenanceTests(unittest.TestCase):
    def setUp(self):
        self.db = fresh_env()

    def _fill_audit(self, n, days_ago=0):
        ts = (datetime.now(timezone.utc) - timedelta(days=days_ago)).isoformat()
        with CORE_DB.connect() as con:
            con.executescript(audit._SCHEMA)
            con.executemany(
                "INSERT INTO audit_log (ts, actor_id, role, channel, action, result) "
                "VALUES (?,?,?,?,?,?)", [(ts, 1, "user", "web", "x", "ok")] * n)

    def test_audit_prune_by_age_and_cap(self):
        self._fill_audit(10, days_ago=400)
        self._fill_audit(50, days_ago=1)
        r = audit.prune(retention_days=180, max_rows=30)
        self.assertEqual(r["deleted_old"], 10)
        self.assertEqual(r["deleted_over_cap"], 20)
        self.assertEqual(r["rows"], 30)

    def test_prune_keeps_newest(self):
        self._fill_audit(5)
        audit.audit("marker.last", actor_id=1)
        audit.prune(retention_days=180, max_rows=3)
        self.assertEqual(audit.recent(1)[0]["action"], "marker.last")

    def test_maintenance_run_once_makes_verified_backup_and_prunes(self):
        paper.get_balance(9)                                      # в базе есть данные
        self._fill_audit(40)
        os.environ["AUDIT_MAX_ROWS"] = "10"
        try:
            res = maintenance.run_once()
        finally:
            os.environ.pop("AUDIT_MAX_ROWS")
        self.assertTrue(res["backup"]["ran"], res)
        st = maintenance.status()
        self.assertEqual(st["count"], 1)
        self.assertTrue(st["last_verify_ok"])
        self.assertLessEqual(len(audit.recent(100, "x")), 10)
        # повторный проход в тот же день копию не дублирует
        self.assertFalse(maintenance.run_once()["backup"]["ran"])

    def test_maintenance_can_be_disabled_and_never_raises(self):
        os.environ["BACKUP_ENABLED"] = "0"
        try:
            self.assertTrue(maintenance.run_once()["backup"]["disabled"])
        finally:
            os.environ.pop("BACKUP_ENABLED")
        CORE_DB.set_path(Path(tempfile.mkdtemp()) / "sub" / "x.db")   # база ещё не создана
        maintenance.run_once()                                    # не бросает

    def test_backup_contains_all_tables_after_activity(self):
        paper.open_position(5, "BTCUSDT", "long", 0.01, 80000, 79000, 82000)
        al.add_alert(5, "BTCUSDT", "price_above", 90000)
        audit.audit("test.event", actor_id=5)
        info = backup.create_backup(CORE_DB.path, maintenance.backup_dir(), "daily")
        for t in ("paper_positions", "alerts", "audit_log"):
            self.assertIn(t, info["tables"])


class HealthTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        fresh_env(OWNER_TELEGRAM_IDS="7100")
        self.client = TestClient(TestServer(server.create_app()))
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()

    async def test_healthz_ok_without_bot_heartbeat(self):
        r = await self.client.get("/healthz")
        d = await r.json()
        self.assertEqual(r.status, 200)
        self.assertTrue(d["ok"] and d["db"])
        self.assertIn("version", d)
        self.assertNotIn("token", json.dumps(d).lower())

    async def test_healthz_503_while_set_restore_is_incomplete(self):
        marker = CORE_DB.path.parent / ".restore-in-progress.json"
        marker.write_text('{"set": "predeploy-x"}', encoding="utf-8")
        try:
            r = await self.client.get("/healthz")
            self.assertEqual(r.status, 503)
            self.assertEqual((await r.json()).get("restore"), "incomplete")
        finally:
            marker.unlink()
        self.assertEqual((await self.client.get("/healthz")).status, 200)

    async def test_healthz_fresh_polling_ok_stale_polling_503(self):
        health.beat("polling")
        self.assertEqual((await self.client.get("/healthz")).status, 200)
        with CORE_DB.connect() as con:
            con.execute("UPDATE heartbeats SET ts = ? WHERE name = 'polling'",
                        (time.time() - health.POLLING_STALE_SEC - 10,))
        r = await self.client.get("/healthz")
        self.assertEqual(r.status, 503)
        self.assertEqual((await r.json())["polling"], "stale")

    async def test_healthz_503_when_db_unreadable(self):
        CORE_DB.set_path(Path(tempfile.mkdtemp()) / "no" / "such" / "dir" / "x.db")
        orig = CORE_DB.connect

        def broken():
            raise sqlite3.OperationalError("unable to open database file")
        CORE_DB.connect = broken
        try:
            r = await self.client.get("/healthz")
        finally:
            CORE_DB.connect = orig
        self.assertEqual(r.status, 503)
        self.assertFalse((await r.json())["ok"])

    async def test_admin_health_requires_admin_role(self):
        r = await self.client.post("/api/auth/webapp", json={"init_data": sign_init_data(1)}, headers=W)
        user_tok = (await r.json())["token"]
        r = await self.client.post("/api/auth/webapp", json={"init_data": sign_init_data(7100)}, headers=W)
        owner_tok = (await r.json())["token"]
        self.client.session.cookie_jar.clear()
        self.assertEqual((await self.client.get("/api/admin/health")).status, 401)
        self.assertEqual((await self.client.get(
            "/api/admin/health", headers={"Authorization": f"Bearer {user_tok}"})).status, 403)
        r = await self.client.get("/api/admin/health", headers={"Authorization": f"Bearer {owner_tok}"})
        self.assertEqual(r.status, 200)
        d = (await r.json())["health"]
        for k in ("heartbeats_age_sec", "backups", "alerts_delivery", "limits_configured"):
            self.assertIn(k, d)


class CspTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        # Источники страницы при разрешённом показе; запрет показа проверяется в tests/test_data_policy.py.
        self._policy = data_policy.override(data_policy.permissive_for_tests())
        self._policy.__enter__()
        fresh_env()
        os.environ.pop("CSP_MODE", None)
        self._bot = server.BOT_USERNAME
        self.client = TestClient(TestServer(server.create_app()))
        await self.client.start_server()

    async def asyncTearDown(self):
        server.BOT_USERNAME = self._bot
        os.environ.pop("CSP_MODE", None)
        await self.client.close()
        self._policy.__exit__(None, None, None)

    async def test_page_has_enforced_csp_with_real_sources_only(self):
        server.BOT_USERNAME = ""
        r = await self.client.get("/")
        csp = r.headers["Content-Security-Policy"]
        self.assertIn("default-src 'self'", csp)
        self.assertIn("https://telegram.org", csp)                 # скрипт Telegram WebApp
        self.assertIn("wss://data-stream.binance.vision", csp)     # потоки котировок
        self.assertIn("wss://stream.binance.com:9443", csp)
        self.assertIn("frame-ancestors", csp)
        self.assertIn("object-src 'none'", csp)
        self.assertIn("base-uri 'none'", csp)
        self.assertNotIn("unsafe-eval", csp)                       # без виджета eval не нужен
        self.assertIn("frame-src 'none'", csp)
        self.assertNotIn("oauth.telegram.org", csp)

    async def test_widget_enabled_allows_telegram_login(self):
        server.BOT_USERNAME = "mybot"
        csp = (await self.client.get("/")).headers["Content-Security-Policy"]
        self.assertIn("https://oauth.telegram.org", csp)
        self.assertIn("'unsafe-eval'", csp)                        # data-onauth виджета

    async def test_every_external_origin_in_page_is_allowed_by_csp(self):
        """Не даём странице обзавестись новым внешним источником без правки политики."""
        import re
        html = (Path(server.__file__).parent / "index.html").read_text(encoding="utf-8")
        origins = set(re.findall(r"(?:https?|wss?)://[a-zA-Z0-9.:-]+", html))
        policy = security.build_csp(widget=True)
        for o in origins:
            if o.startswith(("http://www.w3.org", "https://www.w3.org")):
                continue                                         # пространство имён SVG
            host = o.split("://", 1)[1]
            self.assertIn(host, policy, f"{o} используется на странице, но не разрешён CSP")

    async def test_api_responses_have_no_csp_but_nosniff(self):
        r = await self.client.get("/api/me")
        self.assertNotIn("Content-Security-Policy", r.headers)
        self.assertEqual(r.headers["X-Content-Type-Options"], "nosniff")

    async def test_modes(self):
        os.environ["CSP_MODE"] = "report-only"
        r = await self.client.get("/")
        self.assertNotIn("Content-Security-Policy", r.headers)
        self.assertIn("Content-Security-Policy-Report-Only", r.headers)
        os.environ["CSP_MODE"] = "off"
        r = await self.client.get("/")
        self.assertNotIn("Content-Security-Policy", r.headers)
        self.assertNotIn("Content-Security-Policy-Report-Only", r.headers)

    async def test_hsts_only_over_https(self):
        r = await self.client.get("/api/me")
        self.assertNotIn("Strict-Transport-Security", r.headers)
        r = await self.client.get("/api/me", headers={"X-Forwarded-Proto": "https"})
        self.assertIn("Strict-Transport-Security", r.headers)

    async def test_csp_report_endpoint_is_harmless(self):
        body = {"csp-report": {"blocked-uri": "https://evil.example/x.js",
                               "violated-directive": "script-src", "document-uri": "https://x/?a=b"}}
        r = await self.client.post("/api/csp-report", json=body)   # без CSRF-заголовка — браузер его не шлёт
        self.assertEqual(r.status, 204)
        r = await self.client.post("/api/csp-report", data="not json at all")
        self.assertEqual(r.status, 204)
        r = await self.client.post("/api/csp-report", json={"pad": "x" * 70000})
        self.assertEqual(r.status, 413)                            # размер ограничен
        # другие POST без заголовка по-прежнему отклоняются
        self.assertEqual((await self.client.post("/api/auth/logout")).status, 403)


class RestartRecoveryTests(unittest.IsolatedAsyncioTestCase):
    """«Перезапуск»: память процесса и приложение пересоздаются, состояние — только из БД."""

    async def test_everything_survives_restart(self):
        db = fresh_env(OWNER_TELEGRAM_IDS="7100")
        se._default_fetcher, orig = fresh_price(80000.0), se._default_fetcher
        try:
            client = TestClient(TestServer(server.create_app()))
            await client.start_server()
            r = await client.post("/api/auth/webapp", json={"init_data": sign_init_data(42)}, headers=W)
            tok = (await r.json())["token"]
            h = {"Authorization": f"Bearer {tok}", **W}
            r = await client.post("/api/me/paper/open", headers=h, json={
                "symbol": "BTCUSDT", "side": "long", "qty": 0.01, "stop": 79000, "take": 82000,
                "idempotency_key": "k-restart"})
            self.assertEqual(r.status, 200)
            al.add_alert(42, "BTCUSDT", "price_above", 80000)

            async def hit(symbol, need):
                return {"price": 90000.0}
            await al.run_check(hit)                                  # алерт выдан, но НЕ доставлен
            broker.engage_killswitch(actor_id=7100)
            with se._con() as con:                                   # операция, оборванная падением
                con.execute("INSERT INTO safety_ops (user_id, op_key, created_at, status) "
                            "VALUES (42, 'idem:crashed', 0, 'pending')")
            await client.close()

            # --- перезапуск: сброс памяти, новое приложение, тот же файл базы ---
            se._user_locks.clear()
            broker._pending.clear()
            security.LIMITER.reset()
            for mod in (al, paper, broker):
                mod.set_db_path(db)
            info = se.recover_on_startup()
            client = TestClient(TestServer(server.create_app()))
            await client.start_server()
            try:
                self.assertEqual(info["open_paper_positions"], 1)
                self.assertEqual(info["pending_failed"], 1)
                self.assertTrue(info["killswitch"])
                self.assertTrue(audit.recent(5, "system.recover"))

                # сессия пережила рестарт
                r = await client.get("/api/me/paper", headers={"Authorization": f"Bearer {tok}"})
                self.assertEqual(r.status, 200)
                self.assertEqual(len((await r.json())["portfolio"]["positions"]), 1)
                # killswitch на месте: новая позиция запрещена
                r = await client.post("/api/me/paper/open", headers=h, json={
                    "symbol": "ETHUSDT", "side": "long", "qty": 0.1, "stop": 100, "take": 400})
                self.assertEqual((await r.json())["code"], se.KILLSWITCH)
                # идемпотентный ключ до рестарта не даёт второй позиции
                broker._set_state("killswitch", "off")
                r = await client.post("/api/me/paper/open", headers=h, json={
                    "symbol": "BTCUSDT", "side": "long", "qty": 0.01, "stop": 79000, "take": 82000,
                    "idempotency_key": "k-restart"})
                self.assertTrue((await r.json()).get("replayed"))
                self.assertEqual(len(paper.open_positions(42)), 1)
                # недоставленный алерт не потерян
                with al._connect() as con:
                    con.execute("UPDATE alerts SET next_attempt_at = ?",
                                ((datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat(),))
                ev = await al.run_check(hit)
                self.assertEqual(len(ev), 1)
            finally:
                await client.close()
        finally:
            se._default_fetcher = orig


class VerifyScriptTests(unittest.TestCase):
    def test_verify_deploy_is_valid_python_and_has_no_secret_output(self):
        src = (Path(__file__).resolve().parent.parent / "scripts" / "verify_deploy.py").read_text(
            encoding="utf-8")
        compile(src, "verify_deploy.py", "exec")
        self.assertNotIn("print(token", src)
        self.assertNotIn("print(os.environ", src)

    def test_sign_init_data_matches_server_verification(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "verify_deploy", Path(__file__).resolve().parent.parent / "scripts" / "verify_deploy.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        fresh_env()
        from tests.helpers import TEST_BOT_TOKEN
        v = auth.verify_webapp_init_data(mod.sign_init_data(TEST_BOT_TOKEN, mod.VERIFY_UID),
                                         TEST_BOT_TOKEN)
        self.assertEqual(v["user_id"], mod.VERIFY_UID)
        with self.assertRaises(auth.AuthError):
            auth.verify_webapp_init_data(mod.sign_init_data("1:OTHER", mod.VERIFY_UID), TEST_BOT_TOKEN)


if __name__ == "__main__":
    unittest.main()
