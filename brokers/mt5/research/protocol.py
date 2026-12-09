"""Протокол исследования семейства правил на истории MT5.

Порядок (для каждой пары «семейство × таймфрейм», параметры общие для всех инструментов вселенной):

1. Данные: закрытые бары из личного хранилища (UTC; бары с неуверенным часовым поясом исключены).
2. Разбиение по календарю: разработка = первые 70 % общего периода, финальная проверка (OOS) = последние
   30 %. Дата границы фиксируется в исследовании. Если OOS-период этих инструментов уже использовался этим
   же семейством на этом таймфрейме (журнал периодов реестра) — новая гипотеза не создаётся (`oos_reused`).
3. In-sample: вся сетка параметров на отрезке разработки (базовые издержки), запись в реестр.
4. Walk-forward внутри разработки: 5 последовательных блоков, обучение на блоках 0..j−1 (расширяющееся
   окно), проверка на блоке j; выбор параметров на обучении по t-статистике чистого R (≥ 30 сделок); сделки
   обучения, выходящие за границу проверки, отбрасываются (purge).
5. Стабильность параметров: доля «соседей» выбранной точки сетки (отличие в одном параметре) с
   положительным ожиданием.
6. Допуск к OOS (Quant Researcher): ожидание in-sample > 0, ожидание walk-forward > 0 при ≥ 30 сделках,
   стабильность ≥ 0.5. Иначе — `insufficient_is` с причиной; OOS НЕ трогается.
7. OOS — один раз на гипотезу (реестр запрещает повтор): сделки, бутстреп-интервалы, p-значение; после всех
   OOS пакета — поправка Holm внутри пакета и Бонферрони по глобальному числу OOS-проверок реестра.
8. Skeptic: случайный вход с теми же выходами (контроль), стресс издержек, режимы рынка, концентрация по
   инструментам, годы, деградация IS→OOS.
9. Risk Manager: профили капитала и реальные лимиты владельца (исполнимость: мин. лот, номинал, маржа).
10. Статус: `confirmed_oos` только без блокирующих замечаний; иначе `not_confirmed`/`insufficient_sample`.
    Право торговли (`trading_permission`) не выдаётся — только владелец.

Методология mt5-2 (директива QUANT INTELLIGENCE, 2026-12-08):
* глобальная поправка Бонферрони по ВСЕМ OOS-проверкам реестра стала БЛОКИРУЮЩЕЙ для `confirmed_oos`
  (раньше — предупреждение);
* независимость OOS: окно, уже открытое ДРУГИМИ семействами/таймфреймами на тех же инструментах, помечается
  `shared_holdout` (не «нетронутая» выборка); независимая финальная проверка — только проспективная (forward);
* к каждому исследованию добавлены CSCV/PBO и N_eff по недельным результатам сетки, CPCV (purge + embargo) на
  отрезке разработки, DSR результата OOS (при полном числе испытаний реестра и при N_eff исследования);
  это ИНФОРМАЦИЯ и предупреждения, а не замена существующих блокирующих проверок;
* случайный контроль согласован по доле лонгов каждого инструмента, подвыборка сделок — случайная;
* наборы данных — с sha256 рядов, конфигурация — с коммитом git.
"""
from __future__ import annotations

import calendar
import hashlib
import json
import math
import time
from pathlib import Path

import numpy as np

from brokers.mt5.research import families as FAM
from brokers.mt5.research import features as F
from brokers.mt5.research import portfolio as P
from brokers.mt5.research.costs import BASE, FX, STRESS, SymbolCosts
from brokers.mt5.research.pipeline import Journal
from brokers.mt5.research.simulator import simulate, simulate_pair
from strategy_lab import overfit as O
from strategy_lab import stats as st
from strategy_lab.montecarlo import mc_summary

SERVER = "MetaQuotes-Demo"
SOURCE = f"mt5:{SERVER}"
MARKET = "mt5_cfd"
METHODOLOGY = "mt5-2"
UNIVERSE = ("EURUSD", "GBPUSD", "USDJPY", "USDCHF", "AUDUSD", "USDCAD", "NZDUSD", "EURJPY", "GBPJPY", "EURGBP",
            "XAUUSD", "XAGUSD", "XPTUSD", "XPDUSD")
#: внутридневные M15/M30 добавлены 2026-12-08 (директива владельца): те же критерии, независимая финальная выборка
#: каждого таймфрейма; поправка Holm на все гипотезы прогона (больше гипотез — строже порог)
TFS = ("15m", "30m", "1h", "4h", "1d")
INTRADAY_TFS = ("15m", "30m", "1h")
DEV_SHARE = 0.70
WF_BLOCKS = 5
MIN_TRADES = st.MIN_TRADES
ALPHA = 0.05
RANDOM_REPS = 100
_SRC = Path(__file__).resolve().parent


