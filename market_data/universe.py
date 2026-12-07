"""Market Universe: единый реестр инструментов всех источников.

Хранится в `market_data.db` (таблицы `instruments`, `instrument_history`). История изменений вселенной
(появление, смена статуса, исчезновение из листинга) пишется С МОМЕНТА ПЕРВОГО ОБНОВЛЕНИЯ реестра:
биржи не отдают полный архив делистингов, поэтому для периодов до начала наблюдения survivorship bias
устранить нельзя — это ограничение явно указано в docs/HISTORICAL_DATA.md.
"""
from __future__ import annotations

import json
import sqlite3
from dataclasses import asdict

from market_data.models import Instrument, now_ms

SCHEMA = """
CREATE TABLE IF NOT EXISTS instruments (
  source TEXT, market TEXT, symbol TEXT, base TEXT, quote TEXT, kind TEXT, status TEXT, raw_status TEXT,
  tick_size REAL, step_size REAL, min_qty REAL, min_notional REAL, settle TEXT,
  quote_volume_24h REAL, history_from INTEGER, first_seen INTEGER, last_seen INTEGER, listed INTEGER,
  PRIMARY KEY (source, market, symbol)
);
CREATE TABLE IF NOT EXISTS instrument_history (
  source TEXT, market TEXT, symbol TEXT, ts INTEGER, event TEXT, old_status TEXT, new_status TEXT, detail TEXT
);
"""


class Universe:
    def __init__(self, store):
        self.store = store
        with store._db() as con:  # noqa: SLF001 — общее подключение хранилища
            con.executescript(SCHEMA)

    def upsert(self, source: str, market: str, instruments: list[Instrument],
               volumes: dict[str, float] | None = None) -> dict:
        """Обновить реестр по свежему списку биржи. Отсутствующие в списке → listed=0 + событие delisted."""
        ts = now_ms()
        volumes = volumes or {}
        added = changed = gone = 0
        with self.store._db() as con:  # noqa: SLF001
            cur = {r[0]: r[1] for r in con.execute(
                "SELECT symbol, status FROM instruments WHERE source=? AND market=? AND listed=1", (source, market))}
            seen = set()
            for i in instruments:
                seen.add(i.symbol)
                old = cur.get(i.symbol)
                if old is None:
                    existed = con.execute("SELECT 1 FROM instruments WHERE source=? AND market=? AND symbol=?",
                                          (source, market, i.symbol)).fetchone()
                    con.execute("INSERT INTO instrument_history VALUES (?,?,?,?,?,?,?,?)",
                                (source, market, i.symbol, ts, "relisted" if existed else "listed", None, i.status, ""))
                    added += 1
                elif old != i.status:
                    con.execute("INSERT INTO instrument_history VALUES (?,?,?,?,?,?,?,?)",
                                (source, market, i.symbol, ts, "status", old, i.status, i.raw_status or ""))
                    changed += 1
                con.execute(
                    "INSERT INTO instruments VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,NULL,?,?,1) "
                    "ON CONFLICT(source, market, symbol) DO UPDATE SET base=excluded.base, quote=excluded.quote, "
                    "kind=excluded.kind, status=excluded.status, raw_status=excluded.raw_status, "
                    "tick_size=excluded.tick_size, step_size=excluded.step_size, min_qty=excluded.min_qty, "
                    "min_notional=excluded.min_notional, settle=excluded.settle, "
                    "quote_volume_24h=COALESCE(excluded.quote_volume_24h, instruments.quote_volume_24h), "
                    "last_seen=excluded.last_seen, listed=1",
                    (source, market, i.symbol, i.base, i.quote, i.kind, i.status, i.raw_status, i.tick_size,
                     i.step_size, i.min_qty, i.min_notional, i.settle, volumes.get(i.symbol), ts, ts))
            if instruments:   # пустой ответ биржи не считается «делистингом всего рынка»
                for sym in set(cur) - seen:
                    con.execute("UPDATE instruments SET listed=0, status='delisted' WHERE source=? AND market=? "
                                "AND symbol=?", (source, market, sym))
                    con.execute("INSERT INTO instrument_history VALUES (?,?,?,?,?,?,?,?)",
                                (source, market, sym, ts, "delisted", cur[sym], "delisted", "нет в списке биржи"))
                    gone += 1
        return {"source": source, "market": market, "total": len(instruments), "added": added,
                "status_changed": changed, "delisted": gone}

    def set_history_from(self, source, market, symbol, ts: int) -> None:
        with self.store._db() as con:  # noqa: SLF001
            con.execute("UPDATE instruments SET history_from=? WHERE source=? AND market=? AND symbol=?",
                        (ts, source, market, symbol))

    def list(self, *, source: str | None = None, market: str | None = None, quote: str | None = None,
             base: str | None = None, status: str | None = "trading", min_quote_volume: float | None = None) -> list[dict]:
        sql, args = "SELECT * FROM instruments WHERE listed=1", []
        for col, v in (("source", source), ("market", market), ("quote", quote), ("base", base), ("status", status)):
            if v is not None:
                sql += f" AND {col}=?"
                args.append(v)
        if min_quote_volume is not None:
            sql += " AND COALESCE(quote_volume_24h,0) >= ?"
            args.append(min_quote_volume)
        with self.store._db() as con:  # noqa: SLF001
            con.row_factory = sqlite3.Row
            return [dict(r) for r in con.execute(sql + " ORDER BY quote_volume_24h DESC", args)]

    def same_asset_markets(self, base: str, quote: str | None = None) -> list[dict]:
        """Где торгуется актив (основа для будущего межбиржевого анализа; исполнения НЕТ)."""
        return self.list(base=base, quote=quote)

    def history(self, source: str, market: str, symbol: str) -> list[dict]:
        with self.store._db() as con:  # noqa: SLF001
            rows = con.execute("SELECT ts, event, old_status, new_status, detail FROM instrument_history WHERE "
                               "source=? AND market=? AND symbol=? ORDER BY ts", (source, market, symbol)).fetchall()
        return [dict(zip(("ts", "event", "old_status", "new_status", "detail"), r)) for r in rows]


def instrument_json(i: Instrument) -> str:
    return json.dumps(asdict(i), ensure_ascii=False)
