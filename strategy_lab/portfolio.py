"""Движок портфельного бэктеста с естественной ребалансировкой (дневные закрытия, несколько классов активов).

Модель (без заглядывания вперёд):
* Панель: даты (дни от 1970-01-01) × активы; закрытие только там, где у актива был СОБСТВЕННЫЙ бар (`avail`),
  иначе NaN. Доходность актива в дату t — от последнего собственного закрытия до закрытия t (в датах без бара 0).
* Решение принимается по закрытию даты решения t функцией, которая видит только панель до t включительно
  (`Panel.view(t)` — срез строк ≤ t). Целевые веса — доля капитала (лонг > 0, шорт < 0, остаток — деньги под 0 %).
* Исполнение — по закрытию ПЕРВОГО собственного бара каждого актива строго после даты решения (следующая сессия
  этого актива). Пока заявка не исполнена, держится прежний вес. Новое решение заменяет неисполненное.
* Между ребалансировками веса дрейфуют с ценами: w ← w·(1+r)/(1+R_портфеля).
* Издержки: |Δw| × издержка на сторону актива в дату исполнения. Финансирование: длинные/короткие позиции × ставка
  интервала (свопы MT5, заём ETF), проценты по займу на превышение длинных позиций «за деньги» над капиталом.
* Актив без новых баров дольше `stale_days` (снят с торгов, разрыв данных): позиция закрывается по последнему
  закрытию с издержками × `stale_cost_mult`, неисполненная заявка по нему отменяется.

Выход: дневные ряды валовой доходности (только цены), чистой (после издержек и финансирования), издержек,
финансирования, оборота (Σ|Δw|, в одну сторону) и экспозиции. Движок векторизован по повторам: веса (R, N) —
это R независимых портфелей на одной панели (случайные контроли считаются одним проходом).

Метрики: годовая доходность, волатильность, Sharpe, Sortino, просадка, месячные доходности (PF, доля
положительных), стационарный блочный бутстреп месячных доходностей (Politis–Romano), случайные контроли с тем же
оборотом. Ничего не загружает из сети и не торгует.
"""
from __future__ import annotations

import csv
import math
import time
from dataclasses import dataclass, field

import numpy as np

from backtest_engine.metrics import stationary_bootstrap

DAY = 86400


