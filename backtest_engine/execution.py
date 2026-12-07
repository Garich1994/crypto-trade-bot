"""Модель исполнения (консервативные, документированные допущения).

Рыночная заявка (вход, стоп, выход по времени, принудительное закрытие):
  цена = эталон × (1 ± (½·спред + проскальзывание + влияние)), затем округление до шага цены В ХУДШУЮ сторону;
  эталон — open бара исполнения (или уровень стопа; при гэпе через стоп — open, он хуже стопа).
  влияние на цену = impact_bps_at_full · √(доля участия) — доля участия = сумма заявки / оборот ПОСЛЕДНЕГО
  ИЗВЕСТНОГО бара (оборот бара исполнения в момент решения ещё неизвестен — без заглядывания вперёд).
Лимитная заявка (тейк): исполняется, только если цена ПРОШЛА уровень (high > take при
  `limit_requires_trade_through`), по уровню тейка, округлённому вниз до шага; без спреда и проскальзывания.
Ликвидность: за один бар исполняется не больше `max_participation` оборота последнего известного бара;
  остаток входа отменяется (частичное исполнение), остаток выхода переносится на следующий бар по рынку.
Количество округляется вниз до шага; сумма меньше `min_notional` — отказ (для выхода «пыль» допускается и
  отмечается: иначе позиция осталась бы навсегда).
Комиссия — `fee_rate` от фактической суммы каждой стороны.
Задержка: заявка, поданная в момент T, исполняется на первом баре с open_time ≥ T + latency_ms. Если этот бар
  начался позже, чем через `max_order_age_bars` баров после T (пропуск данных), заявка отменяется как
  устаревшая — исполнение по цене, о которой стратегия ничего не знала, не моделируется.
"""
from __future__ import annotations

import math
from dataclasses import asdict, dataclass, replace

from backtest_engine.data import Instrument

EPS = 1e-12


@dataclass(frozen=True)
class ExecutionConfig:
    fee_rate: float = 0.001              # 0,1 % на сторону
    spread_bps: float = 10.0             # ПОЛНЫЙ спред, б.п.; рыночная сторона платит половину
    slippage_bps: float = 5.0            # базовое проскальзывание рыночной заявки
    impact_bps_at_full: float = 100.0    # влияние при участии 100 % оборота бара (масштаб √участия)
    max_participation: float = 0.05      # не больше 5 % оборота последнего известного бара за бар
    latency_ms: int = 0                  # задержка исполнения после решения
    max_order_age_bars: int = 2          # заявка старше — отменяется (пропуск данных)
    allow_unknown_volume: bool = False   # без данных об обороте — отказ (а не «бесконечная ликвидность»)
    limit_requires_trade_through: bool = True
    delist_haircut: float = 0.05         # дисконт к последней цене при принудительном закрытии делистинга

    def __post_init__(self):
        for k in ("fee_rate", "spread_bps", "slippage_bps", "impact_bps_at_full", "delist_haircut"):
            if getattr(self, k) < 0:
                raise ValueError(f"{k} не может быть отрицательным")
        if not 0 < self.max_participation <= 1:
            raise ValueError("max_participation в (0, 1]")
        if self.latency_ms < 0 or self.max_order_age_bars < 1:
            raise ValueError("latency_ms ≥ 0, max_order_age_bars ≥ 1")

    @property
    def half_spread(self) -> float:
        return self.spread_bps / 20_000.0

    @property
    def slip(self) -> float:
        return self.slippage_bps / 10_000.0

    def impact(self, participation: float) -> float:
        return self.impact_bps_at_full / 10_000.0 * math.sqrt(max(participation, 0.0))

    def with_(self, **kw) -> "ExecutionConfig":
        return replace(self, **kw)

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class Fill:
    symbol: str
    side: str                 # buy | sell
    qty: float
    price: float
    ref_price: float
    time: int
    fee: float
    spread_cost: float
    slippage_cost: float      # включая потери на округлении цены
    impact_cost: float
    participation: float
    partial: bool
    kind: str                 # market | limit
    unknown_volume: bool = False
    dust: bool = False

    @property
    def notional(self) -> float:
        return self.qty * self.price

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class Reject:
    reason: str               # NO_VOLUME_DATA | LIQUIDITY | MIN_NOTIONAL | STALE_ORDER | ...
    detail: str = ""


