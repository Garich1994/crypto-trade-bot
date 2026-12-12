"""Private Paper Trading — виртуальное исполнение владельца по данным Gemini. Реальных сделок нет и не готовится.

Утверждённые лимиты (не меняются кодом; окружение может их только СУЗИТЬ):
  виртуальный капитал $10 000 · дневной убыток $100 · позиция ≤ $1 000 · не больше 3 открытых · котировка ≤ 60 с.

Модель исполнения (консервативная; последняя цена сделки НИКОГДА не считается гарантированным исполнением):
- эталон — событие WebSocket Gemini bookTicker (время биржи, ≤ лимита возраста; `PrivateMarketData.reference_quote`);
- глубина — стакан Gemini (REST /v1/book), полученный ПОСЛЕ задержки `latency_ms` (решение → заявка);
  уровни стакана не бывают лучше эталонной лучшей цены WebSocket (берётся худшая из двух);
- видимый объём уровня используется только частично (`visible_fraction`): часть забирают другие участники;
- рыночная покупка проходит уровни ask снизу вверх, продажа — уровни bid сверху вниз, но не дальше
  `max_slippage_bps` от эталона: остаток не исполняется (частичное исполнение, отмечается);
- задержка: дополнительно `latency_bps` неблагоприятного сдвига цены за время доставки заявки;
- комиссия Gemini — taker базового уровня (ActiveTrader Fee Schedule от 1.09.2026: ≥ $0 → taker 1.20 %,
  maker 0.60 %); рыночная заявка — всегда taker;
- расхождение эталона WebSocket и стакана REST больше `max_book_divergence_bps` — отказ (данные несогласованы).
Только спот и только длинные позиции (без маржи, плеча и коротких продаж).

Два раздельных контура (раздельные счета, раздельные отчёты):
- `main` — только стратегии с правом «paper» от владельца (Strategy Lab: статус paper_trading/approved);
- `experimental` — ЭКСПЕРИМЕНТАЛЬНЫЙ СИМУЛЯТОР для неподтверждённых стратегий; результаты помечены и не являются
  подтверждением стратегии и основанием для допуска.
"""
from __future__ import annotations

import json
import math
import os
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path

from market_data import rights, source_policy

_ROOT = Path(__file__).resolve().parent.parent
BOOKS = {"main": "Основной контур (только допущенные владельцем стратегии)",
         "experimental": "ЭКСПЕРИМЕНТАЛЬНЫЙ СИМУЛЯТОР — стратегия не подтверждена; результат не является подтверждением",
         "signals": "ДЕМОКОНТУР АНАЛИЗА ГРАФИКОВ (Signal Desk) — экспериментальное правило, отдельный счёт; результат не "
                    "является подтверждением прибыльности",
         "trend": "ДЕМОКОНТУР ПРОВЕРКИ ВПЕРЁД R4 (тренд BTC/ETH) — гипотеза после исследования R3, отдельный счёт; "
                  "не доказанная стратегия"}
SYMBOLS = ("BTCUSD", "ETHUSD", "SOLUSD")


def register_symbols(symbols) -> None:
    """Дополнительные рынки Gemini к USD для виртуальных позиций (эталон — market_data.private.PRIVATE_REFERENCE)."""
    global SYMBOLS
    add = tuple(s.upper() for s in symbols if s.upper() not in SYMBOLS)
    if any(not s.endswith("USD") for s in add):
        raise ValueError("симулятор: только рынки к USD")
    SYMBOLS = SYMBOLS + add


class PaperError(Exception):
    """Операция отклонена; `code` — машинная причина, текст — для владельца."""

    def __init__(self, code: str, msg: str):
        super().__init__(msg)
        self.code = code


