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
| GET `/api/paper/{uid}`, `/api/journal/{uid}`, `/api/alerts/{uid}` | данные пользователя | — |
| POST `/api/paper/{uid}/open` | открыть paper-позицию по билету | — |
| GET `/vendor/*` | Lightweight Charts 4.1.3 (локально) | статика |

Все ответы — HTTP 200 с `{"ok": bool}`. **Ни один маршрут не проверяет личность**: `uid` берётся из URL.

## 4. Идентификация пользователей (текущая)

- В Telegram Mini App: `Telegram.WebApp.initDataUnsafe.user.id` (без серверной проверки подписи).
- На сайте: Telegram Login Widget → `localStorage.cp_uid` (поле `hash` на сервер не отправляется).
- Гость: без uid, билет предлагает войти.
- Следствие: IDOR — см. PROJECT_STATE §2. Целевое решение — серверная проверка HMAC initData / Login hash
  с `BOT_TOKEN` и выдача подписанной сессии; uid в URL заменить на uid из сессии.

## 5. Данные

SQLite `data/journal.db` (volume, переживает пересборку). Таблицы: `alerts`, `trades`, `paper_balance`,
`paper_positions`, `paper_orders`, `brief_subs`, `push_subs`, `push_log`, `broker_state`.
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
| data_agent `_cache` | 60 с | просроченные записи не удаляются |
| `_SCAN/_INDEX/_BRIEF_CACHE` | пересчёт 300 с | при старте — `warming` |
| best_setups | 1800 с | источник `/best` и автопуша |
| `_TM_CACHE` | 600 с | без вытеснения |

Фон: alerts + лимитные и paper-проверки 120 с; brief 900 с; autopush 900 с; refresh 300 с; best 1800 с.

## 8. Безопасность (как есть)

- ✅ Секреты в `.env`; live только через env; killswitch; подтверждение ордера кнопкой.
- ❌ Нет серверной аутентификации веба; нет allowlist владельца в боте для брокерских команд.
- ❌ Нет rate limiting (тяжёлый `/api/timemachine`).
- 🟡 Тексты исключений отдаются клиенту.

## 9. Деплой

`scripts/deploy.sh` на сервере: бэкап БД → `git pull --ff-only` → `docker compose up -d --build` (APP_VERSION = git-хеш)
→ `/healthz` до 90 с → иначе авто-откат на предыдущий коммит. Ручной откат: `bash scripts/deploy.sh rollback [hash]`.
