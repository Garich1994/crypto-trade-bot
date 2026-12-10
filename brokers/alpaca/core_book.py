"""Alpaca Shadow — профиль CORE: виртуальные книги портфельных моделей (систематическое инвестирование).

ЗАЯВОК НЕТ. Как и весь теневой отдел, профиль только читает рынок через :class:`~brokers.alpaca.shadow_desk.ReadOnlyHTTP`
(календарь биржи, дневные свечи IEX — сырые и с поправкой ``adjustment=all``, корпоративные действия) и ведёт свой
журнал в тех же файлах ``~/cp-private/alpaca/shadow_desk.db`` — в ОТДЕЛЬНЫХ таблицах ``core_*`` (добавлены к схеме,
старые таблицы и книга ``control_ew_etf`` не меняются; старый код новые таблицы не читает).

Профиль CORE (предрегистрация strategy_lab/core_def.py, раздел SHADOW):
  * только лонг, без плеча, ПОЛНЫЕ целевые веса, деньги разрешены, дробные акции (6 знаков); лимиты владельца
    OWNER_CAPS Alpaca Paper к профилю не применяются — они не меняются и по-прежнему действуют для книги
    ``control_ew_etf``; исполнитель Alpaca Paper не импортируется и не вызывается;
  * капитал книги — капитал ``control_ew_etf`` (средства paper-счёта при её регистрации), иначе ``--capital`` или
    средства paper-счёта (только чтение) — одинаковый у всех книг CORE;
  * решение — по поправленным закрытиям IEX до и включая сессию решения (последняя сессия месяца; первая — сессия
    регистрации книги); веса — `strategy_lab/core_models.py` (те же функции, что в исследовании); доля денег модели
    держится в BIL; заявки — на открытие следующей сессии;
  * исполнение — открытие сессии IEX ± (половина спреда + проскальзывание), сначала продажи, покупки ограничены
    деньгами; оценка — закрытие IEX; дивиденды — официальные корпоративные действия Alpaca (cash_dividend) на дату
    ex-date держателям на закрытие предыдущей сессии; сплиты — пересчёт числа акций (и ожидающих заявок).

Это исследовательские модели и эталоны (benchmark / managed beta experiment), а НЕ подтверждённые стратегии: правила
книги после старта не меняются (новые правила — новая книга, новый strategy_id). Результат виртуальный.
"""
from __future__ import annotations

import json
import math
import sqlite3
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone

import numpy as np

from strategy_lab import core_models as CM

PROFILE = "core"
PROFILE_VERSION = "core-1"
CASH_ETF = "BIL"
MIN_TRADE_USD = 1.0                    # меньше — заявка не создаётся (минимальная дробная заявка Alpaca — 1 USD)
QTY_DP = 6
CAL_DAYS = 460                         # календарь и свечи: ≥ 13 закрытий месяца и ≥ 260 сессий для моделей
LABEL_CONTROL = "контроль CORE · benchmark"
LABEL_MODEL = "исследовательская модель · benchmark / managed beta experiment"
LABEL_COMPARISON = "исследовательская модель (сравнение) · benchmark / managed beta experiment"

CORE_SCHEMA = """
CREATE TABLE IF NOT EXISTS core_books (strategy_id TEXT PRIMARY KEY, model TEXT NOT NULL, version TEXT NOT NULL,
  role TEXT NOT NULL, universe TEXT NOT NULL, rule TEXT NOT NULL, capital_usd REAL NOT NULL, capital_source TEXT NOT NULL,
  cash_usd REAL NOT NULL, start_session TEXT NOT NULL, registered_at INTEGER NOT NULL, params TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS core_rebalances (rebalance_id TEXT PRIMARY KEY, strategy_id TEXT NOT NULL,
  decision_session TEXT NOT NULL, decided_at INTEGER NOT NULL, fill_session TEXT, state TEXT NOT NULL,
  weights TEXT NOT NULL, plan TEXT NOT NULL, note TEXT, UNIQUE (strategy_id, decision_session));
CREATE TABLE IF NOT EXISTS core_orders (order_id TEXT PRIMARY KEY, rebalance_id TEXT NOT NULL, strategy_id TEXT NOT NULL,
  symbol TEXT NOT NULL, side TEXT NOT NULL, qty REAL NOT NULL, fill_session TEXT NOT NULL, state TEXT NOT NULL,
  reason TEXT, created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS core_fills (order_id TEXT PRIMARY KEY, strategy_id TEXT NOT NULL, symbol TEXT NOT NULL,
  side TEXT NOT NULL, qty REAL NOT NULL, session TEXT NOT NULL, ref_px REAL NOT NULL, fill_px REAL NOT NULL,
  half_spread_bps REAL NOT NULL, slippage_bps REAL NOT NULL, cost_usd REAL NOT NULL, realized_usd REAL,
  recorded_at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS core_positions (strategy_id TEXT NOT NULL, symbol TEXT NOT NULL, qty REAL NOT NULL,
  cost_usd REAL NOT NULL, last_px REAL, last_session TEXT, PRIMARY KEY (strategy_id, symbol));
CREATE TABLE IF NOT EXISTS core_marks (strategy_id TEXT NOT NULL, session TEXT NOT NULL, cash_usd REAL NOT NULL,
  value_usd REAL NOT NULL, equity_usd REAL NOT NULL, weights TEXT, stale TEXT, PRIMARY KEY (strategy_id, session));
CREATE TABLE IF NOT EXISTS core_corp_actions (strategy_id TEXT NOT NULL, action_id TEXT NOT NULL, symbol TEXT NOT NULL,
  kind TEXT NOT NULL, ex_date TEXT NOT NULL, applied_session TEXT NOT NULL, rate REAL NOT NULL, eligible_qty REAL NOT NULL,
  cash_usd REAL NOT NULL, qty_after REAL NOT NULL, recorded_at INTEGER NOT NULL, PRIMARY KEY (strategy_id, action_id));
CREATE TRIGGER IF NOT EXISTS core_fills_no_update BEFORE UPDATE ON core_fills BEGIN SELECT RAISE(ABORT, 'fills immutable'); END;
CREATE TRIGGER IF NOT EXISTS core_fills_no_delete BEFORE DELETE ON core_fills BEGIN SELECT RAISE(ABORT, 'fills immutable'); END;
CREATE TRIGGER IF NOT EXISTS core_ca_no_update BEFORE UPDATE ON core_corp_actions BEGIN SELECT RAISE(ABORT, 'actions immutable'); END;
CREATE TRIGGER IF NOT EXISTS core_ca_no_delete BEFORE DELETE ON core_corp_actions BEGIN SELECT RAISE(ABORT, 'actions immutable'); END;
CREATE TRIGGER IF NOT EXISTS core_rebalances_kept BEFORE DELETE ON core_rebalances BEGIN SELECT RAISE(ABORT, 'rebalances kept'); END;
"""


