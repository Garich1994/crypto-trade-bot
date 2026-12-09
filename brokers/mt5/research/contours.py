"""Пять вычислительных контуров торгового интеллекта (директива QUANT INTELLIGENCE §2).

Контуры — группировка СУЩЕСТВУЮЩИХ ролей (идентификаторы сотрудников не меняются, новых нет) и модулей,
которые эти роли исполняют. Каждая роль принадлежит ровно одному контуру (проверяется тестом).
"""
from __future__ import annotations

CONTOURS: dict[str, dict] = {
    "data_intelligence": {
        "title": "Data Intelligence",
        "roles": ("market_research.market_scanner", "intelligence.technical_analyst", "intelligence.regime_analyst",
                  "intelligence.volatility_analyst"),
        "modules": ("brokers/mt5/history.py", "brokers/mt5/servertime.py", "brokers/mt5/research/dataaudit.py",
                    "brokers/mt5/research/features.py"),
        "duty": "закрытые бары в UTC, время сервера и DST, качество данных, причинные признаки, режим рынка"},
    "alpha_discovery": {
        "title": "Alpha Discovery",
        "roles": ("market_research.quant_researcher", "strategy_lab.strategy_developer"),
        "modules": ("brokers/mt5/research/discovery.py", "brokers/mt5/research/families.py"),
        "duty": "каталог гипотез с экономическим обоснованием, база знаний, ограниченные сетки"},
    "quant_validation": {
        "title": "Quant Validation",
        "roles": ("strategy_lab.backtesting_engine", "strategy_lab.skeptic"),
        "modules": ("brokers/mt5/research/simulator.py", "brokers/mt5/research/protocol.py",
                    "brokers/mt5/research/lookahead.py", "strategy_lab/overfit.py", "strategy_lab/stats.py",
                    "strategy_lab/registry.py"),
        "duty": "издержки, IS/WF/OOS, look-ahead, PBO/CPCV/DSR, множественное тестирование, реестр"},
    "portfolio_risk": {
        "title": "Portfolio & Risk",
        "roles": ("risk.risk_manager", "risk.portfolio_manager"),
        "modules": ("brokers/mt5/research/portfolio.py", "brokers/mt5/research/portfolio_intel.py"),
        "duty": "размер по риску и лимитам владельца, корреляции, валютная экспозиция, концентрация"},
    "execution_learning": {
        "title": "Execution & Learning",
        "roles": ("risk.paper_execution", "risk.performance_analyst", "ai_management.ai_director"),
        "modules": ("brokers/mt5/desk.py", "brokers/mt5/demo_engine.py", "brokers/mt5/research/forward.py",
                    "brokers/mt5/research/tca.py"),
        "duty": "демо-исполнение после разрешения владельца, TCA, проспективное наблюдение, выводы и предложения"},
}

#: Дублирование, найденное аудитом, и как оно устранено (для отчёта и документации)
DUPLICATION = (
    {"what": "три реализации бутстрепа (stats — блочный, metrics — стационарный, montecarlo)",
     "action": "новые проверки используют существующий metrics.stationary_bootstrap; третья копия не создавалась"},
    {"what": "опорный спред: исследование — медиана НЕНУЛЕВЫХ спредов, отдел — медиана последних баров вместе с "
             "нулями и по D1 (минимум за день)",
     "action": "отдел: медиана ненулевых; для D1/H4 — по M15"},
    {"what": "загрузка соседей: исследование — вся вселенная, отдел — только коррелированный сосед",
     "action": "семействам из NEEDS_UNIVERSE отдел загружает вселенную исследования"},
)


def contour_of(role: str) -> str | None:
    for k, v in CONTOURS.items():
        if role in v["roles"]:
            return k
    return None
