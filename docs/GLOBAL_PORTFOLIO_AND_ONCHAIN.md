# Глобальный портфель (риск) и On-Chain Analyst

Дата: 2026-12-08. Ветка: `private-corporation` (рабочая копия `cp-int`). Всё — аналитика **виртуального** счёта
владельца: реальных заявок, ключей, тестовых бирж нет; утверждённые лимиты не расширяются.

Файлы:

| Файл | Что это |
|---|---|
| `corp/portfolio_global.py` | размер позиции от риска, стоп по классу актива, портфельный риск, пересмотр долей, просадка, P&L |
| `corp/onchain.py` | On-Chain Analyst (`intelligence.onchain_analyst`): пул Uniswap v3, потоки, сеть, аномалии |
| `corp/trading_desk.py` | минимальная правка: стоп заявки берётся из `portfolio_global.stop_for_order` |
| `tests/test_portfolio_global.py`, `tests/test_onchain_analyst.py` | тесты без сети (синтетика, подставные адаптеры) |

---

## 1. `corp/portfolio_global.py`

### 1.1 Инструменты и классы активов

`Instrument(symbol, asset_class, currency="USD", kind="price", multiplier=1.0, lot=0.0)`.

- `asset_class` ∈ `crypto | equity | etf | future | fx` (профили `PROFILES`).
- `kind = "yield_pct"` — доходность в процентах. **Это не цена**: `assert_holdable` бросает `NotHoldable`;
  `size_position`, `stop_policy(instrument=…)` отказывают, `exposures` и `rebalance_proposal` выносят такой
  символ в `refused`. Риск облигаций выражается только через инструмент с ценой (например, фонд облигаций, `etf`).

Профиль класса (`AssetClassProfile`):

| класс | торговых дней | сессии | k·σ | k·ATR | проскальзывание стопа, σ | хвост гэпа, σ | × выходные |
|---|---|---|---|---|---|---|---|
| crypto | 365 | нет (24/7) | 2.5 | 2.0 | 0.30 | 0 | 1.0 |
| equity | 252 | да | 3.0 | 2.5 | 0.10 | 2.5 | 1.3 |
| etf | 252 | да | 2.5 | 2.0 | 0.10 | 2.0 | 1.3 |
| future | 252 | да | 2.5 | 2.0 | 0.10 | 1.5 | 1.4 |
| fx | 260 | да (24/5) | 2.0 | 1.5 | 0.05 | 1.0 | 2.0 |

Параметры — допущения модели, а не оценка по данным; при наличии истории гэпов инструмента используется она
(`gap_tail_from_history`).

### 1.2 Стоп — свойство инструмента

`stop_policy(asset_class, *, daily_vol=None, annual_vol=None, atr_daily_pct=None, round_trip_cost_pct=0,
cap=0.10, instrument=None) -> StopDecision`

1. есть σ (дневная, или годовая → дневная по числу торговых дней класса): `стоп = k_σ · σ_дн` (`volatility_sigma`);
2. иначе есть дневной ATR: `стоп = k_ATR · ATR_дн` (`volatility_atr`);
3. иначе — **10 % как запасной вариант**, `fallback: True`, `method: fallback_fixed`.

Ограничения: не шире `cap` (cap не может превышать 10 %, флаг `capped`), не уже `max(0.5 %, 2 × издержки
круга)` (флаг `floored`). `StopDecision.rationale` объясняет расчёт.

Пример (годовая σ 20 %): crypto 2.62 %, equity 3.78 %, etf/future 3.15 %, fx 2.48 %. BTC (σ ≈ 45–55 %) —
≈ 6–7 %; SOL (σ ≈ 80 %+) упирается в 10 % (`capped`).

### 1.3 Гэп-риск: стоп не гарантирован

`gap_risk(asset_class, stop_pct, *, daily_vol=None, gap_tail_pct=None, weekend=True)`:

