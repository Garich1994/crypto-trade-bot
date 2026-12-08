"""Аудит сотрудников виртуальной корпорации: что каждый реально делает, на чём, с кем взаимодействует, чего не умеет.

Честная классификация (`nature`):
- `math` — математический/статистический расчёт (индикаторы, бэктест, метрики, расчёт издержек);
- `rules` — детерминированные правила (проверки, допуски, лимиты, маршрутизация задач);
- `service` — сбор/хранение данных или инфраструктура;
- `human` — решение принимает человек (владелец);
- `llm` — языковая модель. Сейчас ни один сотрудник не является LLM-агентом: обычный программный модуль
  не называется «автономным LLM-агентом».

Взаимодействия вычисляются из реальных цепочек задач (`interactions()`), а не описываются вручную.
"""
from __future__ import annotations

NATURES = ("math", "rules", "service", "human", "llm")

#: agent_id → (nature, sources, tools/код, ограничения, критерий готовности, блокер|None)
AUDIT: dict[str, tuple] = {
    "ai_management.ai_director": (
        "rules", "реестр, история задач оркестратора, журнал событий, MacroStore, NewsStore", "corp/director.py",
        "детерминированные правила без LLM; ≤ 5 задач в сутки, только calendar/macro_brief/news_scan; без прогнозов "
        "и торговых прав", "сводка владельцу и план с бюджетами; подача идемпотентна (один вид в сутки)", None),
    "ai_management.ai_coordinator": (
        "rules", "реестр, журнал событий", "corp/coordinator.py, corp/orchestrator.py",
        "маршрутизирует только известные виды исследований (macro_brief, calendar, market_review, trading_research, "
        "news_scan, director_review, global_markets)",
        "все виды workflow запускаются, доходят до отчёта, ошибки видны владельцу", None),
    "data_center.bls_collector": (
        "service", "BLS Public Data API v1 (без ключа)", "corp/collectors/bls.py", "лимит запросов BLS v1; задержка публикаций",
        "свежие CPI/безработица с датой публикации", None),
    "data_center.nyfed_collector": ("service", "NY Fed Markets API (EFFR)", "corp/collectors/nyfed.py", "только EFFR",
                                    "свежая ставка с датой", None),
    "data_center.fed_calendar": ("service", "federalreserve.gov (календарь FOMC)", "corp/collectors/fed.py",
                                 "календарь на год вперёд", "даты заседаний совпадают с официальной страницей", None),
    "data_center.eurostat_collector": ("service", "Eurostat API (HICP)", "corp/collectors/eurostat.py", "только HICP",
                                       "свежий HICP с датой", None),
    "data_center.ecb_collector": (
        "service", "ECB Data Portal (data-api.ecb.europa.eu), справочные курсы EXR", "corp/collectors/ecb.py",
        "только справочные курсы EUR к USD/GBP/JPY/CHF (индикативные, раз в рабочий день); ставки ЕЦБ не собираются",
        "свежие справочные курсы с датой в хранилище multiasset.db", None),
    "data_center.global_markets_collector": (
        "service", "Treasury (кривые), ФРС H.10 (курсы, индекс доллара), EIA (спот энергоносителей), "
                   "Всемирный банк (Pink Sheet)", "corp/global_desk.py, corp/collectors/{treasury,h10,eia,worldbank}.py",
        "официальные данные с задержкой: дневные (EOD/еженедельная публикация) и месячные; доходность — не цена; "
        "FRED с сервера недоступен и не обходится", "каждый источник отмечен ok/unavailable, ряды с датой и происхождением",
        None),
    "intelligence.macro_analyst": ("math", "результаты сборщиков макро", "corp/analysts.py",
                                   "год к году, пересмотры; без прогнозов", "выводы со ссылкой на ряд и дату", None),
    "intelligence.market_intelligence_coordinator": ("rules", "выводы аналитиков", "corp/analysts.py",
                                                     "сводит только переданные выводы", "в сводке видно, чего не хватает",
                                                     None),
    "intelligence.market_intelligence_director": (
        "math", "—", "market_intel/ (код Phase 06)", "в контуре корпорации не подключён",
        "разрешённые рыночные ряды в этом контуре",
        "его функции (режим, волатильность, ликвидность) уже выполняют активные аналитики рыночного отдела; "
        "подключение продублировало бы роли — оставлен вакансией без дублирования"),
    "data_center.private_market_collector": (
        "service", "Gemini public REST (личный режим владельца)", "corp/market_desk.py, market_data/",
        "1h свечи и снимок стакана BTC/ETH/SOL-USD; без ключей; данные только владельцу",
        "свежие закрытые свечи и стакан в личном хранилище", None),
    "data_center.data_quality_inspector": ("rules", "личное хранилище свечей", "corp/market_desk.py",
                                           "проверяет покрытие, пропуски, дубли, незакрытые свечи",
                                           "отчёт качества по каждому инструменту", None),
    "market_research.market_scanner": ("rules", "свечи 1h", "corp/market_desk.py", "фиксированные правила",
                                       "совпадения с правилами без формулировок-призывов", None),
    "intelligence.technical_analyst": ("math", "свечи 1h", "corp/market_desk.py", "EMA/RSI/MACD/ATR — описание, не прогноз",
                                       "индикаторы считаются на закрытых свечах", None),
    "intelligence.liquidity_analyst": ("math", "стакан Gemini", "corp/market_desk.py", "один снимок стакана",
                                       "спред, глубина, издержки круга", None),
    "intelligence.volatility_analyst": ("math", "свечи 1h", "corp/market_desk.py", "историческая волатильность",
                                        "ATR и реализованная волатильность", None),
    "intelligence.regime_analyst": ("rules", "свечи 1h", "corp/market_desk.py", "режим по правилам, не прогноз",
                                    "режим с объяснением правила", None),
    "intelligence.correlation_analyst": (
        "math", "свечи 1h Gemini; официальные ряды multiasset.db; дневные свечи BTC из журнала сборщика 24/7",
        "corp/market_desk.py, corp/intermarket.py (через corp/global_desk.py)",
        "корреляция ≠ причинность; доходность облигаций сравнивается изменением в б.п., не процентом цены; "
        "без индексов акций (нет разрешённого источника)",
        "матрица корреляций рынка и межрыночный отчёт с отметкой недоступных пар", None),
    "market_research.quant_researcher": (
        "rules", "отчёты рыночного отдела, реестр Strategy Lab", "corp/trading_desk.py (h_quant)",
        "выбирает повестку из фиксированного каталога семейств; новых идей сам не генерирует",
        "повестка исследования с обоснованием фактами рынка и издержками", None),
    "strategy_lab.strategy_developer": ("rules", "каталог семейств strategy_lab/lowfreq.py", "TradingDesk.h_develop",
                                        "спецификации только из каталога; код стратегий пишут люди",
                                        "версия, хэш кода и сетка параметров зафиксированы", None),
    "strategy_lab.backtesting_engine": (
        "math", "локальная дневная история Binance spot (вид use: research)", "strategy_lab/lowfreq.py, economics/",
        "исторические данные Binance ≠ площадка исполнения Gemini; maker-модель оптимистична (объём Binance)",
        "предрегистрация, однократный OOS, издержки площадки, повтор без переобучения", None),
    "strategy_lab.skeptic": ("rules", "результат бэктеста", "TradingDesk.h_skeptic (независимый пересчёт OOS)",
                             "отказ по умолчанию", "пересчёт совпадает; правила допуска выполнены", None),
    "risk.independent_validator": ("rules", "провенанс и выводы отчётов", "corp/validation.py",
                                   "проверяет полноту и происхождение", "каждый отчёт проверен", None),
    "risk.risk_manager": ("rules", "выводы, допуски Скептика", "corp/validation.py", "торговых разрешений не выдаёт",
                          "trading_permission всегда none", None),
    "risk.portfolio_manager": ("rules", "допуски риск-менеджера, целевые веса, корреляции", "TradingDesk.h_portfolio",
                               "только виртуальный экспериментальный контур; пустой портфель — норма",
                               "лимиты: позиция ≤ $1000, ≤ 3 позиций, суммарно ≤ $2000 при высокой корреляции", None),
    "risk.paper_execution": ("math", "живая котировка Gemini (если поток запущен)", "private_paper/simulator.py",
                             "без живой котировки не исполняет", "исполнение по стакану с комиссиями", None),
    "risk.performance_analyst": ("math", "виртуальный учёт, результаты исследований", "TradingDesk.h_performance",
                                 "только виртуальные результаты", "P&L, просадка, комиссии по книгам", None),
    "finance.financial_controller": ("rules", "виртуальный учёт", "TradingDesk.h_finance, PrivatePaper.reconcile",
                                     "сверяет виртуальный учёт и расходы проекта ($0)",
                                     "расхождения дают событие finance.mismatch", None),
    "market_research.arbitrage_analyst": (
        "math", "стаканы Gemini и Binance.US (личный режим владельца)",
        "economics/arbitrage.py, economics/xex_watch.py, economics/tri_watch.py, economics/arb_windows.py",
        "реальные наблюдения Gemini ↔ Binance.US и треугольных циклов Gemini выполняются отдельными запусками; "
        "при базовых комиссиях возможностей нет; DEX–DEX без разрешённого источника состояний второго пула",
        "регулярное наблюдение в workflow оркестратора с сохранением только сводок (без цен)",
        "наблюдения выполняются скриптами, а не задачей оркестратора; регулярный запуск не подключён"),
    "intelligence.news_analyst": (
        "rules", "RSS ФРС (press_all), EIA (press, Today in Energy), ЕЦБ (press); календарь BLS из MacroStore",
        "corp/news.py", "только заголовки; классификация по ключевым словам; Минфин/CFTC/SEC не опрашиваются",
        "записи с датой, ссылкой, сработавшим правилом и уровнем значимости", None),
    "intelligence.onchain_analyst": (
        "math", "Uniswap v3 + блоки Ethereum (PublicNode, без ключа); Chainlink ETH/USD Arbitrum (личный режим)",
        "corp/onchain.py", "окно ~300 блоков; общий мониторинг переводов вне Source Policy; адреса без атрибуции",
        "отчёт ok/partial/unavailable с причинами", None),
    "regulatory.regulatory_monitor": ("service", "федеральные публикации ФРС", "corp/regulatory.py",
                                      "SEC/CFTC/ECB/ESMA пропускаются с причиной", "список публикаций с датой", None),
    "market_research.strategy_researcher": (
        "rules", "—", "—", "роль объединена с market_research.quant_researcher (ID сохранён для 3D)",
        "—", "объединена — отдельной функции нет"),
    "owner_office.owner_approval": ("human", "решение владельца", "corp/orchestrator.py (human_gate)",
                                    "ждёт владельца без тайм-аута", "решение записано в журнал", None),
    "operations.scheduler": ("service", "расписание в SQLite", "corp/scheduler.py", "периодические задания",
                             "переживает перезапуск", None),
    "operations.event_journal": ("service", "события агентов", "corp/journal.py", "окно снимка 5000 событий",
                                 "события упорядочены, доступ по владельцу", None),
}