def code_hash() -> str:
    h = hashlib.sha256()
    for f in ("families.py", "simulator.py", "costs.py", "features.py", "protocol.py", "intraday.py"):
        h.update((_SRC / f).read_bytes())
    return h.hexdigest()[:16]


def _r(trades) -> np.ndarray:
    return np.array([t.r if hasattr(t, "r") else t["r"] for t in trades], float)


def _summ(trades, seed=19) -> dict:
    return st.summarize(_r(trades), seed=seed, n_boot=1000)


def _tstat(rs: np.ndarray) -> float:
    if len(rs) < MIN_TRADES or rs.std(ddof=1) == 0:
        return -math.inf
    return float(rs.mean() / rs.std(ddof=1) * math.sqrt(len(rs)))


def _month_floor(t: int) -> int:
    g = time.gmtime(t)
    return calendar.timegm((g.tm_year, g.tm_mon, 1, 0, 0, 0))


class Data:
    """Бары и издержки вселенной на одном таймфрейме."""

    def __init__(self, hist, tf: str, symbols, *, fx: FX | None = None, now_s: int | None = None):
        self.tf = tf
        self.bars: dict[str, F.Bars] = {}
        self.specs: dict[str, dict] = {}
        self.excluded: dict[str, str] = {}
        self.fx = fx or FX.from_history(hist)
        for s in symbols:
            spec = hist.spec(s)
            if spec is None:
                self.excluded[s] = "нет спецификации в хранилище"
                continue
            if not spec.get("tradable"):
                self.excluded[s] = f"торговля на сервере выключена ({spec.get('trade_mode_label')})"
                continue
            rows = [r for r in hist.bars(s, tf) if not r.get("tz_uncertain")]
            if len(rows) < F.WARMUP + 500:
                self.excluded[s] = f"мало баров ({len(rows)})"
                continue
            self.bars[s] = F.from_rows(s, tf, rows)
            self.specs[s] = spec
        for s in list(self.bars):
            if not self.costs(s).convertible():
                self.excluded[s] = f"нет курса {self.specs[s].get('currency_profit')}→USD"
                del self.bars[s]
        for b in self.bars.values():          # соседние инструменты (только закрытые бары тех же моментов)
            b.cache["universe"] = self.bars
        if self.bars:
            first = max(int(b.t[F.WARMUP]) for b in self.bars.values())
            last = min(int(b.t[-1]) for b in self.bars.values())
            self.start, self.end = first, last
            self.oos_start = _month_floor(int(first + DEV_SHARE * (last - first)))
        else:
            self.start = self.end = self.oos_start = 0

    def costs(self, s: str, scenario=BASE) -> SymbolCosts:
        return SymbolCosts(self.specs[s], self.bars[s].spread, scenario, fx=self.fx)

    def idx(self, s: str, t_s: int) -> int:
        return int(np.searchsorted(self.bars[s].t, t_s))

    def dataset_meta(self) -> list[dict]:
        return [{"symbol": s, "tf": self.tf, "source": SOURCE, "bars": len(b), "first": int(b.t[0]),
                 "last": int(b.t[-1]), "sha256": data_sha(b)} for s, b in self.bars.items()]


def data_sha(b: F.Bars) -> str:
    """Хеш ряда (время, OHLC, спред) — воспроизводимость: те же данные дают тот же хеш."""
    h = hashlib.sha256()
    for arr in (b.t.astype(np.int64), b.o, b.h, b.l, b.c, b.spread):
        h.update(np.ascontiguousarray(arr).tobytes())
    return h.hexdigest()[:24]


def git_commit() -> str | None:
    import subprocess
    try:
        return subprocess.run(["git", "rev-parse", "HEAD"], cwd=_SRC, capture_output=True, text=True,
                              timeout=10).stdout.strip() or None
    except Exception:
        return None


# ---------------------------------------------------------------------------------------------- прогоны
def run_single(data: Data, fam_name: str, params: dict, *, t0: int, t1: int, scenario=BASE) -> list:
    _, fn = FAM.FAMILIES[fam_name]
    ext = getattr(fn, "ext_simulate", None)
    if ext is not None:
        # пакет intraday cost: стоп задаёт правило (структурный / H4), свой выход — intraday.simulate_ext;
        # у прежних семейств атрибута нет — их путь ниже не меняется
        out = []
        for s, b in data.bars.items():
            out += ext(b, params, data.costs(s, scenario), data.tf, start_i=data.idx(s, t0), end_i=data.idx(s, t1))
        return sorted(out, key=lambda t: (t.entry_t, t.symbol))
    sig_p = {k: v for k, v in params.items() if k not in ("stop_atr", "rr")}
    out = []
    for s, b in data.bars.items():
        lo, sh = fn(b, sig_p)
        out += simulate(b, lo, sh, data.costs(s, scenario), stop_atr=params["stop_atr"], rr=params["rr"],
                        max_bars=FAM.MAX_BARS[data.tf], start_i=data.idx(s, t0), end_i=data.idx(s, t1))
    # mt5-2: канонический порядок (время входа, инструмент) — раньше одновременные сделки шли в порядке списка
    # инструментов, и бутстреп-интервалы зависели от этого порядка
    return sorted(out, key=lambda t: (t.entry_t, t.symbol))


