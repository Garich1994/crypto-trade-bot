# Intermarket Intelligence Engine (`corp/intermarket.py`)

Исследовательский модуль личной платформы: описывает **связь/корреляцию** между рынками (крипто, золото, доллар,
доходности UST, нефть, металлы) на исторических данных. Это не причинность, не прогноз и не рекомендация к сделке —
каждый отчёт содержит поле `disclaimer` и раздел `limitations`.

Модуль — чистое вычисление: без сети, без записи в базы, без SQLite. Он не зависит от того, какие сборщики данных
установлены: на вход подаётся словарь рядов, отсутствующий ряд превращает пару в `unavailable`, а не в исключение.

Тесты: `PYTHONIOENCODING=utf-8 <python> -m unittest tests.test_intermarket` (21 тест, < 1 с).

## 1. Входная структура

```python
series = {
    "UST_10Y": {"kind": "yield_pct", "calendar": "us_treasury",
                "points": [("2024-10-03", 3.85, known_by_ms), ...]},
    "GOLD_WB": {"kind": "price", "calendar": "monthly",
                "points": [("2024M09", 2570.7, known_by_ms), ...]},
    "BTC":     {"kind": "price", "calendar": "crypto_24x7",
                "points": [(open_time_ms, close, open_time_ms + 86_400_000), ...]},
}
```

| поле | значения |
|---|---|
| `kind` | `price`, `index`, `fx` → логарифмические доходности; `yield_pct`, `rate_pct` → разности в б.п. |
| `calendar` | `crypto_24x7`, `us_equity`, `us_treasury`, `fx_24x5`, `monthly` |
| `points` | `(obs, value, known_by_ms)`; obs = `"YYYY-MM-DD"`, `"YYYY-MM"`, `"YYYYMmm"` или мс UTC начала суток |

Несколько версий одного периода (пересмотры) допустимы: на каждый день сетки берётся версия, известная к концу этого
дня. Необязательные поля `label`, `source`, `store_id` переносятся в отчёт.

### Сборка из хранилищ

- `series_from_macro_store(store, as_of_ms, catalog=DEFAULT_CATALOG, names=None, all_vintages=True)` — берёт
  `MacroStore.series_as_of(store_id, as_of_ms)` (только версии с `known_by_ms ≤ as_of`); при `all_vintages=True`
  добавляет более ранние версии пересмотренных периодов (тоже не позже as_of). Ряд без данных → пустые `points`.
- `series_from_history(store, source=, market=, symbol=, as_of_ms=, tf="1d", ...)` — дневные закрытия
  `HistoryStore.query(..., as_of_ms=)`; `known_by_ms` = время закрытия свечи (`open_time + 1 сутки`).
- `build_series(as_of_ms, macro_store=None, history_store=None, catalog=DEFAULT_CATALOG)` — всё вместе по каталогу.

## 2. Выравнивание (никакого заглядывания вперёд)

- Внутри `run()` любые точки с `known_by_ms > as_of_ms` отбрасываются и считаются (`future_vintages_ignored`), даже
  если их передали.
- Сетка: рабочие дни пн–пт (UTC) для дневных пар; последние календарные дни месяцев для пар, где есть месячный ряд.
  День d закрыт в момент `(d + 1) · 86 400 000`; в сетку входят только закрытые к as_of дни.
- **Режим `availability` (по умолчанию):** значение пригодно в день d, только если
  `max(конец периода наблюдения, known_by_ms) ≤ конец дня d`. Конец месячного периода — конец месяца, поэтому
  месячное значение никогда не попадает внутрь своего месяца и появляется не раньше `known_by`.
- **Режим `observation`:** значение ставится на конец периода наблюдения, используется версия, известная к as_of.
  Это описание связи задним числом (что было бы видно с сегодняшними данными), а не то, что было известно тогда.
- Перенос значения вперёд — не дальше `max_gap_days` календарных дней от конца периода (по умолчанию 5 для дневной
  сетки, 45 для месячной). Старше — пропуск (`stale`).