#: идентификаторы, которые 3D-команда реализовала по реестру v1 (20 рабочих мест, C:\CryptoPilot3D\contract07)
REGISTRY_3D_V1 = (
    "ai_management.ai_director", "ai_management.ai_coordinator", "data_center.bls_collector",
    "data_center.nyfed_collector", "data_center.fed_calendar", "data_center.eurostat_collector",
    "data_center.ecb_collector", "intelligence.macro_analyst", "intelligence.market_intelligence_coordinator",
    "intelligence.market_intelligence_director", "intelligence.news_analyst", "intelligence.onchain_analyst",
    "regulatory.regulatory_monitor", "market_research.strategy_researcher", "strategy_lab.backtesting_engine",
    "risk.independent_validator", "risk.risk_manager", "owner_office.owner_approval", "operations.scheduler",
    "operations.event_journal")

MERGED = {"market_research.strategy_researcher": "market_research.quant_researcher"}

MACRO_LINKS = {   # цепочки macro_brief/calendar (coordinator.py)
    "data_center.bls_collector": ["intelligence.macro_analyst"],
    "data_center.nyfed_collector": ["intelligence.macro_analyst"],
    "data_center.eurostat_collector": ["intelligence.macro_analyst"],
    "data_center.fed_calendar": ["intelligence.macro_analyst"],
    "intelligence.macro_analyst": ["intelligence.market_intelligence_coordinator"],
    "intelligence.market_intelligence_coordinator": ["risk.independent_validator"],
    "regulatory.regulatory_monitor": ["intelligence.market_intelligence_coordinator"],
    "risk.independent_validator": ["risk.risk_manager"],
    "risk.risk_manager": ["owner_office.owner_approval", "ai_management.ai_coordinator"],
    "owner_office.owner_approval": ["ai_management.ai_coordinator"],
}


