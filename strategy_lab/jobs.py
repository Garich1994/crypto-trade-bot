"""Очередь исследований Strategy Laboratory (Phase 04.1 §9).

SQLite-таблица в базе реестра (`LAB_DB_PATH`). Возможности: постановка с приоритетом, статусы, отмена,
история запусков, повтор после ошибки (ограниченное число попыток), дедупликация одинаковых заданий,
ограничения ресурсов и потолок количества экспериментов. Бесконечной оптимизации нет: сетка параметров
задана стратегией, размер задания ограничен, а число заданий в сутки и всего — потолками.
Платные AI API не используются: исполнитель — локальный процесс `run_study`.

Статусы: queued → running → succeeded | failed; queued → cancelled; running → cancelled (флаг отмены
проверяется между стратегиями — тяжёлый шаг не прерывается посередине); failed → queued (повтор, если
попытки не исчерпаны). Строки не удаляются.
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import time
import traceback
import uuid
from contextlib import contextmanager
from pathlib import Path

from strategy_lab import strategies as sx
from strategy_lab.registry import default_path

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    job_id TEXT PRIMARY KEY, dedup_key TEXT NOT NULL, kind TEXT NOT NULL, params TEXT NOT NULL,
    priority INTEGER NOT NULL DEFAULT 0, status TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
    max_attempts INTEGER NOT NULL DEFAULT 2, requested_by TEXT, created_at REAL NOT NULL, started_at REAL,
    finished_at REAL, cancel_requested INTEGER NOT NULL DEFAULT 0, error TEXT, study_id TEXT, summary TEXT
);
CREATE INDEX IF NOT EXISTS jobs_status ON jobs (status, priority DESC, created_at);
CREATE TABLE IF NOT EXISTS job_runs (
    run_id TEXT PRIMARY KEY, job_id TEXT NOT NULL, attempt INTEGER NOT NULL, started_at REAL NOT NULL,
    finished_at REAL, status TEXT NOT NULL, error TEXT, cpu_sec REAL, wall_sec REAL
);
CREATE TRIGGER IF NOT EXISTS jobs_no_delete BEFORE DELETE ON jobs
    BEGIN SELECT RAISE(ABORT, 'задания не удаляются (история)'); END;
CREATE TRIGGER IF NOT EXISTS job_runs_no_delete BEFORE DELETE ON job_runs
    BEGIN SELECT RAISE(ABORT, 'история запусков не удаляется'); END;
"""

ACTIVE = ("queued", "running")
TIMEFRAMES = ("1h", "4h", "1d")


class QueueError(Exception):
    pass


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, "") or default)
    except ValueError:
        return default


#: Ограничения ресурсов (переменные окружения могут только уменьшить их — см. limits()).
DEFAULT_LIMITS = {"max_symbols": 30, "max_strategies": len(sx.STRATEGIES), "max_days": 3000, "max_n_boot": 2000,
                  "max_jobs_per_day": 20, "max_jobs_total": 500, "max_queued": 10, "max_attempts": 2}


def limits() -> dict:
    out = dict(DEFAULT_LIMITS)
    for k, v in DEFAULT_LIMITS.items():
        out[k] = min(v, _env_int("LAB_" + k.upper(), v))
    return out


def validate(params: dict) -> dict:
    """Проверить и нормализовать параметры исследования (только разрешённые поля и значения)."""
    lim = limits()
    allowed = {"symbols", "tf", "start_ms", "end_ms", "strategies", "in_sample", "fee_rate", "slippage_bps",
               "spread_bps", "seed", "n_boot", "title"}
    extra = set(params) - allowed
    if extra:
        raise QueueError(f"недопустимые поля: {', '.join(sorted(extra))}")
    syms = [str(s).upper() for s in params.get("symbols") or []]
    if not syms or len(syms) > lim["max_symbols"] or not all(s.isalnum() and s.endswith("USDT") for s in syms):
        raise QueueError(f"symbols: 1–{lim['max_symbols']} USDT-пар")
    tf = params.get("tf")
    if tf not in TIMEFRAMES:
        raise QueueError(f"tf: один из {', '.join(TIMEFRAMES)}")
    strategies = params.get("strategies") or list(sx.STRATEGIES)
    unknown = [s for s in strategies if s not in sx.STRATEGIES]
    if unknown or len(strategies) > lim["max_strategies"]:
        raise QueueError(f"strategies: неизвестные {unknown}" if unknown else "слишком много стратегий")
    start, end = int(params["start_ms"]), int(params["end_ms"])
    if not 0 < start < end or (end - start) / 86_400_000 > lim["max_days"]:
        raise QueueError(f"период: 0 < start < end, не длиннее {lim['max_days']} суток")
    n_boot = int(params.get("n_boot", 2000))
    if not 0 <= n_boot <= lim["max_n_boot"]:
        raise QueueError(f"n_boot: 0–{lim['max_n_boot']}")
    ins = float(params.get("in_sample", 0.7))
    if not 0.3 <= ins <= 0.9:
        raise QueueError("in_sample: 0,3–0,9")
    fee, slip, spread = (float(params.get(k, d)) for k, d in (("fee_rate", 0.001), ("slippage_bps", 5.0),
                                                                ("spread_bps", 0.0)))
    if not (0 <= fee <= 0.01 and 0 <= slip <= 100 and 0 <= spread <= 200):
        raise QueueError("издержки вне допустимого диапазона")
    return {"symbols": sorted(set(syms)), "tf": tf, "start_ms": start, "end_ms": end,
            "strategies": sorted(strategies), "in_sample": ins, "fee_rate": fee, "slippage_bps": slip,
            "spread_bps": spread, "seed": int(params.get("seed", 19)), "n_boot": n_boot,
            "title": str(params.get("title", ""))[:120]}


