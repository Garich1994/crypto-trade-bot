"""Crypto Shadow — виртуальная торговля вперёд по двум заранее зарегистрированным D1-правилам (только long, спот).

Предрегистрация: docs/CRYPTO_SHADOW.md. Действующая версия — v2 (§6). v1 заменена ДО первого наблюдения
вперёд (0 сделок; причины — §6). Никаких заявок: модуль читает закрытые дневные свечи, хранит их и
пересчитывает журнал виртуальных сделок.

Источник цен — Gemini spot (BTCUSD, ETHUSD, SOLUSD): в Source Policy это единственный крипто-источник
с правом `private_reference` («эталон личной виртуальной торговли владельца»).

Журнал — детерминированная функция сохранённых баров (пересчёт с нуля каждый цикл). Чтобы пересчёт не мог
«потерять» уже наблюдавшуюся сделку, каждая сделка при первом появлении фиксируется в `observed_trades`
(никогда не удаляется); отчёт сравнивает пересчёт с наблюдениями и помечает расхождения.
"""
from __future__ import annotations

import hashlib
import json
import math
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path

D_MS = 86_400_000
VERSION = "v2"
SYMBOLS = ("BTCUSD", "ETHUSD", "SOLUSD")
#: v2: учитываются сигналы на барах, ЗАКРЫВШИХСЯ НЕ РАНЬШЕ этого момента (включительно).
#: 2026-12-12T00:00Z — закрытие бара 2026-12-11, первого бара, открывшегося после регистрации v2.
FORWARD_START_MS = 1_797_033_600_000
NOTIONAL_USD = 1000.0                         # виртуальный объём позиции (≤ лимита владельца $1 000)
MAX_OPEN_PER_RULE = 3                         # не больше 3 открытых позиций на правило (≤ лимита владельца)
COSTS = {"base": 0.0030, "stress": 0.0060}    # доля на сторону: Alpaca taker 0.25 % + 0.05 %; ×2
STALE_AFTER_MS = 2 * D_MS                     # последний закрытый бар старше — данные устарели
LIVE_WINDOW_MS = 26 * 3_600_000               # сделка «наблюдалась вовремя», если записана ≤ 26 ч после входа


@dataclass(frozen=True)
class Rule:
    name: str
    title: str
    params: dict = field(default_factory=dict)


RULES = (
    Rule("vb_long_d1", "Пробой волатильности D1, только long",
         {"k": 2.0, "pos": 0.75, "atr": 14, "stop_atr": 1.5, "rr": 2.5, "max_bars": 20}),
    Rule("trend_sma100_d1", "Тренд D1: пересечение SMA100 вверх, широкий стоп",
         {"sma": 100, "atr": 14, "stop_atr": 3.0}),
)

GATE = {"min_trades": 40, "min_days": 10, "min_exp_r": 0.10, "min_pf": 1.15, "max_dd_r": 12.0,
        "reject_trades": 80}


def code_hash() -> str:
    return hashlib.sha256(Path(__file__).read_bytes()).hexdigest()[:12]


# ── индикаторы ──────────────────────────────────────────────────────────────────────────────────────────────
def atr(h, l, c, n: int) -> list[float]:  # noqa: E741
    """ATR Уайлдера: старт — SMA первых n истинных диапазонов."""
    m = len(c)
    out = [math.nan] * m
    if m < n:
        return out
    tr = [h[0] - l[0]] + [max(h[i] - l[i], abs(h[i] - c[i - 1]), abs(l[i] - c[i - 1])) for i in range(1, m)]
    v = sum(tr[:n]) / n
    out[n - 1] = v
    for i in range(n, m):
        v = (v * (n - 1) + tr[i]) / n
        out[i] = v
    return out


def sma(x, n: int) -> list[float]:
    out = [math.nan] * len(x)
    s = 0.0
    for i, v in enumerate(x):
        s += v
        if i >= n:
            s -= x[i - n]
        if i >= n - 1:
            out[i] = s / n
    return out


