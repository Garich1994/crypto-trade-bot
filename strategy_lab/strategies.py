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


def _ema_trend(f: Features, p: dict) -> np.ndarray:
    return fx.ema_trend(f, int(p["fast"]), int(p["slow"]))


def _ma_cross(f: Features, p: dict) -> np.ndarray:
    return fx.ma_cross(f, int(p["fast"]), int(p["slow"]))


def _rsi_mr(f: Features, p: dict) -> np.ndarray:
    return fx.rsi_mean_reversion(f, int(p["period"]), float(p["level"]), 200)


def _bollinger_mr(f: Features, p: dict) -> np.ndarray:
    return fx.bollinger_reversion(f, 20, float(p["k"]))


def _donchian(f: Features, p: dict) -> np.ndarray:
    return fx.donchian(f, int(p["n"]))


def _sr_breakout(f: Features, p: dict) -> np.ndarray:
    return fx.sr_breakout(f)


def _momentum(f: Features, p: dict) -> np.ndarray:
    return fx.momentum(f, int(p["n"]), float(p["thr"]))


def _atr_expansion(f: Features, p: dict) -> np.ndarray:
    return fx.atr_expansion(f, float(p["k"]))


#: Семейства (для проверок скептика «зависимость от одного режима» и для ролей 3D: Trend / Breakout /
#: Reversal / Mean Reversion / Momentum Researcher — это фильтр каталога, а не отдельные программы).
FAMILIES = {"breakout": "breakout", "breakout_trend": "breakout", "bull_flag": "trend", "ma_reclaim": "reversal",
            "oversold_bounce": "reversal", "scanner_score": "composite", "ema_trend": "trend",
            "ma_cross": "trend", "rsi_mr": "mean_reversion", "bollinger_mr": "mean_reversion",
            "donchian": "breakout", "sr_breakout": "breakout", "momentum": "momentum",
            "atr_expansion": "momentum"}

#: Соответствия и почему стратегии НЕ дублируют друг друга (Phase 04.1 §5).
EQUIVALENCE = {
    "ma_cross": "MA Crossover с fast=1 математически равен ma_reclaim (цена пересекает SMA) — поэтому fast ≥ 20; "
                "ma_reclaim остаётся отдельной гипотезой сканера.",
    "donchian": "Канал по максимумам HIGH; breakout сканера — по закрытиям. max(high) ≥ max(close), поэтому "
                "сигналы Donchian — подмножество сигналов breakout при том же N (не эквивалентны).",
    "sr_breakout": "Уровень — подтверждённый свинг-максимум (как у Score сканера), а не скользящий максимум "
                   "закрытий (breakout).",
    "ema_trend": "Близко к ma_reclaim, но EMA и обязательный фильтр тренда EMA(fast) > EMA(slow); "
                 "breakout_trend — пробой, а не возврат к EMA.",
    "rsi_mr": "oversold_bounce требует RSI(14) < уровня на ПРОШЛОМ баре и рост текущего бара; rsi_mr — короткий "
              "RSI(2–3) в восходящем тренде (выше SMA200), без условия роста.",
    "bollinger_mr": "Возврат внутрь нижней полосы ±kσ — порог зависит от волатильности, у RSI — нет.",
    "momentum": "Пересечение порога доходности за n баров — не пробой уровня (breakout) и не пересечение средних.",
    "atr_expansion": "Импульс одного бара относительно ATR — без уровня и без средней.",
}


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
    # ---- Phase 04.1: классическая библиотека (исследовательские гипотезы, без права торговли)
    Strategy("ema_trend", "1.0.0", "EMA Trend Following",
             "EMA(fast) > EMA(slow), закрытие пересекло EMA(fast) снизу вверх.",
             "классика; см. EQUIVALENCE", _ema_trend,
             defaults={"fast": 20, "slow": 50}, grid={"slow": [50, 200]}),
    Strategy("ma_cross", "1.0.0", "MA Crossover",
             "SMA(fast) пересекла SMA(slow) снизу вверх.",
             "классика; см. EQUIVALENCE", _ma_cross,
             defaults={"fast": 20, "slow": 100}, grid={"fast": [20, 50], "slow": [100, 200]}),
    Strategy("rsi_mr", "1.0.0", "RSI Mean Reversion",
             "RSI(period) < level при закрытии выше SMA200.",
             "классика (короткий RSI в тренде); см. EQUIVALENCE", _rsi_mr,
             defaults={"period": 2, "level": 10.0}, grid={"period": [2, 3], "level": [5.0, 10.0]}),
    Strategy("bollinger_mr", "1.0.0", "Bollinger Mean Reversion",
             "Прошлое закрытие ниже нижней полосы Боллинджера (20, k), текущее — снова выше.",
             "классика; см. EQUIVALENCE", _bollinger_mr,
             defaults={"k": 2.0}, grid={"k": [2.0, 2.5]}),
    Strategy("donchian", "1.0.0", "Donchian Breakout",
             "Закрытие выше максимума HIGH предыдущих n баров.",
             "классика (канал Дончиана); см. EQUIVALENCE", _donchian,
             defaults={"n": 20}, grid={"n": [20, 55]}),
    Strategy("sr_breakout", "1.0.0", "Support/Resistance Breakout",
             "Закрытие выше подтверждённого свинг-сопротивления, известного на прошлом баре.",
             "уровни как у Score сканера (_confirmed_levels); см. EQUIVALENCE", _sr_breakout),
    Strategy("momentum", "1.0.0", "Momentum",
             "Доходность за n баров пересекла порог thr снизу вверх.",
             "классика (time-series momentum); см. EQUIVALENCE", _momentum,
             defaults={"n": 20, "thr": 0.05}, grid={"n": [20, 50], "thr": [0.05, 0.10]}),
    Strategy("atr_expansion", "1.0.0", "ATR Volatility Expansion",
             "Рост закрытия за бар больше k·ATR(14) прошлого бара.",
             "классика (волатильностный импульс); см. EQUIVALENCE", _atr_expansion,
             defaults={"k": 1.5}, grid={"k": [1.0, 1.5, 2.0]}),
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
             "defaults": s.params(), "grid_size": len(s.param_grid()), "family": FAMILIES.get(s.name),
             "equivalence": EQUIVALENCE.get(s.name)} for s in STRATEGIES.values()]
