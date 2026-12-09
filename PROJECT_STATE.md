---
title: CryptoPilot AI — состояние проекта
updated: 2026-12-09
production_sha: fe837ba
release_candidate: platform/unified
tags: [cryptopilot, state, index]
aliases: [PROJECT_STATE, Состояние проекта]
---

# CryptoPilot AI — состояние проекта

> Единая точка входа. Файл готов для Obsidian: откройте папку репозитория как хранилище (vault) — ссылки
> `[[docs/...]]` ведут на подробные документы, теги `#решение`, `#ограничение`, `#баг`, `#задача` собирают
> записи по темам. Существующие проекты и документы не перемещались.

## 1. Что это
Личная автономная инвестиционная корпорация владельца: исследования, виртуальная и демо-торговля, отделы
AI-сотрудников, 3D-штаб. **Реальных денег, торговых ключей и Live Trading нет.** `BROKER_MODE=live` включается
только явной строкой в `.env` сервера — и не включён.

## 2. Архитектура (модули)
| Модуль | Где | Состояние |
|---|---|---|
| Core Backend (БД, аудит, роли, health) | `core/` | production |
| Web API + единая платформа | `miniapp/server.py`, `miniapp/platform/` («/»), Mini App «/tg» | платформа — кандидат в выпуск |
| Corporate Intelligence, отделы, планировщик | `corp/` | production |
| Agent Orchestration | `corp/orchestrator*` | production (fe837ba — исправлено зависание задач) |
| Trading Desk MT5 | `brokers/mt5/desk.py` (ПК владельца) | готов, **исполнение выключено** |
| Alpha Discovery Lab / Strategy Lab | `strategy_lab/`, `brokers/mt5/research/` | работает; подтверждённых стратегий 0 |
| Market Data Collector | `market_data/` | production (политика источников) |
| Broker Integrations | `brokers/` (internal paper, MT5 Demo, Alpaca Paper) | paper/demo |
| Authentication | `core/auth.py` (Telegram), `core/passkeys.py` (passkey) | passkey — ветка `auth/owner-passkeys` |
| Notification Service | `core/notify.py` (Telegram / входящие) | ветка `standalone/core` |
| Telegram Adapter | `bot/` | production; станет компаньоном |
| Runtime без Telegram | `core/runtime.py`, `core/jobs.py` | ветка `standalone/core` |
| 3D Headquarters | клиент `/3d/` (сборка Phase 12, команда 3D) | в составе выпуска Phase 11 |

Подробно: [[docs/ARCHITECTURE]], [[docs/MASTER_ROADMAP]], [[docs/PHASE07_CORPORATION]].

## 3. Версии и ветки
| Ветка | SHA | PR | Назначение |
|---|---|---|---|
| `main` | fe837ba | — | **production** с 2026-12-09 01:48Z |
| `integration/3d-headquarters` | 6fc498a | #13 (draft → main) | Phase 11 + 3D |
| `platform/unified` | c085e22 | #15 (draft → #13) | единая платформа, MT5 gate, выгрузка сводки; CI зелёный |
| `standalone/core` | 1c90b8c | — | автономный режим без Telegram |
| `auth/owner-passkeys` | — | — | вход владельца по passkey (на основе двух веток выше) |
| `multi-broker` | 386f0a0 | #12 | MT5/Alpaca (влита в #13) |
| `quant-intelligence` | — | #14 merged | mt5-2 методология |

Порядок выпуска: **#13 + #15 → main** (Phase 11 + платформа) после окна наблюдения; затем `standalone/core`
и `auth/owner-passkeys` отдельным выпуском.

## 4. Завершённые этапы
Phase 03 (Market Data Engine) → 04 (Strategy Lab) → 05 (Backtesting) → 06 (Market Intelligence) → 07
(агенты, оркестрация) → 07.1–07.3 (интеграция, деплой, наблюдение) → 08 (активация, production fe837ba) →
Multi-broker (MT5 Demo, Alpaca Paper) → Quant Intelligence (mt5-2) → Phase 11 (3D) → Unified Platform.

