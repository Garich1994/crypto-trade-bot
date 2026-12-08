"""Модель издержек MT5 (форекс и CFD) по спецификации символа.

* Цены баров MT5 — bid. Ask = bid + спред бара × point. Лонг открывается по ask и закрывается по bid; шорт наоборот.
* Спред бара сервер отдаёт как одно число на бар; берём max(спред бара, медиана ненулевых спредов ряда) —
  консервативно (медиана — параметр издержек, на решения стратегии не влияет).
* Проскальзывание: `slip_frac` × медианный спред на входе, стопе и выходе по времени (лимитная цель — без него).
* Комиссия: на MetaQuotes-Demo комиссии нет (условия счёта); для стресс-сценария задаётся `commission_per_lot`
  (USD за лот за круг, типично 7 для ECN-счетов).
* Свопы: по текущим swap_long/swap_short (режим 1 — в пунктах), начисляются в полночь сервера пн–пт,
  в день `swap_rollover3days` — тройной. ДОПУЩЕНИЕ: исторические ставки свопов отличались; используется
  текущая ставка (и ×2 в стресс-сценарии).
* Конвертация прибыли в USD: валюта прибыли USD → 1; иначе по закрытиям соответствующей пары USD
  (USDJPY, GBPUSD, …) на последний закрытый бар не позже момента пересчёта.
"""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np

from brokers.mt5.servertime import ServerTZ

DAY = 86400
#: валюта -> (пара, True если USD — базовая валюта пары, т. е. 1 единица валюты = 1/цена USD)
USD_PAIRS = {"EUR": ("EURUSD", False), "GBP": ("GBPUSD", False), "AUD": ("AUDUSD", False),
             "NZD": ("NZDUSD", False), "JPY": ("USDJPY", True), "CHF": ("USDCHF", True), "CAD": ("USDCAD", True)}


@dataclass(frozen=True)
class CostScenario:
    name: str = "base"
    spread_mult: float = 1.0
    slip_frac: float = 0.25
    commission_per_lot: float = 0.0
    swap_mult: float = 1.0


BASE = CostScenario()
STRESS = CostScenario("stress", spread_mult=1.5, slip_frac=0.5, commission_per_lot=7.0, swap_mult=2.0)


class FX:
    """Пересчёт валюты прибыли в USD по сохранённым барам (H1, иначе D1)."""

    def __init__(self, series: dict[str, tuple[np.ndarray, np.ndarray]]):
        self.series = series          # пара -> (время закрытия бара UTC, close)

    @classmethod
    def from_history(cls, hist, pairs=None, tf: str = "1h") -> "FX":
        out = {}
        for p in pairs or {v[0] for v in USD_PAIRS.values()}:
            rows = hist.bars(p, tf)
            if not rows:
                rows, tf_s = hist.bars(p, "1d"), DAY
            else:
                tf_s = 3600
            if rows:
                out[p] = (np.array([r["open_time_ms"] // 1000 + tf_s for r in rows]),
                          np.array([r["close"] for r in rows]))
        return cls(out)

    def usd_per_unit(self, ccy: str, t_s) -> np.ndarray | float | None:
        if ccy == "USD":
            return 1.0
        if ccy not in USD_PAIRS:
            return None
        pair, inverse = USD_PAIRS[ccy]
        if pair not in self.series:
            return None
        ts, px = self.series[pair]
        i = np.searchsorted(ts, t_s, side="right") - 1
        i = np.clip(i, 0, len(px) - 1)
        rate = px[i]
        return 1.0 / rate if inverse else rate


class SymbolCosts:
    def __init__(self, spec: dict, spreads: np.ndarray, scenario: CostScenario = BASE,
                 tz: ServerTZ | None = None, fx: FX | None = None):
        self.spec = spec
        self.sc = scenario
        self.pt = float(spec["point"])
        self.cs = float(spec["trade_contract_size"])
        nz = spreads[spreads > 0]
        self.med_spread = float(np.median(nz)) if nz.size else float(spec.get("spread") or 0)
        self.spread_pts = np.maximum(spreads, self.med_spread) * scenario.spread_mult
        self.slip = scenario.slip_frac * self.med_spread * self.pt
        self.tz = tz or ServerTZ(spec.get("server") or "MetaQuotes-Demo")
        self.fx = fx
        self.ccy = spec.get("currency_profit") or "USD"
        self.swap_ok = int(spec.get("swap_mode") or 0) in (0, 1)

    # ------------------------------------------------------------------ конвертация
    def usd(self, amount_profit_ccy, t_s):
        k = 1.0 if self.ccy == "USD" else (self.fx.usd_per_unit(self.ccy, t_s) if self.fx else None)
        if k is None:
            raise ValueError(f"нет курса {self.ccy}→USD для {self.spec['name']}")
        return amount_profit_ccy * k

    def convertible(self) -> bool:
        return self.ccy == "USD" or (self.fx is not None and self.fx.usd_per_unit(self.ccy, 0) is not None)

    # ------------------------------------------------------------------ свопы
    def rollovers(self, entry_utc: int, exit_utc: int) -> float:
        """Сколько «ночей» свопа (тройная среда = 3) между входом и выходом по полуночам сервера пн–пт."""
        if exit_utc <= entry_utc:
            return 0.0
        d0 = self.tz.to_server(int(entry_utc)) // DAY
        d1 = self.tz.to_server(int(exit_utc)) // DAY
        n = 0.0
        triple = int(self.spec.get("swap_rollover3days", 3))
        for d in range(d0, d1):                      # полночь в конце дня d
            mql_dow = (d + 4) % 7                    # 0 = воскресенье (1970-01-01 — четверг)
            if 1 <= mql_dow <= 5:
                n += 3 if mql_dow == triple else 1
        return n

    def swap_per_lot_usd(self, side: int, entry_utc: int, exit_utc: int) -> float:
        if not self.swap_ok:
            return 0.0
        pts = float(self.spec.get("swap_long" if side > 0 else "swap_short") or 0.0)
        nights = self.rollovers(entry_utc, exit_utc)
        return float(self.usd(pts * self.pt * self.cs * nights, exit_utc)) * self.sc.swap_mult

    def commission_per_lot(self) -> float:
        return self.sc.commission_per_lot