# ── правила и сопровождение ─────────────────────────────────────────────────────────────────────────────────
def segments(bars: list[dict]) -> list[list[dict]]:
    """Непрерывные по дням участки (v2: пропуск дня делит ряд, а не отбрасывает всё до него)."""
    out: list[list[dict]] = []
    for b in sorted(bars, key=lambda r: r["t"]):
        if out and b["t"] == out[-1][-1]["t"]:
            continue
        if not out or b["t"] != out[-1][-1]["t"] + D_MS:
            out.append([])
        out[-1].append(b)
    return out


def _signals(rule: Rule, b: list[dict]) -> list[tuple[int, float]]:
    """[(индекс сигнального бара i, расстояние до стопа)] — сигнал известен на закрытии бара i."""
    h, l, c = [x["h"] for x in b], [x["l"] for x in b], [x["c"] for x in b]  # noqa: E741
    p = rule.params
    a = atr(h, l, c, p["atr"])
    out = []
    if rule.name == "vb_long_d1":
        for i in range(1, len(b)):
            rng = h[i] - l[i]
            if rng <= 0 or math.isnan(a[i - 1]) or math.isnan(a[i]):
                continue
            if rng > p["k"] * a[i - 1] and (c[i] - l[i]) / rng > p["pos"]:
                out.append((i, p["stop_atr"] * a[i]))
    elif rule.name == "trend_sma100_d1":
        s = sma(c, p["sma"])
        for i in range(1, len(b)):
            if math.isnan(s[i - 1]) or math.isnan(a[i]):
                continue
            if c[i] > s[i] and c[i - 1] <= s[i - 1]:
                out.append((i, p["stop_atr"] * a[i]))
    else:
        raise ValueError(rule.name)
    return out


def _walk(rule: Rule, b: list[dict], e: int, entry: float, stop: float) -> dict | None:
    """Сопровождение с бара входа e (вход по его открытию). None — позиция открыта на конце участка.
    Стоп проверяется первым; гэп через стоп/цель — исполнение по открытию бара."""
    p = rule.params
    target = entry + p["rr"] * (entry - stop) if "rr" in p else None
    s = sma([x["c"] for x in b], p["sma"]) if "sma" in p else None
    for j in range(e, len(b)):
        o, hi, lo, cl = b[j]["o"], b[j]["h"], b[j]["l"], b[j]["c"]
        if lo <= stop:
            return {"j": j, "exit": min(o, stop), "reason": "stop"}
        if target is not None and hi >= target:
            return {"j": j, "exit": max(o, target), "reason": "target"}
        if s is not None and not math.isnan(s[j]) and cl < s[j]:
            return {"j": j, "exit": cl, "reason": "trend_exit"}
        if "max_bars" in p and j - e + 1 >= p["max_bars"]:
            return {"j": j, "exit": cl, "reason": "time"}
    return None


def net_r(entry: float, exit_: float, stop: float, cost: float) -> float:
    return (exit_ - entry - cost * (entry + exit_)) / (entry - stop)


def trades_for(rule: Rule, symbol: str, bars: list[dict], *, start_ms: int = FORWARD_START_MS) -> list[dict]:
    """Виртуальные сделки одного правила по одной монете (одна позиция за раз).

    v2: вход — по ОТКРЫТИЮ следующего бара (первая цена, доступная после того, как сигнал стал известен);
    стоп/цель отсчитываются от цены входа. Если за сигнальным баром следует пропуск данных — сигнал
    помечается `data_gap`; если позиция дошла до пропуска открытой — тоже `data_gap` (исход неизвестен).
    """
    out: list[dict] = []
    segs = segments(bars)
    for k, b in enumerate(segs):
        tail_gap = k < len(segs) - 1                       # после участка есть пропуск
        busy_until = -1
        for i, dist in _signals(rule, b):
            tclose = b[i]["t"] + D_MS
            if tclose < start_ms or i <= busy_until:
                continue
            base = {"version": VERSION, "rule": rule.name, "symbol": symbol, "signal_t": b[i]["t"]}
            if i + 1 >= len(b):
                if tail_gap:
                    out.append({**base, "status": "data_gap", "entry_t": None, "exit_t": None})
                else:
                    out.append({**base, "status": "pending", "entry_t": None, "exit_t": None})
                break
            e = i + 1
            entry = b[e]["o"]
            stop = entry - dist
            if not (0 < stop < entry):
                continue
            tr = {**base, "entry_t": b[e]["t"], "entry": entry, "stop": stop, "qty": NOTIONAL_USD / entry,
                  "status": "open", "exit_t": None, "exit": None, "reason": None}
            ex = _walk(rule, b, e, entry, stop)
            if ex is None:
                last = b[-1]["c"]
                tr.update(status="data_gap" if tail_gap else "open", mark=last,
                          open_r=net_r(entry, last, stop, COSTS["base"]))
                out.append(tr)
                break
            tr.update(status="closed", exit_t=b[ex["j"]]["t"] + D_MS, exit=ex["exit"], reason=ex["reason"],
                      bars=ex["j"] - e + 1)
            for name, c in COSTS.items():
                tr[f"r_{name}"] = net_r(entry, ex["exit"], stop, c)
                tr[f"usd_{name}"] = tr["qty"] * (ex["exit"] - entry) - c * tr["qty"] * (entry + ex["exit"])
            out.append(tr)
            busy_until = ex["j"]
    return out


