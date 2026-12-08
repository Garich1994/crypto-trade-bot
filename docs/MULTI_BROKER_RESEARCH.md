# Мультиброкерное направление — исследование MT5 и брокерских API (MB1–MB3)

Дата: 2026-12-08. Только чтение официальных страниц: счета не создавались, ничего не скачивалось и не устанавливалось.
Метки в подробной части: **[V]** — проверено на официальной странице; **[S]** — только по фрагменту поисковика (страница
вернула 403), считать непроверенным; **[NV]** — не проверено; **[I]** — вывод, а не утверждение источника.

## Сводка для владельца

1. **MetaTrader 5.** Официальный Python-модуль — только Windows (x86-64), работает через запущенный терминал и вход в счёт
   у брокера (демо или реальный). Комиссий и расписания сессий в спецификации символа нет; тики, bid/ask, спред, размер
   контракта, стоимость тика, свопы — есть. На Linux официально — только сам терминал через Wine; Python под Wine —
   лишь сторонний мост (`mt5linux`, не MetaQuotes). Лицензия MT5 говорит о «личном компьютере», про VPS — ничего.
   Условия использования котировок задаёт брокер.
2. **Резидент США (Флорида).** Розничные CFD (индексы, нефть, металлы) резидентам США не предлагаются; спот-золото и
   серебро OANDA US и FOREX.com US клиентам из США больше не дают. MT5 у брокеров США (tastyfx, FOREX.com US) — **только
   валютные пары** (у FOREX.com ещё фьючерсы через StoneX — не проверено). cTrader — брокеров для США нет.
3. **Прямые API без терминала.** Alpaca (акции/ETF США, крипто; бесплатно — реальное время только по площадке IEX,
   история с 2016; paper-счёт без пополнения) — лучший вариант для Linux 24/7. OANDA v20 — отличное API валют, но его
   лицензия для США запрещает вывоз данных за пределы США (§16.3), а наш VPS в Германии. IBKR — нужен пополненный счёт и
   подписки, шлюз с ручным входом. Twelve Data / Massive (бывш. Polygon) — бесплатные тарифы с ограничениями.
4. **Что уже есть без регистрации** (работает в версии, которая уходит в production): нефть WTI/Brent и газ Henry Hub —
   EIA (публичные файлы, общественное достояние), валюты — ФРС H.10 и ЕЦБ, металлы и сырьё — Всемирный банк (месячные),
   облигации — Treasury. Это дневные/месячные справочные значения, не котировки для исполнения.
5. **Чего бесплатно и законно не найдено:** внутридневное спот-золото/серебро и уровни индексов S&P 500 / Dow для
   резидента США. Законная замена — ETF-прокси (GLD, SLV, SPY, QQQ, DIA, USO, BNO, UNG) с явной пометкой «ETF, не спот и
   не индекс». FRED хранить нельзя без согласия банка.

## Нужные решения владельца

1. Разрешить регистрацию **бесплатного** доступа к данным (без денег и без торговли): Alpaca paper-only (email),
   ключ EIA API (необязательно — файлы EIA уже работают), Twelve Data / Massive. Сейчас по правилам проекта счета не
   создаются.
2. OANDA: принять ограничение §16.3 (сборщик валют OANDA не на немецком VPS) или отказаться от OANDA.
3. Принять ETF-прокси для металлов и индексов (с маркировкой природы).
4. MT5: использовать только как исследовательский источник на Windows владельца (нужен счёт у брокера — решение
   владельца); для круглосуточного контура не рекомендуется.

## Рекомендация инженерии (без регистрации — сразу после деплоя)

- Довести бесплатные официальные источники, уже подключённые в `global_markets`, и использовать их в сканере, портфеле и
  риске (MB5).
- Реализовать брокеро-независимый движок (`docs/MULTI_BROKER_ENGINE.md`) с адаптерами-заготовками Alpaca, OANDA, MT5,
  которые без счёта честно имеют статус `not_configured`; MT5-адаптер — с проверкой на подменном модуле.
- После решения владельца по п.1 — первый живой адаптер Alpaca (ETF-прокси + акции) в личном режиме.

---

# Подробная часть (English, as researched)

