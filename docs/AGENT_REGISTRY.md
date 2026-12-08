# Реестр и аудит сотрудников CryptoPilot AI

Генерируется `scripts/build_3d_kit.py` из `corp/registry.py` и `corp/agent_audit.py`. Взаимодействия вычислены из реальных цепочек задач.

Записей: 37 (ролей: 36; объединённых записей: 1). Работают: 34, частично: 0, заблокированы: 2. LLM-агентов: 0 — все сотрудники являются программными модулями (расчёт, правила, службы).

## Работает (34)

### `ai_management.ai_coordinator` — Координатор
- Отдел: AI Management · вид в реестре: coordinator · по сути: правила · статус: active
- Назначение / что реализовано: выбор модулей; проверка данных; создание задач; сбор результатов; отчёт
- Код: corp.coordinator:Coordinator
- Источники: реестр, журнал событий
- Получает от: data_center.data_quality_inspector, data_center.private_market_collector, finance.financial_controller, intelligence.correlation_analyst, intelligence.liquidity_analyst, intelligence.regime_analyst, intelligence.technical_analyst, intelligence.volatility_analyst, market_research.market_scanner, market_research.quant_researcher, owner_office.owner_approval, risk.independent_validator, risk.paper_execution, risk.performance_analyst, risk.portfolio_manager, risk.risk_manager, strategy_lab.backtesting_engine, strategy_lab.skeptic; передаёт: —
- Workflow: macro_brief, calendar, market_review, trading_research
- Ограничения: маршрутизирует только известные виды исследований (macro_brief, calendar, market_review, trading_research, news_scan, director_review, global_markets)
- Критерий готовности: все виды workflow запускаются, доходят до отчёта, ошибки видны владельцу

### `ai_management.ai_director` — Директор
- Отдел: AI Management · вид в реестре: coordinator · по сути: правила · статус: active
- Назначение / что реализовано: оценка отделов; недостающие данные; план ≤ 5 задач в сутки с бюджетом; ресурсы; сводка владельцу
- Код: corp.director:make_handler
- Источники: реестр, история задач оркестратора, журнал событий, MacroStore, NewsStore
- Получает от: —; передаёт: —
- Workflow: director_review
- Ограничения: детерминированные правила без LLM; ≤ 5 задач в сутки, только calendar/macro_brief/news_scan; без прогнозов и торговых прав
- Критерий готовности: сводка владельцу и план с бюджетами; подача идемпотентна (один вид в сутки)

### `data_center.bls_collector` — Сборщик BLS
- Отдел: Data Center · вид в реестре: service · по сути: служба данных/инфраструктура · статус: active
- Назначение / что реализовано: CPI; core CPI; безработица
- Код: corp.collectors.bls:collect
- Источники: BLS Public Data API v1 (без ключа)
- Получает от: —; передаёт: intelligence.macro_analyst
- Workflow: macro_brief, calendar
- Ограничения: лимит запросов BLS v1; задержка публикаций
- Критерий готовности: свежие CPI/безработица с датой публикации

### `data_center.data_quality_inspector` — Контролёр качества данных
- Отдел: Data Center · вид в реестре: algorithmic · по сути: правила · статус: active
- Назначение / что реализовано: покрытие; пропуски; дубли; закрытые свечи
- Код: corp.market_desk:MarketDesk.h_quality
- Источники: личное хранилище свечей
- Получает от: data_center.private_market_collector; передаёт: ai_management.ai_coordinator, intelligence.correlation_analyst, intelligence.liquidity_analyst, intelligence.regime_analyst, intelligence.technical_analyst, intelligence.volatility_analyst, market_research.market_scanner, risk.independent_validator, risk.risk_manager
- Workflow: market_review, trading_research
- Ограничения: проверяет покрытие, пропуски, дубли, незакрытые свечи
- Критерий готовности: отчёт качества по каждому инструменту

### `data_center.ecb_collector` — Сборщик ЕЦБ (справочные курсы)
- Отдел: Data Center · вид в реестре: service · по сути: служба данных/инфраструктура · статус: active
- Назначение / что реализовано: справочные курсы ЕЦБ: EUR к USD, GBP, JPY, CHF
- Код: corp.collectors.ecb:collect
- Источники: ECB Data Portal (data-api.ecb.europa.eu), справочные курсы EXR
- Получает от: —; передаёт: —
- Workflow: global_markets
- Ограничения: только справочные курсы EUR к USD/GBP/JPY/CHF (индикативные, раз в рабочий день); ставки ЕЦБ не собираются
- Критерий готовности: свежие справочные курсы с датой в хранилище multiasset.db

