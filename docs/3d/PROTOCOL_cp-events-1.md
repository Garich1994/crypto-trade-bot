# Протокол потока `cp-events/1` — справочник по проводу

Дополнение к `SPEC_v1.md` (§5–§8). Там — смысл состояний и правила клиента; здесь — точный формат байтов в потоке
и поля. Примеры ниже взяты из `sse/*.txt` — это запись реального потока сервера (`scripts/build_3d_kit.py`), а не
ручной макет.

## 1. Транспорт

| | |
|---|---|
| Запрос | `GET /api/events/stream` (HTTPS, тот же домен, что mini-app) |
| Ответ | `200`, `Content-Type: text/event-stream; charset=utf-8`, `Cache-Control: no-cache, no-store` |
| Вход | cookie сессии (браузер, `withCredentials: true`) или `Authorization: Bearer <token>` (нативный клиент). Токен в URL запрещён |
| Курсор | `?since=N` или заголовок `Last-Event-ID: N` (так браузер переподключается сам) |
| Фильтры (необязательно) | `agent`, `department`, `workflow`, `type` — латиница, цифры, `._-:`, до 80 символов |
| Ошибки | `429 too_many_streams` — больше 2 потоков на пользователя или 50 на сервер; `400 bad_request` — неверный фильтр |

Кодировка — UTF-8. Каждый кадр SSE: необязательная строка `id: <server_seq>`, строка `event: <тип>`, одна строка
`data: <JSON>` и пустая строка. Первой приходит строка `retry: 5000` (пауза браузера перед переподключением, мс).

## 2. Кадры

| `event:` | `id:` | `data` | Когда |
|---|---|---|---|
| `hello` | нет | `{protocol, scope, since, heartbeat_s, max_stream_s, ts}` | Всегда первым |
| `snapshot` | `server_seq` снимка | `{scope, server_seq, ts, agents[], state_basis}` | Только без курсора |
| `agent_event` | `server_seq` события | событие журнала (§3) | По мере записи в журнал |
| `heartbeat` | нет | `{server_seq, cursor, scope, ts}` | Раз в `heartbeat_s` (15 с по умолчанию) |
| `resync` | нет | `{reason, pruned_through_seq}` | Курсор старше срока хранения журнала; поток закрывается |
| `reconnect` | нет | `{cursor}` | Через `max_stream_s` (30 мин); поток закрывается |

Пример начала потока без курсора (`sse/stream_snapshot.txt`, сокращено):

```
retry: 5000

event: hello
data: {"protocol": "cp-events/1", "scope": "user", "since": null, "heartbeat_s": 15.0, ...}

id: 85
event: snapshot
data: {"scope": "user", "server_seq": 85, "ts": "...", "agents": [{"agent_id": "ai_management.ai_director", ...}]}

event: heartbeat
data: {"server_seq": 85, "cursor": 85, "scope": "user", "ts": "..."}
```

В записи `heartbeat_s` = 0.3 с: генератор ускоряет поток, чтобы запись была короткой. На сервере — 15 с.

Продолжение по курсору (`sse/stream_resume_since.txt`, `sse/stream_last_event_id.txt`): `hello` с `"since": N`,
снимка нет, сразу `agent_event` с `server_seq > N`.

## 3. Поля `agent_event`

| Поле | Тип | Обязательно | Смысл |
|---|---|---|---|
| `schema_version` | int | да | `1`. Новое поле — совместимо; смена смысла — `cp-events/2` |
| `server_seq` | int | да | Глобальный порядок и курсор. Применять только по возрастанию |
| `event_id` | UUID | да | Ключ дедупликации |
| `ts` | ISO-8601 UTC, мс | да | Время события. Для порядка не использовать |
| `type` | строка | да | Тип (`SPEC_v1.md` §5). Неизвестный тип — пропустить |
| `visibility` | `public` / `user` / `owner` | да | Кто видит. Сервер фильтрует сам |
| `owner_user_id` | int / `u_<hex>` / null | для `user` | Владелец события. В DEMO — условный `1` |
| `agent_id`, `department_id`, `agent_kind` | строка | да | Сотрудник и его отдел (`employees.json`) |
| `workflow_id`, `correlation_id` | `wf_<32 hex>` | для задач | Процесс |
| `wf_seq` | int | для задач | Порядок внутри процесса без пропусков |
| `task_id`, `parent_task_id` | строка / null | для задач | Задача |
| `status` | строка | да | Статус задачи или процесса после события |
| `handoff` | объект / null | для `handoff.*` | `sent` (пишет отправитель): `{result_id, result_hash, to_agent_id, to_task_id}`; `received`/`ack` (пишет получатель): `{result_id, from_agent_id[, result_hash]}` |
| `error` | объект / null | при сбое | `{code, message, retryable}` без трассировок |
| `payload` | объект | да | Детали по типу (имя задачи, зависимости, итог). До 8 КБ на событие |
| `cost` | объект | да | `{llm_cost_usd, llm_tokens_in, llm_tokens_out[, cpu_ms]}` — расход вычислений. Денег и сделок нет |

## 4. Гарантии сервера

1. `server_seq` строго растёт; пропуски номеров — события, скрытые фильтром видимости.
2. Повтор с одного курсора даёт те же события в том же порядке.
3. `wf_seq` внутри процесса — 1, 2, 3, … без пропусков, в том же порядке, что `server_seq`, и после перезапуска.
4. Сервер не ждёт клиента и не принимает от него ничего: 3D-клиент только читает.
5. Торговых, денежных и биржевых событий в протоколе нет.

## 5. Совместимость

Клиент обязан игнорировать неизвестные кадры, типы событий и поля. `hello.protocol` ≠ `cp-events/1` → клиент
показывает «требуется обновление клиента» и не применяет события.
