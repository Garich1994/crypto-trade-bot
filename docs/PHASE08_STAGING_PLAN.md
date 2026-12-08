# Phase 08 — план безопасного staging для интегрированной ветки и запуск сбора 24/7

Статус на 2026-12-08: **план, не выполнен.** Production (`7b48e92`, Phase 03) не изменяется до конца 24-часового
наблюдения (2026-12-08 23:33:57 UTC) и без отдельного разрешения владельца после итогового отчёта.

## 0. Входные условия (все обязательны)

1. Итоговый отчёт наблюдения: `bash ~/cp-monitor/monitor24.sh summary` показывает «ЗАВЕРШЕНО», 1440/1440 мин,
   доступность ≥ 99,9%, 0 перезапусков, 0 OOM, 0 5xx, стабильная RAM. Ошибки в логах объяснены.
   Промежуточный разбор: 3 ошибки в 01:10:40–01:10:43 UTC — `TelegramServerError: Bad Gateway` от серверов Telegram.
   Бот повторил запрос и восстановил соединение в 01:11:18 (aiogram). Это внешний сбой, а не ошибка кода. Тревога
   монитора в 01:15 — ближайший замер после события.
2. Точная версия: полный SHA последнего коммита ветки `private-corporation`, запушенный в origin, с зелёным CI.
   Ветку при этом не сливать.
3. Свежий резервный набор всех баз production (`deploy.sh` делает его сам, с `integrity_check`).
4. Ресурсы перед запуском: ≥ 1 ГБ свободной RAM, ≥ 3 ГБ диска, нагрузка < 1,5, production healthy.

## 1. Staging той же версии (существующий `scripts/staging.sh`, изолированный compose-проект)

```
bash scripts/staging.sh up <ПОЛНЫЙ_SHA>      # образ из git archive этого SHA; без опубликованных портов
bash scripts/staging.sh check                # verify_deploy --quick + staging_check (39 проверок) внутри контейнера
bash scripts/staging.sh soak 30              # 30 мин замеров; стоп, если свободной RAM < 700 МБ
bash scripts/staging.sh down                 # удаление контейнера, тома, образа, копии базы
```

Дополнительно для интегрированной ветки (новое по сравнению с Phase 03):

| Проверка | Как | Критерий |
|---|---|---|
| Миграции и копия базы | `staging_check.py` | портфели совпадают, schema OK |
| Корпорация выключена по умолчанию | `CORP_API_ENABLED` не задан | `/api/corp/*` → 404/403 |
| Owner Intelligence Center | включить только в staging, владелец — тестовый id | `/owner/intel` 200 только владельцу; гость 401; пользователь 403 |
| Графики | `GET /owner/vendor/lightweight-charts.js` | sha256 = `PROVENANCE.json`; страница не загружает внешние скрипты |
| Workflow `trading_research` | `scripts/trading_research_run.py` внутри контейнера на копии реестра | succeeded; `trading_permission=none`; портфель `no_positions` без ошибок |
| Сетевые вызовы | `ss -tnp` / журнал Source Policy | только разрешённые хосты (Gemini public, BLS, NY Fed, Fed, Eurostat); 0 нарушений |
| Режимы | `PRIVATE_MODES_DENY` | `third_party_ai`, коммерческие режимы — OFF |
| Ресурсы | soak 30 мин | RAM staging без роста; production `/healthz` 200 во всех точках |

## 2. Production (только после staging и отдельного «да» владельца)

```
bash ~/cp-tools/deploy.sh deploy --commit <ПОЛНЫЙ_SHA>   # резервный набор → сборка → verify_deploy → откат при сбое
bash ~/cp-monitor/monitor24.sh start    # новое 24-часовое наблюдение
```

Откат: `bash ~/cp-tools/deploy.sh rollback` (к `last_good`). Восстановление баз: `deploy.sh restore-set КАТАЛОГ --yes`.

## 3. Приоритет: сбор данных 24/7 (личный режим, $0)

Сборщик готов и протестирован (`deploy/private-collector`). Он не зависит от слияния ветки: работает в отдельном
образе из отдельной копии кода и не трогает `/opt/cryptopilot`.

1. После 23:33:57 UTC и итогового отчёта — получить разрешение владельца.
2. `bash deploy/private-collector/install.sh --commit <ПОЛНЫЙ_SHA> --owner <id> --i-have-owner-approval`.
3. Проверка: `--status`. Через 15 минут: 3 прохода, 9 рядов без ошибок, `fw_collection` записан.
4. Наблюдение: 48 ч без пропусков. `collector_status.json` → `missing_48h = 0`.

Почему это приоритет: перспективная проверка требует ≥ 90 дней данных, собранных после регистрации исследования.
Каждый день задержки сдвигает самую раннюю дату честной проверки.

## 4. Согласованность сборщика 24/7 и приложения (добавлено 2026-12-08)

- Единственный регулярный сборщик закрытых свечей Gemini — `scripts/private_collector.py` (cron, flock + замок,
  журнал `~/cp-private/data/forward_journal.db`, неизменяемый, с цепочкой хешей).
- Приложение монтирует `~/cp-private/data` **только на чтение** в `/private-collector`
  (`PRIVATE_COLLECTOR_DATA_DIR` в `/opt/cryptopilot/.env`, `PRIVATE_FORWARD_DB_PATH=/private-collector/forward_journal.db`
  задан в `docker-compose.yml`). Рыночный отдел берёт часовые свечи из журнала, если он свежий
  (`corp/market_desk.py: CollectorJournalReader`), и запрашивает Gemini сам только когда журнал устарел или короче
  окна анализа. Стакан — всегда живой запрос. Панель владельца видит `collector_status.json`.
- Без `PRIVATE_COLLECTOR_DATA_DIR` монтируется пустой `./data/private-collector` — приложение работает как раньше.

Строки, добавляемые в `/opt/cryptopilot/.env` при деплое (не секреты; копия `.env` сохраняется перед правкой):

```
PRIVATE_COLLECTOR_DATA_DIR=/home/deploy/cp-private/data
CORP_OWNER_AUTOPILOT=1
```

Проверка после деплоя: обзор рынка показывает `origin: collector_journal` по всем трём символам; число запросов
свечей к Gemini из приложения — 0 при свежем журнале; после `docker compose restart bot` автопилот продолжает
расписание без повторных запусков того же слота (ключ идемпотентности `auto:вид:слот`).
