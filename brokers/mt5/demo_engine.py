"""MT5 Demo Execution Engine — учебное исполнение на демо-счёте владельца (контур `mt5_demo`).

Цепочка для каждой операции:
  решение (стратегия, причина, ответственные агенты) → аварийная остановка? → защитные проверки счёта
  (DEMO + разрешённый сервер + разрешённый номер счёта + автоторговля) → идемпотентность (журнал + поиск метки у брокера)
  → проверки символа (режим торговли, объём, шаг, уровни стопов) → риск (риск до стопа, маржа, уровень маржи, плечо,
  число позиций, дневной убыток) → запись намерения ДО отправки → order_check → order_send → журнал → сверка.

Неоднозначный ответ (нет ответа, обрыв) не повторяется вслепую: состояние `unknown`, сверка ищет сделку по метке
(`comment` = cp:<id>) и номеру магии. Ручные позиции владельца движок не трогает (только свои — по `magic`).
Реальная торговля не реализована: `brokers.guards` отклоняют любой не-демо счёт и BROKER_MODE=live.
"""
from __future__ import annotations

import calendar
import hashlib
import json
import math
import sqlite3
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

from brokers.guards import GuardDenied, mt5_check_account
from execution.killswitch import KillSwitch

MAGIC = 20261208                 # номер «советника» CryptoPilot: свои позиции отличаются от ручных
CONTOUR = "mt5_demo"

SCHEMA = """
CREATE TABLE IF NOT EXISTS intents (decision_id TEXT PRIMARY KEY, tag TEXT UNIQUE NOT NULL, symbol TEXT NOT NULL,
    side TEXT NOT NULL, volume REAL NOT NULL, sl REAL, tp REAL, strategy TEXT NOT NULL, reason TEXT NOT NULL,
    agents TEXT NOT NULL, state TEXT NOT NULL, order_ticket INTEGER, position_ticket INTEGER, price REAL,
    retcode INTEGER, error TEXT, risk TEXT, created_ms INTEGER NOT NULL, updated_ms INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS deals (deal_ticket INTEGER PRIMARY KEY, position_ticket INTEGER, tag TEXT, symbol TEXT,
    entry TEXT, side TEXT, volume REAL, price REAL, profit REAL, commission REAL, swap REAL, fee REAL, time_ms INTEGER);
CREATE TABLE IF NOT EXISTS equity (ts_ms INTEGER PRIMARY KEY, balance REAL, equity REAL, margin REAL, margin_level REAL);
CREATE TABLE IF NOT EXISTS events (id INTEGER PRIMARY KEY AUTOINCREMENT, ts_ms INTEGER NOT NULL, kind TEXT NOT NULL,
    payload TEXT NOT NULL);
CREATE TRIGGER IF NOT EXISTS deals_immutable BEFORE UPDATE ON deals BEGIN SELECT RAISE(ABORT, 'deals immutable'); END;
CREATE TRIGGER IF NOT EXISTS intents_kept BEFORE DELETE ON intents BEGIN SELECT RAISE(ABORT, 'intents kept'); END;
"""
FINAL = ("rejected", "blocked", "closed")


class DemoBlocked(Exception):
    def __init__(self, code: str, msg: str):
        super().__init__(f"{code}: {msg}")
        self.code = code


#: Утверждённые владельцем лимиты production (SAFETY_*): действуют и в демо-контуре как абсолютный потолок.
OWNER_CAPS = {"max_daily_loss_usd": 100.0, "max_position_usd": 1000.0, "max_open_positions": 3, "max_data_age_s": 60.0}
_CAP_ENV = {"max_daily_loss_usd": "SAFETY_MAX_DAILY_LOSS_USDT", "max_position_usd": "SAFETY_MAX_POSITION_USDT",
            "max_open_positions": "SAFETY_MAX_OPEN_POSITIONS", "max_data_age_s": "SAFETY_MAX_DATA_AGE_SEC"}


