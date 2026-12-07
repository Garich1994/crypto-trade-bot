# CryptoPilot — архитектура (как есть, 2026-12-06)

## 1. Обзор

```
 Браузер / Telegram Mini App                       Telegram
   index.html (vanilla JS, Lightweight Charts)        │ long polling
   │  REST /api/*            │ WS (напрямую)          │
   ▼                         ▼                        ▼
 Caddy (HTTPS, 80/443) ──► aiohttp miniapp/server.py ◄── один процесс ──► aiogram bot/main.py
                              │   фоновые циклы: _refresh_loop 300 с, best_setups 1800 с,
                              │   alerts 120 с, brief 900 с, autopush 900 с
                              ▼
                         agents/* (правила, Монте-Карло)
                              │
          ┌───────────────────┼─────────────────────────────┐
          ▼                   ▼                             ▼
 Binance public REST   RSS CoinDesk/Cointelegraph   SQLite data/journal.db
 data-api.binance.vision (+ api.binance.com запасной; fapi для funding)
 Браузер: WS data-stream.binance.vision (+ stream.binance.com запасной)
```

- **Один контейнер, один процесс** (`bot/main.py:118-149`): Telegram-бот, веб-сервер и все фоновые циклы.
  Падение одного компонента влияет на остальные; рестарт сбрасывает все кэши.
- Docker compose: `bot` (python:3.11-slim, порт 8080 только внутри сети, volume `./data`) + `caddy:2` (авто-HTTPS).
- Секреты только в `.env` на сервере; в образ и git не попадают.

## 2. Агенты (`agents/`)

| Модуль | Что делает | Тип |
|---|---|---|
| data_agent | REST Binance, кэш 60 с, 1 повтор, перебор хостов; `get_klines_range` — параллельная выборка истории | транспорт |
| scanner_agent | `scan_all` — вся вселенная (≤400 по объёму, 24 параллельно, бюджет 170 с, отсев «мёртвых» пар >3 дней); `scan(30)` — топ-30 для brief/best; `score_setup` 0–100 (тренд 30 + объём 25 + RSI 20 + уровень 15 + структура 10) | правила |
| ta_agent | EMA/RSI/MACD/ATR/BB, свинг-уровни S/R, funding | правила |
| entry_agent | `score_entry` 0–100 с факторами | правила |
| exit_agent | `plan_exit`: стоп = 1.5×ATR с привязкой к S/R, тейк1 = 1.5R, тейк2 = 2R | правила |
| skeptic_agent | 5 проверок «против» сетапа | правила |
| risk_agent / budget_agent | лимиты риска %, размер позиции | калькуляторы |
| backtest_agent | `backtest` (replay уровней на истории), `monte_carlo` (10 000 путей, 5-мин бары 60 дн., seed 19), `time_machine` | статистика |
| news_agent | RSS за 24 ч, фильтр по тикеру/имени монеты | правила |
| whale_agent | крупные aggTrades; ликвидации — честная заглушка | правила |
| alerts_agent | одноразовые алерты (цена, RSI, 24ч, объём) | правила |
| paper_agent / journal_agent | бумажный счёт (старт 10 000 USDT), журнал и статистика | CRUD |
| broker_agent | paper / testnet / live; live только при `BROKER_MODE=live`; killswitch; подтверждение кнопкой | исполнение |
| coordinator_agent | brief: scan → analyze → entry → exit → skeptic; подписки | оркестрация правил |
| best_setups.py | топ-идеи (score ≥70, скептик 5/5, гейт PASS), кэш 30 мин; источник автопуша | правила |
| market_index.py | индекс 0–100: широта 40 + импульс 30 + объём 30 по топ-30 | формула |
| autopush_agent | пуш топ-идей (score ≥75), антиспам, тихие часы | правила |
| chart_agent | PNG-графики для бота (matplotlib) | рендер |

**LLM в проекте нет.** Все «агенты» — детерминированный код; единственная стохастическая часть — Монте-Карло с фиксированным seed.

## 3. HTTP API (`miniapp/server.py`)

