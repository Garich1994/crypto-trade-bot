"""Исследование R4 — тренд BTC/ETH: независимый период 2017–2018 (часть A) и семейство 4H (часть C).

Регистрация docs/METHODS_R4_PREREG.md (коммит 42e4340). Часть B (проверка вперёд на демо) здесь не считается.

Движок — research3 (R3) без изменений: панель, индикаторы «только прошлое», симуляция с издержками P1–P6 +
проскальзывание, метрики, блочный бутстреп, Deflated Sharpe. Здесь добавлены только: загрузка двух символов
(BTCUSDT, ETHUSDT) на 1D 2017-08-17 … 2018-12-31 и 4H 2019-01-01 … 2026-11-30, сетка баров с заполнением пропусков
архива (бар без свечи — торговля невозможна, решение переносится на следующий бар со свечой), правило тренда на 4H
с зоной нечувствительности, контроль «BTC/ETH 50/50 купить и держать», метрики для баров любой длины и поправка
Deflated Sharpe на 33 испытания (24 R3 + 3 A + 6 C).

Данные: только публичное зеркало data-api.binance.vision (Source Policy: binance / collect + store + research,
рынок spot — проверяется до сети). Сырые данные — только локально у владельца (по умолчанию
C:/Users/apkar/cp-private/research-r4), в git — код, тесты и агрегаты (без цен).

Механика (как в R3): решение по закрытию бара t, исполнение по открытию бара t+1; только LONG; деньги без позиции —
доход 0; издержки на каждое изменение доли = комиссия профиля + проскальзывание 0,05% на сторону от изменённого
объёма. Каждая выборка начинается с денег.

Запуск:
  python -m signal_desk.research4 fetch [--dir DIR] [--rate 15]
  python -m signal_desk.research4 run [--dir DIR] [--out docs/METHODS_R4_RESULTS.json] [--tables FILE]
"""
from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timezone

import numpy as np

from signal_desk import research3 as R3

DEFAULT_DIR = os.path.join("C:/Users/apkar", "cp-private", "research-r4")
DB_NAME = "binance_spot_r4.db"
HOST = R3.HOST
SYMBOLS = ("BTCUSDT", "ETHUSDT")
DAY_MS = R3.DAY_MS
H4_MS = 4 * 3_600_000
BPD_4H = 6                                   # баров 4H в сутках
#: часть A: 2017-08-17 … 2018-12-31 (включительно), дневные свечи
A_START_MS = R3._ms("2017-08-17")
A_END_MS = R3._ms("2019-01-01")
#: часть C: 2019-01-01 … 2026-11-30 (включительно), свечи 4H; деление DEV / VAL / HOLD — как в R3
C_START_MS, C_END_MS = R3.START_MS, R3.END_MS
PROFILES = R3.PROFILES
SLIP = R3.SLIP_TOP                           # регистрация R4: проскальзывание 0,05% (BTC и ETH)
L_A = (28, 56, 112)
L_C = (42, 84, 168)
BAND = 0.01                                  # зона нечувствительности ±1%
N_TRIALS = 33                                # 24 R3 + 3 A + 6 C
N_TRIALS_R3 = R3.N_TRIALS
BLOCK_DAYS = 20                              # блоки бутстрепа — 20 дней (как в R3)
R3_RESULTS = os.path.join("docs", "METHODS_R3_RESULTS.json")