def apply_open_limit(trades: list[dict]) -> list[dict]:
    """Не больше MAX_OPEN_PER_RULE одновременно открытых позиций на правило (лишние — skipped_limit)."""
    kept, by_rule = [], {}
    for t in sorted(trades, key=lambda x: (x["entry_t"] or x["signal_t"] + D_MS, x["symbol"])):
        if t["entry_t"] is None:
            kept.append(t)
            continue
        live = [k for k in by_rule.get(t["rule"], []) if k["exit_t"] is None or k["exit_t"] > t["entry_t"]]
        if len(live) >= MAX_OPEN_PER_RULE:
            kept.append({**t, "status": "skipped_limit"})
            continue
        by_rule.setdefault(t["rule"], []).append(t)
        kept.append(t)
    return kept


def summary(trades: list[dict]) -> dict:
    # v2: просадка — по хронологии ЗАКРЫТИЯ сделок (а не по порядку входов).
    closed = sorted((t for t in trades if t["status"] == "closed"), key=lambda t: (t["exit_t"], t["entry_t"]))
    r = [t["r_base"] for t in closed]
    rs = [t["r_stress"] for t in closed]
    gains, losses = sum(x for x in r if x > 0), -sum(x for x in r if x < 0)
    eq, peak, dd = 0.0, 0.0, 0.0
    for x in r:
        eq += x
        peak = max(peak, eq)
        dd = max(dd, peak - eq)
    n = len(r)
    exp_r = sum(r) / n if n else None
    days = (max(t["exit_t"] for t in closed) - min(t["entry_t"] for t in closed)) / D_MS if closed else 0
    if n >= GATE["reject_trades"] and exp_r is not None and exp_r <= 0:
        status = "reject"
    elif (n >= GATE["min_trades"] and days >= GATE["min_days"] and exp_r >= GATE["min_exp_r"]
          and (losses == 0 or gains / losses >= GATE["min_pf"]) and dd <= GATE["max_dd_r"]
          and sum(rs) / n > 0):
        status = "candidate"
    else:
        status = "observe"
    cnt = {s: sum(1 for t in trades if t["status"] == s) for s in ("open", "pending", "data_gap", "skipped_limit")}
    return {"closed": n, **cnt,
            "wins": sum(1 for x in r if x > 0), "sum_r": round(sum(r), 4), "exp_r": None if exp_r is None
            else round(exp_r, 4), "exp_r_stress": round(sum(rs) / n, 4) if n else None,
            "pf": round(gains / losses, 3) if losses else None, "max_dd_r": round(dd, 3),
            "usd_base": round(sum(t["usd_base"] for t in closed), 2), "days": round(days, 1), "status": status}


# ── хранилище ───────────────────────────────────────────────────────────────────────────────────────────────
SCHEMA = """
create table if not exists bars(source text, symbol text, t integer, o real, h real, l real, c real, v real,
  ingested_at integer, primary key(source, symbol, t));
create table if not exists bar_conflicts(source text, symbol text, t integer, stored text, incoming text,
  seen_at integer);
create table if not exists runs(t integer, code_hash text, new_bars integer, conflicts integer, note text);
create table if not exists observed_trades(version text, rule text, symbol text, signal_t integer,
  first_seen_at integer, first_snapshot text, last_seen_at integer, last_snapshot text,
  primary key(version, rule, symbol, signal_t));
"""