- Счётчики по каждому ряду пары (`alignment`): `fresh` (новое наблюдение), `filled` (перенос), `stale`, `missing`,
  `superseded` (наблюдения, которые не стали значением сетки: выходные криптовалют, дни внутри месяца на месячной
  сетке), `outside_window`, `invalid`, `future_vintages_ignored`, `median_known_lag_days`.

**Важно про загрузку истории задним числом.** Сборщики пишут `known_by_ms` = время получения. Если история за годы
загружена одним запросом, в режиме `availability` она становится доступной только с момента загрузки — пара будет
`insufficient_data`, а в `notes` появится пояснение. Для описательного анализа такой истории используйте
`params={"alignment": "observation"}`; режим `availability` честно показывает, что можно было знать в реальном
времени, и станет содержательным по мере накопления ежедневных загрузок. То же касается рядов с еженедельной
публикацией (Fed H.10, файл EIA): в `availability` дневные значения доступны с задержкой до недели.

## 3. Преобразования

| kind | изменение |
|---|---|
| `price`, `index`, `fx` | `ln(v_t / v_{t-1})`; неположительные уровни — пропуск (`nonpositive_levels`) |
| `yield_pct`, `rate_pct` | `(v_t − v_{t-1}) · 100` базисных пунктов; работает для нулевых и отрицательных ставок |

Доходность облигации — не цена: процентное изменение доходности не вычисляется нигде. Изменение из перенесённого
уровня равно нулю (их число — `returns.<ряд>.from_filled_level`).

Производные ряды (`DEFAULT_DERIVED`) считаются из уровней на сетке: `UST_2S10S = UST_10Y − UST_2Y`,
`BREAKEVEN_5Y = UST_5Y − UST_REAL_5Y`, `US2Y_MINUS_EUR = UST_2Y − EUR_SHORT_RATE` (все — п.п., дальше разности в б.п.).
Поддерживается и `op: "ratio"` (отношение уровней, log-доходности).

## 4. Статистика

- **Корреляция всей выборки:** Пирсон и Спирмен; `n_eff` по Бартлетту/Bretherton
  `n / (1 + 2 Σ (1 − k/n) ρx(k) ρy(k))`, k ≤ min(10, n/4), ограничен сверху n; интервал Фишера по `n_eff`;
  интервал moving block bootstrap (блок ≈ n^(1/3), B = 1000, seed = `params.seed` + crc32(id пары), записан в отчёт).
- **Скользящая корреляция:** окна 30/90/250 рабочих дней (12/36 месяцев), минимум 80 % наблюдений в окне; для
  точек истории (каждые 21 день, не более 60) — `n_eff` и интервал Фишера; сводка min/median/max и доля точек,
  где интервал не содержит ноль.
- **Лаговая корреляция:** `lag k > 0` = `corr(a_t, b_{t+k})` — a опережает b на k шагов сетки (до ±10 дней / ±3
  месяцев). Нулевое распределение — корреляции при круговых сдвигах b относительно a далеко от нуля (сохраняет
  автокорреляцию каждого ряда, разрушает взаимную связь). `p_value` — нормальная аппроксимация по дисперсии нуля,
  `p_empirical` — эмпирическое (разрешение 1/(N+1)). Если сдвигов меньше 50 — запасной метод Фишера по `n_eff`.
- **Множественное тестирование:** Holm (FWER) и Benjamini–Hochberg (FDR) (`strategy_lab.stats`) по семействам
  отчёта: `correlation` (пары), `lead_lag` (все лаги всех пар), `regime_difference`. Флаг `significant` — по
  `params.correction` (`holm` по умолчанию, `bh`); внутри пары дополнительно `p_holm_within_pair`.
- **Режимы:** волатильность опорного ряда (`vol_ref`, по умолчанию BTC; если его нет — ряд a) — std изменений за
  прошлые 30 шагов, порог — медиана всех ПРОШЛЫХ значений vol (метки не меняются от добавления будущих данных);
  risk-on/off — знак среднего изменения прокси за прошлые 20 шагов (SP500 ↑, NASDAQ ↑, иначе USD_BROAD ↓). Для
  каждого режима — r, n, `n_eff` (доля `n_eff/n` всей выборки), интервал Фишера; разность — z-тест Фишера,
  `distinguishable` после поправки.