@dataclass(frozen=True)
class DemoLimits:
    """Учебные лимиты демо-контура. Процентные лимиты И абсолютные лимиты владельца действуют одновременно —
    срабатывает более строгий. Абсолютные значения не выше утверждённых владельцем (`OWNER_CAPS`)."""
    max_risk_pct: float = 0.5           # убыток до стопа, % от средств
    max_margin_use: float = 0.20        # доля свободной маржи на одну позицию
    min_margin_level: float = 500.0     # % после открытия
    max_leverage: float = 5.0           # суммарный номинал / средства
    max_open_positions: int = 3
    daily_loss_pct: float = 2.0         # при достижении — аварийная остановка
    deviation_points: int = 20
    require_sl: bool = True
    max_daily_loss_usd: float | None = OWNER_CAPS["max_daily_loss_usd"]
    max_position_usd: float | None = OWNER_CAPS["max_position_usd"]     # номинал позиции в валюте счёта
    max_data_age_s: float = OWNER_CAPS["max_data_age_s"]                # котировка старше — исполнение запрещено
    min_rr: float = 1.5                 # утверждённый проектом минимальный R:R
    max_trade_risk_usd: float | None = None   # абсолютный риск до стопа на сделку (Risk Engine v2)

    @classmethod
    def v2(cls) -> "DemoLimits":
        """Лимиты исполнителя MT5 Demo при Risk Engine v2 (подтверждены владельцем 2026-12-09, только MT5 Demo).
        Согласованы с brokers/mt5/risk_engine.OWNER_V2: потолки риска сделки по режимам, бюджет дня, маржа, плечо и
        ёмкость проверяет и резервирует RiskBook отдела; здесь — вторая линия защиты на каждой заявке. Номинал
        позиции размер не задаёт (max_position_usd нет). OWNER_CAPS (их использует и Alpaca) не меняются."""
        from brokers.mt5.risk_engine import OWNER_V2
        return cls(max_risk_pct=0.5, max_margin_use=0.20, min_margin_level=OWNER_V2["min_margin_level"],
                   max_leverage=OWNER_V2["max_leverage"], max_open_positions=OWNER_V2["max_open_positions"],
                   # дневной предел — утверждённая сумма в USD; процент от средств её не сужает
                   daily_loss_pct=100.0, max_daily_loss_usd=OWNER_V2["daily_risk_budget_usd"], max_position_usd=None,
                   max_data_age_s=OWNER_V2["max_data_age_s"], min_rr=OWNER_V2["min_rr"],
                   max_trade_risk_usd=max(OWNER_V2["mode_caps"].values()))

    @classmethod
    def owner(cls, env=None, **kw) -> "DemoLimits":
        """Лимиты владельца из окружения (SAFETY_*). Значение из окружения может только УЖЕСТОЧИТЬ потолок."""
        import os
        e = env if env is not None else os.environ
        vals = dict(OWNER_CAPS)
        for k, name in _CAP_ENV.items():
            try:
                v = float((e.get(name) or "").strip())
            except ValueError:
                continue
            if math.isfinite(v) and v > 0:
                vals[k] = min(vals[k], v)
        vals["max_open_positions"] = int(vals["max_open_positions"])
        return cls(**{**vals, **kw})


@dataclass(frozen=True)
class Decision:
    decision_id: str                    # уникальный id решения (повтор того же id — не новая сделка)
    symbol: str
    side: str                           # buy | sell
    volume: float                       # лоты
    sl: float | None
    tp: float | None
    strategy: str
    reason: str                         # причина открытия — видна владельцу
    agents: tuple[str, ...] = field(default_factory=tuple)

    @property
    def tag(self) -> str:
        return "cp:" + hashlib.sha256(self.decision_id.encode()).hexdigest()[:12]   # ≤ 31 символа (comment MT5)


def _g(o, k, d=None):
    return o.get(k, d) if isinstance(o, dict) else getattr(o, k, d)


