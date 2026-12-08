# Phase 07 — виртуальная корпорация: агенты, оркестрация, протокол, журнал

Пакет `corp/`. Все хранилища — SQLite-файлы в `CORP_DATA_DIR` (по умолчанию `data/corp`). Новых серверов, брокеров очередей, платных сервисов и LLM нет. Бюджет $0.
Архитектура не привязана к США: источники описываются в `corp/sources.py` одинаково для любой юрисдикции. Сейчас подключены США (BLS, NY Fed, Fed) и еврозона (Eurostat).

```
OWNER → AI DIRECTOR (planned) → AI COORDINATOR → DATA CENTER (BLS · NY Fed · Fed · Eurostat · [ECB недоступен])
      → REGULATORY MONITOR (Fed Board) ─────────────────────────────────────────────┐
      → MACRO ANALYST → MI COORDINATOR → INDEPENDENT VALIDATOR (Skeptic) → RISK MANAGER
      → [OWNER APPROVAL] → OWNER REPORT ←───────────────────────────────────────────┘
NEWS (отключены Source Policy) · ON-CHAIN (planned) · STRATEGY RESEARCHER (planned) · BACKTESTING (planned)
```

## 1. Agent Registry (`corp/registry.py`)

Поля: `agent_id`, `department_id`, `role`, `display_name`, `agent_kind`, `capabilities`, `permissions`, `dependencies`, `input_schema`, `output_schema`, `resource_limits`, `operational_status`, `enabled`, `version`, `supported_workflows`, `critical`, `implementation`.

Виды агентов: `algorithmic`, `service`, `llm`, `coordinator`, `risk_gate`, `human_approval`.

Правила честности (проверяются в `validate()` и тестах):
- `planned` или `unavailable` → нельзя включить, нет реализации, в офисе это вакансия (`not_hired`);
- `active` → обязана существовать реальная функция `implementation`, тест импортирует её;
- `active` LLM-агент запрещён: LLM не подключены;
- прав на торговлю, ключи бирж и ордера в списке `PERMISSIONS` нет;
- критические службы владелец отключить не может;
- включение и выключение владельцем сохраняется в SQLite и пишется в журнал и аудит.

| agent_id | Название | Вид | Статус | Крит. | Реализация |
|---|---|---|---|---|---|
| `ai_management.ai_director` | Директор | coordinator | planned | | — |
| `ai_management.ai_coordinator` | Координатор | coordinator | active | | corp.coordinator:Coordinator |
| `data_center.bls_collector` | Сборщик BLS | service | active | | corp.collectors.bls:collect |
| `data_center.nyfed_collector` | Сборщик NY Fed (EFFR) | service | active | | corp.collectors.nyfed:collect |
| `data_center.fed_calendar` | Календарь FOMC | service | active | | corp.collectors.fed:load_calendar |
| `data_center.eurostat_collector` | Сборщик Eurostat (HICP) | service | active | | corp.collectors.eurostat:collect |
| `data_center.ecb_collector` | Сборщик ЕЦБ | service | unavailable | | — |
| `intelligence.macro_analyst` | Макроаналитик | algorithmic | active | | corp.analysts:macro_analyst |
| `intelligence.market_intelligence_coordinator` | Координатор MI | algorithmic | active | | corp.analysts:mi_coordinator |
| `intelligence.market_intelligence_director` | Директор MI (Phase 06) | algorithmic | unavailable — код есть, но нет разрешённых рыночных рядов в этом контуре | | — |
| `intelligence.news_analyst` | Новостной аналитик | algorithmic | unavailable (новости отключены) | | — |
| `intelligence.onchain_analyst` | On-chain аналитик | algorithmic | planned | | — |
| `regulatory.regulatory_monitor` | Регуляторный монитор | service | active | | corp.regulatory:scan |
| `market_research.strategy_researcher` | Исследователь стратегий | algorithmic | planned | | — |
| `strategy_lab.backtesting_engine` | Бэктест (Phase 05) | algorithmic | planned | | — |
| `risk.independent_validator` | Независимая проверка (Skeptic) | risk_gate | active | да | corp.validation:validate |
| `risk.risk_manager` | Риск-менеджер | risk_gate | active | да | corp.validation:risk_review |
| `owner_office.owner_approval` | Подтверждение владельца | human_approval | active | | corp.orchestrator:human_gate |
| `operations.scheduler` | Планировщик | service | active | да | corp.scheduler:Scheduler |
| `operations.event_journal` | Журнал событий | service | active | да | corp.journal:EventJournal |