- **Относительная сила** (`rs: true`, только цены/индексы/курсы): изменение log-отношения a/b за 20/60/120 шагов
  (1/3/6 месяцев), перцентиль текущего отношения в окне. Наблюдение, не прогноз.
- **Расхождения:** `za − sign(ρ_прошл)·zb`, где z — изменение, делённое на std за прошлые 60 шагов; сумма за 5
  шагов; z-оценка относительно предыдущих 250 шагов. Последнее значение, порог |z| > 2, даты недавних эпизодов.
  Наблюдение о необычности движения, не прогноз.

## 5. Пары по умолчанию и ожидаемые ряды

| id пары | a | b | частота | заметки |
|---|---|---|---|---|
| `btc_paxg` | BTC | PAXG | день | PAXG — токен-прокси золота, не спот |
| `btc_gold_monthly` | BTC | GOLD_WB | месяц | World Bank — среднемесячные цены |
| `btc_nasdaq` | BTC | NASDAQ | день | индекса на сервере нет → unavailable |
| `btc_sp500` | BTC | SP500 | день | индекса на сервере нет → unavailable |
| `gold_usd` | PAXG | USD_BROAD | день | H.10 еженедельный |
| `gold_usd_monthly` | GOLD_WB | USD_BROAD | месяц | |
| `gold_real10y` | PAXG | UST_REAL_10Y | день | б.п. |
| `gold_real10y_monthly` | GOLD_WB | UST_REAL_10Y | месяц | |
| `silver_copper` | SILVER_WB | COPPER_WB | месяц | медь — прокси промышленного спроса |
| `oil_breakeven` | WTI | BREAKEVEN_5Y | день | breakeven = 5Y номинал − 5Y реал |
| `ust10y_btc` | UST_10Y | BTC | день | б.п. |
| `curve_2s10s_btc` | UST_2S10S | BTC | день | уровень наклона — в `levels` |
| `eurusd_rate_diff` | EURUSD | US2Y_MINUS_EUR | месяц* | ставки в евро нет → unavailable |

\* частота месячная, пока `EUR_SHORT_RATE` описан как месячный ряд.

Соответствие логических имён и хранилищ (`DEFAULT_CATALOG`, сверено с `corp/instruments.py`):

| имя | откуда | идентификатор |
|---|---|---|
| BTC | HistoryStore (личный контур) | gemini / spot / `BTCUSD` / 1d |
| PAXG | HistoryStore | gemini / spot / `PAXGUSD` / 1d — **сборщик пока не подключён** |
| GOLD_WB, SILVER_WB, COPPER_WB | MacroStore | `WB_GOLD_M`, `WB_SILVER_M`, `WB_COPPER_M` |
| WTI, BRENT, HENRY_HUB | MacroStore | `EIA_WTI_SPOT`, `EIA_BRENT_SPOT`, `EIA_HENRYHUB_SPOT` |
| USD_BROAD, EURUSD | MacroStore | `H10_USD_BROAD_NOMINAL`, `H10_EURUSD` |
| UST_2Y, UST_5Y, UST_10Y | MacroStore | `UST_YLD_NOM_2Y`, `UST_YLD_NOM_5Y`, `UST_YLD_NOM_10Y` |
| UST_REAL_5Y, UST_REAL_10Y | MacroStore | `UST_YLD_REAL_5Y`, `UST_YLD_REAL_10Y` |
| NASDAQ, SP500 | MacroStore | `NASDAQCOM`, `SP500` — заглушки, источника нет |
| EUR_SHORT_RATE | MacroStore | `EUR_SHORT_RATE` — заглушка, источника нет |

Чтобы подключить другой источник, достаточно передать свой `catalog` (или готовый словарь `series`) — код движка
менять не нужно.