Labels used below:
- **[V]** verified on the official page cited.
- **[S]** seen only in a search-engine snippet of an official page, because the page itself returned HTTP 403 to the fetcher. Treat as unverified.
- **[NV]** not verified.
- **[I]** my inference, not stated by any source.

---

## A. MetaTrader 5 and the `MetaTrader5` Python package

### A1. OS, terminal, account, login

| Question | Answer | Source |
|---|---|---|
| OS supported by the package | **Windows x86-64 only.** PyPI v5.0.6231 (27 Sep 2026) ships only `win_amd64` wheels for cp36 to cp314. There are no manylinux or macOS wheels and no sdist. [V] | pypi.org/project/MetaTrader5 |
| Needs a running terminal? | **Yes.** The package gets data "directly from the MetaTrader 5 terminal". `initialize()` connects to the terminal and launches it if needed ("If required, the MetaTrader 5 terminal is launched..."). The `path` argument points to the terminal's `.exe`. [V] | python_metatrader5, mt5initialize_py |
| Needs a broker account? | **Effectively yes.** `initialize()` takes `login`, `password` and `server`, and "If not specified, the last trading account is used". `login()` connects to "a trading account". Symbols, quotes and history come from the trade server the terminal is logged into. The EULA §2.10 says MetaQuotes "does not have access to trading servers of financial institutions". [V] A demo account is enough technically, but creating one counts as account creation (blocker). | mt5initialize_py, mt5login_py, EULA |
| Data without logging in? | **Not documented.** No official page says data can be read without an account connection. Without a server connection you would at most see history already cached on disk. [NV/I] | — |

### A2. Data available through the Python API

| Data | Available? | Notes / source |
|---|---|---|
| Last tick (bid/ask/last/volume/time_msc/flags) | Yes [V] | `symbol_info_tick` |
| Historical ticks | Yes [V] | `copy_ticks_range` / `copy_ticks_from`. Fields: time, bid, ask, last, volume, time_msc, flags, volume_real. Times are UTC. **Tick history depth is not documented** and depends on the broker's server [NV]. |
| Bars (OHLC, tick volume, spread) | Yes [V] | `copy_rates_range`: "provides bars only within a history available to a user on charts... set in the 'Max. bars in chart' parameter". |
| Spread | Yes [V] | `symbol_info.spread` and `spread_float`, plus bid/ask per tick. |
| Contract specs | Yes [V] | `symbol_info` has `trade_contract_size`, `trade_tick_value` (and `_profit`/`_loss`), `trade_tick_size`, `swap_long`, `swap_short`, `swap_mode`, `swap_rollover3days`, `margin_initial`/`maintenance`, `volume_min`/`max`/`step`, `currency_base`/`profit`/`margin`, and more. |
| Commission | **No field** in `symbol_info` [V] | Commission appears only after the fact in deal history (`history_deals_get`) [I: the deal structure was not read]. |
| Trade sessions (hours) | **Not exposed** [V] | `symbol_info` has `session_*` statistics fields (open, close, volume, deals) but no trading-hours schedule. |
| Margin / profit calculators | Yes [V] | `order_calc_margin`: margin "on the current account", in account currency, ignoring open positions. `order_calc_profit` is similar. |
| Market depth (DOM) | Yes, if the broker provides it [V/NV] | `market_book_add` is required first, then `market_book_get`. The doc does not say whether all brokers or symbols provide depth. Retail FX/CFD brokers often give none [NV]. |

### A3. Linux / Wine

- **Official method [V]:** "The platform runs on Linux using Wine." An official script installs Wine and runs the MT5 installer. Supported distros: Ubuntu, Debian, Linux Mint, Fedora. It needs the Mono and Gecko add-ons and a restart. The page gives **no resource requirements** and says nothing about Python or headless operation. The installer flow is GUI-based. (metatrader5.com install_linux)
- **Python under Wine:** **No official support documented.** The official docs never mention Python on Linux or Wine. [V: absence]
- **Community bridge (unofficial):** `mt5linux` on PyPI (v1.1.1, 4 Aug 2026, single maintainer) uses "Wine, RPyC, and mt5server.exe" with a Linux-side RPC client and offers a Docker option. It is **COMMUNITY, not MetaQuotes**, and would also require downloading third-party binaries, which our rules forbid without owner approval. [V]
- **Fit for our VPS [I]:** Wine, an X/virtual display, the terminal, Windows Python and an RPC bridge on a 2-CPU/3.8 GB box running Docker is fragile and RAM-heavy. Resource needs are not officially stated.

