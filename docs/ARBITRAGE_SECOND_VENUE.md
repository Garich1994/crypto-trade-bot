# Вторая площадка для межбиржевого арбитража (2026-12-08)

Цель: второй живой источник стакана спота (кроме Gemini) для ЛИЧНОГО наблюдения межбиржевого арбитража владельцем
(житель США). Без торговли, без ключей, без регистрации, только публичные рыночные данные. Поставщикам никто не
писал. HTTP 200 не считается разрешением: решение принимается по тексту условий.

Итог:

| Площадка | Решение | Статус в Source Policy | Адаптер |
|---|---|---|---|
| **Binance.US** | разрешено для личного некоммерческого использования (с одной остаточной неясностью, см. ниже) | `approved`, `private_only`; collect, diagnostic, private_research | `market_data/adapters/binance_us.py` |
| **Bitstamp** | неясно | `unconfirmed`, только diagnostic | нет |
| Coinbase | запрещено без письменного согласия (решение Phase 04.1, не пересматривалось) | `disabled` | есть, отключён |
| Kraken | неясно (решение Phase 04.1, не пересматривалось) | `unconfirmed` | есть, только diagnostic |

## 1. Binance.US

**Условия** (прочитаны 2026-12-08 в браузере: HTML-страница показывает полный текст после выполнения скрипта;
PDF-копия `static.binance.us/.../BAMTrading-Terms-of-use-2026-12-02.pdf` отвечает 403 CloudFront и для WebFetch,
и для curl, и для браузера; обход не делался):

- Terms of Use, «Last updated: December 2, 2026» — https://www.binance.us/terms-of-use
  - раздел Intellectual Property: «Materials» включают данные, полученные «through the BAM APIs»;
  - лицензия: «access and use the Materials for your non-commercial personal or internal business uses»;
  - НЕ разрешены: перепродажа, «distribution, public performance, or public display», «the modification or
    derivative uses of the Materials», использование не по назначению;
  - условия принимаются и простым доступом: «accessing our Website, or BAM APIs»;
  - Prohibited Use («Introduce Harmful Code»): запрещено роботом «monitor or copy our Website without our prior
    written permission» — речь о сайте, а не о документированном публичном API.
- Historical market data — https://www.binance.us/institutions/market-history: без письменного согласия запрещены
  коммерческие случаи («Trading services that make use of Binance.US quotes…», трансляция данных, платные сервисы);
  данные «for general informational purposes only».
- Документация API — https://docs.binance.us/: `GET /api/v3/depth` без ключа (раздел без security type, правило
  «assume the security type is NONE»); лимит 6000 веса/мин на IP; вес depth: limit 1–100 → 5.

**Решение:** разрешено ТОЛЬКО в личном режиме владельца, минимальные права: `collect`, `diagnostic`,
`private_research`. Хранение сырых стаканов (`private_store`), показ кому-либо, эталон исполнения и любая
коммерческая работа не разрешены.

**Остаточная неясность (честно):** запрет «derivative uses» в условиях не определён. Расчёт личной статистики
(спред после комиссий, длительность окон) трактуется как «use», а не как производное произведение. Результаты
никому не показываются и не публикуются. Если владелец понимает это иначе, источник выключается без правки кода:
`MDE_POLICY_DENY=binance_us`. Вторая проверка для владельца: его штат не должен входить в Restricted States
Binance.US (раздел Eligibility); это условие для «Eligible Person».

**Доступность:**
- ПК владельца (США), 2026-12-08T06:36:21Z, один запрос `GET /api/v3/depth?symbol=BTCUSD&limit=5` с
  User-Agent `CryptoPilot-research/0.7 (public statistics reader)`: **200**, 365 байт, 0,55 с,
  `x-mbx-used-weight-1m: 5`.
- Сервер (Германия): в этой работе **не проверялся** (доступа к серверу нет). Ранее, 2026-12-07,
  `api.binance.us` отвечал 200 с сервера (`docs/DATA_SOURCES.md` §1). Условия обращены к оператору-жителю США, а не к
  стране сервера; использование сервера не обходит ограничений оператора. Если Binance.US начнёт отвечать с сервера
  451/403 geo, транспорт считает это окончательным (`SourceRestricted`, хосты не перебираются, прокси/VPN/зеркала
  не используются). Тогда остаётся необязательный локальный монитор на ПК владельца (условия это допускают), но ПК
  не должен быть обязательной зависимостью production.

