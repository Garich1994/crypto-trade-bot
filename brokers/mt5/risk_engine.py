"""Risk Engine v2 для экспериментальной торговли MT5 Demo. Конфигурация подтверждена владельцем 2026-12-09
(только MT5 Demo); в работающем отделе действует лишь после отдельной команды владельца (`mt5_trading.py
activate-risk-v2`). Alpaca и сервер этим модулем не затрагиваются.

Модель риска (валюта счёта USD):
* цена исполнения — ask для покупки, bid для продажи; расстояния до стопа и цели считаются от неё, поэтому спред входа
  уже внутри расстояния до стопа и отдельно НЕ добавляется (нет двойного учёта);
* риск сделки = (|исполнение − стоп| / tick_size × tick_value + комиссия за круг + запас на проскальзывание стопа)
  × объём; запас = N текущих спредов (по умолчанию 1) — это не спред входа, а резерв на исполнение стопа хуже цены;
* стоп не гарантирует точный максимальный убыток: при разрыве цены, проскальзывании или недоступности сервера убыток
  может быть больше; фактический убыток учитывается в бюджете дня по времени исполнения сделки брокером;
* потолок риска сделки задаёт режим стратегии: эксперимент ≤ $25, подтверждённая ≤ $100; явный меньший уровень
  стратегии допустим, больший — нет; уровень никогда не повышается ради минимального лота: если минимальный лот
  рискованнее потолка — сделка пропускается (наблюдение только в Shadow Trading); Shadow заявок не отправляет;
* дневной бюджет: бюджет − убытки закрывающих сделок дня (прибыль бюджет не увеличивает) − риск открытых, частично
  исполненных и ожидающих позиций (если плавающий убыток больше риска до стопа — берётся он);
* все ограничения (бюджет, концентрация, ёмкость, частота, маржа, номинал/плечо) проверяются и резервируются в ОДНОЙ
  транзакции SQLite (BEGIN IMMEDIATE) — одновременные решения нескольких агентов не превышают ни одно из них;
* резерв неисполненного остатка снимается только по окончательному статусу заявки; неизвестный статус держит резерв.
"""
from __future__ import annotations

import math
import sqlite3
import time
from contextlib import closing
from dataclasses import asdict, dataclass, field
from decimal import ROUND_FLOOR, Decimal
from pathlib import Path

# Подтверждено владельцем 2026-12-09 для MT5 Demo — потолки, которые конфигурация не может превысить
OWNER_V2 = {"daily_risk_budget_usd": 10_000.0, "mode_caps": {"experimental": 25.0, "validated": 100.0},
            "min_rr": 2.0, "target_rr": 3.0, "max_leverage": 5.0, "max_margin_use": 0.30, "min_margin_level": 500.0,
            "currency_risk_cap_usd": 1_500.0, "group_risk_cap_usd": 1_000.0, "max_open_positions": 40,
            "max_orders_per_minute": 20, "max_data_age_s": 60.0}
EXEC_MODES = ("experimental", "validated")
ACTIVE = ("reserved", "partial", "committed")     # занимают бюджет
PENDING = ("reserved", "partial")                 # маржа/номинал ещё не (полностью) видны в снимке счёта
FINAL = ("released", "closed")
#: временные отказы: решение откладывается в пределах окна входа (не окончательный отказ по бару)
TRANSIENT = frozenset({"RATE", "STALE_QUOTE", "RISK_BOOK_UNAVAILABLE", "MARGIN_UNKNOWN"})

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


def _num(name: str, v, *, pos: bool = True, zero_ok: bool = False) -> float:
    """Число конечное; pos — строго > 0 (или ≥ 0 при zero_ok). bool, None, NaN, ±inf, строки — отказ."""
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        raise RiskRefused("BAD_INPUT", f"{name}: не число ({v!r})")
    x = float(v)
    if not math.isfinite(x):
        raise RiskRefused("BAD_INPUT", f"{name}: не конечное число ({v!r})")
    if pos and (x < 0 or (x == 0 and not zero_ok)):
        raise RiskRefused("BAD_INPUT", f"{name}: должно быть {'≥' if zero_ok else '>'} 0 ({v!r})")
    return x