### A4. MetaQuotes terms (MT5 Trading Platform EULA, metaquotes.net/licenses/terminal/mt5) [V]

- Quotes and data come from Financial Institutions (brokers), not MetaQuotes. §2.10: MetaQuotes "does not have access to trading servers of financial institutions". The introduction: MetaQuotes "does not guarantee the accuracy, completeness, or timeliness of third-party content". §2.5: IP in third-party content belongs to its owners. §4.2: activities are "subject to an agreement between You and the Financial Institution".
- So **data-use and redistribution limits come from the broker's client agreement**, not the EULA. The EULA has no quote-redistribution clause.
- License scope (§2.1): "limited, worldwide, individual, non-exclusive... non-sublicensable", for use "on Your personal computer, mobile phone or mobile computer". **Servers and VPS are not mentioned.** Whether running on a datacenter VPS is in scope is unclear and needs an owner or legal decision. Other limits: §2.2 no distribution of the Product; §2.14 no reverse engineering or modifying the Program Interface.
- Jurisdiction (§2.26): use is allowed "in any country", but the preamble excludes residents where use is prohibited by law. The US is not named.

---

## B. US / Florida retail availability

### B1. Retail CFDs are not available to US residents

| Source | Statement | Status |
|---|---|---|
| OANDA US help (help.oanda.com/us/en/faqs/trade-cfds-eligibility.htm) | "CFDs and precious metals (such as stock indices, crude oil and gold) are not available to residents of the United States or its territories due to regulatory requirements." | [V] |
| SEC rulemaking petition, 3 Sep 2026 (sec.gov/files/rules/petitions/2026/petn4-924.pdf) | A private petitioner explains that single-stock and narrow-index CFDs are security-based swaps (Exchange Act §3(a)(68)), §6(l) bars them for non-ECPs off-exchange, and the CFTC has jurisdiction over FX/commodity/broad-index CFDs. | [V], but it is a **petition, not a regulator statement** |
| IBKR CFD FAQ | Legal US residents are prohibited from trading CFDs. | [S] (page 403) |
| CFTC primary text (CEA §2(e), retail swaps must trade on a DCM) | cftc.gov did not resolve from this environment. | [NV] |

Conclusion: no US-regulated intermediary offers retail CFDs (indices, oil, metals CFDs). This is consistent across the OANDA US page and the petition. The CFTC primary text was not directly read.

### B2. Spot metals (XAU/XAG) for US retail forex accounts

- **OANDA US: No [V].** "Precious metal trading is no longer offered to US based clients due to regulatory requirements." (help.oanda.com/us/en/faqs/find-gold-and-silver.htm)
- **FOREX.com US: No [S].** Its US FAQ says gold and silver trading is "not currently available on FOREX.com US" (forex.com returns 403).
- **tastyfx: not offered on the pages read [V: absence].** The homepage and MT5 page list forex only.
- Legal US routes to gold and silver exposure: CME/COMEX **futures** via an FCM, or **ETFs** (GLD, SLV, and others) via a broker-dealer. Spot XAU/USD as a retail OTC product is not offered by the US RFEDs checked.

### B3. US brokers and MT5

