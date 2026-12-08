"""Журнал решений ролей корпорации в исследовании MT5.

Роли — существующие должности корпорации (`corp/registry.py`), новых не создаётся. Каждая запись помечена
`kind = "program"`: решения принимают детерминированные алгоритмы этого пакета по фиксированным правилам,
а не независимые LLM-агенты.

Порядок: Market Scanner → Technical/Regime Analyst → Strategy Developer → Backtesting Engine →
Quant Researcher → Skeptic → Risk Manager → Portfolio Manager → Performance Analyst → AI Director.
"""
from __future__ import annotations

import time

ROLES = {
    "market_research.market_scanner": "Сканер рынка",
    "intelligence.technical_analyst": "Технический аналитик",
    "intelligence.regime_analyst": "Аналитик режима рынка",
    "strategy_lab.strategy_developer": "Разработчик стратегий",
    "strategy_lab.backtesting_engine": "Бэктест",
    "market_research.quant_researcher": "Квант-исследователь",
    "strategy_lab.skeptic": "Скептик стратегий",
    "risk.risk_manager": "Риск-менеджер",
    "risk.portfolio_manager": "Портфельный менеджер",
    "risk.performance_analyst": "Аналитик результатов",
    "ai_management.ai_director": "Директор",
}
KIND = "program"
KIND_NOTE = "детерминированный алгоритм по фиксированным правилам, не LLM-агент"


class Journal:
    def __init__(self, clock=time.time):
        self.clock = clock
        self.items: list[dict] = []

    def add(self, role: str, text: str, *, ref: str | None = None) -> None:
        if role not in ROLES:
            raise KeyError(f"неизвестная роль {role}")
        self.items.append({"at": round(self.clock(), 3), "role": role, "role_ru": ROLES[role], "kind": KIND,
                           "text": text, "ref": ref})

    def to_list(self) -> list[dict]:
        return list(self.items)
