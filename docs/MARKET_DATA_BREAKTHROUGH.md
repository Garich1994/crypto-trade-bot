# Market Data Acquisition — рабочий источник рыночных данных при бюджете $0 (2026-12-08)

Ветка `market-data-acquisition` (от main 7b48e92). Production, сервер и наблюдение Phase 03 не затрагивались.
Условия читались только на официальных страницах (без регистрации, писем и обхода ограничений), технические
проверки — с машины оператора в США. **HTTP 200 — не лицензия:** каждый источник включён только в пределах
прочитанных прав, основание и цитаты — в `market_data/source_policy.py`.

## 1. Режимы платформы и как они разделены технически

| Режим | Вид использования в Source Policy | Кому доступно |
|---|---|---|
| Private Research | `private_research`, `private_store` | только владелец |
| Private Trading Intelligence | `private_research` (автоматическая аналитика без показа другим) | только владелец |
| Private Paper Trading | `private_reference` | только владелец |
| Proprietary Trading | — (реальные сделки платформа не выполняет, live выключен) | — |
| Commercial Analytics | `research` + `display` | пользователи — только при подтверждённых правах |
| Commercial Data Distribution | `display` | пользователи — только при подтверждённых правах |

Как обеспечено разделение:
- личные виды использования действуют только внутри `source_policy.owner_scope(user_id)`; id проверяется по
  `OWNER_TELEGRAM_IDS`, иначе отказ до сети и до кэша;
- источники с `private_only=True` (Gemini, Chainlink) вне личного режима недоступны даже для сбора; реестр
  не позволяет выдать им коммерческие разрешения;
- история личного режима пишется в отдельное хранилище `data/private_market.db` (`HistoryStore(store_purpose=
  "private_store")`); в общее хранилище эти данные записать нельзя;
- модуль `market_data/private.py` ничего не показывает сам и не пишет в общие каналы;
- коммерческие решения прежних источников не изменились (Binance: показ и эталон выключены; Coinbase,
  Kraken — только диагностика); `MDE_POLICY_DENY` по-прежнему может только сужать права.

## 2. Проверенные источники (кратко; ✅ разрешено условиями, ✉️ нужно письменное согласие, ❌ запрещено, ❔ неясно)

| Источник | Личные режимы | Хранение | Коммерческие режимы | Итог |
|---|---|---|---|---|
| **Gemini** (Market Data Agreement; API Agreement 12.10.2025) | ✅ «personal and/or internal use… analysis of prices and markets» | ✅ «receive, download, store, and copy» | ✉️ bizdev@gemini.com | **включён: личный режим** |
| **Uniswap v3** через **PublicNode** (Terms PublicNode) | ✅ | ✅ | ✅ производные данные можно показывать пользователям; запрещена только перепродажа сырых данных | **включён: сбор/хранение/исследования; показ — решение владельца** |
| **Chainlink Data Feeds** (ToS v6.0, 18.08.2026) | ✅ (запрет касается третьих лиц) | ✅ личное | ✉️ legal@chain.link | **включён: только личный режим** |
| Binance Vision (data-api.binance.vision, архив) | ✅ исследование (решение Phase 04.1, CC BY-NC-SA) | ✅ | ❌ без лицензии | без изменений (глубокая история USDT с 2017) |
| Kraken (Global Terms 02.12.2026 §8–9) | ❔ «only for your own benefit», но §9 запрещает скрипты и автоматизацию | ❔ | ✉️ marketdata@kraken.com | диагностика; письмо |
| Coinbase (Market Data Terms 07.08.2026) | ✉️ запрет бенчмаркинга алгоритмов и внутренних оценок | ❔ | ✉️ marketdata@coinbase.com | диагностика |
| Bitstamp (US ToU 23.07.2026; страница API) | ❔ | ❔ | ✉️ Data License Agreement, partners@bitstamp.net | письмо (наиболее открыт к коммерческой лицензии) |
| Binance.US | ❔ (полный ToU не открылся) | ❔ | ✉️ | письмо |
| Crypto.com Exchange (US T&C 27.10.2026) | ✉️ запрет автоматического извлечения | ✉️ | ✉️ | не использовать |
| Alpaca (Crypto Data) | ✅ личное некоммерческое | ❔ | ❌/✉️ | нужен аккаунт и ключ — резерв владельца |
| Bitfinex | ❌ (жители США не допускаются) | — | — | нельзя |
| CoinGecko Demo / GeckoTerminal | ✉️ / ❌ для планового опроса без ключа | ❌ | ✉️ (платные тарифы) | нет |
| CoinMarketCap Basic | ✅ только просмотр | ❌ | ✉️ | нет |
| Pyth | ❌ при $0 (ключ с 26.08.2026, планы от $500/мес) | — | — | нет |
| DefiLlama | ✅ личное некоммерческое | ❔ | ✉️ | резерв для исследований |
| DexScreener | ✅ (в т. ч. коммерческое, без передачи API третьим) | ❔ | ❔ | только снимки, без истории |
| The Graph, Jupiter, Etherscan free | ограничены личным/исследовательским; Etherscan запрещает архивирование | — | — | нет |
| Ankr Public, Base/Arbitrum официальные RPC | Ankr — внутреннее использование; Base — «not suitable for production» | — | — | нет для 24/7 |
| Tardis (1-е число месяца), CryptoDataDownload, Coin Metrics Community | исследования; CDD и CM — некоммерческие | Tardis ✅ | ❌/✉️ | вспомогательно |

