# Multi-asset: инструменты и официальные бесплатные источники

Состояние на 2026-12-08. Код: `corp/instruments.py`, `corp/collectors/{treasury,h10,ecb,eia,worldbank,fred}.py`,
политика: `corp/sources.py`, тесты: `tests/test_multiasset_sources.py`.

## Модель инструмента

`corp.instruments.Instrument` описывает класс актива (crypto, precious_metals, energy, equities, indices, forex,
fixed_income, commodities), тип (spot, futures, etf, index, fx_rate, yield, token, reference_price), площадку или
публикатора, ключ Source Policy, валюту котировки, единицу, вид значения (`price`, `yield_pct`, `fx_rate`,
`index_level`), класс обновления (realtime, delayed, eod, weekly, monthly, historical), частоту наблюдений,
природу цены (indicative, reference, executable), агрегирование (point, daily_fixing, daily_close,
daily_assessment, monthly_average), часовой пояс, календарь, сессии, примечание о времени публикации, а также
множитель контракта, шаг цены, экспирацию и правило ролла (только у фьючерсов) и флаги дивидендов и сплитов.

Правила, которые проверяет код:
- значения объединяются только внутри одного инструмента (`require_same`). Золото спот, фьючерс на золото, ETF на
  золото, среднемесячная цена Всемирного банка и токен PAXG — пять разных инструментов. `same_underlying_family`
  даёт только справку о связи и не разрешает подстановку;
- доходность не является ценой: `yield_pct`, единица `percent`, изменение считается в базисных пунктах
  (`change` → `diff_bp`). `pct_return` для доходности отказывает;
- ECB_EURUSD (около 14:10 CET) и H10_EURUSD (полдень в Нью-Йорке) — разные фиксации и разные ряды;
- `record_points` записывает в ряд только значения того источника, к которому этот ряд привязан в каталоге.

Ряды MacroStore и инструменты:

| Ряд / инструмент | Источник | Что это | Единица | Класс обновления |
|---|---|---|---|---|
| UST_YLD_NOM_2Y, _5Y, _10Y, _30Y | treasury | par-доходность Treasury (номинальная) | percent | eod |
| UST_YLD_REAL_5Y, _10Y, _30Y | treasury | реальная par-доходность (TIPS) | percent | eod |
| H10_EURUSD, H10_GBPUSD | fed_board (H.10) | noon buying rate, DDP RXI$US_N.B.EU / .UK | USD per EUR / GBP | weekly |
| H10_USDJPY, H10_USDCHF | fed_board (H.10) | noon buying rate, DDP RXI_N.B.JA / .SZ | JPY / CHF per USD | weekly |
| H10_USD_BROAD_NOMINAL | fed_board (H.10) | Nominal Broad Dollar Index, DDP JRXWTFB_N.B | index | weekly |
| ECB_EURUSD, _EURGBP, _EURJPY, _EURCHF | ecb_data | эталонный курс ЕЦБ, EXR D.x.EUR.SP00.A | единиц валюты за EUR | eod |
| EIA_WTI_SPOT / EIA_BRENT_SPOT | eia | спот FOB, RWTC / RBRTE | USD/bbl | weekly (наблюдения дневные) |
| EIA_HENRYHUB_SPOT | eia | спот Henry Hub, RNGWHHD | USD/MMBtu | weekly (наблюдения дневные) |
| WB_GOLD_M, WB_SILVER_M, WB_PLATINUM_M | worldbank | среднемесячная цена | USD/troy oz | monthly |
| WB_COPPER_M, WB_ALUMINUM_M, WB_WHEAT_US_HRW_M, WB_WHEAT_US_SRW_M | worldbank | среднемесячная цена | USD/mt | monthly |
| WB_COFFEE_ARABICA_M, WB_COFFEE_ROBUSTA_M | worldbank | среднемесячная цена | USD/kg | monthly |
| GEMINI_BTCUSD, _ETHUSD, _SOLUSD | gemini (market_data) | котировки площадки (executable) | USD | realtime |
| GEMINI_PAXGUSD | gemini | токен PAXG, не собирается | USD per token | realtime |

Палладия в текущем файле Pink Sheet нет, поэтому он не собирается. Сборщик сообщит (`palladium_present`), если
колонка появится.

## Источники и условия

