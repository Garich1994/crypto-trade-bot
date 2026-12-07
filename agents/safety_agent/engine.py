"""Financial Safety Engine — единая точка допуска любой торговой операции.

Через него проходят: билет на сайте, /paperbuy|/papersell, /buy|/sell (paper),
лимитные paper-ордера, а для testnet/live — дополнительная проверка перед
существующим гейтом брокера. Реальные сделки по-прежнему запрещены режимом.

Принципы:
- Fail-closed: лимит не задан → операция блокируется до настройки владельцем.
  Разрешающих значений «по умолчанию» нет. Значения по умолчанию есть только у
  уже утверждённых в проекте лимитов: риск/сделку 2% и суммарный риск 6%
  (agents/risk_agent), R:R ≥ 1.5 (broker). Комиссия 0.1%/сторона — это не лимит,
  а консервативная оценка затрат (базовая спот-комиссия Binance).
- Цена исполнения — только серверная (свежий тикер), не цена с фронта.
- Устаревшие/недоступные котировки → отказ.
- Каждый отказ пишется в safety_rejections + audit_log с кодом и причиной.
- Любая ошибка расчёта → отказ (CALC_ERROR), а не «пропустить».
- Дневной убыток считается по UTC-суткам из базы (переживает рестарт).
- Повтор одной операции (тот же idempotency_key или тот же билет в окне
  SAFETY_DEDUP_WINDOW_SEC) не создаёт вторую позицию.

Переменные окружения (задаёт владелец в .env):
  SAFETY_MAX_DAILY_LOSS_USDT     обязателен (или существующий BROKER_MAX_DAILY_LOSS_USDT > 0)
  SAFETY_MAX_POSITION_USDT       обязателен — максимум номинала одной позиции
  SAFETY_MAX_OPEN_POSITIONS      обязателен — максимум одновременно открытых
  SAFETY_MAX_DATA_AGE_SEC        обязателен — максимальный возраст котировки
  SAFETY_MAX_RISK_PER_TRADE_PCT  по умолчанию 2   (утверждённый лимит risk_agent)
  SAFETY_MAX_TOTAL_RISK_PCT      по умолчанию 6   (утверждённый лимит risk_agent)
  SAFETY_MIN_RR                  по умолчанию 1.5 (утверждённый лимит broker)
  SAFETY_FEE_RATE                по умолчанию 0.001 (оценка затрат, не лимит)
  SAFETY_MAX_PRICE_DEVIATION_PCT необязателен — расхождение цены билета и рынка
  SAFETY_DEDUP_WINDOW_SEC        по умолчанию 10 (ограничение, не разрешение)
  SAFETY_EXCHANGE_EQUITY_USDT    для testnet/live; не задан → биржевые ордера блокируются
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import sqlite3
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone

from core.audit import audit
from core.db import CORE_DB

logger = logging.getLogger(__name__)

# Коды отказов (стабильные — на них опираются тесты и аудит).
KILLSWITCH = "KILLSWITCH"
LIMITS_NOT_CONFIGURED = "LIMITS_NOT_CONFIGURED"
INVALID_INPUT = "INVALID_INPUT"
STOP_REQUIRED = "STOP_REQUIRED"
DATA_UNAVAILABLE = "DATA_UNAVAILABLE"
DATA_STALE = "DATA_STALE"
PRICE_DEVIATION = "PRICE_DEVIATION"
LEVELS_INVALID = "LEVELS_INVALID"
RR_TOO_LOW = "RR_TOO_LOW"
RISK_PER_TRADE = "RISK_PER_TRADE"
POSITION_SIZE = "POSITION_SIZE"
MAX_OPEN_POSITIONS = "MAX_OPEN_POSITIONS"
PORTFOLIO_RISK = "PORTFOLIO_RISK"
DAILY_LOSS = "DAILY_LOSS"
DUPLICATE = "DUPLICATE"
INSUFFICIENT_BALANCE = "INSUFFICIENT_BALANCE"
CALC_ERROR = "CALC_ERROR"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS safety_rejections (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    ts       TEXT NOT NULL,
    user_id  INTEGER,
    channel  TEXT NOT NULL,
    action   TEXT NOT NULL,
    symbol   TEXT,
    side     TEXT,
    qty      REAL,
    code     TEXT NOT NULL,
    reason   TEXT NOT NULL,
    details  TEXT
);
CREATE INDEX IF NOT EXISTS idx_safety_rej_user ON safety_rejections(user_id, ts);
CREATE TABLE IF NOT EXISTS safety_ops (
    user_id    INTEGER NOT NULL,
    op_key     TEXT NOT NULL,
    created_at REAL NOT NULL,
    status     TEXT NOT NULL,
    result     TEXT,
    PRIMARY KEY (user_id, op_key)
);
"""