## 3. TradingView

Действующие Terms of Use: лицензия только на **показ**; любое «non-display» использование (автоматическая
аналитика, ценовой эталон, виртуальная торговля в своей системе, хранение, боты) запрещено **на всех тарифах**.
Официальный TradingView MCP существует (`mcp.tradingview.com`, бета, тариф от Essential $12.95/мес), но §27
разрешает его только для личного интерактивного использования в своём AI-клиенте, без хранения, ботов и
продуктов. Webhooks (от $12.95/мес) и экспорт данных графика (от $29.95/мес) — тоже только показ. Публичного API
данных нет. Неофициальные MCP-серверы (скрейпинг) не используются.
Что TradingView даёт законно и бесплатно: **Lightweight Charts** (Apache-2.0) — рисовать графики платформы на
своих разрешённых данных, в т. ч. коммерчески (атрибуция TradingView); бесплатные виджеты — только показ
(коммерческий сайт — ✉️); ручная работа владельца на сайте (свой Paper Trading TradingView).

## 4. Фактические технические проверки (2026-12-08, машина оператора, часы машины спешат ~2.5 с)

| Проверка | Gemini | Chainlink (Arbitrum) | Uniswap v3 (Ethereum) | Kraken (диагностика) |
|---|---|---|---|---|
| Задержка REST/RPC, p50 | 43 мс | 56 мс | 54 мс | 30 мс |
| WebSocket | `bookTicker` 2 282 обновления/мин (BTC+ETH) | — | — | ticker/trade/ohlc ~1/с |
| Свежесть цены | книга заявок в реальном времени; спред BTC 0.044 % | p50 25–32 с; ≤ 60 с: BTC 87.5 %, ETH 72.7 % | время блока ~12 с | последняя сделка 8 с |
| Расхождение с биржей | — | с Kraken: p50 0.055 %, max 0.52 % | ETH пул ↔ Kraken 0.02–0.06 % | — |
| История | 1m ≈ 24 ч, 1h ≈ 60 дн, 1d ≈ 1 год | раунды фазы с 03–04.2026 (~50 раундов/ч) | ≤ 10 000 блоков за запрос (~33 ч); глубже — архивный ключ | сделки с 2013 (страницами по 1000) |
| Стабильность | 0 ошибок | 0 ошибок за 15 мин (88 замеров) | 0 ошибок | 0 ошибок |
| Ликвидность | ~12 сделок/мин (BTC+ETH) | — | WETH/USDC 5.8 сделки/мин; WBTC/USDC 0.63/мин | — |

