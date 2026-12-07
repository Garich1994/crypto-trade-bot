"""Стратегии для движка.

`LabStrategy` — адаптер гипотез Strategy Lab (`strategy_lab.strategies`). Признаки считаются один раз по всему
ряду (быстро), поэтому адаптер обязан пройти аудит причинности: значение условия и ATR на баре i по полному ряду
должно совпасть со значением по ряду, обрезанному на баре i. Если признак «знает» будущее — движок отказывается
запускать прогон.

Уровни: решение принимается на закрытии бара t, цена открытия t+1 ещё неизвестна, поэтому
стоп = close(t) − stop_atr·ATR(t), тейк = close(t) + rr·stop_atr·ATR(t). Это отличие от Strategy Lab v2
(там уровни от open(t+1)) задокументировано в docs/BACKTESTING_ENGINE.md.
"""
from __future__ import annotations

import numpy as np

from backtest_engine.data import Series
from backtest_engine.engine import Intent


def _candles(s: Series, end: int | None = None) -> list[list]:
    e = len(s) if end is None else end
    return [[int(s.open_time[i]), s.open[i], s.high[i], s.low[i], s.close[i], s.volume[i], 0,
             s.quote_volume[i]] for i in range(e)]


class LabStrategy:
    def __init__(self, name: str, params: dict | None = None, *, warmup: int | None = None, audit_points: int = 8,
                 seed: int = 5, alias: str | None = None):
        from strategy_lab import strategies as sx
        self.spec = sx.get(name)
        self.name = alias or self.spec.name
        self.version = self.spec.version
        self.params = self.spec.params(params)
        self.warmup = warmup
        self.audit_points, self.seed = audit_points, seed
        self._mask: dict[str, np.ndarray] = {}
        self._atr: dict[str, np.ndarray] = {}

    def _features(self, s: Series, end: int | None = None):
        from strategy_lab import features as fx
        kw = {} if self.warmup is None else {"warmup": self.warmup}
        return fx.compute(_candles(s, end), s.symbol, s.tf, **kw)

    def prepare(self, series: dict[str, Series]) -> None:
        for sym, s in series.items():
            if len(s) < 2:
                self._mask[sym] = np.zeros(len(s), bool)
                self._atr[sym] = np.full(len(s), np.nan)
                continue
            f = self._features(s)
            self._mask[sym] = self.spec.mask(f, self.params)
            self._atr[sym] = f.atr

    def causality_audit(self, series: dict[str, Series]) -> dict:
        """Пересчитать признаки на обрезанных рядах в случайных точках и сравнить с полным расчётом."""
        rng = np.random.default_rng(self.seed)
        checked, mismatches = 0, []
        for sym, s in series.items():
            n = len(s)
            if n < 60:
                continue
            pts = sorted(set(rng.integers(n // 3, n, size=self.audit_points).tolist()))
            for i in pts:
                f = self._features(s, i + 1)
                m = bool(self.spec.mask(f, self.params)[i])
                a = float(f.atr[i])
                checked += 1
                if m != bool(self._mask[sym][i]) or not (np.isclose(a, self._atr[sym][i], equal_nan=True)):
                    mismatches.append({"symbol": sym, "bar": int(i)})
        return {"ok": not mismatches, "checked": checked, "mismatches": mismatches[:10]}

    def on_bar(self, ctx) -> list[Intent]:
        i = ctx.index()
        sym = ctx.symbol
        if i < 0 or not self._mask[sym][i] or ctx.position() is not None:
            return []
        v = ctx.view()
        close = float(v.close[-1])
        atr = float(self._atr[sym][i])
        risk = float(self.params["stop_atr"]) * atr
        if not np.isfinite(risk) or risk <= 0 or risk >= close:
            return []
        return [Intent(sym, "buy", stop=close - risk, take=close + float(self.params["rr"]) * risk,
                       max_bars=int(self.params["max_bars"]))]


class FuncStrategy:
    """Стратегия из функции `fn(ctx) -> list[Intent]` (для сценариев и тестов). Видит только `ctx`."""

    def __init__(self, name: str, fn, version: str = "1"):
        self.name, self.version, self._fn = name, version, fn

    def on_bar(self, ctx):
        return self._fn(ctx)