### `data_center.eurostat_collector` — Сборщик Eurostat (HICP)
- Отдел: Data Center · вид в реестре: service · по сути: служба данных/инфраструктура · статус: active
- Назначение / что реализовано: инфляция еврозоны
- Код: corp.collectors.eurostat:collect
- Источники: Eurostat API (HICP)
- Получает от: —; передаёт: intelligence.macro_analyst
- Workflow: macro_brief
- Ограничения: только HICP
- Критерий готовности: свежий HICP с датой

### `data_center.fed_calendar` — Календарь FOMC
- Отдел: Data Center · вид в реестре: service · по сути: служба данных/инфраструктура · статус: active
- Назначение / что реализовано: расписание заседаний FOMC
- Код: corp.collectors.fed:load_calendar
- Источники: federalreserve.gov (календарь FOMC)
- Получает от: —; передаёт: intelligence.macro_analyst
- Workflow: macro_brief, calendar
- Ограничения: календарь на год вперёд
- Критерий готовности: даты заседаний совпадают с официальной страницей

### `data_center.global_markets_collector` — Сборщик глобальных рынков (официальные источники)
- Отдел: Data Center · вид в реестре: service · по сути: служба данных/инфраструктура · статус: active
- Назначение / что реализовано: кривая казначейства США (номинальная и реальная); курсы и индекс доллара ФРС H.10; спот нефти, газа и нефтепродуктов EIA; месячные цены металлов и сырья Всемирного банка
- Код: corp.global_desk:GlobalDesk.h_collect
- Источники: Treasury (кривые), ФРС H.10 (курсы, индекс доллара), EIA (спот энергоносителей), Всемирный банк (Pink Sheet)
- Получает от: —; передаёт: —
- Workflow: global_markets
- Ограничения: официальные данные с задержкой: дневные (EOD/еженедельная публикация) и месячные; доходность — не цена; FRED с сервера недоступен и не обходится
- Критерий готовности: каждый источник отмечен ok/unavailable, ряды с датой и происхождением

### `data_center.nyfed_collector` — Сборщик NY Fed (EFFR)
- Отдел: Data Center · вид в реестре: service · по сути: служба данных/инфраструктура · статус: active
- Назначение / что реализовано: эффективная ставка ФРС
- Код: corp.collectors.nyfed:collect
- Источники: NY Fed Markets API (EFFR)
- Получает от: —; передаёт: intelligence.macro_analyst
- Workflow: macro_brief
- Ограничения: только EFFR
- Критерий готовности: свежая ставка с датой

### `data_center.private_market_collector` — Сборщик рынка Gemini (личный режим)
- Отдел: Data Center · вид в реестре: service · по сути: служба данных/инфраструктура · статус: active
- Назначение / что реализовано: свечи 1ч BTC/ETH/SOL-USD; снимок стакана
- Код: corp.market_desk:MarketDesk.h_collect
- Источники: Gemini public REST (личный режим владельца)
- Получает от: —; передаёт: ai_management.ai_coordinator, data_center.data_quality_inspector, intelligence.liquidity_analyst
- Workflow: market_review, trading_research
- Ограничения: 1h свечи и снимок стакана BTC/ETH/SOL-USD; без ключей; данные только владельцу
- Критерий готовности: свежие закрытые свечи и стакан в личном хранилище

### `finance.financial_controller` — Финансовый контролёр
- Отдел: Finance · вид в реестре: risk_gate · по сути: правила · статус: active
- Назначение / что реализовано: сверка виртуального учёта; соблюдение лимитов; расходы проекта
- Код: corp.trading_desk:TradingDesk.h_finance
- Источники: виртуальный учёт
- Получает от: risk.performance_analyst; передаёт: ai_management.ai_coordinator
- Workflow: trading_research
- Ограничения: сверяет виртуальный учёт и расходы проекта ($0)
- Критерий готовности: расхождения дают событие finance.mismatch

