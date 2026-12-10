"""Alpaca Shadow Desk — автономный ВИРТУАЛЬНЫЙ контур акций и ETF США (контур ``alpaca_shadow``).

ЗАЯВОК НЕТ. Отдел только читает рынок (часы и календарь биржи с paper-api, дневные свечи IEX с data-api) и ведёт
собственный журнал виртуальных заявок и исполнений (``~/cp-private/alpaca/shadow_desk.db``). Жёсткая граница:
весь сетевой доступ идёт через :class:`ReadOnlyHTTP` — только GET и только адреса из белого списка (часы, календарь,
свечи, средства счёта); любой другой метод или адрес (заявки, позиции, отмена) — исключение ДО обращения к сети.
Исполнитель Alpaca Paper (``brokers.alpaca.paper``) этим модулем не импортируется и не вызывается.

Цепочка одного прохода (``ShadowDesk.run_once``, идемпотентно, можно повторять сколько угодно):
  1. календарь биржи и дневные свечи IEX (только закрытые сессии; свежесть каждой бумаги проверяется);
  2. виртуальное исполнение отложенных заявок по ЦЕНЕ ОТКРЫТИЯ следующей сессии + модель издержек (половина спреда
     + проскальзывание, б.п.); перед исполнением повторяются проверки лимитов владельца (как у paper-исполнителя);
  3. оценка книг по закрытию каждой сессии (кривая средств, максимальная просадка);
  4. ребалансировка по расписанию стратегии: целевые веса ← стратегия(панель ДО и ВКЛЮЧАЯ сессию решения) →
     целые акции под ``PaperLimits.owner()`` (лимиты не меняются) → виртуальные заявки на следующую сессию;
     если целевой портфель не помещается в лимиты, записывается, КАКОЙ именно лимит его ограничил;
  5. сверка: позиции и деньги книг пересчитываются из неизменяемого журнала исполнений.

Стратегии подключаются через интерфейс :class:`Strategy` (``target_weights(panel) -> {символ: вес}``). В поставке —
только предрегистрированная КОНТРОЛЬНАЯ стратегия (равные веса фиксированной корзины ликвидных ETF, ежемесячная
ребалансировка) — эталон для будущих кандидатов. Слот кандидатов — :data:`CANDIDATES` (см. docs/ALPACA_SHADOW_DESK.md).

Честные ограничения: IEX — одна биржа, не консолидированный рынок (SIP); цена открытия IEX — первая сделка на IEX,
а не официальное открытие; дивиденды не начисляются, сплиты не обрабатываются; издержки — допущения модели, а не
измерения; Alpaca не берёт комиссию, регуляторные сборы при продаже не моделируются. Результат — не доказательство
прибыльности и не равен результату реального счёта.
"""
from __future__ import annotations

import json
import math
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Protocol, runtime_checkable
from urllib.parse import urlparse

from brokers.alpaca.data import DATA_BASE, FEED, IEX_NOTE, PAPER_BASE, AlpacaData
from brokers.alpaca.paper import PaperLimits
from brokers.guards import alpaca_trading_base

CONTOUR = "alpaca_shadow"
DESK_VERSION = "alpaca-shadow-1"
GRACE_MS = 20 * 60 * 1000              # дневная свеча IEX считается окончательной через 20 мин после закрытия
WAIT_SESSIONS = 3                      # столько закрытых сессий ждать данных, затем — отмена/пропуск с причиной
DATA_HOST, PAPER_HOST = urlparse(DATA_BASE).hostname, urlparse(PAPER_BASE).hostname
#: единственное, что читает теневой отдел: часы и календарь биржи, дневные свечи, средства paper-счёта и (профиль
#: CORE) корпоративные действия — дивиденды и сплиты для учёта полной доходности
DESK_READ_PATHS = frozenset({"/v2/clock", "/v2/calendar", "/v2/stocks/bars", "/v2/account", "/v1/corporate-actions"})


class ShadowOrderForbidden(PermissionError):
    """Попытка теневого отдела сделать что-либо кроме чтения (заявка, отмена, позиция) — отказ до сети."""


class ReadOnlyHTTP:
    """Обёртка над AlpacaHTTP: только GET, без тела, только хосты Alpaca данных/paper и адреса из белого списка."""

    def __init__(self, http, paths=DESK_READ_PATHS):
        self._http, self._paths = http, frozenset(paths)
        self.calls = 0

    def __repr__(self) -> str:
        return "ReadOnlyHTTP(keys=***)"

    def call(self, method: str, url: str, *, params: dict | None = None, body=None, ok=(200,)):
        u = urlparse(url)
        if str(method).upper() != "GET" or body is not None:
            raise ShadowOrderForbidden(f"теневой отдел только читает: {method} запрещён")
        if u.scheme != "https" or u.hostname not in (DATA_HOST, PAPER_HOST) or u.path not in self._paths:
            raise ShadowOrderForbidden(f"адрес вне белого списка чтения: {u.hostname}{u.path}")
        self.calls += 1
        return self._http.call("GET", url, params=params)


# ============================================================================================ календарь и свечи
def eastern_to_utc(local: datetime) -> datetime:
    """Время Нью-Йорка → UTC. zoneinfo, если есть база часовых поясов; иначе правило перехода на летнее время США."""
    try:
        from zoneinfo import ZoneInfo
        return local.replace(tzinfo=ZoneInfo("America/New_York")).astimezone(timezone.utc)
    except Exception:  # noqa: BLE001
        y = local.year
        mar = datetime(y, 3, 8) + timedelta(days=(6 - datetime(y, 3, 8).weekday()) % 7)
        nov = datetime(y, 11, 1) + timedelta(days=(6 - datetime(y, 11, 1).weekday()) % 7)
        dst = mar.replace(hour=2) <= local < nov.replace(hour=2)
        return (local + timedelta(hours=4 if dst else 5)).replace(tzinfo=timezone.utc)


@dataclass(frozen=True)
class Session:
    day: str                # YYYY-MM-DD (дата сессии по Нью-Йорку)
    open_ms: int            # начало основной сессии, UTC
    close_ms: int           # конец основной сессии, UTC (короткие дни — по календарю биржи)


@dataclass(frozen=True)
class Bar:
    day: str
    o: float
    h: float
    l: float  # noqa: E741
    c: float
    v: float


def _ms_et(day: str, hhmm: str) -> int:
    digits = hhmm.replace(":", "").strip()
    hh, mm = int(digits[:-2]), int(digits[-2:])
    y, m, d = (int(x) for x in day.split("-"))
    return int(eastern_to_utc(datetime(y, m, d, hh, mm)).timestamp() * 1000)


