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

STATUSES = ("registered", "insufficient_is", "confirmed_oos", "not_confirmed", "insufficient_sample",
            "oos_reused")
#: oos_reused (Phase 04.1): отложенный период уже использовался — проверка не независимая, только разведка.
_TRANSITIONS = {"registered": {"confirmed_oos", "not_confirmed", "insufficient_sample", "oos_reused"}}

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
CREATE TRIGGER IF NOT EXISTS hyp_no_delete BEFORE DELETE ON hypotheses
    BEGIN SELECT RAISE(ABORT, 'гипотезы не удаляются (отрицательные результаты сохраняются)'); END;
CREATE TRIGGER IF NOT EXISTS studies_no_delete BEFORE DELETE ON studies
    BEGIN SELECT RAISE(ABORT, 'исследования не удаляются'); END;

-- Phase 04.1: глобальный журнал использованных периодов (защита отложенных данных от повторного использования)
CREATE TABLE IF NOT EXISTS period_usage (
    usage_id TEXT PRIMARY KEY, study_id TEXT, hypothesis_id TEXT, source TEXT NOT NULL, market TEXT NOT NULL,
    symbol TEXT NOT NULL, tf TEXT NOT NULL, segment TEXT NOT NULL, start_ms INTEGER NOT NULL,
    end_ms INTEGER NOT NULL, note TEXT, created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS period_usage_sym ON period_usage (source, market, symbol, tf);
CREATE TRIGGER IF NOT EXISTS usage_no_update BEFORE UPDATE ON period_usage
    BEGIN SELECT RAISE(ABORT, 'журнал периодов неизменяем'); END;
CREATE TRIGGER IF NOT EXISTS usage_no_delete BEFORE DELETE ON period_usage
    BEGIN SELECT RAISE(ABORT, 'журнал периодов неизменяем'); END;
-- проверки вне этого реестра (например, Phase 04 в другой базе) — входят в глобальное семейство
CREATE TABLE IF NOT EXISTS external_tests (
    ext_id TEXT PRIMARY KEY, oos_tests INTEGER NOT NULL, note TEXT NOT NULL, created_at REAL NOT NULL
);
CREATE TRIGGER IF NOT EXISTS ext_no_change BEFORE UPDATE ON external_tests
    BEGIN SELECT RAISE(ABORT, 'журнал неизменяем'); END;
CREATE TRIGGER IF NOT EXISTS ext_no_delete BEFORE DELETE ON external_tests
    BEGIN SELECT RAISE(ABORT, 'журнал неизменяем'); END;

-- Phase 04.1: жизненный цикл стратегии (версии) и ОТДЕЛЬНОЕ право торговли
CREATE TABLE IF NOT EXISTS lifecycle (
    strategy TEXT NOT NULL, version TEXT NOT NULL, status TEXT NOT NULL, updated_at REAL NOT NULL,
    PRIMARY KEY (strategy, version)
);
CREATE TABLE IF NOT EXISTS lifecycle_log (
    log_id TEXT PRIMARY KEY, strategy TEXT NOT NULL, version TEXT NOT NULL, from_status TEXT,
    to_status TEXT NOT NULL, actor TEXT NOT NULL, reason TEXT, ref TEXT, created_at REAL NOT NULL
);
CREATE TRIGGER IF NOT EXISTS lclog_no_update BEFORE UPDATE ON lifecycle_log
    BEGIN SELECT RAISE(ABORT, 'журнал жизненного цикла неизменяем'); END;
CREATE TRIGGER IF NOT EXISTS lclog_no_delete BEFORE DELETE ON lifecycle_log
    BEGIN SELECT RAISE(ABORT, 'журнал жизненного цикла неизменяем'); END;
-- QUANT INTELLIGENCE (P1): исследовательские серии, учёт ВСЕХ испытаний (включая неизвестные прошлые — нижней
-- границей), каталог гипотез = база знаний (до тестирования; отклонённые не повторяются без обоснования)
CREATE TABLE IF NOT EXISTS research_series (
    series_id TEXT PRIMARY KEY, title TEXT NOT NULL, rationale TEXT NOT NULL, parent_id TEXT, created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS study_series (study_id TEXT PRIMARY KEY, series_id TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS trial_ledger (
    entry_id TEXT PRIMARY KEY, kind TEXT NOT NULL, trials_lower_bound INTEGER NOT NULL, oos_opened INTEGER NOT NULL,
    note TEXT NOT NULL, created_at REAL NOT NULL
);
CREATE TRIGGER IF NOT EXISTS trial_ledger_no_update BEFORE UPDATE ON trial_ledger
    BEGIN SELECT RAISE(ABORT, 'учёт испытаний неизменяем'); END;
CREATE TRIGGER IF NOT EXISTS trial_ledger_no_delete BEFORE DELETE ON trial_ledger
    BEGIN SELECT RAISE(ABORT, 'учёт испытаний неизменяем'); END;
CREATE TABLE IF NOT EXISTS hypothesis_catalog (
    hyp_key TEXT PRIMARY KEY, family TEXT NOT NULL, tf TEXT NOT NULL, rationale TEXT NOT NULL, status TEXT NOT NULL,
    source TEXT NOT NULL, study_id TEXT, note TEXT, created_at REAL NOT NULL, updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS catalog_log (
    log_id TEXT PRIMARY KEY, hyp_key TEXT NOT NULL, from_status TEXT, to_status TEXT NOT NULL, actor TEXT NOT NULL,
    reason TEXT, created_at REAL NOT NULL
);
CREATE TRIGGER IF NOT EXISTS catalog_log_no_update BEFORE UPDATE ON catalog_log
    BEGIN SELECT RAISE(ABORT, 'журнал каталога неизменяем'); END;
CREATE TRIGGER IF NOT EXISTS catalog_log_no_delete BEFORE DELETE ON catalog_log
    BEGIN SELECT RAISE(ABORT, 'журнал каталога неизменяем'); END;
CREATE TRIGGER IF NOT EXISTS catalog_no_delete BEFORE DELETE ON hypothesis_catalog
    BEGIN SELECT RAISE(ABORT, 'гипотезы каталога не удаляются'); END;

CREATE TABLE IF NOT EXISTS trading_permission (
    strategy TEXT NOT NULL, version TEXT NOT NULL, mode TEXT NOT NULL, granted_by TEXT, granted_at REAL,
    note TEXT, PRIMARY KEY (strategy, version)
);
"""

#: Жизненный цикл (Phase 04.1 §6). Статус гипотезы НЕ даёт права торговли (отдельная таблица).
LIFECYCLE = ("draft", "research", "backtesting", "validation", "paper_trading", "review", "approved",
             "rejected", "disabled")
LC_TRANSITIONS = {
    "draft": {"research", "disabled"},
    "research": {"backtesting", "rejected", "disabled"},
    "backtesting": {"validation", "research", "rejected", "disabled"},
    "validation": {"paper_trading", "research", "rejected", "disabled"},
    "paper_trading": {"review", "disabled"},
    "review": {"approved", "rejected", "disabled"},
    "approved": {"disabled"},
    "rejected": {"research"},           # повторное исследование НОВОЙ версией; история не удаляется
    "disabled": {"research"},
}
#: Переходы, которые программа НЕ может сделать сама — только владелец вручную.
OWNER_ONLY = {"paper_trading", "review", "approved"}
PERMISSION_MODES = ("none", "paper")    # live в Phase 04.1 не предусмотрен вовсе


class RegistryError(Exception):
    pass


def _overlap(a0: int, a1: int, b0: int, b1: int) -> bool:
    return a0 < b1 and b0 < a1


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
            cols = {r[1] for r in con.execute("PRAGMA table_info(studies)")}
            if "methodology_version" not in cols:        # исследования v1 сохраняются как есть
                con.execute("ALTER TABLE studies ADD COLUMN methodology_version TEXT DEFAULT '1'")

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
                     config: dict, datasets: list[dict], code_version: str | None,
                     methodology_version: str = "1") -> str:
        sid = "st_" + uuid.uuid4().hex[:16]
        with self._db() as con:
            con.execute("INSERT INTO studies (study_id, created_at, title, tf, source, market, symbols, split, "
                        "config, datasets, code_version, methodology_version) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                        (sid, time.time(), title, tf, source, market, _j(symbols), _j(split), _j(config),
                         _j(datasets), code_version, methodology_version))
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
            rows = con.execute("SELECT study_id, created_at, title, tf, symbols, result_sha, methodology_version "
                               "FROM studies "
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
        tested = sum(by.get(s, 0) for s in ("confirmed_oos", "not_confirmed", "insufficient_sample", "oos_reused"))
        return {"by_status": by, "tested_oos": tested, "confirmed_oos": by.get("confirmed_oos", 0),
                "rejected_share": (round(1 - by.get("confirmed_oos", 0) / tested, 4) if tested else None)}


    # ---------------------------------------------------------------- Phase 04.1: журнал периодов
    def record_usage(self, *, source: str, market: str, symbol: str, tf: str, segment: str, start_ms: int,
                     end_ms: int, study_id: str | None = None, hypothesis_id: str | None = None,
                     note: str | None = None) -> str:
        uid = "pu_" + uuid.uuid4().hex[:16]
        with self._db() as con:
            con.execute("INSERT INTO period_usage VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                        (uid, study_id, hypothesis_id, source, market, symbol.upper(), tf, segment, int(start_ms),
                         int(end_ms), note, time.time()))
        return uid

    def usage(self, source: str | None = None, symbol: str | None = None) -> list[dict]:
        q, a = "SELECT * FROM period_usage WHERE 1=1", []
        if source:
            q, a = q + " AND source=?", a + [source]
        if symbol:
            q, a = q + " AND symbol=?", a + [symbol.upper()]
        with self._db() as con:
            return [dict(r) for r in con.execute(q + " ORDER BY created_at", a)]

    def overlaps(self, *, source: str, market: str, symbols: list[str], start_ms: int, end_ms: int) -> list[dict]:
        """Записи журнала, пересекающиеся с [start, end) по этим инструментам (ЛЮБОЙ таймфрейм и сегмент:
        увиденные однажды данные — уже не независимая проверка, даже на другом таймфрейме)."""
        out = []
        syms = {s.upper() for s in symbols}
        with self._db() as con:
            for r in con.execute("SELECT * FROM period_usage WHERE source=? AND market=?", (source, market)):
                if r["symbol"] in syms and _overlap(start_ms, end_ms, r["start_ms"], r["end_ms"]):
                    out.append(dict(r))
        return out

    def record_external_tests(self, oos_tests: int, note: str) -> str:
        eid = "ex_" + uuid.uuid4().hex[:16]
        with self._db() as con:
            con.execute("INSERT INTO external_tests VALUES (?,?,?,?)", (eid, int(oos_tests), note, time.time()))
        return eid

    def global_family_size(self) -> int:
        """Сколько OOS-проверок выполнено за всю историю лаборатории (включая внешние)."""
        with self._db() as con:
            n = con.execute("SELECT COUNT(*) FROM runs WHERE segment='oos'").fetchone()[0]
            ext = con.execute("SELECT COALESCE(SUM(oos_tests), 0) FROM external_tests").fetchone()[0]
        return int(n) + int(ext)

    # ---------------------------------------------------------------- QUANT P1: серии, учёт испытаний, каталог
    CATALOG_STATUSES = ("proposed", "registered", "tested", "rejected", "promising", "blocked_data", "retired")

    def create_series(self, title: str, rationale: str, parent_id: str | None = None) -> str:
        sid = "se_" + uuid.uuid4().hex[:16]
        with self._db() as con:
            con.execute("INSERT INTO research_series VALUES (?,?,?,?,?)", (sid, title, rationale, parent_id, time.time()))
        return sid

    def link_study(self, study_id: str, series_id: str) -> None:
        with self._db() as con:
            con.execute("INSERT OR REPLACE INTO study_series VALUES (?,?)", (study_id, series_id))

    def series(self) -> list[dict]:
        with self._db() as con:
            rows = [dict(r) for r in con.execute("SELECT * FROM research_series ORDER BY created_at")]
            for r in rows:
                r["studies"] = [x[0] for x in con.execute("SELECT study_id FROM study_series WHERE series_id=?",
                                                          (r["series_id"],))]
        return rows

    def record_trials(self, kind: str, trials_lower_bound: int, note: str, *, oos_opened: int = 0) -> str:
        """Испытания вне реестра: временные (scratch) прогоны, прошлые исследования без журнала. Неизвестное
        число записывается НИЖНЕЙ границей с пояснением — не нулём."""
        eid = "tl_" + uuid.uuid4().hex[:16]
        with self._db() as con:
            con.execute("INSERT INTO trial_ledger VALUES (?,?,?,?,?,?)",
                        (eid, kind, int(trials_lower_bound), int(oos_opened), note, time.time()))
        return eid

    def trial_ledger(self) -> list[dict]:
        with self._db() as con:
            return [dict(r) for r in con.execute("SELECT * FROM trial_ledger ORDER BY created_at")]

    def total_trials(self) -> dict:
        """Все испытания: точки сеток in-sample в реестре + испытания вне реестра (нижняя граница)."""
        with self._db() as con:
            grid = con.execute("SELECT COUNT(*) FROM is_grid").fetchone()[0]
            studies = con.execute("SELECT COUNT(*) FROM studies").fetchone()[0]
            oos = con.execute("SELECT COUNT(*) FROM runs WHERE segment='oos'").fetchone()[0]
            ext = con.execute("SELECT COALESCE(SUM(oos_tests), 0) FROM external_tests").fetchone()[0]
            led = con.execute("SELECT COALESCE(SUM(trials_lower_bound), 0), COALESCE(SUM(oos_opened), 0) "
                              "FROM trial_ledger").fetchone()
        return {"studies": int(studies), "is_grid_trials": int(grid), "oos_tests": int(oos),
                "external_oos_tests": int(ext), "outside_registry_lower_bound": int(led[0]),
                "outside_registry_oos": int(led[1]), "total_trials_lower_bound": int(grid) + int(led[0])}

    def catalog_upsert(self, hyp_key: str, *, family: str, tf: str, rationale: str, status: str, source: str,
                       actor: str, reason: str = "", study_id: str | None = None, note: str | None = None) -> None:
        if status not in self.CATALOG_STATUSES:
            raise RegistryError(f"неизвестный статус каталога {status}")
        now = time.time()
        with self._db() as con:
            r = con.execute("SELECT status FROM hypothesis_catalog WHERE hyp_key=?", (hyp_key,)).fetchone()
            prev = r[0] if r else None
            if r is None:
                con.execute("INSERT INTO hypothesis_catalog VALUES (?,?,?,?,?,?,?,?,?,?)",
                            (hyp_key, family, tf, rationale, status, source, study_id, note, now, now))
            else:
                con.execute("UPDATE hypothesis_catalog SET status=?, study_id=COALESCE(?, study_id), "
                            "note=COALESCE(?, note), updated_at=? WHERE hyp_key=?",
                            (status, study_id, note, now, hyp_key))
            if prev != status:
                con.execute("INSERT INTO catalog_log VALUES (?,?,?,?,?,?,?)",
                            ("cl_" + uuid.uuid4().hex[:16], hyp_key, prev, status, actor, reason, now))

    def catalog(self, status: str | None = None) -> list[dict]:
        q, a = "SELECT * FROM hypothesis_catalog", []
        if status:
            q, a = q + " WHERE status=?", [status]
        with self._db() as con:
            return [dict(r) for r in con.execute(q + " ORDER BY created_at", a)]

    def catalog_item(self, hyp_key: str) -> dict | None:
        with self._db() as con:
            r = con.execute("SELECT * FROM hypothesis_catalog WHERE hyp_key=?", (hyp_key,)).fetchone()
        return dict(r) if r else None

    def prior_studies(self, family: str, tf: str, source: str | None = None) -> list[dict]:
        """База знаний: прошлые исследования семейства на таймфрейме (решение, причины, гипотеза)."""
        out = []
        with self._db() as con:
            for r in con.execute("SELECT study_id, tf, source, config, report, created_at FROM studies WHERE tf=? "
                                 "ORDER BY created_at", (tf,)):
                cfg = json.loads(r["config"] or "{}")
                if cfg.get("family") != family or (source and r["source"] != source):
                    continue
                rep = json.loads(r["report"] or "{}")
                out.append({"study_id": r["study_id"], "created_at": r["created_at"],
                            "decision": rep.get("status") or rep.get("decision"), "reasons": rep.get("reasons"),
                            "hypothesis_id": rep.get("hypothesis_id")})
        return out

    # ---------------------------------------------------------------- Phase 04.1: жизненный цикл
    def lifecycle_status(self, strategy: str, version: str) -> str:
        with self._db() as con:
            r = con.execute("SELECT status FROM lifecycle WHERE strategy=? AND version=?",
                            (strategy, version)).fetchone()
        return r[0] if r else "draft"

    def transition(self, strategy: str, version: str, to: str, *, actor: str, reason: str = "",
                   ref: str | None = None) -> None:
        if to not in LIFECYCLE:
            raise RegistryError(f"неизвестный статус {to}")
        cur = self.lifecycle_status(strategy, version)
        if to == cur:
            return
        if to not in LC_TRANSITIONS.get(cur, set()):
            raise RegistryError(f"переход {cur} → {to} запрещён")
        if to in OWNER_ONLY and actor != "owner":
            raise RegistryError(f"переход в {to} выполняет только владелец вручную (не программа)")
        now = time.time()
        with self._db() as con:
            con.execute("INSERT INTO lifecycle VALUES (?,?,?,?) ON CONFLICT(strategy, version) DO UPDATE SET "
                        "status=excluded.status, updated_at=excluded.updated_at", (strategy, version, to, now))
            con.execute("INSERT INTO lifecycle_log VALUES (?,?,?,?,?,?,?,?,?)",
                        ("lc_" + uuid.uuid4().hex[:16], strategy, version, cur, to, actor, reason, ref, now))

    def lifecycle_log(self, strategy: str | None = None) -> list[dict]:
        q, a = "SELECT * FROM lifecycle_log", []
        if strategy:
            q, a = q + " WHERE strategy=?", [strategy]
        with self._db() as con:
            return [dict(r) for r in con.execute(q + " ORDER BY created_at", a)]

    def trading_permission(self, strategy: str, version: str) -> str:
        with self._db() as con:
            r = con.execute("SELECT mode FROM trading_permission WHERE strategy=? AND version=?",
                            (strategy, version)).fetchone()
        return r[0] if r else "none"

    def set_trading_permission(self, strategy: str, version: str, mode: str, *, actor: str, note: str = "") -> None:
        """Право торговли — отдельно от статуса гипотезы. Только владелец, только «paper» и только для
        стратегии в статусе paper_trading/approved. Live в Phase 04.1 не предусмотрен вовсе."""
        if actor != "owner":
            raise RegistryError("право торговли выдаёт только владелец")
        if mode not in PERMISSION_MODES:
            raise RegistryError(f"режим {mode} недоступен (live не предусмотрен)")
        if mode != "none" and self.lifecycle_status(strategy, version) not in ("paper_trading", "approved"):
            raise RegistryError("право paper — только для стратегии в статусе paper_trading или approved")
        with self._db() as con:
            con.execute("INSERT INTO trading_permission VALUES (?,?,?,?,?,?) ON CONFLICT(strategy, version) DO "
                        "UPDATE SET mode=excluded.mode, granted_by=excluded.granted_by, "
                        "granted_at=excluded.granted_at, note=excluded.note",
                        (strategy, version, mode, actor, time.time(), note))
