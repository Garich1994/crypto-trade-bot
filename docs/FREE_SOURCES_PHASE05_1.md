# Бесплатные источники рыночных данных — исследование Phase 05.1 (2026-12-07)

Бюджет — $0. Ничего не куплено и не зарегистрировано. Секреты не запрашивались. Проверка шла с машины оператора
в США, без прокси и VPN. **HTTP 200 и «бесплатный тариф» не считаются лицензией.** Учитывался только текст
условий; где полного текста нет, так и написано. Это прочтение опубликованных условий, а не юридическое
заключение.

## 1. Режимы использования

| Режим | Что это | Политика в коде (`core/data_policy.py`) |
|---|---|---|
| `private_research` | исследование оператора, результаты никому не показываются | research |
| `internal_analytics` | внутренние расчёты сервиса (сканер, индексы) без показа | collect/store/research |
| `owner_display` | показ только владельцу | display (отдельного режима в коде пока нет) |
| `external_user_display` | показ пользователям сайта и Telegram-бота | display |
| `commercial_display` | показ в платном или рекламном продукте | display (+ коммерческие условия) |
| `strategy_development` | разработка и проверка стратегий | research |
| `paper_execution_reference` | эталонная цена для виртуальных сделок | reference |
| `live_execution_reference` | эталон для реальных сделок | не используется (live выключен) |

CryptoPilot сейчас не монетизируется, но может стать коммерческим. Отсутствие дохода **не доказывает**
некоммерческий характер, поэтому проект некоммерческим не объявлялся.

Обозначения в таблицах ниже:
- ✅ — разрешено текстом условий;
- ❌ — запрещено;
- ✉️ — нужно письменное разрешение;
- ❔ — не сказано или противоречиво;
- ⚠️ — разрешено только по краткому изложению, полного текста условий нет.

## 2. CoinMarketCap API, тариф Basic

Прочитаны: `coinmarketcap.com/api/pricing/`, `/api/faq/`, `/legal/pro-api-terms-commercial/`,
`/legal/pro-api-terms-personal/`, `/terms/`, `pro.coinmarketcap.com/features/` и документация (quick-start,
authentication).

**Факты.**
- Тариф Basic: $0, 15 000 кредитов в месяц, 50 запросов в минуту, обновление раз в 15 с, один ключ.
- Колонка лицензии на странице тарифов: «Commercial use».
- Ключ обязателен. Регистрация — `pro.coinmarketcap.com/signup`, ключ передаётся в заголовке `X-CMC_PRO_API_KEY`.
  Вызывать API из браузера нельзя.
- Нужна ли платёжная карта для Basic, не установлено: условия упоминают «a method of payment».
- Кредиты: 1 за вызов, +1 за каждые 100 точек данных сверх 100, +1 за каждую дополнительную валюту `convert`.
  Сброс в полночь UTC.

**Противоречия.**
1. Страница тарифов и FAQ разрешают коммерческое использование. Personal Terms разрешают его «strictly for your
   personal use». Commercial Terms требуют, чтобы продукт был «intended for and used by non-commercial users».
   Общие Terms of Use: «personal, non-commercial use».
2. Обе редакции API Terms запрещают использовать контент как основу «any financial or other product» без
   письменного согласия CMC.
3. Хранить контент запрещено («download or store Content»); разрешено только временное кэширование для работы
   продукта. Архив истории — нет.
4. Производные работы: «adapt… solely on Your Product» и одновременно запрет «derivative works».
5. Обязательная атрибуция «Data provided by CoinMarketCap.com» со ссылкой. Свыше 100 000 посетителей в месяц
   может потребоваться тариф Enterprise. Применимое право — ADGM (Абу-Даби).