#: Утверждённые в проекте значения (не выдуманы — см. docstring).
_APPROVED_DEFAULTS = {
    "max_risk_per_trade_pct": 2.0,   # agents/risk_agent/risk.py _PER_TRADE_LIMIT
    "max_total_risk_pct": 6.0,       # agents/risk_agent/risk.py max_total_risk_pct
    "min_rr": 1.5,                   # agents/broker_agent/broker.py _PER_TRADE_RR_MIN
}


@dataclass
class Limits:
    max_daily_loss_usdt: float | None
    max_position_usdt: float | None
    max_open_positions: int | None
    max_data_age_sec: float | None
    max_risk_per_trade_pct: float
    max_total_risk_pct: float
    min_rr: float
    fee_rate: float
    max_price_deviation_pct: float | None
    dedup_window_sec: float
    exchange_equity_usdt: float | None
    missing: list[str] = field(default_factory=list)


def _env_float(name: str) -> float | None:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return None
    try:
        v = float(raw)
    except ValueError:
        return None
    return v if math.isfinite(v) else None


def load_limits() -> Limits:
    """Прочитать лимиты из окружения. Отсутствующие обязательные — в .missing."""
    missing: list[str] = []

    daily = _env_float("SAFETY_MAX_DAILY_LOSS_USDT")
    if daily is None or daily <= 0:
        legacy = _env_float("BROKER_MAX_DAILY_LOSS_USDT")  # существующий лимит владельца
        daily = legacy if legacy and legacy > 0 else None
    if daily is None:
        missing.append("SAFETY_MAX_DAILY_LOSS_USDT")

    pos = _env_float("SAFETY_MAX_POSITION_USDT")
    if pos is None or pos <= 0:
        pos = None
        missing.append("SAFETY_MAX_POSITION_USDT")

    mop = _env_float("SAFETY_MAX_OPEN_POSITIONS")
    mop_i = int(mop) if mop is not None and mop >= 1 else None
    if mop_i is None:
        missing.append("SAFETY_MAX_OPEN_POSITIONS")

    age = _env_float("SAFETY_MAX_DATA_AGE_SEC")
    if age is None or age <= 0:
        age = None
        missing.append("SAFETY_MAX_DATA_AGE_SEC")

    def _pos_or_default(name: str, key: str) -> float:
        v = _env_float(name)
        return v if v is not None and v > 0 else _APPROVED_DEFAULTS[key]

    fee = _env_float("SAFETY_FEE_RATE")
    fee = fee if fee is not None and 0 <= fee < 0.05 else 0.001
    dev = _env_float("SAFETY_MAX_PRICE_DEVIATION_PCT")
    dedup = _env_float("SAFETY_DEDUP_WINDOW_SEC")
    eq = _env_float("SAFETY_EXCHANGE_EQUITY_USDT")

    return Limits(
        max_daily_loss_usdt=daily,
        max_position_usdt=pos,
        max_open_positions=mop_i,
        max_data_age_sec=age,
        max_risk_per_trade_pct=_pos_or_default("SAFETY_MAX_RISK_PER_TRADE_PCT",
                                               "max_risk_per_trade_pct"),
        max_total_risk_pct=_pos_or_default("SAFETY_MAX_TOTAL_RISK_PCT", "max_total_risk_pct"),
        min_rr=_pos_or_default("SAFETY_MIN_RR", "min_rr"),
        fee_rate=fee,
        max_price_deviation_pct=dev if dev is not None and dev > 0 else None,
        dedup_window_sec=dedup if dedup is not None and dedup >= 0 else 10.0,
        exchange_equity_usdt=eq if eq is not None and eq > 0 else None,
        missing=missing,
    )


