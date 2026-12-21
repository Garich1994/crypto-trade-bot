"""Единый Risk Manager криптодемо: Signal Desk, терминал, Gemini (виртуальный счёт), Alpaca Paper и R4.

Открытие позиции проходит reserve(): под общей блокировкой проверяются ограничения владельца по ВСЕМ контурам —
открытые позиции, ожидающие заявки, неизвестные исходы, реализованные и нереализованные результаты (с комиссиями)
— и только потом под место занимается резерв. Закрытия не проверяются никогда.

Ограничения (решение владельца, 12.12.2026):
  • не больше MAX_POSITION_USD на одну позицию;
  • не больше MAX_OPEN одновременно открытых позиций;
  • общая экспозиция не больше MAX_EXPOSURE_USD;
  • при совокупном дневном результате (реализованном + нереализованном) не больше −DAILY_LOSS_USD новые позиции запрещены;
  • не больше одной активной позиции по одной монете на одном брокерском счёте (Gemini и Alpaca раздельно).

Виртуальные фьючерсы (решение владельца, 21.12.2026): число позиций — настройка агентов (1–15, по умолчанию 10), общая
экспозиция — это число × MAX_POSITION_USD. Места у них свои: они не занимают места Gemini, Alpaca Paper и R4, у которых
остаются MAX_OPEN и MAX_EXPOSURE_USD на всех. Лимит позиции и дневной лимит убытка — общие, по всем счетам вместе.
"""
from __future__ import annotations

import logging
import sqlite3
import threading
import time
import uuid
from dataclasses import dataclass, replace
from pathlib import Path

log = logging.getLogger(__name__)
MAX_POSITION_USD = 1000.0
MAX_OPEN = 3
MAX_EXPOSURE_USD = 3000.0
DAILY_LOSS_USD = 100.0
FUTURES_MAX_OPEN_KEY = "futures_auto_max_open"
FUTURES_MAX_OPEN_DEFAULT = 10
FUTURES_MAX_OPEN_CEIL = 15
RESERVE_TTL_MS = 10 * 60_000          # резерв без позиции старше этого срока считается брошенным и снимается
MARK_TTL_S = 180                      # оценка нереализованного результата чужого счёта должна быть не старше
GEMINI_BOOKS = ("signals", "trend", "main", "experimental")
ACTIVE_ALPACA = ("pending", "unknown", "open", "closing", "closing_unknown")
ACCOUNTS = ("gemini", "alpaca", "futures")
ACTIVE_FUTURES = ("pending_limit", "open")     # виртуальные фьючерсы: лимитная заявка тоже занимает место

SCHEMA = """
CREATE TABLE IF NOT EXISTS risk_reservations (
    res_id TEXT PRIMARY KEY, contour TEXT NOT NULL, account TEXT NOT NULL, symbol TEXT NOT NULL,
    usd REAL NOT NULL, position_id TEXT, status TEXT NOT NULL, created_at_ms INTEGER NOT NULL,
    closed_at_ms INTEGER, detail TEXT);
CREATE INDEX IF NOT EXISTS risk_reservations_status ON risk_reservations(status);
CREATE TABLE IF NOT EXISTS risk_marks (account TEXT PRIMARY KEY, unrealized_usd REAL NOT NULL, at_ms INTEGER NOT NULL);
"""

_LOCK = threading.RLock()             # один процесс бота: все контуры проверяют и резервируют по очереди
LOCK = _LOCK                          # публичное имя: симулятор фьючерсов держит её от проверки маржи до записи


class RiskBlocked(Exception):
    code = "RISK_BLOCKED"


def _private_path():
    from private_paper.simulator import default_path
    return default_path()


def _ro(path):
    return sqlite3.connect(f"file:{Path(path).resolve().as_posix()}?mode=ro", uri=True, check_same_thread=False)


@dataclass(frozen=True)
class Limits:
    max_position_usd: float = MAX_POSITION_USD
    max_open: int = MAX_OPEN
    max_exposure_usd: float = MAX_EXPOSURE_USD
    daily_loss_usd: float = DAILY_LOSS_USD


