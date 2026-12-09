"""Risk Engine v2 для экспериментальной торговли MT5 (P1). Модуль НЕ подключён к работающему отделу: подключение —
только после проверки и отдельного подтверждения владельца (docs/OWNER_CONFIRM_MT5_RISK_V2.md).

Модель риска (в валюте счёта, USD):
* риск сделки = |вход − стоп| / tick_size × tick_value × объём + издержки (спред, комиссия за круг) + запас на
  проскальзывание стопа. Стоп брокера ограничивает убыток только при непрерывной цене: при разрыве (выходные, новости),
  проскальзывании или недоступности сервера фактический убыток может быть больше — запас это не устраняет;
* размер позиции — от уровня риска ($10 / $25 / $50 / $100), а не от номинала; номинал, маржа и плечо проверяются
  отдельно как ограничения экспозиции;
* дневной бюджет: бюджет − убытки закрытых сегодня сделок (прибыль бюджет НЕ увеличивает) − риск открытых и ожидающих
  исполнения позиций (если плавающий убыток больше риска до стопа — берётся он) − уже зарезервированное;
* резерв бюджета атомарен (SQLite BEGIN IMMEDIATE): одновременные решения нескольких агентов не превышают бюджет;
  повтор того же решения (decision_id) идемпотентен; резерв заявки с неизвестным статусом не снимается до сверки.
"""
from __future__ import annotations

import calendar
import sqlite3
import time
from dataclasses import dataclass, field, asdict
from decimal import Decimal, ROUND_FLOOR
from pathlib import Path

RISK_TIERS = (10.0, 25.0, 50.0, 100.0)
ACTIVE = ("reserved", "committed")          # занимают бюджет
FINAL = ("released", "closed")

# группы совместного риска (корреляция/концентрация): одинаковое направление в группе суммируется
CORR_GROUPS = {
    "usd_bloc_antipodean": {"AUDUSD", "NZDUSD"},
    "eur_gbp_usd": {"EURUSD", "GBPUSD"},
    "jpy_crosses": {"EURJPY", "GBPJPY"},
    "usd_chf_cad": {"USDCHF", "USDCAD"},
    "precious": {"XAUUSD", "XAGUSD", "XPTUSD", "XPDUSD"},
}


class RiskRefused(Exception):
    def __init__(self, code: str, msg: str, detail: dict | None = None):
        super().__init__(msg)
        self.code, self.detail = code, detail or {}


@dataclass(frozen=True)
class RiskConfig:
    """Целевая конфигурация владельца (уточнение 2026-12-09). Ни одно значение не применяется к работающему отделу
    автоматически. `max_trade_risk_usd` — риск до стопа, НЕ номинал позиции."""
    daily_risk_budget_usd: float = 10_000.0
    max_trade_risk_usd: float = 100.0
    tiers: tuple = RISK_TIERS
    tier_by_mode: dict = field(default_factory=lambda: {"shadow": 0.0, "experimental": 25.0, "validated": 100.0})
    min_rr: float = 2.0
    target_rr: float = 3.0
    require_sl: bool = True
    max_data_age_s: float = 60.0
    # экспозиция (номинал/маржа/плечо) — ограничения, не способ задать размер
    max_leverage: float = 5.0                 # суммарный номинал / средства
    max_margin_use: float = 0.30              # занятая маржа после открытия / средства
    min_margin_level: float = 500.0           # % после открытия
    # концентрация
    currency_risk_cap_usd: float = 1_500.0    # риск, приходящийся на одну валюту в одну сторону
    group_risk_cap_usd: float = 1_000.0       # риск в одну сторону внутри группы корреляции
    # техническая ёмкость (не дневной лимит сделок)
    max_open_positions: int = 40
    max_orders_per_minute: int = 20
    stop_slippage_spreads: float = 1.0        # запас на проскальзывание стопа: N текущих спредов

    def __post_init__(self):
        if self.max_trade_risk_usd > 100.0:
            raise ValueError("риск на сделку выше $100 не утверждён владельцем")
        if self.daily_risk_budget_usd > 10_000.0:
            raise ValueError("дневной бюджет риска выше $10 000 не утверждён владельцем")
        if self.min_rr < 2.0:
            raise ValueError("минимальный R:R 1:2")
        if not self.require_sl:
            raise ValueError("брокерский стоп обязателен")