class JobQueue:
    def __init__(self, path: str | Path | None = None):
        self.path = Path(path) if path else default_path()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._db() as con:
            con.executescript(SCHEMA)

    @contextmanager
    def _db(self):
        con = sqlite3.connect(self.path, timeout=30)
        con.row_factory = sqlite3.Row
        try:
            with con:
                yield con
        finally:
            con.close()

    @staticmethod
    def _row(r) -> dict:
        d = dict(r)
        d["params"] = json.loads(d["params"])
        d["summary"] = json.loads(d["summary"]) if d.get("summary") else None
        return d

    # ---------------------------------------------------------------- постановка
    def submit(self, params: dict, *, priority: int = 0, requested_by: str = "owner", kind: str = "study") -> dict:
        p = validate(params)
        key = hashlib.sha256(json.dumps({k: v for k, v in p.items() if k != "title"}, sort_keys=True)
                             .encode()).hexdigest()[:24]
        lim = limits()
        now = time.time()
        with self._db() as con:
            dup = con.execute("SELECT * FROM jobs WHERE dedup_key=? AND status IN ('queued','running','succeeded')",
                              (key,)).fetchone()
            if dup:
                return {**self._row(dup), "deduplicated": True}
            queued = con.execute("SELECT COUNT(*) FROM jobs WHERE status IN ('queued','running')").fetchone()[0]
            day = con.execute("SELECT COUNT(*) FROM jobs WHERE created_at > ?", (now - 86_400,)).fetchone()[0]
            total = con.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
            if queued >= lim["max_queued"]:
                raise QueueError(f"в очереди уже {queued} заданий (предел {lim['max_queued']})")
            if day >= lim["max_jobs_per_day"]:
                raise QueueError(f"предел заданий в сутки ({lim['max_jobs_per_day']}) исчерпан")
            if total >= lim["max_jobs_total"]:
                raise QueueError(f"общий предел экспериментов ({lim['max_jobs_total']}) исчерпан")
            jid = "jb_" + uuid.uuid4().hex[:16]
            con.execute("INSERT INTO jobs (job_id, dedup_key, kind, params, priority, status, max_attempts, "
                        "requested_by, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                        (jid, key, kind, json.dumps(p, sort_keys=True), int(max(-10, min(10, priority))), "queued",
                         lim["max_attempts"], requested_by, now))
        return {**self.get(jid), "deduplicated": False}

    def get(self, job_id: str) -> dict | None:
        with self._db() as con:
            r = con.execute("SELECT * FROM jobs WHERE job_id=?", (job_id,)).fetchone()
        return self._row(r) if r else None

    def list(self, limit: int = 50, status: str | None = None) -> list[dict]:
        q, a = "SELECT * FROM jobs", []
        if status:
            q, a = q + " WHERE status=?", [status]
        with self._db() as con:
            rows = con.execute(q + " ORDER BY created_at DESC LIMIT ?", a + [int(limit)]).fetchall()
        return [self._row(r) for r in rows]

    def runs(self, job_id: str) -> list[dict]:
        with self._db() as con:
            return [dict(r) for r in con.execute("SELECT * FROM job_runs WHERE job_id=? ORDER BY started_at",
                                                 (job_id,))]

    def set_priority(self, job_id: str, priority: int) -> None:
        with self._db() as con:
            cur = con.execute("UPDATE jobs SET priority=? WHERE job_id=? AND status='queued'",
                              (int(max(-10, min(10, priority))), job_id))
        if cur.rowcount != 1:
            raise QueueError("приоритет меняется только у задания в очереди")

    def cancel(self, job_id: str) -> str:
        with self._db() as con:
            r = con.execute("SELECT status FROM jobs WHERE job_id=?", (job_id,)).fetchone()
            if not r:
                raise QueueError("задание не найдено")
            if r[0] == "queued":
                con.execute("UPDATE jobs SET status='cancelled', finished_at=? WHERE job_id=?", (time.time(), job_id))
                return "cancelled"
            if r[0] == "running":
                con.execute("UPDATE jobs SET cancel_requested=1 WHERE job_id=?", (job_id,))
                return "cancel_requested"
        raise QueueError(f"задание уже завершено ({r[0]})")

    def retry(self, job_id: str) -> None:
        with self._db() as con:
            cur = con.execute("UPDATE jobs SET status='queued', error=NULL WHERE job_id=? AND status='failed' AND "
                              "attempts < max_attempts", (job_id,))
        if cur.rowcount != 1:
            raise QueueError("повтор возможен только для упавшего задания с оставшимися попытками")

    # ---------------------------------------------------------------- исполнение
    def _claim(self) -> dict | None:
        with self._db() as con:
            if con.execute("SELECT COUNT(*) FROM jobs WHERE status='running'").fetchone()[0]:
                return None                                 # одно задание за раз (CPU/RAM сервера)
            r = con.execute("SELECT * FROM jobs WHERE status='queued' ORDER BY priority DESC, created_at "
                            "LIMIT 1").fetchone()
            if not r:
                return None
            con.execute("UPDATE jobs SET status='running', started_at=?, attempts=attempts+1 WHERE job_id=? AND "
                        "status='queued'", (time.time(), r["job_id"]))
        return self.get(r["job_id"])

    def is_cancelled(self, job_id: str) -> bool:
        with self._db() as con:
            r = con.execute("SELECT cancel_requested FROM jobs WHERE job_id=?", (job_id,)).fetchone()
        return bool(r and r[0])

    def run_next(self, runner) -> dict | None:
        """Взять одно задание и выполнить `runner(params, should_cancel) -> report`. Возвращает итог задания."""
        job = self._claim()
        if job is None:
            return None
        rid = "jr_" + uuid.uuid4().hex[:16]
        t0, c0 = time.time(), time.process_time()
        with self._db() as con:
            con.execute("INSERT INTO job_runs (run_id, job_id, attempt, started_at, status) VALUES (?,?,?,?,?)",
                        (rid, job["job_id"], job["attempts"], t0, "running"))
        status, err, study_id, summary = "succeeded", None, None, None
        try:
            rep = runner(job["params"], lambda: self.is_cancelled(job["job_id"]))
            study_id, summary = rep.get("study_id"), rep.get("summary")
            if rep.get("cancelled"):
                status = "cancelled"
        except Exception as exc:  # noqa: BLE001 — ошибка задания фиксируется, очередь продолжает работу
            status, err = "failed", f"{type(exc).__name__}: {exc}"[:500]
            traceback.print_exc()
        t1 = time.time()
        with self._db() as con:
            con.execute("UPDATE job_runs SET finished_at=?, status=?, error=?, cpu_sec=?, wall_sec=? WHERE run_id=?",
                        (t1, status, err, round(time.process_time() - c0, 2), round(t1 - t0, 2), rid))
            con.execute("UPDATE jobs SET status=?, finished_at=?, error=?, study_id=?, summary=? WHERE job_id=?",
                        (status, t1, err, study_id, json.dumps(summary) if summary else None, job["job_id"]))
        return self.get(job["job_id"])


def study_runner(store, registry, bus=None):
    """Исполнитель по умолчанию: run_study на хранилище истории; отмена проверяется перед стартом."""
    from strategy_lab.lab import run_study
    from strategy_lab.simulator import Costs

    def run(p: dict, should_cancel) -> dict:
        if should_cancel():
            return {"cancelled": True}
        kw = {} if bus is None else {"bus": bus}
        return run_study(store, symbols=p["symbols"], tf=p["tf"], start_ms=p["start_ms"], end_ms=p["end_ms"],
                         as_of_ms=p["end_ms"], strategies=p["strategies"], in_sample=p["in_sample"],
                         costs=Costs(p["fee_rate"], p["slippage_bps"], p["spread_bps"]), seed=p["seed"],
                         n_boot=p["n_boot"], registry=registry, title=p["title"], **kw)
    return run
