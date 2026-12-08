# Согласованные тестовые сценарии 3D-клиента (cp-events/1)

Каждый сценарий проверяется на сервере (`corp/state.py`) и в эталонном адаптере (`adapter/cp_events_adapter.js`)
одними и теми же событиями. Тесты: `tests/test_3d_kit.py`. Клиент 3D считается совместимым, если на тех же событиях
выдаёт те же `operational_state` / `visual_state`.

| № | Сценарий | Данные | Ожидаемое поведение |
|---|---|---|---|
| S1 | Макро-обзор с подтверждением владельца | `demo/macro_brief_approval.jsonl` + `.states.json` | агенты работают по очереди; `owner_approval` → `visiting_owner_office`; после решения — `at_desk_idle` |
| S2 | Календарь | `demo/calendar.jsonl` | короткая цепочка без ошибок |
| S3 | Сбой источника | `demo/source_failure.jsonl` | `task.retry_scheduled` → агент НЕ работает (`idle`, значок «повтор»); итог `task.failed` → `at_console_alert` |
| S4 | Снимок + продолжение | тест `AdapterTests.snapshot` | передача, известная только из снимка, снимается `handoff.ack` |
| S5 | Повтор задачи | `RETRY_LOST` (события 1–4) в `tests/test_3d_kit.py` | `task.started` → `at_desk_working`; `task.retry_scheduled` → `at_desk_idle` + индикатор `retry`; повторный `task.started` → `at_desk_working`; `task.succeeded` → `at_desk_idle` |
| S6 | Потерянная передача | `RETRY_LOST` (события 5–7) | `handoff.sent` → `walking_to:<отдел>`; `handoff.redelivered` → всё ещё `walking_to`; `handoff.lost` → отправитель возвращается к столу (`at_desk_idle`) + индикатор `handoff_lost` |
| S7 | Дубли и неизвестные типы | любой demo + повтор первого события | дубль (`server_seq ≤ lastSeq`) игнорируется; неизвестный тип не ломает клиента |
| S8 | Вакансии | `registry_v2.json` | `level` = `blocked`/`merged` → рабочее место `vacancy` (`not_hired`), а не работающий сотрудник |

## Исправленные расхождения SPEC ↔ эталонный адаптер (2026-12-08)

- `task.retry_scheduled`. SPEC §3.3: повтор не делает агента «работающим». Раньше и адаптер, и сервер держали задачу
  открытой до следующего `task.started`. Теперь задача закрывается, агент становится `idle`, адаптер ставит
  `indicator = {type: "retry"}`.
- `handoff.lost`. SPEC §5: короткий индикатор у отправителя. Раньше передача оставалась «в пути» навсегда
  (`walking_to`). Теперь она снимается, адаптер ставит `indicator = {type: "handoff_lost"}`.

Поле `indicator` — необязательное расширение адаптера (SPEC: неизвестные поля не ломают клиента). Сервер его не
передаёт: клиент выводит индикатор из потока событий.
