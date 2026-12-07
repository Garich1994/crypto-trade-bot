"""Барная модель исполнения для проверки гипотез (не событийный движок — это Phase 05).

Методология v2 (Phase 04.1). Отличия от v1 перечислены в `METHODOLOGY` и docs/STRATEGY_LAB.md §Методология.
Результаты v1 сохранены в реестре как есть (поле methodology_version у исследования).

Правила (все — в пользу консервативности):
- условие сетапа на закрытии бара t → вход по ОТКРЫТИЮ бара t+1 (рыночная заявка: + половина спреда
  + проскальзывание);
- стоп = open(t+1) − stop_atr·ATR(t), тейк = open(t+1) + rr·stop_atr·ATR(t); ATR — с бара t. v2: уровни
  отсчитываются от ЭТАЛОННОЙ цены открытия, а не от цены исполнения — путь сделки не зависит от издержек
  (в v1 уровни сдвигались вместе с проскальзыванием); R нормируется на плановый риск stop_atr·ATR(t);
- стоп и тейк проверяются с бара входа; оба задеты в одном баре → стоп;
- гэп через стоп → выход по открытию (хуже стопа); гэп через тейк → по тейку (не лучше);
- стоп, выход по времени и закрытие на конце сегмента — рыночные (− половина спреда − проскальзывание);
  тейк — лимитный (без спреда и проскальзывания);
- комиссия fee_rate с каждой стороны от фактической цены исполнения;
- одна позиция на инструмент: следующий вход — не раньше бара после выхода;
- v2: сделка, не закрытая к концу сегмента, закрывается по закрытию последнего бара сегмента
  (reason «segment_end», учитывается в результате и отдельно в счётчиках). В v1 такие сделки отбрасывались —
  это смещало выборку (исчезали именно долгие сделки).

Разложение результата сделки в R (v2), путь сделки один и тот же:
  r_theory — без издержек: от «эталонной» цены входа (open t+1) до эталонной цены выхода (уровень стопа/тейка,
             open при гэпе, close при выходе по времени/концу сегмента);
  r_spread, r_slippage, r_fee — вклад каждой издержки (≤ 0);
  r_net = r_theory + r_spread + r_slippage + r_fee (проверяется тестом).
В v1 «r_gross» считался от цен с проскальзыванием (смешивал теорию и издержки) — в v2 r_gross = r_theory.

Время выхода: внутри бара момент касания стопа/тейка неизвестен. Поэтому у сделки две границы:
exit_time_lo (открытие бара выхода) и exit_time_hi (закрытие бара выхода); exit_time = exit_time_lo (как в v1).
"""
from __future__ import annotations

from dataclasses import asdict, dataclass

import numpy as np

from strategy_lab.features import Features

METHODOLOGY_VERSION = "2"
METHODOLOGY = {
    "version": METHODOLOGY_VERSION,
    "changes_from_v1": [
        "r_gross → r_theory: без всех издержек (в v1 включал проскальзывание)",
        "стоп и тейк — от эталонной цены открытия (в v1 — от цены исполнения): путь не зависит от издержек",
        "издержки разложены: спред, проскальзывание, комиссия (r_net = сумма)",
        "добавлен спред (половина спреда на каждую рыночную сторону)",
        "сделки, открытые на конце сегмента, закрываются по close последнего бара (в v1 отбрасывались)",
        "время выхода — интервал [exit_time_lo, exit_time_hi] (в v1 — только открытие бара)",
        "поправка на множественное тестирование — по ГЛОБАЛЬНОМУ семейству всех OOS-проверок реестра",
        "доверительные интервалы при объединении монет — бутстреп календарных блоков (корреляция монет)",
    ],
}


@dataclass
class Trade:
    symbol: str
    setup_bar: int
    entry_bar: int
    exit_bar: int
    entry_time: int
    exit_time: int          # = exit_time_lo (совместимость с v1)
    entry: float            # фактическая цена входа (с издержками)
    stop: float
    take: float
    exit: float             # фактическая цена выхода (с издержками)
    reason: str             # stop | take | time | gap_stop | segment_end
    r_gross: float          # v2: = r_theory
    r_net: float
    r_theory: float = 0.0
    r_spread: float = 0.0
    r_slippage: float = 0.0
    r_fee: float = 0.0
    exit_time_lo: int = 0
    exit_time_hi: int = 0
    ret_net: float = 0.0    # доходность сделки в долях капитала, вложенного в позицию (после издержек)

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class Costs:
    fee_rate: float = 0.001        # 0,1 % на сторону (QUANT_AUDIT §2 п.4)
    slippage_bps: float = 5.0      # 0,05 % на рыночное исполнение
    spread_bps: float = 0.0        # ПОЛНЫЙ спред, б.п.; на рыночную сторону — половина

    @property
    def slip(self) -> float:
        return self.slippage_bps / 10_000.0

    @property
    def half_spread(self) -> float:
        return self.spread_bps / 20_000.0

    def to_dict(self) -> dict:
        return {"fee_rate": self.fee_rate, "slippage_bps": self.slippage_bps, "spread_bps": self.spread_bps}