def migrate(con: sqlite3.Connection) -> None:
    """Аддитивная миграция журнала: только новые таблицы и триггеры (CREATE … IF NOT EXISTS)."""
    con.executescript(CORE_SCHEMA)
    con.execute("INSERT OR IGNORE INTO meta VALUES ('core_profile', ?)", (PROFILE_VERSION,))


def has_core(con: sqlite3.Connection) -> bool:
    return con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='core_books'").fetchone() is not None


# ============================================================================================ модели
#: результаты исторического прогона пакета (docs/CORE_PORTFOLIO.md, отчёт core-run-20261210): только метка для
#: панели, на правила книги не влияет
RESEARCH_VERDICT = {"A": "benchmark_worthy", "B": "benchmark_worthy", "C": "benchmark_worthy", "D": "benchmark_worthy",
                    "E": "benchmark_worthy", "F": "benchmark_worthy", "HRP": "benchmark_worthy"}
RESEARCH_ADD_ON = {"C": False, "D": False, "E": False, "F": False, "HRP": False}


@dataclass(frozen=True)
class CoreModel:
    """Модель CORE с интерфейсом Strategy теневого отдела (`target_weights(panel)`), профиль core."""
    model: str
    strategy_id: str
    role: str                       # control | model | comparison
    rule: str
    version: str = "1"
    rebalance: str = "monthly"
    profile: str = PROFILE
    universe: tuple = field(default=())
    lookback_sessions: int = 1

    @property
    def kind(self) -> str:
        return "control" if self.role == "control" else "research"

    @property
    def label(self) -> str:
        return {"control": LABEL_CONTROL, "model": LABEL_MODEL}.get(self.role, LABEL_COMPARISON)

    def target_weights(self, panel) -> dict[str, float]:
        """Панель поправленных свечей (`shadow_desk.Panel`) до и включая сессию решения → веса; деньги — BIL."""
        names = [s for s in self.universe]
        days = list(panel.sessions)
        mat = np.full((len(days), len(names)), np.nan)
        pos = {d: i for i, d in enumerate(days)}
        for j, s in enumerate(names):
            for b in panel.bars.get(s, ()):
                if b.day in pos:
                    mat[pos[b.day], j] = b.c
        mat = _ffill(mat)
        keep = np.all(np.isfinite(mat), axis=1)
        if not keep.any():
            raise CM.NotEnoughHistory("нет общей истории")
        first = int(np.argmax(keep))
        days, mat = days[first:], mat[first:]
        w = CM.target(self.model, days, mat, names, cash_col=CASH_ETF)
        w = {k: float(v) for k, v in w.items() if v > 0}
        rest = 1.0 - sum(w.values())
        if rest > 1e-9:
            w[CASH_ETF] = w.get(CASH_ETF, 0.0) + rest
        return w


def _ffill(a: np.ndarray) -> np.ndarray:
    out = a.copy()
    for j in range(out.shape[1]):
        last = np.nan
        for i in range(out.shape[0]):
            if np.isfinite(out[i, j]):
                last = out[i, j]
            else:
                out[i, j] = last
    return out


def _u(model: str) -> tuple:
    return tuple(dict.fromkeys(CM.MODEL_UNIVERSE[model] + (CASH_ETF,)))


CORE_MODELS = (
    CoreModel("A", "core_ew6", "control", "Контроль CORE: равные веса 6 ETF (SPY, EFA, IEF, TLT, GLD, VNQ), пересмотр "
              "в последнюю сессию месяца", universe=_u("A"), lookback_sessions=CM.LOOKBACK_SESSIONS["A"]),
    CoreModel("B", "core_6040", "control", "Контроль CORE: 60/40 — акции SPY 60 %, облигации IEF 40 %, ежемесячно",
              universe=_u("B"), lookback_sessions=CM.LOOKBACK_SESSIONS["B"]),
    CoreModel("C", "core_gtaa5", "model", "GTAA (Faber): SPY, EFA, IEF, VNQ, GLD по 20 %; доля удерживается, если "
              "закрытие месяца выше SMA 10 закрытий месяца, иначе — деньги (BIL)", universe=_u("C"),
              lookback_sessions=CM.LOOKBACK_SESSIONS["C"]),
    CoreModel("D", "core_gem", "model", "Dual Momentum GEM (Antonacci): если доходность SPY за 12 мес. выше, чем у "
              "денег (BIL), — 100 % в лучший из SPY и EFA за 12 мес., иначе 100 % IEF", universe=_u("D"),
              lookback_sessions=CM.LOOKBACK_SESSIONS["D"]),
    CoreModel("E", "core_invvol6", "model", "Обратная волатильность 6 ETF (std 63 дневных лог-доходностей)",
              universe=_u("E"), lookback_sessions=CM.LOOKBACK_SESSIONS["E"]),
    CoreModel("F", "core_voltgt", "model", "Таргет волатильности 10 %: 6 ETF по 1/6 × min(1, 10 % / EWMA-волатильность "
              "базы, λ 0.94), остальное — деньги (BIL)", universe=_u("F"), lookback_sessions=CM.LOOKBACK_SESSIONS["F"]),
    CoreModel("HRP", "core_hrp6", "comparison", "HRP (López de Prado) на 6 ETF, ковариация 252 сессий — сравнение, "
              "лучше не предполагается", universe=_u("HRP"), lookback_sessions=CM.LOOKBACK_SESSIONS["HRP"]),
)


