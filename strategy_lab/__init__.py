"""Strategy Laboratory (Phase 04): гипотезы как код, point-in-time признаки, реестр, in-sample/OOS, честная статистика.

Исследовательский инструмент: не исполняет ордера, не выдаёт рекомендаций, не обещает прибыль.
"""
from strategy_lab.lab import run_study
from strategy_lab.registry import Registry, RegistryError
from strategy_lab.simulator import Costs, Trade, simulate
from strategy_lab.strategies import STRATEGIES, Strategy, catalog, get

__all__ = ["run_study", "Registry", "RegistryError", "Costs", "Trade", "simulate", "STRATEGIES", "Strategy",
           "catalog", "get"]