30-минутный прогон `scripts/market_data_live_check.py` через адаптеры и личный режим (175 опросов раз в 10 с,
предел свежести 60 с — без ослабления):

| Эталон | Выдан | Отказ | Задержка p50 / p95 | Возраст цены p50 / max | Спред p50 | Расхождение с Gemini p50 / max |
|---|---|---|---|---|---|---|
| Gemini BTCUSD | 175 (100 %) | 0 | 42 / 56 мс | снимок книги на момент ответа* | 0.019 % | — |
| Gemini ETHUSD | 175 (100 %) | 0 | 43 / 58 мс | снимок книги на момент ответа* | 0.096 % | — |
| Chainlink BTC/USD | 131 (74.9 %) | 44 «устарело» | 64 / 91 мс | 24 / 58 с | — | 0.055 / 0.45 % |
| Chainlink ETH/USD | 111 (63.4 %) | 64 «устарело» | 63 / 86 мс | 25 / 59 с | — | 0.061 / 0.25 % |
| Uniswap ETH/USDC | 175 (100 %) | 0 | 67 / 94 мс | 11 / 23 с (время блока) | — | 0.043 / 0.20 % |
| Uniswap BTC/USDC | 175 (100 %) | 0 | 66 / 101 мс | 11 / 23 с | — | 0.24 / 0.50 % (пул с комиссией 0.3 %, мало сделок) |

\* REST Gemini не даёт метки времени биржи: возраст = возраст ответа (стакан живой); WebSocket `bookTicker`
даёт метку события. Отказы Chainlink — правильное поведение: цена старше 60 с эталоном не становится.
Сбор в отдельное хранилище: Gemini 1h — 168 свечей, Uniswap 5m — 36, качество `ok`, повторный проход — 0 новых
(без дублей). Совместимость с MDE: все новые
адаптеры — наследники `MarketDataAdapter`, работают через `SourceTransport` (лимиты, повторы, предохранитель,
Source Policy до кэша и сети), свечи пишутся штатным `HistoryStore.sync` с проверкой качества.

## 5. Рабочие адаптеры (ветка `market-data-acquisition`)

- `market_data/adapters/gemini.py` — котировка (bid/ask/last, USD), свечи 1m/5m/15m/1h/1d, сделки, стакан.
- `market_data/adapters/chainlink.py` — цена оракула (возраст по `updatedAt` раунда), проверка описания контракта,
  отказ при `answeredInRound < roundId`, история раундов с переходом между фазами.
- `market_data/adapters/uniswap.py` — цена пула (slot0), сделки из событий Swap, собственные OHLCV-свечи;
  интервал без сделок не выдумывается; токены и комиссия пула сверяются с ожидаемыми.
- `market_data/adapters/evm.py` — JSON-RPC (в т. ч. пакетный) через общий транспорт; `SourceTransport.post_json`.
- `market_data/private.py` — личный режим: `reference_quote` (те же проверки, что у Safety Engine, предел
  `SAFETY_MAX_DATA_AGE_SEC` не ослаблен), `research_candles`, `oracle_history`, `collect`.
- `scripts/private_collect.py` — сбор истории вперёд в `data/private_market.db` (идемпотентно).
- `scripts/market_data_live_check.py` — живая проверка всех источников.
- `tests/test_private_market_data.py` — 25 тестов без сети.

Эталон личной виртуальной торговли: `BTCUSD`, `ETHUSD`, `SOLUSD` → **Gemini (USD)** — исполнимая котировка
конкретной биржи. Отдельные символы с явной меткой: `BTCUSD.ORACLE`/`ETHUSD.ORACLE` (Chainlink — агрегат,
не котировка биржи), `ETHUSDC`/`BTCUSDC` (цена пула DEX в USDC). Молчаливой подстановки другого источника нет.

