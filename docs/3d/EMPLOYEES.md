# Реестр сотрудников виртуальной корпорации (для 3D-офиса)

Генерируется из `corp/registry.py` скриптом `scripts/build_3d_kit.py`; машиночитаемая версия — `employees.json`. `agent_id` постоянен и служит ключом рабочего места в сцене.

Статус `planned`/`unavailable` → в офисе вакансия (`not_hired`), а не работающий сотрудник.

| agent_id | Сотрудник | Отдел | Вид | Статус | Критичный |
|---|---|---|---|---|---|
| `ai_management.ai_coordinator` | Координатор | AI Management (`ai_management`) | coordinator | active | нет |
| `ai_management.ai_director` | Директор | AI Management (`ai_management`) | coordinator | active | нет |
| `data_center.bls_collector` | Сборщик BLS | Data Center (`data_center`) | service | active | нет |
| `data_center.data_quality_inspector` | Контролёр качества данных | Data Center (`data_center`) | algorithmic | active | нет |
| `data_center.ecb_collector` | Сборщик ЕЦБ (справочные курсы) | Data Center (`data_center`) | service | active | нет |
| `data_center.eurostat_collector` | Сборщик Eurostat (HICP) | Data Center (`data_center`) | service | active | нет |
| `data_center.fed_calendar` | Календарь FOMC | Data Center (`data_center`) | service | active | нет |
| `data_center.global_markets_collector` | Сборщик глобальных рынков (официальные источники) | Data Center (`data_center`) | service | active | нет |
| `data_center.nyfed_collector` | Сборщик NY Fed (EFFR) | Data Center (`data_center`) | service | active | нет |
| `data_center.private_market_collector` | Сборщик рынка Gemini (личный режим) | Data Center (`data_center`) | service | active | нет |
| `finance.financial_controller` | Финансовый контролёр | Finance (`finance`) | risk_gate | active | нет |
| `intelligence.correlation_analyst` | Аналитик корреляций | Market Intelligence (`intelligence`) | algorithmic | active | нет |
| `intelligence.liquidity_analyst` | Аналитик ликвидности | Market Intelligence (`intelligence`) | algorithmic | active | нет |
| `intelligence.macro_analyst` | Макроаналитик | Market Intelligence (`intelligence`) | algorithmic | active | нет |
| `intelligence.market_intelligence_coordinator` | Координатор Market Intelligence | Market Intelligence (`intelligence`) | algorithmic | active | нет |
| `intelligence.market_intelligence_director` | Директор Market Intelligence (Phase 06, не подключён) | Market Intelligence (`intelligence`) | algorithmic | unavailable | нет |
| `intelligence.news_analyst` | Новостной аналитик | Market Intelligence (`intelligence`) | algorithmic | active | нет |
| `intelligence.onchain_analyst` | On-chain аналитик | Market Intelligence (`intelligence`) | algorithmic | active | нет |
| `intelligence.regime_analyst` | Аналитик режима рынка | Market Intelligence (`intelligence`) | algorithmic | active | нет |
| `intelligence.technical_analyst` | Технический аналитик | Market Intelligence (`intelligence`) | algorithmic | active | нет |
| `intelligence.volatility_analyst` | Аналитик волатильности | Market Intelligence (`intelligence`) | algorithmic | active | нет |
| `market_research.arbitrage_analyst` | Аналитик арбитража | Market Research (`market_research`) | algorithmic | unavailable | нет |
| `market_research.market_scanner` | Сканер рынка | Market Research (`market_research`) | algorithmic | active | нет |
| `market_research.quant_researcher` | Квант-исследователь | Market Research (`market_research`) | algorithmic | active | нет |
| `market_research.strategy_researcher` | Исследователь стратегий (роль объединена с Quant Researcher) | Market Research (`market_research`) | algorithmic | unavailable | нет |
| `operations.event_journal` | Журнал событий | Operations (`operations`) | service | active | да |
| `operations.scheduler` | Планировщик | Operations (`operations`) | service | active | да |
| `owner_office.owner_approval` | Подтверждение владельца | Кабинет владельца (`owner_office`) | human_approval | active | нет |
| `regulatory.regulatory_monitor` | Регуляторный монитор | Regulatory Intelligence (`regulatory`) | service | active | нет |
| `risk.independent_validator` | Независимая проверка (Skeptic) | Risk Management (`risk`) | risk_gate | active | да |
| `risk.paper_execution` | Виртуальное исполнение (личный режим) | Risk Management (`risk`) | algorithmic | active | нет |
| `risk.performance_analyst` | Аналитик результатов | Risk Management (`risk`) | algorithmic | active | нет |
| `risk.portfolio_manager` | Портфельный менеджер | Risk Management (`risk`) | algorithmic | active | нет |
| `risk.risk_manager` | Риск-менеджер | Risk Management (`risk`) | risk_gate | active | да |
| `strategy_lab.backtesting_engine` | Бэктест | Strategy Lab (`strategy_lab`) | algorithmic | active | нет |
| `strategy_lab.skeptic` | Скептик стратегий | Strategy Lab (`strategy_lab`) | risk_gate | active | нет |
| `strategy_lab.strategy_developer` | Разработчик стратегий | Strategy Lab (`strategy_lab`) | algorithmic | active | нет |

Всего сотрудников: 37; отделов: 10; реализовано (`active`): 34.
