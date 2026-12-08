"""Длительность арбитражных окон: сколько живёт расхождение после всех издержек и успевает ли исполнение.

На вход — поток наблюдений (время, результат расчёта `economics.arbitrage`). Окно открывается первым
наблюдением со статусом `opportunity` и закрывается первым наблюдением без возможности. Если между
наблюдениями пропуск больше `max_gap_ms`, окно закрывается с пометкой «пропуск данных»: что было внутри
пропуска, неизвестно, и длительность такого окна в «исполнимые» не засчитывается.

`synthetic_feed` — генератор синтетических стаканов двух площадок (расхождение по процессу Орнштейна–Уленбека,
seed записан) для проверки, пока второго разрешённого живого источника нет. Всё, что посчитано на нём,
помечено СИНТЕТИКА и не является наблюдением рынка.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field

import numpy as np

from economics.arbitrage import Book, LegCosts, cross_exchange


@dataclass
class Window:
    key: str
    start_ms: int
    last_ms: int
    end_ms: int | None = None
    observations: int = 0
    max_net_bps: float = 0.0
    max_net_usd: float = 0.0
    synthetic: bool = False
    closed_by: str = ""                   # no_opportunity | data_gap | end_of_stream

    @property
    def duration_ms(self) -> int:
        return int((self.end_ms if self.end_ms is not None else self.last_ms) - self.start_ms)

    def to_dict(self) -> dict:
        return {"key": self.key, "start_ms": self.start_ms, "end_ms": self.end_ms, "duration_ms": self.duration_ms,
                "observations": self.observations, "max_net_bps": round(self.max_net_bps, 2),
                "max_net_usd": round(self.max_net_usd, 6), "synthetic": self.synthetic, "closed_by": self.closed_by}


@dataclass
class WindowTracker:
    max_gap_ms: int = 5_000
    open: dict = field(default_factory=dict)
    closed: list = field(default_factory=list)
    last_seen: dict = field(default_factory=dict)
    saw_synthetic: bool = False           # хоть одно наблюдение синтетическое → вся сводка помечена СИНТЕТИКА
    observations: int = 0

    def observe(self, key: str, ts_ms: int, result) -> None:
        prev = self.last_seen.get(key)
        if prev is not None and ts_ms < prev:
            raise ValueError("наблюдения должны идти по времени")
        self.observations += 1
        self.saw_synthetic = self.saw_synthetic or bool(result.synthetic)
        w = self.open.get(key)
        if w is not None and prev is not None and ts_ms - prev > self.max_gap_ms:
            w.end_ms, w.closed_by = prev, "data_gap"           # что было в пропуске — неизвестно
            self.closed.append(self.open.pop(key))
            w = None
        self.last_seen[key] = ts_ms
        if result.status == "opportunity":
            if w is None:
                w = self.open[key] = Window(key, ts_ms, ts_ms, synthetic=result.synthetic)
            w.last_ms = ts_ms
            w.observations += 1
            w.max_net_bps = max(w.max_net_bps, result.net_bps)
            w.max_net_usd = max(w.max_net_usd, result.net_usd)
            w.synthetic = w.synthetic or result.synthetic
        elif w is not None:
            w.end_ms, w.closed_by = ts_ms, "no_opportunity"
            self.closed.append(self.open.pop(key))

    def finish(self) -> None:
        for key in list(self.open):
            w = self.open.pop(key)
            w.end_ms, w.closed_by = w.last_ms, "end_of_stream"
            self.closed.append(w)

    def summary(self, *, exec_latency_ms: int) -> dict:
        """Окно «исполнимо», если закрылось по рынку (не по пропуску данных) и длилось дольше задержки исполнения
        всех ног. Длительность — верхняя оценка с точностью до шага наблюдений."""
        ws = self.closed
        measured = [w for w in ws if w.closed_by == "no_opportunity"]
        durs = np.array([w.duration_ms for w in measured], dtype=float)
        synth = self.saw_synthetic or any(w.synthetic for w in ws)
        out = {"observations": self.observations, "windows": len(ws), "measured": len(measured),
               "data_gap": sum(w.closed_by == "data_gap" for w in ws),
               "end_of_stream": sum(w.closed_by == "end_of_stream" for w in ws),
               "exec_latency_ms": exec_latency_ms,
               "executable": int(np.sum(durs > exec_latency_ms)) if len(durs) else 0,
               "duration_ms": ({"p50": float(np.median(durs)), "p90": float(np.quantile(durs, 0.9)),
                                "max": float(durs.max())} if len(durs) else None),
               "max_net_bps": round(max((w.max_net_bps for w in ws), default=0.0), 2),
               "synthetic": synth,
               "label": "СИНТЕТИКА — не наблюдение рынка" if synth else "реальные данные"}
        out["executable_share"] = round(out["executable"] / len(measured), 4) if measured else None
        return out


# ------------------------------------------------------------------------------------------------ симулятор
def synthetic_feed(*, seconds: int, step_ms: int = 250, mid: float = 100_000.0, half_spread_bps: float = 1.0,
                   theta: float = 0.5, sigma_bps: float = 15.0, seed: int = 7, depth: float = 2.0):
    """Пары стаканов (A, B) с расхождением середин по процессу Орнштейна–Уленбека (в б.п.).
    theta — скорость возврата (1/с), sigma_bps — волатильность расхождения (б.п./√с)."""
    rng = np.random.default_rng(seed)
    dt = step_ms / 1000
    x = 0.0
    for i in range(int(seconds * 1000 / step_ms)):
        x += -theta * x * dt + sigma_bps * math.sqrt(dt) * rng.standard_normal()
        ts = i * step_ms
        ma, mb = mid, mid * (1 + x / 1e4)
        yield ts, _book("A", ma, half_spread_bps, depth, ts), _book("B", mb, half_spread_bps, depth, ts)


def _book(venue, m, hs_bps, depth, ts):
    h = m * hs_bps / 1e4
    return Book(venue, "BTC/USD", ((m - h, depth), (m - 2 * h, depth)), ((m + h, depth), (m + 2 * h, depth)),
                ts, source="synthetic", synthetic=True)


def run_synthetic(*, seconds: int = 3600, step_ms: int = 250, fee: float = 0.0005, latency_s: float = 0.5,
                  seed: int = 7, **kw) -> dict:
    """Прогон симулятора: два направления (A→B, B→A), окна и сводка. Комиссии — параметр сценария."""
    t = WindowTracker(max_gap_ms=step_ms * 4)
    c = LegCosts(taker_fee=fee, latency_s=latency_s)
    for ts, a, b in synthetic_feed(seconds=seconds, step_ms=step_ms, seed=seed, **kw):
        for key, buy, sell in (("buy_A_sell_B", a, b), ("buy_B_sell_A", b, a)):
            t.observe(key, ts, cross_exchange(buy, sell, c, c, vol_per_s=0.0, max_base=0.1,
                                              rebalance_by_transfer=False))
    t.finish()
    s = t.summary(exec_latency_ms=int(latency_s * 1000))
    s.update({"seed": seed, "seconds": seconds, "step_ms": step_ms, "fee": fee})
    return s