| Метод и путь | Назначение | Кэш |
|---|---|---|
| GET `/`, `/healthz`, `/api/config` | страница, живость, версия + имя бота | — |
| GET `/api/scan` | вся вселенная, отсортирована по score | фон 300 с |
| GET `/api/market_index`, `/api/brief` | индекс рынка, brief | фон 300 с |
| GET `/api/best` | топ-идеи | фон 1800 с |
| GET `/api/klines` (≤300), `/api/ta`, `/api/entry`, `/api/exit`, `/api/skeptic`, `/api/risk`, `/api/budget`, `/api/whales`, `/api/news`, `/api/market` | расчёты по паре | data_agent 60 с |
| GET `/api/timemachine` | Монте-Карло + replay | 600 с на набор уровней |
| POST `/api/auth/webapp` `{init_data}` · POST `/api/auth/telegram` `{поля Login Widget}` · POST `/api/auth/logout` | вход/выход, серверная сессия | — |
| GET `/api/me`, `/api/me/paper`, `/api/me/journal`, `/api/me/alerts`, `/api/me/rejections` | данные **вошедшего** пользователя | — |
| POST `/api/me/paper/open` | paper-позиция по билету → Safety Engine | — |
| GET `/api/paper/{uid}`, `/api/journal/{uid}`, `/api/alerts/{uid}`, POST `/api/paper/{uid}/open` | совместимость: только если `uid` = id сессии (иначе 403, без входа 401) | — |
| GET `/api/admin/limits` (owner/admin), `/api/admin/audit`, `/api/admin/rejections` | основа админ-панели, только чтение | — |
| GET `/vendor/*` | Lightweight Charts 4.1.3 (локально) | статика |

Коды: 200 успех; 400 неверный ввод; 401 нет/просрочена сессия или подпись; 403 нет прав / чужие данные / CSRF;
409 отказ Safety Engine (`code` + причина); 413 тело > 64 КБ; 429 лимит запросов (`Retry-After`);
502 источник данных недоступен; 503 сервер занят расчётами / вход не настроен; 500 — только `error_id`, без деталей.

Все запросы проходят `miniapp/security.py::security_middleware`: сессия → `request["uid"]`, rate limit,
CSRF (для POST обязателен заголовок `X-CP-Request: 1` и свой `Origin`), безопасные ошибки, заголовки `nosniff`/`no-store`.

## 4. Идентификация, сессии, роли (Phase 02)

- **Mini App:** фронт отправляет `Telegram.WebApp.initData` → сервер проверяет HMAC-SHA256
  (`secret = HMAC("WebAppData", BOT_TOKEN)`), срок `auth_date` (`AUTH_MAX_AGE_SEC`, 24 ч; из будущего ≤ 60 с).
- **Сайт:** Telegram Login Widget → сервер проверяет `hash` (`secret = SHA256(BOT_TOKEN)`) и срок.
- **Сессия:** случайный токен 256 бит; в БД (`auth_sessions`) только SHA-256 хеш; TTL `SESSION_TTL_HOURS` (168);
  cookie `cp_session` (HttpOnly, SameSite=Lax, Secure на HTTPS) + `Authorization: Bearer` (Telegram-iframe режет cookie;
  токен в `sessionStorage`). Выход отзывает сессию. `user_id` из URL/тела/параметров не используется как личность.
- **Роли** (`core/roles.py`): owner (`OWNER_TELEGRAM_IDS`), admin (`ADMIN_TELEGRAM_IDS`), user (вошедший), guest.
  Права — таблица `PERMISSIONS`; неизвестное право → запрет; владелец не задан → действия владельца запрещены всем.
  Только владелец: режим брокера, killswitch, testnet/live-ордера, управление лимитами и системой.
- **Аудит** (`core/audit.py`, таблица `audit_log` + JSON-лог `cryptopilot.audit`): вход/выход/ошибки входа, отказы в доступе,
  попытки чужих данных, лимиты запросов, открытие позиций, отказы Safety Engine, killswitch, смена режима, восстановление.
  Секреты в деталях маскируются.

## 4a. Financial Safety Engine (`agents/safety_agent/engine.py`)

Единая точка для всех каналов (сайт, бот, брокер). Порядок проверок `open_paper_position`:
killswitch → лимиты заданы → валидация (символ, сторона, qty, стоп обязателен) → идемпотентность (ключ билета/сообщения)
→ окно дублей → серверная котировка и её возраст → отклонение цены билета → уровни и R:R → размер позиции →
число позиций → риск на сделку → риск портфеля → дневной убыток (факт и с учётом новой позиции, UTC-сутки) → баланс → исполнение.
Отказ → `safety_rejections` + аудит, позиция не создаётся; ошибка расчёта → `CALC_ERROR` (безопасная остановка).
Последовательность на пользователя — `asyncio.Lock`; дубли — таблица `safety_ops` (уникальный ключ).
`recover_on_startup()` при старте бота: незавершённые операции старше 5 мин помечаются `failed`, состояние берётся из БД.

## 5. Данные

