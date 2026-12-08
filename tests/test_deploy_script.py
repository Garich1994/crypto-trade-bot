"""Сценарии scripts/deploy.sh на подменённом docker/curl и настоящем git.

Проверяется ЛОГИКА деплоя (порядок шагов, откат, режим обслуживания, запрет возврата на
уязвимую версию, отсутствие утечки секретов), а не сам Docker. Сеть, Docker и боевые
данные не нужны. Если bash не найден — тесты пропускаются (честно, а не «зелёные»).
"""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _find_bash() -> str | None:
    for cand in (r"C:\Program Files\Git\bin\bash.exe", r"C:\Program Files\Git\usr\bin\bash.exe"):
        if os.path.exists(cand):
            return cand
    if os.name == "nt":
        return None
    return shutil.which("bash")


BASH = _find_bash()

FAKE_DOCKER = r'''#!/usr/bin/env bash
echo "docker $*" >> "$FAKE_LOG"
case "$1" in
  info) exit 0 ;;
  ps) [ -n "${FAKE_PS_DIR:-}" ] && echo "$FAKE_PS_DIR"; exit 0 ;;
  run) [ -n "${FAKE_CADDY_FAIL:-}" ] && { echo "Error: adapting config"; exit 1; }; exit 0 ;;
  inspect) echo "${FAKE_HEALTH:-healthy}"; exit 0 ;;
  compose)
    shift
    args=()
    while [ $# -gt 0 ]; do
      if [ "$1" = "-f" ]; then echo "   override: $2" >> "$FAKE_LOG"; shift 2; else args+=("$1"); shift; fi
    done
    set -- "${args[@]}"
    case "$1" in
      version) echo "Docker Compose version v2.fake"; exit 0 ;;
      config)
        # Как настоящий Compose: по умолчанию env-файлы РАСКРЫВАЮТСЯ в environment, ссылок на них нет;
        # ссылки на файлы видны только с --no-env-resolution (старый Compose этот флаг не знает).
        case "$*" in
          *--no-env-resolution*)
            [ "${FAKE_CONFIG_MODE:-ok}" = "noflag" ] && { echo "unknown flag: --no-env-resolution" >&2; exit 1; }
            if [ "${FAKE_CONFIG_MODE:-ok}" = "multi" ]; then
              printf 'services:\n  bot:\n    env_file:\n      - path: %s/.env\n        required: true\n      - path: %s/server.env\n        required: true\n  caddy:\n    env_file:\n      - path: %s/.env\n' "$PWD" "$PWD" "$PWD"
            else
              printf 'services:\n  bot:\n    env_file:\n      - path: %s/.env\n        required: true\n  caddy:\n    env_file:\n      - path: %s/.env\n' "$PWD" "$PWD"
            fi ;;
          *) printf 'services:\n  bot:\n    environment:\n      MINIAPP_PORT: "8080"\n' ;;
        esac
        exit 0 ;;
      build) if [ -n "${FAKE_BUILD_FAIL:-}" ] && [ ! -f "$FAKE_DIR/build_ok_once" ]; then echo "ERROR: build failed"; exit 1; fi; echo built; exit 0 ;;
      up) exit 0 ;;
      ps) echo cid123; exit 0 ;;
      stop|restart|logs) exit 0 ;;
      exec)
        cat > /dev/null
        full="$*"
        case "$full" in
          *--snapshot*) echo '{"paper_positions": 2}'; exit 0 ;;
          *--compare*) if [ -n "${FAKE_COMPARE_FAIL:-}" ]; then echo "[FAIL] data"; echo "RESULT: FAIL"; exit 1; fi
                       echo "RESULT: PASS"; exit 0 ;;
          *--quick*) if [ -n "${FAKE_QUICK_FAIL:-}" ]; then echo "RESULT: FAIL"; exit 1; fi; echo "RESULT: PASS"; exit 0 ;;
          *--expected-version*) if [ -n "${FAKE_VERIFY_FAIL:-}" ]; then echo "[FAIL] fake"; echo "RESULT: FAIL"; exit 1; fi
                       echo "RESULT: PASS"; exit 0 ;;
          *) exit 0 ;;
        esac ;;
    esac ;;
esac
exit 0
'''