| Ключ | Статус | Условия (прочитаны 2026-12-08) | Атрибуция | Лимит |
|---|---|---|---|---|
| treasury | approved | https://catalog.data.gov/dataset/interest-rate-statistics-daily-treasury-yield-curve-rates (CC0); https://home.treasury.gov/policy-issues/financing-the-government/interest-rate-statistics | Source: U.S. Department of the Treasury | 20/сут, 2 с |
| fed_board (H.10) | approved (без изменений) | https://www.federalreserve.gov/disclaimer.htm | Source: Board of Governors of the Federal Reserve System | 100/сут, 2 с (общий с лентами) |
| ecb_data | approved | https://www.ecb.europa.eu/stats/ecb_statistics/governance_and_quality_framework/html/usage_policy.en.html; https://www.ecb.europa.eu/home/disclaimer/html/index.en.html; https://www.ecb.europa.eu/stats/policy_and_exchange_rates/euro_reference_exchange_rates/html/index.en.html | Source: ECB statistics | 20/сут, 2 с |
| eia | approved | https://www.eia.gov/about/copyrights_reuse.php («public domain») | Source: U.S. Energy Information Administration (Mon YYYY выпуска) | 12/сут, 2 с |
| worldbank | approved | https://datacatalog.worldbank.org/public-licenses#cc-by (CC BY 4.0 по умолчанию для наборов ВБ); https://www.worldbank.org/en/about/legal/terms-of-use-for-datasets | Source: World Bank, Commodity Price Data (The Pink Sheet), CC BY 4.0 | 6/сут, 3 с |
| fred | unavailable | https://fred.stlouisfed.org/legal/ (запрет скрейпинга и ботов; коммерческое использование только с согласия) | Source: FRED, Federal Reserve Bank of St. Louis | — |
| ecb | unavailable (не менялся) | запись ЕЦБ как регулятора; тесты регуляторного монитора опираются на этот статус | — | — |

Оговорки:
- **ЕЦБ.** Повторное использование бесплатно при указании источника, данные и метаданные не изменяются, свои
  производные расчёты помечаются как наши. Курсы публикуются «for information purposes only», и ЕЦБ не
  рекомендует использовать их для сделок, поэтому `price_nature = reference`.
- **Всемирный банк.** В самом файле лицензия не указана. CC BY 4.0 — лицензия по умолчанию для наборов, созданных
  самим Банком. Часть цен может приходить от третьих лиц, поэтому данные используются только для личного
  исследования.
- **EIA.** В файле поле «Source:» пустое, первичный поставщик котировок не указан. Ключ API v2 требует
  регистрации, поэтому API не используется.
- **H.10.** Rates — это «noon buying rates in New York», заверенные NY Fed для таможенных целей. Выпуск
  еженедельный, поэтому значение за день становится известно с задержкой до недели. В строке Unit файла DDP для
  индекса указано `Index:_1997_Jan_100`, а в таблице текущего выпуска на сайте — `JAN06=100`. Сборщик сохраняет
  единицу из файла в отчёте (`meta`), и перед сравнением с другими данными базу нужно сверить.

## Время и as-of

Ни один источник не сообщает время публикации конкретного значения, поэтому у всех рядов
`publication_basis = "unknown"`, а `known_by_ms` равно времени получения. У EIA и Всемирного банка дата выпуска
файла сохраняется в `data_version`: Release Date из листа Contents и строка «Updated on …» соответственно.
Пропуски источника («ND», «…», пустые ячейки) не записываются и не превращаются в ноль. Пересмотр значения
сохраняется как новая версия, а старая остаётся видна на прежний момент времени.

## Что работает с production-VPS

По проверке владельца 2026-12-08:
- **Работают** с ПК и с VPS: Treasury CSV, H.10 DDP, EIA hist_xls, Pink Sheet со страницы commodity-markets,
  ECB Data API, публичный тикер Gemini PAXG.
- **Не работает с VPS:** FRED (тайм-аут, ограничение для IP дата-центров). Обход не допускается, поэтому
  источник получил статус `unavailable`. Остаётся только `fred.import_local_csv` — импорт CSV, который владелец
  скачал вручную, на локальной машине. В этом случае `known_by_ms` равно времени импорта.
- **Не подключён:** Cboe VIX CSV (с VPS отвечает редиректом Cloudflare).

## Разбор файлов без новых зависимостей

- `.xls` (EIA, OLE2 + BIFF8) читается стандартной библиотекой внутри `eia.py`. На трёх реальных файлах
  2026-12-08 результат совпал с `xlrd` 2.0.2 по каждой ячейке: 19 144, 18 316 и 11 515 ячеек, 0 расхождений.
  Для сверки `xlrd` ставился во временный каталог; в venv и requirements он не добавлен.
- `.xlsx` (Всемирный банк) читается через zipfile и xml.etree, с ограничением размера распакованного XML.

## Живой прогон с ПК (2026-12-08, временное хранилище, 10 запросов)

| Источник | Значений | Ряды и последние даты |
|---|---|---|
| treasury (файл 2026) | 1631 | 7 рядов по 233 даты, 2026-01-02…2026-12-07 |
| H.10 (lastobs=30) | 108 | курсы по 20 дат до 2026-11-23 (после неё в файле ND); индекс 28 дат до 2026-12-04 |
| ECB (30 наблюдений) | 120 | 4 ряда, 2026-10-27…2026-12-07 |
| EIA (вся история) | 24 439 | WTI 9556 (1986-01-02…2026-12-01), Brent 9142 (1987-05-20…2026-12-01), Henry Hub 5741 (1997-01-07…2026-12-01); выпуск 2026-12-02, следующий 2026-12-09 |
| World Bank (вся история) | 6999 | 8 рядов по 803 месяца (1960-01…2026-11), пшеница SRW — 575 (1979-01…); Updated 2026-12-02; палладия нет |

Значения выборочно сверены с файлами, скачанными отдельно: 10Y, real 10Y, ECB EUR/USD, H.10 EUR/USD, индекс
доллара, золото и WTI совпали.
