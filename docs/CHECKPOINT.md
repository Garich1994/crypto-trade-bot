# CHECKPOINT — точка продолжения работы

Обновлено: 2026-12-08 ~06:00 UTC. Действует постоянная директива владельца «MAXIMUM EXECUTION MODE»
(правила — в `CLAUDE.md` в корне репозитория).

## Где код

- Рабочая копия: `C:\Users\apkar\cp-int`, ветка `private-corporation`, черновой PR #11 (не сливать без владельца).
- Production: pilot.soario.ai на коммите `7b48e92` (Phase 03). Не менять до конца наблюдения.
- Наблюдение 24 ч: 2026-12-07T23:33:57Z → **2026-12-08T23:33:57Z**. На 05:59Z: 385/1440 мин,
  /healthz 78/78, 5xx 0, перезапусков 0, нарушений Source Policy 0, 3 ошибки в логах (Telegram 502).

## Сделано в этой ветке (кратко)

- Торговая исследовательская команда (`corp/trading_desk.py`): 20 задач, передачи, повторы, восстановление.
- Аудит 36 записей реестра (`corp/agent_audit.py`, `docs/AGENT_REGISTRY.md`, `docs/3d/registry_v2.json`).
- Экономика биржи и арбитраж (`economics/`), низкочастотные исследования (`strategy_lab/lowfreq.py`).
- Локальная LLM — опционально, только loopback, не на VPS (`corp/ai_provider.py`, `docs/LOCAL_LLM.md`).
- Графики Lightweight Charts 5.3.0 локально, с атрибуцией (`corp/static/vendor/`).
- Автопилот владельца (`corp/autopilot.py`, включается `CORP_OWNER_AUTOPILOT=1`): обзор рынка раз в час,
  торговое исследование раз в сутки, проверка стопов/тейков виртуального счёта раз в минуту.
- Стоп-лосс/тейк-профит в виртуальном счёте (`private_paper/simulator.py`, `check_exits`).
- Каркас реальной торговли только с виртуальной площадкой (`execution/`, `docs/EXECUTION_ENGINE.md`).
- 3D: исправлены `task.retry_scheduled` / `handoff.lost` в сервере и адаптере; сценарии S1–S8.

## Следующие шаги (по порядку)

1. После 23:33:57Z — итоговый отчёт наблюдения (`bash ~/cp-monitor/monitor24.sh summary`).
2. Если итог чистый — staging точного SHA ветки (`scripts/staging.sh up SHA`, `check`, `soak 30`),
   затем деплой по `docs/PHASE08_STAGING_PLAN.md`: `deploy.sh deploy --commit <SHA>`, при сбое `rollback`.
3. Загрузить `research_daily.db` (экспорт `scripts/export_research_daily.py`), задать `MDE_DB_PATH`.
4. Включить `CORP_OWNER_AUTOPILOT=1`; установить сборщик 24/7.
5. Дальше по директиве: актуальные дневные цели из Gemini 1day; Strategy Lab (Монте-Карло, ранжирование,
   автогипотезы); агенты on-chain/киты; мониторинг длительности арбитражных окон; интерфейс.

## Запреты (не меняются без отдельного решения владельца)

Реальные ордера, торговые ключи, testnet, ослабление Safety Engine / Source Policy, обход гео- и правовых
ограничений, письма поставщикам, удаление неудачных результатов, обещания прибыли, коммерциализация.