def limits_status() -> dict:
    lim = load_limits()
    d = asdict(lim)
    d["configured"] = not lim.missing
    return d


class Rejected(Exception):
    def __init__(self, code: str, reason: str, details: dict | None = None):
        self.code = code
        self.reason = reason
        self.details = details or {}
        super().__init__(f"{code}: {reason}")


# ------------------------------------------------------------------ хранилище

def _con():
    con = CORE_DB.connect()
    con.executescript(_SCHEMA)
    return con


def _log_rejection(user_id, channel, action, symbol, side, qty, code, reason, details,
                   ip=None) -> None:
    try:
        with _con() as con:
            con.execute(
                "INSERT INTO safety_rejections (ts, user_id, channel, action, symbol, side, "
                "qty, code, reason, details) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (datetime.now(timezone.utc).isoformat(), user_id, channel, action, symbol,
                 side, qty, code, reason,
                 json.dumps(details or {}, ensure_ascii=False, default=str)))
    except Exception:  # noqa: BLE001
        logger.exception("safety: не удалось записать отказ")
    audit("safety.reject", actor_id=user_id, channel=channel, target=symbol,
          result=code, ip=ip, details={"action": action, "reason": reason, "side": side,
                                       "qty": qty})


def rejections(user_id: int | None = None, limit: int = 50) -> list[dict]:
    with _con() as con:
        if user_id is None:
            rows = con.execute("SELECT * FROM safety_rejections ORDER BY id DESC LIMIT ?",
                               (int(limit),)).fetchall()
        else:
            rows = con.execute(
                "SELECT * FROM safety_rejections WHERE user_id=? ORDER BY id DESC LIMIT ?",
                (int(user_id), int(limit))).fetchall()
    return [dict(r) for r in rows]


def recover_on_startup() -> dict:
    """После рестарта: незавершённые операции → failed (повтор безопасен), сводка состояния."""
    from agents.paper_agent import paper as _paper

    cutoff = time.time() - 300
    with _con() as con:
        cur = con.execute(
            "UPDATE safety_ops SET status='failed', result=? WHERE status='pending' "
            "AND created_at < ?",
            (json.dumps({"ok": False, "code": CALC_ERROR,
                         "reason": "операция прервана перезапуском"}), cutoff))
        stale = cur.rowcount
    with _paper._connect() as con:
        open_n = con.execute(
            "SELECT COUNT(*) AS n FROM paper_positions WHERE status='open'").fetchone()["n"]
    info = {"pending_failed": stale, "open_paper_positions": int(open_n),
            "killswitch": _killed(), "limits_configured": not load_limits().missing}
    audit("system.recover", details=info)
    return info


# ------------------------------------------------------------------ helpers

def _killed() -> bool:
    from agents.broker_agent import broker as _broker  # ленивый импорт: нет цикла
    return _broker.is_killed()


def _utc_day_start(now: datetime | None = None) -> datetime:
    now = now or datetime.now(timezone.utc)
    return now.replace(hour=0, minute=0, second=0, microsecond=0)


def _finite_pos(name: str, v) -> float:
    try:
        f = float(v)
    except (TypeError, ValueError):
        raise Rejected(INVALID_INPUT, f"{name}: не число")
    if not math.isfinite(f) or f <= 0:
        raise Rejected(INVALID_INPUT, f"{name}: должно быть конечным числом > 0")
    return f


def position_risk(side: str, entry: float, qty: float, stop: float | None,
                  fee_rate: float) -> float:
    """Риск позиции в USDT до стопа с комиссиями входа и выхода. Без стопа — весь номинал."""
    notional = entry * qty
    if stop is None:
        return notional
    return abs(entry - stop) * qty + notional * fee_rate + stop * qty * fee_rate