## 2. Orchestration Engine (`corp/orchestrator.py`)

- Устойчивая очередь в SQLite: таблицы `workflows` и `tasks`. DAG проверяется на ацикличность при постановке.
- Захват задачи — транзакция `BEGIN IMMEDIATE`, аренда (lease) и токен. Результат принимается только с актуальным токеном, поэтому поздний ответ после тайм-аута отбрасывается (`stale`).
- Повторы: `RetryableError` и временные сетевые ошибки — экспоненциальная задержка, до `max_attempts`. Исчерпаны — `failed`, зависимые задачи `skipped`.
- Тайм-аут задачи, дедлайн workflow, отмена владельцем, ворота подтверждения (`requires_approval`) и чекпоинты.
- Идемпотентность: `idempotency_key` workflow (заголовок `X-Idempotency-Key`). Повтор возвращает тот же workflow.
- Восстановление после сбоя: `recover()` возвращает задачи с истёкшей арендой в очередь или помечает их `failed` и переотправляет неподтверждённые передачи.
- Нет «фиктивной работы»: события `task.*` создаёт только реальное исполнение функции агента.

## 3. AI Coordinator (`corp/coordinator.py`)

Работает детерминированно, без LLM. План строится до создания задач:
- какие сборщики доступны: включены в реестре и разрешены Source Policy;
- чего нет и почему: например, ECB.

Затем координатор ставит DAG. Сборщики, регуляторный монитор, макроаналитик, координатор MI, независимый валидатор и риск-менеджер выполняются по порядку. Ворота владельца (по желанию) идут перед отчётом.
- Отчёт всегда содержит `trading_permission: none`.
- Отчёт содержит разделы «Нет данных» и «Не делалось».

## 4. Communication Protocol (`corp/protocol.py`)

Передача результата (handoff) между агентами:

| Шаг | Событие |
|---|---|
| Отправка | `handoff.sent` |
| Получение | `handoff.received` |
| Подтверждение получения | `handoff.ack` |

- Тело результата неизменяемо (триггер). `result_hash` (sha256) проверяется при получении.
- Повторная отправка того же `result_id` с другим телом — ошибка.
- Повторное получение идемпотентно: флаг `duplicate`, новых событий нет.
- Без ack после `ack_timeout_s` выполняется повторная доставка (`handoff.redelivered`). После `max_attempts` — `handoff.lost`.
- Состояние хранится в SQLite и переживает перезапуск.

## 5. Durable Event Journal (`corp/journal.py`)

- `server_seq` — монотонный (AUTOINCREMENT, без переиспользования). Повтор по `event_id` номер не тратит.
- Журнал только дополняется: UPDATE запрещён триггером. Удаляет только `prune()` — по сроку (30 дней) и по объёму (500 000 строк), с записью `pruned_through_seq`. Клиенты получают `resync`.
- Изоляция `public` / `user` / `owner` — в SQL-запросе. Чужие id пользователей для владельца платформы показываются псевдонимами.
- Очистка секретов: ключи `token`, `password`, `cookie` и подобные, а также значения, похожие на токены Telegram, Bearer, приватные ключи и 64-символьные ключи. Хеши `sha256:` не скрываются.
- Лимит события 8 КБ. Отклонённые события считаются по причинам (`journal_rejects`).
- `wf_seq` — локальный порядок внутри workflow, отдельно от `server_seq`.
- Market Intelligence (Phase 06) пишет в журнал только через публичный `append`.

