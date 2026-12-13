"""Журнал Shadow Trading: варианты (виртуальные портфели), виртуальные сделки, отметки решённых баров, поправки,
версии модели.

Отдельный файл SQLite вне git (`~/cp-private/mt5/shadow.db`) — никаких общих блокировок с базами отдела.
Контур варианта и его сделок совпадает всегда (смешать контуры на уровне записи нельзя). Сделка уникальна по
(вариант, инструмент, бар условия).

Неизменяемость (с модели p2-shadow-2; строки p2-shadow-1 — без `created_at` — хранятся как были):
* поля входа (сторона, бар условия, время и цена входа, начальный стоп `stop`, цель, риск) и контекст (кластер,
  режим, W1) записываются один раз;
* закрытая сделка заморожена целиком; открытая получает только поля сопровождения и выхода (`stop_last`, MFE/MAE,
  статус, выход, результат);
* повторный расчёт, давший другое значение, НЕ перезаписывает запись — в `trade_corrections` добавляется строка
  (старое и новое значение, версия модели, причина); таблица поправок только пополняется;
* то же обеспечивают триггеры SQLite (обновление замороженного поля и удаление записи прерываются).
Записи не удаляются: пересчёт после изменения модели — новая версия модели (новые идентификаторы вариантов).
"""
from __future__ import annotations

import hashlib
import json
import math
import sqlite3
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

from brokers.mt5.shadow import CONTOURS

SCHEMA = """
CREATE TABLE IF NOT EXISTS variants (
  variant_id TEXT PRIMARY KEY, contour TEXT NOT NULL, family TEXT NOT NULL, tf TEXT NOT NULL, policy TEXT NOT NULL,
  params TEXT NOT NULL, version TEXT NOT NULL, registered_at INTEGER NOT NULL, start_t INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS trades (
  trade_id TEXT PRIMARY KEY, variant_id TEXT NOT NULL, contour TEXT NOT NULL, cluster TEXT NOT NULL,
  family TEXT NOT NULL, tf TEXT NOT NULL, policy TEXT NOT NULL, symbol TEXT NOT NULL, side INTEGER NOT NULL,
  signal_t INTEGER NOT NULL, entry_t INTEGER NOT NULL, exit_t INTEGER, status TEXT NOT NULL, reason TEXT,
  entry_px REAL, exit_px REAL, stop REAL, target REAL, r REAL, pnl_usd REAL, risk_usd REAL, cost_r REAL,
  mfe_r REAL, mae_r REAL, regime TEXT, w1 TEXT, updated_at INTEGER NOT NULL,
  UNIQUE (variant_id, symbol, signal_t));
CREATE INDEX IF NOT EXISTS trades_contour ON trades(contour, status);
CREATE TABLE IF NOT EXISTS runs (
  run_id TEXT PRIMARY KEY, contour TEXT NOT NULL, started_at INTEGER NOT NULL, finished_at INTEGER, note TEXT);
CREATE TABLE IF NOT EXISTS marks (
  variant_id TEXT NOT NULL, symbol TEXT NOT NULL, decided_t INTEGER NOT NULL, updated_at INTEGER NOT NULL,
  PRIMARY KEY (variant_id, symbol));
CREATE TABLE IF NOT EXISTS trade_corrections (
  corr_id INTEGER PRIMARY KEY AUTOINCREMENT, trade_id TEXT NOT NULL, variant_id TEXT NOT NULL,
  model_version TEXT NOT NULL, kind TEXT NOT NULL, reason TEXT NOT NULL, diffs TEXT NOT NULL, diff_sha TEXT NOT NULL,
  ts INTEGER NOT NULL, UNIQUE (trade_id, kind, diff_sha));
CREATE TABLE IF NOT EXISTS model_versions (
  version TEXT PRIMARY KEY, introduced_at INTEGER NOT NULL, status TEXT NOT NULL, limitations TEXT NOT NULL);
"""
#: колонки, добавленные моделью p2-shadow-2 (ALTER TABLE … ADD COLUMN — без перезаписи таблицы; старый код
#: проекта пишет в trades по явному списку колонок, поэтому продолжает работать)
NEW_TRADE_COLUMNS = (("stop_last", "REAL"), ("created_at", "INTEGER"))
TRIGGERS = """
CREATE TRIGGER IF NOT EXISTS trades_frozen BEFORE UPDATE ON trades
WHEN OLD.created_at IS NOT NULL AND (OLD.status = 'closed'
  OR NEW.side IS NOT OLD.side OR NEW.signal_t IS NOT OLD.signal_t OR NEW.entry_t IS NOT OLD.entry_t
  OR NEW.entry_px IS NOT OLD.entry_px OR NEW.stop IS NOT OLD.stop OR NEW.target IS NOT OLD.target
  OR NEW.risk_usd IS NOT OLD.risk_usd OR NEW.variant_id IS NOT OLD.variant_id OR NEW.symbol IS NOT OLD.symbol
  OR NEW.contour IS NOT OLD.contour OR NEW.cluster IS NOT OLD.cluster OR NEW.created_at IS NOT OLD.created_at)
BEGIN SELECT RAISE(ABORT, 'shadow: trade row is frozen'); END;
CREATE TRIGGER IF NOT EXISTS trades_keep BEFORE DELETE ON trades WHEN OLD.created_at IS NOT NULL
BEGIN SELECT RAISE(ABORT, 'shadow: trade rows are never deleted'); END;
CREATE TRIGGER IF NOT EXISTS corrections_no_update BEFORE UPDATE ON trade_corrections
BEGIN SELECT RAISE(ABORT, 'shadow: corrections are append-only'); END;
CREATE TRIGGER IF NOT EXISTS corrections_no_delete BEFORE DELETE ON trade_corrections
BEGIN SELECT RAISE(ABORT, 'shadow: corrections are append-only'); END;
"""
FIELDS = ("trade_id", "variant_id", "contour", "cluster", "family", "tf", "policy", "symbol", "side", "signal_t",
          "entry_t", "exit_t", "status", "reason", "entry_px", "exit_px", "stop", "target", "r", "pnl_usd",
          "risk_usd", "cost_r", "mfe_r", "mae_r", "regime", "w1", "updated_at", "stop_last", "created_at")
