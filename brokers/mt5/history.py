"""Хранилище истории MT5 (личное, вне git): закрытые свечи M1…W1 в UTC, происхождение и проверки качества.

Правила (как у `market_data.history`, но для свечей брокера):
- только ЗАКРЫТЫЕ свечи; время — мс UTC после перевода из серверного времени с историческими переходами
  (`brokers.mt5.servertime`); бары с сомнительным временем помечены `tz_uncertain`;
- первичный ключ (symbol, tf, open_time) — дублей нет; повторная загрузка с другими значениями — запись в `conflicts`,
  хранится первое значение (воспроизводимость);
- цены — котировки BID демо-сервера (MT5 строит свечи по bid), спред бара — `spread_points` (минимальный за бар);
- каждая загрузка — запись в `ingest_log` (сервер, сборка терминала, версия адаптера, диапазон, итоги);
- глубина ограничена настройкой терминала «Макс. баров в окне» (`terminal_info().maxbars`) — это фиксируется;
- загружаются только приоритетные инструменты (`PRIORITY`), не весь каталог.

Котировки демо-сервера — личное использование владельца: файл в ~/cp-private, в git и 3D не попадает.
"""
from __future__ import annotations

import json
import os
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

import numpy as np

from brokers.mt5.client import ADAPTER_VERSION, TF_SECONDS, MT5Unavailable

TFS = ("1m", "5m", "15m", "30m", "1h", "4h", "1d", "1w")
#: приоритетные инструменты исследования (форекс и металлы — исполнимы на демо; индексы — контекст и режимы рынка)
PRIORITY = ("EURUSD", "GBPUSD", "USDJPY", "USDCHF", "AUDUSD", "USDCAD", "NZDUSD", "EURJPY", "GBPJPY", "EURGBP",
            "XAUUSD", "XAGUSD", "XPTUSD", "XPDUSD", "US500", "USTEC", "US30", "DE40")
EARLIEST = 946684800          # 2000-01-01: глубже не запрашиваем

SCHEMA = """
CREATE TABLE IF NOT EXISTS bars (
  symbol TEXT NOT NULL, tf TEXT NOT NULL, open_time INTEGER NOT NULL, open REAL NOT NULL, high REAL NOT NULL,
  low REAL NOT NULL, close REAL NOT NULL, tick_volume INTEGER NOT NULL, spread_points INTEGER NOT NULL,
  real_volume INTEGER NOT NULL, tz_uncertain INTEGER NOT NULL DEFAULT 0, ingested_at INTEGER NOT NULL,
  PRIMARY KEY (symbol, tf, open_time)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS conflicts (symbol TEXT, tf TEXT, open_time INTEGER, stored TEXT, incoming TEXT, seen_at INTEGER);
CREATE TABLE IF NOT EXISTS ingest_log (id INTEGER PRIMARY KEY AUTOINCREMENT, symbol TEXT, tf TEXT, server TEXT,
  terminal_build INTEGER, maxbars INTEGER, adapter TEXT, range_start INTEGER, range_end INTEGER, received INTEGER,
  rows_new INTEGER, conflicts INTEGER, rejected INTEGER, unclosed INTEGER, started_at INTEGER, finished_at INTEGER,
  status TEXT, note TEXT);
CREATE TABLE IF NOT EXISTS quality (symbol TEXT, tf TEXT, checked_at INTEGER, report TEXT, PRIMARY KEY (symbol, tf));
CREATE TABLE IF NOT EXISTS specs (symbol TEXT PRIMARY KEY, spec TEXT NOT NULL, saved_at INTEGER NOT NULL);
"""


def default_path() -> Path:
    return Path(os.environ.get("MT5_HISTORY_DB") or Path.home() / "cp-private" / "mt5" / "history.db")


