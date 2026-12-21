"""Журнал решений, сценариев стратегий и исторических прогонов (SQLite, личные данные владельца — вне git).

- `decisions` — решения правила mtf15_pullback v1: одна строка на (монета, правило, версия, закрытая свеча 15M).
  Факт анализа (строка есть) и факт обработки автоматическим циклом (`auto_at_ms`) разделены: ручной анализ свечи
  не мешает циклу исполнить решение. Исполнение привязано к decision_id; позиция получает заранее назначенный
  position_id, поэтому после аварийного завершения связь решения и позиции восстанавливается по журналу симулятора.
- `setups` — независимый журнал каждой аналитической стратегии (стратегия, версия, монета, ТФ, свеча, направление)
  и исход по последующим закрытым свечам — live forward, отдельно от исторической проверки.
- `replays` / `research` — исторические прогоны, всегда помечены и с live не смешиваются.
- `settings` — выключатель автоматического демоисполнения (анализ при этом продолжается).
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
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL, changed_at_ms INTEGER NOT NULL,
  changed_by TEXT);
CREATE TABLE IF NOT EXISTS setups (
  setup_id TEXT PRIMARY KEY, strategy TEXT NOT NULL, version TEXT NOT NULL, symbol TEXT NOT NULL, tf TEXT NOT NULL,
  bar_close_ms INTEGER NOT NULL, direction TEXT NOT NULL, status TEXT NOT NULL, entry REAL NOT NULL,
  stop REAL NOT NULL, take REAL NOT NULL, rr REAL, rr_net REAL, cost_side REAL NOT NULL, created_at_ms INTEGER NOT NULL,
  mode TEXT NOT NULL DEFAULT 'live_forward' CHECK (mode='live_forward'),
  outcome TEXT NOT NULL DEFAULT 'pending', fill_entry REAL, exit REAL, exit_ms INTEGER, bars INTEGER,
  r_gross REAL, r_net REAL, outcome_at_ms INTEGER);
CREATE INDEX IF NOT EXISTS setups_pending ON setups(outcome, symbol, tf);
CREATE INDEX IF NOT EXISTS setups_strategy ON setups(strategy, version, tf);
CREATE TABLE IF NOT EXISTS research (
  run_id TEXT PRIMARY KEY, created_at_ms INTEGER NOT NULL, mode TEXT NOT NULL CHECK (mode='historical'),
  params TEXT NOT NULL, results TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS coin_state (
  symbol TEXT PRIMARY KEY, bar_1h_ms INTEGER NOT NULL, updated_at_ms INTEGER NOT NULL, body TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS coin_fast (
  symbol TEXT NOT NULL, tf TEXT NOT NULL, last_close_ms INTEGER NOT NULL, updated_at_ms INTEGER NOT NULL,
  body TEXT NOT NULL, PRIMARY KEY (symbol, tf));
CREATE TABLE IF NOT EXISTS futures_cache (key TEXT PRIMARY KEY, at_ms INTEGER NOT NULL, body TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS demo_trades (
  setup_id TEXT PRIMARY KEY, position_id TEXT, symbol TEXT NOT NULL, tf TEXT NOT NULL, strategy TEXT NOT NULL,
  version TEXT NOT NULL, bar_close_ms INTEGER NOT NULL, deadline_ms INTEGER NOT NULL, stop REAL NOT NULL,
  take REAL NOT NULL, entry_plan REAL NOT NULL, cost_filter TEXT NOT NULL, status TEXT NOT NULL, detail TEXT,
  created_at_ms INTEGER NOT NULL, closed_at_ms INTEGER);
CREATE INDEX IF NOT EXISTS demo_trades_status ON demo_trades(status, symbol);
CREATE TABLE IF NOT EXISTS alpaca_positions (
  position_id TEXT PRIMARY KEY, symbol TEXT NOT NULL, strategy TEXT NOT NULL, version TEXT NOT NULL, tf TEXT,
  setup_id TEXT, usd REAL NOT NULL, stop REAL NOT NULL, take REAL NOT NULL, deadline_ms INTEGER,
  status TEXT NOT NULL, entry_coid TEXT NOT NULL UNIQUE, entry_order_id TEXT, qty REAL, entry_price REAL,
  entry_fee REAL, exit_coid TEXT, exit_order_id TEXT, exit_qty REAL, exit_price REAL, exit_fee REAL,
  exit_attempts INTEGER NOT NULL DEFAULT 0, exit_sent_ms INTEGER, opened_at_ms INTEGER NOT NULL, closed_at_ms INTEGER, reason TEXT,
  exit_reason TEXT, detail TEXT, gross_usd REAL, net_usd REAL, fee_source TEXT);
CREATE INDEX IF NOT EXISTS alpaca_positions_status ON alpaca_positions(status, symbol);
CREATE TABLE IF NOT EXISTS r4_decisions (
  decision_id TEXT PRIMARY KEY, venue TEXT NOT NULL, week_ms INTEGER NOT NULL, coin TEXT NOT NULL, symbol TEXT NOT NULL,
  strategy TEXT NOT NULL, version TEXT NOT NULL, sun_ms INTEGER, close_sun REAL, ref_ms INTEGER, close_ref REAL,
  ret28 REAL, target TEXT, state_before TEXT, action TEXT, status TEXT NOT NULL, detail TEXT,
  attempts INTEGER NOT NULL DEFAULT 0, position_id TEXT, price REAL, qty REAL, fee REAL, budget_usd REAL,
  decided_at_ms INTEGER NOT NULL, attempted_at_ms INTEGER, executed_at_ms INTEGER);
CREATE INDEX IF NOT EXISTS r4_decisions_week ON r4_decisions(venue, week_ms);
"""
#: столбцы alpaca_positions, которые меняет исполнитель (защита от подстановки имени столбца)
APOS_COLS = ("status", "entry_order_id", "qty", "entry_price", "entry_fee", "exit_coid", "exit_order_id", "exit_qty",
             "exit_price", "exit_fee", "exit_attempts", "exit_sent_ms", "closed_at_ms", "exit_reason", "detail", "gross_usd", "net_usd",
             "fee_source", "opened_at_ms")