SQLite `data/journal.db` (volume, переживает пересборку; `CRYPTOPILOT_DB_PATH` — для тестов). Таблицы: `alerts`, `trades`, `paper_balance`,
`paper_positions` (+ `fee_rate`, `fee_usdt` с Phase 02), `paper_orders`, `brief_subs`, `push_subs`, `push_log`, `broker_state`,
`auth_sessions`, `audit_log`, `safety_rejections`, `safety_ops` (Phase 02).
Схема создаётся лениво (`CREATE TABLE IF NOT EXISTS`), миграции — ручные `ALTER`.
Синхронный sqlite3 вызывается внутри event loop (кроме `api_paper_open`). Бэкап — `scripts/deploy.sh`.

## 6. Рыночные данные и реальное время

**Phase 03 (ветка, на проде ещё нет):** все серверные запросы идут через Market Data Engine (`market_data/`,
см. `MARKET_DATA_ENGINE.md`): адаптеры Binance и Bybit V5, общий транспорт (одна сессия, лимиты, single-flight,
backoff), WebSocket-потоки, история закрытых свечей (`data/market_data.db`), Data Quality, реестр инструментов,
события Data Center. `agents/data_agent` — совместимый фасад. Safety Engine берёт котировку через
`engine().safety_quote()` (только Binance spot, без резерва, строгая свежесть).

| Канал | Источник | Доступ из США |
|---|---|---|
| REST (сервер) | `data-api.binance.vision` → `api.binance.com` | mirror ✅ / основной ❌ 451 |
| Funding (сервер) | `fapi.binance.com` | ❌ 451 (проверено), на сервере (DE) ✅ |
| Bybit V5 REST/WS (сервер, Phase 03) | `api.bybit.com`, `stream.bybit.com` | ❌ 403 geo-block, на сервере (DE) ✅ |
| WS (браузер) | `data-stream.binance.vision` → `stream.binance.com:9443` | mirror ✅ / основной ❌ 451 |
| Новости | RSS CoinDesk, Cointelegraph | ✅ (CoinDesk отвечал 429) |

Свечи для графиков и «живого» анализа запрашиваются с последней **незакрытой** свечой (помечена `closed=False`);
бэктест, Монте-Карло и Market Index (объём) с Phase 03 используют только закрытые свечи — см. QUANT_AUDIT.

## 7. Кэши и фоновые задачи

| Кэш | TTL | Замечание |
|---|---|---|
| data_agent `_cache` | 60 с | ≤ 3000 записей, просроченные вычищаются |
| `_SCAN/_INDEX/_BRIEF_CACHE` | пересчёт 300 с | при старте — `warming` |
| best_setups | 1800 с | источник `/best` и автопуша |
| `_TM_CACHE` | 600 с | LRU ≤ 256; расчёты через `HeavyGuard` (≤2 одновременно, очередь 4, singleflight) |

Фон: alerts + лимитные и paper-проверки 120 с; brief 900 с; autopush 900 с; refresh 300 с; best 1800 с;
обслуживание (`core/maintenance.py`) 30 мин: копия базы, хранение копий, обрезка `audit_log`; «пульс» опроса Telegram 30 с.
Каждый цикл пишет «пульс» в таблицу `heartbeats` (`core/health.py`); `/healthz` отвечает 503, если база недоступна
или опрос Telegram не подавал признаков жизни > 300 с.

### Доставка алертов (Phase 02.1)

`active → pending → fired | failed`. Алерт помечается `pending` атомарно (`WHERE status='active'`), в Telegram уходит
сообщение, и **только после успешной отправки** вызывается `confirm_delivery` (`fired`). Временная ошибка → повтор по
расписанию 1/5/15/60/180 мин (до 6 попыток, до 24 ч); постоянная (бот заблокирован, чат не найден) → `failed`.
Захват события — «арендой» (`next_attempt_at`, 5 мин), поэтому два цикла не отправят одно и то же дважды.
Гарантия — «хотя бы раз»: дубль возможен только при падении процесса между отправкой и подтверждением.

## 8. Безопасность (после Phase 02)

- ✅ Секреты в `.env`; live только через `BROKER_MODE=live`; подтверждение ордера кнопкой.
- ✅ Серверная аутентификация (initData / Login Widget), сессии, изоляция пользователей, роли, аудит.
- ✅ Safety Engine для всех открытий позиций; fail-closed при отсутствии лимитов.
- ✅ Rate limiting (aiohttp, по IP и пользователю; `X-Forwarded-For` доверяется только от локального прокси), лимит тела 64 КБ,
  защита Монте-Карло, валидация ввода, ошибки без деталей.