def run_single_legacy_order(data: Data, fam_name: str, params: dict, *, t0: int, t1: int, symbols) -> list:
    """Порядок сделок методологии mt5-1 (для сверки хеша с реестром): по символам в порядке `symbols`,
    затем устойчивая сортировка по времени входа."""
    tr = run_single(data, fam_name, params, t0=t0, t1=t1)
    pos = {s: i for i, s in enumerate(symbols)}
    return sorted(sorted(tr, key=lambda t: pos[t.symbol]), key=lambda t: t.entry_t)


def run_pairs(data: Data, params: dict, *, t0: int, t1: int, scenario=BASE) -> list[dict]:
    out = []
    for a, b in FAM.PAIRS.values():
        if a not in data.bars or b not in data.bars:
            continue
        tr = simulate_pair(data.bars[a], data.bars[b], data.costs(a, scenario), data.costs(b, scenario),
                           n=params["n"], z_in=params["z_in"], max_bars=FAM.PAIR_MAX_BARS.get(data.tf, 60),
                           start_t=t0, end_t=t1, **FAM.PAIR_EXIT)
        for t in tr:
            t["symbol"] = f"{a}/{b}"
            t["mae_usd"] = max(0.0, -t["pnl_usd"])
        out += tr
    return sorted(out, key=lambda t: (t["entry_t"], t["symbol"]))


def run(data: Data, fam_name: str, params: dict, *, t0: int, t1: int, scenario=BASE) -> list:
    if fam_name == FAM.PAIR_FAMILY.name:
        return run_pairs(data, params, t0=t0, t1=t1, scenario=scenario)
    return run_single(data, fam_name, params, t0=t0, t1=t1, scenario=scenario)


def _et(t):
    return t.entry_t if hasattr(t, "entry_t") else t["entry_t"]


def _xt(t):
    return t.exit_t if hasattr(t, "exit_t") else t["exit_t"]


def _sym(t):
    return t.symbol if hasattr(t, "symbol") else t["symbol"]


def tf_allowed(f, tf: str) -> bool:
    """На каких таймфреймах исследуется семейство: явный список `tfs`, иначе внутридневные / основные / пары."""
    if f.tfs:
        return tf in f.tfs
    if f.pair:
        return tf in ("1h", "4h", "1d")
    if f.intraday_only:
        return tf in INTRADAY_TFS
    return tf in TFS


def _family(fam_name: str):
    return FAM.PAIR_FAMILY if fam_name == FAM.PAIR_FAMILY.name else FAM.FAMILIES[fam_name][0]


def neighbours(grid: list[dict], p: dict) -> list[dict]:
    out = []
    for g in grid:
        diff = [k for k in p if g.get(k) != p[k]]
        if len(diff) == 1:
            out.append(g)
    return out


# ---------------------------------------------------------------------------------------------- контроль
def random_control(data: Data, params: dict, oos_trades, *, t0: int, t1: int, reps: int = RANDOM_REPS,
                   seed: int = 101, fam_name: str | None = None) -> dict:
    """Случайные входы (те же инструменты, то же число сделок, те же выходы, случайная сторона)."""
    rng = np.random.default_rng(seed)
    ext_fn = FAM.FAMILIES[fam_name][1] if fam_name in FAM.FAMILIES else None
    if ext_fn is not None and getattr(ext_fn, "ext_simulate", None) is not None:
        return _random_control_ext(data, ext_fn, params, oos_trades, t0=t0, t1=t1, reps=reps, seed=seed)
    per_sym: dict[str, int] = {}
    longs: dict[str, int] = {}
    for t in oos_trades:
        per_sym[_sym(t)] = per_sym.get(_sym(t), 0) + 1
        longs[_sym(t)] = longs.get(_sym(t), 0) + (1 if (t.side if hasattr(t, "side") else t.get("side", 1)) > 0 else 0)
    means = []
    for _ in range(reps):
        rs = []
        for s, k in per_sym.items():
            b = data.bars[s]
            a, z = data.idx(s, t0), data.idx(s, t1) - 1
            ok = np.flatnonzero(F.valid(b)[a:z]) + a
            if len(ok) == 0:
                continue
            pick = rng.choice(ok, size=min(len(ok), k * 3), replace=False)
            side = rng.random(len(pick)) < longs.get(s, 0) / k          # та же доля лонгов, что у правила
            lo = np.zeros(len(b), bool)
            sh = np.zeros(len(b), bool)
            lo[pick[side]] = True
            sh[pick[~side]] = True
            tr = simulate(b, lo, sh, data.costs(s), stop_atr=params["stop_atr"], rr=params["rr"],
                          max_bars=FAM.MAX_BARS[data.tf], start_i=a, end_i=z + 1)
            if len(tr) > k:                                             # случайная подвыборка, а не первые k
                tr = [tr[i] for i in sorted(rng.choice(len(tr), size=k, replace=False))]
            rs += [x.r for x in tr]
        if rs:
            means.append(float(np.mean(rs)))
    m = np.array(means)
    return {"reps": len(m), "seed": seed, "matched": "инструмент, число сделок, доля лонгов, выходы",
            "p50": float(np.median(m)) if len(m) else None, "p95": float(np.quantile(m, 0.95)) if len(m) else None}


