"""Журнал решений и исторических replay (SQLite, личные данные владельца — вне git).

Одна строка на (монета, правило, версия, закрытая свеча 15M) — повторный анализ той же свечи не создаёт
дублей, а исполнение привязано к decision_id (одна демосделка на одно решение). Replay хранится отдельно и
всегда помечен mode='replay': с живым наблюдением вперёд (live forward) не смешивается.
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS decisions (
  decision_id TEXT PRIMARY KEY, symbol TEXT NOT NULL, tf TEXT NOT NULL, strategy TEXT NOT NULL, version TEXT NOT NULL,
  bar_close_ms INTEGER NOT NULL, created_at_ms INTEGER NOT NULL, trigger TEXT NOT NULL, action TEXT NOT NULL,
  entry REAL, stop REAL, take REAL, rr_gross REAL, rr_net REAL, tradable INTEGER NOT NULL,
  body TEXT NOT NULL, exec_status TEXT, exec_detail TEXT, position_id TEXT, exec_at_ms INTEGER);
CREATE INDEX IF NOT EXISTS decisions_sym ON decisions(symbol, bar_close_ms);
CREATE TABLE IF NOT EXISTS replays (
  run_id TEXT PRIMARY KEY, created_at_ms INTEGER NOT NULL, mode TEXT NOT NULL CHECK (mode='replay'),
  params TEXT NOT NULL, summary TEXT NOT NULL, trades TEXT NOT NULL);
"""


def default_path() -> Path:
    return Path(os.environ.get("SIGNAL_DESK_DB_PATH", "data/signal_desk.db"))


class Journal:
    def __init__(self, path: str | Path | None = None):
        self.path = Path(path) if path else default_path()
        self._lock = threading.Lock()
        self._con = None

    def _db(self) -> sqlite3.Connection:
        if self._con is None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._con = sqlite3.connect(self.path, check_same_thread=False)
            self._con.row_factory = sqlite3.Row
            self._con.execute("PRAGMA journal_mode=WAL")
            self._con.executescript(SCHEMA)
        return self._con

    def close(self) -> None:
        with self._lock:
            if self._con is not None:
                self._con.close()
                self._con = None

    def record(self, d: dict, trigger: str) -> tuple[dict, bool]:
        """Записать решение; если решение по этой свече уже есть — вернуть существующее (created=False)."""
        with self._lock:
            con = self._db()
            cur = con.execute(
                "INSERT OR IGNORE INTO decisions (decision_id, symbol, tf, strategy, version, bar_close_ms, "
                "created_at_ms, trigger, action, entry, stop, take, rr_gross, rr_net, tradable, body) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (d["decision_id"], d["symbol"], d["tf"], d["strategy"], d["version"], d["bar_close_ms"],
                 d["created_at_ms"], trigger, d["action"], d["entry"], d["stop"], d["take"], d["rr_gross"],
                 d["rr_net"], int(bool(d.get("tradable"))), json.dumps(d, ensure_ascii=False, default=str)))
            con.commit()
            created = cur.rowcount == 1
            row = con.execute("SELECT * FROM decisions WHERE decision_id=?", (d["decision_id"],)).fetchone()
        return self._row(row), created

    def has(self, decision_id: str) -> bool:
        with self._lock:
            return self._db().execute("SELECT 1 FROM decisions WHERE decision_id=?", (decision_id,)).fetchone() is not None

    def claim(self, decision_id: str, now_ms: int) -> bool:
        """Атомарно занять решение для исполнения: второй вызов (повтор, перезапуск, параллельный цикл) — False."""
        with self._lock:
            con = self._db()
            cur = con.execute("UPDATE decisions SET exec_status='executing', exec_at_ms=? WHERE decision_id=? AND "
                              "action='LONG' AND exec_status IS NULL", (now_ms, decision_id))
            con.commit()
            return cur.rowcount == 1

    def set_exec(self, decision_id: str, status: str, detail: str = "", position_id: str | None = None) -> None:
        with self._lock:
            con = self._db()
            con.execute("UPDATE decisions SET exec_status=?, exec_detail=?, position_id=? WHERE decision_id=?",
                        (status, detail[:500], position_id, decision_id))
            con.commit()

    def recover(self) -> int:
        """После перезапуска: исполнение, прерванное посередине, не повторяется — помечается для сверки."""
        with self._lock:
            con = self._db()
            cur = con.execute("UPDATE decisions SET exec_status='interrupted', exec_detail='процесс остановился во "
                              "время исполнения; повтор запрещён, сверить с журналом симулятора' "
                              "WHERE exec_status='executing'")
            con.commit()
            return cur.rowcount

    def latest(self, symbol: str) -> dict | None:
        with self._lock:
            r = self._db().execute("SELECT * FROM decisions WHERE symbol=? ORDER BY bar_close_ms DESC, created_at_ms "
                                   "DESC LIMIT 1", (symbol,)).fetchone()
        return self._row(r) if r else None

    def history(self, limit: int = 100, symbol: str | None = None, action: str | None = None) -> list[dict]:
        q, a = "SELECT * FROM decisions", []
        w = []
        if symbol:
            w.append("symbol=?"); a.append(symbol)                                   # noqa: E702
        if action:
            w.append("action=?"); a.append(action)                                   # noqa: E702
        if w:
            q += " WHERE " + " AND ".join(w)
        q += " ORDER BY bar_close_ms DESC, created_at_ms DESC LIMIT ?"
        a.append(int(limit))
        with self._lock:
            rows = self._db().execute(q, a).fetchall()
        return [self._row(r, full=False) for r in rows]

    def counts(self) -> dict:
        with self._lock:
            rows = self._db().execute("SELECT action, COUNT(*) n FROM decisions GROUP BY action").fetchall()
            ex = self._db().execute("SELECT exec_status, COUNT(*) n FROM decisions WHERE exec_status IS NOT NULL "
                                    "GROUP BY exec_status").fetchall()
        by_action = {"LONG": 0, "WAIT": 0, **{r["action"]: r["n"] for r in rows}}    # явные нули: решений нет
        return {"total": sum(by_action.values()), "by_action": by_action,
                "by_exec": {r["exec_status"]: r["n"] for r in ex}}

    def save_replay(self, run_id: str, params: dict, summary: dict, trades: list) -> None:
        with self._lock:
            con = self._db()
            con.execute("INSERT INTO replays VALUES (?,?,?,?,?,?)", (run_id, int(time.time() * 1000), "replay",
                        json.dumps(params, ensure_ascii=False), json.dumps(summary, ensure_ascii=False, default=str),
                        json.dumps(trades, ensure_ascii=False, default=str)))
            con.commit()

    def last_replay(self) -> dict | None:
        with self._lock:
            r = self._db().execute("SELECT * FROM replays ORDER BY created_at_ms DESC LIMIT 1").fetchone()
        if not r:
            return None
        return {"run_id": r["run_id"], "created_at_ms": r["created_at_ms"], "mode": r["mode"],
                "params": json.loads(r["params"]), "summary": json.loads(r["summary"]), "trades": json.loads(r["trades"])}

    @staticmethod
    def _row(r, full: bool = True) -> dict:
        d = dict(r)
        body = json.loads(d.pop("body"))
        if full:
            d["body"] = body
        else:
            d["reasons"] = body.get("reasons", [])
            d["patterns_15m"] = body.get("patterns", {}).get("15m", [])
        return d