## 5. Решения #решение
- Telegram — не ядро продукта: платформа на «/», Mini App — совместимый режим «/tg»; бот → компаньон.
- Вход владельца без Telegram — passkeys (WebAuthn, библиотека py_webauthn), без своей криптографии; публичной
  регистрации нет; восстановление — одноразовые коды и ссылка с сервера (`scripts/owner_access.py`).
- MT5 работает на ПК владельца; сервер получает только сводку без цен и номера счёта по ключу, который
  умеет лишь принять сводку. Остановка MT5 — только локально (честно показано в Risk).
- Финальная выборка не используется для повторной оптимизации; гипотезы не выдаются за прибыльность.

## 6. Результаты исследований
- Strategy Lab: подтверждённых вне выборки стратегий — **0**.
- mt5-2 (2026-12-09): все 28 новых комбинаций отклонены уже на обучающей части; учтено ≥ 976 испытаний (DSR).
- mt5-1: `volatility_breakout 1d` (OOS +0,048 R, PF 1,08, 236 сделок, not_confirmed) и `supply_demand 1d`
  (OOS +0,091 R, 17 сделок, insufficient_sample) проходят условия **эксперимента**, не подтверждения.
Подробно: [[docs/MT5_RESEARCH]], [[docs/MULTI_BROKER_RESEARCH]].

## 7. Ограничения #ограничение
- Бюджет $0; Live Trading и Testnet запрещены; лимиты: дневной убыток $100, позиция $1000, ≤ 3 позиций,
  данные ≤ 60 с. Лимиты из платформы не меняются.
- MT5: только демо-счёт …986; внешние демо-ордера — только после отдельного решения владельца.
- Alpaca: только Paper endpoint; Live endpoint заблокирован в коде (`brokers/guards.py`).
- Лицензированные цены (Gemini) и котировки MT5 — не в git и не в 3D.

## 8. Известные проблемы #баг
- Автозапуск MT5 — только после входа в Windows.
- Без BOT_TOKEN вход Telegram недоступен; в автономном режиме вход — passkey (после выпуска ветки auth).
- Входящие уведомления автономного режима пока без страницы в платформе.
- `verify_deploy.py` определяет режим по окружению, а не по запущенному процессу.

## 9. Оставшиеся задачи #задача
1. Конец окна наблюдения 2026-12-10 01:52:23 UTC → итог monitor24 → выпуск #13 + #15 через staging, копии, откат.
2. Ключи Alpaca Paper (владелец) → проверки только на чтение.
3. Решение владельца об активации MT5 → [[docs/OWNER_ACTIVATE_EXPERIMENTAL]].
4. Выпуск `standalone/core` + `auth/owner-passkeys`: WEBAUTHN_RP_ID, добавить passkey, затем убрать
   автоматический переход в /tg.
5. Telegram Companion: [[docs/TELEGRAM_COMPANION]].

## 10. Запуск и восстановление
- Сервер: `deploy@<сервер>`, `/opt/cryptopilot`, контейнеры `bot` и `caddy`; деплой — только полным SHA через
  `scripts/deploy.sh` (резервные копии всех баз до переключения), откат — предыдущий SHA тем же скриптом.
- Staging: `~/cp-staging/staging.sh up <полный SHA>` / `check` / `down` (изолирован, без Telegram).
- Наблюдение: cron `~/cp-monitor/monitor24.sh sample` каждые 5 минут.
- MT5 на ПК: `scripts/mt5_trading.py status|deactivate|stop|...` из `C:\Users\apkar\cp-platform`.
- Сводка MT5: задание «CryptoPilot MT5 Sync», ручной запуск `python -m brokers.mt5.sync export --push`.
- Доступ владельца с сервера: `docker compose exec bot python scripts/owner_access.py enroll-link|status|revoke-all|logout-all`.
- Подробно: [[docs/PHASE072_DEPLOY]], [[docs/MONITORING]], [[docs/MT5_ALPACA_OWNER_SETUP]].
