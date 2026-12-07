# TradingView — локальный proof of concept (Phase 06 §6)

Статус: **только локально**, в production не развёрнут и без решения владельца не развёртывается.

## Что сделано

- `poc/tradingview/widgets.html`: шесть официальных бесплатных виджетов без изменений и с брендингом
  TradingView — Ticker Tape, Advanced Chart, Symbol Overview, Market Overview (crypto), Crypto Market Screener,
  Crypto Heatmap. Собственного JavaScript нет.
- `poc/tradingview/host.html`: имитация страницы приложения. Виджеты подключены через
  `<iframe sandbox="allow-scripts allow-popups allow-popups-to-escape-sandbox">` без `allow-same-origin`.
  Сторонний код получает «непрозрачный» origin: нет доступа к cookies, localStorage, сессии и DOM приложения.
  На странице также есть внешняя ссылка на TradingView — запасной вариант, если виджет недоступен.
- `poc/tradingview/serve.py`: сервер только на 127.0.0.1, отдаёт ровно два файла с заголовками безопасности:
  - `host.html`: `default-src 'none'; frame-src 'self'; frame-ancestors 'none'`;
  - `widgets.html`: `script-src https://s3.tradingview.com; frame-src https://www.tradingview-widget.com;
    connect-src 'none'; object-src 'none'; form-action 'none'; frame-ancestors 'self'`;
  - плюс `nosniff`, `Referrer-Policy`, `Permissions-Policy`, `no-store`.

Запуск:

```powershell
python poc/tradingview/serve.py
```

Затем откройте http://127.0.0.1:8098/host.html.

## Проверка (2026-12-07, встроенный браузер)

- Все шесть виджетов отрисовались под строгой CSP. Ошибок в консоли нет. Символы: COINBASE:BTCUSD,
  COINBASE:ETHUSD, KRAKEN:SOLUSD, BITSTAMP:XRPUSD.
- Фактические домены: скрипты — только `s3.tradingview.com`; фреймы всех шести виджетов — только
  `www.tradingview-widget.com/embed-widget/<тип>/`. CSP сужена ровно до них.
- **Не проверено:** вариант с песочницей (`host.html`). Встроенный браузер блокирует вложенные фреймы
  (`ERR_BLOCKED_BY_CLIENT`), Chrome в этот момент не отвечал. Перед любым использованием нужно открыть
  `host.html` в обычном браузере. Если виджеты в песочнице без `allow-same-origin` не работают, остаётся вариант
  «отдельный поддомен без cookies приложения» или внешняя ссылка.

## Правила (зафиксированы)

- Данные виджетов **не извлекаются**: ни скрейпинга, ни перехвата WebSocket, ни анализа DOM или изображений
  (запрещено и условиями TradingView §3/§12). Виджеты не являются источником для бэктеста, Paper Trading, Safety
  Engine или агентов.
- Брендинг и атрибуция не удаляются и не перекрываются (§4).
- Задержка: крипто и форекс — «real-time», акции — с задержкой. Региональных ограничений для виджетов не найдено.
- **Коммерческое использование не подтверждено.** §3 условий требует отдельного соглашения. Перед платным
  запуском нужно письмо TradingView (`VENDOR_REQUESTS_PHASE06.md`).

## Для production (когда будет решение владельца)

1. Отдельный origin (например, `widgets.<домен>`), без cookies и токенов приложения.
2. Встраивание через песочницу. CSP основного сайта **не ослабляется**: добавляется только `frame-src` для
   этого origin.
3. В Telegram Mini App — сначала проверить работу во WebView. Если не работает — внешняя ссылка.