# ------------------------------------------------------------------ загрузка (только зеркало, Source Policy до сети)
async def fetch(dest: str, rate: float = 15.0) -> dict:
    """BTCUSDT и ETHUSDT: 1D за период A и 4H за период C → HistoryStore (dest)."""
    R3.policy_check()                                           # до сети: collect/store/research spot + хост
    from market_data.adapters.binance import BinanceAdapter
    from market_data.errors import MarketDataError
    from market_data.history import HistoryStore, sync
    from market_data.transport import SourceTransport
    os.makedirs(dest, exist_ok=True)
    store = HistoryStore(os.path.join(dest, DB_NAME), max_mb=500)
    # klines limit=1000 стоит 5 токенов: rate 15 → ≤ 3 запроса/с; 429/418 → пауза транспорта (Retry-After)
    t = SourceTransport("binance.spot", (HOST,), capacity=max(5.0, rate), rate=rate, timeout=60)
    ad = BinanceAdapter(spot=t)
    t0 = time.time()
    jobs = [(s, "1d", A_START_MS, A_END_MS) for s in SYMBOLS] + [(s, "4h", C_START_MS, C_END_MS) for s in SYMBOLS]
    log = []
    for sym, tf, a, b in jobs:
        rec = {"symbol": sym, "tf": tf, "range": [R3._day(a), R3._day(b - 1)]}
        try:
            r = await sync(store, ad, "spot", sym, tf, a, b)
            rec.update(ok=True, new=r.get("new"), rejected=r.get("rejected"), conflicts=r.get("conflicts"),
                       empty=r.get("empty"), quality=r.get("quality_status"))
        except MarketDataError as exc:
            rec.update(ok=False, error=f"{exc.code}: {exc}"[:200])
        rows = store.query("binance", "spot", sym, tf, a, b)
        rec.update(rows=len(rows), first=_ts(rows[0].open_time) if rows else None,
                   last=_ts(rows[-1].open_time) if rows else None)
        log.append(rec)
        print(json.dumps({**rec, "sec": round(time.time() - t0)}, ensure_ascii=False), flush=True)
    st = t.stats
    await t.aclose()
    manifest = {"created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "host": HOST,
                "endpoint": "/api/v3/klines 1d, 4h", "symbols": list(SYMBOLS),
                "ranges": {"1d": ["2017-08-17", "2018-12-31"], "4h": ["2019-01-01", "2026-11-30"]},
                "requests": getattr(st, "requests", None), "errors": dict(getattr(st, "errors", {}) or {}),
                "wall_sec": round(time.time() - t0),
                "license": "Binance Vision — CC BY-NC-SA 4.0, некоммерческое внутреннее исследование", "log": log}
    with open(os.path.join(dest, "fetch_manifest.json"), "w", encoding="utf-8") as f:
        json.dump(manifest, f, ensure_ascii=False, indent=1)
    return manifest


