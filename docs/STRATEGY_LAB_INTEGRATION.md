# Strategy Laboratory — интеграция с визуальным прототипом (Gemini) и будущим 3D

Статус: Phase 04.1. Описывает **то, что реально есть в коде**: API, события, структуры данных и
соответствие логических ролей реальным процессам. 3D и Three.js на этом этапе не подключаются.

## 1. Роли → реальные процессы (без фиктивных сотрудников)

Strategy Laboratory — это **один процесс-исполнитель** очереди (`strategy_lab.jobs.JobQueue.run_next` →
`strategy_lab.lab.run_study`). Логические роли ниже — это шаги этого процесса, а не отдельные программы.
Каждая роль видна только тогда, когда её шаг действительно выполняется, то есть когда пришло событие с этой
ролью. Параллельной работы «нескольких сотрудников» нет: шаги идут последовательно, и прототип не должен
изображать иначе.

| Роль (3D) | Реальный шаг кода | Как узнать, что роль работает |
|---|---|---|
| Strategy Director | очередь: выбор задания по приоритету, запуск и итог исследования (`jobs.py`, `run_study` начало и конец) | `GET /api/lab/jobs` (status=running); события `task.started` / `task.succeeded` (`payload.role = "strategy_director"`) |
| Trend Researcher | перебор in-sample для стратегий семейства `trend` (`ema_trend`, `ma_cross`, `bull_flag`) | события со `strategy_id` из семейства; `payload.family = "trend"` |
| Breakout Researcher | то же для семейства `breakout` (`breakout`, `breakout_trend`, `donchian`, `sr_breakout`) | `payload.family = "breakout"` |
| Reversal Researcher | семейство `reversal` (`ma_reclaim`, `oversold_bounce`) | `payload.family = "reversal"` |
| Mean Reversion Researcher | семейство `mean_reversion` (`rsi_mr`, `bollinger_mr`) | `payload.family = "mean_reversion"` |
| Momentum Researcher | семейство `momentum` (`momentum`, `atr_expansion`) | `payload.family = "momentum"` |
| Optimization Agent | перебор сетки параметров in-sample и выбор конфигурации (`record_grid`, `register`) | `hypothesis.created` (`payload.role = "optimization_agent"`, `grid_size`) |
| Backtest Engineer | `simulator.simulate` — однократный OOS-прогон замороженной гипотезы | `hypothesis.tested` (`payload.role = "backtest_engineer"`) |
| Quant Analyst | статистика: бутстреп календарных блоков, Holm, глобальная поправка, вердикт (`stats.py`, шаг 5 `run_study`) | `hypothesis.accepted` / `hypothesis.rejected` (`payload.role = "quant_analyst"`) |
| Skeptic | `skeptic.review` — формальные проверки, блокирует подтверждение | `skeptic.reviewed` (`payload.role = "skeptic"`, `status` succeeded/failed, `codes`) |
| (Data Center) | выдача выборки из хранилища истории (`HistoryStore.create_snapshot`) | `handoff_strategy_lab` (отдел Market Data) |

Семейство `composite` (`scanner_score`) — это Score сканера; отдельной роли у него нет.

## 2. События (шина `market_data.events.BUS`, формат AGENT_EVENT_ARCHITECTURE)

Общие поля: `event_id, ts, type, visibility="public", agent_id ("strategy_lab.<strategy>" | "strategy_lab.study"),
agent_kind="research_process", department_id="strategy_lab", task_id=workflow_id=correlation_id=<study_id>,
strategy_id, strategy_version, hypothesis_id, status, payload{schema_version, family, role, …}`.

| type | Когда | payload (кроме общих) |
|---|---|---|
| `task.started` | старт исследования | `symbols, strategies, tf` |
| `hypothesis.created` | выбрана и заморожена конфигурация in-sample | `params, grid_size` |
| `hypothesis.tested` | выполнен OOS-прогон | `segment="oos", trades, expectancy_r` |
| `skeptic.reviewed` | скептик проверил результат | `blocking, warnings, codes[]` |
| `hypothesis.accepted` / `.rejected` | вердикт | `verdict, reason, note` |
| `task.succeeded` | исследование завершено | `hypotheses, tested_oos, confirmed_oos, not_confirmed, oos_reused, insufficient, result_sha` |

События создаются **только реальными действиями**: их число пропорционально числу стратегий, а не баров
(проверяется тестом). Повторов «для анимации» нет.