async def _mde_fetcher(symbol: str, max_age: float | None = None) -> tuple[float, float]:
    """Котировка из Market Data Engine: только эталонный источник исполнения (Binance spot), без резерва,
    свежее max_age и с проверкой качества (Phase 03). Раньше бралась 24ч-статистика из кэша до 60 с, а
    «возрастом» считался closeTime окна статистики — он почти всегда «сейчас», даже если кэш старше."""
    from agents.data_agent.client import _gate
    from core import data_policy
    from market_data import engine
    with data_policy.purpose("reference"):      # эталонная цена — отдельный вид использования Source Policy
        _gate("spot")                           # обе политики (production-решение владельца и MDE) — до сети
    return await engine().safety_quote(symbol, max_age=float(max_age or 60))


#: Точка подмены источника котировок (тесты подменяют функцией fetcher(symbol) → (цена, ts)).
_default_fetcher = _mde_fetcher


async def _market_price(symbol: str, lim: Limits, fetcher) -> float:
    from agents.data_agent import DataAgentError
    from market_data.errors import DataStale
    from market_data.source_policy import PolicyDenied
    try:
        f = fetcher or _default_fetcher
        if f is _mde_fetcher:
            price, ts = await f(symbol, lim.max_data_age_sec)
        else:
            price, ts = await f(symbol)
    except DataStale as exc:
        raise Rejected(DATA_STALE, f"котировка не прошла проверку свежести: {exc}"[:200],
                       {"error": type(exc).__name__})
    except PolicyDenied as exc:                 # включая DataPolicyError фасада
        raise Rejected(DATA_UNAVAILABLE, "нет разрешённой эталонной котировки (Source Policy) — новые "
                       "виртуальные операции недоступны", {"error": "SOURCE_POLICY"}) from exc
    except (DataAgentError, asyncio.TimeoutError, OSError) as exc:
        raise Rejected(DATA_UNAVAILABLE, "источник котировок недоступен — операция отложена",
                       {"error": type(exc).__name__})
    if not (isinstance(price, (int, float)) and math.isfinite(price) and price > 0):
        raise Rejected(DATA_UNAVAILABLE, "некорректная котировка")
    age = time.time() - float(ts or 0)
    if not ts or age > lim.max_data_age_sec or age < -5:
        raise Rejected(DATA_STALE,
                       f"котировка устарела ({age:.0f} с > {lim.max_data_age_sec:.0f} с)",
                       {"age_sec": round(age, 1)})
    return float(price)


def _check_levels(side: str, price: float, stop: float, take: float | None, min_rr: float):
    if side == "long" and not stop < price:
        raise Rejected(LEVELS_INVALID, "для лонга стоп должен быть ниже текущей цены")
    if side == "short" and not stop > price:
        raise Rejected(LEVELS_INVALID, "для шорта стоп должен быть выше текущей цены")
    if take is not None:
        if side == "long" and not take > price:
            raise Rejected(LEVELS_INVALID, "для лонга тейк должен быть выше текущей цены")
        if side == "short" and not take < price:
            raise Rejected(LEVELS_INVALID, "для шорта тейк должен быть ниже текущей цены")
        rr = abs(take - price) / abs(price - stop)
        if rr + 1e-9 < min_rr:
            raise Rejected(RR_TOO_LOW, f"R:R {rr:.2f} < {min_rr}")


def _exchange_loss_today(user_id: int) -> float:
    """Реализованный убыток за UTC-сутки по биржевым режимам (journal + учёт брокера)."""
    from agents.broker_agent import broker as _broker
    from agents.journal_agent import journal as _journal

    loss = 0.0
    try:
        loss += float(_broker._get_state(f"loss:{int(user_id)}:{_broker._today()}", "0") or 0)
    except Exception:  # noqa: BLE001
        raise Rejected(CALC_ERROR, "не удалось прочитать учёт дневного убытка")
    since = _utc_day_start().isoformat()
    with _journal._connect() as con:
        row = con.execute(
            "SELECT COALESCE(SUM(pnl_usdt),0) FROM trades WHERE user_id=? AND status='closed' "
            "AND closed_at >= ? AND source IN ('testnet','live')",
            (int(user_id), since)).fetchone()
    pnl = float(row[0] or 0)
    return loss + max(0.0, -pnl)