class MarketSource:
    """Часы и календарь биржи (paper-api, только чтение) и дневные свечи IEX (data-api). Только GET."""

    def __init__(self, http, *, env=None, clock=time.time):
        self.http = http if isinstance(http, ReadOnlyHTTP) else ReadOnlyHTTP(http)
        self.data = AlpacaData(self.http, clock=clock)
        self.env, self.clock = env, clock

    def _base(self) -> str:
        # live-адрес заблокирован, BROKER_MODE=live — отказ; включение исполнения НЕ требуется (заявок нет)
        return alpaca_trading_base(PAPER_BASE, env=self.env, require_enabled=False)

    def market_clock(self) -> dict:
        return self.http.call("GET", f"{self._base()}/v2/clock") or {}

    def calendar(self, start: date, end: date) -> list[Session]:
        rows = self.http.call("GET", f"{self._base()}/v2/calendar",
                              params={"start": start.isoformat(), "end": end.isoformat()}) or []
        out = [Session(r["date"], _ms_et(r["date"], r["open"]), _ms_et(r["date"], r["close"])) for r in rows]
        return sorted(out, key=lambda s: s.day)

    def daily_bars(self, symbols, start: date, end_s: float, *, adjustment: str = "raw") -> dict[str, dict[str, Bar]]:
        """Дневные свечи IEX. ``raw`` — цены сделок (исполнение и оценка); ``all`` — с поправкой на сплиты и дивиденды
        (только расчёт весов профиля CORE)."""
        start_s = datetime(start.year, start.month, start.day, tzinfo=timezone.utc).timestamp()
        raw = self.data.bars(sorted(set(symbols)), "1d", int(start_s), int(end_s), adjustment=adjustment)
        out: dict[str, dict[str, Bar]] = {s: {} for s in symbols}
        for sym, rows in raw["bars"].items():
            for b in rows:
                # дневная свеча Alpaca начинается в полночь по Нью-Йорку (04:00/05:00 UTC) — дата UTC = дата сессии
                day = datetime.fromtimestamp(b["open_time_ms"] / 1000, tz=timezone.utc).date().isoformat()
                out.setdefault(sym, {})[day] = Bar(day, float(b["o"]), float(b["h"]), float(b["l"]), float(b["c"]),
                                                   float(b["v"] or 0))
        return out

    def paper_equity(self) -> float:
        a = self.http.call("GET", f"{self._base()}/v2/account") or {}
        return float(a["equity"])

    def corporate_actions(self, symbols, start: date, end: date) -> list[dict]:
        """Официальные корпоративные действия Alpaca (data-api, только чтение): денежные дивиденды и сплиты.
        Выход: {id, symbol, kind, ex_date, rate} — для сплита rate = new_rate / old_rate (множитель числа акций)."""
        out, token, pages = [], None, 0
        while True:
            d = self.http.call("GET", f"{DATA_BASE}/v1/corporate-actions", params={
                "symbols": ",".join(sorted(set(symbols))), "types": "cash_dividend,forward_split,reverse_split",
                "start": start.isoformat(), "end": end.isoformat(), "limit": 1000, "page_token": token}) or {}
            ca = d.get("corporate_actions") or {}
            for x in ca.get("cash_dividends") or []:
                out.append({"id": str(x["id"]), "symbol": x["symbol"], "kind": "cash_dividend", "ex_date": x["ex_date"],
                            "rate": float(x["rate"])})
            for key in ("forward_splits", "reverse_splits"):
                for x in ca.get(key) or []:
                    out.append({"id": str(x["id"]), "symbol": x["symbol"], "kind": key[:-1], "ex_date": x["ex_date"],
                                "rate": float(x["new_rate"]) / float(x["old_rate"])})
            token, pages = d.get("next_page_token"), pages + 1
            if not token or pages >= 20:
                break
        return out


# ============================================================================================ стратегии
@dataclass(frozen=True)
class Panel:
    """Дневные свечи вселенной ДО и ВКЛЮЧАЯ сессию решения ``asof``. Срез делает отдел — стратегия будущего не видит."""
    asof: str
    sessions: tuple[str, ...]
    bars: dict

    @classmethod
    def cut(cls, asof: str, sessions, bars: dict[str, dict[str, Bar]], universe) -> "Panel":
        days = tuple(s for s in sessions if s <= asof)
        return cls(asof, days, {u: tuple(b for d, b in sorted((bars.get(u) or {}).items()) if d <= asof)
                                for u in universe})

    def closes(self, symbol: str) -> list[float]:
        return [b.c for b in self.bars.get(symbol, ())]

    def last(self, symbol: str) -> Bar | None:
        rows = self.bars.get(symbol) or ()
        return rows[-1] if rows else None

    def fresh(self, symbol: str) -> bool:
        b = self.last(symbol)
        return b is not None and b.day == self.asof


@runtime_checkable
class Strategy(Protocol):
    """Подключаемая стратегия Shadow Desk. Только длинные позиции; сумма весов ≤ 1 (без плеча); кэш = 1 − сумма."""
    strategy_id: str
    version: str
    kind: str                  # control | candidate
    universe: tuple            # порядок = приоритет при ограничении числа позиций (предрегистрирован)
    lookback_sessions: int     # сколько сессий истории нужно в панели
    rebalance: str             # monthly
    rule: str                  # правило по-русски (для владельца)

    def target_weights(self, panel: Panel) -> dict[str, float]: ...


#: фиксированная корзина ликвидных ETF контрольной стратегии; порядок — предрегистрированный приоритет, если лимит
#: числа позиций не даёт держать все (сначала разные классы активов: акции США, длинные гособлигации США, золото)
CONTROL_UNIVERSE = ("SPY", "TLT", "GLD", "QQQ", "IWM", "EFA")
UNIVERSE_INFO = {
    "SPY": "фонд на индекс S&P 500 (фонд, не сам индекс)",
    "TLT": "фонд гособлигаций США 20+ лет (цена фонда, не доходность облигаций)",
    "GLD": "фонд золота в слитках (доля фонда, не спот XAU/USD)",
    "QQQ": "фонд на индекс Nasdaq-100 (фонд, не сам индекс)",
    "IWM": "фонд на индекс Russell 2000 (фонд, не сам индекс)",
    "EFA": "фонд акций развитых стран без США и Канады (MSCI EAFE)",
}


@dataclass(frozen=True)
class ControlEqualWeight:
    """КОНТРОЛЬ (эталон): равные веса фиксированной корзины, ребалансировка в последнюю сессию месяца.
    Ничего не подбирается и от цен не зависит — с ней сравниваются кандидаты при тех же лимитах и издержках."""
    strategy_id: str = "control_ew_etf"
    version: str = "1"
    kind: str = "control"
    universe: tuple = CONTROL_UNIVERSE
    lookback_sessions: int = 1
    rebalance: str = "monthly"
    rule: str = ("Контроль: равные веса 6 ETF (SPY, TLT, GLD, QQQ, IWM, EFA), только длинные позиции, пересмотр в "
                 "последнюю сессию месяца, исполнение по открытию следующей сессии")
    registered: str = "2026-12-09"

    def target_weights(self, panel: Panel) -> dict[str, float]:
        w = 1.0 / len(self.universe)
        return {s: w for s in self.universe}


CONTROL = ControlEqualWeight()
#: СЛОТ КАНДИДАТОВ из исследования (ETF momentum, ETF mean reversion …). Пусто: ни одна стратегия не допущена.
#: Кандидат добавляется сюда только после решения о допуске к Shadow: объект с интерфейсом Strategy, kind="candidate",
#: своя книга с тем же капиталом, лимитами и моделью издержек, что у контроля; параметры заморожены (версия).
CANDIDATES: tuple = ()


def default_strategies() -> tuple:
    return (CONTROL, *CANDIDATES)


def validate_strategy(s) -> None:
    if not isinstance(s, Strategy):
        raise TypeError("стратегия не реализует интерфейс Strategy")
    if s.kind not in ("control", "candidate") or s.rebalance != "monthly":
        raise ValueError(f"{s.strategy_id}: kind control|candidate, rebalance monthly")
    if not s.universe or len(set(s.universe)) != len(s.universe):
        raise ValueError(f"{s.strategy_id}: вселенная пустая или с повторами")


