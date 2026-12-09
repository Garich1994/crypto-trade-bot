"""Журнал Shadow Trading: варианты (виртуальные портфели) и виртуальные сделки.

Отдельный файл SQLite вне git (`~/cp-private/mt5/shadow.db`) — никаких общих блокировок с базами отдела.
Контур варианта и его сделок совпадает всегда (смешать контуры на уровне записи нельзя). Сделка уникальна по
(вариант, инструмент, бар условия): повторный прогон обновляет ту же запись, а не добавляет новую."""
from __future__ import annotations

import hashlib
import json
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
"""
FIELDS = ("trade_id", "variant_id", "contour", "cluster", "family", "tf", "policy", "symbol", "side", "signal_t",
          "entry_t", "exit_t", "status", "reason", "entry_px", "exit_px", "stop", "target", "r", "pnl_usd",
          "risk_usd", "cost_r", "mfe_r", "mae_r", "regime", "w1", "updated_at")


def default_path() -> Path:
    return Path.home() / "cp-private" / "mt5" / "shadow.db"


def sha(obj) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True, ensure_ascii=False, default=str).encode()).hexdigest()[:16]


def cluster_key(family: str, signal_params: dict, tf: str, symbol: str, signal_t: int) -> str:
    """Один и тот же момент условия: варианты R:R, стопа и сопровождения — один кластер (не независимы)."""
    return sha([family, {k: v for k, v in signal_params.items() if k not in ("rr", "stop_atr")}, tf, symbol,
                int(signal_t)])


class ShadowStore:
    def __init__(self, path: str | Path | None = None, clock=time.time):
        self.path = Path(path) if path else default_path()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.clock = clock
        with self._db() as c:
            c.executescript(SCHEMA)

    @contextmanager
    def _db(self):
        c = sqlite3.connect(self.path, timeout=30)
        c.row_factory = sqlite3.Row
        try:
            yield c
            c.commit()
        finally:
            c.close()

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

    def variants(self, contour: str | None = None) -> list[dict]:
        q, a = "SELECT * FROM variants", []
        if contour:
            q, a = q + " WHERE contour=?", [contour]
        with self._db() as c:
            return [dict(r) for r in c.execute(q + " ORDER BY variant_id", a)]

    def reset(self, contour: str) -> int:
        """Пересчёт контура replay с нуля. Проспективный контур shadow не стирается никогда."""
        if contour != "replay":
            raise ValueError("стирать можно только пересчитываемый контур replay")
        with self._db() as c:
            n = c.execute("DELETE FROM trades WHERE contour='replay'").rowcount
            c.execute("DELETE FROM variants WHERE contour='replay'")
        return n

    def upsert(self, variant: dict, trades: list[dict]) -> int:
        now = int(self.clock())
        rows = []
        for t in trades:
            if t.get("contour", variant["contour"]) != variant["contour"]:
                raise ValueError("контур сделки не совпадает с контуром варианта")
            tid = "st_" + sha([variant["variant_id"], t["symbol"], int(t["signal_t"])])
            rows.append((tid, variant["variant_id"], variant["contour"], t["cluster"], variant["family"],
                         variant["tf"], variant["policy"], t["symbol"], int(t["side"]), int(t["signal_t"]),
                         int(t["entry_t"]), t.get("exit_t"), t["status"], t.get("reason"), t.get("entry_px"),
                         t.get("exit_px"), t.get("stop"), t.get("target"), t.get("r"), t.get("pnl_usd"),
                         t.get("risk_usd"), t.get("cost_r"), t.get("mfe_r"), t.get("mae_r"), t.get("regime"),
                         t.get("w1"), now))
        with self._db() as c:
            c.executemany(f"INSERT INTO trades ({','.join(FIELDS)}) VALUES ({','.join('?' * len(FIELDS))}) "
                          "ON CONFLICT(variant_id, symbol, signal_t) DO UPDATE SET " +
                          ", ".join(f"{f}=excluded.{f}" for f in FIELDS if f not in
                                    ("trade_id", "variant_id", "symbol", "signal_t")), rows)
        return len(rows)

    def trades(self, contour: str, *, status: str | None = "closed") -> list[dict]:
        if contour not in CONTOURS:
            raise ValueError(contour)
        q, a = "SELECT * FROM trades WHERE contour=?", [contour]
        if status:
            q, a = q + " AND status=?", a + [status]
        with self._db() as c:
            return [dict(r) for r in c.execute(q + " ORDER BY entry_t, symbol", a)]

    def last_exit(self, variant_id: str) -> dict[str, int]:
        """По инструменту: время выхода последней закрытой сделки (продолжение без пересчёта всей истории)."""
        with self._db() as c:
            return {r[0]: int(r[1]) for r in c.execute(
                "SELECT symbol, MAX(exit_t) FROM trades WHERE variant_id=? AND status='closed' GROUP BY symbol",
                (variant_id,))}

    def counts(self) -> dict:
        with self._db() as c:
            return {f"{r[0]}:{r[1]}": r[2] for r in c.execute(
                "SELECT contour, status, COUNT(*) FROM trades GROUP BY contour, status")}

    def start_run(self, contour: str, note: str = "") -> str:
        rid = "sr_" + uuid.uuid4().hex[:16]
        with self._db() as c:
            c.execute("INSERT INTO runs VALUES (?,?,?,?,?)", (rid, contour, int(self.clock()), None, note))
        return rid

    def finish_run(self, run_id: str, note: str) -> None:
        with self._db() as c:
            c.execute("UPDATE runs SET finished_at=?, note=? WHERE run_id=?", (int(self.clock()), note, run_id))