def simulate(f: Features, mask: np.ndarray, params: dict, costs: Costs, start: int = 0,
             end: int | None = None, close_at_end: bool = True) -> tuple[list[Trade], dict]:
    """Прогнать условие `mask` в сегменте баров [start, end). Вернуть сделки и счётчики."""
    n = len(f)
    end = n if end is None else min(end, n)
    stop_atr, rr, max_bars = float(params["stop_atr"]), float(params["rr"]), int(params["max_bars"])
    if stop_atr <= 0 or rr <= 0 or max_bars < 1:
        raise ValueError("stop_atr, rr > 0 и max_bars ≥ 1")
    o, h, lo, c, atr = f.open, f.high, f.low, f.close, f.atr
    slip, hs, fee = costs.slip, costs.half_spread, costs.fee_rate
    step = int(f.open_time[1] - f.open_time[0]) if n > 1 else 0
    trades: list[Trade] = []
    stats = {"setups": 0, "skipped_in_position": 0, "open_at_end": 0, "no_entry_bar": 0}
    t = max(start, 0)
    while t < end:
        if not mask[t]:
            t += 1
            continue
        stats["setups"] += 1
        e = t + 1
        if e >= end:
            stats["no_entry_bar"] += 1
            break
        ref_in = float(o[e])
        entry = ref_in * (1 + hs + slip)
        risk = stop_atr * atr[t]
        if not np.isfinite(risk) or risk <= 0 or risk >= ref_in:
            t += 1
            continue
        stop = ref_in - risk
        take = ref_in + rr * risk
        ref_out = None
        market_exit = True
        reason = ""
        last = min(e + max_bars - 1, end - 1)
        j = e
        while j <= last:
            if j > e and o[j] <= stop:
                ref_out, reason = float(o[j]), "gap_stop"
                break
            if j > e and o[j] >= take:
                ref_out, reason, market_exit = take, "take", False
                break
            if lo[j] <= stop:                       # в т.ч. когда задеты оба уровня → стоп
                ref_out, reason = stop, "stop"
                break
            if h[j] >= take:
                ref_out, reason, market_exit = take, "take", False
                break
            if j == e + max_bars - 1:
                ref_out, reason = float(c[j]), "time"
                break
            j += 1
        if ref_out is None:                         # конец сегмента раньше выхода
            stats["open_at_end"] += 1
            if not close_at_end:
                break
            j = end - 1
            ref_out, reason = float(c[j]), "segment_end"
        exit_px = ref_out * (1 - hs - slip) if market_exit else ref_out
        r_theory = (ref_out - ref_in) / risk
        r_spread = -(ref_in * hs + (ref_out * hs if market_exit else 0.0)) / risk
        r_slip = -(ref_in * slip + (ref_out * slip if market_exit else 0.0)) / risk
        r_fee = -fee * (entry + exit_px) / risk
        r_net = (exit_px - entry - fee * (entry + exit_px)) / risk
        lo_t = int(f.open_time[j])
        trades.append(Trade(f.symbol, int(t), int(e), int(j), int(f.open_time[e]), lo_t,
                            float(entry), float(stop), float(take), float(exit_px), reason,
                            float(r_theory), float(r_net), float(r_theory), float(r_spread), float(r_slip),
                            float(r_fee), lo_t, lo_t + step,
                            float((exit_px * (1 - fee) - entry * (1 + fee)) / entry)))
        stats["skipped_in_position"] += int(mask[t + 1:j].sum())  # сетапы, пока позиция открыта
        if reason == "segment_end":
            break
        t = j  # условие на баре выхода допустимо: вход будет на следующем баре, после выхода
    return trades, stats


def decomposition(trades: list[Trade]) -> dict:
    """Средние по сделкам: теория без издержек → спред → проскальзывание → комиссия → чистый результат."""
    if not trades:
        return {"trades": 0}
    keys = ("r_theory", "r_spread", "r_slippage", "r_fee", "r_net")
    return {"trades": len(trades), **{k: float(np.mean([getattr(t, k) for t in trades])) for k in keys}}