#: столбцы r4_decisions, которые меняет проверка вперёд R4
R4_COLS = ("state_before", "action", "status", "detail", "attempts", "position_id", "price", "qty", "fee",
           "attempted_at_ms", "executed_at_ms")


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
            cols = {r[1] for r in self._con.execute("PRAGMA table_info(decisions)")}
            for c, typ in (("auto_at_ms", "INTEGER"), ("status", "TEXT")):           # миграция журнала 43833e7
                if c not in cols:
                    self._con.execute(f"ALTER TABLE decisions ADD COLUMN {c} {typ}")
            for t in ("setups", "demo_trades"):                                       # вторая площадка (Alpaca)
                if "venue" not in {r[1] for r in self._con.execute(f"PRAGMA table_info({t})")}:
                    self._con.execute(f"ALTER TABLE {t} ADD COLUMN venue TEXT NOT NULL DEFAULT 'gemini'")
            self._con.commit()
        return self._con

    def close(self) -> None:
        with self._lock:
            if self._con is not None:
                self._con.close()
                self._con = None

    # ------------------------------------------------------------------ решения v1
    def record(self, d: dict, trigger: str) -> tuple[dict, bool]:
        """Записать решение; если решение по этой свече уже есть — вернуть существующее (created=False)."""
        with self._lock:
            con = self._db()
            cur = con.execute(
                "INSERT OR IGNORE INTO decisions (decision_id, symbol, tf, strategy, version, bar_close_ms, "
                "created_at_ms, trigger, action, entry, stop, take, rr_gross, rr_net, tradable, body, status) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (d["decision_id"], d["symbol"], d["tf"], d["strategy"], d["version"], d["bar_close_ms"],
                 d["created_at_ms"], trigger, d["action"], d["entry"], d["stop"], d["take"], d["rr_gross"],
                 d["rr_net"], int(bool(d.get("tradable"))), json.dumps(d, ensure_ascii=False, default=str),
                 d.get("status")))
            con.commit()
            created = cur.rowcount == 1
            row = con.execute("SELECT * FROM decisions WHERE decision_id=?", (d["decision_id"],)).fetchone()
        return self._row(row), created

    def has(self, decision_id: str) -> bool:
        with self._lock:
            return self._db().execute("SELECT 1 FROM decisions WHERE decision_id=?", (decision_id,)).fetchone() is not None

    def get(self, decision_id: str) -> dict | None:
        with self._lock:
            r = self._db().execute("SELECT * FROM decisions WHERE decision_id=?", (decision_id,)).fetchone()
        return self._row(r) if r else None

    def auto_done(self, decision_id: str) -> bool:
        """Свеча обработана автоматическим циклом (анализ + шаг исполнения), а не просто проанализирована."""
        with self._lock:
            r = self._db().execute("SELECT auto_at_ms FROM decisions WHERE decision_id=?", (decision_id,)).fetchone()
        return bool(r and r["auto_at_ms"])

    def mark_auto(self, decision_id: str, now_ms: int) -> None:
        with self._lock:
            con = self._db()
            con.execute("UPDATE decisions SET auto_at_ms=COALESCE(auto_at_ms, ?) WHERE decision_id=?",
                        (int(now_ms), decision_id))
            con.commit()

    def claim(self, decision_id: str, now_ms: int, position_id: str | None = None) -> bool:
        """Атомарно занять решение для исполнения: второй вызов (повтор, перезапуск, параллельный цикл) — False.
        position_id назначается до открытия: по нему восстанавливается связь после аварийного завершения."""
        with self._lock:
            con = self._db()
            cur = con.execute("UPDATE decisions SET exec_status='executing', exec_at_ms=?, position_id=? WHERE "
                              "decision_id=? AND action='LONG' AND exec_status IS NULL",
                              (now_ms, position_id, decision_id))
            con.commit()
            return cur.rowcount == 1

    def set_exec(self, decision_id: str, status: str, detail: str = "", position_id: str | None = None) -> None:
        with self._lock:
            con = self._db()
            con.execute("UPDATE decisions SET exec_status=?, exec_detail=?, position_id=? WHERE decision_id=?",
                        (status, detail[:500], position_id, decision_id))
            con.commit()

    def recover(self, lookup=None) -> dict:
        """После перезапуска: прерванное исполнение не повторяется. Если позиция с назначенным position_id уже есть
        в журнале симулятора — решение помечается opened и связь восстанавливается; если нет — interrupted."""
        with self._lock:
            rows = self._db().execute("SELECT decision_id, position_id FROM decisions WHERE exec_status='executing'"
                                      ).fetchall()
        out = {"opened": 0, "interrupted": 0}
        for r in rows:
            pos = None
            if lookup is not None and r["position_id"]:
                try:
                    pos = lookup(r["position_id"])
                except Exception:                                       # noqa: BLE001 — нет уверенности → не opened
                    pos = None
            if pos:
                self.set_exec(r["decision_id"], "opened", "восстановлено после перезапуска: позиция найдена в журнале "
                              f"симулятора, вход {float(pos['entry_price']):.6g}", r["position_id"])
                out["opened"] += 1
            else:
                self.set_exec(r["decision_id"], "interrupted", "процесс остановился во время исполнения; позиции в "
                              "журнале симулятора нет; повтор запрещён", None)
                out["interrupted"] += 1
        return out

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
            st = self._db().execute("SELECT COALESCE(status, action) s, COUNT(*) n FROM decisions GROUP BY s").fetchall()
            ex = self._db().execute("SELECT exec_status, COUNT(*) n FROM decisions WHERE exec_status IS NOT NULL "
                                    "GROUP BY exec_status").fetchall()
        by_action = {"LONG": 0, "WAIT": 0, **{r["action"]: r["n"] for r in rows}}    # явные нули: решений нет
        return {"total": sum(by_action.values()), "by_action": by_action,
                "by_status": {r["s"]: r["n"] for r in st}, "by_exec": {r["exec_status"]: r["n"] for r in ex}}

    # ------------------------------------------------------------------ настройки (выключатель)
    def get_setting(self, key: str) -> dict | None:
        with self._lock:
            r = self._db().execute("SELECT * FROM settings WHERE key=?", (key,)).fetchone()
        return dict(r) if r else None

    def set_setting(self, key: str, value: str, by: str = "") -> None:
        with self._lock:
            con = self._db()
            con.execute("INSERT INTO settings VALUES (?,?,?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value, "
                        "changed_at_ms=excluded.changed_at_ms, changed_by=excluded.changed_by",
                        (key, str(value), int(time.time() * 1000), by))
            con.commit()

    # ------------------------------------------------------------------ сценарии стратегий (live forward)
    def record_setup(self, s: dict) -> bool:
        sid = f"{s['strategy']}:{s['version']}:{s['symbol']}:{s['tf']}:{s['bar_close_ms']}:{s['direction']}"
        with self._lock:
            con = self._db()
            cur = con.execute(
                "INSERT OR IGNORE INTO setups (setup_id, strategy, version, symbol, tf, bar_close_ms, direction, status,"
                " entry, stop, take, rr, rr_net, cost_side, created_at_ms, venue) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (sid, s["strategy"], s["version"], s["symbol"], s["tf"], int(s["bar_close_ms"]), s["direction"],
                 s["status"], s["entry"], s["stop"], s["take"], s.get("rr"), s.get("rr_net"), float(s["cost_side"]),
                 int(s["created_at_ms"]), s.get("venue") or "gemini"))
            con.commit()
            return cur.rowcount == 1

    def pending_setups(self, symbol: str) -> list[dict]:
        with self._lock:
            rows = self._db().execute("SELECT * FROM setups WHERE outcome='pending' AND symbol=?", (symbol,)).fetchall()
        return [dict(r) for r in rows]

    def set_outcome(self, setup_id: str, o: dict, now_ms: int) -> None:
        with self._lock:
            con = self._db()
            con.execute("UPDATE setups SET outcome=?, fill_entry=?, exit=?, exit_ms=?, bars=?, r_gross=?, r_net=?, "
                        "outcome_at_ms=? WHERE setup_id=? AND outcome='pending'",
                        (o["outcome"], o.get("entry"), o.get("exit"), o.get("exit_ms"), o.get("bars"), o.get("r_gross"),
                         o.get("r_net"), int(now_ms), setup_id))
            con.commit()

    def setups(self, limit: int = 100, symbol: str | None = None, tf: str | None = None) -> list[dict]:
        q, a, w = "SELECT * FROM setups", [], []
        if symbol:
            w.append("symbol=?"); a.append(symbol)                                   # noqa: E702
        if tf:
            w.append("tf=?"); a.append(tf)                                           # noqa: E702
        if w:
            q += " WHERE " + " AND ".join(w)
        q += " ORDER BY bar_close_ms DESC LIMIT ?"
        a.append(int(limit))
        with self._lock:
            return [dict(r) for r in self._db().execute(q, a).fetchall()]

    def setup_stats(self) -> list[dict]:
        """Итоги live forward по каждой стратегии и направлению: число сценариев и закрытых исходов, R до и после."""
        with self._lock:
            rows = self._db().execute(
                "SELECT strategy, version, direction, COUNT(*) n, SUM(outcome='pending') pending, "
                "SUM(outcome IN ('target','stop','time')) closed, SUM(outcome='target') targets, "
                "SUM(outcome='stop') stops, SUM(outcome='no_entry') no_entry, "
                "SUM(CASE WHEN outcome IN ('target','stop','time') THEN r_gross END) r_gross, "
                "SUM(CASE WHEN outcome IN ('target','stop','time') THEN r_net END) r_net "
                "FROM setups GROUP BY strategy, version, direction ORDER BY strategy, direction").fetchall()
        return [{k: (round(r[k], 3) if isinstance(r[k], float) else r[k]) for k in r.keys()} for r in rows]

    # ------------------------------------------------------------------ терминал: состояние монет
    def put_coin(self, symbol: str, bar_1h_ms: int, body: dict) -> None:
        with self._lock:
            con = self._db()
            con.execute("INSERT INTO coin_state VALUES (?,?,?,?) ON CONFLICT(symbol) DO UPDATE SET "
                        "bar_1h_ms=excluded.bar_1h_ms, updated_at_ms=excluded.updated_at_ms, body=excluded.body",
                        (symbol, int(bar_1h_ms), int(time.time() * 1000),
                         json.dumps(body, ensure_ascii=False, default=str)))
            con.commit()

    def coins(self) -> dict:
        with self._lock:
            rows = self._db().execute("SELECT * FROM coin_state").fetchall()
        return {r["symbol"]: {**json.loads(r["body"]), "bar_1h_ms": r["bar_1h_ms"],
                              "updated_at_ms": r["updated_at_ms"]} for r in rows}

    def put_fast(self, symbol: str, tf: str, last_close_ms: int, body: dict) -> None:
        """Разбор короткого таймфрейма (15M): обновляется после каждой свечи, отдельно от часового обхода."""
        with self._lock:
            con = self._db()
            con.execute("INSERT INTO coin_fast VALUES (?,?,?,?,?) ON CONFLICT(symbol, tf) DO UPDATE SET "
                        "last_close_ms=excluded.last_close_ms, updated_at_ms=excluded.updated_at_ms, body=excluded.body",
                        (symbol, tf, int(last_close_ms), int(time.time() * 1000),
                         json.dumps(body, ensure_ascii=False, default=str)))
            con.commit()

    def fast_states(self) -> dict:
        """{монета: {тф: разбор}} — только короткие таймфреймы."""
        with self._lock:
            rows = self._db().execute("SELECT * FROM coin_fast").fetchall()
        out: dict = {}
        for r in rows:
            out.setdefault(r["symbol"], {})[r["tf"]] = {**json.loads(r["body"]), "last_close_ms": r["last_close_ms"],
                                                        "updated_at_ms": r["updated_at_ms"]}
        return out

    def drop_fast(self, before_ms: int) -> int:
        """Убрать разборы монет, которые давно не обновлялись (выбыли из списка монет). Возвращает число строк."""
        with self._lock:
            con = self._db()
            n = con.execute("DELETE FROM coin_fast WHERE updated_at_ms < ?", (int(before_ms),)).rowcount
            con.commit()
        return n

    def put_cache(self, key: str, at_ms: int, body) -> None:
        """Служебное состояние фьючерсного контура: список монет, ход обхода, снимок котировок (одна строка на ключ)."""
        with self._lock:
            con = self._db()
            con.execute("INSERT INTO futures_cache VALUES (?,?,?) ON CONFLICT(key) DO UPDATE SET at_ms=excluded.at_ms, "
                        "body=excluded.body", (key, int(at_ms), json.dumps(body, ensure_ascii=False)))
            con.commit()

    def get_cache(self, key: str) -> dict | None:
        with self._lock:
            r = self._db().execute("SELECT at_ms, body FROM futures_cache WHERE key=?", (key,)).fetchone()
        return {"at_ms": r["at_ms"], "body": json.loads(r["body"])} if r else None

    def coin_bar(self, symbol: str) -> int | None:
        with self._lock:
            r = self._db().execute("SELECT bar_1h_ms FROM coin_state WHERE symbol=?", (symbol,)).fetchone()
        return int(r[0]) if r else None

    # ------------------------------------------------------------------ терминал: демосделки по сценариям
    def demo_claim(self, t: dict) -> bool:
        """Один сценарий — не больше одной попытки открыть демосделку (повтор цикла не дублирует)."""
        with self._lock:
            con = self._db()
            cur = con.execute(
                "INSERT OR IGNORE INTO demo_trades (setup_id, symbol, tf, strategy, version, bar_close_ms, deadline_ms, "
                "stop, take, entry_plan, cost_filter, status, created_at_ms, venue) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?, 'claimed', ?, ?)",
                (t["setup_id"], t["symbol"], t["tf"], t["strategy"], t["version"], int(t["bar_close_ms"]),
                 int(t["deadline_ms"]), float(t["stop"]), float(t["take"]), float(t["entry_plan"]), t["cost_filter"],
                 int(time.time() * 1000), t.get("venue") or "gemini"))
            con.commit()
            return cur.rowcount == 1

    def demo_set(self, setup_id: str, status: str, detail: str = "", position_id: str | None = None,
                 closed: bool = False) -> None:
        with self._lock:
            con = self._db()
            con.execute("UPDATE demo_trades SET status=?, detail=?, position_id=COALESCE(?, position_id), "
                        "closed_at_ms=CASE WHEN ? THEN ? ELSE closed_at_ms END WHERE setup_id=?",
                        (status, detail[:500], position_id, int(closed), int(time.time() * 1000), setup_id))
            con.commit()

    def demo_trades(self, status: str | None = None, limit: int = 200, venue: str | None = None) -> list[dict]:
        q, a, w = "SELECT * FROM demo_trades", [], []
        if status:
            w.append("status=?"); a.append(status)                                   # noqa: E702
        if venue:
            w.append("venue=?"); a.append(venue)                                     # noqa: E702
        if w:
            q += " WHERE " + " AND ".join(w)
        q += " ORDER BY created_at_ms DESC LIMIT ?"
        a.append(int(limit))
        with self._lock:
            return [dict(r) for r in self._db().execute(q, a).fetchall()]

    def demo_by_position(self) -> dict:
        with self._lock:
            rows = self._db().execute("SELECT * FROM demo_trades WHERE position_id IS NOT NULL").fetchall()
        return {r["position_id"]: dict(r) for r in rows}

    def setup_stats_tf(self, venue: str | None = None) -> list[dict]:
        """Live forward по стратегии, направлению и таймфрейму: точность сценариев (до и после издержек).
        venue — только сценарии одной площадки (у каждой свои цены и комиссия)."""
        where, args = (" WHERE venue=?", (venue,)) if venue else ("", ())
        with self._lock:
            rows = self._db().execute(
                "SELECT strategy, version, direction, tf, COUNT(*) n, SUM(outcome='pending') pending, "
                "SUM(outcome IN ('target','stop','time')) closed, SUM(outcome='target') targets, "
                "SUM(outcome='stop') stops, SUM(CASE WHEN outcome IN ('target','stop','time') THEN r_gross END) r_gross,"
                " SUM(CASE WHEN outcome IN ('target','stop','time') THEN r_net END) r_net, "
                "SUM(CASE WHEN outcome IN ('target','stop','time') AND r_gross > 0 THEN 1 ELSE 0 END) wins "
                "FROM setups" + where + " GROUP BY strategy, version, direction, tf ORDER BY strategy, direction, tf",
                args).fetchall()
        return [{k: (round(r[k], 3) if isinstance(r[k], float) else r[k]) for k in r.keys()} for r in rows]

    # ------------------------------------------------------------------ Alpaca Paper: позиции демосчёта
    def apos_insert(self, d: dict) -> bool:
        """Намерение записывается ДО отправки заявки; повтор с тем же position_id не создаёт второй записи."""
        cols = ("position_id", "symbol", "strategy", "version", "tf", "setup_id", "usd", "stop", "take", "deadline_ms",
                "status", "entry_coid", "opened_at_ms", "reason")
        with self._lock:
            con = self._db()
            cur = con.execute(f"INSERT OR IGNORE INTO alpaca_positions ({', '.join(cols)}) VALUES "
                              f"({', '.join('?' * len(cols))})", tuple(d.get(c) for c in cols))
            con.commit()
            return cur.rowcount == 1

    def apos_update(self, position_id: str, **kv) -> None:
        bad = set(kv) - set(APOS_COLS)
        if bad:
            raise ValueError(f"неизвестные поля: {sorted(bad)}")
        if not kv:
            return
        with self._lock:
            con = self._db()
            con.execute(f"UPDATE alpaca_positions SET {', '.join(k + '=?' for k in kv)} WHERE position_id=?",
                        (*kv.values(), position_id))
            con.commit()

    def apos_get(self, position_id: str) -> dict | None:
        with self._lock:
            r = self._db().execute("SELECT * FROM alpaca_positions WHERE position_id=?", (position_id,)).fetchone()
        return dict(r) if r else None

    def apos_list(self, statuses=None, limit: int = 500) -> list[dict]:
        q, a = "SELECT * FROM alpaca_positions", []
        if statuses:
            q += f" WHERE status IN ({', '.join('?' * len(statuses))})"
            a.extend(statuses)
        q += " ORDER BY opened_at_ms DESC LIMIT ?"
        a.append(int(limit))
        with self._lock:
            return [dict(r) for r in self._db().execute(q, a).fetchall()]

    # ------------------------------------------------------------------ проверка вперёд R4 (тренд BTC/ETH)
    def r4_insert(self, d: dict) -> bool:
        """Решение недели по монете; повтор с тем же decision_id (площадка, неделя, монета) не создаёт второй записи."""
        cols = ("decision_id", "venue", "week_ms", "coin", "symbol", "strategy", "version", "sun_ms", "close_sun",
                "ref_ms", "close_ref", "ret28", "target", "status", "detail", "budget_usd", "decided_at_ms")
        with self._lock:
            con = self._db()
            cur = con.execute(f"INSERT OR IGNORE INTO r4_decisions ({', '.join(cols)}) VALUES "
                              f"({', '.join('?' * len(cols))})", tuple(d.get(c) for c in cols))
            con.commit()
            return cur.rowcount == 1

    def r4_update(self, decision_id: str, **kv) -> None:
        bad = set(kv) - set(R4_COLS)
        if bad:
            raise ValueError(f"неизвестные поля: {sorted(bad)}")
        if not kv:
            return
        with self._lock:
            con = self._db()
            con.execute(f"UPDATE r4_decisions SET {', '.join(k + '=?' for k in kv)} WHERE decision_id=?",
                        (*kv.values(), decision_id))
            con.commit()

    def r4_get(self, decision_id: str) -> dict | None:
        with self._lock:
            r = self._db().execute("SELECT * FROM r4_decisions WHERE decision_id=?", (decision_id,)).fetchone()
        return dict(r) if r else None

    def r4_list(self, venue: str | None = None, limit: int = 500) -> list[dict]:
        q, a = "SELECT * FROM r4_decisions", []
        if venue:
            q += " WHERE venue=?"
            a.append(venue)
        q += " ORDER BY week_ms DESC, coin LIMIT ?"
        a.append(int(limit))
        with self._lock:
            return [dict(r) for r in self._db().execute(q, a).fetchall()]

    # ------------------------------------------------------------------ исторические прогоны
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

    def save_research(self, run_id: str, params: dict, results: dict) -> None:
        with self._lock:
            con = self._db()
            con.execute("INSERT INTO research VALUES (?,?,?,?,?)", (run_id, int(time.time() * 1000), "historical",
                        json.dumps(params, ensure_ascii=False, default=str),
                        json.dumps(results, ensure_ascii=False, default=str)))
            con.commit()

    def last_research(self) -> dict | None:
        with self._lock:
            r = self._db().execute("SELECT * FROM research ORDER BY created_at_ms DESC LIMIT 1").fetchone()
        if not r:
            return None
        return {"run_id": r["run_id"], "created_at_ms": r["created_at_ms"], "mode": r["mode"],
                "params": json.loads(r["params"]), "results": json.loads(r["results"])}

    @staticmethod
    def _row(r, full: bool = True) -> dict:
        d = dict(r)
        body = json.loads(d.pop("body"))
        d["status"] = d.get("status") or body.get("status") or ("LONG SETUP" if d["action"] == "LONG" else "WAIT")
        d["valid_until_ms"] = body.get("valid_until_ms")
        if full:
            d["body"] = body
        else:
            d["reasons"] = body.get("reasons", [])
            d["patterns_15m"] = body.get("patterns", {}).get("15m", [])
        return d