def _random_control_ext(data: Data, fn, params: dict, oos_trades, *, t0: int, t1: int, reps: int, seed: int) -> dict:
    """Случайный контроль семейств пакета intraday cost (intraday.random_trades): те же инструменты, число сделок,
    доля лонгов, ликвидные часы, распределение стопа в ATR, цель, политика выхода и фильтр издержек."""
    from brokers.mt5.research import intraday as IC
    rng = np.random.default_rng(seed)
    per_sym: dict[str, int] = {}
    longs: dict[str, int] = {}
    for t in oos_trades:
        per_sym[_sym(t)] = per_sym.get(_sym(t), 0) + 1
        longs[_sym(t)] = longs.get(_sym(t), 0) + (1 if t.side > 0 else 0)
    means = []
    for _ in range(reps):
        rs = []
        for s, k in per_sym.items():
            b = data.bars[s]
            tr = IC.random_trades(fn, b, params, data.costs(s), data.tf, rng, start_i=data.idx(s, t0),
                                  end_i=data.idx(s, t1), k=k, long_share=longs.get(s, 0) / k)
            if len(tr) > k:
                tr = [tr[i] for i in sorted(rng.choice(len(tr), size=k, replace=False))]
            rs += [x.r for x in tr]
        if rs:
            means.append(float(np.mean(rs)))
    m = np.array(means)
    return {"reps": len(m), "seed": seed, "matched": "инструмент, число сделок, доля лонгов, часы, стоп в ATR, выходы",
            "p50": float(np.median(m)) if len(m) else None, "p95": float(np.quantile(m, 0.95)) if len(m) else None}


def regimes(data: Data, trades) -> dict:
    """Ожидание R по режиму на момент выполнения условия: направленный/боковой (ER(50) ≥ 0.3) и высокая/низкая
    волатильность (ATR выше/ниже своей медианы за предыдущие 500 баров)."""
    out: dict[str, list] = {}
    for t in trades:
        s = _sym(t)
        if "/" in s:
            continue
        b = data.bars[s]
        i = int(np.searchsorted(b.t, _et(t))) - 1
        er = F.efficiency(b, 50)[i]
        a = F.atr(b)
        med = np.nanmedian(a[max(0, i - 500):i]) if i > 20 else np.nan
        k1 = "trend" if er >= 0.3 else "range"
        k2 = "high_vol" if a[i] >= med else "low_vol"
        for k in (k1, k2):
            out.setdefault(k, []).append(t.r)
    return {k: {"trades": len(v), "expectancy_r": round(float(np.mean(v)), 4)} for k, v in out.items()}


def by_year(trades) -> dict:
    out: dict[int, list] = {}
    for t in trades:
        out.setdefault(time.gmtime(_et(t)).tm_year, []).append(_r([t])[0])
    return {y: {"trades": len(v), "sum_r": round(float(np.sum(v)), 3)} for y, v in sorted(out.items())}


def by_symbol(trades) -> dict:
    out: dict[str, list] = {}
    for t in trades:
        out.setdefault(_sym(t), []).append(_r([t])[0])
    return {s: {"trades": len(v), "sum_r": round(float(np.sum(v)), 3),
                "expectancy_r": round(float(np.mean(v)), 4)} for s, v in sorted(out.items())}


def passive(data: Data, t0: int, t1: int) -> dict:
    """Пассивный эталон: покупка и удержание каждого инструмента на отрезке (изменение bid-цены), без
    плеча; и «вне рынка» = 0."""
    out = {}
    for s, b in data.bars.items():
        a, z = data.idx(s, t0), data.idx(s, t1) - 1
        if z > a:
            out[s] = round(float(b.c[z] / b.o[a] - 1), 4)
    vals = list(out.values())
    return {"buy_and_hold_by_symbol": out, "buy_and_hold_mean": round(float(np.mean(vals)), 4) if vals else None,
            "flat": 0.0}


# ---------------------------------------------------------------------------------------------- исследование
def _trade_dicts(trades) -> list[dict]:
    return [t.to_dict() if hasattr(t, "to_dict") else t for t in trades]