### `intelligence.correlation_analyst` — Аналитик корреляций
- Отдел: Market Intelligence · вид в реестре: algorithmic · по сути: математический расчёт · статус: active
- Назначение / что реализовано: корреляции доходностей; кластеры; межрыночные связи: скользящие корреляции, опережение-запаздывание, режимы, расхождения
- Код: corp.market_desk:MarketDesk.h_correlation
- Источники: свечи 1h Gemini; официальные ряды multiasset.db; дневные свечи BTC из журнала сборщика 24/7
- Получает от: data_center.data_quality_inspector, intelligence.regime_analyst; передаёт: ai_management.ai_coordinator, market_research.quant_researcher, risk.independent_validator, risk.portfolio_manager, risk.risk_manager
- Workflow: market_review, trading_research, global_markets
- Ограничения: корреляция ≠ причинность; доходность облигаций сравнивается изменением в б.п., не процентом цены; без индексов акций (нет разрешённого источника)
- Критерий готовности: матрица корреляций рынка и межрыночный отчёт с отметкой недоступных пар

### `intelligence.liquidity_analyst` — Аналитик ликвидности
- Отдел: Market Intelligence · вид в реестре: algorithmic · по сути: математический расчёт · статус: active
- Назначение / что реализовано: оборот; спред; глубина стакана; издержки полного круга
- Код: corp.market_desk:MarketDesk.h_liquidity
- Источники: стакан Gemini
- Получает от: data_center.data_quality_inspector, data_center.private_market_collector, intelligence.technical_analyst; передаёт: ai_management.ai_coordinator, intelligence.volatility_analyst, risk.independent_validator, risk.risk_manager
- Workflow: market_review, trading_research
- Ограничения: один снимок стакана
- Критерий готовности: спред, глубина, издержки круга

### `intelligence.macro_analyst` — Макроаналитик
- Отдел: Market Intelligence · вид в реестре: algorithmic · по сути: математический расчёт · статус: active
- Назначение / что реализовано: изменения год к году; пересмотры; предстоящие публикации
- Код: corp.analysts:macro_analyst
- Источники: результаты сборщиков макро
- Получает от: data_center.bls_collector, data_center.eurostat_collector, data_center.fed_calendar, data_center.nyfed_collector; передаёт: intelligence.market_intelligence_coordinator
- Workflow: macro_brief
- Ограничения: год к году, пересмотры; без прогнозов
- Критерий готовности: выводы со ссылкой на ряд и дату

### `intelligence.market_intelligence_coordinator` — Координатор Market Intelligence
- Отдел: Market Intelligence · вид в реестре: algorithmic · по сути: правила · статус: active
- Назначение / что реализовано: сведение выводов; учёт отсутствующих данных
- Код: corp.analysts:mi_coordinator
- Источники: выводы аналитиков
- Получает от: intelligence.macro_analyst, regulatory.regulatory_monitor; передаёт: risk.independent_validator
- Workflow: macro_brief
- Ограничения: сводит только переданные выводы
- Критерий готовности: в сводке видно, чего не хватает

### `intelligence.news_analyst` — Новостной аналитик
- Отдел: Market Intelligence · вид в реестре: algorithmic · по сути: правила · статус: active
- Назначение / что реализовано: RSS ФРС/EIA/ЕЦБ; дедупликация; классификация по таблице правил
- Код: corp.news:make_handler
- Источники: RSS ФРС (press_all), EIA (press, Today in Energy), ЕЦБ (press); календарь BLS из MacroStore
- Получает от: —; передаёт: —
- Workflow: news_scan
- Ограничения: только заголовки; классификация по ключевым словам; Минфин/CFTC/SEC не опрашиваются
- Критерий готовности: записи с датой, ссылкой, сработавшим правилом и уровнем значимости

### `intelligence.onchain_analyst` — On-chain аналитик
- Отдел: Market Intelligence · вид в реестре: algorithmic · по сути: математический расчёт · статус: active
- Назначение / что реализовано: состояние пула Uniswap v3; объём DEX и ликвидность; крупные потоки (без атрибуции адресов); активность сети; аномалии (медиана/MAD)
- Код: corp.onchain:h_onchain
- Источники: Uniswap v3 + блоки Ethereum (PublicNode, без ключа); Chainlink ETH/USD Arbitrum (личный режим)
- Получает от: —; передаёт: —
- Workflow: onchain_review
- Ограничения: окно ~300 блоков; общий мониторинг переводов вне Source Policy; адреса без атрибуции
- Критерий готовности: отчёт ok/partial/unavailable с причинами

### `intelligence.regime_analyst` — Аналитик режима рынка
- Отдел: Market Intelligence · вид в реестре: algorithmic · по сути: правила · статус: active
- Назначение / что реализовано: режим по правилам
- Код: corp.market_desk:MarketDesk.h_regime
- Источники: свечи 1h
- Получает от: data_center.data_quality_inspector, intelligence.volatility_analyst; передаёт: ai_management.ai_coordinator, intelligence.correlation_analyst, market_research.quant_researcher, risk.independent_validator
- Workflow: market_review, trading_research
- Ограничения: режим по правилам, не прогноз
- Критерий готовности: режим с объяснением правила