@dataclass(frozen=True)
class RiskConfig:
    """Конфигурация v2. Любое значение может быть только строже утверждённого владельцем (OWNER_V2)."""
    daily_risk_budget_usd: float = OWNER_V2["daily_risk_budget_usd"]
    mode_caps: dict = field(default_factory=lambda: dict(OWNER_V2["mode_caps"]))
    min_rr: float = OWNER_V2["min_rr"]
    target_rr: float = OWNER_V2["target_rr"]
    require_sl: bool = True
    max_data_age_s: float = OWNER_V2["max_data_age_s"]
    max_leverage: float = OWNER_V2["max_leverage"]
    max_margin_use: float = OWNER_V2["max_margin_use"]
    min_margin_level: float = OWNER_V2["min_margin_level"]
    currency_risk_cap_usd: float = OWNER_V2["currency_risk_cap_usd"]
    group_risk_cap_usd: float = OWNER_V2["group_risk_cap_usd"]
    max_open_positions: int = OWNER_V2["max_open_positions"]
    max_orders_per_minute: int = OWNER_V2["max_orders_per_minute"]
    stop_slippage_spreads: float = 1.0

    def __post_init__(self):
        def chk(name, v, cap=None, floor=None):
            try:
                x = _num(name, v)
            except RiskRefused as e:
                raise ValueError(str(e)) from None
            if cap is not None and x > cap:
                raise ValueError(f"{name}={x} выше утверждённого владельцем {cap}")
            if floor is not None and x < floor:
                raise ValueError(f"{name}={x} ниже утверждённого владельцем {floor}")
        chk("daily_risk_budget_usd", self.daily_risk_budget_usd, OWNER_V2["daily_risk_budget_usd"])
        if not self.mode_caps or set(self.mode_caps) - set(EXEC_MODES):
            raise ValueError(f"режимы исполнения: только {EXEC_MODES} (Shadow заявок не отправляет)")
        for m, v in self.mode_caps.items():
            chk(f"mode_caps[{m}]", v, OWNER_V2["mode_caps"][m])
        chk("min_rr", self.min_rr, floor=OWNER_V2["min_rr"])
        chk("target_rr", self.target_rr, floor=self.min_rr)
        if self.require_sl is not True:
            raise ValueError("брокерский стоп обязателен")
        chk("max_data_age_s", self.max_data_age_s, OWNER_V2["max_data_age_s"])
        chk("max_leverage", self.max_leverage, OWNER_V2["max_leverage"])
        chk("max_margin_use", self.max_margin_use, OWNER_V2["max_margin_use"])
        chk("min_margin_level", self.min_margin_level, floor=OWNER_V2["min_margin_level"])
        chk("currency_risk_cap_usd", self.currency_risk_cap_usd, OWNER_V2["currency_risk_cap_usd"])
        chk("group_risk_cap_usd", self.group_risk_cap_usd, OWNER_V2["group_risk_cap_usd"])
        chk("max_open_positions", self.max_open_positions, OWNER_V2["max_open_positions"])
        chk("max_orders_per_minute", self.max_orders_per_minute, OWNER_V2["max_orders_per_minute"])
        try:
            _num("stop_slippage_spreads", self.stop_slippage_spreads, zero_ok=True)
        except RiskRefused as e:
            raise ValueError(str(e)) from None

    @property
    def effective_margin_fraction(self) -> float:
        """Фактический потолок занятой маржи: max_margin_use и min_margin_level действуют одновременно.
        Уровень маржи = средства / маржа ≥ 500 % ⇔ маржа ≤ 20 % средств — строже, чем 30 %."""
        return min(self.max_margin_use, 100.0 / self.min_margin_level)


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

    def validate(self) -> None:
        for k in ("point", "tick_size", "tick_value", "contract_size", "volume_min", "volume_step", "volume_max"):
            _num(f"{self.symbol}.{k}", getattr(self, k))
        _num(f"{self.symbol}.margin_per_lot", self.margin_per_lot, zero_ok=True)
        _num(f"{self.symbol}.commission_per_lot_side", self.commission_per_lot_side, zero_ok=True)
        if self.volume_max < self.volume_min:
            raise RiskRefused("BAD_INPUT", f"{self.symbol}: volume_max < volume_min")


