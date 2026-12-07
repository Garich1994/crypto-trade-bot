"""Данные для событийного бэктеста.

Правила (без заглядывания вперёд):
- в ряд попадают только ЗАКРЫТЫЕ свечи (`closed=False` → ошибка);
- свеча с началом `open_time` становится известной в момент `open_time + step + data_delay_ms`
  (`available_at`); стратегия видит только свечи, известные к моменту решения;
- цена открытия бара известна в момент его начала — по ней исполняются заявки, поданные раньше;
- пропуски (бары нет) не заполняются: данные считаются устаревшими, заявки по устаревшим данным отменяются.

Survivorship: инструмент существует только в интервале [listed_from, listed_to). Вне его стратегия не видит
инструмент, а позиция по исключённому из торгов инструменту принудительно закрывается по последней известной
цене с дисконтом `delist_haircut` (консервативно, в отчёте отдельно).
"""
from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np

LABELS = ("historical", "synthetic", "scenario")

_TF_MS = {"1m": 60_000, "5m": 300_000, "15m": 900_000, "30m": 1_800_000, "1h": 3_600_000, "2h": 7_200_000,
          "4h": 14_400_000, "6h": 21_600_000, "12h": 43_200_000, "1d": 86_400_000}


def tf_ms(tf: str) -> int:
    if tf not in _TF_MS:
        raise ValueError(f"неизвестный таймфрейм {tf!r}")
    return _TF_MS[tf]


@dataclass(frozen=True)
class Instrument:
    """Правила инструмента. Значения по умолчанию — консервативные допущения, если биржевые фильтры неизвестны."""
    symbol: str
    tick_size: float = 0.01          # шаг цены
    step_size: float = 1e-6          # шаг количества
    min_notional: float = 10.0       # минимальная сумма заявки в валюте котировки
    listed_from: int | None = None   # мс; None — с начала данных
    listed_to: int | None = None     # мс; None — до конца данных (исключительная граница)
    quote: str = "USDT"              # USD ≠ USDT ≠ USDC: валюта котировки не смешивается

    @classmethod
    def auto(cls, symbol: str, first_price: float, **kw) -> "Instrument":
        """Правила по умолчанию, когда биржевые фильтры неизвестны: ~5 значащих цифр цены (как у крупных бирж)
        и шаг количества ≈ 0,001–0,01 валюты котировки. Берётся цена ПЕРВОГО бара (без заглядывания вперёд)."""
        import math
        p = float(first_price)
        if not (p > 0):
            return cls(symbol, **kw)
        tick = 10.0 ** (math.floor(math.log10(p)) - 4)
        step = 10.0 ** (math.floor(math.log10(10.0 / p)) - 2)
        return cls(symbol, tick_size=tick, step_size=step, **kw)

    def listed(self, t_ms: int) -> bool:
        return (self.listed_from is None or t_ms >= self.listed_from) and \
            (self.listed_to is None or t_ms < self.listed_to)


@dataclass
class Series:
    symbol: str
    tf: str
    open_time: np.ndarray
    open: np.ndarray
    high: np.ndarray
    low: np.ndarray
    close: np.ndarray
    volume: np.ndarray
    quote_volume: np.ndarray
    label: str = "historical"
    source: str = ""
    dataset_id: str | None = None
    meta: dict = field(default_factory=dict)

    def __post_init__(self):
        if self.label not in LABELS:
            raise ValueError(f"метка данных должна быть одной из {LABELS}")
        n = len(self.open_time)
        for name in ("open", "high", "low", "close", "volume", "quote_volume"):
            if len(getattr(self, name)) != n:
                raise ValueError(f"длина {name} не совпадает с open_time")
        if n and np.any(np.diff(self.open_time) <= 0):
            raise ValueError("свечи не упорядочены по времени или есть дубли")
        if n and (np.any(self.high < np.maximum(self.open, self.close)) or
                  np.any(self.low > np.minimum(self.open, self.close))):
            raise ValueError("high/low не охватывают open/close")

    @property
    def step(self) -> int:
        return tf_ms(self.tf)

    def __len__(self) -> int:
        return len(self.open_time)

    def quote_volume_at(self, i: int) -> float:
        qv = float(self.quote_volume[i])
        if np.isfinite(qv):
            return qv
        v = float(self.volume[i])
        return v * float(self.close[i]) if np.isfinite(v) else float("nan")

    def gaps(self) -> list[tuple[int, int]]:
        """Пропуски: пары (последний известный open_time, следующий open_time), где шаг больше tf."""
        if len(self) < 2:
            return []
        d = np.diff(self.open_time)
        idx = np.nonzero(d > self.step)[0]
        return [(int(self.open_time[i]), int(self.open_time[i + 1])) for i in idx]

    def drop(self, mask_keep: np.ndarray, label_note: str = "") -> "Series":
        """Копия без части баров (стресс «пропуски данных»)."""
        k = np.asarray(mask_keep, dtype=bool)
        meta = dict(self.meta)
        if label_note:
            meta["modified"] = label_note
        return Series(self.symbol, self.tf, self.open_time[k], self.open[k], self.high[k], self.low[k],
                      self.close[k], self.volume[k], self.quote_volume[k], self.label, self.source,
                      self.dataset_id, meta)


def series_from_candles(candles, symbol: str, tf: str, *, label: str = "historical", source: str = "",
                        dataset_id: str | None = None) -> Series:
    """Ряд из `market_data.models.Candle` или строк Binance. Незакрытая свеча — ошибка."""
    rows = []
    for c in candles:
        if hasattr(c, "open_time"):
            if getattr(c, "closed", True) is False:
                raise ValueError("незакрытая свеча в историческом ряду")
            rows.append((c.open_time, c.open, c.high, c.low, c.close, c.volume,
                         c.quote_volume if c.quote_volume is not None else np.nan))
        else:
            rows.append((int(c[0]), float(c[1]), float(c[2]), float(c[3]), float(c[4]), float(c[5]),
                         float(c[7]) if len(c) > 7 and c[7] is not None else np.nan))
    if not rows:
        raise ValueError("нет свечей")
    a = np.array(rows, dtype=float)
    return Series(symbol, tf, a[:, 0].astype(np.int64), a[:, 1], a[:, 2], a[:, 3], a[:, 4], a[:, 5], a[:, 6],
                  label=label, source=source, dataset_id=dataset_id)


class HistoryView:
    """Только-для-чтения окно ряда до текущего бара включительно (защита от заглядывания вперёд).

    Срезы numpy указывают на те же данные, поэтому флаг `writeable=False` гарантирует, что стратегия не
    изменит ряд, а длина окна — что будущих баров в нём нет."""

    __slots__ = ("symbol", "tf", "open_time", "open", "high", "low", "close", "volume", "quote_volume", "index")

    def __init__(self, s: Series, idx: int):
        self.symbol, self.tf, self.index = s.symbol, s.tf, idx
        for name in ("open_time", "open", "high", "low", "close", "volume", "quote_volume"):
            v = getattr(s, name)[: idx + 1].view()
            v.flags.writeable = False
            setattr(self, name, v)

    def __len__(self) -> int:
        return self.index + 1
