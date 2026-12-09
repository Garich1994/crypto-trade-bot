"""Подменный Alpaca (данные + paper) для тестов: без сети, без ключей. Записывает все адреса запросов."""
from __future__ import annotations

import itertools
from urllib.parse import urlparse

from brokers.alpaca.http import AlpacaNetworkError

T0 = "2026-12-08T15:00:00.123456789Z"           # = 1796742000123 мс


class FakeAlpaca:
    def __init__(self):
        self.calls: list[tuple[str, str]] = []
        self.quotes = {"NVDA": {"ap": 140.10, "as": 2, "ax": "V", "bp": 140.00, "bs": 3, "bx": "V", "c": ["R"],
                                "t": T0, "z": "C"},
                       "SPY": {"ap": 600.05, "as": 1, "ax": "V", "bp": 600.00, "bs": 1, "bx": "V", "c": [], "t": T0,
                               "z": "B"},
                       "GLD": {"ap": 0, "as": 0, "ax": "V", "bp": 240.0, "bs": 1, "bx": "V", "c": [], "t": T0,
                               "z": "B"}}
        self.acc = {"id": "x", "account_number": "PA0000000", "status": "ACTIVE", "currency": "USD",
                    "cash": "100000", "equity": "100000", "last_equity": "100000", "buying_power": "200000",
                    "trading_blocked": False, "account_blocked": False, "trade_suspended_by_user": False}
        self.assets = {"NVDA": {"symbol": "NVDA", "name": "NVIDIA Corporation Common Stock", "class": "us_equity",
                                "exchange": "NASDAQ", "status": "active", "tradable": True, "fractionable": True,
                                "shortable": True, "marginable": True, "borrow_status": "easy_to_borrow",
                                "attributes": ["has_options"]},
                       "SPY": {"symbol": "SPY", "name": "SPDR S&P 500 ETF Trust", "class": "us_equity",
                               "exchange": "ARCA", "status": "active", "tradable": True, "fractionable": True,
                               "shortable": True, "marginable": True, "borrow_status": "easy_to_borrow",
                               "attributes": []}}
        self.orders: dict[str, dict] = {}
        self.positions: dict[str, dict] = {}
        self.drop_reply = False
        self.market_open = True
        # сценарии гонок и сбоев (по умолчанию — обычное поведение)
        self.entry_fill_qty: str | None = None      # частичное исполнение входа: status partially_filled
        self.close_fill_qty: str | None = None      # частичное исполнение закрытия: canceled с filled_qty
        self.drop_close_reply = False               # потерян ответ на закрывающую заявку (заявка у брокера есть)
        self.cancel_pending = False                 # DELETE → pending_cancel (не окончательный статус)
        self.posts: list[dict] = []                 # тела всех POST /v2/orders
        self.on_delete = None                       # вызывается перед отменой заявки (например, стоп исполнился)
        self.reject_status: int | None = None
        self._ids = itertools.count(1)

    # ------------------------------------------------------------------ helpers
    def _order(self, **kw) -> dict:
        o = {"id": f"o{next(self._ids)}", "status": "new", "filled_qty": "0", "filled_avg_price": None,
             "filled_at": None, "legs": None, **kw}
        self.orders[o["id"]] = o
        return o

    def by_coid(self, coid: str) -> dict | None:
        return next((o for o in self.orders.values() if o.get("client_order_id") == coid), None)

    def move(self, symbol: str, delta: float) -> None:
        """Изменить позицию на delta (может уйти в минус — короткая позиция, как у настоящего брокера с шортом)."""
        cur = self.positions.get(symbol)
        q = (float(cur["qty"]) * (-1 if cur.get("side") == "short" else 1) if cur else 0.0) + delta
        if abs(q) < 1e-9:
            self.positions.pop(symbol, None)
        else:
            self.positions[symbol] = {"symbol": symbol, "qty": f"{q:g}", "side": "long" if q > 0 else "short",
                                      "unrealized_pl": "12.5"}

    def fill_leg(self, coid: str, which: str, price: float) -> None:
        parent = self.by_coid(coid)
        qty = parent["filled_qty"]
        for leg in parent["legs"]:
            if (leg["type"] == "limit") == (which == "take_profit"):
                leg.update(status="filled", filled_qty=qty, filled_avg_price=str(price), filled_at=T0)
            else:
                leg["status"] = "canceled"
        self.move(parent["symbol"], -float(qty) if parent["side"] == "buy" else float(qty))

    # ------------------------------------------------------------------ transport
    def __call__(self, method, url, *, headers, params=None, body=None, timeout=15.0):
        assert headers.get("APCA-API-KEY-ID") and headers.get("APCA-API-SECRET-KEY")
        self.calls.append((method, url))
        u = urlparse(url)
        p = u.path
        params = params or {}
        if u.hostname == "data.alpaca.markets":
            assert params.get("feed") == "iex", "feed=iex обязателен"
            syms = params["symbols"].split(",")
            if p == "/v2/stocks/quotes/latest":
                return 200, {"currency": "USD", "quotes": {s: self.quotes[s] for s in syms if s in self.quotes}}
            if p == "/v2/stocks/snapshots":
                return 200, {s: {"latestQuote": self.quotes[s], "latestTrade": {"p": 140.05, "t": T0},
                                 "dailyBar": {"o": 139, "h": 141, "l": 138, "c": 140, "v": 1000, "t": T0}}
                             for s in syms if s in self.quotes}
            if p == "/v2/stocks/bars":
                page = params.get("page_token")
                bar = lambda h: {"t": f"2026-12-08T{h:02d}:00:00Z", "o": 1, "h": 2, "l": 0.5, "c": 1.5, "v": 10,  # noqa
                                 "n": 3, "vw": 1.2}
                if page is None:
                    return 200, {"bars": {syms[0]: [bar(14)]}, "next_page_token": "p2", "currency": "USD"}
                return 200, {"bars": {syms[0]: [bar(15)]}, "next_page_token": None, "currency": "USD"}
            return 404, {"message": "not found"}
        assert u.hostname == "paper-api.alpaca.markets", f"запрос не на paper: {url}"
        if p == "/v2/account":
            return 200, dict(self.acc)
        if p == "/v2/clock":
            return 200, {"is_open": self.market_open, "timestamp": T0}
        if p == "/v2/orders" and method == "GET":
            sym = params.get("symbols")
            open_st = ("new", "accepted", "held", "partially_filled", "pending_new")
            rows = [o for o in self.orders.values() if o["status"] in open_st and (not sym or o["symbol"] == sym)]
            return 200, rows
        if p.startswith("/v2/assets/"):
            a = self.assets.get(p.rsplit("/", 1)[1])
            return (200, a) if a else (404, {"message": "asset not found"})
        if p == "/v2/orders:by_client_order_id":
            o = self.by_coid(params["client_order_id"])
            return (200, o) if o else (404, {"message": "order not found"})
        if p.startswith("/v2/orders/") and method == "GET":
            return 200, self.orders[p.rsplit("/", 1)[1]]
        if p.startswith("/v2/orders/") and method == "DELETE":
            o = self.orders[p.rsplit("/", 1)[1]]
            if self.on_delete:
                self.on_delete(o)
            if o["status"] == "filled":
                return 422, {"message": "order already filled"}
            o["status"] = "pending_cancel" if self.cancel_pending else "canceled"
            for leg in o.get("legs") or []:
                if leg["status"] not in ("filled",):
                    leg["status"] = o["status"]
            return 204, None
        if p == "/v2/orders" and method == "POST":
            self.posts.append(dict(body))
            if self.reject_status:
                return self.reject_status, {"message": "insufficient buying power"}
            q = self.quotes[body["symbol"]]
            px = q["ap"] if body["side"] == "buy" else q["bp"]
            bracket = body.get("order_class") == "bracket"
            fq = (self.entry_fill_qty if bracket else self.close_fill_qty) or body["qty"]
            partial = float(fq) < float(body["qty"])
            st = ("partially_filled" if bracket else "canceled") if partial else "filled"
            o = self._order(symbol=body["symbol"], qty=body["qty"], side=body["side"], type=body["type"],
                            client_order_id=body["client_order_id"], order_class=body.get("order_class", "simple"),
                            status=st, filled_qty=fq, filled_avg_price=str(px), filled_at=T0)
            if bracket:
                exit_side = "sell" if body["side"] == "buy" else "buy"
                o["legs"] = [self._order(symbol=body["symbol"], qty=body["qty"], side=exit_side, type="limit",
                                         limit_price=body["take_profit"]["limit_price"]),
                             self._order(symbol=body["symbol"], qty=body["qty"], side=exit_side, type="stop",
                                         stop_price=body["stop_loss"]["stop_price"], status="held")]
            self.move(body["symbol"], float(fq) if body["side"] == "buy" else -float(fq))
            if self.drop_reply or (self.drop_close_reply and not bracket):
                raise AlpacaNetworkError("TimeoutError")
            return 200, o
        if p == "/v2/positions":
            return 200, list(self.positions.values())
        if p.startswith("/v2/positions/"):
            pos = self.positions.get(p.rsplit("/", 1)[1])
            return (200, pos) if pos else (404, {"message": "position does not exist"})
        return 404, {"message": f"no route {method} {p}"}
