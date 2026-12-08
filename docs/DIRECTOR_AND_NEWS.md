# AI Director и News Analyst

Две роли виртуальной корпорации, которые раньше были заблокированы (`ai_management.ai_director` — planned,
`intelligence.news_analyst` — unavailable). Обе работают **без языковой модели**: это детерминированные правила с
записью того, какое правило сработало. Ни одна из ролей не имеет доступа к ключам бирж, исполнению или торговым
разрешениям (`trading_permission` в результатах всегда `none`).

Код: `corp/director.py`, `corp/news.py`; записи источников — `corp/sources.py`; тесты — `tests/test_director.py`,
`tests/test_news_official.py` (без сети).

## AI Director (`corp/director.py`)

| Функция | Что делает | Откуда данные |
|---|---|---|
| `assess(runtime, now_ms)` | состояние каждого отдела и агента: последний успешный запуск, доля ошибок и повторов, устаревшие результаты (> 48 ч), заблокированные роли и причины | реестр, `agent_audit.audit` (уровни working/blocked/partial/merged), история задач оркестратора за 7 дней, `recent_errors`, статистика журнала |
| `missing_data(runtime, now_ms)` | каких входов не хватало: неразрешённые источники, пустое хранилище, ряды без удачной загрузки > 48 ч, пустой календарь, пропущенные задачи (зависимость не выполнена), пробелы последнего макро-брифа, недоступные новостные ленты, неподключённый новостной аналитик | `sources.status_table()`, `MacroStore`, результаты workflow, `NewsStore` |
| `plan(runtime, now_ms, cap=5)` | ограниченный приоритетный план на сутки | результаты `assess` и `resources` |
| `resources(runtime)` | объём каталога данных, размеры баз (`*.db` + WAL), свободное место, память процесса, глубина очереди | файловая система; psutil → `/proc/self/status` → `K32GetProcessMemoryInfo` (Windows) → «н/д» |
| `owner_summary(runtime, now_ms, ai=None)` | короткая сводка владельцу на русском | всё перечисленное + сводка новостей, если аналитик подключён |
| `submit_planned(runtime, now_ms, cap=5)` | подаёт задачи плана через `Coordinator.submit` | план |
| `make_handler(runtime)` | обработчик оркестратора `h_director` для агента `ai_management.ai_director` | — |

Правила плана (все в коде, без скрытой логики):

- Только виды из белого списка `SAFE_KINDS = ("calendar", "macro_brief", "news_scan")`, и только если вид уже есть в
  `coordinator.KINDS` и его агенты исполнимы. `market_review` и `trading_research` (личный режим) Директор не подаёт —
  их запускает владелец.
- Приоритеты: 90 — последний запуск вида за сутки упал; 70 — результат старше нормы свежести (calendar 36 ч,
  macro_brief 48 ч, news_scan 36 ч); 60 — успешных запусков ещё не было; 80 — на диске свободно < 10 % (служебная
  задача, нужен оператор); 40 — журнал событий заполнен > 80 % (служебная задача: `EventJournal.prune`).
- Жёсткий предел `MAX_TASKS_PER_DAY = 5`: `cap` больше 5 урезается до 5; с учётом уже поданных за сутки.
- Ключ идемпотентности `director:<вид>:<YYYY-MM-DD>` — не больше одного workflow вида в сутки, даже если упал
  (повтор — на следующий день). Повторная подача возвращает существующий workflow, а не новый.
- У каждой задачи явный бюджет `BUDGETS`: HTTP-запросы к официальным источникам, срок workflow (передаётся как
  `deadline_s`), процессорное время. Служебные задачи (`journal_prune`, `disk_space`) не подаются автоматически.
- Каждая подача записывается в журнал событием `action.recorded` от `ai_management.ai_director`
  (`payload.kind = "director_submit"`); по этим событиям считается суточный предел.

Необязательный пересказ: `owner_summary(..., ai=LimitedAI(...))` вызывает `corp/ai_provider.py` (задача
`summarize_report` из белого списка, проверка ответа, откат на детерминированный текст). По умолчанию не
вызывается. Строки со словами из словаря запретов `ai_provider.FORBIDDEN` из сводки удаляются.

## News Analyst (`corp/news.py`)

Цикл: разрешённые ленты (по одному запросу на ленту, через `Fetcher`: Source Policy, хосты, суточные лимиты) →
разбор RSS 2.0/Atom стандартной библиотекой → нормализация ссылок (относительные и `http://` ссылки EIA → `https://`,
двойной `//` в ссылках ЕЦБ) → запись с чужим хостом отбрасывается → дедупликация по ссылке (или guid) →
классификация по таблице правил → `NewsStore` (SQLite `news.db` в `CORP_DATA_DIR`, в тестах — в памяти).

Время: `published_ms` — как сообщила лента (если дата испорчена или без часового пояса — `None`, не угадывается);
`known_ms` — время получения ленты, когда система впервые увидела запись (повторная загрузка его не меняет).
Тексты документов не загружаются — только заголовок, дата, категория и ссылка.

