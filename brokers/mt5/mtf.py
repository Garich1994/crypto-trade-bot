"""Multi-Timeframe Scanner (P1): M1…W1, только закрытые бары, контекст старшего таймфрейма без заглядывания вперёд,
оценка пригодности таймфрейма по издержкам, глубине истории, циклу и уровню риска. Заявок НЕ отправляет: результат —
наблюдения для журнала и Shadow Trading (P2). К работающему отделу не подключён.
"""
from __future__ import annotations

import time
from dataclasses import dataclass

import numpy as np

from brokers.mt5.research import families as FAM
from brokers.mt5.research import features as F

TF_SECONDS = {"1m": 60, "5m": 300, "15m": 900, "30m": 1800, "1h": 3600, "4h": 14400, "1d": 86400, "1w": 604800}
MT5_NAME = {"1m": "M1", "5m": "M5", "15m": "M15", "30m": "M30", "1h": "H1", "4h": "H4", "1d": "D1", "1w": "W1"}
CONTEXT_ONLY = {"1w"}
STYLE = {"1m": "scalping", "5m": "scalping", "15m": "intraday", "30m": "intraday", "1h": "intraday",
         "4h": "swing", "1d": "swing/trend", "1w": "context"}
# контекст по умолчанию: старший таймфрейм для фильтра направления
CONTEXT_OF = {"1m": "15m", "5m": "1h", "15m": "4h", "30m": "4h", "1h": "1d", "4h": "1d", "1d": "1w"}


def closed_mask(open_s: np.ndarray, tf: str, now_s: int) -> np.ndarray:
    """Бар закрыт, если его конец (open + длительность) не позже текущего времени того же отсчёта (UTC)."""
    return open_s + TF_SECONDS[tf] <= now_s


