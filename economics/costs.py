"""Модель торговых издержек: комиссия по тарифу, половина спреда, проскальзывание — с явным разделением
источника рыночных данных, площадки предполагаемого исполнения, уровня тарифа и ликвидности.

`kind`:
- "hypothetical" — расчёт для модели или исследования (у владельца нет реальных сделок);
- "simulated"    — исполнение виртуального счёта (стакан и котировка Gemini, комиссия по тарифу);
- "real"         — только для сделок, подтверждённых площадкой. В этой системе реальных сделок нет, поэтому
                   функции модуля "real" не создают никогда.
"""
from __future__ import annotations

import math
from dataclasses import asdict, dataclass

from economics.fees import FeeSchedule, FeeTier, schedule

KINDS = ("hypothetical", "simulated")


@dataclass(frozen=True)
class Venue:
    exchange: str
    tier: FeeTier
    tier_basis: str
    schedule_url: str
    checked_on: str

    @classmethod
    def of(cls, exchange: str = "gemini", *, volume_30d_usd: float | None = None, balance_usd: float | None = None,
           confirmed_by_owner: bool = False, allow_unverified: bool = False) -> "Venue":
        s: FeeSchedule = schedule(exchange, allow_unverified=allow_unverified)
        tier = s.tier_for(volume_30d_usd, balance_usd, confirmed_by_owner=confirmed_by_owner)
        basis = ("уровень по обороту, подтверждённому владельцем" if confirmed_by_owner and volume_30d_usd is not None
                 else "базовый уровень ($0): оборот владельца не подтверждён — льгота не присваивается")
        return cls(exchange, tier, basis, s.url, s.checked_on)

    def rate(self, liquidity: str) -> float:
        if liquidity not in ("maker", "taker"):
            raise ValueError("ликвидность: maker или taker")
        return self.tier.maker if liquidity == "maker" else self.tier.taker


@dataclass(frozen=True)
class CostBreakdown:
    kind: str
    data_source: str
    venue: str
    tier: dict
    tier_basis: str
    liquidity: str
    notional_usd: float
    fee_usd: float
    spread_usd: float
    slippage_usd: float
    total_usd: float
    total_bps: float
    assumptions: tuple

    def to_dict(self) -> dict:
        d = asdict(self)
        d["assumptions"] = list(self.assumptions)
        return d


def _chk(name: str, v: float, lo: float = 0.0) -> float:
    v = float(v)
    if not math.isfinite(v) or v < lo:
        raise ValueError(f"{name}: нужно конечное число ≥ {lo}")
    return v


def trade_cost(notional_usd: float, *, venue: Venue, liquidity: str = "taker", spread_bps: float = 0.0,
               slippage_bps: float = 0.0, data_source: str, kind: str = "hypothetical") -> CostBreakdown:
    """Издержки одной стороны сделки. Maker платит комиссию maker и не платит спред/проскальзывание —
    но только если исполнился (вероятность исполнения моделируется отдельно: economics.maker)."""
    if kind not in KINDS:
        raise ValueError("kind: hypothetical или simulated (реальных сделок в системе нет)")
    n = _chk("notional_usd", notional_usd)
    sp, sl = _chk("spread_bps", spread_bps), _chk("slippage_bps", slippage_bps)
    fee = n * venue.rate(liquidity)
    half_spread = 0.0 if liquidity == "maker" else n * sp / 20_000.0
    slip = 0.0 if liquidity == "maker" else n * sl / 10_000.0
    total = fee + half_spread + slip
    asm = [f"комиссия {liquidity} {venue.rate(liquidity) * 100:.3f}% ({venue.exchange}, {venue.tier_basis})"]
    if liquidity == "taker":
        asm.append(f"половина спреда {sp / 2:.2f} б.п., проскальзывание {sl:.2f} б.п.")
    else:
        asm.append("maker: без спреда и проскальзывания, но исполнение не гарантировано (см. economics.maker)")
    if data_source != venue.exchange:
        asm.append(f"данные: {data_source}, площадка исполнения: {venue.exchange} — разные; спред и ликвидность "
                   "площадки могут отличаться")
    return CostBreakdown(kind, data_source, venue.exchange, venue.tier.to_dict(), venue.tier_basis, liquidity, n,
                         fee, half_spread, slip, total, (total / n * 1e4) if n else 0.0, tuple(asm))


def round_trip(notional_usd: float, *, venue: Venue, entry: str = "taker", exit: str = "taker",
               spread_bps: float = 0.0, slippage_bps: float = 0.0, data_source: str,
               kind: str = "hypothetical") -> dict:
    a = trade_cost(notional_usd, venue=venue, liquidity=entry, spread_bps=spread_bps, slippage_bps=slippage_bps,
                   data_source=data_source, kind=kind)
    b = trade_cost(notional_usd, venue=venue, liquidity=exit, spread_bps=spread_bps, slippage_bps=slippage_bps,
                   data_source=data_source, kind=kind)
    tot = a.total_usd + b.total_usd
    return {"kind": kind, "venue": venue.exchange, "data_source": data_source, "tier": venue.tier.to_dict(),
            "tier_basis": venue.tier_basis, "notional_usd": notional_usd, "entry": a.to_dict(), "exit": b.to_dict(),
            "total_usd": round(tot, 4), "total_pct": round(tot / notional_usd * 100, 4) if notional_usd else 0.0}


def tier_table(exchange: str, notional_usd: float, *, spread_bps: float, slippage_bps: float,
               data_source: str) -> list[dict]:
    """Гипотетический круг сделки на каждом уровне тарифа (что было бы при подтверждённом обороте)."""
    s = schedule(exchange)
    out = []
    for t in s.tiers:
        v = Venue(exchange, t, f"гипотетически: оборот ≥ ${t.min_30d_volume_usd:,.0f}", s.url, s.checked_on)
        rt_t = round_trip(notional_usd, venue=v, spread_bps=spread_bps, slippage_bps=slippage_bps,
                          data_source=data_source)
        rt_m = round_trip(notional_usd, venue=v, entry="maker", exit="maker", data_source=data_source)
        out.append({"tier": t.to_dict(), "taker_round_trip_pct": rt_t["total_pct"],
                    "maker_round_trip_pct_if_filled": rt_m["total_pct"]})
    return out


def compare_exchanges(exchanges, notional_usd: float = 1000.0) -> list[dict]:
    """Сравнение ТОЛЬКО по комиссиям базового уровня (без спреда: у каждой площадки свой, данных нет).
    Сравнение не разрешает использовать данные этих бирж и не разрешает на них торговать."""
    rows = []
    for ex in exchanges:
        try:
            s = schedule(ex)
        except (KeyError, ValueError) as e:
            rows.append({"exchange": ex, "status": "not_verified", "reason": str(e)})
            continue
        b = s.base
        rows.append({"exchange": ex, "status": "ok", "product": s.product, "url": s.url, "checked_on": s.checked_on,
                     "base_maker_pct": round(b.maker * 100, 4), "base_taker_pct": round(b.taker * 100, 4),
                     "base_taker_round_trip_usd": round(2 * notional_usd * b.taker, 2),
                     "base_maker_round_trip_usd_if_filled": round(2 * notional_usd * b.maker, 2),
                     "tiers": len(s.tiers), "notes": list(s.notes)})
    return rows
