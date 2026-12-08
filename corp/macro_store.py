"""Хранилище версий макроданных с происхождением каждого значения (Phase 07).

Правила честной истории:
- значение известно системе с момента, когда оно получено (`known_by_ms` = время получения первой копии этой
  версии). Это консервативно: значение могло быть опубликовано раньше, но раньше мы его не видели;
- `publication_ms` заполняется, ТОЛЬКО если источник сообщает время публикации именно этой версии. BLS API v1 его
  не сообщает: `publication_basis = "unknown"`, и в отчёт это попадает явно. Дата из календаря публикаций
  НЕ присваивается значению, полученному позже (оно могло быть пересмотрено);
- пересмотр — новая версия (vintage), старая не меняется (триггеры запрещают UPDATE/DELETE);
- повтор того же значения — не новая версия (дедупликация), но каждое получение записано в журнал загрузок;
- отсутствующее значение (например, «-» у BLS за октябрь 2025) хранится как пропуск с причиной, а не как ноль.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
import uuid

_SCHEMA = """
CREATE TABLE IF NOT EXISTS macro_vintages (
    series TEXT NOT NULL, period TEXT NOT NULL, vintage INTEGER NOT NULL, value REAL, missing_reason TEXT,
    footnotes TEXT NOT NULL, source TEXT NOT NULL, known_by_ms INTEGER NOT NULL, publication_ms INTEGER,
    publication_basis TEXT NOT NULL, data_version TEXT, fetch_id TEXT NOT NULL, label TEXT NOT NULL,
    attribution TEXT NOT NULL, value_hash TEXT NOT NULL,
    PRIMARY KEY (series, period, vintage)
);
CREATE TRIGGER IF NOT EXISTS macro_vintages_no_update BEFORE UPDATE ON macro_vintages
    BEGIN SELECT RAISE(ABORT, 'версии макроданных неизменяемы'); END;
CREATE TRIGGER IF NOT EXISTS macro_vintages_no_delete BEFORE DELETE ON macro_vintages
    BEGIN SELECT RAISE(ABORT, 'версии макроданных не удаляются'); END;
