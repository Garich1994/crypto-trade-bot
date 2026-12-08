from __future__ import annotations

import json
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path

from execution.models import Fill, OrderState

SCHEMA = """
CREATE TABLE IF NOT EXISTS orders (client_order_id TEXT PRIMARY KEY, account TEXT NOT NULL, venue TEXT NOT NULL,
    strategy TEXT NOT NULL, symbol TEXT NOT NULL, side TEXT NOT NULL, qty REAL NOT NULL, order_type TEXT NOT NULL,
    limit_price REAL, state TEXT NOT NULL, venue_order_id TEXT, filled_qty REAL NOT NULL DEFAULT 0,
    avg_price REAL, fees REAL NOT NULL DEFAULT 0, created_ms INTEGER NOT NULL, updated_ms INTEGER NOT NULL,
    reason TEXT, intent TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS fills (fill_id TEXT PRIMARY KEY, client_order_id TEXT NOT NULL, qty REAL NOT NULL,
    price REAL NOT NULL, fee REAL NOT NULL, ts_ms INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS transitions (id INTEGER PRIMARY KEY AUTOINCREMENT, client_order_id TEXT NOT NULL,
    from_state TEXT, to_state TEXT NOT NULL, ts_ms INTEGER NOT NULL, note TEXT);
CREATE TRIGGER IF NOT EXISTS fills_immutable BEFORE UPDATE ON fills BEGIN SELECT RAISE(ABORT, 'fills immutable'); END;
CREATE TRIGGER IF NOT EXISTS fills_nodelete BEFORE DELETE ON fills BEGIN SELECT RAISE(ABORT, 'fills immutable'); END;
CREATE TRIGGER IF NOT EXISTS orders_nodelete BEFORE DELETE ON orders BEGIN SELECT RAISE(ABORT, 'orders kept'); END;
"""


class OmsError(Exception):
    pass


