"""Виртуальный фьючерсный симулятор криптодемо: LONG и SHORT, плечо, ликвидация, лимитные заявки.

Ничего не отправляется брокеру: позиции и заявки живут только в журнале. Котировки — только чтение
(Alpaca, рыночные данные). Лимиты владельца проверяет единый Risk Manager (signal_desk/risk.py).

Модель исполнения (консервативная):
  • рыночная заявка — по ASK (лонг) или BID (шорт), комиссия taker;
  • лимитная заявка (maker) — исполняется, только когда котировка достигла её цены (лонг: ASK ≤ лимита,
    шорт: BID ≥ лимита), по цене лимита, комиссия maker; по истечении таймаута отменяется;
  • стоп — по противоположной котировке (лонг: BID ≤ стопа), исполнение по ней, комиссия taker;
  • цель — по цене цели, когда котировка её достигла, комиссия maker;
  • ликвидация — когда котировка достигла цены ликвидации; убыток ограничен маржой (плюс комиссии);
  • если в одной котировке достигнуты стоп и цель, засчитывается стоп (как и в свечном правиле).
Котировка со спредом шире MAX_SPREAD_BPS — сбой стакана, а не движение цены: по ней ничего не исполняется, пока такой
спред не продержится WIDE_CONFIRM_MS (тогда это настоящий разрыв ликвидности, и стоп исполняется по котировке).
Проверки идут при каждом обновлении котировок (tick). Между обновлениями движение цены не моделируется:
касание, пропущенное между проверками, в результат не попадает. Это занижает срабатывания, а не завышает.

Фиксируемые величины: цена входа и выхода, маржа, размер позиции с плечом, цена ликвидации, комиссии,
результат до комиссий (gross) и после (net), ROI от маржи, исполнение лимитных заявок (fill rate).
Виртуальные фьючерсные комиссии — модельный профиль владельца, а не условия биржи; профиль Alpaca берётся
из economics/fees.py (базовый уровень).
"""
from __future__ import annotations

import logging
import math
import time
import uuid
from dataclasses import dataclass
from functools import lru_cache

from signal_desk import risk as RK

log = logging.getLogger(__name__)
CONTOUR = "futures"
ACCOUNT = "futures"
VENUE = "virtual_futures"
LEVERAGES = (1, 2, 3, 5, 10, 15, 20)      # только виртуальный симулятор
#: основные монеты: есть и на Kraken, и на Alpaca (резерв). Остальные монеты обхода — signal_desk.kraken_universe
SYMBOLS = ("BTC/USD", "ETH/USD", "SOL/USD", "XRP/USD", "LINK/USD", "LTC/USD", "AVAX/USD", "DOGE/USD", "UNI/USD", "BCH/USD")
BASE_SYMBOLS = SYMBOLS[:4]
MMR = 0.005                       # поддерживающая маржа (модель симулятора), доля от позиции
START_CAPITAL_USD = 10_000.0      # виртуальный капитал счёта
DEFAULT_TIMEOUT_MIN = 60
MAX_TIMEOUT_MIN = 1440
MAX_SPREAD_BPS = 100.0            # шире 1% — котировка ненормальна (обычный спред: BTC 0,02%, XRP 0,4%)
WIDE_CONFIRM_MS = 3 * 60_000      # столько ненормальный спред должен продержаться, чтобы считаться настоящим
TIME_EXIT_MS = {"5m": 48 * 5 * 60_000, "15m": 48 * 15 * 60_000}   # срок позиции агента: 48 свечей, как MAX_HOLD стратегий
TIME_EXIT_TEXT = {tf: f"срок 48 свечей {tf.upper()}" for tf in TIME_EXIT_MS}
DEFAULT_PROFILE = "alpaca"
OPEN, PENDING, CLOSED, EXPIRED, CANCELLED = "open", "pending_limit", "closed", "expired", "cancelled"
ACTIVE = (OPEN, PENDING)

