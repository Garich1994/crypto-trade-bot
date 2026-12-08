# Подключение будущего SSE-адаптера 3D-клиента

Эталонная реализация — `adapter/cp_events_adapter.js` (без зависимостей, без Three.js). Её можно взять как есть или
повторить на другом языке. Правила — `SPEC_v1.md` §3, §6–§9; формат — `PROTOCOL_cp-events-1.md`.

## 1. Слои

```
сервер CryptoPilot ──SSE cp-events/1──▶ connectCpEvents ──▶ CorpStateReducer ──onState──▶ сцена (анимации)
                                         (связь, курсор)      (состояния)                (только рисует)
```

Сцена ничего не отправляет на сервер и не влияет на работу корпорации. Анимации (дойти, сесть) — только на клиенте.

## 2. Шаги подключения

1. Загрузить `employees.json` (или `GET /api/agents`) и расставить рабочие места по `agent_id` и `department_id`.
   `planned`/`unavailable` — вакансия.
2. Создать адаптер:

   ```js
   const reducer = new CpEvents.CorpStateReducer(employees);
   const conn = CpEvents.connectCpEvents({
     url: "/api/events/stream",          // тот же домен; cookie сессии mini-app
     expectedScope: "user",              // или "owner"; иначе «сессия истекла»
     reducer,
     onState: (states, reason) => scene.update(states, {animate: reason === "event"}),
     onStatus: (status, detail) => scene.banner(status, detail),
   });
   ```

3. `onState` получает `{agent_id: {operational_state, visual_state}}`. Сцена меняет позу и место сотрудника.
4. Раз в минуту, пока вкладка открыта, вызывать `scene.update(reducer.states())`: `coffee_break` и `resting` зависят от
   времени простоя. Это перерисовка, сервер не опрашивается.
5. При долгой работе можно сверяться со снимком `GET /api/agents` (не чаще 1 раза в секунду, лучше — раз в несколько
   минут) и звать `reducer.applySnapshot(snapshot)`.

## 3. Статусы `onStatus`

| Статус | Что показать |
|---|---|
| `connected` | Ничего (обычная работа) |
| `reconnecting` | Небольшой значок «переподключение»; браузер сам повторит с `Last-Event-ID` |
| `stale` | Серый офис, «данные устарели» — нет кадров дольше 3 × `heartbeat_s`; адаптер переподключается сам |
| `resync` | Короткая надпись; адаптер берёт новый снимок |
| `session_expired` | «Сессия истекла, войдите снова» — поток открылся не с ожидаемым `scope` |
| `unsupported_protocol` | «Требуется обновление клиента» |
| `closed` | Поток закрыт клиентом |

## 4. Разработка без сервера

```
cd docs/3d/tools
python replay_sse.py ../demo/macro_brief_approval.jsonl --delay 0.5
```

Поток на `http://127.0.0.1:8765/api/events/stream`: `hello`, начальный снимок, затем DEMO-события с паузой.
`?since=N` и `Last-Event-ID` работают так же, как на сервере. Ожидаемые итоговые состояния для проверки сцены —
`demo/*.states.json`.

## 5. Проверка своего адаптера

1. Проиграть `demo/macro_brief_approval.jsonl` до `server_seq`, указанного в первом элементе
   `demo/macro_brief_approval.states.json` (момент ожидания владельца). Состояния должны совпасть: `owner_approval` —
   `visiting_owner_office`, отправители результатов — `walking_to:<отдел>`.
2. Проиграть до конца — совпасть со вторым элементом.
3. `demo/source_failure.jsonl`: сборщик BLS — `error` / `at_console_alert`; передачи, которые адресат так и не
   подтвердил из-за сбоя процесса, видны как `walking_to:…`. Это честное отображение журнала, а не ошибка клиента.
4. Дубль события (`server_seq` ≤ последнего) не меняет состояние; неизвестный тип события не ломает клиент.
5. Чек-лист `SPEC_v1.md` §13.

Эталонный адаптер проходит пункты 1–4 автоматически: `tests/test_3d_kit.py` (Node.js, если установлен).
