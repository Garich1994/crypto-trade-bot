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

from brokers.mt5.servertime import NASDAQ_TZ_ANOMALY_BEFORE, ServerTZ
from brokers.normalize import NormalizedQuote, listing_id

ADAPTER_VERSION = "mt5-py-1"
TIMEFRAMES = {"1m": "TIMEFRAME_M1", "5m": "TIMEFRAME_M5", "15m": "TIMEFRAME_M15", "30m": "TIMEFRAME_M30",
              "1h": "TIMEFRAME_H1", "4h": "TIMEFRAME_H4", "1d": "TIMEFRAME_D1", "1w": "TIMEFRAME_W1"}
TF_SECONDS = {"1m": 60, "5m": 300, "15m": 900, "30m": 1800, "1h": 3600, "4h": 14400, "1d": 86400, "1w": 604800}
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
TRADE_MODES = {"SYMBOL_TRADE_MODE_DISABLED": "disabled", "SYMBOL_TRADE_MODE_LONGONLY": "long_only",
               "SYMBOL_TRADE_MODE_SHORTONLY": "short_only", "SYMBOL_TRADE_MODE_CLOSEONLY": "close_only",
               "SYMBOL_TRADE_MODE_FULL": "full"}
#: символы с котировками в реальном времени для оценки часового пояса сервера (форекс и металлы торгуются 24/5)
CLOCK_REFERENCES = ("EURUSD", "GBPUSD", "USDJPY", "XAUUSD", "AUDUSD", "USDCHF")
#: группы символов, чей поток у сервера ЗАДЕРЖАН (измерено, а не предположено): {сервер: {префикс пути: задержка, с}}.
#: MetaQuotes-Demo, 2026-12-08 15:3x UTC: последний тик NVDA/AB/AEFC на ≈ 900 с старше форекса в торговую сессию США.
DELAYED_GROUPS = {"MetaQuotes-Demo": {"Nasdaq": 900}}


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
    offset_s: int | None = None          # время сервера − UTC сейчас, секунды (кратно 30 мин)
    measured_at: float | None = None
    basis: str = "unknown"               # fresh_tick | model_verified | model_mismatch
    model_offset_s: int | None = None    # что даёт проверенная модель часового пояса сервера на сейчас


#: метка тика из будущего больше этого допуска — метке не доверяем, свежесть подтверждается наблюдением изменения
FUTURE_TOLERANCE_S = 2.0


