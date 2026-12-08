# Universal Multi-Broker Engine — проект (MB4)

Статус: **проект, 2026-12-08.** Реализация начинается после первого рабочего запуска production (Phase 08).
Это расширение существующего Market Data Engine и `execution/`, а не новая платформа. Результаты исследования
брокеров — `docs/MULTI_BROKER_RESEARCH.md`.

## 1. Принципы

1. **Брокеро-независимость.** Ни один модуль корпорации не знает имени брокера: он спрашивает «инструмент X, данные
   типа Y» у реестра, а реестр отвечает списком источников с их природой, правами и состоянием.
2. **Происхождение у каждого значения.** Брокер/поставщик, сервер (для MT5 — имя торгового сервера), символ площадки,
   время источника, время получения, версия адаптера, природа цены, частота. Без этого значение не сохраняется.
3. **Не смешивать.** Котировки разных площадок одного инструмента — разные ряды. Сравнение (расхождение, «лучшая цена»)
   — отдельный вычисляемый ряд с перечнем составляющих. Подстановка одного ряда вместо другого — ошибка
   (`InstrumentMixError`, как в `corp/instruments.py`).
4. **Природа инструмента.** `spot` (OTC/межбанк), `cfd`, `futures`, `index`, `etf`, `stock`, `fx_rate`, `token`,
   `reference_price`. CFD брокера на XAUUSD — инструмент этого брокера, не «спот золота».
5. **Только данные.** Исполнение — внутренняя виртуальная симуляция (`private_paper`, `execution.PaperVenue`). Реальная
   площадка закрыта `execution.venues.LiveVenueGate`; демо-счета брокеров не используются без решения владельца.
6. **Права и условия.** Для каждого источника — разрешённые виды использования (как в `market_data/source_policy.py`
   и `market_data/rights.py`): `private_research`, `private_store`, `display_owner`, `redistribution` (по умолчанию нет).
7. **24/7 без домашнего ПК.** Адаптер, которому нужен терминал Windows (MT5 Python), помечается `requires_terminal`
   и не может быть единственным источником для круглосуточного контура.

## 2. Компоненты

| Компонент | Где | Что делает |
|---|---|---|
| Broker Registry | `brokers/registry.py` | карточка поставщика: тип (брокер / платформа / поставщик данных / биржа), регуляторы, доступность резиденту США (`yes / no / unverified`), API (REST/WS/терминал/FIX), Linux без терминала, нужен ли счёт / пополнение, условия данных, стоимость, статус (`candidate / verified / blocked / active`), ссылки на проверенные документы с датой |
| Instrument Registry | расширение `corp/instruments.py` | канонические инструменты (существуют) + **листинги площадок** `VenueListing(instrument_id, broker_id, venue_symbol, nature, contract_size, tick_size, tick_value, currency, sessions, swap_long, swap_short, swap_mode, commission, margin_note, source_doc)`; новый `instrument_type="cfd"` и `"stock"` |
| Market Data Adapter | `brokers/adapters/*.py` на базе `market_data/adapters/base.py` | единый интерфейс: `instruments`, `quote`, `candles`, `ticks`, `orderbook`, `specs`, `sessions`; не поддерживаемое → `NotSupported`; ключи — только из `.env` и только данные |
| Quote Normalization | `brokers/normalize.py` | `NormalizedQuote(instrument_id, listing_id, broker_id, server, bid, ask, mid, spread, spread_bps, last, ts_source, ts_received, nature, data_frequency, price_nature, delayed_s, adapter_version)`; приведение символов, валют, единиц (oz, bbl, MMBtu, лоты → единицы актива), часовых поясов (серверное время MT5 → UTC) |
| Connection Health | `brokers/health.py` | состояние подключения (`connected / degraded / down / not_configured`), последняя удача, задержка, ошибки по окну, возраст котировки; события в журнал корпорации (`cp-events/1`) и в Command Center |
| Broker Economics | расширение `economics/` | модели издержек CFD/FX/акций: спред (наблюдаемый, не заявленный), комиссия за лот/акцию, своп/овернайт по `swap_mode`, валютная конверсия; для симуляции — только наблюдаемые значения или подтверждённые документом |
| Historical Data Import | `brokers/history_import.py` | загрузка истории в `HistoryStore` (свечи) и отдельное хранилище тиков; источник = `broker:server`, проверка дыр и конфликтов (`market_data/quality.py`), идемпотентно |
| Execution Adapter Interface | `execution/venues.py` | существующий `VenueAdapter`; для брокеров — `BrokerVenueGate(broker_id)` = `LiveVenueGate` (всегда отказ); внутренняя симуляция использует наблюдаемые bid/ask брокера и его экономику |

## 3. Поток данных в корпорацию

```
адаптер брокера → нормализация → (права: source_policy) → хранилища (HistoryStore / multiasset / тики)
      → Global Market Scanner · Market Intelligence · Intermarket · Strategy Lab · Backtesting
      → Portfolio / Risk (издержки брокера) · Arbitrage (межплощадочные расхождения — с маркировкой) · AI Director
```

Новые ряды попадают в существующие workflow (`global_markets`, `market_review`, `trading_research`,
`arbitrage_watch`) как дополнительные источники; новых сотрудников не создаётся — расширяются роли сборщиков
(`data_center.*`) и аналитиков.

## 4. MetaTrader 5 — место в архитектуре

- Официальный модуль `MetaTrader5` для Python работает через установленный терминал MT5 и счёт у брокера
  (подробности и источники — `docs/MULTI_BROKER_RESEARCH.md`). Поэтому адаптер MT5:
  - `requires_terminal=True`, `requires_account=True`; без счёта — статус `not_configured`, не ошибка;
  - запускается только там, где есть терминал (Windows владельца — для исследований; изолированный Wine на Linux — после
    замера нагрузки);
  - каждый символ MT5 — листинг конкретного брокера и сервера (`XAUUSD@Broker-Server`), природа из спецификации
    (`SYMBOL_CALC_MODE`: Forex / CFD / Futures / Exchange stocks …), а не из названия.
- Если для резидента США нет брокера MT5 с нужными инструментами без пополнения счёта — круглосуточный контур
  строится на прямых API (без терминала), а MT5 остаётся исследовательским источником.

## 5. Проверки (тесты при реализации)

- Нельзя сохранить котировку без `broker_id`, `listing_id`, `nature`, `ts_source`/`ts_received`.
- CFD-листинг не подставляется вместо спота/индекса; сравнение двух площадок даёт отдельный ряд с составом.
- Адаптер без счёта/терминала → `not_configured`, без выдуманных данных.
- Любая попытка исполнения у брокера → `PermissionError` (`BrokerVenueGate`).
- Права: источник без `private_store` не пишет в хранилище; без `display_owner` — не показывается в панели.
- Время MT5 (серверное) приводится к UTC; свечи только закрытые.