# ------------------------------------------------------------------ ядро

_user_locks: dict[int, asyncio.Lock] = {}


def _lock(user_id: int) -> asyncio.Lock:
    lk = _user_locks.get(int(user_id))
    if lk is None:
        if len(_user_locks) > 10000:
            _user_locks.clear()
        lk = _user_locks[int(user_id)] = asyncio.Lock()
    return lk


def _op_begin(user_id: int, key: str) -> dict | None:
    """Зарезервировать операцию. Вернуть прошлый результат, если ключ уже был."""
    with _con() as con:
        try:
            con.execute("INSERT INTO safety_ops (user_id, op_key, created_at, status) "
                        "VALUES (?,?,?, 'pending')", (int(user_id), key, time.time()))
            return None
        except sqlite3.IntegrityError:  # ключ уже был
            row = con.execute("SELECT status, result FROM safety_ops WHERE user_id=? AND "
                              "op_key=?", (int(user_id), key)).fetchone()
    if row is None:
        return None
    if row["status"] == "pending":
        return {"ok": False, "code": DUPLICATE, "reason": "эта операция уже выполняется"}
    try:
        prev = json.loads(row["result"] or "{}")
    except ValueError:
        prev = {}
    prev["replayed"] = True
    return prev


def _op_end(user_id: int, key: str, result: dict) -> None:
    """Успех фиксируется (повтор вернёт тот же результат); отказ — снимается,
    чтобы законный повтор после временной ошибки (котировки и т.п.) был возможен."""
    with _con() as con:
        if result.get("ok"):
            con.execute("UPDATE safety_ops SET status='done', result=? WHERE user_id=? AND "
                        "op_key=?", (json.dumps(result, ensure_ascii=False, default=str),
                                     int(user_id), key))
        else:
            con.execute("DELETE FROM safety_ops WHERE user_id=? AND op_key=? AND "
                        "status='pending'", (int(user_id), key))


def _ticket_begin(user_id: int, sig: str, window: float) -> str | None:
    """Скользящее окно: тот же билет (пара/сторона/объём/уровни) за `window` с → дубль.
    Вернуть ключ резерва или None, если это дубль."""
    now = time.time()
    with _con() as con:
        row = con.execute(
            "SELECT 1 FROM safety_ops WHERE user_id=? AND op_key LIKE ? AND "
            "status IN ('done','pending') AND created_at > ? LIMIT 1",
            (int(user_id), sig + "@%", now - window)).fetchone()
        if row is not None:
            return None
        key = f"{sig}@{int(now * 1000)}"
        con.execute("INSERT OR IGNORE INTO safety_ops (user_id, op_key, created_at, status) "
                    "VALUES (?,?,?, 'pending')", (int(user_id), key, now))
    return key