| Режим | Статус |
|---|---|
| private_research | ❔ (данные не хранятся — исследование на истории невозможно) |
| internal_analytics | ❔ сканирование и «data mining» прямо не разрешены |
| owner_display | ❔ |
| external_user_display (сайт, Telegram) | ⚠️ Commercial Terms перечисляют «website… channel, bot», но конфликтуют с «non-commercial users» |
| commercial_display | ✉️ противоречие страниц — нужно письменное подтверждение |
| производные графики | ❔ противоречиво |
| хранение истории | ❌ |
| сканирование, теханализ, автоматическая аналитика, исследование стратегий | ✉️ «basis for any financial product» |
| paper_execution_reference | ✉️, и по сути непригодно: агрегированная цена по многим биржам ≠ исполнимая цена конкретной биржи |
| live_execution_reference | ❌ не используется |

**Вывод.** Использование не подтверждено. Адаптер **не создан**: задание требует его только при подтверждённом
использовании. После письменного ответа CMC адаптер делается так:
- только серверный ключ из `.env` (`CMC_API_KEY`, вписывает владелец);
- кэш не дольше разрешённого, пакетные запросы до 100 символов;
- жёсткий бюджет. Обновление 100 символов раз в 5 минут ≈ 288 вызовов в сутки ≈ 8 640 кредитов в месяц из
  15 000. Раз в минуту — 43 200, больше бюджета;
- выключенный по умолчанию флаг Source Policy.

## 3. CryptoHFTData

Прочитаны: главная, `/pricing` (проверено 2026-11-28), `/docs` (rest-introduction, data-gaps-and-corrections,
wire-formats). Страницы `/terms` и `/privacy` — заглушки без текста. `/license` и `/faq` отвечают 404.

**Что предлагается.**
- Бесплатный тик-архив: стаканы L2, сделки, ликвидации, funding, OI, тикер, mark price.
- 9 площадок: Binance spot и USDⓈ-M, Bybit, OKX, Kraken, Bitget, Hyperliquid, Aster, BitMEX (архив закрыт
  2026-09-22), Lighter.
- История **только с 2025 года**, стаканы — с 2025-06-28. Готовых свечей OHLCV нет.
- Формат — Parquet + zstd, по часу на файл. Без аккаунта — 60 файлов в минуту на IP. Бесплатный аккаунт даёт
  ключ без лимита. Платного тарифа нет.

**Лицензия.** Есть только краткое изложение на странице тарифов. Полного юридического текста нет: страница
`/terms` пуста. Изложение:
- можно для личного исследования и «inside your company»;
- сигналы и модели — ваши, можно продавать, если из них нельзя восстановить данные;
- файлы можно хранить бессрочно;
- нельзя перепродавать, передавать и публиковать сами данные.

**Не установлено:**
- оператор (компания, страна, применимое право);
- происхождение данных — судя по документации, собственные коллекторы с бирж; права на распространение
  биржевых данных не заявлены;
- ограничения по юрисдикциям;
- размеры файлов.

| Режим | Статус |
|---|---|
| private_research, strategy_development, internal_analytics | ⚠️ разрешено по изложению; полного текста и оператора нет |
| хранение | ⚠️ «keep the files… as long as you like» |
| любой показ (owner/external/commercial) | ❌ «do not… share or republish the data itself» |
| paper/live reference | ❌ не реальное время («no real-time trading feed») |

**Важные оговорки.**
- Данные Binance и Bybit из этого архива нельзя использовать как обход их ограничений для США. Пока
  происхождение и права поставщика не подтверждены, эти биржи не используются.
- Архив 2025–2026 годов **не является независимой выборкой**: журнал периодов уже содержит эти периоды для
  основных монет. Контроль экономической независимости (`backtest_engine/independence.py`) считает BTC на любой
  бирже теми же рыночными событиями.

**Решение.** Ничего не скачано, адаптер не создан. Следующий шаг — владельцу получить полный текст условий и
название оператора. Только после этого — минимальная выборка: 1 час, 1 символ, 1 площадка с подтверждённым
происхождением.

## 4. Binance.US, Kraken, Coin Metrics

### Binance.US

Прочитаны:
- Terms of Use (обновлены 02.12.2026). Раздела о лицензии на рыночные данные в них нет.
- Страница `institutions/market-history`. Без письменного согласия она запрещает коммерческие использования:
  торговые сервисы на котировках Binance.US, ленты данных, а также сайты и приложения, которые зарабатывают
  на данных, включая рекламу и реферальные выплаты.