# ============================================================================================== панель
@dataclass
class Panel:
    days: np.ndarray                       # (T,) int — номер дня (UTC-дата / дата сервера / дата биржи)
    assets: list                           # (N,) имена
    close: np.ndarray                      # (T, N) закрытие собственного бара или NaN
    cost: dict = field(default_factory=dict)        # сценарий -> (T, N) издержка на сторону (доля оборота)
    fin_long: dict = field(default_factory=dict)    # сценарий -> (T, N) доход/расход лонга за интервал (t-1, t]
    fin_short: dict = field(default_factory=dict)   # сценарий -> (T, N) доход/расход шорта на единицу |w|
    cash_funded: np.ndarray | None = None  # (N,) bool — лонг требует денег (ETF, крипто, а не CFD)
    margin_rate: dict = field(default_factory=dict)  # сценарий -> годовая ставка займа
    extra: dict = field(default_factory=dict)        # имя -> (T, N) дополнительные ряды (оборот, …)
    groups: dict = field(default_factory=dict)       # актив -> группа

    def __post_init__(self):
        self.days = np.asarray(self.days, np.int64)
        self.close = np.asarray(self.close, float)
        t, n = self.close.shape
        if len(self.days) != t or len(self.assets) != n:
            raise ValueError("размеры панели не согласованы")
        if t > 1 and np.any(np.diff(self.days) <= 0):
            raise ValueError("даты панели должны строго возрастать")
        self.avail = np.isfinite(self.close)
        if self.cash_funded is None:
            self.cash_funded = np.ones(n, bool)
        for d in (self.cost, self.fin_long, self.fin_short):
            if "base" not in d:
                d["base"] = np.zeros((t, n))
        self.margin_rate.setdefault("base", 0.0)
        self._px = None
        self._ret = None
        self.cache: dict = {}                  # признаки правил, посчитанные по строкам ЭТОЙ панели

    @property
    def T(self) -> int:
        return len(self.days)

    @property
    def N(self) -> int:
        return len(self.assets)

    @property
    def px(self) -> np.ndarray:
        """Последнее известное собственное закрытие на дату (протяжка вперёд) — только прошлое."""
        if self._px is None:
            self._px = ffill(self.close)
        return self._px

    @property
    def ret(self) -> np.ndarray:
        """Доходность от последнего собственного закрытия до закрытия t; 0 в датах без бара и до первого бара."""
        if self._ret is None:
            px = self.px
            r = np.zeros_like(px)
            with np.errstate(invalid="ignore", divide="ignore"):
                r[1:] = px[1:] / px[:-1] - 1.0
            r[~np.isfinite(r)] = 0.0
            r[~self.avail] = 0.0
            self._ret = r
        return self._ret

    def slice(self, t0: int, t1: int) -> "Panel":
        """Строки [t0, t1) — для проверки независимости результата от будущего (префикс)."""
        sl = slice(t0, t1)
        return Panel(self.days[sl], list(self.assets), self.close[sl],
                     {k: v[sl] for k, v in self.cost.items()}, {k: v[sl] for k, v in self.fin_long.items()},
                     {k: v[sl] for k, v in self.fin_short.items()}, self.cash_funded.copy(), dict(self.margin_rate),
                     {k: v[sl] for k, v in self.extra.items()}, dict(self.groups))

    def subset(self, cols) -> "Panel":
        """Только выбранные столбцы (активы)."""
        cols = np.asarray(cols, int)
        return Panel(self.days, [self.assets[i] for i in cols], self.close[:, cols],
                     {k: v[:, cols] for k, v in self.cost.items()}, {k: v[:, cols] for k, v in self.fin_long.items()},
                     {k: v[:, cols] for k, v in self.fin_short.items()}, self.cash_funded[cols],
                     dict(self.margin_rate), {k: v[:, cols] for k, v in self.extra.items()},
                     {self.assets[i]: self.groups.get(self.assets[i]) for i in cols})


def ffill(a: np.ndarray) -> np.ndarray:
    """Протяжка последнего конечного значения вниз по строкам (по каждому столбцу); до первого — NaN."""
    a = np.asarray(a, float)
    if a.ndim == 1:
        return ffill(a[:, None])[:, 0]
    t = a.shape[0]
    ok = np.isfinite(a)
    idx = np.where(ok, np.arange(t)[:, None], -1)
    np.maximum.accumulate(idx, axis=0, out=idx)
    out = a[np.clip(idx, 0, None), np.arange(a.shape[1])[None, :]]
    out[idx < 0] = np.nan
    return out


def last_own_index(avail: np.ndarray) -> np.ndarray:
    """(T, N): индекс строки последнего собственного бара ≤ t, −1 если баров ещё не было."""
    t = avail.shape[0]
    idx = np.where(avail, np.arange(t)[:, None], -1)
    np.maximum.accumulate(idx, axis=0, out=idx)
    return idx


def build_panel(series: dict, *, cost=None, fin_long=None, fin_short=None, cash_funded=None, margin_rate=None,
                extra=None, groups=None, start_day: int | None = None, end_day: int | None = None) -> Panel:
    """Панель из рядов {актив: (дни, закрытия)}; дополнительные ряды {сценарий: {актив: (дни, значения)}}
    выравниваются по дням собственных баров (в датах без бара — NaN/0)."""
    names = list(series)
    alld = np.unique(np.concatenate([np.asarray(series[a][0], np.int64) for a in names]))
    if start_day is not None:
        alld = alld[alld >= start_day]
    if end_day is not None:
        alld = alld[alld <= end_day]
    t, n = len(alld), len(names)

    def place(per_asset: dict, fill: float) -> np.ndarray:
        m = np.full((t, n), fill)
        for j, a in enumerate(names):
            if a not in per_asset:
                continue
            d, v = per_asset[a]
            d = np.asarray(d, np.int64)
            v = np.asarray(v, float)
            pos = np.searchsorted(alld, d)
            ok = (pos < t) & (alld[np.clip(pos, 0, t - 1)] == d)
            m[pos[ok], j] = v[ok]
        return m

    close = place(series, np.nan)
    sc = lambda d, fill: {k: place(v, fill) for k, v in (d or {}).items()}  # noqa: E731
    cf = None if cash_funded is None else np.array([bool(cash_funded.get(a, True)) for a in names])
    return Panel(alld, names, close, sc(cost, 0.0), sc(fin_long, 0.0), sc(fin_short, 0.0), cf,
                 dict(margin_rate or {}), sc(extra, np.nan), dict(groups or {}))