```
эффективный убыток = max(стоп + проскальзывание, хвост гэпа)
проскальзывание     = overshoot_σ · σ_дн               (нет σ → 10 % расстояния стопа)
хвост гэпа          = история гэпов (−квантиль 1 %)    | gap_tail_σ · σ_дн · множитель выходных | консервативно
gap_multiplier      = эффективный убыток / стоп
```

`session_gaps(opens, closes)` — гэпы `open_t / close_{t−1} − 1`; `gap_tail_from_history(gaps, q=0.99,
min_obs=30)` — неблагоприятный хвост для длинной позиции (мало данных → `None`). Для crypto (24/7) ночных гэпов
нет, но учитывается проскальзывание при провалах ликвидности.

### 1.4 Размер позиции

`size_position(inst, *, price, stop, risk_budget_usd=None, round_trip_cost_pct=0, daily_vol=None,
gap_tail_pct=None, limits=RiskLimits(), open_positions=0, available_cash_usd=None)`:

```
убыток на $1 позиции = эффективный убыток (с гэпом) + издержки полного круга
notional = min(бюджет / убыток на $1, max_order_usd, свободные деньги)
qty      = notional / (цена × множитель контракта), вниз до шага lot
```

- бюджет по умолчанию — `default_risk_budget() = daily_loss_usd / max_open_positions` ($100 / 3 ≈ $33.3):
  даже если все позиции закроются по эффективному убытку в один день, дневной лимит не будет превышен;
- бюджет никогда не больше `daily_loss_usd`; `open_positions ≥ max_open_positions` → 0;
- в результате: `binding` (что ограничило: risk / max_order_usd / cash / max_open_positions),
  `risk_at_stop_usd`, `risk_effective_usd`, `gap`, `label`, `trading_permission: "none"`, `account: "virtual"`.

Издержки: `round_trip_cost_pct(notional, exchange="gemini", spread_bps=10, slippage_bps=5)` — через
`economics.costs.round_trip` (базовый тариф Gemini: 2 × 1.2 % + спред + проскальзывание).

### 1.5 Портфельная аналитика

| функция | что считает |
|---|---|
| `shrunk_covariance(returns, shrink=None)` | ковариация, сжатая к диагонали; интенсивность Schäfer–Strimmer (вариант «D»), в [0, 1] |
| `portfolio_risk(returns, weights, periods_per_year=365)` | σ портфеля (за период и годовая), вклады в риск (сумма = σ), DR, средняя корреляция, пары с корреляцией ≥ 0.8, матрица, концентрация |
| `risk_contributions(w, cov)` | `RC_i = w_i (Σw)_i / σ_p` (разложение Эйлера) |
| `diversification_ratio(w, cov)` | `Σ w_i σ_i / σ_p` (≥ 1 для длинных долей) |
| `concentration(weights)` | HHI, эффективное число позиций, крупнейшая доля |
| `exposures(positions, instruments, fx_usd)` | экспозиция по классам и валютам в USD; нет курса → `missing_fx` (курс не выдумывается) |
| `inverse_vol_weights`, `erc_weights`, `cap_weights`, `portfolio_plan` | доли обратно σ / равный вклад в риск (покоординатный спуск), ограничение доли; при cap·n < 1 остаток — деньги |
| `rebalance_proposal(current_usd, target_weights, equity, band=0.02, one_way_cost_pct=0.0125)` | полоса без сделок; увеличение ≤ max_order_usd; новые позиции ≤ max_open_positions; оценка издержек |
| `drawdown_control(equity, limits)` | просадка → множитель лимитов (5 % → 0.75, 10 % → 0.5, 15 % → 0.25, 20 % → 0); **только сужение** |
| `scaled_limits(limits, scale)` | scale обрезается в [0, 1]; NaN → 0; расширить лимиты невозможно |
| `aggregate_pnl(rows, fx_usd)` | реализованный + нереализованный − комиссии, в USD, по классам |

