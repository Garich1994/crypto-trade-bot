"""Стратегии как код: формализованные правила сканера с явными параметрами и версией.

Стратегия описывает только УСЛОВИЕ СЕТАПА на закрытии бара t (по данным ≤ t) и модель выхода. Вход
моделируется на открытии бара t+1 (`simulator.py`). Это исследовательские гипотезы, не рекомендации.

Только long на споте: шорт на споте недоступен (QUANT_AUDIT #8). Шорт-гипотезы появятся вместе с
моделью funding/займа для linear-рынка (этап Professional Backtesting).
"""
from __future__ import annotations

import hashlib
import inspect
import itertools
from dataclasses import dataclass, field
from typing import Callable

import numpy as np

from strategy_lab import features as fx
from strategy_lab.features import Features

#: Общая модель выхода: стоп = entry − stop_atr·ATR(t), тейк = entry + rr·(entry − стоп), выход по времени
#: через max_bars баров. Сетка по умолчанию намеренно небольшая — каждая комбинация увеличивает семейство
#: проверок (поправка на множественное тестирование).
EXIT_DEFAULTS = {"stop_atr": 1.5, "rr": 2.0, "max_bars": 48}
EXIT_GRID = {"stop_atr": [1.0, 1.5, 2.0], "rr": [1.5, 2.0, 3.0]}


@dataclass(frozen=True)
class Strategy:
    name: str
    version: str
    title: str
    description: str
    origin: str                                   # откуда правило (честная ссылка на существующий код)
    condition: Callable[[Features, dict], np.ndarray]
    defaults: dict = field(default_factory=dict)  # параметры условия
    grid: dict = field(default_factory=dict)      # сетка параметров условия для in-sample
    side: str = "long"
    market: str = "spot"

    @property
    def code_hash(self) -> str:
        """Хеш исходного кода условия + версии: другая логика → другой хеш (воспроизводимость)."""
        src = inspect.getsource(self.condition)
        return hashlib.sha256(f"{self.name}|{self.version}|{src}".encode()).hexdigest()[:16]

    def params(self, overrides: dict | None = None) -> dict:
        p = {**self.defaults, **EXIT_DEFAULTS}
        p.update(overrides or {})
        return p

    def param_grid(self, include_exit: bool = True) -> list[dict]:
        g = {**{k: list(v) for k, v in self.grid.items()}}
        if include_exit:
            g.update(EXIT_GRID)
        keys = sorted(g)
        if not keys:
            return [self.params()]
        return [self.params(dict(zip(keys, vals))) for vals in itertools.product(*(g[k] for k in keys))]

    def mask(self, f: Features, params: dict) -> np.ndarray:
        """Условие сетапа на каждом баре; только там, где признаки прогреты."""
        m = np.asarray(self.condition(f, params), dtype=bool)
        return m & f.valid


def _breakout(f: Features, p: dict) -> np.ndarray:
    return fx.breakout(f, int(p["lookback"]))


def _breakout_trend(f: Features, p: dict) -> np.ndarray:
    return fx.breakout(f, int(p["lookback"])) & (f.close > f.ema200)


def _bull_flag(f: Features, p: dict) -> np.ndarray:
    return fx.bull_flag(f, float(p["rise"]), float(p["flag_range"]))


def _ma_reclaim(f: Features, p: dict) -> np.ndarray:
    return fx.ma_reclaim(f, int(p["period"]))


def _oversold_bounce(f: Features, p: dict) -> np.ndarray:
    return fx.oversold_bounce(f, float(p["level"]))


def _scanner_score(f: Features, p: dict) -> np.ndarray:
    s = fx.score_series(f)          # long-сторона сканера: только бары с ценой ≥ EMA200, иначе −1
    return s >= int(p["min_score"])


STRATEGIES: dict[str, Strategy] = {s.name: s for s in (
    Strategy("breakout", "1.0.0", "Пробой N закрытий",
             "Закрытие выше максимума N предыдущих закрытий.",
             "scanner._detect_structure: 20-day breakout", _breakout,
             defaults={"lookback": 20}, grid={"lookback": [20, 50]}),
    Strategy("breakout_trend", "1.0.0", "Пробой N закрытий выше EMA200",
             "Пробой N закрытий при цене выше EMA200 (long-сторона сканера).",
             "scanner._detect_structure + side по EMA200", _breakout_trend,
             defaults={"lookback": 20}, grid={"lookback": [20, 50]}),
    Strategy("bull_flag", "1.0.0", "Флаг после роста",
             "Рост > rise за 10 баров до последних 5, затем 5 закрытий в коридоре flag_range.",
             "scanner._detect_structure: bull flag", _bull_flag,
             defaults={"rise": 0.10, "flag_range": 0.05}, grid={"rise": [0.05, 0.10]}),
    Strategy("ma_reclaim", "1.0.0", "Возврат выше SMA",
             "Предыдущее закрытие ниже SMA(period), текущее — выше.",
             "scanner._detect_structure: MA20 reclaim", _ma_reclaim,
             defaults={"period": 20}, grid={"period": [20, 50]}),
    Strategy("oversold_bounce", "1.0.0", "Отскок из перепроданности",
             "RSI(14) на прошлом баре < level, текущий бар закрылся ростом.",
             "scanner._detect_structure: oversold bounce", _oversold_bounce,
             defaults={"level": 30.0}, grid={"level": [25.0, 30.0]}),
    Strategy("scanner_score", "1.0.0", "Score сканера ≥ порога",
             "Score сканера (score_setup, формула без изменений) на long-стороне ≥ min_score.",
             "scanner.score_setup (порог 70 — ручной, QUANT_AUDIT #16/#17)", _scanner_score,
             defaults={"min_score": 70}, grid={"min_score": [60, 70, 80]}),
)}


def get(name: str) -> Strategy:
    try:
        return STRATEGIES[name]
    except KeyError:
        raise KeyError(f"нет стратегии {name!r}; доступны: {', '.join(sorted(STRATEGIES))}") from None


def catalog() -> list[dict]:
    """Описание всех стратегий (для отчёта и реестра)."""
    return [{"name": s.name, "version": s.version, "code_hash": s.code_hash, "title": s.title,
             "description": s.description, "origin": s.origin, "side": s.side, "market": s.market,
             "defaults": s.params(), "grid_size": len(s.param_grid())} for s in STRATEGIES.values()]