# ============================================================================================== расписание
def period_key(days: np.ndarray, freq: str) -> np.ndarray:
    """Ключ периода: 'M' — календарный месяц, 'W' — неделя ISO (пн–вс)."""
    days = np.asarray(days, np.int64)
    if freq == "W":
        return (days + 3) // 7                         # 1970-01-01 — четверг; неделя с понедельника
    if freq == "M":
        dt = days.astype("datetime64[D]").astype("datetime64[M]").astype(np.int64)
        return dt
    raise ValueError(f"неизвестная частота {freq}")


def decision_indices(days: np.ndarray, freq: str, start: int) -> np.ndarray:
    """Даты решения: последняя дата периода (следующая дата панели — уже в новом периоде), от start−1."""
    k = period_key(days, freq)
    t = np.flatnonzero(k[1:] != k[:-1])                # t: k[t+1] != k[t]
    return t[t >= max(0, start - 1)]


# ============================================================================================== симуляция
@dataclass
class SimResult:
    days: np.ndarray            # (T_eval,)
    gross: np.ndarray           # (R, T_eval) доходность только от цен
    net: np.ndarray             # (R, T_eval) после издержек и финансирования
    cost: np.ndarray            # (R, T_eval) издержки (≥ 0)
    fin: np.ndarray             # (R, T_eval) финансирование (знак: + доход, − расход)
    turnover: np.ndarray        # (R, T_eval) Σ|Δw| в одну сторону
    gross_exp: np.ndarray       # (R, T_eval) Σ|w| после сделок дня
    net_exp: np.ndarray         # (R, T_eval) Σw после сделок дня
    n_decisions: int = 0
    stale_events: int = 0

    def row(self, i: int = 0) -> dict:
        return {k: getattr(self, k)[i] for k in ("gross", "net", "cost", "fin", "turnover", "gross_exp", "net_exp")}