FAKE_CURL = r'''#!/usr/bin/env bash
echo "curl $*" >> "$FAKE_LOG"
all="$*"
case "$all" in
  *api.github.com*)
    [ -n "${FAKE_CI_DOWN:-}" ] && exit 7
    case "${FAKE_CI:-green}" in
      green) echo '{"total_count": 1, "check_runs": [{"status": "completed", "conclusion": "success"}]}' ;;
      red)   echo '{"total_count": 1, "check_runs": [{"status": "completed", "conclusion": "failure"}]}' ;;
      none)  echo '{"total_count": 0, "check_runs": []}' ;;
    esac
    exit 0 ;;
  *" -D "*) printf 'HTTP/2 200\r\ncontent-security-policy: default-src self\r\n'; exit 0 ;;
  *"/api/paper/1"*) echo "${FAKE_PAPER_CODE:-401}"; exit 0 ;;
  *"/api/me/paper/open"*) echo 401; exit 0 ;;
  *"/healthz"*) echo 200; exit 0 ;;
esac
echo 200
'''

SECRET = "SECRETVALUE-do-not-leak-123"
GOOD_ENV = (f"BOT_TOKEN={SECRET}\nDOMAIN=example.test\nOWNER_TELEGRAM_IDS=111\n"
            "SAFETY_MAX_DAILY_LOSS_USDT=100\nSAFETY_MAX_POSITION_USDT=500\n"
            "SAFETY_MAX_OPEN_POSITIONS=2\nSAFETY_MAX_DATA_AGE_SEC=60\nBROKER_MODE=paper\n")


def git(cwd, *args, check=True):
    r = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, encoding="utf-8")
    if check and r.returncode != 0:
        raise RuntimeError(f"git {args}: {r.stderr}")
    return r.stdout.strip()


def posix(p) -> str:
    return Path(p).as_posix()