**Комиссии** (https://www.binance.us/fees, проверено 2026-12-08): BTC/USD и ETH/USD относятся к «all other pairs»
(Tier I): **0 % maker / 0,02 % taker**; 0,01 % taker только от $500 млн оборота за 30 дней. Tier 0 (0,01 % taker)
сейчас только BNB/USD. В таблице на странице 0,0190 % — это ставка со скидкой 5 % за оплату в BNB; в модели не
учитывается. Плата за вывод крипты динамическая и видна только перед выводом в аккаунте, поэтому в модели её нет:
считать с `rebalance_by_transfer=False` или передать оценку явно.

**Код:**
- `market_data/source_policy.py` — запись `binance_us`, хост только `https://api.binance.us`, рынок `spot`;
- `market_data/adapters/binance_us.py` — `BinanceUSAdapter.orderbook()` (не больше 100 уровней, вес 5, не чаще
  1 запроса/с ≈ 5 % лимита), `arb_book()` (сначала проверка `private_research`, потом сеть), `to_book()` →
  `economics.arbitrage.Book("binance_us", "BTC/USD", …, synthetic=False)`, `leg_costs()` с taker 0,02 %
  (совпадает с `economics.fees.BINANCE_US`, это проверяет тест). Символы: только BTCUSD и ETHUSD (USD ≠ USDT ≠ USDC).
  REST-стакан не содержит времени биржи: `ts_ms` = момент получения.
- `tests/test_second_venue.py` — 19 тестов без сети. Фикстура — настоящий ответ одного диагностического запроса.

## 2. Bitstamp

**Условия** (прочитаны 2026-12-08 в браузере; curl и WebFetch получают пустую страницу 212 байт):

- Terms of Use — Bitstamp USA Inc, «Last Updated Date: 23 July 2026» —
  https://www.bitstamp.net/legal/terms-of-use/inc/ (клиентов из США обслуживает Bitstamp USA, Inc.)
  - §16: запрещены роботы, скраперы и иные «automated means or interface not provided by Bitstamp». Публичный
    API — интерфейс Bitstamp, поэтому сам этот пункт его не запрещает;
  - §16: запрещено «develop any third-party applications that interact with our Services without our prior written
    consent» (или «unless otherwise agreed»);
  - §16: запрещено использовать данные для индексов, «data package» и производных продуктов;
  - §17 Limited Right of Use: Materials сайта можно просматривать и скачивать копию «solely for your personal,
    informational and/or non-commercial use»; цены и сделки сайта нельзя «scraped, collected or distributed»
    вручную или автоматически; запрещено «Systematically download and store Site content».
- Страница API — https://www.bitstamp.net/api/: коммерческое использование — по «commercial use Data License
  Agreement» (partners@bitstamp.net). О личном некоммерческом использовании данных API ничего не сказано. Лимит:
  400 запросов/с и 10 000 запросов за 10 минут; публичные эндпоинты без авторизации.

**Решение: неясно → `unconfirmed`, только `diagnostic`, адаптера нет.** Явной лицензии на автоматический сбор данных
API для личных исследований нет. §16 требует письменного согласия на сторонние приложения, которые работают с
Services, а §17 запрещает систематически скачивать и сохранять данные сайта.

**Доступность:** ПК владельца, 2026-12-08, один запрос `GET /api/v2/order_book/btcusd/?group=1` (цель: диагностика):
**200**, 154 743 байта, 0,32 с. Сервер не проверялся.

**Комиссии** (`economics/fees.py`, https://www.bitstamp.net/fee-schedule/, проверено 2026-12-08, действует с
2026-12-01): базовый уровень **0,30 % maker / 0,40 % taker**.

**Что нужно для включения:** письменное подтверждение от Bitstamp (например, partners@bitstamp.net), что личный
автоматический сбор публичных данных API для анализа допустим. Пишет владелец, CryptoPilot поставщикам не пишет.
После ответа запись меняется на `approved` + `private_only` и пишется адаптер по образцу `binance_us.py`.

## 3. Прочие площадки, доступные в США

Новых проверок условий в этой работе не было. Решения из прошлых работ:
- Coinbase — `disabled`: Market Data Terms запрещают без письменного согласия использовать данные для разработки,
  валидации и бенчмаркинга автоматизированных систем.
- Kraken — `unconfirmed`: Global Terms ограничивают автоматизацию; нужно разрешение (marketdata@kraken.com).
- Crypto.com Exchange (US) — условия запрещают автоматическое извлечение (`docs/MARKET_DATA_BREAKTHROUGH.md`).
- OKX US, Paxos/itBit — не проверялись. Документация Paxos на WebFetch отвечает 403.

## 4. Как подключить к арбитражу (не сделано в этой работе)

1. Монитор запускается в `sp.owner_scope(<OWNER_TELEGRAM_IDS>)`. Вне личного режима Source Policy отказывает ДО сети.
2. Каждый опрос: `gemini.orderbook()` → `Book` (venue `gemini`, комиссия базового уровня 1,20 % taker) и
   `BinanceUSAdapter().arb_book("BTCUSD")` → `Book`; `cross_exchange` в обе стороны с
   `binance_us.leg_costs(...)`, `rebalance_by_transfer=False`; результаты → `WindowTracker.observe`.
3. `economics.arbitrage.data_readiness()` проверяет `research` (коммерческое право), а не `private_research`. Для
   Binance.US и Gemini оно закрыто, поэтому функция по-прежнему сообщит «нет двух источников». Для личного
   монитора проверку нужно делать по `private_research` внутри `owner_scope`. Этот файл в работе не менялся.
4. `market_data/engine.py` (`ADAPTERS`) не менялся: движок общего назначения Binance.US не создаёт.
5. Сырые стаканы не сохраняются (`private_store` не разрешён). Сохраняются только окна и сводки, без показа другим
   пользователям.
6. При базовых комиссиях (Gemini 1,20 % + Binance.US 0,02 % ≈ 1,22 % за круг) реальное окно должно превышать
   ~122 б.п. плюс проскальзывание и буфер задержки. Пусть это покажут наблюдения, а не прогноз.