def futures_max_open(journal) -> int:
    """Сколько позиций и заявок одновременно держат виртуальные фьючерсы (настройка агентов)."""
    s = journal.get_setting(FUTURES_MAX_OPEN_KEY)
    if s is None:
        return FUTURES_MAX_OPEN_DEFAULT
    v = str(s["value"])
    if v.isdigit() and 1 <= int(v) <= FUTURES_MAX_OPEN_CEIL:
        return int(v)
    log.warning("настройка числа позиций фьючерсов повреждена — действует прежний лимит %d", MAX_OPEN)
    return MAX_OPEN


class RiskManager:
    def __init__(self, journal, *, gemini_path=None, clock=time.time, limits: Limits | None = None):
        self.journal = journal
        self.gemini_path = gemini_path or _private_path()
        self.clock = clock
        self.lim = limits or Limits()
        self.journal._db().executescript(SCHEMA)  # noqa: SLF001 — таблицы резерва живут в журнале

    def limits(self, account: str) -> Limits:
        """Лимиты счёта: у фьючерсов число позиций и экспозиция — по настройке агентов, остальное общее."""
        if account != "futures":
            return self.lim
        n = futures_max_open(self.journal)
        return replace(self.lim, max_open=n, max_exposure_usd=n * self.lim.max_position_usd)

    @staticmethod
    def _pool(snap: dict, account: str) -> tuple[int, float]:
        """(занято мест, экспозиция) там, где считается лимит счёта: фьючерсы отдельно, остальные счета вместе."""
        own = [i["usd"] for i in snap["items"] if (i["account"] == "futures") == (account == "futures")]
        return len(own), round(sum(own), 2)

    # ------------------------------------------------------------------ чтение состояния
    def _now_ms(self) -> int:
        return int(self.clock() * 1000)

    def _alpaca_rows(self) -> list[dict]:
        cur = self.journal._db().execute("SELECT * FROM alpaca_positions")  # noqa: SLF001
        return [dict(r) for r in cur.fetchall()]

    def _gemini_rows(self) -> list[dict]:
        try:
            con = _ro(self.gemini_path)
        except sqlite3.OperationalError:
            return []
        try:
            con.row_factory = sqlite3.Row
            return [dict(r) for r in con.execute("SELECT * FROM positions")]
        finally:
            con.close()

    def _gemini_exists(self, position_id: str) -> bool:
        try:
            con = _ro(self.gemini_path)
        except sqlite3.OperationalError:
            return False
        try:
            return con.execute("SELECT 1 FROM positions WHERE position_id=?", (position_id,)).fetchone() is not None
        finally:
            con.close()

    def _alpaca_exists(self, position_id: str) -> bool:
        return self.journal._db().execute(  # noqa: SLF001
            "SELECT 1 FROM alpaca_positions WHERE position_id=?", (position_id,)).fetchone() is not None

    def _futures_rows(self) -> list[dict]:
        try:
            cur = self.journal._db().execute("SELECT * FROM futures_positions")  # noqa: SLF001
        except sqlite3.OperationalError:          # таблица создаётся симулятором; до его запуска позиций нет
            return []
        return [dict(r) for r in cur.fetchall()]

    def _futures_exists(self, position_id: str) -> bool:
        try:
            return self.journal._db().execute(  # noqa: SLF001
                "SELECT 1 FROM futures_positions WHERE position_id=?", (position_id,)).fetchone() is not None
        except sqlite3.OperationalError:
            return False

    def _position_exists(self, position_id: str) -> bool:
        return self._alpaca_exists(position_id) or self._gemini_exists(position_id) or self._futures_exists(position_id)

    def _expire_stale(self, now_ms: int) -> None:
        db = self.journal._db()  # noqa: SLF001
        for r in db.execute("SELECT res_id, position_id, created_at_ms FROM risk_reservations WHERE status='reserved'").fetchall():
            if r["position_id"] and self._position_exists(r["position_id"]):
                db.execute("UPDATE risk_reservations SET status='committed', closed_at_ms=? WHERE res_id=?",
                           (now_ms, r["res_id"]))
            elif now_ms - int(r["created_at_ms"]) > RESERVE_TTL_MS:
                db.execute("UPDATE risk_reservations SET status='expired', closed_at_ms=?, detail=? WHERE res_id=?",
                           (now_ms, "резерв снят: позиция не создана за 10 минут", r["res_id"]))
        db.commit()

    def snapshot(self, now_ms: int | None = None) -> dict:
        """Все открытые обязательства по ВСЕМ криптодемо-контурам: позиции, ожидающие заявки, неизвестные исходы."""
        now_ms = self._now_ms() if now_ms is None else now_ms
        self._expire_stale(now_ms)
        items: list[dict] = []
        realized = 0.0
        day = now_ms // 86_400_000 * 86_400_000
        for p in self._alpaca_rows():
            if p["status"] in ACTIVE_ALPACA:
                items.append({"account": "alpaca", "symbol": p["symbol"], "usd": float(p["usd"] or 0),
                              "source": f"alpaca:{p['status']}", "position_id": p["position_id"]})
            elif p["status"] == "closed" and p["net_usd"] is not None and (p["closed_at_ms"] or 0) >= day:
                realized += float(p["net_usd"])
        for g in self._gemini_rows():
            if g["status"] == "open":
                items.append({"account": "gemini", "symbol": g["symbol"], "usd": float(g["cost_usd"] or 0),
                              "source": f"gemini:{g['book']}", "position_id": g["position_id"]})
            elif g["status"] == "closed" and g["pnl_usd"] is not None and (g["closed_at"] or 0) * 1000 >= day:
                realized += float(g["pnl_usd"])
        for f in self._futures_rows():
            # экспозиция фьючерсов — номинал позиции с плечом (лимиты владельца в $ считаются по номиналу)
            if f["status"] in ACTIVE_FUTURES:
                items.append({"account": "futures", "symbol": f["symbol"], "usd": float(f["notional_usd"] or 0),
                              "source": f"futures:{f['status']}", "position_id": f["position_id"]})
            elif f["status"] == "closed" and f["net_pnl_usd"] is not None and (f["closed_at_ms"] or 0) >= day:
                realized += float(f["net_pnl_usd"])
        db = self.journal._db()  # noqa: SLF001
        for r in db.execute("SELECT * FROM risk_reservations WHERE status='reserved'").fetchall():
            items.append({"account": r["account"], "symbol": r["symbol"], "usd": float(r["usd"]),
                          "source": f"резерв:{r['contour']}", "position_id": r["position_id"], "res_id": r["res_id"]})
        return {"items": items, "count": len(items), "exposure": round(sum(i["usd"] for i in items), 2),
                "realized_today": round(realized, 2)}

    # ------------------------------------------------------------------ оценка чужого счёта
    def _other_unrealized(self, account: str, snap: dict, now_ms: int) -> float:
        """Сумма оценок всех ДРУГИХ счетов, у которых есть открытые обязательства. Нет свежей оценки — отказ."""
        total = 0.0
        for other in sorted({i["account"] for i in snap["items"] if i["account"] != account}):
            row = self.journal._db().execute(  # noqa: SLF001
                "SELECT unrealized_usd, at_ms FROM risk_marks WHERE account=?", (other,)).fetchone()
            if row is None or now_ms - int(row["at_ms"]) > MARK_TTL_S * 1000:
                raise RiskBlocked(f"нет свежей оценки открытых демопозиций {other} — новые позиции не открываются")
            total += float(row["unrealized_usd"])
        return total

    def _write_mark(self, account: str, unrealized: float, now_ms: int) -> None:
        db = self.journal._db()  # noqa: SLF001
        db.execute("INSERT INTO risk_marks(account, unrealized_usd, at_ms) VALUES(?,?,?) "
                   "ON CONFLICT(account) DO UPDATE SET unrealized_usd=excluded.unrealized_usd, at_ms=excluded.at_ms",
                   (account, round(unrealized, 6), now_ms))
        db.commit()

    # ------------------------------------------------------------------ резерв
    def reserve(self, *, contour: str, account: str, symbol: str, usd: float, own_unrealized: float,
                position_id: str | None = None, now_ms: int | None = None) -> str:
        """Проверка и резервирование места. Raises RiskBlocked с причиной на русском языке."""
        if account not in ACCOUNTS:
            raise ValueError(f"неизвестный счёт {account}")
        now_ms = self._now_ms() if now_ms is None else now_ms
        usd, lim = float(usd), self.limits(account)       # до блокировки: настройка читается под той же блокировкой журнала
        with _LOCK, self.journal._lock:  # noqa: SLF001
            snap = self.snapshot(now_ms)
            self._write_mark(account, own_unrealized, now_ms)
            unreal = own_unrealized + self._other_unrealized(account, snap, now_ms)
            daily = snap["realized_today"] + unreal
            count, exposure = self._pool(snap, account)
            if usd > lim.max_position_usd:
                raise RiskBlocked(f"сумма ${usd:,.0f} больше лимита позиции ${lim.max_position_usd:,.0f}")
            if daily <= -lim.daily_loss_usd:
                raise RiskBlocked(f"дневной результат ${daily:,.2f} при лимите −${lim.daily_loss_usd:,.0f}: "
                                  "новые позиции запрещены")
            if count + 1 > lim.max_open:
                raise RiskBlocked(f"открыто {count} из {lim.max_open} позиций (с учётом ожидающих заявок)")
            if exposure + usd > lim.max_exposure_usd:
                raise RiskBlocked(f"экспозиция ${exposure + usd:,.0f} превысила бы лимит ${lim.max_exposure_usd:,.0f}")
            if any(i["account"] == account and i["symbol"] == symbol for i in snap["items"]):
                raise RiskBlocked(f"по {symbol} уже есть активная позиция на счёте {account}")
            res_id = "rr_" + uuid.uuid4().hex[:16]
            db = self.journal._db()  # noqa: SLF001
            db.execute("INSERT INTO risk_reservations(res_id, contour, account, symbol, usd, position_id, status, "
                       "created_at_ms) VALUES(?,?,?,?,?,?,'reserved',?)",
                       (res_id, contour, account, symbol, usd, position_id, now_ms))
            db.commit()
            return res_id

    def settle(self, res_id: str | None, position_id: str | None = None, detail: str = "") -> None:
        """Итог резерва после любой попытки открытия: позиция создана — резерв закрыт (её учитывают таблицы позиций),
        позиции нет (отказ, ошибка до заявки) — место освобождается сразу. Вызывать в finally. None — ничего не делать."""
        if not res_id:
            return
        db = self.journal._db()  # noqa: SLF001
        with _LOCK, self.journal._lock:  # noqa: SLF001
            exists = bool(position_id) and self._position_exists(position_id)
            db.execute("UPDATE risk_reservations SET status=?, position_id=COALESCE(?, position_id), closed_at_ms=?, "
                       "detail=? WHERE res_id=? AND status='reserved'",
                       ("committed" if exists else "released", position_id, self._now_ms(), (detail or "")[:300], res_id))
            db.commit()

    def refresh_mark(self, account: str, unrealized_usd: float) -> None:
        """Свежая оценка нереализованного результата счёта. Нужна второму счёту, пока у первого есть позиции."""
        with _LOCK, self.journal._lock:  # noqa: SLF001
            self._write_mark(account, unrealized_usd, self._now_ms())

    def status(self, account: str) -> dict:
        """Лимиты счёта и занятые места его пула; дневной результат и список позиций — по всем счетам."""
        snap, lim = self.snapshot(), self.limits(account)
        count, exposure = self._pool(snap, account)
        return {"limits": {"max_position_usd": lim.max_position_usd, "max_open": lim.max_open,
                           "max_exposure_usd": lim.max_exposure_usd, "daily_loss_usd": lim.daily_loss_usd},
                "open": count, "exposure_usd": exposure, "realized_today_usd": snap["realized_today"],
                "items": [{k: v for k, v in i.items() if k != "res_id"} for i in snap["items"]]}