@unittest.skipUnless(BASH, "bash не найден — сценарии deploy.sh не запускались")
class DeployScriptTests(unittest.TestCase):
    def setUp(self):
        self.base = Path(tempfile.mkdtemp(prefix="cp-deploy-"))
        b = self.base
        self.log = b / "calls.log"
        self.fake_dir = b / "fake"
        self.fake_dir.mkdir()
        bin_dir = b / "bin"
        bin_dir.mkdir()
        for name, body in (("docker", FAKE_DOCKER), ("curl", FAKE_CURL)):
            f = bin_dir / name
            f.write_text(body, encoding="utf-8", newline="\n")
            f.chmod(0o755)
        self.bin = bin_dir

        # origin ← seed (C1 «уязвимая», C2 «безопасная»); project — клон на C1 (как прод).
        git(b, "init", "-q", "--bare", "-b", "main", "origin.git")
        seed = b / "seed"
        git(b, "clone", "-q", "origin.git", "seed")
        for k, v in (("user.email", "t@t"), ("user.name", "t")):
            git(seed, "config", k, v)
        (seed / "docker-compose.yml").write_text(
            "services:\n  bot:\n    env_file: .env\n  caddy:\n    env_file: .env\n", encoding="utf-8")
        git(seed, "add", "-A")
        git(seed, "commit", "-q", "-m", "legacy")
        git(seed, "push", "-q", "origin", "main")
        self.c1 = git(seed, "rev-parse", "HEAD")
        git(b, "clone", "-q", "origin.git", "project")
        self.project = b / "project"
        for k, v in (("user.email", "t@t"), ("user.name", "t")):
            git(self.project, "config", k, v)
        self.seed = seed
        self.c2 = self._commit_secure("secure v1")

        (self.project / ".env").write_text(GOOD_ENV, encoding="utf-8", newline="\n")
        data = self.project / "data"
        data.mkdir()
        con = sqlite3.connect(data / "journal.db")
        con.execute("create table paper_positions (id integer primary key, user_id int)")
        con.execute("insert into paper_positions (user_id) values (1)")
        con.commit()
        con.close()

        # Инструменты — как после bootstrap.sh: отдельная папка вне проекта.
        self.tools = b / "cp-tools"
        self.tools.mkdir()
        sc = ROOT / "scripts"
        for src, dst in ((sc / "deploy.sh", "deploy.sh"), (sc / "verify_deploy.py", "verify_deploy.py"),
                         (sc / "Caddyfile.maintenance", "Caddyfile.maintenance"),
                         (sc / "Caddyfile.guard", "Caddyfile.guard"),
                         (ROOT / "core" / "backup.py", "backup.py")):
            shutil.copyfile(src, self.tools / dst)

    def tearDown(self):
        shutil.rmtree(self.base, ignore_errors=True)

    def _commit_secure(self, msg: str) -> str:
        (self.seed / "core").mkdir(exist_ok=True)
        (self.seed / "core" / "auth.py").write_text(f"# {msg}\n", encoding="utf-8")
        git(self.seed, "add", "-A")
        git(self.seed, "commit", "-q", "-m", msg)
        git(self.seed, "push", "-q", "origin", "main")
        return git(self.seed, "rev-parse", "HEAD")

    def run_deploy(self, *args, env=None):
        e = dict(os.environ)
        e.update({"CP_PROJECT_DIR": posix(self.project), "FAKE_LOG": posix(self.log),
                  "FAKE_DIR": posix(self.fake_dir), "CP_PYTHON": posix(sys.executable),
                  "CP_POLL": "0", "CP_HEALTH_WAIT": "2",
                  "CP_CURL": posix(self.bin / "curl"),
                  "PATH": str(self.bin) + os.pathsep + e.get("PATH", "")})
        e.update(env or {})
        r = subprocess.run([BASH, posix(self.tools / "deploy.sh"), *args], capture_output=True,
                           text=True, encoding="utf-8", errors="replace", env=e, timeout=120,
                           cwd=str(self.project))
        return r.returncode, r.stdout + r.stderr

    def calls(self) -> list[str]:
        return self.log.read_text(encoding="utf-8").splitlines() if self.log.exists() else []

    def head(self) -> str:
        return git(self.project, "rev-parse", "HEAD")

    def state(self, name: str):
        f = self.project / "data" / "backups" / name
        return f.read_text(encoding="utf-8").strip() if f.exists() else None

    def mutating(self) -> list[str]:
        return [c for c in self.calls() if c.startswith("docker compose") and
                any(w in c.split() for w in ("up", "build", "stop", "restart"))]

    # ------------------------------------------------------------ check (ничего не меняет)

    def test_check_ready_changes_nothing(self):
        code, out = self.run_deploy("check")
        self.assertEqual(code, 0, out)
        self.assertIn("ГОТОВО", out)
        self.assertEqual(self.head(), self.c1)
        self.assertEqual(self.mutating(), [])
        self.assertFalse((self.project / "data" / "backups" / "last-good-commit").exists())

    def test_check_reports_missing_owner_settings(self):
        env = GOOD_ENV.replace("OWNER_TELEGRAM_IDS=111\n", "").replace(
            "SAFETY_MAX_POSITION_USDT=500\n", "")
        (self.project / ".env").write_text(env, encoding="utf-8", newline="\n")
        code, out = self.run_deploy("check")
        self.assertEqual(code, 1, out)
        self.assertIn("OWNER_TELEGRAM_IDS не задан", out)
        self.assertIn("SAFETY_MAX_POSITION_USDT не задан", out)
        self.assertEqual(self.mutating(), [])

    def test_check_blocks_live_mode(self):
        (self.project / ".env").write_text(GOOD_ENV.replace("BROKER_MODE=paper", "BROKER_MODE=live"),
                                           encoding="utf-8", newline="\n")
        code, out = self.run_deploy("check")
        self.assertEqual(code, 1)
        self.assertIn("BROKER_MODE=live", out)

    def test_check_flags_corrupt_database(self):
        (self.project / "data" / "journal.db").write_bytes(b"this is not a database" * 50)
        code, out = self.run_deploy("check")
        self.assertEqual(code, 1, out)
        self.assertIn("повреждена", out)

    def test_secrets_never_printed(self):
        for cmd in ("check", "envfile", "status"):
            _, out = self.run_deploy(cmd)
            self.assertNotIn(SECRET, out, cmd)
        _, out = self.run_deploy()
        self.assertNotIn(SECRET, out)
        self.assertNotIn(SECRET, "\n".join(self.calls()))

    def test_envfile_uses_compose_not_assumption(self):
        code, out = self.run_deploy("envfile")
        self.assertEqual(code, 0, out)
        self.assertIn("project/.env", out)   # путь из docker compose config, не предположение
        self.assertIn("BOT_TOKEN", out)       # имена показываются…
        self.assertNotIn(SECRET, out)         # …значения — нет

    # ------------------------------------------------------------ deploy: успех

    def test_deploy_success_full_sequence(self):
        code, out = self.run_deploy()
        self.assertEqual(code, 0, out)
        self.assertEqual(self.head(), self.c2)
        self.assertEqual(self.state("last-good-commit"), self.c2)
        self.assertEqual(self.state("mode"), "normal")
        backups = list((self.project / "data" / "backups").glob("predeploy-*.db"))
        self.assertEqual(len(backups), 1)                      # копия сделана ДО обновления
        self.assertEqual(self.state("prev-commit"), self.c1)
        calls = self.calls()
        idx = lambda needle: next(i for i, c in enumerate(calls) if needle in c)
        self.assertLess(idx("compose build"), idx("compose up"))   # сборка до запуска
        self.assertTrue(any("--expected-version" in c for c in calls))
        self.assertTrue(any("--snapshot" in c for c in calls))
        self.assertTrue(any("compose restart bot" in c for c in calls))
        self.assertTrue(any("--compare" in c for c in calls))
        self.assertTrue(any("/api/paper/1" in c for c in calls))   # внешняя проверка через Caddy
        self.assertIn("ГОТОВО", out)

    def test_deploy_stops_before_any_change_without_settings(self):
        (self.project / ".env").write_text(GOOD_ENV.replace("SAFETY_MAX_DATA_AGE_SEC=60\n", ""),
                                           encoding="utf-8", newline="\n")
        code, out = self.run_deploy()
        self.assertNotEqual(code, 0)
        self.assertEqual(self.head(), self.c1)
        self.assertEqual(self.mutating(), [])

    def test_deploy_allow_unconfigured_passes_flag_to_verify(self):
        (self.project / ".env").write_text(GOOD_ENV.replace("OWNER_TELEGRAM_IDS=111\n", ""),
                                           encoding="utf-8", newline="\n")
        code, out = self.run_deploy("--allow-unconfigured")
        self.assertEqual(code, 0, out)
        self.assertTrue(any("--allow-unconfigured" in c for c in self.calls()))

    # ------------------------------------------------------------ deploy: сбои

    def test_build_failure_on_secure_running_version_changes_nothing(self):
        self.assertEqual(self.run_deploy()[0], 0)               # C2 проверена и работает
        c3 = self._commit_secure("secure v2")
        self.log.write_text("", encoding="utf-8")
        code, out = self.run_deploy(env={"FAKE_BUILD_FAIL": "1"})
        self.assertEqual(code, 2, out)
        self.assertEqual(self.head(), self.c2)                 # файлы возвращены
        self.assertNotEqual(self.head(), c3)
        self.assertNotIn("compose up", "\n".join(self.calls()))   # работающая версия не останавливалась
        self.assertFalse(any("stop" in c.split() for c in self.mutating()))
        self.assertEqual(self.state("last-good-commit"), self.c2)
        self.assertEqual(self.state("mode"), "normal")
        self.assertIn("продолжает работать без изменений", out)

    def test_build_failure_on_legacy_running_version_enters_maintenance(self):
        """Уязвимая версия не должна оставаться публичной, если обновление не собралось."""
        code, out = self.run_deploy(env={"FAKE_BUILD_FAIL": "1"})
        self.assertEqual(code, 2, out)
        self.assertEqual(self.head(), self.c1)                 # файлы возвращены
        self.assertEqual(self.state("mode"), "maintenance")
        self.assertTrue(any("override:" in c and "compose.maintenance.yml" in c for c in self.calls()))
        self.assertTrue(any(c.endswith("compose stop bot") for c in self.calls()))
        self.assertIsNone(self.state("last-good-commit"))
        self.assertIn("нельзя", out)

    def test_verify_failure_first_deploy_goes_to_maintenance_not_legacy(self):
        code, out = self.run_deploy(env={"FAKE_VERIFY_FAIL": "1"})
        self.assertEqual(code, 1, out)
        calls = self.calls()
        self.assertEqual(self.state("mode"), "maintenance")
        self.assertTrue(any(c.endswith("compose stop bot") for c in calls))
        self.assertTrue(any("override:" in c and "compose.maintenance.yml" in c for c in calls))
        self.assertEqual(sum(1 for c in calls if "compose build" in c), 1)   # старая версия НЕ собиралась
        self.assertNotEqual(self.head(), self.c1)              # на уязвимый коммит не возвращались
        self.assertIsNone(self.state("last-good-commit"))
        self.assertIn("rollback-legacy", out)
        override = (self.project / "data" / "backups" / "compose.maintenance.yml").read_text(
            encoding="utf-8")
        self.assertIn("Caddyfile.maintenance", override)

    def test_restart_check_failure_goes_to_maintenance(self):
        code, out = self.run_deploy(env={"FAKE_COMPARE_FAIL": "1"})
        self.assertEqual(code, 1, out)
        self.assertEqual(self.state("mode"), "maintenance")
        self.assertIsNone(self.state("last-good-commit"))

    def test_public_exposure_failure_blocks(self):
        code, out = self.run_deploy(env={"FAKE_PAPER_CODE": "200"})   # личные данные открыты снаружи
        self.assertEqual(code, 1, out)
        self.assertIsNone(self.state("last-good-commit"))
        self.assertEqual(self.state("mode"), "maintenance")

    def test_unhealthy_container_blocks(self):
        code, out = self.run_deploy(env={"FAKE_HEALTH": "unhealthy"})
        self.assertEqual(code, 1, out)
        self.assertEqual(self.state("mode"), "maintenance")

    def test_failed_update_returns_to_last_good(self):
        self.assertEqual(self.run_deploy()[0], 0)               # C2 проверена → last-good
        c3 = self._commit_secure("secure v2")
        self.log.write_text("", encoding="utf-8")
        code, out = self.run_deploy(env={"FAKE_VERIFY_FAIL": "1"})   # quick-проверка остаётся зелёной
        self.assertEqual(code, 1, out)
        self.assertEqual(self.head(), self.c2)                  # вернулись на проверенную версию
        self.assertEqual(self.state("last-good-commit"), self.c2)
        self.assertEqual(self.state("mode"), "normal")          # сайт работает, не «обслуживание»
        self.assertNotEqual(self.head(), c3)
        self.assertEqual(sum(1 for c in self.calls() if "compose build" in c), 2)
        self.assertIn("прежней проверенной версии", out)

    # ------------------------------------------------------------ CI, коммит, обязательные проверки

    def test_ci_red_blocks_before_any_change(self):
        code, out = self.run_deploy(env={"FAKE_CI": "red"})
        self.assertNotEqual(code, 0)
        self.assertIn("GitHub Actions", out)
        self.assertEqual(self.head(), self.c1)
        self.assertEqual(self.mutating(), [])

    def test_ci_missing_or_unreachable_blocks(self):
        for env in ({"FAKE_CI": "none"}, {"FAKE_CI_DOWN": "1"}):
            code, out = self.run_deploy(env=env)
            self.assertNotEqual(code, 0, env)
            self.assertEqual(self.head(), self.c1)
            self.assertEqual(self.mutating(), [])

    def test_exact_commit_is_deployed_and_verified(self):
        c3 = self._commit_secure("secure v2")
        code, out = self.run_deploy("--commit", self.c2)
        self.assertEqual(code, 0, out)
        self.assertEqual(self.head(), self.c2)                  # не c3, хотя origin/main впереди
        self.assertEqual(self.state("last-good-commit"), self.c2)
        self.assertNotEqual(self.head(), c3)

    def test_unknown_commit_rejected(self):
        code, out = self.run_deploy("--commit", "deadbeefdeadbeefdeadbeefdeadbeefdeadbeef")
        self.assertNotEqual(code, 0)
        self.assertEqual(self.head(), self.c1)
        self.assertEqual(self.mutating(), [])

    def test_missing_curl_cannot_produce_successful_deploy(self):
        code, out = self.run_deploy(env={"CP_CURL": "/nonexistent/curl-missing"})
        self.assertNotEqual(code, 0, out)
        self.assertIsNone(self.state("last-good-commit"))
        self.assertNotIn("ГОТОВО:", out)

    def test_invalid_emergency_caddy_config_blocks(self):
        code, out = self.run_deploy("check", env={"FAKE_CADDY_FAIL": "1"})
        self.assertEqual(code, 1, out)
        self.assertIn("Caddyfile.maintenance", out)
        code, out = self.run_deploy(env={"FAKE_CADDY_FAIL": "1"})
        self.assertNotEqual(code, 0)
        self.assertEqual(self.mutating(), [])

    # ------------------------------------------------------------ env-файлы: порядок и приоритет

    def test_envfile_found_when_compose_hides_references_by_default(self):
        # В fake `docker compose config` без флага ссылок на env нет (как в настоящем Compose).
        code, out = self.run_deploy("check")
        self.assertEqual(code, 0, out)
        self.assertIn("project/.env", out)

    def test_envfile_fallback_to_compose_file_for_old_compose(self):
        code, out = self.run_deploy("check", env={"FAKE_CONFIG_MODE": "noflag"})
        self.assertEqual(code, 0, out)
        self.assertIn("project/.env", out)

    def test_two_env_files_last_one_wins(self):
        (self.project / "server.env").write_text("BROKER_MODE=live\n", encoding="utf-8", newline="\n")
        code, out = self.run_deploy("check", env={"FAKE_CONFIG_MODE": "multi"})
        self.assertEqual(code, 1, out)                          # второй файл переопределил paper → live
        self.assertIn("BROKER_MODE=live", out)
        self.assertIn("ПОСЛЕДНИЙ", self.run_deploy("envfile", env={"FAKE_CONFIG_MODE": "multi"})[1])
        # и наоборот: .env говорит live, но позднейший файл — paper → эффективно paper
        (self.project / ".env").write_text(GOOD_ENV.replace("BROKER_MODE=paper", "BROKER_MODE=live"),
                                           encoding="utf-8", newline="\n")
        (self.project / "server.env").write_text("BROKER_MODE=paper\n", encoding="utf-8", newline="\n")
        code, out = self.run_deploy("check", env={"FAKE_CONFIG_MODE": "multi"})
        self.assertEqual(code, 0, out)

    def test_setting_present_only_in_second_env_file_counts(self):
        (self.project / ".env").write_text(GOOD_ENV.replace("OWNER_TELEGRAM_IDS=111\n", ""),
                                           encoding="utf-8", newline="\n")
        (self.project / "server.env").write_text("OWNER_TELEGRAM_IDS=222\n", encoding="utf-8", newline="\n")
        code, out = self.run_deploy("check", env={"FAKE_CONFIG_MODE": "multi"})
        self.assertEqual(code, 0, out)

    # ------------------------------------------------------------ откат

    def test_plain_rollback_to_legacy_is_refused(self):
        self.assertEqual(self.run_deploy()[0], 0)
        self.log.write_text("", encoding="utf-8")
        code, out = self.run_deploy("rollback", self.c1)
        self.assertNotEqual(code, 0)
        self.assertIn("уязвимост", out)
        self.assertEqual(self.mutating(), [])

    def test_rollback_legacy_needs_explicit_flag_and_uses_guard(self):
        self.assertEqual(self.run_deploy()[0], 0)
        self.log.write_text("", encoding="utf-8")
        code, out = self.run_deploy("rollback-legacy")
        self.assertNotEqual(code, 0)
        self.assertEqual(self.mutating(), [])
        code, out = self.run_deploy("rollback-legacy", "--i-accept-known-vulnerabilities")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.head(), self.c1)
        self.assertEqual(self.state("mode"), "guard")
        self.assertTrue(any("override:" in c and "compose.guard.yml" in c for c in self.calls()))
        self.assertIn("Caddyfile.guard",
                      (self.project / "data" / "backups" / "compose.guard.yml").read_text(
                          encoding="utf-8"))

    def test_rollback_to_last_good(self):
        self.assertEqual(self.run_deploy()[0], 0)
        c3 = self._commit_secure("secure v2")
        self.assertEqual(self.run_deploy()[0], 0)
        self.assertEqual(self.state("last-good-commit"), c3)
        code, out = self.run_deploy("rollback", self.c2)
        self.assertEqual(code, 0, out)
        self.assertEqual(self.head(), self.c2)
        self.assertEqual(self.state("last-good-commit"), self.c2)

    # ------------------------------------------------------------ восстановление базы

    def test_restore_requires_confirmation_and_verifies_backup(self):
        self.assertEqual(self.run_deploy()[0], 0)
        bk = next((self.project / "data" / "backups").glob("predeploy-*.db"))
        code, out = self.run_deploy("restore", posix(bk))
        self.assertNotEqual(code, 0)                            # без --yes не восстанавливает
        bad = self.project / "data" / "backups" / "predeploy-20000101T000000Z.db"
        bad.write_bytes(b"garbage" * 100)
        code, out = self.run_deploy("restore", posix(bad), "--yes")
        self.assertNotEqual(code, 0)                            # битая копия отклонена
        before = (self.project / "data" / "journal.db").read_bytes()
        con = sqlite3.connect(self.project / "data" / "journal.db")
        con.execute("insert into paper_positions (user_id) values (2)")
        con.commit()
        con.close()
        code, out = self.run_deploy("restore", posix(bk), "--yes")
        self.assertEqual(code, 0, out)
        con = sqlite3.connect(self.project / "data" / "journal.db")
        n = con.execute("select count(*) from paper_positions").fetchone()[0]
        con.close()
        self.assertEqual(n, 1)                                  # вернулось состояние копии
        self.assertTrue(list((self.project / "data" / "backups").glob("predeploy-*.db")))
        self.assertNotEqual(before, b"")

    def test_deploy_backs_up_all_other_dbs_and_restore_set_roundtrip(self):
        corp = self.project / "data" / "corp"
        corp.mkdir()
        con = sqlite3.connect(corp / "orchestrator.db")
        con.execute("create table workflows (id integer primary key)")
        con.executemany("insert into workflows (id) values (?)", [(i,) for i in range(4)])
        con.commit()
        con.close()
        code, out = self.run_deploy()
        self.assertEqual(code, 0, out)
        sets = sorted((self.project / "data" / "backups" / "sets").glob("predeploy-*"))
        self.assertEqual(len(sets), 1, out)                          # набор сделан до обновления
        man = json.loads((sets[0] / "manifest.json").read_text(encoding="utf-8"))
        # Phase 07.3: полный набор — все базы, включая базу приложения, в один момент; сами копии — нет
        self.assertEqual([f["source"] for f in man["files"]], ["corp/orchestrator.db", "journal.db"])
        self.assertTrue(man["complete"])
        self.assertEqual(man["consistency"], "single-point")
        self.assertEqual(man["files"][0]["tables"], {"workflows": 4})
        code, out = self.run_deploy("restore-set", posix(sets[0]))
        self.assertNotEqual(code, 0)                                 # без --yes не восстанавливает
        con = sqlite3.connect(corp / "orchestrator.db")
        con.execute("delete from workflows")
        con.commit()
        con.close()
        code, out = self.run_deploy("restore-set", posix(sets[0]), "--yes")
        self.assertEqual(code, 0, out)
        con = sqlite3.connect(corp / "orchestrator.db")
        self.assertEqual(con.execute("select count(*) from workflows").fetchone()[0], 4)
        con.close()
        self.assertTrue(any("compose stop bot" in c for c in self.calls()))   # базы меняются при остановленном боте
        self.assertEqual(len(list((self.project / "data" / "backups" / "sets").glob("predeploy-*"))), 2)  # + текущее

    def test_incomplete_set_restore_blocks_deploy_before_any_change(self):
        (self.project / "data" / ".restore-in-progress.json").write_text(
            '{"set": "predeploy-20261208T000000Z"}', encoding="utf-8")
        code, out = self.run_deploy()
        self.assertNotEqual(code, 0)
        self.assertIn("не завершено восстановление", out)
        self.assertIn("predeploy-20261208T000000Z", out)
        self.assertEqual(self.mutating(), [])
        self.assertEqual(self.head(), self.c1)

    def test_corrupt_extra_db_blocks_deploy_before_any_change(self):
        (self.project / "data" / "lab.db").write_bytes(b"SQLite format 3\x00" + b"\x00" * 4000)
        code, out = self.run_deploy()
        self.assertNotEqual(code, 0)
        self.assertIn("Набор копий", out)
        self.assertEqual(self.mutating(), [])
        self.assertEqual(self.head(), self.c1)