def simulate(panel: Panel, decisions, *, start: int, scenario: str = "base", stale_days: int = 7,
             stale_cost_mult: float = 3.0) -> SimResult:
    """`decisions` — последовательность (t_решения, цели (N,) или (R, N)) по возрастанию t; либо функция
    (panel, t) -> цели, тогда она вызывается в датах `decisions_at` (см. `run`)."""
    T, N = panel.T, panel.N
    dec = list(decisions)
    if not dec:
        raise ValueError("нет дат решения")
    first = np.atleast_2d(np.asarray(dec[0][1], float))
    R = first.shape[0]
    cost_m = panel.cost.get(scenario, panel.cost["base"])
    fl = panel.fin_long.get(scenario, panel.fin_long["base"])
    fs = panel.fin_short.get(scenario, panel.fin_short["base"])
    mrate = float(panel.margin_rate.get(scenario, panel.margin_rate.get("base", 0.0)))
    cf = panel.cash_funded.astype(float)
    ret, avail, days = panel.ret, panel.avail, panel.days
    n_eval = T - start
    out = {k: np.zeros((R, n_eval)) for k in ("gross", "net", "cost", "fin", "turnover", "gross_exp", "net_exp")}
    W = np.zeros((R, N))
    P = np.zeros((R, N))
    pend = np.zeros(N, bool)
    last_seen = np.full(N, -1, np.int64)
    if start > 0:
        last_seen = last_own_index(avail[:start])[-1].copy()
    di = 0
    while di < len(dec) and dec[di][0] < start - 1:
        di += 1                                        # решения до начала оценки не исполняются
    if di < len(dec) and dec[di][0] == start - 1:
        P[:] = np.atleast_2d(dec[di][1])
        pend[:] = True
        di += 1
    stale = 0
    for t in range(start, T):
        j = t - start
        r = ret[t]
        g = W @ r
        pos = np.clip(W, 0, None)
        neg = np.clip(-W, 0, None)
        f = pos @ fl[t] + neg @ fs[t]
        if mrate and t > 0:
            excess = np.clip(pos @ cf - 1.0, 0, None)
            f = f - excess * mrate * float(days[t] - days[t - 1]) / 365.0
        grow = 1.0 + g + f
        W = W * (1.0 + r) / np.where(np.abs(grow) > 1e-12, grow, 1.0)[:, None]
        av = avail[t]
        last_seen[av] = t
        c = np.zeros(R)
        to = np.zeros(R)
        gone = (last_seen >= 0) & (days[t] - days[np.clip(last_seen, 0, None)] > stale_days)
        pend[gone] = False                             # заявка по активу без баров не исполняется позже
        st_mask = gone & np.any(W != 0, axis=0)
        if st_mask.any():
            cols = np.flatnonzero(st_mask)
            cl = cost_m[last_seen[cols], cols] * stale_cost_mult
            dw = np.abs(W[:, cols])
            c += dw @ cl
            to += dw.sum(axis=1)
            W[:, cols] = 0.0
            stale += int(len(cols))
        ex = pend & av
        if ex.any():
            cols = np.flatnonzero(ex)
            dw = np.abs(P[:, cols] - W[:, cols])
            c += dw @ cost_m[t, cols]
            to += dw.sum(axis=1)
            W[:, cols] = P[:, cols]
            pend[cols] = False
        if di < len(dec) and dec[di][0] == t:
            P = np.broadcast_to(np.atleast_2d(np.asarray(dec[di][1], float)), (R, N)).copy()
            pend[:] = True
            di += 1
        out["gross"][:, j] = g
        out["fin"][:, j] = f
        out["cost"][:, j] = c
        out["net"][:, j] = g + f - c
        out["turnover"][:, j] = to
        out["gross_exp"][:, j] = np.abs(W).sum(axis=1)
        out["net_exp"][:, j] = W.sum(axis=1)
    return SimResult(days[start:].copy(), **out, n_decisions=len(dec), stale_events=stale)


def run(panel: Panel, target_fn, freq: str, start: int, *, scenario: str = "base", **kw) -> tuple[SimResult, list]:
    """Решения в даты периода `freq` (начиная со start−1): target_fn(panel, t) обязана читать только строки ≤ t.
    Ради скорости срез панели не создаётся на каждую дату; соблюдение проверяет тест префикса: результат на
    обрезанной панели совпадает с началом результата на полной."""
    ts = decision_indices(panel.days, freq, start)
    dec = [(int(t), target_fn(panel, int(t))) for t in ts]
    if not dec:
        raise ValueError("нет дат решения в окне")
    return simulate(panel, dec, start=start, scenario=scenario, **kw), dec


def check_no_lookahead(panel: Panel, target_fn, freq: str, start: int, *, n_sample: int = 12, seed: int = 0,
                       atol: float = 1e-12) -> dict:
    """Проверка решений: цели в дату t, посчитанные на панели, ОБРЕЗАННОЙ сразу после t, совпадают с целями на
    полной панели. Правило, читающее хоть одну строку после t, даёт расхождение."""
    ts = decision_indices(panel.days, freq, start)
    if len(ts) == 0:
        return {"ok": False, "checked": 0, "mismatches": 0, "note": "нет дат решения"}
    rng = np.random.default_rng(seed)
    pick = np.unique(np.r_[ts[:2], ts[-2:], rng.choice(ts, min(n_sample, len(ts)), replace=False)])
    bad = []
    for t in pick:
        a = np.asarray(target_fn(panel, int(t)), float)
        b = np.asarray(target_fn(panel.slice(0, int(t) + 1), int(t)), float)
        if a.shape != b.shape or not np.allclose(a, b, atol=atol, rtol=0, equal_nan=True):
            bad.append(_iso_day(panel.days[t]))
    return {"ok": not bad, "checked": int(len(pick)), "mismatches": len(bad), "examples": bad[:5]}


