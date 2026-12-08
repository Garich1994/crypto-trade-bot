"""Фикстуры Phase 07: ответы официальных источников в их реальном формате (без сети).

Значения — образец структуры, а не реальные публикации: тесты проверяют механику, а не экономику.
Реальный прогон с настоящими данными — scripts/corp_run.py (результат в docs/PHASE07_REPORT_RUN.md).
"""
from __future__ import annotations

import json
import urllib.error
from datetime import datetime, timezone

T_FETCH = datetime(2026, 12, 7, 21, 0, tzinfo=timezone.utc).timestamp()


def bls_body(bump: float = 0.0) -> bytes:
    series = []
    for sid, base, step in (("CUUR0000SA0", 310.0, 0.8), ("CUSR0000SA0", 311.0, 0.8),
                            ("CUUR0000SA0L1E", 320.0, 0.6), ("LNS14000000", 4.1, 0.0)):
        data = []
        for year in (2024, 2025, 2026):
            for m in range(12, 0, -1):
                if year == 2026 and m > (11 if sid == "LNS14000000" else 10):
                    continue
                k = (year - 2024) * 12 + m
                if year == 2025 and m == 10:
                    data.append({"year": str(year), "period": f"M{m:02d}", "periodName": "October", "value": "-",
                                 "footnotes": [{"code": "X", "text": "Data unavailable due to the 2025 lapse in "
                                                                     "appropriations"}]})
                    continue
                v = base + step * k + (bump if (year, m) == (2026, 10) else 0.0)
                notes = [{"code": "P", "text": "preliminary"}] if (year, m) == (2026, 10) else [{}]
                data.append({"year": str(year), "period": f"M{m:02d}", "periodName": "", "value": f"{v:.3f}",
                             "footnotes": notes})
        series.append({"seriesID": sid, "data": data})
    return json.dumps({"status": "REQUEST_SUCCEEDED", "responseTime": 50, "message": [],
                       "Results": {"series": series}}).encode()


BLS_ICS = (b"BEGIN:VCALENDAR\r\nBEGIN:VEVENT\r\nSUMMARY:Consumer Price Index for November 2026\r\n"
           b"DTSTART;TZID=US-Eastern:20261210T083000\r\nEND:VEVENT\r\nBEGIN:VEVENT\r\n"
           b"SUMMARY:Employment Situation for December 2026\r\nDTSTART;TZID=US-Eastern:20270108T083000\r\n"
           b"END:VEVENT\r\nBEGIN:VEVENT\r\nSUMMARY:Other release\r\nDTSTART;TZID=US-Eastern:20261211T100000\r\n"
           b"END:VEVENT\r\nEND:VCALENDAR\r\n")
NYFED = json.dumps({"refRates": [
    {"effectiveDate": "2026-12-04", "type": "EFFR", "percentRate": 3.89, "targetRateFrom": 3.75, "targetRateTo": 4.0,
     "revisionIndicator": ""},
    {"effectiveDate": "2026-12-03", "type": "EFFR", "percentRate": 3.88, "targetRateFrom": 3.75, "targetRateTo": 4.0,
     "revisionIndicator": ""}]}).encode()
EUROSTAT = json.dumps({"version": "2.0", "class": "dataset", "label": "HICP - ECOICOP ver.2", "updated":
                       "2026-12-01T11:00:00+0100", "value": {"0": 2.1, "1": 2.0, "2": None, "3": 2.2},
                       "id": ["freq", "unit", "coicop18", "geo", "time"], "size": [1, 1, 1, 1, 4],
                       "dimension": {"time": {"category": {"index": {"2026-08": 0, "2026-09": 1, "2026-10": 2,
                                                                     "2026-11": 3}}}}}).encode()
FED_RSS = (b'\xef\xbb\xbf<?xml version="1.0" encoding="utf-8" ?><rss version="2.0"><channel><title>FRB</title>'
           b'<item><title>Federal Reserve issues FOMC statement</title>'
           b'<link>https://www.federalreserve.gov/newsevents/pressreleases/monetary20261028a.htm</link>'
           b'<pubDate>Wed, 28 Oct 2026 18:00:00 GMT</pubDate><category>Monetary Policy</category></item>'
           b'<item><title>Agencies issue statement on crypto-asset safekeeping by banks</title>'
           b'<link>https://www.federalreserve.gov/newsevents/pressreleases/bcreg20261120a.htm</link>'
           b'<pubDate>Fri, 20 Nov 2026 15:00:00 GMT</pubDate><category>Banking and Consumer Regulatory Policy</category>'
           b'</item></channel></rss>')


class FakeNet:
    """Подменяет сетевой вызов Fetcher: отвечает по URL, записывает все запросы, умеет имитировать сбои."""

    def __init__(self, *, fail: dict | None = None, bls_bump: float = 0.0):
        self.calls: list[str] = []
        self.fail = dict(fail or {})        # подстрока URL → список кодов ошибок по очереди (None = сеть)
        self.bls_bump = bls_bump

    def __call__(self, req, timeout):
        url = req.full_url
        self.calls.append(url)
        for key, codes in self.fail.items():
            if key in url and codes:
                code = codes.pop(0)
                if code is None:
                    raise urllib.error.URLError("сеть недоступна")
                raise urllib.error.HTTPError(url, code, "err", {}, None)
        if "api.bls.gov" in url:
            return 200, {}, bls_body(self.bls_bump)
        if url.endswith("bls.ics"):
            return 200, {}, BLS_ICS
        if "newyorkfed" in url:
            return 200, {}, NYFED
        if "eurostat" in url:
            return 200, {}, EUROSTAT
        if "federalreserve.gov/feeds" in url:
            return 200, {}, FED_RSS
        raise AssertionError(f"запрос к неожиданному адресу {url}")


class Clock:
    def __init__(self, t: float = T_FETCH):
        self.t = t

    def __call__(self) -> float:
        return self.t

    def advance(self, s: float) -> None:
        self.t += s