## 6. Комбинированная архитектура (каждый источник — в пределах своих прав)

| Задача | Источник | Режим |
|---|---|---|
| Эталон личной виртуальной торговли | Gemini BTC/ETH/SOL-USD | личный |
| Контроль эталона (расхождение) | Chainlink BTC/ETH-USD | личный |
| Глубокая история для исследований | Binance Vision (USDT, с 2017) — уже в MDE | исследование |
| История USD-рынка | Gemini (год дневных, 60 дней часовых) + сбор вперёд | личный |
| DEX-цены, объём, ликвидность (собственные данные) | Uniswap v3 через PublicNode | сбор/исследование; показ — решение владельца |
| Графики на сайте и в Mini App | Lightweight Charts (Apache-2.0) на разрешённых данных | любой |
| Макроэкономика | официальная статистика (BLS, NY Fed, ФРС, Eurostat) — Phase 07 | уже разрешено |
| Показ котировок бирж пользователям | только после письменного согласия (Gemini/Bitstamp/Kraken/Binance.US) | коммерческий |

## 7. Стоимость круглосуточной работы — $0

- Gemini: опрос 3 символов раз в 10 с ≈ 18 запросов/мин при лимите 120/мин; сбор свечей — 11 серий раз в 10 мин.
- PublicNode: Chainlink 2 фида раз в 10 с ≈ 17 000 вызовов/сутки; Swap-логи 2 пулов раз в минуту ≈ 2 900/сутки.
  Лимиты PublicNode не опубликованы и могут меняться — при отказе адаптер ставит источник на паузу (предохранитель).
- Хранилище: 1.4 МБ за первый проход (год дневных, 60 дней часовых, сутки минутных по 3 символам + 2 пула);
  далее ≈ 0.5 МБ/сутки.
- Сервер и трафик — уже оплаченный VPS; при запуске на машине владельца — без затрат.

## 8. Действия владельца