- ✅ Тесты: `tests/` (unit + HTTP, временная БД, фиктивный токен, без сети) и CI `.github/workflows/ci.yml`.
- ✅ (Phase 02.1) CSP на главной (`miniapp/security.py`): `default-src 'self'`, Telegram WebApp/Login Widget,
  `connect-src` — свой домен и потоки Binance; `'unsafe-inline'` остаётся из-за inline-обработчиков страницы
  (вынос в отдельные файлы — задача этапа Premium UI), `'unsafe-eval'` — только при включённом Login Widget.
  Режимы `CSP_MODE=enforce|report-only|off`, отчёты — `/api/csp-report`. HSTS за HTTPS, Permissions-Policy.
- ✅ (Phase 02.1) Ограничение журнала аудита (180 дн / 200 000 строк), ежедневные проверенные копии БД.
- ⚠️ Остаётся: копии лежат на том же диске (нужна копия вне сервера); CSP с `unsafe-inline` слабее строгой;
  автодеплоя нет; проверка на реальном сервере не выполнена.

## 9. Деплой

`scripts/deploy.sh` (на сервере; первый раз — через `scripts/bootstrap.sh` в `~/cp-tools`, без запуска новой версии):
предполётная проверка → проверенная копия БД → `git pull --ff-only` → **сборка до остановки старой версии** →
запуск + Docker healthcheck → `scripts/verify_deploy.py` внутри контейнера и проверка снаружи через Caddy →
проверка перезапуска → коммит записывается как «последний проверенный». При сбое — возврат на последнюю проверенную
версию, а если её нет — режим обслуживания (`scripts/Caddyfile.maintenance`); старая уязвимая версия автоматически
не поднимается, только осознанно: `rollback-legacy --i-accept-known-vulnerabilities` (охрана `Caddyfile.guard`).
Подробно — `DEPLOY.md`.

## 10. Дальше

**Strategy Laboratory (Phase 04, ветка `phase-04-strategy-lab`, на проде нет)** — пакет `strategy_lab/` поверх MDE:
`HistoryStore.create_snapshot/load_snapshot` (dataset_id + SHA-256) → `features` (point-in-time) → `strategies`
(условия как код, версия + хеш) → `simulator` (барная модель с издержками) → `stats` (блочный бутстреп, Holm/BH) →
`registry` (SQLite `data/strategy_lab.db`, заморозка параметров, однократный OOS, неизменяемые прогоны) → `lab.run_study`
(вердикты, калибровка score, события отдела `strategy_lab`). Не подключён к боту/сайту; запуск — `scripts/lab_study.py`.
Подробно — `STRATEGY_LAB.md`.

Следующий этап — Professional Quant Backtesting Engine (по отдельному заданию): событийный движок, walk-forward,
стакан/ликвидность, funding и шорты, перенос выводов лаборатории в интерфейс.

**Виртуальная корпорация (Phase 07, ветка `phase-07-agents-orchestration`, на проде нет)**.

Пакет `corp/` — `PHASE07_CORPORATION.md`:
- `registry` — агенты и права;
- `orchestrator` — очередь и DAG в SQLite;
- `coordinator`;
- `protocol` — handoff и ack;
- `journal` — `server_seq`, изоляция;
- `sources`, `http`, `collectors/`, `macro_store` — официальные источники, версии значений;
- `regulatory`;
- `analysts`, `validation`;
- `scheduler`, `ai_provider`, `state`;
- `api` — REST, SSE, `/owner/command`; подключается к mini-app только при `CORP_API_ENABLED=1`.

**Market Intelligence и Global Exchange Gateway (Phase 06, ветка `phase-06-market-intelligence`, на проде нет)**.

Пакет `market_intel/`:
- `exchanges` — реестр продуктов, юрлиц и прав, допуск `access()`, торговые функции выключены;
- `pit` — только закрытые к `as_of` свечи;
- `volatility`, `liquidity`, `correlation`, `regime`, `anomaly`;
- `macro` — версии значений и время публикации;
- `news` — правила; ленты не включены;
- `onchain` — Uniswap v3, DEX ≠ CEX;
- `hypotheses` — семейство и α, связь со Strategy Lab и `prospective`;
- `roles` — события, операционное и визуальное состояние раздельно;
- `director` — лимиты и деградация.

Не подключён к боту и сайту. Запуск — `scripts/market_intel_run.py`. Подробно — `MARKET_INTELLIGENCE.md`.
Локальный PoC виджетов TradingView — `poc/tradingview/`, `TRADINGVIEW_POC.md`.

Продуктовая концепция — `PRODUCT_VISION.md`; 3D-штаб-квартира — `VIRTUAL_HEADQUARTERS.md`; формат событий агентов,
хранение, изоляция и правила интерфейса — `AGENT_EVENT_ARCHITECTURE.md` (спецификация, код не написан).
