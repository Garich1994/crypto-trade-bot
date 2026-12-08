"""Наблюдение v2 (Phase 07.3): пропуски замеров, версия, полнота журналов, упоминание ≠ обращение, полнота окна."""
from __future__ import annotations

import csv
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import monitor_analyze as ma  # noqa: E402

MON = (ROOT / "scripts" / "monitor.sh").read_text(encoding="utf-8")


def _find_bash() -> str | None:
    # usr\bin\bash.exe первым: обёртка bin\bash.exe ставит свои каталоги в начало PATH и скрыла бы заглушки
    for cand in (r"C:\Program Files\Git\usr\bin\bash.exe", r"C:\Program Files\Git\bin\bash.exe"):
        if os.path.exists(cand):
            return cand
    return None if os.name == "nt" else shutil.which("bash")


BASH = _find_bash()


class LogClassificationTests(unittest.TestCase):
    def test_mention_is_not_attempt(self):
        lines = [
            "2026-12-08T01:00:00.1Z 2026-12-08 01:00:00 INFO mde: источник fapi.binance.com отключён политикой",
            "2026-12-08T01:00:01.1Z WARNING policy: skipped bybit (api.bybit.com) — нет подтверждённых прав",
        ]
        r = ma.classify_logs(lines)
        self.assertEqual((r["lines"], r["mention"], r["attempt"]), (2, 2, 0))

    def test_attempts_are_detected(self):
        lines = [
            "2026-12-08T01:00:00Z ERROR x: Cannot connect to host api.binance.com:443 ssl:default",
            "2026-12-08T01:00:01Z INFO x: GET https://fapi.binance.com/fapi/v1/klines status=451",
            "2026-12-08T01:00:02Z INFO x: fetched api.kraken.com/0/public/OHLC",
        ]
        r = ma.classify_logs(lines)
        self.assertEqual((r["mention"], r["attempt"]), (0, 3))

    def test_allowed_host_and_lookalikes_are_ignored(self):
        lines = ["2026-12-08T01:00:00Z INFO x: GET https://data-api.binance.vision/api/v3/klines 200",
                 "2026-12-08T01:00:01Z INFO x: GET https://notapi.binance.com.example/x"]
        self.assertEqual(ma.classify_logs(lines)["attempt"], 0)

    def test_cursor_prevents_double_count_and_advances(self):
        lines = ["2026-12-08T01:00:00.5Z INFO a", "2026-12-08T01:00:01.5Z INFO b"]
        r = ma.classify_logs(lines, cursor="2026-12-08T01:00:00.5Z")
        self.assertEqual(r["lines"], 1)
        self.assertEqual(r["cursor"], "2026-12-08T01:00:01.5Z")


class ConnectionTests(unittest.TestCase):
    TCP = ("  sl  local_address rem_address   st tx_queue rx_queue\n"
           "   0: 00000000:1F90 00000000:0000 0A 0\n"                  # слушающий — пропуск
           "   1: 0B00007F:93A9 0100007F:1F90 01 0\n"                  # 127.0.0.1 — пропуск
           "   2: 0200A8C0:D431 04030201:01BB 01 0\n"                  # 1.2.3.4:443
           "   3: 0200A8C0:D432 08080808:01BB 01 0\n")                 # 8.8.8.8:443

    def test_parse_and_classify(self):
        conns = ma.parse_proc_net_tcp(self.TCP)
        self.assertEqual([(ip, port) for ip, port, _ in conns], [("1.2.3.4", 443), ("8.8.8.8", 443)])
        r = ma.check_conns(conns, {"api.binance.com": {"1.2.3.4"}}, {"data-api.binance.vision": {"9.9.9.9"}})
        self.assertEqual((r["forbidden"], r["ambiguous"]), (1, 0))
        r = ma.check_conns(conns, {"api.binance.com": {"1.2.3.4"}}, {"data-api.binance.vision": {"1.2.3.4"}})
        self.assertEqual((r["forbidden"], r["ambiguous"]), (0, 1))     # общий CDN — неоднозначно

    def test_ipv6_mapped(self):
        tcp6 = ("  sl  local rem st\n"
                "   0: 00000000000000000000000000000000:1F90 0000000000000000FFFF000004030201:01BB 01 0\n")
        self.assertEqual(ma.parse_proc_net_tcp(tcp6)[0][:2], ("1.2.3.4", 443))