def connect(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path)
    con.executescript(SCHEMA)
    return con


def store_bars(con: sqlite3.Connection, source: str, symbol: str, rows: list[dict], now_ms: int) -> tuple[int, int]:
    new = conf = 0
    for r in rows:
        cur = con.execute("select o,h,l,c,v from bars where source=? and symbol=? and t=?", (source, symbol, r["t"]))
        old = cur.fetchone()
        vals = (r["o"], r["h"], r["l"], r["c"], r["v"])
        if old is None:
            con.execute("insert into bars values(?,?,?,?,?,?,?,?,?)", (source, symbol, r["t"], *vals, now_ms))
            new += 1
        elif any(abs(a - b) > 1e-9 * max(1.0, abs(a)) for a, b in zip(old, vals)):
            con.execute("insert into bar_conflicts values(?,?,?,?,?,?)",
                        (source, symbol, r["t"], json.dumps(old), json.dumps(vals), now_ms))
            conf += 1
    con.commit()
    return new, conf


def load_bars(con: sqlite3.Connection, source: str, symbol: str) -> list[dict]:
    q = "select t,o,h,l,c,v from bars where source=? and symbol=? order by t"
    return [dict(zip("tohlcv", r)) for r in con.execute(q, (source, symbol))]


def record_observed(con: sqlite3.Connection, trades: list[dict], now_ms: int) -> None:
    """Первое появление сделки фиксируется навсегда; последнее — обновляется."""
    for t in trades:
        key = (t["version"], t["rule"], t["symbol"], t["signal_t"])
        snap = json.dumps(t, sort_keys=True, default=str)
        if con.execute("select 1 from observed_trades where version=? and rule=? and symbol=? and signal_t=?",
                       key).fetchone() is None:
            con.execute("insert into observed_trades values(?,?,?,?,?,?,?,?)", (*key, now_ms, snap, now_ms, snap))
        else:
            con.execute("update observed_trades set last_seen_at=?, last_snapshot=? where version=? and rule=? "
                        "and symbol=? and signal_t=?", (now_ms, snap, *key))
    con.commit()


def reconcile(con: sqlite3.Connection, trades: list[dict]) -> dict:
    """Сравнение пересчёта с наблюдениями: исчезнувшие сделки и сделки, впервые записанные с опозданием."""
    now_keys = {(t["rule"], t["symbol"], t["signal_t"]) for t in trades}
    vanished, late, live = [], 0, 0
    for rule, sym, sig, first, snap in con.execute(
            "select rule, symbol, signal_t, first_seen_at, first_snapshot from observed_trades where version=?",
            (VERSION,)):
        if (rule, sym, sig) not in now_keys:
            vanished.append({"rule": rule, "symbol": sym, "signal_t": sig, "first_seen_at": first})
        if first <= sig + D_MS + LIVE_WINDOW_MS:
            live += 1
        else:
            late += 1
    return {"vanished": vanished, "observed_live": live, "reconstructed_late": late}


def journal(con: sqlite3.Connection, source: str = "gemini", *, start_ms: int = FORWARD_START_MS,
            now_ms: int | None = None) -> dict:
    trades, last = [], {}
    for rule in RULES:
        for s in SYMBOLS:
            bars = load_bars(con, source, s)
            last[s] = bars[-1]["t"] if bars else None
            trades += trades_for(rule, s, bars, start_ms=start_ms)
    trades = apply_open_limit(trades)
    stale = {s: (t is None or (now_ms is not None and now_ms - (t + D_MS) > STALE_AFTER_MS)) for s, t in last.items()}
    return {"version": VERSION, "forward_start": start_ms, "code_hash": code_hash(), "stale": stale,
            "last_bar_open": last,
            "rules": {r.name: {"title": r.title, "params": r.params,
                               **summary([t for t in trades if t["rule"] == r.name])} for r in RULES},
            "trades": trades}