def study(reg, data: Data, fam_name: str, journal: Journal, *, allow_oos: bool = True) -> dict:
    fam = _family(fam_name)
    tf = data.tf
    grid = FAM.combos(fam)
    dev0, dev1, oos0, oos1 = data.start, data.oos_start, data.oos_start, data.end + 1
    split = {"dev": [dev0, dev1], "oos": [oos0, oos1], "dev_share": DEV_SHARE, "wf_blocks": WF_BLOCKS}
    syms = sorted(data.bars)
    sid = reg.create_study(title=f"MT5 {fam_name} {tf}", tf=tf, source=SOURCE, market=MARKET, symbols=syms,
                           split=split, config={"family": fam_name, "grid": grid, "costs": BASE.__dict__,
                                                "max_bars": FAM.MAX_BARS.get(tf), "git_commit": git_commit()},
                           datasets=data.dataset_meta(), code_version=code_hash(), methodology_version=METHODOLOGY)
    res = {"study_id": sid, "family": fam_name, "label": fam.label, "tf": tf, "symbols": syms,
           "excluded": data.excluded, "split_utc": {k: [_iso(v[0]), _iso(v[1])] for k, v in split.items()
                                                    if isinstance(v, list)}}
    journal.add("strategy_lab.strategy_developer", f"{fam_name} {tf}: сетка {len(grid)} сочетаний, "
                f"{len(syms)} инструментов", ref=sid)

    # --- повторное использование OOS
    prior = [u for u in reg.overlaps(source=SOURCE, market=MARKET, symbols=syms, start_ms=oos0 * 1000,
                                     end_ms=oos1 * 1000)
             if u["segment"] == "oos" and (u.get("note") or "").startswith(f"{fam_name}|{tf}")]
    if prior:
        res["decision"] = "oos_reused"
        res["reason"] = "финальный отрезок этого семейства на этом таймфрейме уже использован — повтор запрещён"
        journal.add("market_research.quant_researcher", f"{fam_name} {tf}: OOS уже использован — не проверяется",
                    ref=sid)
        reg.finish_study(sid, res, _sha(res))
        res["_finished"] = True
        return res

    # --- независимость OOS: то же окно на тех же инструментах уже открывали ДРУГИЕ семейства/таймфреймы?
    others = [u for u in reg.overlaps(source=SOURCE, market=MARKET, symbols=syms, start_ms=oos0 * 1000,
                                      end_ms=oos1 * 1000) if u["segment"] == "oos"]
    prior_h = sorted({u["hypothesis_id"] for u in others if u.get("hypothesis_id")})
    res["oos_independence"] = {
        "class": "shared_holdout" if prior_h else "first_use",
        "prior_oos_tests_on_window": len(prior_h),
        "prior_family_tf": sorted({(u.get("note") or "?") for u in others}),
        "note": ("окно уже просмотрено другими проверками — это не нетронутая выборка; поправка на все проверки "
                 "окна обязательна, независимая финальная проверка — только проспективная" if prior_h else
                 "окно на этих инструментах открывается впервые")}

    # --- in-sample сетка
    is_runs = []
    for p in grid:
        tr = run(data, fam_name, p, t0=dev0, t1=dev1)
        s = _summ(tr)
        reg.record_grid(sid, fam_name, FAM.VERSION, p, {k: s[k] for k in ("trades", "expectancy_r", "win_rate",
                                                                            "profit_factor", "p_value")})
        is_runs.append((p, tr, s))
    journal.add("strategy_lab.backtesting_engine", f"{fam_name} {tf}: {len(grid)} прогонов in-sample", ref=sid)
    res["overfit"] = overfit_dev(is_runs, dev0, dev1, tf)

    # --- walk-forward
    edges = np.linspace(dev0, dev1, WF_BLOCKS + 1).astype(int)
    wf_trades, wf_folds = [], []
    for j in range(1, WF_BLOCKS):
        tr0, tr1, te0, te1 = int(edges[0]), int(edges[j]), int(edges[j]), int(edges[j + 1])
        best, best_score = None, -math.inf
        for p, tr, _ in is_runs:
            rs = _r([t for t in tr if tr0 <= _et(t) and _xt(t) <= tr1])
            sc = _tstat(rs)
            if sc > best_score:
                best, best_score = p, sc
        if best is None:
            wf_folds.append({"fold": j, "selected": None, "note": "ни одно сочетание не набрало 30 сделок"})
            continue
        test = [t for p, tr, _ in is_runs if p == best for t in tr if te0 <= _et(t) < te1]
        wf_trades += test
        wf_folds.append({"fold": j, "train": [_iso(tr0), _iso(tr1)], "test": [_iso(te0), _iso(te1)],
                         "selected": best, "test_trades": len(test),
                         "test_expectancy_r": round(float(np.mean(_r(test))), 4) if test else None})
    wf = _summ(wf_trades)

    # --- выбор параметров на всей разработке, стабильность
    ranked = sorted(is_runs, key=lambda x: _tstat(_r(x[1])), reverse=True)
    sel_p, sel_tr, sel_s = ranked[0]
    nb = neighbours(grid, sel_p)
    nb_pos = [s["expectancy_r"] for p, _, s in is_runs if p in nb and s["expectancy_r"] is not None]
    stability = round(float(np.mean(np.array(nb_pos) > 0)), 3) if nb_pos else None
    res.update({"selected_params": sel_p, "in_sample": _brief(sel_s), "walk_forward": {**_brief(wf),
                "folds": wf_folds}, "param_stability": stability,
                "grid_positive_share": round(float(np.mean([(s["expectancy_r"] or -1) > 0 for _, _, s in is_runs])), 3)})

    reasons = []
    if not sel_s["trades"] or sel_s["trades"] < MIN_TRADES:
        reasons.append(f"in-sample {sel_s['trades']} сделок < {MIN_TRADES}")
    if (sel_s["expectancy_r"] or -1) <= 0:
        reasons.append(f"ожидание in-sample {sel_s['expectancy_r']} ≤ 0 после издержек")
    if wf["trades"] < MIN_TRADES:
        reasons.append(f"walk-forward {wf['trades']} сделок < {MIN_TRADES}")
    elif (wf["expectancy_r"] or -1) <= 0:
        reasons.append(f"ожидание walk-forward {wf['expectancy_r']:+.3f} R ≤ 0")
    if stability is not None and stability < 0.5:
        reasons.append(f"стабильность параметров {stability} < 0.5")
    chash = code_hash()
    if reasons:
        hid = reg.register(sid, fam_name, FAM.VERSION, chash, sel_p, selection={"wf": res["walk_forward"]},
                           status="insufficient_is", note="; ".join(reasons))
        res.update({"hypothesis_id": hid, "decision": "rejected_in_sample", "reasons": reasons})
        journal.add("market_research.quant_researcher", f"{fam_name} {tf}: отклонено до OOS — "
                    + "; ".join(reasons), ref=hid)
        reg.finish_study(sid, res, _sha(res))
        res["_finished"] = True
        return res

    if not allow_oos:
        # проверка кода: финальная выборка не открывается, гипотеза не регистрируется
        res.update({"decision": "passed_gate_no_oos", "status": "passed_gate_no_oos"})
        journal.add("market_research.quant_researcher", f"{fam_name} {tf}: прошло допуск; OOS в этом режиме не "
                    "открывается", ref=sid)
        reg.finish_study(sid, res, _sha(res))
        res["_finished"] = True
        return res

    hid = reg.register(sid, fam_name, FAM.VERSION, chash, sel_p, selection={"wf": res["walk_forward"],
                                                                            "stability": stability})
    journal.add("market_research.quant_researcher", f"{fam_name} {tf}: допущено к единственной OOS-проверке",
                ref=hid)
    # --- единственная OOS-проверка
    oos = run(data, fam_name, sel_p, t0=oos0, t1=oos1)
    os_ = _summ(oos)
    tsha = _sha(_trade_dicts(oos))
    reg.record_run(hid, "oos", 19, data.dataset_meta(), {k: os_[k] for k in ("trades", "expectancy_r", "win_rate",
                                                                              "profit_factor", "p_value",
                                                                              "ci_expectancy")}, tsha)
    for s in syms:
        reg.record_usage(source=SOURCE, market=MARKET, symbol=s, tf=tf, segment="oos", start_ms=oos0 * 1000,
                         end_ms=oos1 * 1000, study_id=sid, hypothesis_id=hid, note=f"{fam_name}|{tf}")
        reg.record_usage(source=SOURCE, market=MARKET, symbol=s, tf=tf, segment="dev", start_ms=dev0 * 1000,
                         end_ms=dev1 * 1000, study_id=sid, hypothesis_id=hid, note=f"{fam_name}|{tf}")
    stress = _summ(run(data, fam_name, sel_p, t0=oos0, t1=oos1, scenario=STRESS))
    res.update({"hypothesis_id": hid, "oos": _brief(os_), "oos_stress_costs": _brief(stress),
                "oos_by_symbol": by_symbol(oos), "oos_by_year": by_year(oos), "trades_sha": tsha,
                "passive": passive(data, oos0, oos1)})
    if fam_name != FAM.PAIR_FAMILY.name:
        res["random_control"] = random_control(data, sel_p, oos, t0=oos0, t1=oos1, fam_name=fam_name)
        res["oos_regimes"] = regimes(data, oos)
    res["profiles"] = {}
    for k, prof in P.PROFILES.items():
        m = P.run(_trade_dicts(oos), dict(data.specs), prof)
        eq = m.pop("_equity", None)
        res["profiles"][k] = m
        if k == "standard" and eq is not None and len(eq) >= 30:
            res["monte_carlo"] = mc_summary(np.r_[prof.capital, eq], None, n_paths=1000, seed=23)
    srs = [float(np.mean(_r(tr)) / np.std(_r(tr), ddof=1)) for _, tr, _ in is_runs
           if len(tr) >= MIN_TRADES and np.std(_r(tr), ddof=1) > 0]
    var_sr = float(np.var(srs, ddof=1)) if len(srs) > 1 else 0.0
    tt = reg.total_trials()
    res["overfit"]["dsr_oos_global"] = O.dsr(_r(oos), max(1, tt["total_trials_lower_bound"]), var_sr)
    res["overfit"]["dsr_oos_study_neff"] = O.dsr(_r(oos), max(1.0, res["overfit"].get("n_eff") or 1.0), var_sr)
    res["overfit"]["trials_accounting"] = tt
    res["_oos_r"] = _r(oos).tolist()
    journal.add("strategy_lab.backtesting_engine", f"{fam_name} {tf}: OOS {os_['trades']} сделок, "
                f"ожидание {os_['expectancy_r']}", ref=hid)
    return res


