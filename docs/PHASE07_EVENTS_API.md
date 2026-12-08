# Phase 07 — API агентов и событий (REST + SSE)

Код: `corp/api.py`. Подключается к `miniapp/server.py` **только** при `CORP_API_ENABLED=1`. По умолчанию выключено, в production не включено.
Журнал событий: `corp/journal.py`. Состояния агентов: `corp/state.py`. Пример событий для 3D: `docs/3d/sample_events.jsonl`.

## 1. Доступ и изоляция

| Кто | Что видит |
|---|---|
| Гость (без сессии) | Реестр агентов и события с `visibility=public`. Сейчас таких событий нет, поэтому гость получает только heartbeat. |
| Пользователь | События `public` и свои события `visibility=user` (`owner_user_id` = его id). |
| Владелец платформы (роль OWNER) | Все события. Идентификаторы других пользователей показываются псевдонимами `u_<12 hex>`, соль хранится в `journal_meta`. Каждое чтение событий владельцем записывается в аудит (`corp.events_read`). |

- Фильтр видимости применяется в SQL-запросе журнала, а не на клиенте. Чужие события никогда не покидают сервер.
- Чужой workflow (`/api/corp/workflows/{id}`) возвращает 404 — ответ неотличим от несуществующего.
- Аутентификация та же, что у mini-app: cookie-сессия или `Authorization: Bearer <token>`. Изменяющие запросы требуют заголовок `X-CP-Request: 1` (CSRF).
- Права `corp.read` и `corp.manage` есть только у роли OWNER (`core/roles.py`).

## 2. Эндпоинты

| Метод и путь | Доступ | Назначение |
|---|---|---|
| `GET /api/agents` | все (с учётом видимости) | Снимок: реестр, операционное и визуальное состояние, `server_seq` |
| `GET /api/events?since=&limit=&agent=&department=&workflow=&type=` | все (с учётом видимости) | История по курсору `server_seq`. `limit` от 1 до 1000, по умолчанию 200 |
| `GET /api/events/stream[?since=N]` | все (с учётом видимости) | SSE-поток, правила в разделе 3 |
| `GET /api/corp/overview` | `corp.read` | Очередь, workflow, источники, регуляторы, журнал, планировщик, AI-провайдеры, ресурсы, затраты |
| `GET /api/corp/workflows/{id}` | владелец или автор | Задачи, попытки, CPU, результат |
| `POST /api/corp/research` | `corp.manage` | Запуск `{"kind":"macro_brief"}` или `{"kind":"calendar"}`. Другие виды запрещены (400). `X-Idempotency-Key` защищает от повторного запуска. Переполненная очередь — 429 `queue_full` |
| `POST /api/corp/workflows/{id}/cancel` | `corp.manage` | Отмена |
| `POST /api/corp/agents/{id}/enabled` | `corp.manage` | `{"enabled": false}`. Критические службы (риск, валидатор, журнал, планировщик) отключить нельзя (409) |
| `GET /owner/command` | страница | Owner Command Center. Данные загружаются только через API выше |

Значения фильтров ограничены 80 символами и набором `[A-Za-z0-9._-:]`. Другие значения дают 400.

## 3. SSE-протокол

```
GET /api/events/stream            → retry: 5000, event: snapshot (id = server_seq снимка), затем agent_event…
GET /api/events/stream?since=N    → повтор событий с server_seq > N, затем живые события (снимка нет)
Last-Event-ID: N                  → то же, что since=N (так браузерный EventSource переподключается сам)
```

| Событие SSE | `id:` | Данные | Действие клиента |
|---|---|---|---|
| `hello` (07.1) | — | `{protocol: "cp-events/1", scope, since, heartbeat_s, max_stream_s, ts}` | Первое событие потока. `scope` = guest/user/owner: истёкшая сессия видна сразу |
| `snapshot` | server_seq снимка | `{scope, server_seq, ts, agents[], state_basis}` | Заменить состояние целиком |
| `agent_event` | server_seq события | Событие журнала (раздел 4) | Применить. Если `server_seq ≤ последнего применённого`, это дубль: пропустить |
| `heartbeat` | — | `{server_seq, cursor, scope, ts}` | Отметить соединение живым. Если сердцебиения нет больше `3 × HEARTBEAT_S`, считать поток устаревшим и переподключиться |
| `resync` | — | `{reason, pruned_through_seq}` | События удалены по сроку хранения. Переподключиться без курсора (новый снимок) |
| `reconnect` | — | `{cursor}` | Сервер закрывает поток через `CORP_SSE_MAX_S`. Переподключиться с `since=cursor` |