### `intelligence.technical_analyst` — Технический аналитик
- Отдел: Market Intelligence · вид в реестре: algorithmic · по сути: математический расчёт · статус: active
- Назначение / что реализовано: EMA; RSI; MACD; ATR; уровни
- Код: corp.market_desk:MarketDesk.h_ta
- Источники: свечи 1h
- Получает от: data_center.data_quality_inspector, market_research.market_scanner; передаёт: ai_management.ai_coordinator, intelligence.liquidity_analyst, risk.independent_validator
- Workflow: market_review, trading_research
- Ограничения: EMA/RSI/MACD/ATR — описание, не прогноз
- Критерий готовности: индикаторы считаются на закрытых свечах

### `intelligence.volatility_analyst` — Аналитик волатильности
- Отдел: Market Intelligence · вид в реестре: algorithmic · по сути: математический расчёт · статус: active
- Назначение / что реализовано: реализованная волатильность; ATR; кластеры
- Код: corp.market_desk:MarketDesk.h_volatility
- Источники: свечи 1h
- Получает от: data_center.data_quality_inspector, intelligence.liquidity_analyst; передаёт: ai_management.ai_coordinator, intelligence.regime_analyst, risk.independent_validator, risk.risk_manager
- Workflow: market_review, trading_research
- Ограничения: историческая волатильность
- Критерий готовности: ATR и реализованная волатильность

### `market_research.market_scanner` — Сканер рынка
- Отдел: Market Research · вид в реестре: algorithmic · по сути: правила · статус: active
- Назначение / что реализовано: правила сканера; структуры
- Код: corp.market_desk:MarketDesk.h_scan
- Источники: свечи 1h
- Получает от: data_center.data_quality_inspector; передаёт: ai_management.ai_coordinator, intelligence.technical_analyst, risk.independent_validator
- Workflow: market_review, trading_research
- Ограничения: фиксированные правила
- Критерий готовности: совпадения с правилами без формулировок-призывов

### `market_research.quant_researcher` — Квант-исследователь
- Отдел: Market Research · вид в реестре: algorithmic · по сути: правила · статус: active
- Назначение / что реализовано: повестка исследования из фактов рынка; выбор таймфрейма по издержкам; семейства гипотез из каталога
- Код: corp.trading_desk:TradingDesk.h_quant
- Источники: отчёты рыночного отдела, реестр Strategy Lab
- Получает от: intelligence.correlation_analyst, intelligence.regime_analyst, risk.independent_validator, risk.risk_manager; передаёт: ai_management.ai_coordinator, strategy_lab.backtesting_engine, strategy_lab.strategy_developer
- Workflow: trading_research
- Ограничения: выбирает повестку из фиксированного каталога семейств; новых идей сам не генерирует
- Критерий готовности: повестка исследования с обоснованием фактами рынка и издержками

### `operations.event_journal` — Журнал событий
- Отдел: Operations · вид в реестре: service · по сути: служба данных/инфраструктура · статус: active
- Назначение / что реализовано: хранение событий
- Код: corp.journal:EventJournal
- Источники: события агентов
- Получает от: —; передаёт: —
- Workflow: —
- Ограничения: окно снимка 5000 событий
- Критерий готовности: события упорядочены, доступ по владельцу

### `operations.scheduler` — Планировщик
- Отдел: Operations · вид в реестре: service · по сути: служба данных/инфраструктура · статус: active
- Назначение / что реализовано: периодические задания
- Код: corp.scheduler:Scheduler
- Источники: расписание в SQLite
- Получает от: —; передаёт: —
- Workflow: —
- Ограничения: периодические задания
- Критерий готовности: переживает перезапуск

### `owner_office.owner_approval` — Подтверждение владельца
- Отдел: Кабинет владельца · вид в реестре: human_approval · по сути: решение человека · статус: active
- Назначение / что реализовано: ручное подтверждение
- Код: corp.orchestrator:human_gate
- Источники: решение владельца
- Получает от: risk.risk_manager; передаёт: ai_management.ai_coordinator
- Workflow: macro_brief
- Ограничения: ждёт владельца без тайм-аута
- Критерий готовности: решение записано в журнал

