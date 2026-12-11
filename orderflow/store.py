"""Хранилище Order Flow (выбор и расчёт объёмов — docs/ORDER_FLOW.md §3).

- Сырые сообщения: `raw/YYYY-MM-DD/HH.jsonl.gz` — каждая строка `{"r": время получения нс, "c": № подключения,
  "m": сообщение}` или `{"r":…, "ev": событие сборщика}`. Пакетная запись: раз в секунду — отдельный gzip-член
  (файл читается целиком стандартным gzip; оборванный при сбое хвост пропускается читателем). Это источник
  для детерминированного replay (в т. ч. стакана по снимку и изменениям).
- SQLite `flow.db` (WAL): сделки (дедупликация по (symbol, tid)), посекундные срезы стакана, пропуски, события.
Только чтение/запись в личной папке владельца; в репозиторий данные не попадают.
"""
from __future__ import annotations

import gzip
import json
import sqlite3
import time
import zlib
from pathlib import Path

SCHEMA = """
pragma journal_mode=wal;
pragma synchronous=normal;
create table if not exists trades(symbol text not null, tid integer not null, price real not null, qty real not null,
  aggressor text not null check(aggressor in ('buy','sell')), e_ns integer, rcv_ns integer not null,
  src text not null, primary key(symbol, tid));
create index if not exists trades_t on trades(symbol, e_ns);
create table if not exists book_1s(symbol text not null, t_s integer not null,
  bid real, bid_qty real, ask real, ask_qty real,
  bt_bid real, bt_bid_qty real, bt_ask real, bt_ask_qty real, bt_age_ms real,
  bid_d10 real, ask_d10 real, bid_d50 real, ask_d50 real, bid_d100 real, ask_d100 real,
  n_bids integer, n_asks integer, n_bid_band integer, n_ask_band integer,
  wall_bid_p real, wall_bid_q real, wall_ask_p real, wall_ask_q real, last_u integer, synced integer not null,
  primary key(symbol, t_s));
create table if not exists gaps(id integer primary key, symbol text, stream text, start_ns integer, end_ns integer,
  reason text, status text, detail text);
create table if not exists events(t_ns integer, kind text, detail text);
"""
BOOK_COLS = ("bid", "bid_qty", "ask", "ask_qty", "bt_bid", "bt_bid_qty", "bt_ask", "bt_ask_qty", "bt_age_ms",
             "bid_d10", "ask_d10", "bid_d50", "ask_d50", "bid_d100", "ask_d100", "n_bids", "n_asks",
             "n_bid_band", "n_ask_band", "wall_bid_p", "wall_bid_q", "wall_ask_p", "wall_ask_q", "last_u")


def now_ns() -> int:
    return time.time_ns()


class RawWriter:
    def __init__(self, root: Path):
        self.root = root
        self.buf: list[str] = []
        self.bytes_written = 0
        self.lines_written = 0
        self.paused = False

    def add(self, rec: dict) -> None:
        if not self.paused:
            self.buf.append(json.dumps(rec, separators=(",", ":")))

    def path_for(self, t_ns: int) -> Path:
        tm = time.gmtime(t_ns / 1e9)
        return self.root / time.strftime("%Y-%m-%d", tm) / f"{time.strftime('%H', tm)}.jsonl.gz"

    def flush(self, t_ns: int | None = None) -> int:
        if not self.buf:
            return 0
        p = self.path_for(t_ns or now_ns())
        p.parent.mkdir(parents=True, exist_ok=True)
        data = ("\n".join(self.buf) + "\n").encode()
        before = p.stat().st_size if p.exists() else 0
        with gzip.open(p, "ab", compresslevel=6) as f:
            f.write(data)
        n = len(self.buf)
        self.lines_written += n
        self.bytes_written += p.stat().st_size - before
        self.buf.clear()
        return n


def iter_raw(path: Path):
    """Строки сырого файла; оборванный хвост (сбой во время записи) пропускается."""
    try:
        with gzip.open(path, "rt", encoding="utf-8") as f:
            for line in f:
                if line.strip():
                    try:
                        yield json.loads(line)
                    except ValueError:
                        return
    except (EOFError, gzip.BadGzipFile, zlib.error, OSError):
        return


class FlowDB:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.con = sqlite3.connect(path, timeout=30)
        self.con.executescript(SCHEMA)

    def add_trades(self, rows: list[tuple]) -> int:
        """rows: (symbol, tid, price, qty, aggressor, e_ns, rcv_ns, src). Возвращает число новых."""
        before = self.con.total_changes
        self.con.executemany("insert or ignore into trades values(?,?,?,?,?,?,?,?)", rows)
        return self.con.total_changes - before

    def add_book(self, symbol: str, t_s: int, f: dict | None) -> None:
        vals = [None if f is None else f.get(c) for c in BOOK_COLS]
        self.con.execute(f"insert or replace into book_1s values({','.join('?' * (len(BOOK_COLS) + 3))})",
                         (symbol, t_s, *vals, 0 if f is None or f.get("bid") is None else 1))

    def last_tid(self, symbol: str) -> int | None:
        r = self.con.execute("select max(tid) from trades where symbol=?", (symbol,)).fetchone()
        return r[0] if r and r[0] is not None else None

    def open_gap(self, symbol: str, stream: str, start_ns: int, reason: str) -> int:
        cur = self.con.execute("insert into gaps(symbol,stream,start_ns,reason,status) values(?,?,?,?,'open')",
                               (symbol, stream, start_ns, reason))
        return cur.lastrowid

    def close_gap(self, gap_id: int, end_ns: int, status: str, detail: str = "") -> None:
        self.con.execute("update gaps set end_ns=?, status=?, detail=? where id=?", (end_ns, status, detail, gap_id))

    def event(self, kind: str, detail: dict | str = "") -> None:
        self.con.execute("insert into events values(?,?,?)",
                         (now_ns(), kind, detail if isinstance(detail, str) else json.dumps(detail)))

    def commit(self) -> None:
        self.con.commit()

    def close(self) -> None:
        self.con.commit()
        self.con.close()