Новые события доставляются сразу после записи в журнал (уведомление внутри процесса, Phase 07.1). Опрос раз в `CORP_SSE_POLL_S` — запасной путь.

Гарантии:
- `server_seq` монотонный и не переиспользуется. Его выдаёт SQLite AUTOINCREMENT, повтор по `event_id` номер не тратит.
- Повтор с одного курсора возвращает те же события в том же порядке.
- Пропуски номеров в потоке нормальны: это события, скрытые фильтром видимости. Курсор всё равно продвигается, heartbeat сообщает `cursor`.
- `wf_seq` — локальный порядок внутри одного workflow. Он не заменяет `server_seq`.

Лимиты (переменные окружения):

| Переменная | По умолчанию | Смысл |
|---|---|---|
| `CORP_SSE_PER_USER` | 2 | Потоков на пользователя или на IP гостя (сверх лимита — 429) |
| `CORP_SSE_TOTAL` | 50 | Потоков на процесс |
| `CORP_SSE_HEARTBEAT_S` | 15 | Период сердцебиения |
| `CORP_SSE_POLL_S` | 1.0 | Период опроса журнала |
| `CORP_SSE_MAX_S` | 1800 | Максимальная длительность одного потока |

Общие лимиты HTTP mini-app (rate limit) действуют и здесь.

## 4. Событие журнала

| Поле | Тип | Описание |
|---|---|---|
| `server_seq` | int | Глобальный монотонный номер (курсор) |
| `event_id` | uuid | Ключ дедупликации |
| `ts` | ISO-8601 UTC | Время события |
| `type` | enum | `task.*`, `handoff.*`, `workflow.*`, `data.*`, `decision.made`, `agent.*`, `schedule.*`, `system.*` (полный список — `EVENT_TYPES`) |
| `visibility` | `public`/`user`/`owner` | Кому видно |
| `owner_user_id` | int \| `u_…` \| null | Владелец события (псевдоним для чужих при чтении владельцем платформы) |
| `agent_id`, `agent_kind`, `department_id` | str | Кто выполнял |
| `workflow_id`, `task_id`, `parent_task_id`, `correlation_id` | str | Связи |
| `wf_seq` | int | Порядок внутри workflow |
| `status` | str \| null | Статус задачи на момент события |
| `payload` | object | Без секретов: ключи вроде `token` и `password` и значения, похожие на ключи, заменяются на `[скрыто]` |
| `handoff` | object \| null | `{result_id, from_agent_id, to_agent_id, result_hash}` |
| `error` | object \| null | `{code, message, retryable}` без трассировок |
| `cost` | object | `{llm_cost_usd: 0.0, llm_tokens_in: 0, llm_tokens_out: 0}` |
| `schema_version` | int | 1 |

Ограничения журнала:
- Размер события — до 8 КБ. Больше — отклоняется и учитывается в `journal_rejects`.
- Хранение — 30 дней и 500 000 строк, после этого `prune()` и `pruned_through_seq`.
- UPDATE запрещён триггером.

## 5. Примеры JSON

`GET /api/agents` (сокращено):

```json
{"ok": true, "server_seq": 68, "ts": "2026-12-07T21:18:40.512Z",
 "state_basis": "вычислено из журнала событий; визуальное состояние — производное",
 "agents": [
  {"agent_id": "data_center.bls_collector", "display_name": "Сборщик BLS", "department_id": "data_center",
   "agent_kind": "service", "enabled": true, "critical": false, "operational_status": "active",
   "operational_state": "idle", "current_task": null, "last_task": "collect_bls",
   "last_event_ts": "2026-12-07T21:18:36.901Z", "pending_handoffs": [], "visual_state": "at_desk_idle"},
  {"agent_id": "ai_management.ai_director", "agent_kind": "coordinator", "operational_status": "planned",
   "operational_state": "planned", "visual_state": "not_hired"}]}
```

`agent_event` (handoff подтверждён получателем):

```json
{"server_seq": 30, "event_id": "1ab923be-316d-4ffd-b6ff-122167008509", "ts": "2026-12-07T21:00:00.000Z",
 "type": "handoff.ack", "visibility": "user", "owner_user_id": 1, "agent_id": "intelligence.macro_analyst",
 "agent_kind": "algorithmic", "department_id": "intelligence", "workflow_id": "wf_3a36…", "task_id": "tk_54a6…",
 "wf_seq": 30, "status": null, "payload": {},
 "handoff": {"from_agent_id": "data_center.bls_collector", "result_id": "res_tk_78fc…_tk_54a6…",
             "result_hash": "sha256:1ae2ae17…"},
 "error": null, "cost": {"llm_cost_usd": 0.0, "llm_tokens_in": 0, "llm_tokens_out": 0}, "schema_version": 1}
```

