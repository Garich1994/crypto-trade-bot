"""Планировщик корпорации: один исполнитель на папку данных (второй процесс расписание не запускает)."""
from __future__ import annotations

import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from corp import single_runner

ROOT = Path(__file__).resolve().parent.parent
HOLD = """
import sys, time
sys.path.insert(0, sys.argv[2])
from corp import single_runner
lease = single_runner.acquire(sys.argv[1])
print("held" if lease else "busy", flush=True)
time.sleep(30)
"""


class SingleRunner(unittest.TestCase):
    def test_second_process_does_not_get_scheduler_and_lock_frees_on_exit(self):
        with tempfile.TemporaryDirectory() as d:
            p = subprocess.Popen([sys.executable, "-c", HOLD, d, str(ROOT)], stdout=subprocess.PIPE, text=True)
            try:
                self.assertEqual(p.stdout.readline().strip(), "held")
                self.assertIsNone(single_runner.acquire(d), "второй исполнитель на тех же данных")
            finally:
                p.kill()
                p.wait(10)
            for _ in range(50):                                   # ОС снимает блокировку при завершении (и сбое)
                lease = single_runner.acquire(d)
                if lease:
                    break
                time.sleep(0.1)
            self.assertIsNotNone(lease)
            lease.release()

    def test_memory_mode_needs_no_lock(self):
        lease = single_runner.acquire(None)
        self.assertIsNotNone(lease)
        lease.release()


if __name__ == "__main__":
    unittest.main()