Действия в предложении пересмотра — `hold / increase / decrease` (расчёт для анализа, не заявка).

### 1.6 Подключение к портфельному менеджеру (сделано, обратно совместимо)

`stop_for_order(symbol, market_risk=None, asset_class="crypto") -> dict` — точка подключения. Читает
`market_risk.per_symbol[symbol]` (результат рыночного отдела: `realized_vol_annual`, `round_trip_cost_pct` в %),
исключений не бросает: нет данных → 10 % с `fallback: True`.

Правка `corp/trading_desk.py` (≈ 8 строк):
- `h_portfolio`: `stop_pct = min(stop_for_order(...)["stop_pct"], PROTECTIVE_STOP_PCT)`, в заявку добавлено поле
  `stop_policy` (расчёт и обоснование);
- `task_specs`: у `portfolio_plan` добавлена зависимость `market_risk` (задача уже есть в цепочке
  `trading_research`, ведёт агент `risk.risk_manager`);
- `PROTECTIVE_STOP_PCT = 0.10` сохранён как верхняя граница/запасной вариант.

Без `market_risk` во входе поведение прежнее (10 %). `tests.test_trading_desk` и `tests.test_autopilot`
проходят без изменений.

---

## 2. `corp/onchain.py` — On-Chain Analyst

### 2.1 Источники и права (Source Policy)

| данные | источник политики | доступ | режим |
|---|---|---|---|
| состояние пула (slot0, liquidity), события Swap/Mint/Burn, блоки | `uniswap_v3` | PublicNode RPC, без ключа | `private_research`, внутри `owner_scope` |
| переводы токена (Transfer) **с пулом в роли отправителя/получателя** | `uniswap_v3` | тот же RPC | то же |
| цена ETH/USD для порогов в USD | `chainlink` (private_only) | PublicNode RPC (Arbitrum), без ключа | только `owner_scope` |

- обработчик требует владельца (`owner_scope_allowed`) и режимы `private_research`, `local_agents`
  (`market_data.rights`); иначе — `status: "unavailable"` с причиной;
- сбор идёт внутри `source_policy.owner_scope(owner)`; права `uniswap_v3` проверяются **до** сети
  (`MDE_POLICY_DENY=uniswap_v3:*` → `unavailable` без единого запроса);
- Chainlink запрещён/не ответил → раздел в `gaps`, суммы считаются в котируемом токене пула (USDC) с явной
  меткой «не USD» (`status: "partial"`); USDC не приравнивается к USD — сторона USDC переводится в USD через
  цену пула и цену Chainlink базового актива;
- **общий мониторинг переводов токена** (не связанных с пулом) основанием политики `uniswap_v3` («события и
  состояние пулов Uniswap v3») не покрыт — нужна отдельная запись Source Policy решением владельца; модуль
  разбирает такие логи, если они переданы во входе (`transfer_logs`), но сам их не собирает.

### 2.2 Атрибуция адресов — нет

Каждый адрес выводится как `{"address": "0x…", "attribution": "none"}`; в отчёте `attribution: "none"` и
`attribution_policy`. Метки адресов из входных данных (например, «биржа …») игнорируются. Подтверждённой
атрибуции в системе нет, поэтому владельцы, биржи и фонды не называются.

### 2.3 Что считается

| раздел | метод |
|---|---|
| `pool_state` | `sqrtPriceX96 → цена` (`(√P/2⁹⁶)²·10^(dec0−dec1)`, при базовом token1 — обратная), `tick` (int24 со знаком), проверка `1.0001^tick` ≈ цена (`tick_consistent`) |
| `dex_activity` | число Swap/Mint/Burn, объём (база и USD), поступило/выведено базового актива, добавлено/изъято ликвидности (USD) |
| `liquidity` | ряд активной ликвидности: снимки состояния + значение после каждого Swap; падения ≥ 20 % с наблюдаемыми причинами (`burn_between`, `tick_change`) |
| `large_flows` | Swap/Mint/Burn/Transfer ≥ порога (по умолчанию $250 000) — адреса без атрибуции |
| `chain_activity` | время блока, base fee (gwei), транзакций в блоке, заполнение газом, аномалии числа транзакций |
| `anomalies` | робастная z = 0.6745·(x − медиана)/MAD по интервалам блоков (по умолчанию 25), порог \|z\| ≥ 3.5; нужно ≥ 8 интервалов; интервал без событий — ноль (логи диапазона получены полностью) |
| `capital_flow` | сводка: чистый поток базового актива через пул, чистая ликвидность, число крупных потоков, текст |