class OrderManager:
    """Журнал заявок: идемпотентность по client_order_id, только допустимые переходы состояний, неизменяемые
    исполнения (повтор того же fill_id игнорируется), позиции и сверка с площадкой."""

    def __init__(self, path: str | Path, clock=time.time):
        self.path, self.clock = str(path), clock
        self._lock = threading.Lock()
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._con = sqlite3.connect(self.path, check_same_thread=False)
        self._con.row_factory = sqlite3.Row
        self._con.executescript(SCHEMA)

    def _ms(self) -> int:
        return int(self.clock() * 1000)

    @contextmanager
    def _tx(self):
        with self._lock:
            try:
                yield self._con
                self._con.commit()
            except BaseException:
                self._con.rollback()
                raise

    def create(self, intent, venue: str) -> tuple[dict, bool]:
        """Создать заявку. Возвращает (заявка, создана_ли_сейчас). Повтор того же намерения — существующая заявка."""
        cid = intent.client_order_id
        now = self._ms()
        with self._tx() as con:
            r = con.execute("SELECT * FROM orders WHERE client_order_id=?", (cid,)).fetchone()
            if r is not None:
                return dict(r), False
            con.execute("INSERT INTO orders (client_order_id, account, venue, strategy, symbol, side, qty, order_type, "
                        "limit_price, state, created_ms, updated_ms, intent) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (cid, intent.account, venue, intent.strategy, intent.symbol, intent.side, intent.qty,
                         intent.order_type, intent.limit_price, OrderState.NEW, now, now,
                         json.dumps(intent.to_dict())))
            con.execute("INSERT INTO transitions (client_order_id, from_state, to_state, ts_ms) VALUES (?,?,?,?)",
                        (cid, None, OrderState.NEW, now))
            return dict(con.execute("SELECT * FROM orders WHERE client_order_id=?", (cid,)).fetchone()), True

    def get(self, cid: str) -> dict | None:
        with self._tx() as con:
            r = con.execute("SELECT * FROM orders WHERE client_order_id=?", (cid,)).fetchone()
        return dict(r) if r else None

    def move(self, cid: str, to: str, *, venue_order_id: str | None = None, note: str = "") -> dict:
        now = self._ms()
        with self._tx() as con:
            r = con.execute("SELECT * FROM orders WHERE client_order_id=?", (cid,)).fetchone()
            if r is None:
                raise OmsError(f"заявки {cid} нет")
            cur = r["state"]
            if cur == to and to == OrderState.SUBMITTED:
                return dict(r)
            if to not in OrderState.MOVES.get(cur, set()):
                raise OmsError(f"переход {cur} → {to} недопустим")
            con.execute("UPDATE orders SET state=?, updated_ms=?, venue_order_id=COALESCE(?, venue_order_id), "
                        "reason=CASE WHEN ?='' THEN reason ELSE ? END WHERE client_order_id=?",
                        (to, now, venue_order_id, note, note, cid))
            con.execute("INSERT INTO transitions (client_order_id, from_state, to_state, ts_ms, note) VALUES (?,?,?,?,?)",
                        (cid, cur, to, now, note))
            return dict(con.execute("SELECT * FROM orders WHERE client_order_id=?", (cid,)).fetchone())

    def apply_fill(self, f: Fill) -> dict:
        with self._tx() as con:
            if con.execute("SELECT 1 FROM fills WHERE fill_id=?", (f.fill_id,)).fetchone():
                r = con.execute("SELECT * FROM orders WHERE client_order_id=?", (f.client_order_id,)).fetchone()
                return dict(r)                                    # повтор исполнения — без двойного учёта
            r = con.execute("SELECT * FROM orders WHERE client_order_id=?", (f.client_order_id,)).fetchone()
            if r is None:
                raise OmsError("исполнение по неизвестной заявке")
            filled = r["filled_qty"] + f.qty
            if filled > r["qty"] * (1 + 1e-9):
                raise OmsError("исполнено больше, чем в заявке")
            avg = ((r["avg_price"] or 0) * r["filled_qty"] + f.price * f.qty) / filled
            con.execute("INSERT INTO fills VALUES (?,?,?,?,?,?)", (f.fill_id, f.client_order_id, f.qty, f.price, f.fee,
                                                                   f.ts_ms or self._ms()))
            con.execute("UPDATE orders SET filled_qty=?, avg_price=?, fees=fees+?, updated_ms=? WHERE "
                        "client_order_id=?", (filled, avg, f.fee, self._ms(), f.client_order_id))
        target = OrderState.FILLED if filled >= r["qty"] * (1 - 1e-9) else OrderState.PARTIAL
        return self.move(f.client_order_id, target)

    def open_orders(self) -> list[dict]:
        with self._tx() as con:
            return [dict(r) for r in con.execute("SELECT * FROM orders WHERE state IN (?,?,?) ORDER BY created_ms",
                                                 (OrderState.NEW, OrderState.SUBMITTED, OrderState.PARTIAL))]

    def positions(self, account: str) -> dict[str, float]:
        with self._tx() as con:
            rows = con.execute("SELECT symbol, side, SUM(filled_qty) q FROM orders WHERE account=? GROUP BY symbol, "
                               "side", (account,)).fetchall()
        pos: dict[str, float] = {}
        for r in rows:
            pos[r["symbol"]] = pos.get(r["symbol"], 0.0) + (r["q"] if r["side"] == "buy" else -r["q"])
        return {k: v for k, v in pos.items() if abs(v) > 1e-12}

    def orders_today(self, account: str) -> int:
        start = self._ms() - self._ms() % 86_400_000
        with self._tx() as con:
            return con.execute("SELECT COUNT(*) FROM orders WHERE account=? AND created_ms>=?",
                               (account, start)).fetchone()[0]

    def reconcile(self, account: str, venue_positions: dict[str, float], tol: float = 1e-9) -> dict:
        """Сверка позиций журнала с площадкой. Любое расхождение возвращается списком (решает владелец/риск)."""
        ours = self.positions(account)
        diffs = []
        for sym in sorted(set(ours) | set(venue_positions)):
            a, b = ours.get(sym, 0.0), float(venue_positions.get(sym, 0.0))
            if abs(a - b) > tol:
                diffs.append({"symbol": sym, "journal": a, "venue": b, "diff": b - a})
        return {"account": account, "ok": not diffs, "differences": diffs}