SCHEMA = """
CREATE TABLE IF NOT EXISTS futures_positions (
    position_id TEXT PRIMARY KEY, symbol TEXT NOT NULL, side TEXT NOT NULL, leverage INTEGER NOT NULL,
    margin_usd REAL NOT NULL, notional_usd REAL NOT NULL, qty REAL NOT NULL,
    entry_mode TEXT NOT NULL, limit_price REAL, entry_price REAL NOT NULL, liq_price REAL NOT NULL,
    stop_price REAL NOT NULL, take_price REAL NOT NULL, profile TEXT NOT NULL,
    entry_fee_usd REAL, exit_fee_usd REAL, exit_price REAL, exit_reason TEXT,
    gross_pnl_usd REAL, net_pnl_usd REAL, status TEXT NOT NULL,
    created_at_ms INTEGER NOT NULL, filled_at_ms INTEGER, expires_at_ms INTEGER, closed_at_ms INTEGER);
CREATE INDEX IF NOT EXISTS futures_positions_status ON futures_positions(status);
"""


class FuturesError(ValueError):
    """Ошибка запроса владельца (неверные параметры или условия). Текст — на русском языке."""
    code = "bad_request"


class FuturesRetry(FuturesError):
    """Временная причина отказа (маржа занята, нет котировки, лимит исполнился бы сразу): можно повторить позже."""


@dataclass(frozen=True)
class FeeProfile:
    key: str
    label: str
    maker: float
    taker: float


@lru_cache(maxsize=1)
def fee_profiles() -> dict:
    from economics.fees import ALPACA_CRYPTO
    base = ALPACA_CRYPTO.base
    return {
        "alpaca": FeeProfile("alpaca", "Alpaca, базовый уровень: 0,15% maker / 0,25% taker",
                             float(base.maker), float(base.taker)),
        "virtual": FeeProfile("virtual", "Виртуальные фьючерсы (модель): 0,02% maker / 0,05% taker", 0.0002, 0.0005),
    }


def liquidation_price(side: str, entry: float, leverage: int, mmr: float = MMR) -> float:
    """Цена ликвидации изолированной маржи (модель): лонг — ниже входа, шорт — выше."""
    if side == "long":
        return entry * (1.0 - 1.0 / leverage + mmr)
    return entry * (1.0 + 1.0 / leverage - mmr)


def check_levels(side: str, entry: float, stop: float, take: float, liq: float) -> None:
    """Уровни обязаны быть положительными, по нужную сторону от входа, а стоп — строго раньше ликвидации."""
    for name, v in (("вход", entry), ("стоп", stop), ("цель", take), ("ликвидация", liq)):
        if not (math.isfinite(v) and v > 0):
            raise FuturesError(f"{name}: цена должна быть положительной")
    if side == "long":
        if not stop < entry < take:
            raise FuturesError("LONG: стоп ниже входа, цель выше входа")
        if not stop > liq:
            raise FuturesError(f"стоп {stop:.8g} не выше цены ликвидации {liq:.8g}: при этом плече стоп "
                               "не сработает раньше ликвидации — уменьшите плечо или отодвиньте стоп")
    else:
        if not take < entry < stop:
            raise FuturesError("SHORT: цель ниже входа, стоп выше входа")
        if not stop < liq:
            raise FuturesError(f"стоп {stop:.8g} не ниже цены ликвидации {liq:.8g}: при этом плече стоп "
                               "не сработает раньше ликвидации — уменьшите плечо или отодвиньте стоп")


def gross_pnl(side: str, qty: float, entry: float, exit_px: float) -> float:
    return qty * (exit_px - entry) if side == "long" else qty * (entry - exit_px)


def _num(v, name: str) -> float:
    try:
        x = float(v)
    except (TypeError, ValueError):
        raise FuturesError(f"{name}: нужно число") from None
    if not math.isfinite(x):
        raise FuturesError(f"{name}: нужно число")
    return x


SCENARIO_TFS = ("5m", "15m", "1h", "4h", "1d")