class WindowTests(unittest.TestCase):
    S, I = 1_000_000, 300

    def rows(self, epochs, **extra):
        return [{"epoch": str(e), "log_complete": "1", "version_ok": "1", "git_head_ok": "1", "image_ok": "1", **extra}
                for e in epochs]

    def test_complete_window(self):
        eps = range(self.S, self.S + 3600 + 1, self.I)
        w = ma.analyze_window(self.rows(eps), self.S, self.S + 3600, self.I, now=self.S + 4000)
        self.assertEqual(w["status"], "complete", w)
        self.assertEqual(w["coverage_pct"], 100.0)

    def test_running_window_is_not_complete(self):
        w = ma.analyze_window(self.rows(range(self.S, self.S + 1201, self.I)), self.S, self.S + 3600, self.I,
                              now=self.S + 1250)
        self.assertEqual(w["status"], "running")

    def test_gap_and_missing_tail_make_window_incomplete(self):
        eps = [e for e in range(self.S, self.S + 3600 + 1, self.I) if not self.S + 900 <= e <= self.S + 2400]
        w = ma.analyze_window(self.rows(eps), self.S, self.S + 3600, self.I, now=self.S + 4000)
        self.assertEqual(w["status"], "incomplete")
        self.assertTrue(any("пропусков" in r for r in w["reasons"]))
        self.assertGreater(w["max_gap_min"], 20)
        w = ma.analyze_window(self.rows(range(self.S, self.S + 1801, self.I)), self.S, self.S + 3600, self.I,
                              now=self.S + 4000)
        self.assertTrue(any("последний замер" in r for r in w["reasons"]))

    def test_early_stop_and_incomplete_logs(self):
        eps = range(self.S, self.S + 3600 + 1, self.I)
        w = ma.analyze_window(self.rows(eps), self.S, self.S + 3600, self.I, now=self.S + 4000, stopped_early=True)
        self.assertIn("наблюдение остановлено досрочно", w["reasons"])
        rows = self.rows(eps)
        rows[3]["log_complete"] = "0"
        w = ma.analyze_window(rows, self.S, self.S + 3600, self.I, now=self.S + 4000)
        self.assertEqual(w["status"], "incomplete")
        self.assertEqual(w["log_incomplete_samples"], 1)


class ScriptStaticTests(unittest.TestCase):
    def test_read_only_and_separate_from_v1(self):
        for forbidden in ("docker restart", "docker stop", "docker rm", "docker exec", "compose up", "compose down",
                          "deploy.sh", ".env >", "sed -i", "cp-monitor24"):
            self.assertNotIn(forbidden, MON)
        self.assertIn('MARK="# cp-monitor-v2"', MON)
        self.assertIn("cp-monitor-v2", MON)
        v1 = (ROOT / "scripts" / "monitor24.sh").read_text(encoding="utf-8")
        self.assertIn('MARK="# cp-monitor24"', v1)                     # Phase 03 v1 не изменён

    @unittest.skipUnless(BASH, "нет bash")
    def test_bash_syntax(self):
        r = subprocess.run([BASH, "-n", str(ROOT / "scripts" / "monitor.sh")], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)


