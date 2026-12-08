# Расширение контракта: кабинет владельца и финансовые панели (предложение v1.1)

Источник данных — только наш бэкенд (`GET /api/owner/intel`, владелец, cookie-сессия, `Cache-Control: no-store`).
3D-клиент ничего не запрашивает у бирж и сторонних сервисов.

## Что можно показывать в 3D

| Панель в сцене | Поле ответа | Содержимое | Ограничение |
|---|---|---|---|
| Табло «виртуальный счёт» | `paper.main`, `paper.experimental` | капитал, свободные средства, реализованный результат, комиссии, просадка, число позиций | только числа учёта; подпись «виртуальный счёт» обязательна |
| Табло исследований | `lab.summary` | проверено / подтверждено / доля отклонённых | без цен |
| Отчёт торговой команды | `trading_report` | `workflow_id`, `study_id`, `trading_permission` (всегда `none`), текст | текст показывается как есть |
| Расходы | `costs.usd` | 0 | — |
| Права данных | `rights` | режимы ON/OFF | — |
| Сотрудники | `registry_v2.json`, `GET /api/agents` | рабочие места, вакансии, объединённые роли | — |

## Что НЕ передаётся в 3D-клиент

- `charts.series` и `quotes` — лицензированные данные Gemini (Market Data Agreement: личное использование). Их
  видит только владелец на собственной странице `/owner/intel`. 3D-клиент — отдельное приложение, поэтому цены,
  свечи и стакан в нём не отображаются и в события не попадают.
- Торговых событий нет: типы с `order|trade|fill|position|balance|withdraw` запрещены тестом
  `test_demo_events_are_valid_safe_and_ordered`.

## Соответствие сотрудников

`registry_v2.json`: 37 записей = 36 ролей + 1 объединённая запись (`market_research.strategy_researcher` →
`market_research.quant_researcher`, ID сохранён, чтобы не ломать сцену v1). Новые с v1 рабочие места перечислены в
`summary.new_since_v1`. Отдел `finance` новый (Financial Controller).

## v1.2 — отдельный защищённый интерфейс для 3D: `GET /api/3d/finance` (контракт `cp-3d-finance/1`)

Только чтение (POST → 405), только владелец (право `corp.read`; гость 401, пользователь 403), `Cache-Control: no-store,
private`. В отличие от `/api/owner/intel`, ответ НЕ содержит рыночных данных вообще — его можно отдавать 3D-клиенту.

| Поле | Содержимое |
|---|---|
| `virtual_accounts.main`, `.experimental` | `label`, `capital_usd`, `cash_usd`, `realized_pnl_usd`, `today_realized_usd`, `fees_paid_usd`, `max_drawdown_pct`, `open_positions` (число), `closed_recent` (число) |
| `lab` | сводка Strategy Lab: проверено вне выборки, подтверждено, доля отклонённых |
| `staff` | `records` (37), `levels` (working / partial / blocked / merged), `llm_agents` = 0 |
| `workflows` | последние 20: `kind`, `status`, `finished_ms` |
| `owner_commands` | виды заданий, которые владелец может запустить (`POST /api/corp/research`, `kind`) с названиями |
| `costs.usd` | 0 |
| `trading_permission` | всегда `none` |

Не передаются: цены входа и выхода, инструменты позиций, свечи, котировки, стаканы, ряды multiasset. Тест
`test_3d_finance_read_only_owner_without_market_data` проверяет отсутствие этих полей.

### v1.3 (ветка `multi-broker`, в production ещё нет) — поле `contours`

Добавлено поле, остальные поля и имя контракта не меняются. `contours` — массив из четырёх контуров в порядке:
`internal_paper`, `experimental`, `mt5_demo`, `alpaca_paper`. Учёт каждого контура отдельный, суммировать их нельзя.

Поля всех контуров:
- `contour`;
- `title`;
- `kind` (`internal` | `external_demo`);
- `real_money` — всегда `false`.

У внутренних контуров есть ещё `accounting` = `virtual_accounts`: их цифры — в поле `virtual_accounts`.

У внешних контуров есть ещё:
- `execution_enabled` — включено ли исполнение;
- `status`: `not_connected` (журнала нет — это не ноль), `ledger` (журнал есть) или `unavailable`;
- при `status` = `ledger` — счётчики `open_positions`, `closed_trades`, `pending_or_unknown`, `rejected_or_blocked`
  и учётные `equity_usd`, `snapshot_ms`.

Символов, цен и котировок в `contours` нет.

### v1.4 (Phase 11, 3D-команда) — команды и учётные поля

Аддитивно, имя контракта не меняется. Поле отсутствует, если надёжного источника нет (ноль не подставляется).

| Ключ | Значение |
|---|---|
| `commands` | `["research","cancel","enabled","approve","reject","pause","resume","retry"]` — клиент отправляет только перечисленные |
| `virtual_accounts.<книга>.realized_roi_pct` | реализованный результат / капитал × 100 |
| `virtual_accounts.<книга>.book_value_usd` | учётная стоимость: деньги + стоимость открытых позиций по цене входа |
| `virtual_accounts.<книга>.closed_trades[]` | безымянные закрытые сделки: `closed_at_s`, `result_usd`, `fees_usd` (≤ 20) |
| `virtual_accounts.<книга>.closed_stats` | `{n, wins, losses}` |

Не передаются: котировки, ряды, нереализованный P&L, инструменты.
Команды владельца: `GET /api/corp/approvals`; `POST /api/corp/approvals/{task}/approve|reject`,
`/api/corp/workflows/{wid}/pause|resume|cancel`, `/api/corp/tasks/{task}/retry` — право `corp.manage`, заголовок
`X-CP-Request: 1`, необязательный `X-Idempotency-Key` (повтор → `replayed:true`; другой цели → 409
`idempotency_conflict`); недопустимый переход → 409 `conflict`. События `cp-events/1`: `workflow.paused`,
`workflow.resumed`.

### v1.5 (ветка `multi-broker`) — поле `mt5_research`

Добавлено поле, остальные поля и имя контракта не меняются. Только счётчики исследования стратегий на истории
MT5 — без названий инструментов, цен и метрик:

| Ключ | Значение |
|---|---|
| `status` | `ok`, `not_connected` (сводка не выгружена — это не ноль) или `unavailable` |
| `studies` | число исследований в последнем отчёте |
| `by_status` | `{confirmed_oos, not_confirmed, insufficient_sample, rejected_in_sample, oos_reused: число}` |
| `confirmed` | сколько стратегий прошли финальную проверку |
| `forward_observing` | сколько кандидатов в проспективном наблюдении |
| `external_orders` | всегда `0` — внешние демо-ордера не отправляются |

Каталог инструментов (без значений): `instruments.json`. Сценарии S1–S8, протокол событий — `PROTOCOL_cp-events-1.md`,
`TEST_SCENARIOS.md`.
