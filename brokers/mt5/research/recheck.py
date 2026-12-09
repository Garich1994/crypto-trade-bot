"""Перепроверка допущенных правил MT5 и качество выходов — причинная модель исполнения (2026-12-09).

Предрегистрация и критерии решений: `docs/MT5_RECHECK_EXITS.md` (закоммичено ДО прогона на реальных данных).
Запуск: `scripts/mt5_recheck_exits.py`. Тесты: `tests/test_mt5_recheck.py`.

Модуль только ВЫЗЫВАЕТ функции правил (`families.py`, `htf2_families.py`), признаки (`features.py`) и пересчёт
валюты (`costs.FX`, `SymbolCosts.usd/rollovers`) — ни одной строки в них не меняет, поэтому отпечатки допущенных
правил (`desk.rule_hash`: volatility_breakout 7b14c79e57e1d719, supply_demand ded264596f1a26a6) прежние.

Чем модель отличается от модели допуска (protocol.py + simulator.py + costs.py, методология mt5-1):

* данные — физически невозможные свечи брокера удаляются причинно (сравнение только с ПРЕДЫДУЩИМ закрытием,
  `htf2_families.clean_rows`); условие не принимается при аномальной свече в окне ATR — как DATA_ANOMALY отдела
  (`htf2_families.anomaly_guard` = `desk.bar_anomaly` 41118b4, только прошлые бары);
* спред — опора = скользящая медиана ненулевых спредов ПРЕДЫДУЩИХ 500 баров H1 (в модели допуска — медиана
  всего ряда D1, включая будущие бары и финальную выборку); спред бара = max(спред бара H1, опора);
* вход — как отдел: после закрытия бара с условием, в окне входа отдела (D1 2 ч, H4 30 мин), на открытии первого
  бара H1, чей спред не выше 3× опоры (SPREAD_ANOMALY отдела); лонг по ask, шорт по bid, проскальзывание
  0.25× опоры; если такого бара в окне нет — сделки нет;
* путь сделки — по барам H1 (стоп и цель внутри бара D1 упорядочены по часам; если в одном часе задеты оба —
  стоп); стоп исполняется хуже на 1× опорного спреда (как `stop_slippage_spreads` Risk Engine v2), разрыв через
  стоп — по открытию; шорт закрывается по ask (bid + спред бара);
* выход по времени — на открытии первого бара H1 после закрытия max_bars-го бара (как `_time_exits` отдела);
* комиссия $7 за лот за круг; свопы — текущие ставки спецификации по полуночам сервера (тройной день из
  спецификации); ДОПУЩЕНИЕ: исторические ставки были другими (истории ставок в хранилище нет);
* пересчёт в USD — по закрытиям H1 соответствующей пары не позже момента пересчёта (`costs.FX`, причинно);
* сценарии издержек ×1.5 и ×2: спред, проскальзывание, комиссия и ОТРИЦАТЕЛЬНЫЕ свопы (положительный своп не
  увеличивается); R всегда нормирован на риск базового сценария, чтобы сценарии сравнивались.

Два режима входа (оба предрегистрированы):
* `session` (основной) — окно входа отсчитывается от первого бара H1 после закрытия бара условия (после выходных
  — открытие недели), то есть смысл исследования «вход на открытии следующего бара»;
* `desk` — как отдел 41118b4: окно отсчитывается от момента закрытия бара (`closed_at = t + таймфрейм`); бар
  пятницы закрывается, когда рынок уже закрыт, поэтому такие условия отдел не исполняет (ENTRY_LATE).
"""
from __future__ import annotations

import json
import math
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pandas as pd

from brokers.mt5.research import families as FAM
from brokers.mt5.research import features as F
from brokers.mt5.research import htf2_families as H2
from brokers.mt5.research.costs import BASE, FX, SymbolCosts

TF_S = FAM.TF_SECONDS
#: как desk.ENTRY_WINDOW_S / SPREAD_ANOMALY_X (41118b4)
ENTRY_WINDOW_S = {"4h": 1800, "1d": 7200}
SPREAD_X = 3.0
REF_WINDOW = 500
REF_MIN = 50
SLIP_MKT = 0.25
SLIP_STOP = 1.0
COMMISSION_USD = 7.0
MAX_RISK_USD = 25.0
TIME_BARS = {"1d": 5, "4h": 6}
VOL_CALM = 0.5
DAY = 86400
#: длиннее выходных с праздниками — значит, баров H1 за этот период в хранилище нет
MAX_GAP_S = 4 * DAY
#: спред бара больше этой доли предыдущего закрытия физически невозможен (битое значение брокера)
BROKEN_SPREAD_FRAC = 0.5

