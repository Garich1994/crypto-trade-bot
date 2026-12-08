"""Перспективная (forward) проверка стратегий (Phase 05.1 §7).

Все исторические периоды основных монет уже использованы, поэтому независимая проверка возможна только на данных,
которых ещё нет. Порядок:

1. **Регистрация плана** (`make_forward_protocol` + `Store.register_protocol`) — ДО начала наблюдения:
   замороженная версия стратегии (имя, версия, параметры, хеш кода правила и хеш кода движка), критерии успеха,
   дата начала (строго в будущем), ФИКСИРОВАННАЯ дата конца (нет «остановки, когда результат понравится»),
   минимальный период и минимальное число сделок. Пороги-минимумы: не меньше `MIN_DAYS` дней и `MIN_TRADES`
   сделок — несколько новых дней не являются статистической выборкой.
2. **Накопление данных** (`CandleJournal.append`) — только закрытые свечи, только из источника, разрешённого
   Source Policy для сбора и хранения; каждая свеча записывается один раз (повторная запись с другими значениями
   не перезаписывает, а попадает в журнал конфликтов); цепочка хешей делает подмену заметной. Журнал
   неизменяем (триггеры UPDATE/DELETE).
3. **Статус** (`status`) — сколько баров накоплено и сколько осталось ждать. Статус НЕ показывает цены и
   результаты стратегии: подглядывание в результат до конца периода — то же переобучение.
4. **Оценка** (`evaluate`) — только когда период закончился и покрытие данных достаточно: обычный подтверждающий
   прогон `run_workflow` с загрузчиком из журнала (резервирование периода — до чтения данных).

Сбор данных здесь не запускается. Будущий фоновый сборщик должен работать на существующем сервере (не на
компьютере владельца) и вызывать `CandleJournal.append`; тяжёлые прогоны можно выполнять локально.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from contextlib import contextmanager

import numpy as np

from backtest_engine import protocol as px
from backtest_engine.data import Series, tf_ms

MIN_DAYS = 90.0
MIN_TRADES = 30
MIN_COVERAGE = 0.98

SCHEMA = """
CREATE TABLE IF NOT EXISTS fw_candles (
  source TEXT NOT NULL, market TEXT NOT NULL, symbol TEXT NOT NULL, tf TEXT NOT NULL, open_time INTEGER NOT NULL,
  o REAL NOT NULL, h REAL NOT NULL, l REAL NOT NULL, c REAL NOT NULL, v REAL NOT NULL, qv REAL,
  recorded_at REAL NOT NULL, row_sha TEXT NOT NULL, chain_sha TEXT NOT NULL,
  PRIMARY KEY (source, market, symbol, tf, open_time));
CREATE TABLE IF NOT EXISTS fw_conflicts (
  source TEXT NOT NULL, market TEXT NOT NULL, symbol TEXT NOT NULL, tf TEXT NOT NULL, open_time INTEGER NOT NULL,
  recorded_at REAL NOT NULL, row TEXT NOT NULL, kept_sha TEXT NOT NULL);
CREATE TRIGGER IF NOT EXISTS fw_candles_no_update BEFORE UPDATE ON fw_candles
  BEGIN SELECT RAISE(ABORT, 'журнал свечей неизменяем'); END;
CREATE TRIGGER IF NOT EXISTS fw_candles_no_delete BEFORE DELETE ON fw_candles
  BEGIN SELECT RAISE(ABORT, 'журнал свечей неизменяем'); END;
CREATE TRIGGER IF NOT EXISTS fw_conflicts_no_update BEFORE UPDATE ON fw_conflicts
  BEGIN SELECT RAISE(ABORT, 'журнал конфликтов неизменяем'); END;
CREATE TRIGGER IF NOT EXISTS fw_conflicts_no_delete BEFORE DELETE ON fw_conflicts
  BEGIN SELECT RAISE(ABORT, 'журнал конфликтов неизменяем'); END;
-- Момент НАЧАЛА СБОРА каждого ряда (фиксируется один раз, отдельно от регистрации исследований).
CREATE TABLE IF NOT EXISTS fw_collection (
  source TEXT NOT NULL, market TEXT NOT NULL, symbol TEXT NOT NULL, tf TEXT NOT NULL,
  started_at REAL NOT NULL, first_open_time INTEGER NOT NULL, collector TEXT,
  PRIMARY KEY (source, market, symbol, tf));