def overfit_dev(is_runs, dev0: int, dev1: int, tf: str) -> dict:
    """CSCV/PBO и N_eff по недельным суммам R точек сетки; CPCV выбора параметров (purge, embargo)."""
    try:
        wk = O.weekly_matrix([(np.array([_xt(t) for t in tr], np.int64), _r(tr)) for _, tr, _ in is_runs],
                             dev0, dev1)
        pbo = O.cscv_pbo(wk, s=10)
        neff = O.n_effective(wk)
        cfgs = [{"params": p, "entry_t": np.array([_et(t) for t in tr], np.int64),
                 "exit_t": np.array([_xt(t) for t in tr], np.int64), "r": _r(tr)} for p, tr, _ in is_runs]
        cp = O.cpcv_select(cfgs, 6, 2, embargo_s=FAM.MAX_BARS.get(tf, 20) * FAM.TF_SECONDS.get(tf, 3600),
                           min_trades=MIN_TRADES, t0=dev0, t1=dev1)
        return {"cscv": pbo, "n_configs": len(is_runs), "n_eff": round(neff, 2),
                "cpcv": {k: cp[k] for k in ("n_groups", "k", "splits", "paths", "embargo_s",
                                            "share_paths_positive", "median_path_expectancy")},
                "advisory": "информация и предупреждения; блокирующие правила — в skeptic()"}
    except Exception as e:                                     # метод не должен ломать исследование
        return {"error": str(e)[:200]}