@dataclass(frozen=True)
class Limits:
    capital_usd: float = 10_000.0
    daily_loss_usd: float = 100.0
    max_position_usd: float = 1_000.0
    max_open: int = 3
    max_quote_age_sec: float = 60.0

    @classmethod
    def approved(cls) -> "Limits":
        """Утверждённые лимиты; SAFETY_* в окружении могут только сузить (больше утверждённого — игнорируется)."""
        base = cls()

        def env(k, cur, cast=float):
            try:
                v = cast(os.environ.get(k, ""))
            except ValueError:
                return cur
            return v if (isinstance(v, int) or math.isfinite(v)) and 0 < v < cur else cur
        return cls(base.capital_usd, env("SAFETY_MAX_DAILY_LOSS_USDT", base.daily_loss_usd),
                   env("SAFETY_MAX_POSITION_USDT", base.max_position_usd),
                   env("SAFETY_MAX_OPEN_POSITIONS", base.max_open, int),
                   env("SAFETY_MAX_DATA_AGE_SEC", base.max_quote_age_sec))


from economics.fees import GEMINI as _GEMINI_FEES  # noqa: E402 — единый справочник тарифов


@dataclass(frozen=True)
class FeeModel:
    """Комиссии площадки исполнения. По умолчанию — базовый уровень Gemini (оборот владельца не подтверждён)."""
    taker: float = _GEMINI_FEES.base.taker
    maker: float = _GEMINI_FEES.base.maker
    source: str = "Gemini ActiveTrader Fee Schedule, редакция 1.09.2026, базовый уровень (оборот ≥ $0)"


@dataclass(frozen=True)
class ExecModel:
    latency_ms: int = 300
    latency_bps: float = 2.0
    visible_fraction: float = 0.5
    max_slippage_bps: float = 50.0
    max_book_divergence_bps: float = 25.0
    min_notional_usd: float = 10.0
    book_depth: int = 50


@dataclass
class FillResult:
    side: str
    requested_usd: float
    qty: float
    avg_price: float
    notional: float
    fee: float
    ref_bid: float
    ref_ask: float
    ref_event_ts: float
    levels_used: int
    partial: bool
    slippage_usd: float          # против эталонной лучшей цены WebSocket (без комиссии)
    latency_ms: int
    notes: list = field(default_factory=list)

    def to_dict(self) -> dict:
        return asdict(self)


def simulate_market_fill(side: str, *, usd: float | None = None, qty: float | None = None, ref: dict, book,
                         fees: FeeModel, ex: ExecModel) -> FillResult:
    """Рыночная заявка против стакана. Покупка — на сумму `usd`, продажа — количества `qty`."""
    bid, ask = float(ref["bid"]), float(ref["ask"])
    if side == "buy":
        levels, best = list(book.asks), ask
        rb = book.asks[0][0] if book.asks else None
    else:
        levels, best = list(book.bids), bid
        rb = book.bids[0][0] if book.bids else None
    if rb is None:
        raise PaperError("NO_BOOK", "стакан пуст — исполнение не моделируется")
    if abs(rb / best - 1) * 1e4 > ex.max_book_divergence_bps:
        raise PaperError("BOOK_DIVERGENCE", f"стакан REST и котировка WebSocket расходятся > {ex.max_book_divergence_bps} б.п.")
    sgn = 1 if side == "buy" else -1
    lat = 1 + sgn * ex.latency_bps / 1e4
    cap = best * (1 + sgn * ex.max_slippage_bps / 1e4)
    got_q = got_usd = 0.0
    used = 0
    notes = []
    want_usd = usd if side == "buy" else None
    want_q = qty if side == "sell" else None
    for p, q in levels:
        px = (max(p, best) if side == "buy" else min(p, best)) * lat     # уровень не лучше эталона + задержка
        if (side == "buy" and px > cap) or (side == "sell" and px < cap):
            notes.append("достигнут предел проскальзывания")
            break
        avail = q * ex.visible_fraction
        if side == "buy":
            take_q = min(avail, (want_usd - got_usd) / px)
        else:
            take_q = min(avail, want_q - got_q)
        if take_q <= 0:
            break
        got_q += take_q
        got_usd += take_q * px
        used += 1
        if (side == "buy" and got_usd >= want_usd * (1 - 1e-9)) or (side == "sell" and got_q >= want_q * (1 - 1e-12)):
            break
    else:
        if used == len(levels):
            notes.append("глубины полученного стакана не хватило")
    if got_q <= 0 or got_usd < ex.min_notional_usd:
        raise PaperError("LIQUIDITY", "в пределах проскальзывания исполнить нечего (или меньше минимума)")
    partial = (side == "buy" and got_usd < want_usd * (1 - 1e-6)) or (side == "sell" and got_q < want_q * (1 - 1e-9))
    avg = got_usd / got_q
    return FillResult(side, float(want_usd or got_usd), got_q, avg, got_usd, got_usd * fees.taker, bid, ask,
                      float(ref.get("event_ts") or 0), used, partial, abs(avg - best) * got_q, ex.latency_ms, notes)


SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts (book TEXT PRIMARY KEY, capital REAL NOT NULL, cash REAL NOT NULL,
    created_at REAL NOT NULL, peak_equity REAL NOT NULL, max_drawdown REAL NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS positions (position_id TEXT PRIMARY KEY, book TEXT NOT NULL, strategy TEXT NOT NULL,
    version TEXT NOT NULL, symbol TEXT NOT NULL, qty REAL NOT NULL, entry_price REAL NOT NULL, entry_fee REAL NOT NULL,
    cost_usd REAL NOT NULL, opened_at REAL NOT NULL, status TEXT NOT NULL, closed_at REAL, exit_price REAL,
    exit_fee REAL, pnl_usd REAL, reason TEXT, label TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS fills (fill_id TEXT PRIMARY KEY, position_id TEXT NOT NULL, book TEXT NOT NULL,
    created_at REAL NOT NULL, data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS events (event_id TEXT PRIMARY KEY, book TEXT NOT NULL, created_at REAL NOT NULL,
    kind TEXT NOT NULL, data TEXT NOT NULL);
CREATE TRIGGER IF NOT EXISTS fills_no_change BEFORE UPDATE ON fills BEGIN SELECT RAISE(ABORT, 'журнал исполнений неизменяем'); END;
CREATE TRIGGER IF NOT EXISTS fills_no_delete BEFORE DELETE ON fills BEGIN SELECT RAISE(ABORT, 'журнал исполнений неизменяем'); END;
CREATE TRIGGER IF NOT EXISTS events_no_change BEFORE UPDATE ON events BEGIN SELECT RAISE(ABORT, 'журнал неизменяем'); END;
CREATE TRIGGER IF NOT EXISTS events_no_delete BEFORE DELETE ON events BEGIN SELECT RAISE(ABORT, 'журнал неизменяем'); END;
CREATE TRIGGER IF NOT EXISTS pos_no_delete BEFORE DELETE ON positions BEGIN SELECT RAISE(ABORT, 'позиции не удаляются'); END;
"""


def default_path() -> Path:
    return Path(os.environ.get("PRIVATE_PAPER_DB_PATH") or (_ROOT / "data" / "private_paper.db"))


def _utc_day_start(ts: float) -> float:
    return ts - ts % 86400


class PrivatePaper:
    """Счета `main` и `experimental`. Все операции — только в личном режиме владельца."""

    def __init__(self, market, *, path: str | Path | None = None, registry=None, limits: Limits | None = None,
                 fees: FeeModel | None = None, ex: ExecModel | None = None, sleep=None, clock=time.time):
        self.market, self.registry = market, registry
        self.limits = limits or Limits.approved()
        self.fees, self.ex = fees or FeeModel(), ex or ExecModel()
        self.path = Path(path) if path else default_path()
        self._lock = threading.Lock()
        self._sleep = sleep
        self._clock = clock
        self._con = None

    # --- хранилище ---
    @contextmanager
    def _db(self):
        with self._lock:
            if self._con is None:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                self._con = sqlite3.connect(self.path, check_same_thread=False)
                self._con.row_factory = sqlite3.Row
                self._con.executescript(SCHEMA)
                cols = {r[1] for r in self._con.execute("PRAGMA table_info(positions)")}
                for c in ("stop_price", "take_price"):          # миграция: защитные уровни позиции
                    if c not in cols:
                        self._con.execute(f"ALTER TABLE positions ADD COLUMN {c} REAL")
                self._con.commit()
            try:
                yield self._con
                self._con.commit()
            except BaseException:
                self._con.rollback()
                raise

    def close(self) -> None:
        with self._lock:
            if self._con is not None:
                self._con.close()
                self._con = None

    def _account(self, con, book: str) -> sqlite3.Row:
        r = con.execute("SELECT * FROM accounts WHERE book=?", (book,)).fetchone()
        if r is None:
            con.execute("INSERT INTO accounts VALUES (?,?,?,?,?,0)", (book, self.limits.capital_usd,
                                                                     self.limits.capital_usd, self._clock(),
                                                                     self.limits.capital_usd))
            r = con.execute("SELECT * FROM accounts WHERE book=?", (book,)).fetchone()
        return r

    def _event(self, con, book, kind, data) -> None:
        con.execute("INSERT INTO events VALUES (?,?,?,?,?)", ("ev_" + uuid.uuid4().hex[:16], book, self._clock(), kind,
                                                               json.dumps(data, ensure_ascii=False, default=str)))

    # --- проверки ---
    def _guard(self, user_id: int, book: str) -> None:
        if book not in BOOKS:
            raise PaperError("BAD_BOOK", f"неизвестный контур {book}")
        if not source_policy.owner_scope_allowed(user_id):
            raise PaperError("NOT_OWNER", "личная виртуальная торговля доступна только владельцу")
        rights.require("private_paper_trading")

    def _admission(self, book: str, strategy: str, version: str) -> None:
        if book != "main":
            return
        if self.registry is None:
            raise PaperError("NO_ADMISSION", "основной контур: реестр стратегий недоступен — допуск не проверить")
        st = self.registry.lifecycle_status(strategy, version)
        perm = self.registry.trading_permission(strategy, version)
        if perm != "paper" or st not in ("paper_trading", "approved"):
            raise PaperError("NO_ADMISSION", f"стратегия {strategy} v{version} не допущена (статус {st}, право {perm})"
                                             " — только экспериментальный симулятор")

    def _daily_realized(self, con, book: str, now: float) -> float:
        r = con.execute("SELECT COALESCE(SUM(pnl_usd), 0) FROM positions WHERE book=? AND status='closed' "
                        "AND closed_at>=?", (book, _utc_day_start(now))).fetchone()
        return float(r[0])

    async def _ref(self, user_id: int, symbol: str) -> dict:
        try:
            return await self.market.reference_quote(user_id, symbol, max_age=self.limits.max_quote_age_sec)
        except Exception as e:  # noqa: BLE001 — любая неуверенность в данных = нет операции
            raise PaperError("DATA_UNAVAILABLE", f"нет проверенной котировки {symbol}: {e}") from None

    async def _book_after_latency(self, user_id: int, symbol: str):
        if self._sleep is not None:
            await self._sleep(self.ex.latency_ms / 1000.0)
        try:
            return await self.market.orderbook(user_id, symbol, self.ex.book_depth)
        except Exception as e:  # noqa: BLE001
            raise PaperError("DATA_UNAVAILABLE", f"стакан {symbol} недоступен: {e}") from None

    # --- операции ---
    async def open(self, user_id: int, *, book: str, strategy: str, version: str, symbol: str, usd: float,
                   reason: str = "", stop_pct: float | None = None, take_pct: float | None = None,
                   stop_price: float | None = None, take_price: float | None = None,
                   position_id: str | None = None, accept=None) -> dict:
        """`stop_pct`/`take_pct` — доля от фактической цены входа (0.05 = 5%) для стоп-лосса и тейк-профита.
        `stop_price`/`take_price` — абсолютные технические уровни (не смещаются за ценой исполнения); после
        исполнения цена должна оказаться между ними. `position_id` — назначенный заранее идентификатор (повтор с тем
        же id отклоняется). `accept(fill)` — проверка вызывающего по фактическому исполнению ДО записи позиции:
        исключение PaperError отменяет открытие без изменений счёта.
        Уровни проверяет `check_exits` по bid (цена, по которой позицию реально можно продать)."""
        self._guard(user_id, book)
        for name, v in (("stop_pct", stop_pct), ("take_pct", take_pct)):
            if v is not None and not (isinstance(v, (int, float)) and math.isfinite(v) and 0 < v < 1):
                raise PaperError("BAD_LEVEL", f"{name} должен быть долей в интервале (0, 1)")
        for name, v in (("stop_price", stop_price), ("take_price", take_price)):
            if v is not None and not (isinstance(v, (int, float)) and math.isfinite(v) and v > 0):
                raise PaperError("BAD_LEVEL", f"{name} должен быть положительной ценой")
        if (stop_pct is not None and stop_price is not None) or (take_pct is not None and take_price is not None):
            raise PaperError("BAD_LEVEL", "уровень задаётся либо долей, либо ценой")
        if position_id is not None:
            if not (isinstance(position_id, str) and position_id.startswith("pp_") and 6 <= len(position_id) <= 48
                    and position_id[3:].replace("_", "").isalnum()):
                raise PaperError("BAD_ID", "position_id: pp_ и латинские буквы/цифры")
            with self._db() as con:
                if con.execute("SELECT 1 FROM positions WHERE position_id=?", (position_id,)).fetchone():
                    raise PaperError("DUPLICATE", f"позиция {position_id} уже существует — повтор не исполняется")
        sym = symbol.upper().replace("/", "")
        if sym not in SYMBOLS:
            raise PaperError("BAD_SYMBOL", f"символ {symbol} не поддерживается ({', '.join(SYMBOLS)})")
        try:
            usd = float(usd)
        except (TypeError, ValueError):
            raise PaperError("BAD_SIZE", "сумма должна быть числом") from None
        if not math.isfinite(usd) or usd <= 0:
            raise PaperError("BAD_SIZE", "сумма должна быть конечной и > 0")
        if usd > self.limits.max_position_usd:
            raise PaperError("LIMIT_POSITION", f"позиция ${usd:.2f} > лимита ${self.limits.max_position_usd:.0f}")
        self._admission(book, strategy, version)
        now = self._clock()
        with self._db() as con:
            acc = self._account(con, book)
            n_open = con.execute("SELECT COUNT(*) FROM positions WHERE book=? AND status='open'", (book,)).fetchone()[0]
            if n_open >= self.limits.max_open:
                raise PaperError("LIMIT_OPEN", f"открыто {n_open} позиций — лимит {self.limits.max_open}")
            day = self._daily_realized(con, book, now)
            if day <= -self.limits.daily_loss_usd:
                raise PaperError("LIMIT_DAILY_LOSS", f"дневной убыток ${-day:.2f} достиг лимита ${self.limits.daily_loss_usd:.0f}")
            cash = float(acc["cash"])
        unreal = await self._unrealized(user_id, book)
        if day + unreal["total"] <= -self.limits.daily_loss_usd:
            raise PaperError("LIMIT_DAILY_LOSS", "дневной убыток с учётом открытых позиций достиг лимита")
        ref = await self._ref(user_id, sym)
        ob = await self._book_after_latency(user_id, sym)
        fill = simulate_market_fill("buy", usd=usd, ref=ref, book=ob, fees=self.fees, ex=self.ex)
        if fill.notional + fill.fee > cash + 1e-9:
            raise PaperError("NO_CASH", f"недостаточно виртуальных средств: нужно ${fill.notional + fill.fee:.2f}")
        pid = position_id or "pp_" + uuid.uuid4().hex[:16]
        stop = stop_price if stop_price is not None else (fill.avg_price * (1 - stop_pct) if stop_pct else None)
        take = take_price if take_price is not None else (fill.avg_price * (1 + take_pct) if take_pct else None)
        if (stop is not None and fill.avg_price <= stop) or (take is not None and fill.avg_price >= take):
            raise PaperError("BAD_LEVEL", f"цена исполнения {fill.avg_price:.6g} вне уровней стоп/цель — не открыто")
        if accept is not None:
            accept(fill.to_dict())
        with self._db() as con:
            con.execute("UPDATE accounts SET cash=cash-? WHERE book=?", (fill.notional + fill.fee, book))
            con.execute("INSERT INTO positions (position_id, book, strategy, version, symbol, qty, entry_price, entry_fee,"
                        " cost_usd, opened_at, status, reason, label, stop_price, take_price) "
                        "VALUES (?,?,?,?,?,?,?,?,?,?, 'open', ?, ?, ?, ?)",
                        (pid, book, strategy, version, sym, fill.qty, fill.avg_price, fill.fee, fill.notional, now,
                         reason, BOOKS[book], stop, take))
            con.execute("INSERT INTO fills VALUES (?,?,?,?,?)", ("f_" + uuid.uuid4().hex[:16], pid, book, now,
                                                                 json.dumps({"open": fill.to_dict(), "ref": ref},
                                                                            ensure_ascii=False, default=str)))
            self._event(con, book, "open", {"position_id": pid, "symbol": sym, "usd": usd, "partial": fill.partial})
        return {"position_id": pid, "book": book, "label": BOOKS[book], "fill": fill.to_dict(),
                "fee_model": self.fees.source, "stop_price": stop, "take_price": take}

    def get_position(self, position_id: str) -> dict | None:
        """Позиция по идентификатору (только чтение): сверка связи решения и позиции после перезапуска."""
        with self._db() as con:
            r = con.execute("SELECT * FROM positions WHERE position_id=?", (position_id,)).fetchone()
        return dict(r) if r else None

    async def check_exits(self, user_id: int, book: str) -> dict:
        """Проверка стоп-лоссов и тейк-профитов открытых позиций по живой котировке (bid). Уровень сработал →
        позиция закрывается рыночной заявкой по стакану (с комиссией и проскальзыванием, возможно частично).
        Нет проверенной котировки → позиция не трогается (пропуск фиксируется)."""
        self._guard(user_id, book)
        with self._db() as con:
            rows = [dict(r) for r in con.execute("SELECT * FROM positions WHERE book=? AND status='open' AND "
                                                 "(stop_price IS NOT NULL OR take_price IS NOT NULL)", (book,))]
        closed, skipped, held = [], [], 0
        for p in rows:
            try:
                ref = await self._ref(user_id, p["symbol"])
            except PaperError as e:
                skipped.append({"position_id": p["position_id"], "reason": str(e)})
                continue
            bid = float(ref["bid"])
            why = None
            if p["stop_price"] is not None and bid <= p["stop_price"]:
                why = "стоп-лосс"
            elif p["take_price"] is not None and bid >= p["take_price"]:
                why = "тейк-профит"
            if why is None:
                held += 1
                continue
            try:
                r = await self.close_position(user_id, p["position_id"], reason=why)
                closed.append({"position_id": p["position_id"], "trigger": why, "pnl_usd": r["pnl_usd"],
                               "partial": r["partial"]})
            except PaperError as e:
                skipped.append({"position_id": p["position_id"], "reason": str(e)})
        return {"book": book, "checked": len(rows), "held": held, "closed": closed, "skipped": skipped}

    async def close_position(self, user_id: int, position_id: str, reason: str = "") -> dict:
        with self._db() as con:
            p = con.execute("SELECT * FROM positions WHERE position_id=?", (position_id,)).fetchone()
        if p is None or p["status"] != "open":
            raise PaperError("NO_POSITION", "открытой позиции с таким id нет")
        self._guard(user_id, p["book"])
        ref = await self._ref(user_id, p["symbol"])
        ob = await self._book_after_latency(user_id, p["symbol"])
        fill = simulate_market_fill("sell", qty=float(p["qty"]), ref=ref, book=ob, fees=self.fees, ex=self.ex)
        now = self._clock()
        sold_frac = fill.qty / float(p["qty"])
        cost_part = float(p["cost_usd"]) * sold_frac
        efee_part = float(p["entry_fee"]) * sold_frac
        pnl = fill.notional - fill.fee - cost_part - efee_part
        with self._db() as con:
            con.execute("UPDATE accounts SET cash=cash+? WHERE book=?", (fill.notional - fill.fee, p["book"]))
            if fill.partial:                       # остаток остаётся открытым: уменьшаем позицию
                con.execute("UPDATE positions SET qty=qty-?, cost_usd=cost_usd-?, entry_fee=entry_fee-? "
                            "WHERE position_id=?", (fill.qty, cost_part, efee_part, position_id))
                pid_closed = "pp_" + uuid.uuid4().hex[:16]
                con.execute("INSERT INTO positions (position_id, book, strategy, version, symbol, qty, entry_price, "
                            "entry_fee, cost_usd, opened_at, status, closed_at, exit_price, exit_fee, pnl_usd, reason,"
                            " label) VALUES (?,?,?,?,?,?,?,?,?,?, 'closed', ?,?,?,?,?,?)",
                            (pid_closed, p["book"], p["strategy"], p["version"], p["symbol"], fill.qty,
                             p["entry_price"], efee_part, cost_part, p["opened_at"], now, fill.avg_price, fill.fee,
                             pnl, f"частичное закрытие {position_id}: {reason}", p["label"]))
            else:
                con.execute("UPDATE positions SET status='closed', closed_at=?, exit_price=?, exit_fee=?, pnl_usd=?, "
                            "reason=COALESCE(reason,'') || ? WHERE position_id=?",
                            (now, fill.avg_price, fill.fee, pnl, f" | выход: {reason}", position_id))
            con.execute("INSERT INTO fills VALUES (?,?,?,?,?)", ("f_" + uuid.uuid4().hex[:16], position_id, p["book"],
                                                                 now, json.dumps({"close": fill.to_dict(), "ref": ref},
                                                                                 ensure_ascii=False, default=str)))
            self._event(con, p["book"], "close", {"position_id": position_id, "pnl_usd": round(pnl, 4),
                                                  "partial": fill.partial})
        await self.mark(user_id, p["book"])
        return {"position_id": position_id, "pnl_usd": pnl, "fill": fill.to_dict(), "partial": fill.partial}

    async def _unrealized(self, user_id: int, book: str) -> dict:
        """Оценка открытых позиций по BID (цена, по которой их можно продать), не по последней сделке."""
        with self._db() as con:
            rows = [dict(r) for r in con.execute("SELECT * FROM positions WHERE book=? AND status='open'", (book,))]
        out, total, missing = [], 0.0, []
        for r in rows:
            try:
                ref = await self._ref(user_id, r["symbol"])
            except PaperError:
                missing.append(r["symbol"])
                continue
            value = r["qty"] * float(ref["bid"])
            exit_fee = value * self.fees.taker
            u = value - exit_fee - r["cost_usd"] - r["entry_fee"]
            total += u
            out.append({**r, "mark_bid": ref["bid"], "value_usd": value, "unrealized_usd": u,
                        "est_exit_fee": exit_fee})
        return {"positions": out, "total": total, "missing": missing}

    def ledger(self, user_id: int, book: str) -> dict:
        """Учёт без рыночных данных (для панели владельца): деньги, позиции по цене входа, комиссии, просадка
        по последней оценке. Нереализованный результат здесь не считается — для него нужна живая котировка."""
        self._guard(user_id, book)
        with self._db() as con:
            acc = self._account(con, book)
            open_ = [dict(r) for r in con.execute("SELECT * FROM positions WHERE book=? AND status='open' "
                                                  "ORDER BY opened_at", (book,))]
            closed = [dict(r) for r in con.execute("SELECT * FROM positions WHERE book=? AND status='closed' "
                                                   "ORDER BY closed_at DESC LIMIT 50", (book,))]
            fees = con.execute("SELECT COALESCE(SUM(entry_fee),0)+COALESCE(SUM(exit_fee),0) FROM positions "
                               "WHERE book=?", (book,)).fetchone()[0]
            realized = con.execute("SELECT COALESCE(SUM(pnl_usd),0) FROM positions WHERE book=? AND status='closed'",
                                   (book,)).fetchone()[0]
            day = self._daily_realized(con, book, self._clock())
        return {"book": book, "label": BOOKS[book], "capital_usd": float(acc["capital"]),
                "cash_usd": round(float(acc["cash"]), 2), "realized_pnl_usd": round(float(realized), 2),
                "today_realized_usd": round(day, 2), "fees_paid_usd": round(float(fees), 2),
                "max_drawdown_pct": round(float(acc["max_drawdown"]) * 100, 3),
                "open_positions": open_, "closed_recent": closed, "limits": asdict(self.limits),
                "fee_model": asdict(self.fees),
                "note": "Виртуальный счёт, реальных сделок нет. Открытые позиции — по цене входа; оценка по рынку "
                        "требует живой котировки Gemini."}

    def equity_history(self, user_id: int, book: str, limit: int = 500) -> list[dict]:
        """История баланса по закрытым сделкам: капитал + накопленный реализованный результат (после комиссий)."""
        self._guard(user_id, book)
        with self._db() as con:
            cap = float(self._account(con, book)["capital"])
            rows = con.execute("SELECT closed_at, pnl_usd, symbol FROM positions WHERE book=? AND status='closed' "
                               "ORDER BY closed_at LIMIT ?", (book, int(limit))).fetchall()
        out, eq = [], cap
        for r in rows:
            eq += float(r["pnl_usd"] or 0)
            out.append({"t": float(r["closed_at"]), "equity_usd": round(eq, 2), "pnl_usd": round(float(r["pnl_usd"] or 0), 2),
                        "symbol": r["symbol"]})
        return out

    def reconcile(self, user_id: int, book: str) -> dict:
        """Сверка учёта: деньги = капитал + реализованный результат − стоимость открытых позиций с комиссиями;
        и лимиты по открытым позициям. Только чтение."""
        self._guard(user_id, book)
        with self._db() as con:
            acc = self._account(con, book)
            realized = con.execute("SELECT COALESCE(SUM(pnl_usd),0) FROM positions WHERE book=? AND status='closed'",
                                   (book,)).fetchone()[0]
            tied = con.execute("SELECT COALESCE(SUM(cost_usd + entry_fee),0) FROM positions WHERE book=? AND "
                               "status='open'", (book,)).fetchone()[0]
            n_open = con.execute("SELECT COUNT(*) FROM positions WHERE book=? AND status='open'", (book,)).fetchone()[0]
            big = con.execute("SELECT COUNT(*) FROM positions WHERE book=? AND status='open' AND cost_usd>?",
                              (book, self.limits.max_position_usd + 1e-6)).fetchone()[0]
            day = self._daily_realized(con, book, self._clock())
        expect = float(acc["capital"]) + float(realized) - float(tied)
        return {"book": book, "cash_usd": float(acc["cash"]), "expected_cash_usd": expect,
                "diff_usd": round(float(acc["cash"]) - expect, 6), "open_positions": int(n_open),
                "oversized_positions": int(big), "today_realized_usd": round(day, 2)}

    async def mark(self, user_id: int, book: str) -> dict:
        self._guard(user_id, book)
        un = await self._unrealized(user_id, book)
        now = self._clock()
        with self._db() as con:
            acc = self._account(con, book)
            invested = sum(p["cost_usd"] + p["entry_fee"] for p in un["positions"])
            equity = float(acc["cash"]) + invested + un["total"]
            peak = max(float(acc["peak_equity"]), equity)
            dd = (peak - equity) / peak if peak > 0 else 0.0
            mdd = max(float(acc["max_drawdown"]), dd)
            if not un["missing"]:
                con.execute("UPDATE accounts SET peak_equity=?, max_drawdown=? WHERE book=?", (peak, mdd, book))
            closed = [dict(r) for r in con.execute(
                "SELECT * FROM positions WHERE book=? AND status='closed' ORDER BY closed_at DESC LIMIT 50", (book,))]
            fees = con.execute("SELECT COALESCE(SUM(entry_fee),0)+COALESCE(SUM(exit_fee),0) FROM positions "
                               "WHERE book=?", (book,)).fetchone()[0]
            realized = con.execute("SELECT COALESCE(SUM(pnl_usd),0) FROM positions WHERE book=? AND status='closed'",
                                   (book,)).fetchone()[0]
            day = self._daily_realized(con, book, now)
        return {"book": book, "label": BOOKS[book], "capital_usd": self.limits.capital_usd,
                "cash_usd": round(float(acc["cash"]), 2),
                "equity_usd": None if un["missing"] else round(equity, 2),
                "realized_pnl_usd": round(float(realized), 2), "unrealized_pnl_usd": round(un["total"], 2),
                "today_realized_usd": round(day, 2), "fees_paid_usd": round(float(fees), 2),
                "drawdown_pct": round(dd * 100, 3), "max_drawdown_pct": round(mdd * 100, 3),
                "open_positions": un["positions"], "closed_recent": closed, "missing_quotes": un["missing"],
                "limits": asdict(self.limits), "fee_model": asdict(self.fees), "exec_model": asdict(self.ex),
                "note": "Виртуальный счёт. Реальных сделок нет. Оценка — по bid с учётом комиссии выхода."}