Поток SSE на проводе:

```
retry: 5000

id: 0
event: snapshot
data: {"server_seq": 0, "agents": [...]}

id: 1
event: agent_event
data: {"server_seq": 1, "type": "workflow.started", ...}

event: heartbeat
data: {"server_seq": 68, "cursor": 68, "ts": "2026-12-07T21:18:41.020Z"}
```

`POST /api/corp/research`:

```json
→ {"kind": "macro_brief"}         (заголовки: Authorization, X-CP-Request: 1, X-Idempotency-Key: k-1)
← {"ok": true, "workflow_id": "wf_…", "duplicate": false}
```

## 6. OpenAPI 3.1 (сокращённо)

```yaml
openapi: 3.1.0
info: {title: CryptoPilot Corp API, version: 0.7.0}
components:
  securitySchemes:
    bearer: {type: http, scheme: bearer}
    cookie: {type: apiKey, in: cookie, name: cp_session}
  schemas:
    AgentEvent:
      type: object
      required: [server_seq, event_id, ts, type, visibility, agent_id, schema_version]
      properties:
        server_seq: {type: integer}
        event_id: {type: string, format: uuid}
        ts: {type: string, format: date-time}
        type: {type: string}
        visibility: {enum: [public, user, owner]}
        owner_user_id: {oneOf: [{type: integer}, {type: string}, {type: "null"}]}
        agent_id: {type: string}
        agent_kind: {enum: [algorithmic, service, llm, coordinator, risk_gate, human_approval]}
        department_id: {type: string}
        workflow_id: {type: [string, "null"]}
        task_id: {type: [string, "null"]}
        wf_seq: {type: [integer, "null"]}
        status: {type: [string, "null"]}
        payload: {type: object}
        handoff: {type: [object, "null"]}
        error: {type: [object, "null"]}
        cost: {type: object}
        schema_version: {const: 1}
    EventsPage:
      type: object
      properties:
        events: {type: array, items: {$ref: "#/components/schemas/AgentEvent"}}
        server_seq: {type: integer}
        next_since: {type: integer}
        more: {type: boolean}
        resync_required: {type: boolean}
        pruned_through_seq: {type: integer}
paths:
  /api/agents:
    get: {summary: Снимок агентов, responses: {"200": {description: OK}}}
  /api/events:
    get:
      summary: История событий по курсору
      parameters:
        - {name: since, in: query, schema: {type: integer, minimum: 0}}
        - {name: limit, in: query, schema: {type: integer, minimum: 1, maximum: 1000}}
        - {name: agent, in: query, schema: {type: string, maxLength: 80}}
        - {name: department, in: query, schema: {type: string, maxLength: 80}}
        - {name: workflow, in: query, schema: {type: string, maxLength: 80}}
        - {name: type, in: query, schema: {type: string, maxLength: 80}}
      responses:
        "200": {content: {application/json: {schema: {$ref: "#/components/schemas/EventsPage"}}}}
        "400": {description: неверный фильтр}
  /api/events/stream:
    get:
      summary: SSE (snapshot | agent_event | heartbeat | resync | reconnect)
      parameters:
        - {name: since, in: query, schema: {type: integer, minimum: 0}}
        - {name: Last-Event-ID, in: header, schema: {type: integer}}
      responses:
        "200": {content: {text/event-stream: {}}}
        "429": {description: превышен лимит потоков}
  /api/corp/overview:
    get: {security: [{bearer: []}, {cookie: []}], responses: {"200": {}, "401": {}, "403": {}}}
  /api/corp/workflows/{id}:
    get: {responses: {"200": {}, "404": {description: нет или чужой}}}
  /api/corp/research:
    post:
      requestBody: {content: {application/json: {schema: {properties: {kind: {const: macro_brief}}}}}}
      responses: {"200": {}, "400": {}, "401": {}, "403": {}, "409": {}}
  /api/corp/workflows/{id}/cancel:
    post: {responses: {"200": {}, "403": {}}}
  /api/corp/agents/{id}/enabled:
    post:
      requestBody: {content: {application/json: {schema: {properties: {enabled: {type: boolean}}}}}}
      responses: {"200": {}, "409": {description: критическая служба или planned-роль}}
```

## 7. Проверено

- `tests/test_corp_api.py`, 11 тестов: изоляция REST и SSE, гость, снимок из журнала, повтор без дублей, Last-Event-ID, heartbeat, resync после очистки, лимит потоков, права владельца, идемпотентность, критические службы, страница без внешних ссылок и запрещённых слов.
- Реальный локальный прогон через HTTP — `docs/PHASE07_REPORT_RUN.md`.
