"""Реестр исследований и гипотез (SQLite, отдельный файл `data/strategy_lab.db`, `LAB_DB_PATH`).

Защита от подгонки встроена в схему:
- параметры гипотезы фиксируются ДО проверки на отложенной выборке (OOS); изменить их нельзя (триггер);
- OOS-прогон для гипотезы записывается один раз (уникальный ключ); новые параметры = новая гипотеза,
  она включается в семейство множественного тестирования;
- все конфигурации, перебранные in-sample, сохраняются (размер перебора виден в отчёте);
- прогоны и перебор не удаляются и не изменяются (триггеры), статус меняется только по разрешённым переходам.
"""
from __future__ import annotations

import json
import os
import sqlite3
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent

STATUSES = ("registered", "insufficient_is", "confirmed_oos", "not_confirmed", "insufficient_sample")
_TRANSITIONS = {"registered": {"confirmed_oos", "not_confirmed", "insufficient_sample"}}

SCHEMA = """
CREATE TABLE IF NOT EXISTS studies (
    study_id TEXT PRIMARY KEY, created_at REAL NOT NULL, title TEXT, tf TEXT NOT NULL,
    source TEXT NOT NULL, market TEXT NOT NULL, symbols TEXT NOT NULL, split TEXT NOT NULL,
    config TEXT NOT NULL, datasets TEXT NOT NULL, code_version TEXT, report TEXT, result_sha TEXT
);
CREATE TABLE IF NOT EXISTS is_grid (
    study_id TEXT NOT NULL, strategy TEXT NOT NULL, strategy_version TEXT NOT NULL, params TEXT NOT NULL,
    metrics TEXT NOT NULL, PRIMARY KEY (study_id, strategy, params)
);
CREATE TABLE IF NOT EXISTS hypotheses (
    hypothesis_id TEXT PRIMARY KEY, study_id TEXT NOT NULL, strategy TEXT NOT NULL,
    strategy_version TEXT NOT NULL, code_hash TEXT NOT NULL, params TEXT NOT NULL, status TEXT NOT NULL,
    selection TEXT, created_at REAL NOT NULL, updated_at REAL NOT NULL, note TEXT
);
CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY, hypothesis_id TEXT NOT NULL, segment TEXT NOT NULL, seed INTEGER NOT NULL,
    datasets TEXT NOT NULL, metrics TEXT NOT NULL, trades_sha TEXT NOT NULL, created_at REAL NOT NULL,
    UNIQUE (hypothesis_id, segment)
);
CREATE TRIGGER IF NOT EXISTS hyp_params_frozen BEFORE UPDATE OF params, strategy, strategy_version, code_hash,
    study_id ON hypotheses BEGIN SELECT RAISE(ABORT, 'параметры гипотезы зафиксированы'); END;
CREATE TRIGGER IF NOT EXISTS runs_no_update BEFORE UPDATE ON runs
    BEGIN SELECT RAISE(ABORT, 'прогон неизменяем'); END;
CREATE TRIGGER IF NOT EXISTS runs_no_delete BEFORE DELETE ON runs
    BEGIN SELECT RAISE(ABORT, 'прогон неизменяем'); END;
CREATE TRIGGER IF NOT EXISTS grid_no_update BEFORE UPDATE ON is_grid
    BEGIN SELECT RAISE(ABORT, 'перебор неизменяем'); END;
CREATE TRIGGER IF NOT EXISTS grid_no_delete BEFORE DELETE ON is_grid
    BEGIN SELECT RAISE(ABORT, 'перебор неизменяем'); END;
"""


class RegistryError(Exception):
    pass


def default_path() -> Path:
    env = os.environ.get("LAB_DB_PATH", "").strip()
    return Path(env) if env else _ROOT / "data" / "strategy_lab.db"


def _j(v) -> str:
    return json.dumps(v, ensure_ascii=False, sort_keys=True, default=str)


