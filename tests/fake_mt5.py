"""Подменный модуль MetaTrader5 для тестов: те же имена функций и констант, детерминированный демо-счёт."""
from __future__ import annotations

from types import SimpleNamespace as NS

ACCOUNT_TRADE_MODE_DEMO, ACCOUNT_TRADE_MODE_CONTEST, ACCOUNT_TRADE_MODE_REAL = 0, 1, 2
(SYMBOL_CALC_MODE_FOREX, SYMBOL_CALC_MODE_FUTURES, SYMBOL_CALC_MODE_CFD, SYMBOL_CALC_MODE_CFDINDEX,
 SYMBOL_CALC_MODE_CFDLEVERAGE, SYMBOL_CALC_MODE_FOREX_NO_LEVERAGE) = 0, 1, 2, 3, 4, 5
SYMBOL_CALC_MODE_EXCH_STOCKS, SYMBOL_CALC_MODE_EXCH_FUTURES = 32, 33
(SYMBOL_TRADE_MODE_DISABLED, SYMBOL_TRADE_MODE_LONGONLY, SYMBOL_TRADE_MODE_SHORTONLY, SYMBOL_TRADE_MODE_CLOSEONLY,
 SYMBOL_TRADE_MODE_FULL) = 0, 1, 2, 3, 4
TIMEFRAME_M1, TIMEFRAME_M5, TIMEFRAME_M15, TIMEFRAME_H1, TIMEFRAME_H4, TIMEFRAME_D1 = 1, 5, 15, 16385, 16388, 16408
TIMEFRAME_M30, TIMEFRAME_W1 = 30, 32769
ACCOUNT_MARGIN_MODE_RETAIL_NETTING, ACCOUNT_MARGIN_MODE_EXCHANGE, ACCOUNT_MARGIN_MODE_RETAIL_HEDGING = 0, 1, 2
COPY_TICKS_ALL = -1
TRADE_ACTION_DEAL = 1
ORDER_TYPE_BUY, ORDER_TYPE_SELL = 0, 1
POSITION_TYPE_BUY, POSITION_TYPE_SELL = 0, 1
DEAL_TYPE_BUY, DEAL_TYPE_SELL = 0, 1
DEAL_ENTRY_IN, DEAL_ENTRY_OUT = 0, 1
ORDER_TIME_GTC = 0
ORDER_FILLING_FOK, ORDER_FILLING_IOC, ORDER_FILLING_RETURN = 0, 1, 2
TRADE_RETCODE_DONE, TRADE_RETCODE_DONE_PARTIAL, TRADE_RETCODE_PLACED = 10009, 10010, 10008
TRADE_RETCODE_NO_MONEY = 10019


