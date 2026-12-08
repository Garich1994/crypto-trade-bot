"""Совет управляющих ФРС: календарь FOMC и официальные публикации по денежно-кредитной политике.

Календарь FOMC 2026 переписан 2026-12-07 со страницы
https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm (дословно: Jan 27-28, Mar 17-18*, Apr 28-29,
Jun 16-17*, Jul 28-29, Sep 15-16*, Oct 27-28, Dec 8-9*; * — с Summary of Economic Projections).
Время заявления по итогам заседания на странице календаря не указано, поэтому событие хранится как ДАТА второго дня
(`time_basis = "date_only"`). Даты 2027 года взяты из пересказа страницы и в календарь не загружаются.

Публикации — официальная RSS-лента Совета `press_monetary.xml` (общественное достояние, ссылка на Board).
"""
from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

CALENDAR_URL = "https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm"
PRESS_MONETARY = "https://www.federalreserve.gov/feeds/press_monetary.xml"
READ_ON = "2026-12-07"
FOMC_2026 = (("01-27", "01-28", False), ("03-17", "03-18", True), ("04-28", "04-29", False),
             ("06-16", "06-17", True), ("07-28", "07-29", False), ("09-15", "09-16", True),
             ("10-27", "10-28", False), ("12-08", "12-09", True))


def load_calendar(store, *, known_by_ms: int | None = None) -> dict:
    """Загрузить календарь FOMC 2026 (данные, прочитанные вручную 2026-12-07, с указанием происхождения)."""
    kb = known_by_ms if known_by_ms is not None else int(datetime(2026, 12, 7, tzinfo=timezone.utc).timestamp() * 1000)
    added = 0
    for d1, d2, sep in FOMC_2026:
        day = datetime.strptime(f"2026-{d2}", "%Y-%m-%d").replace(tzinfo=timezone.utc)
        title = f"FOMC meeting 2026-{d1}..{d2}" + (" (SEP)" if sep else "")
        added += store.add_event(key=f"fed_board:fomc:2026-{d2}", source="fed_board", kind="fomc_meeting",
                                 title=title, scheduled_ms=int(day.timestamp() * 1000), time_basis="date_only",
                                 url=CALENDAR_URL, known_by_ms=kb)
    return {"source": "fed_board", "url": CALENDAR_URL, "read_on": READ_ON, "meetings": len(FOMC_2026),
            "new": added, "time_basis": "date_only"}


def parse_rss(raw: bytes) -> list[dict]:
    root = ET.fromstring(raw.lstrip(b"\xef\xbb\xbf"))
    out = []
    for it in root.iter("item"):
        title = (it.findtext("title") or "").strip()
        link = (it.findtext("link") or "").strip()
        pub = it.findtext("pubDate")
        cat = (it.findtext("category") or "").strip()
        try:
            ts = int(parsedate_to_datetime(pub).astimezone(timezone.utc).timestamp() * 1000) if pub else None
        except (TypeError, ValueError):
            ts = None
        if title and link.startswith("https://www.federalreserve.gov/"):
            out.append({"title": re.sub(r"\s+", " ", title), "url": link, "published_ms": ts, "category": cat})
    return out


def collect_press(fetcher, url: str = PRESS_MONETARY) -> dict:
    resp = fetcher.fetch("fed_board", url)
    items = parse_rss(resp["body"])
    return {"source": "fed_board", "url": url, "fetched_ms": resp["fetched_ms"], "items": items,
            "attribution": "Source: Board of Governors of the Federal Reserve System"}