# ============================================================================================== метрики
def month_keys(days: np.ndarray) -> np.ndarray:
    return np.asarray(days, np.int64).astype("datetime64[D]").astype("datetime64[M]").astype(np.int64)


def monthly(days: np.ndarray, x: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Сложные месячные доходности (ключ месяца, доходность)."""
    k = month_keys(days)
    uk, inv = np.unique(k, return_inverse=True)
    lg = np.log1p(np.asarray(x, float))
    s = np.zeros(len(uk))
    np.add.at(s, inv, lg)
    return uk, np.expm1(s)


def _ann_factor(days: np.ndarray) -> float:
    span = (int(days[-1]) - int(days[0]) + 1) / 365.25
    return len(days) / span if span > 0 else 252.0


def max_drawdown(x: np.ndarray) -> float:
    eq = np.cumprod(1.0 + np.asarray(x, float))
    peak = np.maximum.accumulate(np.r_[1.0, eq])[1:]
    return float(np.min(eq / peak - 1.0)) if len(eq) else 0.0


def sharpe_m(m: np.ndarray) -> float | None:
    m = np.asarray(m, float)
    if len(m) < 3 or m.std(ddof=1) == 0:
        return None
    return float(m.mean() / m.std(ddof=1) * math.sqrt(12))


def boot_ci(m: np.ndarray, *, reps: int = 2000, seed: int = 7, mean_block: float = 3.0, level: float = 0.95) -> dict:
    """Стационарный блочный бутстреп месячных доходностей: ДИ годового среднего (×12) и Sharpe (×√12)."""
    m = np.asarray(m, float)
    if len(m) < 12:
        return {"mean_ci": None, "sharpe_ci": None, "note": "меньше 12 месяцев"}
    idx = stationary_bootstrap(m, reps, seed, mean_block)
    sims = m[idx]
    mu = sims.mean(axis=1) * 12
    sd = sims.std(axis=1, ddof=1)
    sh = np.where(sd > 0, sims.mean(axis=1) / np.where(sd > 0, sd, 1) * math.sqrt(12), np.nan)
    a = (1 - level) / 2
    q = lambda v: [round(float(np.nanquantile(v, a)), 4), round(float(np.nanquantile(v, 1 - a)), 4)]  # noqa: E731
    return {"mean_ci": q(mu), "sharpe_ci": q(sh), "p_mean_le_0": round(float(np.mean(mu <= 0)), 4),
            "reps": reps, "mean_block_months": mean_block}


def metrics(days: np.ndarray, net: np.ndarray, *, gross=None, cost=None, fin=None, turnover=None, gross_exp=None,
            net_exp=None, n_rebalances: int | None = None, boot: dict | None = None) -> dict:
    """Метрики дневного ряда за окно (все — после издержек, если передан чистый ряд)."""
    days = np.asarray(days)
    x = np.asarray(net, float)
    if len(x) < 2:
        return {"days": int(len(x))}
    ann = _ann_factor(days)
    yrs = len(x) / ann
    sd = x.std(ddof=1)
    dn = math.sqrt(np.mean(np.minimum(x, 0) ** 2))
    mk, m = monthly(days, x)
    pos, negs = m[m > 0].sum(), -m[m < 0].sum()
    out = {
        "first": _iso_day(days[0]), "last": _iso_day(days[-1]), "days": int(len(x)), "years": round(yrs, 2),
        "months": int(len(m)), "n_rebalances": n_rebalances,
        "ann_return": round(float(np.expm1(np.log1p(x).sum() / yrs)), 5),
        "ann_mean": round(float(x.mean() * ann), 5), "ann_vol": round(float(sd * math.sqrt(ann)), 5),
        "sharpe_daily": round(float(x.mean() / sd * math.sqrt(ann)), 4) if sd > 0 else None,
        "sortino": round(float(x.mean() * ann / (dn * math.sqrt(ann))), 4) if dn > 0 else None,
        "sharpe": _r4(sharpe_m(m)), "max_dd": round(max_drawdown(x), 5),
        "pf_monthly": round(float(pos / negs), 4) if negs > 0 else None,
        "hit_monthly": round(float(np.mean(m > 0)), 4), "total_return": round(float(np.expm1(np.log1p(x).sum())), 5),
    }
    if gross is not None:
        g = np.asarray(gross, float)
        _, gm = monthly(days, g)
        out["gross_ann_return"] = round(float(np.expm1(np.log1p(g).sum() / yrs)), 5)
        out["gross_sharpe"] = _r4(sharpe_m(gm))
    if cost is not None:
        out["cost_annual"] = round(float(np.sum(cost) / yrs), 5)
    if fin is not None:
        out["fin_annual"] = round(float(np.sum(fin) / yrs), 5)
    if turnover is not None:
        out["turnover_annual"] = round(float(np.sum(turnover) / yrs), 4)
    if gross_exp is not None:
        out["avg_gross_exposure"] = round(float(np.mean(gross_exp)), 4)
    if net_exp is not None:
        out["avg_net_exposure"] = round(float(np.mean(net_exp)), 4)
    if boot is not None:
        out["bootstrap"] = boot_ci(m, **boot)
    return out


def _r4(v):
    return None if v is None else round(float(v), 4)


def _iso_day(d) -> str:
    return time.strftime("%Y-%m-%d", time.gmtime(int(d) * DAY))


def window(days: np.ndarray, d0: int | None, d1: int | None) -> np.ndarray:
    """Маска дат в [d0, d1)."""
    m = np.ones(len(days), bool)
    if d0 is not None:
        m &= days >= d0
    if d1 is not None:
        m &= days < d1
    return m


def split_day(d_start: int, d_end: int, share: float = 0.70) -> int:
    """Начало месяца, в который попадает start + share × (end − start)."""
    x = int(d_start + share * (d_end - d_start))
    return int(np.datetime64(np.datetime64(x, "D"), "M").astype("datetime64[D]").astype(np.int64))


def write_series(path, days: np.ndarray, gross: np.ndarray, net: np.ndarray, turnover: np.ndarray) -> None:
    with open(path, "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["date", "gross_ret", "net_ret", "turnover"])
        for d, g, n, t in zip(days, gross, net, turnover):
            w.writerow([_iso_day(d), f"{g:.10g}", f"{n:.10g}", f"{t:.10g}"])


# ============================================================================================== контроли
def random_topk(held: list, elig: list, k: int, reps: int, seed: int, n_assets: int) -> list:
    """Случайные портфели «k из допущенных» с тем же числом позиций и замен, что у стратегии.

    held[i] — индексы активов стратегии в i-ю ребалансировку (их число j_i ≤ k, вес 1/k каждому);
    elig[i] — допущенные в эту дату. В каждом повторе: из прежних случайных позиций, ещё допущенных, остаются
    max(0, j_i − m_i), где m_i — число новых активов у стратегии; недостающие — случайно из допущенных.
    Возвращает список (R, N) целей по ребалансировкам."""
    rng = np.random.default_rng(seed)
    out = []
    prev = [np.array([], int) for _ in range(reps)]
    prev_s = set()
    for i, (h, e) in enumerate(zip(held, elig)):
        h = np.asarray(h, int)
        e = np.asarray(e, int)
        j = len(h)
        m = j if i == 0 else len(set(h.tolist()) - prev_s)
        W = np.zeros((reps, n_assets))
        for r in range(reps):
            keep = np.intersect1d(prev[r], e)
            n_keep = min(len(keep), max(0, j - m))
            ret = rng.choice(keep, n_keep, replace=False) if n_keep else np.array([], int)
            pool = np.setdiff1d(e, ret)
            n_add = min(len(pool), j - n_keep)
            add = rng.choice(pool, n_add, replace=False) if n_add > 0 else np.array([], int)
            cur = np.concatenate([ret, add]).astype(int)
            W[r, cur] = 1.0 / k
            prev[r] = cur
        prev_s = set(h.tolist())
        out.append(W)
    return out


def random_long_short(longs: list, shorts: list, elig: list, k: int, reps: int, seed: int, n_assets: int) -> list:
    """То же для лонг/шорт: случайные стороны не пересекаются; вес +1/k и −1/k."""
    rng = np.random.default_rng(seed)
    out = []
    pl = [np.array([], int) for _ in range(reps)]
    ps = [np.array([], int) for _ in range(reps)]
    prev_l, prev_s = set(), set()
    for i, (hl, hs, e) in enumerate(zip(longs, shorts, elig)):
        hl, hs, e = np.asarray(hl, int), np.asarray(hs, int), np.asarray(e, int)
        ml = len(hl) if i == 0 else len(set(hl.tolist()) - prev_l)
        ms = len(hs) if i == 0 else len(set(hs.tolist()) - prev_s)
        W = np.zeros((reps, n_assets))
        for r in range(reps):
            sides = []
            used = np.array([], int)
            for prev, j, m in ((pl, len(hl), ml), (ps, len(hs), ms)):
                keep = np.setdiff1d(np.intersect1d(prev[r], e), used)
                n_keep = min(len(keep), max(0, j - m))
                ret = rng.choice(keep, n_keep, replace=False) if n_keep else np.array([], int)
                pool = np.setdiff1d(np.setdiff1d(e, ret), used)
                n_add = min(len(pool), j - n_keep)
                add = rng.choice(pool, n_add, replace=False) if n_add > 0 else np.array([], int)
                cur = np.concatenate([ret, add]).astype(int)
                used = np.concatenate([used, cur])
                sides.append(cur)
            W[r, sides[0]] = 1.0 / k
            W[r, sides[1]] = -1.0 / k
            pl[r], ps[r] = sides
        prev_l, prev_s = set(hl.tolist()), set(hs.tolist())
        out.append(W)
    return out


def sign_chain_params(states: np.ndarray) -> dict:
    """Частота смены знака и доля лонгов по матрице состояний стратегии (решения × активы; 0 — нет позиции)."""
    s = np.sign(np.asarray(states, float))
    a, b = s[:-1], s[1:]
    both = (a != 0) & (b != 0)
    p_flip = float(np.mean(a[both] != b[both])) if both.any() else 0.0
    nz = s[s != 0]
    q = float(np.mean(nz > 0)) if nz.size else 0.5
    return {"p_flip": p_flip, "q_long": q}


def random_signs(mags: np.ndarray, params: dict, reps: int, seed: int) -> np.ndarray:
    """Случайные знаки по цепи Маркова (на актив): P(+→−) = p/(2q), P(−→+) = p/(2(1−q)) — стационарная доля
    лонгов q и средняя частота смены знака p как у стратегии. mags — (D, N) модули весов стратегии.
    Возвращает (D, R, N) знаковых весов."""
    rng = np.random.default_rng(seed)
    mags = np.asarray(mags, float)
    d, n = mags.shape
    p, q = params["p_flip"], min(max(params["q_long"], 1e-6), 1 - 1e-6)
    a = min(1.0, p / (2 * q))
    b = min(1.0, p / (2 * (1 - q)))
    st = np.where(rng.random((reps, n)) < q, 1.0, -1.0)
    out = np.zeros((d, reps, n))
    for i in range(d):
        if i:
            u = rng.random((reps, n))
            flip = np.where(st > 0, u < a, u < b)
            st = np.where(flip, -st, st)
        out[i] = st * mags[i][None, :]
    return out
