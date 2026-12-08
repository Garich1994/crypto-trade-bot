"""Agent Registry: каталог «сотрудников» виртуальной корпорации.

Правила:
- агент — это реальный модуль кода с проверяемым входом и выходом; вид (`agent_kind`) называет его честно:
  алгоритм — `algorithmic`, служба — `service`, координатор — `coordinator`, риск-гейт — `risk_gate`,
  подтверждение человеком — `human_approval`, языковая модель — `llm` (сейчас ни одного: LLM не подключены);
- роль без реализации регистрируется со статусом `planned`/`unavailable` и `enabled=False`, у неё нет
  обработчика, и оркестратор не может поставить ей задачу (нет фиктивных «работающих сотрудников»);
- критические службы безопасности (`critical=True`) нельзя выключить обычным переключателем;
- ни у одного агента нет права на реальные торговые операции (`trade.execute` не существует в списке прав).
"""
from __future__ import annotations

import json
import sqlite3
import threading
from dataclasses import asdict, dataclass, field

KINDS = ("algorithmic", "service", "llm", "coordinator", "risk_gate", "human_approval")
STATUSES = ("active", "planned", "unavailable", "disabled")
#: допустимые права агентов. Права на торговлю или ключи бирж здесь нет и быть не может.
PERMISSIONS = ("data.fetch.public", "data.read", "data.store", "research.run", "report.write", "events.write",
               "handoff.send", "validate", "risk.review", "approval.request")
DEPARTMENTS = {
    "owner_office": "Кабинет владельца", "ai_management": "AI Management", "data_center": "Data Center",
    "intelligence": "Market Intelligence", "market_research": "Market Research", "strategy_lab": "Strategy Lab",
    "risk": "Risk Management", "regulatory": "Regulatory Intelligence", "operations": "Operations",
    "finance": "Finance",
}


class RegistryError(Exception):
    pass


@dataclass(frozen=True)
class AgentSpec:
    agent_id: str
    department_id: str
    role: str
    display_name: str
    agent_kind: str
    capabilities: tuple
    permissions: tuple
    dependencies: tuple = ()
    input_schema: dict = field(default_factory=dict)
    output_schema: dict = field(default_factory=dict)
    resource_limits: dict = field(default_factory=lambda: {"timeout_s": 60, "max_memory_mb": 256})
    operational_status: str = "active"
    enabled: bool = True
    version: str = "1"
    supported_workflows: tuple = ()
    critical: bool = False
    implementation: str | None = None        # модуль:функция; у planned/unavailable — None

    def validate(self) -> None:
        if self.agent_kind not in KINDS:
            raise RegistryError(f"{self.agent_id}: неизвестный вид {self.agent_kind}")
        if self.department_id not in DEPARTMENTS:
            raise RegistryError(f"{self.agent_id}: неизвестный отдел {self.department_id}")
        if self.operational_status not in STATUSES:
            raise RegistryError(f"{self.agent_id}: неизвестный статус")
        bad = set(self.permissions) - set(PERMISSIONS)
        if bad:
            raise RegistryError(f"{self.agent_id}: недопустимые права {sorted(bad)}")
        if self.operational_status in ("planned", "unavailable") and (self.enabled or self.implementation):
            raise RegistryError(f"{self.agent_id}: нереализованная роль не может быть включена")
        if self.operational_status == "active" and not self.implementation:
            raise RegistryError(f"{self.agent_id}: активный агент без реализации")
        if self.agent_kind == "llm" and self.operational_status == "active":
            raise RegistryError(f"{self.agent_id}: LLM-агенты не подключены (Phase 07, бюджет $0)")


def _obj(o: str, r: dict) -> dict:
    return {"type": "object", "title": o, "properties": r}