async def open_paper_position(
    user_id: int,
    symbol: str,
    side: str,
    qty,
    stop=None,
    take=None,
    *,
    channel: str,
    idempotency_key: str | None = None,
    client_price=None,
    ip: str | None = None,
    price_fetcher=None,
) -> dict:
    """Открыть paper-позицию через все проверки. Вернуть {'ok', ...} — без исключений."""
    from agents.paper_agent import paper as _paper

    action = "paper.open"
    sym = str(symbol or "").upper().strip()
    sd = str(side or "").strip().lower()
    sd = {"лонг": "long", "шорт": "short", "buy": "long", "sell": "short"}.get(sd, sd)
    q_for_log = None
    try:
        q_for_log = float(qty)
    except (TypeError, ValueError):
        pass

    async with _lock(int(user_id)):
        keys: list[str] = []
        try:
            lim = load_limits()
            # 1. Аварийная остановка — раньше всего.
            if _killed():
                raise Rejected(KILLSWITCH, "аварийная остановка активна — новые позиции запрещены")
            # 2. Лимиты не настроены — блок (fail-closed).
            if lim.missing:
                raise Rejected(LIMITS_NOT_CONFIGURED,
                               "лимиты не настроены владельцем: " + ", ".join(lim.missing),
                               {"missing": lim.missing})
            # 3. Валидация входа.
            if not sym.isalnum() or not sym.endswith("USDT") or not (5 <= len(sym) <= 20):
                raise Rejected(INVALID_INPUT, "некорректная пара")
            if sd not in ("long", "short"):
                raise Rejected(INVALID_INPUT, "сторона должна быть long или short")
            q = _finite_pos("qty", qty)
            if stop in (None, ""):
                raise Rejected(STOP_REQUIRED, "стоп обязателен — без него риск не ограничен")
            st = _finite_pos("stop", stop)
            tk = _finite_pos("take", take) if take not in (None, "") else None

            # 4. Повтор операции: явный ключ и/или тот же билет в коротком окне.
            if idempotency_key:
                k = "idem:" + str(idempotency_key)[:80]
                prev = _op_begin(user_id, k)
                if prev is not None:
                    if not prev.get("ok"):
                        prev.setdefault("code", DUPLICATE)
                    return prev
                keys.append(k)
            tkey = _ticket_begin(user_id, f"ticket:{sym}:{sd}:{q:.10g}:{st:.10g}:{tk}",
                                 lim.dedup_window_sec)
            if tkey is None:
                raise Rejected(DUPLICATE, "такой же билет уже обработан — повтор не исполняется")
            keys.append(tkey)

            # 5. Серверная котировка: доступность и свежесть.
            price = await _market_price(sym, lim, price_fetcher)
            if client_price not in (None, "") and lim.max_price_deviation_pct:
                cp = _finite_pos("entry", client_price)
                dev = abs(price - cp) / cp * 100
                if dev > lim.max_price_deviation_pct:
                    raise Rejected(PRICE_DEVIATION,
                                   f"цена ушла на {dev:.2f}% от билета — пересчитайте сетап",
                                   {"deviation_pct": round(dev, 3)})

            # 6. Уровни относительно ТЕКУЩЕЙ цены и R:R.
            _check_levels(sd, price, st, tk, lim.min_rr)

            # 7. Размер, риск, портфель, дневной убыток.
            notional = q * price
            if notional > lim.max_position_usdt + 1e-9:
                raise Rejected(POSITION_SIZE, f"номинал {notional:.2f} > лимита "
                                              f"{lim.max_position_usdt:.2f} USDT")
            opens = _paper.open_positions(user_id)
            if len(opens) >= lim.max_open_positions:
                raise Rejected(MAX_OPEN_POSITIONS,
                               f"открыто {len(opens)} из {lim.max_open_positions} позиций")
            balance = _paper.get_balance(user_id)
            equity = balance + sum(float(p["entry_price"]) * float(p["qty"]) for p in opens)
            if not (math.isfinite(equity) and equity > 0):
                raise Rejected(CALC_ERROR, "капитал не определён")
            new_risk = position_risk(sd, price, q, st, lim.fee_rate)
            risk_pct = new_risk / equity * 100
            if risk_pct > lim.max_risk_per_trade_pct + 1e-9:
                raise Rejected(RISK_PER_TRADE, f"риск сделки {risk_pct:.2f}% > "
                                               f"{lim.max_risk_per_trade_pct}%",
                               {"risk_usdt": round(new_risk, 2)})
            open_risk = sum(position_risk(p["side"], float(p["entry_price"]), float(p["qty"]),
                                          p["stop"], lim.fee_rate) for p in opens)
            total_pct = (open_risk + new_risk) / equity * 100
            if total_pct > lim.max_total_risk_pct + 1e-9:
                raise Rejected(PORTFOLIO_RISK, f"совокупный риск {total_pct:.2f}% > "
                                               f"{lim.max_total_risk_pct}%")
            realized = _paper.realized_pnl_since(user_id, _utc_day_start().isoformat())
            loss_today = max(0.0, -realized)
            if loss_today >= lim.max_daily_loss_usdt - 1e-9:
                raise Rejected(DAILY_LOSS, f"дневной убыток {loss_today:.2f} ≥ лимита "
                                           f"{lim.max_daily_loss_usdt:.2f} USDT (сутки UTC)")
            if loss_today + new_risk > lim.max_daily_loss_usdt + 1e-9:
                raise Rejected(DAILY_LOSS, f"убыток за день {loss_today:.2f} + риск сделки "
                                           f"{new_risk:.2f} превысит лимит "
                                           f"{lim.max_daily_loss_usdt:.2f} USDT")
            if notional * (1 + lim.fee_rate) > balance + 1e-9:
                raise Rejected(INSUFFICIENT_BALANCE, "недостаточно виртуального баланса")

            # 8. Исполнение (paper) по серверной цене с комиссией.
            try:
                pos = _paper.open_position(user_id, sym, sd, q, price, st, tk,
                                           fee_rate=lim.fee_rate)
            except _paper.PaperError as exc:
                raise Rejected(INVALID_INPUT, str(exc))
            result = {"ok": True, "position": pos, "price": price,
                      "risk_usdt": round(new_risk, 4), "risk_pct": round(risk_pct, 4),
                      "fee_rate": lim.fee_rate}
            for k in keys:
                _op_end(user_id, k, result)
            audit("paper.open", actor_id=user_id, channel=channel, target=sym, ip=ip,
                  details={"side": sd, "qty": q, "price": price, "position_id": pos["id"],
                           "risk_usdt": round(new_risk, 2)})
            return result
        except Rejected as rej:
            res = {"ok": False, "code": rej.code, "reason": rej.reason}
            for k in keys:
                _op_end(user_id, k, res)
            _log_rejection(user_id, channel, action, sym, sd, q_for_log, rej.code, rej.reason,
                           rej.details, ip=ip)
            return res
        except Exception as exc:  # noqa: BLE001 — безопасная остановка
            logger.exception("safety: ошибка расчёта при открытии позиции")
            res = {"ok": False, "code": CALC_ERROR,
                   "reason": "ошибка расчёта — операция остановлена"}
            for k in keys:
                try:
                    _op_end(user_id, k, res)
                except Exception:  # noqa: BLE001
                    pass
            _log_rejection(user_id, channel, action, sym, sd, q_for_log, CALC_ERROR,
                           res["reason"], {"error": type(exc).__name__}, ip=ip)
            return res