@dataclass(frozen=True)
class Quote:
    bid: float
    ask: float
    age_s: float


@dataclass(frozen=True)
class Account:
    currency: str
    equity: float
    margin: float                 # занятая маржа по снимку брокера
    open_notional_usd: float      # суммарный номинал открытых позиций по снимку брокера
    ts_ms: int = 0                # время снимка: исполненное ПОСЛЕ него в снимок не вошло


@dataclass(frozen=True)
class TradeRequest:
    decision_id: str
    symbol: str
    side: str                     # buy | sell
    entry: float                  # ожидаемая цена; расчёт ведётся от цены исполнения (ask/bid)
    sl: float
    tp: float
    mode: str = "experimental"    # shadow | experimental | validated
    tier_usd: float | None = None # явный меньший уровень риска стратегии; больше потолка режима — нельзя


def tick_value_check(spec: SymbolSpec, account_ccy: str, conv_profit_to_account: float | None,
                     tol: float = 0.02) -> dict:
    """Проверка стоимости тика по спецификации: tick_value ≈ tick_size × contract × курс(валюта прибыли → счёт)."""
    if not (spec.tick_value > 0 and spec.tick_size > 0) or not math.isfinite(spec.tick_value):
        return {"ok": False, "why": "tick_value/tick_size ≤ 0 или не число"}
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


def risk_cap(cfg: RiskConfig, mode: str, tier_usd: float | None) -> float:
    """Потолок риска сделки: потолок режима или явный МЕНЬШИЙ уровень стратегии. Никогда не повышается."""
    if mode == "shadow":
        raise RiskRefused("SHADOW_NO_EXECUTION", "Shadow Trading не отправляет заявки брокеру")
    if mode not in cfg.mode_caps:
        raise RiskRefused("UNKNOWN_MODE", f"режим {mode!r} не допущен к исполнению")
    cap = float(cfg.mode_caps[mode])
    if tier_usd is not None:
        cap = min(cap, _num("tier_usd", tier_usd))
    return cap


def rr_pair(dist: float, reward: float, per_price: float, comm_lot: float, slip_lot: float) -> tuple[float, float]:
    """Gross R:R — по ценам (от цены исполнения, спред входа уже внутри). Net R:R — после ожидаемых издержек:
    (цель − комиссия) / (стоп + комиссия + запас на проскальзывание стопа)."""
    gross = reward / dist
    net = (reward * per_price - comm_lot) / (dist * per_price + comm_lot + slip_lot)
    return gross, net