def scenario_tf(scenario: str | None) -> str | None:
    """ТФ позиции агента из ключа сценария «СИМВОЛ:тф:сторона:закрытие_свечи»; у ручной позиции ключа нет — None."""
    parts = str(scenario or "").split(":")
    return parts[1] if len(parts) >= 3 and parts[1] in SCENARIO_TFS else None


PUBLIC = ("position_id", "symbol", "side", "leverage", "margin_usd", "notional_usd", "qty", "entry_mode", "limit_price",
          "entry_price", "liq_price", "stop_price", "take_price", "profile", "entry_fee_usd", "exit_fee_usd", "exit_price",
          "exit_reason", "gross_pnl_usd", "net_pnl_usd", "status", "created_at_ms", "filled_at_ms", "expires_at_ms",
          "closed_at_ms", "source", "strategy")


def public(p: dict) -> dict:
    """Поля позиции для экрана (без служебных) и таймфрейм из ключа сценария."""
    return {**{k: p[k] for k in PUBLIC}, "tf": scenario_tf(p["scenario"])}


ENDED_WINDOW_MS = 24 * 3_600_000   # «Заявки»: истёкшие и отменённые лимитные заявки за последние сутки


def end_reason(p: dict) -> str:
    """Почему лимитная заявка не исполнилась — коротко, для экрана и Telegram."""
    if p["status"] == EXPIRED:
        minutes = round((int(p["expires_at_ms"] or 0) - int(p["created_at_ms"])) / 60_000)
        return f"истёк срок {minutes} мин, цена не дошла до входа"
    return p.get("exit_reason") or "заявка отменена"


def _quote(quotes: dict, symbol: str):
    """(bid, ask) или None, если котировки нет или она неположительна."""
    q = quotes.get(symbol) if quotes else None
    if not q or q.get("bid") is None or q.get("ask") is None:
        return None
    bid, ask = float(q["bid"]), float(q["ask"])
    if not (bid > 0 and ask > 0):
        return None
    return bid, ask


def _fallback(quotes: dict, symbol: str) -> bool:
    """Котировка из резервного источника (kraken_public.Feed: Kraken не ответил, цена — Alpaca)."""
    return bool(((quotes or {}).get(symbol) or {}).get("fallback"))


def spread_bps(bid: float, ask: float) -> float:
    return (ask - bid) / ((ask + bid) / 2) * 1e4


def _fill_ok(side: str, limit: float, bid: float, ask: float) -> bool:
    return ask <= limit if side == "long" else bid >= limit


def _exit_trigger(p: dict, bid: float, ask: float):
    """(причина, цена исполнения, maker?) или None. Лонг выходит по BID, шорт — по ASK. Порядок: ликвидация, стоп, цель."""
    liq, stop, take = p["liq_price"], p["stop_price"], p["take_price"]
    if p["side"] == "long":
        if bid <= liq:
            return "liquidation", liq, False
        if bid <= stop:
            return "stop", bid, False
        if bid >= take:
            return "take", take, True
    else:
        if ask >= liq:
            return "liquidation", liq, False
        if ask >= stop:
            return "stop", ask, False
        if ask <= take:
            return "take", take, True
    return None


