"""Подменный Alpaca для CORE Paper: paper-api (счёт, часы, календарь, позиции, заявки, спецификации) и data-api
(снимки котировок, дневные свечи IEX). Без сети и без ключей; цены — выдуманные числа для теста.

``readonly=True`` — любой запрос кроме GET вызывает AssertionError и попадает в ``writes``: так тесты доказывают, что
расчётная часть (dry-run) ничего не отправляет. Заявки исполняются по середине котировки в режиме ``fill_mode``:
``full`` (сразу), ``partial`` (часть ``partial_ratio``), ``none`` (остаётся открытой).
"""
from __future__ import annotations

import itertools
from datetime import datetime, timezone
from urllib.parse import urlparse

from brokers.alpaca.http import AlpacaHTTP, AlpacaNetworkError, RateLimiter
from tests.fake_alpaca_market import at, sessions

PX = {"SPY": 700.0, "TLT": 90.0, "GLD": 350.0, "QQQ": 650.0, "IWM": 250.0, "EFA": 100.0, "AAPL": 200.0}
OPEN = ("new", "accepted", "pending_new", "partially_filled")


def _rfc(t: float) -> str:
    return datetime.fromtimestamp(t, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


class FakeCore:
    def __init__(self, *, day: str = "2026-12-01", hh: int = 15, mm: int = 30, readonly: bool = False):
        self.days = sessions("2026-09-01", "2027-02-26")
        self.now = at(day, hh, mm)                    # 15:30 UTC = 10:30 по Нью-Йорку (зимнее время)
        self.readonly = readonly
        self.is_open = True
        self.px = dict(PX)
        self.half_spread = 0.01
        self.quote_age_s = 2.0
        self.acc_id = "acc-core-uuid-1"
        self.cash = 100_000.0
        self.assets = {s: {"symbol": s, "class": "us_equity", "status": "active", "tradable": True,
                           "fractionable": True} for s in PX}
        self.positions: dict[str, float] = {}
        self.orders: dict[str, dict] = {}
        self.fill_mode = "full"
        self.partial_ratio = 0.5
        self.drop_reply = False
        self.reject_status: int | None = None
        self.calls: list[tuple[str, str]] = []
        self.writes: list[tuple[str, str]] = []
        self.posts: list[dict] = []
        self._ids = itertools.count(1)

    # ------------------------------------------------------------------ управление сценарием
    def clock(self) -> float:
        return self.now

    def http(self) -> AlpacaHTTP:
        return AlpacaHTTP("test-key", "test-secret", transport=self, limiter=RateLimiter(10**6))

    def goto(self, day: str, hh: int = 15, mm: int = 30) -> None:
        self.now = at(day, hh, mm)

    def by_coid(self, coid: str) -> dict | None:
        return next((o for o in self.orders.values() if o["client_order_id"] == coid), None)

    def fill(self, o: dict, cum: float) -> None:
        prev = float(o["filled_qty"])
        delta = cum - prev
        px = self.px[o["symbol"]]
        o.update(filled_qty=f"{cum:.6f}".rstrip("0").rstrip("."), filled_avg_price=str(px),
                 status="filled" if cum >= float(o["qty"]) - 1e-9 else "partially_filled")
        sign = 1 if o["side"] == "buy" else -1
        self.positions[o["symbol"]] = round(self.positions.get(o["symbol"], 0.0) + sign * delta, 9)
        if abs(self.positions[o["symbol"]]) < 1e-9:
            self.positions.pop(o["symbol"])
        self.cash -= sign * delta * px

    def expire(self, coid: str) -> None:
        self.by_coid(coid)["status"] = "expired"

    def add_foreign_order(self, symbol: str = "SPY", coid: str = "cp-satellite-1") -> dict:
        o = {"id": f"o{next(self._ids)}", "client_order_id": coid, "symbol": symbol, "side": "buy", "qty": "1",
             "type": "market", "status": "new", "filled_qty": "0", "filled_avg_price": None}
        self.orders[o["id"]] = o
        return o

    # ------------------------------------------------------------------ транспорт
    def _ny(self) -> str:
        return datetime.fromtimestamp(self.now - 5 * 3600, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S") + "-05:00"

    def __call__(self, method, url, *, headers, params=None, body=None, timeout=15.0):
        assert headers.get("APCA-API-KEY-ID") and headers.get("APCA-API-SECRET-KEY")
        self.calls.append((method, url))
        if method != "GET" or body is not None:
            self.writes.append((method, url))
            if self.readonly:
                raise AssertionError(f"расчётная часть не должна писать: {method} {url}")
        u = urlparse(url)
        p, params = u.path, params or {}
        if u.hostname == "data.alpaca.markets":
            assert params.get("feed") == "iex", "feed=iex обязателен"
            syms = params["symbols"].split(",")
            if p == "/v2/stocks/snapshots":
                qt = _rfc(self.now - self.quote_age_s)
                return 200, {s: {"latestQuote": {"bp": self.px[s] - self.half_spread, "ap": self.px[s] + self.half_spread,
                                                 "t": qt},
                                 "latestTrade": {"p": self.px[s], "t": qt},
                                 "dailyBar": {"o": self.px[s], "h": self.px[s], "l": self.px[s], "c": self.px[s],
                                              "v": 1000, "t": _rfc(self.now - 3600)}}
                             for s in syms if s in self.px}
            if p == "/v2/stocks/bars":
                lo, hi = params["start"][:10], params["end"][:10]
                rows = lambda s: [{"t": f"{d}T05:00:00Z", "o": self.px[s], "h": self.px[s], "l": self.px[s],  # noqa
                                   "c": self.px[s], "v": 1000, "n": 10, "vw": self.px[s]}
                                  for d in self.days if lo <= d <= hi and at(d, 21, 0) <= self.now]
                return 200, {"bars": {s: rows(s) for s in syms}, "next_page_token": None}
            return 404, {"message": "not found"}
        assert u.hostname == "paper-api.alpaca.markets", f"запрос не на paper: {url}"
        if p == "/v2/account" and method == "GET":
            eq = self.cash + sum(q * self.px[s] for s, q in self.positions.items())
            return 200, {"id": self.acc_id, "account_number": "PA0CORE000", "status": "ACTIVE", "currency": "USD",
                         "cash": str(self.cash), "equity": str(eq), "last_equity": str(eq),
                         "buying_power": str(2 * eq), "trading_blocked": False, "account_blocked": False}
        if p == "/v2/clock":
            today = self._ny()[:10]
            return 200, {"timestamp": self._ny(), "is_open": self.is_open, "next_open": f"{today}T09:30:00-05:00",
                         "next_close": f"{today}T16:00:00-05:00"}
        if p == "/v2/calendar":
            return 200, [{"date": d, "open": "09:30", "close": "16:00"} for d in self.days
                         if params["start"] <= d <= params["end"]]
        if p == "/v2/positions" and method == "GET":
            fq = lambda q: f"{abs(q):.9f}".rstrip("0").rstrip(".")  # noqa: E731 — как у Alpaca: до 9 знаков
            return 200, [{"symbol": s, "qty": ("-" if q < 0 else "") + fq(q), "qty_available": fq(q),
                          "side": "long" if q > 0 else "short",
                          "market_value": str(q * self.px[s])} for s, q in self.positions.items()]
        if p.startswith("/v2/assets/"):
            a = self.assets.get(p.rsplit("/", 1)[1])
            return (200, dict(a)) if a else (404, {"message": "asset not found"})
        if p == "/v2/orders" and method == "GET":
            assert params.get("status") == "open"
            return 200, [dict(o) for o in self.orders.values() if o["status"] in OPEN]
        if p == "/v2/orders:by_client_order_id":
            o = self.by_coid(params["client_order_id"])
            return (200, dict(o)) if o else (404, {"message": "order not found"})
        if p.startswith("/v2/orders/") and method == "GET":
            return 200, dict(self.orders[p.rsplit("/", 1)[1]])
        if p.startswith("/v2/orders/") and method == "DELETE":
            o = self.orders[p.rsplit("/", 1)[1]]
            if o["status"] == "filled":
                return 422, {"message": "order already filled"}
            o["status"] = "canceled"
            return 204, None
        if p == "/v2/orders" and method == "POST":
            self.posts.append(dict(body))
            if self.reject_status:
                return self.reject_status, {"message": "rejected by test"}
            if self.by_coid(body["client_order_id"]):
                return 422, {"message": "client_order_id must be unique"}
            o = {"id": f"o{next(self._ids)}", "client_order_id": body["client_order_id"], "symbol": body["symbol"],
                 "side": body["side"], "qty": body["qty"], "type": body["type"], "limit_price": body.get("limit_price"),
                 "time_in_force": body["time_in_force"], "status": "new", "filled_qty": "0", "filled_avg_price": None}
            self.orders[o["id"]] = o
            q = float(body["qty"])
            if self.fill_mode == "full":
                self.fill(o, q)
            elif self.fill_mode == "partial":
                self.fill(o, round(q * self.partial_ratio, 6))
            if self.drop_reply:
                raise AlpacaNetworkError("TimeoutError")
            return 200, dict(o)
        return 404, {"message": f"no route {method} {p}"}
