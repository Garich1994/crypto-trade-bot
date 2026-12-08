# Phase 08 — staging, деплой интегрированной версии и запуск работы 24/7

Статус на 2026-12-08 ~08:15 UTC: **подготовлено и отрепетировано локально; production не изменялся.**
Решение владельца («PRODUCTION ACTIVATION», 2026-12-08): развёртывание интегрированной версии разрешено **после
окончания наблюдения 2026-12-08 23:33:57 UTC** при выполнении всех технических критериев ниже. Отдельное
организационное согласование после успешного staging не требуется. Это не разрешение на реальные финансовые операции:
реальные деньги, торговые ключи, ордера, Live Trading и Testnet остаются выключенными.

## 0. Входные условия (все обязательны)

1. Итог наблюдения: `bash ~/cp-monitor/monitor24.sh summary` — «ЗАВЕРШЕНО», 1440/1440 мин, доступность ≥ 99,9%,
   0 перезапусков, 0 OOM, 0 5xx, RAM без роста. Ошибки в логах объяснены (3 ошибки 01:10 UTC —
   `TelegramServerError: Bad Gateway` серверов Telegram, бот восстановился сам в 01:11:18).
2. Точная версия: полный SHA последнего коммита ветки `private-corporation` с зелёным CI (фиксируется в
   `docs/CHECKPOINT.md`). Staging, деплой и сборщик используют **один и тот же SHA**.
3. Ресурсы перед staging: ≥ 1 ГБ свободной RAM, ≥ 3 ГБ диска, нагрузка < 1,5, production healthy (проверяет `staging.sh`).

## 1. Подготовка на сервере (не меняет работающий production)

```
# инструменты из точного SHA (старые копии сохраняются *.bak-7b48e92)
git -C /opt/cryptopilot fetch origin '+refs/heads/*:refs/remotes/origin/*'
for f in deploy.sh backup.py verify_deploy.py; do cp ~/cp-tools/$f ~/cp-tools/$f.bak-7b48e92; git -C /opt/cryptopilot show SHA:scripts/$f > ~/cp-tools/$f; done
git -C /opt/cryptopilot show SHA:scripts/staging.sh > ~/cp-staging/staging.sh
# пакет дневных свечей для торговой команды (10,8 МБ, 30 инструментов, 80 510 свечей Binance spot 1d; research)
~/cp-upload/research_daily.db   (sha256 7679eff8…0a0f6, загружен с ПК владельца)
```

## 2. Staging точного SHA (`scripts/staging.sh`, изолированный compose-проект `cpstaging`)

```
bash ~/cp-staging/staging.sh up <ПОЛНЫЙ_SHA>   # образ из git archive; копия journal.db; без портов; 0,5 CPU / 512 МБ
bash ~/cp-staging/staging.sh check             # verify_deploy --quick + staging_check внутри контейнера + изоляция
bash ~/cp-staging/staging.sh restart           # снимок → перезапуск → сравнение
bash ~/cp-staging/staging.sh soak 30           # замеры; стоп при свободной RAM < 700 МБ
bash ~/cp-staging/staging.sh down
```

`staging.sh` теперь берёт коммит из любой ветки origin и запускает **целевую конфигурацию**: `CORP_API_ENABLED=1`,
`CORP_OWNER_AUTOPILOT=1`, `RESEARCH_DAILY_DB_PATH` (копия пакета дневных свечей в томе staging). Владелец в staging —
`OWNER_TELEGRAM_IDS` из production (вход только подписью тестового токена staging, к настоящему боту он не подходит).
Telegram polling и рассылок в staging нет.

| Проверка (`staging_check.py`) | Критерий |
|---|---|
| Пользователи и портфели из копии | API = база; чужие данные 403; без входа 401 |
| Нет котировки → новая позиция отклонена | 409 DATA_UNAVAILABLE, баланс не изменился, отказ записан |
| Рыночные эндпоинты сайта | 451, без чисел-цен; показ и эталон выключены |
| MDE и хосты | только `data-api.binance.vision`; fapi запрещён; прокси нет |
| Глобальный центр `/api/owner/global` | 200 владельцу, 403 пользователю, 401 гостю; блоки markets, intermarket, corporation, workflows, onchain, arbitrage |
| 3D-финансы `/api/3d/finance` | 200 владельцу; контракт `cp-3d-finance/1`; без цен, стаканов и инструментов; POST 405 |
| Страницы `/owner/global`, `/owner/intel`, `/owner/command` | 200 владельцу |
| Реестр сотрудников | 37 записей, 35 включены (вакансия директора разведки и объединённая роль — выключены) |
| Автопилот | все 7 заданий в расписании: `market_review` (1 ч), `trading_research` (24 ч), `paper_exits` (1 мин), `news_scan` (12 ч), `director_review` (24 ч), `global_markets` (12 ч), `onchain_review` (6 ч); статус каждого `ok` |
| Базы корпорации | `PRAGMA quick_check = ok` для всех `data/corp/*.db` (в т.ч. `multiasset.db`) |
| Исследовательская история | `RESEARCH_DAILY_DB_PATH` читается, свечей > 0 |
| Брокер | paper; killswitch не изменён |

**Миграции.** В production сейчас одна база `data/journal.db` (схема Phase 03). Интегрированная версия добавляет
таблицы в неё идемпотентно (`CREATE TABLE IF NOT EXISTS`) и создаёт новые базы: `data/corp/{agent_events, agent_registry,
http_quota, macro, multiasset, news, orchestrator, schedule}.db`, `data/{private_market, private_paper, strategy_lab,
backtests}.db`. Реестр сотрудников при обновлении включает новые рабочие роли, но **сохраняет ручной выбор владельца**
(`changed_by` задан → `enabled` не меняется; тест `test_upgrade_enables_new_roles_but_keeps_owner_choice`).