### `regulatory.regulatory_monitor` — Регуляторный монитор
- Отдел: Regulatory Intelligence · вид в реестре: service · по сути: служба данных/инфраструктура · статус: active
- Назначение / что реализовано: публикации ФРС
- Код: corp.regulatory:scan
- Источники: федеральные публикации ФРС
- Получает от: —; передаёт: intelligence.market_intelligence_coordinator
- Workflow: macro_brief
- Ограничения: SEC/CFTC/ECB/ESMA пропускаются с причиной
- Критерий готовности: список публикаций с датой

### `risk.independent_validator` — Независимая проверка (Skeptic)
- Отдел: Risk Management · вид в реестре: risk_gate · по сути: правила · статус: active
- Назначение / что реализовано: проверка происхождения; проверка полноты; проверка выводов
- Код: corp.validation:validate
- Источники: провенанс и выводы отчётов
- Получает от: data_center.data_quality_inspector, intelligence.correlation_analyst, intelligence.liquidity_analyst, intelligence.market_intelligence_coordinator, intelligence.regime_analyst, intelligence.technical_analyst, intelligence.volatility_analyst, market_research.market_scanner, risk.risk_manager; передаёт: ai_management.ai_coordinator, market_research.quant_researcher, risk.risk_manager
- Workflow: macro_brief, market_review, trading_research
- Ограничения: проверяет полноту и происхождение
- Критерий готовности: каждый отчёт проверен

### `risk.paper_execution` — Виртуальное исполнение (личный режим)
- Отдел: Risk Management · вид в реестре: algorithmic · по сути: математический расчёт · статус: active
- Назначение / что реализовано: стакан; комиссии; частичные исполнения; только экспериментальный контур
- Код: corp.trading_desk:TradingDesk.h_paper
- Источники: живая котировка Gemini (если поток запущен)
- Получает от: risk.portfolio_manager; передаёт: ai_management.ai_coordinator, risk.performance_analyst
- Workflow: trading_research
- Ограничения: без живой котировки не исполняет
- Критерий готовности: исполнение по стакану с комиссиями

### `risk.performance_analyst` — Аналитик результатов
- Отдел: Risk Management · вид в реестре: algorithmic · по сути: математический расчёт · статус: active
- Назначение / что реализовано: P&L; просадка; комиссии; результаты исследований
- Код: corp.trading_desk:TradingDesk.h_performance
- Источники: виртуальный учёт, результаты исследований
- Получает от: risk.paper_execution, strategy_lab.backtesting_engine; передаёт: ai_management.ai_coordinator, finance.financial_controller
- Workflow: trading_research
- Ограничения: только виртуальные результаты
- Критерий готовности: P&L, просадка, комиссии по книгам

### `risk.portfolio_manager` — Портфельный менеджер
- Отдел: Risk Management · вид в реестре: algorithmic · по сути: правила · статус: active
- Назначение / что реализовано: распределение виртуального капитала; лимиты позиций; учёт корреляции; пустой портфель
- Код: corp.trading_desk:TradingDesk.h_portfolio
- Источники: допуски риск-менеджера, целевые веса, корреляции
- Получает от: intelligence.correlation_analyst, risk.risk_manager, strategy_lab.backtesting_engine; передаёт: ai_management.ai_coordinator, risk.paper_execution
- Workflow: trading_research
- Ограничения: только виртуальный экспериментальный контур; пустой портфель — норма
- Критерий готовности: лимиты: позиция ≤ $1000, ≤ 3 позиций, суммарно ≤ $2000 при высокой корреляции

### `risk.risk_manager` — Риск-менеджер
- Отдел: Risk Management · вид в реестре: risk_gate · по сути: правила · статус: active
- Назначение / что реализовано: запрет торговых разрешений; ограничения выводов
- Код: corp.validation:risk_review
- Источники: выводы, допуски Скептика
- Получает от: data_center.data_quality_inspector, intelligence.correlation_analyst, intelligence.liquidity_analyst, intelligence.volatility_analyst, risk.independent_validator, strategy_lab.skeptic; передаёт: ai_management.ai_coordinator, market_research.quant_researcher, owner_office.owner_approval, risk.independent_validator, risk.portfolio_manager
- Workflow: macro_brief, market_review, trading_research
- Ограничения: торговых разрешений не выдаёт
- Критерий готовности: trading_permission всегда none