def _ts(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d %H:%M")


def load_raw(dest: str) -> dict:
    """{"1d": {symbol: rows}, "4h": {symbol: rows}}; строка — [open_time, o, h, l, c, quote_volume]."""
    from market_data import source_policy
    from market_data.history import HistoryStore
    source_policy.check("binance", "research", "spot")
    hs = HistoryStore(os.path.join(dest, DB_NAME))
    out = {}
    for tf, a, b in (("1d", A_START_MS, A_END_MS), ("4h", C_START_MS, C_END_MS)):
        out[tf] = {}
        for sym in SYMBOLS:
            out[tf][sym] = [[c.open_time, c.open, c.high, c.low, c.close,
                             c.quote_volume if c.quote_volume is not None else math.nan]
                            for c in hs.query("binance", "spot", sym, tf, a, b)]
    return out


# ------------------------------------------------------------------ сетка баров (пропуски архива — заполненные бары)
@dataclass
class Grid:
    """Сетка баров с постоянным шагом. Бар без свечи в архиве (простой биржи) внутри истории символа заполняется
    закрытием предыдущего бара (O = H = L = C, оборот 0) и помечается filled: в такой бар торговать нельзя (решение
    переносится на следующий бар со свечой), доход позиции за него — 0. Ряды не делятся (в отличие от R3, где
    пропуск мог означать повторное использование тикера): у BTCUSDT и ETHUSDT пропуск — это простой торгов."""
    panel: R3.Panel
    filled: np.ndarray                     # (T, N) bool
    step: int


def build_grid(raw: dict, start_ms: int, end_ms: int, step: int) -> Grid:
    times = np.arange(start_ms, end_ms, step, dtype=np.int64)
    T = len(times)
    cols = [s for s in SYMBOLS if raw.get(s)] + sorted(s for s in raw if s not in SYMBOLS and raw.get(s))
    N = len(cols)
    arr = np.full((T, N, 5), np.nan)
    filled = np.zeros((T, N), bool)
    for k, sym in enumerate(cols):
        rows = [r for r in raw[sym] if start_ms <= r[0] < end_ms]
        if not rows:
            continue
        t = np.array([r[0] for r in rows], np.int64)
        if np.any((t - start_ms) % step):
            raise ValueError(f"{sym}: время открытия не совпадает с сеткой {step} мс")
        idx = (t - start_ms) // step
        arr[idx, k] = np.array([r[1:6] for r in rows], float)
        first, last = int(idx[0]), int(idx[-1])
        for i in range(first + 1, last + 1):           # только внутри истории; хвост после последней свечи — NaN
            if np.isnan(arr[i, k, 3]):
                c = arr[i - 1, k, 3]
                arr[i, k, :4] = c
                arr[i, k, 4] = 0.0
                filled[i, k] = True
    p = R3.Panel(times, cols, list(cols), [c[:-4] for c in cols],
                 *(np.ascontiguousarray(arr[:, :, i]) for i in range(5)))
    return Grid(p, filled, step)


def make_ind(p: R3.Panel) -> R3.Ind:
    """Индикаторы R3 (доходность за n баров — только по закрытым барам). Проскальзывание BTC и ETH — 0,05% на
    каждую дату (регистрация R4), без зависимости от ранга оборота."""
    ind = R3.Ind(p, np.ones(len(p.cols), bool))
    ind.top_slip[:] = True
    return ind


def halted(g: Grid, a: int, b: int) -> np.ndarray:
    """Бары исполнения a..b, в которые торговать нельзя (нет свечи хотя бы у одной монеты)."""
    return g.filled[a:b + 1].any(axis=1)


def defer(dec: list, stop: np.ndarray) -> list:
    """Решение, приходящееся на бар без торговли, исполняется на первом следующем баре со свечой (если к тому времени
    нет более нового решения). Новое решение всегда заменяет старое."""
    out, pending = [None] * len(dec), None
    for i, x in enumerate(dec):
        if x is not None:
            pending = x
        if not stop[i]:
            out[i], pending = pending, None
    return out


# ------------------------------------------------------------------ варианты и контроль
def variants_a() -> list[dict]:
    return [{"code": f"M5_L{L}", "method": "M5", "L": L} for L in L_A]


def variants_c() -> list[dict]:
    v = []
    for L in L_C:
        for band in (0.0, BAND):
            v.append({"code": f"C4H_L{L}" + ("_db" if band else ""), "method": "C4H", "L": L, "band": band})
    assert len(v) == 6
    return v


CONTROLS = ({"code": "B2", "method": "B2"}, {"code": "BH50", "method": "BH50"})
assert N_TRIALS == N_TRIALS_R3 + len(L_A) + 2 * len(L_C)


class TrendBar:
    """Часть C: для BTC и ETH отдельно на закрытии бара t — держать, если доходность за L баров > 0, иначе деньги;
    с зоной (band > 0): если монета не держится — входить при доходности ≥ +band; если держится — держать, пока
    доходность > −band. Доли 50/50 (монета без позиции — её половина в деньгах); торговля — только при смене набора
    (режим "set", как у ежедневных методов R3). Состояние — намеченные позиции; в начале выборки — деньги."""

    def __init__(self, var: dict, ind: R3.Ind):
        self.r = ind.ret(var["L"])
        self.band = float(var.get("band", 0.0))
        self.cols = [int(j) for j in (ind.btc, ind.eth) if j is not None]
        self.held: set = set()

    def reset(self) -> None:
        self.held = set()

    def __call__(self, t: int):
        new = set()
        for j in self.cols:
            x = self.r[t, j]
            if np.isnan(x):
                continue
            if self.band <= 0:
                ok = x > 0
            elif j in self.held:
                ok = x > -self.band
            else:
                ok = x >= self.band
            if ok:
                new.add(j)
        self.held = new
        return {j: 0.5 for j in sorted(new)}, "set"


class BuyHold50:
    """BTC/ETH 50/50 купить и держать: одна покупка, далее без ребалансировки (доли дрейфуют)."""

    def __init__(self, ind: R3.Ind):
        self.w = {int(j): 0.5 for j in (ind.btc, ind.eth) if j is not None}

    def reset(self) -> None:
        pass

    def __call__(self, t: int):
        return dict(self.w), "set"


def make_decider(var: dict, ind: R3.Ind):
    m = var["method"]
    if m == "C4H":
        return TrendBar(var, ind)
    if m == "BH50":
        return BuyHold50(ind)
    if m in ("M5", "B2"):
        return R3.Decider(var, ind)        # M5 R3 без изменений: решение по закрытию воскресенья
    raise ValueError(m)


def decisions(var: dict, ind: R3.Ind, a: int, b: int, stop: np.ndarray | None = None) -> list:
    """Решения для баров исполнения a..b: элемент i — решение на закрытии бара a+i−1 (состояние — с нуля)."""
    dec = make_decider(var, ind)
    dec.reset()
    out = [dec(d - 1) if d >= 1 else None for d in range(a, b + 1)]
    return defer(out, stop) if stop is not None else out


# ------------------------------------------------------------------ метрики для баров любой длины
def metrics_bars(res: R3.SimResult, idx: np.ndarray, p: R3.Panel, bpd: int = 1) -> dict:
    """Метрики R3 (годовые множители — 365·bpd баров в году). bpd = 1 — ровно R3.metrics."""
    r, n = res.returns, len(res.returns)
    ppy = 365 * bpd
    sd = float(np.std(r, ddof=1)) if n > 1 else 0.0
    return {"bars": n, "days": n / bpd, "ann_return": float(res.values[-1] ** (ppy / n) - 1),
            "vol": sd * math.sqrt(ppy), "sharpe": R3.sharpe_d(r) * math.sqrt(ppy), "mdd": R3.max_dd(res.values),
            "turnover_yr": res.turnover * ppy / n, "rebalances": res.rebalances, "realigns": res.realigns,
            "trades": res.entries + res.exits, "entries": res.entries, "exits": res.exits,
            "forced_exits": res.forced_exits, "exposure": res.exposure, "costs": res.costs,
            "win_weeks": R3.weekly_win(r, idx, p), "total_return": float(res.values[-1] - 1)}


# ------------------------------------------------------------------ Deflated Sharpe с поправкой на 33 испытания
def deflated_sharpe_r4(series: dict, other_sr_ann: list, bpy: float, n_trials: int = N_TRIALS) -> dict:
    """DSR вариантов C (ряды доходностей баров) против ожидаемого максимума Sharpe n_trials испытаний.

    Разброс Sharpe между испытаниями — два прочтения (регистрация не уточняет, R3: «по вариантам того же профиля»):
      family — по 6 вариантам C (единицы — бар);
      pooled — по всем 33 испытаниям того же профиля (R3 VAL+HOLD, A, C VAL+HOLD) в годовых единицах,
               переведённых в единицы бара (÷ bpy).
    Критерий 5 — по меньшему из двух DSR (строже)."""
    srs = {k: R3.sharpe_d(r) for k, r in series.items()}
    pooled = [s * math.sqrt(bpy) for s in srs.values()] + [float(x) for x in other_sr_ann]
    if len(pooled) != n_trials:
        raise ValueError(f"испытаний {len(pooled)}, регистрация — {n_trials}")
    var_f = float(np.var(list(srs.values()), ddof=1)) if len(srs) > 1 else 0.0
    var_p = float(np.var(pooled, ddof=1)) / bpy
    sr0_f, sr0_p = R3.expected_max_sr(var_f, n_trials), R3.expected_max_sr(var_p, n_trials)
    out = {}
    for k, r in series.items():
        sk, ku = R3.moments(r)
        d_f = R3.psr(srs[k], sr0_f, len(r), sk, ku)
        d_p = R3.psr(srs[k], sr0_p, len(r), sk, ku)
        dsr = float("nan") if (math.isnan(d_f) or math.isnan(d_p)) else min(d_f, d_p)
        out[k] = {"sr_bar": srs[k], "sr_ann": srs[k] * math.sqrt(bpy), "T": len(r), "skew": sk, "kurt": ku,
                  "sr0_family_ann": sr0_f * math.sqrt(bpy), "sr0_pooled_ann": sr0_p * math.sqrt(bpy),
                  "dsr_family": d_f, "dsr_pooled": d_p, "dsr": dsr, "psr0": R3.psr(srs[k], 0.0, len(r), sk, ku)}
    return out


def r3_trial_sharpes(path: str = R3_RESULTS) -> dict:
    """Годовой Sharpe 24 вариантов R3 на VAL+HOLD (основная вселенная) по профилям — из агрегатов R3."""
    with open(path, encoding="utf-8") as f:
        d = json.load(f)
    out = {}
    for pk in PROFILES:
        dd = d["dsr"][f"main|{pk}"]
        out[pk] = {c: v["sr_daily"] * math.sqrt(365) for c, v in dd.items()}
        assert len(out[pk]) == N_TRIALS_R3
    return out


# ------------------------------------------------------------------ часть A
def first_full_decision(p: R3.Panel, ind: R3.Ind, L: int) -> int:
    """Первое воскресенье, на закрытии которого доходность за L дней определена у BTC и у ETH."""
    r = ind.ret(L)
    for t in range(len(p.days)):
        if p.weekday[t] == 6 and all(not np.isnan(r[t, j]) for j in (ind.btc, ind.eth)):
            return t
    raise ValueError("нет полного решения")


def run_a(g: Grid, profiles: dict | None = None, gross: bool = True) -> dict:
    profiles = profiles or PROFILES
    p = g.panel
    ind = make_ind(p)
    T = len(p.days)
    t28 = first_full_decision(p, ind, 28)
    windows = {"A": (0, T - 1), "A_post28": (t28 + 1, T - 1)}
    rows, series = [], {}
    for v in variants_a() + list(CONTROLS):
        for w, (a, b) in windows.items():
            dec = decisions(v, ind, a, b, halted(g, a, b))
            for pk in list(profiles) + (["gross"] if gross else []):
                fee = 0.0 if pk == "gross" else profiles[pk]
                res = R3.simulate(p, ind, dec, a, b, fee, exit_cost_at_end=True, slip=(pk != "gross"))
                m = metrics_bars(res, np.arange(a, b + 1), p, 1)
                rows.append({"variant": v["code"], "method": v["method"], "profile": pk, "seg": w, **m})
                series[(v["code"], pk, w)] = res.returns
    idx = {(r["variant"], r["profile"], r["seg"]): r for r in rows}
    for r in rows:
        c = idx[("BH50", r["profile"], r["seg"])]
        r["sharpe_minus_bh50"] = r["sharpe"] - c["sharpe"]
        r["ann_minus_bh50"] = r["ann_return"] - c["ann_return"]
        r["mdd_minus_bh50"] = r["mdd"] - c["mdd"]
    crit = {}
    for pk in profiles:
        out = {}
        for w in windows:
            m, c = idx[("M5_L28", pk, w)], idx[("BH50", pk, w)]
            out[w] = {"sharpe": m["sharpe"] > c["sharpe"], "mdd": m["mdd"] > c["mdd"]}   # просадка строго меньше
        out["registered"] = out["A"]["sharpe"] and out["A"]["mdd"]                     # буквальное прочтение
        out["all"] = all(x["sharpe"] and x["mdd"] for k, x in out.items() if k in windows)
        crit[pk] = out
    boot = {}
    for pk in ("P4", "P1"):
        if pk not in profiles:
            continue
        for v in [x["code"] for x in variants_a()] + ["B2"]:
            for w in windows:
                x = series[(v, pk, w)] - series[("BH50", pk, w)]
                boot[f"{pk}|{v}|{w}"] = R3.block_bootstrap(x, block=BLOCK_DAYS)
    halted_days = [R3._day(int(p.days[i])) for i in np.flatnonzero(g.filled.any(axis=1))]
    return {"rows": rows, "criteria": crit, "bootstrap": boot, "series": series,
            "windows": {w: {"start": R3._day(int(p.days[a])), "end": R3._day(int(p.days[b])), "days": b - a + 1}
                        for w, (a, b) in windows.items()},
            "first_decision_l28": R3._day(int(p.days[t28])), "halted_days": halted_days}


# ------------------------------------------------------------------ часть C
def segs_c(p: R3.Panel, step: int = H4_MS) -> list:
    out = []
    for name, s, e in R3.SEGMENTS:
        a = int((R3._ms(s) - int(p.days[0])) // step)
        b = int((R3._ms(e) + DAY_MS - int(p.days[0])) // step) - 1
        out.append((name, a, b))
    return out


def run_c(g: Grid, sr_other: dict, profiles: dict | None = None, gross: bool = True, bpd: int = BPD_4H) -> dict:
    """sr_other[pk] — годовые Sharpe остальных 27 испытаний (24 R3 + 3 A) того же профиля."""
    profiles = profiles or PROFILES
    p = g.panel
    ind = make_ind(p)
    segs = segs_c(p, g.step)
    rows, series = [], {}
    for v in variants_c() + list(CONTROLS):
        for seg, a, b in segs:
            dec = decisions(v, ind, a, b, halted(g, a, b))
            for pk in list(profiles) + (["gross"] if gross else []):
                fee = 0.0 if pk == "gross" else profiles[pk]
                res = R3.simulate(p, ind, dec, a, b, fee, exit_cost_at_end=(seg == "HOLD"), slip=(pk != "gross"))
                m = metrics_bars(res, np.arange(a, b + 1), p, bpd)
                rows.append({"variant": v["code"], "method": v["method"], "profile": pk, "seg": seg, **m})
                series[(v["code"], pk, seg)] = res.returns
    idx = {(r["variant"], r["profile"], r["seg"]): r for r in rows}
    for r in rows:
        for cc in ("BH50", "B2"):
            c = idx[(cc, r["profile"], r["seg"])]
            r[f"sharpe_minus_{cc.lower()}"] = r["sharpe"] - c["sharpe"]
            r[f"ann_minus_{cc.lower()}"] = r["ann_return"] - c["ann_return"]
    codes = [v["code"] for v in variants_c()]
    dsr, crit, boot = {}, {}, {}
    bpy = 365 * bpd
    for pk in profiles:
        comb = {c: np.r_[series[(c, pk, "VAL")], series[(c, pk, "HOLD")]] for c in codes}
        d = deflated_sharpe_r4(comb, list(sr_other[pk]), bpy, N_TRIALS)
        dsr[pk] = d
        for c in codes:
            val, hold = idx[(c, pk, "VAL")], idx[(c, pk, "HOLD")]
            k2 = {cc: (val["sharpe"] > idx[(cc, pk, "VAL")]["sharpe"]
                       and hold["sharpe"] > idx[(cc, pk, "HOLD")]["sharpe"]) for cc in ("BH50", "B2")}
            k3 = {cc: hold["mdd"] >= idx[(cc, pk, "HOLD")]["mdd"] for cc in ("BH50", "B2")}
            k = [val["sharpe"] > 0 and hold["sharpe"] > 0, all(k2.values()), all(k3.values()),
                 all(x["rebalances"] >= 50 or x["trades"] >= 100 for x in (val, hold)), bool(d[c]["dsr"] >= 0.90)]
            crit[f"{pk}|{c}"] = {"c1": k[0], "c2": k[1], "c3": k[2], "c4": k[3], "c5": k[4], "all": all(k),
                                 "c2_bh50": k2["BH50"], "c2_b2": k2["B2"], "c3_bh50": k3["BH50"], "c3_b2": k3["B2"],
                                 "dsr": d[c]["dsr"], "dsr_family": d[c]["dsr_family"],
                                 "dsr_pooled": d[c]["dsr_pooled"]}
        if pk in ("P4", "P1"):
            for c in codes + ["B2"]:
                for cc in ("BH50", "B2"):
                    if c == cc:
                        continue
                    for seg in ("VAL", "HOLD", "VAL+HOLD"):
                        parts = ("VAL", "HOLD") if seg == "VAL+HOLD" else (seg,)
                        x = np.concatenate([series[(c, pk, s)] - series[(cc, pk, s)] for s in parts])
                        boot[f"{pk}|{c}|{cc}|{seg}"] = R3.block_bootstrap(x, block=BLOCK_DAYS * bpd)
    return {"rows": rows, "criteria": crit, "dsr": dsr, "bootstrap": boot, "series": series,
            "segments": {n: {"start": _ts(int(p.days[a])), "end": _ts(int(p.days[b])), "bars": b - a + 1}
                         for n, a, b in segs}}


# ------------------------------------------------------------------ проверки данных (без цен)
def data_checks(raw_tf: dict, start_ms: int, end_ms: int, step: int) -> dict:
    out = {}
    expected = (end_ms - start_ms) // step
    for sym, rows in raw_tf.items():
        t = np.array([r[0] for r in rows], np.int64)
        o = np.array([r[1] for r in rows], float)
        c = np.array([r[4] for r in rows], float)
        qv = np.array([r[5] for r in rows], float)
        rec = {"rows": len(rows), "expected": int(expected), "first": _ts(int(t[0])) if len(t) else None,
               "last": _ts(int(t[-1])) if len(t) else None, "missing": [], "jumps": [],
               "zero_volume": int(np.sum(qv <= 0))}
        dd = np.diff(t) // step
        for i in np.flatnonzero(dd > 1):
            rec["missing"].append({"after": _ts(int(t[i])), "bars": int(dd[i] - 1),
                                   "ratio_open_to_prev_close": float(o[i + 1] / c[i])})
        if len(t):
            lead = int((t[0] - start_ms) // step)
            trail = int((end_ms - step - t[-1]) // step)
            rec["missing_lead"], rec["missing_trail"] = lead, trail
        jr = o[1:] / c[:-1]
        for i in np.flatnonzero((dd == 1) & ((jr > 1.1) | (jr < 1 / 1.1))):
            rec["jumps"].append({"at": _ts(int(t[i + 1])), "ratio_open_to_prev_close": float(jr[i])})
        out[sym] = rec
    return out


# ------------------------------------------------------------------ таблицы отчёта (только агрегаты)
_pct, _num, _f = R3._pct, R3._num, R3._f


def _mk(x) -> str:
    return "да" if x else "нет"


def table_a(res: dict, pk: str, w: str = "A") -> str:
    idx = {(r["variant"], r["profile"], r["seg"]): r for r in res["rows"]}
    out = ["| вариант | доходность, год | волатильность | Sharpe | макс. просадка | оборот, раз/год "
           "| ребаланс. / сделки | Sharpe − 50/50 | просадка − 50/50 | прибыльных недель | доля в монетах |\n"
           "|---|---|---|---|---|---|---|---|---|---|---|\n"]
    for v in [x["code"] for x in variants_a()] + ["B2", "BH50"]:
        r = idx[(v, pk, w)]
        c = v != "BH50"
        out.append(f"| {v} | {_pct(r['ann_return'])} | {_f(r['vol'] * 100, 0)}% | {_num(r['sharpe'])} | "
                   f"{_pct(r['mdd'])} | {_f(r['turnover_yr'])} | {r['rebalances']} / {r['trades']} | "
                   f"{_num(r['sharpe_minus_bh50']) if c else '—'} | {_pct(r['mdd_minus_bh50']) if c else '—'} | "
                   f"{_f(r['win_weeks'] * 100, 0)}% | {_f(r['exposure'] * 100, 0)}% |\n")
    return "".join(out)


def table_c_metrics(res: dict, pk: str) -> str:
    idx = {(r["variant"], r["profile"], r["seg"]): r for r in res["rows"]}
    out = ["| вариант | выборка | доходность, год | волатильность | Sharpe | макс. просадка | оборот, раз/год "
           "| изменений / сделки | Sharpe − 50/50 | Sharpe − B2 | прибыльных недель | доля в монетах |\n"
           "|---|---|---|---|---|---|---|---|---|---|---|---|\n"]
    for v in [x["code"] for x in variants_c()] + ["B2", "BH50"]:
        for s in ("DEV", "VAL", "HOLD"):
            r = idx[(v, pk, s)]
            out.append(f"| {v} | {s} | {_pct(r['ann_return'])} | {_f(r['vol'] * 100, 0)}% | {_num(r['sharpe'])} | "
                       f"{_pct(r['mdd'])} | {_f(r['turnover_yr'])} | {r['rebalances']} / {r['trades']} | "
                       f"{_num(r['sharpe_minus_bh50']) if v != 'BH50' else '—'} | "
                       f"{_num(r['sharpe_minus_b2']) if v != 'B2' else '—'} | "
                       f"{_f(r['win_weeks'] * 100, 0)}% | {_f(r['exposure'] * 100, 0)}% |\n")
    return "".join(out)


def table_c_criteria(res: dict, pk: str) -> str:
    out = ["| вариант | 1 Sharpe>0 | 2 > 50/50 и B2 | 3 просадка | 4 число | 5 DSR | DSR (6 C / 33 всех) "
           "| превышение над 50/50 VAL+HOLD, б.п./день [95% ДИ] | итог |\n|---|---|---|---|---|---|---|---|---|\n"]
    for v in [x["code"] for x in variants_c()]:
        c = res["criteria"][f"{pk}|{v}"]
        b = res["bootstrap"].get(f"{pk}|{v}|BH50|VAL+HOLD")
        bs = (f"{b['mean'] * BPD_4H * 1e4:+.1f} [{b['lo'] * BPD_4H * 1e4:+.1f}; {b['hi'] * BPD_4H * 1e4:+.1f}]"
              .replace(".", ",") if b else "—")
        c2 = f"{_mk(c['c2'])} ({_mk(c['c2_bh50'])} / {_mk(c['c2_b2'])})"
        c3 = f"{_mk(c['c3'])} ({_mk(c['c3_bh50'])} / {_mk(c['c3_b2'])})"
        out.append(f"| {v} | {_mk(c['c1'])} | {c2} | {c3} | {_mk(c['c4'])} | {_mk(c['c5'])} | "
                   f"{_f(c['dsr_family'], 3)} / {_f(c['dsr_pooled'], 3)} | {bs} | "
                   f"**{'КАНДИДАТ' if c['all'] else 'нет'}** |\n")
    return "".join(out)


def table_c_profiles(res: dict) -> str:
    idx = {(r["variant"], r["profile"], r["seg"]): r for r in res["rows"]}
    profs = [*PROFILES, "gross"]
    label = {"gross": "без издержек"}
    out = ["| вариант | " + " | ".join(f"{label.get(k, k)} VAL / HOLD" for k in profs) + " |\n|---|"
           + "---|" * len(profs) + "\n"]
    for v in [x["code"] for x in variants_c()] + ["B2", "BH50"]:
        cells = []
        for k in profs:
            a, b = idx[(v, k, "VAL")], idx[(v, k, "HOLD")]
            cells.append(f"{_num(a['sharpe'])} / {_num(b['sharpe'])}")
        out.append(f"| {v} | " + " | ".join(cells) + " |\n")
    passed = [str(sum(1 for v in variants_c() if res["criteria"][f"{k}|{v['code']}"]["all"])) if k != "gross"
              else "вне критериев" for k in profs]
    out.append("| **прошли все 5 критериев** | " + " | ".join(passed) + " |\n")
    return "".join(out)


def _strip(res: dict) -> dict:
    return {k: v for k, v in res.items() if k != "series"}


def run_cli(a) -> int:
    t0 = time.time()
    raw = load_raw(a.dir)
    checks = {"1d": data_checks(raw["1d"], A_START_MS, A_END_MS, DAY_MS),
              "4h": data_checks(raw["4h"], C_START_MS, C_END_MS, H4_MS)}
    ga = build_grid(raw["1d"], A_START_MS, A_END_MS, DAY_MS)
    gc = build_grid(raw["4h"], C_START_MS, C_END_MS, H4_MS)
    res_a = run_a(ga)
    r3 = r3_trial_sharpes()
    idx_a = {(r["variant"], r["profile"], r["seg"]): r for r in res_a["rows"]}
    sr_other = {pk: list(r3[pk].values()) + [idx_a[(v["code"], pk, "A")]["sharpe"] for v in variants_a()]
                for pk in PROFILES}
    res_c = run_c(gc, sr_other)
    out = {"registration": "docs/METHODS_R4_PREREG.md (42e4340)", "parts": "A и C (часть B — проверка вперёд на демо, "
           "вне этого расчёта)", "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
           "coverage": {"checks": checks, "halted_bars_4h": int(gc.filled.any(axis=1).sum()),
                        "halted_days_1d": res_a["halted_days"]},
           "profiles": PROFILES, "slippage": SLIP, "n_trials": N_TRIALS,
           "trials": {"r3": N_TRIALS_R3, "a": [v["code"] for v in variants_a()],
                      "c": [v["code"] for v in variants_c()]},
           "variants_a": variants_a(), "variants_c": variants_c(),
           "part_a": _strip(res_a), "part_c": _strip(res_c), "seconds": round(time.time() - t0, 1)}
    with open(a.out, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=1, default=float)
    if a.tables:
        with open(a.tables, "w", encoding="utf-8") as f:
            for pk in ("P4", "P1"):
                for w in ("A", "A_post28"):
                    f.write(f"\n### A {w}, {pk}\n\n" + table_a(res_a, pk, w))
            for pk in ("P4", "P1"):
                f.write(f"\n### C метрики, {pk}\n\n" + table_c_metrics(res_c, pk))
                f.write(f"\n### C критерии, {pk}\n\n" + table_c_criteria(res_c, pk))
            f.write("\n### C профили\n\n" + table_c_profiles(res_c))
    print(json.dumps({"out": a.out, "seconds": out["seconds"], "a_l28": res_a["criteria"],
                      "c_candidates": {pk: [k.split("|")[1] for k, v in res_c["criteria"].items()
                                            if v["all"] and k.startswith(pk + "|")] for pk in ("P4", "P1")}},
                     ensure_ascii=False, default=float))
    return 0


def _main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:  # noqa: BLE001
        pass
    os.environ.setdefault("CRYPTOPILOT_NO_DOTENV", "1")
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=("fetch", "run"))
    ap.add_argument("--dir", default=DEFAULT_DIR)
    ap.add_argument("--rate", type=float, default=15.0)
    ap.add_argument("--out", default=os.path.join("docs", "METHODS_R4_RESULTS.json"))
    ap.add_argument("--tables", default=None, help="файл markdown с таблицами для отчёта")
    a = ap.parse_args()
    if a.cmd == "fetch":
        m = asyncio.run(fetch(a.dir, a.rate))
        print(json.dumps({"requests": m["requests"], "errors": m["errors"], "wall_sec": m["wall_sec"]},
                         ensure_ascii=False))
        return 0
    return run_cli(a)


if __name__ == "__main__":
    sys.exit(_main())
