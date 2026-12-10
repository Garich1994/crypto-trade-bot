"""Alpaca CORE Paper — портфельный контур ``alpaca_core_paper``: целевые веса → ребалансировка длинного портфеля ETF
на ОТДЕЛЬНОМ paper-счёте Alpaca. Это эксперимент «эталон / управляемая бета», а не доказанная прибыльная стратегия.

По умолчанию — только расчёт (dry-run). :class:`CorePaper` читает счёт, позиции, открытые заявки, спецификации,
часы и календарь (paper-api) и цены (data-api, IEX) через :class:`ReadOnlyCoreHTTP`: только GET и только адреса из
белого списка; любой другой метод — исключение ДО сети. У :class:`CorePaper` нет ни одного метода отправки заявок.

Заявки отправляет только :class:`CoreExecutor`, и только когда одновременно:
  1. есть файл лимитов, утверждённый владельцем командой ``approve`` (план показан, введено ДА), контрольная сумма
     файла сходится, а лимиты расчёта — ровно утверждённые;
  2. счёт — тот, что утверждён (отпечаток id счёта), и это НЕ счёт исполнителя SATELLITE (``brokers/alpaca/paper.py``);
  3. адрес — только ``https://paper-api.alpaca.markets`` (адрес live — отказ всегда, ``BROKER_MODE=live`` — отказ);
  4. своя аварийная остановка (отдельный файл) не включена и нет заморозки по просадке;
  5. рынок открыт, до закрытия ≥ 15 мин, котировки свежие; сверка счёта с журналом чистая; нет незавершённых заявок.

Отличия от SATELLITE (не меняется и не импортируется): свои лимиты (:class:`CoreLimits`, не OWNER_CAPS), свой журнал
(``~/cp-private/alpaca/core_paper.db``, исполнения только добавляются), своя аварийная остановка
(``core_paper.killswitch.json``), свой префикс ``client_order_id`` (``core-``), без стопов и тейков: риск портфеля
ограничен весами, долей вложений, запасом денег, оборотом за проход и правилом просадки (заморозка).

Честные ограничения: IEX — одна биржа; Alpaca Paper не моделирует комиссии, проскальзывание и влияние на рынок и
иногда даёт случайное частичное исполнение; дивиденды в учёт контура не входят. Результат не равен результату
реального счёта и не доказывает прибыльность.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
import sqlite3
import time
from dataclasses import asdict, dataclass, fields
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlparse

from brokers.alpaca.data import DATA_BASE, FEED, PAPER_BASE, ts_ms
from brokers.alpaca.http import AlpacaHTTPError, AlpacaNetworkError
from brokers.guards import GuardDenied, alpaca_trading_base
from execution.killswitch import KillSwitch

CONTOUR = "alpaca_core_paper"
VERSION = "core-paper-1"
COID_PREFIX = "core-"
APPROVAL_PHRASE = "ДА"
PAPER_HOST, DATA_HOST = urlparse(PAPER_BASE).hostname, urlparse(DATA_BASE).hostname
#: тот же контрольный набор, что у Shadow Desk (shadow_desk.CONTROL_UNIVERSE); здесь — копия, чтобы лимиты CORE не
#: зависели от изменений теневого отдела
CONTROL_UNIVERSE = ("SPY", "TLT", "GLD", "QQQ", "IWM", "EFA")
LABEL = "эталон / эксперимент с управляемой бетой (не доказанная стратегия)"
NEAR_CLOSE_S = 15 * 60
FINAL = frozenset({"filled", "canceled", "expired", "rejected", "replaced", "not_found", "send_rejected"})
QTY_DP = 6
EPS = 1e-6
FEES_NOTE = ("Alpaca Paper не моделирует комиссии, проскальзывание и влияние на рынок; дивиденды в учёт контура не "
             "входят — результат не равен результату реального счёта")


class CoreBlocked(Exception):
    def __init__(self, code: str, msg: str):
        super().__init__(f"{code}: {msg}")
        self.code, self.msg = code, msg


class CoreWriteForbidden(PermissionError):
    """Расчётная часть (dry-run, статус) пыталась сделать что-либо кроме чтения — отказ до сети."""


# ============================================================================================ лимиты CORE
#: потолки, выше которых лимиты CORE не утверждаются (плеча нет: вложения ≤ 100 % бюджета)
HARD = {"budget_usd": 100_000.0, "max_weight": 0.35, "max_gross": 1.0, "max_turnover": 1.0, "max_orders_per_run": 20,
        "drawdown_freeze_pct": 50.0, "max_quote_age_s": 120.0, "limit_collar_bps": 200.0}


@dataclass(frozen=True)
class CoreLimits:
    """Лимиты CORE. Отдельный объект: с OWNER_CAPS / PaperLimits исполнителя SATELLITE не смешивается.
    Значения по умолчанию — ПРЕДЛОЖЕНИЕ владельцу (docs/OWNER_CORE_PAPER.md), действуют только после ``approve``."""
    budget_usd: float = 10_000.0        # бюджет контура: размер портфеля считается от min(NAV CORE, бюджет)
    max_weight: float = 0.20            # потолок веса одной бумаги (доля бюджета)
    max_gross: float = 0.90             # потолок суммарных вложений (≤ 1 — без плеча)
    cash_floor: float = 0.10            # минимальный запас денег (доля бюджета)
    max_turnover: float = 0.30          # оборот за проход: Σ|заявок| ≤ доля бюджета
    max_orders_per_run: int = 8
    drawdown_freeze_pct: float = 10.0   # просадка NAV CORE от пика — заморозка (решение — за владельцем)
    min_order_usd: float = 20.0         # заявки меньше — не отправляются (шум округления)
    max_quote_age_s: float = 60.0       # котировка старше — заявка не отправляется
    limit_collar_bps: float = 50.0      # лимитная цена: не хуже котировки на 0,5 %
    universe: tuple = CONTROL_UNIVERSE

    @property
    def gross_cap(self) -> float:
        return min(self.max_gross, 1.0 - self.cash_floor)

    def validate(self) -> "CoreLimits":
        e = []
        num = {f.name: getattr(self, f.name) for f in fields(self) if f.name != "universe"}
        for k, v in num.items():
            if not isinstance(v, (int, float)) or isinstance(v, bool) or not math.isfinite(v):
                e.append(f"{k}: не число")
        if e:
            raise ValueError("; ".join(e))
        if not 0 < self.budget_usd <= HARD["budget_usd"]:
            e.append(f"budget_usd: 0 < x ≤ {HARD['budget_usd']:g}")
        if not 0 < self.max_gross <= HARD["max_gross"]:
            e.append("max_gross: 0 < x ≤ 1 (плечо запрещено)")
        if not 0 <= self.cash_floor < 1:
            e.append("cash_floor: 0 ≤ x < 1")
        if not 0 < self.max_weight <= min(HARD["max_weight"], self.max_gross):
            e.append(f"max_weight: 0 < x ≤ min({HARD['max_weight']}, max_gross)")
        if not 0 < self.max_turnover <= HARD["max_turnover"]:
            e.append("max_turnover: 0 < x ≤ 1")
        if not isinstance(self.max_orders_per_run, int) or not 1 <= self.max_orders_per_run <= HARD["max_orders_per_run"]:
            e.append(f"max_orders_per_run: целое 1…{HARD['max_orders_per_run']}")
        if not 0 < self.drawdown_freeze_pct <= HARD["drawdown_freeze_pct"]:
            e.append("drawdown_freeze_pct: 0 < x ≤ 50")
        if not 1 <= self.min_order_usd <= self.budget_usd:
            e.append("min_order_usd: 1 ≤ x ≤ budget_usd")
        if not 0 < self.max_quote_age_s <= HARD["max_quote_age_s"]:
            e.append("max_quote_age_s: 0 < x ≤ 120")
        if not 0 <= self.limit_collar_bps <= HARD["limit_collar_bps"]:
            e.append("limit_collar_bps: 0 ≤ x ≤ 200")
        u = tuple(self.universe)
        if not u or len(set(u)) != len(u) or any(not re.fullmatch(r"[A-Z][A-Z.]{0,9}", s) for s in u):
            e.append("universe: непустой список тикеров без повторов")
        if e:
            raise ValueError("; ".join(e))
        return self

    def to_dict(self) -> dict:
        d = asdict(self)
        d["universe"] = list(self.universe)
        return d

    @classmethod
    def from_dict(cls, d: dict) -> "CoreLimits":
        known = {f.name for f in fields(cls)}
        extra = set(d) - known
        if extra:
            raise ValueError(f"неизвестные поля лимитов: {sorted(extra)}")
        kw = dict(d)
        if "universe" in kw:
            kw["universe"] = tuple(kw["universe"])
        if "max_orders_per_run" in kw and isinstance(kw["max_orders_per_run"], float) \
                and kw["max_orders_per_run"].is_integer():
            kw["max_orders_per_run"] = int(kw["max_orders_per_run"])
        return cls(**kw).validate()

    def digest(self) -> str:
        return hashlib.sha256(json.dumps(self.to_dict(), sort_keys=True).encode()).hexdigest()


# ============================================================================================ адрес и HTTP
def paper_base(url: str = PAPER_BASE, env=None) -> str:
    """Только https://paper-api.alpaca.markets. Live-адрес и BROKER_MODE=live — отказ всегда (brokers.guards).
    Включение SATELLITE (ALPACA_PAPER_EXECUTION) здесь не требуется и не используется: у CORE свой допуск."""
    base = alpaca_trading_base(url, env=env, require_enabled=False)
    if urlparse(base).hostname != PAPER_HOST:                  # вторая линия: адрес мог измениться в guards
        raise GuardDenied("NOT_PAPER", "CORE работает только с paper-api.alpaca.markets")
    return base


_READ = {
    PAPER_HOST: (re.compile(r"/v2/(account|positions|clock|calendar|orders|orders:by_client_order_id)"),
                 re.compile(r"/v2/assets/[A-Z][A-Z.]{0,9}"), re.compile(r"/v2/orders/[A-Za-z0-9-]{1,64}")),
    DATA_HOST: (re.compile(r"/v2/stocks/(snapshots|bars)"),),
}


class ReadOnlyCoreHTTP:
    """Обёртка над AlpacaHTTP для расчётной части: только GET, без тела, только хосты paper-api/data-api Alpaca и
    адреса из белого списка (счёт, позиции, заявки на чтение, спецификации, часы, календарь, цены)."""

    def __init__(self, http):
        self._http = http
        self.calls = 0

    def __repr__(self) -> str:
        return "ReadOnlyCoreHTTP(keys=***)"

    def call(self, method: str, url: str, *, params: dict | None = None, body=None, ok=(200,)):
        u = urlparse(url)
        if str(method).upper() != "GET" or body is not None:
            raise CoreWriteForbidden(f"расчётная часть CORE только читает: {method} запрещён")
        pats = _READ.get(u.hostname or "")
        if u.scheme != "https" or not pats or not any(p.fullmatch(u.path) for p in pats):
            raise CoreWriteForbidden(f"адрес вне белого списка чтения: {u.hostname}{u.path}")
        self.calls += 1
        return self._http.call("GET", url, params=params)


class PaperOrderHTTP:
    """ЕДИНСТВЕННЫЙ путь записи CORE: POST /v2/orders и DELETE /v2/orders/{id}, только paper-api. Создаётся только
    внутри :class:`CoreExecutor`. Каждая заявка: лимитная, day, client_order_id с префиксом ``core-``, без bracket,
    без расширенных часов."""

    def __init__(self, http, *, env=None):
        self._http, self.env = http, env

    def __repr__(self) -> str:
        return "PaperOrderHTTP(keys=***)"

    def submit(self, body: dict) -> dict:
        base = paper_base(PAPER_BASE, self.env)                 # проверка адреса перед КАЖДОЙ заявкой
        if body.get("side") not in ("buy", "sell") or body.get("type") != "limit" or body.get("time_in_force") != "day":
            raise CoreBlocked("ORDER_SHAPE", "только лимитная заявка buy/sell на день")
        if not str(body.get("client_order_id", "")).startswith(COID_PREFIX) or body.get("order_class") \
                or body.get("extended_hours"):
            raise CoreBlocked("ORDER_SHAPE", "client_order_id core-…, без bracket и расширенных часов")
        if float(body.get("qty") or 0) <= 0:
            raise CoreBlocked("ORDER_SHAPE", "количество > 0")
        return self._http.call("POST", f"{base}/v2/orders", body=body)

    def cancel(self, order_id: str) -> None:
        base = paper_base(PAPER_BASE, self.env)
        if not re.fullmatch(r"[A-Za-z0-9-]{1,64}", str(order_id)):
            raise CoreBlocked("ORDER_ID", "неверный идентификатор заявки")
        self._http.call("DELETE", f"{base}/v2/orders/{order_id}", ok=(200, 204, 207))


def account_fingerprint(acc: dict) -> str:
    """Отпечаток id счёта (хеш) — чтобы отличить счёт CORE от счёта SATELLITE. Номер и id счёта не печатаются."""
    return hashlib.sha256(("alpaca-paper-account:" + str(acc.get("id") or "")).encode()).hexdigest()[:16]


@dataclass(frozen=True)
class Px:
    symbol: str
    price: float
    bid: float | None
    ask: float | None
    source: str                 # quote_mid | last_trade | daily_close
    age_s: float | None         # возраст использованной цены
    quote_age_s: float | None   # возраст котировки (для исполнения)


def _f(x) -> float | None:
    try:
        v = float(x)
        return v if math.isfinite(v) else None
    except (TypeError, ValueError):
        return None


class CoreReader:
    """Чтение для CORE (только GET). Используется и в dry-run, и исполнителем."""

    def __init__(self, http, *, env=None, base_url: str = PAPER_BASE, clock=time.time):
        self.base = paper_base(base_url, env)
        self.http = http if isinstance(http, ReadOnlyCoreHTTP) else ReadOnlyCoreHTTP(http)
        self.env, self.clock = env, clock

    def _get(self, path: str, **params):
        return self.http.call("GET", f"{self.base}{path}", params=params or None)

    def account(self) -> dict:
        return self._get("/v2/account") or {}

    def market_clock(self) -> dict:
        return self._get("/v2/clock") or {}

    def calendar(self, start: date, end: date) -> list[str]:
        rows = self._get("/v2/calendar", start=start.isoformat(), end=end.isoformat()) or []
        return sorted(r["date"] for r in rows)

    def positions(self) -> dict[str, dict]:
        return {p["symbol"]: p for p in (self._get("/v2/positions") or [])}

    def open_orders(self) -> list[dict]:
        return list(self._get("/v2/orders", status="open", limit=500, direction="desc") or [])

    def order_by_coid(self, coid: str) -> dict | None:
        try:
            return self._get("/v2/orders:by_client_order_id", client_order_id=coid)
        except AlpacaHTTPError as e:
            if e.status == 404:
                return None
            raise

    def asset(self, symbol: str) -> dict | None:
        try:
            a = self._get(f"/v2/assets/{symbol}") or {}
        except AlpacaHTTPError as e:
            if e.status == 404:
                return None
            raise
        return {"symbol": a.get("symbol"), "tradable": bool(a.get("tradable")), "status": a.get("status"),
                "fractionable": bool(a.get("fractionable")), "class": a.get("class")}

    def prices(self, symbols) -> dict[str, Px]:
        syms = sorted({s.upper() for s in symbols})
        if not syms:
            return {}
        data = self.http.call("GET", f"{DATA_BASE}/v2/stocks/snapshots",
                              params={"symbols": ",".join(syms), "feed": FEED}) or {}
        now = self.clock() * 1000
        out = {}
        for s, snap in data.items():
            if not isinstance(snap, dict):
                continue
            q, t, d = snap.get("latestQuote") or {}, snap.get("latestTrade") or {}, snap.get("dailyBar") or {}
            bid, ask = _f(q.get("bp")) or None, _f(q.get("ap")) or None
            if bid and ask and ask < bid:                       # перекрёстная котировка одной площадки — не цена
                bid = ask = None
            qage = round((now - ts_ms(q["t"])) / 1000, 1) if q.get("t") else None
            if bid and ask:
                out[s] = Px(s, (bid + ask) / 2, bid, ask, "quote_mid", qage, qage)
            elif _f(t.get("p")):
                out[s] = Px(s, float(t["p"]), bid, ask, "last_trade",
                            round((now - ts_ms(t["t"])) / 1000, 1) if t.get("t") else None, qage)
            elif _f(d.get("c")):
                out[s] = Px(s, float(d["c"]), bid, ask, "daily_close",
                            round((now - ts_ms(d["t"])) / 1000, 1) if d.get("t") else None, qage)
        return out


# ============================================================================================ журнал CORE
SCHEMA = """
CREATE TABLE IF NOT EXISTS decisions (rebalance_id TEXT PRIMARY KEY, session TEXT NOT NULL, kind TEXT NOT NULL,
    strategy TEXT NOT NULL, limits_digest TEXT NOT NULL, plan TEXT NOT NULL, created_ms INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS orders (client_order_id TEXT PRIMARY KEY, rebalance_id TEXT NOT NULL, symbol TEXT NOT NULL,
    side TEXT NOT NULL, qty TEXT NOT NULL, limit_price REAL NOT NULL, state TEXT NOT NULL, order_id TEXT, error TEXT,
    created_ms INTEGER NOT NULL, updated_ms INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS executions (id INTEGER PRIMARY KEY AUTOINCREMENT, client_order_id TEXT NOT NULL,
    order_id TEXT NOT NULL, symbol TEXT NOT NULL, side TEXT NOT NULL, cum_qty REAL NOT NULL, avg_price REAL NOT NULL,
    status TEXT NOT NULL, ts_ms INTEGER NOT NULL, UNIQUE(order_id, cum_qty));
CREATE TABLE IF NOT EXISTS nav (id INTEGER PRIMARY KEY AUTOINCREMENT, ts_ms INTEGER NOT NULL, nav REAL NOT NULL,
    cash REAL NOT NULL, invested REAL NOT NULL);
CREATE TABLE IF NOT EXISTS events (id INTEGER PRIMARY KEY AUTOINCREMENT, ts_ms INTEGER NOT NULL, kind TEXT NOT NULL,
    payload TEXT NOT NULL);
CREATE TRIGGER IF NOT EXISTS executions_no_update BEFORE UPDATE ON executions
    BEGIN SELECT RAISE(ABORT, 'executions append-only'); END;
CREATE TRIGGER IF NOT EXISTS executions_no_delete BEFORE DELETE ON executions
    BEGIN SELECT RAISE(ABORT, 'executions append-only'); END;
CREATE TRIGGER IF NOT EXISTS decisions_no_update BEFORE UPDATE ON decisions
    BEGIN SELECT RAISE(ABORT, 'decisions immutable'); END;
CREATE TRIGGER IF NOT EXISTS decisions_no_delete BEFORE DELETE ON decisions
    BEGIN SELECT RAISE(ABORT, 'decisions immutable'); END;
CREATE TRIGGER IF NOT EXISTS orders_no_delete BEFORE DELETE ON orders BEGIN SELECT RAISE(ABORT, 'orders kept'); END;
CREATE TRIGGER IF NOT EXISTS events_no_update BEFORE UPDATE ON events BEGIN SELECT RAISE(ABORT, 'events immutable'); END;
CREATE TRIGGER IF NOT EXISTS events_no_delete BEFORE DELETE ON events BEGIN SELECT RAISE(ABORT, 'events immutable'); END;
CREATE TRIGGER IF NOT EXISTS nav_no_update BEFORE UPDATE ON nav BEGIN SELECT RAISE(ABORT, 'nav append-only'); END;
CREATE TRIGGER IF NOT EXISTS nav_no_delete BEFORE DELETE ON nav BEGIN SELECT RAISE(ABORT, 'nav append-only'); END;
"""


def default_dir() -> Path:
    return Path.home() / "cp-private" / "alpaca"


class CoreJournal:
    """Журнал решений и исполнений CORE. ``readonly=True`` (dry-run, статус): файл не создаётся и не меняется."""

    def __init__(self, path: str | Path, clock=time.time, *, readonly: bool = False):
        self.path, self.clock, self.readonly = Path(path), clock, readonly
        self._con = None
        if readonly:
            if self.path.exists():
                self._con = sqlite3.connect(f"{self.path.resolve().as_uri()}?mode=ro", uri=True)
        else:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._con = sqlite3.connect(str(self.path))
            self._con.executescript(SCHEMA)
        if self._con is not None:
            self._con.row_factory = sqlite3.Row

    def close(self) -> None:
        if self._con is not None:
            self._con.close()

    def ms(self) -> int:
        return int(self.clock() * 1000)

    def q(self, sql: str, args=()) -> list[dict]:
        if self._con is None:
            return []
        return [dict(r) for r in self._con.execute(sql, args).fetchall()]

    def x(self, sql: str, args=()) -> int:
        if self.readonly or self._con is None:
            raise CoreWriteForbidden("журнал открыт только для чтения")
        cur = self._con.execute(sql, args)
        self._con.commit()
        return cur.rowcount

    # ------------------------------------------------------------------ события и решения
    def event(self, kind: str, payload: dict) -> None:
        self.x("INSERT INTO events (ts_ms, kind, payload) VALUES (?,?,?)",
               (self.ms(), kind, json.dumps(payload, ensure_ascii=False, default=str)))

    def events(self, kinds=None, limit: int = 1000) -> list[dict]:
        rows = self.q("SELECT * FROM events ORDER BY id DESC LIMIT ?", (limit,))
        return [r for r in rows if kinds is None or r["kind"] in kinds]

    def add_decision(self, rid: str, session: str, kind: str, strategy: str, limits_digest: str, plan: dict) -> None:
        self.x("INSERT INTO decisions VALUES (?,?,?,?,?,?,?)", (rid, session, kind, strategy, limits_digest,
                                                                json.dumps(plan, ensure_ascii=False), self.ms()))

    def decision(self, rid: str) -> dict | None:
        r = self.q("SELECT * FROM decisions WHERE rebalance_id=?", (rid,))
        return {**r[0], "plan": json.loads(r[0]["plan"])} if r else None

    def last_decision(self, kind: str = "rebalance") -> dict | None:
        r = self.q("SELECT rebalance_id FROM decisions WHERE kind=? ORDER BY session DESC, created_ms DESC LIMIT 1",
                   (kind,))
        return self.decision(r[0]["rebalance_id"]) if r else None

    # ------------------------------------------------------------------ заявки и исполнения
    def add_order(self, coid: str, rid: str, symbol: str, side: str, qty: str, limit_price: float) -> None:
        now = self.ms()
        self.x("INSERT INTO orders VALUES (?,?,?,?,?,?,?,?,?,?,?)",
               (coid, rid, symbol, side, qty, limit_price, "pending", None, None, now, now))

    def order(self, coid: str) -> dict | None:
        r = self.q("SELECT * FROM orders WHERE client_order_id=?", (coid,))
        return r[0] if r else None

    def set_order(self, coid: str, **kv) -> None:
        kv["updated_ms"] = self.ms()
        self.x(f"UPDATE orders SET {', '.join(f'{k}=?' for k in kv)} WHERE client_order_id=?", (*kv.values(), coid))

    def orders(self, *, final: bool | None = None, rid: str | None = None) -> list[dict]:
        rows = self.q("SELECT * FROM orders ORDER BY created_ms")
        return [r for r in rows if (rid is None or r["rebalance_id"] == rid)
                and (final is None or (r["state"] in FINAL) == final)]

    def record_broker_order(self, o: dict) -> bool:
        """Состояние заявки у брокера → журнал. Исполнение (нарастающий объём) только добавляется."""
        coid = o.get("client_order_id")
        if not self.order(coid):
            return False
        cum, px = _f(o.get("filled_qty")) or 0.0, _f(o.get("filled_avg_price"))
        new = False
        if cum > 0 and px:
            new = self.x("INSERT OR IGNORE INTO executions (client_order_id, order_id, symbol, side, cum_qty, "
                         "avg_price, status, ts_ms) VALUES (?,?,?,?,?,?,?,?)",
                         (coid, o["id"], o["symbol"], o["side"], cum, px, o.get("status") or "", self.ms())) == 1
        self.set_order(coid, state=o.get("status") or "submitted", order_id=o.get("id"))
        return new

    def executions(self) -> list[dict]:
        return self.q("SELECT * FROM executions ORDER BY id")

    def positions(self) -> tuple[dict[str, float], float]:
        """Позиции CORE и чистые вложения (покупки − продажи по ценам исполнения) — только из журнала."""
        last: dict[str, dict] = {}
        for e in self.executions():
            if e["order_id"] not in last or e["cum_qty"] > last[e["order_id"]]["cum_qty"]:
                last[e["order_id"]] = e
        qty: dict[str, float] = {}
        cost = 0.0
        for e in last.values():
            sign = 1 if e["side"] == "buy" else -1
            qty[e["symbol"]] = qty.get(e["symbol"], 0.0) + sign * e["cum_qty"]
            cost += sign * e["cum_qty"] * e["avg_price"]
        return {s: round(q, 9) for s, q in qty.items() if abs(q) > EPS}, cost

    def add_nav(self, nav: float, cash: float, invested: float) -> None:
        self.x("INSERT INTO nav (ts_ms, nav, cash, invested) VALUES (?,?,?,?)",
               (self.ms(), round(nav, 4), round(cash, 4), round(invested, 4)))

    def freeze_state(self) -> tuple[bool, dict, int]:
        """(заморожено?, причина, время последнего «resume» владельца). Состояние — из неизменяемых событий."""
        ev = self.q("SELECT * FROM events WHERE kind IN ('freeze','resume') ORDER BY id DESC LIMIT 1")
        rs = self.q("SELECT ts_ms FROM events WHERE kind='resume' ORDER BY id DESC LIMIT 1")
        frozen = bool(ev) and ev[0]["kind"] == "freeze"
        return frozen, (json.loads(ev[0]["payload"]) if frozen else {}), (rs[0]["ts_ms"] if rs else 0)

    def peak_nav(self, since_ms: int) -> float | None:
        r = self.q("SELECT MAX(nav) m FROM nav WHERE ts_ms >= ?", (since_ms,))
        return r[0]["m"] if r and r[0]["m"] is not None else None


# ============================================================================================ чистые расчёты
def clean_weights(weights: dict, universe) -> dict[str, float]:
    """Только длинные позиции: вес ≥ 0, конечный, сумма ≤ 1, символы — только из утверждённой вселенной."""
    out = {}
    for k, v in (weights or {}).items():
        v = float(v)
        if k not in universe:
            raise CoreBlocked("WEIGHTS", f"символ {k} вне утверждённой вселенной CORE")
        if not math.isfinite(v) or v < 0:
            raise CoreBlocked("WEIGHTS", f"вес {k}={v}: только длинные позиции (вес ≥ 0)")
        if v > 0:
            out[k] = v
    if sum(out.values()) > 1 + 1e-9:
        raise CoreBlocked("WEIGHTS", f"сумма весов {sum(out.values()):.4f} > 1 — плечо запрещено")
    return out


def floor_qty(x: float, fractionable: bool) -> float:
    if x <= 0:
        return 0.0
    return math.floor(x * 10 ** QTY_DP + 1e-6) / 10 ** QTY_DP if fractionable else float(math.floor(x + 1e-9))


def fmt_qty(q: float, fractionable: bool) -> str:
    return f"{q:.{QTY_DP}f}".rstrip("0").rstrip(".") if fractionable else str(int(q))


def limit_price(side: str, px: Px, collar_bps: float) -> float:
    """Лимитная цена — от СЕРЕДИНЫ котировки ± ограничение (по умолчанию 0,5 %): не хуже этой цены заявка не
    исполнится; при нормальном спреде заявка исполняется сразу, при широком — ждёт до конца дня и истекает."""
    k = collar_bps / 1e4
    ref = (px.bid + px.ask) / 2 if px.bid and px.ask else px.price
    if side == "buy":
        return math.ceil(ref * (1 + k) * 100 - 1e-6) / 100
    return math.floor(ref * (1 - k) * 100 + 1e-6) / 100


def quote_ok(px: Px | None, limits: CoreLimits) -> bool:
    """Котировка пригодна для заявки: есть обе стороны, не старше max_quote_age_s, спред не шире ограничения цены."""
    if px is None or not (px.bid and px.ask) or px.quote_age_s is None or px.quote_age_s > limits.max_quote_age_s:
        return False
    return (px.ask - px.bid) / ((px.ask + px.bid) / 2) * 1e4 <= max(limits.limit_collar_bps, 1.0)


def build_plan(weights: dict, *, holdings: dict[str, float], cash: float, prices: dict[str, Px],
               assets: dict[str, dict | None], limits: CoreLimits, account_cash: float | None = None,
               session: str = "", kind: str = "r") -> dict:
    """Целевые веса → заявки. Порядок лимитов: вес бумаги → суммарные вложения / запас денег → бюджет → минимальная
    заявка → оборот → деньги без плеча (покупки только из денег CORE сверх запаса; выручка продаж — в следующем
    проходе) → число заявок. Продажа никогда не больше позиции CORE (короткой позиции быть не может)."""
    limits.validate()
    binding: list[dict] = []
    w = clean_weights(weights, limits.universe)
    over = sorted(s for s, v in w.items() if v > limits.max_weight + 1e-12)
    capped = {s: min(v, limits.max_weight) for s, v in w.items()}
    if over:
        binding.append({"code": "max_weight", "limit": limits.max_weight, "symbols": over})
    g = sum(capped.values())
    if g > limits.gross_cap + 1e-12:
        k = limits.gross_cap / g
        capped = {s: v * k for s, v in capped.items()}
        binding.append({"code": "max_gross" if limits.max_gross <= 1 - limits.cash_floor else "cash_floor",
                        "limit": round(limits.gross_cap, 6), "requested": round(g, 6)})
    missing = sorted(s for s, q in holdings.items() if q > EPS and s not in prices)
    if missing:
        raise CoreBlocked("NO_PRICE", f"нет цены для позиций CORE: {missing} — NAV не посчитать")
    mv = {s: q * prices[s].price for s, q in holdings.items() if q > EPS}
    nav = cash + sum(mv.values())
    base = min(nav, limits.budget_usd)
    if nav > limits.budget_usd + 1e-6:
        binding.append({"code": "budget_usd", "limit": limits.budget_usd, "nav": round(nav, 2)})
    if base <= 0:
        raise CoreBlocked("NAV", "NAV CORE ≤ 0")
    rows: dict[str, dict] = {}
    for s in sorted(set(capped) | set(mv)):
        px = prices.get(s)
        spec = assets.get(s)
        cur_q = holdings.get(s, 0.0)
        r = {"target_weight_raw": round(w.get(s, 0.0), 6), "target_weight": round(capped.get(s, 0.0), 6),
             "price": round(px.price, 4) if px else None, "price_source": px.source if px else None,
             "current_qty": round(cur_q, QTY_DP), "current_usd": round(mv.get(s, 0.0), 2),
             "current_weight": round(mv.get(s, 0.0) / base, 6), "target_usd": round(capped.get(s, 0.0) * base, 2),
             "fractionable": bool(spec and spec.get("fractionable")), "skip": None}
        r["delta_usd"] = round(r["target_usd"] - r["current_usd"], 2)
        if px is None:
            r["skip"] = "no_price"
        elif not spec or not spec.get("tradable") or spec.get("status") != "active":
            r["skip"] = "not_tradable"
        elif abs(r["delta_usd"]) < limits.min_order_usd:
            r["skip"] = "below_min_order"
        rows[s] = r
    deltas = {s: r["delta_usd"] for s, r in rows.items() if not r["skip"]}
    turnover = sum(abs(d) for d in deltas.values())
    t_cap = limits.max_turnover * base
    if turnover > t_cap + 1e-6:
        k = t_cap / turnover
        deltas = {s: d * k for s, d in deltas.items()}
        binding.append({"code": "max_turnover", "limit_usd": round(t_cap, 2), "requested_usd": round(turnover, 2)})
    avail = cash - limits.cash_floor * base
    if account_cash is not None:
        avail = min(avail, account_cash)
    buys = sum(d for d in deltas.values() if d > 0)
    if buys > max(avail, 0.0) + 1e-6:
        k = max(avail, 0.0) / buys
        deltas = {s: (d * k if d > 0 else d) for s, d in deltas.items()}
        binding.append({"code": "cash_available", "available_usd": round(max(avail, 0.0), 2),
                        "requested_usd": round(buys, 2),
                        "detail": "покупки только из денег CORE сверх запаса; выручка продаж — в следующем проходе"})
    for s, d in list(deltas.items()):
        if abs(d) < limits.min_order_usd:
            rows[s]["skip"] = "below_min_order_after_caps"
            deltas.pop(s)
    keep = sorted(deltas, key=lambda s: (-abs(deltas[s]), s))
    if len(keep) > limits.max_orders_per_run:
        dropped = keep[limits.max_orders_per_run:]
        keep = keep[:limits.max_orders_per_run]
        for s in dropped:
            rows[s]["skip"] = "max_orders_per_run"
        binding.append({"code": "max_orders_per_run", "limit": limits.max_orders_per_run, "dropped": dropped})
    orders = []
    scaled = any(b["code"] in ("max_turnover", "cash_available", "max_orders_per_run") for b in binding)
    for s in keep:
        d, r, px = deltas[s], rows[s], prices[s]
        frac = r["fractionable"]
        held = holdings.get(s, 0.0)
        if d < 0:
            full = r["target_weight"] == 0 and not scaled
            qty = held if full and frac else min(floor_qty(held, frac), floor_qty(-d / px.price, frac))
            side = "sell"
        else:
            full, side = False, "buy"
            qty = floor_qty(d / px.price, frac)
        if qty <= 0 or qty * px.price < limits.min_order_usd:
            r["skip"] = "rounds_below_min_order" if frac else "integer_shares"
            continue
        coid = f"{COID_PREFIX}{kind}-{session.replace('-', '')}-{s}"
        orders.append({"symbol": s, "side": side, "qty": round(qty, QTY_DP), "qty_str": fmt_qty(qty, frac),
                       "est_price": round(px.price, 4), "est_usd": round(qty * px.price, 2),
                       "limit_price": limit_price(side, px, limits.limit_collar_bps), "full_exit": full,
                       "client_order_id": coid})
        r["order"] = {"side": side, "qty": round(qty, QTY_DP), "est_usd": round(qty * px.price, 2)}
    orders.sort(key=lambda o: (o["side"] != "sell", o["symbol"]))           # сначала продажи
    for s, r in rows.items():
        o = r.get("order")
        q = r["current_qty"] + ((o["qty"] if o["side"] == "buy" else -o["qty"]) if o else 0)
        r["after_weight"] = round(q * (r["price"] or 0) / base, 6)
        r["residual_weight"] = round(r["target_weight"] - r["after_weight"], 6)
    sells = sum(o["est_usd"] for o in orders if o["side"] == "sell")
    buys = sum(o["est_usd"] for o in orders if o["side"] == "buy")
    return {"session": session, "kind": kind, "nav": round(nav, 2), "cash": round(cash, 2), "sizing_base": round(base, 2),
            "gross_now": round(sum(mv.values()) / base, 6),
            "gross_target": round(sum(capped.values()), 6), "rows": rows, "orders": orders,
            "turnover_usd": round(sells + buys, 2), "buys_usd": round(buys, 2), "sells_usd": round(sells, 2),
            "cash_after_buys": round(cash - buys, 2), "binding": binding, "complete": not scaled}


def reconcile_positions(broker: dict[str, dict], ledger: dict[str, float], open_orders: list[dict]) -> dict:
    """Сверка счёта с журналом CORE. На отдельном счёте любая бумага или заявка, не объяснённая журналом CORE, —
    чужая (или ручное действие): исполнение блокируется до решения владельца."""
    foreign, mismatch, short = [], [], []
    for s, p in broker.items():
        q = _f(p.get("qty")) or 0.0
        if p.get("side") == "short" or q < 0:
            short.append(s)
        elif s not in ledger:
            foreign.append(s)
        elif abs(q - ledger[s]) > 1e-4:
            mismatch.append({"symbol": s, "broker": q, "ledger": ledger[s]})
    for s, q in ledger.items():
        if s not in broker:
            mismatch.append({"symbol": s, "broker": 0.0, "ledger": q})
    foreign_orders = [o.get("symbol") for o in open_orders if not str(o.get("client_order_id") or "").startswith(COID_PREFIX)]
    core_open = [o.get("client_order_id") for o in open_orders if str(o.get("client_order_id") or "").startswith(COID_PREFIX)]
    return {"ok": not (foreign or mismatch or short or foreign_orders), "foreign_positions": sorted(foreign),
            "mismatch": mismatch, "short_positions": sorted(short), "foreign_open_orders": sorted(foreign_orders),
            "core_open_orders": core_open}


def schedule_due(today: str, sessions: list[str], last: dict | None, last_complete: bool) -> tuple[bool, str]:
    """Расписание: первый проход — сразу; затем первая сессия каждого месяца (пропущенная — в первую сессию, когда ПК
    включён); незавершённый пересмотр (сработал лимит оборота/денег/числа заявок или неполное исполнение) —
    продолжается в следующую сессию. Повтор в ту же сессию — тот же план (идемпотентно)."""
    if today not in sessions:
        return False, "no_session_today"
    if last is None:
        return True, "initial"
    if last["session"] == today:
        return True, "same_session"
    if not last_complete:
        return True, "continuation"
    if last["session"][:7] < today[:7]:
        return True, "monthly"
    return False, "not_due"


# ============================================================================================ одобрение владельца
def approval_digest(payload: dict) -> str:
    body = {k: v for k, v in payload.items() if k != "digest"}
    return hashlib.sha256(json.dumps(body, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def plan_digest(plan: dict) -> str:
    return hashlib.sha256(json.dumps(plan, sort_keys=True, default=str).encode()).hexdigest()[:16]


def approve_limits(path: Path, limits: CoreLimits, *, account_fp: str, satellite_fp: str | None, plan: dict,
                   confirm, clock=time.time) -> dict:
    """Команда владельца ``approve``: план уже показан; ``confirm()`` должен вернуть ДА. Счёт CORE должен отличаться
    от счёта SATELLITE. Заявок не отправляет."""
    limits.validate()
    if not account_fp:
        raise CoreBlocked("NO_ACCOUNT", "нет отпечатка счёта CORE")
    if satellite_fp is None:
        raise CoreBlocked("SATELLITE_UNKNOWN", "не удалось сравнить со счётом SATELLITE — одобрение не записано")
    if account_fp == satellite_fp:
        raise CoreBlocked("SHARED_ACCOUNT", "ключи CORE ведут на тот же paper-счёт, что у SATELLITE; нужен отдельный "
                                            "paper-счёт (docs/OWNER_CORE_PAPER.md)")
    if (confirm() or "").strip() != APPROVAL_PHRASE:
        raise CoreBlocked("NOT_CONFIRMED", "владелец не ввёл ДА — лимиты не утверждены")
    payload = {"contour": CONTOUR, "version": VERSION, "approved_by": "owner",
               "approved_at": datetime.fromtimestamp(clock(), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
               "limits": limits.to_dict(), "limits_digest": limits.digest(), "account_fingerprint": account_fp,
               "plan_digest": plan_digest(plan), "label": LABEL}
    payload["digest"] = approval_digest(payload)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(path)
    return payload


def load_approval(path: Path) -> dict:
    """Файл одобрения владельца → лимиты. Нет файла, другой контур, изменённое содержимое — отказ."""
    if not Path(path).exists():
        raise CoreBlocked("NO_APPROVAL", "лимиты CORE не утверждены владельцем (команда approve)")
    try:
        p = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise CoreBlocked("APPROVAL_INVALID", "файл одобрения повреждён") from None
    if p.get("contour") != CONTOUR or p.get("approved_by") != "owner" or p.get("digest") != approval_digest(p):
        raise CoreBlocked("APPROVAL_INVALID", "файл одобрения изменён вручную или не от этого контура — утвердите заново")
    lim = CoreLimits.from_dict(p["limits"])
    if lim.digest() != p.get("limits_digest"):
        raise CoreBlocked("APPROVAL_INVALID", "лимиты в файле не совпадают с контрольной суммой")
    return {**p, "limits_obj": lim}


# ============================================================================================ состояние по журналу
def ledger_state(journal: CoreJournal, limits: CoreLimits, prices: dict[str, Px]) -> dict:
    """Позиции, деньги, NAV, пик и просадка CORE — только из своего журнала (и цен, если переданы)."""
    holdings, cost = journal.positions()
    cash = limits.budget_usd - cost
    mv = {s: q * prices[s].price for s, q in holdings.items() if s in prices}
    nav = cash + sum(mv.values()) if len(mv) == len(holdings) else None
    frozen, why, resume_ms = journal.freeze_state()
    hist = journal.peak_nav(resume_ms)
    cands = [x for x in (hist, nav) if x is not None]
    if hist is None and not resume_ms:
        cands.append(limits.budget_usd)                         # старт: пик = бюджет (всё в деньгах)
    peak = max(cands) if cands else None
    dd = round((peak - nav) / peak * 100, 4) if nav is not None and peak else None
    return {"holdings": holdings, "cash": round(cash, 2), "invested": round(sum(mv.values()), 2),
            "nav": round(nav, 2) if nav is not None else None, "peak": round(peak, 2) if peak else None,
            "drawdown_pct": dd, "frozen": frozen, "freeze_reason": why}


def rebalance_complete(journal: CoreJournal, d: dict | None) -> bool:
    if d is None:
        return True
    ords = journal.orders(rid=d["rebalance_id"])
    return bool(d["plan"].get("complete")) and all(o["state"] == "filled" for o in ords)


def status(journal: CoreJournal, killswitch: KillSwitch, limits: CoreLimits,
           prices: dict[str, Px] | None = None) -> dict:
    """Состояние CORE для владельца: журнал и файл остановки (без сети, если цены не переданы)."""
    st = ledger_state(journal, limits, prices or {})
    last = journal.last_decision()
    return {"contour": CONTOUR, "label": LABEL, "kill_switch": killswitch.state(), "ledger": st,
            "last_rebalance": ({"id": last["rebalance_id"], "session": last["session"],
                                "complete": rebalance_complete(journal, last), "orders": len(last["plan"]["orders"]),
                                "binding": [b["code"] for b in last["plan"]["binding"]]} if last else None),
            "orders_open": [o["client_order_id"] for o in journal.orders(final=False)],
            "orders_total": len(journal.orders()), "executions": len(journal.executions()),
            "recent_events": [{"kind": e["kind"], "ts_ms": e["ts_ms"]} for e in journal.events(limit=10)],
            "fees_note": FEES_NOTE}


# ============================================================================================ расчёт (без заявок)
class CorePaper:
    """Расчёт, сверка, расписание, просадка и отчёт CORE. Только чтение брокера; отправки заявок здесь нет."""

    def __init__(self, reader: CoreReader, journal: CoreJournal, killswitch: KillSwitch, limits: CoreLimits, *,
                 strategy=None, clock=time.time):
        if strategy is None:
            from brokers.alpaca.shadow_desk import CONTROL       # только чтение интерфейса Strategy
            strategy = CONTROL
        self.reader, self.journal, self.ks, self.limits = reader, journal, killswitch, limits.validate()
        self.strategy, self.clock = strategy, clock

    # ------------------------------------------------------------------ состояние
    def ledger_state(self, prices: dict[str, Px]) -> dict:
        return ledger_state(self.journal, self.limits, prices)

    def last_complete(self, d: dict | None) -> bool:
        return rebalance_complete(self.journal, d)

    def _panel(self, sessions: list[str], today: str):
        from brokers.alpaca import shadow_desk as SD
        asof = max((s for s in sessions if s < today), default=None)
        if asof is None:
            return SD.Panel(today, (), {u: () for u in self.strategy.universe})
        n = max(int(getattr(self.strategy, "lookback_sessions", 1)), 1)
        start = date.fromisoformat(sessions[max(0, sessions.index(asof) - n - 2)])
        src = SD.MarketSource(self.reader.http, env=self.reader.env, clock=self.clock)
        bars = src.daily_bars(self.strategy.universe, start, self.clock())
        return SD.Panel.cut(asof, sessions, bars, self.strategy.universe)

    def assess(self, *, approval: dict | None = None, approval_error: str | None = None,
               satellite_fp: str | None = None, kind: str = "r") -> dict:
        """Снимок счёта + сверка + расписание + просадка + план + перечень причин, по которым исполнение сейчас было
        бы остановлено. Используется и dry-run (ничего не пишет), и исполнителем (тот же расчёт)."""
        L, J = self.limits, self.journal
        blocks: list[dict] = []

        def block(code, detail):
            blocks.append({"code": code, "detail": detail})

        acc = self.reader.account()
        fp = account_fingerprint(acc)
        clk = self.reader.market_clock()
        today = str(clk.get("timestamp") or "")[:10] or datetime.fromtimestamp(self.clock(), tz=timezone.utc).date().isoformat()
        sessions = self.reader.calendar(date.fromisoformat(today) - timedelta(days=60), date.fromisoformat(today))
        broker_pos = self.reader.positions()
        open_orders = self.reader.open_orders()
        holdings, _ = J.positions()
        syms = sorted(set(L.universe) | set(holdings) | set(broker_pos))
        assets = {s: self.reader.asset(s) for s in sorted(set(L.universe) | set(holdings))}
        prices = self.reader.prices(syms)
        st = self.ledger_state(prices)
        recon = reconcile_positions(broker_pos, holdings, open_orders)
        last = J.last_decision()
        complete = self.last_complete(last)
        due, why = schedule_due(today, sessions, last, complete)
        weights = self.strategy.target_weights(self._panel(sessions, today)) if kind == "r" else {}
        plan = build_plan(weights, holdings=holdings, cash=st["cash"], prices=prices, assets=assets, limits=L,
                          account_cash=_f(acc.get("cash")), session=today, kind=kind)
        # ---------------------------------------------------------- причины остановки исполнения
        if approval is None:
            block("NO_APPROVAL", approval_error or "лимиты CORE не утверждены владельцем (approve)")
        elif approval.get("account_fingerprint") != fp:
            block("ACCOUNT_NOT_APPROVED", "ключи ведут не на утверждённый paper-счёт CORE")
        elif approval.get("limits_digest") != L.digest():
            block("LIMITS_NOT_APPROVED", "лимиты расчёта отличаются от утверждённых")
        if satellite_fp is not None and satellite_fp == fp:
            block("SHARED_ACCOUNT", "это paper-счёт исполнителя SATELLITE — CORE исполняет только на отдельном счёте")
        if self.ks.engaged:
            block("KILL_SWITCH", "включена аварийная остановка CORE")
        if st["frozen"]:
            block("FROZEN", f"заморозка: {st['freeze_reason'].get('reason', '')} — решение владельца (resume/flatten)")
        elif st["drawdown_pct"] is not None and st["drawdown_pct"] >= L.drawdown_freeze_pct:
            block("DRAWDOWN_FREEZE", f"просадка CORE {st['drawdown_pct']:.2f}% ≥ {L.drawdown_freeze_pct}%")
        if acc.get("status") != "ACTIVE" or acc.get("trading_blocked") or acc.get("account_blocked") \
                or acc.get("trade_suspended_by_user"):
            block("ACCOUNT_BLOCKED", "paper-счёт не активен или торговля заблокирована")
        if (_f(acc.get("cash")) or 0.0) < 0:
            block("MARGIN_IN_USE", "деньги счёта < 0 — используется заём; CORE без плеча")
        for code, key in (("FOREIGN_POSITION", "foreign_positions"), ("SHORT_POSITION", "short_positions"),
                          ("FOREIGN_ORDER", "foreign_open_orders")):
            if recon[key]:
                block(code, f"{key}: {recon[key]}")
        if recon["mismatch"]:
            block("LEDGER_MISMATCH", f"позиции счёта не совпадают с журналом CORE: {recon['mismatch']}")
        pending = [o["client_order_id"] for o in J.orders(final=False)] + recon["core_open_orders"]
        if pending:
            block("PENDING_ORDERS", f"незавершённые заявки CORE: {sorted(set(pending))}")
        if not clk.get("is_open"):
            block("MARKET_CLOSED", "рынок США закрыт")
        else:
            try:
                left = (ts_ms(clk["next_close"]) - ts_ms(clk["timestamp"])) / 1000
            except (KeyError, ValueError):
                left = 0
            if left < NEAR_CLOSE_S:
                block("NEAR_CLOSE", "до закрытия меньше 15 минут")
        stale = sorted(o["symbol"] for o in plan["orders"] if not quote_ok(prices.get(o["symbol"]), L))
        if stale:
            block("STALE_QUOTE", f"котировка IEX старше {L.max_quote_age_s:.0f} с, неполная или спред шире "
                                 f"{L.limit_collar_bps:g} б.п.: {stale}")
        if kind == "r" and not due:
            block("NOT_DUE", why)
        return {"contour": CONTOUR, "label": LABEL, "real_money": False, "today": today, "account_fingerprint": fp,
                "account": {"status": acc.get("status"), "currency": acc.get("currency"),
                            "equity": _f(acc.get("equity")), "cash": _f(acc.get("cash")),
                            "buying_power": _f(acc.get("buying_power")),
                            "trading_blocked": bool(acc.get("trading_blocked") or acc.get("account_blocked"))},
                "market": {"is_open": bool(clk.get("is_open")), "next_open": clk.get("next_open"),
                           "next_close": clk.get("next_close")},
                "schedule": {"due": due, "reason": why, "rebalance_id": f"{kind}-{today}"},
                "strategy": {"id": getattr(self.strategy, "strategy_id", "?"),
                             "version": getattr(self.strategy, "version", "?"), "weights": weights},
                "limits": L.to_dict(), "ledger": st, "reconciliation_before": recon,
                "prices": {s: {"price": round(p.price, 4), "source": p.source, "age_s": p.age_s,
                               "quote_age_s": p.quote_age_s} for s, p in prices.items()},
                "assets": assets, "plan": plan, "blocks": blocks, "kill_switch": self.ks.state(),
                "fees_note": FEES_NOTE, "orders_sent": 0}

    def dry_run(self, *, approval_path: Path | None = None, satellite_fp: str | None = None) -> dict:
        """Режим по умолчанию: только GET и только чтение журнала. Ни одной заявки, ни одной записи."""
        approval, err = None, None
        if approval_path is not None:
            try:
                approval = load_approval(approval_path)
            except CoreBlocked as e:
                err = e.msg
        r = self.assess(approval=approval, approval_error=err, satellite_fp=satellite_fp)
        r["mode"] = "dry_run"
        r["would_execute"] = not r["blocks"] and bool(r["plan"]["orders"])
        return r


# ============================================================================================ исполнитель
class CoreExecutor:
    """Единственное место отправки заявок CORE. Создаётся только с утверждённым владельцем файлом лимитов."""

    def __init__(self, core: CorePaper, http, approval_path: Path, *, env=None, sleep=time.sleep,
                 settle_tries: int = 5):
        self.approval = load_approval(approval_path)             # нет одобрения — исполнителя нет
        if self.approval["limits_digest"] != core.limits.digest():
            raise CoreBlocked("LIMITS_NOT_APPROVED", "лимиты расчёта отличаются от утверждённых владельцем")
        if core.journal.readonly:
            raise CoreBlocked("JOURNAL_READONLY", "исполнителю нужен журнал на запись")
        self.core, self.approval_path, self.env = core, Path(approval_path), env
        self.orders_http = PaperOrderHTTP(http, env=env)
        self.sleep, self.settle_tries = sleep, settle_tries

    @property
    def journal(self) -> CoreJournal:
        return self.core.journal

    def _still_approved(self) -> None:
        if load_approval(self.approval_path)["digest"] != self.approval["digest"]:
            raise CoreBlocked("APPROVAL_CHANGED", "файл одобрения изменился во время прохода")

    # ------------------------------------------------------------------ сверка заявок (перезапуск)
    def sync_orders(self) -> dict:
        """Незавершённые заявки журнала → статус у брокера по client_order_id. Нет у брокера дольше 60 с — not_found
        (повторная отправка с тем же client_order_id безопасна: брокер не примет дубликат)."""
        changed, fills = [], 0
        for o in self.journal.orders(final=False):
            b = self.core.reader.order_by_coid(o["client_order_id"])
            if b is None:
                if o["state"] in ("pending", "unknown") and self.journal.ms() - o["created_ms"] > 60_000:
                    self.journal.set_order(o["client_order_id"], state="not_found", error="у брокера заявки нет")
                    changed.append(o["client_order_id"])
                continue
            fills += self.journal.record_broker_order(b)
            changed.append(o["client_order_id"])
        return {"changed": changed, "new_fills": fills}

    # ------------------------------------------------------------------ отправка
    def _submit(self, o: dict, rid: str, broker_pos: dict, *, owner_flatten: bool = False) -> dict:
        coid, J = o["client_order_id"], self.journal
        have = J.order(coid)
        if have and have["state"] not in ("pending", "not_found"):
            return {"client_order_id": coid, "status": "duplicate"}
        if self.core.ks.engaged and not owner_flatten:
            return {"client_order_id": coid, "status": "blocked", "code": "KILL_SWITCH"}
        b = self.core.reader.order_by_coid(coid)
        if b is not None:                                        # уже у брокера (потерянный ответ, перезапуск)
            if not have:
                J.add_order(coid, rid, o["symbol"], o["side"], o["qty_str"], o["limit_price"])
            J.record_broker_order(b)
            return {"client_order_id": coid, "status": "duplicate_at_broker"}
        qty_str = o["qty_str"]
        if o["side"] == "sell":                                  # только длинные: не больше позиции у брокера
            p = broker_pos.get(o["symbol"]) or {}
            avail = _f(p.get("qty_available") if p.get("qty_available") is not None else p.get("qty")) or 0.0
            if p.get("side") == "short" or avail <= 0:
                return {"client_order_id": coid, "status": "blocked", "code": "NOTHING_TO_SELL"}
            if o["full_exit"] and abs(avail - o["qty"]) <= 1e-4:
                qty_str = str(p.get("qty_available") or p.get("qty"))
            elif o["qty"] > avail + EPS:
                return {"client_order_id": coid, "status": "blocked", "code": "SELL_EXCEEDS_POSITION"}
        self._still_approved()
        if not have:
            J.add_order(coid, rid, o["symbol"], o["side"], qty_str, o["limit_price"])     # намерение — до отправки
        body = {"symbol": o["symbol"], "qty": qty_str, "side": o["side"], "type": "limit",
                "limit_price": f"{o['limit_price']:.2f}", "time_in_force": "day", "client_order_id": coid}
        try:
            resp = self.orders_http.submit(body)
        except AlpacaNetworkError:
            J.set_order(coid, state="unknown", error="нет ответа на отправку — сверка по client_order_id")
            J.event("send_unknown", {"client_order_id": coid})
            return {"client_order_id": coid, "status": "unknown"}
        except AlpacaHTTPError as e:
            if e.status >= 500:
                J.set_order(coid, state="unknown", error=str(e)[:200])
                return {"client_order_id": coid, "status": "unknown"}
            J.set_order(coid, state="send_rejected", error=str(e)[:200])
            J.event("send_rejected", {"client_order_id": coid, "status": e.status})
            return {"client_order_id": coid, "status": "send_rejected", "http": e.status}
        J.record_broker_order({**resp, "client_order_id": coid})
        return {"client_order_id": coid, "status": resp.get("status")}

    def _after(self, plan: dict) -> dict:
        for _ in range(self.settle_tries):
            self.sync_orders()
            if not self.journal.orders(final=False):
                break
            self.sleep(1.0)
        pos = self.core.reader.positions()
        holdings, _ = self.journal.positions()
        recon = reconcile_positions(pos, holdings, self.core.reader.open_orders())
        base = plan["sizing_base"] or 1.0
        resid = {s: {"target_weight": r["target_weight"],
                     "actual_weight": round((_f((pos.get(s) or {}).get("qty")) or 0.0) * (r["price"] or 0) / base, 6)}
                 for s, r in plan["rows"].items()}
        for v in resid.values():
            v["residual"] = round(v["target_weight"] - v["actual_weight"], 6)
        return {"reconciliation": recon, "weights": resid, "open_orders": [o["client_order_id"]
                                                                           for o in self.journal.orders(final=False)]}

    def _record_nav(self, r: dict) -> None:
        st = r["ledger"]
        if st["nav"] is not None:
            self.journal.add_nav(st["nav"], st["cash"], st["invested"])

    def run(self, *, satellite_fp: str | None = None) -> dict:
        """Один проход ребалансировки (идемпотентно): сверка заявок → оценка → (заморозка?) → решение (неизменяемое;
        повтор в ту же сессию берёт тот же план) → продажи, затем покупки → сверка после."""
        J = self.journal
        sync = self.sync_orders()
        r = self.core.assess(approval=self.approval, satellite_fp=satellite_fp)
        r["mode"], r["sync_before"] = "execute", sync
        self._record_nav(r)
        st, L = r["ledger"], self.core.limits
        if not st["frozen"] and st["drawdown_pct"] is not None and st["drawdown_pct"] >= L.drawdown_freeze_pct:
            J.event("freeze", {"reason": "drawdown", "drawdown_pct": st["drawdown_pct"], "nav": st["nav"],
                               "peak": st["peak"], "limit_pct": L.drawdown_freeze_pct})
        if r["blocks"]:
            J.event("run_blocked", {"blocks": [b["code"] for b in r["blocks"]], "session": r["today"]})
            r["status"] = "blocked"
            return r
        rid = r["schedule"]["rebalance_id"]
        stored = J.decision(rid)
        plan = stored["plan"] if stored else r["plan"]
        orders = plan["orders"]
        if orders:                                               # свежие котировки и лимитные цены — перед отправкой
            px = self.core.reader.prices([o["symbol"] for o in orders])
            stale = sorted(o["symbol"] for o in orders if not quote_ok(px.get(o["symbol"]), L))
            if stale:
                r["blocks"] = [{"code": "STALE_QUOTE", "detail": f"котировка IEX устарела: {stale}"}]
                J.event("run_blocked", {"blocks": ["STALE_QUOTE"], "session": r["today"]})
                r["status"] = "blocked"
                return r
            orders = [{**o, "limit_price": limit_price(o["side"], px[o["symbol"]], L.limit_collar_bps)} for o in orders]
        if not stored:
            J.add_decision(rid, r["today"], "rebalance", r["strategy"]["id"], L.digest(), plan)
        pos = self.core.reader.positions()
        r["submitted"] = [self._submit(o, rid, pos) for o in orders]
        r["orders_sent"] = sum(1 for s in r["submitted"] if s["status"] not in ("duplicate", "duplicate_at_broker",
                                                                                  "blocked"))
        r["after"] = self._after(plan)
        J.event("run_done", {"rebalance_id": rid, "submitted": r["submitted"], "binding": plan["binding"],
                             "residual": r["after"]["weights"]})
        r["status"] = "done"
        return r

    # ------------------------------------------------------------------ остановка и выход в деньги
    def cancel_open(self, reason: str) -> dict:
        """Отмена ТОЛЬКО заявок CORE (префикс core-); чужие заявки не трогаются."""
        out = []
        for o in self.core.reader.open_orders():
            if str(o.get("client_order_id") or "").startswith(COID_PREFIX):
                try:
                    self.orders_http.cancel(o["id"])
                    out.append(o["client_order_id"])
                except AlpacaHTTPError:
                    pass
        self.journal.event("cancel_open", {"reason": reason, "canceled": out})
        self.sync_orders()
        return {"canceled": out}

    def flatten(self, *, satellite_fp: str | None = None) -> dict:
        """Команда владельца: продать все позиции CORE (выход в деньги). Разрешена при аварийной остановке и заморозке
        (снижает риск); после неё CORE заморожен до ``resume``. Лимит оборота не применяется, число заявок — да."""
        J = self.journal
        self.cancel_open("flatten: сначала отмена незавершённых заявок CORE")
        r = self.core.assess(approval=self.approval, satellite_fp=satellite_fp, kind="f")
        r["mode"] = "flatten"
        allowed = {"KILL_SWITCH", "FROZEN", "DRAWDOWN_FREEZE", "NOT_DUE", "STALE_QUOTE"}
        hard = [b for b in r["blocks"] if b["code"] not in allowed]
        holdings = r["ledger"]["holdings"]
        prices = self.core.reader.prices(list(holdings))
        no_quote = sorted(s for s in holdings if not quote_ok(prices.get(s), self.core.limits))
        if no_quote:
            hard.append({"code": "STALE_QUOTE", "detail": f"нет свежей котировки: {no_quote}"})
        if hard:
            J.event("flatten_blocked", {"blocks": [b["code"] for b in hard]})
            r["status"], r["blocks"] = "blocked", hard
            return r
        J.event("freeze", {"reason": "flatten_by_owner"})
        rid = f"f-{r['today']}"
        if not J.decision(rid):
            J.add_decision(rid, r["today"], "flatten", "owner_flatten", self.core.limits.digest(),
                           {"holdings": holdings})
        pos = self.core.reader.positions()
        sub = []
        for s, q in sorted(holdings.items())[: self.core.limits.max_orders_per_run]:
            frac = bool((r["assets"].get(s) or {}).get("fractionable", True))
            o = {"symbol": s, "side": "sell", "qty": q, "qty_str": fmt_qty(q, frac), "full_exit": True,
                 "limit_price": limit_price("sell", prices[s], self.core.limits.limit_collar_bps),
                 "client_order_id": f"{COID_PREFIX}f-{r['today'].replace('-', '')}-{s}"}
            sub.append(self._submit(o, rid, pos, owner_flatten=True))
        r["submitted"] = sub
        r["after"] = self._after({"rows": {}, "sizing_base": 1.0})
        r["status"] = "done"
        return r


def resume(journal: CoreJournal, killswitch: KillSwitch, *, confirm, state: dict | None = None) -> dict:
    """Команда владельца: снять заморозку и аварийную остановку CORE (после ДА). Пик просадки отсчитывается заново
    от текущего NAV. Заявок не отправляет: портфель восстановится в ближайший плановый пересмотр."""
    if (confirm() or "").strip() != APPROVAL_PHRASE:
        raise CoreBlocked("NOT_CONFIRMED", "владелец не ввёл ДА")
    if killswitch.engaged:
        killswitch.release(by="owner")
    nav = (state or {}).get("nav")
    journal.event("resume", {"by": "owner", "nav": nav})
    if nav is not None:
        journal.add_nav(nav, state["cash"], state["invested"])
    return {"resumed": True, "nav": nav}


def emergency_stop(killswitch: KillSwitch, journal: CoreJournal | None, reason: str) -> dict:
    """Аварийная остановка CORE: отдельный файл (не файл SATELLITE). Новые заявки CORE запрещены до resume."""
    st = killswitch.engage(reason, by="owner")
    if journal is not None and not journal.readonly:
        journal.event("emergency_stop", {"reason": reason})
    return st