#: разбиение — как в исследованиях реестра (study.split); `pre` — до разработки, реестром НЕ использовался
SPLITS = {
    "1d": {"pre": (None, 1459458000), "is": (1459458000, 1693526400), "oos": (1693526400, 1796594401),
           "post": (1796594401, None)},
    "4h": {"pre": (None, 1444698000), "is": (1444698000, 1690848000), "oos": (1690848000, 1796724001),
           "post": (1796724001, None)},
}

#: условия: допущенные (hypothesis_id из реестра) и ближайшие наводки; параметры — зарегистрированные, без подбора
CONDITIONS = {
    "volatility_breakout_1d": {"family": "volatility_breakout", "tf": "1d", "params": {"k": 2.0}, "stop_atr": 1.5,
                               "rr": 2.5, "hid": "hy_c9a53c9f2f9d4e0e", "cls": "trend", "admitted": True},
    "supply_demand_1d": {"family": "supply_demand", "tf": "1d", "params": {"k": 2.0, "life": 60}, "stop_atr": 2.5,
                         "rr": 2.5, "hid": "hy_6c6338eaa6374b86", "cls": "trend", "admitted": True},
    "shock_reversion_1d": {"family": "shock_reversion", "tf": "1d", "params": {"k": 3.0}, "stop_atr": 2.5,
                           "rr": 3.0, "hid": "hy_e37559c1b6db45cb", "cls": "mr", "admitted": False},
    "donchian_breakout_1d": {"family": "donchian_breakout", "tf": "1d", "params": {"n": 20}, "stop_atr": 1.5,
                             "rr": 3.0, "hid": None, "cls": "trend", "admitted": False},
    "regime_switch_4h": {"family": "regime_switch", "tf": "4h", "params": {"er_n": 20, "er_thr": 0.3},
                         "stop_atr": 2.5, "rr": 1.5, "hid": "hy_c84a2b10032e4050", "cls": "split", "admitted": False},
}

#: выходы (все — со стопом брокера stop_atr·ATR бара условия; cap — предел удержания в барах таймфрейма условия)
EXITS = {
    "rr0.5": {"target": 0.5}, "rr1": {"target": 1.0}, "rr1.5": {"target": 1.5}, "rr2": {"target": 2.0},
    "rr2.5": {"target": 2.5}, "rr3": {"target": 3.0},
    "trail": {"target": None, "trail": True, "cap_mult": 2},
    "reversal": {"target": None, "reversal": True, "cap_mult": 2},
    "time": {"target": None, "time_bars": True},
    "mr_reversal": {"target": None, "reversal": True},
    "vol": {"target": None, "vol": True},
}
#: механизм → выходы (предрегистрация: пробой/тренд — большие цели и трейлинг; возврат к среднему — короткие цели,
#: время, возврат условия, волатильность); база сравнения — R:R 2 (минимум владельца)
CLASS_EXITS = {"trend": ("rr2", "rr3", "trail", "reversal"),
               "mr": ("rr0.5", "rr1", "rr1.5", "rr2", "time", "mr_reversal", "vol")}
BASELINE_EXIT = "rr2"


# ============================================================================================ данные (только чтение)
class ROHistory:
    """Хранилище баров MT5 только для чтения (sqlite `mode=ro`): схема и режим журнала не трогаются."""

    def __init__(self, path: str | Path):
        self.uri = f"file:{Path(path).as_posix()}?mode=ro"

    def _q(self, sql: str, args: tuple) -> list:
        con = sqlite3.connect(self.uri, uri=True, timeout=60)
        try:
            return con.execute(sql, args).fetchall()
        finally:
            con.close()

    def spec(self, symbol: str) -> dict | None:
        r = self._q("SELECT spec FROM specs WHERE symbol=?", (symbol,))
        return json.loads(r[0][0]) if r else None

    def bars(self, symbol: str, tf: str, start_ms: int | None = None, end_ms: int | None = None, *,
             allow_tz_uncertain: bool = False) -> list[dict]:
        q = ("SELECT open_time, open, high, low, close, tick_volume, spread_points, real_volume, tz_uncertain "
             "FROM bars WHERE symbol=? AND tf=?")
        a: list = [symbol, tf]
        if start_ms is not None:
            q, a = q + " AND open_time>=?", a + [start_ms]
        if end_ms is not None:
            q, a = q + " AND open_time<?", a + [end_ms]
        keys = ("open_time_ms", "open", "high", "low", "close", "tick_volume", "spread_points", "real_volume",
                "tz_uncertain")
        out = [dict(zip(keys, r)) for r in self._q(q + " ORDER BY open_time", tuple(a))]
        return out if allow_tz_uncertain else [b for b in out if not b["tz_uncertain"]]


