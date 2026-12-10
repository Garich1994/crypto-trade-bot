"""Пакет crypto_mtf: реализация трёх MTF-гипотез long-only на крипто-споте (определения — crypto_mtf_def.py).

Устройство (без заглядывания вперёд):
* бары — массивы numpy по времени открытия (мс), время закрытия = открытие + длительность;
* 4h и 1d — агрегация часовых баров по UTC; значение старшего ТФ в решении на баре с закрытием T берётся у
  последнего бара старшего ТФ с закрытием ≤ T (`htf_index`);
* генераторы кандидатов (`h1_candidates`, `h2_candidates`, `h3_candidates`) используют только данные с временем
  закрытия ≤ времени входа; сопровождение сделки (`sim_*`) — бары начиная с бара входа;
* кандидаты принимаются жадно по времени входа, одна позиция на монету (`select_trades`);
* издержки не влияют на решения — сделки моделируются один раз, база и стресс считаются из цен входа и выхода.
"""
from __future__ import annotations

import csv
import hashlib
import io
import math
import zipfile
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from strategy_lab import crypto_mtf_def as D

_SRC = Path(__file__).resolve().parent
H_MS = 3_600_000
M15_MS = 900_000
H4_MS = 4 * H_MS
D_MS = 24 * H_MS
TF_MS = {"15m": M15_MS, "1h": H_MS, "4h": H4_MS, "1d": D_MS}
END_MS = None                     # конец данных задаётся периодами (2026-12-01)


def ms(date: str) -> int:
    return int(np.datetime64(date, "ms").astype(np.int64))


def iso(t_ms) -> str:
    return str(np.datetime64(int(t_ms), "ms"))[:16].replace("T", " ")


def code_hash() -> str:
    h = hashlib.sha256()
    for f in ("crypto_mtf.py", "crypto_mtf_def.py"):
        h.update((_SRC / f).read_bytes().replace(b"\r\n", b"\n"))
    return h.hexdigest()[:16]


# ============================================================================================ бары
@dataclass
class Bars:
    t: np.ndarray        # время открытия, мс (int64)
    o: np.ndarray
    h: np.ndarray
    l: np.ndarray        # noqa: E741
    c: np.ndarray
    v: np.ndarray
    dur: int

    @property
    def tc(self) -> np.ndarray:
        return self.t + self.dur

    def __len__(self):
        return len(self.t)

    def upto(self, cut_ms: int) -> "Bars":
        """Только бары с открытием < cut (для проверок причинности)."""
        n = int(np.searchsorted(self.t, cut_ms, side="left"))
        return Bars(self.t[:n], self.o[:n], self.h[:n], self.l[:n], self.c[:n], self.v[:n], self.dur)


def make_bars(rows, dur: int) -> Bars:
    a = np.asarray(rows, float) if len(rows) else np.zeros((0, 6))
    t = a[:, 0].astype(np.int64)
    o = np.argsort(t, kind="mergesort")
    a, t = a[o], t[o]
    keep = np.concatenate([[True], np.diff(t) != 0]) if len(t) else np.zeros(0, bool)
    a, t = a[keep], t[keep]
    return Bars(t, a[:, 1].copy(), a[:, 2].copy(), a[:, 3].copy(), a[:, 4].copy(), a[:, 5].copy(), dur)


def parse_kline_csv(text: str) -> list[list[float]]:
    """CSV свечей Binance spot: open_time, open, high, low, close, volume, close_time, … (заголовок — пропуск).
    С 2025-01 время в файлах spot — микросекунды; приводится к миллисекундам."""
    out = []
    for row in csv.reader(io.StringIO(text)):
        if not row or not row[0].strip().lstrip("-").isdigit():
            continue
        t = int(row[0])
        if t > 10 ** 14:
            t //= 1000
        out.append([t, float(row[1]), float(row[2]), float(row[3]), float(row[4]), float(row[5])])
    return out


def read_zip(path: Path) -> list[list[float]]:
    with zipfile.ZipFile(path) as z:
        rows = []
        for name in z.namelist():
            if name.lower().endswith(".csv"):
                rows += parse_kline_csv(z.read(name).decode("utf-8", "replace"))
        return rows


def verify_checksum(zp: Path) -> bool:
    cp = zp.with_name(zp.name + ".CHECKSUM")
    if not cp.exists():
        return False
    want = cp.read_text(encoding="ascii").split()[0].strip().lower()
    return hashlib.sha256(zp.read_bytes()).hexdigest() == want


def load_tf(cache: Path, sym: str, tf: str, end_ms: int) -> tuple[Bars, dict]:
    rows, files, bad = [], 0, []
    for zp in sorted((cache / sym / tf).glob(f"{sym}-{tf}-*.zip")):
        if not verify_checksum(zp):
            bad.append(zp.name)
            continue
        files += 1
        rows += read_zip(zp)
    b = make_bars(rows, TF_MS[tf])
    n = int(np.searchsorted(b.t, end_ms, side="left"))
    b = Bars(b.t[:n], b.o[:n], b.h[:n], b.l[:n], b.c[:n], b.v[:n], b.dur)
    return b, {"files": files, "checksum_failed": bad}


def aggregate(b: Bars, period: int) -> Bars:
    """Агрегация по UTC-границам `period` из имеющихся баров (пропуски не заполняются)."""
    if not len(b):
        return Bars(*(np.zeros(0) for _ in range(6)), period)
    key = b.t // period
    starts = np.flatnonzero(np.concatenate([[True], np.diff(key) != 0]))
    ends = np.concatenate([starts[1:], [len(key)]]) - 1
    return Bars((key[starts] * period).astype(np.int64), b.o[starts].copy(), np.maximum.reduceat(b.h, starts),
                np.minimum.reduceat(b.l, starts), b.c[ends].copy(), np.add.reduceat(b.v, starts), period)


