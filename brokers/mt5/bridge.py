"""Приём данных моста MQL5 (`mql5/CryptoPilotBridge.mq5`, протокол `cp-mt5-bridge/1`).

Проверки: секрет моста (сравнение за постоянное время), протокол, демо-режим счёта, разрешённый сервер, монотонный
номер сообщения (повтор/старое — отклоняется), возраст сообщения. Результат — нормализованные котировки и
спецификации с происхождением `mt5:<сервер>`, сессии в секундах от начала дня (время сервера).
Торговых команд протокол не содержит.
"""
from __future__ import annotations

import hmac
import os
import time

from brokers.guards import mt5_allowed_servers
from brokers.normalize import NormalizedQuote, listing_id

PROTOCOL = "cp-mt5-bridge/1"
DEMO = 0                        # ACCOUNT_TRADE_MODE_DEMO
CALC = {0: "forex_otc", 5: "forex_otc", 1: "futures", 2: "cfd", 3: "cfd", 4: "cfd", 32: "exchange_stock",
        33: "futures"}
MAX_AGE_S = 120


class BridgeRejected(ValueError):
    def __init__(self, code: str, msg: str):
        super().__init__(f"{code}: {msg}")
        self.code = code


class BridgeReceiver:
    def __init__(self, *, secret: str | None = None, env=None, clock=time.time):
        self.secret = secret if secret is not None else (env or os.environ).get("MT5_BRIDGE_SECRET", "")
        self.env, self.clock = env, clock
        self.last_seq: int | None = None

    def accept(self, auth_header: str, payload: dict) -> dict:
        if len(self.secret) < 32:
            raise BridgeRejected("NOT_CONFIGURED", "секрет моста не задан на сервере")
        token = auth_header[7:] if auth_header.startswith("Bearer ") else ""
        if not hmac.compare_digest(token.encode(), self.secret.encode()):
            raise BridgeRejected("AUTH", "неверный секрет моста")
        if payload.get("protocol") != PROTOCOL:
            raise BridgeRejected("PROTOCOL", "неизвестный протокол")
        acc = payload.get("account") or {}
        if acc.get("trade_mode") != DEMO:
            raise BridgeRejected("NOT_DEMO", "мост принимает данные только демо-счёта")
        server = str(acc.get("server") or "")
        if server not in mt5_allowed_servers(self.env):
            raise BridgeRejected("WRONG_SERVER", f"сервер {server!r} не разрешён")
        seq, sent = int(payload.get("seq", 0)), int(payload.get("sent_gmt", 0))
        if self.last_seq is not None and seq <= self.last_seq and seq > 1:
            raise BridgeRejected("REPLAY", "повтор или устаревшее сообщение")
        now = self.clock()
        if abs(now - sent) > MAX_AGE_S:
            raise BridgeRejected("STALE", f"сообщение старше {MAX_AGE_S} с")
        self.last_seq = seq
        offset = int(round((int(payload.get("server_time", sent)) - sent) / 1800.0)) * 1800
        quotes, specs, errors = [], [], []
        for s in payload.get("symbols") or []:
            sym = str(s.get("symbol", ""))
            if s.get("error") or not sym:
                errors.append(sym)
                continue
            nature = CALC.get(int(s.get("calc_mode", -1)), "unknown")
            lid = listing_id(sym, "mt5", server)
            bid, ask = float(s.get("bid") or 0) or None, float(s.get("ask") or 0) or None
            quotes.append(NormalizedQuote(lid, "mt5", server, sym, nature, bid, ask, float(s.get("last") or 0) or None,
                                          int(s["time_msc"]) - offset * 1000, int(now * 1000), "executable_demo",
                                          "realtime", "mt5-bridge-1", s.get("currency_profit")))
            specs.append({"listing_id": lid, "nature": nature, "path": s.get("path"),
                          **{k: s.get(k) for k in ("contract_size", "tick_size", "tick_value", "volume_min",
                                                   "volume_step", "volume_max", "swap_long", "swap_short",
                                                   "stops_level", "trade_mode", "spread_points")},
                          "sessions_server_time": s.get("sessions"), "server_offset_s": offset})
        return {"server": server, "seq": seq, "quotes": quotes, "specs": specs, "unavailable": errors,
                "account": {k: acc.get(k) for k in ("login_tail", "currency", "leverage", "balance", "equity",
                                                    "margin", "margin_free")}}