- REST API рыночных данных требует API-ключ, а для ключа нужна KYC. Архив `data.binance.us` скачивается без ключа.

### Kraken

- Global Terms (02.12.2026), §8–9 — по краткому изложению длинной страницы, дословно не перепроверено.
  Контент — «only for your own benefit». Передача третьим лицам и коммерческое использование — с разрешения.
  Запрещены скрейпинг и извлечение данных.
- Статьи об архивах OHLCVT и time-and-sales лицензии не содержат.
- Для пользователей из США есть отдельные US OIR Terms — они не прочитаны.

### Coin Metrics Community

- `docs.coinmetrics.io` перенаправляет на `kb.talostrading.com/coinmetrics/`, там нет текста лицензии.
- `coinmetrics.io/terms-of-use` перенаправляет на страницу продукта Talos.
- `community-api.coinmetrics.io/v4` отвечает 404.
- Ранее (Phase 05) документация называла CC BY-NC 4.0. Сейчас **текущий текст условий найти не удалось**.

| Режим | Binance.US | Kraken | Coin Metrics |
|---|---|---|---|
| private_research | ❔ не запрещено | ⚠️ «own benefit» | ❔ |
| internal_analytics | ❔ | ⚠️ | ❔ |
| owner_display | ❔ | ⚠️ | ❔ |
| external_user_display | ✉️ (если сервис зарабатывает) / ❔ | ✉️ | ❔ (ранее: только некоммерческое) |
| commercial_display | ✉️ | ✉️ | ❔ |
| strategy_development | ❔ (✉️ в торговом сервисе) | ❔ | ❔ |
| paper_execution_reference | ✉️ «trading services using quotes» | ✉️ | — (не биржевая цена) |
| хранение истории | ❔ | ❔ (запрет извлечения) | ❔ |

## 5. Собственные on-chain данные

**Узлы и условия:**
- **PublicNode** (Allnodes, условия прочитаны). Данные можно использовать «in your own applications and
  services», перепродавать нельзя. Лимиты не опубликованы. Право Калифорнии.
- **Cloudflare Ethereum Gateway.** Free: 500 000 запросов, дальше платно. Есть риск расходов — не использовать
  без лимита.
- **Ankr freemium.** Только «own internal business purposes», доступ третьих лиц — с согласия.
- **Solana public RPC** (страница кластеров отдала 429) и **LlamaRPC** (526) — не проверены.
- **The Graph / Uniswap subgraph** — нужен ключ, не проверялось.

**Proof of concept** — `scripts/onchain_poc.py`: 2 запроса к PublicNode (`eth_blockNumber`, `eth_call slot0()`
пула Uniswap v3 USDC/WETH 0,05 %). Результат 2026-12-07: блок 26 580 462, цена пула 1 453,25 USDC за WETH,
0,21 с. Ничего не сохранено и не показано.

**Выводы:**
- Чтение состояния блокчейна технически доступно за $0.
- Собственные OHLCV из свопов возможны, но для этого нужна индексация событий Swap — это объём работ уровня
  отдельного этапа, а не Phase 05.1.
- **Цена DEX — не котировка централизованной биржи**, валюта котировки — USDC (не USD и не USDT). Для эталона
  Paper Trading она не подходит.
- Публичность блокчейна не делает любой сторонний RPC лицензией. Для показа пользователям нужно письменное
  подтверждение условий RPC-провайдера или собственный узел. Ресурсы собственного узла не оценивались.

## 6. Итог: можно ли восстановить рыночный функционал за $0

**Сейчас — нет.** Ни один источник не подтверждён для показа пользователям и как эталон Paper Trading.

| Направление | Перспектива за $0 |
|---|---|
| CoinMarketCap Basic | возможен показ котировок и простых списков, **если** CMC письменно подтвердит коммерческий показ на сайте и в боте и использование в сканере. Эталоном Paper Trading не станет |
| Binance.US | наиболее вероятный кандидат для показа и эталона: биржевая цена в USD. Нужно письменное согласие; для REST API — ключ с KYC |
| Kraken | возможен при письменном разрешении |
| Coin Metrics | сначала найти действующие условия |
| CryptoHFTData | только внутренние исследования после получения полных условий; показ запрещён |
| On-chain | только аналитика DEX; не замена котировки биржи |