Обязательных действий для личного режима **нет**: Gemini, Chainlink и Uniswap работают без регистрации и ключей.
По желанию:
1. Gemini просит заполнить API Use Form (https://geminiapi.typeform.com/to/Ryq6yl) — это просьба, не условие.
2. Для коммерческого показа котировок пользователям — письма ниже (отправляет владелец; Claude писем не отправляет).
3. Архивная история Ethereum через PublicNode требует ключ Allnodes (условия и цену ключа владелец проверяет
   на https://www.allnodes.com; бесплатность не подтверждена).

### Письмо 1 — Gemini (bizdev@gemini.com): коммерческий показ и аналитика

> Subject: Market data licensing request — display of Gemini spot prices in a subscription analytics app
>
> Hello Gemini Business Development team,
>
> I operate CryptoPilot, a small US-based crypto analytics service (Telegram bot and web app) with a
> subscription model. Today we use Gemini public market data only for my own internal analysis, under your
> Market Data Agreement. We would like to know the terms for: (1) displaying Gemini spot prices and charts
> (BTC/USD, ETH/USD, SOL/USD) to our subscribers with "Data provided by Gemini" attribution; (2) showing
> analytics derived from that data (indicators, statistics) to subscribers; (3) using Gemini prices as the
> reference for our users' virtual (paper) trades — no real orders and no financial products. We do not
> resell raw data. Could you share the applicable agreement (e.g., the Redistribution Agreement) and fees?
> Our budget is limited, so we would appreciate information about any no-cost or startup options.
>
> Thank you, [Name], CryptoPilot, [contact]

Перевод: прошу условия для (1) показа цен и графиков Gemini подписчикам с атрибуцией «Data provided by Gemini»;
(2) показа производной аналитики; (3) использования цен Gemini как эталона виртуальных сделок пользователей
(без реальных ордеров и финансовых продуктов). Сырые данные не перепродаём. Просим соглашение и стоимость,
в том числе бесплатные или стартовые варианты.

### Письмо 2 — Kraken (marketdata@kraken.com): личное использование и архивные файлы

> Subject: Permission request — personal research use of Kraken public market data and downloadable OHLCVT files
>
> Hello Kraken Market Data team,
>
> I am a US-based individual building a private research tool. I would like to confirm that I may:
> (1) download your published OHLCVT and time-and-sales files and store them for my own non-commercial
> research and backtesting; (2) poll your public REST/WebSocket market data endpoints at low frequency
> (well within documented limits) for my own private analysis and virtual (paper) trading, with no
> redistribution to anyone. Section 9 of the Global Terms prohibits scripts and automation on "Our Content",
> while the public API is documented for programmatic use, so I want to be sure this use is permitted.
> If we later want to show Kraken prices to subscribers of our app, what license would apply?
>
> Thank you, [Name], [contact]

Перевод: прошу подтвердить, что можно (1) скачать опубликованные файлы OHLCVT и сделок и хранить их для
личных некоммерческих исследований и бэктестов; (2) опрашивать публичные REST/WebSocket с низкой частотой для
личной аналитики и виртуальной торговли без передачи кому-либо (§9 запрещает скрипты, а API документирован
для программ — нужна ясность); и какая лицензия нужна для показа цен подписчикам.

### Письмо 3 — Bitstamp (partners@bitstamp.net): Data License Agreement

> Subject: Data License Agreement — display of Bitstamp exchange data in a US analytics app
>
> Hello Bitstamp Partnerships team,
>
> Your API page states that Bitstamp allows the incorporation and redistribution of exchange data for
> commercial purposes. I operate CryptoPilot, a small US-based subscription analytics service (Telegram bot
> and web app). We would like to display Bitstamp prices and charts (BTC/USD, ETH/USD) to subscribers with
> attribution, show derived analytics, and use Bitstamp prices as the reference for users' virtual (paper)
> trades — no real orders. Could you share the Data License Agreement, its fees, and any startup options?
>
> Thank you, [Name], CryptoPilot, [contact]

Перевод: на странице API указано, что Bitstamp разрешает коммерческое использование и распространение данных
биржи; просим Data License Agreement, стоимость и стартовые варианты для показа цен, производной аналитики
и эталона виртуальных сделок пользователей.

### Письмо 4 — Chainlink (legal@chain.link)

Текст — в `docs/MARKET_DATA_OWNER_ACTIONS.md` (Phase 07.3) / `VENDOR_REQUESTS_PHASE06.md` §2: вопрос о показе
цены Data Feeds в платном продукте и эталоне виртуальных сделок пользователей.

## 9. Готовность к исследованию стратегий

- Сейчас: глубокая история USDT (Binance Vision, с 2017) — для исследовательских прогонов; USD-история Gemini
  (год/60 дней) и собственные DEX-свечи — для личных исследований.
- Правило Phase 05.1 сохраняется: подтверждение гипотез — только проспективно, на будущих данных (≥ 90 дней).
  `scripts/private_collect.py` даёт такой поток: запуск сбора = начало проспективного периода.
- Для бэктестов на USD-рынке Gemini глубина API ограничена годом дневных/60 днями часовых свечей; глубже —
  только сбор вперёд или архив Kraken после письменного подтверждения.

## 10. Что НЕ сделано и почему

- Показ котировок бирж пользователям не включён: ни одна биржа не разрешает это без письменного согласия.
- Показ DEX-цен (Uniswap) пользователям допустим по условиям PublicNode, но меняет продукт — включается решением
  владельца отдельным изменением (`display` в политике `uniswap_v3` + пометка «цена DEX, USDC»).
- Подключение личного режима к Telegram-боту и Paper Trading платформы — следующий шаг (интерфейс владельца);
  в этой ветке готовы данные, политика и проверки.
- Production не изменялся; деплой — только после окончания наблюдения Phase 03 и решения владельца.