class FakeMT5:
    """Экземпляр ведёт себя как модуль MetaTrader5 (атрибуты-константы скопированы)."""

    def __init__(self, *, login=5012345, server="MetaQuotes-Demo", mode=ACCOUNT_TRADE_MODE_DEMO, now=1_765_200_000,
                 server_offset_s=7200, terminal_running=True):
        for k, v in globals().items():
            if k.isupper():
                setattr(self, k, v)
        self.now, self.off, self.running = now, server_offset_s, terminal_running
        self.acc = dict(login=login, server=server, company="MetaQuotes Ltd.", trade_mode=mode, currency="USD",
                        leverage=100, balance=100_000.0, equity=100_000.0, margin=0.0, margin_free=100_000.0,
                        margin_level=0.0, margin_so_call=50.0, margin_so_so=30.0, trade_allowed=True,
                        trade_expert=True, name="Owner Name",
                        margin_mode=ACCOUNT_MARGIN_MODE_RETAIL_HEDGING)
        self.term = dict(connected=True, trade_allowed=True, build=5000)
        self.syms = {
            "XAUUSD": dict(name="XAUUSD", path="Metals\\XAUUSD", description="Gold vs US Dollar", currency_base="XAU",
                           currency_profit="USD", currency_margin="XAU", digits=2, point=0.01,
                           trade_calc_mode=SYMBOL_CALC_MODE_CFD, trade_mode=SYMBOL_TRADE_MODE_FULL,
                           trade_contract_size=100.0, trade_tick_size=0.01, trade_tick_value=1.0, volume_min=0.01,
                           volume_max=100.0, volume_step=0.01, volume_limit=0.0, swap_mode=1, swap_long=-12.5,
                           swap_short=3.1, swap_rollover3days=3, trade_stops_level=10, trade_freeze_level=0,
                           filling_mode=2, order_mode=127, margin_initial=0.0, margin_maintenance=0.0, spread=25,
                           spread_float=True, visible=True, exchange="", isin="", bid=2650.00, ask=2650.25),
            "EURUSD": dict(name="EURUSD", path="Forex\\Majors\\EURUSD", description="Euro vs US Dollar",
                           currency_base="EUR", currency_profit="USD", currency_margin="EUR", digits=5, point=1e-5,
                           trade_calc_mode=SYMBOL_CALC_MODE_FOREX, trade_mode=SYMBOL_TRADE_MODE_FULL,
                           trade_contract_size=100000.0, trade_tick_size=1e-5, trade_tick_value=1.0, volume_min=0.01,
                           volume_max=500.0, volume_step=0.01, volume_limit=0.0, swap_mode=1, swap_long=-6.0,
                           swap_short=1.2, swap_rollover3days=3, trade_stops_level=0, trade_freeze_level=0,
                           filling_mode=1, order_mode=127, margin_initial=0.0, margin_maintenance=0.0, spread=2,
                           spread_float=True, visible=True, exchange="", isin="", bid=1.08000, ask=1.08002),
            "NVDA": dict(name="NVDA", path="Stocks\\US\\NVDA", description="NVIDIA Corp", currency_base="NVDA",
                         currency_profit="USD", currency_margin="USD", digits=2, point=0.01,
                         trade_calc_mode=SYMBOL_CALC_MODE_EXCH_STOCKS, trade_mode=SYMBOL_TRADE_MODE_CLOSEONLY,
                         trade_contract_size=1.0, trade_tick_size=0.01, trade_tick_value=0.01, volume_min=1.0,
                         volume_max=1000.0, volume_step=1.0, volume_limit=0.0, swap_mode=0, swap_long=0.0,
                         swap_short=0.0, swap_rollover3days=3, trade_stops_level=0, trade_freeze_level=0,
                         filling_mode=1, order_mode=127, margin_initial=0.0, margin_maintenance=0.0, spread=4,
                         spread_float=True, visible=True, exchange="NASDAQ", isin="", bid=140.0, ask=140.04),
        }
        self.positions, self.deals = [], []
        self.err = (1, "Success")
        self.next_ticket = 1000
        self.drop_reply = False          # order_send выполняет сделку, но ответ «теряется» (обрыв связи)
        self.reject_with = None
        self.sent = []
        self.tick_shift = 0          # > 0 — тик старше «сейчас», < 0 — метка тика из будущего
        self.partial_volume = None   # исполнить только часть объёма (DONE_PARTIAL)

    # --- общее
    def initialize(self, **kw):
        if not self.running:
            self.err = (-10003, "IPC initialize failed, MetaTrader 5 x64 not found")
        return self.running

    def shutdown(self):
        return True

    def last_error(self):
        return self.err

    def account_info(self):
        return NS(**self.acc) if self.running else None

    def terminal_info(self):
        return NS(**self.term)

    def symbols_get(self, group=None):
        return tuple(NS(**s) for s in self.syms.values())

    def symbol_select(self, sym, enable=True):
        return sym in self.syms

    def symbol_info(self, sym):
        return NS(**self.syms[sym]) if sym in self.syms else None

    def symbol_info_tick(self, sym):
        s = self.syms.get(sym)
        if s is None:
            return None
        t = self.now + self.off - self.tick_shift
        return NS(time=t, bid=s["bid"], ask=s["ask"], last=0.0, volume=0, time_msc=t * 1000 + 123, flags=6,
                  volume_real=0.0)

    def copy_rates_range(self, sym, tf, frm, to):
        start = int(frm.timestamp())
        return [{"time": start + i * 3600, "open": 1.0 + i, "high": 2.0 + i, "low": 0.5 + i, "close": 1.5 + i,
                 "tick_volume": 10, "spread": 2, "real_volume": 0} for i in range(3)]

    def copy_ticks_range(self, sym, frm, to, flags):
        t = int(frm.timestamp())
        return [{"time": t, "bid": 1.0, "ask": 1.1, "last": 0.0, "volume": 0.0, "time_msc": t * 1000, "flags": 6}]

    # --- торговля
    def order_calc_margin(self, otype, sym, vol, price):
        s = self.syms[sym]
        return vol * s["trade_contract_size"] * price / self.acc["leverage"]

    def order_check(self, req):
        if self.reject_with:
            return NS(retcode=self.reject_with, comment="No money")
        return NS(retcode=0, comment="Done")

    def order_send(self, req):
        self.sent.append(dict(req))
        self.next_ticket += 1
        tk = self.next_ticket
        t = (self.now + self.off) * 1000
        if req.get("position"):
            pos = next(p for p in self.positions if p.ticket == req["position"])
            self.positions.remove(pos)
            profit = (req["price"] - pos.price_open) * pos.volume * 100 * (1 if pos.type == 0 else -1)
            self.deals.append(NS(ticket=tk + 50000, position_id=pos.ticket, comment=req["comment"], magic=req["magic"],
                                 symbol=req["symbol"], entry=DEAL_ENTRY_OUT, type=req["type"], volume=req["volume"],
                                 price=req["price"], profit=profit, commission=-3.5, swap=0.0, fee=0.0, time_msc=t))
        else:
            self.positions.append(NS(ticket=tk, symbol=req["symbol"], magic=req["magic"], comment=req["comment"],
                                     type=POSITION_TYPE_BUY if req["type"] == ORDER_TYPE_BUY else POSITION_TYPE_SELL,
                                     volume=req["volume"], price_open=req["price"], price_current=req["price"],
                                     sl=req["sl"], tp=req["tp"]))
            self.deals.append(NS(ticket=tk + 50000, position_id=tk, comment=req["comment"], magic=req["magic"],
                                 symbol=req["symbol"], entry=DEAL_ENTRY_IN, type=req["type"], volume=req["volume"],
                                 price=req["price"], profit=0.0, commission=-3.5, swap=0.0, fee=0.0, time_msc=t))
        if self.drop_reply:
            self.err = (-10004, "No IPC connection")
            return None
        if self.partial_volume is not None and not req.get("position"):
            self.positions[-1].volume = self.partial_volume
            return NS(retcode=TRADE_RETCODE_DONE_PARTIAL, order=tk, deal=tk + 50000, price=req["price"],
                      volume=self.partial_volume, comment="Partial")
        return NS(retcode=TRADE_RETCODE_DONE, order=tk, deal=tk + 50000, price=req["price"], volume=req["volume"],
                  comment="Request executed")

    def orders_get(self, symbol=None):
        """Отложенные ордера (отдел их не создаёт; тесты кладут сюда ручные или «чужие» ордера)."""
        return tuple(o for o in getattr(self, "pending_orders", ()) if symbol is None or o.symbol == symbol)

    def positions_get(self, symbol=None):
        return tuple(p for p in self.positions if symbol is None or p.symbol == symbol)

    def history_deals_get(self, frm, to):
        return tuple(self.deals)