Ограничения: окно публичного узла (~10 000 блоков Ethereum; по умолчанию 300 блоков ≈ 1 ч); состояние пула —
только текущее (история состояний — из Swap-событий окна и из снимков прошлых запусков, которые хранятся в памяти
процесса, до 200 на пул, или передаются в `previous_states`). Активная ликвидность зависит от tick и от
ликвидности, добавляемой/изымаемой вокруг одной сделки, — резкие скачки ряда являются фактом, а не тревогой.

### 2.4 Обработчик и вход задачи

`h_onchain(ctx)` (модульный, общий экземпляр `OnchainAnalyst`) или `OnchainAnalyst(collector_factory).h_onchain`.

Вход `ctx.input`:
- `snapshot` — готовый снимок (тогда сеть не используется), формат — как возвращает `RpcCollector.collect()`:
  `{"chain", "pool": {dec0, dec1, base_is_token0, base, quote, address, …}, "pool_states": […], "logs": [сырые логи
  пула], "transfer_logs": […], "blocks": […], "usd_price": {"price", "source"}, "block_range": {from_block, to_block},
  "gaps": […]}`; вместо `snapshot` в `ctx.input` можно передать результат зависимости `onchain_snapshot`;
- без снимка — сбор адаптерами: `chain` ("ethereum"), `symbol` ("ETHUSDC"; также "BTCUSDC"), `oracle_chain`
  ("arbitrum"), `blocks` (300), `activity_blocks` (10), `include_transfers` (true); `live: false` запрещает сеть;
- `large_threshold` (USD), `bucket_blocks`, `previous_states`.

Выход: `status` ∈ `ok | partial | unavailable`, `mode` ∈ `snapshot | live`, разделы выше, `gaps`, `sources`,
`attribution: "none"`, `label`, `trading_permission: "none"`. Ошибки сети/узла/политики → `unavailable` с причиной.

`task_specs(params)` — одна задача `onchain_analysis` (для Coordinator).

Запросов на один живой запуск (300 блоков): ~6–8 HTTP-заявок к Ethereum (метаданные пула кэшируются на сутки)
и 1–3 к Arbitrum (Chainlink).

### 2.5 Живая проверка (2026-12-08, с ПК владельца)

Разрешено политикой без ключей (PublicNode, хосты из `PUBLICNODE_HOSTS`). Запуск — по образцу
`scripts/market_data_live_check.py` (условный локальный id владельца 9002, `.env` не читается), окно 100 блоков:

- `status: ok`, `mode: live`, 1.8 с; блоки 26 583 672–26 583 771 (Ethereum);
- пул WETH/USDC 0.05 %: цена 1452.58 USDC, tick 203 509, `tick_consistent: true`;
- Chainlink ETH/USD (Arbitrum): 1451.76 (расхождение с пулом ≈ 0.06 %);
- 68 Swap, 2 Mint, 2 Burn; объём ≈ $627 тыс.; добавлено ≈ $339 тыс., изъято ≈ $357 тыс. ликвидности;
- три падения активной ликвидности 39–51 % между соседними сделками (типично для ликвидности, добавляемой и
  изымаемой вокруг сделки, и переходов tick); крупных потоков ≥ $250 тыс. нет; аномалии потоков —
  `insufficient_data` (5 интервалов < 8 при окне 100 блоков; при 300 блоках — 12);