async def gemini_unrealized(pp, owner: int) -> float:
    """Нереализованный результат всех открытых позиций Gemini (по BID, с комиссиями). Нет котировки — не открываем."""
    total = 0.0
    for book in GEMINI_BOOKS:
        r = await pp._unrealized(owner, book)  # noqa: SLF001
        if r["missing"]:
            raise RiskBlocked(f"нет котировки для оценки позиций Gemini: {', '.join(r['missing'])}")
        total += float(r["total"])
    return total


#: демоисполнение на Gemini и Alpaca — только 4H/1D и ликвидные монеты (решение владельца, 12.12.2026)
EXEC_TFS = ("4h", "1d")
EXEC_COINS = ("BTC", "ETH", "SOL", "XRP")


def base_coin(symbol: str) -> str:
    s = symbol.upper().replace("/", "")
    return s[:-3] if s.endswith("USD") else s


def exec_block_reason(tf: str, symbol: str) -> str | None:
    """Почему сценарий не исполняется на демосчетах (None — можно). Аналитика сохраняется в любом случае."""
    if tf not in EXEC_TFS or base_coin(symbol) not in EXEC_COINS:
        return "только анализ: демоисполнение — 4H/1D и BTC, ETH, SOL, XRP; сценарий остаётся в аналитике"
    return None


