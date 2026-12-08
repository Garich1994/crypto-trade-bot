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
        "условия прочитаны только в пересказе; API 2026-12-07 отвечал 503/тайм-аут — не используется."),
    OfficialSource(
        "sec", "U.S. Securities and Exchange Commission", "requires_owner_action", (), ("https://www.sec.gov",),
        "Source: U.S. SEC", ("https://www.sec.gov/about/privacy-information#security",),
        {"requests_per_second": 10},
        "SEC требует заголовок User-Agent с контактом владельца. Контакт владельца без его согласия не "
        "передаётся, поэтому лента не запрашивается."),
    OfficialSource("cftc", "Commodity Futures Trading Commission", "unconfirmed", (), ("https://www.cftc.gov",),
                   "Source: CFTC", (), {}, "условия не проверены (сайт не открылся 2026-12-07)."),
    OfficialSource("esma", "European Securities and Markets Authority", "unconfirmed", (), ("https://www.esma.europa.eu",),
                   "Source: ESMA", ("https://www.esma.europa.eu/legal-notice",), {},
                   "воспроизведение с указанием источника разрешено, но подтверждённой RSS-ленты нет (404)."),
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