## 6. Scheduler (`corp/scheduler.py`)

- Расписание хранится в SQLite. Аренда исключает параллельные дубли.
- После сбоя пропущенные запуски не догоняются пачкой. Интервал не меньше 60 с, есть суточный лимит.
- Задания по умолчанию (Phase 07.1, `corp/scheduler.DEFAULT_JOBS`, исполнитель — `corp/service.CorpService`):
  - `macro_brief`: раз в сутки, не больше 2 запусков в сутки (BLS: 2 запроса на бриф из 25 в сутки). Включает регуляторную проверку;
  - `calendar`: каждые 12 ч, не больше 2 в сутки (BLS: 1 запрос ICS; FOMC — без сети).
- Идемпотентность: ключ запуска `sched:<задание>:<слот>`. Повторный tick в том же слоте ничего не запускает.
- **В production не запущен.** Включение — флаг `CORP_SCHEDULER_ENABLED=1`, только с разрешения владельца.

## 7. AI Provider (`corp/ai_provider.py`) — где LLM нужен, а где нет

| Задача | Нужен ли LLM | Решение сейчас |
|---|---|---|
| Сбор данных, пересчёт показателей, проверка PIT, валидация | Нет: это арифметика и правила | Детерминированно |
| Планирование DAG, маршрутизация, повторы | Нет | Детерминированно |
| Классификация регуляторных заголовков | Частично: ключевые слова грубые, но объяснимые | Правила. LLM не нужен до проверки качества правил на размеченной выборке |
| Пересказ отчёта простым языком | Может помочь | Только `LimitedAI` (раздел ниже) |
| Торговые решения | Запрещено | Нет и не будет в этом контуре |

Ограничения `LimitedAI`:
- белый список задач (`summarize_report`);
- модель получает только проверенные данные — без сети, без базы, без инструментов;
- ответ проверяется по схеме и словарю запретов, при нарушении используется детерминированный результат.

Провайдеры:
- `DeterministicProvider` — единственный активный.
- `OllamaProvider` — только на ПК владельца (адрес localhost и `CORP_LLM_ALLOWED=1`), в production никогда.
- `RemoteProvider` — всегда недоступен: платные API без согласования запрещены.

## 8. Owner Command Center (`/owner/command`)

Минимальная страница без внешних скриптов:
- агенты по отделам;
- workflow, отчёт и кнопка «отменить»;
- очередь, источники и лимиты запросов;
- живой поток событий с индикатором устаревания;
- переключатели модулей. У критических служб переключателя нет, а сервер в любом случае отвечает 409.

Все данные идут через API (`docs/PHASE07_EVENTS_API.md`). Доступ — права `corp.read` и `corp.manage`, только у OWNER.

## 9. Производительность и лимиты сервера

| Ресурс | Измерено локально | Ограничение в коде |
|---|---|---|
| Время workflow | 6,1 с, из них 1,8 с CPU, в основном сеть и TLS | дедлайн 600 с, тайм-аут задачи |
| Параллельность | 2 потока исполнителя | `drain(workers=2)` |
| HTTP к источникам | 6 запросов на workflow | суточные лимиты на источник (`http_quota`) |
| Журнал | 74 события ≈ десятки КБ | 8 КБ на событие, 30 дней, 500 000 строк |
| SSE | опрос журнала раз в 1 с, heartbeat 15 с | 2 потока на пользователя, 50 на процесс, 30 мин на поток |
| Память | не измерялась (Windows, нет `/proc`) | на сервере видна в `/api/corp/overview` |
| Market Intelligence | — | бюджет времени и памяти проверяется до каждого модуля |

Сервер production (Hetzner) — общий для бота, mini-app и мониторинга. Корпорация рассчитана на работу внутри того же процесса без новых контейнеров. Включение — только флагами и только с разрешения владельца.
