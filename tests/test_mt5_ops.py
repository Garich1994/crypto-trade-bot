"""Автозапуск торгового отдела (Планировщик Windows) и синхронизация результатов с платформой — без сети и без ОС."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS

from brokers.mt5 import autostart as AU
from brokers.mt5 import desk as D
from brokers.mt5 import sync as SY


class Autostart(unittest.TestCase):
    def test_task_restarts_after_logon_and_failure_single_instance(self):
        s = AU.install_script("C:/venv/Scripts/python.exe", "C:/repo", "C:/log/desk.log")
        for part in ("-AtLogOn", "-RestartCount 999", "New-TimeSpan -Minutes 1", "[TimeSpan]::Zero",
                     "-MultipleInstances IgnoreNew", "mt5_demo_cycle.py --loop 60", "C:/log/desk.log",
                     "-StartWhenAvailable", f"'{AU.TASK}'"):
            self.assertIn(part, s)
        self.assertNotIn("password", s.lower())
        self.assertNotIn("-RunLevel Highest", s)                         # без повышенных прав

    def test_install_and_status_use_powershell(self):
        calls = []

        def run(cmd, **kw):
            calls.append(cmd)
            return NS(returncode=0, stdout="Running|12/8/2026 9:00:00 PM|267009", stderr="")
        self.assertTrue(AU.install("py.exe", "C:/repo", "C:/l.log", run=run)["ok"])
        st = AU.status(run=run)
        self.assertEqual((st["installed"], st["state"]), (True, "Running"))
        self.assertEqual(calls[0][0], "powershell")


class Sync(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.priv = Path(self.tmp.name)
        self.store = D.DeskStore(self.priv / "desk.db")
        self.store.set_setting("allowed_login", "7000986", actor="owner")
        self.store.log("c1", "portfolio", "risk.portfolio_manager", "candidate", "условие на закрытии бара",
                       symbol="AUDUSD", side="buy", sl=0.647, tp=0.6555, volume=0.01,
                       detail={"risk_usd": 3.0, "risk_target_usd": 33.3, "budget": {"remaining": 100.0}})

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_export_has_desk_without_prices_or_login(self):
        p = SY.export(self.priv, self.store, {"mode": "observe", "account": {"server": "MetaQuotes-Demo"}})
        text = p.read_text(encoding="utf-8")
        s = json.loads(text)
        self.assertEqual(s["desk"]["contract"], D.VIEW_CONTRACT)
        self.assertEqual(s["desk"]["decisions"][0]["risk"]["risk_usd"], 3.0)
        for bad in ("7000986", '"sl"', '"tp"', "0.647", "0.6555"):
            self.assertNotIn(bad, text)

    def test_push_not_configured_and_atomic_remote_write(self):
        self.assertEqual(SY.push(self.priv / "x.json", None), {"status": "not_configured"})
        (self.priv / "sync.env").write_text("SYNC_SSH_HOST=deploy@h\nSYNC_SSH_KEY=k\n", encoding="utf-8")
        self.assertIsNone(SY.load_cfg(self.priv / "sync.env"))          # неполный конфиг — не настроено
        cfg = {"SYNC_SSH_HOST": "deploy@h", "SYNC_SSH_KEY": "k", "SYNC_KNOWN_HOSTS": "kh",
               "SYNC_REMOTE_PATH": "/opt/cp/data/mt5/research_summary.json"}
        calls = []

        def run(cmd, **kw):
            calls.append(cmd)
            return NS(returncode=0, stdout="", stderr="")
        self.assertEqual(SY.push(self.priv / "x.json", cfg, run=run)["status"], "ok")
        self.assertTrue(calls[0][-1].endswith("research_summary.json.tmp"))
        self.assertIn("mv -f", calls[1][-1])
        self.assertIn("BatchMode=yes", calls[0])

    def test_push_error_is_reported_not_raised(self):
        cfg = {k: "x" for k in SY.KEYS}
        r = SY.push(self.priv / "x.json", cfg, run=lambda cmd, **kw: NS(returncode=1, stdout="", stderr="refused"))
        self.assertEqual((r["status"], r["stage"]), ("error", "scp"))


if __name__ == "__main__":
    unittest.main()