class MT5History:
    def __init__(self, path: str | Path | None = None, clock=time.time):
        self.path = Path(path) if path else default_path()
        self.clock = clock
        if str(self.path) != ":memory:":
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self._mem = sqlite3.connect(":memory:") if str(self.path) == ":memory:" else None
        with self._db() as con:
            con.executescript(SCHEMA)

    @contextmanager
    def _db(self):
        con = self._mem or sqlite3.connect(self.path, timeout=60)
        try:
            if self._mem is None:
                con.execute("PRAGMA journal_mode=WAL")
                con.execute("PRAGMA synchronous=NORMAL")
            yield con
            con.commit()
        finally:
            if self._mem is None:
                con.close()

    # ------------------------------------------------------------------------------------------------ запись
    def write(self, symbol: str, tf: str, bars: list[dict]) -> dict:
        now_ms = int(self.clock() * 1000)
        closed = [b for b in bars if b["closed"]]
        good, rejected = [], 0
        for b in closed:
            o, h, lo, c = b["open"], b["high"], b["low"], b["close"]
            if not (min(o, h, lo, c) > 0 and h >= max(o, c) - 1e-12 and lo <= min(o, c) + 1e-12) \
                    or b["open_time_ms"] > now_ms:
                rejected += 1                      # невозможная свеча или метка из будущего — не сохраняется
                continue
            good.append(b)
        new = conflicts = 0
        with self._db() as con:
            for b in good:
                row = (symbol, tf, b["open_time_ms"], b["open"], b["high"], b["low"], b["close"], b["tick_volume"],
                       b["spread_points"], b["real_volume"], int(bool(b.get("tz_uncertain"))), now_ms)
                cur = con.execute("INSERT OR IGNORE INTO bars VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", row)
                if cur.rowcount:
                    new += 1
                    continue
                old = con.execute("SELECT open, high, low, close FROM bars WHERE symbol=? AND tf=? AND open_time=?",
                                  (symbol, tf, b["open_time_ms"])).fetchone()
                inc = (b["open"], b["high"], b["low"], b["close"])
                if old and any(abs(x - y) > 1e-9 * max(1.0, abs(x)) for x, y in zip(old, inc)):
                    conflicts += 1
                    con.execute("INSERT INTO conflicts VALUES (?,?,?,?,?,?)",
                                (symbol, tf, b["open_time_ms"], json.dumps(old), json.dumps(inc), now_ms))
        return {"received": len(bars), "unclosed": len(bars) - len(closed), "rejected": rejected, "new": new,
                "conflicts": conflicts}

    def save_spec(self, spec: dict) -> None:
        with self._db() as con:
            con.execute("INSERT OR REPLACE INTO specs VALUES (?,?,?)",
                        (spec["name"], json.dumps(spec, ensure_ascii=False, default=str), int(self.clock())))

    def spec(self, symbol: str) -> dict | None:
        with self._db() as con:
            r = con.execute("SELECT spec FROM specs WHERE symbol=?", (symbol,)).fetchone()
        return json.loads(r[0]) if r else None

    # ------------------------------------------------------------------------------------------------ чтение
    def bars(self, symbol: str, tf: str, start_ms: int | None = None, end_ms: int | None = None, *,
             allow_tz_uncertain: bool = False) -> list[dict]:
        q = ("SELECT open_time, open, high, low, close, tick_volume, spread_points, real_volume, tz_uncertain "
             "FROM bars WHERE symbol=? AND tf=?")
        a: list = [symbol, tf]
        if start_ms is not None:
            q, a = q + " AND open_time>=?", a + [start_ms]
        if end_ms is not None:
            q, a = q + " AND open_time<?", a + [end_ms]
        with self._db() as con:
            rows = con.execute(q + " ORDER BY open_time", a).fetchall()
        keys = ("open_time_ms", "open", "high", "low", "close", "tick_volume", "spread_points", "real_volume",
                "tz_uncertain")
        out = [dict(zip(keys, r)) for r in rows]
        return out if allow_tz_uncertain else [b for b in out if not b["tz_uncertain"]]

    def span(self, symbol: str, tf: str) -> tuple[int | None, int | None, int]:
        with self._db() as con:
            r = con.execute("SELECT MIN(open_time), MAX(open_time), COUNT(*) FROM bars WHERE symbol=? AND tf=?",
                            (symbol, tf)).fetchone()
        return r[0], r[1], r[2]

    def inventory(self) -> list[dict]:
        with self._db() as con:
            rows = con.execute("SELECT symbol, tf, COUNT(*), MIN(open_time), MAX(open_time), SUM(tz_uncertain) "
                               "FROM bars GROUP BY symbol, tf ORDER BY symbol, tf").fetchall()
        return [{"symbol": r[0], "tf": r[1], "bars": r[2], "first": _iso(r[3]), "last": _iso(r[4]),
                 "tz_uncertain": r[5]} for r in rows]

    def size_mb(self) -> float:
        return sum(Path(str(self.path) + s).stat().st_size for s in ("", "-wal", "-shm")
                   if Path(str(self.path) + s).exists()) / 1e6 if self._mem is None else 0.0

    # ---------------------------------------------------------------------------------------------- импорт
    def import_series(self, client, symbol: str, tf: str, *, start_utc_s: int | None = None,
                      chunk_bars: int = 50_000) -> dict:
        """Загрузить всю доступную историю (или от последней сохранённой свечи) кусками назад/вперёд."""
        t0 = int(self.clock())
        term = client.mt5.terminal_info()
        maxbars = getattr(term, "maxbars", None) if term is not None else None
        first, last, have = self.span(symbol, tf)
        step = TF_SECONDS[tf]
        end = int(self.clock())
        totals = {"received": 0, "unclosed": 0, "rejected": 0, "new": 0, "conflicts": 0}
        ranges = []
        if last is not None:                                   # обновление: от последней свечи до сейчас
            ranges.append((last // 1000, end))
            lo_end = first // 1000                             # и дозагрузка глубже первой сохранённой
        else:
            lo_end = end
        floor = max(EARLIEST, start_utc_s or EARLIEST)
        b = lo_end
        while b > floor:                                       # назад кусками, пока сервер отдаёт данные
            a = max(floor, b - chunk_bars * step)
            ranges.append((a, b))
            b = a
        empty_streak, status, note = 0, "ok", ""
        for a, b in ranges:
            try:
                bars = client.rates(symbol, tf, a, b)
            except MT5Unavailable as e:
                status, note = "partial", str(e)[:200]
                break
            r = self.write(symbol, tf, bars)
            for k in totals:
                totals[k] += r[k]
            if b <= lo_end:                                    # кусок «вглубь»
                empty_streak = empty_streak + 1 if not bars else 0
                if empty_streak >= 2:                          # два пустых куска подряд — глубже данных нет
                    break
        with self._db() as con:
            con.execute("INSERT INTO ingest_log (symbol, tf, server, terminal_build, maxbars, adapter, range_start, "
                        "range_end, received, rows_new, conflicts, rejected, unclosed, started_at, finished_at, "
                        "status, note) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (symbol, tf, client.server, getattr(term, "build", None) if term is not None else None,
                         maxbars, ADAPTER_VERSION, floor, end, totals["received"], totals["new"], totals["conflicts"],
                         totals["rejected"], totals["unclosed"], t0, int(self.clock()), status, note))
        f, l, n = self.span(symbol, tf)
        return {"symbol": symbol, "tf": tf, **totals, "stored": n, "first": _iso(f), "last": _iso(l),
                "maxbars": maxbars, "status": status, "note": note}

    # --------------------------------------------------------------------------------------------- качество
    def check(self, symbol: str, tf: str) -> dict:
        bars = self.bars(symbol, tf, allow_tz_uncertain=True)
        rep = quality(bars, tf, now_s=self.clock())
        with self._db() as con:
            n_conf = con.execute("SELECT COUNT(*) FROM conflicts WHERE symbol=? AND tf=?", (symbol, tf)).fetchone()[0]
            con.execute("INSERT OR REPLACE INTO quality VALUES (?,?,?,?)",
                        (symbol, tf, int(self.clock()), json.dumps({**rep, "conflicts": n_conf}, ensure_ascii=False)))
        return {**rep, "conflicts": n_conf, "symbol": symbol, "tf": tf}

    def quality_reports(self) -> list[dict]:
        with self._db() as con:
            rows = con.execute("SELECT symbol, tf, checked_at, report FROM quality ORDER BY symbol, tf").fetchall()
        return [{"symbol": r[0], "tf": r[1], "checked_at": r[2], **json.loads(r[3])} for r in rows]


def _iso(ms) -> str | None:
    return None if ms is None else time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ms / 1000))


