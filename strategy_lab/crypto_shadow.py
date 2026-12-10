"""Crypto Shadow — виртуальная торговля вперёд по двум заранее зарегистрированным D1-правилам (только long, спот).

Предрегистрация: docs/CRYPTO_SHADOW.md (правила, издержки, критерии — до первого прогона). Никаких заявок:
модуль только читает закрытые дневные свечи, хранит их и пересчитывает журнал виртуальных сделок.

Источник цен — Gemini spot (BTCUSD, ETHUSD, SOLUSD): в Source Policy это единственный крипто-источник
с правом `private_reference` («эталон личной виртуальной торговли владельца»). Binance разрешён только для
collect/store/research (исторические проверки), не как эталон виртуальной торговли вперёд.

Журнал — детерминированная функция сохранённых баров: каждый цикл пересчитывает сделки с нуля, поэтому
состояние не «дрейфует». Бары пишутся «первая версия побеждает», расхождения логируются в bar_conflicts.
"""
from __future__ import annotations

import hashlib
import json
import math
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path

D_MS = 86_400_000
SYMBOLS = ("BTCUSD", "ETHUSD", "SOLUSD")
#: Момент регистрации: учитываются только сигналы на барах, закрывшихся ПОСЛЕ него.
FORWARD_START_MS = 1_796_947_200_000          # 2026-12-11T00:00:00Z — закрытие бара 2026-12-10
NOTIONAL_USD = 1000.0                         # виртуальный объём позиции (≤ лимита владельца $1 000)
MAX_OPEN_PER_RULE = 3                         # не больше 3 открытых позиций на правило (≤ лимита владельца)
COSTS = {"base": 0.0030, "stress": 0.0060}    # доля на сторону: Alpaca taker 0.25 % + 0.05 % проскальзывания; ×2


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

# Критерии — те же пороги, что у gate g1 MT5 Shadow (docs/CRYPTO_SHADOW.md §4).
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
def contiguous(bars: list[dict]) -> list[dict]:
    """Хвост без пропусков дней (правила требуют непрерывного ряда)."""
    out: list[dict] = []
    for b in sorted(bars, key=lambda r: r["t"]):
        if out and b["t"] != out[-1]["t"] + D_MS:
            out = []
        out.append(b)
    return out


def _signals(rule: Rule, b: list[dict]) -> list[tuple[int, float]]:
    """[(индекс сигнального бара, стоп)] — сигнал известен на закрытии бара i, вход по его закрытию."""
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
                out.append((i, c[i] - p["stop_atr"] * a[i]))
    elif rule.name == "trend_sma100_d1":
        s = sma(c, p["sma"])
        for i in range(1, len(b)):
            if math.isnan(s[i - 1]) or math.isnan(a[i]):
                continue
            if c[i] > s[i] and c[i - 1] <= s[i - 1]:
                out.append((i, c[i] - p["stop_atr"] * a[i]))
    else:
        raise ValueError(rule.name)
    return out


def _walk(rule: Rule, b: list[dict], i: int, entry: float, stop: float) -> dict | None:
    """Сопровождение с бара i+1. None — позиция открыта. Гэп через стоп/цель — исполнение по открытию."""
    p = rule.params
    target = entry + p["rr"] * (entry - stop) if "rr" in p else None
    s = sma([x["c"] for x in b], p["sma"]) if "sma" in p else None
    for j in range(i + 1, len(b)):
        o, hi, lo, cl = b[j]["o"], b[j]["h"], b[j]["l"], b[j]["c"]
        if lo <= stop:                                   # стоп первым (консервативно)
            return {"j": j, "exit": min(o, stop), "reason": "stop"}
        if target is not None and hi >= target:
            return {"j": j, "exit": max(o, target), "reason": "target"}
        if s is not None and cl < s[j]:
            return {"j": j, "exit": cl, "reason": "trend_exit"}
        if "max_bars" in p and j - i >= p["max_bars"]:
            return {"j": j, "exit": cl, "reason": "time"}
    return None


def net_r(entry: float, exit_: float, stop: float, cost: float) -> float:
    return (exit_ - entry - cost * (entry + exit_)) / (entry - stop)


def trades_for(rule: Rule, symbol: str, bars: list[dict], *, start_ms: int = FORWARD_START_MS) -> list[dict]:
    """Виртуальные сделки одного правила по одной монете (одна позиция за раз)."""
    b = contiguous(bars)
    out, busy_until = [], -1
    for i, stop in _signals(rule, b):
        tclose = b[i]["t"] + D_MS
        if tclose <= start_ms or i <= busy_until:
            continue
        entry = b[i]["c"]
        if not (0 < stop < entry):
            continue
        ex = _walk(rule, b, i, entry, stop)
        tr = {"rule": rule.name, "symbol": symbol, "entry_t": tclose, "entry": entry, "stop": stop,
              "qty": NOTIONAL_USD / entry, "status": "open", "exit_t": None, "exit": None, "reason": None}
        if ex is None:
            last = b[-1]["c"]
            tr["mark"] = last
            tr["open_r"] = net_r(entry, last, stop, COSTS["base"])
            out.append(tr)
            break
        tr.update(status="closed", exit_t=b[ex["j"]]["t"] + D_MS, exit=ex["exit"], reason=ex["reason"],
                  bars=ex["j"] - i)
        for k, c in COSTS.items():
            tr[f"r_{k}"] = net_r(entry, ex["exit"], stop, c)
            tr[f"usd_{k}"] = tr["qty"] * (ex["exit"] - entry) - c * tr["qty"] * (entry + ex["exit"])
        out.append(tr)
        busy_until = ex["j"]
    return out


def apply_open_limit(trades: list[dict]) -> list[dict]:
    """Не больше MAX_OPEN_PER_RULE одновременно открытых позиций на правило (лишние — пропуск)."""
    kept, by_rule = [], {}
    for t in sorted(trades, key=lambda x: (x["entry_t"], x["symbol"])):
        live = [k for k in by_rule.get(t["rule"], []) if k["exit_t"] is None or k["exit_t"] > t["entry_t"]]
        if len(live) >= MAX_OPEN_PER_RULE:
            continue
        by_rule.setdefault(t["rule"], []).append(t)
        kept.append(t)
    return kept


def summary(trades: list[dict]) -> dict:
    closed = [t for t in trades if t["status"] == "closed"]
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
    return {"closed": n, "open": sum(1 for t in trades if t["status"] == "open"),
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


def journal(con: sqlite3.Connection, source: str = "gemini", *, start_ms: int = FORWARD_START_MS) -> dict:
    trades = []
    for rule in RULES:
        for s in SYMBOLS:
            trades += trades_for(rule, s, load_bars(con, source, s), start_ms=start_ms)
    trades = apply_open_limit(trades)
    return {"forward_start": start_ms, "code_hash": code_hash(),
            "rules": {r.name: {"title": r.title, "params": r.params,
                               **summary([t for t in trades if t["rule"] == r.name])} for r in RULES},
            "trades": trades}