## 3. HTTP API (только владелец; сессия Telegram; изменяющие запросы — заголовок `X-CP-Request: 1`)

| Метод | Путь | Ответ |
|---|---|---|
| GET | `/api/lab/overview` | `strategies[]` (каталог + `lifecycle`, `trading_permission`, `family`, `equivalence`), `summary`, `family_size_global`, `limits`, `worker_enabled`, `methodology`, `research_sources` |
| GET | `/api/lab/studies` | `studies[]`: `study_id, created_at, title, tf, symbols, result_sha, methodology_version` |
| GET | `/api/lab/studies/{id}` | `study` с полным `report` (см. §4) |
| GET | `/api/lab/jobs` | `jobs[]`: `job_id, status, priority, attempts, max_attempts, params, created_at, started_at, finished_at, error, study_id, summary` |
| POST | `/api/lab/jobs` | тело: `symbols[], tf (1h/4h/1d), start_ms, end_ms, strategies[], in_sample, fee_rate, slippage_bps, spread_bps, n_boot, seed, title, priority` → `job` (`deduplicated: true`, если такое уже есть) |
| POST | `/api/lab/jobs/{id}/cancel` | `result: cancelled / cancel_requested` |
| POST | `/api/lab/jobs/{id}/retry` | повтор упавшего задания |
| GET | `/api/lab/usage` | журнал использованных периодов (свёртка по паре/ТФ/сегменту) |

Ошибки: 401 (нет входа), 403 (не владелец или нет CSRF-заголовка), 400 (параметры вне лимитов), 409
(действие недопустимо для статуса задания). Страница-заготовка: `GET /lab` (`miniapp/lab.html`).

## 4. Структуры данных отчёта (`report`)

```
report = {study_id, title, tf, source, market, symbols[], excluded[{symbol, reason}], split{in_sample[a,b], embargo_bars, oos[a,b]},
          datasets[{symbol, dataset_id, sha256, rows, quality, liquidity}], costs{fee_rate, slippage_bps, spread_bps},
          methodology_version, oos_reuse[], family_size_global, seed, code_version, result_sha, limitations[], disclaimer,
          summary{hypotheses, tested_oos, confirmed_oos, not_confirmed, oos_reused, insufficient},
          calibration{in_sample, oos},
          results[ {strategy, version, code_hash, title, origin, grid_size, hypothesis_id, params,
                    in_sample{trades, expectancy_r, win_rate, ci_expectancy, max_drawdown_r, …},
                    oos{… как in_sample …, per_symbol{sym: {trades, expectancy_r}}, exit_reasons{stop, gap_stop, take, time, segment_end},
                        pooled{ci_expectancy, p_value, blocks, mean_pair_corr, n_eff},
                        costs_decomposition{r_theory, r_spread, r_slippage, r_fee, r_net},
                        benchmark{mean_strategy_pct, mean_buy_hold_pct, mean_buy_hold_x_exposure_pct, mean_exposure, per_symbol[]},
                        regimes{up|down|flat|high_vol|normal_vol: {trades, expectancy_r}}, exit_time_uncertainty_h},
                    p_holm, p_bh, p_global, family_size, family_size_global,
                    skeptic{passed, blocking, warnings, flags[{code, severity, detail}]},
                    verdict, verdict_reason, lifecycle, trading_permission} ] }
```

Вердикты: `confirmed_oos` (не опровергнута на отложенных данных при заданных издержках; **не** право
торговли), `not_confirmed`, `insufficient_sample`, `insufficient_is`, `oos_reused` (отложенный период уже
использовался, поэтому это только разведка).

Жизненный цикл стратегии: `draft → research → backtesting → validation → paper_trading → review → approved`,
а также `rejected` и `disabled`. Программа доводит стратегию максимум до `validation` или `rejected`; разведка на уже
использованном периоде (`oos_reused`) жизненный цикл не меняет.
`paper_trading`, `review` и `approved` выставляет только владелец вручную. Право торговли
(`trading_permission`: none/paper) хранится отдельно, выдаётся только владельцем, live не предусмотрен.

## 5. Что прототип должен показывать честно

- «Работает» = есть задание в статусе `running` или пришло событие. Без них отдел пуст: фиктивной активности нет.
- Рядом с результатами всегда показываются интервал, размер выборки, издержки, вердикт скептика и надпись
  «исследование прошлых данных, не прогноз и не рекомендация».
- Отклонённые гипотезы не скрываются и не удаляются: это полезный результат.