#: записываются один раз
ENTRY_FIELDS = ("side", "signal_t", "entry_t", "entry_px", "stop", "target", "risk_usd")
CONTEXT_FIELDS = ("cluster", "regime", "w1")
#: у открытой позиции обновляются, у закрытой заморожены
RESULT_FIELDS = ("status", "exit_t", "reason", "exit_px", "r", "pnl_usd", "cost_r", "mfe_r", "mae_r", "stop_last")

#: версии модели и их ограничения (для отчёта владельцу; формулировки — без призывов)
LIMITATIONS = {
    "p2-shadow-1": "модель p2-shadow-1: фильтр аномалий смотрел на будущие бары; спред D1/H4 брался по последним "
                   "500 наблюдениям M15 и применялся ко всей истории; нижняя граница спреда и проскальзывание — по "
                   "медиане всего загруженного окна; окно загрузки D1 и W1 сдвигалось с каждым проходом; время выхода "
                   "сделки, закрытой на последнем баре, менялось на следующем проходе; записи сделок могли "
                   "перезаписываться; комиссия $7 за лот и у XPTUSD/XPDUSD (лот — 1 унция) — результаты пригодны "
                   "только как ориентир",
    "p2-shadow-2": "модель p2-shadow-2: фильтр аномалий, опорный спред и проскальзывание — только по прошлым барам; "
                   "окно загрузки привязано к старту варианта; записи сделок не перезаписываются (расхождения — в "
                   "trade_corrections). Допущения: исполнение по открытию следующего бара без задержки прохода; "
                   "спред бара MT5 — минимальный за бар; свопы по текущим ставкам; комиссия $7 за лот за круг — "
                   "допущение (на демо-счёте её нет)",
}


def default_path() -> Path:
    return Path.home() / "cp-private" / "mt5" / "shadow.db"


def sha(obj) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True, ensure_ascii=False, default=str).encode()).hexdigest()[:16]


def cluster_key(family: str, signal_params: dict, tf: str, symbol: str, signal_t: int) -> str:
    """Один и тот же момент условия: варианты R:R, стопа и сопровождения — один кластер (не независимы)."""
    return sha([family, {k: v for k, v in signal_params.items() if k not in ("rr", "stop_atr", "hold_bars")}, tf,
                symbol, int(signal_t)])


def trade_id(variant_id: str, symbol: str, signal_t: int) -> str:
    return "st_" + sha([variant_id, symbol, int(signal_t)])