def validate_weights(s, w: dict) -> dict[str, float]:
    out = {}
    for k, v in (w or {}).items():
        v = float(v)
        if k not in s.universe:
            raise ValueError(f"{s.strategy_id}: символ {k} вне вселенной стратегии")
        if not math.isfinite(v) or v < 0:
            raise ValueError(f"{s.strategy_id}: вес {k}={v} — только длинные позиции (вес ≥ 0)")
        if v > 0:
            out[k] = v
    if sum(out.values()) > 1 + 1e-9:
        raise ValueError(f"{s.strategy_id}: сумма весов {sum(out.values()):.4f} > 1 — плечо запрещено")
    return out


# ============================================================================================ размер и лимиты
@dataclass(frozen=True)
class CostModel:
    half_spread_bps: float = 2.0
    slippage_bps: float = 3.0
    note: str = ("Допущения модели издержек (не измерения): половина спреда + проскальзывание на открытии, б.п. от цены "
                 "открытия IEX; комиссия Alpaca 0; регуляторные сборы при продаже не моделируются")

    @property
    def per_side_bps(self) -> float:
        return self.half_spread_bps + self.slippage_bps


#: что помешало бы перенести портфельную стратегию в Alpaca Paper через существующий исполнитель (по коду
#: brokers/alpaca/paper.py) — структурные ограничения, не связанные с размером позиций
PAPER_TRANSFER_BLOCKERS = (
    {"code": "stop_required", "detail": "исполнитель Alpaca Paper открывает позицию только bracket-заявкой со стопом "
                                        "и тейком при R:R ≥ 1.5; у правила ежемесячной ребалансировки стопа и тейка нет"},
    {"code": "risk_to_stop_undefined", "detail": "без стопа риск позиции не ограничен: проверка «риск до стопа ≤ 0.5 % "
                                                 "средств и ≤ остатка дневного лимита убытка» не выполнима"},
)


def plan_portfolio(weights: dict[str, float], equity: float, closes: dict[str, float], held: dict[str, int],
                   limits: PaperLimits, priority) -> dict:
    """Целевые веса → целые акции под лимитами владельца. Возвращает план и ТОЧНЫЙ перечень ограничивших лимитов."""
    blockers: list[dict] = []
    want = {s: w * equity for s, w in weights.items() if w > 0}
    order = sorted(want, key=lambda s: (-weights[s], list(priority).index(s)))
    k = int(limits.max_open_positions)
    keep, dropped = order[:k], order[k:]
    if dropped:
        blockers.append({"code": "max_open_positions", "limit": k, "requested": len(order), "kept": keep,
                         "dropped": dropped, "detail": f"цель — {len(order)} бумаг, лимит владельца — {k} позиции; по "
                                                       "предрегистрированному приоритету отброшены"})
    pct_cap = limits.max_position_pct / 100.0 * equity
    usd_cap = limits.max_position_usd
    rows, by_cap = {}, {"max_position_pct": [], "max_position_usd": [], "integer_shares": []}
    for s in keep:
        allowed, caps = want[s], []
        if allowed > pct_cap:
            allowed, caps = pct_cap, caps + ["max_position_pct"]
        if usd_cap is not None and allowed > usd_cap:
            allowed, caps = usd_cap, caps + ["max_position_usd"]
        px = closes[s]
        qty = int(math.floor(allowed / px + 1e-9)) if px > 0 else 0
        if qty == 0:
            caps.append("integer_shares")
        for c in caps:
            by_cap[c].append(s)
        rows[s] = {"weight": round(weights[s], 6), "wanted_usd": round(want[s], 2), "allowed_usd": round(allowed, 2),
                   "qty": qty, "planned_usd": round(qty * px, 2), "caps": caps}
    if by_cap["max_position_pct"]:
        blockers.append({"code": "max_position_pct", "limit": limits.max_position_pct, "symbols": by_cap["max_position_pct"],
                         "detail": f"позиция ограничена {limits.max_position_pct:g} % средств"})
    if by_cap["max_position_usd"]:
        blockers.append({"code": "max_position_usd", "limit": usd_cap, "symbols": by_cap["max_position_usd"],
                         "max_wanted_usd": round(max(want[s] for s in by_cap["max_position_usd"]), 2),
                         "detail": f"номинал позиции ограничен {usd_cap:g} USD (OWNER_CAPS)"})
    if by_cap["integer_shares"]:
        blockers.append({"code": "integer_shares", "symbols": by_cap["integer_shares"],
                         "detail": "одна акция дороже допустимого номинала — позиция не открывается"})
    planned = sum(r["planned_usd"] for r in rows.values())
    wanted_total = sum(want.values())
    dev = 0.5 * sum(abs(weights.get(s, 0.0) - (rows[s]["planned_usd"] / equity if s in rows and equity else 0.0))
                    for s in set(weights) | set(rows))
    target = {s: r["qty"] for s, r in rows.items() if r["qty"] > 0}
    orders = []
    for s in sorted(set(held) | set(target), key=lambda x: (list(priority).index(x) if x in priority else 99, x)):
        d = target.get(s, 0) - int(held.get(s, 0))
        if d:
            orders.append({"symbol": s, "side": "buy" if d > 0 else "sell", "qty": abs(d)})
    orders.sort(key=lambda o: o["side"] != "sell")              # сначала продажи — деньги для покупок
    return {"rows": rows, "orders": orders, "blockers": blockers, "equity_usd": round(equity, 2),
            "wanted_usd": round(wanted_total, 2), "planned_usd": round(planned, 2),
            "deployable_pct": round(planned / equity * 100, 3) if equity else None,
            "wanted_pct": round(wanted_total / equity * 100, 3) if equity else None,
            "deviation": round(dev, 4), "feasible": not blockers}


