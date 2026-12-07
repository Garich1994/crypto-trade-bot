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

| Канал | Источник | Доступ из США |
|---|---|---|
| REST (сервер) | `data-api.binance.vision` → `api.binance.com` | mirror ✅ / основной ❌ 451 |
| Funding (сервер) | `fapi.binance.com` | ❔ (при недоступности — None) |
| WS (браузер) | `data-stream.binance.vision` → `stream.binance.com:9443` | mirror ✅ / основной ❌ 451 |
| Новости | RSS CoinDesk, Cointelegraph | ✅ (CoinDesk отвечал 429) |

Свечи запрашиваются с последней **незакрытой** свечой — см. QUANT_AUDIT.

## 7. Кэши и фоновые задачи

| Кэш | TTL | Замечание |
|---|---|---|
| data_agent `_cache` | 60 с | ≤ 3000 записей, просроченные вычищаются |
| `_SCAN/_INDEX/_BRIEF_CACHE` | пересчёт 300 с | при старте — `warming` |
| best_setups | 1800 с | источник `/best` и автопуша |
| `_TM_CACHE` | 600 с | LRU ≤ 256; расчёты через `HeavyGuard` (≤2 одновременно, очередь 4, singleflight) |

Фон: alerts + лимитные и paper-проверки 120 с; brief 900 с; autopush 900 с; refresh 300 с; best 1800 с.

## 8. Безопасность (после Phase 02)

- ✅ Секреты в `.env`; live только через `BROKER_MODE=live`; подтверждение ордера кнопкой.
- ✅ Серверная аутентификация (initData / Login Widget), сессии, изоляция пользователей, роли, аудит.
- ✅ Safety Engine для всех открытий позиций; fail-closed при отсутствии лимитов.
- ✅ Rate limiting (aiohttp, по IP и пользователю; `X-Forwarded-For` доверяется только от локального прокси), лимит тела 64 КБ,
  защита Монте-Карло, валидация ввода, ошибки без деталей.
- ✅ Тесты: `tests/` (unit + HTTP, временная БД, фиктивный токен, без сети) и CI `.github/workflows/ci.yml`.
- ⚠️ Не сделано: CSP-заголовок (страница использует inline-скрипты — отдельная задача без смены дизайна),
  ротация/архивация `audit_log`, бэкапы по расписанию.

## 9. Деплой

`scripts/deploy.sh` на сервере: бэкап БД → `git pull --ff-only` → `docker compose up -d --build` (APP_VERSION = git-хеш)
→ `/healthz` до 90 с → иначе авто-откат на предыдущий коммит. Ручной откат: `bash scripts/deploy.sh rollback [hash]`.