def assess(cfg: RiskConfig, req: TradeRequest, spec: SymbolSpec, q: Quote, acct: Account) -> dict:
    """Оценка одной заявки без бюджета дня. Ограничения маржи и номинала здесь — предварительные; окончательная
    проверка всех ограничений и их резерв — в RiskBook.reserve в одной транзакции. RiskRefused — отказ с кодом."""
    if req.side not in ("buy", "sell"):
        raise RiskRefused("BAD_SIDE", "side: buy | sell")
    cap = risk_cap(cfg, req.mode, req.tier_usd)
    if acct.currency != "USD":
        raise RiskRefused("ACCOUNT_CCY", f"валюта счёта {acct.currency}: модель рассчитана на USD")
    spec.validate()
    equity = _num("equity", acct.equity)
    _num("margin", acct.margin, zero_ok=True)
    _num("open_notional_usd", acct.open_notional_usd, zero_ok=True)
    bid, ask, age = _num("bid", q.bid), _num("ask", q.ask), _num("quote_age_s", q.age_s, pos=False)
    if ask < bid:
        raise RiskRefused("BAD_INPUT", "ask < bid")
    if age > cfg.max_data_age_s or age < -5:
        raise RiskRefused("STALE_QUOTE", f"котировка старше {cfg.max_data_age_s:.0f} с ({age:.0f} с)")
    if req.sl in (None, 0, 0.0):
        raise RiskRefused("NO_SL", "брокерский стоп обязателен")
    _num("entry", req.entry)
    sl, tp = _num("sl", req.sl), _num("tp", req.tp)
    long_ = req.side == "buy"
    px = ask if long_ else bid                                        # цена исполнения
    if (long_ and not (sl < px < tp)) or (not long_ and not (tp < px < sl)):
        raise RiskRefused("BAD_LEVELS", "стоп и цель должны быть по разные стороны от цены исполнения")
    dist, reward = abs(px - sl), abs(tp - px)
    per_price = spec.tick_value / spec.tick_size                      # $ за единицу цены на 1 лот
    spread = ask - bid
    risk_lot = dist * per_price
    comm_lot = 2 * spec.commission_per_lot_side
    slip_lot = cfg.stop_slippage_spreads * spread * per_price
    gross, net = rr_pair(dist, reward, per_price, comm_lot, slip_lot)
    calc = {"exec_price": px, "gross_rr": round(gross, 3), "net_rr": round(net, 3),
            "risk_per_lot_usd": round(risk_lot, 2), "commission_per_lot_usd": round(comm_lot, 2),
            "slippage_reserve_per_lot_usd": round(slip_lot, 2),
            "spread_usd_per_lot_in_distance": round(spread * per_price, 2),
            "cap_usd": cap, "cost_in_r": round((comm_lot + slip_lot) / risk_lot, 4)}
    if gross + 1e-9 < cfg.min_rr:
        raise RiskRefused("RR_TOO_LOW", f"R:R {gross:.2f} < {cfg.min_rr} (net {net:.2f})", calc)
    full_lot = risk_lot + comm_lot + slip_lot
    minlot_risk = full_lot * spec.volume_min
    calc["minlot_risk_usd"] = round(minlot_risk, 2)
    if minlot_risk > cap + 1e-9:
        raise RiskRefused("MIN_LOT_ABOVE_RISK", f"минимальный лот {spec.volume_min} даёт риск ${minlot_risk:.2f} > "
                          f"потолка режима ${cap:.0f} — сделка пропускается (возможна только в Shadow Trading)", calc)
    vol = floor_volume(cap / full_lot, spec)
    if vol + 1e-12 < spec.volume_min:
        raise RiskRefused("MIN_LOT_ABOVE_RISK", "объём меньше минимального лота", calc)
    notional = px * per_price * vol                                   # номинал в валюте счёта
    margin = spec.margin_per_lot * vol
    lev_after = (acct.open_notional_usd + notional) / equity
    marg_after = acct.margin + margin
    if lev_after > cfg.max_leverage:
        raise RiskRefused("LEVERAGE", f"плечо после открытия {lev_after:.2f} > {cfg.max_leverage}", calc)
    if marg_after / equity > cfg.effective_margin_fraction:
        raise RiskRefused("MARGIN", f"маржа после открытия {100 * marg_after / equity:.1f}% средств > "
                          f"{100 * cfg.effective_margin_fraction:.0f}% (30 % и уровень 500 %)", calc)
    calc.update({"volume": vol, "risk_usd": round(full_lot * vol, 2), "risk_to_stop_usd": round(risk_lot * vol, 2),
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


def utc_day(ms: int) -> str:
    return time.strftime("%Y-%m-%d", time.gmtime(ms / 1000))


# ============================================================================================ бюджет дня
_SCHEMA = """
CREATE TABLE IF NOT EXISTS reservations(
  decision_id TEXT PRIMARY KEY, symbol TEXT, side TEXT, mode TEXT, grp TEXT, currencies TEXT,
  risk_usd REAL NOT NULL, reserved_risk_usd REAL NOT NULL, margin_usd REAL NOT NULL, notional_usd REAL NOT NULL,
  volume REAL, filled_volume REAL NOT NULL DEFAULT 0, status TEXT NOT NULL, created_ms INTEGER NOT NULL,
  updated_ms INTEGER NOT NULL, committed_ms INTEGER, note TEXT);
CREATE INDEX IF NOT EXISTS reservations_status ON reservations(status);
CREATE TABLE IF NOT EXISTS deals(deal_id TEXT PRIMARY KEY, decision_id TEXT, exec_ms INTEGER NOT NULL,
  day TEXT NOT NULL, net_usd REAL NOT NULL, recorded_ms INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS deals_day ON deals(day);
"""


class RiskBook:
    """Учёт бюджета риска: проверка и резерв ВСЕХ ограничений в одной транзакции BEGIN IMMEDIATE.
    Состояния резерва: reserved → partial (частичное исполнение, заявка не окончательна) → committed (окончательно
    исполнено) → closed; reserved/partial → released только по окончательному статусу без исполнения."""

    def __init__(self, path: str | Path, cfg: RiskConfig, clock=time.time):
        self.path, self.cfg, self.clock = str(path), cfg, clock
        with closing(self._con()) as c:
            c.executescript(_SCHEMA)

    def _con(self) -> sqlite3.Connection:
        c = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        c.execute("PRAGMA journal_mode=WAL")
        c.row_factory = sqlite3.Row
        return c

    def _now_ms(self) -> int:
        return int(self.clock() * 1000)

    def _tx(self, fn):
        c = self._con()
        try:
            c.execute("BEGIN IMMEDIATE")
            out = fn(c)
            c.execute("COMMIT")
            return out
        except Exception:
            if c.in_transaction:
                c.execute("ROLLBACK")
            raise
        finally:
            c.close()

    def _state(self, c, floating: dict | None, acct: Account | None = None) -> dict:
        floating = floating or {}
        rows = c.execute(f"SELECT * FROM reservations WHERE status IN ({','.join('?' * len(ACTIVE))})", ACTIVE).fetchall()
        open_risk, cur, grp, pend_margin, pend_notional = 0.0, {}, {}, 0.0, 0.0
        snap = acct.ts_ms if acct is not None else 0
        for r in rows:
            risk = max(float(r["risk_usd"]), max(0.0, -float(floating.get(r["decision_id"], 0.0))))
            open_risk += risk
            for ccy, sgn in _legs(r["currencies"]).items():
                cur[(ccy, sgn)] = cur.get((ccy, sgn), 0.0) + risk
            if r["grp"]:
                grp[(r["grp"], r["side"])] = grp.get((r["grp"], r["side"]), 0.0) + risk
            # ожидающие или исполненные после снимка счёта — их маржи и номинала в снимке брокера нет
            if r["status"] in PENDING or (r["committed_ms"] or 0) > snap:
                pend_margin += float(r["margin_usd"])
                pend_notional += float(r["notional_usd"])
        now = self._now_ms()
        losses = c.execute("SELECT COALESCE(SUM(CASE WHEN net_usd < 0 THEN -net_usd ELSE 0 END),0) FROM deals "
                           "WHERE day=?", (utc_day(now),)).fetchone()[0]
        recent = c.execute("SELECT COUNT(*) FROM reservations WHERE created_ms>=?", (now - 60_000,)).fetchone()[0]
        return {"budget": self.cfg.daily_risk_budget_usd, "losses_today": round(float(losses), 2),
                "open_risk": round(open_risk, 2), "positions": len(rows),
                "remaining": round(self.cfg.daily_risk_budget_usd - float(losses) - open_risk, 2),
                "pending_margin_usd": round(pend_margin, 2), "pending_notional_usd": round(pend_notional, 2),
                "by_currency": cur, "by_group": grp, "orders_last_minute": recent}

    def state(self, floating: dict | None = None) -> dict:
        with closing(self._con()) as c:
            s = self._state(c, floating)
        s["by_currency"] = {f"{k[0]}{'+' if k[1] > 0 else '-'}": round(v, 2) for k, v in s["by_currency"].items()}
        s["by_group"] = {f"{k[0]}:{k[1]}": round(v, 2) for k, v in s["by_group"].items()}
        return s

    def reservation(self, decision_id: str) -> dict | None:
        with closing(self._con()) as c:
            r = c.execute("SELECT * FROM reservations WHERE decision_id=?", (decision_id,)).fetchone()
        return dict(r) if r else None

    def active(self) -> list[dict]:
        with closing(self._con()) as c:
            return [dict(r) for r in c.execute(
                f"SELECT * FROM reservations WHERE status IN ({','.join('?' * len(ACTIVE))})", ACTIVE)]

    # ---- резерв
    def reserve(self, req: TradeRequest, calc: dict, acct: Account, floating: dict | None = None) -> dict:
        """Атомарно проверить бюджет, концентрацию, ёмкость, частоту, маржу и номинал (с учётом ожидающих резервов) —
        и записать резерв. Повтор того же decision_id возвращает прежний резерв без повторного списания."""
        cfg = self.cfg
        risk = _num("risk_usd", calc["risk_usd"])
        margin = _num("margin_usd", calc["margin_usd"], zero_ok=True)
        notional = _num("notional_usd", calc["notional_usd"])
        equity = _num("equity", acct.equity)

        def body(c):
            prev = c.execute("SELECT * FROM reservations WHERE decision_id=?", (req.decision_id,)).fetchone()
            if prev is not None:
                return {"status": "duplicate", "reservation": dict(prev)}
            s = self._state(c, floating, acct)
            marg_total = acct.margin + s["pending_margin_usd"] + margin
            notional_total = acct.open_notional_usd + s["pending_notional_usd"] + notional
            checks = [
                (s["positions"] + 1 > cfg.max_open_positions, "CAPACITY",
                 f"техническая ёмкость: уже {s['positions']} позиций/заявок (предел {cfg.max_open_positions})"),
                (s["orders_last_minute"] + 1 > cfg.max_orders_per_minute, "RATE",
                 f"частота: {s['orders_last_minute']} заявок за минуту (предел {cfg.max_orders_per_minute})"),
                (risk > s["remaining"] + 1e-9, "DAILY_BUDGET",
                 f"риск ${risk:.2f} > остатка дневного бюджета ${s['remaining']:.2f}"),
                (notional_total / equity > cfg.max_leverage + 1e-12, "LEVERAGE",
                 f"плечо с учётом ожидающих заявок {notional_total / equity:.2f} > {cfg.max_leverage}"),
                (marg_total / equity > cfg.effective_margin_fraction + 1e-12, "MARGIN",
                 f"маржа с учётом ожидающих заявок {100 * marg_total / equity:.1f}% средств > "
                 f"{100 * cfg.effective_margin_fraction:.0f}%"),
            ]
            for ccy, sgn in calc["currencies"].items():
                used = s["by_currency"].get((ccy, sgn), 0.0)
                checks.append((used + risk > cfg.currency_risk_cap_usd + 1e-9, "CURRENCY_CONCENTRATION",
                               f"риск по {ccy}{'+' if sgn > 0 else '−'} станет ${used + risk:.2f} > "
                               f"${cfg.currency_risk_cap_usd:.0f}"))
            if calc.get("group"):
                used = s["by_group"].get((calc["group"], req.side), 0.0)
                checks.append((used + risk > cfg.group_risk_cap_usd + 1e-9, "CORRELATION",
                               f"риск в одну сторону в группе {calc['group']} станет ${used + risk:.2f} > "
                               f"${cfg.group_risk_cap_usd:.0f}"))
            for bad, code, msg in checks:
                if bad:
                    raise RiskRefused(code, msg, {"state": {k: s[k] for k in (
                        "budget", "losses_today", "open_risk", "remaining", "positions")}})
            now = self._now_ms()
            legs = ",".join(f"{k}:{v}" for k, v in calc["currencies"].items())
            c.execute("INSERT INTO reservations(decision_id,symbol,side,mode,grp,currencies,risk_usd,reserved_risk_usd,"
                      "margin_usd,notional_usd,volume,status,created_ms,updated_ms) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                      (req.decision_id, req.symbol, req.side, req.mode, calc.get("group"), legs, risk, risk, margin,
                       notional, calc.get("volume"), "reserved", now, now))
            return {"status": "reserved", "risk_usd": risk, "remaining_after": round(s["remaining"] - risk, 2)}
        return self._tx(body)

    # ---- исполнение
    def fill(self, decision_id: str, *, filled_volume: float, filled_risk_usd: float, filled_margin_usd: float,
             filled_notional_usd: float, final: bool) -> str:
        """Исполнение заявки по данным брокера. final=False (частично, заявка ещё может исполниться) — резерв остатка
        НЕ снимается. final=True — резерв = фактически исполненному; без исполнения — released."""
        fv = _num("filled_volume", filled_volume, zero_ok=True)
        fr = _num("filled_risk_usd", filled_risk_usd, zero_ok=True)
        fm = _num("filled_margin_usd", filled_margin_usd, zero_ok=True)
        fn_ = _num("filled_notional_usd", filled_notional_usd, zero_ok=True)

        def body(c):
            r = self._row(c, decision_id)
            if r["status"] in FINAL or (r["status"] == "committed" and not final):
                return r["status"]
            now = self._now_ms()
            if final:
                st = "committed" if fv > 0 else "released"
                c.execute("UPDATE reservations SET status=?, risk_usd=?, margin_usd=?, notional_usd=?, filled_volume=?, "
                          "updated_ms=?, committed_ms=? WHERE decision_id=?",
                          (st, fr, fm, fn_, fv, now, now if fv > 0 else None, decision_id))
                return st
            c.execute("UPDATE reservations SET status='partial', risk_usd=MAX(reserved_risk_usd, ?), filled_volume=?, "
                      "updated_ms=? WHERE decision_id=?", (fr, fv, now, decision_id))
            return "partial"
        return self._tx(body)

    def release(self, decision_id: str, reason: str) -> str:
        """Окончательный отказ/отмена без исполнения — ТОЛЬКО по подтверждённому статусу брокера."""
        def body(c):
            r = self._row(c, decision_id)
            if r["status"] in FINAL:
                return r["status"]
            if float(r["filled_volume"] or 0) > 0:
                raise RiskRefused("HAS_FILL", "есть исполненный объём — используйте fill(final=True)")
            c.execute("UPDATE reservations SET status='released', note=?, updated_ms=? WHERE decision_id=?",
                      (reason, self._now_ms(), decision_id))
            return "released"
        return self._tx(body)

    def amend_stop(self, decision_id: str, new_risk_usd: float, floating: dict | None = None) -> dict:
        """Изменение стопа. Риск уменьшается — сразу. Увеличение — только если хватает бюджета (атомарно); иначе
        RiskRefused, и вызывающий сохраняет прежний стоп у брокера."""
        nr = _num("new_risk_usd", new_risk_usd, zero_ok=True)

        def body(c):
            r = self._row(c, decision_id)
            if r["status"] not in ("partial", "committed"):
                raise RiskRefused("NOT_OPEN", f"резерв в состоянии {r['status']}")
            delta = nr - float(r["risk_usd"])
            if delta > 1e-9:
                s = self._state(c, floating)
                if delta > s["remaining"] + 1e-9:
                    raise RiskRefused("DAILY_BUDGET", f"расширение стопа +${delta:.2f} > остатка ${s['remaining']:.2f}")
            c.execute("UPDATE reservations SET risk_usd=?, updated_ms=? WHERE decision_id=?",
                      (nr, self._now_ms(), decision_id))
            return {"risk_usd": nr, "delta": round(delta, 2)}
        return self._tx(body)

    def record_deal(self, decision_id: str, deal_id: str, net_usd: float, exec_ms: int, *, closed: bool,
                    remaining_risk_usd: float | None = None, remaining_margin_usd: float | None = None,
                    remaining_notional_usd: float | None = None) -> bool:
        """Закрывающая сделка брокера (полная или частичная). Убыток относится к дню ИСПОЛНЕНИЯ (exec_ms), не ко
        времени записи; повтор той же сделки игнорируется. Частичное закрытие уменьшает риск, маржу, номинал."""
        net = _num("net_usd", net_usd, pos=False)
        ex = int(_num("exec_ms", exec_ms))

        def body(c):
            new = c.execute("INSERT OR IGNORE INTO deals VALUES(?,?,?,?,?,?)",
                            (str(deal_id), decision_id, ex, utc_day(ex), net, self._now_ms())).rowcount == 1
            r = c.execute("SELECT * FROM reservations WHERE decision_id=?", (decision_id,)).fetchone()
            if r is None or r["status"] in FINAL:
                return new
            if closed:
                c.execute("UPDATE reservations SET status='closed', updated_ms=? WHERE decision_id=?",
                          (self._now_ms(), decision_id))
            elif remaining_risk_usd is not None:
                c.execute("UPDATE reservations SET risk_usd=?, margin_usd=COALESCE(?,margin_usd), "
                          "notional_usd=COALESCE(?,notional_usd), updated_ms=? WHERE decision_id=?",
                          (_num("remaining_risk_usd", remaining_risk_usd, zero_ok=True), remaining_margin_usd,
                           remaining_notional_usd, self._now_ms(), decision_id))
            return new
        return self._tx(body)

    def adopt(self, decision_id: str, *, symbol: str, side: str, mode: str, currencies: dict, risk_usd: float,
              margin_usd: float, notional_usd: float, volume: float) -> bool:
        """Восстановление: открытая у брокера позиция отдела без резерва (миграция с v1, перезапуск, потеря базы) —
        записывается как committed по фактическим данным брокера. Лимиты при этом не проверяются: позиция уже есть."""
        def body(c):
            if c.execute("SELECT 1 FROM reservations WHERE decision_id=?", (decision_id,)).fetchone():
                return False
            now = self._now_ms()
            legs = ",".join(f"{k}:{v}" for k, v in currencies.items())
            r = _num("risk_usd", risk_usd, zero_ok=True)
            c.execute("INSERT INTO reservations(decision_id,symbol,side,mode,grp,currencies,risk_usd,reserved_risk_usd,"
                      "margin_usd,notional_usd,volume,filled_volume,status,created_ms,updated_ms,committed_ms,note) "
                      "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                      (decision_id, symbol, side, mode, group_of(symbol), legs, r, r,
                       _num("margin_usd", margin_usd, zero_ok=True), _num("notional_usd", notional_usd, zero_ok=True),
                       volume, volume, "committed", now, now, 0, "adopted from broker"))
            return True
        return self._tx(body)

    @staticmethod
    def _row(c, decision_id: str):
        r = c.execute("SELECT * FROM reservations WHERE decision_id=?", (decision_id,)).fetchone()
        if r is None:
            raise KeyError(decision_id)
        return r


def _legs(s: str | None) -> dict:
    out = {}
    for part in (s or "").split(","):
        if ":" in part:
            k, v = part.split(":")
            out[k] = int(v)
    return out


def config_dict(cfg: RiskConfig) -> dict:
    d = asdict(cfg)
    d["effective_margin_fraction"] = cfg.effective_margin_fraction
    return d