def check_paper_limit_order(user_id: int, symbol: str, side: str, qty, limit_price, stop,
                            take, *, channel: str) -> dict:
    """Проверка лимитного paper-ордера на покупку при постановке (без котировки)."""
    sym = str(symbol).upper()
    try:
        lim = load_limits()
        if _killed():
            raise Rejected(KILLSWITCH, "аварийная остановка активна")
        if lim.missing:
            raise Rejected(LIMITS_NOT_CONFIGURED,
                           "лимиты не настроены владельцем: " + ", ".join(lim.missing))
        q = _finite_pos("qty", qty)
        px = _finite_pos("price", limit_price)
        if stop in (None, ""):
            raise Rejected(STOP_REQUIRED, "стоп обязателен")
        st = _finite_pos("stop", stop)
        tk = _finite_pos("take", take) if take not in (None, "") else None
        _check_levels("long", px, st, tk, lim.min_rr)
        if q * px > lim.max_position_usdt + 1e-9:
            raise Rejected(POSITION_SIZE, f"номинал {q * px:.2f} > лимита "
                                          f"{lim.max_position_usdt:.2f} USDT")
        from agents.paper_agent import paper as _paper
        opens = _paper.open_positions(user_id)
        equity = _paper.get_balance(user_id) + sum(
            float(p["entry_price"]) * float(p["qty"]) for p in opens)
        risk = position_risk("long", px, q, st, lim.fee_rate)
        if risk / equity * 100 > lim.max_risk_per_trade_pct + 1e-9:
            raise Rejected(RISK_PER_TRADE, f"риск сделки {risk / equity * 100:.2f}% > "
                                           f"{lim.max_risk_per_trade_pct}%")
        return {"ok": True}
    except Rejected as rej:
        _log_rejection(user_id, channel, "paper.limit", sym, side, None, rej.code, rej.reason,
                       rej.details)
        return {"ok": False, "code": rej.code, "reason": rej.reason}
    except Exception as exc:  # noqa: BLE001
        logger.exception("safety: ошибка расчёта (limit)")
        _log_rejection(user_id, channel, "paper.limit", sym, side, None, CALC_ERROR,
                       "ошибка расчёта", {"error": type(exc).__name__})
        return {"ok": False, "code": CALC_ERROR, "reason": "ошибка расчёта — операция остановлена"}