def _brief(s: dict) -> dict:
    keys = ("trades", "sample", "win_rate", "expectancy_r", "median_r", "sum_r", "profit_factor", "max_drawdown_r",
            "ci_expectancy", "ci_win_rate", "p_value")
    return {k: (round(v, 5) if isinstance(v, float) else v) for k, v in s.items() if k in keys}


def _sha(obj) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True, default=str).encode()).hexdigest()


def _iso(t) -> str:
    return time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime(int(t)))


# ---------------------------------------------------------------------------------------------- Skeptic и итог
def skeptic(res: dict, p_holm: float | None, p_global: float | None) -> list[dict]:
    flags = []

    def f(code, sev, detail):
        flags.append({"code": code, "severity": sev, "detail": detail})

    o = res["oos"]
    n = o.get("trades") or 0
    if n < MIN_TRADES:
        f("insufficient_sample", "block", f"{n} сделок OOS < {MIN_TRADES}")
    e = o.get("expectancy_r")
    if e is None or e <= 0:
        f("negative_expectancy", "block", f"среднее чистое R OOS = {e}")
    pf = o.get("profit_factor")
    if isinstance(pf, (int, float)) and pf < 1.1:
        f("weak_profit_factor", "block", f"PF OOS {pf:.2f} < 1.10")
    if p_holm is None or p_holm >= ALPHA:
        f("not_significant", "block", f"p (Holm внутри пакета) = {p_holm}")
    if p_global is not None and p_global >= ALPHA:
        # mt5-2: блокирующее — глобальная поправка учитывается при допуске, а не только как предупреждение
        f("not_significant_global", "block", f"p (Бонферрони по всем OOS реестра) = {p_global:.3f}")
    ov = res.get("overfit") or {}
    pbo = (ov.get("cscv") or {}).get("pbo")
    if pbo is not None and pbo > 0.5:
        f("selection_overfit", "warn", f"PBO (CSCV) = {pbo:.2f} > 0.5 — выбор по сетке скорее переобучен")
    dg = (ov.get("dsr_oos_global") or {}).get("dsr")
    if dg is not None and dg < 0.95:
        f("deflated_sharpe_low", "warn", f"DSR при {ov['dsr_oos_global']['n_trials']} испытаниях = {dg:.2f} < 0.95")
    ind = res.get("oos_independence") or {}
    if ind.get("class") == "shared_holdout":
        f("shared_holdout", "warn", f"окно OOS уже использовано {ind.get('prior_oos_tests_on_window')} проверками "
          "других семейств/таймфреймов — не нетронутая выборка")
    rc = res.get("random_control")
    if rc and rc.get("p95") is not None and (e or -9) <= rc["p95"]:
        f("not_better_than_random", "block", f"ожидание {e} ≤ 95-й перцентиль случайного входа {rc['p95']:.3f}")
    s = res.get("oos_stress_costs", {})
    if (s.get("expectancy_r") or -1) <= 0:
        f("cost_fragile", "warn", f"при стресс-издержках ожидание {s.get('expectancy_r')}")
    ie = res["in_sample"].get("expectancy_r")
    if ie and e is not None and ie > 0 and 0 < e < 0.5 * ie:
        f("degradation", "warn", f"in-sample {ie:+.3f} R → OOS {e:+.3f} R")
    sy = res.get("oos_by_symbol", {})
    pos = {k: v["sum_r"] for k, v in sy.items() if v["sum_r"] > 0}
    if pos and max(pos.values()) > 0.7 * sum(pos.values()) and len(sy) > 1:
        f("concentration", "warn", f"{max(pos, key=pos.get)} даёт > 70 % положительного результата")
    yrs = res.get("oos_by_year", {})
    if yrs and np.mean([v["sum_r"] > 0 for v in yrs.values()]) < 0.5:
        f("unstable_years", "warn", "менее половины лет OOS положительны")
    rg = res.get("oos_regimes", {})
    if rg and sum(1 for v in rg.values() if v["expectancy_r"] > 0) <= 1:
        f("regime_dependent", "warn", "положительное ожидание только в одном режиме")
    oc = res.get("profiles", {}).get("owner_caps", {})
    if oc.get("offered") and (oc.get("executable_share") or 0) < 0.5:
        f("not_executable_under_owner_caps", "warn",
          f"при лимитах владельца исполнима доля {oc.get('executable_share')} сделок "
          f"(мин. лот/номинал $1000): {oc.get('skipped')}")
    return flags