@unittest.skipUnless(BASH, "bash не найден")
class BootstrapTests(unittest.TestCase):
    def test_bootstrap_copies_tools_without_touching_project(self):
        base = Path(tempfile.mkdtemp(prefix="cp-boot-"))
        try:
            git(base, "init", "-q", "--bare", "-b", "main", "origin.git")
            git(base, "clone", "-q", "origin.git", "seed")
            seed = base / "seed"
            for k, v in (("user.email", "t@t"), ("user.name", "t")):
                git(seed, "config", k, v)
            (seed / "docker-compose.yml").write_text("services:\n  bot: {}\n  caddy: {}\n", encoding="utf-8")
            git(seed, "add", "-A")
            git(seed, "commit", "-q", "-m", "legacy")
            git(seed, "push", "-q", "origin", "main")
            git(base, "clone", "-q", "origin.git", "project")
            project = base / "project"
            head_before = git(project, "rev-parse", "HEAD")
            (seed / "scripts").mkdir()
            (seed / "core").mkdir()
            for name in ("deploy.sh", "verify_deploy.py", "Caddyfile.maintenance", "Caddyfile.guard",
                         "bootstrap.sh"):
                shutil.copyfile(ROOT / "scripts" / name, seed / "scripts" / name)
            shutil.copyfile(ROOT / "core" / "backup.py", seed / "core" / "backup.py")
            git(seed, "add", "-A")
            git(seed, "commit", "-q", "-m", "tools")
            git(seed, "push", "-q", "origin", "main")
            tools = base / "tools"
            env = dict(os.environ, CP_TOOLS_DIR=posix(tools), CP_NO_CHECK="1")
            r = subprocess.run([BASH, posix(ROOT / "scripts" / "bootstrap.sh")], cwd=str(project),
                               capture_output=True, text=True, encoding="utf-8", env=env, timeout=60)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            for f in ("deploy.sh", "verify_deploy.py", "Caddyfile.maintenance", "Caddyfile.guard",
                      "backup.py", "SOURCE"):
                self.assertTrue((tools / f).is_file(), f)
            # Работающая версия не тронута: HEAD прежний, файлов нового коммита в проекте нет.
            self.assertEqual(git(project, "rev-parse", "HEAD"), head_before)
            self.assertFalse((project / "scripts").exists())
            self.assertIn("deploy.sh", r.stdout)
            self.assertEqual((tools / "project-dir").read_text(encoding="utf-8").strip(), posix(project))
            # Запуск ИЗ ДРУГОЙ папки: проект находится по метке запущенного контейнера compose.
            other = base / "elsewhere"
            other.mkdir()
            fakebin = base / "bin"
            fakebin.mkdir()
            dk = fakebin / "docker"
            dk.write_text(FAKE_DOCKER, encoding="utf-8", newline="\n")
            dk.chmod(0o755)
            tools2 = base / "tools2"
            env2 = dict(os.environ, CP_TOOLS_DIR=posix(tools2), CP_NO_CHECK="1",
                        FAKE_PS_DIR=posix(project), FAKE_LOG=posix(base / "calls.log"), HOME=posix(base / "nohome"),
                        PATH=str(fakebin) + os.pathsep + os.environ.get("PATH", ""))
            env2.pop("CP_PROJECT_DIR", None)
            r2 = subprocess.run([BASH, posix(ROOT / "scripts" / "bootstrap.sh")], cwd=str(other),
                                capture_output=True, text=True, encoding="utf-8", env=env2, timeout=60)
            self.assertEqual(r2.returncode, 0, r2.stdout + r2.stderr)
            self.assertIn(posix(project), r2.stdout)
            self.assertEqual(git(project, "rev-parse", "HEAD"), head_before)
            # Ничего не найдено и нет подсказки → понятная ошибка, ничего не меняется.
            env3 = dict(env2, FAKE_PS_DIR="", CP_TOOLS_DIR=posix(base / "tools3"), HOME=posix(base / "nohome"))
            r3 = subprocess.run([BASH, posix(ROOT / "scripts" / "bootstrap.sh")], cwd=str(other),
                                capture_output=True, text=True, encoding="utf-8", env=env3, timeout=60)
            self.assertEqual(r3.returncode, 2, r3.stdout + r3.stderr)
            self.assertIn("CP_PROJECT_DIR", r3.stdout + r3.stderr)
        finally:
            shutil.rmtree(base, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