def h1_ref(sp: np.ndarray) -> np.ndarray:
    """Опорный спред на баре k: медиана ненулевых спредов баров k−500..k−1 (бар k и будущие не участвуют)."""
    s = pd.Series(np.where(np.asarray(sp, float) > 0, sp, np.nan))
    return s.shift(1).rolling(REF_WINDOW, min_periods=REF_MIN).median().to_numpy()


@dataclass
class H1:
    t: np.ndarray
    o: np.ndarray
    h: np.ndarray
    l: np.ndarray  # noqa: E741
    c: np.ndarray
    sp: np.ndarray
    ref: np.ndarray

    @classmethod
    def from_rows(cls, rows: list[dict]) -> "H1":
        a = np.array([(r["open_time_ms"] // 1000, r["open"], r["high"], r["low"], r["close"],
                       r.get("spread_points") or 0) for r in rows], float).reshape(-1, 6)
        sp = a[:, 5]
        return cls(a[:, 0].astype(np.int64), a[:, 1], a[:, 2], a[:, 3], a[:, 4], sp, h1_ref(sp))


@dataclass
class Sym:
    symbol: str
    tf: str
    sig: F.Bars
    h1: H1
    spec: dict
    costs: SymbolCosts
    dropped: dict

    @property
    def pt(self) -> float:
        return float(self.spec["point"])

    @property
    def cs(self) -> float:
        return float(self.spec["trade_contract_size"])


def clean(rows: list[dict], point: float) -> tuple[list[dict], list[dict]]:
    """Физически невозможные бары удаляются причинно: цена (`htf2_families.clean_rows`) и спред больше половины
    предыдущего закрытия (пример — XPTUSD H1 2026-10-27 01:00Z: спред 1 791 602 332 пункта у «замёрзшего» бара)."""
    rows, drop = H2.clean_rows(rows)
    keep, prev_c = [], None
    for r in rows:
        if prev_c is not None and float(r.get("spread_points") or 0) * point > BROKEN_SPREAD_FRAC * prev_c:
            drop.append(r)
            continue
        keep.append(r)
        prev_c = float(r["close"])
    return keep, sorted(drop, key=lambda r: r["open_time_ms"])


def load_h1(hist, symbol: str) -> tuple[H1 | None, list[int]]:
    spec = hist.spec(symbol) or {}
    rows, drop = clean(hist.bars(symbol, "1h"), float(spec.get("point") or 0.0))
    if len(rows) < REF_WINDOW:
        return None, [int(r["open_time_ms"]) for r in drop]
    return H1.from_rows(rows), [int(r["open_time_ms"]) for r in drop]


def load_symbol(hist, symbol: str, tf: str, fx: FX, h1: tuple | None = None) -> Sym | None:
    """Ряд таймфрейма условия и H1 (без битых свечей, причинно). `h1` — уже загруженный (H1, удалённые)."""
    spec = hist.spec(symbol)
    if spec is None:
        return None
    sig_rows, d1 = clean(hist.bars(symbol, tf), float(spec["point"]))
    hb, dh = h1 if h1 is not None else load_h1(hist, symbol)
    if len(sig_rows) < F.WARMUP + 50 or hb is None:
        return None
    sig = F.from_rows(symbol, tf, sig_rows)
    costs = SymbolCosts(spec, np.zeros(1), BASE, fx=fx)
    return Sym(symbol, tf, sig, hb, spec, costs, {tf: [int(r["open_time_ms"]) for r in d1], "1h": list(dh)})


