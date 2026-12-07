# Пакет запросов поставщикам данных — Phase 06 (2026-12-07)

**Отправляет только владелец, со своей почты или через официальные формы.** Claude ничего не отправляет,
аккаунтов не создаёт и паролей не запрашивает. Разработка ответов не ждёт: пока ответа нет, источник остаётся
в статусе «не подтверждено» и не используется.

Как пользоваться:
1. Возьмите общее письмо (§2), замените поля в квадратных скобках.
2. Вставьте абзац конкретного поставщика (§3) вместо `[VENDOR-SPECIFIC PARAGRAPH]`.
3. Отправьте по каналу из таблицы §1.
4. Ответ сохраните (PDF или скриншот) и передайте в чат **без ключей и паролей**. После письменного ответа права
   в `market_intel/exchanges.py` и в Source Policy меняются отдельным ревью.

Не объявляйте проект некоммерческим: в письмах прямо сказано, что коммерческий запуск возможен.

## 1. Контакты (только с официальных страниц; где контакт не найден — так и написано)

| Поставщик | Канал | Откуда | Статус |
|---|---|---|---|
| Binance (global) | https://www.binance.com/en/vip-institutional-services | ссылка в футере binance.com | страница не открыта (из США binance.com блокируется) |
| Binance.US | https://www.binance.us/institutions; поддержка: https://support.binance.us/en/articles/9842955-how-to-contact-binance-us-customer-support | binance.us | ссылки с официальной страницы |
| Bybit Global | **не найден** (bybit.com не открылся) | — | владельцу: на bybit.com раздел «Institutional» / «Business» |
| Bybit EU | **не найден** (bybit.eu не открылся) | — | владельцу: на bybit.eu раздел контактов |
| OKX Global / OKX Europe / OKX US | https://www.okx.com/institutional (форма «Get in touch with our institutional team») | okx.com | форма; e-mail не указан |
| Kraken | https://www.kraken.com/institutions/exchange#contact (форма); в старой документации — marketdata@kraken.com | kraken.com; docs-legacy.kraken.com | форма — с текущего сайта; адрес — из legacy-документации |
| Coinbase | **не найден** (страницы условий отвечали 403) | — | владельцу: help.coinbase.com → Contact us; Market Data Terms: coinbase.com/legal/market_data |
| CoinMarketCap | https://coinmarketcap.com/api/contact/ (форма «Contact Sales») | coinmarketcap.com/api | форма |
| CryptoHFTData | **не найден** на сайте; документация https://www.cryptohftdata.com/docs | cryptohftdata.com | владельцу: искать контакт в документации или в футере |
| TradingView (виджеты) | форма, на которую ссылается https://www.tradingview.com/widget-docs/faq/general/ («contact us using this form») | tradingview.com | форма |

## 2. Общее письмо

### English

> **Subject:** Data licensing request — [Project name] (US operator, international users)
>
> Hello,
>
> I am the operator of [Project name] ([website]), a crypto market analytics platform with a website and a
> Telegram bot. The operator is based in the United States. Users are international: Russian-speaking users
> first, then the US and other countries, with the interface in Russian and English. The interface language does
> not determine a user's jurisdiction; we apply regional restrictions based on declared or verified jurisdiction.
>
> We do not execute trades. Trading features are limited to simulated (paper) trading. We do not provide access to
> your exchange and do not resell data.
>
> The platform is free today. We plan a commercial launch (individual accounts and paid subscriptions), so we are
> asking about commercial use now rather than describing the project as non-commercial.
>
> Please tell us which of the following uses of [product / data set] are permitted, under which conditions
> (attribution, delay, caching limits, user caps, fees), and grant written consent where required:
>
> 1. private research by the operator;
> 2. collecting and storing historical data (candles / trades) in our own database;
> 3. automated analysis (indicators, regime and anomaly detection);
> 4. strategy research and backtesting;
> 5. displaying quotes and charts to our users;
> 6. displaying derived analytics (indicators, scores, statistics) to our users;
> 7. using quotes as the reference price for simulated (paper) trades — no real orders;
> 8. all of the above after a future commercial launch (paid subscriptions);
> 9. integration into a multi-user platform with individual user accounts.
>
> [VENDOR-SPECIFIC PARAGRAPH]
>
> If you offer a free developer, startup or community tier that covers some of these uses, we would be grateful
> for the details. Our current budget for data is zero, so we need to know any fees before using the data.
>
> Thank you,
> [Name], [Project name], [e-mail]