@dataclass(frozen=True)
class SymbolSpec:
    symbol: str
    point: float
    tick_size: float
    tick_value: float            # в валюте счёта за 1 лот (MT5: trade_tick_value)
    contract_size: float
    volume_min: float
    volume_step: float
    volume_max: float
    currency_base: str
    currency_profit: str
    margin_per_lot: float        # order_calc_margin на 1 лот, валюта счёта
    commission_per_lot_side: float = 0.0

    @classmethod
    def from_mt5(cls, info, margin_per_lot: float, commission_per_lot_side: float = 0.0) -> "SymbolSpec":
        g = (lambda k: info[k]) if isinstance(info, dict) else (lambda k: getattr(info, k))
        return cls(g("name"), float(g("point")), float(g("trade_tick_size")), float(g("trade_tick_value")),
                   float(g("trade_contract_size")), float(g("volume_min")), float(g("volume_step")),
                   float(g("volume_max")), str(g("currency_base")), str(g("currency_profit")), float(margin_per_lot),
                   commission_per_lot_side)


@dataclass(frozen=True)
class Quote:
    bid: float
    ask: float
    age_s: float


@dataclass(frozen=True)
class Account:
    currency: str
    equity: float
    margin: float                 # занятая маржа
    open_notional_usd: float      # суммарный номинал открытых позиций


@dataclass(frozen=True)
class TradeRequest:
    decision_id: str
    symbol: str
    side: str                     # buy | sell
    entry: float
    sl: float
    tp: float
    mode: str = "experimental"    # shadow | experimental | validated
    tier_usd: float | None = None # явный уровень риска стратегии ($10/$25/$50/$100); None — по режиму


def tick_value_check(spec: SymbolSpec, account_ccy: str, conv_profit_to_account: float | None,
                     tol: float = 0.02) -> dict:
    """Проверка стоимости тика по спецификации: tick_value ≈ tick_size × contract × курс(валюта прибыли → счёт).
    Для валюты прибыли = валюте счёта курс 1. Без курса для кросса — проверка невозможна (ok=None)."""
    if spec.tick_value <= 0 or spec.tick_size <= 0:
        return {"ok": False, "why": "tick_value/tick_size ≤ 0"}
    conv = 1.0 if spec.currency_profit == account_ccy else conv_profit_to_account
    if conv is None:
        return {"ok": None, "why": f"нет курса {spec.currency_profit}→{account_ccy} для независимой проверки"}
    expect = spec.tick_size * spec.contract_size * conv
    dev = abs(spec.tick_value - expect) / expect
    return {"ok": dev <= tol, "expected": expect, "actual": spec.tick_value, "deviation": round(dev, 5)}


def floor_volume(v: float, spec: SymbolSpec) -> float:
    """Объём вниз к шагу (Decimal — без ошибок двоичной арифметики), не выше volume_max."""
    step = Decimal(str(spec.volume_step))
    q = (Decimal(str(v)) / step).to_integral_value(rounding=ROUND_FLOOR) * step
    q = min(q, Decimal(str(spec.volume_max)))
    return float(q)


def tier_for(cfg: RiskConfig, req: TradeRequest, minlot_risk_usd: float) -> float | None:
    """Уровень риска сделки: явный уровень стратегии или уровень режима; если минимальный лот рискованнее — ближайший
    больший уровень, но не выше max_trade_risk_usd. None — минимальный лот превышает допустимый риск (сделка
    пропускается; её можно наблюдать в Shadow Trading)."""
    base = req.tier_usd if req.tier_usd is not None else cfg.tier_by_mode.get(req.mode, 0.0)
    if base <= 0:
        return None
    for t in cfg.tiers:
        if t >= base and t >= minlot_risk_usd and t <= cfg.max_trade_risk_usd:
            return t
    return None