def validate_core(models) -> None:
    ids = [m.strategy_id for m in models]
    if len(set(ids)) != len(ids):
        raise ValueError("повтор strategy_id в профиле CORE")
    for m in models:
        if m.profile != PROFILE or m.rebalance != "monthly" or m.role not in ("control", "model", "comparison"):
            raise ValueError(f"{m.strategy_id}: профиль core, ежемесячно, роль control|model|comparison")
        if m.model not in CM.MODEL_UNIVERSE or CASH_ETF not in m.universe:
            raise ValueError(f"{m.strategy_id}: неизвестная модель или нет BIL для денег")


def validate_core_weights(m: CoreModel, w: dict) -> dict[str, float]:
    out = {}
    for k, v in (w or {}).items():
        v = float(v)
        if k not in m.universe:
            raise ValueError(f"{m.strategy_id}: {k} вне вселенной")
        if not math.isfinite(v) or v < 0:
            raise ValueError(f"{m.strategy_id}: вес {k}={v} — только лонг")
        if v > 1e-12:
            out[k] = v
    if sum(out.values()) > 1 + 1e-9:
        raise ValueError(f"{m.strategy_id}: сумма весов > 1 — плечо запрещено")
    return out


def _floor(x: float) -> float:
    return math.floor(x * 10 ** QTY_DP + 1e-9) / 10 ** QTY_DP