## 6. Отчёт `run(series, as_of_ms, pairs=DEFAULT_PAIRS, *, derived=DEFAULT_DERIVED, params=None)`

JSON-совместимый словарь (NaN → `null`, числа округлены до 6 значащих цифр):

- `engine`, `version`, `as_of_ms`, `as_of_date`, `disclaimer`, `wording`, `alignment` (режим и правило), `params`
  (все параметры, включая seed);
- `series` — по каждому входному и производному ряду: kind, calendar, число точек, известных к as_of, первая и
  последняя дата, `status` (`ok`/`unavailable`) и причина;
- `pairs[]` — `id, a, b, label, notes, status` (`ok` / `insufficient_data` / `unavailable`) и:
  - для `unavailable`: `reason`, `missing[] {series, reason}`, `expected_series`;
  - для `insufficient_data` и `ok`: `frequency`, `grid`, `transforms`, `alignment`, `returns`, `n`,
    `n_both_fresh`, `min_obs`, `levels`;
  - для `ok`: `correlation {pearson, spearman, n, n_eff, fisher_ci_neff, p_value, p_holm, q_bh, significant, mbb}`,
    `rolling[] {window, last, summary, history[[date, r, lo, hi]]}`,
    `lead_lag {convention, null, lags[] {lag, n, r, p_value, p_empirical, p_holm_within_pair, p_holm, q_bh,
    significant}, best_lag, significant_lags, observation}`,
    `regimes {volatility, risk}` (`regimes.{high_vol|low_vol|risk_on|risk_off}`, `difference`),
    `relative_strength` (если `rs`), `divergence`;
- `status_counts`, `multiple_testing {method, alpha, families{correlation, lead_lag, regime_difference}}`,
  `limitations[]`.

Основные параметры (`DEFAULT_PARAMS`, переопределяются частично, например
`params={"windows": {"daily": (60, 120)}, "bootstrap_B": 500}`): `alignment`, `lookback_days`, `max_gap_days`,
`min_obs` (60 дней / 24 месяца), `windows`, `max_lag`, `bootstrap_B`, `seed`, `alpha`, `correction`, `vol_ref`,
`risk_proxies`, `rs_lookbacks`, `div_*`.

## 7. Ограничения

- Корреляция и лаговая связь — описание выборки; причинность не утверждается. Значимость лага при сильной
  одновременной связи и автокорреляции может быть унаследованной.
- Связи между рынками нестабильны — смотрите скользящие окна и режимы, а не одно число.
- Сетка рабочих дней: выходные криптовалют не используются, изменение понедельника охватывает выходные; праздники
  заполняются переносом (нулевое изменение слегка занижает корреляцию).
- `n_eff` — приближение; для режимов применяется доля `n_eff/n` всей выборки.
- World Bank — среднемесячные цены (сглаженные изменения); PAXG — токен с риском эмитента и площадки.
- Месячные пары имеют малую выборку (десятки наблюдений) — интервалы широкие.

## 8. Тесты (`tests/test_intermarket.py`)

Синтетические данные с известной истиной: опережение на 2 рабочих дня найдено на lag +2 и только на нём (Holm);
независимые ряды не значимы после поправки (Holm и BH, 63 гипотезы); доходности — разности в б.п., отрицательные
ставки работают, неизвестный kind отклоняется; месячное значение никогда не появляется раньше `known_by` и внутри
своего месяца; пересмотр виден только после своего `known_by`; точки «из будущего» не влияют на результат; пределы
переноса (filled/stale); разбиение по режиму волатильности восстанавливает r≈0.9 / r≈0 и различимость; метки режима
не меняются от будущих данных; risk-on/off по SP500; отсутствующие ряды → `unavailable`; короткая история →
`insufficient_data`; пометка о загрузке задним числом и режим `observation`; детерминизм при одном seed; сборщики из
MacroStore (версии, as_of) и HistoryStore (известно при закрытии свечи); отсутствие запрещённых слов и SQLite.