@unittest.skipUnless(BASH, "нет bash")
class ScriptRunTests(unittest.TestCase):
    """Запуск monitor.sh с заглушками docker/curl/git/crontab: версия, попытка обращения, итог «идёт»."""

    SHA = "7b48e921f01445cb3502722145b8fcba47078c25"

    def setUp(self):
        self.t = Path(tempfile.mkdtemp(prefix="cp-mon2-"))
        self.bin, self.md, self.prod = self.t / "bin", self.t / "mon", self.t / "prod"
        for d in (self.bin, self.md, self.prod / "data", self.t / "proc" / "4242" / "net"):
            d.mkdir(parents=True)
        (self.prod / ".env").write_text("DOMAIN=example.invalid\n", encoding="utf-8")
        (self.t / "proc" / "4242" / "net" / "tcp").write_text(ConnectionTests.TCP, encoding="ascii")
        (self.t / "meminfo").write_text("MemTotal: 3906000 kB\nMemAvailable: 2900000 kB\n", encoding="ascii")
        (self.t / "head").write_text(self.SHA, encoding="utf-8")
        (self.t / "logs").write_text("2026-12-08T01:00:00.1Z INFO aiohttp.access: \"GET /healthz\" 200 1\n",
                                     encoding="utf-8")
        stubs = {
            "git": f'cat "{self.t.as_posix()}/head"',
            "crontab": f'if [ "$1" = -l ]; then cat "{self.t.as_posix()}/cron" 2>/dev/null; else cat > "{self.t.as_posix()}/cron"; fi',
            "curl": ('url="${@: -1}"; out=""; prev=""; for a in "$@"; do [ "$prev" = -o ] && out="$a"; prev="$a"; done\n'
                     'case "$url" in */api/config) [ "$out" != /dev/null ] && printf \'{"version":"%s-20261208","market_data":{"display":false,"reference":false}}\' "$(cat "' + self.t.as_posix() + '/ver")" > "$out"; echo "200 0.01" ;;\n'
                     '  */api/scan) echo 451 ;; *) echo "200 0.02" ;; esac'),
            "docker": ('case "$1 $2" in\n'
                       '  "inspect -f") f="$3"; case "$f" in *Health*Status*RestartCount*) echo "running healthy 0 false" ;;'
                       ' *State.Pid*) echo 4242 ;; *.Image*) echo sha256:img1 ;; *.Id*) echo cid1 ;; *RestartCount*) echo 0 ;;'
                       ' *LogConfig*) echo "json-file {}" ;; *) echo healthy ;; esac ;;\n'
                       '  "stats --no-stream") echo "1.5% 210MiB / 3.7GiB" ;;\n'
                       '  "logs --timestamps") cat "' + self.t.as_posix() + '/logs" ;;\n'
                       '  *) exit 0 ;; esac'),
        }
        for name, body in stubs.items():
            p = self.bin / name
            p.write_text("#!/usr/bin/env bash\n" + body + "\n", encoding="utf-8", newline="\n")
            p.chmod(0o755)
        (self.t / "ver").write_text(self.SHA[:7], encoding="utf-8")
        self.env = {**os.environ, "CP_MONITOR_DIR": self.md.as_posix(), "CP_PROJECT_DIR": self.prod.as_posix(),
                    "CP_PYTHON": Path(sys.executable).as_posix(), "CP_MON_PROC": (self.t / "proc").as_posix(),
                    "CP_MON_MEMINFO": (self.t / "meminfo").as_posix(),
                    "PYTHONIOENCODING": "utf-8"}
        bash_dir = str(Path(BASH).parent)
        self.env["PATH"] = os.pathsep.join([str(self.bin), bash_dir, self.env.get("PATH", "")]) if os.name == "nt" \
            else f"{self.bin}:{self.env['PATH']}"

    def tearDown(self):
        shutil.rmtree(self.t, ignore_errors=True)

    def run_mon(self, *args):
        r = subprocess.run([BASH, (ROOT / "scripts" / "monitor.sh").as_posix(), *args], env=self.env,
                           capture_output=True, text=True, encoding="utf-8", timeout=120)
        return r.returncode, r.stdout + r.stderr

    def samples(self):
        with open(self.md / "samples.csv", encoding="utf-8") as fh:
            return list(csv.DictReader(fh))

    def alerts(self):
        p = self.md / "alerts.log"
        return p.read_text(encoding="utf-8") if p.exists() else ""

    def test_start_sample_mismatch_attempt_summary(self):
        code, out = self.run_mon("start", "1", "--expect", self.SHA)
        self.assertEqual(code, 0, out)
        self.assertIn("cp-monitor-v2", (self.t / "cron").read_text(encoding="utf-8"))
        s = self.samples()[-1]
        self.assertEqual((s["version_ok"], s["git_head_ok"], s["image_ok"], s["log_complete"]), ("1", "1", "1", "1"))
        self.assertEqual(s["policy_attempt"], "0")
        self.assertEqual(self.alerts(), "")
        # другая версия на сайте + попытка обращения к запрещённому хосту в журнале
        (self.t / "ver").write_text("deadbee", encoding="utf-8")
        with open(self.t / "logs", "a", encoding="utf-8") as fh:
            fh.write("2026-12-08T01:05:00.1Z ERROR x: Cannot connect to host fapi.binance.com:443\n"
                     "2026-12-08T01:05:01.1Z INFO x: источник api.bybit.com отключён политикой\n")
        code, out = self.run_mon("sample")
        self.assertEqual(code, 0, out)
        s = self.samples()[-1]
        self.assertEqual(s["version_ok"], "0")
        self.assertEqual((s["policy_attempt"], s["policy_mention"]), ("1", "1"))
        self.assertEqual(s["conn_forbidden"], "0")
        self.assertIn("версия не совпадает", self.alerts())
        self.assertIn("ПОПЫТКИ обращения", self.alerts())
        code, out = self.run_mon("summary")
        self.assertIn("ИДЁТ", out)
        self.assertIn("попыток обращения 1", out)
        code, out = self.run_mon("stop")
        code, out = self.run_mon("summary")
        self.assertIn("наблюдение остановлено досрочно", out)
        self.assertNotIn("cp-monitor-v2", (self.t / "cron").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