@dataclass
class Sym:
    name: str
    h1: Bars
    m15: Bars
    h4: Bars
    d1: Bars

    def upto(self, cut_ms: int) -> "Sym":
        h1 = self.h1.upto(cut_ms)
        return Sym(self.name, h1, self.m15.upto(cut_ms), aggregate(h1, H4_MS), aggregate(h1, D_MS))


def build_sym(name: str, h1: Bars, m15: Bars) -> Sym:
    return Sym(name, h1, m15, aggregate(h1, H4_MS), aggregate(h1, D_MS))


def load_all(cache: Path) -> dict[str, Sym]:
    end = ms(D.PERIODS["OOS"][1])
    out = {}
    for s in D.SYMBOLS:
        h1, i1 = load_tf(cache, s, "1h", end)
        m15, i2 = load_tf(cache, s, "15m", end)
        if i1["checksum_failed"] or i2["checksum_failed"]:
            raise RuntimeError(f"{s}: файлы с неверной контрольной суммой {i1['checksum_failed'] + i2['checksum_failed']}")
        out[s] = build_sym(s, h1, m15)
    return out


def data_info(sy: Sym) -> dict:
    def one(b: Bars) -> dict:
        if not len(b):
            return {"bars": 0}
        d = np.diff(b.t)
        gaps = d[d > b.dur]
        bad = int(np.sum((b.h < np.maximum(b.o, b.c) - 1e-12) | (b.l > np.minimum(b.o, b.c) + 1e-12)))
        return {"bars": int(len(b)), "first": iso(b.t[0]), "last": iso(b.t[-1]),
                "missing_bars": int(np.sum(gaps // b.dur - 1)), "gaps": int(len(gaps)),
                "max_gap_h": float(gaps.max() / H_MS) if len(gaps) else 0.0, "ohlc_inconsistent": bad,
                "zero_volume": int(np.sum(b.v <= 0))}
    return {"1h": one(sy.h1), "15m": one(sy.m15), "4h_agg": {"bars": len(sy.h4)}, "1d_agg": {"bars": len(sy.d1)}}


def verify_aggregation(cache: Path, data: dict[str, Sym], files) -> list[dict]:
    """Сверка агрегатов 1h→4h/1d с загруженными файлами Binance того же месяца (описательно)."""
    out = []
    for s, tf, ym in files:
        zp = cache / s / tf / f"{s}-{tf}-{ym}.zip"
        if not zp.exists() or not verify_checksum(zp):
            out.append({"symbol": s, "tf": tf, "month": ym, "status": "no file"})
            continue
        ref = make_bars(read_zip(zp), TF_MS[tf])
        agg = data[s].h4 if tf == "4h" else data[s].d1
        idx = np.searchsorted(agg.t, ref.t)
        ok = (idx < len(agg.t)) & (agg.t[np.minimum(idx, len(agg.t) - 1)] == ref.t)
        i, r = idx[ok], np.flatnonzero(ok)
        rel = {k: float(np.max(np.abs(getattr(agg, k)[i] / getattr(ref, k)[r] - 1))) if len(i) else None
               for k in ("o", "h", "l", "c", "v")}
        out.append({"symbol": s, "tf": tf, "month": ym, "bars_ref": int(len(ref)), "matched": int(ok.sum()),
                    "max_rel_diff": rel})
    return out


def crosscheck_db(db_path: Path, data: dict[str, Sym]) -> dict:
    """Описательно: сверка с локальной базой свечей проекта (data/market_data.db, источник binance/spot, REST
    data-api.binance.vision), только чтение. Совпадение по open_time; максимальное относительное расхождение."""
    import sqlite3
    if not Path(db_path).exists():
        return {"status": "no db"}
    con = sqlite3.connect(f"file:{Path(db_path).as_posix()}?mode=ro", uri=True)
    out = {}
    try:
        for s, sy in data.items():
            for tf, b in (("1h", sy.h1), ("15m", sy.m15)):
                rows = con.execute("SELECT open_time, open, high, low, close, volume FROM candles WHERE source='binance' "
                                   "AND market='spot' AND symbol=? AND tf=? ORDER BY open_time", (s, tf)).fetchall()
                if not rows:
                    out[f"{s}/{tf}"] = {"db_rows": 0}
                    continue
                a = np.asarray(rows, float)
                t = a[:, 0].astype(np.int64)
                t = t[t < b.t[-1] + 1]
                a = a[:len(t)]
                idx = np.searchsorted(b.t, t)
                ok = (idx < len(b)) & (b.t[np.minimum(idx, len(b) - 1)] == t)
                i = idx[ok]
                rel = {k: float(np.max(np.abs(getattr(b, k)[i] - a[ok, j]) / np.maximum(np.abs(a[ok, j]), 1e-12)))
                       for j, k in ((1, "o"), (2, "h"), (3, "l"), (4, "c"), (5, "v")) if ok.any()}
                lo = int(t[0])
                cache_n = int(np.sum((b.t >= lo) & (b.t <= t[-1]))) if len(t) else 0
                out[f"{s}/{tf}"] = {"db_rows": int(len(t)), "matched": int(ok.sum()), "cache_rows_same_span": cache_n,
                                    "max_rel_diff": rel}
    finally:
        con.close()
    return out


# ============================================================================================ индикаторы
def ema(x: np.ndarray, n: int) -> np.ndarray:
    """EMA, alpha = 2/(n+1), старт — SMA первых n значений (значение определено с индекса n−1)."""
    out = np.full(len(x), np.nan)
    if len(x) < n:
        return out
    a = 2.0 / (n + 1)
    v = float(np.mean(x[:n]))
    out[n - 1] = v
    xs = x.tolist()
    res = out.tolist()
    for i in range(n, len(xs)):
        v = v + a * (xs[i] - v)
        res[i] = v
    return np.asarray(res)


def atr(b: Bars, n: int = 14) -> np.ndarray:
    """ATR Уайлдера: старт — SMA первых n истинных диапазонов, далее (prev·(n−1) + TR)/n."""
    m = len(b)
    out = np.full(m, np.nan)
    if m < n:
        return out
    pc = np.concatenate([[b.c[0]], b.c[:-1]])
    tr = np.maximum(b.h - b.l, np.maximum(np.abs(b.h - pc), np.abs(b.l - pc)))
    tr[0] = b.h[0] - b.l[0]
    v = float(np.mean(tr[:n]))
    res = out.tolist()
    res[n - 1] = v
    trl = tr.tolist()
    for i in range(n, m):
        v = (v * (n - 1) + trl[i]) / n
        res[i] = v
    return np.asarray(res)


def htf_index(htf: Bars, t_close: np.ndarray) -> np.ndarray:
    """Индекс последнего бара старшего ТФ, закрытого не позже t_close (−1 — нет такого)."""
    return np.searchsorted(htf.tc, t_close, side="right") - 1


def rolling_prev(x: np.ndarray, n: int, fn) -> np.ndarray:
    """fn по ПРЕДЫДУЩИМ n значениям (x[i−n..i−1]); NaN для i < n."""
    out = np.full(len(x), np.nan)
    if len(x) <= n:
        return out
    w = np.lib.stride_tricks.sliding_window_view(x, n)[:-1]     # окно, заканчивающееся на i−1, для i = n..
    out[n:] = fn(w, axis=1)
    return out


def _take(a: np.ndarray, idx: np.ndarray) -> np.ndarray:
    """a[idx] с NaN для idx < 0."""
    out = np.full(len(idx), np.nan)
    ok = idx >= 0
    out[ok] = a[idx[ok]]
    return out


# ============================================================================================ режимы
def d1_regime(sy: Sym, t_close: np.ndarray, n_ema: int, slope_lag: int | None = None) -> np.ndarray:
    """Последний закрытый D1: close > EMA(n) [и EMA выше, чем slope_lag баров назад]; разогрев ≥ 200 баров D1."""
    d1 = sy.d1
    e = ema(d1.c, n_ema)
    d = htf_index(d1, t_close)
    ok = d >= D.WARMUP_D1_BARS - 1
    c, ed = _take(d1.c, d), _take(e, d)
    with np.errstate(invalid="ignore"):
        r = ok & (c > ed)
        if slope_lag:
            r &= ed > _take(e, np.where(d - slope_lag >= 0, d - slope_lag, -1))
    return r


def regime_mask(hyp: str, sy: Sym, t_close: np.ndarray) -> np.ndarray:
    """Условие режима гипотезы на моменты t_close (для плацебо и для сигналов)."""
    p = D.HYPOTHESES[hyp]["params"]
    if hyp == "H1":
        r = d1_regime(sy, t_close, p["d1_ema"], p["d1_slope_lag"])
        e4 = ema(sy.h4.c, p["h4_ema"])
        k = htf_index(sy.h4, t_close)
        with np.errstate(invalid="ignore"):
            return r & (_take(sy.h4.c, k) > _take(e4, k))
    return d1_regime(sy, t_close, p["d1_ema"])


# ============================================================================================ кандидаты
#: кандидат: (signal_t — время закрытия бара решения, entry_t, entry, stop, target|nan, extra: индекс бара входа)
@dataclass
class Cand:
    sym: str
    signal_t: int
    entry_t: int
    entry: float
    stop: float
    target: float
    ei: int              # индекс бара входа в ряду сопровождения (M15 для H1, H1 для H2/H3)
    info: dict


def h1_candidates(sy: Sym) -> list[Cand]:
    p = D.HYPOTHESES["H1"]["params"]
    b, m = sy.h1, sy.m15
    n = len(b)
    if n < 50 or not len(m):
        return []
    tc = b.tc
    reg = regime_mask("H1", sy, tc)
    e20 = ema(b.c, p["h1_pullback_ema"])
    a = atr(b, p["atr"])
    pb, lb, sl = p["pullback_bars"], p["trigger_lookback"], p["stop_lookback"]
    with np.errstate(invalid="ignore"):
        touch = (b.l <= e20).astype(float)
    pull = np.full(n, False)
    w = np.lib.stride_tricks.sliding_window_view(touch, pb)           # окно i−pb+1..i
    pull[pb - 1:] = w.max(axis=1) > 0
    hh = rolling_prev(b.h, lb, np.max)
    low6 = np.full(n, np.nan)
    low6[sl - 1:] = np.lib.stride_tricks.sliding_window_view(b.l, sl).min(axis=1)
    with np.errstate(invalid="ignore"):
        sig = reg & pull & (b.c > hh) & np.isfinite(a) & np.isfinite(e20)
    out = []
    for i in np.flatnonzero(sig):
        T = int(tc[i])
        j0 = int(np.searchsorted(m.t, T, side="left"))
        ent = None
        for j in range(j0, min(j0 + p["m15_bars"], len(m))):
            if m.t[j] >= T + H_MS:
                break
            if m.c[j] > b.h[i]:
                ent = j + 1
                break
        if ent is None or ent >= len(m):
            continue
        entry = float(m.o[ent])
        stop = float(low6[i] - p["stop_atr_mult"] * a[i])
        dist = (entry - stop) / entry
        if not (p["min_stop_pct"] <= dist <= p["max_stop_pct"]):
            continue
        out.append(Cand(sy.name, T, int(m.t[ent]), entry, stop, math.nan, ent, {"trigger_high": float(b.h[i])}))
    return out


def h2_candidates(sy: Sym) -> list[Cand]:
    p = D.HYPOTHESES["H2"]["params"]
    b4, b = sy.h4, sy.h1
    n4 = len(b4)
    if n4 < p["compression_lookback"] + 3 or not len(b):
        return []
    a4 = atr(b4, p["atr"])
    x = a4 / b4.c
    q = rolling_prev(x, p["compression_lookback"], lambda w, axis: np.quantile(w, p["compression_quantile"],
                                                                                axis=axis))
    # сжатие на баре k−1 относительно x[k−181..k−2]: q[k−1] — квантиль предыдущих 180 значений бара k−1
    comp = np.full(n4, False)
    with np.errstate(invalid="ignore"):
        comp[1:] = (x[:-1] <= q[:-1]) & np.isfinite(q[:-1]) & np.isfinite(x[:-1])
    L = rolling_prev(b4.h, p["breakout_lookback"], np.max)
    vmed = rolling_prev(b4.v, p["volume_lookback"], np.median)
    tc4 = b4.tc
    reg = regime_mask("H2", sy, tc4)
    with np.errstate(invalid="ignore"):
        sig = reg & comp & (b4.c > L) & (b4.v > p["volume_mult"] * vmed) & np.isfinite(a4)
    a1 = atr(b, p["atr"])
    out = []
    for k in np.flatnonzero(sig):
        T = int(tc4[k])
        lev = float(L[k])
        j0 = int(np.searchsorted(b.t, T, side="left"))
        ent = None
        for j in range(j0, min(j0 + p["retest_h1_bars"], len(b))):
            if np.isfinite(a1[j]) and b.l[j] <= lev + p["retest_atr_mult"] * a1[j] and b.c[j] > lev:
                ent = j + 1
                break
        if ent is None or ent >= len(b):
            continue
        entry = float(b.o[ent])
        stop = float(lev - p["stop_atr_mult_h4"] * a4[k])
        if entry <= stop:
            continue
        out.append(Cand(sy.name, int(b.tc[ent - 1]), int(b.t[ent]), entry, stop,
                        entry + p["target_r"] * (entry - stop), ent, {"level": lev, "breakout_t": T}))
    return out


def h3_candidates(sy: Sym) -> list[Cand]:
    p = D.HYPOTHESES["H3"]["params"]
    b, d1 = sy.h1, sy.d1
    n = len(b)
    if n < 60 or len(d1) < 4:
        return []
    tc = b.tc
    reg = regime_mask("H3", sy, tc)
    a = atr(b, p["atr"])
    vmed = rolling_prev(b.v, p["volume_lookback"], np.median)
    day0 = (b.t // D_MS) * D_MS
    pos = np.searchsorted(d1.t, day0, side="left")              # D1-бары строго до текущих суток
    nd = p["level_days"]
    lowmin = np.full(len(d1) + 1, np.nan)
    if len(d1) >= nd:
        lowmin[nd:] = np.lib.stride_tricks.sliding_window_view(d1.l, nd).min(axis=1)   # lowmin[pos] = min l[pos−3..pos−1]
    level = lowmin[pos]
    with np.errstate(invalid="ignore"):
        sig = (reg & np.isfinite(level) & np.isfinite(a) & np.isfinite(vmed)
               & (b.l < level - p["sweep_atr_mult"] * a) & (b.c > level) & (b.v >= vmed))
    out = []
    for i in np.flatnonzero(sig):
        if i + 1 >= n:
            continue
        entry = float(b.o[i + 1])
        stop = float(b.l[i] - p["stop_atr_mult"] * a[i])
        if entry <= stop:
            continue
        out.append(Cand(sy.name, int(tc[i]), int(b.t[i + 1]), entry, stop, entry + p["target_r"] * (entry - stop),
                        i + 1, {"level": float(level[i])}))
    return out


CANDIDATES = {"H1": h1_candidates, "H2": h2_candidates, "H3": h3_candidates}


# ============================================================================================ сопровождение
def _bar_exit(o, h, l, stop, target):  # noqa: E741
    """Выход внутри бара (стоп приоритетнее цели): (цена, причина) или None."""
    if o <= stop:
        return o, "stop_gap"
    if l <= stop:
        return stop, "stop"
    if target == target and h >= target:          # цель (не NaN)
        return target, "target"
    return None


def sim_path(b: Bars, ei: int, stop: float, target: float, *, open_exit_t: int | None = None,
             close_exit_t: int | None = None, close_exit_bars: int | None = None) -> dict:
    """Сопровождение с бара входа ei (вход по open[ei]).
    open_exit_t — выход по open первого бара с открытием ≥ этого времени;
    close_exit_t — выход по close первого бара с закрытием ≥ этого времени;
    close_exit_bars — выход по close бара ei + close_exit_bars − 1."""
    n = len(b)
    j_end = n - 1
    if close_exit_bars is not None:
        j_end = min(j_end, ei + close_exit_bars - 1)
    if close_exit_t is not None:
        j_end = min(j_end, int(np.searchsorted(b.tc, close_exit_t, side="left")))
    j_open = n
    if open_exit_t is not None:
        j_open = int(np.searchsorted(b.t, open_exit_t, side="left"))
    last = min(j_end, j_open - 1)
    if last >= ei:
        sl = slice(ei, last + 1)
        hit = (b.o[sl] <= stop) | (b.l[sl] <= stop)
        if target == target:
            hit |= b.h[sl] >= target
        k = int(np.argmax(hit)) if hit.any() else -1
        if k >= 0:
            j = ei + k
            px, why = _bar_exit(b.o[j], b.h[j], b.l[j], stop, target)
            et = int(b.t[j]) if why == "stop_gap" else int(b.tc[j])
            return {"exit": float(px), "exit_t": et, "reason": why}
    if j_open <= j_end and j_open < n:
        return {"exit": float(b.o[j_open]), "exit_t": int(b.t[j_open]), "reason": "open_exit"}
    if j_end >= ei:
        reason = "eod" if j_end == n - 1 and not (
            (close_exit_bars is not None and ei + close_exit_bars - 1 == n - 1)
            or (close_exit_t is not None and b.tc[j_end] >= close_exit_t)) else "time"
        return {"exit": float(b.c[j_end]), "exit_t": int(b.tc[j_end]), "reason": reason}
    return {"exit": float(b.o[ei]), "exit_t": int(b.t[ei]), "reason": "eod"}


def simulate(hyp: str, sy: Sym, c: Cand, e20: np.ndarray | None = None) -> dict:
    p = D.HYPOTHESES[hyp]["params"]
    if hyp == "H1":
        if e20 is None:
            e20 = ema(sy.h4.c, p["exit_h4_ema"])
        tc4 = sy.h4.tc
        k0 = int(np.searchsorted(tc4, c.entry_t, side="right"))     # первый H4 с закрытием > входа
        with np.errstate(invalid="ignore"):
            below = np.flatnonzero(sy.h4.c[k0:] < e20[k0:])
        h4x = int(tc4[k0 + below[0]]) if len(below) else None
        tmax = c.entry_t + p["max_hold_days"] * D_MS
        r = sim_path(sy.m15, c.ei, c.stop, math.nan, open_exit_t=min(tmax, h4x) if h4x else tmax)
        if r["reason"] == "open_exit":
            r["reason"] = "h4_ema20" if h4x is not None and h4x <= tmax else "time"
        return r
    if hyp == "H2":
        return sim_path(sy.h1, c.ei, c.stop, c.target, close_exit_t=c.entry_t + p["max_hold_days"] * D_MS)
    return sim_path(sy.h1, c.ei, c.stop, c.target, close_exit_bars=p["max_hold_h1_bars"])


def select_trades(hyp: str, sy: Sym, cands: list[Cand], start_ms: int) -> list[dict]:
    """Жадный отбор по времени входа, одна позиция на монету; сопровождаются только принятые кандидаты."""
    out, last_exit = [], -1
    e20 = ema(sy.h4.c, D.HYPOTHESES["H1"]["params"]["exit_h4_ema"]) if hyp == "H1" else None
    for c in sorted(cands, key=lambda c: (c.entry_t, c.signal_t)):
        if c.entry_t < start_ms or c.entry_t < last_exit:
            continue
        r = simulate(hyp, sy, c, e20)
        last_exit = r["exit_t"]
        out.append({"hyp": hyp, "sym": sy.name, "signal_t": c.signal_t, "entry_t": c.entry_t, "entry": c.entry,
                    "stop": c.stop, "target": c.target, **r, "risk_pct": (c.entry - c.stop) / c.entry,
                    "hold_h": (r["exit_t"] - c.entry_t) / H_MS})
    return out


def net(entry, exit_, stop, cost):
    """(R, доля) после издержек `cost` на сторону."""
    pnl = exit_ - entry - cost * (entry + exit_)
    return pnl / (entry - stop), pnl / entry


# ============================================================================================ аудит причинности
def candidate_keys(hyp: str, sy: Sym, before_ms: int) -> list[tuple]:
    return [(c.signal_t, c.entry_t, round(c.entry, 10), round(c.stop, 10),
             None if c.target != c.target else round(c.target, 10))
            for c in CANDIDATES[hyp](sy) if c.entry_t < before_ms]


def causality_audit(data: dict[str, Sym], n_checks: int = 10, seed: int = 11) -> dict:
    """Усечение будущих баров (открытие ≥ cut) не меняет кандидатов со входом < cut − 1 ч (включая агрегаты
    4h/1d, пересчитанные из усечённых часов — незакрытый бар старшего ТФ не должен влиять на решения)."""
    rng = np.random.default_rng(seed)
    res, ok = [], True
    for s, sy in data.items():
        full = {h: candidate_keys(h, sy, 1 << 62) for h in CANDIDATES}
        lo, hi = int(sy.h1.t[0]) + 300 * D_MS, int(sy.h1.t[-1])
        for cut in rng.integers(lo, hi, size=n_checks):
            cut = int(cut) - int(cut) % M15_MS            # на границе 15 мин (не обязательно часа/4 ч/суток)
            tr = sy.upto(cut)
            # значения старших ТФ на всех часовых барах, закрытых к моменту cut, — те же, что на полных данных
            k = int(np.searchsorted(sy.h1.tc, cut, side="right"))
            T = sy.h1.tc[:k]
            for nm, f_full, f_tr in (("d1_close", sy.d1, tr.d1), ("h4_close", sy.h4, tr.h4)):
                a_ = _take(f_full.c, htf_index(f_full, T))
                b_ = _take(f_tr.c, htf_index(f_tr, T))
                same = bool(np.array_equal(a_, b_, equal_nan=True))
                ok &= same
                if not same:
                    res.append({"symbol": s, "feature": nm, "cut": iso(cut)})
            for h in CANDIDATES:
                same = bool(np.array_equal(regime_mask(h, sy, T), regime_mask(h, tr, T)))
                ok &= same
                if not same:
                    res.append({"symbol": s, "hyp": h, "regime": True, "cut": iso(cut)})
            for h in CANDIDATES:
                a = [k for k in full[h] if k[1] < cut - H_MS]
                b = candidate_keys(h, tr, cut - H_MS)
                same = a == b
                ok &= same
                if not same:
                    res.append({"symbol": s, "hyp": h, "cut": iso(cut), "full": len(a), "truncated": len(b)})
    return {"ok": bool(ok), "checks": n_checks * len(data) * len(CANDIDATES), "mismatches": res}


# ============================================================================================ оценка
def _period_of(t: int) -> str | None:
    for k, (a, b) in D.PERIODS.items():
        if ms(a) <= t < ms(b):
            return k
    return None


def _year(t: int) -> int:
    return int(str(np.datetime64(int(t), "ms"))[:4])


def btc_bull(data: dict[str, Sym], t_ms: np.ndarray) -> np.ndarray:
    b = data["BTCUSDT"].d1
    e = ema(b.c, 200)
    d = htf_index(b, t_ms)
    with np.errstate(invalid="ignore"):
        return (_take(b.c, d) > _take(e, d))


def metrics(tr: list[dict], cost: float, *, n_trials: float | None = None, exposure_hours: float | None = None,
            boot: bool = True) -> dict:
    from strategy_lab import stats as st
    from strategy_lab import validation as V
    n = len(tr)
    if n == 0:
        return {"trades": 0}
    o = sorted(range(n), key=lambda i: tr[i]["entry_t"])
    R = np.array([net(tr[i]["entry"], tr[i]["exit"], tr[i]["stop"], cost)[0] for i in o])
    P = np.array([net(tr[i]["entry"], tr[i]["exit"], tr[i]["stop"], cost)[1] for i in o])
    s = st.summarize(R, n_boot=0)
    pf = s["profit_factor"]
    out = {"trades": n, "win_rate": s["win_rate"], "profit_factor": pf, "exp_r": float(R.mean()),
           "exp_pct": float(P.mean() * 100), "median_r": float(np.median(R)), "sum_r": float(R.sum()),
           "max_dd_r": s["max_drawdown_r"], "avg_hold_h": float(np.mean([tr[i]["hold_h"] for i in o])),
           "avg_risk_pct": float(np.mean([tr[i]["risk_pct"] for i in o]) * 100)}
    if exposure_hours:
        out["exposure_pct"] = float(sum(tr[i]["hold_h"] for i in o) / exposure_hours * 100)
    if boot and n >= 3:
        et = np.array([tr[i]["entry_t"] // 1000 for i in o])
        xt = np.array([tr[i]["exit_t"] // 1000 for i in o])
        v = V.validate_trades("x", et, R, exit_t=xt, symbols=[tr[i]["sym"] for i in o],
                              n_trials=n_trials or 1)
        bb = v["net"]["bootstrap"]
        out["ci95_exp_r"] = bb.get("ci_mean")
        out["p_value"] = bb.get("p_value")
        out["n_eff"] = v["neff"]["n_eff"]
        d = v["dsr"]
        out["dsr"] = d["total"]["dsr"] if d.get("applicable") else None
        out["dsr_note"] = None if d.get("applicable") else d.get("reason")
        out["sr_per_trade"] = d["total"]["sr"] if d.get("applicable") else None
    return out


def coin_hours(data: dict[str, Sym], period: str) -> dict[str, float]:
    a, b = (ms(x) for x in D.PERIODS[period])
    out = {}
    for s, sy in data.items():
        if len(sy.d1) < D.WARMUP_D1_BARS:
            out[s] = 0.0
            continue
        first = int(sy.d1.tc[D.WARMUP_D1_BARS - 1])
        lo, hi = max(a, first), min(b, int(sy.h1.tc[-1]))
        out[s] = max(0, hi - lo) / H_MS
    return out


def placebo(hyp: str, data: dict[str, Sym], trades: list[dict], period: str, cost: float, reps: int,
            seed: int) -> dict:
    """Случайные входы (open часового бара) той же монеты в том же периоде среди часов режима гипотезы,
    удержание = длительность каждой реальной сделки, выход по времени, те же издержки."""
    a, b = (ms(x) for x in D.PERIODS[period])
    rng = np.random.default_rng(seed)
    sums = np.zeros(reps)
    n_tot = 0
    elig_info = {}
    for s, sy in data.items():
        mine = [t for t in trades if t["sym"] == s]
        if not mine:
            continue
        h = sy.h1
        reg = regime_mask(hyp, sy, h.tc)                      # режим на закрытии бара j−1 → вход по open j
        ok = np.zeros(len(h), bool)
        ok[1:] = reg[:-1]
        ok &= (h.t >= a) & (h.t < b)
        elig = np.flatnonzero(ok)
        elig_info[s] = int(len(elig))
        if not len(elig):
            continue
        hold = np.array([t["hold_h"] * H_MS for t in mine], np.int64)
        idx = elig[rng.integers(0, len(elig), size=(reps, len(mine)))]
        t0 = h.t[idx]
        jx = np.searchsorted(h.t, t0 + hold[None, :], side="left")
        last = len(h) - 1
        ex = np.where(jx <= last, h.o[np.minimum(jx, last)], h.c[last])
        en = h.o[idx]
        pct = (ex - en - cost * (en + ex)) / en
        sums += pct.sum(axis=1)
        n_tot += len(mine)
    means = sums / max(n_tot, 1) * 100
    real = float(np.mean([net(t["entry"], t["exit"], t["stop"], cost)[1] for t in trades]) * 100) if trades else None
    pctl = float(np.mean(means < real) * 100) if real is not None and n_tot else None
    return {"reps": reps, "real_exp_pct": real, "placebo_mean_pct": float(means.mean()) if n_tot else None,
            "placebo_p95_pct": float(np.quantile(means, 0.95)) if n_tot else None, "percentile": pctl,
            "eligible_hours": elig_info}


def bh_in_regime(hyp: str, data: dict[str, Sym], period: str, avg_hold_h: float | None) -> dict:
    """Buy-and-hold в часы режима (без издержек): средняя часовая доходность × среднее удержание и сложная сумма."""
    a, b = (ms(x) for x in D.PERIODS[period])
    out = {}
    allr = []
    for s, sy in data.items():
        h = sy.h1
        reg = regime_mask(hyp, sy, h.tc)
        r = np.zeros(len(h))
        r[1:] = h.c[1:] / h.c[:-1] - 1
        m = np.zeros(len(h), bool)
        m[1:] = reg[:-1]
        m &= (h.t >= a) & (h.t < b)
        rr = r[m]
        allr.append(rr)
        out[s] = {"hours": int(m.sum()), "mean_h_pct": float(rr.mean() * 100) if len(rr) else None,
                  "compound_pct": float((np.prod(1 + rr) - 1) * 100) if len(rr) else None}
    pooled = np.concatenate(allr) if allr else np.zeros(0)
    mh = float(pooled.mean()) if len(pooled) else None
    return {"per_coin": out, "pooled_mean_h_pct": mh * 100 if mh is not None else None,
            "drift_per_avg_trade_pct": mh * avg_hold_h * 100 if (mh is not None and avg_hold_h) else None}


def decide(oos_base: dict, oos_stress: dict, plc: dict, coins_pos: int) -> dict:
    n = oos_base.get("trades", 0)
    c = {"oos_exp_base_gt0": n > 0 and oos_base["exp_r"] > 0,
         "oos_exp_stress_gt0": n > 0 and oos_stress["exp_r"] > 0,
         "placebo_pctl_ge95": plc.get("percentile") is not None and plc["percentile"] >= D.PLACEBO_PCTL,
         "coins_positive_ge3": coins_pos >= D.MIN_COINS_POSITIVE,
         "oos_trades_ge40": n >= D.MIN_OOS_TRADES}
    if all(c.values()):
        code = "candidate for forward virtual trading (Shadow)"
    elif n < D.MIN_OOS_TRADES:
        code = "inconclusive"
    else:
        code = "rejected"
    return {"decision": code, "criteria": c, "coins_positive": coins_pos}


def evaluate(data: dict[str, Sym], *, n_trials: int, reps: int | None = None) -> dict:
    reps = reps or D.PLACEBO["reps"]
    start = ms(D.PERIODS["IS"][0])
    rep = {"hypotheses": {}, "trades": {}, "decisions": {}}
    hours = {p: coin_hours(data, p) for p in D.PERIODS}
    for hyp in D.HYPOTHESES:
        allt = []
        for s, sy in data.items():
            allt += select_trades(hyp, sy, CANDIDATES[hyp](sy), start)
        bull = btc_bull(data, np.array([t["entry_t"] for t in allt], np.int64)) if allt else np.zeros(0, bool)
        for t, bl in zip(allt, bull):
            t["period"] = _period_of(t["entry_t"])
            t["year"] = _year(t["entry_t"])
            t["btc_bull"] = bool(bl)
            t["r_base"], t["pct_base"] = net(t["entry"], t["exit"], t["stop"], D.COSTS["base"])
            t["r_stress"], t["pct_stress"] = net(t["entry"], t["exit"], t["stop"], D.COSTS["stress"])
        allt = [t for t in allt if t["period"]]
        rep["trades"][hyp] = allt
        H = {}
        for per in D.PERIODS:
            tp = [t for t in allt if t["period"] == per]
            ph = sum(hours[per].values())
            res = {}
            for cn, cv in D.COSTS.items():
                if cn not in ("base", "stress"):
                    continue
                res[cn] = metrics(tp, cv, n_trials=n_trials, exposure_hours=ph)
                res[cn]["per_coin"] = {s: metrics([t for t in tp if t["sym"] == s], cv, boot=False,
                                                  exposure_hours=hours[per][s] or None) for s in D.SYMBOLS}
                yrs = sorted({t["year"] for t in tp})
                res[cn]["per_year"] = {y: metrics([t for t in tp if t["year"] == y], cv, boot=False) for y in yrs}
            res["placebo"] = placebo(hyp, data, tp, per, D.COSTS["base"], reps, D.PLACEBO["seed"])
            res["placebo_stress"] = placebo(hyp, data, tp, per, D.COSTS["stress"], reps, D.PLACEBO["seed"] + 1)
            res["bh_in_regime"] = bh_in_regime(hyp, data, per, res["base"].get("avg_hold_h"))
            res["by_btc_regime"] = {k: metrics([t for t in tp if t["btc_bull"] == v], D.COSTS["base"], boot=False)
                                    for k, v in (("btc_bull", True), ("btc_not_bull", False))}
            reasons = sorted({t["reason"] for t in tp})
            res["by_exit_reason"] = {k: metrics([t for t in tp if t["reason"] == k], D.COSTS["base"], boot=False)
                                     for k in reasons}
            H[per] = res
        ob = H["OOS"]["base"]
        coins_pos = sum(1 for s in D.SYMBOLS if ob["per_coin"][s].get("trades", 0) > 0
                        and ob["per_coin"][s]["exp_r"] > 0)
        rep["decisions"][hyp] = decide(ob, H["OOS"]["stress"], H["OOS"]["placebo"], coins_pos)
        rep["hypotheses"][hyp] = H
    rep["n_trials"] = n_trials
    rep["periods"] = D.PERIODS
    rep["costs"] = D.COSTS
    return rep


# ============================================================================================ вывод
def write_trades(out: Path, rep: dict) -> None:
    cols = ["hyp", "sym", "period", "year", "signal_t", "entry_t", "entry", "stop", "target", "exit_t", "exit",
            "reason", "hold_h", "risk_pct", "r_base", "pct_base", "r_stress", "pct_stress", "btc_bull"]
    with open(out / "trades.csv", "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(cols)
        for hyp, tr in rep["trades"].items():
            for t in tr:
                w.writerow([iso(t[k]) if k in ("signal_t", "entry_t", "exit_t") else t.get(k) for k in cols])


def _f(v, nd=2, sign=True):
    if v is None or (isinstance(v, float) and not math.isfinite(v)):
        return "—" if v is None else ("inf" if v > 0 else "-inf")
    if isinstance(v, str):
        return v
    return f"{v:+.{nd}f}" if sign else f"{v:.{nd}f}"


def markdown(rep: dict) -> str:
    L = [f"Испытаний в реестре (N для DSR): {rep['n_trials']}", ""]
    L += ["| Гип. | Период | Издержки | Сделки | WR | PF | Ож. R | Ож. % | Сумма R | MaxDD R | 95 % ДИ ож. R | "
          "DSR | Удерж. ч | Эксп. % | Плацебо перц. | Монет > 0 |", "|---" * 16 + "|"]
    for hyp, H in rep["hypotheses"].items():
        for per in D.PERIODS:
            for cn in ("base", "stress"):
                m = H[per][cn]
                plc = H[per]["placebo" if cn == "base" else "placebo_stress"]
                pos = sum(1 for s in D.SYMBOLS if m["per_coin"][s].get("trades", 0) and m["per_coin"][s]["exp_r"] > 0)
                if not m.get("trades"):
                    L.append(f"| {hyp} | {per} | {cn} | 0 |" + " — |" * 12)
                    continue
                ci = m.get("ci95_exp_r")
                L.append(f"| {hyp} | {per} | {cn} | {m['trades']} | {m['win_rate'] * 100:.1f} % | "
                         f"{_f(m['profit_factor'], 2, False)} | {_f(m['exp_r'], 3)} | {_f(m['exp_pct'], 3)} | "
                         f"{_f(m['sum_r'], 1)} | {_f(m['max_dd_r'], 1, False)} | "
                         f"{'[' + _f(ci[0], 3) + '; ' + _f(ci[1], 3) + ']' if ci else '—'} | "
                         f"{_f(m.get('dsr'), 3, False)} | {_f(m['avg_hold_h'], 1, False)} | "
                         f"{_f(m.get('exposure_pct'), 1, False)} | {_f(plc.get('percentile'), 1, False)} | {pos}/5 |")
    L += ["", "### Решения (правило предрегистрации)", ""]
    for hyp, d in rep["decisions"].items():
        L.append(f"* **{hyp}: {d['decision']}** — " + ", ".join(f"{k} {'✓' if v else '✗'}"
                                                              for k, v in d["criteria"].items()))
    L += ["", "### По монетам (база): сделки / ож. R / ож. %", "",
          "| Гип. | Период | " + " | ".join(D.SYMBOLS) + " |", "|---|---|" + "---|" * len(D.SYMBOLS)]
    for hyp, H in rep["hypotheses"].items():
        for per in D.PERIODS:
            pc = H[per]["base"]["per_coin"]
            L.append(f"| {hyp} | {per} | " + " | ".join(
                f"{pc[s]['trades']} / {_f(pc[s]['exp_r'], 3)} / {_f(pc[s]['exp_pct'], 2)}" if pc[s].get("trades")
                else "0" for s in D.SYMBOLS) + " |")
    yrs = sorted({y for H in rep["hypotheses"].values() for per in D.PERIODS for y in H[per]["base"]["per_year"]})
    L += ["", "### По годам (база): сделки / ож. R / сумма R", "", "| Гип. | " + " | ".join(map(str, yrs)) + " |",
          "|---|" + "---|" * len(yrs)]
    for hyp, H in rep["hypotheses"].items():
        py = {**H["IS"]["base"]["per_year"], **H["OOS"]["base"]["per_year"]}
        L.append(f"| {hyp} | " + " | ".join(
            f"{py[y]['trades']} / {_f(py[y]['exp_r'], 2)} / {_f(py[y]['sum_r'], 1)}" if y in py and py[y].get("trades")
            else "0" for y in yrs) + " |")
    L += ["", "### Плацебо и buy-and-hold в режиме (база; % на сделку)", "",
          "| Гип. | Период | Реальное ож. % | Плацебо ср. % | Плацебо 95-й % | Перцентиль | Дрейф B&H на сделку % |",
          "|---|---|---|---|---|---|---|"]
    for hyp, H in rep["hypotheses"].items():
        for per in D.PERIODS:
            p, bh = H[per]["placebo"], H[per]["bh_in_regime"]
            L.append(f"| {hyp} | {per} | {_f(p['real_exp_pct'], 3)} | {_f(p['placebo_mean_pct'], 3)} | "
                     f"{_f(p['placebo_p95_pct'], 3)} | {_f(p['percentile'], 1, False)} | "
                     f"{_f(bh['drift_per_avg_trade_pct'], 3)} |")
    L += ["", "### Режим BTC при входе и причина выхода (база): сделки / ож. R", "",
          "| Гип. | Период | BTC > EMA200 | BTC ≤ EMA200 | Причины выхода |", "|---|---|---|---|---|"]
    for hyp, H in rep["hypotheses"].items():
        for per in D.PERIODS:
            br, er = H[per]["by_btc_regime"], H[per]["by_exit_reason"]
            g = lambda m: f"{m['trades']} / {_f(m['exp_r'], 3)}" if m.get("trades") else "0"  # noqa: E731
            L.append(f"| {hyp} | {per} | {g(br['btc_bull'])} | {g(br['btc_not_bull'])} | "
                     + "; ".join(f"{k}: {g(v)}" for k, v in er.items()) + " |")
    return "\n".join(L) + "\n"