class FuturesSim:
    def __init__(self, journal, *, clock=time.time, capital_usd: float = START_CAPITAL_USD, risk=None):
        self.journal = journal
        self.clock = clock
        self.capital = float(capital_usd)
        self.risk = risk or RK.manager(journal)
        with self.journal._lock:  # noqa: SLF001
            db = self.journal._db()  # noqa: SLF001
            db.executescript(SCHEMA)
            have = {r[1] for r in db.execute("PRAGMA table_info(futures_positions)").fetchall()}
            if "source" not in have:
                db.execute("ALTER TABLE futures_positions ADD COLUMN source TEXT NOT NULL DEFAULT 'manual'")
            if "scenario" not in have:
                db.execute("ALTER TABLE futures_positions ADD COLUMN scenario TEXT")
            if "strategy" not in have:
                db.execute("ALTER TABLE futures_positions ADD COLUMN strategy TEXT")
            if "wide_since_ms" not in have:
                db.execute("ALTER TABLE futures_positions ADD COLUMN wide_since_ms INTEGER")
            db.commit()

    # ------------------------------------------------------------------ хранение
    def _now(self) -> int:
        return int(self.clock() * 1000)

    def _all(self, where: str = "", args: tuple = ()) -> list[dict]:
        with self.journal._lock:  # noqa: SLF001
            return [dict(r) for r in self.journal._db().execute(  # noqa: SLF001
                f"SELECT * FROM futures_positions {where}", args).fetchall()]

    def _set(self, position_id: str, **cols) -> None:
        keys = list(cols)
        sql = "UPDATE futures_positions SET " + ", ".join(f"{k}=?" for k in keys) + " WHERE position_id=?"
        with self.journal._lock:  # noqa: SLF001
            db = self.journal._db()  # noqa: SLF001
            db.execute(sql, [cols[k] for k in keys] + [position_id])
            db.commit()

    # ------------------------------------------------------------------ настройки счёта
    def settings(self) -> dict:
        prof = self.journal.get_setting("futures_profile")
        tmo = self.journal.get_setting("futures_timeout_min")
        profile = prof["value"] if prof else DEFAULT_PROFILE
        return {"profile": profile if profile in fee_profiles() else DEFAULT_PROFILE,
                "timeout_min": int(float(tmo["value"])) if tmo else DEFAULT_TIMEOUT_MIN}

    def set_settings(self, *, profile: str | None = None, timeout_min: int | None = None, by: str = "") -> dict:
        if profile is not None:
            if profile not in fee_profiles():
                raise FuturesError("профиль комиссий: " + ", ".join(fee_profiles()))
            self.journal.set_setting("futures_profile", profile, by)
        if timeout_min is not None:
            t = int(_num(timeout_min, "таймаут лимитной заявки"))
            if not 1 <= t <= MAX_TIMEOUT_MIN:
                raise FuturesError(f"таймаут лимитной заявки: от 1 до {MAX_TIMEOUT_MIN} минут")
            self.journal.set_setting("futures_timeout_min", str(t), by)
        return self.settings()

    # ------------------------------------------------------------------ оценка
    def _valuate(self, p: dict, quotes: dict) -> dict | None:
        q = _quote(quotes, p["symbol"])
        if q is None:
            return None
        bid, ask = q
        mark = bid if p["side"] == "long" else ask
        gross = gross_pnl(p["side"], p["qty"], p["entry_price"], mark)
        fee_exit = p["qty"] * mark * fee_profiles()[p["profile"]].taker
        net = gross - float(p["entry_fee_usd"] or 0) - fee_exit
        return {"mark": mark, "unrealized_gross_usd": gross, "unrealized_net_usd": net,
                "roi_pct": net / float(p["margin_usd"]) * 100}

    def live(self, p: dict, quotes: dict) -> dict:
        """Живая оценка одной позиции для страницы сделки (только чтение): текущая цена, результат сейчас и результат
        при выходе по стопу и по цели — после комиссий, как их считает закрытие (стоп — taker, цель — maker).
        Для лимитной заявки — от цены заявки с комиссией maker при исполнении."""
        fp = fee_profiles()[p["profile"]]
        entry = float(p["entry_price"] if p["entry_price"] is not None else p["limit_price"])
        fee_in = float(p["entry_fee_usd"]) if p["entry_fee_usd"] is not None else float(p["notional_usd"]) * fp.maker

        def at(px: float, rate: float) -> float:
            return round(gross_pnl(p["side"], p["qty"], entry, px) - fee_in - p["qty"] * px * rate, 2)
        out = {"to_stop_usd": at(p["stop_price"], fp.taker), "to_take_usd": at(p["take_price"], fp.maker),
               "price": None, "mark": None, "unrealized_net_usd": None, "roi_pct": None}
        q = _quote(quotes, p["symbol"])
        if q is not None:
            out["price"] = (q[0] + q[1]) / 2
            if p["status"] == OPEN:
                v = self._valuate(p, quotes)
                out.update(mark=v["mark"], unrealized_net_usd=round(v["unrealized_net_usd"], 2), roi_pct=round(v["roi_pct"], 2))
        return out

    def _open_unrealized(self, quotes: dict) -> float:
        """Нереализованный результат открытых позиций (net). Нет котировки — ошибка, новые позиции не открываются."""
        total = 0.0
        for p in self._all("WHERE status=?", (OPEN,)):
            v = self._valuate(p, quotes)
            if v is None:
                raise RK.RiskBlocked(f"нет котировки для оценки позиции {p['symbol']}")
            total += v["unrealized_net_usd"]
        return total

    def _margin_in_use(self) -> float:
        return sum(float(p["margin_usd"]) for p in self._all("WHERE status IN (?,?)", ACTIVE))

    def _realized_net(self) -> float:
        return sum(float(p["net_pnl_usd"] or 0) for p in self._all("WHERE status=?", (CLOSED,)))

    def equity(self, quotes: dict) -> float:
        open_ = self._all("WHERE status=?", (OPEN,))
        unreal = 0.0
        for p in open_:
            v = self._valuate(p, quotes)
            if v is None:
                raise FuturesRetry(f"нет котировки для оценки позиции {p['symbol']}")
            unreal += v["unrealized_net_usd"]
        return self.capital + self._realized_net() + unreal

    # ------------------------------------------------------------------ открытие
    def open(self, *, symbol: str, side: str, leverage: int, size_mode: str = "usd", size: float,
             stop: float, take: float, entry_mode: str = "market", limit_price: float | None = None,
             timeout_min: int | None = None, profile: str | None = None, quotes: dict,
             now_ms: int | None = None, source: str = "manual", scenario: str | None = None,
             strategy: str | None = None) -> dict:
        now = self._now() if now_ms is None else now_ms
        if symbol not in SYMBOLS:
            from signal_desk import kraken_universe as KU
            if symbol not in KU.listed(self.journal):
                raise FuturesError("монеты демофьючерсов: " + ", ".join(SYMBOLS) + " и монеты обхода Kraken")
        if side not in ("long", "short"):
            raise FuturesError("направление: long или short")
        lev = int(_num(leverage, "плечо"))
        if lev not in LEVERAGES:
            raise FuturesError("плечо: " + ", ".join(f"{x}x" for x in LEVERAGES))
        if entry_mode not in ("market", "limit"):
            raise FuturesError("вход: market (рынок) или limit (лимит)")
        st = self.settings()
        profile = profile or st["profile"]
        if profile not in fee_profiles():
            raise FuturesError("профиль комиссий: " + ", ".join(fee_profiles()))
        timeout = int(timeout_min) if timeout_min is not None else st["timeout_min"]
        if not 1 <= timeout <= MAX_TIMEOUT_MIN:
            raise FuturesError(f"таймаут лимитной заявки: от 1 до {MAX_TIMEOUT_MIN} минут")
        fp = fee_profiles()[profile]
        q = _quote(quotes, symbol)
        if q is None:
            raise FuturesRetry(f"нет котировки {symbol}: открыть позицию нельзя")
        bid, ask = q
        if spread_bps(bid, ask) > MAX_SPREAD_BPS:
            raise FuturesRetry(f"спред {symbol} шире {MAX_SPREAD_BPS / 100:g}%: котировка ненормальна, "
                               "позиция не открывается")
        if entry_mode == "market":
            entry = ask if side == "long" else bid
            lim = None
        else:
            lim = _num(limit_price, "цена лимитной заявки")
            if lim <= 0:
                raise FuturesError("цена лимитной заявки должна быть положительной")
            if side == "long" and lim >= ask:
                raise FuturesRetry("лимит лонга должен быть ниже текущего ASK; иначе заявка исполнилась бы сразу — "
                                   "выберите вход по рынку")
            if side == "short" and lim <= bid:
                raise FuturesRetry("лимит шорта должен быть выше текущего BID; иначе заявка исполнилась бы сразу — "
                                   "выберите вход по рынку")
            entry = lim
        if size_mode == "usd":
            margin = _num(size, "сумма входа")
        elif size_mode == "pct":
            pct = _num(size, "процент от депозита")
            if not 0 < pct <= 100:
                raise FuturesError("процент от депозита: от 0 до 100")
            margin = self.equity(quotes) * pct / 100
        else:
            raise FuturesError("размер входа: usd (сумма $) или pct (процент депозита)")
        margin = round(margin, 2)
        if margin < 1:
            raise FuturesError("сумма маржи — не меньше $1")
        notional = round(margin * lev, 2)
        qty = notional / entry
        liq = liquidation_price(side, entry, lev)
        stop, take = _num(stop, "стоп"), _num(take, "цель")
        check_levels(side, entry, stop, take, liq)
        own = self._open_unrealized(quotes)                 # fail-closed: без котировки позиции — отказ
        pid = "fut_" + uuid.uuid4().hex[:16]
        market = entry_mode == "market"
        row = {"position_id": pid, "symbol": symbol, "side": side, "leverage": lev, "margin_usd": margin,
               "notional_usd": notional, "qty": qty, "entry_mode": entry_mode, "limit_price": lim,
               "entry_price": entry, "liq_price": liq, "stop_price": stop, "take_price": take, "profile": profile,
               "entry_fee_usd": round(notional * fp.taker, 6) if market else None, "exit_fee_usd": None,
               "exit_price": None, "exit_reason": None, "gross_pnl_usd": None, "net_pnl_usd": None,
               "status": OPEN if market else PENDING, "created_at_ms": now,
               "filled_at_ms": now if market else None,
               "expires_at_ms": None if market else now + timeout * 60_000, "closed_at_ms": None,
               "source": source, "scenario": scenario, "strategy": strategy}
        # Проверка маржи, резерв Risk Manager и запись позиции — одним шагом под общей блокировкой.
        # Иначе два одновременных открытия (ручное и авто-проход) оба проходят проверку маржи и вместе её превышают.
        with RK.LOCK:
            if self._margin_in_use() + margin > self.capital:
                raise FuturesRetry(f"маржи не хватает: свободно ${self.capital - self._margin_in_use():,.2f}, "
                                   f"нужно ${margin:,.2f}")
            res = self.risk.reserve(contour=CONTOUR, account=ACCOUNT, symbol=symbol, usd=notional,
                                    own_unrealized=own, position_id=pid, now_ms=now)
            try:
                with self.journal._lock:  # noqa: SLF001
                    db = self.journal._db()  # noqa: SLF001
                    cols = ", ".join(row)
                    db.execute(f"INSERT INTO futures_positions ({cols}) VALUES ({', '.join('?' for _ in row)})",
                               list(row.values()))
                    db.commit()
            except Exception as exc:
                self.risk.settle(res, None, f"ошибка записи: {exc}")
                raise
            self.risk.settle(res, pid, "открыто" if market else "ожидает лимитной заявки")
        return {"position_id": pid, "status": row["status"], "entry_price": entry, "liq_price": liq,
                "notional_usd": notional, "margin_usd": margin, "qty": qty}

    # ------------------------------------------------------------------ проверки и закрытие
    def _close_row(self, p: dict, px: float, reason: str, *, maker: bool, now: int) -> dict:
        fp = fee_profiles()[p["profile"]]
        exit_fee = p["qty"] * px * (fp.maker if maker else fp.taker)
        gross = gross_pnl(p["side"], p["qty"], p["entry_price"], px)
        net = gross - float(p["entry_fee_usd"] or 0) - exit_fee
        self._set(p["position_id"], status=CLOSED, exit_price=px, exit_fee_usd=round(exit_fee, 6),
                  exit_reason=reason, gross_pnl_usd=round(gross, 6), net_pnl_usd=round(net, 6), closed_at_ms=now)
        return {"position_id": p["position_id"], "event": reason, "exit_price": px, "net_pnl_usd": round(net, 2)}

    def _abnormal(self, p: dict, bid: float, ask: float, now: int, fallback: bool = False) -> bool:
        """Котировка ненормальна (спред шире MAX_SPREAD_BPS) или пришла из резервного источника (основной не ответил,
        kraken_public) и ещё не подтвердилась временем: исполнять по ней нельзя. Цены площадок различаются —
        кратковременное переключение источника не должно закрывать позицию по стопу."""
        since = p.get("wide_since_ms")
        if spread_bps(bid, ask) <= MAX_SPREAD_BPS and not fallback:
            if since is not None:
                self._set(p["position_id"], wide_since_ms=None)
            return False
        if since is None:
            self._set(p["position_id"], wide_since_ms=now)
            what = "котировка резервного источника" if fallback else "ненормальный спред"
            log.warning("%s %s: bid %.8g, ask %.8g — исполнение отложено до повторной проверки",
                        what, p["symbol"], bid, ask)
            return True
        return now - int(since) < WIDE_CONFIRM_MS

    def _step_open(self, p: dict, quotes: dict, now: int):
        q = _quote(quotes, p["symbol"])
        if q is None or self._abnormal(p, *q, now, fallback=_fallback(quotes, p["symbol"])):
            return None
        trig = _exit_trigger(p, *q)
        if trig is None:
            tf = scenario_tf(p.get("scenario"))
            limit = TIME_EXIT_MS.get(tf)
            if limit and now - int(p["filled_at_ms"] or p["created_at_ms"]) >= limit:
                trig = TIME_EXIT_TEXT[tf], q[0] if p["side"] == "long" else q[1], False
        if trig is None:
            return None
        reason, px, maker = trig
        return self._close_row(p, px, reason, maker=maker, now=now)

    def _step_pending(self, p: dict, quotes: dict, now: int):
        q = _quote(quotes, p["symbol"])
        if q is not None and not self._abnormal(p, *q, now, fallback=_fallback(quotes, p["symbol"])) \
                and _fill_ok(p["side"], float(p["limit_price"]), *q):
            fp = fee_profiles()[p["profile"]]
            upd = {"status": OPEN, "entry_price": float(p["limit_price"]),
                   "entry_fee_usd": round(float(p["notional_usd"]) * fp.maker, 6), "filled_at_ms": now}
            self._set(p["position_id"], **upd)
            events = [{"position_id": p["position_id"], "event": "filled", "entry_price": upd["entry_price"]}]
            closing = self._step_open({**p, **upd}, quotes, now)
            if closing:
                events.append(closing)
            return events
        if now >= int(p["expires_at_ms"] or 0):
            self._set(p["position_id"], status=EXPIRED, closed_at_ms=now, exit_reason="таймаут лимитной заявки")
            return [{"position_id": p["position_id"], "event": "expired"}]
        return None

    def tick(self, quotes: dict, now_ms: int | None = None) -> dict:
        """Проверка лимитных заявок (исполнение или таймаут) и открытых позиций (ликвидация, стоп, цель).
        Затем обновляет оценку счёта для Risk Manager. Без котировок по позиции — позиция не трогается."""
        now = self._now() if now_ms is None else now_ms
        events: list = []
        for p in self._all("WHERE status=?", (PENDING,)):
            ev = self._step_pending(p, quotes, now)
            if ev:
                events.extend(ev)
        for p in self._all("WHERE status=?", (OPEN,)):
            ev = self._step_open(p, quotes, now)
            if ev:
                events.append(ev)
        try:
            self.risk.refresh_mark(ACCOUNT, self._open_unrealized(quotes))
        except RK.RiskBlocked:
            pass                                   # оценка устареет сама: новые открытия на других счетах заблокируются
        return {"events": events}

    def close(self, position_id: str, quotes: dict, now_ms: int | None = None) -> dict:
        """Ручное закрытие открытой позиции по рынку (комиссия taker). Закрытие не проверяется лимитами."""
        now = self._now() if now_ms is None else now_ms
        rows = self._all("WHERE position_id=?", (position_id,))
        if not rows or rows[0]["status"] != OPEN:
            raise FuturesError("позиция не открыта")
        p = rows[0]
        q = _quote(quotes, p["symbol"])
        if q is None:
            raise FuturesError(f"нет котировки {p['symbol']}: закрыть сейчас нельзя, попробуйте позже")
        mark = q[0] if p["side"] == "long" else q[1]
        return self._close_row(p, mark, "вручную", maker=False, now=now)

    def cancel(self, position_id: str, now_ms: int | None = None) -> dict:
        """Отмена лимитной заявки, которая ещё не исполнилась. Комиссий нет."""
        now = self._now() if now_ms is None else now_ms
        rows = self._all("WHERE position_id=?", (position_id,))
        if not rows or rows[0]["status"] != PENDING:
            raise FuturesError("заявка не ожидает исполнения")
        self._set(position_id, status=CANCELLED, closed_at_ms=now, exit_reason="отменено владельцем")
        return {"position_id": position_id, "status": CANCELLED}

    # ------------------------------------------------------------------ экран и статистика
    def get(self, position_id: str) -> dict | None:
        rows = self._all("WHERE position_id=?", (position_id,))
        return rows[0] if rows else None

    def view(self, quotes: dict) -> dict:
        rows = self._all("ORDER BY created_at_ms DESC")
        open_, pend, closed, ended = [], [], [], []
        since = self._now() - ENDED_WINDOW_MS
        unreal, unmarked = 0.0, []
        for p in rows:
            item = public(p)
            if p["status"] == OPEN:
                v = self._valuate(p, quotes)
                if v is None:
                    unmarked.append(p["symbol"])
                    item.update(mark=None, unrealized_gross_usd=None, unrealized_net_usd=None, roi_pct=None)
                else:
                    unreal += v["unrealized_net_usd"]
                    item.update(v)
                open_.append(item)
            elif p["status"] == PENDING:
                pend.append(item)
            elif p["status"] == CLOSED:
                closed.append(item)
            elif p["status"] in (EXPIRED, CANCELLED) and int(p["closed_at_ms"] or 0) >= since:
                ended.append({**item, "reason": end_reason(p)})
        ended.sort(key=lambda x: -int(x["closed_at_ms"]))
        realized = self._realized_net()
        margin = self._margin_in_use()
        equity = self.capital + realized + unreal if not unmarked else None
        return {"account": {"capital_usd": self.capital, "margin_used_usd": round(margin, 2),
                            "free_margin_usd": round(self.capital - margin, 2),
                            "realized_net_usd": round(realized, 2),
                            "unrealized_net_usd": round(unreal, 2) if not unmarked else None,
                            "equity_usd": round(equity, 2) if equity is not None else None,
                            "unmarked": unmarked},
                "open": open_, "pending": pend, "closed": closed[:100], "ended": ended[:50]}

    def stats(self) -> dict:
        rows = self._all()
        closed = [r for r in rows if r["status"] == CLOSED]
        lim = [r for r in rows if r["entry_mode"] == "limit"]
        filled = sum(1 for r in lim if r["filled_at_ms"])
        expired = sum(1 for r in lim if r["status"] == EXPIRED)
        cancelled = sum(1 for r in lim if r["status"] == CANCELLED)
        pending = sum(1 for r in lim if r["status"] == PENDING)
        final = filled + expired + cancelled
        gross = sum(float(r["gross_pnl_usd"] or 0) for r in closed)
        net = sum(float(r["net_pnl_usd"] or 0) for r in closed)
        fees = sum(float(r["entry_fee_usd"] or 0) + float(r["exit_fee_usd"] or 0) for r in closed)
        return {"venue": VENUE, "closed": len(closed),
                "wins_net": sum(1 for r in closed if float(r["net_pnl_usd"] or 0) > 0),
                "gross_usd": round(gross, 2), "fees_usd": round(fees, 2), "net_usd": round(net, 2),
                "limit": {"orders": len(lim), "filled": filled, "expired": expired, "cancelled": cancelled,
                          "pending": pending,
                          "fill_rate_pct": round(filled / final * 100, 1) if final else None}}