def round_qty(q: float, step: float) -> float:
    if step <= 0:
        return q
    return math.floor(q / step + 1e-9) * step


def round_price(p: float, tick: float, side: str) -> float:
    """Округление в худшую для нас сторону: покупка — вверх, продажа — вниз."""
    if tick <= 0:
        return p
    k = p / tick
    return (math.ceil(k - 1e-9) if side == "buy" else math.floor(k + 1e-9)) * tick


def _liquidity_cap(ref: float, qv_known: float, cfg: ExecutionConfig) -> tuple[float, bool] | Reject:
    if not (qv_known == qv_known) or qv_known <= 0:          # NaN или 0
        if cfg.allow_unknown_volume:
            return float("inf"), True
        return Reject("NO_VOLUME_DATA", "оборот неизвестен — ликвидность не оценить")
    return cfg.max_participation * qv_known / ref, False


def market_fill(side: str, ref: float, qty_req: float, qv_known: float, inst: Instrument, cfg: ExecutionConfig,
                t: int, *, exit_: bool = False) -> Fill | Reject:
    if ref <= 0 or qty_req <= 0:
        return Reject("BAD_ORDER", "цена и количество должны быть > 0")
    cap = _liquidity_cap(ref, qv_known, cfg)
    if isinstance(cap, Reject):
        return cap
    max_qty, unknown = cap
    qty = min(qty_req, max_qty)
    partial = qty < qty_req * (1 - 1e-9)
    qty = round_qty(qty, inst.step_size)
    if qty <= EPS and exit_ and qty_req <= max(inst.step_size, EPS) * (1 + 1e-9) and not partial:
        qty = qty_req                                       # остаток меньше шага: продаётся целиком как «пыль»
    if qty <= EPS:
        return Reject("LIQUIDITY", "доля участия в обороте не позволяет исполнить даже минимальный шаг")
    participation = 0.0 if unknown else qty * ref / qv_known
    impact = cfg.impact(participation)
    adj = cfg.half_spread + cfg.slip + impact
    raw = ref * (1 + adj) if side == "buy" else ref * (1 - adj)
    px = round_price(raw, inst.tick_size, side)
    if px <= 0:
        return Reject("BAD_PRICE", "цена после издержек ≤ 0")
    notional = qty * px
    dust = False
    if notional < inst.min_notional:
        if not exit_:
            return Reject("MIN_NOTIONAL", f"сумма {notional:.2f} < {inst.min_notional}")
        dust = True
    return Fill(inst.symbol, side, qty, px, ref, t, notional * cfg.fee_rate,
                qty * ref * cfg.half_spread, qty * ref * cfg.slip + qty * abs(px - raw), qty * ref * impact,
                participation, partial, "market", unknown, dust)


def limit_sell_fill(level: float, bar_high: float, qty_req: float, qv_known: float, inst: Instrument,
                    cfg: ExecutionConfig, t: int) -> Fill | Reject | None:
    """Тейк: None — уровень не достигнут (заявка остаётся)."""
    touched = bar_high > level if cfg.limit_requires_trade_through else bar_high >= level
    if not touched:
        return None
    cap = _liquidity_cap(level, qv_known, cfg)
    if isinstance(cap, Reject):
        return cap
    max_qty, unknown = cap
    qty = round_qty(min(qty_req, max_qty), inst.step_size)
    if qty <= EPS:
        return Reject("LIQUIDITY", "ликвидности недостаточно для исполнения тейка")
    partial = qty < qty_req * (1 - 1e-9)
    px = round_price(level, inst.tick_size, "sell")
    notional = qty * px
    return Fill(inst.symbol, "sell", qty, px, level, t, notional * cfg.fee_rate, 0.0, qty * (level - px), 0.0,
                0.0 if unknown else qty * level / qv_known, partial, "limit", unknown, notional < inst.min_notional)