#: Каталог Phase 07. Реализованные агенты указывают на реальные функции; остальные — planned.
CATALOG: tuple[AgentSpec, ...] = (
    AgentSpec("ai_management.ai_director", "ai_management", "AI Director", "Директор", "coordinator",
              ("оценка отделов", "недостающие данные", "план ≤ 5 задач в сутки с бюджетом", "ресурсы",
               "сводка владельцу"),
              ("data.read", "events.write", "report.write", "handoff.send"),
              resource_limits={"timeout_s": 60, "max_memory_mb": 128},
              supported_workflows=("director_review",), implementation="corp.director:make_handler"),
    AgentSpec("ai_management.ai_coordinator", "ai_management", "AI Coordinator", "Координатор", "coordinator",
              ("выбор модулей", "проверка данных", "создание задач", "сбор результатов", "отчёт"),
              ("events.write", "handoff.send", "report.write", "data.read"),
              input_schema=_obj("request", {"kind": "string", "params": "object"}),
              output_schema=_obj("report", {"sections": "array", "missing_data": "array"}),
              supported_workflows=("macro_brief", "calendar", "market_review", "trading_research"),
              implementation="corp.coordinator:Coordinator"),
    AgentSpec("data_center.bls_collector", "data_center", "Data Collector", "Сборщик BLS", "service",
              ("CPI", "core CPI", "безработица"), ("data.fetch.public", "data.store", "events.write"),
              input_schema=_obj("bls_request", {"series": "array", "start_year": "int", "end_year": "int"}),
              output_schema=_obj("observations", {"stored": "int", "provenance": "object"}),
              resource_limits={"timeout_s": 60, "max_memory_mb": 64, "requests_per_day": 25},
              supported_workflows=("macro_brief", "calendar"), implementation="corp.collectors.bls:collect"),
    AgentSpec("data_center.nyfed_collector", "data_center", "Data Collector", "Сборщик NY Fed (EFFR)", "service",
              ("эффективная ставка ФРС",), ("data.fetch.public", "data.store", "events.write"),
              resource_limits={"timeout_s": 30, "max_memory_mb": 32},
              supported_workflows=("macro_brief",), implementation="corp.collectors.nyfed:collect"),
    AgentSpec("data_center.fed_calendar", "data_center", "Data Collector", "Календарь FOMC", "service",
              ("расписание заседаний FOMC",), ("data.store", "events.write"),
              supported_workflows=("macro_brief", "calendar"), implementation="corp.collectors.fed:load_calendar"),
    AgentSpec("data_center.eurostat_collector", "data_center", "Data Collector", "Сборщик Eurostat (HICP)",
              "service", ("инфляция еврозоны",), ("data.fetch.public", "data.store", "events.write"),
              resource_limits={"timeout_s": 30, "max_memory_mb": 64},
              supported_workflows=("macro_brief",), implementation="corp.collectors.eurostat:collect"),
    # Ставки ЕЦБ (сайт ecb.europa.eu) по-прежнему недоступны; роль собирает справочные курсы ЕЦБ через
    # разрешённый ECB Data Portal (data-api.ecb.europa.eu) в workflow global_markets.
    AgentSpec("data_center.ecb_collector", "data_center", "Data Collector", "Сборщик ЕЦБ (справочные курсы)",
              "service", ("справочные курсы ЕЦБ: EUR к USD, GBP, JPY, CHF",),
              ("data.fetch.public", "data.store", "events.write"),
              resource_limits={"timeout_s": 60, "max_memory_mb": 64, "requests_per_run": 1},
              supported_workflows=("global_markets",), implementation="corp.collectors.ecb:collect"),
    AgentSpec("data_center.global_markets_collector", "data_center", "Data Collector",
              "Сборщик глобальных рынков (официальные источники)", "service",
              ("кривая казначейства США (номинальная и реальная)", "курсы и индекс доллара ФРС H.10",
               "спот нефти, газа и нефтепродуктов EIA", "месячные цены металлов и сырья Всемирного банка"),
              ("data.fetch.public", "data.store", "events.write", "handoff.send"),
              resource_limits={"timeout_s": 180, "max_memory_mb": 128, "requests_per_run": 12},
              supported_workflows=("global_markets",), implementation="corp.global_desk:GlobalDesk.h_collect"),
    AgentSpec("intelligence.macro_analyst", "intelligence", "Macro Analyst", "Макроаналитик", "algorithmic",
              ("изменения год к году", "пересмотры", "предстоящие публикации"), ("data.read", "events.write",
                                                                               "handoff.send"),
              dependencies=("data_center.bls_collector",), supported_workflows=("macro_brief",),
              implementation="corp.analysts:macro_analyst"),
    AgentSpec("intelligence.market_intelligence_coordinator", "intelligence", "Market Intelligence Coordinator",
              "Координатор Market Intelligence", "algorithmic", ("сведение выводов", "учёт отсутствующих данных"),
              ("data.read", "events.write", "handoff.send"), dependencies=("intelligence.macro_analyst",),
              supported_workflows=("macro_brief",), implementation="corp.analysts:mi_coordinator"),
    # Код Phase 06 (market_intel.director.run) существует, но в оркестратор корпорации не подключён: для него нет
    # разрешённых рыночных рядов в этом контуре. Поэтому — unavailable, а не «активный сотрудник без работы».
    AgentSpec("intelligence.market_intelligence_director", "intelligence", "Market Intelligence Director",
              "Директор Market Intelligence (Phase 06, не подключён)", "algorithmic",
              ("режим", "волатильность", "ликвидность", "аномалии", "гипотезы"), (),
              supported_workflows=("market_intel",), operational_status="unavailable", enabled=False),
    # --- Private AI Corporation: рыночный отдел (workflow market_review, только владелец, данные Gemini) ---
    AgentSpec("data_center.private_market_collector", "data_center", "Market Data Collector",
              "Сборщик рынка Gemini (личный режим)", "service", ("свечи 1ч BTC/ETH/SOL-USD", "снимок стакана"),
              ("data.fetch.public", "data.store", "events.write", "handoff.send"),
              output_schema=_obj("dataset_ref", {"start_ms": "int", "end_ms": "int", "symbols": "object"}),
              resource_limits={"timeout_s": 180, "max_memory_mb": 128, "requests_per_run": 6},
              supported_workflows=("market_review", "trading_research"), implementation="corp.market_desk:MarketDesk.h_collect"),
    AgentSpec("data_center.data_quality_inspector", "data_center", "Data Quality Inspector",
              "Контролёр качества данных", "algorithmic", ("покрытие", "пропуски", "дубли", "закрытые свечи"),
              ("data.read", "events.write", "handoff.send"), supported_workflows=("market_review", "trading_research"),
              implementation="corp.market_desk:MarketDesk.h_quality"),
    AgentSpec("market_research.market_scanner", "market_research", "Market Scanner", "Сканер рынка",
              "algorithmic", ("правила сканера", "структуры"), ("data.read", "events.write", "handoff.send"),
              supported_workflows=("market_review", "trading_research"), implementation="corp.market_desk:MarketDesk.h_scan"),
    AgentSpec("intelligence.technical_analyst", "intelligence", "Technical Analyst", "Технический аналитик",
              "algorithmic", ("EMA", "RSI", "MACD", "ATR", "уровни"), ("data.read", "events.write", "handoff.send"),
              supported_workflows=("market_review", "trading_research"), implementation="corp.market_desk:MarketDesk.h_ta"),
    AgentSpec("intelligence.liquidity_analyst", "intelligence", "Liquidity Analyst", "Аналитик ликвидности",
              "algorithmic", ("оборот", "спред", "глубина стакана", "издержки полного круга"),
              ("data.read", "events.write", "handoff.send"), supported_workflows=("market_review", "trading_research"),
              implementation="corp.market_desk:MarketDesk.h_liquidity"),
    AgentSpec("intelligence.volatility_analyst", "intelligence", "Volatility Analyst", "Аналитик волатильности",
              "algorithmic", ("реализованная волатильность", "ATR", "кластеры"), ("data.read", "events.write",
                                                                                  "handoff.send"),
              supported_workflows=("market_review", "trading_research"), implementation="corp.market_desk:MarketDesk.h_volatility"),
    AgentSpec("intelligence.regime_analyst", "intelligence", "Market Regime Analyst", "Аналитик режима рынка",
              "algorithmic", ("режим по правилам",), ("data.read", "events.write", "handoff.send"),
              supported_workflows=("market_review", "trading_research"), implementation="corp.market_desk:MarketDesk.h_regime"),
    AgentSpec("intelligence.correlation_analyst", "intelligence", "Correlation Analyst", "Аналитик корреляций",
              "algorithmic", ("корреляции доходностей", "кластеры", "межрыночные связи: скользящие корреляции, "
                              "опережение-запаздывание, режимы, расхождения"), ("data.read", "events.write", "handoff.send"),
              supported_workflows=("market_review", "trading_research", "global_markets"),
              implementation="corp.market_desk:MarketDesk.h_correlation"),
    # --- Торговая команда (workflow trading_research, только владелец; исполнение только виртуальное) ---
    AgentSpec("market_research.quant_researcher", "market_research", "Quant Researcher", "Квант-исследователь",
              "algorithmic", ("повестка исследования из фактов рынка", "выбор таймфрейма по издержкам",
                              "семейства гипотез из каталога"), ("data.read", "research.run", "events.write",
                                                                 "handoff.send"),
              dependencies=("risk.risk_manager", "intelligence.regime_analyst"), supported_workflows=("trading_research",),
              implementation="corp.trading_desk:TradingDesk.h_quant"),
    AgentSpec("strategy_lab.strategy_developer", "strategy_lab", "Strategy Developer", "Разработчик стратегий",
              "algorithmic", ("спецификации стратегий", "версия и хэш кода", "сетка параметров"),
              ("research.run", "events.write", "handoff.send"), supported_workflows=("trading_research",),
              implementation="corp.trading_desk:TradingDesk.h_develop"),
    AgentSpec("strategy_lab.skeptic", "strategy_lab", "Skeptic Agent", "Скептик стратегий", "risk_gate",
              ("независимый пересчёт OOS", "правила допуска", "отказ по умолчанию"),
              ("validate", "events.write", "handoff.send"), supported_workflows=("trading_research",),
              resource_limits={"timeout_s": 300, "max_memory_mb": 512},
              implementation="corp.trading_desk:TradingDesk.h_skeptic"),
    AgentSpec("risk.portfolio_manager", "risk", "Portfolio Manager", "Портфельный менеджер", "algorithmic",
              ("распределение виртуального капитала", "лимиты позиций", "учёт корреляции", "пустой портфель"),
              ("data.read", "risk.review", "events.write", "handoff.send"), supported_workflows=("trading_research",),
              implementation="corp.trading_desk:TradingDesk.h_portfolio"),
    AgentSpec("risk.paper_execution", "risk", "Paper Execution Agent", "Виртуальное исполнение (личный режим)",
              "algorithmic", ("стакан", "комиссии", "частичные исполнения", "только экспериментальный контур"),
              ("data.read", "events.write", "handoff.send"), supported_workflows=("trading_research",),
              implementation="corp.trading_desk:TradingDesk.h_paper"),
    AgentSpec("risk.performance_analyst", "risk", "Performance Analyst", "Аналитик результатов", "algorithmic",
              ("P&L", "просадка", "комиссии", "результаты исследований"), ("data.read", "events.write",
                                                                            "handoff.send"),
              supported_workflows=("trading_research",), implementation="corp.trading_desk:TradingDesk.h_performance"),
    AgentSpec("finance.financial_controller", "finance", "Financial Controller", "Финансовый контролёр",
              "risk_gate", ("сверка виртуального учёта", "соблюдение лимитов", "расходы проекта"),
              ("data.read", "validate", "events.write", "handoff.send"), supported_workflows=("trading_research",),
              implementation="corp.trading_desk:TradingDesk.h_finance"),
    AgentSpec("market_research.arbitrage_analyst", "market_research", "Arbitrage Analyst", "Аналитик арбитража",
              "algorithmic", ("межбиржевое наблюдение Gemini ↔ Binance.US на реальных стаканах",
                              "треугольные циклы Gemini", "окна и их длительность, комиссии площадок"),
              ("data.fetch.public", "data.read", "events.write", "handoff.send"),
              resource_limits={"timeout_s": 300, "max_memory_mb": 128, "requests_per_run": 60},
              supported_workflows=("arbitrage_watch",), implementation="corp.arbitrage_desk:ArbitrageDesk.h_watch"),
    AgentSpec("intelligence.news_analyst", "intelligence", "News Analyst", "Новостной аналитик", "algorithmic",
              ("RSS ФРС/EIA/ЕЦБ", "дедупликация", "классификация по таблице правил"),
              ("data.fetch.public", "data.store", "events.write", "handoff.send"),
              resource_limits={"timeout_s": 120, "max_memory_mb": 64, "requests_per_run": 4},
              supported_workflows=("news_scan",), implementation="corp.news:make_handler"),
    AgentSpec("intelligence.onchain_analyst", "intelligence", "On-chain Analyst", "On-chain аналитик", "algorithmic",
              ("состояние пула Uniswap v3", "объём DEX и ликвидность", "крупные потоки (без атрибуции адресов)",
               "активность сети", "аномалии (медиана/MAD)"),
              ("data.fetch.public", "data.read", "events.write", "handoff.send"),
              input_schema=_obj("onchain_request", {"snapshot": "object", "symbol": "string", "blocks": "int",
                                                    "large_threshold": "number"}),
              output_schema=_obj("onchain_report", {"status": "string", "dex_activity": "object",
                                                    "large_flows": "array", "anomalies": "object",
                                                    "attribution": "string"}),
              resource_limits={"timeout_s": 120, "max_memory_mb": 128, "requests_per_run": 12},
              supported_workflows=("onchain_review",), implementation="corp.onchain:h_onchain"),
    AgentSpec("regulatory.regulatory_monitor", "regulatory", "Regulatory Monitor", "Регуляторный монитор",
              "service", ("публикации ФРС",), ("data.fetch.public", "data.store", "events.write"),
              supported_workflows=("macro_brief",), implementation="corp.regulatory:scan"),
    # Дубль роли Quant Researcher (Phase 07): не реализуется отдельно, ID сохранён для совместимости журнала и 3D.
    AgentSpec("market_research.strategy_researcher", "market_research", "Strategy Researcher",
              "Исследователь стратегий (роль объединена с Quant Researcher)", "algorithmic",
              ("объединено с market_research.quant_researcher",), (), operational_status="unavailable",
              enabled=False),
    AgentSpec("strategy_lab.backtesting_engine", "strategy_lab", "Backtesting Engine", "Бэктест", "algorithmic",
              ("предрегистрация", "перебор in-sample", "однократный OOS", "издержки площадки", "maker-модель"),
              ("data.read", "research.run", "events.write", "handoff.send"), supported_workflows=("trading_research",),
              resource_limits={"timeout_s": 600, "max_memory_mb": 1024},
              implementation="corp.trading_desk:TradingDesk.h_backtest"),
    AgentSpec("risk.independent_validator", "risk", "Independent Validation", "Независимая проверка (Skeptic)",
              "risk_gate", ("проверка происхождения", "проверка полноты", "проверка выводов"),
              ("validate", "events.write", "handoff.send"), supported_workflows=("macro_brief", "market_review", "trading_research"),
              implementation="corp.validation:validate", critical=True),
    AgentSpec("risk.risk_manager", "risk", "Risk Manager", "Риск-менеджер", "risk_gate",
              ("запрет торговых разрешений", "ограничения выводов"), ("risk.review", "events.write",
                                                                      "handoff.send"),
              supported_workflows=("macro_brief", "market_review", "trading_research"),
              implementation="corp.validation:risk_review",
              critical=True),
    AgentSpec("owner_office.owner_approval", "owner_office", "Owner Approval", "Подтверждение владельца",
              "human_approval", ("ручное подтверждение",), ("approval.request",),
              supported_workflows=("macro_brief",), implementation="corp.orchestrator:human_gate"),
    AgentSpec("operations.scheduler", "operations", "Scheduler", "Планировщик", "service",
              ("периодические задания",), ("events.write",), implementation="corp.scheduler:Scheduler",
              critical=True),
    AgentSpec("operations.event_journal", "operations", "Event Journal", "Журнал событий", "service",
              ("хранение событий",), ("events.write",), implementation="corp.journal:EventJournal", critical=True),
)

