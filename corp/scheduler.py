"""Планировщик периодических заданий (сбор разрешённых данных, календарь, проверка источников, отчёты).

- расписание хранится в SQLite и переживает перезапуск (`next_run_ms`, `last_run_ms`, статус);
- нет параллельных дублей: задание берётся под аренду (BEGIN IMMEDIATE); второй исполнитель получит отказ;
- после сбоя аренда истекает, и задание снова доступно; пропущенные запуски не «догоняются» пачкой —
  выполняется один запуск, следующий назначается от текущего времени;
- минимальный интервал и суточный лимит запусков на задание (rate limit); тяжёлые исследования планировщик не
  запускает в процессе бота — только лёгкие задания, ограниченные по времени;
- в production НЕ запускается без отдельного разрешения владельца (флаг `CORP_SCHEDULER_ENABLED`).
"""
from __future__ import annotations

import os
import sqlite3
import threading
import time
import uuid
from datetime import datetime, timezone

_SCHEMA = """
CREATE TABLE IF NOT EXISTS schedule (
    name TEXT PRIMARY KEY, interval_s REAL NOT NULL, next_run_ms INTEGER NOT NULL, last_run_ms INTEGER,
    last_status TEXT, last_error TEXT, lease_token TEXT, lease_until_ms INTEGER, runs_today INTEGER NOT NULL DEFAULT 0,
    runs_day TEXT, max_runs_per_day INTEGER NOT NULL, enabled INTEGER NOT NULL DEFAULT 1, lease_s REAL NOT NULL
);
"""


def enabled_by_env() -> bool:
    return os.environ.get("CORP_SCHEDULER_ENABLED", "").strip() == "1"


class Scheduler:
    def __init__(self, path: str = ":memory:", *, clock=time.time, journal_emit=None):
        self.clock, self.emit = clock, journal_emit
        self._lock = threading.RLock()
        self._con = sqlite3.connect(path, isolation_level=None, check_same_thread=False, timeout=10)
        self._con.row_factory = sqlite3.Row
        self._con.executescript(_SCHEMA)

    def _ms(self) -> int:
        return int(self.clock() * 1000)

    def _day(self) -> str:
        return datetime.fromtimestamp(self.clock(), tz=timezone.utc).strftime("%Y-%m-%d")

    def define(self, name: str, *, interval_s: float, max_runs_per_day: int, lease_s: float = 300,
               first_run_ms: int | None = None) -> None:
        if interval_s < 60:
            raise ValueError("интервал меньше минуты не допускается (лимиты источников)")
        with self._lock:
            self._con.execute(
                "INSERT INTO schedule(name, interval_s, next_run_ms, max_runs_per_day, lease_s) VALUES (?,?,?,?,?) "
                "ON CONFLICT(name) DO UPDATE SET interval_s=excluded.interval_s, "
                "max_runs_per_day=excluded.max_runs_per_day, lease_s=excluded.lease_s",
                (name, float(interval_s), first_run_ms if first_run_ms is not None else self._ms(),
                 int(max_runs_per_day), float(lease_s)))

    def acquire(self, name: str) -> str | None:
        """Взять задание под аренду, если оно назначено, не занято и лимит не исчерпан. Иначе None."""
        now, day = self._ms(), self._day()
        with self._lock:
            self._con.execute("BEGIN IMMEDIATE")
            try:
                r = self._con.execute("SELECT * FROM schedule WHERE name=?", (name,)).fetchone()
                if (r is None or not r["enabled"] or r["next_run_ms"] > now
                        or (r["lease_token"] and (r["lease_until_ms"] or 0) > now)):
                    self._con.execute("COMMIT")
                    return None
                runs = r["runs_today"] if r["runs_day"] == day else 0
                if runs >= r["max_runs_per_day"]:
                    self._con.execute("COMMIT")
                    self._event("schedule.skipped", name, {"reason": "суточный лимит запусков"})
                    return None
                tok = uuid.uuid4().hex
                self._con.execute("UPDATE schedule SET lease_token=?, lease_until_ms=?, runs_today=?, runs_day=? "
                                  "WHERE name=?", (tok, now + int(r["lease_s"] * 1000), runs + 1, day, name))
                self._con.execute("COMMIT")
            except BaseException:
                self._con.execute("ROLLBACK")
                raise
        self._event("schedule.fired", name, {"runs_today": runs + 1})
        return tok

    def release(self, name: str, token: str, *, status: str, error: str | None = None) -> bool:
        now = self._ms()
        with self._lock:
            r = self._con.execute("SELECT interval_s, lease_token FROM schedule WHERE name=?", (name,)).fetchone()
            if r is None or r["lease_token"] != token:
                return False                         # аренда истекла и перехвачена — результат не записываем
            self._con.execute("UPDATE schedule SET lease_token=NULL, lease_until_ms=NULL, last_run_ms=?, "
                              "last_status=?, last_error=?, next_run_ms=? WHERE name=?",
                              (now, status, (error or "")[:200] or None, now + int(r["interval_s"] * 1000), name))
        return True

    def run_due(self, jobs: dict) -> dict:
        """Выполнить назначенные задания (`jobs`: имя → функция без аргументов). Ошибка одного не мешает другим."""
        out = {}
        for name, fn in jobs.items():
            tok = self.acquire(name)
            if tok is None:
                continue
            try:
                fn()
                self.release(name, tok, status="ok")
                out[name] = "ok"
            except Exception as e:  # noqa: BLE001
                self.release(name, tok, status="failed", error=type(e).__name__)
                out[name] = "failed"
        return out

    def state(self) -> list[dict]:
        with self._lock:
            rows = [dict(r) for r in self._con.execute("SELECT * FROM schedule ORDER BY name")]
        for r in rows:
            r.pop("lease_token", None)
        return rows

    def _event(self, etype: str, name: str, payload: dict) -> None:
        if self.emit:
            try:
                self.emit(etype, "operations.scheduler", payload={"job": name, **payload})
            except Exception:  # noqa: BLE001
                pass


DEFAULT_JOBS = {  # имя задания = вид workflow: (интервал, лимит запусков в сутки) — в пределах лимитов источников
    "macro_brief": (24 * 3600, 2),         # ежедневный отчёт (+1 повтор): ≤ 4 запроса BLS из 25 в сутки
    "calendar": (12 * 3600, 2),            # календарь: ≤ 2 запроса BLS в сутки
}
