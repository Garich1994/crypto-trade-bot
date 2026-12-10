"""Alpaca Paper Execution Adapter — учебное исполнение на paper-счёте владельца (контур `alpaca_paper`).

Только `https://paper-api.alpaca.markets`: адрес реальной торговли заблокирован в `brokers.guards` до любого
запроса, проверка повторяется перед каждой операцией. Контур включается владельцем: `ALPACA_PAPER_EXECUTION=1`.

Цепочка: решение (стратегия, причина, агенты) → аварийная остановка? → адрес paper → идемпотентность (журнал +
`client_order_id` у брокера) → проверки (сторона стопов, шорт выключен, инструмент торгуется, нет чужой позиции
по символу) → риск (риск до стопа, размер позиции, покупательная способность, число позиций, дневной убыток)
→ запись намерения ДО отправки → bracket-заявка (вход + тейк + стоп) → сверка.
Нет ответа на отправку — не повторять вслепую: `unknown`, сверка по `client_order_id`.

Paper-счёт Alpaca не моделирует комиссии, проскальзывание и влияние на рынок, иногда даёт случайное частичное
исполнение — результат этого контура не равен результату реального счёта, и отчёт говорит об этом прямо.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from brokers.alpaca.http import AlpacaHTTP, AlpacaHTTPError, AlpacaNetworkError
from brokers.alpaca.data import PAPER_BASE, ts_ms
from brokers.guards import GuardDenied, alpaca_trading_base
from brokers.mt5.demo_engine import _CAP_ENV, OWNER_CAPS      # одни и те же утверждённые потолки владельца для всех контуров
from execution.killswitch import KillSwitch

CONTOUR = "alpaca_paper"
SCHEMA = """
CREATE TABLE IF NOT EXISTS intents (decision_id TEXT PRIMARY KEY, client_order_id TEXT UNIQUE NOT NULL,
    symbol TEXT NOT NULL, side TEXT NOT NULL, qty INTEGER NOT NULL, sl REAL NOT NULL, tp REAL NOT NULL,
    strategy TEXT NOT NULL, reason TEXT NOT NULL, agents TEXT NOT NULL, state TEXT NOT NULL, order_id TEXT,
    entry_price REAL, exit_price REAL, exit_reason TEXT, error TEXT, risk TEXT,
    created_ms INTEGER NOT NULL, updated_ms INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS fills (order_id TEXT PRIMARY KEY, decision_id TEXT NOT NULL, leg TEXT NOT NULL,
    side TEXT NOT NULL, qty REAL NOT NULL, price REAL NOT NULL, time_ms INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS equity (ts_ms INTEGER PRIMARY KEY, cash REAL, equity REAL, last_equity REAL);
CREATE TABLE IF NOT EXISTS events (id INTEGER PRIMARY KEY AUTOINCREMENT, ts_ms INTEGER NOT NULL, kind TEXT NOT NULL,
    payload TEXT NOT NULL);
CREATE TRIGGER IF NOT EXISTS fills_immutable BEFORE UPDATE ON fills BEGIN SELECT RAISE(ABORT, 'fills immutable'); END;
CREATE TRIGGER IF NOT EXISTS intents_kept BEFORE DELETE ON intents BEGIN SELECT RAISE(ABORT, 'intents kept'); END;
"""
ACTIVE = ("pending", "submitted", "open", "unknown", "closing_unknown")
# unknown          — нет ответа на заявку входа: новые операции запрещены до сверки
# closing_unknown  — закрытие не подтверждено (защитные ордера не в окончательном статусе, потерян ответ на закрытие,
#                    позиция у брокера не совпала с журналом): новые операции запрещены до сверки
HOLD = ("unknown", "closing_unknown")
FINAL = ("filled", "canceled", "expired", "rejected")          # окончательные статусы заявки Alpaca
CLOSE_SUFFIXES = ("-x", "-x2", "-x3")                          # client_order_id закрывающих заявок: не больше 3 попыток
OPEN_ORDER = ("new", "accepted", "pending_new", "partially_filled", "held", "accepted_for_bidding", "pending_replace",
              "replaced", "calculated", "done_for_day")
DEAD_ORDER = ("canceled", "expired", "rejected", "suspended", "stopped")
MONEY = ("cash", "equity", "last_equity", "buying_power", "long_market_value", "short_market_value",
         "initial_margin", "maintenance_margin")
FEES_NOTE = ("Alpaca Paper не моделирует комиссии, проскальзывание и влияние на рынок; регуляторные сборы при "
             "продаже не начисляются — результат не равен результату реального счёта")


class PaperBlocked(Exception):
    def __init__(self, code: str, msg: str):
        super().__init__(f"{code}: {msg}")
        self.code = code


@dataclass(frozen=True)
class PaperLimits:
    """Процентные лимиты И абсолютные лимиты владельца действуют одновременно — срабатывает более строгий.
    Абсолютные значения по умолчанию — утверждённые потолки владельца (`OWNER_CAPS`), как у контура MT5."""
    max_risk_pct: float = 0.5           # убыток до стопа, % от средств
    max_position_pct: float = 10.0      # номинал позиции, % от средств
    max_open_positions: int = int(OWNER_CAPS["max_open_positions"])
    daily_loss_pct: float = 2.0         # при достижении — аварийная остановка
    allow_short: bool = False
    max_daily_loss_usd: float | None = OWNER_CAPS["max_daily_loss_usd"]
    max_position_usd: float | None = OWNER_CAPS["max_position_usd"]
    max_data_age_s: float = OWNER_CAPS["max_data_age_s"]            # котировка старше — заявка не отправляется
    min_rr: float = 1.5                 # утверждённый проектом минимальный R:R

    @classmethod
    def owner(cls, env=None, **kw) -> "PaperLimits":
        """Лимиты владельца из окружения (SAFETY_*). Значение из окружения может только УЖЕСТОЧИТЬ потолок."""
        import math
        import os
        e = env if env is not None else os.environ
        vals = dict(OWNER_CAPS)
        for k, name in _CAP_ENV.items():
            try:
                v = float((e.get(name) or "").strip())
            except ValueError:
                continue
            if math.isfinite(v) and v > 0:
                vals[k] = min(vals[k], v)
        return cls(**{**vals, "max_open_positions": int(vals["max_open_positions"]), **kw})


@dataclass(frozen=True)
class PaperDecision:
    decision_id: str
    symbol: str
    side: str                           # buy | sell
    qty: int                            # целые акции (bracket не поддерживает дробные)
    sl: float
    tp: float
    strategy: str
    reason: str
    agents: tuple[str, ...] = field(default_factory=tuple)

    @property
    def client_order_id(self) -> str:
        return "cp-" + hashlib.sha256(self.decision_id.encode()).hexdigest()[:32]      # ≤ 128 символов


def _money(a: dict) -> dict:
    out = dict(a)
    for k in MONEY:
        if out.get(k) not in (None, ""):
            out[k] = float(out[k])                  # Alpaca отдаёт денежные значения строками
    return out


class PaperLedger:
    def __init__(self, path: str | Path, clock=time.time):
        self.clock = clock
        self._lock = threading.Lock()
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._con = sqlite3.connect(str(path), check_same_thread=False)
        self._con.row_factory = sqlite3.Row
        with self._lock:
            self._con.executescript(SCHEMA)

    def ms(self) -> int:
        return int(self.clock() * 1000)

    def _q(self, sql: str, args=()) -> list[dict]:
        with self._lock:
            return [dict(r) for r in self._con.execute(sql, args).fetchall()]

    def _x(self, sql: str, args=()) -> int:
        with self._lock:
            cur = self._con.execute(sql, args)
            self._con.commit()
            return cur.rowcount

    def get(self, decision_id: str) -> dict | None:
        r = self._q("SELECT * FROM intents WHERE decision_id=?", (decision_id,))
        return r[0] if r else None

    def insert(self, d: PaperDecision, risk: dict) -> None:
        now = self.ms()
        self._x("INSERT INTO intents VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (d.decision_id, d.client_order_id, d.symbol, d.side, d.qty, d.sl, d.tp, d.strategy, d.reason,
                 json.dumps(list(d.agents)), "pending", None, None, None, None, None, json.dumps(risk), now, now))

    def update(self, decision_id: str, **kv) -> None:
        kv["updated_ms"] = self.ms()
        cols = ", ".join(f"{k}=?" for k in kv)
        self._x(f"UPDATE intents SET {cols} WHERE decision_id=?", (*kv.values(), decision_id))

    def intents(self, states=None) -> list[dict]:
        rows = self._q("SELECT * FROM intents ORDER BY created_ms")
        return [r for r in rows if states is None or r["state"] in states]

    def add_fill(self, order_id: str, decision_id: str, leg: str, side: str, qty: float, price: float,
                 time_ms: int) -> bool:
        return self._x("INSERT OR IGNORE INTO fills VALUES (?,?,?,?,?,?,?)",
                       (order_id, decision_id, leg, side, qty, price, time_ms)) == 1

    def fills(self) -> list[dict]:
        return self._q("SELECT * FROM fills ORDER BY time_ms")

    def snapshot(self, acc: dict) -> None:
        self._x("INSERT OR REPLACE INTO equity VALUES (?,?,?,?)",
                (self.ms(), acc.get("cash"), acc.get("equity"), acc.get("last_equity")))

    def equity_curve(self) -> list[dict]:
        return self._q("SELECT * FROM equity ORDER BY ts_ms")

    def event(self, kind: str, payload: dict) -> None:
        self._x("INSERT INTO events (ts_ms, kind, payload) VALUES (?,?,?)",
                (self.ms(), kind, json.dumps(payload, ensure_ascii=False, default=str)))

    def events(self, limit: int = 50) -> list[dict]:
        return self._q("SELECT * FROM events ORDER BY id DESC LIMIT ?", (limit,))


class AlpacaPaperEngine:
    def __init__(self, http: AlpacaHTTP, ledger: PaperLedger, killswitch: KillSwitch, *, data=None, env=None,
                 base_url: str = PAPER_BASE, limits: PaperLimits | None = None, sleep=time.sleep,
                 confirm_tries: int = 10):
        self.http, self.ledger, self.ks, self.data = http, ledger, killswitch, data
        self.sleep, self.confirm_tries = sleep, confirm_tries
        self.env, self.base_url, self.limits = env, base_url, limits or PaperLimits.owner(env)

    # ------------------------------------------------------------------ базовые операции
    def _base(self, *, require_enabled: bool = True) -> str:
        return alpaca_trading_base(self.base_url, env=self.env, require_enabled=require_enabled)

    def account(self) -> dict:
        a = _money(self.http.call("GET", f"{self._base(require_enabled=False)}/v2/account"))
        return a

    def _check_account(self, a: dict) -> None:
        if a.get("trading_blocked") or a.get("account_blocked") or a.get("trade_suspended_by_user"):
            raise GuardDenied("ACCOUNT_BLOCKED", "торговля на paper-счёте заблокирована")

    def _by_coid(self, base: str, coid: str) -> dict | None:
        try:
            return self.http.call("GET", f"{base}/v2/orders:by_client_order_id", params={"client_order_id": coid})
        except AlpacaHTTPError as e:
            if e.status == 404:
                return None
            raise

    def _position(self, base: str, symbol: str) -> dict | None:
        try:
            return self.http.call("GET", f"{base}/v2/positions/{symbol}")
        except AlpacaHTTPError as e:
            if e.status == 404:
                return None
            raise

    def _price(self, d: PaperDecision) -> float:
        if self.data is None:
            raise PaperBlocked("NO_QUOTE", "нет источника котировок для проверки риска")
        q = self.data.latest_quotes([d.symbol]).get(d.symbol)
        p = (q.ask if d.side == "buy" else q.bid) if q else None
        if not p:
            raise PaperBlocked("NO_QUOTE", "нет котировки IEX — риск не проверить, заявка не отправляется")
        age = q.age_s(int(self.ledger.clock() * 1000))
        if age > self.limits.max_data_age_s:
            raise PaperBlocked("STALE_QUOTE", f"котировка IEX устарела: {age:.0f} с > {self.limits.max_data_age_s:.0f} с "
                                              "(рынок закрыт или поток отстаёт) — заявка не отправляется")
        return p

    # ------------------------------------------------------------------ проверки
    def _check(self, d: PaperDecision, price: float) -> None:
        if d.side not in ("buy", "sell"):
            raise PaperBlocked("SIDE", "сторона только buy/sell")
        if d.side == "sell" and not self.limits.allow_short:
            raise PaperBlocked("SHORT_OFF", "короткие продажи выключены в учебном контуре")
        if not isinstance(d.qty, int) or d.qty < 1:
            raise PaperBlocked("QTY", "количество — целое число акций ≥ 1")
        lo, hi = (d.sl, d.tp) if d.side == "buy" else (d.tp, d.sl)
        if not lo < price < hi:
            raise PaperBlocked("SL_TP_SIDE", "стоп и тейк должны быть по разные стороны от цены")
        if abs(price - d.sl) < 0.01 or abs(d.tp - price) < 0.01:
            raise PaperBlocked("STOP_TOO_CLOSE", "стоп/тейк ближе $0.01 от цены")
        rr = abs(d.tp - price) / abs(price - d.sl)
        if rr < self.limits.min_rr:
            raise PaperBlocked("RR_TOO_LOW", f"R:R {rr:.2f} < {self.limits.min_rr} (утверждённый минимум)")

    def _risk(self, d: PaperDecision, price: float, acc: dict) -> dict:
        eq = acc["equity"]
        last = acc.get("last_equity") or eq
        day_loss = max(0.0, last - eq)
        day_loss_pct = day_loss / last * 100 if last else 0.0
        cap_usd = self.limits.max_daily_loss_usd
        if day_loss_pct >= self.limits.daily_loss_pct or (cap_usd is not None and day_loss >= cap_usd):
            self.ks.engage(f"дневной убыток paper {day_loss:.2f} USD ({day_loss_pct:.2f}%) достиг лимита "
                           f"({self.limits.daily_loss_pct}% / {cap_usd} USD)", by="alpaca_paper_engine")
            raise PaperBlocked("DAILY_LOSS", "дневной лимит убытка достигнут — аварийная остановка")
        risk = d.qty * abs(price - d.sl)
        notional = d.qty * price
        r = {"price": price, "risk_usd": round(risk, 2), "risk_pct": round(risk / eq * 100, 4),
             "notional": round(notional, 2), "position_pct": round(notional / eq * 100, 3), "equity": eq}
        if r["risk_pct"] > self.limits.max_risk_pct:
            raise PaperBlocked("RISK_PER_TRADE", f"риск {r['risk_pct']}% > {self.limits.max_risk_pct}%")
        if cap_usd is not None and risk > cap_usd - day_loss:
            raise PaperBlocked("RISK_PER_TRADE", f"риск {risk:.2f} USD превышает остаток дневного лимита "
                                                 f"{max(0.0, cap_usd - day_loss):.2f} USD")
        if r["position_pct"] > self.limits.max_position_pct:
            raise PaperBlocked("POSITION_SIZE", f"позиция {r['position_pct']}% > {self.limits.max_position_pct}%")
        if self.limits.max_position_usd is not None and notional > self.limits.max_position_usd:
            raise PaperBlocked("POSITION_SIZE", f"номинал {notional:.2f} USD > лимита {self.limits.max_position_usd:.0f} USD")
        if notional > acc.get("buying_power", 0):
            raise PaperBlocked("BUYING_POWER", "недостаточно покупательной способности")
        if len(self.ledger.intents(ACTIVE)) >= self.limits.max_open_positions:
            raise PaperBlocked("OPEN_LIMIT", f"уже {self.limits.max_open_positions} активных позиций")
        return r

    # ------------------------------------------------------------------ открытие
    def open(self, d: PaperDecision) -> dict:
        if self.ks.engaged:
            raise PaperBlocked("KILL_SWITCH", "включена аварийная остановка — новые заявки запрещены")
        base = self._base()
        if self.ledger.intents(HOLD):
            self.reconcile()
            held = [i["decision_id"] for i in self.ledger.intents(HOLD)]
            if held:
                raise PaperBlocked("UNKNOWN_STATE", f"состояние заявок не подтверждено ({len(held)}) — новые операции "
                                                    "запрещены до сверки с брокером")
        have = self.ledger.get(d.decision_id)
        if have:
            return {"status": "duplicate", "intent": have}
        if self._by_coid(base, d.client_order_id):
            self.ledger.event("duplicate_at_broker", {"decision_id": d.decision_id})
            raise PaperBlocked("DUPLICATE_AT_BROKER", "заявка с этим client_order_id уже есть у брокера")
        if any(i["symbol"] == d.symbol for i in self.ledger.intents(ACTIVE)):
            raise PaperBlocked("SYMBOL_BUSY", "по символу уже есть активная позиция контура (Alpaca сальдирует)")
        if self._position(base, d.symbol):
            raise PaperBlocked("FOREIGN_POSITION", "на счёте есть позиция по символу, открытая не движком")
        if self.data is not None:
            try:
                spec = self.data.asset(d.symbol)
            except AlpacaHTTPError as e:
                if e.status != 404:
                    raise
                spec = {}
            if not spec.get("tradable") or spec.get("status") != "active":
                raise PaperBlocked("SYMBOL_TRADING_OFF", "инструмент не торгуется на Alpaca")
        price = self._price(d)
        self._check(d, price)
        acc = self.account()
        self._check_account(acc)
        risk = self._risk(d, price, acc)
        self.ledger.insert(d, risk)                                  # намерение — до отправки
        base = self._base()                                          # повторная проверка адреса и режима
        body = {"symbol": d.symbol, "qty": str(d.qty), "side": d.side, "type": "market", "time_in_force": "day",
                "order_class": "bracket", "client_order_id": d.client_order_id,
                "take_profit": {"limit_price": f"{d.tp:.2f}"}, "stop_loss": {"stop_price": f"{d.sl:.2f}"}}
        try:
            o = self.http.call("POST", f"{base}/v2/orders", body=body)
        except AlpacaNetworkError:
            self.ledger.update(d.decision_id, state="unknown", error="нет ответа на отправку")
            self.ledger.event("send_unknown", {"decision_id": d.decision_id})
            self.reconcile()
            it = self.ledger.get(d.decision_id)
            return {"status": it["state"], "reply_lost": True, "intent": it}
        except AlpacaHTTPError as e:
            if e.status >= 500:
                self.ledger.update(d.decision_id, state="unknown", error=str(e))
                self.reconcile()
                it = self.ledger.get(d.decision_id)
                return {"status": it["state"], "reply_lost": True, "intent": it}
            self.ledger.update(d.decision_id, state="rejected", error=str(e))
            self.ledger.event("rejected", {"decision_id": d.decision_id, "status": e.status})
            return {"status": "rejected", "intent": self.ledger.get(d.decision_id)}
        self.ledger.update(d.decision_id, state="submitted", order_id=o["id"])
        self.ledger.event("submitted", {"decision_id": d.decision_id, "symbol": d.symbol, "risk": risk})
        self.reconcile()
        it = self.ledger.get(d.decision_id)
        return {"status": it["state"], "intent": it}

    # ------------------------------------------------------------------ сверка
    def _order_full(self, base: str, order_id: str) -> dict:
        return self.http.call("GET", f"{base}/v2/orders/{order_id}", params={"nested": "true"})

    def _record_entry(self, it: dict, o: dict) -> None:
        """Позиция есть, как только у входа filled_qty > 0; исполнение записывается, когда заявка входа окончательна
        (частичное исполнение не фиксируется как полное)."""
        q = float(o.get("filled_qty") or 0)
        if q > 0 and o.get("filled_avg_price"):
            px = float(o["filled_avg_price"])
            if o.get("status") in FINAL:
                self.ledger.add_fill(o["id"], it["decision_id"], "entry", o["side"], q, px,
                                     ts_ms(o["filled_at"]) if o.get("filled_at") else self.ledger.ms())
            if it["state"] in ("submitted", "unknown", "pending"):
                self.ledger.update(it["decision_id"], state="open", entry_price=px, order_id=o["id"])
            elif it["entry_price"] != px and it["state"] in ("open", "closing_unknown"):
                self.ledger.update(it["decision_id"], entry_price=px)

    def _filled(self, decision_id: str) -> tuple[float, float]:
        fl = [f for f in self.ledger.fills() if f["decision_id"] == decision_id]
        return (sum(f["qty"] for f in fl if f["leg"] == "entry"), sum(f["qty"] for f in fl if f["leg"] == "exit"))

    def _record_exit(self, it: dict, o: dict | None, why: str) -> bool:
        """Записать окончательную выходную заявку (в т.ч. частично исполненную); закрыть намерение, когда весь
        исполненный объём входа вышел. Цена выхода — средневзвешенная по всем выходам."""
        if not o or o.get("status") not in FINAL or float(o.get("filled_qty") or 0) <= 0 or not o.get("filled_avg_price"):
            return False
        new = self.ledger.add_fill(o["id"], it["decision_id"], "exit", o["side"], float(o["filled_qty"]),
                                   float(o["filled_avg_price"]),
                                   ts_ms(o["filled_at"]) if o.get("filled_at") else self.ledger.ms())
        if new:
            self.ledger.event("exit_fill", {"decision_id": it["decision_id"], "why": why, "qty": float(o["filled_qty"]),
                                            "price": float(o["filled_avg_price"])})
        return self._maybe_close(it["decision_id"], why)

    def _maybe_close(self, decision_id: str, why: str) -> bool:
        it = self.ledger.get(decision_id)
        if it["state"] == "closed":
            return False
        fl = [f for f in self.ledger.fills() if f["decision_id"] == decision_id]
        eq = sum(f["qty"] for f in fl if f["leg"] == "entry")
        ex = [f for f in fl if f["leg"] == "exit"]
        xq = sum(f["qty"] for f in ex)
        if eq <= 0 or xq < eq - 1e-9:
            return False
        px = sum(f["qty"] * f["price"] for f in ex) / xq
        self.ledger.update(decision_id, state="closed", exit_price=round(px, 6), exit_reason=why)
        self.ledger.event("closed", {"decision_id": decision_id, "why": why, "price": px, "qty": xq})
        return True

    def _held_qty(self, base: str, symbol: str) -> float:
        """Фактический остаток у брокера: > 0 — длинная, < 0 — короткая, 0 — позиции нет."""
        p = self._position(base, symbol)
        if not p:
            return 0.0
        q = float(p.get("qty") or 0)
        return -abs(q) if p.get("side") == "short" else q

    def _not_final(self, base: str, it: dict) -> list[dict]:
        full = self._order_full(base, it["order_id"]) if it.get("order_id") else {}
        return [o for o in [full, *(full.get("legs") or [])] if o and o.get("status") not in FINAL]

    def _closes(self, base: str, it: dict) -> list[dict]:
        return [o for o in (self._by_coid(base, it["client_order_id"] + s) for s in CLOSE_SUFFIXES) if o]

    def _hold(self, decision_id: str, why: str, **payload) -> None:
        self.ledger.update(decision_id, state="closing_unknown", error=why)
        self.ledger.event("closing_unknown", {"decision_id": decision_id, "why": why, **payload})

    def reconcile(self) -> dict:
        base = self._base(require_enabled=False)
        changed = []
        for it in self.ledger.intents(ACTIVE):
            o = self._by_coid(base, it["client_order_id"])
            if o is None:
                if it["state"] in ("unknown", "pending") and self.ledger.ms() - it["created_ms"] > 60_000:
                    self.ledger.update(it["decision_id"], state="rejected", error="у брокера заявки нет")
                    changed.append(it["decision_id"])
                continue
            full = self._order_full(base, o["id"])
            self._record_entry(it, full)
            it = self.ledger.get(it["decision_id"])
            if full.get("status") in DEAD_ORDER and float(full.get("filled_qty") or 0) == 0:
                self.ledger.update(it["decision_id"], state="rejected", order_id=o["id"],
                                   error=f"заявка {full['status']}")
                changed.append(it["decision_id"])
                continue
            done = False
            for leg in full.get("legs") or []:
                why = "take_profit" if leg.get("type") == "limit" else "stop_loss"
                done = self._record_exit(it, leg, why) or done
            closes = self._closes(base, it)
            for c in closes:
                done = self._record_exit(it, c, "manual") or done
            if done:
                changed.append(it["decision_id"])
            it = self.ledger.get(it["decision_id"])
            if it["state"] == "closing_unknown":
                pending = [o for o in [full, *(full.get("legs") or []), *closes] if o.get("status") not in FINAL]
                if not pending:                               # всё окончательно, позиция осталась — снова «open»
                    self.ledger.update(it["decision_id"], state="open", error=None)
                    self.ledger.event("closing_resolved", {"decision_id": it["decision_id"]})
                    changed.append(it["decision_id"])
        try:
            acc = self.account()
            self.ledger.snapshot(acc)
        except (AlpacaHTTPError, AlpacaNetworkError):
            pass
        return {"changed": changed, "active": len(self.ledger.intents(ACTIVE))}

    def recover(self) -> dict:
        """После перезапуска: журнал + сверка; чужие позиции на счёте — только счётчик, не трогаются."""
        r = self.reconcile()
        base = self._base(require_enabled=False)
        ours = {i["symbol"] for i in self.ledger.intents(("open", "closing_unknown"))}
        positions = self.http.call("GET", f"{base}/v2/positions") or []
        r["foreign_positions"] = sum(1 for p in positions if p.get("symbol") not in ours)
        return r

    # ------------------------------------------------------------------ закрытие и аварийная остановка
    def close(self, decision_id: str, *, reason: str = "") -> dict:
        """Закрытие без гонок. Порядок: (1) отменить незавершённый вход и защитные ноги и ДОЖДАТЬСЯ их окончательного
        статуса; (2) сверка — если стоп/тейк успел исполниться, закрывать нечего; (3) фактический остаток у брокера;
        закрывающая заявка не больше остатка и не больше исполненного входа — короткая позиция возникнуть не может;
        (4) идемпотентно по client_order_id (-x, -x2, -x3), без повтора вслепую. Любая неопределённость → closing_unknown
        (новые операции запрещены до сверки). Закрытие разрешено и при аварийной остановке, но только при включённом
        контуре."""
        it = self.ledger.get(decision_id)
        if not it:
            return {"status": "not_found"}
        base = self._base()
        self.reconcile()
        it = self.ledger.get(decision_id)
        if it["state"] not in ("open", "closing_unknown"):
            return {"status": it["state"]}
        # (1) окончательный статус входа и защитных ордеров
        pending = []
        for n in range(self.confirm_tries):
            pending = self._not_final(base, it)
            if not pending:
                break
            for o in pending:
                if o.get("status") in OPEN_ORDER:
                    try:
                        self.http.call("DELETE", f"{base}/v2/orders/{o['id']}")
                    except AlpacaHTTPError:
                        pass                                # уже исполнена или отменяется — проверим статус
            if n:
                self.sleep(0.5)
        if pending:
            self._hold(decision_id, "защитные ордера не в окончательном статусе — закрытие отложено до сверки",
                       statuses=[o.get("status") for o in pending])
            return {"status": "closing_unknown", "reason": "orders_not_final"}
        # (2) стоп/тейк могли исполниться во время отмены
        self.reconcile()
        it = self.ledger.get(decision_id)
        if it["state"] not in ("open", "closing_unknown"):
            return {"status": it["state"]}
        for c in self._closes(base, it):
            if c.get("status") not in FINAL:
                return {"status": "closing", "order_status": c.get("status")}     # закрытие уже в работе
        # (3) фактический остаток
        held = self._held_qty(base, it["symbol"])
        sign = 1 if it["side"] == "buy" else -1
        if held * sign < 0:
            self.ks.engage(f"у брокера позиция в обратную сторону по {it['symbol']} ({held})", by="alpaca_paper_engine")
            self._hold(decision_id, "позиция у брокера в обратную сторону — закрытие запрещено", held=held)
            return {"status": "closing_unknown", "reason": "opposite_position"}
        entry_q, exit_q = self._filled(decision_id)
        qty = min(abs(held), max(0.0, entry_q - exit_q))
        if qty <= 0:
            self._hold(decision_id, "позиции у брокера нет, а выход в журнале не найден", held=held,
                       entry=entry_q, exit=exit_q)
            return {"status": "closing_unknown", "reason": "position_mismatch"}
        coid = next((it["client_order_id"] + s for s in CLOSE_SUFFIXES
                     if self._by_coid(base, it["client_order_id"] + s) is None), None)
        if coid is None:
            self._hold(decision_id, "исчерпаны попытки закрытия")
            return {"status": "closing_unknown", "reason": "close_attempts_exhausted"}
        # (4) закрывающая заявка
        body = {"symbol": it["symbol"], "qty": f"{qty:g}", "side": "sell" if sign > 0 else "buy", "type": "market",
                "time_in_force": "day", "client_order_id": coid}
        self.ledger.event("close_requested", {"decision_id": decision_id, "reason": reason, "qty": qty,
                                              "client_order_id": coid})
        try:
            self.http.call("POST", f"{base}/v2/orders", body=body)
        except AlpacaNetworkError:
            self._hold(decision_id, "нет ответа на закрывающую заявку — сверка по client_order_id", client_order_id=coid)
            self.reconcile()
            return {"status": self.ledger.get(decision_id)["state"], "reply_lost": True}
        except AlpacaHTTPError as e:
            self._hold(decision_id, f"закрывающая заявка отклонена: {e}", client_order_id=coid)
            return {"status": "closing_unknown", "reason": "close_rejected", "error": str(e)}
        self.reconcile()
        return {"status": self.ledger.get(decision_id)["state"]}

    def emergency_stop(self, reason: str, *, close: bool = True) -> dict:
        self.ks.engage(reason, by="alpaca_paper_engine")
        self.ledger.event("emergency_stop", {"reason": reason})
        base = self._base(require_enabled=False)
        out = {"canceled": [], "closed": []}
        for it in self.ledger.intents(("pending", "submitted", "unknown")):
            o = self._by_coid(base, it["client_order_id"])
            if o and o.get("status") in OPEN_ORDER:
                try:
                    self.http.call("DELETE", f"{base}/v2/orders/{o['id']}")
                    out["canceled"].append(it["decision_id"])
                except AlpacaHTTPError:
                    pass
        if close:
            for it in self.ledger.intents(("open", "closing_unknown")):
                try:
                    out["closed"].append(self.close(it["decision_id"], reason=reason)["status"])
                except GuardDenied:                         # исполнение выключено — закрыть нечем, сообщаем
                    out["closed"].append("not_enabled")
        return out

    # ------------------------------------------------------------------ отчёт владельцу
    def report(self) -> dict:
        try:
            acc = self.account()
        except (AlpacaHTTPError, AlpacaNetworkError) as e:
            acc = {"error": type(e).__name__}
        positions = {}
        try:
            positions = {p["symbol"]: p for p in self.http.call("GET", f"{self._base(require_enabled=False)}/v2/positions")}
        except (AlpacaHTTPError, AlpacaNetworkError):
            pass
        closed, open_, by_symbol, realized, unreal = [], [], {}, 0.0, 0.0
        for it in self.ledger.intents():
            agents = json.loads(it["agents"])
            sign = 1 if it["side"] == "buy" else -1
            if it["state"] == "closed" and it["entry_price"] is not None:
                fq = self._filled(it["decision_id"])[0] or it["qty"]
                pnl = (it["exit_price"] - it["entry_price"]) * fq * sign
                realized += pnl
                closed.append({"decision_id": it["decision_id"], "symbol": it["symbol"], "side": it["side"],
                               "qty": it["qty"], "entry": it["entry_price"], "exit": it["exit_price"],
                               "exit_reason": it["exit_reason"], "pnl": round(pnl, 2), "strategy": it["strategy"],
                               "reason": it["reason"], "agents": agents})
                s = by_symbol.setdefault(it["symbol"], {"trades": 0, "pnl": 0.0})
                s["trades"] += 1
                s["pnl"] = round(s["pnl"] + pnl, 2)
            elif it["state"] in ("open", "closing_unknown"):
                p = positions.get(it["symbol"]) or {}
                u = float(p["unrealized_pl"]) if p.get("unrealized_pl") not in (None, "") else None
                unreal += u or 0.0
                open_.append({"decision_id": it["decision_id"], "symbol": it["symbol"], "side": it["side"],
                              "qty": it["qty"], "entry": it["entry_price"], "sl": it["sl"], "tp": it["tp"],
                              "unrealized_pnl": u, "strategy": it["strategy"], "reason": it["reason"],
                              "agents": agents})
        curve = [r["equity"] for r in self.ledger.equity_curve() if r["equity"] is not None]
        peak, mdd = None, 0.0
        for e in curve:
            peak = e if peak is None or e > peak else peak
            mdd = max(mdd, (peak - e) / peak * 100 if peak else 0.0)
        return {"contour": CONTOUR, "real_money": False, "account": {k: acc.get(k) for k in
                                                                     ("cash", "equity", "buying_power", "status",
                                                                      "currency", "error") if k in acc},
                "net_pnl": round(realized + unreal, 2), "realized_pnl": round(realized, 2),
                "unrealized_pnl": round(unreal, 2), "fees": 0.0, "fees_note": FEES_NOTE,
                "max_drawdown_pct": round(mdd, 3), "open": open_, "closed_trades": closed, "by_symbol": by_symbol,
                "kill_switch": self.ks.state(), "data_note": "котировки для риска — IEX (одна биржа)"}