Классификация (`classify`): таблица `RULES` (id, класс, ключевые слова, классы активов, уровень). Классы:
денежно-кредитная политика, инфляция и рынок труда, энергетика, регулирование и надзор, госдолг и казначейство,
прочее. Классы активов: crypto, metals, energy, equities, fx, rates. Ключевые слова сопоставляются с начала слова
(«finalizes» не срабатывает на «fine»). Уровень «потенциальной значимости» low/medium/high — максимальный уровень
сработавших правил; модификаторы `mod.speech`/`mod.blog` и речи ЕЦБ (`/press/key/` в адресе) понижают уровень на
ступень. Балл 0–100 = база уровня + 8 за каждое дополнительное правило + 10 при затронутых crypto. В результате
записаны `rule`, `rules_fired`, `matched`, `modifiers`. Формулировки — только наблюдения; это не прогноз цен и не
рекомендация.

BLS: календарь публикаций уже собирает `corp/collectors/bls.py` (workflow `calendar`). News Analyst читает его из
`MacroStore` (ближайшие 7 дней) и только по флагу `refresh_bls_calendar` обновляет его тем же сборщиком (1 запрос).

`make_handler(runtime)` → `h_news(ctx)` для агента `intelligence.news_analyst`; `analyst_for(runtime)` создаёт
аналитика один раз (атрибут `runtime.news`); `digest(store, now_ms, ...)` — сводка для Директора и отчёта
владельцу. Записи уровня high дают событие `data.changed` (`payload.kind = "news"`).

## Источники (проверка с этого ПК 2026-12-08, User-Agent «CryptoPilot-research/0.7 (public statistics reader)»)

| Лента | Адрес | HTTP | Ключ / статус | Условия |
|---|---|---|---|---|
| ФРС, все пресс-релизы | https://www.federalreserve.gov/feeds/press_all.xml | 200, RSS 2.0, 20 записей | `fed_board` / approved (запись уже была) | https://www.federalreserve.gov/disclaimer.htm — общественное достояние, ссылка на Board |
| EIA, пресс-релизы | https://www.eia.gov/rss/press_rss.xml | 200, RSS (ISO-8859-1), 13 записей | `eia_press` / approved | https://www.eia.gov/about/copyrights_reuse.php — общественное достояние; ссылка на EIA с датой публикации; логотип не использовать |
| EIA, Today in Energy | https://www.eia.gov/rss/todayinenergy.xml | 200, RSS, 16 записей | `eia_press` / approved | то же |
| EIA, This Week in Petroleum | https://www.eia.gov/petroleum/weekly/includes/week_in_petroleum_rss.xml | 200, но даты «###», последняя запись 2025-10-29 | не используется | то же |
| ЕЦБ, пресс-лента | https://www.ecb.europa.eu/rss/press.html | 200, RSS 2.0, 15 записей | `ecb_press` / approved | https://www.ecb.europa.eu/services/using-our-site/disclaimer/html/index.en.html — свободное использование при точном воспроизведении и ссылке на ЕЦБ; изменения помечать; авторские документы не перепечатывать |
| Минфин США, пресс-релизы | /news/press-releases/feed, /rss/press-releases | 404 и 404; страница релизов 200, но RSS-ссылки нет — только подписка по e-mail (GovDelivery) | `treasury_press` / unavailable | https://home.treasury.gov/subfooter/site-policies-and-notices |
| CFTC, пресс-релизы | https://www.cftc.gov/RSS/RSSGP/rssgp.xml | ошибка DNS (getaddrinfo failed), условия прочитать не удалось | `cftc` / unconfirmed (запись уже была) | — |
| SEC, пресс-релизы | https://www.sec.gov/news/pressreleases.rss | не запрашивался | `sec` / requires_owner_action (запись уже была) | SEC требует контакт в User-Agent; контакт владельца не передаётся |
| BLS, календарь | https://www.bls.gov/schedule/news_release/bls.ics | через существующий сборщик | `bls` / approved | https://www.bls.gov/opub/copyright-information.htm |

Лимиты новых записей: `eia_press` — 12 запросов в сутки (один прогон аналитика = 2), `ecb_press` — 6 в сутки
(прогон = 1), пауза ≥ 2 с; `fed_board` — общий лимит 100 в сутки. Ключи `eia_press`/`treasury_press` отделены от
`eia`/`treasury` (их используют сборщики рядов: цены EIA, кривая доходности Минфина) — у каждой записи свой
суточный счётчик. Тест `test_source_keys_unique_in_file` ловит дубль ключа в `SOURCES` (дубль молча перезаписал
бы запись словаря).

## Ограничения

- Классификация по ключевым словам заголовка: заголовок без ключевых слов получает класс по источнику с уровнем
  low; тексты документов не читаются, смысл человеком не проверяется.
- Уровень «потенциального влияния» — оценка значимости по таблице, а не измерение реакции рынка; прогнозов цен нет.
- Минфин США, CFTC и SEC не опрашиваются (нет RSS / сайт недоступен / нужен контакт владельца).
- Директор видит только то, что записано в истории задач и журнале; повтор упавшего вида — не раньше следующих суток.
- Память процесса без psutil измеряется только на Linux (`/proc`) и Windows (WinAPI); иначе «н/д».
- Обе роли пока не подключены в `corp/runtime.py`/`corp/registry.py`/`corp/agent_audit.py` — это делает интегратор
  (инструкции — в отчёте задачи); до этого оркестратор не может поставить им задачу.