def _same(a, b) -> bool:
    if a is None or b is None:
        return a is None and b is None
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return math.isclose(float(a), float(b), rel_tol=1e-9, abs_tol=1e-12)
    return a == b


def diff(old: dict, new: dict, fields) -> dict:
    return {f: [old.get(f), new.get(f)] for f in fields if f in new and not _same(old.get(f), new.get(f))}


class ShadowStore:
    def __init__(self, path: str | Path | None = None, clock=time.time):
        self.path = Path(path) if path else default_path()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.clock = clock
        with self._db() as c:
            c.executescript(SCHEMA)
            have = {r[1] for r in c.execute("PRAGMA table_info(trades)")}
            for col, typ in NEW_TRADE_COLUMNS:
                if col not in have:
                    c.execute(f"ALTER TABLE trades ADD COLUMN {col} {typ}")
            c.executescript(TRIGGERS)

    @contextmanager
    def _db(self):
        c = sqlite3.connect(self.path, timeout=30)
        c.row_factory = sqlite3.Row
        try:
            yield c
            c.commit()
        finally:
            c.close()

    # ---------------------------------------------------------------------------------------- версии модели
    def ensure_versions(self, current: str) -> list[dict]:
        """Регистрирует версии модели: текущая — current, остальные — superseded (строки не удаляются)."""
        now = int(self.clock())
        with self._db() as c:
            known = {r[0]: r[1] for r in c.execute("SELECT version, MIN(registered_at) FROM variants GROUP BY version")}
            for v in sorted(set(known) | {current} | set(LIMITATIONS)):
                if v not in known and v != current:
                    continue
                lim = LIMITATIONS.get(v, f"модель {v}: ограничения не описаны")
                c.execute("INSERT OR IGNORE INTO model_versions VALUES (?,?,?,?)",
                          (v, int(known.get(v) or now), "current" if v == current else "superseded", lim))
            c.execute("UPDATE model_versions SET status = CASE WHEN version=? THEN 'current' ELSE 'superseded' END",
                      (current,))
        return self.versions()

    def versions(self) -> list[dict]:
        with self._db() as c:
            return [dict(r) for r in c.execute("SELECT * FROM model_versions ORDER BY introduced_at, version")]

    def current_version(self) -> str | None:
        with self._db() as c:
            r = c.execute("SELECT version FROM model_versions WHERE status='current'").fetchone()
        return r[0] if r else None

    # ---------------------------------------------------------------------------------------- варианты
    def register(self, spec: dict, contour: str, start_t: int) -> dict:
        """Вариант регистрируется до данных: start_t записывается один раз (для shadow — момент регистрации)."""
        if contour not in CONTOURS:
            raise ValueError(f"контур {contour!r}: только {CONTOURS}")
        vid = "sv_" + sha([contour, spec["family"], spec["tf"], spec["policy"], spec["params"], spec["version"]])
        with self._db() as c:
            r = c.execute("SELECT * FROM variants WHERE variant_id=?", (vid,)).fetchone()
            if r is None:
                c.execute("INSERT INTO variants VALUES (?,?,?,?,?,?,?,?,?)",
                          (vid, contour, spec["family"], spec["tf"], spec["policy"],
                           json.dumps(spec["params"], sort_keys=True), spec["version"], int(self.clock()),
                           int(start_t)))
                r = c.execute("SELECT * FROM variants WHERE variant_id=?", (vid,)).fetchone()
        return dict(r)

    def variants(self, contour: str | None = None, version: str | None = None) -> list[dict]:
        q, a = "SELECT * FROM variants WHERE 1=1", []
        if contour:
            q, a = q + " AND contour=?", a + [contour]
        if version:
            q, a = q + " AND version=?", a + [version]
        with self._db() as c:
            return [dict(r) for r in c.execute(q + " ORDER BY variant_id", a)]

    def reset(self, contour: str) -> int:
        """Журнал не стирается (с p2-shadow-2): пересчёт после изменения модели — новая версия модели."""
        raise ValueError(f"контур {contour!r}: записи журнала не удаляются — пересчёт только новой версией модели")

    # ---------------------------------------------------------------------------------------- сделки
    def state(self, variant_id: str) -> dict[str, dict]:
        """По инструменту: открытая позиция (запись), время выхода последней закрытой, последний решённый бар."""
        out: dict[str, dict] = {}
        with self._db() as c:
            for r in c.execute("SELECT * FROM trades WHERE variant_id=? AND status='open' ORDER BY entry_t",
                               (variant_id,)):
                out.setdefault(r["symbol"], {})["open"] = dict(r)        # одна позиция; при нескольких — последняя
            for s, x in c.execute("SELECT symbol, MAX(exit_t) FROM trades WHERE variant_id=? AND status='closed' "
                                  "GROUP BY symbol", (variant_id,)):
                out.setdefault(s, {})["last_exit_t"] = int(x)
            for s, d in c.execute("SELECT symbol, decided_t FROM marks WHERE variant_id=?", (variant_id,)):
                out.setdefault(s, {})["decided_t"] = int(d)
        return out

    def last_exit(self, variant_id: str) -> dict[str, int]:
        return {s: v["last_exit_t"] for s, v in self.state(variant_id).items() if "last_exit_t" in v}

    def _correction(self, c, tid: str, variant: dict, kind: str, reason: str, diffs: dict, model_version: str,
                    now: int) -> int:
        cur = c.execute("INSERT OR IGNORE INTO trade_corrections (trade_id, variant_id, model_version, kind, reason, "
                        "diffs, diff_sha, ts) VALUES (?,?,?,?,?,?,?,?)",
                        (tid, variant["variant_id"], model_version, kind, reason,
                         json.dumps(diffs, ensure_ascii=False, default=str), sha(diffs), now))
        return cur.rowcount

    def record(self, variant: dict, trades: list[dict], *, marks: dict[str, int] | None = None,
               model_version: str | None = None) -> dict:
        """Запись прохода: новые сделки добавляются; у открытых обновляются только поля сопровождения и выхода;
        замороженные значения не меняются — расхождение пишется в trade_corrections. Отметки решённых баров
        (marks) только растут. Всё — одной транзакцией на вариант."""
        now = int(self.clock())
        mv = model_version or variant["version"]
        res = {"inserted": 0, "updated": 0, "unchanged": 0, "corrections": 0}
        with self._db() as c:
            for t in trades:
                if t.get("contour", variant["contour"]) != variant["contour"]:
                    raise ValueError("контур сделки не совпадает с контуром варианта")
                tid = trade_id(variant["variant_id"], t["symbol"], t["signal_t"])
                old = c.execute("SELECT * FROM trades WHERE trade_id=?", (tid,)).fetchone()
                if old is None:
                    row = {"trade_id": tid, "variant_id": variant["variant_id"], "contour": variant["contour"],
                           "family": variant["family"], "tf": variant["tf"], "policy": variant["policy"],
                           **{k: t.get(k) for k in FIELDS if k in t}, "updated_at": now, "created_at": now}
                    row["side"], row["signal_t"], row["entry_t"] = int(t["side"]), int(t["signal_t"]), int(t["entry_t"])
                    c.execute(f"INSERT INTO trades ({','.join(FIELDS)}) VALUES ({','.join('?' * len(FIELDS))})",
                              [row.get(k) for k in FIELDS])
                    res["inserted"] += 1
                    continue
                old = dict(old)
                if old.get("created_at") is None:            # строка старой модели — не трогается
                    res["corrections"] += self._correction(c, tid, variant, "legacy_row", "строка модели без "
                                                           "заморозки — пересчёт не записан", diff(old, t, ENTRY_FIELDS
                                                           + RESULT_FIELDS), mv, now)
                    continue
                d_entry = diff(old, t, ENTRY_FIELDS + CONTEXT_FIELDS)
                if old["status"] == "closed":
                    d_all = {**d_entry, **diff(old, t, RESULT_FIELDS)}
                    if d_all:
                        res["corrections"] += self._correction(c, tid, variant, "recompute_closed", "повторный расчёт "
                                                               "закрытой сделки дал другие значения", d_all, mv, now)
                    else:
                        res["unchanged"] += 1
                    continue
                if d_entry:
                    res["corrections"] += self._correction(c, tid, variant, "recompute_entry", "повторный расчёт "
                                                           "открытой позиции дал другие поля входа", d_entry, mv, now)
                upd = {f: t.get(f) for f in RESULT_FIELDS}
                if not diff(old, upd, RESULT_FIELDS):
                    res["unchanged"] += 1
                    continue
                c.execute(f"UPDATE trades SET {', '.join(f'{f}=?' for f in RESULT_FIELDS)}, updated_at=? "
                          "WHERE trade_id=? AND status='open'", [upd[f] for f in RESULT_FIELDS] + [now, tid])
                res["updated"] += 1
            for s, d in (marks or {}).items():
                c.execute("INSERT INTO marks VALUES (?,?,?,?) ON CONFLICT(variant_id, symbol) DO UPDATE SET "
                          "decided_t=MAX(decided_t, excluded.decided_t), updated_at=excluded.updated_at",
                          (variant["variant_id"], s, int(d), now))
        return res

    def audit(self, variant: dict, fresh: list[dict], symbols, *, model_version: str | None = None) -> int:
        """Сверка журнала с независимым пересчётом с начала варианта (по инструментам `symbols`): расхождения —
        строки trade_corrections (повтор одной и той же поправки не дублируется). Журнал не меняется."""
        now = int(self.clock())
        mv = model_version or variant["version"]
        symbols = set(symbols)
        n = 0
        with self._db() as c:
            rows = {(r["symbol"], int(r["signal_t"])): dict(r) for r in c.execute(
                "SELECT * FROM trades WHERE variant_id=? AND created_at IS NOT NULL", (variant["variant_id"],))
                if r["symbol"] in symbols}
            seen = set()
            for t in fresh:
                key = (t["symbol"], int(t["signal_t"]))
                seen.add(key)
                tid = trade_id(variant["variant_id"], *key)
                r = rows.get(key)
                if r is None:
                    n += self._correction(c, tid, variant, "not_in_journal", "пересчёт с начала нашёл сделку, "
                                          "которой нет в журнале", {f: [None, t.get(f)] for f in
                                          ("side", "entry_t", "entry_px", "status")}, mv, now)
                    continue
                fields = ENTRY_FIELDS + CONTEXT_FIELDS
                if r["status"] == "closed" or t["status"] != r["status"]:
                    fields += RESULT_FIELDS
                d = diff(r, t, fields)
                if d:
                    n += self._correction(c, tid, variant, "audit_mismatch", "пересчёт с начала расходится с "
                                          "журналом", d, mv, now)
            for key, r in rows.items():
                if key not in seen:
                    n += self._correction(c, r["trade_id"], variant, "not_reproduced", "сделка журнала не "
                                          "воспроизводится пересчётом с начала",
                                          {f: [r.get(f), None] for f in ("side", "entry_t", "entry_px", "status")},
                                          mv, now)
        return n

    def corrections(self, trade_id_: str | None = None) -> list[dict]:
        q, a = "SELECT * FROM trade_corrections", []
        if trade_id_:
            q, a = q + " WHERE trade_id=?", [trade_id_]
        with self._db() as c:
            return [dict(r) for r in c.execute(q + " ORDER BY corr_id", a)]

    def trades(self, contour: str, *, status: str | None = "closed", version: str | None = None) -> list[dict]:
        if contour not in CONTOURS:
            raise ValueError(contour)
        q = "SELECT t.*, v.version FROM trades t JOIN variants v USING(variant_id) WHERE t.contour=?"
        a: list = [contour]
        if status:
            q, a = q + " AND t.status=?", a + [status]
        if version:
            q, a = q + " AND v.version=?", a + [version]
        with self._db() as c:
            return [dict(r) for r in c.execute(q + " ORDER BY t.entry_t, t.symbol", a)]

    def counts(self, version: str | None = None) -> dict:
        q, a = ("SELECT t.contour, t.status, COUNT(*) FROM trades t JOIN variants v USING(variant_id)", [])
        if version:
            q, a = q + " WHERE v.version=?", [version]
        with self._db() as c:
            return {f"{r[0]}:{r[1]}": r[2] for r in c.execute(q + " GROUP BY t.contour, t.status", a)}

    def start_run(self, contour: str, note: str = "") -> str:
        rid = "sr_" + uuid.uuid4().hex[:16]
        with self._db() as c:
            c.execute("INSERT INTO runs VALUES (?,?,?,?,?)", (rid, contour, int(self.clock()), None, note))
        return rid

    def finish_run(self, run_id: str, note: str) -> None:
        with self._db() as c:
            c.execute("UPDATE runs SET finished_at=?, note=? WHERE run_id=?", (int(self.clock()), note, run_id))