def finalize(reg, results: list[dict], journal: Journal) -> list[dict]:
    """Поправка на множественные проверки по пакету, Skeptic, статусы, Risk/Portfolio/Performance/Director."""
    tested = [r for r in results if r.get("oos")]
    holm = st.holm([r["oos"].get("p_value") for r in tested])
    fam_size = reg.global_family_size()
    for r, ph in zip(tested, holm):
        pg = st.bonferroni_global(r["oos"].get("p_value"), fam_size)
        flags = skeptic(r, ph, pg)
        blocks = [x for x in flags if x["severity"] == "block"]
        status = ("insufficient_sample" if any(x["code"] == "insufficient_sample" for x in blocks)
                  else "not_confirmed" if blocks else "confirmed_oos")
        r.update({"p_holm": ph, "p_global": pg, "global_family_size": fam_size, "skeptic": flags,
                  "status": status, "decision": status})
        reg.set_status(r["hypothesis_id"], status, note="; ".join(x["detail"] for x in blocks) or "подтверждено OOS")
        journal.add("strategy_lab.skeptic", f"{r['family']} {r['tf']}: {status}"
                    + (f" — {blocks[0]['detail']}" if blocks else ""), ref=r["hypothesis_id"])
        oc = r["profiles"].get("owner_caps", {})
        journal.add("risk.risk_manager", f"{r['family']} {r['tf']}: при лимитах владельца исполнимо "
                    f"{oc.get('trades', 0)} из {oc.get('offered', 0)} сделок", ref=r["hypothesis_id"])
    for r in results:
        r.setdefault("status", r.get("decision"))
        if not r.pop("_finished", False):
            body = {k: v for k, v in r.items() if k != "_oos_r"}
            reg.finish_study(r["study_id"], body, _sha(body))
    confirmed = [r for r in tested if r["status"] == "confirmed_oos"]
    corr = None
    if len(confirmed) > 1:
        corr = "несколько подтверждённых гипотез — корреляция дневных результатов считается при наблюдении"
    journal.add("risk.portfolio_manager", f"подтверждено {len(confirmed)}; " +
                ("в портфель наблюдения: " + ", ".join(f"{r['family']} {r['tf']}" for r in confirmed)
                 if confirmed else "портфель не формируется") + (f"; {corr}" if corr else ""))
    journal.add("risk.performance_analyst", f"исследований {len(results)}, OOS-проверок {len(tested)}, "
                f"подтверждено {len(confirmed)}, глобальное семейство OOS {fam_size}")
    journal.add("ai_management.ai_director",
                "кандидаты переходят только в проспективное наблюдение; право демо-торговли выдаёт владелец"
                if confirmed else "кандидатов для наблюдения нет; цикл продолжает поиск на новых гипотезах")
    for r in results:
        r.pop("_oos_r", None)
    return results