def interactions() -> dict[str, dict]:
    """Кто кому передаёт результат — из реальных TaskSpec рыночного и торгового workflow + макро-цепочки."""
    from corp import market_desk, trading_desk
    out: dict[str, dict] = {}

    def link(a, b):
        if a == b:
            return
        out.setdefault(a, {"to": set(), "from": set()})["to"].add(b)
        out.setdefault(b, {"to": set(), "from": set()})["from"].add(a)
    for specs in (market_desk.task_specs({}), trading_desk.task_specs({})):
        by = {t.name: t.agent_id for t in specs}
        for t in specs:
            for d in t.deps:
                link(by[d], t.agent_id)
    for a, bs in MACRO_LINKS.items():
        for b in bs:
            link(a, b)
    return {k: {"to": sorted(v["to"]), "from": sorted(v["from"])} for k, v in out.items()}


def audit(registry) -> list[dict]:
    links = interactions()
    rows = []
    for a in registry.all():
        aid = a["agent_id"]
        nature, sources, tools, limits, ready, blocker = AUDIT[aid]
        if a["operational_status"] == "active":
            level = "working"
        elif aid in MERGED:
            level = "merged"
        elif blocker and "ядро" in limits:
            level = "partial"
        else:
            level = "blocked"
        rows.append({"agent_id": aid, "display_name": a["display_name"], "role": a["role"],
                     "department_id": a["department_id"], "department_name": a.get("department_name"),
                     "registry_kind": a["agent_kind"], "nature": nature, "is_llm": nature == "llm",
                     "status": a["operational_status"], "enabled": a["enabled"], "level": level,
                     "purpose": "; ".join(a["capabilities"]), "implementation": a.get("implementation"),
                     "workflows": list(a["supported_workflows"]), "sources": sources, "tools": tools,
                     "sends_to": links.get(aid, {}).get("to", []), "receives_from": links.get(aid, {}).get("from", []),
                     "limitations": limits, "readiness": ready, "blocker": blocker,
                     "in_3d_v1": aid in REGISTRY_3D_V1, "merged_into": MERGED.get(aid)})
    return rows