# ============================================================================================ условия
def conditions(sym: Sym, cond: dict) -> tuple[np.ndarray, np.ndarray, np.ndarray | None]:
    """Условия правила на ЗАКРЫТЫХ барах (функция семейства без изменений) + отказ DATA_ANOMALY отдела."""
    _, fn = FAM.FAMILIES[cond["family"]]
    lo, sh = fn(sym.sig, cond["params"])
    g = H2.anomaly_guard(sym.sig)
    lo, sh = lo & ~g, sh & ~g
    branch = None
    if cond["family"] == "regime_switch":
        er = F.efficiency(sym.sig, cond["params"]["er_n"])
        branch = np.where(FAM._gt(er, cond["params"]["er_thr"]), "trend", "range")
    return lo, sh, branch


def reversal_flags(sym: Sym, cond: dict, cls: str, lo: np.ndarray, sh: np.ndarray, i: int, side: int):
    """Функция j → True, если на закрытом баре j условие позиции «развернулось» (только бары ≤ j)."""
    b = sym.sig
    if cls == "mr" and cond["family"] == "shock_reversion":
        ref = b.c[i - 1]                                        # закрытие до шока: шок полностью отыгран
        return lambda j: (b.c[j] >= ref) if side > 0 else (b.c[j] <= ref)
    if cls == "mr":                                             # ветвь возврата regime_switch: RSI(2) из зоны
        r = F.rsi(b, 2)
        return lambda j: bool(r[j] > 70) if side > 0 else bool(r[j] < 30)
    opp = sh if side > 0 else lo                                # пробой/тренд: противоположное условие правила
    return lambda j: bool(opp[j])


# ============================================================================================ одна сделка
def find_entry(sym: Sym, i: int, *, entry_mode: str = "session") -> tuple[int | None, str]:
    """Бар H1 входа для условия на закрытом баре i или (None, причина)."""
    H = sym.h1
    closed_at = int(sym.sig.t[i]) + TF_S[sym.tf]
    k0 = int(np.searchsorted(H.t, closed_at, side="left"))
    if k0 >= len(H.t):
        return None, "data_end"
    if int(H.t[k0]) - closed_at > MAX_GAP_S:                    # нет баров H1 (до начала ряда H1 или дыра)
        return None, "no_h1"
    anchor = closed_at if entry_mode == "desk" else int(H.t[k0])
    w = ENTRY_WINDOW_S[sym.tf]
    k = k0
    while k < len(H.t) and H.t[k] < anchor + w:
        ref = H.ref[k]
        if not np.isfinite(ref) or ref <= 0:
            return None, "no_ref"
        if H.sp[k] <= SPREAD_X * ref:
            return k, "ok"
        k += 1
    return None, ("weekend_or_gap" if k == k0 else "spread_window")


def _spr(H: H1, k: int, cm: float) -> float:
    ref = H.ref[k] if np.isfinite(H.ref[k]) else 0.0
    return max(float(H.sp[k]), float(ref)) * cm


