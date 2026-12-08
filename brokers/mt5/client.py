"""Клиент данных MT5 через официальный модуль `MetaTrader5` (Windows, запущенный терминал владельца).

- Подключается к УЖЕ запущенному терминалу, в который владелец сам вошёл (пароль в коде и окружении не нужен).
- Каталог: все символы сервера со спецификацией — размер контракта, стоимость/размер тика, объёмы, свопы, режим расчёта
  (природа инструмента берётся из `trade_calc_mode`, не из названия), уровни стопов, режимы исполнения.
- Котировки: `symbol_info_tick` → `NormalizedQuote` (bid/ask/last, время источника, спред).
- История: свечи `copy_rates_range`, тики `copy_ticks_range`.
- Время сервера: MT5 отдаёт метки в часовом поясе торгового сервера; сдвиг оценивается по свежему тику
  (`server_offset_s`) и вычитается — в хранилище только UTC. Если рынок закрыт и тик несвежий, сдвиг помечается как
  неизвестный и свечи не сохраняются как UTC.
- Модуль `MetaTrader5` подставляется (тесты используют подменный модуль).

Данные демо-сервера — котировки этого сервера (учебные), не рынка в целом: `price_nature = executable_demo`.
"""
from __future__ import annotations

import time
from dataclasses import dataclass

from brokers.normalize import NormalizedQuote, listing_id

ADAPTER_VERSION = "mt5-py-1"
TIMEFRAMES = {"1m": "TIMEFRAME_M1", "5m": "TIMEFRAME_M5", "15m": "TIMEFRAME_M15", "1h": "TIMEFRAME_H1",
              "4h": "TIMEFRAME_H4", "1d": "TIMEFRAME_D1"}
TF_SECONDS = {"1m": 60, "5m": 300, "15m": 900, "1h": 3600, "4h": 14400, "1d": 86400}
CALC_NATURE = {"SYMBOL_CALC_MODE_FOREX": "forex_otc", "SYMBOL_CALC_MODE_FOREX_NO_LEVERAGE": "forex_otc",
               "SYMBOL_CALC_MODE_CFD": "cfd", "SYMBOL_CALC_MODE_CFDINDEX": "cfd", "SYMBOL_CALC_MODE_CFDLEVERAGE": "cfd",
               "SYMBOL_CALC_MODE_FUTURES": "futures", "SYMBOL_CALC_MODE_EXCH_FUTURES": "futures",
               "SYMBOL_CALC_MODE_EXCH_STOCKS": "exchange_stock", "SYMBOL_CALC_MODE_EXCH_STOCKS_MOEX": "exchange_stock",
               "SYMBOL_CALC_MODE_EXCH_OPTIONS": "option", "SYMBOL_CALC_MODE_EXCH_OPTIONS_MARGIN": "option",
               "SYMBOL_CALC_MODE_EXCH_BONDS": "bond", "SYMBOL_CALC_MODE_EXCH_BONDS_MOEX": "bond",
               "SYMBOL_CALC_MODE_SERV_COLLATERAL": "collateral"}
#: класс актива — по пути символа в дереве сервера (подсказка для каталога; при сомнении — unknown)
PATH_CLASS = (("metal", "precious_metals"), ("forex", "forex"), ("indices", "indices"), ("index", "indices"),
              ("stock", "equities"), ("share", "equities"), ("crypto", "crypto"), ("energ", "energy"),
              ("commod", "commodities"), ("etf", "etf"), ("bond", "fixed_income"))
SPEC_FIELDS = ("name", "description", "path", "currency_base", "currency_profit", "currency_margin", "digits", "point",
               "trade_contract_size", "trade_tick_size", "trade_tick_value", "volume_min", "volume_max", "volume_step",
               "volume_limit", "swap_mode", "swap_long", "swap_short", "swap_rollover3days", "trade_stops_level",
               "trade_freeze_level", "filling_mode", "order_mode", "trade_mode", "margin_initial", "margin_maintenance",
               "spread", "spread_float", "visible", "exchange", "isin")


class MT5Unavailable(RuntimeError):
    """Терминал не запущен, модуль не установлен или нет подключения к счёту — честное «недоступно»."""


def load_module():
    try:
        import MetaTrader5 as mt5  # type: ignore[import-not-found]  # только Windows
    except ImportError as e:
        raise MT5Unavailable("модуль MetaTrader5 не установлен (только Windows)") from e
    return mt5