- сеть: блок 12 с, base fee ≈ 0.18 gwei, ≈ 212 транзакций в блоке, заполнение газом ≈ 42 %.

---

## 3. Подключение агента в корпорацию (не сделано: файлы вне задания)

1. `corp/registry.py` — заменить запись `intelligence.onchain_analyst` (сейчас `planned`) на активную:
   ```python
   AgentSpec("intelligence.onchain_analyst", "intelligence", "On-chain Analyst", "On-chain аналитик", "algorithmic",
             ("состояние пула Uniswap v3", "объём DEX и ликвидность", "крупные потоки (без атрибуции адресов)",
              "активность сети", "аномалии (медиана/MAD)"),
             ("data.fetch.public", "data.read", "events.write", "handoff.send"),
             input_schema=_obj("onchain_request", {"snapshot": "object", "symbol": "string", "blocks": "int",
                                                   "large_threshold": "number"}),
             output_schema=_obj("onchain_report", {"status": "string", "dex_activity": "object",
                                                   "large_flows": "array", "anomalies": "object",
                                                   "attribution": "string"}),
             resource_limits={"timeout_s": 120, "max_memory_mb": 128, "requests_per_run": 12},
             supported_workflows=("onchain_review",), implementation="corp.onchain:h_onchain"),
   ```
2. `corp/runtime.py` — `from corp import onchain`; в `__init__` (до `Orchestrator`) `self.onchain =
   onchain.OnchainAnalyst()`; в словарь `_handlers()` — `"intelligence.onchain_analyst": self.onchain.h_onchain`
   (экземпляр в Runtime сохраняет историю состояний пула между запусками).
3. `corp/coordinator.py` — в `KINDS`: `"onchain_review": "On-chain: пул Uniswap v3, потоки, сеть (личный режим)"`;
   в `submit()` до общей ветки:
   ```python
   if kind == "onchain_review":
       from corp import onchain
       from market_data import rights, source_policy
       if owner_user_id is None or not source_policy.owner_scope_allowed(owner_user_id):
           raise PermissionError("on-chain аналитика (Chainlink) доступна только владельцу")
       rights.require("private_research")
       return self.orch.submit("onchain_review", onchain.task_specs(params), owner_user_id=owner_user_id,
                               params=params, idempotency_key=idempotency_key,
                               deadline_s=params.get("deadline_s", 300))
   ```
4. `corp/agent_audit.py` — запись `AUDIT["intelligence.onchain_analyst"]`:
   ```python
   ("math", "Uniswap v3 и блоки Ethereum (PublicNode RPC, без ключа); Chainlink ETH/USD Arbitrum (личный режим)",
    "corp/onchain.py", "окно ~300 блоков; общий мониторинг переводов токена вне Source Policy; адреса без атрибуции",
    "отчёт ok/partial/unavailable с причинами; пороги в USD по Chainlink", None)
   ```
   При желании — `onchain.task_specs({})` в цикл `interactions()` (связей у одиночной задачи нет).
5. 3D-кит: `python scripts/build_3d_kit.py` (обновит `docs/3d/registry_v2.json`; `C:\CryptoPilot3D` не трогается).
6. Проверка: `tests.test_corp` (`test_every_active_agent_has_real_implementation`), `tests.test_agent_audit`,
   `tests.test_onchain_analyst`.

Портфельный модуль отдельного агента не требует: он подключён к `risk.portfolio_manager` через
`stop_for_order`. Дальнейшее (по решению владельца): использовать `size_position` вместо «доля × капитал» в
`h_portfolio` и `drawdown_control` перед формированием заявок — это изменит размеры виртуальных заявок, поэтому
сделано не было.

> Обновление 2026-12-08: шаги подключения выполнены (registry, runtime, coordinator `onchain_review`, agent_audit, автопилот раз в 6 ч, панель `/owner/global`). См. docs/GLOBAL_MARKETS.md.