_TABLE = """
CREATE TABLE IF NOT EXISTS agent_registry (
    agent_id TEXT PRIMARY KEY, spec TEXT NOT NULL, enabled INTEGER NOT NULL, changed_by INTEGER, changed_ts TEXT
);
"""


class AgentRegistry:
    def __init__(self, path: str = ":memory:", catalog=CATALOG):
        self._lock = threading.RLock()
        self._con = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._con.row_factory = sqlite3.Row
        self._con.executescript(_TABLE)
        self._specs: dict[str, AgentSpec] = {}
        for s in catalog:
            s.validate()
            if s.agent_id in self._specs:
                raise RegistryError(f"дубль agent_id {s.agent_id}")
            self._specs[s.agent_id] = s
            # описание обновляется при старте; включение/выключение ВЛАДЕЛЬЦЕМ (changed_by задан) сохраняется.
            # Если владелец не трогал переключатель, «включён» следует каталогу: роль, которая была вакансией и
            # стала рабочей в новой версии, включается; роль, ставшая недоступной, выключается.
            self._con.execute("INSERT INTO agent_registry(agent_id, spec, enabled) VALUES (?,?,?) "
                              "ON CONFLICT(agent_id) DO UPDATE SET spec=excluded.spec, enabled=CASE WHEN "
                              "agent_registry.changed_by IS NULL THEN excluded.enabled ELSE agent_registry.enabled END",
                              (s.agent_id, json.dumps(asdict(s), ensure_ascii=False, default=list), int(s.enabled)))
        for s in catalog:
            for d in s.dependencies:
                if d not in self._specs:
                    raise RegistryError(f"{s.agent_id}: неизвестная зависимость {d}")

    def get(self, agent_id: str) -> AgentSpec:
        if agent_id not in self._specs:
            raise RegistryError(f"неизвестный агент {agent_id}")
        return self._specs[agent_id]

    def is_enabled(self, agent_id: str) -> bool:
        s = self.get(agent_id)
        if s.operational_status in ("planned", "unavailable"):
            return False
        with self._lock:                       # одно соединение на все потоки — только под блокировкой
            r = self._con.execute("SELECT enabled FROM agent_registry WHERE agent_id=?", (agent_id,)).fetchone()
        return bool(r and r["enabled"])

    def runnable(self, agent_id: str) -> bool:
        s = self.get(agent_id)
        return s.operational_status == "active" and bool(s.implementation) and self.is_enabled(agent_id)

    def set_enabled(self, agent_id: str, enabled: bool, *, actor_id: int | None, ts: str) -> None:
        s = self.get(agent_id)
        if s.critical and not enabled:
            raise RegistryError("критическую службу безопасности нельзя выключить обычным переключателем")
        if s.operational_status in ("planned", "unavailable") and enabled:
            raise RegistryError("роль не реализована — включить нельзя")
        with self._lock:
            self._con.execute("UPDATE agent_registry SET enabled=?, changed_by=?, changed_ts=? WHERE agent_id=?",
                              (int(bool(enabled)), actor_id, ts, agent_id))

    def all(self) -> list[dict]:
        out = []
        for aid, s in self._specs.items():
            d = asdict(s)
            d["enabled"] = self.is_enabled(aid)
            d["runnable"] = self.runnable(aid)
            d["department_name"] = DEPARTMENTS[s.department_id]
            out.append(d)
        return out