class MT5Client:
    broker_id = "mt5"

    def __init__(self, module=None, *, path: str | None = None, clock=time.time, sleep=time.sleep,
                 first_tick_wait_s: float = 4.0):
        self.mt5 = module
        self.path, self.clock, self.sleep, self.first_tick_wait_s = path, clock, sleep, first_tick_wait_s
        self.server = None
        self.tz: ServerTZ | None = None
        self.server_clock = ServerClock()
        #: последний увиденный тик символа и момент (по НАШИМ часам), когда он впервые появился
        self._seen: dict[str, tuple[tuple, float]] = {}

    # ------------------------------------------------------------------------------------------ время сервера
    def utc_s(self, server_s: float) -> int:
        """Метка сервера → UTC: по проверенной модели с историческими переходами, иначе по живому сдвигу."""
        if self.tz is not None:
            return self.tz.to_utc(server_s)
        if self.server_clock.offset_s is None:
            raise MT5Unavailable("часовой пояс сервера неизвестен — время не преобразуется")
        return int(server_s - self.server_clock.offset_s)

    def server_s(self, utc_s: float) -> int:
        if self.tz is not None:
            return self.tz.to_server(utc_s)
        if self.server_clock.offset_s is None:
            raise MT5Unavailable("часовой пояс сервера неизвестен — время не преобразуется")
        return int(utc_s + self.server_clock.offset_s)

    def _observe(self, symbol: str, tick) -> tuple[tuple, float]:
        key = (int(_get(tick, "time_msc") or 0), _get(tick, "bid"), _get(tick, "ask"), _get(tick, "last"))
        prev = self._seen.get(symbol)
        if prev is None or prev[0] != key:
            self._seen[symbol] = (key, self.clock())
        return self._seen[symbol]

    def freshness(self, symbol: str, tick=None, *, window_s: float = 3.0) -> dict:
        """Возраст котировки. Метка из будущего НЕ считается свежестью: тогда нужен увиденный нами момент изменения
        тика (наблюдение до window_s секунд). Возвращает age_s (None — неизвестно) и основание."""
        tick = tick if tick is not None else self.mt5.symbol_info_tick(symbol)
        tms = int(_get(tick, "time_msc") or (_get(tick, "time") or 0) * 1000) if tick is not None else 0
        if not tms:
            return {"age_s": None, "basis": "no_tick"}
        try:
            stamp = self.utc_s(tms / 1000)
        except MT5Unavailable:
            return {"age_s": None, "basis": "tz_unknown"}
        stamp_age = self.clock() - (stamp + (tms % 1000) / 1000)
        if stamp_age >= -FUTURE_TOLERANCE_S:
            self._observe(symbol, tick)
            return {"age_s": max(stamp_age, 0.0), "basis": "stamp", "stamp_age_s": round(stamp_age, 3)}
        key0, seen0 = self._observe(symbol, tick)
        if self.clock() - seen0 > 0:                       # этот тик мы видим не впервые: возраст по нашим часам
            return {"age_s": self.clock() - seen0, "basis": "observed_since", "stamp_age_s": round(stamp_age, 3)}
        for _ in range(int(window_s / 0.25)):
            self.sleep(0.25)
            t2 = self.mt5.symbol_info_tick(symbol)
            if t2 is not None:
                key, seen = self._observe(symbol, t2)
                if key != key0:
                    return {"age_s": 0.0, "basis": "observed_change", "stamp_age_s": round(stamp_age, 3)}
        return {"age_s": None, "basis": "future_stamp_no_update", "stamp_age_s": round(stamp_age, 3)}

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
            raise MT5Unavailable("терминал запущен, но не подключён к счёту (владелец подключается к счёту сам в терминале)")
        self.server = _get(acc, "server")
        try:
            self.tz = ServerTZ(self.server)
        except KeyError:
            self.tz = None                      # непроверенный сервер: только живой сдвиг, история не конвертируется
        self.calibrate()
        return self.status()

    def calibrate(self) -> ServerClock:
        """Живой сдвиг сервера — по символам с потоком в реальном времени (не по задержанным акциям) — и сверка
        с моделью часового пояса. Расхождение модели и живого сдвига — `model_mismatch`: исполнение блокируется."""
        for sym in CLOCK_REFERENCES:
            if self.server_clock.offset_s is not None:
                break
            if not self.mt5.symbol_select(sym, True):
                continue
            t = self.mt5.symbol_info_tick(sym)
            if t is not None and _get(t, "time"):
                self.calibrate_clock(int(_get(t, "time")))
        if self.tz is not None:
            model = self.tz.offset_at_utc(self.clock())
            self.server_clock.model_offset_s = model
            if self.server_clock.offset_s is not None:
                self.server_clock.basis = "model_verified" if self.server_clock.offset_s == model else "model_mismatch"
        return self.server_clock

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
                # биржевой фонд считается по правилам акций, но это фонд (SPY — не индекс, GLD — не золото)
                if nat == "exchange_stock" and "\\etf\\" in "\\" + str(_get(info, "path") or "").lower() + "\\":
                    return "etf"
                return nat
        return "unknown"

    def trade_mode(self, info) -> str:
        tm = _get(info, "trade_mode")
        for const, label in TRADE_MODES.items():
            if hasattr(self.mt5, const) and tm == getattr(self.mt5, const):
                return label
        return "unknown"

    def feed_delay_s(self, info) -> int:
        """Известная задержка потока группы символа у этого сервера (0 — поток в реальном времени)."""
        path = str(_get(info, "path") or "")
        for prefix, lag in DELAYED_GROUPS.get(self.server or "", {}).items():
            if path.split("\\")[0] == prefix:
                return lag
        return 0

    @staticmethod
    def asset_class(info) -> str:
        p = str(_get(info, "path") or "").lower()
        for key, cls in PATH_CLASS:
            if key in p:
                return cls
        return "unknown"

    def spec(self, info) -> dict:
        d = {k: _get(info, k) for k in SPEC_FIELDS}
        tm = self.trade_mode(info)
        lag = self.feed_delay_s(info)
        d.update(listing_id=listing_id(d["name"], "mt5", self.server or "?"), broker="mt5", server=self.server,
                 nature=self.nature(info), asset_class=self.asset_class(info), calc_mode=_get(info, "trade_calc_mode"),
                 trade_mode_label=tm, tradable=tm in ("full", "long_only", "short_only"),
                 feed="delayed" if lag else "realtime", feed_delay_s=lag,
                 sessions="официального расписания в Python API нет: observed_sessions() по свечам или мост MQL5")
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
            self.server_clock = ServerClock(off, now, "fresh_tick", self.server_clock.model_offset_s)
        return self.server_clock

    def quote(self, symbol: str) -> NormalizedQuote:
        info = self._select(symbol)
        empty = lambda x: x is None or not _get(x, "time") or not (_get(x, "bid") or _get(x, "ask") or _get(x, "last"))  # noqa: E731
        t = self.mt5.symbol_info_tick(symbol)
        # только что добавленный в «Обзор рынка» символ получает первый тик не сразу — ждём до wait_s
        for _ in range(int(self.first_tick_wait_s / 0.25)):
            if not empty(t):
                break
            self.sleep(0.25)
            t = self.mt5.symbol_info_tick(symbol)
        # индексы MetaQuotes-Demo с выключенной торговлей могут отдавать пустой тик (time=0, bid=ask=0)
        if empty(t):
            raise MT5Unavailable(f"нет котировки {symbol} за {self.first_tick_wait_s:.0f} с "
                                 "(сервер не транслирует символ или рынок закрыт)")
        tms = int(_get(t, "time_msc") or _get(t, "time") * 1000)
        lag = self.feed_delay_s(info)
        if not lag:
            self.calibrate_clock(int(_get(t, "time")))
        notes = []
        try:
            ts_ms = self.utc_s(tms // 1000) * 1000 + tms % 1000
        except MT5Unavailable:
            ts_ms = tms
            notes.append("часовой пояс сервера неизвестен — время источника сырое")
        if lag:
            notes.append(f"поток группы задержан ≈{lag // 60} мин (измерено) — не для исполнения")
        else:
            self._observe(symbol, t)
        if ts_ms / 1000 - self.clock() > FUTURE_TOLERANCE_S:
            notes.append("метка времени тика впереди наших часов — свежесть подтверждается только наблюдением")
        last = _get(t, "last") or None
        return NormalizedQuote(listing_id(symbol, "mt5", self.server or "?"), "mt5", self.server or "?", symbol,
                               self.nature(info), _get(t, "bid") or None, _get(t, "ask") or None, last,
                               ts_ms, int(self.clock() * 1000), "executable_demo",
                               "delayed" if lag else "realtime", ADAPTER_VERSION, _get(info, "currency_profit"),
                               tuple(notes))

    # ------------------------------------------------------------------------------------------------- история
    def rates(self, symbol: str, tf: str, start_utc_s: int, end_utc_s: int) -> list[dict]:
        """Все свечи диапазона (включая текущую незакрытую) в UTC с флагами `closed` и `tz_uncertain`."""
        if tf not in TIMEFRAMES:
            raise ValueError(f"таймфрейм {tf} не поддерживается: {', '.join(TIMEFRAMES)}")
        info = self._select(symbol)
        lag = self.feed_delay_s(info)
        from datetime import datetime, timezone
        frm = datetime.fromtimestamp(self.server_s(start_utc_s), tz=timezone.utc)
        to = datetime.fromtimestamp(self.server_s(end_utc_s), tz=timezone.utc)
        rates = self.mt5.copy_rates_range(symbol, self._const(TIMEFRAMES[tf]), frm, to)
        if rates is None:
            raise MT5Unavailable(f"copy_rates_range {symbol}: {self.mt5.last_error()}")
        now = self.clock() - lag            # у задержанного потока последние минуты ещё не пришли
        nasdaq = str(_get(info, "path") or "").startswith("Nasdaq")
        out = []
        for r in rates:
            t = self.utc_s(int(r["time"]))
            unc = bool(nasdaq and self.tz is not None and t < NASDAQ_TZ_ANOMALY_BEFORE and self.tz.gap_week(t)
                       and TF_SECONDS[tf] < 86400)
            out.append({"listing_id": listing_id(symbol, "mt5", self.server or "?"), "tf": tf, "open_time_ms": t * 1000,
                        "open": float(r["open"]), "high": float(r["high"]), "low": float(r["low"]),
                        "close": float(r["close"]), "tick_volume": int(r["tick_volume"]),
                        "spread_points": int(r["spread"]), "real_volume": int(r["real_volume"]),
                        "closed": t + TF_SECONDS[tf] <= now, "tz_uncertain": unc})
        return out

    def candles(self, symbol: str, tf: str, start_utc_s: int, end_utc_s: int) -> list[dict]:
        """Свечи в UTC (с переходами на летнее время сервера). Без модели и без живого сдвига — отказ."""
        if self.tz is None and self.server_clock.offset_s is None:
            self.quote(symbol)
        return self.rates(symbol, tf, start_utc_s, end_utc_s)

    def observed_sessions(self, symbol: str, days: int = 10) -> dict:
        """Фактические часы торговли по 5-минутным свечам за `days` суток (UTC): по дню недели — первая и последняя
        свеча. Это наблюдение, а не официальное расписание (праздники и сокращённые дни видны как отклонения)."""
        now = int(self.clock())
        bars = self.candles(symbol, "5m", now - days * 86400, now)
        by_day: dict[str, list] = {}
        for b in bars:
            t = time.gmtime(b["open_time_ms"] // 1000)
            key = time.strftime("%Y-%m-%d", t)
            mins = t.tm_hour * 60 + t.tm_min
            d = by_day.setdefault(key, [time.strftime("%a", t), mins, mins, 0])
            d[1], d[2], d[3] = min(d[1], mins), max(d[2], mins + 5), d[3] + 1
        fmt = lambda m: f"{m // 60:02d}:{m % 60:02d}"  # noqa: E731
        days_out = [{"date": k, "weekday": v[0], "first_utc": fmt(v[1]), "last_utc": fmt(v[2]), "bars_5m": v[3]}
                    for k, v in sorted(by_day.items())]
        return {"symbol": symbol, "basis": "observed_5m_bars", "days": days_out,
                "note": "по фактическим свечам сервера; не официальное расписание"}

    def ticks(self, symbol: str, start_utc_s: int, end_utc_s: int) -> list[dict]:
        self._select(symbol)
        from datetime import datetime, timezone
        arr = self.mt5.copy_ticks_range(symbol, datetime.fromtimestamp(self.server_s(start_utc_s), tz=timezone.utc),
                                        datetime.fromtimestamp(self.server_s(end_utc_s), tz=timezone.utc),
                                        self._const("COPY_TICKS_ALL"))
        if arr is None:
            raise MT5Unavailable(f"copy_ticks_range {symbol}: {self.mt5.last_error()}")
        return [{"ts_ms": self.utc_s(int(x["time_msc"]) // 1000) * 1000 + int(x["time_msc"]) % 1000,
                 "bid": float(x["bid"]), "ask": float(x["ask"]), "last": float(x["last"]),
                 "volume": float(x["volume"]), "flags": int(x["flags"])} for x in arr]
