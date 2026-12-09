"""Пакет «портфельный моментум» (A/B/BLS/D): загрузчики данных, панели с издержками, правила, контроли, оценка.

Определения (данные, правила, сетки, издержки, критерии) — `strategy_lab/pmom_def.py` (предрегистрация, не
меняется). Движок — `strategy_lab/portfolio.py`. Здесь — реализация определений:

* загрузчики: история MT5 (только чтение, `mode=ro`), кэш ETF пакета xinst2 (разбор `xinst2.parse_yahoo` и
  `clean_rows` — повторно используются, не меняются), свечи Binance новой загрузки (хеши файлов сверяются с
  manifest.json; сегменты при разрыве > 7 дней);
* панели: закрытия собственных баров, издержки на сторону (база и стресс), финансирование интервалов (свопы MT5 по
  ночам сервера, заём для шорта ETF), класс актива и группа;
* правила A, B, BLS, D: цели в дату решения t считаются ТОЛЬКО по строкам панели ≤ t (признаки — по собственным
  барам актива; проверка `portfolio.check_no_lookahead` на реальных данных — в отчёте);
* контроли: деньги, равновесный, «всегда лонг» (A), случайные с тем же оборотом.

Ордеров нет, сеть не используется (загрузка — только в scripts/research_portfolio.py).
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
import pandas as pd

from strategy_lab import pmom_def as D
from strategy_lab import portfolio as P

HOME = Path(os.path.expanduser("~"))
MT5_DB = HOME / "cp-private" / "mt5" / "history.db"
ETF_DIR = HOME / "cp-private" / "mt5" / "research" / "ext-data" / D.ETF_CACHE
METHODOLOGY = "pmom-1"
SECS = 86400
_SRC = Path(__file__).resolve().parent


def code_hash() -> str:
    h = hashlib.sha256()
    for f in ("portfolio.py", "pmom.py", "pmom_def.py"):
        h.update((_SRC / f).read_bytes().replace(b"\r\n", b"\n"))
    return h.hexdigest()[:16]


def day_of(date: str) -> int:
    return int(np.datetime64(date, "D").astype(np.int64))


# ============================================================================================== загрузка
def load_mt5(path: Path = MT5_DB, symbols=D.MT5_FX + D.MT5_METALS) -> dict:
    """Бары D1 и спецификации из history.db (только чтение). День — дата сервера (полночь сервера = открытие)."""
    con = sqlite3.connect(f"file:{Path(path).as_posix()}?mode=ro", uri=True, timeout=30)
    out = {}
    try:
        for s in symbols:
            r = con.execute("SELECT spec FROM specs WHERE symbol=?", (s,)).fetchone()
            if r is None:
                continue
            spec = json.loads(r[0])
            rows = con.execute("SELECT open_time, close, spread_points FROM bars WHERE symbol=? AND tf='1d' "
                               "AND tz_uncertain=0 ORDER BY open_time", (s,)).fetchall()
            a = np.array(rows, float)
            # открытие D1 = полночь сервера (UTC+2/+3) = 21:00/22:00 UTC предыдущей даты → +3 ч дают дату сервера
            day = (a[:, 0].astype(np.int64) // 1000 + 3 * 3600) // SECS
            keep = np.r_[day[1:] != day[:-1], True] & np.isfinite(a[:, 1]) & (a[:, 1] > 0)
            out[s] = {"days": day[keep], "close": a[keep, 1], "spread": a[keep, 2], "spec": spec,
                      "sha": hashlib.sha256(a[keep].tobytes()).hexdigest()[:24]}
    finally:
        con.close()
    return out


def _verify(data_dir: Path, man: list) -> None:
    for m in man:
        if hashlib.sha256((data_dir / m["file"]).read_bytes()).hexdigest() != m["sha256"]:
            raise ValueError(f"хеш {m['file']} не совпадает с manifest.json")


def load_etf(data_dir: Path = ETF_DIR, symbols=D.ETF_ALL) -> dict:
    """Кэш xinst2 (график Yahoo; цены с поправкой на дивиденды и сплиты), вся история фонда."""
    from brokers.mt5.research import xinst2 as X2          # разбор и очистка — как в пакете xinst2
    man = {m["file"]: m for m in json.loads((data_dir / "manifest.json").read_text(encoding="utf-8"))}
    out = {}
    for s in symbols:
        f = f"us_etf/{s}.json"
        m = man.get(f)
        if m is None or m["status"] != 200:
            continue
        _verify(data_dir, [m])
        raw = X2.parse_yahoo(json.loads((data_dir / f).read_bytes()), now_s=m["fetched_ms"] // 1000)
        rows, qa = X2.clean_rows(raw, 0)
        out[s] = {"days": np.array([r["open_time_ms"] // 1000 // SECS for r in rows], np.int64),
                  "close": np.array([r["close"] for r in rows], float), "qa": qa, "sha": m["sha256"][:24]}
    return out


def parse_klines(pages: list, fetched_ms: int) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Свечи D1 → (дни, закрытие, оборот в котируемой валюте); только закрытые свечи (время закрытия < загрузки),
    без нечисловых и неположительных закрытий; дубли дня — последняя."""
    rows = {}
    for page in pages:
        for k in page:
            if int(k[6]) >= fetched_ms:
                continue
            c, qv = float(k[4]), float(k[7])
            if not (math.isfinite(c) and c > 0 and math.isfinite(qv) and qv >= 0):
                continue
            rows[int(k[0]) // 86_400_000] = (c, qv)
    d = np.array(sorted(rows), np.int64)
    return d, np.array([rows[x][0] for x in d], float), np.array([rows[x][1] for x in d], float)


def segments(days: np.ndarray, gap: int = D.SEGMENT_GAP_DAYS) -> list[tuple[int, int]]:
    """Границы сегментов [i0, i1): новый сегмент после разрыва > gap дней."""
    if len(days) == 0:
        return []
    cut = np.flatnonzero(np.diff(days) > gap) + 1
    b = np.r_[0, cut, len(days)]
    return [(int(b[i]), int(b[i + 1])) for i in range(len(b) - 1)]


def load_crypto(data_dir: Path) -> tuple[dict, dict]:
    """Новая загрузка Binance: сегменты рядов {имя: {days, close, qv, symbol}} и сведения о данных."""
    man = json.loads((data_dir / "manifest.json").read_text(encoding="utf-8"))
    _verify(data_dir, man)
    by_sym: dict[str, list] = {}
    for m in man:
        if m.get("symbol"):
            by_sym.setdefault(m["symbol"], []).append(m)
    out, info = {}, {"symbols": len(by_sym), "http_errors": [], "empty": [], "segments_split": {}}
    for s, files in sorted(by_sym.items()):
        files = sorted(files, key=lambda m: int(m["file"].rsplit("-p", 1)[1].split(".")[0]))
        if any(m["status"] != 200 for m in files):
            info["http_errors"].append(s)
            continue
        pages = [json.loads((data_dir / m["file"]).read_bytes()) for m in files]
        d, c, qv = parse_klines(pages, min(m["fetched_ms"] for m in files))
        if len(d) == 0:
            info["empty"].append(s)
            continue
        seg = segments(d)
        if len(seg) > 1:
            info["segments_split"][s] = len(seg)
        for k, (i0, i1) in enumerate(seg):
            name = s if k == 0 else f"{s}~{k}"
            out[name] = {"days": d[i0:i1], "close": c[i0:i1], "qv": qv[i0:i1], "symbol": s}
    sel = data_dir / "selection.json"
    if sel.exists():
        j = json.loads(sel.read_text(encoding="utf-8"))
        info["excluded"] = len(j.get("excluded", {}))
        info["selected"] = len(j.get("keep", []))
    return out, info


# ============================================================================================== панели
def _nights_calendar(d0: int, d1: int, triple_mql_dow: int) -> np.ndarray:
    """Число ночей свопа по дням [d0, d1]: пн–пт 1, день тройного свопа 3, выходные 0 (MQL: 0 = воскресенье)."""
    x = np.arange(d0, d1 + 1)
    dow = (x + 4) % 7
    n = np.where((dow >= 1) & (dow <= 5), 1.0, 0.0)
    n[dow == triple_mql_dow] = 3.0
    return n


def assemble(parts: dict, *, start_day: int | None = None) -> P.Panel:
    """Панель из частей {актив: {cls, group, days, close, spread?, spec?, qv?}}: издержки (база/стресс),
    финансирование интервалов, займ, оборот (крипто)."""
    names = list(parts)
    cls = {a: parts[a]["cls"] for a in names}
    series = {a: (parts[a]["days"], parts[a]["close"]) for a in names}
    cost_b, cost_s = {}, {}
    usd = _usd_per_unit(parts)
    for a in names:
        p = parts[a]
        if cls[a] == "mt5":
            sp = p["spec"]
            pt, cs = float(sp["point"]), float(sp["trade_contract_size"])
            spr = np.asarray(p["spread"], float)
            nz = spr[spr > 0]
            med = float(np.median(nz)) if nz.size else float(sp.get("spread") or 0)
            c = np.asarray(p["close"], float)
            k = D.COSTS["mt5"]
            st = k["stress"]
            cost_b[a] = (p["days"], (0.5 * np.maximum(spr, med) + k["slip_frac_of_median_spread"] * med) * pt / c)
            conv = usd[sp.get("currency_profit") or "USD"](p["days"])
            comm = st["commission_usd_per_lot_round_trip"] / 2.0 / (cs * c * conv)
            cost_s[a] = (p["days"], (0.5 * st["spread_mult"] * np.maximum(spr, med)
                                     + st["slip_frac_of_median_spread"] * med) * pt / c + comm)
        else:
            k = D.COSTS[cls[a]]
            n = len(p["days"])
            cost_b[a] = (p["days"], np.full(n, k["one_way"]))
            cost_s[a] = (p["days"], np.full(n, k["one_way"] * k["stress_mult"]))
    extra = {"qv": {a: (parts[a]["days"], parts[a]["qv"]) for a in names if "qv" in parts[a]}}
    cash = {a: cls[a] in ("etf", "crypto") for a in names}
    pan = P.build_panel(series, cost={"base": cost_b, "stress": cost_s}, cash_funded=cash,
                        margin_rate={"base": D.COSTS["margin_loan_annual"],
                                     "stress": D.COSTS["margin_loan_annual"] * D.COSTS["margin_stress_mult"]},
                        extra=extra if extra["qv"] else None, groups={a: parts[a]["group"] for a in names},
                        start_day=start_day)
    T, N = pan.T, pan.N
    days = pan.days
    dd = np.r_[0, np.diff(days)].astype(float)
    fl = {"base": np.zeros((T, N)), "stress": np.zeros((T, N))}
    fs = {"base": np.zeros((T, N)), "stress": np.zeros((T, N))}
    px_prev = np.vstack([np.full(N, np.nan), pan.px[:-1]])
    for j, a in enumerate(names):
        if cls[a] == "mt5":
            sp = parts[a]["spec"]
            pt = float(sp["point"])
            nc = _nights_calendar(int(days[0]) - 1, int(days[-1]), int(sp.get("swap_rollover3days", 3)))
            cum = np.cumsum(nc)                           # cum[i] — ночи по день d0-1+i включительно
            ci = days - (int(days[0]) - 1)
            nights = np.r_[0.0, cum[ci[1:]] - cum[ci[:-1]]]
            with np.errstate(invalid="ignore", divide="ignore"):
                unit = pt / px_prev[:, j]
            unit[~np.isfinite(unit)] = 0.0
            for side, store in (("swap_long", fl), ("swap_short", fs)):
                sw = float(sp.get(side) or 0.0) if int(sp.get("swap_mode") or 0) in (0, 1) else 0.0
                store["base"][:, j] = nights * sw * unit
                mult = D.COSTS["mt5"]["stress"]["negative_swap_mult"] if sw < 0 else \
                    D.COSTS["mt5"]["stress"]["positive_swap_mult"]
                store["stress"][:, j] = nights * sw * mult * unit
        elif cls[a] == "etf":
            r = D.COSTS["etf"]["short_borrow_annual"]
            fs["base"][:, j] = -r * dd / 365.0
            fs["stress"][:, j] = -r * D.COSTS["etf"]["stress_mult"] * dd / 365.0
    pan.fin_long, pan.fin_short = fl, fs
    return pan


def is_crypto(panel: P.Panel) -> np.ndarray:
    m = panel.cache.get("is_crypto")
    if m is None:
        m = np.array([panel.groups.get(a) == "crypto" for a in panel.assets])
        panel.cache["is_crypto"] = m
    return m


def _usd_per_unit(parts: dict) -> dict:
    """Пересчёт валюты прибыли MT5 в USD по закрытиям D1 тех же пар (для комиссии стресс-сценария)."""
    pairs = {"JPY": ("USDJPY", True), "CHF": ("USDCHF", True), "CAD": ("USDCAD", True), "GBP": ("GBPUSD", False),
             "EUR": ("EURUSD", False), "AUD": ("AUDUSD", False), "NZD": ("NZDUSD", False)}
    out = {"USD": lambda d: np.ones(len(d))}
    for ccy, (pair, inv) in pairs.items():
        if pair not in parts:
            continue
        pd_, pc = np.asarray(parts[pair]["days"]), np.asarray(parts[pair]["close"], float)

        def f(d, pd_=pd_, pc=pc, inv=inv):
            i = np.clip(np.searchsorted(pd_, np.asarray(d), side="right") - 1, 0, len(pc) - 1)
            return 1.0 / pc[i] if inv else pc[i]
        out[ccy] = f
    return out


def mt5_parts(mt5: dict) -> dict:
    grp = {s: "fx" for s in D.MT5_FX} | {s: "metals" for s in D.MT5_METALS}
    return {s: {"cls": "mt5", "group": grp[s], **{k: v for k, v in m.items() if k != "sha"}}
            for s, m in mt5.items() if s in grp}


def etf_parts(etf: dict, symbols, group_of: dict | None = None) -> dict:
    return {s: {"cls": "etf", "group": (group_of or {}).get(s, "etf"), "days": etf[s]["days"],
                "close": etf[s]["close"]} for s in symbols if s in etf}


def crypto_parts(crypto: dict, names=None) -> dict:
    names = crypto if names is None else names
    return {a: {"cls": "crypto", "group": "crypto", "days": crypto[a]["days"], "close": crypto[a]["close"],
                "qv": crypto[a]["qv"]} for a in names}


# ============================================================================================== признаки
def own_rolling(values: np.ndarray, avail: np.ndarray, k: int, how: str) -> np.ndarray:
    """Скользящая статистика по последним k СОБСТВЕННЫМ значениям актива (только прошлое), протяжка вперёд."""
    T, N = values.shape
    out = np.full((T, N), np.nan)
    for a in range(N):
        idx = np.flatnonzero(avail[:, a] & np.isfinite(values[:, a]))
        if len(idx) < k:
            continue
        s = pd.Series(values[idx, a])
        r = s.rolling(k).std(ddof=1) if how == "std" else s.rolling(k).median()
        out[idx, a] = r.to_numpy()
    return P.ffill(out)


def own_logret(panel: P.Panel) -> np.ndarray:
    """Лог-доходность от предыдущего собственного закрытия (в дату собственного бара), иначе NaN."""
    lr = np.full(panel.close.shape, np.nan)
    with np.errstate(invalid="ignore", divide="ignore"):
        prev = np.vstack([np.full(panel.N, np.nan), panel.px[:-1]])
        v = np.log(panel.close / prev)
    lr[panel.avail] = v[panel.avail]
    return lr


def features(panel: P.Panel) -> dict:
    """Признаки по строкам ЭТОЙ панели (кэш на панели): число собственных баров, день последнего бара,
    волатильность 63 баров (A), для крипто — медиана оборота 30 баров и волатильность 60 баров."""
    f = panel.cache.get("features")
    if f is not None:
        return f
    lr = own_logret(panel)
    lr_ok = np.isfinite(lr)
    li = P.last_own_index(panel.avail)
    f = {"n_own": np.cumsum(panel.avail, axis=0), "last_day": np.where(li >= 0, panel.days[np.clip(li, 0, None)], -10**9),
         "vol63": own_rolling(lr, lr_ok, D.A_VOL_BARS, "std")}
    if "qv" in panel.extra:
        f["medqv"] = own_rolling(panel.extra["qv"], panel.avail, D.CRYPTO_ELIG["liq_bars"], "median")
        f["vol60"] = own_rolling(lr, lr_ok, D.CRYPTO_ELIG["vol_bars"], "std") * math.sqrt(365.0)
    panel.cache["features"] = f
    return f


def price_at(panel: P.Panel, t: int, lag_days: int) -> np.ndarray:
    """Последнее собственное закрытие на дату ≤ days[t] − lag (NaN, если актива тогда ещё не было)."""
    j = int(np.searchsorted(panel.days[: t + 1], panel.days[t] - lag_days, side="right")) - 1
    return panel.px[j] if j >= 0 else np.full(panel.N, np.nan)


def crypto_universe(panel: P.Panel, t: int, cols: np.ndarray, lookback_days: int, top: int) -> np.ndarray:
    """Допущенные крипто-сегменты в дату t (правила CRYPTO_ELIG) и верхние `top` по медиане оборота."""
    if len(cols) == 0:
        return cols
    f = features(panel)
    e = D.CRYPTO_ELIG
    fresh = panel.days[t] - f["last_day"][t, cols] <= e["fresh_days"]
    hist = np.isfinite(price_at(panel, t, lookback_days)[cols]) & (f["n_own"][t, cols] >= e["vol_bars"] + 1)
    liq = f["medqv"][t, cols] >= e["min_median_quote_volume"]
    vol = f["vol60"][t, cols] >= e["min_ann_vol"]
    ok = cols[fresh & hist & liq & vol]                   # сравнение с NaN даёт False
    if len(ok) <= top:
        return ok
    mq = f["medqv"][t, ok]
    order = np.lexsort((ok, -mq))                        # по убыванию оборота, при равенстве — по номеру столбца
    return np.sort(ok[order[:top]])


def ever_in_universe(panel: P.Panel, lookback_days: int, top: int) -> np.ndarray:
    """Столбцы, хотя бы раз попавшие в верхние `top` в ЛЮБУЮ дату (сокращение панели: остальные никогда не
    получают вес, поэтому результат не меняется)."""
    cols = np.flatnonzero(is_crypto(panel))
    keep = set()
    for t in range(panel.T):
        keep.update(crypto_universe(panel, t, cols, lookback_days, top).tolist())
    return np.array(sorted(keep), int)


# ============================================================================================== правила
@dataclass
class Variant:
    family: str
    params: dict
    freq: str

    @property
    def name(self) -> str:
        p = self.params
        if self.family == "A":
            h = "12m" if tuple(p["horizons"]) == (365,) else "1-3-6-12m"
            return f"A_h{h}_{p['rebalance']}"
        if self.family in ("B", "BLS"):
            return f"{self.family}_L{p['lookback_days']}_k{p['k']}"
        return f"D_L{p['lookback_days']}_{p['rebalance']}"


def variants() -> list[Variant]:
    out = [Variant("A", dict(p), p["rebalance"]) for p in D.A_GRID]
    out += [Variant("B", dict(p), "M") for p in D.B_GRID]
    out += [Variant("BLS", dict(p), "M") for p in D.BLS_GRID]
    out += [Variant("D", dict(p), p["rebalance"]) for p in D.D_GRID]
    return out


@dataclass
class Strategy:
    """Правило семейства: target(panel, t) — цели по строкам ≤ t; info — сведения для контролей."""
    family: str
    params: dict
    mode: str = "rule"            # rule | ew | always_long
    infos: dict = field(default_factory=dict)

    def target(self, panel: P.Panel, t: int) -> np.ndarray:
        w, info = getattr(self, f"_{self.family.lower()}")(panel, t)
        if panel is self.__dict__.get("_main"):
            self.infos[t] = info
        return w

    def bind(self, panel: P.Panel) -> "Strategy":
        self._main = panel
        self.infos = {}
        return self

    # ------------------------------------------------------------------------------------------ A
    def _a(self, panel: P.Panel, t: int):
        f = features(panel)
        hs = tuple(self.params.get("horizons", (365,)))
        hmax = max(hs)
        n = panel.N
        cr = is_crypto(panel)
        grp = np.array([panel.groups.get(a) for a in panel.assets])
        p_t = panel.px[t]
        p_max = price_at(panel, t, hmax)
        base = ~cr & np.isfinite(p_max) & (f["n_own"][t] >= D.A_VOL_BARS + 1) \
            & (panel.days[t] - f["last_day"][t] <= 5) & np.isfinite(f["vol63"][t])
        elig = np.zeros(n, bool)
        elig[base] = True
        ccols = np.flatnonzero(cr)
        cu = crypto_universe(panel, t, ccols, hmax, D.A_CRYPTO_TOP)
        cu = cu[np.isfinite(f["vol63"][t, cu])]
        elig[cu] = True
        s = np.zeros(n)
        with np.errstate(invalid="ignore", divide="ignore"):
            for h in hs:
                s += np.sign(np.nan_to_num(p_t / price_at(panel, t, h) - 1.0))
        s /= len(hs)
        if self.mode in ("always_long", "ew"):
            s = np.ones(n)
        s[cr] = np.maximum(s[cr], 0.0)
        s[~elig] = 0.0
        j = int(np.searchsorted(panel.days[: t + 1], panel.days[t] - 365, side="right")) - 1
        bpy = f["n_own"][t] - (f["n_own"][j] if j >= 0 else 0)
        sig = np.maximum(np.nan_to_num(f["vol63"][t]) * np.sqrt(np.maximum(bpy, 1)), D.A_VOL_FLOOR)
        groups = sorted({g for g in grp[elig]})
        K = len(groups)
        unit = np.zeros(n)
        for g in groups:
            m = elig & (grp == g)
            ng = int(m.sum())
            if self.mode == "ew":
                unit[m] = 1.0 / (K * ng)
            else:
                unit[m] = D.A_SIGMA_TARGET / sig[m] / (K * ng)
        w = cap_weights(s * unit)
        return w, {"elig": np.flatnonzero(elig), "s": s, "unit": unit, "w": w}

    # ------------------------------------------------------------------------------------------ B / BLS
    def _scores_b(self, panel: P.Panel, t: int, lookback: int):
        f = features(panel)
        p_l = price_at(panel, t, lookback)
        p_s = price_at(panel, t, 30)
        elig = np.isfinite(p_l) & (panel.days[t] - f["last_day"][t] <= 5)
        with np.errstate(invalid="ignore", divide="ignore"):
            sc = p_s / p_l - 1.0
        elig &= np.isfinite(sc)
        return np.flatnonzero(elig), sc

    def _b(self, panel: P.Panel, t: int):
        L, k = self.params["lookback_days"], self.params["k"]
        el, sc = self._scores_b(panel, t, L)
        w = np.zeros(panel.N)
        if self.mode == "ew":
            if len(el):
                w[el] = 1.0 / len(el)
            return w, {"elig": el, "held": el}
        order = el[np.lexsort((el, -sc[el]))]
        held = np.sort(np.array([i for i in order[:k] if sc[i] > 0], int))
        w[held] = 1.0 / k
        return w, {"elig": el, "held": held}

    def _bls(self, panel: P.Panel, t: int):
        L, k = self.params["lookback_days"], self.params["k"]
        el, sc = self._scores_b(panel, t, L)
        w = np.zeros(panel.N)
        if len(el) < 2 * k:
            return w, {"elig": el, "long": np.array([], int), "short": np.array([], int)}
        order = el[np.lexsort((el, -sc[el]))]
        lo, sh = np.sort(order[:k]), np.sort(order[-k:])
        w[lo], w[sh] = 1.0 / k, -1.0 / k
        return w, {"elig": el, "long": lo, "short": sh}

    # ------------------------------------------------------------------------------------------ D
    def _d(self, panel: P.Panel, t: int):
        L = self.params["lookback_days"]
        cols = np.flatnonzero(is_crypto(panel))
        u = crypto_universe(panel, t, cols, L, D.D_UNIVERSE_TOP)
        w = np.zeros(panel.N)
        if self.mode == "ew":
            if len(u):
                w[u] = 1.0 / len(u)
            return w, {"elig": u, "held": u}
        with np.errstate(invalid="ignore", divide="ignore"):
            sc = panel.px[t] / price_at(panel, t, L) - 1.0
        order = u[np.lexsort((u, -sc[u]))]
        held = np.sort(np.array([i for i in order[:D.D_K] if sc[i] > 0], int))
        w[held] = 1.0 / D.D_K
        return w, {"elig": u, "held": held}


def cap_weights(w: np.ndarray) -> np.ndarray:
    """|w| ≤ asset_abs, Σ|w| ≤ gross (пропорциональное уменьшение)."""
    c = D.A_RULE["caps"]
    w = np.clip(w, -c["asset_abs"], c["asset_abs"])
    g = np.abs(w).sum(axis=-1, keepdims=True) if w.ndim > 1 else np.abs(w).sum()
    scale = np.where(g > c["gross"], c["gross"] / np.where(g > 0, g, 1.0), 1.0)
    return w * scale


# ============================================================================================== случайные контроли
def random_targets(strat: Strategy, dec: list, n_assets: int, reps: int, seed: int) -> list:
    """Случайные цели с тем же оборотом для дат решения стратегии (по её info)."""
    ts = [t for t, _ in dec]
    infos = [strat.infos[t] for t in ts]
    fam = strat.family
    if fam in ("B", "D"):
        k = strat.params.get("k", D.D_K)
        W = P.random_topk([i["held"] for i in infos], [i["elig"] for i in infos], k, reps, seed, n_assets)
    elif fam == "BLS":
        k = strat.params["k"]
        W = P.random_long_short([i["long"] for i in infos], [i["short"] for i in infos], [i["elig"] for i in infos],
                                k, reps, seed, n_assets)
    else:
        W = random_a(infos, strat._main, reps, seed)
    return list(zip(ts, W))


def random_a(infos: list, panel: P.Panel, reps: int, seed: int) -> list:
    """A: случайные знаки (цепь Маркова, частота смены знака и доля лонгов как у стратегии) при тех же модулях
    весов; крипто — случайно «в рынке/вне рынка» с той же частотой переключений и долей времени в рынке."""
    cr = is_crypto(panel)
    S = np.array([i["s"] for i in infos])
    U = np.array([i["unit"] for i in infos])
    Wabs = np.abs(np.array([i["w"] for i in infos]))
    nc = ~cr
    out = np.zeros((len(infos), reps, panel.N))
    prm = P.sign_chain_params(S[:, nc])
    out[:, :, nc] = P.random_signs(Wabs[:, nc], prm, reps, seed)
    if cr.any():
        on = (S[:, cr] > 0).astype(float)
        elig = U[:, cr] > 0
        st = np.where(elig, np.where(on > 0, 1.0, -1.0), 0.0)
        prm_c = P.sign_chain_params(st)
        s_on = float(np.mean(S[:, cr][S[:, cr] > 0])) if (S[:, cr] > 0).any() else 1.0
        ch = P.random_signs(U[:, cr] * s_on, prm_c, reps, seed + 1)
        out[:, :, cr] = np.clip(ch, 0, None)               # «шорт» цепи = вне рынка
    return [cap_weights(out[i]) for i in range(len(infos))]


# ============================================================================================== панели пакета
A_ETF_GROUP = {s: "equity" for s in D.A_GROUPS["equity"]} | {s: "bonds" for s in D.A_GROUPS["bonds"]}
LOOKBACK_MARGIN_DAYS = 730          # история до начала оценки: окна правил (≤ 365 дн.) и волатильность


def build_panels(crypto_dir: Path, *, mt5_path: Path = MT5_DB, etf_dir: Path = ETF_DIR) -> dict:
    """Панели A, B (и BLS), D; крипто-столбцы сокращаются до попадавших в верхние N хоть в одну дату."""
    mt5 = load_mt5(mt5_path)
    etf = load_etf(etf_dir)
    crypto, cinfo = load_crypto(crypto_dir)
    st = {f: day_of(v) - LOOKBACK_MARGIN_DAYS for f, v in D.EVAL_START.items()}
    cp = assemble(crypto_parts(crypto), start_day=st["D"])
    keep_d = np.union1d(ever_in_universe(cp, 28, D.D_UNIVERSE_TOP), ever_in_universe(cp, 91, D.D_UNIVERSE_TOP))
    keep_a = ever_in_universe(cp, 365, D.A_CRYPTO_TOP)
    names_d = [cp.assets[i] for i in keep_d]
    names_a = [cp.assets[i] for i in keep_a]
    pan = {
        "A": assemble(mt5_parts(mt5) | etf_parts(etf, list(A_ETF_GROUP), A_ETF_GROUP) | crypto_parts(crypto, names_a),
                      start_day=st["A"]),
        "B": assemble(etf_parts(etf, D.ETF_ALL), start_day=st["B"]),
        "D": assemble(crypto_parts(crypto, names_d), start_day=st["D"]),
    }
    pan["BLS"] = pan["B"]
    meta = {"mt5": {s: {"bars": int(len(m["days"])), "first": P._iso_day(m["days"][0]),
                        "last": P._iso_day(m["days"][-1]), "sha": m["sha"],
                        "swap_long": m["spec"].get("swap_long"), "swap_short": m["spec"].get("swap_short")}
                    for s, m in mt5.items()},
            "etf": {s: {"bars": int(len(m["days"])), "first": P._iso_day(m["days"][0]),
                        "last": P._iso_day(m["days"][-1]), "sha": m["sha"], "qa": m["qa"]} for s, m in etf.items()},
            "crypto": {**cinfo, "segments": len(crypto), "in_D_universe_ever": names_d, "in_A_universe_ever": names_a,
                       "first": P._iso_day(min(int(v["days"][0]) for v in crypto.values())),
                       "last": P._iso_day(max(int(v["days"][-1]) for v in crypto.values()))}}
    return {"panels": pan, "meta": meta, "crypto_names": {"A": names_a, "D": names_d}}


def eval_window(panel: P.Panel, family: str) -> dict:
    s = int(np.searchsorted(panel.days, day_of(D.EVAL_START[family])))
    d0, d1 = int(panel.days[s]), int(panel.days[-1])
    return {"start": s, "d0": d0, "d1": d1, "split": P.split_day(d0, d1, D.DEV_SHARE)}


# ============================================================================================== оценка
BOOT = {"reps": D.BOOT["reps"], "seed": D.BOOT["seed"], "mean_block": float(D.BOOT["mean_block_months"])}


def win_metrics(res: P.SimResult, i: int, mask: np.ndarray, n_reb: int | None, boot: bool = True) -> dict:
    r = res.row(i)
    return P.metrics(res.days[mask], r["net"][mask], gross=r["gross"][mask], cost=r["cost"][mask],
                     fin=r["fin"][mask], turnover=r["turnover"][mask], gross_exp=r["gross_exp"][mask],
                     net_exp=r["net_exp"][mask], n_rebalances=n_reb, boot=BOOT if boot else None)


def monthly_sharpes(res: P.SimResult, mask: np.ndarray) -> np.ndarray:
    out = []
    for i in range(res.net.shape[0]):
        _, m = P.monthly(res.days[mask], res.net[i][mask])
        out.append(P.sharpe_m(m) if P.sharpe_m(m) is not None else np.nan)
    return np.array(out, float)


def masks(res: P.SimResult, w: dict) -> dict:
    return {"dev": res.days < w["split"], "holdout": res.days >= w["split"], "full": np.ones(len(res.days), bool)}


def n_reb(panel: P.Panel, dec: list, w: dict, seg: str) -> int:
    d = np.array([panel.days[t] for t, _ in dec])
    lo = w["d0"] - 7                                     # первое решение — в последнюю дату до начала окна
    if seg == "dev":
        return int(np.sum((d >= lo) & (d < w["split"])))
    if seg == "holdout":
        return int(np.sum(d >= w["split"]))
    return int(np.sum(d >= lo))


def sub_periods(res: P.SimResult, mask: np.ndarray, n: int = 4) -> list:
    d = res.days[mask]
    x = res.net[0][mask]
    edges = np.linspace(0, len(d), n + 1).astype(int)
    out = []
    for a, b in zip(edges[:-1], edges[1:]):
        _, m = P.monthly(d[a:b], x[a:b])
        out.append({"first": P._iso_day(d[a]), "last": P._iso_day(d[b - 1]), "sharpe": P._r4(P.sharpe_m(m)),
                    "ann_return": round(float(np.expm1(np.log1p(x[a:b]).sum() * 365.25 / max(1, d[b - 1] - d[a] + 1))), 4)})
    return out


def by_year(res: P.SimResult, mask: np.ndarray) -> dict:
    d = res.days[mask]
    x = res.net[0][mask]
    yrs = d.astype("datetime64[D]").astype("datetime64[Y]").astype(int) + 1970
    return {int(y): round(float(np.expm1(np.log1p(x[yrs == y]).sum())), 4) for y in np.unique(yrs)}


def run_variant(panel: P.Panel, v: Variant, w: dict, *, reps: int, seed: int) -> dict:
    """База, стресс, случайный контроль; цели — по строкам ≤ t (проверка check_no_lookahead — отдельно)."""
    strat = Strategy(v.family, v.params).bind(panel)
    base, dec = P.run(panel, strat.target, v.freq, w["start"])
    stress = P.simulate(panel, dec, start=w["start"], scenario="stress")
    rnd = P.simulate(panel, random_targets(strat, dec, panel.N, reps, seed), start=w["start"])
    return {"strat": strat, "dec": dec, "base": base, "stress": stress, "random": rnd}


def control_runs(panel: P.Panel, family: str, w: dict, freqs=("M",), a_params=None) -> dict:
    out = {}
    if family == "A":
        out["ew"] = P.run(panel, Strategy("A", {"horizons": (365,)}, "ew").bind(panel).target, "M", w["start"])[0]
        for f in freqs:
            out[f"always_long_{f}"] = P.run(panel, Strategy("A", {"horizons": (365,)}, "always_long").bind(panel).target,
                                            f, w["start"])[0]
    elif family in ("B", "BLS"):
        out["ew"] = P.run(panel, Strategy("B", {"lookback_days": 365, "k": 0}, "ew").bind(panel).target, "M",
                          w["start"])[0]
    else:
        out["ew"] = P.run(panel, Strategy("D", {"lookback_days": 28}, "ew").bind(panel).target, "M", w["start"])[0]
    return out


def random_summary(rnd: P.SimResult, mask: np.ndarray, strat_sharpe: float | None) -> dict:
    sh = monthly_sharpes(rnd, mask)
    sh = sh[np.isfinite(sh)]
    if not len(sh):
        return {}
    to = rnd.turnover[:, mask].sum(axis=1) / (mask.sum() / P._ann_factor(rnd.days[mask]))
    return {"reps": int(len(sh)), "sharpe_median": round(float(np.median(sh)), 4),
            "sharpe_p95": round(float(np.quantile(sh, 0.95)), 4), "sharpe_p05": round(float(np.quantile(sh, 0.05)), 4),
            "turnover_annual_median": round(float(np.median(to)), 3),
            "strategy_percentile": None if strat_sharpe is None else round(float(np.mean(sh < strat_sharpe)), 4)}


def lookahead_audit(panels: dict, vs: list) -> dict:
    out = {}
    for v in vs:
        pan = panels[v.family]
        w = eval_window(pan, v.family)
        st = Strategy(v.family, v.params)
        out[v.name] = P.check_no_lookahead(pan, st.target, v.freq, w["start"], n_sample=10, seed=3)
    return out


def dsr_block(m: np.ndarray, n_trials: float, var_sr: float) -> dict:
    from strategy_lab import overfit as O
    r = O.dsr(m, n_trials, var_sr)
    return {k: (round(v, 5) if isinstance(v, float) else v) for k, v in r.items()}


def _v(x, default: float) -> float:
    """None → default (0.0 остаётся 0.0, а не подменяется значением по умолчанию)."""
    return default if x is None else float(x)


def decide(sel: dict) -> dict:
    """Критерии предрегистрации по выбранному варианту (см. pmom_def.CRITERIA)."""
    dv, fam = sel["dev"], sel["family"]
    ci = (dv.get("bootstrap") or {}).get("sharpe_ci") or [None, None]
    sh = _v(dv.get("sharpe"), -9.0)
    c1 = sh > 0 and ci[0] is not None and ci[0] > 0
    c2 = sh > _v(sel["random_dev"].get("sharpe_p95"), 9.0)
    c3 = True if fam not in ("B", "D") else sh > _v(sel["ew_dev"].get("sharpe"), -9.0)
    out = {"c1_dev_sharpe_ci_gt0": bool(c1), "c2_beats_random_p95": bool(c2), "c3_beats_ew": bool(c3)}
    if "holdout" in sel:
        c4 = _v(sel["stress_full"].get("sharpe"), -9.0) > 0
        ho = sel["holdout"]
        ho_sh = _v(ho.get("sharpe"), -9.0)
        c5 = ho_sh > 0 and _v(ho.get("ann_return"), -9.0) > 0
        out.update({"c4_stress_full_gt0": bool(c4), "c5_holdout_gt0": bool(c5)})
        if sh <= 0 or ho_sh <= 0:
            verdict = "rejected"
        elif all(out.values()):
            verdict = "candidate" if fam != "BLS" else "research_positive"
        else:
            verdict = "inconclusive"
        out["verdict"] = verdict
    else:
        out["verdict_dev"] = "rejected" if sh <= 0 else "open"
    return out