### Русский перевод

> **Тема:** Запрос на лицензирование данных — [название проекта] (оператор в США, международные пользователи)
>
> Здравствуйте!
>
> Я оператор [название проекта] ([сайт]) — платформы аналитики криптовалютного рынка с сайтом и Telegram-ботом.
> Оператор находится в США. Пользователи международные: сначала русскоязычные, затем США и другие страны;
> интерфейс на русском и английском. Язык интерфейса не определяет юрисдикцию пользователя: региональные
> ограничения применяются по заявленной или проверенной юрисдикции.
>
> Мы не исполняем сделки. Торговые функции ограничены виртуальной (paper) торговлей. Доступ к вашей бирже мы не
> предоставляем и данные не перепродаём.
>
> Сейчас платформа бесплатна. Мы планируем коммерческий запуск (личные кабинеты и платные подписки), поэтому
> спрашиваем о коммерческом использовании сейчас, а не описываем проект как некоммерческий.
>
> Сообщите, пожалуйста, какие из перечисленных видов использования [продукта / набора данных] разрешены и на
> каких условиях (указание источника, задержка, пределы кеширования, число пользователей, оплата). Где нужно
> письменное согласие — просим его предоставить:
>
> 1. частное исследование оператором;
> 2. сбор и хранение истории (свечи / сделки) в собственной базе;
> 3. автоматический анализ (индикаторы, режимы рынка, аномалии);
> 4. исследование стратегий и бэктестинг;
> 5. показ котировок и графиков пользователям;
> 6. показ производной аналитики (индикаторы, оценки, статистика) пользователям;
> 7. использование котировок как эталонной цены виртуальных (paper) сделок — без реальных ордеров;
> 8. всё перечисленное после будущего коммерческого запуска (платные подписки);
> 9. интеграция в многопользовательскую платформу с личными кабинетами.
>
> [АБЗАЦ ДЛЯ КОНКРЕТНОГО ПОСТАВЩИКА]
>
> Если у вас есть бесплатный тариф для разработчиков, стартапов или сообщества, покрывающий часть этих случаев,
> будем благодарны за подробности. Наш текущий бюджет на данные равен нулю, поэтому о любой оплате нам нужно
> знать до начала использования.
>
> Спасибо!
> [Имя], [название проекта], [e-mail]

## 3. Абзацы для конкретных поставщиков

**Binance (global).** Данные — публичное зеркало `data-api.binance.vision` и архив `data.binance.vision`.
> EN: We currently use only the public market-data mirror data-api.binance.vision and the data.binance.vision
> archive (spot), for internal research, under the Binance Vision Terms. Our operator is in the US and does not
> use binance.com services. Please confirm whether the Vision data may be used for items 5–9, and whether a
> separate data licence is available to a US-based operator.
>
> RU: Сейчас мы используем только публичное зеркало рыночных данных data-api.binance.vision и архив
> data.binance.vision (спот) для внутреннего исследования по условиям Binance Vision. Оператор находится в США и
> сервисами binance.com не пользуется. Подтвердите, пожалуйста, можно ли использовать данные Vision для пунктов
> 5–9 и доступна ли отдельная лицензия на данные для оператора из США.

**Binance.US.**
> EN: We are interested in Binance.US public market data (REST market endpoints and the historical archive). Your
> terms require written consent for some commercial uses, and REST access requires a verified account key. Which
> uses are possible without trading, and is there a data-only access path?
>
> RU: Нас интересуют публичные рыночные данные Binance.US (рыночные REST-эндпоинты и исторический архив). По вашим
> условиям часть коммерческих случаев требует письменного согласия, а для REST нужен ключ верифицированного
> аккаунта. Какие случаи возможны без торговли и есть ли доступ только к данным?

**Bybit Global и Bybit EU** (два отдельных письма, если найдутся контакты).
> EN: We understand that Bybit (global) does not serve US persons and that its API terms restrict commercial use
> of Service Data. We will not access Bybit from the US or through other regions. Is there a data licence (for
> example via Bybit EU or a data partner) that a US-based operator could obtain for items 1–9?
>
> RU: Мы понимаем, что Bybit (global) не обслуживает лиц из США, а условия API ограничивают коммерческое
> использование Service Data. Мы не будем обращаться к Bybit из США или через другие регионы. Есть ли лицензия на
> данные (например, через Bybit EU или партнёра по данным), которую может получить оператор из США, для пунктов
> 1–9?