def trade(sym: Sym, cond: dict, i: int, side: int, k: int, exit_name: str, *, cm: float = 1.0,
          rev=None) -> dict:
    """Сделка по условию на баре i со входом на открытии бара H1 k и выходом `exit_name`."""
    b, H, pt, cs = sym.sig, sym.h1, sym.pt, sym.cs
    ex = EXITS[exit_name]
    tf = sym.tf
    tfs = TF_S[tf]
    ref0 = float(H.ref[k])
    spr0 = _spr(H, k, cm)
    entry_bid = float(H.o[k])
    entry = entry_bid + spr0 * pt + SLIP_MKT * ref0 * pt * cm if side > 0 else entry_bid - SLIP_MKT * ref0 * pt * cm
    atr = float(F.atr(b)[i])
    d = cond["stop_atr"] * atr
    stop = entry - side * d
    tgt = None if ex.get("target") is None else entry + side * ex["target"] * d
    max_bars = FAM.MAX_BARS[tf]
    cap = TIME_BARS[tf] if ex.get("time_bars") else max_bars * int(ex.get("cap_mult", 1))
    e = int(np.searchsorted(b.t, H.t[k], side="right")) - 1
    n = len(b)
    hh, ll = entry_bid, entry_bid                                   # экстремумы bid после входа
    px = q = None
    reason = None
    m = 0
    while reason is None:
        j = e + m
        if j >= n:                                                  # данные кончились — позиция ещё открыта
            q = len(H.t) - 1
            px = float(H.c[q]) if side > 0 else float(H.c[q]) + _spr(H, q, cm) * pt
            reason = "end"
            break
        bound = int(b.t[j + 1]) if j + 1 < n else int(b.t[j]) + tfs
        a_ = k if m == 0 else int(np.searchsorted(H.t, b.t[j], side="left"))
        z_ = int(np.searchsorted(H.t, bound, side="left"))
        if z_ > a_:
            sl = slice(a_, z_)
            if side > 0:
                hit_s = H.l[sl] <= stop
                hit_t = (H.h[sl] >= tgt) if tgt is not None else np.zeros(z_ - a_, bool)
            else:
                spr = np.maximum(H.sp[sl], np.nan_to_num(H.ref[sl], nan=0.0)) * cm * pt
                hit_s = H.h[sl] + spr >= stop
                hit_t = (H.l[sl] + spr <= tgt) if tgt is not None else np.zeros(z_ - a_, bool)
            fs = int(np.argmax(hit_s)) if hit_s.any() else None
            ft = int(np.argmax(hit_t)) if hit_t.any() else None
            if fs is not None and (ft is None or fs <= ft):
                q = a_ + fs
                slip = SLIP_STOP * float(np.nan_to_num(H.ref[q], nan=ref0)) * pt * cm
                op = float(H.o[q]) if side > 0 else float(H.o[q]) + _spr(H, q, cm) * pt
                px = (min(op, stop) - slip) if side > 0 else (max(op, stop) + slip)
                reason = "stop"
            elif ft is not None:
                q = a_ + ft
                op = float(H.o[q]) if side > 0 else float(H.o[q]) + _spr(H, q, cm) * pt
                px = max(op, tgt) if side > 0 else min(op, tgt)
                reason = "target"
            if reason is not None:
                last = q
            else:
                last = z_ - 1
            hh = max(hh, float(np.max(H.h[a_:last + 1])))
            ll = min(ll, float(np.min(H.l[a_:last + 1])))
            if reason is not None:
                break
        m += 1                                                      # бар j закрыт без стопа и цели
        why = None
        if m >= cap:
            why = "time"
        elif ex.get("reversal") and rev is not None and rev(j):
            why = "reversal"
        elif ex.get("vol"):
            pc = b.c[j - 1] if j > 0 else b.c[j]
            tr = max(b.h[j] - b.l[j], abs(b.h[j] - pc), abs(b.l[j] - pc))
            if tr < VOL_CALM * atr:
                why = "vol"
        if why is not None:
            q = int(np.searchsorted(H.t, bound, side="left"))
            if q >= len(H.t):
                q = len(H.t) - 1
                px = float(H.c[q]) if side > 0 else float(H.c[q]) + _spr(H, q, cm) * pt
                reason = "end"
                break
            slip = SLIP_MKT * float(np.nan_to_num(H.ref[q], nan=ref0)) * pt * cm
            px = (float(H.o[q]) - slip) if side > 0 else (float(H.o[q]) + _spr(H, q, cm) * pt + slip)
            reason = why
            break
        if ex.get("trail"):
            stop = max(stop, hh - d) if side > 0 else min(stop, ll + d)
    entry_t, exit_t = int(H.t[k]), int(H.t[q])
    c = sym.costs
    gross = float(c.usd(side * (px - entry) * cs, exit_t))
    risk = float(c.usd((d + SLIP_STOP * ref0 * pt) * cs, entry_t))        # базовый сценарий — для сравнимости
    swap = 0.0
    if c.swap_ok:
        pts_ = float(sym.spec.get("swap_long" if side > 0 else "swap_short") or 0.0)
        swap = float(c.usd(pts_ * pt * cs * c.rollovers(entry_t, exit_t), exit_t))
        if swap < 0:
            swap *= cm
    comm = COMMISSION_USD * cm
    pnl = gross + swap - comm
    vmin = float(sym.spec.get("volume_min") or 0.01)
    return {"symbol": sym.symbol, "side": side, "sig_t": int(b.t[i]), "entry_t": entry_t, "exit_t": exit_t,
            "late_s": entry_t - (int(b.t[i]) + TF_S[tf]), "reason": reason, "bars": m,
            "entry_spread_pts": spr0, "risk_usd": risk, "gross_usd": gross, "swap_usd": swap, "comm_usd": comm,
            "pnl_usd": pnl, "r": pnl / risk if risk > 0 else 0.0, "gross_r": gross / risk if risk > 0 else 0.0,
            "executable_25": bool(risk * vmin <= MAX_RISK_USD), "cluster": int(b.t[i])}