def _get(obj, k, default=None):
    return obj.get(k, default) if isinstance(obj, dict) else getattr(obj, k, default)


@dataclass
class ServerClock:
    offset_s: int | None = None          # время сервера − UTC, секунды (кратно 30 мин)
    measured_at: float | None = None
    basis: str = "unknown"


class MT5Client:
    broker_id = "mt5"

    def __init__(self, module=None, *, path: str | None = None, clock=time.time):
        self.mt5 = module
        self.path, self.clock = path, clock
        self.server = None
        self.server_clock = ServerClock()

    # -------------------------------------------------------------------------------- подключение и состояние
    def connect(self, timeout_ms: int = 10_000) -> dict:
        if self.mt5 is None:
            self.mt5 = load_module()
        kw = {"timeout": timeout_ms}
        if self.path:
            kw["path"] = self.path
        if not self.mt5.initialize(**kw):
            raise MT5Unavailable(f"терминал MT5 недоступен: {self.mt5.last_error()}")
        acc = self.mt5.account_info()
        if acc is None:
            raise MT5Unavailable("терминал запущен, но не подключён к счёту (владелец входит сам в терминале)")
        self.server = _get(acc, "server")
        return self.status()

    def shutdown(self) -> None:
        if self.mt5 is not None:
            self.mt5.shutdown()

    def _const(self, name: str):
        return getattr(self.mt5, name)

    def account_mode(self, acc) -> str:
        m = _get(acc, "trade_mode")
        for name, label in (("ACCOUNT_TRADE_MODE_DEMO", "demo"), ("ACCOUNT_TRADE_MODE_CONTEST", "contest"),
                            ("ACCOUNT_TRADE_MODE_REAL", "real")):
            if m == getattr(self.mt5, name, object()):
                return label
        return "unknown"

    def status(self) -> dict:
        """Состояние подключения и счёта без персональных данных (номер счёта — последние 3 цифры)."""
        term, acc = self.mt5.terminal_info(), self.mt5.account_info()
        out = {"broker": "mt5", "connected": bool(term and _get(term, "connected")),
               "terminal_build": _get(term, "build") if term else None,
               "algo_trading_allowed": bool(term and _get(term, "trade_allowed")),
               "server_clock": vars(self.server_clock)}
        if acc is not None:
            out["account"] = {"login_tail": str(_get(acc, "login"))[-3:], "server": _get(acc, "server"),
                              "company": _get(acc, "company"), "mode": self.account_mode(acc),
                              "currency": _get(acc, "currency"), "leverage": _get(acc, "leverage"),
                              "balance": _get(acc, "balance"), "equity": _get(acc, "equity"),
                              "margin": _get(acc, "margin"), "margin_free": _get(acc, "margin_free"),
                              "margin_level": _get(acc, "margin_level"),
                              "margin_so_call": _get(acc, "margin_so_call"), "margin_so_so": _get(acc, "margin_so_so"),
                              "trade_allowed": _get(acc, "trade_allowed"), "trade_expert": _get(acc, "trade_expert")}
        return out

    # ------------------------------------------------------------------------------------------------ каталог
    def nature(self, info) -> str:
        mode = _get(info, "trade_calc_mode")
        for const, nat in CALC_NATURE.items():
            if hasattr(self.mt5, const) and mode == getattr(self.mt5, const):
                return nat
        return "unknown"

    @staticmethod
    def asset_class(info) -> str:
        p = str(_get(info, "path") or "").lower()
        for key, cls in PATH_CLASS:
            if key in p:
                return cls
        return "unknown"

    def spec(self, info) -> dict:
        d = {k: _get(info, k) for k in SPEC_FIELDS}
        d.update(listing_id=listing_id(d["name"], "mt5", self.server or "?"), broker="mt5", server=self.server,
                 nature=self.nature(info), asset_class=self.asset_class(info), calc_mode=_get(info, "trade_calc_mode"),
                 sessions="см. мост MQL5 (SymbolInfoSessionTrade) — в Python API расписания нет")
        return d

    def catalog(self, group: str | None = None) -> list[dict]:
        syms = self.mt5.symbols_get(group=group) if group else self.mt5.symbols_get()
        if syms is None:
            raise MT5Unavailable(f"symbols_get: {self.mt5.last_error()}")
        return [self.spec(s) for s in syms]

    # ---------------------------------------------------------------------------------------------- котировки
    def _select(self, symbol: str):
        if not self.mt5.symbol_select(symbol, True):
            raise MT5Unavailable(f"символ {symbol} недоступен на сервере {self.server}")
        info = self.mt5.symbol_info(symbol)
        if info is None:
            raise MT5Unavailable(f"нет спецификации {symbol}")
        return info

    def calibrate_clock(self, tick_time_s: int, *, max_lag_s: int = 120) -> ServerClock:
        """Сдвиг сервера по свежему тику: (время тика − сейчас) округляется до 30 мин, если тик свежий."""
        now = self.clock()
        raw = tick_time_s - now
        off = int(round(raw / 1800.0)) * 1800
        if abs(raw - off) <= max_lag_s:
            self.server_clock = ServerClock(off, now, "fresh_tick")
        return self.server_clock

    def quote(self, symbol: str) -> NormalizedQuote:
        info = self._select(symbol)
        t = self.mt5.symbol_info_tick(symbol)
        if t is None:
            raise MT5Unavailable(f"нет тика {symbol}")
        tms = int(_get(t, "time_msc") or _get(t, "time") * 1000)
        self.calibrate_clock(int(_get(t, "time")))
        off = self.server_clock.offset_s
        notes = () if off is not None else ("сдвиг часового пояса сервера неизвестен — время источника сырое",)
        last = _get(t, "last") or None
        return NormalizedQuote(listing_id(symbol, "mt5", self.server or "?"), "mt5", self.server or "?", symbol,
                               self.nature(info), _get(t, "bid") or None, _get(t, "ask") or None, last,
                               tms - (off or 0) * 1000, int(self.clock() * 1000), "executable_demo", "realtime",
                               ADAPTER_VERSION, _get(info, "currency_profit"), notes)

    # ------------------------------------------------------------------------------------------------- история
    def candles(self, symbol: str, tf: str, start_utc_s: int, end_utc_s: int) -> list[dict]:
        """Закрытые свечи в UTC. Без известного сдвига сервера — отказ (иначе время было бы неверным)."""
        if tf not in TIMEFRAMES:
            raise ValueError(f"таймфрейм {tf} не поддерживается: {', '.join(TIMEFRAMES)}")
        self._select(symbol)
        off = self.server_clock.offset_s
        if off is None:
            self.quote(symbol)
            off = self.server_clock.offset_s
        if off is None:
            raise MT5Unavailable("сдвиг часового пояса сервера неизвестен (рынок закрыт?) — свечи не сохраняются как UTC")
        from datetime import datetime, timezone
        frm = datetime.fromtimestamp(start_utc_s + off, tz=timezone.utc)
        to = datetime.fromtimestamp(end_utc_s + off, tz=timezone.utc)
        rates = self.mt5.copy_rates_range(symbol, self._const(TIMEFRAMES[tf]), frm, to)
        if rates is None:
            raise MT5Unavailable(f"copy_rates_range {symbol}: {self.mt5.last_error()}")
        now = self.clock()
        out = []
        for r in rates:
            t = int(r["time"]) - off
            out.append({"listing_id": listing_id(symbol, "mt5", self.server or "?"), "tf": tf, "open_time_ms": t * 1000,
                        "open": float(r["open"]), "high": float(r["high"]), "low": float(r["low"]),
                        "close": float(r["close"]), "tick_volume": int(r["tick_volume"]),
                        "spread_points": int(r["spread"]), "real_volume": int(r["real_volume"]),
                        "closed": t + TF_SECONDS[tf] <= now})
        return out

    def ticks(self, symbol: str, start_utc_s: int, end_utc_s: int) -> list[dict]:
        self._select(symbol)
        off = self.server_clock.offset_s
        if off is None:
            raise MT5Unavailable("сдвиг часового пояса сервера неизвестен — сначала свежая котировка")
        from datetime import datetime, timezone
        arr = self.mt5.copy_ticks_range(symbol, datetime.fromtimestamp(start_utc_s + off, tz=timezone.utc),
                                        datetime.fromtimestamp(end_utc_s + off, tz=timezone.utc),
                                        self._const("COPY_TICKS_ALL"))
        if arr is None:
            raise MT5Unavailable(f"copy_ticks_range {symbol}: {self.mt5.last_error()}")
        return [{"ts_ms": int(x["time_msc"]) - off * 1000, "bid": float(x["bid"]), "ask": float(x["ask"]),
                 "last": float(x["last"]), "volume": float(x["volume"]), "flags": int(x["flags"])} for x in arr]
