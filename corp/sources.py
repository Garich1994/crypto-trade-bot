"""Source Policy официальных макро- и регуляторных источников (Phase 07).

Статус и права записаны по условиям, прочитанным 2026-12-07 (цитаты и ссылки — docs/PHASE07_SOURCES.md).
Сетевой запрос возможен только к источнику со статусом `approved`, только к его хостам и только в пределах
лимитов. Источник со статусом `unconfirmed`/`unavailable`/`requires_owner_action` не запрашивается вовсе.
"""
from __future__ import annotations

from dataclasses import dataclass

USES = ("collect", "store", "research", "display")


@dataclass(frozen=True)
class OfficialSource:
    key: str
    name: str
    status: str                  # approved | unconfirmed | unavailable | requires_owner_action
    uses: tuple
    hosts: tuple
    attribution: str
    terms: tuple
    limits: dict
    note: str = ""


SOURCES: dict[str, OfficialSource] = {s.key: s for s in (
    OfficialSource(
        "bls", "U.S. Bureau of Labor Statistics", "approved", USES, ("https://api.bls.gov", "https://www.bls.gov"),
        "Source: U.S. Bureau of Labor Statistics", ("https://www.bls.gov/opub/copyright-information.htm",
                                                    "https://www.bls.gov/bls/api_features.htm"),
        {"requests_per_day": 25, "series_per_request": 25, "years_per_request": 10},
        "общественное достояние; эмблему BLS не использовать; API v1 без регистрации. Дата публикации в ответе "
        "API нет — история первоначальных публикаций не восстанавливается."),
    OfficialSource(
        "nyfed", "Federal Reserve Bank of New York (Markets Data API)", "approved", USES,
        ("https://markets.newyorkfed.org",),
        "Content from the New York Fed subject to the Terms of Use at newyorkfed.org",
        ("https://www.newyorkfed.org/privacy/termsofuse",),
        {"requests_per_day": 200, "min_interval_s": 2},
        "неисключительная лицензия с указанием источника; NY Fed не аффилирован с продуктом; для эталонных ставок "
        "обязательна ссылка на страницу ставки."),
    OfficialSource(
        "fed_board", "Board of Governors of the Federal Reserve System", "approved", USES,
        ("https://www.federalreserve.gov",), "Source: Board of Governors of the Federal Reserve System",
        ("https://www.federalreserve.gov/disclaimer.htm",), {"requests_per_day": 100, "min_interval_s": 2},
        "общественное достояние, ссылка на Board; печати и логотипы не использовать."),
    OfficialSource(
        "eurostat", "Eurostat", "approved", USES, ("https://ec.europa.eu",),
        "Source: Eurostat, doi:10.2908/PRC_HICP_MINR", ("https://ec.europa.eu/eurostat/about-us/policies/copyright",),
        {"requests_per_day": 100, "min_interval_s": 2},
        "повторное использование, в том числе коммерческое, с указанием источника; данные третьих стран (например, "
        "США) под это правило не подпадают — используются только агрегаты ЕС/еврозоны."),
    OfficialSource(
        "ecb", "European Central Bank Data Portal", "unavailable", (), ("https://data-api.ecb.europa.eu",),
        "Source: ECB", ("https://www.ecb.europa.eu/home/disclaimer/html/index.en.html",), {},
        "условия прочитаны только в пересказе; API 2026-12-07 отвечал 503/тайм-аут — не используется. "
        "2026-12-08: условия перечитаны, курсы EXR собираются через отдельный ключ ecb_data."),
    OfficialSource(
        "sec", "U.S. Securities and Exchange Commission", "requires_owner_action", (), ("https://www.sec.gov",),
        "Source: U.S. SEC", ("https://www.sec.gov/about/privacy-information#security",),
        {"requests_per_second": 10},
        "SEC требует заголовок User-Agent с контактом владельца. Контакт владельца без его согласия не "
        "передаётся, поэтому лента не запрашивается. 2026-12-10: один запрос company_tickers.json с User-Agent "
        "без контакта («CryptoPilot-Research/0.1») — 403 (Akamai, «Request Rate Threshold Exceeded») с первого "
        "запроса; повторов и обходов нет (docs/FUNDAMENTAL_FACTORS.md)."),
    OfficialSource("cftc", "Commodity Futures Trading Commission", "unconfirmed", (), ("https://www.cftc.gov",),
                   "Source: CFTC", (), {}, "условия не проверены (сайт не открылся 2026-12-07)."),
    OfficialSource("esma", "European Securities and Markets Authority", "unconfirmed", (), ("https://www.esma.europa.eu",),
                   "Source: ESMA", ("https://www.esma.europa.eu/legal-notice",), {},
                   "воспроизведение с указанием источника разрешено, но подтверждённой RSS-ленты нет (404)."),
    # --- News Analyst (corp/news.py): официальные ленты пресс-релизов, проверены с этого ПК 2026-12-08 ---
    OfficialSource(
        "eia_press", "U.S. Energy Information Administration (press RSS)", "approved", USES, ("https://www.eia.gov",),
        "Source: U.S. Energy Information Administration", ("https://www.eia.gov/about/copyrights_reuse.php",),
        {"requests_per_day": 12, "min_interval_s": 2},
        "общественное достояние; при воспроизведении — ссылка на EIA с датой публикации; логотип EIA не "
        "использовать. Ленты: press_rss.xml и todayinenergy.xml (200, 2026-12-08). Лента This Week in Petroleum "
        "не используется: даты в ней испорчены («###»), последняя запись 2025-10-29."),
    OfficialSource(
        "ecb_press", "European Central Bank (press RSS)", "approved", USES, ("https://www.ecb.europa.eu",),
        "Source: European Central Bank", ("https://www.ecb.europa.eu/services/using-our-site/disclaimer/html/"
                                          "index.en.html",),
        {"requests_per_day": 6, "min_interval_s": 2},
        "свободное использование при точном воспроизведении и ссылке на ЕЦБ; изменения помечаются явно; авторские "
        "документы (Working/Occasional Papers) не перепечатываются — хранятся только заголовок, дата и ссылка. "
        "Лента rss/press.html (200, 2026-12-08)."),
    OfficialSource(
        "treasury_press", "U.S. Department of the Treasury (press releases)", "unavailable", (),
        ("https://home.treasury.gov",), "Source: U.S. Department of the Treasury",
        ("https://home.treasury.gov/subfooter/site-policies-and-notices",), {},
        "официальной RSS-ленты пресс-релизов не найдено (2026-12-08: /news/press-releases/feed и "
        "/rss/press-releases — 404); есть только подписка по e-mail (GovDelivery), а адрес владельца не "
        "передаётся. Страницы HTML не разбираются — не запрашивается."),
    # --- Multi-asset (corp/instruments.py, corp/collectors/{treasury,h10,eia,worldbank,ecb,fred}.py), 2026-12-08 ---
    # H.10 (курсы и индекс доллара) идёт через существующий ключ fed_board: тот же хост и те же условия.
    OfficialSource(
        "treasury", "U.S. Department of the Treasury (Daily Treasury Par Yield Curve Rates, CSV)", "approved", USES,
        ("https://home.treasury.gov",), "Source: U.S. Department of the Treasury",
        ("https://catalog.data.gov/dataset/interest-rate-statistics-daily-treasury-yield-curve-rates",
         "https://home.treasury.gov/policy-issues/financing-the-government/interest-rate-statistics"),
        {"requests_per_day": 20, "min_interval_s": 2},
        "работа федерального правительства США; карточка набора на data.gov — лицензия CC0 (Office of Debt "
        "Management). Кривые — по индикативным котировкам закрытия, которые NY Fed собирает около 15:30 ET; время "
        "размещения файла не сообщается. Только CSV-выгрузка (2 запроса за сбор), HTML не разбирается."),
    OfficialSource(
        "eia", "U.S. Energy Information Administration (daily spot prices, hist_xls)", "approved", USES,
        ("https://www.eia.gov",), "Source: U.S. Energy Information Administration",
        ("https://www.eia.gov/about/copyrights_reuse.php",), {"requests_per_day": 12, "min_interval_s": 2},
        "«U.S. government publications are in the public domain»; атрибуция с датой выпуска. Файлы RWTCd.xls, "
        "RBRTEd.xls, RNGWHHDd.xls (3 запроса за сбор); выпуск еженедельный (Release Date в листе Contents). "
        "API v2 требует регистрационный ключ — не используется. Первичный поставщик котировок в файле не указан."),
    OfficialSource(
        "worldbank", "World Bank Commodity Markets (Pink Sheet, monthly prices)", "approved", USES,
        ("https://www.worldbank.org", "https://thedocs.worldbank.org"),
        "Source: World Bank, Commodity Price Data (The Pink Sheet), CC BY 4.0",
        ("https://datacatalog.worldbank.org/public-licenses#cc-by",
         "https://www.worldbank.org/en/about/legal/terms-of-use-for-datasets",
         "https://data.worldbank.org/summary-terms-of-use"),
        {"requests_per_day": 6, "min_interval_s": 3},
        "CC BY 4.0 — лицензия по умолчанию для наборов, созданных самим Всемирным банком: копирование и "
        "распространение с указанием источника и отметкой изменений; без намёка на одобрение ВБ. Отдельной "
        "маркировки лицензии в файле нет, часть цен может исходить от третьих лиц — только личное исследование. "
        "Ссылка на файл меняется ежемесячно и берётся со страницы commodity-markets (2 запроса за сбор)."),
    OfficialSource(
        "ecb_data", "European Central Bank Data Portal (euro foreign exchange reference rates, EXR)", "approved",
        USES, ("https://data-api.ecb.europa.eu",), "Source: ECB statistics",
        ("https://www.ecb.europa.eu/stats/ecb_statistics/governance_and_quality_framework/html/usage_policy.en.html",
         "https://www.ecb.europa.eu/home/disclaimer/html/index.en.html",
         "https://www.ecb.europa.eu/stats/policy_and_exchange_rates/euro_reference_exchange_rates/html/index.en.html"),
        {"requests_per_day": 20, "min_interval_s": 2},
        "условия прочитаны 2026-12-08: статистика ESCB повторно используется бесплатно при указании источника, "
        "данные и метаданные не изменяются (производные расчёты помечаются как наши); курсы публикуются «for "
        "information purposes only», для сделок ЕЦБ их не рекомендует. API отвечает 200 (2026-12-08), 1 запрос "
        "за сбор. Запись `ecb` (регулятор) не меняется."),
    OfficialSource(
        "fred", "FRED, Federal Reserve Bank of St. Louis", "unavailable", (),
        ("https://fred.stlouisfed.org", "https://api.stlouisfed.org"), "Source: FRED, Federal Reserve Bank of St. Louis",
        ("https://fred.stlouisfed.org/legal/",), {},
        "с этого ПК fredgraph.csv отвечает, но с production-VPS — тайм-аут (ограничение для IP дата-центров); "
        "обход (прокси, VPN, зеркала, другие хосты) запрещён. Условия FRED запрещают скрейпинг и автоматическое "
        "извлечение, коммерческое использование — только с согласия; API требует ключ (регистрации нет). "
        "Сервером не запрашивается; допустим только ручной импорт CSV владельцем на локальной машине "
        "(corp/collectors/fred.py: import_local_csv)."),
)}


class SourceDenied(Exception):
    pass


def allowed(key: str, use: str, url: str | None = None) -> bool:
    s = SOURCES.get(key)
    if s is None or s.status != "approved" or use not in s.uses:
        return False
    if url is not None and not any(url == h or url.startswith(h + "/") for h in s.hosts):
        return False
    return True


def check(key: str, use: str, url: str | None = None) -> OfficialSource:
    if not allowed(key, use, url):
        s = SOURCES.get(key)
        raise SourceDenied(f"{key}: {use} не разрешён ({s.status if s else 'источник не описан'})")
    return SOURCES[key]


def status_table() -> list[dict]:
    return [{"key": s.key, "name": s.name, "status": s.status, "uses": list(s.uses), "attribution": s.attribution,
             "terms": list(s.terms), "limits": s.limits, "note": s.note} for s in SOURCES.values()]