| Broker (regulator) | MT5? | Instruments for US clients | Source / status |
|---|---|---|---|
| **tastyfx** (CFTC-registered RFED, NFA FDM 0509630; affiliated with tastytrade/IG US Holdings) | **Yes** | MT5: "60+ forex pairs". No metals, CFDs or indices. Also MT4, TradingView, ProRealTime and a **FIX API**; no REST API mentioned. The MT5 page lists "tastyfx-Demo" and "tastyfx-LIVE" servers. | tastyfx.com, tastyfx.com/metatrader-5 [V] |
| **FOREX.com US** (GAIN Capital, RFED/FCM) | **Yes** | MT5 forex account (min deposit $100, RAW commission $7/100k), MT5 demo, and **futures on MT5 via StoneX** (includes metals futures). No gold/silver spot. | All forex.com pages returned 403. **[S] only** |
| **OANDA US** (OANDA Corporation, RFED, NFA 0325821) | **No MT5 mentioned**: platforms are OANDA web/mobile, TradingView and **MT4** | 68+ FX pairs, crypto via Paxos. No metals or CFDs. v20 REST + streaming API. | oanda.com/us-en/trading [V] |
| **IG US** | Now operates as **tastyfx** (affiliated via IG US Holdings). The page does not literally say "formerly IG US". | — | [V partial] |
| **cTrader brokers** | Not available to US residents. Spotware (2017): "none of the brokers offering cTrader is regulated in the United States". In 2026 Spotware also restricted onboarding of US traders via prop firms (Finance Magnates, 1 Jul 2026). | — | community.ctrader.com [V, dated 2017]; financemagnates [V, secondary press] |
| Other NFA RFED/FCM with MT5 | Not enumerated (NFA BASIC not queried). | — | [NV] |

---

## C. API comparison for a US resident

| | **Interactive Brokers** (TWS API / IB Gateway; Web API) | **OANDA US v20** | **Alpaca** | **cTrader Open API** | **tastyfx** |
|---|---|---|---|---|---|
| Markets | Stocks, ETFs, options, futures, FX (US: no CFDs [S]) | 68+ FX pairs (no metals or CFDs for US) [V] | US stocks/ETFs, options, crypto [V partial] | Broker-dependent; **no US broker** [V 2017] | Forex only [V] |
| Free real-time data | Live data needs subscriptions **and a funded account, "except with forex and bonds"** [V: tws-api market_data, deprecated doc]. IBKR pricing page returned 403 [NV]. | Real-time streaming FX rates, max 4 prices/s per instrument, heartbeat 5 s [V] | Basic (free): **real-time IEX only**; full SIP is $99/mo [V] | n/a | Platform only |
| Delayed data | `reqMarketDataType(3)`, 10-15 min delay, "without market data subscriptions", limited tick types [V, deprecated doc]. Unfunded-account delayed data [S]. | n/a | SIP data within the "latest 15 minutes" is restricted on Basic [V] | n/a | — |
| History depth | Bars ≤30 s: 6 months. ≥1 min: limit lifted. Expired futures: 2 years. 60 requests per 10 min [V]. "Historical data still requires market data subscriptions" [V]. | Candles up to 5000 per request [V]. "Historical pricing information dating back to 2005" [V]. | Equities since 2016, 200 calls/min [V] | 5 historical req/s [V] | — |
| Latency | Not stated | Stream throttled to 250 ms [V] | Not stated | Not stated | Not stated |
| Automation / API | TWS API needs a running TWS or IB Gateway [V]. Headless not supported and no auto-login [S]. | REST 120 req/s per IP, 20 streams per IP, 2 new connections/s [V] | REST + WebSocket (30 symbols on Basic) [V] | Protobuf/JSON, 50 req/s [V] | FIX API, MT4/MT5 EAs [V] |
| Linux, no terminal | IB Gateway has a Linux build [S] but is a Java GUI process needing manual login [S] | **Pure HTTPS, no terminal** [V] | **Pure HTTPS/WSS, no terminal** [V] | Pure TCP/WS | MT5 needs Wine |
| Data terms | NV (403) | **Internal Use only**. §3.2(i): no transmitting/displaying rates to any third party. §13(a): no retransmission "from your premises... including retransmission to other premises of yours" without permission. **§16.3: no export of Licensed Materials outside the US** except as EAR permits. **Relevant: our VPS is in Germany.** [V] | Personal, non-commercial use only. No copying or "mirroring" "to any other computer, server, web site" for publication or distribution without consent. Content "intended for United States residents only". [V: T&C PDF, metadata dated 2019] | NV | NV |
| Funded account needed? | Paper account requires a regular account "approved and funded" [V]. Trial accounts are not supported for API [S]. | v20 trading account needed; "free demo account" option [V]. Practice host api-fxpractice.oanda.com. **US demo signup not directly verified.** | **No.** "Anyone globally can create an Alpaca Paper Only Account" with email; $100k simulated; gets IEX data [V] | cTrader broker account required [V] | Live application for MT5 [V] |
| Extra costs | Subscriptions; snapshots $0.01/$0.03 per request [S] | $0 for API [V: no fee stated] | $0 Basic / $99 Plus [V] | — | — |