def closed_rows(rows: list[dict], tf: str, now_s: int) -> list[dict]:
    return [r for r in rows if r["open_time_ms"] // 1000 + TF_SECONDS[tf] <= now_s]


def htf_index(ltf_open_s: np.ndarray, ltf: str, htf_open_s: np.ndarray, htf: str) -> np.ndarray:
    """Для каждого бара младшего таймфрейма — индекс последнего бара старшего таймфрейма, ЗАКРЫТОГО к моменту закрытия
    младшего бара (−1, если такого нет). Незакрытый старший бар не используется — нет look-ahead."""
    ltf_close = ltf_open_s + TF_SECONDS[ltf]
    htf_close = htf_open_s + TF_SECONDS[htf]
    return np.searchsorted(htf_close, ltf_close, side="right") - 1


def trend_context(b: F.Bars, n: int = 50) -> np.ndarray:
    """Направление старшего таймфрейма на закрытии каждого бара: +1 закрытие выше EMA(n) и EMA растёт, −1 наоборот,
    0 иначе. Только данные по текущий бар включительно."""
    e = F.ema(b, n)
    slope = np.concatenate([[0.0], np.diff(e)])
    return np.where((b.c > e) & (slope > 0), 1, np.where((b.c < e) & (slope < 0), -1, 0)).astype(int)


# ============================================================================================ пригодность таймфрейма
@dataclass(frozen=True)
class Feasibility:
    max_cost_r_exec: float = 0.05      # издержки (спред за круг) ≤ 5 % от R — кандидат в исполнение
    max_cost_r_research: float = 0.15  # ≤ 15 % — только исследование / shadow
    stop_atr: float = 1.5
    max_trade_risk_usd: float = 100.0
    loop_s: int = 60                   # текущий цикл отдела
    min_history_years: float = 1.0


def assess_tf(tf: str, row: dict, f: Feasibility, history_years: float | None) -> dict:
    """Вердикт по одному инструменту и таймфрейму из замеров терминала (scripts/mt5_tf_probe.py)."""
    if tf in CONTEXT_ONLY:
        return {"verdict": "context", "why": ["W1 — только контекст старшего таймфрейма"]}
    why = []
    s2a = row.get("spread_to_atr_pct")
    cost_r = None if s2a is None else s2a / 100 / f.stop_atr
    minlot = row.get("minlot_risk_1_5atr_usd")
    if cost_r is None:
        why.append("нет данных спреда/ATR")
    if f.loop_s * 10 > TF_SECONDS[tf]:
        why.append(f"цикл {f.loop_s} с слишком медленный для {MT5_NAME[tf]} (нужен ≤ {TF_SECONDS[tf] // 10} с)")
    if minlot is not None and minlot > f.max_trade_risk_usd:
        why.append(f"минимальный лот при стопе {f.stop_atr}·ATR ≈ ${minlot:.0f} > ${f.max_trade_risk_usd:.0f}")
    if history_years is not None and history_years < f.min_history_years:
        why.append(f"история {history_years:.1f} г. < {f.min_history_years} г. — мало для IS/OOS")
    if cost_r is not None and cost_r > f.max_cost_r_research:
        return {"verdict": "infeasible", "cost_r": round(cost_r, 4), "why": why + [
            f"спред ≈ {100 * cost_r:.1f}% от R > {100 * f.max_cost_r_research:.0f}% — преимущество съедается издержками"]}
    if cost_r is not None and cost_r <= f.max_cost_r_exec and not why:
        return {"verdict": "execution_candidate", "cost_r": round(cost_r, 4), "why": []}
    if cost_r is not None and cost_r > f.max_cost_r_exec:
        why.append(f"спред ≈ {100 * cost_r:.1f}% от R > {100 * f.max_cost_r_exec:.0f}%")
    return {"verdict": "research_only", "cost_r": None if cost_r is None else round(cost_r, 4), "why": why}


def feasibility_report(probe: dict, history: dict | None = None, f: Feasibility = Feasibility()) -> dict:
    """Сводка по всем инструментам и таймфреймам. history: {tf: лет истории в базе}."""
    out, counts = {}, {}
    for sym, row in probe["symbols"].items():
        for tf, name in MT5_NAME.items():
            r = row["tf"].get(name) or {}
            v = assess_tf(tf, r, f, (history or {}).get(tf))
            out.setdefault(tf, {})[sym] = v
            counts.setdefault(tf, {}).setdefault(v["verdict"], 0)
            counts[tf][v["verdict"]] += 1
    return {"by_tf": out, "counts": counts, "thresholds": f.__dict__}


# ============================================================================================ сканер
def obs_key(sp: "ScanSpec", symbol: str, bar_open_s: int, side: int) -> str:
    par = ",".join(f"{k}={sp.params[k]}" for k in sorted(sp.params))
    return f"{sp.family}[{par}]:{sp.tf}:{symbol}:{bar_open_s}:{'buy' if side > 0 else 'sell'}"


@dataclass(frozen=True)
class ScanSpec:
    family: str
    tf: str
    params: dict
    context_tf: str | None = None


class MTFScanner:
    """candles(symbol, tf, start_s, end_s) -> строки как у MT5Client.candles; clock() -> UTC, с.

    Кэш баров живёт ОДИН цикл scan(): каждый вызов scan() начинается с пустого кэша и заново читает закрытые бары,
    поэтому новая закрытая свеча видна в следующем цикле. Наблюдение по одному и тому же бару выдаётся один раз
    (ключ: семейство, параметры, таймфрейм, инструмент, бар, сторона); `seen` можно восстановить после перезапуска."""

    def __init__(self, candles, clock=time.time, bars: int = 700, seen: set | None = None):
        self.candles, self.clock, self.n = candles, clock, bars
        self._cache: dict = {}
        self.seen: set = set(seen or ())

    def load(self, symbol: str, tf: str) -> F.Bars:
        key = (symbol, tf)
        if key not in self._cache:
            now = int(self.clock())
            span = int(self.n * TF_SECONDS[tf] * 7 / 5) + 10 * 86400
            rows = closed_rows(self.candles(symbol, tf, now - span, now), tf, now)
            self._cache[key] = F.from_rows(symbol, tf, rows)
        return self._cache[key]

    def scan(self, specs: list[ScanSpec], symbols: list[str], *, new_only: bool = True) -> list[dict]:
        """Наблюдения на последнем закрытом баре: условие семейства + согласие с контекстом старшего таймфрейма."""
        self._cache = {}                                   # данные каждого цикла — свежие
        out = []
        for sp in specs:
            fam, fn = FAM.FAMILIES[sp.family]
            ctx_tf = sp.context_tf or CONTEXT_OF.get(sp.tf)
            sig_p = {k: v for k, v in sp.params.items() if k not in ("stop_atr", "rr")}
            for sym in symbols:
                try:
                    b = self.load(sym, sp.tf)
                except (ValueError, Exception) as e:  # noqa: BLE001 — нет данных по инструменту
                    out.append({"symbol": sym, "tf": sp.tf, "family": sp.family, "error": str(e)[:200]})
                    continue
                if len(b) < F.WARMUP + 10:
                    continue
                t = len(b) - 1
                lo, sh = fn(b, sig_p)
                side = 1 if lo[t] else (-1 if sh[t] else 0)
                if not side:
                    continue
                ctx = None
                if ctx_tf:
                    try:
                        hb = self.load(sym, ctx_tf)
                        j = int(htf_index(b.t[t:t + 1], sp.tf, hb.t, ctx_tf)[0])
                        ctx = int(trend_context(hb)[j]) if j >= 0 else None
                    except (ValueError, Exception):  # noqa: BLE001
                        ctx = None
                key = obs_key(sp, sym, int(b.t[t]), side)
                if new_only and key in self.seen:
                    continue                               # этот бар уже наблюдался в прошлом цикле
                self.seen.add(key)
                out.append({"obs_id": key, "symbol": sym, "tf": sp.tf, "family": sp.family, "label": fam.label,
                            "side": "buy" if side > 0 else "sell", "bar_open_s": int(b.t[t]),
                            "bar_close_s": int(b.t[t]) + TF_SECONDS[sp.tf], "context_tf": ctx_tf, "context": ctx,
                            "aligned": None if ctx is None else (ctx == side)})
        return out
