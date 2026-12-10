"""Подменный Alpaca для теневого отдела: часы, календарь биржи, дневные свечи IEX, средства paper-счёта.

Без сети и без ключей. Любой запрос кроме GET (заявка, отмена, изменение) — AssertionError и запись в ``writes``:
так тесты доказывают, что теневой отдел ничего не отправляет. Цены — выдуманные числа для теста.
"""
from __future__ import annotations

import calendar
from datetime import date, timedelta
from urllib.parse import urlparse

from brokers.alpaca.http import AlpacaHTTP, RateLimiter

HOLIDAYS = {"2026-11-26", "2026-12-25", "2027-01-01"}
BASE_PX = {"SPY": (725.0, 725.0), "TLT": (90.0, 90.0), "GLD": (380.0, 380.0), "QQQ": (610.0, 610.0),
           "IWM": (240.0, 240.0), "EFA": (95.0, 95.0), "IEF": (96.0, 96.0), "VNQ": (92.0, 92.0), "BIL": (91.5, 91.5)}


def sessions(start: str, end: str) -> list[str]:
    d, e, out = date.fromisoformat(start), date.fromisoformat(end), []
    while d <= e:
        if d.weekday() < 5 and d.isoformat() not in HOLIDAYS:
            out.append(d.isoformat())
        d += timedelta(days=1)
    return out


def at(day: str, hh: int, mm: int = 0) -> float:
    """UTC-время (секунды) для даты и часа UTC. Зима (EST): открытие 14:30Z, закрытие 21:00Z."""
    y, m, d = (int(x) for x in day.split("-"))
    return float(calendar.timegm((y, m, d, hh, mm, 0)))


class FakeMarket:
    def __init__(self, days: list[str], *, equity: str = "100000"):
        self.days = days
        self.now = at(days[0], 22, 30)
        self.px: dict[str, dict[str, tuple[float, float]]] = {}     # символ → день → (открытие, закрытие)
        self.missing: set[tuple[str, str]] = set()                    # (символ, день) без свечи
        self.equity = equity
        self.actions: list[dict] = []                                 # корпоративные действия (дивиденды, сплиты)
        self.adj: dict[str, float] = {}                               # символ → множитель поправленной цены
        self.calls: list[tuple[str, str]] = []
        self.writes: list[tuple[str, str]] = []

    def clock(self) -> float:
        return self.now

    def set_px(self, sym: str, day: str, o: float, c: float | None = None) -> None:
        self.px.setdefault(sym, {})[day] = (o, c if c is not None else o)

    def oc(self, sym: str, day: str) -> tuple[float, float]:
        ser = self.px.get(sym) or {}
        prior = [d for d in ser if d <= day]
        return ser[max(prior)] if prior else BASE_PX[sym]

    def http(self) -> AlpacaHTTP:
        return AlpacaHTTP("test-key", "test-secret", transport=self, limiter=RateLimiter(10**6))

    def __call__(self, method, url, *, headers, params=None, body=None, timeout=15.0):
        assert headers.get("APCA-API-KEY-ID") and headers.get("APCA-API-SECRET-KEY")
        self.calls.append((method, url))
        if method != "GET" or body is not None:
            self.writes.append((method, url))
            raise AssertionError(f"теневой отдел не должен писать: {method} {url}")
        u = urlparse(url)
        p, params = u.path, params or {}
        if u.hostname == "data.alpaca.markets" and p == "/v2/stocks/bars":
            assert params.get("feed") == "iex" and params.get("timeframe") == "1Day"
            syms = params["symbols"].split(",")
            lo, hi = params["start"][:10], params["end"][:10]
            def rows(sym):
                out = []
                for d in self.days:
                    if lo <= d <= hi and at(d, 14, 30) <= self.now and (sym, d) not in self.missing:
                        o, c = self.oc(sym, d)
                        if params.get("adjustment") == "all":
                            f = self.adj.get(sym, 1.0)
                            o, c = o * f, c * f
                        out.append({"t": f"{d}T05:00:00Z", "o": o, "h": max(o, c), "l": min(o, c), "c": c,
                                    "v": 1000, "n": 10, "vw": (o + c) / 2})
                return out
            if params.get("page_token") is None and len(syms) > 1:          # первая страница — один символ
                return 200, {"bars": {syms[0]: rows(syms[0])}, "next_page_token": "p2"}
            rest = syms[1:] if params.get("page_token") else syms
            return 200, {"bars": {s: rows(s) for s in rest}, "next_page_token": None}
        if u.hostname == "data.alpaca.markets" and p == "/v1/corporate-actions":
            syms = set(params["symbols"].split(","))
            ca: dict = {}
            for x in self.actions:
                if x["symbol"] in syms and params["start"] <= x["ex_date"] <= params["end"]:
                    ca.setdefault(x["type"], []).append({k: v for k, v in x.items() if k != "type"})
            return 200, {"corporate_actions": ca, "next_page_token": None}
        assert u.hostname == "paper-api.alpaca.markets", url
        if p == "/v2/calendar":
            return 200, [{"date": d, "open": "09:30", "close": "16:00", "session_open": "0400",
                          "session_close": "2000"} for d in self.days if params["start"] <= d <= params["end"]]
        if p == "/v2/clock":
            return 200, {"is_open": False, "timestamp": "2026-12-01T22:30:00Z"}
        if p == "/v2/account":
            return 200, {"id": "acc-uuid-123", "account_number": "PA0000000", "status": "ACTIVE", "currency": "USD",
                         "equity": self.equity, "cash": self.equity, "last_equity": self.equity}
        return 404, {"message": f"no route {method} {p}"}