**Brief notes on the others:**
- **Massive (formerly Polygon.io) [V].** Stocks Basic is $0, 5 calls/min, 2 years of history, **end-of-day** only, bars available from 8:15 PM ET. Currencies Basic is $0, 5/min, 2 years, EOD, "All Forex and Crypto Tickers"; `C:XAUUSD` exists in the FAQ, but free-tier coverage of it is not confirmed. Indices Basic is $0, 5/min, 1+ year, EOD; **"SPX, DJI, RUT and VIX all need a paid Indices tier"**, while NDX is included. All are "Individual use", non-pro only.
- **Twelve Data Basic [V].** 8 credits/min, 800/day. Real-time US equities/ETFs, forex and crypto. **Commodities: no market data on Basic.** "Basic is not licensed for commercial use." History depth is not stated.
- **Finnhub:** the pricing page did not render [NV].
- **Tradier:** docs URL returned 404 [NV].
- **Schwab Trader API:** returned 403 [NV].
- **tastytrade API [V partial].** Sandbox at api.cert.tastyworks.com. Streaming via DXLink with quote tokens; the sandbox returned a "/delayed" token. Account and funding requirements not verified.

---

## D. Free, legally usable data by instrument (private research, with storage)

| Instrument | Best $0 source found | Nature | Timeliness | Storage / terms | Status |
|---|---|---|---|---|---|
| **XAU/USD, XAG/USD** | No clean $0 US-legal spot feed found. Proxies: **GLD/SLV ETF** via Alpaca IEX; Massive Currencies Basic (C:XAUUSD, coverage on free tier unconfirmed). | ETF (proxy) / FX-style spot | Real-time IEX / EOD | Alpaca personal use; Massive individual use | [V] partial |
| **WTI, Brent** | **EIA** (API with free key, 5000 rows/request) | **Spot** (Cushing WTI; Europe Brent FOB) | **Daily values, published weekly** (e.g. released 12/2, next 12/9) | **US government public domain**, with acknowledgement; some third-party items excluded | [V] |
| **Natural gas** | **EIA** Henry Hub | **Spot** | Daily, weekly release (latest 1 Dec 2026 on 8 Dec) | Public domain (as above) | [V] |
| Oil/gas intraday | **USO/BNO/UNG ETF** via Alpaca IEX | ETF (proxy) | Real-time IEX | Personal use | [I] tickers not individually checked |
| **Major FX** | (1) **Alpaca does not offer FX.** (2) **Twelve Data Basic**: real-time forex, 800 calls/day. (3) **Fed H.10**: daily, weekly publication, 23 currencies, XML. (4) OANDA practice stream. | Spot OTC quotes / official reference rates | Real-time / daily | Twelve Data: non-commercial. H.10: Fed release. **OANDA: §16.3 export clause conflicts with a German VPS.** | [V] |
| **S&P 500 / Nasdaq / Dow** | **SPY/QQQ/DIA ETFs** via Alpaca IEX (real-time) or Massive Stocks Basic (EOD). **Index level**: FRED SP500 (daily close, ~10 years) is **"Copyrighted: Pre-Approval Required"**. Massive Indices Basic has NDX but not SPX/DJI. | ETF / index level | Real-time IEX / EOD | **FRED terms prohibit "Store, cache, or archive" without the Bank's consent**, which rules out storing FRED series. | [V] |
| **US stocks** | **Alpaca Basic** (IEX real-time, history since 2016, 200/min), Massive Basic (EOD, 2 years), Twelve Data Basic | Exchange data (IEX venue only, not consolidated) | Real-time (IEX) / EOD | Personal, non-commercial; no redistribution | [V] |
| Futures (CL, GC, ES) | No $0 API found. IBKR needs funded account and subscriptions. FOREX.com/StoneX MT5 futures [S]. | Futures | — | — | [NV] |
| CFDs (any) | **Not available to US residents** | — | — | — | [V] OANDA US |

---

## Recommendation: $0, US resident, Linux VPS 24/7