class Registry:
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

    # ---------------------------------------------------------------- исследования
    def create_study(self, *, title: str, tf: str, source: str, market: str, symbols: list[str], split: dict,
                     config: dict, datasets: list[dict], code_version: str | None) -> str:
        sid = "st_" + uuid.uuid4().hex[:16]
        with self._db() as con:
            con.execute("INSERT INTO studies (study_id, created_at, title, tf, source, market, symbols, split, "
                        "config, datasets, code_version) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                        (sid, time.time(), title, tf, source, market, _j(symbols), _j(split), _j(config),
                         _j(datasets), code_version))
        return sid

    def finish_study(self, study_id: str, report: dict, result_sha: str) -> None:
        with self._db() as con:
            cur = con.execute("UPDATE studies SET report=?, result_sha=? WHERE study_id=? AND report IS NULL",
                              (_j(report), result_sha, study_id))
            if cur.rowcount != 1:
                raise RegistryError("отчёт исследования уже записан или исследование не найдено")

    def study(self, study_id: str) -> dict | None:
        with self._db() as con:
            r = con.execute("SELECT * FROM studies WHERE study_id=?", (study_id,)).fetchone()
        if not r:
            return None
        d = dict(r)
        for k in ("symbols", "split", "config", "datasets", "report"):
            if d.get(k):
                d[k] = json.loads(d[k])
        return d

    def studies(self, limit: int = 50) -> list[dict]:
        with self._db() as con:
            rows = con.execute("SELECT study_id, created_at, title, tf, symbols, result_sha FROM studies "
                               "ORDER BY created_at DESC LIMIT ?", (int(limit),)).fetchall()
        return [dict(r) for r in rows]

    # ---------------------------------------------------------------- перебор in-sample
    def record_grid(self, study_id: str, strategy: str, version: str, params: dict, metrics: dict) -> None:
        with self._db() as con:
            con.execute("INSERT INTO is_grid VALUES (?,?,?,?,?)",
                        (study_id, strategy, version, _j(params), _j(metrics)))

    def grid(self, study_id: str, strategy: str | None = None) -> list[dict]:
        q, a = "SELECT * FROM is_grid WHERE study_id=?", [study_id]
        if strategy:
            q, a = q + " AND strategy=?", a + [strategy]
        with self._db() as con:
            rows = con.execute(q, a).fetchall()
        return [{**dict(r), "params": json.loads(r["params"]), "metrics": json.loads(r["metrics"])} for r in rows]

    # ---------------------------------------------------------------- гипотезы
    def register(self, study_id: str, strategy: str, version: str, code_hash: str, params: dict,
                 selection: dict | None = None, status: str = "registered", note: str | None = None) -> str:
        if status not in ("registered", "insufficient_is"):
            raise RegistryError(f"недопустимый начальный статус {status}")
        hid = "hy_" + uuid.uuid4().hex[:16]
        now = time.time()
        with self._db() as con:
            con.execute("INSERT INTO hypotheses VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                        (hid, study_id, strategy, version, code_hash, _j(params), status, _j(selection or {}),
                         now, now, note))
        return hid

    def hypothesis(self, hid: str) -> dict | None:
        with self._db() as con:
            r = con.execute("SELECT * FROM hypotheses WHERE hypothesis_id=?", (hid,)).fetchone()
        if not r:
            return None
        return {**dict(r), "params": json.loads(r["params"]), "selection": json.loads(r["selection"] or "{}")}

    def hypotheses(self, study_id: str | None = None) -> list[dict]:
        q, a = "SELECT hypothesis_id FROM hypotheses", []
        if study_id:
            q, a = q + " WHERE study_id=?", [study_id]
        with self._db() as con:
            ids = [r[0] for r in con.execute(q + " ORDER BY created_at", a)]
        return [self.hypothesis(i) for i in ids]

    def set_status(self, hid: str, status: str, note: str | None = None) -> None:
        h = self.hypothesis(hid)
        if h is None:
            raise RegistryError("гипотеза не найдена")
        if status not in _TRANSITIONS.get(h["status"], set()):
            raise RegistryError(f"переход {h['status']} → {status} запрещён")
        with self._db() as con:
            con.execute("UPDATE hypotheses SET status=?, note=COALESCE(?, note), updated_at=? WHERE hypothesis_id=?",
                        (status, note, time.time(), hid))

    # ---------------------------------------------------------------- прогоны
    def record_run(self, hid: str, segment: str, seed: int, datasets: list[dict], metrics: dict,
                   trades_sha: str) -> str:
        h = self.hypothesis(hid)
        if h is None:
            raise RegistryError("гипотеза не найдена")
        if segment == "oos" and h["status"] != "registered":
            raise RegistryError("OOS-проверка возможна только для зарегистрированной гипотезы")
        rid = "rn_" + uuid.uuid4().hex[:16]
        try:
            with self._db() as con:
                con.execute("INSERT INTO runs VALUES (?,?,?,?,?,?,?,?)",
                            (rid, hid, segment, int(seed), _j(datasets), _j(metrics), trades_sha, time.time()))
        except sqlite3.IntegrityError:
            raise RegistryError(f"прогон {segment} для гипотезы {hid} уже записан — повтор запрещён") from None
        return rid

    def runs(self, hid: str) -> list[dict]:
        with self._db() as con:
            rows = con.execute("SELECT * FROM runs WHERE hypothesis_id=? ORDER BY created_at", (hid,)).fetchall()
        return [{**dict(r), "metrics": json.loads(r["metrics"]), "datasets": json.loads(r["datasets"])}
                for r in rows]

    def summary(self) -> dict:
        """Метрики этапа: сколько гипотез прошло OOS и доля отвергнутых."""
        with self._db() as con:
            rows = con.execute("SELECT status, COUNT(*) FROM hypotheses GROUP BY status").fetchall()
        by = {r[0]: r[1] for r in rows}
        tested = sum(by.get(s, 0) for s in ("confirmed_oos", "not_confirmed", "insufficient_sample"))
        return {"by_status": by, "tested_oos": tested, "confirmed_oos": by.get("confirmed_oos", 0),
                "rejected_share": (round(1 - by.get("confirmed_oos", 0) / tested, 4) if tested else None)}
