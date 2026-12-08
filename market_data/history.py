"""Historical Data Engine: единое хранилище закрытых свечей + воспроизводимые выборки.

Хранилище — отдельный SQLite-файл `data/market_data.db` (НЕ база пользователей; `MDE_DB_PATH`).
Правила:
- пишутся только ЗАКРЫТЫЕ свечи (`closed=True`); незакрытые никогда не попадают в историю/бэктест;
- первичный ключ (source, market, symbol, tf, open_time) — дубли невозможны; время — мс UTC;
- инкрементальное обновление от последней сохранённой свечи + дозагрузка пропусков;
- подтверждённо пустые интервалы (биржа не торговала) запоминаются и не перезапрашиваются бесконечно;
- если биржа позже отдала ДРУГИЕ значения уже сохранённой свечи — сохраняется первое значение, расхождение
  пишется в `candle_conflicts` (воспроизводимость важнее «последней версии»);
- у каждой загрузки — версия источника (`source_version`) и запись в `ingest_log` (provenance);
- контроль размера: `MDE_HISTORY_MAX_MB` (по умолчанию 2048) и политика хранения по таймфреймам.
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

from market_data import source_policy, transport
from market_data.errors import StorageLimit
from market_data.models import TIMEFRAMES, Candle, now_ms, tf_ms
from market_data.quality import SEVERITY, check_candles

_ROOT = Path(__file__).resolve().parent.parent

#: Политика хранения по умолчанию (дней; None — без ограничения). См. docs/HISTORICAL_DATA.md.
DEFAULT_RETENTION_DAYS = {"1m": 30, "5m": 180, "15m": 365, "1h": None, "4h": None, "1d": None}

SCHEMA = """
CREATE TABLE IF NOT EXISTS candles (
  source TEXT NOT NULL, market TEXT NOT NULL, symbol TEXT NOT NULL, tf TEXT NOT NULL,
  open_time INTEGER NOT NULL, open REAL NOT NULL, high REAL NOT NULL, low REAL NOT NULL,
  close REAL NOT NULL, volume REAL NOT NULL, quote_volume REAL,
  source_version TEXT NOT NULL, ingested_at INTEGER NOT NULL,
  PRIMARY KEY (source, market, symbol, tf, open_time)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS ingest_log (
  id TEXT PRIMARY KEY, source TEXT, market TEXT, symbol TEXT, tf TEXT, range_start INTEGER, range_end INTEGER,
  rows_new INTEGER, rows_conflict INTEGER, rows_rejected INTEGER, source_version TEXT,
  started_at INTEGER, finished_at INTEGER, status TEXT, quality_status TEXT, note TEXT
);
CREATE TABLE IF NOT EXISTS candle_conflicts (
  source TEXT, market TEXT, symbol TEXT, tf TEXT, open_time INTEGER, stored TEXT, incoming TEXT, seen_at INTEGER
);
CREATE TABLE IF NOT EXISTS empty_ranges (
  source TEXT, market TEXT, symbol TEXT, tf TEXT, range_start INTEGER, range_end INTEGER, confirmed_at INTEGER,
  PRIMARY KEY (source, market, symbol, tf, range_start)
);
CREATE TABLE IF NOT EXISTS dataset_snapshots (
  dataset_id TEXT PRIMARY KEY, source TEXT, market TEXT, symbol TEXT, tf TEXT, range_start INTEGER,
  range_end INTEGER, as_of INTEGER, rows INTEGER, sha256 TEXT, source_versions TEXT, purpose TEXT,
  created_at INTEGER
);
"""


def default_path() -> Path:
    return Path(os.environ.get("MDE_DB_PATH") or (_ROOT / "data" / "market_data.db"))


class HistoryStore:
    def __init__(self, path: str | Path | None = None, max_mb: float | None = None,
                 retention_days: dict | None = None, store_purpose: str = "store"):
        """store_purpose: "store" — общее хранилище; "private_store" — отдельное хранилище личного режима владельца
        (запись только внутри source_policy.owner_scope)."""
        if store_purpose not in ("store", "private_store"):
            raise ValueError("store_purpose: store или private_store")
        self.store_purpose = store_purpose
        self.path = Path(path) if path else default_path()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.max_mb = float(max_mb if max_mb is not None else os.environ.get("MDE_HISTORY_MAX_MB", "2048"))
        self.retention = dict(DEFAULT_RETENTION_DAYS, **(retention_days or {}))
        with self._db() as con:
            con.executescript(SCHEMA)

    @contextmanager
    def _db(self):
        con = sqlite3.connect(self.path, timeout=30)
        try:
            con.execute("PRAGMA journal_mode=WAL")
            con.execute("PRAGMA synchronous=NORMAL")
            yield con
            con.commit()
        finally:
            con.close()

    # ---------- размер ----------
    def size_mb(self) -> float:
        total = 0
        for suffix in ("", "-wal", "-shm"):
            p = Path(str(self.path) + suffix)
            if p.exists():
                total += p.stat().st_size
        return total / 1e6

    def storage_report(self) -> dict:
        with self._db() as con:
            rows = con.execute("SELECT source, market, tf, COUNT(*), COUNT(DISTINCT symbol), MIN(open_time), "
                               "MAX(open_time) FROM candles GROUP BY source, market, tf").fetchall()
        return {"path": str(self.path), "size_mb": round(self.size_mb(), 2), "max_mb": self.max_mb,
                "series": [{"source": r[0], "market": r[1], "tf": r[2], "candles": r[3], "symbols": r[4],
                            "first": r[5], "last": r[6]} for r in rows]}

    # ---------- запись ----------
    def write(self, candles: list[Candle], source_version: str) -> dict:
        """Записать закрытые свечи. Незакрытые и некорректные отбрасываются (с учётом в итогах)."""
        if self.size_mb() >= self.max_mb:
            raise StorageLimit(f"хранилище истории {self.size_mb():.0f} МБ ≥ лимита {self.max_mb:.0f} МБ")
        for src, mk in {(c.source, c.market) for c in candles}:
            source_policy.check(src, self.store_purpose, mk)   # Source Policy: хранение разрешено явно
        closed = [c for c in candles if c.closed]
        report = check_candles(closed, closed[0].tf, expect_closed=True) if closed else None
        bad = {i.at for i in (report.issues if report else []) if i.severity == "rejected" and i.at is not None}
        good = [c for c in closed if c.open_time not in bad]
        new = conflicts = 0
        ts = now_ms()
        with self._db() as con:
            for c in good:
                cur = con.execute(
                    "INSERT OR IGNORE INTO candles VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (c.source, c.market, c.symbol, c.tf, c.open_time, c.open, c.high, c.low, c.close, c.volume,
                     c.quote_volume, source_version, ts))
                if cur.rowcount:
                    new += 1
                    continue
                old = con.execute("SELECT open, high, low, close, volume FROM candles WHERE source=? AND market=? "
                                  "AND symbol=? AND tf=? AND open_time=?",
                                  (c.source, c.market, c.symbol, c.tf, c.open_time)).fetchone()
                inc = (c.open, c.high, c.low, c.close, c.volume)
                if old and any(abs(a - b) > 1e-9 * max(1.0, abs(a)) for a, b in zip(old, inc)):
                    conflicts += 1
                    con.execute("INSERT INTO candle_conflicts VALUES (?,?,?,?,?,?,?,?)",
                                (c.source, c.market, c.symbol, c.tf, c.open_time, json.dumps(old),
                                 json.dumps(inc), ts))
        return {"received": len(candles), "unclosed_skipped": len(candles) - len(closed),
                "rejected": len(closed) - len(good), "new": new, "conflicts": conflicts,
                "quality": report.to_dict() if report else None}

    # ---------- чтение ----------
    def query(self, source: str, market: str, symbol: str, tf: str, start_ms: int | None = None,
              end_ms: int | None = None, as_of_ms: int | None = None) -> list[Candle]:
        """Свечи с open_time в [start, end). as_of_ms — point-in-time: только свечи, ЗАКРЫТЫЕ к этому моменту
        (open_time + tf ≤ as_of). Будущая информация в выборку не попадает по построению."""
        step = tf_ms(tf)
        sql = ("SELECT open_time, open, high, low, close, volume, quote_volume FROM candles WHERE source=? AND "
               "market=? AND symbol=? AND tf=?")
        args: list = [source, market, symbol.upper(), tf]
        if start_ms is not None:
            sql += " AND open_time >= ?"
            args.append(int(start_ms))
        if end_ms is not None:
            sql += " AND open_time < ?"
            args.append(int(end_ms))
        if as_of_ms is not None:
            sql += " AND open_time + ? <= ?"
            args += [step, int(as_of_ms)]
        sql += " ORDER BY open_time"
        with self._db() as con:
            rows = con.execute(sql, args).fetchall()
        return [Candle(source, market, symbol.upper(), tf, r[0], r[1], r[2], r[3], r[4], r[5], r[6], True)
                for r in rows]

    def symbols(self, source: str, market: str, tf: str) -> list[str]:
        """Инструменты, по которым в хранилище есть свечи (источник, рынок, таймфрейм)."""
        with self._db() as con:
            return [r[0] for r in con.execute("SELECT DISTINCT symbol FROM candles WHERE source=? AND market=? AND "
                                              "tf=? ORDER BY symbol", (source, market, tf))]

    def last_open_time(self, source, market, symbol, tf) -> int | None:
        with self._db() as con:
            r = con.execute("SELECT MAX(open_time) FROM candles WHERE source=? AND market=? AND symbol=? AND tf=?",
                            (source, market, symbol.upper(), tf)).fetchone()
        return r[0] if r else None

    def gaps(self, source, market, symbol, tf, start_ms: int, end_ms: int) -> list[tuple[int, int]]:
        """Интервалы [a, b) без свечей внутри [start, end), кроме подтверждённо пустых."""
        step = tf_ms(tf)
        start_ms -= start_ms % step
        have = [c.open_time for c in self.query(source, market, symbol, tf, start_ms, end_ms)]
        with self._db() as con:
            empty = con.execute("SELECT range_start, range_end FROM empty_ranges WHERE source=? AND market=? AND "
                                "symbol=? AND tf=?", (source, market, symbol.upper(), tf)).fetchall()
        known = set(have)
        for a, b in empty:
            known.update(range(a, b, step))
        out, cur, gap_start = [], start_ms, None
        while cur < end_ms:
            if cur not in known:
                gap_start = cur if gap_start is None else gap_start
            elif gap_start is not None:
                out.append((gap_start, cur))
                gap_start = None
            cur += step
        if gap_start is not None:
            out.append((gap_start, end_ms))
        return out

    def mark_empty(self, source, market, symbol, tf, a: int, b: int) -> None:
        with self._db() as con:
            con.execute("INSERT OR REPLACE INTO empty_ranges VALUES (?,?,?,?,?,?,?)",
                        (source, market, symbol.upper(), tf, a, b, now_ms()))

    def log_ingest(self, **kw) -> str:
        iid = str(uuid.uuid4())
        cols = ("source", "market", "symbol", "tf", "range_start", "range_end", "rows_new", "rows_conflict",
                "rows_rejected", "source_version", "started_at", "finished_at", "status", "quality_status", "note")
        with self._db() as con:
            con.execute(f"INSERT INTO ingest_log (id, {', '.join(cols)}) VALUES (?{', ?' * len(cols)})",
                        (iid, *[kw.get(c) for c in cols]))
        return iid

    # ---------- хранение ----------
    def prune(self, now: int | None = None) -> dict:
        now = now_ms() if now is None else now
        removed = {}
        with self._db() as con:
            for tf, days in self.retention.items():
                if days is None:
                    continue
                cur = con.execute("DELETE FROM candles WHERE tf=? AND open_time < ?", (tf, now - days * 86_400_000))
                removed[tf] = cur.rowcount
        return removed

    # ---------- воспроизводимые выборки (Strategy Laboratory) ----------
    @staticmethod
    def _digest(candles: list[Candle]) -> str:
        h = hashlib.sha256()
        for c in candles:
            h.update(f"{c.open_time},{c.open!r},{c.high!r},{c.low!r},{c.close!r},{c.volume!r}\n".encode())
        return h.hexdigest()

    def create_snapshot(self, source, market, symbol, tf, start_ms: int, end_ms: int, as_of_ms: int | None = None,
                        purpose: str = "", bus=None, requested_by: str | None = None) -> dict:
        as_of = as_of_ms if as_of_ms is not None else now_ms()
        rows = self.query(source, market, symbol, tf, start_ms, end_ms, as_of_ms=as_of)
        with self._db() as con:
            versions = [r[0] for r in con.execute(
                "SELECT DISTINCT source_version FROM candles WHERE source=? AND market=? AND symbol=? AND tf=? AND "
                "open_time >= ? AND open_time < ?", (source, market, symbol.upper(), tf, start_ms, end_ms))]
        digest = self._digest(rows)
        did = "ds_" + hashlib.sha256(f"{source}|{market}|{symbol.upper()}|{tf}|{start_ms}|{end_ms}|{as_of}|{digest}"
                                     .encode()).hexdigest()[:16]
        with self._db() as con:
            con.execute("INSERT OR IGNORE INTO dataset_snapshots VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (did, source, market, symbol.upper(), tf, start_ms, end_ms, as_of, len(rows), digest,
                         json.dumps(sorted(versions)), purpose, now_ms()))
        res = {"dataset_id": did, "rows": len(rows), "sha256": digest, "as_of": as_of, "source_versions": versions}
        if bus is not None and requested_by:   # событие только при реальной выдаче выборки потребителю
            bus.emit("handoff_strategy_lab", source=source, agent_role="history",
                     payload={"to": requested_by, "purpose": purpose, **res},
                     handoff={"to_agent_id": requested_by, "to_task_id": None, "payload_ref": f"dataset:{did}"})
        return res

    def load_snapshot(self, dataset_id: str) -> list[Candle]:
        """Загрузить выборку и ПРОВЕРИТЬ, что она побайтно та же (иначе ошибка — без молчаливой подмены)."""
        with self._db() as con:
            r = con.execute("SELECT source, market, symbol, tf, range_start, range_end, as_of, sha256 FROM "
                            "dataset_snapshots WHERE dataset_id=?", (dataset_id,)).fetchone()
        if not r:
            raise KeyError(f"нет выборки {dataset_id}")
        rows = self.query(r[0], r[1], r[2], r[3], r[4], r[5], as_of_ms=r[6])
        if self._digest(rows) != r[7]:
            raise ValueError(f"выборка {dataset_id} не воспроизводится: данные изменились")
        return rows


def chronological_splits(start_ms: int, end_ms: int, tf: str, train: float = 0.6, validation: float = 0.2,
                         embargo_bars: int = 0) -> dict:
    """Хронологические диапазоны train/validation/test без перемешивания; между ними «эмбарго» в барах,
    чтобы признаки, построенные по окну, не заглядывали в соседний диапазон."""
    if not (0 < train < 1 and 0 <= validation < 1 and train + validation < 1):
        raise ValueError("доли train/validation должны быть в (0,1) и в сумме < 1")
    step = tf_ms(tf)
    n = (end_ms - start_ms) // step
    n_tr, n_va = int(n * train), int(n * validation)
    e = embargo_bars * step
    t1 = start_ms + n_tr * step
    t2 = t1 + n_va * step
    out = {"train": (start_ms, t1), "validation": (t1 + e, t2), "test": (t2 + e, start_ms + n * step),
           "embargo_bars": embargo_bars, "tf": tf}
    for k in ("validation", "test"):
        a, b = out[k]
        if a >= b:
            raise ValueError(f"диапазон {k} пуст: увеличьте период или уменьшите эмбарго")
    return out


async def sync(store: HistoryStore, adapter, market: str, symbol: str, tf: str, start_ms: int,
               end_ms: int | None = None, bus=None) -> dict:
    """Инкрементальная загрузка + дозагрузка пропусков в [start, end). end по умолчанию — последняя закрытая свеча."""
    if tf not in TIMEFRAMES:
        raise ValueError(f"таймфрейм {tf} не поддерживается")
    source_policy.check(adapter.name, store.store_purpose, market)  # до сети: хранить нельзя — и не запрашиваем
    step = tf_ms(tf)
    t0 = now_ms()
    end_ms = min(end_ms if end_ms is not None else t0, t0 - t0 % step)
    start_ms -= start_ms % step
    sym = symbol.upper()
    totals = {"new": 0, "conflicts": 0, "rejected": 0, "unclosed_skipped": 0, "requests_ranges": 0, "empty": 0}
    status, note, qstat = "succeeded", "", "ok"
    try:
        for a, b in store.gaps(adapter.name, market, sym, tf, start_ms, end_ms):
            totals["requests_ranges"] += 1
            with transport.no_cache():      # страницы истории нужны один раз — в кэш транспорта не кладём
                got = await adapter.candles_range(market, sym, tf, a, b)
            if not got:
                if b <= t0 - 2 * step:     # пустой интервал в прошлом — фиксируем, чтобы не долбить биржу
                    store.mark_empty(adapter.name, market, sym, tf, a, b)
                    totals["empty"] += 1
                continue
            res = store.write(got, adapter.version)
            # Интервалы, которых биржа не отдала внутри полученного диапазона, — подтверждённо пустые
            # (простой торгов/техработы); запоминаем, чтобы не перезапрашивать их при каждом обновлении.
            present = {c.open_time for c in got}
            run_start = None
            for t in range(a, b + step, step):
                missing = t < b and t not in present and t + step <= t0 - step
                if missing and run_start is None:
                    run_start = t
                elif not missing and run_start is not None:
                    store.mark_empty(adapter.name, market, sym, tf, run_start, t)
                    totals["empty"] += 1
                    run_start = None
            for k in ("new", "conflicts", "rejected", "unclosed_skipped"):
                totals[k] += res[k]
            if res["quality"] and SEVERITY[res["quality"]["status"]] > SEVERITY[qstat]:
                qstat = res["quality"]["status"]
    except StorageLimit as exc:
        status, note = "failed", str(exc)
        raise
    except Exception as exc:  # noqa: BLE001
        status, note = "failed", f"{type(exc).__name__}: {exc}"[:300]
        raise
    finally:
        store.log_ingest(source=adapter.name, market=market, symbol=sym, tf=tf, range_start=start_ms,
                         range_end=end_ms, rows_new=totals["new"], rows_conflict=totals["conflicts"],
                         rows_rejected=totals["rejected"], source_version=adapter.version, started_at=t0,
                         finished_at=now_ms(), status=status, quality_status=qstat, note=note)
        if bus is not None:
            bus.emit("history_loaded", source=adapter.name, agent_role="history",
                     status=status, payload={"market": market, "symbol": sym, "tf": tf, **totals,
                                             "range": [start_ms, end_ms], "quality_status": qstat},
                     error={"code": "HISTORY_FAILED", "message": note, "retryable": True} if note else None)
    totals["quality_status"] = qstat
    totals["duration_ms"] = now_ms() - t0
    return totals
