"""Инструменты staging (Phase 07.2): защита от запуска вне staging, изоляция, белый список настроек."""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SH = (ROOT / "scripts" / "staging.sh").read_text(encoding="utf-8")


def _find_bash() -> str | None:  # как в test_deploy_script: Git Bash на Windows, иначе bash из PATH
    for cand in (r"C:\Program Files\Git\bin\bash.exe", r"C:\Program Files\Git\usr\bin\bash.exe"):
        if os.path.exists(cand):
            return cand
    return None if os.name == "nt" else shutil.which("bash")


BASH = _find_bash()


def _env_without_staging() -> dict:
    env = {k: v for k, v in os.environ.items() if k != "CP_STAGING"}
    env["PYTHONIOENCODING"] = "utf-8"
    return env


class StagingGuardTests(unittest.TestCase):
    def test_staging_app_refuses_outside_staging(self):
        r = subprocess.run([sys.executable, str(ROOT / "scripts" / "staging_app.py")], env=_env_without_staging(),
                           capture_output=True, text=True, encoding="utf-8", timeout=60)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("CP_STAGING=1", r.stderr + r.stdout)

    def test_staging_check_refuses_outside_staging(self):
        r = subprocess.run([sys.executable, str(ROOT / "scripts" / "staging_check.py")], env=_env_without_staging(),
                           capture_output=True, text=True, encoding="utf-8", timeout=60)
        self.assertEqual(r.returncode, 2)

    def test_staging_app_has_no_polling(self):
        src = (ROOT / "scripts" / "staging_app.py").read_text(encoding="utf-8").split('"""', 2)[2]  # код без описания
        for forbidden in ("start_polling", "run_polling", "bot.main", "Dispatcher", "send_message"):
            self.assertNotIn(forbidden, src)


class StagingScriptTests(unittest.TestCase):
    def test_compose_template_isolated_and_limited(self):
        compose = SH.split("cat > \"$SD/compose.yml\" <<EOF", 1)[1].split("\nEOF", 1)[0]
        self.assertNotIn("ports:", compose)
        self.assertNotIn("network_mode: host", compose)
        self.assertNotIn("/opt/cryptopilot", compose)
        self.assertNotIn("./data", compose)
        for needed in ('restart: "no"', "cpus: 0.5", "mem_limit: 512m", "memswap_limit: 512m", "pids_limit:",
                       "scripts/staging_app.py", "env_file: staging.env"):
            self.assertIn(needed, compose)
        self.assertIn("MINIAPP_HOST=127.0.0.1", SH)

    def test_env_whitelist_excludes_secrets(self):
        allow = re.search(r"grep -E '(\^\(.*?\)=)'", SH).group(1)
        deny = re.search(r"grep -Ev '(.*?)'", SH).group(1)
        sample = ["BOT_TOKEN=x", "BINANCE_API_KEY=x", "BINANCE_API_SECRET=x", "ADMIN_PASSWORD=x", "DOMAIN=x",
                  "SAFETY_MAX_DAILY_LOSS_USDT=100", "OWNER_TELEGRAM_IDS=1", "BROKER_MODE=paper", "MDE_DB_PATH=/x",
                  "SAFETY_API_KEY=x", "PAPER_START=1"]
        kept = [s for s in sample if re.match(allow, s) and not re.match(deny, s)]
        self.assertEqual(kept, ["SAFETY_MAX_DAILY_LOSS_USDT=100", "OWNER_TELEGRAM_IDS=1", "BROKER_MODE=paper",
                                "PAPER_START=1"])
        self.assertIn("BROKER_MODE=live", SH)  # live в production → staging не запускается

    def test_target_corporation_config_and_any_branch(self):
        # staging проверяет целевую конфигурацию Phase 08 (корпорация + автопилот), live не включается
        for needed in ("CORP_API_ENABLED=1", "CORP_OWNER_AUTOPILOT=1", "RESEARCH_DAILY_DB_PATH=/app/data/research_daily.db",
                       '"+refs/heads/*:refs/remotes/origin/*"'):
            self.assertIn(needed, SH)
        for forbidden in ("BROKER_MODE=live\"", "TESTNET", "CORP_SCHEDULER_ENABLED=1"):
            self.assertNotIn(forbidden, SH)
        chk = (ROOT / "scripts" / "staging_check.py").read_text(encoding="utf-8")
        for job in ("market_review", "trading_research", "paper_exits", "news_scan", "director_review",
                    "global_markets", "onchain_review", "signal_desk"):
            self.assertIn(f'"{job}"', chk)
        self.assertIn("check_chart_analysis(own, other)", chk)

    def test_browser_mode_is_loopback_only_and_3d_read_only(self):
        # проверка в браузере: порт только на 127.0.0.1 сервера, сборка 3D только для чтения, дополнение удаляется в down
        self.assertIn('ports: [\\"127.0.0.1:$BROWSER_PORT:8080\\"]', SH)
        self.assertIn('volumes: [\\"$STAGING_3D_DIR:/app/3d:ro\\"]', SH)
        self.assertNotRegex(SH, r'ports: \[\\"(0\.0\.0\.0:)?\$BROWSER_PORT')
        self.assertIn('"$SD/compose.browser.yml"', SH.split("cmd_down()", 1)[1].split("\n}\n", 1)[0])
        login = SH.split("cmd_login()", 1)[1].split("\n}\n", 1)[0]
        self.assertIn('CP_STAGING") == "1"', login)                   # подпись только внутри staging
        self.assertNotIn("/opt/cryptopilot", login)

    def test_resource_gate_and_cleanup(self):
        for needed in ("MIN_MEM_MB=1024", "MIN_DISK_MB=3072", "gate", "dc down -v", "docker volume rm"):
            self.assertIn(needed, SH)

    @unittest.skipUnless(BASH, "нет bash")
    def test_bash_syntax(self):
        for name in ("staging.sh", "monitor24.sh"):
            r = subprocess.run([BASH, "-n", str(ROOT / "scripts" / name)], capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, f"{name}: {r.stderr}")

    def test_monitor_is_read_only_and_bounded(self):
        mon = (ROOT / "scripts" / "monitor24.sh").read_text(encoding="utf-8")
        # Наблюдение только читает: никаких перезапусков, остановок, деплоя и правок настроек.
        for forbidden in ("docker restart", "docker stop", "docker rm", "compose up", "compose down", "deploy.sh",
                          ".env >", "sed -i"):
            self.assertNotIn(forbidden, mon)
        self.assertIn("cron_remove", mon.split("cmd_sample()", 1)[1])  # после окончания окна задание снимается
        for col in ("healthz", "bot_cpu", "bot_mem", "disk_free_mb", "db_bytes", "http5xx", "restarts",
                    "source_err", "policy_violation"):
            self.assertIn(col, mon)


if __name__ == "__main__":
    unittest.main()