def quality(bars: list[dict], tf: str, *, now_s: float) -> dict:
    """Полнота и аномалии ряда. Пропуски классифицируются: выходные, ежедневный перерыв сессии (повторяется
    в одно и то же время суток), неожиданный. Аномалии: всплеск диапазона/скачок цены, всплеск спреда."""
    n = len(bars)
    if n < 3:
        return {"status": "insufficient", "bars": n}
    step = TF_SECONDS[tf] * 1000
    t = np.array([b["open_time_ms"] for b in bars], dtype=np.int64)
    h = np.array([b["high"] for b in bars])
    lo = np.array([b["low"] for b in bars])
    c = np.array([b["close"] for b in bars])
    sp = np.array([b["spread_points"] for b in bars], dtype=float)
    issues = {"non_monotonic": int(np.sum(np.diff(t) <= 0)), "future": int(np.sum(t > now_s * 1000)),
              "tz_uncertain": int(sum(b.get("tz_uncertain", 0) for b in bars))}
    gaps = {"weekend": 0, "daily_break": 0, "unexpected": 0}
    unexpected = []
    if tf not in ("1d", "1w"):
        d = np.diff(t)
        idx = np.flatnonzero(d > step)
        tod = (t[idx] + step) % 86_400_000                     # время суток начала пропуска
        days = max(1, (t[-1] - t[0]) / 86_400_000)
        vals, cnt = np.unique(tod, return_counts=True)
        recurring = set(vals[cnt >= max(3, 0.2 * days * 5 / 7)].tolist())
        for i, k in zip(idx, tod):
            a, b = int(t[i] + step), int(t[i + 1])
            wd_a = time.gmtime(a / 1000).tm_wday
            span_days = (b - a) / 86_400_000
            if (wd_a in (4, 5, 6) and span_days <= 3.2) or (b - a) >= 2 * 86_400_000 and wd_a >= 4:
                gaps["weekend"] += 1
            elif int(k) in recurring:
                gaps["daily_break"] += 1
            else:
                gaps["unexpected"] += 1
                if len(unexpected) < 20:
                    unexpected.append({"from": _iso(a), "to": _iso(b), "bars_missing": int((b - a) // step)})
    rng = h - lo
    med_r = float(np.median(rng[rng > 0])) if np.any(rng > 0) else 0.0
    ret = np.abs(np.diff(np.log(c)))
    med_ret = float(np.median(ret[ret > 0])) if np.any(ret > 0) else 0.0
    spikes = int(np.sum(rng > 15 * med_r)) if med_r else 0
    jumps = int(np.sum(ret > 15 * med_ret)) if med_ret else 0
    med_sp = float(np.median(sp)) if len(sp) else 0.0
    spread_spikes = int(np.sum(sp > 20 * max(med_sp, 1.0)))
    expected = (t[-1] - t[0]) // step + 1
    status = "ok"
    if issues["non_monotonic"] or issues["future"]:
        status = "rejected"
    elif gaps["unexpected"] > 0.01 * n or spikes + jumps > 0.001 * n:
        status = "warning"
    return {"status": status, "bars": n, "first": _iso(int(t[0])), "last": _iso(int(t[-1])),
            "coverage_of_calendar": round(n / expected, 4), "gaps": gaps, "unexpected_gaps_sample": unexpected,
            "range_spikes": spikes, "price_jumps": jumps, "spread_median_points": med_sp,
            "spread_spikes": spread_spikes, **issues,
            "note": "цены — BID демо-сервера; пропуски выходных и ежедневных перерывов сессии — норма"}