**1. Alpaca paper-only account + Market Data API Basic** (best fit)
- What it gives: real-time IEX for US stocks and ETFs (SPY/QQQ/DIA as index proxies; GLD/SLV/USO/BNO/UNG as commodity proxies), history since 2016, crypto, pure HTTPS/WSS that runs natively in Docker on Linux, paper trading, and no funding needed.
- Blockers:
  - **Account registration (email) requires an owner decision.**
  - Terms are personal/non-commercial and prohibit "mirroring" to another server **for publication or distribution**. Private storage for own research seems consistent [I], but displaying the data to others is not allowed.
  - IEX covers one venue only, not the NBBO.

**2. EIA Open Data API** (free key) for WTI, Brent and Henry Hub spot (daily, weekly release).
- Public domain, so storage and display are fine with attribution.
- Blocker: **API key registration requires an owner decision.** No trading account needed.

**3. Federal Reserve H.10 XML** for daily FX reference rates.
- No account. Fed release; the data use is not restricted by FRED's terms when pulled from federalreserve.gov [I].
- Note: the preformatted DDP packages are scheduled for retirement on 31 Mar 2027.

**4. Twelve Data Basic** for real-time FX (800 calls/day) and as a stock cross-check.
- No commodities on Basic. Non-commercial only.
- Blocker: **account registration.**

**5. Massive Basic** for EOD stocks, FX and NDX (5 calls/min, 2 years of history), individual use only.
- Blocker: **account registration.**

**6. OANDA US practice v20** (real-time FX stream, history since 2005, clean REST).
- Blockers:
  - **Account registration.**
  - **API License §16.3 prohibits exporting Licensed Materials outside the US**, and our VPS is in Germany. This **needs an owner or legal decision**, or the collector must run from US infrastructure.
  - §13(a) bars retransmission even "to other premises of yours".
  - No metals for US clients.

**7. Not recommended now:**
- **MT5** (any broker): the official Python package is Windows-only. Linux requires Wine plus the community `mt5linux` bridge. The EULA scopes the license to a "personal computer". It needs a broker or demo account, and US MT5 brokers (tastyfx, FOREX.com) give **forex only**.
- **IBKR**: needs a funded account for paper trading and real-time data, and IB Gateway is GUI-based with manual login [S].
- **cTrader**: no US broker.
- **FRED**: storage is prohibited without consent; S&P series are copyrighted.

**Owner decisions needed:**
1. Approve registering any account (Alpaca paper, EIA key, Twelve Data, Massive, OANDA practice).
2. Decide on the OANDA export clause given the German VPS.
3. Accept ETF proxies instead of spot XAU/XAG and index levels, since no free US-legal spot metals or SPX/DJI index feed was found.

---

## Citations (all read 2026-12-08)