### `strategy_lab.backtesting_engine` — Бэктест
- Отдел: Strategy Lab · вид в реестре: algorithmic · по сути: математический расчёт · статус: active
- Назначение / что реализовано: предрегистрация; перебор in-sample; однократный OOS; издержки площадки; maker-модель
- Код: corp.trading_desk:TradingDesk.h_backtest
- Источники: локальная дневная история Binance spot (вид use: research)
- Получает от: market_research.quant_researcher, strategy_lab.strategy_developer; передаёт: ai_management.ai_coordinator, risk.performance_analyst, risk.portfolio_manager, strategy_lab.skeptic
- Workflow: trading_research
- Ограничения: исторические данные Binance ≠ площадка исполнения Gemini; maker-модель оптимистична (объём Binance)
- Критерий готовности: предрегистрация, однократный OOS, издержки площадки, повтор без переобучения

### `strategy_lab.skeptic` — Скептик стратегий
- Отдел: Strategy Lab · вид в реестре: risk_gate · по сути: правила · статус: active
- Назначение / что реализовано: независимый пересчёт OOS; правила допуска; отказ по умолчанию
- Код: corp.trading_desk:TradingDesk.h_skeptic
- Источники: результат бэктеста
- Получает от: strategy_lab.backtesting_engine, strategy_lab.strategy_developer; передаёт: ai_management.ai_coordinator, risk.risk_manager
- Workflow: trading_research
- Ограничения: отказ по умолчанию
- Критерий готовности: пересчёт совпадает; правила допуска выполнены

### `strategy_lab.strategy_developer` — Разработчик стратегий
- Отдел: Strategy Lab · вид в реестре: algorithmic · по сути: правила · статус: active
- Назначение / что реализовано: спецификации стратегий; версия и хэш кода; сетка параметров
- Код: corp.trading_desk:TradingDesk.h_develop
- Источники: каталог семейств strategy_lab/lowfreq.py
- Получает от: market_research.quant_researcher; передаёт: strategy_lab.backtesting_engine, strategy_lab.skeptic
- Workflow: trading_research
- Ограничения: спецификации только из каталога; код стратегий пишут люди
- Критерий готовности: версия, хэш кода и сетка параметров зафиксированы

## Заблокирован (2)

### `intelligence.market_intelligence_director` — Директор Market Intelligence (Phase 06, не подключён)
- Отдел: Market Intelligence · вид в реестре: algorithmic · по сути: математический расчёт · статус: unavailable
- Назначение / что реализовано: режим; волатильность; ликвидность; аномалии; гипотезы
- Код: market_intel/ (код Phase 06)
- Источники: —
- Получает от: —; передаёт: —
- Workflow: market_intel
- Ограничения: в контуре корпорации не подключён
- Критерий готовности: разрешённые рыночные ряды в этом контуре
- Блокер: его функции (режим, волатильность, ликвидность) уже выполняют активные аналитики рыночного отдела; подключение продублировало бы роли — оставлен вакансией без дублирования

### `market_research.arbitrage_analyst` — Аналитик арбитража
- Отдел: Market Research · вид в реестре: algorithmic · по сути: математический расчёт · статус: unavailable
- Назначение / что реализовано: расчётное ядро готово: кросс-биржевой, треугольный, CEX–DEX, DEX–DEX (economics/arbitrage.py, проверено на синтетике); заблокирован: нет двух разрешённых текущих источников котировок
- Код: economics/arbitrage.py, economics/xex_watch.py, economics/tri_watch.py, economics/arb_windows.py
- Источники: стаканы Gemini и Binance.US (личный режим владельца)
- Получает от: —; передаёт: —
- Workflow: —
- Ограничения: реальные наблюдения Gemini ↔ Binance.US и треугольных циклов Gemini выполняются отдельными запусками; при базовых комиссиях возможностей нет; DEX–DEX без разрешённого источника состояний второго пула
- Критерий готовности: регулярное наблюдение в workflow оркестратора с сохранением только сводок (без цен)
- Блокер: наблюдения выполняются скриптами, а не задачей оркестратора; регулярный запуск не подключён

## Объединён с другой ролью (1)

### `market_research.strategy_researcher` — Исследователь стратегий (роль объединена с Quant Researcher)
- Отдел: Market Research · вид в реестре: algorithmic · по сути: правила · статус: unavailable
- Назначение / что реализовано: объединено с market_research.quant_researcher
- Код: —
- Источники: —
- Получает от: —; передаёт: —
- Workflow: —
- Ограничения: роль объединена с market_research.quant_researcher (ID сохранён для 3D)
- Критерий готовности: —
- Блокер: объединена — отдельной функции нет