**OKX (Global / Europe / US)** — одно письмо через форму, с указанием всех трёх продуктов.
> EN: Section 9.4 of the OKX API Agreement limits Market Data to personal, non-commercial use and applies equally
> to public endpoints; Section 9.3 requires written approval for commercial products. As a US-based operator, which
> OKX entity (OKX INC., OKX Europe Limited or Aux Cayes FinTech) would be our counterparty for a data licence, and
> what are the terms for items 1–9?
>
> RU: Раздел 9.4 API Agreement OKX ограничивает рыночные данные личным некоммерческим использованием, в том числе
> через публичные эндпоинты; раздел 9.3 требует письменного одобрения для коммерческих продуктов. Какое юрлицо OKX
> (OKX INC., OKX Europe Limited или Aux Cayes FinTech) будет нашей стороной по лицензии на данные для оператора из
> США и каковы условия для пунктов 1–9?

**Kraken.**
> EN: Your documentation allows public market data for own non-commercial benefit and asks for permission for
> other uses. We would like to use public REST data and the downloadable OHLCVT / time-and-sales archives.
>
> RU: Ваша документация разрешает публичные рыночные данные для собственной некоммерческой пользы и просит
> разрешения на иное использование. Мы хотели бы использовать публичные REST-данные и загружаемые архивы OHLCVT /
> time-and-sales.

**Coinbase.**
> EN: Coinbase Market Data Terms limit use to personal or research purposes and prohibit end-user applications,
> displaying derived analytics and benchmarking automated systems without written consent. We request that consent
> for items 1–9, or a pointer to the right data product.
>
> RU: Coinbase Market Data Terms ограничивают использование личными или исследовательскими целями и запрещают без
> письменного согласия приложения для конечных пользователей, показ производной аналитики и проверку
> автоматизированных систем. Просим такое согласие для пунктов 1–9 или указание на подходящий продукт данных.

**CoinMarketCap.**
> EN: Your pricing page lists "Commercial use" for the free Basic plan, while other terms restrict storage and
> require consent for use as the basis of a financial product. Please confirm what the Basic plan allows for items
> 1–9, including caching limits and the required attribution ("Data provided by CoinMarketCap.com").
>
> RU: На странице тарифов для бесплатного плана Basic указано «Commercial use», а другие условия ограничивают
> хранение и требуют согласия на использование как основы финансового продукта. Подтвердите, что разрешает план
> Basic для пунктов 1–9, включая пределы кеширования и обязательную подпись («Data provided by CoinMarketCap.com»).

**CryptoHFTData.**
> EN: Your /terms page is empty. Please share the full licence text, the legal operator and jurisdiction, and the
> redistribution rights you hold from the source exchanges.
>
> RU: Страница /terms у вас пустая. Пришлите, пожалуйста, полный текст лицензии, название юрлица-оператора и
> юрисдикцию, а также права на распространение, полученные вами от бирж-источников.

**TradingView (виджеты)** — пункты 2–4 и 7 в этом письме **вычеркнуть**: данные виджетов не извлекаются и не
используются для анализа.
> EN: We would like to embed your free widgets (Advanced Chart, Market Overview, Crypto Screener, Symbol Overview,
> Ticker Tape, Crypto Heatmap) unmodified, with TradingView branding, inside an isolated frame. We will not
> extract, store or analyse widget data. Your Terms (Section 3) say commercial usage requires a separate agreement.
> Is embedding the free widgets permitted on a paid-subscription website and in a Telegram Mini App?
>
> RU: Мы хотели бы встраивать ваши бесплатные виджеты (Advanced Chart, Market Overview, Crypto Screener, Symbol
> Overview, Ticker Tape, Crypto Heatmap) без изменений, с брендингом TradingView, в изолированном фрейме. Данные
> виджетов мы не извлекаем, не храним и не анализируем. В ваших условиях (раздел 3) сказано, что коммерческое
> использование требует отдельного соглашения. Разрешено ли встраивание бесплатных виджетов на сайте с платной
> подпиской и в Telegram Mini App?

## 4. Что делать с ответом

| Ответ | Действие |
|---|---|
| письменное разрешение с условиями | передать текст в чат → ревью → изменение прав в реестре и Source Policy отдельным PR |
| «нужна платная лицензия» | ничего не подключать: бюджет $0, решение только за владельцем |
| нет ответа | источник остаётся «не подтверждено»; разработка продолжается на разрешённых данных |
| просят ключ или аккаунт | ключ — только в `/opt/cryptopilot/.env` на сервере, не в чат и не в git |