### Локальная репетиция (выполнена 2026-12-08 08:01–08:12 UTC, Docker на ПК, коммит `3f1c984`)

- Контейнер с теми же ограничениями (0,5 CPU, 512 МБ, без capabilities), `staging_app.py`, тестовый владелец.
- Автопилот запустил все 7 заданий (и макро-бриф, календарь) за первую минуту; все workflow `succeeded` на реальных
  официальных источниках (Treasury, H.10, ECB, EIA, World Bank, BLS, NY Fed, Eurostat), Gemini WebSocket и Ethereum RPC.
  Календарь BLS — честно `unavailable`.
- `verify_deploy --quick`: 28/28; `staging_check`: 51 OK, 0 ошибок (2 предупреждения: в локальной пустой базе нет
  пользователей — на сервере будет копия production).
- Перезапуск (пересоздание контейнера): данные на месте, расписание сохранено, повторных запусков нет (8 workflow до и
  после; после старта выполнилась только ежеминутная проверка уровней).
- Память 114 → 148 МБ из 512, CPU в покое ~1%; данные 37 МБ (из них 10,8 МБ — пакет дневных свечей).
- Браузер (desktop и 375 px): вход владельца с главной, 19 вкладок глобального центра, крипто-центр (котировки WS,
  3 графика Lightweight Charts, основной и экспериментальный счета раздельно, риски, Strategy Lab), Command Center,
  запуск задания кнопкой. Найдено и исправлено: таблицы на телефоне растягивались по высоте; служебный статус
  `elsewhere` на карточке.

## 3. Production (после staging)

1. `main` переводится на проверенный SHA **без нового коммита** (fast-forward: `git push origin <SHA>:main`; ветка
   `private-corporation` уже содержит `main` целиком). Так в production попадает ровно тот SHA, что прошёл CI и staging;
   `deploy.sh` требует, чтобы коммит был в `origin/main`. PR #11 при этом GitHub отметит слитым.
2. Копия `.env`: `cp /opt/cryptopilot/.env ~/cp-deploy/env.bak-<время>` (права 600). Добавляются строки (не секреты):

   ```
   CORP_API_ENABLED=1
   CORP_OWNER_AUTOPILOT=1
   PRIVATE_COLLECTOR_DATA_DIR=/home/deploy/cp-private/data
   RESEARCH_DAILY_DB_PATH=/app/data/research_daily.db
   ```

   `mkdir -p ~/cp-private/data` до запуска (иначе docker создаст каталог от root). `research_daily.db` копируется в
   `/opt/cryptopilot/data/`. Для старой версии эти строки безвредны (она их не читает), откат их не требует убирать.
3. `bash ~/cp-tools/deploy.sh deploy --commit <ПОЛНЫЙ_SHA>` — резервный набор всех баз с проверкой → сборка (старая
   версия работает) → запуск → healthcheck → verify_deploy → проверка снаружи → проверка перезапуска → фиксация
   `last-good-commit`. При любом сбое — автоматический возврат.
4. Проверка: `staging_check`-эквивалент на production только чтением (`verify_deploy`), `/api/owner/global` и
   `/api/3d/finance` 401 без входа, все 7 заданий `ok` через 2–5 минут, целостность баз.
5. Сборщик 24/7: `bash deploy/private-collector/install.sh --commit <ПОЛНЫЙ_SHA> --owner <id> --i-have-owner-approval`
   (отдельный образ, cron с flock, журнал `~/cp-private/data/forward_journal.db`). Через 15 мин: 3 прохода, 9 рядов.
   После этого рыночный отдел берёт свечи из журнала (`origin: collector_journal`).
6. Проверка перезапуска production (`docker compose restart bot`): расписание продолжается без повторов слота.
7. Новое 24-часовое наблюдение: `bash ~/cp-monitor/monitor24.sh start`.

Откат: `bash ~/cp-tools/deploy.sh rollback` (к `7b48e92`, сборка из git). Базы: `deploy.sh restore-set КАТАЛОГ --yes`.
Сборщик: `bash ~/cp-private/src/deploy/private-collector/uninstall.sh` (данные не удаляются).

## 4. Согласованность сборщика 24/7 и приложения (без дублей и конфликтов)

- Единственный регулярный сборщик закрытых свечей Gemini — `scripts/private_collector.py` (cron, flock + замок,
  журнал неизменяемый, с цепочкой хешей). Приложение монтирует `~/cp-private/data` **только на чтение**.
- Рыночный отдел берёт часовые свечи из журнала, если он свежий, и запрашивает Gemini сам только когда журнал устарел.
- Расписание автопилота — в SQLite (`schedule.db`), запуск под арендой и с ключом `auto:вид:слот`: один запуск на слот
  даже после перезапуска. `CORP_SCHEDULER_ENABLED` не включается (автопилот ведёт свой цикл).
- Основной виртуальный счёт исполняет только стратегии, допущенные владельцем; экспериментальный — отдельный счёт.
  Сделок «для демонстрации» нет: при отсутствии допущенных стратегий результат честно `nothing_to_execute`.

## 5. Ресурсы

VPS: 2 CPU, 3,8 ГБ RAM (свободно ~2,9 ГБ), диск 30 ГБ свободно. Бот сейчас ~212 МБ. Ожидаемо после деплоя: +150–250 МБ
(корпорация, автопилот, поток Gemini), сборщик — короткие проходы раз в 5 минут. Данные: ~40 МБ в первый день.