# ============================================================================================ отдел CORE
class CoreDesk:
    """Шаг профиля CORE внутри прохода теневого отдела. Все данные читаются ДО изменений журнала; каждое изменение —
    одна транзакция; повтор прохода ничего не дублирует."""

    def __init__(self, source, journal, *, costs, capital_usd: float | None = None, models=None,
                 wait_sessions: int = 3, grace_ms: int = 20 * 60 * 1000):
        self.src, self.j, self.costs = source, journal, costs
        self.models = tuple(models if models is not None else CORE_MODELS)
        validate_core(self.models)
        self.capital_usd = capital_usd
        self.wait, self.grace = wait_sessions, grace_ms

    # ---------------------------------------------------------------- один шаг
    def step(self, now_ms: int) -> dict:
        today = datetime.fromtimestamp(now_ms / 1000, tz=timezone.utc).date()
        start = today - timedelta(days=CAL_DAYS)
        need = self._earliest_needed()
        if need:
            start = min(start, date.fromisoformat(need) - timedelta(days=7))
        cal = self.src.calendar(start, today + timedelta(days=14))
        done = [s for s in cal if s.close_ms + self.grace <= now_ms]
        rep: dict = {"status": "ok", "profile": PROFILE_VERSION, "fills": 0, "canceled": 0, "marks": 0,
                     "dividends": 0, "splits": 0, "rebalances": [], "waiting": []}
        if not done:
            rep["status"] = "no_sessions"
            return rep
        universe = sorted({u for m in self.models for u in m.universe})
        raw = self.src.daily_bars(universe, start, now_ms / 1000)
        adj = self.src.daily_bars(universe, start, now_ms / 1000, adjustment="all")
        last = done[-1].day
        for m in self.models:
            self._ensure_book(m, last)
        ca_from = date.fromisoformat(self._earliest_needed() or last) - timedelta(days=31)
        acts = self.src.corporate_actions(universe, ca_from, date.fromisoformat(last))
        days = [s.day for s in cal]
        done_days = [s.day for s in done]
        for b in self.j.q("SELECT strategy_id FROM core_books ORDER BY strategy_id"):
            r = self._advance(b["strategy_id"], raw, acts, done_days)
            for k in ("fills", "canceled", "marks", "dividends", "splits"):
                rep[k] += r[k]
        for m in self.models:
            r = self._rebalance(m, raw, adj, cal, days, done_days, now_ms)
            if r:
                (rep["waiting"] if r.get("state") == "waiting" else rep["rebalances"]).append(r)
        rep["reconcile"] = self.reconcile()
        rep["last_session"] = last
        return rep

    def _earliest_needed(self) -> str | None:
        rows = self.j.q("SELECT MIN(fill_session) AS d FROM core_orders WHERE state='pending'")
        cands = [rows[0]["d"]] if rows and rows[0]["d"] else []
        for b in self.j.q("SELECT strategy_id, start_session FROM core_books"):
            m = self.j.q("SELECT MAX(session) AS d FROM core_marks WHERE strategy_id=?", (b["strategy_id"],))
            cands.append(m[0]["d"] if m and m[0]["d"] else b["start_session"])
        return min(cands) if cands else None

    def _ensure_book(self, m: CoreModel, start_session: str) -> None:
        have = self.j.q("SELECT version FROM core_books WHERE strategy_id=?", (m.strategy_id,))
        if have:
            if have[0]["version"] != m.version:
                raise ValueError(f"{m.strategy_id}: версия {m.version} ≠ версии книги {have[0]['version']} — новые "
                                 "правила регистрируются новой книгой")
            return
        cap, src = self._capital()
        with self.j.tx() as c:
            cur = c.execute("INSERT OR IGNORE INTO core_books VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                            (m.strategy_id, m.model, m.version, m.role, json.dumps(list(m.universe)), m.rule,
                             cap, src, cap, start_session, self.j.ms(),
                             json.dumps({"profile": PROFILE_VERSION, "cash_etf": CASH_ETF, "min_trade_usd": MIN_TRADE_USD,
                                         "qty_decimals": QTY_DP, "costs": {"half_spread_bps": self.costs.half_spread_bps,
                                                                           "slippage_bps": self.costs.slippage_bps},
                                         "owner_caps": "не применяются (профиль core)"}, ensure_ascii=False)))
            if cur.rowcount:
                self.j.event("core_book_registered", {"version": m.version, "model": m.model, "role": m.role,
                                                      "capital_usd": cap, "source": src,
                                                      "start_session": start_session}, m.strategy_id, con=c)

    def _capital(self) -> tuple[float, str]:
        if self.capital_usd is not None:
            cap, src = float(self.capital_usd), "parameter"
        else:
            r = self.j.q("SELECT capital_usd FROM books WHERE strategy_id='control_ew_etf'")
            if r:
                cap, src = float(r[0]["capital_usd"]), "control_ew_etf_capital"
            else:
                cap, src = self.src.paper_equity(), "paper_equity_at_start"
        if not (math.isfinite(cap) and cap > 0):
            raise ValueError("капитал книги CORE не определён")
        return round(cap, 2), src

    # ---------------------------------------------------------------- исполнение, корпоративные действия, оценка
    def _advance(self, sid: str, raw, acts: list[dict], done_days: list[str]) -> dict:
        out = {"fills": 0, "canceled": 0, "marks": 0, "dividends": 0, "splits": 0}
        book = self.j.q("SELECT * FROM core_books WHERE strategy_id=?", (sid,))[0]
        lm = self.j.q("SELECT MAX(session) AS d FROM core_marks WHERE strategy_id=?", (sid,))[0]["d"]
        todo = [d for d in done_days if d >= book["start_session"] and (lm is None or d > lm)]
        for d in todo:
            held = {r["symbol"] for r in self.j.q("SELECT symbol FROM core_positions WHERE strategy_id=? AND qty>0", (sid,))}
            pend = {r["symbol"] for r in self.j.q("SELECT symbol FROM core_orders WHERE strategy_id=? AND "
                                                  "state='pending' AND fill_session<=?", (sid, d))}
            after = sum(1 for x in done_days if x > d)
            wait = [s for s in held | pend if d not in (raw.get(s) or {}) and not _later_bar(raw, s, d)
                    and after < self.wait]
            if wait:
                break                                   # свеча сессии ещё может прийти — оценка ждёт
            with self.j.tx() as c:
                r = self._actions(c, sid, d, acts)
                out["dividends"] += r[0]
                out["splits"] += r[1]
                f, k = self._fills(c, sid, d, raw, done_days)
                out["fills"] += f
                out["canceled"] += k
                self._mark(c, sid, d, raw)
                out["marks"] += 1
        return out

    def _actions(self, c, sid: str, d: str, acts: list[dict]) -> tuple[int, int]:
        """Корпоративные действия с ex-date ≤ d, ещё не учтённые книгой (до исполнений сессии d).

        Право — у позиции на закрытие сессии перед ex-date: «текущая позиция − исполнения с ex-date» (так же верно и
        для действия, опубликованного с опозданием). Дивиденд — деньги на эту позицию; сплит — она × коэффициент,
        и заявки, рассчитанные до ex-date, пересчитываются. Нет права — действие не записывается."""
        nd = ns = 0
        start = c.execute("SELECT start_session FROM core_books WHERE strategy_id=?", (sid,)).fetchone()[0]
        for a in sorted(acts, key=lambda x: (x["ex_date"], x["id"])):
            if a["ex_date"] > d or a["ex_date"] <= start:
                continue
            if c.execute("SELECT 1 FROM core_corp_actions WHERE strategy_id=? AND action_id=?", (sid, a["id"])).fetchone():
                continue
            pos = c.execute("SELECT qty FROM core_positions WHERE strategy_id=? AND symbol=?",
                            (sid, a["symbol"])).fetchone()
            q_now = float(pos["qty"]) if pos else 0.0
            since = c.execute("SELECT COALESCE(SUM(CASE side WHEN 'buy' THEN qty ELSE -qty END), 0) FROM core_fills "
                              "WHERE strategy_id=? AND symbol=? AND session>=?", (sid, a["symbol"], a["ex_date"])).fetchone()[0]
            eligible = round(q_now - float(since), QTY_DP)
            if eligible <= 0:
                continue
            if a["kind"] == "cash_dividend":
                cash, q1 = eligible * float(a["rate"]), q_now
                c.execute("UPDATE core_books SET cash_usd=cash_usd+? WHERE strategy_id=?", (cash, sid))
                nd += 1
            else:
                ratio = float(a["rate"])
                cash, q1 = 0.0, round(q_now + eligible * (ratio - 1.0), QTY_DP)
                c.execute("UPDATE core_positions SET qty=? WHERE strategy_id=? AND symbol=?", (q1, sid, a["symbol"]))
                c.execute("UPDATE core_orders SET qty=ROUND(qty*?, 6), updated_at=? WHERE strategy_id=? AND symbol=? "
                          "AND state='pending' AND rebalance_id IN (SELECT rebalance_id FROM core_rebalances WHERE "
                          "strategy_id=? AND decision_session<?)",
                          (ratio, self.j.ms(), sid, a["symbol"], sid, a["ex_date"]))
                ns += 1
            c.execute("INSERT INTO core_corp_actions VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                      (sid, a["id"], a["symbol"], a["kind"], a["ex_date"], d, float(a["rate"]), eligible, cash, q1,
                       self.j.ms()))
            self.j.event("core_corporate_action", {"symbol": a["symbol"], "kind": a["kind"], "ex_date": a["ex_date"],
                                                   "applied_session": d, "eligible_qty": eligible,
                                                   "cash_usd": round(cash, 4)}, sid, con=c)
        return nd, ns

    def _fills(self, c, sid: str, d: str, raw, done_days: list[str]) -> tuple[int, int]:
        bps = self.costs.per_side_bps / 1e4
        filled = canceled = 0
        pend = c.execute("SELECT * FROM core_orders WHERE strategy_id=? AND state='pending' AND fill_session<=? "
                         "ORDER BY CASE side WHEN 'sell' THEN 0 ELSE 1 END, symbol", (sid, d)).fetchall()
        for o in pend:
            b = (raw.get(o["symbol"]) or {}).get(d)
            if b is None:
                waited = sum(1 for x in done_days if o["fill_session"] <= x <= d)
                if waited >= self.wait:
                    self._cancel(c, o, "NO_DATA", f"нет дневной свечи IEX {waited} сессий с {o['fill_session']}")
                    canceled += 1
                continue
            r = self._fill(c, dict(o), b, d, bps)
            filled += r == "filled"
            canceled += r == "canceled"
        return filled, canceled

    def _cancel(self, c, o, code: str, why: str) -> None:
        c.execute("UPDATE core_orders SET state='canceled', reason=?, updated_at=? WHERE order_id=? AND state='pending'",
                  (f"{code}: {why}", self.j.ms(), o["order_id"]))
        self.j.event("core_order_canceled", {"order_id": o["order_id"], "code": code, "why": why}, o["strategy_id"], con=c)

    def _fill(self, c, o: dict, b, d: str, bps: float) -> str:
        sid, sym = o["strategy_id"], o["symbol"]
        book = c.execute("SELECT cash_usd FROM core_books WHERE strategy_id=?", (sid,)).fetchone()
        pos = c.execute("SELECT qty, cost_usd FROM core_positions WHERE strategy_id=? AND symbol=?", (sid, sym)).fetchone()
        q0, cost0 = (float(pos["qty"]), float(pos["cost_usd"])) if pos else (0.0, 0.0)
        qty, note = float(o["qty"]), []
        if d != o["fill_session"]:
            note.append(f"исполнено позже: нет свечи {o['fill_session']}")
        if o["side"] == "buy":
            px = b.o * (1 + bps)
            room = _floor(float(book["cash_usd"]) / px)
            if room < qty:
                note.append(f"денег меньше цели — {qty:g} → {room:g} акций")
                qty = room
            if qty <= 0 or qty * px < MIN_TRADE_USD * 0.5:
                self._cancel(c, o, "NO_CASH", "; ".join(note) or "нулевой объём")
                return "canceled"
            cash = float(book["cash_usd"]) - qty * px
            q1, cost1, realized = q0 + qty, cost0 + qty * px, None
        else:
            px = b.o * (1 - bps)
            if qty > q0 + 1e-9:
                note.append(f"продажа не больше остатка — {qty:g} → {q0:g}")
                qty = q0
            if qty <= 0:
                self._cancel(c, o, "NO_POSITION", "позиции нет")
                return "canceled"
            avg = cost0 / q0 if q0 else 0.0
            realized = (px - avg) * qty
            q1 = round(q0 - qty, QTY_DP)
            cost1 = cost0 - avg * qty if q1 > 0 else 0.0
            cash = float(book["cash_usd"]) + qty * px
        c.execute("INSERT INTO core_fills VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                  (o["order_id"], sid, sym, o["side"], qty, d, b.o, px, self.costs.half_spread_bps,
                   self.costs.slippage_bps, qty * b.o * bps, realized, self.j.ms()))
        if q1 > 0:
            c.execute("INSERT INTO core_positions VALUES (?,?,?,?,?,?) ON CONFLICT(strategy_id, symbol) DO UPDATE SET "
                      "qty=excluded.qty, cost_usd=excluded.cost_usd", (sid, sym, q1, cost1, b.o, d))
        else:
            c.execute("DELETE FROM core_positions WHERE strategy_id=? AND symbol=?", (sid, sym))
        c.execute("UPDATE core_books SET cash_usd=? WHERE strategy_id=?", (cash, sid))
        c.execute("UPDATE core_orders SET state='filled', reason=?, updated_at=? WHERE order_id=?",
                  ("; ".join(note) or None, self.j.ms(), o["order_id"]))
        return "filled"

    def _mark(self, c, sid: str, d: str, raw) -> None:
        cash = float(c.execute("SELECT cash_usd FROM core_books WHERE strategy_id=?", (sid,)).fetchone()[0])
        value, stale, vals = 0.0, [], {}
        for p in c.execute("SELECT * FROM core_positions WHERE strategy_id=? AND qty>0", (sid,)).fetchall():
            ser = raw.get(p["symbol"]) or {}
            b = ser.get(d)
            if b is None:
                prior = [x for x in ser if x <= d]
                px = ser[max(prior)].c if prior else (p["last_px"] or p["cost_usd"] / p["qty"])
                stale.append(p["symbol"])
            else:
                px = b.c
            v = float(p["qty"]) * px
            vals[p["symbol"]] = v
            value += v
            c.execute("UPDATE core_positions SET last_px=?, last_session=? WHERE strategy_id=? AND symbol=?",
                      (px, d, sid, p["symbol"]))
        eq = cash + value
        w = {k: round(v / eq, 5) for k, v in sorted(vals.items())} if eq > 0 else {}
        c.execute("INSERT OR IGNORE INTO core_marks VALUES (?,?,?,?,?,?,?)",
                  (sid, d, cash, value, eq, json.dumps(w), json.dumps(stale) if stale else None))

    # ---------------------------------------------------------------- пересмотр
    def _rebalance(self, m: CoreModel, raw, adj, cal, days: list[str], done_days: list[str], now: int) -> dict | None:
        from brokers.alpaca.shadow_desk import Panel
        book = self.j.q("SELECT * FROM core_books WHERE strategy_id=?", (m.strategy_id,))[0]
        recorded = {r["decision_session"] for r in self.j.q("SELECT decision_session FROM core_rebalances WHERE "
                                                             "strategy_id=?", (m.strategy_id,))}
        nxt = {days[i]: days[i + 1] for i in range(len(days) - 1)}
        sched = [d for d in done_days if d >= book["start_session"]
                 and (d == book["start_session"] or (d in nxt and nxt[d][:7] != d[:7]))]
        todo = [d for d in sched if d not in recorded]
        if not todo:
            return None
        for d in todo[:-1]:
            self._record(m, d, "skipped", {}, {"orders": [], "rows": {}},
                         "пропущена: к проходу наступила более поздняя дата пересмотра (ПК был выключен)", now, None)
        d = todo[-1]
        lm = self.j.q("SELECT MAX(session) AS d FROM core_marks WHERE strategy_id=?", (m.strategy_id,))[0]["d"]
        after = sum(1 for x in done_days if x > d)
        if lm is None or lm < d:                        # сначала исполнение и оценка сессии решения
            if after < self.wait:
                return {"strategy_id": m.strategy_id, "decision_session": d, "state": "waiting", "why": "mark"}
            return self._record(m, d, "skipped", {}, {"orders": [], "rows": {}},
                                f"нет оценки книги за сессию решения ({after} сессий ожидания)", now, None)
        idx = {x: i for i, x in enumerate(done_days)}
        missing, stale = [], []
        for u in m.universe:
            ser = adj.get(u) or {}
            if d in ser:
                continue
            prior = [x for x in ser if x <= d]
            if not prior or idx.get(d, 0) - idx.get(max(prior), -99) > self.wait:
                stale.append(u)
            elif not _later_bar(adj, u, d):
                missing.append(u)
        if missing and after < self.wait:
            return {"strategy_id": m.strategy_id, "decision_session": d, "state": "waiting", "stale_symbols": missing}
        if stale:
            return self._record(m, d, "skipped", {}, {"orders": [], "rows": {}},
                                f"stale_data: нет свежих поправленных свечей IEX: {', '.join(stale)}", now, None)
        panel = Panel.cut(d, [x for x in days if x <= d], adj, m.universe)
        try:
            weights = validate_core_weights(m, m.target_weights(panel))
        except CM.NotEnoughHistory as e:
            return self._record(m, d, "skipped", {}, {"orders": [], "rows": {}}, f"history: {e}", now, None)
        plan = self._plan(m, d, weights, raw)
        fill = next((x.day for x in cal if x.open_ms > now), None)
        if fill is None:
            raise RuntimeError("календарь биржи не содержит следующей сессии")
        return self._record(m, d, "planned" if plan["orders"] else "no_change", weights, plan, None, now, fill)

    def _plan(self, m: CoreModel, d: str, weights: dict, raw) -> dict:
        sid = m.strategy_id
        cash = float(self.j.q("SELECT cash_usd FROM core_books WHERE strategy_id=?", (sid,))[0]["cash_usd"])
        held = {r["symbol"]: float(r["qty"]) for r in self.j.q("SELECT symbol, qty FROM core_positions WHERE "
                                                               "strategy_id=? AND qty>0", (sid,))}
        px = {}
        for s in set(weights) | set(held):
            ser = raw.get(s) or {}
            prior = [x for x in ser if x <= d]
            if not prior:
                raise RuntimeError(f"{sid}: нет сырой свечи {s} до {d}")
            px[s] = ser[max(prior)].c
        equity = cash + sum(q * px[s] for s, q in held.items())
        rows, orders = {}, []
        for s in sorted(set(weights) | set(held), key=lambda x: (x not in m.universe, list(m.universe).index(x)
                                                               if x in m.universe else 99, x)):
            want = weights.get(s, 0.0) * equity
            tq = _floor(want / px[s]) if want > 0 else 0.0
            dq = round(tq - held.get(s, 0.0), QTY_DP)
            if s not in weights:
                dq = -held.get(s, 0.0)                    # выход из бумаги — продажа всего остатка
            rows[s] = {"weight": round(weights.get(s, 0.0), 6), "wanted_usd": round(want, 2), "qty": round(tq, QTY_DP)}
            if abs(dq) * px[s] >= MIN_TRADE_USD or (s not in weights and held.get(s, 0) > 0):
                orders.append({"symbol": s, "side": "buy" if dq > 0 else "sell", "qty": round(abs(dq), QTY_DP)})
        orders.sort(key=lambda o: o["side"] != "sell")
        invested = sum(weights.values())
        return {"rows": rows, "orders": orders, "equity_usd": round(equity, 2), "weights_sum": round(invested, 6)}

    def _record(self, m: CoreModel, d: str, state: str, weights: dict, plan: dict, note: str | None, now: int,
                fill: str | None) -> dict:
        rid = f"{m.strategy_id}@{m.version}:{d}"
        try:
            with self.j.tx() as c:
                if state in ("planned", "no_change"):
                    for o in c.execute("SELECT * FROM core_orders WHERE strategy_id=? AND state='pending'",
                                       (m.strategy_id,)).fetchall():
                        self._cancel(c, dict(o), "SUPERSEDED", "заменена более поздним пересмотром")
                c.execute("INSERT INTO core_rebalances VALUES (?,?,?,?,?,?,?,?,?)",
                          (rid, m.strategy_id, d, now, fill, state, json.dumps(weights),
                           json.dumps(plan, ensure_ascii=False), note))
                for o in plan.get("orders") or []:
                    c.execute("INSERT INTO core_orders VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                              (f"{rid}:{o['symbol']}", rid, m.strategy_id, o["symbol"], o["side"], o["qty"], fill,
                               "pending", None, now, now))
                self.j.event("core_rebalance", {"rebalance_id": rid, "state": state,
                                                "orders": len(plan.get("orders") or []), "note": note},
                             m.strategy_id, con=c)
        except sqlite3.IntegrityError:
            return {"strategy_id": m.strategy_id, "decision_session": d, "state": "duplicate"}
        return {"strategy_id": m.strategy_id, "rebalance_id": rid, "decision_session": d, "fill_session": fill,
                "state": state, "orders": len(plan.get("orders") or []), "note": note}

    # ---------------------------------------------------------------- сверка
    def reconcile(self) -> dict:
        """Позиции и деньги ← неизменяемые журналы исполнений и корпоративных действий (в порядке сессий)."""
        out = {"ok": True, "mismatches": []}
        with self.j.tx() as c:
            for book in [dict(r) for r in c.execute("SELECT * FROM core_books").fetchall()]:
                sid = book["strategy_id"]
                ev = [("f", r["session"], 1, i, dict(r)) for i, r in enumerate(c.execute(
                    "SELECT * FROM core_fills WHERE strategy_id=? ORDER BY rowid", (sid,)).fetchall())]
                ev += [("a", r["applied_session"], 0, i, dict(r)) for i, r in enumerate(c.execute(
                    "SELECT * FROM core_corp_actions WHERE strategy_id=? ORDER BY rowid", (sid,)).fetchall())]
                cash, pos = float(book["capital_usd"]), {}
                for kind, _, _, _, r in sorted(ev, key=lambda e: (e[1], e[2], e[3])):
                    q, cost = pos.get(r["symbol"], (0.0, 0.0))
                    if kind == "a":
                        cash += float(r["cash_usd"])
                        if r["kind"] != "cash_dividend":            # сплит: число акций после действия
                            pos[r["symbol"]] = (float(r["qty_after"]), cost)
                    elif r["side"] == "buy":
                        pos[r["symbol"]] = (q + r["qty"], cost + r["qty"] * r["fill_px"])
                        cash -= r["qty"] * r["fill_px"]
                    else:
                        avg = cost / q if q else 0.0
                        q1 = round(q - r["qty"], QTY_DP)
                        pos[r["symbol"]] = (q1, cost - avg * r["qty"] if q1 > 0 else 0.0)
                        cash += r["qty"] * r["fill_px"]
                pos = {k: v for k, v in pos.items() if v[0] > 0}
                have = {r["symbol"]: (float(r["qty"]), float(r["cost_usd"])) for r in c.execute(
                    "SELECT * FROM core_positions WHERE strategy_id=?", (sid,)).fetchall()}
                bad = [s for s in set(pos) | set(have) if s not in pos or s not in have
                       or abs(pos[s][0] - have[s][0]) > 1e-6 or abs(pos[s][1] - have[s][1]) > 1e-4]
                if abs(cash - float(book["cash_usd"])) > 1e-4:
                    bad.append("cash")
                if bad:
                    out["ok"] = False
                    out["mismatches"].append({"strategy_id": sid, "items": sorted(bad)})
                    self.j.event("core_reconcile_mismatch", {"items": sorted(bad)}, sid, con=c)
                    for s in set(have) - set(pos):
                        c.execute("DELETE FROM core_positions WHERE strategy_id=? AND symbol=?", (sid, s))
                    for s, (q, cost) in pos.items():
                        c.execute("INSERT INTO core_positions (strategy_id, symbol, qty, cost_usd) VALUES (?,?,?,?) "
                                  "ON CONFLICT(strategy_id, symbol) DO UPDATE SET qty=excluded.qty, "
                                  "cost_usd=excluded.cost_usd", (sid, s, q, cost))
                    c.execute("UPDATE core_books SET cash_usd=? WHERE strategy_id=?", (cash, sid))
            for r in c.execute("SELECT rebalance_id FROM core_rebalances WHERE state='planned'").fetchall():
                st = [x[0] for x in c.execute("SELECT state FROM core_orders WHERE rebalance_id=?", (r[0],)).fetchall()]
                if st and "pending" not in st:
                    c.execute("UPDATE core_rebalances SET state=? WHERE rebalance_id=?",
                              ("executed" if all(x == "filled" for x in st) else "partial", r[0]))
        return out