def forward_path(sym: Sym, i: int, side: int, k: int) -> dict:
    """Качество условия без выхода: ATR-нормированный путь bid после входа (без издержек) на max_bars баров."""
    b, H = sym.sig, sym.h1
    n_h = FAM.MAX_BARS[sym.tf]
    atr = float(F.atr(b)[i])
    ref = float(H.o[k])
    e = int(np.searchsorted(b.t, H.t[k], side="right")) - 1
    if e + n_h > len(b) or atr <= 0:
        return {}
    fwd = side * (b.c[e:e + n_h] - ref) / atr
    end_t = int(b.t[e + n_h]) if e + n_h < len(b) else int(b.t[e + n_h - 1]) + TF_S[sym.tf]
    z = int(np.searchsorted(H.t, end_t, side="left"))
    hi, lo = float(np.max(H.h[k:z])), float(np.min(H.l[k:z]))
    mfe = (hi - ref) / atr if side > 0 else (ref - lo) / atr
    mae = (ref - lo) / atr if side > 0 else (hi - ref) / atr
    # приблизительные издержки круга в ATR: спред + проскальзывание входа и выхода + комиссия $7 за лот
    cost = (_spr(H, k, 1.0) * sym.pt * (1 + 2 * SLIP_MKT) + COMMISSION_USD / max(1e-12, float(
        sym.costs.usd(sym.cs, int(H.t[k]))))) / atr
    return {"fwd": fwd.tolist(), "mfe": mfe, "mae": mae, "cost_atr": cost}


# ============================================================================================ прогон
def entries(sym: Sym, cond: dict, *, entry_mode: str = "session") -> tuple[list[tuple], dict]:
    """Все условия с найденным баром входа: (i, side, k, ветвь). Плюс счётчик причин пропуска."""
    lo, sh, branch = conditions(sym, cond)
    out, skipped = [], {}
    for i in np.flatnonzero(lo | sh):
        if lo[i] and sh[i]:
            skipped["both_sides"] = skipped.get("both_sides", 0) + 1
            continue
        side = 1 if lo[i] else -1
        if not np.isfinite(F.atr(sym.sig)[i]) or F.atr(sym.sig)[i] <= 0:
            continue
        k, why = find_entry(sym, int(i), entry_mode=entry_mode)
        if k is None:
            skipped[why] = skipped.get(why, 0) + 1
            continue
        out.append((int(i), side, k, None if branch is None else str(branch[i])))
    return out, skipped


def in_seg(t: int, seg: tuple) -> bool:
    a, z = seg
    return (a is None or t >= a) and (z is None or t < z)


def run(sym: Sym, cond: dict, exit_name: str, *, cm: float = 1.0, entry_mode: str = "session",
        one_position: bool = True, branch: str | None = None, ents=None) -> list[dict]:
    """Сделки по символу. one_position=True — как отдел и исследование (новое условие игнорируется, пока позиция
    открыта); False — каждое условие отдельно (парное сравнение выходов на одних и тех же входах)."""
    lo, sh, _ = conditions(sym, cond)
    if ents is None:
        ents, _ = entries(sym, cond, entry_mode=entry_mode)
    cls = cond["cls"] if cond["cls"] != "split" else ("trend" if branch == "trend" else "mr")
    out, busy = [], -1
    for i, side, k, br in ents:
        if branch is not None and br != branch:
            continue
        if one_position and sym.h1.t[k] <= busy:
            continue
        rev = reversal_flags(sym, cond, cls, lo, sh, i, side) if EXITS[exit_name].get("reversal") else None
        tr = trade(sym, cond, i, side, k, exit_name, cm=cm, rev=rev)
        tr["branch"] = br
        out.append(tr)
        busy = tr["exit_t"]
    return out


# ============================================================================================ метрики
def _month(ts: int) -> int:
    g = time.gmtime(int(ts))
    return g.tm_year * 12 + g.tm_mon - 1