| # | URL | Result |
|---|---|---|
| 1 | https://www.mql5.com/en/docs/python_metatrader5 | read |
| 2 | https://www.mql5.com/en/docs/python_metatrader5/mt5initialize_py | read |
| 3 | https://www.mql5.com/en/docs/python_metatrader5/mt5login_py | read |
| 4 | https://www.mql5.com/en/docs/python_metatrader5/mt5symbolsget_py | read |
| 5 | https://www.mql5.com/en/docs/python_metatrader5/mt5symbolinfo_py | read |
| 6 | https://www.mql5.com/en/docs/python_metatrader5/mt5symbolinfotick_py | read |
| 7 | https://www.mql5.com/en/docs/python_metatrader5/mt5copyratesrange_py | read |
| 8 | https://www.mql5.com/en/docs/python_metatrader5/mt5copyticksrange_py | read |
| 9 | https://www.mql5.com/en/docs/python_metatrader5/mt5marketbookget_py | read |
| 10 | https://www.mql5.com/en/docs/python_metatrader5/mt5ordercalcmargin_py | read (order_calc_profit page not read separately) |
| 11 | https://www.metatrader5.com/en/terminal/help/start_advanced/install_linux | read |
| 12 | https://www.metatrader5.com/en/terminal/help/start_advanced/start | read |
| 13 | https://pypi.org/project/MetaTrader5/ | read |
| 14 | https://pypi.org/project/mt5linux/ | read (community) |
| 15 | https://www.metaquotes.net/en/legal | read |
| 16 | https://www.metaquotes.net/licenses/terminal/mt5 | read (MT5 EULA) |
| 17 | https://www.sec.gov/files/rules/petitions/2026/petn4-924.pdf | read (petition, 3 Sep 2026) |
| 18 | https://www.cftc.gov/LawRegulation/FederalRegister/finalrules/2020-11827.html | **failed (DNS)** |
| 19 | https://help.oanda.com/us/en/faqs/trade-cfds-eligibility.htm | read |
| 20 | https://help.oanda.com/us/en/faqs/find-gold-and-silver.htm | read |
| 21 | https://www.oanda.com/us-en/trading/ | read |
| 22 | https://developer.oanda.com/rest-live-v20/introduction/ | read |
| 23 | https://developer.oanda.com/rest-live-v20/development-guide/ | read |
| 24 | https://developer.oanda.com/rest-live-v20/best-practices/ | read |
| 25 | https://developer.oanda.com/rest-live-v20/pricing-ep/ | read |
| 26 | https://legal.oanda.com/oc/api_license_agreement_oc/en | read (PDF, "August 2026") |
| 27 | https://www.tastyfx.com/ | read |
| 28 | https://www.tastyfx.com/metatrader-5/ | read |
| 29 | https://www.forex.com/en-us/ and /trading-platforms/metatrader-5/, /help-and-support/available-markets/, /futures-and-futures-options-mt5/ | **403**, search snippets only |
| 30 | https://www.interactivebrokers.com/support/faq/content/request-cfd-trading-permissions-27271542 | **403**, snippet only |
| 31 | https://www.interactivebrokers.com/en/pricing/market-data-pricing.php, /docs/web-api/ws/streaming-data, paper-trading FAQ | **403** |
| 32 | https://interactivebrokers.github.io/tws-api/introduction.html | read (deprecated docs) |
| 33 | https://interactivebrokers.github.io/tws-api/market_data.html | read (deprecated docs) |
| 34 | https://interactivebrokers.github.io/tws-api/delayed_data.html | read (deprecated docs) |
| 35 | https://interactivebrokers.github.io/tws-api/historical_limitations.html | read (deprecated docs) |
| 36 | https://www.interactivebrokers.com/en/trading/ibgateway-stable.php | snippet only (Linux build, headless unsupported) |
| 37 | https://docs.alpaca.markets/docs/about-market-data-api | read |
| 38 | https://docs.alpaca.markets/docs/paper-trading | read |
| 39 | https://files.alpaca.markets/disclosures/alpaca_terms_and_conditions.pdf | read (PDF metadata 2019) |
| 40 | https://help.ctrader.com/open-api/ | read |
| 41 | https://community.ctrader.com/forum/ctrader-support/11620 | read (Spotware reply 14 Jul 2017) |
| 42 | https://www.financemagnates.com/forex/ctrader-restricts-us-prop-firm-access-following-internal-regulatory-assessment/ | read (press, 1 Jul 2026) |
| 43 | https://massive.com/pricing, https://massive.com/stocks, https://massive.com/currencies, https://massive.com/indices, https://massive.com/knowledge-base/categories/rest | read |
| 44 | https://twelvedata.com/pricing | read |
| 45 | https://finnhub.io/pricing, https://finnhub.io/docs/api/rate-limit | did not render |
| 46 | https://docs.tradier.com/docs/market-data | 404 |
| 47 | https://developer.tastytrade.com/ and /llms.txt | read |
| 48 | https://developer.schwab.com/ | **403** |
| 49 | https://fred.stlouisfed.org/series/SP500 | read |
| 50 | https://fred.stlouisfed.org/series/DCOILWTICO | read |
| 51 | https://fred.stlouisfed.org/legal/ | read |
| 52 | https://www.eia.gov/opendata/ | read |
| 53 | https://www.eia.gov/opendata/documentation.php | read |
| 54 | https://www.eia.gov/about/copyrights_reuse.php | read |
| 55 | https://www.eia.gov/dnav/pet/hist/RBRTED.htm | read (partial) |
| 56 | https://www.eia.gov/dnav/ng/hist/rngwhhdd.htm | read |
| 57 | https://www.federalreserve.gov/releases/h10/current/ | read |