async def check_exchange_order(user_id: int, symbol: str, side: str, qty, stop, take, *,
                               channel: str, price_fetcher=None) -> dict:
    """Доп. проверка ордера testnet/live ДО существующего гейта брокера."""
    sym = str(symbol).upper()
    pos_side = "long" if side == "buy" else "short"
    try:
        lim = load_limits()
        if _killed():
            raise Rejected(KILLSWITCH, "аварийная остановка активна")
        missing = list(lim.missing)
        if lim.exchange_equity_usdt is None:
            missing.append("SAFETY_EXCHANGE_EQUITY_USDT")
        if missing:
            raise Rejected(LIMITS_NOT_CONFIGURED,
                           "лимиты не настроены владельцем: " + ", ".join(missing))
        q = _finite_pos("qty", qty)
        if stop in (None, ""):
            raise Rejected(STOP_REQUIRED, "стоп обязателен")
        st = _finite_pos("stop", stop)
        tk = _finite_pos("take", take) if take not in (None, "") else None
        price = await _market_price(sym, lim, price_fetcher)
        _check_levels(pos_side, price, st, tk, lim.min_rr)
        if q * price > lim.max_position_usdt + 1e-9:
            raise Rejected(POSITION_SIZE, f"номинал {q * price:.2f} > лимита "
                                          f"{lim.max_position_usdt:.2f} USDT")
        risk = position_risk(pos_side, price, q, st, lim.fee_rate)
        if risk / lim.exchange_equity_usdt * 100 > lim.max_risk_per_trade_pct + 1e-9:
            raise Rejected(RISK_PER_TRADE, "риск сделки выше лимита")
        loss = _exchange_loss_today(user_id)
        if loss >= lim.max_daily_loss_usdt - 1e-9 or loss + risk > lim.max_daily_loss_usdt + 1e-9:
            raise Rejected(DAILY_LOSS, f"дневной лимит убытка {lim.max_daily_loss_usdt:.2f} USDT")
        return {"ok": True, "price": price, "risk_usdt": risk}
    except Rejected as rej:
        _log_rejection(user_id, channel, "exchange.order", sym, side, None, rej.code,
                       rej.reason, rej.details)
        return {"ok": False, "code": rej.code, "reason": rej.reason}
    except Exception as exc:  # noqa: BLE001
        logger.exception("safety: ошибка расчёта (exchange)")
        _log_rejection(user_id, channel, "exchange.order", sym, side, None, CALC_ERROR,
                       "ошибка расчёта", {"error": type(exc).__name__})
        return {"ok": False, "code": CALC_ERROR, "reason": "ошибка расчёта — операция остановлена"}


def daily_loss_exceeded(user_id: int) -> bool:
    """Для брокера: дневной лимит исчерпан или не настроен (fail-closed)."""
    lim = load_limits()
    if lim.max_daily_loss_usdt is None:
        return True
    try:
        return _exchange_loss_today(user_id) >= lim.max_daily_loss_usdt - 1e-9
    except Exception:  # noqa: BLE001
        return True