## 7. Действия владельца

1. Решить, отправлять ли запросы ниже. Отправляет владелец со своей почты, Claude ничего не отправляет.
2. CoinMarketCap: при желании создать бесплатный аккаунт Basic.
   - Если при регистрации попросят платёжную карту — остановиться и сообщить.
   - Ключ в чат не присылать. Вписать на сервере в `/opt/cryptopilot/.env` как `CMC_API_KEY=…` только после
     письменного ответа CMC.
3. CryptoHFTData: найти на сайте контакт и запросить полный текст лицензии и название оператора.
4. Не объявлять проект некоммерческим ради доступа к данным.

## 8. Запросы поставщикам (английский; поля в скобках заполняет владелец)

**CoinMarketCap** — через официальную форму поддержки API (ссылка на странице API FAQ):

> Subject: Basic (free) API plan — permitted use clarification
>
> Hello, I run a small crypto analytics project ([project name], [website]) with a website and a Telegram bot.
> It is free today and may become commercial later. Your pricing page lists "Commercial use" for the Basic plan,
> while the Commercial API Terms say the product must be "intended for and used by non-commercial users". Could
> you confirm in writing whether, on the Basic plan, we may: (1) display latest quotes and derived charts on our
> website and Telegram bot with the "Data provided by CoinMarketCap.com" attribution; (2) use the data in an
> automated market scanner and technical indicators shown to users; (3) use quotes as a reference price in
> simulated (paper) trading — no real orders; (4) cache data, and for how long. If any of these needs a
> different plan or written consent, please say which. Thank you, [name].

**Binance.US** — через официальную поддержку (support.binance.us, статья «How to contact Binance.US customer support»):

> Subject: Permission request — use of Binance.US public market data
>
> Hello, I operate a small crypto analytics project ([project name], [website], US-based). We would like to use
> Binance.US public market data (REST market endpoints and the historical archive at data.binance.us) for:
> (1) internal research and strategy development; (2) displaying prices and charts to our website and Telegram
> users; (3) a reference price for simulated (paper) trades — no real orders, no brokerage. The project is free
> today and may later be monetized. Your Market History page requires written consent for some commercial uses.
> Could you tell us which of these uses are permitted, under what conditions (attribution, delay, fees), and
> grant written consent where required? Thank you, [name].

**Kraken** — api@kraken.com (адрес из docs.kraken.com/api):

> Subject: Market data usage permission (public API and OHLCVT archive)
>
> Hello, we run a small crypto analytics project ([project name], [website], US-based). We would like to use
> Kraken public market data (REST API and the downloadable OHLCVT / time-and-sales archives) for internal
> research, for displaying prices and charts to users of our website and Telegram bot, and as a reference price
> for simulated (paper) trading only. The Global Terms limit content to own benefit unless permission is given.
> Could you confirm which uses are allowed and on what terms (attribution, redistribution limits, fees)?
> Thank you, [name].

**Coin Metrics (Talos)** — https://coinmetrics.io/contact/:

> Subject: Current terms for Community API / Community Data
>
> Hello, the Coin Metrics documentation previously referred to CC BY-NC 4.0 for Community data, but the terms
> links now redirect to Talos pages and we cannot find the current text. Could you send the current Community
> license, and confirm whether a small, currently non-monetized analytics project (that may become commercial)
> may store the data for research and display derived metrics to its users with attribution? Thank you, [name].

**CryptoHFTData** — через контакт на сайте:

> Subject: Full license text and operator details
>
> Hello, your pricing page summarizes the licence, but /terms is empty. Could you share the full licence text,
> the legal operator and jurisdiction, and confirm how the exchange data is collected and what redistribution
> rights you hold from the source exchanges? We would only use the data for internal research. Thank you, [name].