CREATE TABLE IF NOT EXISTS macro_fetches (
    fetch_id TEXT PRIMARY KEY, source TEXT NOT NULL, url TEXT NOT NULL, fetched_ms INTEGER NOT NULL,
    status TEXT NOT NULL, data_version TEXT, values_seen INTEGER NOT NULL DEFAULT 0, new_vintages INTEGER NOT NULL
    DEFAULT 0, revisions INTEGER NOT NULL DEFAULT 0, error TEXT
);
CREATE TABLE IF NOT EXISTS macro_events (
    event_key TEXT PRIMARY KEY, source TEXT NOT NULL, kind TEXT NOT NULL, title TEXT NOT NULL,
    scheduled_ms INTEGER NOT NULL, time_basis TEXT NOT NULL, url TEXT NOT NULL, known_by_ms INTEGER NOT NULL
);
"""


class MacroStoreError(Exception):
    pass


def _vhash(value, missing_reason, footnotes) -> str:
    return hashlib.sha256(json.dumps([value, missing_reason, footnotes], sort_keys=True,
                                     ensure_ascii=False).encode()).hexdigest()[:16]


class MacroStore:
    def __init__(self, path: str = ":memory:"):
        self._lock = threading.RLock()
        self._con = sqlite3.connect(path, isolation_level=None, check_same_thread=False, timeout=10)
        self._con.row_factory = sqlite3.Row
        if path != ":memory:":
            self._con.execute("PRAGMA journal_mode=WAL")
        self._con.executescript(_SCHEMA)

    # ------------------------------------------------------------------ загрузки
    def begin_fetch(self, source: str, url: str, fetched_ms: int, data_version: str | None = None) -> str:
        fid = "mf_" + uuid.uuid4().hex[:16]
        with self._lock:
            self._con.execute("INSERT INTO macro_fetches(fetch_id, source, url, fetched_ms, status, data_version) "
                              "VALUES (?,?,?,?,?,?)", (fid, source, url, int(fetched_ms), "running", data_version))
        return fid

    def end_fetch(self, fid: str, *, status: str, values_seen: int = 0, new_vintages: int = 0, revisions: int = 0,
                  error: str | None = None) -> None:
        with self._lock:
            self._con.execute("UPDATE macro_fetches SET status=?, values_seen=?, new_vintages=?, revisions=?, error=? "
                              "WHERE fetch_id=?", (status, values_seen, new_vintages, revisions, error, fid))

    def fetches(self, limit: int = 20) -> list[dict]:
        with self._lock:
            return [dict(r) for r in self._con.execute("SELECT * FROM macro_fetches ORDER BY fetched_ms DESC LIMIT ?",
                                                        (limit,))]

    # ------------------------------------------------------------------ значения
    def record(self, *, series: str, period: str, value: float | None, source: str, fetch_id: str,
               known_by_ms: int, attribution: str, footnotes: list | None = None, missing_reason: str | None = None,
               publication_ms: int | None = None, publication_basis: str = "unknown",
               data_version: str | None = None, label: str = "historical") -> str:
        """new | revision | unchanged."""
        if label not in ("historical", "synthetic"):
            raise MacroStoreError("метка данных: historical или synthetic")
        if value is None and not missing_reason:
            raise MacroStoreError("пропуск значения без причины")
        if publication_ms is not None and publication_basis == "unknown":
            raise MacroStoreError("время публикации без основания")
        fn = footnotes or []
        vh = _vhash(value, missing_reason, fn)
        with self._lock:
            self._con.execute("BEGIN IMMEDIATE")
            try:
                last = self._con.execute("SELECT vintage, value_hash FROM macro_vintages WHERE series=? AND period=? "
                                         "ORDER BY vintage DESC LIMIT 1", (series, period)).fetchone()
                if last is not None and last["value_hash"] == vh:
                    self._con.execute("COMMIT")
                    return "unchanged"
                v = 1 if last is None else last["vintage"] + 1
                self._con.execute(
                    "INSERT INTO macro_vintages VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (series, period, v, value, missing_reason, json.dumps(fn, ensure_ascii=False), source,
                     int(known_by_ms), publication_ms, publication_basis, data_version, fetch_id, label, attribution,
                     vh))
                self._con.execute("COMMIT")
            except BaseException:
                self._con.execute("ROLLBACK")
                raise
        return "new" if v == 1 else "revision"

    def history(self, series: str, period: str) -> list[dict]:
        with self._lock:
            rows = self._con.execute("SELECT * FROM macro_vintages WHERE series=? AND period=? ORDER BY vintage",
                                     (series, period)).fetchall()
        return [self._row(r) for r in rows]

    @staticmethod
    def _row(r) -> dict:
        d = dict(r)
        d["footnotes"] = json.loads(d["footnotes"])
        return d

    def value_as_of(self, series: str, period: str, t_ms: int) -> dict | None:
        with self._lock:
            r = self._con.execute("SELECT * FROM macro_vintages WHERE series=? AND period=? AND known_by_ms<=? "
                                  "ORDER BY vintage DESC LIMIT 1", (series, period, int(t_ms))).fetchone()
        return self._row(r) if r else None

    def series_as_of(self, series: str, t_ms: int) -> list[dict]:
        """Все периоды ряда в версии, известной к t (по возрастанию периода)."""
        with self._lock:
            periods = [r[0] for r in self._con.execute(
                "SELECT DISTINCT period FROM macro_vintages WHERE series=? AND known_by_ms<=? ORDER BY period",
                (series, int(t_ms)))]
        return [x for x in (self.value_as_of(series, p, t_ms) for p in periods) if x]

    def latest_as_of(self, series: str, t_ms: int) -> dict | None:
        """Последний период с известным к t значением (пропуски пропускаются, но учитываются отдельно)."""
        rows = [r for r in self.series_as_of(series, t_ms) if r["value"] is not None]
        return rows[-1] if rows else None

    def changes(self, since_ms: int | None, until_ms: int) -> list[dict]:
        """Версии, которые система УЗНАЛА в интервале (since, until]: новые периоды и пересмотры.

        Для пересмотра приложено предыдущее значение. Время — known_by (когда узнали мы), а не время публикации."""
        with self._lock:
            rows = [self._row(r) for r in self._con.execute(
                "SELECT * FROM macro_vintages WHERE known_by_ms>? AND known_by_ms<=? ORDER BY series, period, vintage",
                (int(since_ms if since_ms is not None else -1), int(until_ms)))]
        out = []
        for r in rows:
            prev = None
            if r["vintage"] > 1:
                with self._lock:
                    p = self._con.execute("SELECT value FROM macro_vintages WHERE series=? AND period=? AND vintage=?",
                                          (r["series"], r["period"], r["vintage"] - 1)).fetchone()
                prev = p[0] if p else None
            out.append({"series": r["series"], "period": r["period"], "vintage": r["vintage"], "value": r["value"],
                        "prev_value": prev, "kind": "new" if r["vintage"] == 1 else "revision",
                        "known_by_ms": r["known_by_ms"], "source": r["source"]})
        return out

    def series_list(self) -> list[str]:
        with self._lock:
            return [r[0] for r in self._con.execute("SELECT DISTINCT series FROM macro_vintages ORDER BY series")]

    def revisions(self, t_ms: int | None = None) -> list[dict]:
        sql = "SELECT series, period, COUNT(*) AS n FROM macro_vintages"
        args: list = []
        if t_ms is not None:
            sql += " WHERE known_by_ms<=?"
            args.append(int(t_ms))
        sql += " GROUP BY series, period HAVING n > 1"
        with self._lock:
            return [dict(r) for r in self._con.execute(sql, args)]

    # ------------------------------------------------------------------ календарь
    def add_event(self, *, key: str, source: str, kind: str, title: str, scheduled_ms: int, time_basis: str,
                  url: str, known_by_ms: int) -> bool:
        with self._lock:
            cur = self._con.execute("INSERT OR IGNORE INTO macro_events VALUES (?,?,?,?,?,?,?,?)",
                                    (key, source, kind, title, int(scheduled_ms), time_basis, url, int(known_by_ms)))
        return cur.rowcount == 1

    def calendar(self, t_ms: int, horizon_ms: int = 45 * 86_400_000) -> dict:
        with self._lock:
            rows = [dict(r) for r in self._con.execute(
                "SELECT * FROM macro_events WHERE known_by_ms<=? ORDER BY scheduled_ms", (int(t_ms),))]
        return {"as_of_ms": int(t_ms),
                "upcoming": [r for r in rows if t_ms < r["scheduled_ms"] <= t_ms + horizon_ms],
                "recent": [r for r in rows if t_ms - horizon_ms <= r["scheduled_ms"] <= t_ms]}