def assess(cfg: RiskConfig, req: TradeRequest, spec: SymbolSpec, q: Quote, acct: Account) -> dict:
    """Чистая оценка одной заявки без учёта бюджета дня (бюджет — в RiskBook.reserve). RiskRefused — отказ с кодом."""
    if req.side not in ("buy", "sell"):
        raise RiskRefused("BAD_SIDE", "side: buy | sell")
    if acct.currency != "USD":
        raise RiskRefused("ACCOUNT_CCY", f"валюта счёта {acct.currency}: модель рассчитана на USD")
    if q.age_s > cfg.max_data_age_s or q.age_s < -5:
        raise RiskRefused("STALE_QUOTE", f"котировка старше {cfg.max_data_age_s:.0f} с ({q.age_s:.0f} с)")
    if not req.sl:
        raise RiskRefused("NO_SL", "брокерский стоп обязателен")
    long_ = req.side == "buy"
    if (long_ and not (req.sl < req.entry < req.tp)) or (not long_ and not (req.tp < req.entry < req.sl)):
        raise RiskRefused("BAD_LEVELS", "стоп и цель должны быть по разные стороны от входа")
    dist, reward = abs(req.entry - req.sl), abs(req.tp - req.entry)
    rr = reward / dist
    if rr + 1e-9 < cfg.min_rr:
        raise RiskRefused("RR_TOO_LOW", f"R:R {rr:.2f} < {cfg.min_rr}")
    per_price = spec.tick_value / spec.tick_size                      # $ за единицу цены на 1 лот
    spread = max(0.0, q.ask - q.bid)
    risk_lot = dist * per_price
    cost_lot = spread * per_price + 2 * spec.commission_per_lot_side  # спред за круг + комиссия вход/выход
    slip_lot = cfg.stop_slippage_spreads * spread * per_price
    full_lot = risk_lot + cost_lot + slip_lot
    minlot_risk = full_lot * spec.volume_min
    tier = tier_for(cfg, req, minlot_risk)
    calc = {"rr": round(rr, 3), "risk_per_lot_usd": round(risk_lot, 2), "cost_per_lot_usd": round(cost_lot, 2),
            "slippage_reserve_per_lot_usd": round(slip_lot, 2), "minlot_risk_usd": round(minlot_risk, 2),
            "tier_usd": tier, "cost_in_r": round(cost_lot / risk_lot, 4)}
    if tier is None:
        raise RiskRefused("MIN_LOT_ABOVE_RISK", f"минимальный лот {spec.volume_min} даёт риск ${minlot_risk:.2f} > "
                          f"допустимого — сделка пропускается (возможна только в Shadow Trading)", calc)
    vol = floor_volume(tier / full_lot, spec)
    if vol + 1e-12 < spec.volume_min:
        raise RiskRefused("MIN_LOT_ABOVE_RISK", "объём меньше минимального лота", calc)
    notional = req.entry * per_price * vol            # номинал в валюте счёта (tick_value уже пересчитан брокером)
    margin = spec.margin_per_lot * vol
    lev_after = (acct.open_notional_usd + notional) / acct.equity
    marg_after = acct.margin + margin
    if lev_after > cfg.max_leverage:
        raise RiskRefused("LEVERAGE", f"плечо после открытия {lev_after:.2f} > {cfg.max_leverage}", calc)
    if marg_after / acct.equity > cfg.max_margin_use:
        raise RiskRefused("MARGIN_USE", f"маржа после открытия {100 * marg_after / acct.equity:.1f}% средств > "
                          f"{100 * cfg.max_margin_use:.0f}%", calc)
    if marg_after > 0 and 100 * acct.equity / marg_after < cfg.min_margin_level:
        raise RiskRefused("MARGIN_LEVEL", "уровень маржи после открытия ниже допустимого", calc)
    risk_usd = round(full_lot * vol, 2)
    calc.update({"volume": vol, "risk_usd": risk_usd, "risk_to_stop_usd": round(risk_lot * vol, 2),
                 "notional_usd": round(notional, 2), "margin_usd": round(margin, 2),
                 "leverage_after": round(lev_after, 4), "currencies": currency_legs(spec, req.side),
                 "group": group_of(req.symbol)})
    return calc


def currency_legs(spec: SymbolSpec, side: str) -> dict:
    """Направление по валютам: покупка EURUSD = +EUR, −USD (металлы: XAU как базовая «валюта»)."""
    s = 1 if side == "buy" else -1
    return {spec.currency_base: s, spec.currency_profit: -s}


def group_of(symbol: str) -> str | None:
    for g, members in CORR_GROUPS.items():
        if symbol in members:
            return g
    return None