def block_ci(ts, vals, *, t0: int | None = None, t1: int | None = None, block: int = 3, reps: int = 5000,
             seed: int = 7) -> list[float] | None:
    """95 % CI среднего блочным бутстрепом по календарным месяцам (скользящие блоки по 3 месяца, включая пустые
    месяцы): одновременные сделки разных инструментов и перекрытие удержания остаются внутри блока."""
    vals = np.asarray(vals, float)
    if len(vals) < 2:
        return None
    ms = np.array([_month(t) for t in ts])
    m0 = _month(t0) if t0 is not None else int(ms.min())
    m1 = _month(t1 - 1) if t1 is not None else int(ms.max())
    m0, m1 = min(m0, int(ms.min())), max(m1, int(ms.max()))
    nm = m1 - m0 + 1
    S, N = np.zeros(nm), np.zeros(nm)
    np.add.at(S, ms - m0, vals)
    np.add.at(N, ms - m0, 1)
    L = min(block, nm)
    nb = math.ceil(nm / L)
    rng = np.random.default_rng(seed)
    starts = rng.integers(0, nm - L + 1, size=(reps, nb))
    sel = (starts[:, :, None] + np.arange(L)).reshape(reps, -1)[:, :nm]
    s, c = S[sel].sum(1), N[sel].sum(1)
    ok = c > 0
    means = s[ok] / c[ok]
    return [float(np.quantile(means, 0.025)), float(np.quantile(means, 0.975))]


def max_dd(trades: list[dict]) -> float:
    if not trades:
        return 0.0
    r = np.array([t["r"] for t in sorted(trades, key=lambda t: (t["exit_t"], t["symbol"]))])
    eq = np.cumsum(r)
    return float(np.max(np.maximum.accumulate(np.r_[0.0, eq])[1:] - eq)) if len(eq) else 0.0


def pf(r) -> float | None:
    r = np.asarray(r, float)
    loss = -r[r < 0].sum()
    return round(float(r[r > 0].sum() / loss), 3) if loss > 0 else None


def summary(trades: list[dict], seg: tuple | None = None) -> dict:
    n = len(trades)
    if n == 0:
        return {"trades": 0, "clusters": 0}
    r = np.array([t["r"] for t in trades])
    ts = [t["entry_t"] for t in trades]
    ex = [t for t in trades if t["executable_25"]]
    t0, t1 = (seg or (None, None))
    return {"trades": n, "clusters": len({t["cluster"] for t in trades}), "mean_r": round(float(r.mean()), 4),
            "ci95": [round(x, 4) for x in (block_ci(ts, r, t0=t0, t1=t1) or [])] or None,
            "median_r": round(float(np.median(r)), 4), "min_r": round(float(r.min()), 3),
            "max_r": round(float(r.max()), 3), "sum_r": round(float(r.sum()), 2), "pf": pf(r),
            "max_dd_r": round(max_dd(trades), 2), "gross_mean_r": round(float(np.mean([t["gross_r"] for t in trades])), 4),
            "open_at_end": sum(1 for t in trades if t["reason"] == "end"),
            "executable_25": {"trades": len(ex), "mean_r": round(float(np.mean([t["r"] for t in ex])), 4) if ex else None},
            "reasons": {k: sum(1 for t in trades if t["reason"] == k) for k in sorted({t["reason"] for t in trades})}}


def by_symbol(trades: list[dict]) -> dict:
    out: dict[str, list] = {}
    for t in trades:
        out.setdefault(t["symbol"], []).append(t["r"])
    return {s: {"trades": len(v), "mean_r": round(float(np.mean(v)), 4), "sum_r": round(float(np.sum(v)), 2)}
            for s, v in sorted(out.items())}


def paired(a: list[dict], b: list[dict], seg: tuple | None = None) -> dict:
    """Разность R двух выходов на одних и тех же входах (ключ — символ и бар условия)."""
    ka = {(t["symbol"], t["sig_t"]): t for t in a}
    kb = {(t["symbol"], t["sig_t"]): t for t in b}
    keys = sorted(set(ka) & set(kb), key=lambda x: (ka[x]["entry_t"], x[0]))
    if not keys:
        return {"pairs": 0}
    d = np.array([ka[x]["r"] - kb[x]["r"] for x in keys])
    t0, t1 = (seg or (None, None))
    return {"pairs": len(keys), "mean_diff_r": round(float(d.mean()), 4),
            "ci95": [round(x, 4) for x in (block_ci([ka[x]["entry_t"] for x in keys], d, t0=t0, t1=t1) or [])] or None}