# ============================================================================================ журнал
SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS books (strategy_id TEXT PRIMARY KEY, version TEXT NOT NULL, kind TEXT NOT NULL,
  universe TEXT NOT NULL, rule TEXT NOT NULL, capital_usd REAL NOT NULL, capital_source TEXT NOT NULL,
  cash_usd REAL NOT NULL, start_session TEXT NOT NULL, registered_at INTEGER NOT NULL, params TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS rebalances (rebalance_id TEXT PRIMARY KEY, strategy_id TEXT NOT NULL,
  decision_session TEXT NOT NULL, decided_at INTEGER NOT NULL, fill_session TEXT, state TEXT NOT NULL,
  weights TEXT NOT NULL, plan TEXT NOT NULL, blockers TEXT NOT NULL, note TEXT, UNIQUE (strategy_id, decision_session));
CREATE TABLE IF NOT EXISTS orders (order_id TEXT PRIMARY KEY, rebalance_id TEXT NOT NULL, strategy_id TEXT NOT NULL,
  symbol TEXT NOT NULL, side TEXT NOT NULL, qty INTEGER NOT NULL, fill_session TEXT NOT NULL, state TEXT NOT NULL,
  reason TEXT, created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS fills (order_id TEXT PRIMARY KEY, strategy_id TEXT NOT NULL, symbol TEXT NOT NULL,
  side TEXT NOT NULL, qty INTEGER NOT NULL, session TEXT NOT NULL, ref_px REAL NOT NULL, fill_px REAL NOT NULL,
  half_spread_bps REAL NOT NULL, slippage_bps REAL NOT NULL, cost_usd REAL NOT NULL, realized_usd REAL,
  recorded_at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS positions (strategy_id TEXT NOT NULL, symbol TEXT NOT NULL, qty INTEGER NOT NULL,
  cost_usd REAL NOT NULL, last_px REAL, last_session TEXT, PRIMARY KEY (strategy_id, symbol));
CREATE TABLE IF NOT EXISTS marks (strategy_id TEXT NOT NULL, session TEXT NOT NULL, cash_usd REAL NOT NULL,
  value_usd REAL NOT NULL, equity_usd REAL NOT NULL, stale TEXT, PRIMARY KEY (strategy_id, session));
CREATE TABLE IF NOT EXISTS runs (run_id TEXT PRIMARY KEY, started_at INTEGER NOT NULL, finished_at INTEGER,
  status TEXT NOT NULL, note TEXT);
CREATE TABLE IF NOT EXISTS events (id INTEGER PRIMARY KEY AUTOINCREMENT, ts INTEGER NOT NULL, kind TEXT NOT NULL,
  strategy_id TEXT, payload TEXT NOT NULL);
CREATE TRIGGER IF NOT EXISTS fills_no_update BEFORE UPDATE ON fills BEGIN SELECT RAISE(ABORT, 'fills immutable'); END;
CREATE TRIGGER IF NOT EXISTS fills_no_delete BEFORE DELETE ON fills BEGIN SELECT RAISE(ABORT, 'fills immutable'); END;
CREATE TRIGGER IF NOT EXISTS rebalances_kept BEFORE DELETE ON rebalances BEGIN SELECT RAISE(ABORT, 'rebalances kept'); END;
"""


def default_path() -> Path:
    return Path.home() / "cp-private" / "alpaca" / "shadow_desk.db"


class ShadowJournal:
    """Журнал теневого отдела. Каждое изменение — одна транзакция (BEGIN IMMEDIATE): обрыв процесса не оставляет
    половины ребалансировки или исполнения; повтор прохода ничего не дублирует (уникальные ключи)."""

    def __init__(self, path: str | Path, clock=time.time):
        self.clock = clock
        self._lock = threading.Lock()
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.con = sqlite3.connect(str(path), isolation_level=None, check_same_thread=False, timeout=30)
        self.con.row_factory = sqlite3.Row
        with self._lock:
            self.con.executescript(SCHEMA)
            self.con.execute("INSERT OR IGNORE INTO meta VALUES ('desk_version', ?)", (DESK_VERSION,))
            self.core_error = None
            try:                                            # профиль CORE: только новые таблицы core_* (аддитивно)
                from brokers.alpaca import core_book
                core_book.migrate(self.con)
            except Exception as e:  # noqa: BLE001 — книги с лимитами владельца от профиля CORE не зависят
                self.core_error = f"{type(e).__name__}: {str(e)[:200]}"

    def close(self) -> None:
        self.con.close()

    def ms(self) -> int:
        return int(self.clock() * 1000)

    @contextmanager
    def tx(self):
        with self._lock:
            self.con.execute("BEGIN IMMEDIATE")
            try:
                yield self.con
            except BaseException:
                self.con.execute("ROLLBACK")
                raise
            self.con.execute("COMMIT")

    def q(self, sql: str, args=()) -> list[dict]:
        with self._lock:
            return [dict(r) for r in self.con.execute(sql, args).fetchall()]

    def event(self, kind: str, payload: dict, strategy_id: str | None = None, con=None) -> None:
        sql, args = ("INSERT INTO events (ts, kind, strategy_id, payload) VALUES (?,?,?,?)",
                     (self.ms(), kind, strategy_id, json.dumps(payload, ensure_ascii=False, default=str)))
        if con is not None:
            con.execute(sql, args)
        else:
            with self.tx() as c:
                c.execute(sql, args)

    # ---------------------------------------------------------------- проходы
    def start_run(self) -> str:
        rid = uuid.uuid4().hex[:16]
        with self.tx() as c:
            n = c.execute("UPDATE runs SET status='interrupted' WHERE finished_at IS NULL AND status='running'").rowcount
            c.execute("INSERT INTO runs VALUES (?,?,?,?,?)", (rid, self.ms(), None, "running", None))
            if n:
                self.event("recovered_interrupted_runs", {"runs": n}, con=c)
        return rid

    def finish_run(self, rid: str, status: str, note: dict) -> None:
        with self.tx() as c:
            c.execute("UPDATE runs SET finished_at=?, status=?, note=? WHERE run_id=?",
                      (self.ms(), status, json.dumps(note, ensure_ascii=False, default=str)[:20000], rid))

    # ---------------------------------------------------------------- книги
    def book(self, sid: str) -> dict | None:
        r = self.q("SELECT * FROM books WHERE strategy_id=?", (sid,))
        return r[0] if r else None

    def register(self, s, capital: float, source: str, start_session: str, params: dict) -> bool:
        with self.tx() as c:
            cur = c.execute("INSERT OR IGNORE INTO books VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                            (s.strategy_id, s.version, s.kind, json.dumps(list(s.universe)), s.rule, capital, source,
                             capital, start_session, self.ms(), json.dumps(params, ensure_ascii=False)))
            if cur.rowcount:
                self.event("book_registered", {"version": s.version, "capital_usd": capital, "source": source,
                                               "start_session": start_session}, s.strategy_id, con=c)
            return bool(cur.rowcount)

    def held(self, sid: str) -> dict[str, int]:
        return {r["symbol"]: int(r["qty"]) for r in self.q("SELECT symbol, qty FROM positions WHERE strategy_id=? "
                                                           "AND qty>0", (sid,))}


# ============================================================================================ отдел
class ShadowDesk:
    def __init__(self, source: MarketSource, journal: ShadowJournal, *, strategies=None, limits: PaperLimits | None = None,
                 costs: CostModel | None = None, capital_usd: float | None = None, env=None, clock=time.time,
                 core: bool = True, core_models=None):
        self.src, self.j, self.clock = source, journal, clock
        self.strategies = tuple(strategies if strategies is not None else default_strategies())
        for s in self.strategies:
            validate_strategy(s)
        if len({s.strategy_id for s in self.strategies}) != len(self.strategies):
            raise ValueError("повтор strategy_id")
        self.limits = limits or PaperLimits.owner(env)          # лимиты владельца — без изменений
        self.costs = costs or CostModel()
        self.capital_usd = capital_usd
        self.core, self.core_error = None, None
        if core:                                    # профиль CORE (портфельные модели): свои таблицы, без OWNER_CAPS
            try:
                from brokers.alpaca.core_book import CoreDesk
                self.core = CoreDesk(source, journal, costs=self.costs, capital_usd=capital_usd, models=core_models,
                                     wait_sessions=WAIT_SESSIONS, grace_ms=GRACE_MS)
            except Exception as e:  # noqa: BLE001 — ошибка профиля CORE не останавливает книги с лимитами владельца
                self.core_error = f"{type(e).__name__}: {str(e)[:200]}"

    def ms(self) -> int:
        return int(self.clock() * 1000)

    # ---------------------------------------------------------------- один проход
    def run_once(self) -> dict:
        rid = self.j.start_run()
        try:
            rep = self._step()
        except Exception as e:
            self.j.finish_run(rid, "error", {"error": type(e).__name__, "detail": str(e)[:300]})
            raise
        if (self.core is not None or self.core_error) and rep.get("status") != "no_sessions":
            rep["core"] = self._core_step()
        self.j.finish_run(rid, rep.get("status", "ok"), rep)
        rep["run_id"] = rid
        return rep

    def _core_step(self) -> dict:
        """Шаг профиля CORE ПОСЛЕ книг с лимитами владельца: его ошибка записывается и не трогает их результаты."""
        try:
            if self.core is None:
                raise RuntimeError(f"профиль CORE не запущен: {self.core_error}")
            return self.core.step(self.ms())
        except Exception as e:  # noqa: BLE001 — причина в журнале; книги control/candidate уже записаны
            self.j.event("core_error", {"error": type(e).__name__, "detail": str(e)[:300]})
            return {"status": "error", "error": type(e).__name__, "detail": str(e)[:300]}

    def _step(self) -> dict:
        now = self.ms()
        today = datetime.fromtimestamp(now / 1000, tz=timezone.utc).date()
        look = max(s.lookback_sessions for s in self.strategies)
        start = today - timedelta(days=int(look * 1.6) + 20)
        need = self._earliest_needed()
        if need:
            start = min(start, date.fromisoformat(need) - timedelta(days=7))
        cal = self.src.calendar(start, today + timedelta(days=14))
        done = [s for s in cal if s.close_ms + GRACE_MS <= now]
        rep: dict = {"status": "ok", "now_ms": now, "feed": FEED, "data_note": IEX_NOTE, "fills": 0, "canceled": 0,
                     "marks": 0, "rebalances": [], "waiting": []}
        if not done:
            rep["status"] = "no_sessions"
            return rep
        last = done[-1]
        universe = sorted({u for s in self.strategies for u in s.universe})
        bars = self.src.daily_bars(universe, start, now / 1000)
        latest = {u: (max(bars[u]) if bars.get(u) else None) for u in universe}
        rep["last_session"] = last.day
        rep["stale_symbols"] = sorted(u for u in universe if (latest[u] or "") < last.day)
        rep["latest_bar"] = latest
        for s in self.strategies:
            self._ensure_book(s, last.day)
        days = [s.day for s in cal]
        done_days = [s.day for s in done]
        f, c = self._fills(bars, done_days)
        rep["fills"], rep["canceled"] = f, c
        rep["marks"] = self._marks(bars, done_days)
        for s in self.strategies:
            r = self._rebalance(s, bars, cal, days, done_days, now)
            if r:
                (rep["waiting"] if r.get("state") == "waiting" else rep["rebalances"]).append(r)
        rep["reconcile"] = self.reconcile()
        if rep["stale_symbols"]:
            rep["status"] = "stale_data"
        return rep

    def _earliest_needed(self) -> str | None:
        rows = self.j.q("SELECT MIN(fill_session) AS d FROM orders WHERE state='pending'")
        pend = rows[0]["d"] if rows else None
        cands = [pend] if pend else []
        for b in self.j.q("SELECT strategy_id, start_session FROM books"):
            m = self.j.q("SELECT MAX(session) AS d FROM marks WHERE strategy_id=?", (b["strategy_id"],))
            cands.append((m[0]["d"] if m and m[0]["d"] else b["start_session"]))
        return min(cands) if cands else None

    def _ensure_book(self, s, start_session: str) -> None:
        have = self.j.book(s.strategy_id)
        if have:
            if have["version"] != s.version:              # предрегистрация: правила книги после старта не меняются
                raise ValueError(f"{s.strategy_id}: версия {s.version} ≠ версии книги {have['version']} — "
                                 "новые правила регистрируются новой книгой (новый strategy_id)")
            return
        if self.capital_usd is not None:
            cap, src = float(self.capital_usd), "parameter"
        else:
            cap, src = self.src.paper_equity(), "paper_equity_at_start"
        if not (math.isfinite(cap) and cap > 0):
            raise ValueError("капитал книги не определён")
        self.j.register(s, round(cap, 2), src, start_session,
                        {"limits": {k: getattr(self.limits, k) for k in ("max_open_positions", "max_position_usd",
                                                                         "max_position_pct", "max_daily_loss_usd",
                                                                         "daily_loss_pct", "max_data_age_s")},
                         "costs": {"half_spread_bps": self.costs.half_spread_bps,
                                   "slippage_bps": self.costs.slippage_bps}})

    # ---------------------------------------------------------------- виртуальное исполнение
    def _fills(self, bars, done_days: list[str]) -> tuple[int, int]:
        pend = self.j.q("SELECT * FROM orders WHERE state='pending' ORDER BY fill_session, "
                        "CASE side WHEN 'sell' THEN 0 ELSE 1 END, symbol")
        filled = canceled = 0
        for o in pend:
            if o["fill_session"] not in done_days:
                continue
            b = (bars.get(o["symbol"]) or {}).get(o["fill_session"])
            if b is None:
                after = sum(1 for d in done_days if d > o["fill_session"])
                if after >= WAIT_SESSIONS:
                    self._cancel(o, "NO_DATA", f"нет дневной свечи IEX за сессию исполнения ({after} сессий ожидания)")
                    canceled += 1
                continue
            r = self._fill(o, b)
            filled += r == "filled"
            canceled += r == "canceled"
        return filled, canceled

    def _cancel(self, o: dict, code: str, why: str, con=None) -> None:
        def do(c):
            c.execute("UPDATE orders SET state='canceled', reason=?, updated_at=? WHERE order_id=? AND state='pending'",
                      (f"{code}: {why}", self.ms(), o["order_id"]))
            self.j.event("order_canceled", {"order_id": o["order_id"], "code": code, "why": why}, o["strategy_id"], con=c)
        if con is not None:
            do(con)
        else:
            with self.j.tx() as c:
                do(c)

    def _fill(self, o: dict, b: Bar) -> str:
        """Исполнение по открытию сессии + издержки. Перед покупкой — те же проверки лимитов, что у paper-исполнителя
        в момент отправки: число позиций, номинал (USD и % средств), деньги, дневной убыток прошлой сессии."""
        sid, sym, L = o["strategy_id"], o["symbol"], self.limits
        bps = self.costs.per_side_bps / 1e4
        with self.j.tx() as c:
            if c.execute("SELECT state FROM orders WHERE order_id=?", (o["order_id"],)).fetchone()["state"] != "pending":
                return "skip"
            book = dict(c.execute("SELECT * FROM books WHERE strategy_id=?", (sid,)).fetchone())
            pos = c.execute("SELECT qty, cost_usd FROM positions WHERE strategy_id=? AND symbol=?", (sid, sym)).fetchone()
            q0, cost0 = (int(pos["qty"]), float(pos["cost_usd"])) if pos else (0, 0.0)
            qty, note = int(o["qty"]), []
            if o["side"] == "buy":
                px = b.o * (1 + bps)
                prev = c.execute("SELECT session, equity_usd FROM marks WHERE strategy_id=? AND session<? "
                                 "ORDER BY session DESC LIMIT 2", (sid, o["fill_session"])).fetchall()
                equity = float(prev[0]["equity_usd"]) if prev else float(book["capital_usd"])
                if len(prev) == 2:
                    loss = float(prev[1]["equity_usd"]) - float(prev[0]["equity_usd"])
                    cap = min(L.max_daily_loss_usd if L.max_daily_loss_usd is not None else math.inf,
                              L.daily_loss_pct / 100 * float(prev[1]["equity_usd"]))
                    if loss >= cap:
                        self.j.event("kill_switch_would_engage", {"session": prev[0]["session"], "loss_usd": round(loss, 2),
                                                                  "limit_usd": round(cap, 2)}, sid, con=c)
                        self._cancel(o, "DAILY_LOSS", f"убыток прошлой сессии {loss:.2f} USD ≥ лимита {cap:.2f} USD — "
                                                      "в paper-контуре сработала бы аварийная остановка", con=c)
                        return "canceled"
                n_pos = c.execute("SELECT COUNT(*) FROM positions WHERE strategy_id=? AND qty>0 AND symbol<>?",
                                  (sid, sym)).fetchone()[0]
                if q0 == 0 and n_pos >= L.max_open_positions:
                    self._cancel(o, "OPEN_LIMIT", f"уже {n_pos} позиций (лимит {L.max_open_positions})", con=c)
                    return "canceled"
                caps = [L.max_position_pct / 100 * equity]
                if L.max_position_usd is not None:
                    caps.append(L.max_position_usd)
                room = int(math.floor(min(caps) / px + 1e-9)) - q0
                if room < qty:
                    note.append(f"номинал на открытии выше лимита — {qty} → {max(room, 0)} акций")
                    qty = max(room, 0)
                cash_room = int(math.floor(float(book["cash_usd"]) / px + 1e-9))
                if cash_room < qty:
                    note.append(f"недостаточно виртуальных денег — {qty} → {cash_room} акций")
                    qty = cash_room
                if qty <= 0:
                    self._cancel(o, "POSITION_SIZE", "; ".join(note) or "нулевой объём", con=c)
                    return "canceled"
                cash = float(book["cash_usd"]) - qty * px
                q1, cost1, realized = q0 + qty, cost0 + qty * px, None
            else:
                px = b.o * (1 - bps)
                if qty > q0:
                    note.append(f"продажа не больше остатка — {qty} → {q0} акций")
                    qty = q0
                if qty <= 0:
                    self._cancel(o, "NO_POSITION", "позиции нет — продавать нечего", con=c)
                    return "canceled"
                avg = cost0 / q0
                realized = (px - avg) * qty
                q1, cost1 = q0 - qty, cost0 - avg * qty
                cash = float(book["cash_usd"]) + qty * px
            cost_usd = qty * b.o * bps
            c.execute("INSERT INTO fills VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                      (o["order_id"], sid, sym, o["side"], qty, o["fill_session"], b.o, px, self.costs.half_spread_bps,
                       self.costs.slippage_bps, cost_usd, realized, self.ms()))
            if q1 > 0:
                c.execute("INSERT INTO positions VALUES (?,?,?,?,?,?) ON CONFLICT(strategy_id, symbol) DO UPDATE SET "
                          "qty=excluded.qty, cost_usd=excluded.cost_usd", (sid, sym, q1, cost1, b.o, o["fill_session"]))
            else:
                c.execute("DELETE FROM positions WHERE strategy_id=? AND symbol=?", (sid, sym))
            c.execute("UPDATE books SET cash_usd=? WHERE strategy_id=?", (cash, sid))
            c.execute("UPDATE orders SET state='filled', reason=?, updated_at=? WHERE order_id=?",
                      ("; ".join(note) or None, self.ms(), o["order_id"]))
        return "filled"

    # ---------------------------------------------------------------- оценка книг
    def _marks(self, bars, done_days: list[str]) -> int:
        n = 0
        for book in self.j.q("SELECT * FROM books"):
            sid = book["strategy_id"]
            last = self.j.q("SELECT MAX(session) AS d FROM marks WHERE strategy_id=?", (sid,))[0]["d"]
            pend = self.j.q("SELECT MIN(fill_session) AS d FROM orders WHERE strategy_id=? AND state='pending'", (sid,))
            block = pend[0]["d"] if pend else None
            for day in done_days:
                if day < book["start_session"] or (last and day <= last):
                    continue
                if block and day >= block:                       # сначала исполнение, потом оценка этой сессии
                    break
                self._mark(sid, day, bars)
                n += 1
        return n

    def _mark(self, sid: str, day: str, bars) -> None:
        L = self.limits
        with self.j.tx() as c:
            book = dict(c.execute("SELECT * FROM books WHERE strategy_id=?", (sid,)).fetchone())
            value, stale = 0.0, []
            for p in c.execute("SELECT * FROM positions WHERE strategy_id=? AND qty>0", (sid,)).fetchall():
                ser = bars.get(p["symbol"]) or {}
                b = ser.get(day)
                if b is None:
                    prior = [d for d in ser if d <= day]
                    px = ser[max(prior)].c if prior else (p["last_px"] or p["cost_usd"] / p["qty"])
                    stale.append(p["symbol"])
                else:
                    px = b.c
                value += p["qty"] * px
                c.execute("UPDATE positions SET last_px=?, last_session=? WHERE strategy_id=? AND symbol=?",
                          (px, day, sid, p["symbol"]))
            eq = float(book["cash_usd"]) + value
            prev = c.execute("SELECT equity_usd FROM marks WHERE strategy_id=? AND session<? ORDER BY session DESC "
                             "LIMIT 1", (sid, day)).fetchone()
            c.execute("INSERT OR IGNORE INTO marks VALUES (?,?,?,?,?,?)",
                      (sid, day, float(book["cash_usd"]), value, eq, json.dumps(stale) if stale else None))
            if prev is not None:
                loss = float(prev["equity_usd"]) - eq
                cap = min(L.max_daily_loss_usd if L.max_daily_loss_usd is not None else math.inf,
                          L.daily_loss_pct / 100 * float(prev["equity_usd"]))
                if loss >= cap:
                    self.j.event("daily_loss_cap", {"session": day, "loss_usd": round(loss, 2), "limit_usd": round(cap, 2)},
                                 sid, con=c)

    # ---------------------------------------------------------------- ребалансировка
    def _rebalance(self, s, bars, cal: list[Session], days: list[str], done_days: list[str], now: int) -> dict | None:
        book = self.j.book(s.strategy_id)
        recorded = {r["decision_session"] for r in self.j.q("SELECT decision_session FROM rebalances WHERE "
                                                             "strategy_id=?", (s.strategy_id,))}
        nxt = {days[i]: days[i + 1] for i in range(len(days) - 1)}
        sched = [d for d in done_days if d >= book["start_session"]
                 and (d == book["start_session"] or (d in nxt and nxt[d][:7] != d[:7]))]
        todo = [d for d in sched if d not in recorded]
        if not todo:
            return None
        for d in todo[:-1]:
            self._record(s, d, "skipped", {}, {"orders": [], "rows": {}}, [{"code": "missed", "detail":
                         "пропущена: к проходу уже наступила более поздняя дата пересмотра (ПК был выключен)"}], now, None)
        d = todo[-1]
        missing = [u for u in s.universe if d not in (bars.get(u) or {})]
        if missing:
            after = sum(1 for x in done_days if x > d)
            if after < WAIT_SESSIONS:
                return {"strategy_id": s.strategy_id, "decision_session": d, "state": "waiting",
                        "stale_symbols": missing}
            return self._record(s, d, "skipped", {}, {"orders": [], "rows": {}},
                                [{"code": "stale_data", "symbols": missing,
                                  "detail": f"нет дневных свечей IEX за сессию решения ({after} сессий ожидания)"}],
                                now, None)
        panel = Panel.cut(d, days, bars, s.universe)
        weights = validate_weights(s, s.target_weights(panel))
        closes = {u: bars[u][d].c for u in s.universe}
        held = self.j.held(s.strategy_id)
        cash = self.j.book(s.strategy_id)["cash_usd"]
        for u in held:
            b = (bars.get(u) or {}).get(d)
            closes.setdefault(u, b.c if b else self._last_px(s.strategy_id, u))
        equity = cash + sum(q * closes[u] for u, q in held.items())
        plan = plan_portfolio(weights, equity, closes, held, self.limits, s.universe)
        fill = next((x.day for x in cal if x.open_ms > now), None)
        if fill is None:
            raise RuntimeError("календарь биржи не содержит следующей сессии")
        return self._record(s, d, "planned" if plan["orders"] else "no_change", weights, plan, plan["blockers"], now, fill)

    def _last_px(self, sid: str, sym: str) -> float:
        r = self.j.q("SELECT last_px, cost_usd, qty FROM positions WHERE strategy_id=? AND symbol=?", (sid, sym))
        return float(r[0]["last_px"] or r[0]["cost_usd"] / r[0]["qty"]) if r else 0.0

    def _record(self, s, d: str, state: str, weights: dict, plan: dict, blockers: list, now: int,
                fill: str | None) -> dict:
        rid = f"{s.strategy_id}@{s.version}:{d}"
        try:
            with self.j.tx() as c:
                stale = c.execute("SELECT * FROM orders WHERE strategy_id=? AND state='pending'", (s.strategy_id,)).fetchall()
                if state in ("planned", "no_change"):
                    for o in stale:
                        self._cancel(dict(o), "SUPERSEDED", "заменена более поздней ребалансировкой", con=c)
                c.execute("INSERT INTO rebalances VALUES (?,?,?,?,?,?,?,?,?,?)",
                          (rid, s.strategy_id, d, now, fill, state, json.dumps(weights),
                           json.dumps(plan, ensure_ascii=False), json.dumps(blockers, ensure_ascii=False), None))
                for o in plan.get("orders") or []:
                    c.execute("INSERT INTO orders VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                              (f"{rid}:{o['symbol']}", rid, s.strategy_id, o["symbol"], o["side"], o["qty"], fill,
                               "pending", None, now, now))
                self.j.event("rebalance", {"rebalance_id": rid, "state": state, "orders": len(plan.get("orders") or []),
                                           "blockers": [b["code"] for b in blockers]}, s.strategy_id, con=c)
        except sqlite3.IntegrityError:                         # параллельный проход уже записал это решение
            return {"strategy_id": s.strategy_id, "decision_session": d, "state": "duplicate"}
        return {"strategy_id": s.strategy_id, "rebalance_id": rid, "decision_session": d, "fill_session": fill,
                "state": state, "orders": len(plan.get("orders") or []), "blockers": [b["code"] for b in blockers]}

    # ---------------------------------------------------------------- сверка
    def reconcile(self) -> dict:
        """Позиции и деньги книг ← неизменяемый журнал исполнений. Расхождение — событие и восстановление по журналу;
        исполненная заявка без записи исполнения (и наоборот) — событие; состояние ребалансировок обновляется."""
        out = {"ok": True, "mismatches": []}
        with self.j.tx() as c:
            for book in [dict(r) for r in c.execute("SELECT * FROM books").fetchall()]:
                sid = book["strategy_id"]
                cash, pos = float(book["capital_usd"]), {}
                for f in c.execute("SELECT * FROM fills WHERE strategy_id=? ORDER BY rowid", (sid,)).fetchall():
                    q, cost = pos.get(f["symbol"], (0, 0.0))
                    if f["side"] == "buy":
                        pos[f["symbol"]] = (q + f["qty"], cost + f["qty"] * f["fill_px"])
                        cash -= f["qty"] * f["fill_px"]
                    else:
                        avg = cost / q if q else 0.0
                        pos[f["symbol"]] = (q - f["qty"], cost - avg * f["qty"])
                        cash += f["qty"] * f["fill_px"]
                pos = {k: v for k, v in pos.items() if v[0] != 0}
                have = {r["symbol"]: (int(r["qty"]), float(r["cost_usd"]))
                        for r in c.execute("SELECT * FROM positions WHERE strategy_id=?", (sid,)).fetchall()}
                bad = [sym for sym in set(pos) | set(have)
                       if sym not in pos or sym not in have or pos[sym][0] != have[sym][0]
                       or abs(pos[sym][1] - have[sym][1]) > 1e-6]
                if abs(cash - float(book["cash_usd"])) > 1e-6:
                    bad.append("cash")
                if bad:
                    out["ok"] = False
                    out["mismatches"].append({"strategy_id": sid, "items": sorted(bad)})
                    self.j.event("reconcile_mismatch", {"items": sorted(bad)}, sid, con=c)
                    for sym in set(have) - set(pos):
                        c.execute("DELETE FROM positions WHERE strategy_id=? AND symbol=?", (sid, sym))
                    for sym, (q, cost) in pos.items():
                        c.execute("INSERT INTO positions (strategy_id, symbol, qty, cost_usd) VALUES (?,?,?,?) "
                                  "ON CONFLICT(strategy_id, symbol) DO UPDATE SET qty=excluded.qty, "
                                  "cost_usd=excluded.cost_usd", (sid, sym, q, cost))
                    c.execute("UPDATE books SET cash_usd=? WHERE strategy_id=?", (cash, sid))
                orphan = c.execute("SELECT o.order_id FROM orders o LEFT JOIN fills f USING(order_id) WHERE "
                                   "o.strategy_id=? AND ((o.state='filled' AND f.order_id IS NULL) OR "
                                   "(o.state<>'filled' AND f.order_id IS NOT NULL))", (sid,)).fetchall()
                if orphan:
                    out["ok"] = False
                    out["mismatches"].append({"strategy_id": sid, "orders": [r[0] for r in orphan]})
                    self.j.event("reconcile_orders", {"orders": [r[0] for r in orphan]}, sid, con=c)
            for r in c.execute("SELECT rebalance_id FROM rebalances WHERE state='planned'").fetchall():
                st = [x[0] for x in c.execute("SELECT state FROM orders WHERE rebalance_id=?", (r[0],)).fetchall()]
                if st and "pending" not in st:
                    c.execute("UPDATE rebalances SET state=? WHERE rebalance_id=?",
                              ("executed" if all(x == "filled" for x in st) else "partial", r[0]))
        return out


# ============================================================================================ результаты
def _dd(curve: list[float]) -> float:
    peak, mdd = None, 0.0
    for e in curve:
        peak = e if peak is None or e > peak else peak
        if peak:
            mdd = max(mdd, (peak - e) / peak * 100)
    return round(mdd, 4)


def summarize(con: sqlite3.Connection, *, now: float | None = None, rebalances: int = 6) -> dict:
    """Результаты по книгам из журнала (только SELECT — годится и для соединения mode=ro). Цены за акцию не выдаются:
    только $ и %, число акций и веса."""
    con.row_factory = sqlite3.Row
    now = time.time() if now is None else now

    def rows(sql, args=()):
        return [dict(r) for r in con.execute(sql, args).fetchall()]
    books = []
    for b in rows("SELECT * FROM books ORDER BY CASE kind WHEN 'control' THEN 0 ELSE 1 END, strategy_id"):  # без CORE
        sid = b["strategy_id"]
        pos = rows("SELECT * FROM positions WHERE strategy_id=? AND qty>0 ORDER BY symbol", (sid,))
        fills = rows("SELECT side, qty, cost_usd, realized_usd, session, symbol FROM fills WHERE strategy_id=? "
                     "ORDER BY rowid", (sid,))
        marks = rows("SELECT session, equity_usd FROM marks WHERE strategy_id=? ORDER BY session", (sid,))
        cap = float(b["capital_usd"])
        px = {p["symbol"]: float(p["last_px"] or p["cost_usd"] / p["qty"]) for p in pos}
        value = sum(p["qty"] * px[p["symbol"]] for p in pos)
        equity = float(b["cash_usd"]) + value
        sells = [f["realized_usd"] for f in fills if f["side"] == "sell" and f["realized_usd"] is not None]
        gw, gl = sum(x for x in sells if x > 0), -sum(x for x in sells if x < 0)
        net = equity - cap
        positions = [{"symbol": p["symbol"], "qty": int(p["qty"]),
                      "value_usd": round(p["qty"] * px[p["symbol"]], 2),
                      "unrealized_usd": round(p["qty"] * px[p["symbol"]] - p["cost_usd"], 2),
                      "weight_pct": round(p["qty"] * px[p["symbol"]] / equity * 100, 3) if equity else None,
                      "valued_session": p["last_session"]} for p in pos]
        rb = rows("SELECT rebalance_id, decision_session, decided_at, fill_session, state, plan, blockers FROM "
                  "rebalances WHERE strategy_id=? ORDER BY decision_session DESC LIMIT ?", (sid, rebalances))
        rbo = []
        for r in rb:
            plan = json.loads(r["plan"] or "{}")
            rbo.append({"decision_session": r["decision_session"], "fill_session": r["fill_session"], "state": r["state"],
                        "decided_at": _iso(r["decided_at"]), "orders": len(plan.get("orders") or []),
                        "orders_detail": [{"symbol": o["symbol"], "side": o["side"], "qty": o["qty"]}
                                          for o in plan.get("orders") or []],
                        "blockers": json.loads(r["blockers"] or "[]"),
                        "deployable_pct": plan.get("deployable_pct"), "wanted_pct": plan.get("wanted_pct"),
                        "deviation": plan.get("deviation"),
                        "rows": [{"symbol": k, **{x: v.get(x) for x in ("weight", "wanted_usd", "allowed_usd", "qty",
                                                                         "planned_usd", "caps")}}
                                 for k, v in (plan.get("rows") or {}).items()]})
        orders = rows("SELECT state, COUNT(*) AS n FROM orders WHERE strategy_id=? GROUP BY state", (sid,))
        ev = rows("SELECT kind, COUNT(*) AS n FROM events WHERE strategy_id=? GROUP BY kind", (sid,))
        evd = {e["kind"]: e["n"] for e in ev}
        canceled = rows("SELECT symbol, side, qty, fill_session, reason FROM orders WHERE strategy_id=? AND "
                        "state='canceled' ORDER BY updated_at DESC LIMIT 5", (sid,))
        books.append({
            "strategy_id": sid, "version": b["version"], "kind": b["kind"], "rule": b["rule"],
            "universe": json.loads(b["universe"]), "start_session": b["start_session"],
            "capital_usd": round(cap, 2), "capital_source": b["capital_source"],
            "equity_usd": round(equity, 2), "cash_usd": round(float(b["cash_usd"]), 2),
            "exposure_usd": round(value, 2), "exposure_pct": round(value / equity * 100, 3) if equity else None,
            "net_pnl_usd": round(net, 2), "return_pct": round(net / cap * 100, 4) if cap else None,
            "realized_usd": round(sum(sells), 2),
            "unrealized_usd": round(sum(p["unrealized_usd"] for p in positions), 2),
            "costs_usd": round(sum(f["cost_usd"] for f in fills), 2),
            "closed_trades": len(sells), "wins": sum(1 for x in sells if x > 0),
            "losses": sum(1 for x in sells if x <= 0),
            "win_rate": round(sum(1 for x in sells if x > 0) / len(sells), 3) if sells else None,
            "profit_factor": round(gw / gl, 3) if gl > 0 else None,
            "max_drawdown_pct": _dd([m["equity_usd"] for m in marks] + ([equity] if marks else [])),
            "marks": len(marks), "last_mark_session": marks[-1]["session"] if marks else None,
            "open_positions": positions, "open_total": len(positions),
            "closed": [{"symbol": f["symbol"], "session": f["session"], "qty": f["qty"],
                        "realized_usd": round(f["realized_usd"], 2)}
                       for f in fills if f["side"] == "sell" and f["realized_usd"] is not None][-20:],
            "fills_total": len(fills), "orders_by_state": {o["state"]: o["n"] for o in orders},
            "canceled_recent": [{**{k: c[k] for k in ("symbol", "side", "qty", "fill_session")},
                                 "why": (c["reason"] or "")[:200]} for c in canceled],
            "rebalances": rbo,
            "daily_loss_cap_days": evd.get("daily_loss_cap", 0),
            "reconcile_mismatches": evd.get("reconcile_mismatch", 0) + evd.get("reconcile_orders", 0)})
    runs = rows("SELECT run_id, started_at, finished_at, status, note FROM runs ORDER BY started_at DESC LIMIT 400")
    ok = [r for r in runs if r["status"] in ("ok", "stale_data", "no_sessions") and r["finished_at"]]
    day0 = int(now // 86400 * 86400) * 1000
    last_note = {}
    if runs and runs[0].get("note"):
        try:
            last_note = json.loads(runs[0]["note"])
        except ValueError:
            last_note = {}
    meta = {r["k"]: r["v"] for r in rows("SELECT k, v FROM meta")}
    try:
        from brokers.alpaca import core_book
        core = core_book.summarize_core(con)
    except Exception as e:  # noqa: BLE001 — сбой профиля CORE не мешает сводке книг с лимитами владельца
        core = {"status": "error", "detail": type(e).__name__, "books": []}
    return {"desk_version": meta.get("desk_version"), "books": books, "core": core,
            "runs": {"last_started_at": _iso(runs[0]["started_at"]) if runs else None,
                     "last_status": runs[0]["status"] if runs else None,
                     "last_ok_at": _iso(ok[0]["finished_at"]) if ok else None,
                     "last_session": last_note.get("last_session"),
                     "stale_symbols": last_note.get("stale_symbols"),
                     "last_error": (last_note.get("error") if runs and runs[0]["status"] == "error" else None),
                     "runs_today": sum(1 for r in runs if r["started_at"] >= day0),
                     "errors_24h": sum(1 for r in runs if r["status"] == "error" and r["started_at"] >= now * 1000 - 86_400_000),
                     "interrupted_total": sum(1 for r in runs if r["status"] == "interrupted"),
                     "core_last_status": (last_note.get("core") or {}).get("status")}}


def _iso(ms) -> str | None:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(int(ms) / 1000)) if ms else None