def _later_bar(bars, sym: str, d: str) -> bool:
    """Есть свеча бумаги ПОСЛЕ d — значит пропуск свечи за d окончательный (разрыв в данных IEX), ждать нечего."""
    return any(x > d for x in (bars.get(sym) or {}))


# ============================================================================================ результаты
def _dd(curve: list[float]) -> float:
    peak, mdd = None, 0.0
    for e in curve:
        peak = e if peak is None or e > peak else peak
        if peak:
            mdd = max(mdd, (peak - e) / peak * 100)
    return round(mdd, 4)


def summarize_core(con: sqlite3.Connection) -> dict:
    """Книги профиля CORE (только SELECT; годится для mode=ro). Цены за акцию не выдаются: $, %, доли и число акций.
    Сравнение с контролями — разница доходностей (п.п.) за общий период оценок."""
    if not has_core(con):
        return {"status": "not_started", "books": []}
    con.row_factory = sqlite3.Row

    def rows(sql, args=()):
        return [dict(r) for r in con.execute(sql, args).fetchall()]
    meta = {m.strategy_id: m for m in CORE_MODELS}
    marks_by = {}
    books = []
    for b in rows("SELECT * FROM core_books ORDER BY CASE role WHEN 'control' THEN 0 WHEN 'model' THEN 1 ELSE 2 END, "
                  "strategy_id"):
        sid = b["strategy_id"]
        mk = rows("SELECT session, equity_usd, weights FROM core_marks WHERE strategy_id=? ORDER BY session", (sid,))
        marks_by[sid] = {m["session"]: m["equity_usd"] for m in mk}
        pos = rows("SELECT symbol, qty, cost_usd, last_px FROM core_positions WHERE strategy_id=? AND qty>0 "
                   "ORDER BY symbol", (sid,))
        value = sum(p["qty"] * (p["last_px"] or p["cost_usd"] / p["qty"]) for p in pos)
        cap = float(b["capital_usd"])
        eq = float(b["cash_usd"]) + value
        fills = rows("SELECT cost_usd FROM core_fills WHERE strategy_id=?", (sid,))
        divs = rows("SELECT COALESCE(SUM(cash_usd), 0) AS s, COUNT(*) AS n FROM core_corp_actions WHERE strategy_id=? "
                    "AND kind='cash_dividend'", (sid,))[0]
        rb = rows("SELECT decision_session, fill_session, state, weights, plan, note FROM core_rebalances WHERE "
                  "strategy_id=? ORDER BY decision_session DESC LIMIT 1", (sid,))
        last_rb = None
        if rb:
            plan = json.loads(rb[0]["plan"] or "{}")
            last_rb = {"decision_session": rb[0]["decision_session"], "fill_session": rb[0]["fill_session"],
                       "state": rb[0]["state"], "orders": len(plan.get("orders") or []), "note": rb[0]["note"],
                       "model_weights": {k: round(v, 4) for k, v in json.loads(rb[0]["weights"] or "{}").items()}}
        m = meta.get(sid)
        books.append({
            "strategy_id": sid, "model": b["model"], "version": b["version"], "role": b["role"],
            "label": m.label if m else b["role"], "rule": b["rule"],
            "research_verdict": RESEARCH_VERDICT.get(b["model"]), "add_on_supported": RESEARCH_ADD_ON.get(b["model"]),
            "start_session": b["start_session"], "capital_usd": round(cap, 2), "capital_source": b["capital_source"],
            "equity_usd": round(eq, 2), "cash_usd": round(float(b["cash_usd"]), 2),
            "exposure_pct": round(value / eq * 100, 3) if eq else None,
            "net_pnl_usd": round(eq - cap, 2), "return_pct": round((eq - cap) / cap * 100, 4) if cap else None,
            "max_drawdown_pct": _dd([x["equity_usd"] for x in mk] + ([eq] if mk else [])),
            "costs_usd": round(sum(f["cost_usd"] for f in fills), 2), "fills_total": len(fills),
            "dividends_usd": round(float(divs["s"]), 2), "dividends_total": int(divs["n"]),
            "marks": len(mk), "last_mark_session": mk[-1]["session"] if mk else None,
            "allocation": [{"symbol": p["symbol"], "qty": round(p["qty"], 4),
                            "value_usd": round(p["qty"] * (p["last_px"] or p["cost_usd"] / p["qty"]), 2),
                            "weight_pct": round(p["qty"] * (p["last_px"] or p["cost_usd"] / p["qty"]) / eq * 100, 2)
                            if eq else None} for p in pos],
            "last_rebalance": last_rb})
    for bk in books:
        for ctrl, key in (("core_ew6", "vs_ew6_pp"), ("core_6040", "vs_6040_pp")):
            bk[key] = _vs(marks_by.get(bk["strategy_id"]) or {}, marks_by.get(ctrl) or {}) \
                if bk["strategy_id"] != ctrl else None
    return {"status": "ok", "profile": PROFILE_VERSION, "books": books,
            "note": "Профиль CORE: исследовательские модели и эталоны (benchmark / managed beta experiment), не "
                    "подтверждённые стратегии. Полные целевые веса, дробные акции, деньги модели — в BIL; лимиты "
                    "OWNER_CAPS к профилю не применяются (не изменены, действуют для control_ew_etf). Дивиденды — по "
                    "корпоративным действиям Alpaca. Заявок брокеру нет; результат виртуальный.",
            "comparison_note": "Сравнение с контролями — разница доходностей в п.п. за общий период оценок книг."}


def _vs(a: dict, b: dict) -> float | None:
    common = sorted(set(a) & set(b))
    if len(common) < 2:
        return None
    ra = a[common[-1]] / a[common[0]] - 1
    rb = b[common[-1]] / b[common[0]] - 1
    return round((ra - rb) * 100, 4)
