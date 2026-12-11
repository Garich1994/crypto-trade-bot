"""Архивирование посекундных срезов стакана: строки прошедших UTC-суток из `flow.db` → `book1s/YYYY-MM-DD.csv.gz`.

Данные не удаляются: строки убираются из SQLite только после того, как архив записан, перечитан и число строк
совпало. Чтение для исследований — `load_book` (архивы + SQLite).
"""
from __future__ import annotations

import csv
import gzip
import io
import sqlite3
import time
from pathlib import Path

from orderflow.store import BOOK_COLS

COLS = ("symbol", "t_s") + BOOK_COLS + ("synced",)
KEEP_DAYS = 2                      # в SQLite остаются текущие и предыдущие сутки


def _day(t_s: int) -> str:
    return time.strftime("%Y-%m-%d", time.gmtime(t_s))


def archive_due(con: sqlite3.Connection, root: Path, now_s: int | None = None) -> list[str]:
    now_s = int(time.time()) if now_s is None else now_s
    cutoff = (now_s // 86400 - KEEP_DAYS + 1) * 86400
    days = [r[0] for r in con.execute("select distinct t_s/86400 from book_1s where t_s < ?", (cutoff,))]
    done = []
    for d in sorted(days):
        lo, hi = d * 86400, (d + 1) * 86400
        rows = con.execute(f"select {','.join(COLS)} from book_1s where t_s>=? and t_s<? order by symbol, t_s",
                           (lo, hi)).fetchall()
        out = root / "book1s" / f"{_day(lo)}.csv.gz"
        out.parent.mkdir(parents=True, exist_ok=True)
        old = list(read_archive(out)) if out.exists() else []
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(COLS)
        w.writerows([tuple(r) for r in old] + rows)
        tmp = out.with_suffix(".tmp")
        with gzip.open(tmp, "wt", encoding="utf-8", newline="", compresslevel=6) as f:
            f.write(buf.getvalue())
        if sum(1 for _ in read_archive(tmp)) != len(old) + len(rows):
            tmp.unlink()
            raise RuntimeError(f"архив {out.name}: число строк не совпало — строки не удалены")
        tmp.replace(out)
        con.execute("delete from book_1s where t_s>=? and t_s<?", (lo, hi))
        con.commit()
        done.append(out.name)
    return done


def _num(x: str):
    if x == "":
        return None
    try:
        v = float(x)
    except ValueError:
        return x
    return int(v) if v.is_integer() and abs(v) > 1e12 else v


def read_archive(path: Path):
    with gzip.open(path, "rt", encoding="utf-8", newline="") as f:
        r = csv.reader(f)
        next(r, None)
        for row in r:
            if not row:
                continue
            yield [row[0], int(row[1])] + [_num(x) for x in row[2:]]


def load_book(con: sqlite3.Connection, root: Path, symbol: str, t0: int, t1: int) -> list[dict]:
    """Посекундные срезы [t0, t1) из архивов и SQLite, по возрастанию времени, без повторов."""
    seen, out = set(), []
    d = t0 // 86400
    while d * 86400 < t1:
        p = root / "book1s" / f"{_day(d * 86400)}.csv.gz"
        if p.exists():
            for row in read_archive(p):
                if row[0] == symbol and t0 <= row[1] < t1 and row[1] not in seen:
                    seen.add(row[1])
                    out.append(dict(zip(COLS, row)))
        d += 1
    q = f"select {','.join(COLS)} from book_1s where symbol=? and t_s>=? and t_s<?"
    for row in con.execute(q, (symbol, t0, t1)):
        if row[1] not in seen:
            seen.add(row[1])
            out.append(dict(zip(COLS, row)))
    out.sort(key=lambda r: r["t_s"])
    return out