# ============================================================================================ бюджет дня
_SCHEMA = """
CREATE TABLE IF NOT EXISTS reservations(
  decision_id TEXT PRIMARY KEY, symbol TEXT, side TEXT, mode TEXT, grp TEXT, currencies TEXT,
  risk_usd REAL NOT NULL, status TEXT NOT NULL, created_ms INTEGER NOT NULL, updated_ms INTEGER NOT NULL,
  net_usd REAL, note TEXT);
CREATE INDEX IF NOT EXISTS reservations_status ON reservations(status);
CREATE TABLE IF NOT EXISTS day_losses(day TEXT, decision_id TEXT, loss_usd REAL NOT NULL, ts_ms INTEGER NOT NULL,
  PRIMARY KEY(day, decision_id));
"""


class RiskBook:
    """Учёт бюджета риска с атомарным резервированием (одна транзакция BEGIN IMMEDIATE на проверку и запись)."""

    def __init__(self, path: str | Path, cfg: RiskConfig, clock=time.time):
        self.path, self.cfg, self.clock = str(path), cfg, clock
        with self._con() as c:
            c.executescript(_SCHEMA)

    def _con(self) -> sqlite3.Connection:
        c = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        c.execute("PRAGMA journal_mode=WAL")
        c.row_factory = sqlite3.Row
        return c

    def _day(self) -> str:
        return time.strftime("%Y-%m-%d", time.gmtime(self.clock()))

    def _state(self, c, floating: dict | None) -> dict:
        floating = floating or {}
        rows = c.execute(f"SELECT * FROM reservations WHERE status IN ({','.join('?' * len(ACTIVE))})", ACTIVE).fetchall()
        open_risk, cur, grp = 0.0, {}, {}
        for r in rows:
            risk = max(float(r["risk_usd"]), max(0.0, -float(floating.get(r["decision_id"], 0.0))))
            open_risk += risk
            for ccy, sgn in _legs(r["currencies"]).items():
                cur[(ccy, sgn)] = cur.get((ccy, sgn), 0.0) + risk
            if r["grp"]:
                k = (r["grp"], r["side"])
                grp[k] = grp.get(k, 0.0) + risk
        losses = c.execute("SELECT COALESCE(SUM(loss_usd),0) FROM day_losses WHERE day=?", (self._day(),)).fetchone()[0]
        now_ms = int(self.clock() * 1000)
        recent = c.execute("SELECT COUNT(*) FROM reservations WHERE created_ms>=?", (now_ms - 60_000,)).fetchone()[0]
        return {"budget": self.cfg.daily_risk_budget_usd, "losses_today": round(float(losses), 2),
                "open_risk": round(open_risk, 2), "positions": len(rows),
                "remaining": round(self.cfg.daily_risk_budget_usd - float(losses) - open_risk, 2),
                "by_currency": cur, "by_group": grp, "orders_last_minute": recent}

    def state(self, floating: dict | None = None) -> dict:
        with self._con() as c:
            s = self._state(c, floating)
        s["by_currency"] = {f"{k[0]}{'+' if k[1] > 0 else '-'}": round(v, 2) for k, v in s["by_currency"].items()}
        s["by_group"] = {f"{k[0]}:{k[1]}": round(v, 2) for k, v in s["by_group"].items()}
        return s

    def reserve(self, req: TradeRequest, calc: dict, floating: dict | None = None) -> dict:
        """Атомарно: проверить остаток бюджета, концентрацию, ёмкость и частоту — и записать резерв. Повтор того же
        decision_id возвращает прежний резерв без повторного списания."""
        c = self._con()
        try:
            c.execute("BEGIN IMMEDIATE")
            prev = c.execute("SELECT * FROM reservations WHERE decision_id=?", (req.decision_id,)).fetchone()
            if prev is not None:
                c.execute("COMMIT")
                return {"status": "duplicate", "reservation": dict(prev)}
            s = self._state(c, floating)
            risk = float(calc["risk_usd"])
            cfg = self.cfg
            checks = [
                (s["positions"] + 1 > cfg.max_open_positions, "CAPACITY",
                 f"техническая ёмкость: уже {s['positions']} позиций/заявок (предел {cfg.max_open_positions})"),
                (s["orders_last_minute"] + 1 > cfg.max_orders_per_minute, "RATE",
                 f"частота: {s['orders_last_minute']} заявок за минуту (предел {cfg.max_orders_per_minute})"),
                (risk > s["remaining"] + 1e-9, "DAILY_BUDGET",
                 f"риск ${risk:.2f} > остатка дневного бюджета ${s['remaining']:.2f}"),
            ]
            for ccy, sgn in calc["currencies"].items():
                used = s["by_currency"].get((ccy, sgn), 0.0)
                checks.append((used + risk > cfg.currency_risk_cap_usd, "CURRENCY_CONCENTRATION",
                               f"риск по {ccy}{'+' if sgn > 0 else '−'} станет ${used + risk:.2f} > "
                               f"${cfg.currency_risk_cap_usd:.0f}"))
            if calc.get("group"):
                used = s["by_group"].get((calc["group"], req.side), 0.0)
                checks.append((used + risk > cfg.group_risk_cap_usd, "CORRELATION",
                               f"риск в одну сторону в группе {calc['group']} станет ${used + risk:.2f} > "
                               f"${cfg.group_risk_cap_usd:.0f}"))
            for bad, code, msg in checks:
                if bad:
                    c.execute("ROLLBACK")
                    raise RiskRefused(code, msg, {"state": {k: s[k] for k in ("budget", "losses_today", "open_risk",
                                                                              "remaining", "positions")}})
            now = int(self.clock() * 1000)
            legs = ",".join(f"{k}:{v}" for k, v in calc["currencies"].items())
            c.execute("INSERT INTO reservations(decision_id,symbol,side,mode,grp,currencies,risk_usd,status,created_ms,"
                      "updated_ms) VALUES(?,?,?,?,?,?,?,?,?,?)", (req.decision_id, req.symbol, req.side, req.mode,
                                                                calc.get("group"), legs, risk, "reserved", now, now))
            c.execute("COMMIT")
            return {"status": "reserved", "risk_usd": risk, "remaining_after": round(s["remaining"] - risk, 2)}
        except Exception:
            if c.in_transaction:
                c.execute("ROLLBACK")
            raise
        finally:
            c.close()

    def _set(self, decision_id: str, status: str, *, risk: float | None = None, net: float | None = None,
             note: str | None = None) -> None:
        c = self._con()
        try:
            c.execute("BEGIN IMMEDIATE")
            row = c.execute("SELECT status FROM reservations WHERE decision_id=?", (decision_id,)).fetchone()
            if row is None:
                raise KeyError(decision_id)
            if row["status"] in FINAL:
                c.execute("COMMIT")
                return
            c.execute("UPDATE reservations SET status=?, risk_usd=COALESCE(?,risk_usd), net_usd=?, note=?, updated_ms=? "
                      "WHERE decision_id=?", (status, risk, net, note, int(self.clock() * 1000), decision_id))
            if status == "closed" and net is not None and net < 0:
                c.execute("INSERT OR REPLACE INTO day_losses VALUES(?,?,?,?)",
                          (self._day(), decision_id, -float(net), int(self.clock() * 1000)))
            c.execute("COMMIT")
        except Exception:
            if c.in_transaction:
                c.execute("ROLLBACK")
            raise
        finally:
            c.close()

    def commit(self, decision_id: str, actual_risk_usd: float) -> None:
        """Заявка исполнена (в т.ч. частично): резерв = фактический риск по исполненному объёму и фактическому стопу."""
        self._set(decision_id, "committed", risk=float(actual_risk_usd))

    def release(self, decision_id: str, reason: str) -> None:
        """Заявка отклонена брокером/не исполнена — по ПОДТВЕРЖДЁННОМУ статусу. Неизвестный статус резерв не снимает."""
        self._set(decision_id, "released", note=reason)

    def close(self, decision_id: str, net_usd: float) -> None:
        """Позиция закрыта: убыток (с издержками) уменьшает бюджет дня; прибыль бюджет не увеличивает."""
        self._set(decision_id, "closed", net=float(net_usd))


def _legs(s: str | None) -> dict:
    out = {}
    for part in (s or "").split(","):
        if ":" in part:
            k, v = part.split(":")
            out[k] = int(v)
    return out


def day_start_ms(ts: float) -> int:
    return calendar.timegm(time.gmtime(ts)[:3] + (0, 0, 0)) * 1000


def config_dict(cfg: RiskConfig) -> dict:
    return asdict(cfg)