CREATE TRIGGER IF NOT EXISTS fw_collection_no_update BEFORE UPDATE ON fw_collection
  BEGIN SELECT RAISE(ABORT, 'момент начала сбора неизменяем'); END;
CREATE TRIGGER IF NOT EXISTS fw_collection_no_delete BEFORE DELETE ON fw_collection
  BEGIN SELECT RAISE(ABORT, 'момент начала сбора неизменяем'); END;
"""


class ForwardError(Exception):
    pass


def _policy_allows(source: str, market: str) -> bool:
    """Сбор и хранение разрешены? Источник «только для владельца» (Gemini) — по Source Policy MDE, только внутри
    личного режима (owner_scope) и только для личных видов использования. Остальные — по Source Policy production
    (core/data_policy.py). Нет политики — нет."""
    from market_data import source_policy as msp
    pol = msp.get(source)
    if pol is not None and pol.private_only:
        return msp.in_owner_scope() and all(msp.allowed(source, pu, market) for pu in
                                            ("collect", "private_store", "private_research"))
    try:
        from core import data_policy
    except ImportError:
        return False
    return all(data_policy.allowed(source, pu, market=market) for pu in ("collect", "store", "research"))


def make_forward_protocol(*, start_ms: int, min_days: float, min_trades: int, now_ms: int | None = None,
                          **kw) -> px.Protocol:
    """Перспективный протокол: начало строго в будущем, конец = начало + min_days (фиксирован заранее)."""
    now = int(time.time() * 1000) if now_ms is None else int(now_ms)
    if min_days < MIN_DAYS:
        raise ForwardError(f"минимальный период перспективной проверки — {MIN_DAYS:.0f} дней")
    if min_trades < MIN_TRADES:
        raise ForwardError(f"минимальное число сделок — {MIN_TRADES}")
    step = tf_ms(kw["tf"])
    if start_ms % step:
        raise ForwardError("дата начала должна совпадать с началом бара таймфрейма")
    if start_ms <= now:
        raise ForwardError("дата начала наблюдения должна быть в будущем (регистрация — до данных)")
    end_ms = int(start_ms + min_days * 86_400_000)
    end_ms -= end_ms % step
    kw.setdefault("dataset", dataset_id(kw["source"], kw["market"], kw["tf"]))
    return px.make_protocol(start_ms=int(start_ms), end_ms=end_ms, kind="prospective", min_days=float(min_days),
                            min_trades=int(min_trades), **kw)


def dataset_id(source: str, market: str, tf: str) -> str:
    return f"forward:{source}/{market}/{tf}"


class CandleJournal:
    def __init__(self, store):
        self.path = store.path
        with self._db() as con:
            con.executescript(SCHEMA)

    @contextmanager
    def _db(self):
        con = sqlite3.connect(self.path, timeout=30)
        con.row_factory = sqlite3.Row
        try:
            yield con
            con.commit()
        finally:
            con.close()

    @staticmethod
    def _row_sha(row: tuple) -> str:
        return hashlib.sha256(json.dumps([repr(x) for x in row]).encode()).hexdigest()[:24]

    def append(self, *, source: str, market: str, symbol: str, tf: str, candles, now_ms: int | None = None,
               policy_check=_policy_allows, collector: str | None = None) -> dict:
        """Добавить закрытые свечи (строки Binance: [open_time, o, h, l, c, v, close_time, qv, ...])."""
        if not policy_check(source, market):
            raise ForwardError(f"Source Policy не разрешает сбор и хранение {source}/{market} — данные не пишутся")
        step = tf_ms(tf)
        now = int(time.time() * 1000) if now_ms is None else int(now_ms)
        sym = symbol.upper()
        added = skipped_open = same = conflicts = 0
        with self._db() as con:
            last = con.execute("SELECT chain_sha, open_time FROM fw_candles WHERE source=? AND market=? AND symbol=? "
                               "AND tf=? ORDER BY open_time DESC LIMIT 1", (source, market, sym, tf)).fetchone()
            chain = last["chain_sha"] if last else "genesis"
            last_t = last["open_time"] if last else None
            started = con.execute("SELECT 1 FROM fw_collection WHERE source=? AND market=? AND symbol=? AND tf=?",
                                  (source, market, sym, tf)).fetchone() is not None
            for c in sorted(candles, key=lambda r: int(r[0])):
                t = int(c[0])
                if t % step or t + step > now:
                    skipped_open += 1                 # незакрытая свеча или чужая сетка времени
                    continue
                o, h, lo, cl, v = (float(c[i]) for i in range(1, 6))
                qv = float(c[7]) if len(c) > 7 and c[7] is not None else None
                if not (h >= max(o, cl) and lo <= min(o, cl) and lo > 0 and v >= 0):
                    raise ForwardError(f"{sym} {t}: некорректная свеча")
                row = (t, o, h, lo, cl, v, qv)
                rs = self._row_sha(row)
                old = con.execute("SELECT row_sha FROM fw_candles WHERE source=? AND market=? AND symbol=? AND tf=? "
                                  "AND open_time=?", (source, market, sym, tf, t)).fetchone()
                if old is not None:
                    if old["row_sha"] == rs:
                        same += 1
                    else:
                        conflicts += 1
                        con.execute("INSERT INTO fw_conflicts VALUES (?,?,?,?,?,?,?,?)",
                                    (source, market, sym, tf, t, time.time(), json.dumps(row), old["row_sha"]))
                    continue
                if last_t is not None and t < last_t:
                    conflicts += 1                    # «задним числом» в середину цепочки не вставляем
                    con.execute("INSERT INTO fw_conflicts VALUES (?,?,?,?,?,?,?,?)",
                                (source, market, sym, tf, t, time.time(), json.dumps(row), "late-insert"))
                    continue
                chain = hashlib.sha256((chain + rs).encode()).hexdigest()[:24]
                con.execute("INSERT INTO fw_candles VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                            (source, market, sym, tf, t, o, h, lo, cl, v, qv, time.time(), rs, chain))
                if not started:                       # первая записанная свеча ряда = начало сбора
                    con.execute("INSERT INTO fw_collection VALUES (?,?,?,?,?,?,?)",
                                (source, market, sym, tf, time.time(), t, collector))
                    started = True
                last_t = t
                added += 1
        return {"added": added, "unclosed_or_off_grid": skipped_open, "duplicates": same, "conflicts": conflicts,
                "chain": chain}

    def _rows(self, source, market, symbol, tf, start_ms, end_ms):
        with self._db() as con:
            return con.execute("SELECT * FROM fw_candles WHERE source=? AND market=? AND symbol=? AND tf=? AND "
                               "open_time>=? AND open_time<? ORDER BY open_time",
                               (source, market, symbol.upper(), tf, int(start_ms), int(end_ms))).fetchall()

    def collection_start(self, source: str, market: str, symbol: str, tf: str) -> dict | None:
        """Когда начат сбор ряда (время записи первой свечи) — отдельно от регистрации исследований."""
        with self._db() as con:
            r = con.execute("SELECT * FROM fw_collection WHERE source=? AND market=? AND symbol=? AND tf=?",
                            (source, market, symbol.upper(), tf)).fetchone()
        return None if r is None else dict(r)

    def verify_chain(self, source: str, market: str, symbol: str, tf: str) -> bool:
        chain = "genesis"
        for r in self._rows(source, market, symbol, tf, 0, 2 ** 62):
            row = (r["open_time"], r["o"], r["h"], r["l"], r["c"], r["v"], r["qv"])
            if self._row_sha(row) != r["row_sha"]:
                return False
            chain = hashlib.sha256((chain + r["row_sha"]).encode()).hexdigest()[:24]
            if chain != r["chain_sha"]:
                return False
        return True

    def status(self, protocol: px.Protocol, now_ms: int | None = None) -> dict:
        """Ход наблюдения БЕЗ цен и результатов: число баров, покрытие, сколько ждать."""
        now = int(time.time() * 1000) if now_ms is None else int(now_ms)
        step = tf_ms(protocol.tf)
        expected = max(0, (protocol.end_ms - protocol.start_ms) // step)
        elapsed = max(0, (min(now, protocol.end_ms) - protocol.start_ms) // step)
        per = {}
        for s in protocol.symbols:
            n = len(self._rows(protocol.source, protocol.market, s, protocol.tf, protocol.start_ms, protocol.end_ms))
            per[s] = {"bars": n, "coverage_so_far": (n / elapsed) if elapsed else None,
                      "chain_ok": self.verify_chain(protocol.source, protocol.market, s, protocol.tf)}
        cov = min((v["bars"] / expected for v in per.values()), default=0.0) if expected else 0.0
        finished = now >= protocol.end_ms
        state = "registered" if now < protocol.start_ms else ("observing" if not finished else
                ("ready" if cov >= MIN_COVERAGE and all(v["chain_ok"] for v in per.values()) else "insufficient_data"))
        starts = {s: self.collection_start(protocol.source, protocol.market, s, protocol.tf) for s in protocol.symbols}
        return {"protocol": protocol.hash, "state": state, "start_ms": protocol.start_ms, "end_ms": protocol.end_ms,
                "collection_started": {s: (v["started_at"] if v else None) for s, v in starts.items()},
                "days_total": (protocol.end_ms - protocol.start_ms) / 86_400_000,
                "days_left": max(0.0, (protocol.end_ms - now) / 86_400_000), "expected_bars": expected,
                "coverage": cov, "symbols": per,
                "note": "Статус не показывает цены и результаты стратегии до конца периода."}

    def loader(self, protocol: px.Protocol):
        """Загрузчик для run_workflow: ряды из журнала за период протокола (метка historical)."""
        def load() -> list[Series]:
            out = []
            for s in protocol.symbols:
                rows = self._rows(protocol.source, protocol.market, s, protocol.tf, protocol.start_ms, protocol.end_ms)
                if not rows:
                    raise ForwardError(f"{s}: нет данных в журнале")
                a = np.array([(r["open_time"], r["o"], r["h"], r["l"], r["c"], r["v"],
                               r["qv"] if r["qv"] is not None else np.nan) for r in rows], dtype=float)
                out.append(Series(s, protocol.tf, a[:, 0].astype(np.int64), a[:, 1], a[:, 2], a[:, 3], a[:, 4],
                                  a[:, 5], a[:, 6], label="historical", source=protocol.source,
                                  dataset_id=dataset_id(protocol.source, protocol.market, protocol.tf)))
            return out
        return load


def register_forward(store, journal: CandleJournal, protocol: px.Protocol, *, owner_user_id: int,
                     now_ms: int | None = None) -> dict:
    """Предрегистрация перспективной проверки. Часы не запускаются задним числом: начало наблюдения — строго
    в будущем относительно момента регистрации (make_forward_protocol) и не раньше начала сбора, если сбор уже идёт.
    Момент регистрации (Store) и момент начала сбора (журнал) хранятся раздельно."""
    now = int(time.time() * 1000) if now_ms is None else int(now_ms)
    if protocol.kind != "prospective":
        raise ForwardError("регистрируется только перспективный протокол")
    if protocol.start_ms <= now:
        raise ForwardError("начало наблюдения уже наступило — регистрация задним числом запрещена")
    for s in protocol.symbols:
        cs = journal.collection_start(protocol.source, protocol.market, s, protocol.tf)
        if cs is not None and protocol.start_ms < int(cs["started_at"] * 1000):
            raise ForwardError(f"{s}: начало наблюдения раньше начала сбора")
    h = store.register_protocol(protocol, owner_user_id)
    return {"protocol": h, "registered_at_ms": now, "start_ms": protocol.start_ms, "end_ms": protocol.end_ms,
            "collection_started": {s: (journal.collection_start(protocol.source, protocol.market, s, protocol.tf)
                                       or {}).get("started_at") for s in protocol.symbols}}


def evaluate(journal: CandleJournal, protocol: px.Protocol, strategies, *, now_ms: int | None = None, **kw) -> dict:
    """Подтверждающий прогон плана — только после конца периода и при достаточном покрытии данных."""
    from backtest_engine.runner import run_workflow
    st = journal.status(protocol, now_ms)
    if st["state"] != "ready":
        return {"status": "NOT_READY", "forward_status": st}
    return run_workflow(journal.loader(protocol), strategies, mode="confirmatory", protocol=protocol, now_ms=now_ms,
                        **kw)
