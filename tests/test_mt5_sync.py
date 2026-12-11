"""Выгрузка сводки MT5 на сервер: отдельный ключ с принудительной командой, проверка на приёме, задание Windows.

Без терминала MT5 и без сети: ssh подменяется, приёмник запускается локальным bash (если он есть).
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace as NS

from brokers.mt5 import autostart
from brokers.mt5 import desk as D
from brokers.mt5 import sync as SY

ROOT = Path(__file__).resolve().parent.parent
RECEIVER = ROOT / "scripts" / "mt5_sync_receive.sh"


class Cfg(unittest.TestCase):
    def test_receiver_mode_needs_no_remote_path_and_tolerates_bom(self):
        with tempfile.TemporaryDirectory() as t:
            p = Path(t) / "sync.env"
            p.write_text("SYNC_MODE=receiver\nSYNC_SSH_HOST=deploy@h\nSYNC_SSH_KEY=k\nSYNC_KNOWN_HOSTS=kh\n",
                         encoding="utf-8-sig")
            self.assertEqual(SY.load_cfg(p)["SYNC_MODE"], "receiver")
            p.write_text("SYNC_SSH_HOST=deploy@h\nSYNC_SSH_KEY=k\nSYNC_KNOWN_HOSTS=kh\n", encoding="utf-8")
            self.assertIsNone(SY.load_cfg(p), "режим scp без SYNC_REMOTE_PATH — не настроено")


class Push(unittest.TestCase):
    CFG = {"SYNC_MODE": "receiver", "SYNC_SSH_HOST": "deploy@h", "SYNC_SSH_KEY": "k", "SYNC_KNOWN_HOSTS": "kh"}

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.f = Path(self.tmp.name) / "research_summary.json"
        self.f.write_text('{"contract": "cp-mt5-research/1"}', encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def test_receiver_push_sends_file_on_stdin_with_only_put_summary(self):
        calls = []

        def run(cmd, **kw):
            calls.append((cmd, kw))
            return NS(returncode=0, stdout=b"ok\n", stderr=b"")
        self.assertEqual(SY.push(self.f, self.CFG, run=run)["status"], "ok")
        (cmd, kw), = calls
        self.assertEqual(cmd[-1], "put-summary")
        self.assertIn("BatchMode=yes", cmd)
        self.assertIn("IdentitiesOnly=yes", cmd)
        self.assertEqual(kw["input"], self.f.read_bytes())
        self.assertFalse(any("scp" in str(c) for c in cmd))

    def test_receiver_refusal_is_reported(self):
        res = SY.push(self.f, self.CFG, run=lambda cmd, **kw: NS(returncode=4, stdout=b"invalid: price", stderr=b""))
        self.assertEqual((res["status"], res["stage"]), ("error", "receiver"))
        self.assertIn("invalid", res["detail"])


@unittest.skipUnless(shutil.which("bash") and RECEIVER.exists(), "нужен bash")
class Receiver(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        (self.home / "cp-tools").mkdir()
        probe = subprocess.run(["bash", "-c", "command -v python3 && python3 -c 'print(1)'"], capture_output=True,
                               text=True)
        if probe.returncode != 0 or not probe.stdout.strip().endswith("1"):
            self.skipTest("в bash нет python3")

    def tearDown(self):
        self.tmp.cleanup()

    def run_rx(self, payload: bytes, cmd="put-summary"):
        env = {**os.environ, "HOME": self.home.as_posix(), "SSH_ORIGINAL_COMMAND": cmd}
        return subprocess.run(["bash", RECEIVER.as_posix()], input=payload, capture_output=True, env=env, timeout=60)

    def target(self):
        return self.home / "cp-private" / "mt5-inbox" / "research_summary.json"

    def test_accepts_valid_summary_atomically(self):
        r = self.run_rx(json.dumps({"contract": "cp-mt5-research/1", "studies": 3}).encode())
        self.assertEqual((r.returncode, r.stdout.decode().strip()), (0, "ok"), r.stderr.decode())
        self.assertEqual(json.loads(self.target().read_text(encoding="utf-8"))["studies"], 3)
        self.assertEqual([p.name for p in self.target().parent.iterdir()], ["research_summary.json"])

    def test_refuses_prices_login_wrong_contract_and_other_commands(self):
        for bad in ({"contract": "cp-mt5-research/1", "desk": {"decisions": [{"price": 1.1}]}},
                    {"contract": "cp-mt5-research/1", "account": {"login": 5551986}},
                    {"contract": "other"}):
            r = self.run_rx(json.dumps(bad).encode())
            self.assertEqual(r.returncode, 4, bad)
        self.assertEqual(self.run_rx(b"{}", cmd="bash -i").returncode, 2)
        self.assertEqual(self.run_rx(b"x" * 2_000_100).returncode, 3)
        self.assertFalse(self.target().exists())


class OfflineExport(unittest.TestCase):
    def test_export_without_terminal_marks_connection_from_fresh_desk_status(self):
        with tempfile.TemporaryDirectory() as t:
            priv = Path(t) / "mt5"
            priv.mkdir()
            data = Path(t) / "brokers"
            data.mkdir()
            paths = {"status": data / "mt5_desk.json", "desk": priv / "trading_desk.db"}
            paths["status"].write_text(json.dumps({"account": {"mode": "demo", "server": "MetaQuotes-Demo",
                                                               "login": 5551986}}), encoding="utf-8")
            out = SY.export_offline(priv, paths)
            s = json.loads(out.read_text(encoding="utf-8"))
            self.assertEqual(s["connection"]["status"], "connected")
            self.assertNotIn("5551986", out.read_text(encoding="utf-8"))
            old = time.time() - 3600
            os.utime(paths["status"], (old, old))
            s = json.loads(SY.export_offline(priv, paths).read_text(encoding="utf-8"))
            self.assertEqual(s["connection"]["status"], "unknown")
            self.assertIsInstance(D.DeskStore, type)


class Task(unittest.TestCase):
    def test_sync_task_runs_export_only_every_15_min_single_instance(self):
        ps = autostart.sync_script(r"C:\venv\Scripts\python.exe", r"C:\repo", 15)
        self.assertIn("-m brokers.mt5.sync export --push", ps)
        self.assertIn("-Minutes 15", ps)
        self.assertIn("MultipleInstances IgnoreNew", ps)
        self.assertNotIn("mt5_demo_cycle", ps)
        self.assertIn(autostart.SYNC_TASK, ps)


if __name__ == "__main__":
    unittest.main()