class Ledger:
    def __init__(self, path: str | Path, clock=time.time):
        self.clock = clock
        self._lock = threading.Lock()
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._con = sqlite3.connect(str(path), check_same_thread=False)
        self._con.row_factory = sqlite3.Row
        with self._lock:
            self._con.executescript(SCHEMA)
            # причина сделки у брокера (DEAL_REASON_*: SL, TP, stop-out, вручную) — колонка добавлена позже;
            # у прежних строк NULL (причина закрытия тогда определяется по журналу событий и цене)
            if "reason" not in {r[1] for r in self._con.execute("PRAGMA table_info(deals)")}:
                self._con.execute("ALTER TABLE deals ADD COLUMN reason INTEGER")
                self._con.commit()

    def ms(self) -> int:
        return int(self.clock() * 1000)

    def close(self) -> None:
        with self._lock:
            self._con.close()

    def get(self, decision_id: str) -> dict | None:
        with self._lock:
            r = self._con.execute("SELECT * FROM intents WHERE decision_id=?", (decision_id,)).fetchone()
        return dict(r) if r else None

    def insert(self, d: Decision, risk: dict) -> None:
        now = self.ms()
        with self._lock:
            self._con.execute("INSERT INTO intents VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                              (d.decision_id, d.tag, d.symbol, d.side, d.volume, d.sl, d.tp, d.strategy, d.reason,
                               json.dumps(list(d.agents)), "pending", None, None, None, None, None,
                               json.dumps(risk), now, now))
            self._con.commit()

    def update(self, decision_id: str, **kv) -> None:
        kv["updated_ms"] = self.ms()
        cols = ", ".join(f"{k}=?" for k in kv)
        with self._lock:
            self._con.execute(f"UPDATE intents SET {cols} WHERE decision_id=?", (*kv.values(), decision_id))
            self._con.commit()

    def intents(self, states=None) -> list[dict]:
        with self._lock:
            rows = self._con.execute("SELECT * FROM intents ORDER BY created_ms").fetchall()
        out = [dict(r) for r in rows]
        return [r for r in out if states is None or r["state"] in states]

    def add_deal(self, row: dict) -> bool:
        with self._lock:
            cols = ("deal_ticket", "position_ticket", "tag", "symbol", "entry", "side", "volume", "price", "profit",
                    "commission", "swap", "fee", "time_ms", "reason")
            cur = self._con.execute(f"INSERT OR IGNORE INTO deals ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
                                    tuple(row.get(k) for k in cols))
            self._con.commit()
            return cur.rowcount == 1

    def deals(self, since_ms: int = 0) -> list[dict]:
        with self._lock:
            rows = self._con.execute("SELECT * FROM deals WHERE time_ms>=? ORDER BY time_ms", (since_ms,)).fetchall()
        return [dict(r) for r in rows]

    def snapshot(self, acc) -> None:
        with self._lock:
            self._con.execute("INSERT OR REPLACE INTO equity VALUES (?,?,?,?,?)",
                              (self.ms(), _g(acc, "balance"), _g(acc, "equity"), _g(acc, "margin"),
                               _g(acc, "margin_level")))
            self._con.commit()

    def equity_curve(self) -> list[dict]:
        with self._lock:
            return [dict(r) for r in self._con.execute("SELECT * FROM equity ORDER BY ts_ms")]

    def event(self, kind: str, payload: dict) -> None:
        with self._lock:
            self._con.execute("INSERT INTO events (ts_ms, kind, payload) VALUES (?,?,?)",
                              (self.ms(), kind, json.dumps(payload, ensure_ascii=False, default=str)))
            self._con.commit()

    def events(self, limit: int = 50) -> list[dict]:
        with self._lock:
            rows = self._con.execute("SELECT * FROM events ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]


class MT5DemoEngine:
    def __init__(self, client, ledger: Ledger, killswitch: KillSwitch, *, limits: DemoLimits | None = None, env=None):
        self.c, self.ledger, self.ks = client, ledger, killswitch
        self.limits = limits or DemoLimits.owner(env)
        self.env = env
        self.mt5 = client.mt5

    # ------------------------------------------------------------------------------------------- проверки
    def _guard(self) -> tuple[object, dict]:
        acc = self.mt5.account_info()
        info = mt5_check_account(acc, demo_mode_const=self.mt5.ACCOUNT_TRADE_MODE_DEMO, env=self.env,
                                 terminal=self.mt5.terminal_info())
        return acc, info

    def _our_positions(self, symbol: str | None = None) -> list:
        ps = (self.mt5.positions_get(symbol=symbol) if symbol else self.mt5.positions_get()) or ()
        return [p for p in ps if _g(p, "magic") == MAGIC]

    def _check_symbol(self, d: Decision, info, price: float) -> None:
        m = self.mt5
        tm = _g(info, "trade_mode")
        if tm == m.SYMBOL_TRADE_MODE_DISABLED or tm == m.SYMBOL_TRADE_MODE_CLOSEONLY:
            raise DemoBlocked("SYMBOL_TRADING_OFF", f"{d.symbol}: торговля символом закрыта")
        if (tm == m.SYMBOL_TRADE_MODE_LONGONLY and d.side == "sell") or (tm == m.SYMBOL_TRADE_MODE_SHORTONLY
                                                                        and d.side == "buy"):
            raise DemoBlocked("SYMBOL_SIDE", f"{d.symbol}: сторона {d.side} запрещена сервером")
        vmin, vmax, step = _g(info, "volume_min"), _g(info, "volume_max"), _g(info, "volume_step")
        if not (vmin - 1e-12 <= d.volume <= vmax + 1e-12):
            raise DemoBlocked("VOLUME_RANGE", f"объём {d.volume} вне [{vmin}; {vmax}]")
        if abs(round(d.volume / step) * step - d.volume) > 1e-9:
            raise DemoBlocked("VOLUME_STEP", f"объём {d.volume} не кратен шагу {step}")
        if self.limits.require_sl and not d.sl:
            raise DemoBlocked("NO_STOP", "позиция без стоп-лосса запрещена")
        point, lvl = _g(info, "point"), (_g(info, "trade_stops_level") or 0)
        for name, lev, must_below in (("SL", d.sl, d.side == "buy"), ("TP", d.tp, d.side == "sell")):
            if not lev:
                continue
            if must_below and lev >= price or (not must_below and lev <= price):
                raise DemoBlocked(f"{name}_SIDE", f"{name} {lev} с неверной стороны от цены {price}")
            if abs(price - lev) < lvl * point - 1e-12:
                raise DemoBlocked(f"{name}_TOO_CLOSE", f"{name} ближе минимального уровня стопов ({lvl} п.)")

    def _risk(self, d: Decision, info, acc, price: float) -> dict:
        L, m = self.limits, self.mt5
        equity, free = float(_g(acc, "equity")), float(_g(acc, "margin_free"))
        tsize, tval = float(_g(info, "trade_tick_size")), float(_g(info, "trade_tick_value"))
        if tsize <= 0 or tval <= 0:
            raise DemoBlocked("NO_TICK_VALUE", "нет стоимости тика — риск не рассчитать")
        risk_ccy = abs(price - d.sl) / tsize * tval * d.volume if d.sl else math.inf
        notional_ccy = price / tsize * tval * d.volume
        otype = m.ORDER_TYPE_BUY if d.side == "buy" else m.ORDER_TYPE_SELL
        margin = m.order_calc_margin(otype, d.symbol, d.volume, price)
        if margin is None:
            raise DemoBlocked("MARGIN_UNKNOWN", f"order_calc_margin: {m.last_error()}")
        cur_margin = float(_g(acc, "margin") or 0)
        lev_now = sum(abs(_g(p, "price_current") / tsize * tval * _g(p, "volume"))
                      for p in self._our_positions(d.symbol))           # грубо: только этот символ — тот же tick value
        out = {"equity": equity, "risk_to_stop": round(risk_ccy, 2), "risk_pct": round(risk_ccy / equity * 100, 3),
               "margin": round(margin, 2), "margin_free": free, "notional": round(notional_ccy, 2),
               "leverage_after": round((notional_ccy + lev_now) / equity, 3),
               "margin_level_after": round(equity / (cur_margin + margin) * 100, 1) if cur_margin + margin else None}
        if out["risk_pct"] > L.max_risk_pct + 1e-9:
            raise DemoBlocked("RISK_PER_TRADE", f"риск до стопа {out['risk_pct']}% > {L.max_risk_pct}%")
        if margin > free * L.max_margin_use + 1e-9:
            raise DemoBlocked("MARGIN_USE", f"маржа {margin:.2f} > {L.max_margin_use:.0%} свободной")
        if out["margin_level_after"] is not None and out["margin_level_after"] < L.min_margin_level:
            raise DemoBlocked("MARGIN_LEVEL", f"уровень маржи после открытия {out['margin_level_after']}% < {L.min_margin_level}%")
        if out["leverage_after"] > L.max_leverage + 1e-9:
            raise DemoBlocked("LEVERAGE", f"плечо после открытия {out['leverage_after']} > {L.max_leverage}")
        if L.max_position_usd is not None and notional_ccy > L.max_position_usd + 1e-9:
            raise DemoBlocked("POSITION_SIZE", f"номинал {notional_ccy:.2f} > лимита владельца {L.max_position_usd:.0f}")
        if L.max_trade_risk_usd is not None and risk_ccy > L.max_trade_risk_usd + 1e-9:
            raise DemoBlocked("RISK_PER_TRADE", f"убыток до стопа {risk_ccy:.2f} > ${L.max_trade_risk_usd:.0f} на сделку")
        if L.max_daily_loss_usd is not None and risk_ccy > L.max_daily_loss_usd + 1e-9:
            raise DemoBlocked("RISK_PER_TRADE", f"убыток до стопа {risk_ccy:.2f} > дневного лимита {L.max_daily_loss_usd:.0f}")
        budget = self.risk_budget(acc)
        out["risk_budget"] = budget
        if budget["remaining"] is None or risk_ccy > budget["remaining"] + 1e-9:
            raise DemoBlocked("RISK_BUDGET", f"риск до стопа {risk_ccy:.2f} > оставшегося дневного бюджета {budget['remaining']}")
        if d.sl and d.tp:
            rr = abs(d.tp - price) / abs(price - d.sl)
            out["rr"] = round(rr, 3)
            if rr < L.min_rr - 1e-9:
                raise DemoBlocked("MIN_RR", f"R:R {rr:.2f} < {L.min_rr}")
        if len(self._our_positions()) >= L.max_open_positions:
            raise DemoBlocked("OPEN_LIMIT", f"открыто позиций: лимит {L.max_open_positions}")
        return out

    def _daily_loss_check(self, acc) -> None:
        day0 = calendar.timegm(time.gmtime(self.ledger.clock())[:3] + (0, 0, 0)) * 1000
        pnl = sum((x["profit"] or 0) + (x["commission"] or 0) + (x["swap"] or 0) + (x["fee"] or 0)
                  for x in self.ledger.deals(day0))
        cap = float(_g(acc, "equity")) * self.limits.daily_loss_pct / 100
        if self.limits.max_daily_loss_usd is not None:
            cap = min(cap, self.limits.max_daily_loss_usd)
        if pnl <= -cap:
            self.emergency_stop(f"дневной убыток демо-контура {pnl:.2f} достиг лимита {cap:.2f}", close=False)
            raise DemoBlocked("DAILY_LOSS", "дневной лимит убытка достигнут — включена аварийная остановка")

    def _data_age_check(self, symbol: str, tick) -> float:
        """Котировка не старше лимита владельца. Метка из будущего свежестью не считается: нужен увиденный нами
        момент изменения тика (`MT5Client.freshness`). Расхождение модели часового пояса с живым сдвигом — отказ."""
        if self.c.server_clock.basis == "model_mismatch":
            raise DemoBlocked("TZ_MISMATCH", "живой сдвиг сервера не совпал с моделью часового пояса — проверьте время")
        fr = self.c.freshness(symbol, tick)
        age = fr.get("age_s")
        if age is None or age > self.limits.max_data_age_s:
            raise DemoBlocked("STALE_DATA", f"котировка не подтверждена как свежая (≤ {self.limits.max_data_age_s:.0f} с): "
                                            f"{fr.get('basis')}, возраст {age if age is None else round(age)}")
        return age

    def _margin_mode(self, acc) -> str:
        mm = _g(acc, "margin_mode")
        if mm == getattr(self.mt5, "ACCOUNT_MARGIN_MODE_RETAIL_HEDGING", 2):
            return "hedging"
        if mm == getattr(self.mt5, "ACCOUNT_MARGIN_MODE_RETAIL_NETTING", 0):
            return "netting"
        if mm == getattr(self.mt5, "ACCOUNT_MARGIN_MODE_EXCHANGE", 1):
            return "exchange"
        return "unknown"

    def _netting_check(self, d: Decision, acc) -> None:
        """На неттинговом счёте одна позиция на символ: наша заявка изменила бы ручную позицию владельца или
        слилась бы с нашей. Поэтому на символе с любой открытой позицией — отказ."""
        mode = self._margin_mode(acc)
        if mode == "hedging":
            return
        ps = self.mt5.positions_get(symbol=d.symbol) or ()
        if any(_g(p, "magic") != MAGIC for p in ps):
            raise DemoBlocked("NETTING_FOREIGN_POSITION", f"{d.symbol}: счёт {mode}, есть ручная позиция владельца — "
                                                          "заявка изменила бы её")
        if ps:
            raise DemoBlocked("NETTING_SYMBOL_BUSY", f"{d.symbol}: счёт {mode}, позиция уже открыта")

    def _position_risk(self, p) -> float:
        info = self.mt5.symbol_info(_g(p, "symbol"))
        sl = _g(p, "sl") or 0
        if info is None or not sl:
            return math.inf                                         # своя позиция без стопа — риск не ограничен
        return abs(_g(p, "price_open") - sl) / _g(info, "trade_tick_size") * _g(info, "trade_tick_value") * _g(p, "volume")

    def risk_budget(self, acc=None) -> dict:
        """Оставшийся дневной бюджет риска: лимит − реализованный убыток сегодня − плавающий убыток − риск до стопа
        открытых своих позиций. Без лимита в USD — бюджет не ограничен абсолютной суммой."""
        acc = acc if acc is not None else self.mt5.account_info()
        cap = float(_g(acc, "equity")) * self.limits.daily_loss_pct / 100
        if self.limits.max_daily_loss_usd is not None:
            cap = min(cap, self.limits.max_daily_loss_usd)
        day0 = calendar.timegm(time.gmtime(self.ledger.clock())[:3] + (0, 0, 0)) * 1000
        realized = sum((x["profit"] or 0) + (x["commission"] or 0) + (x["swap"] or 0) + (x["fee"] or 0)
                       for x in self.ledger.deals(day0))
        ours = self._our_positions()
        floating = sum(float(_g(p, "profit", 0.0) or 0.0) + float(_g(p, "swap", 0.0) or 0.0) for p in ours)
        open_risk = sum(self._position_risk(p) for p in ours)
        remaining = cap - max(0.0, -realized) - max(0.0, -floating) - open_risk
        return {"daily_cap": round(cap, 2), "realized_today": round(realized, 2), "floating": round(floating, 2),
                "open_risk_to_stops": round(open_risk, 2) if math.isfinite(open_risk) else None,
                "remaining": round(remaining, 2) if math.isfinite(remaining) else None, "positions": len(ours)}

    def _filling(self, info) -> int:
        m, fm = self.mt5, int(_g(info, "filling_mode") or 0)
        if fm & 1:                       # SYMBOL_FILLING_FOK
            return m.ORDER_FILLING_FOK
        if fm & 2:                       # SYMBOL_FILLING_IOC
            return m.ORDER_FILLING_IOC
        return m.ORDER_FILLING_RETURN

    # -------------------------------------------------------------------------------------------- действия
    def open(self, d: Decision) -> dict:
        if d.side not in ("buy", "sell"):
            raise ValueError("side: buy | sell")
        if self.ks.engaged:
            raise DemoBlocked("KILL_SWITCH", "аварийная остановка включена — новые позиции запрещены")
        acc, acc_info = self._guard()
        prev = self.ledger.get(d.decision_id)
        if prev is not None:
            if prev["state"] in ("pending", "unknown"):
                self.reconcile()
                prev = self.ledger.get(d.decision_id)
            return {"status": "duplicate", "intent": prev}
        if self._find_by_tag(d.tag):
            raise DemoBlocked("DUPLICATE_AT_BROKER", "у брокера уже есть сделка с этой меткой")
        self._daily_loss_check(acc)
        self._netting_check(d, acc)
        m = self.mt5
        info = self.c._select(d.symbol)
        tick = m.symbol_info_tick(d.symbol)
        price = _g(tick, "ask") if d.side == "buy" else _g(tick, "bid")
        if not price:
            raise DemoBlocked("NO_PRICE", "нет котировки")
        if self.c.feed_delay_s(info):
            raise DemoBlocked("DELAYED_FEED", f"{d.symbol}: поток сервера задержан — исполнение по нему запрещено")
        self._data_age_check(d.symbol, tick)
        self._check_symbol(d, info, price)
        risk = self._risk(d, info, acc, price)
        self.ledger.insert(d, risk)                                 # намерение записано ДО отправки
        req = {"action": m.TRADE_ACTION_DEAL, "symbol": d.symbol, "volume": d.volume,
               "type": m.ORDER_TYPE_BUY if d.side == "buy" else m.ORDER_TYPE_SELL, "price": price,
               "sl": d.sl or 0.0, "tp": d.tp or 0.0, "deviation": self.limits.deviation_points, "magic": MAGIC,
               "comment": d.tag, "type_time": m.ORDER_TIME_GTC, "type_filling": self._filling(info)}
        chk = m.order_check(req)
        if chk is None or _g(chk, "retcode") not in (0, m.TRADE_RETCODE_DONE):
            self.ledger.update(d.decision_id, state="rejected", retcode=_g(chk, "retcode") if chk else None,
                               error=str(_g(chk, "comment") if chk else m.last_error()))
            self.ledger.event("order_check_failed", {"decision": d.decision_id})
            return {"status": "rejected", "intent": self.ledger.get(d.decision_id)}
        self._guard()                                               # повторная проверка сразу перед отправкой
        res = m.order_send(req)
        if res is None:
            self.ledger.update(d.decision_id, state="unknown", error=str(m.last_error()))
            self.ledger.event("send_unknown", {"decision": d.decision_id})
            self.reconcile()
            return {"status": "unknown", "intent": self.ledger.get(d.decision_id)}
        rc = _g(res, "retcode")
        if rc in (m.TRADE_RETCODE_DONE, m.TRADE_RETCODE_DONE_PARTIAL):
            pos = next((p for p in self._our_positions(d.symbol) if _g(p, "comment") == d.tag), None)
            filled = float(_g(res, "volume", d.volume) or 0.0)
            partial = rc == m.TRADE_RETCODE_DONE_PARTIAL or filled + 1e-12 < d.volume
            self.ledger.update(d.decision_id, state="open", order_ticket=_g(res, "order"), retcode=rc,
                               price=_g(res, "price"), position_ticket=_g(pos, "ticket") if pos else None,
                               error=f"частичное исполнение: {filled} из {d.volume}" if partial else None)
            if partial:
                self.ledger.event("partial_fill", {"decision": d.decision_id, "filled": filled, "requested": d.volume})
            self.ledger.event("opened", {"decision": d.decision_id, "symbol": d.symbol, "side": d.side})
            return {"status": "open", "intent": self.ledger.get(d.decision_id)}
        self.ledger.update(d.decision_id, state="rejected", retcode=rc, error=str(_g(res, "comment")))
        return {"status": "rejected", "intent": self.ledger.get(d.decision_id)}

    def close(self, decision_id: str, *, reason: str = "") -> dict:
        self._guard()
        it = self.ledger.get(decision_id)
        if it is None or it["state"] != "open":
            raise DemoBlocked("NOT_OPEN", "позиция не открыта этим движком")
        return self._close_position(it, reason)

    def _close_position(self, it: dict, reason: str) -> dict:
        m = self.mt5
        pos = next((p for p in self._our_positions(it["symbol"]) if _g(p, "comment") == it["tag"]
                    or _g(p, "ticket") == it["position_ticket"]), None)
        if pos is None:
            self.reconcile()
            return {"status": "already_closed", "intent": self.ledger.get(it["decision_id"])}
        tick = m.symbol_info_tick(it["symbol"])
        buy = _g(pos, "type") == m.POSITION_TYPE_BUY
        req = {"action": m.TRADE_ACTION_DEAL, "symbol": it["symbol"], "volume": _g(pos, "volume"),
               "type": m.ORDER_TYPE_SELL if buy else m.ORDER_TYPE_BUY, "position": _g(pos, "ticket"),
               "price": _g(tick, "bid") if buy else _g(tick, "ask"), "deviation": self.limits.deviation_points,
               "magic": MAGIC, "comment": it["tag"], "type_time": m.ORDER_TIME_GTC,
               "type_filling": self._filling(self.c._select(it["symbol"]))}
        res = m.order_send(req)
        ok = res is not None and _g(res, "retcode") in (m.TRADE_RETCODE_DONE, m.TRADE_RETCODE_DONE_PARTIAL)
        self.ledger.event("close" if ok else "close_failed", {"decision": it["decision_id"], "reason": reason,
                                                               "retcode": _g(res, "retcode") if res else None})
        self.reconcile()
        return {"status": "closed" if ok else "close_failed", "intent": self.ledger.get(it["decision_id"])}

    def emergency_stop(self, reason: str, *, close: bool = True) -> dict:
        """Аварийная остановка: новые позиции запрещены (переживает перезапуск); свои позиции закрываются."""
        self.ks.engage(reason, by="mt5_demo_engine")
        self.ledger.event("emergency_stop", {"reason": reason, "close": close})
        closed = []
        if close:
            try:
                self._guard()
            except GuardDenied as e:
                return {"engaged": True, "closed": [], "note": f"закрытие не выполнено: {e}"}
            for it in self.ledger.intents(("open",)):
                closed.append(self._close_position(it, "emergency_stop")["status"])
        return {"engaged": True, "closed": closed}

    # ------------------------------------------------------------------------------------------- сверка
    def _find_by_tag(self, tag: str) -> bool:
        if any(_g(p, "comment") == tag for p in self._our_positions()):
            return True
        frm = self.ledger.clock() - 30 * 86400
        deals = self.mt5.history_deals_get(int(frm), int(self.ledger.clock() + 86400)) or ()
        return any(_g(x, "comment") == tag and _g(x, "magic") == MAGIC for x in deals)

    def reconcile(self, days: int = 30) -> dict:
        """Журнал ↔ терминал: состояния намерений, закрытые сделки (прибыль, комиссия, своп), чужие позиции."""
        m = self.mt5
        acc = m.account_info()
        if acc is not None:
            self.ledger.snapshot(acc)
        now = self.ledger.clock()
        deals = [x for x in (m.history_deals_get(int(now - days * 86400), int(now + 86400)) or ()) if _g(x, "magic") == MAGIC]
        by_tag: dict[str, list] = {}
        for x in deals:
            by_tag.setdefault(_g(x, "comment"), []).append(x)
            entry = {getattr(m, "DEAL_ENTRY_IN", 0): "in", getattr(m, "DEAL_ENTRY_OUT", 1): "out"}.get(_g(x, "entry"), "other")
            self.ledger.add_deal({"deal_ticket": _g(x, "ticket"), "position_ticket": _g(x, "position_id"),
                                  "tag": _g(x, "comment"), "symbol": _g(x, "symbol"), "entry": entry,
                                  "side": "buy" if _g(x, "type") == m.DEAL_TYPE_BUY else "sell",
                                  "volume": _g(x, "volume"), "price": _g(x, "price"), "profit": _g(x, "profit"),
                                  "commission": _g(x, "commission"), "swap": _g(x, "swap"), "fee": _g(x, "fee", 0.0),
                                  "time_ms": _g(x, "time_msc"), "reason": _g(x, "reason")})
        open_tags = {_g(p, "comment"): p for p in self._our_positions()}
        changed = []
        for it in self.ledger.intents(("pending", "unknown", "open")):
            if it["tag"] in open_tags:
                if it["state"] != "open":
                    self.ledger.update(it["decision_id"], state="open",
                                       position_ticket=_g(open_tags[it["tag"]], "ticket"))
                    changed.append((it["decision_id"], "open"))
            elif any(self._entry_out(x) for x in by_tag.get(it["tag"], [])) or (
                    it["position_ticket"] and any(_g(x, "position_id") == it["position_ticket"] and self._entry_out(x)
                                                  for x in deals)):
                self.ledger.update(it["decision_id"], state="closed")
                changed.append((it["decision_id"], "closed"))
            elif it["state"] in ("pending", "unknown") and not by_tag.get(it["tag"]):
                self.ledger.update(it["decision_id"], state="rejected", error="у брокера сделки нет (сверка)")
                changed.append((it["decision_id"], "rejected"))
        foreign = [_g(p, "ticket") for p in (m.positions_get() or ()) if _g(p, "magic") != MAGIC]
        if changed or foreign:
            self.ledger.event("reconcile", {"changed": changed, "foreign_positions": len(foreign)})
        return {"changed": changed, "foreign_positions": len(foreign), "deals": len(deals)}

    def _entry_out(self, x) -> bool:
        return _g(x, "entry") == getattr(self.mt5, "DEAL_ENTRY_OUT", 1)

    def recover(self) -> dict:
        """После потери соединения: переподключение и сверка; новых сделок до успешной сверки нет."""
        self.c.connect()
        return self.reconcile()

    # ------------------------------------------------------------------------------------------- отчёт
    def report(self) -> dict:
        deals = self.ledger.deals()
        closed = [x for x in deals if x["entry"] == "out"]
        tags = {i["tag"]: i for i in self.ledger.intents()}
        net = lambda x: (x["profit"] or 0) + (x["commission"] or 0) + (x["swap"] or 0) + (x["fee"] or 0)  # noqa: E731
        by_symbol: dict[str, dict] = {}
        for x in deals:
            s = by_symbol.setdefault(x["symbol"], {"trades": 0, "net": 0.0, "commission": 0.0, "swap": 0.0})
            s["net"] += net(x)
            s["commission"] += x["commission"] or 0
            s["swap"] += x["swap"] or 0
            s["trades"] += x["entry"] == "out"
        curve = self.ledger.equity_curve()
        peak, mdd = 0.0, 0.0
        for p in curve:
            e = p["equity"] or 0
            peak = max(peak, e)
            if peak:
                mdd = max(mdd, (peak - e) / peak * 100)
        last = curve[-1] if curve else {}
        return {"contour": CONTOUR, "balance": last.get("balance"), "equity": last.get("equity"),
                "net_pnl": round(sum(net(x) for x in deals), 2),
                "fees": round(sum((x["commission"] or 0) + (x["fee"] or 0) for x in deals), 2),
                "swaps": round(sum(x["swap"] or 0 for x in deals), 2), "max_drawdown_pct": round(mdd, 3),
                "open": [{k: i[k] for k in ("decision_id", "symbol", "side", "volume", "sl", "tp", "strategy",
                                            "reason", "agents", "price")} for i in self.ledger.intents(("open",))],
                "closed_trades": [{"symbol": x["symbol"], "net": round(net(x), 2), "time_ms": x["time_ms"],
                                   "strategy": tags.get(x["tag"], {}).get("strategy"),
                                   "reason": tags.get(x["tag"], {}).get("reason")} for x in closed],
                "by_symbol": by_symbol, "kill_switch": self.ks.state(), "real_money": False}