def alpaca_unrealized(journal, bids: dict, fee: float) -> float:
    """Нереализованный результат открытых позиций Alpaca по BID с комиссиями. Нет котировки — ошибка (не открываем)."""
    total = 0.0
    rows = journal._db().execute(  # noqa: SLF001
        "SELECT symbol, qty, entry_price, entry_fee FROM alpaca_positions "
        "WHERE status IN ('open','closing','closing_unknown')").fetchall()
    for p in rows:
        bid = bids.get(p["symbol"])
        if bid is None:
            raise RiskBlocked(f"нет котировки для оценки позиции Alpaca {p['symbol']}")
        qty, entry = float(p["qty"] or 0), float(p["entry_price"] or 0)
        if qty <= 0 or entry <= 0:
            continue
        value = qty * float(bid)
        total += value - value * fee - qty * entry - float(p["entry_fee"] or 0)
    return total


def manager(journal) -> RiskManager:
    """Один Risk Manager на журнал (все контуры процесса проверяют лимиты через него)."""
    rm = getattr(journal, "_risk_manager", None)
    if rm is None:
        rm = RiskManager(journal)
        journal._risk_manager = rm  # noqa: SLF001
    return rm


def alpaca_open_bids(journal, data) -> dict:
    """Свежие BID по всем открытым позициям Alpaca (не только по монетам текущего обхода). Нет данных — ошибка."""
    syms = sorted({r["symbol"] for r in journal._db().execute(  # noqa: SLF001
        "SELECT symbol FROM alpaca_positions WHERE status IN ('open','closing','closing_unknown')").fetchall()})
    if not syms:
        return {}
    books = data.orderbooks(syms)
    return {s: float(books[s]["bid"]) for s in syms if s in books and books[s].get("bid") is not None}


def refresh_alpaca_mark(journal, data) -> None:
    """Оценка Alpaca для второго счёта (вызывается в цикле Alpaca). Ошибка котировок — оценку не обновляем (fail-closed)."""
    try:
        manager(journal).refresh_mark("alpaca", alpaca_unrealized(journal, alpaca_open_bids(journal, data), _fee()))
    except Exception:                                   # noqa: BLE001 — устаревшая оценка сама закроет новые открытия
        return


async def refresh_gemini_mark(journal, pp, owner: int) -> None:
    """Оценка Gemini для второго счёта (вызывается в цикле Gemini и R4). Ошибка котировок — оценку не обновляем."""
    try:
        manager(journal).refresh_mark("gemini", await gemini_unrealized(pp, owner))
    except Exception:                                   # noqa: BLE001
        return


def _fee() -> float:
    from signal_desk.alpaca_venue import fee_taker
    return fee_taker()
