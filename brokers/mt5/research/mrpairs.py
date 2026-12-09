"""Пакет «возврат к среднему ETF (C), ночь/день (E), статистический арбитраж связанных пар (F)», D1.

Предрегистрация (ветка trading/research-mr-pairs от trading/research-xinst, 2026-12-09) — этот файл и
`scripts/research_mr_pairs.py` фиксируются в git ДО загрузки данных Alpaca и ДО любого прогона правил на реальных
данных. Порядок: `--download-alpaca` (новый пустой каталог) → `--datacheck` (только сверка цен, без доходностей
правил) → `--run` (один раз; повтор запрещён проверкой серии в реестре).

Что неизменно: families.py, features.py, simulator.py, costs.py (от них зависит `desk.rule_hash`) — только импорт.
Новое здесь: дневной движок с разнесением результата сделки по дням (для единых рядов «дата, валовая, чистая
доходность»), фильтр устойчивости пары (скользящая корреляция и тест ADF), стационарный блочный бутстреп,
контроль «случайный вход с теми же числом и длительностью сделок», учёт в реестре БЕЗ гипотез (кандидат отдела не
создаётся). Ордеров нет; допуски, права, лимиты, настройки отдела и Alpaca не меняются.

Единица результата: доля капитала «ячейки» (одна ячейка на инструмент C, на пару F; капитал набора делится поровну
между ячейками). В паре обе ноги — по стоимости ячейки (лонг 1 + шорт 1). Внутри сделки без реинвестирования:
результат дня = изменение цены / цена входа; сумма по дням = результат сделки.
"""
from __future__ import annotations

import calendar
import hashlib
import json
import math
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

import numpy as np
import pandas as pd

from brokers.mt5.history import MT5History, default_path as _hist_path
from brokers.mt5.research import families as FAM
from brokers.mt5.research import xinst2 as X2
from strategy_lab import overfit as O

TITLE = "MR ETF / overnight-intraday / linked pairs D1 2026-12-09"
NOTE_TAG = "mrpairs"
TF = "1d"
DAY = 86400
DEV_SHARE = 0.70
SEED = 20261209
#: стационарный бутстреп (Politis–Romano): средняя длина блока 20 дней — дольше типичной сделки пакета
BOOT = {"n_boot": 1000, "mean_block": 20}
RANDOM_REPS = 200
MIN_CLUSTERS = {"dev": 30, "holdout": 10}
DSR_MIN = 0.95
#: кэш публичных данных пакета xinst2 (не перезагружается): каталог и sha256 его manifest.json
EXT_DATA = {"dir": "~/cp-private/mt5/research/ext-data/xinst2-20261209-141224",
            "manifest_sha256": "e6b9b4c2c234a3937a3747977d75dc00eb0a821e9ac68b043279e544d288d914"}

# ------------------------------------------------------------------------------------------- предрегистрация
PKG_C = {
    "name": "C_etf_mr",
    "symbols": ("SPY", "QQQ", "DIA", "IWM", "EFA", "EEM"),
    "source": "yahoo:chart", "market": "us_etf",
    "data": "кэш пакета xinst2 (график Yahoo, цены с поправкой на дивиденды и сплиты, множитель на весь бар)",
    "grid": {"k": (3, 5), "z_in": (1.5, 2.0), "exit": ("recover", "time5")},
    "vol_window": 60, "mean_window": 10, "recover_cap": 10, "hold_days": 5, "warmup": 70,
    "cost_side": 0.0005, "stress_mult": 2.0, "ppy": 252, "side": "только лонг (движок Alpaca не открывает шорт)",
    "rule": ("z = ln(C_t / C_{t-k}) / (σ60 · √k), σ60 — СКО дневных лог-доходностей за 60 дней по t включительно. "
             "Условие на закрытии t: z ≤ −z_in → лонг на открытии t+1 (MOO). Выход recover: первое закрытие x ≥ SMA10 "
             "→ выход на открытии x+1, но не позже 10 дней удержания; выход time5: открытие через 5 торговых дней. "
             "Без цели 3R и без стопа. Пока позиция открыта, новые условия по инструменту не берутся."),
    "rationale": ("Краткосрочный возврат широких индексных ETF после резкого падения — плата за предоставление "
                  "ликвидности (Nagel 2012: доход разворота растёт в периоды напряжения); у индекса нет "
                  "специфического для компании новостного риска, который делает падение постоянным."),
}

E_UNIVERSES = {"us_etf": X2.UNIVERSES["us_etf"]["symbols"], "us_stocks": X2.UNIVERSES["us_stocks"]["symbols"]}
PKG_E = {
    "name": "E_overnight",
    "universes": E_UNIVERSES,
    "source": "alpaca:sip-auctions", "markets": {"us_etf": "us_etf", "us_stocks": "us_stock"},
    "data": ("Alpaca Market Data (бесплатный план Basic, ключи Paper, только чтение): исторические аукционы SIP "
             "(официальные цены открытия и закрытия основной биржи листинга) и дневные свечи SIP raw/all (множитель "
             "поправки на дивиденды и сплиты = close_all / close_raw); с 2016-01-01"),
    "start": "2016-01-01T00:00:00Z", "end": "2026-12-09T00:00:00Z",
    "variants": ("overnight", "intraday"),
    "cost_side": 0.0001, "stress_cost_side": 0.0003, "ppy": 252,
    "rule": ("overnight: лонг всего набора равными долями с закрытия d−1 (MOC, официальная цена закрытия) до "
             "открытия d (MOO, официальная цена открытия); intraday: с открытия d до закрытия d. Дивиденд с "
             "экс-датой d приходится на ночь (множитель поправки). Издержки: 1 б.п. на сторону (аукцион без спреда; "
             "сборы SEC/FINRA ≈ 0.3 б.п. на продажу; комиссия Alpaca 0), стресс 3 б.п."),
    "rationale": ("Lou, Polk, Skouras 2019 и Kelly, Clark 2011: почти вся доходность акций США в среднем приходится "
                  "на ночь, днём — около нуля или отрицательно (разные участники: ночью — розница и институционалы "
                  "с ордерами на открытие, днём — арбитраж и маркет-мейкеры). Вопрос пакета — остаётся ли эффект "
                  "после двух аукционов в день."),
    "data_check": {"min_coverage": 0.99, "min_in_range": 0.995, "in_range_tol": 0.0001, "min_div_match": 0.95,
                   "div_tol_rel": 0.10, "div_tol_abs": 0.0002, "jump_eps": 0.0005, "max_unexplained_jumps": 3,
                   "split_tol": 0.01, "min_pass_share": 0.80},
}

PKG_F = {
    "name": "F_pairs",
    "sets": {
        "mt5": {"pairs": dict(FAM.PAIRS), "source": "mt5:MetaQuotes-Demo", "market": "mt5_cfd", "ppy": 260,
                "costs": "costs.py BASE/STRESS: спред бара (не ниже медианы ряда), проскальзывание 0.25 (стресс 0.5) "
                         "медианного спреда на сторону, комиссия 0 (стресс $7/лот за круг), свопы обеих ног по "
                         "текущим ставкам (стресс ×2); шорт CFD доступен",
                "data": "~/cp-private/mt5/history.db, D1, только чтение (mode=ro)"},
        "etf": {"pairs": {"spy_dia": ("SPY", "DIA"), "qqq_xlk": ("QQQ", "XLK"), "gld_slv": ("GLD", "SLV"),
                          "lqd_ief": ("LQD", "IEF")},
                "source": "yahoo:chart", "market": "us_etf", "ppy": 252, "cost_side": 0.0005, "short_annual": 0.01,
                "costs": "0.05 % на сторону на ногу + заём бумаги для шорта 1 % годовых; стресс ×2",
                "data": "кэш пакета xinst2 (Yahoo)",
                "note": "только исследование: движок Alpaca шорт не открывает; CFD на ETF в MT5 — шорт не проверялся"},
        "crypto": {"pairs": {"btc_eth": ("BTCUSDT", "ETHUSDT")}, "source": "binance-vision:spot",
                   "market": "crypto_spot", "ppy": 365, "cost_side": 0.001, "long_annual": 0.10,
                   "costs": "0.10 % на сторону на ногу (тейкер фьючерсов 0.05 % + спред/проскальзывание 0.05 %), "
                            "финансирование лонг-ноги 10 % годовых (выплата шорт-ноги не засчитывается); стресс ×2",
                   "data": "кэш пакета xinst2 (публичное зеркало Binance)",
                   "note": "только исследование: шорт крипто нужен на площадке с фьючерсами (решение владельца)"},
    },
    "grid": {"n": (20, 60), "z_in": (1.5, 2.0), "filter": ("off", "on")},
    "exit": {"z_out": 0.0, "z_stop": 4.0, "max_bars": 30},
    "filter": {"adf_window": 250, "adf_t": -2.57, "corr_window": 60, "corr_min": 0.6, "corr_break": 0.4},
    "warmup": 250, "stress_mult": 2.0,
    "rule": ("z = (ln A/B − среднее_n) / СКО_n (как stat_arb_pairs). Условие на закрытии k: |z| ≥ z_in → на открытии "
             "k+1 шорт дорогой ноги и лонг дешёвой, равные по стоимости. Выход на открытии после закрытия, где z "
             "вернулся к 0 (или сменил знак), |z| ≥ 4 (стоп), 30 дней (время), а при filter=on ещё и при разрыве "
             "связи (корреляция 60 дней < 0.4). filter=on: условие берётся, только если t-статистика ADF логарифма "
             "отношения за 250 дней ≤ −2.57 (≈ 10 %, с константой, 1 лаг) и корреляция дневных доходностей за 60 "
             "дней ≥ 0.6."),
    "rationale": ("Пары с экономической связью (общие факторы: доллар против валют сырьевых стран, драгметаллы, "
                  "один индекс в разных обёртках, общая ставка Казначейства) — временное расхождение должно "
                  "закрываться; фильтр устойчивости отсекает периоды, когда связь распалась (Gatev, Goetzmann, "
                  "Rouwenhorst 2006; Do, Faff 2010 — эффект ослаб, издержки решают)."),
}

CRITERIA = (
    "Испытания: C — 8 вариантов (k × z_in × выход), E — 4 (ночь/день × ETF/акции), F — 8 на каждый из 3 наборов пар "
    "(n × z_in × фильтр) = 36. Граница 70/30 — 70 % календарного окна набора (от первого дня после прогрева до "
    "последнего дня), округление вниз до начала месяца. Выбор на первых 70 %: C и каждый набор F — вариант с наибольшим "
    "чистым Sharpe дневного ряда среди вариантов с ≥ 30 сделок; E — все 4 варианта без выбора. Последние 30 % "
    "смотрятся один раз, только для выбранного варианта; остальные варианты на 30 % — описательно, на решение не "
    "влияют. Кандидат в Shadow — выбранный вариант, если ВСЁ: S1 ≥ 30 независимых кластеров в первых 70 % и ≥ 10 в "
    "последних 30 %; S2 чистая средняя дневная доходность первых 70 % > 0; S3 последних 30 % > 0; S4 нижняя граница "
    "95 % ДИ средней чистой дневной доходности всего окна (стационарный бутстреп, блок 20) > 0; S5 при стрессовых "
    "издержках среднее всего окна > 0; S6 (C и F) средняя чистая доходность сделки выше 95-го перцентиля случайного "
    "входа с тем же числом и длительностью сделок; S7 DSR (число испытаний — весь реестр после записи пакета) ≥ 0.95. "
    "Отклонён — если провалены S2, S3, S5 или S6 либо среднее всего окна ≤ 0. Иначе — не доказано (inconclusive). "
    "E дополнительно: проверка данных до прогона; символы, не прошедшие её, исключаются; если в наборе прошло < 80 % "
    "символов — пакет E по этому набору останавливается на проверке данных. Сравнение с пассивным держанием тех же "
    "инструментов — описательно. Допуски, права, лимиты, настройки отдела и Alpaca не меняются; решение — владельца.")


def definition() -> dict:
    return {"title": TITLE, "tf": TF, "dev_share": DEV_SHARE, "seed": SEED, "boot": BOOT, "random_reps": RANDOM_REPS,
            "min_clusters": MIN_CLUSTERS, "dsr_min": DSR_MIN, "ext_data": EXT_DATA, "C": PKG_C, "E": PKG_E, "F": PKG_F, "criteria": CRITERIA}


def definition_sha() -> str:
    return hashlib.sha256(json.dumps(definition(), sort_keys=True, default=str).encode()).hexdigest()[:16]


def grid(g: dict) -> list[dict]:
    import itertools
    keys = list(g)
    return [dict(zip(keys, v)) for v in itertools.product(*(g[k] for k in keys))]


def variant_id(prefix: str, p: dict) -> str:
    return prefix + "_" + "_".join(f"{k}{v}" for k, v in p.items())


def n_trials_planned() -> int:
    return len(grid(PKG_C["grid"])) + 2 * len(PKG_E["universes"]) + len(PKG_F["sets"]) * len(grid(PKG_F["grid"]))


def month_floor(t: int) -> int:
    g = time.gmtime(int(t))
    return calendar.timegm((g.tm_year, g.tm_mon, 1, 0, 0, 0))


def split_point(t0: int, t1: int) -> int:
    return month_floor(int(t0 + DEV_SHARE * (t1 - t0)))


def iso(t) -> str:
    return time.strftime("%Y-%m-%d", time.gmtime(int(t)))


# --------------------------------------------------------------------------------------------- данные
class Asset:
    """Дневной ряд: время бара (UTC, с), открытие, закрытие (для C/F — с поправкой; для MT5 — bid)."""

    def __init__(self, sym: str, t, o, c):
        self.sym = sym
        self.t = np.asarray(t, dtype=np.int64)
        self.o = np.asarray(o, dtype=float)
        self.c = np.asarray(c, dtype=float)
        if len(self.t) and np.any(np.diff(self.t) <= 0):
            raise ValueError(f"{sym}: время не возрастает")

    def __len__(self) -> int:
        return len(self.t)


def asset_from_rows(sym: str, rows: list[dict]) -> Asset:
    return Asset(sym, [r["open_time_ms"] // 1000 for r in rows], [r["open"] for r in rows],
                 [r["close"] for r in rows])


class ReadOnlyHistory(MT5History):
    """Хранилище истории MT5 только на чтение (mode=ro): схема не создаётся, WAL не включается, записи нет."""

    def __init__(self, path=None):
        self.path = Path(path) if path else _hist_path()
        self.clock = time.time
        self._mem = None
        if not self.path.exists():
            raise FileNotFoundError(str(self.path))

    @contextmanager
    def _db(self):
        con = sqlite3.connect(f"file:{self.path.as_posix()}?mode=ro", uri=True, timeout=60)
        try:
            yield con
        finally:
            con.close()


# --------------------------------------------------------------------------------------------- общий движок
def leg_days(o: np.ndarray, c: np.ndarray, e: int, x: int, at_close: bool) -> np.ndarray:
    """Изменение цены по дням e..x (в ценах) для позиции с входом на открытии e и выходом на открытии x
    (или на закрытии x, если at_close). Сумма = цена выхода − цена входа."""
    if x == e and not at_close:
        return np.zeros(1)                                   # вход и выход на одном открытии (край данных)
    if at_close:
        out = np.empty(x - e + 1)
        out[0] = c[e] - o[e]
        if x > e:
            out[1:] = c[e + 1:x + 1] - c[e:x]
        return out
    out = np.empty(x - e + 1)
    out[0] = c[e] - o[e]
    if x > e + 1:
        out[1:-1] = c[e + 1:x] - c[e:x - 1]
    out[-1] = o[x] - c[x - 1]
    return out


class Slot:
    """Дневные результаты одной ячейки (инструмент или пара) на её собственной сетке времени."""

    def __init__(self, key: str, t: np.ndarray):
        self.key, self.t = key, np.asarray(t, dtype=np.int64)
        n = len(self.t)
        self.gross, self.net, self.stress, self.expo = np.zeros(n), np.zeros(n), np.zeros(n), np.zeros(n)


def clusters(trades: list[dict]) -> int:
    """Число независимых кластеров: сделки (любых инструментов набора), чьи интервалы [вход, выход) пересекаются
    цепочкой, — один кластер."""
    if not trades:
        return 0
    tr = sorted(trades, key=lambda r: (r["entry_t"], r["exit_t"]))
    n, end = 1, tr[0]["exit_t"]
    for r in tr[1:]:
        if r["entry_t"] >= end:
            n += 1
            end = r["exit_t"]
        else:
            end = max(end, r["exit_t"])
    return n


def random_entries(durs: list[int], lo: int, hi: int, rng) -> list[tuple[int, int]] | None:
    """Случайное размещение интервалов [e, e+d] без пересечений в [lo, hi] (равномерно по всем размещениям):
    порядок длительностей случаен, промежутки — «звёзды и полосы». None — не помещаются."""
    m = len(durs)
    if m == 0:
        return []
    need = int(sum(d + 1 for d in durs))
    free = (hi - lo + 1) - need
    if free < 0:
        return None
    gaps = np.sort(rng.integers(0, free + 1, size=m))
    order = rng.permutation(m)
    out, used = [], 0
    for g, j in zip(gaps, order):
        e = lo + int(g) + used
        out.append((e, e + int(durs[j])))
        used += int(durs[j]) + 1
    return out


# --------------------------------------------------------------------------------------------- C: возврат к среднему
def rz(c: np.ndarray, k: int, vol_window: int) -> np.ndarray:
    """z доходности за k дней, нормированной на СКО дневных лог-доходностей за vol_window дней (причинно)."""
    lc = np.log(c)
    lr = np.full(len(lc), np.nan)
    lr[1:] = np.diff(lc)
    sig = pd.Series(lr).rolling(vol_window, min_periods=vol_window).std(ddof=1).to_numpy()
    rk = np.full(len(lc), np.nan)
    rk[k:] = lc[k:] - lc[:-k]
    with np.errstate(invalid="ignore", divide="ignore"):
        return rk / (sig * math.sqrt(k))


def mr_trades(a: Asset, p: dict, *, start_i: int) -> list[tuple[int, int, str, bool]]:
    """Сделки (e, x, причина, выход_на_закрытии) правила C на одном инструменте."""
    n = len(a)
    z = rz(a.c, int(p["k"]), PKG_C["vol_window"])
    sma = pd.Series(a.c).rolling(PKG_C["mean_window"], min_periods=PKG_C["mean_window"]).mean().to_numpy()
    with np.errstate(invalid="ignore"):
        cond = z <= -float(p["z_in"])
    out, free = [], 0
    for s in np.flatnonzero(cond):
        e = int(s) + 1
        if e < max(start_i, free) or e >= n:
            continue
        if p["exit"] == "time5":
            x, why = e + PKG_C["hold_days"], "time"
        else:
            cap = PKG_C["recover_cap"]
            x, why = e + cap, "cap"
            for j in range(e, min(e + cap, n)):
                if a.c[j] >= sma[j]:
                    x, why = j + 1, "recover"
                    break
        at_close = False
        if x >= n:
            x, why, at_close = n - 1, "end", True
        out.append((e, x, why, at_close))
        free = x + 1
    return out


def long_trades_to_slot(a: Asset, spans, cost_side: float, stress_mult: float, key: str | None = None):
    """Лонг-сделки (e, x, причина, at_close) → ячейка с дневными результатами и список сделок."""
    sl = Slot(key or a.sym, a.t)
    trades = []
    for e, x, why, at_close in spans:
        base = a.o[e]
        d = leg_days(a.o, a.c, e, x, at_close) / base
        sl.gross[e:x + 1] += d
        sl.net[e:x + 1] += d
        sl.stress[e:x + 1] += d
        cs, ss = cost_side, cost_side * stress_mult
        sl.net[e] -= cs
        sl.net[x] -= cs
        sl.stress[e] -= ss
        sl.stress[x] -= ss
        sl.expo[e:x + (1 if at_close else 0)] += 1.0
        g = float(d.sum())
        trades.append({"key": sl.key, "side": 1, "e": e, "x": x, "entry_t": int(a.t[e]),
                       "exit_t": int(a.t[x]) + (DAY if at_close else 0), "reason": why, "hold": x - e,
                       "gross": g, "net": g - 2 * cs, "stress": g - 2 * ss})
    return sl, trades


def run_c(assets: dict[str, Asset], p: dict, *, cost_side: float | None = None):
    cs = PKG_C["cost_side"] if cost_side is None else cost_side
    slots, trades = {}, []
    for s, a in assets.items():
        spans = mr_trades(a, p, start_i=PKG_C["warmup"])
        slots[s], tr = long_trades_to_slot(a, spans, cs, PKG_C["stress_mult"])
        trades += tr
    return slots, sorted(trades, key=lambda r: (r["entry_t"], r["key"]))


def random_c(assets: dict[str, Asset], trades: list[dict], rng):
    """Случайный вход C: по каждому инструменту то же число сделок и те же длительности, случайные дни."""
    slots, out = {}, []
    for s, a in assets.items():
        durs = [r["hold"] for r in trades if r["key"] == s]
        pl = random_entries(durs, PKG_C["warmup"], len(a) - 1, rng) or []
        spans = [(e, x, "random", False) for e, x in pl]
        slots[s], tr = long_trades_to_slot(a, spans, PKG_C["cost_side"], PKG_C["stress_mult"])
        out += tr
    return slots, out


def passive_slots(assets: dict[str, Asset], start_i: int) -> dict[str, Slot]:
    """Пассивное держание: дневные доходности закрытие→закрытие с первого дня после прогрева."""
    slots = {}
    for s, a in assets.items():
        sl = Slot(s, a.t)
        r = np.zeros(len(a))
        r[1:] = a.c[1:] / a.c[:-1] - 1
        r[:start_i + 1] = 0.0
        sl.gross[:], sl.net[:], sl.stress[:] = r, r, r
        sl.expo[start_i:] = 1.0
        slots[s] = sl
    return slots


# --------------------------------------------------------------------------------------------- портфель и метрики
def portfolio(slots: dict[str, Slot], k: int | None = None, *, t_from: int | None = None):
    """Равные доли капитала между k ячейками; сетка — объединение дат ячеек (с t_from)."""
    k = k or len(slots)
    tt = np.unique(np.concatenate([s.t for s in slots.values()])) if slots else np.zeros(0, np.int64)
    if t_from is not None:
        tt = tt[tt >= t_from]
    out = {name: np.zeros(len(tt)) for name in ("gross", "net", "stress", "expo")}
    for s in slots.values():
        m = s.t >= tt[0] if len(tt) else np.zeros(len(s.t), bool)
        pos = np.searchsorted(tt, s.t[m])
        for name in out:
            np.add.at(out[name], pos, getattr(s, name)[m] / k)
    return tt, out


def boot_idx(n: int, n_boot: int, mean_block: float, rng) -> np.ndarray:
    """Индексы стационарного (кругового) бутстрепа Politis–Romano, векторно: блоки геометрической длины."""
    p = 1.0 / float(mean_block)
    starts = rng.integers(0, n, size=(n_boot, n))
    new = rng.random((n_boot, n)) < p
    new[:, 0] = True
    ar = np.arange(n)
    last = np.maximum.accumulate(np.where(new, ar, 0), axis=1)
    return (np.take_along_axis(starts, last, axis=1) + (ar - last)) % n


def daily_stats(x, ppy: int, *, seed: int = SEED, n_boot: int = BOOT["n_boot"],
                mean_block: float = BOOT["mean_block"]) -> dict:
    x = np.asarray(x, float)
    n = len(x)
    out = {"days": n}
    if n < 30 or float(np.std(x, ddof=1)) == 0.0:
        out.update({"mean_daily": float(np.mean(x)) if n else None, "sharpe": None, "note": "мало дней или ряд постоянен"})
        return out
    m, sd = float(x.mean()), float(x.std(ddof=1))
    eq = np.cumprod(1 + x)
    dd = 1 - eq / np.maximum.accumulate(eq)
    growth = float(np.sum(np.log1p(np.clip(x, -0.999999, None))))
    out.update({"mean_daily": m, "ann_return": m * ppy, "cagr": math.exp(growth * ppy / n) - 1,
                "ann_vol": sd * math.sqrt(ppy), "sharpe": m / sd * math.sqrt(ppy), "max_dd": float(dd.max()),
                "total_return": float(eq[-1] - 1)})
    if n_boot <= 0:
        return out
    rng = np.random.default_rng(seed)
    means, shs = [], []
    for c0 in range(0, n_boot, 200):
        idx = boot_idx(n, min(200, n_boot - c0), mean_block, rng)
        s = x[idx]
        mu, sv = s.mean(axis=1), s.std(axis=1, ddof=1)
        means.append(mu)
        shs.append(np.where(sv > 0, mu / np.where(sv > 0, sv, 1.0), 0.0) * math.sqrt(ppy))
    means, shs = np.concatenate(means), np.concatenate(shs)
    out["ci_ann_return"] = [float(np.quantile(means, 0.025) * ppy), float(np.quantile(means, 0.975) * ppy)]
    out["ci_mean_daily"] = [float(np.quantile(means, 0.025)), float(np.quantile(means, 0.975))]
    out["ci_sharpe"] = [float(np.quantile(shs, 0.025)), float(np.quantile(shs, 0.975))]
    out["p_value"] = float((np.sum(means - m >= m) + 1) / (len(means) + 1))
    out["boot"] = {"n_boot": n_boot, "mean_block": mean_block, "seed": seed}
    return out


def trade_stats(trades: list[dict]) -> dict:
    n = len(trades)
    out = {"trades": n, "clusters": clusters(trades)}
    if not n:
        return out
    g = np.array([r["gross"] for r in trades])
    x = np.array([r["net"] for r in trades])
    s = np.array([r["stress"] for r in trades])
    gain, loss = x[x > 0].sum(), -x[x < 0].sum()
    out.update({"mean_gross": float(g.mean()), "mean_net": float(x.mean()), "mean_stress": float(s.mean()),
                "median_net": float(np.median(x)), "win_rate": float(np.mean(x > 0)),
                "profit_factor": (float(gain / loss) if loss > 0 else None),
                "avg_hold": float(np.mean([r["hold"] for r in trades])),
                "long_share": float(np.mean([r["side"] > 0 for r in trades]))})
    return out


def by_year(tt: np.ndarray, x: np.ndarray) -> dict:
    yrs = np.array([time.gmtime(int(t)).tm_year for t in tt])
    return {int(y): round(float(x[yrs == y].sum()), 5) for y in np.unique(yrs)}


def evaluate_series(tt, ser: dict, trades: list[dict], *, split: int, ppy: int) -> dict:
    """Метрики: всё окно, первые 70 % и последние 30 % (дни — по дате, сделки — по дате входа)."""
    res = {}
    for seg, m, tm in (("full", np.ones(len(tt), bool), lambda r: True),
                       ("dev", tt < split, lambda r: r["entry_t"] < split),
                       ("holdout", tt >= split, lambda r: r["entry_t"] >= split)):
        tr = [r for r in trades if tm(r)]
        res[seg] = {"net": daily_stats(ser["net"][m], ppy), "gross": daily_stats(ser["gross"][m], ppy, n_boot=0),
                    "stress": daily_stats(ser["stress"][m], ppy, n_boot=0), "trades": trade_stats(tr),
                    "exposure": float(ser["expo"][m].mean()) if m.any() else None}
    res["by_year_net"] = by_year(tt, ser["net"])
    return res


# --------------------------------------------------------------------------------------------- F: пары
def pair_z(ca: np.ndarray, cb: np.ndarray, n: int) -> np.ndarray:
    """z логарифма отношения за n баров по бар включительно (как simulator.simulate_pair)."""
    s = pd.Series(np.log(ca) - np.log(cb))
    m = s.rolling(n, min_periods=n).mean().to_numpy()
    sd = s.rolling(n, min_periods=n).std(ddof=0).to_numpy()
    with np.errstate(invalid="ignore", divide="ignore"):
        return (s.to_numpy() - m) / sd


def roll_corr(ca: np.ndarray, cb: np.ndarray, w: int) -> np.ndarray:
    ra = pd.Series(np.log(ca)).diff()
    rb = pd.Series(np.log(cb)).diff()
    return ra.rolling(w, min_periods=w).corr(rb).to_numpy()


def adf_t(y: np.ndarray) -> float:
    """t-статистика ADF: Δy_t = a + γ·y_{t−1} + δ·Δy_{t−1} + e (константа, 1 лаг). Критические значения
    (асимптотически, MacKinnon): 1 % −3.43, 5 % −2.86, 10 % −2.57."""
    y = np.asarray(y, float)
    dy = np.diff(y)
    if len(dy) < 10:
        return float("nan")
    yy = dy[1:]
    X = np.column_stack([np.ones(len(yy)), y[1:-1], dy[:-1]])
    beta, *_ = np.linalg.lstsq(X, yy, rcond=None)
    resid = yy - X @ beta
    dof = len(yy) - X.shape[1]
    s2 = float(resid @ resid) / dof
    try:
        cov = s2 * np.linalg.inv(X.T @ X)
    except np.linalg.LinAlgError:
        return float("nan")
    se = math.sqrt(cov[1, 1]) if cov[1, 1] > 0 else float("nan")
    return float(beta[1] / se) if se == se and se > 0 else float("nan")


def roll_adf_t(y: np.ndarray, w: int) -> np.ndarray:
    out = np.full(len(y), np.nan)
    for i in range(w - 1, len(y)):
        out[i] = adf_t(y[i - w + 1:i + 1])
    return out


def pair_filters(ca: np.ndarray, cb: np.ndarray) -> tuple[np.ndarray, np.ndarray, dict]:
    f = PKG_F["filter"]
    corr = roll_corr(ca, cb, f["corr_window"])
    adf = roll_adf_t(np.log(ca) - np.log(cb), f["adf_window"])
    with np.errstate(invalid="ignore"):
        allow = (adf <= f["adf_t"]) & (corr >= f["corr_min"])
        brk = corr < f["corr_break"]
    return allow, brk, {"corr": corr, "adf_t": adf}


def pair_spans(ca: np.ndarray, cb: np.ndarray, *, n: int, z_in: float, z_out: float, z_stop: float, max_bars: int,
               start_k: int, allow=None, brk=None) -> list[tuple[int, int, int, str, float]]:
    """Сделки пары (e, x, сторона A, причина, z входа) — тот же порядок решений, что simulator.simulate_pair
    (условие на закрытии k, вход на открытии k+1, выход на открытии бара после решения), плюс фильтр
    устойчивости (allow) и выход по разрыву связи (brk)."""
    z = pair_z(ca, cb, n)
    N = len(z)
    out = []
    k = n
    while k < N - 1:
        if k < start_k or not np.isfinite(z[k]) or abs(z[k]) < z_in or (allow is not None and not allow[k]):
            k += 1
            continue
        e = k + 1
        side_a = -1 if z[k] > 0 else 1
        x, why = e, "time"
        while x < min(N - 1, e + max_bars - 1):
            if abs(z[x]) <= z_out or np.sign(z[x]) != np.sign(z[k]):
                why = "revert"
                break
            if abs(z[x]) >= z_stop:
                why = "stop"
                break
            if brk is not None and brk[x]:
                why = "breakdown"
                break
            x += 1
        x = min(x + 1, N - 1)
        out.append((e, x, side_a, why, float(z[k])))
        k = x + 1
    return out


class PctCost:
    """Издержки в долях цены: сторона ноги cost_side; финансирование лонг/шорт-ноги (годовых, календарные дни)."""

    def __init__(self, cost_side: float, *, long_annual: float = 0.0, short_annual: float = 0.0, mult: float = 1.0):
        self.cs, self.la, self.sa, self.k = cost_side * mult, long_annual * mult, short_annual * mult, mult

    def entry(self, a: Asset, side: int, i: int) -> float:
        return self.cs * a.o[i]

    def exit(self, a: Asset, side: int, i: int) -> float:
        return self.cs * a.o[i]

    def commission(self, a: Asset, base: float) -> float:
        return 0.0

    def carry(self, a: Asset, side: int, e: int, x: int, base: float) -> float:
        rate = self.la if side > 0 else self.sa
        return -rate * (int(a.t[x]) - int(a.t[e])) / DAY / 365.0


class MT5Cost:
    """Издержки ноги CFD по costs.SymbolCosts (цены баров — bid): лонг открывается по ask и закрывается по bid,
    шорт наоборот; проскальзывание на обеих сторонах; комиссия за лот за круг; свопы по ставкам символа."""

    def __init__(self, sc, spread_pts: np.ndarray):
        if (sc.ccy or "USD") != "USD":
            raise ValueError(f"{sc.spec.get('name')}: валюта прибыли {sc.ccy} — пакет берёт только USD")
        self.sc, self.sp = sc, np.asarray(spread_pts, float) * sc.pt

    def entry(self, a: Asset, side: int, i: int) -> float:
        return (self.sp[i] if side > 0 else 0.0) + self.sc.slip

    def exit(self, a: Asset, side: int, i: int) -> float:
        return (self.sp[i] if side < 0 else 0.0) + self.sc.slip

    def commission(self, a: Asset, base: float) -> float:
        return self.sc.commission_per_lot() / (base * self.sc.cs)

    def carry(self, a: Asset, side: int, e: int, x: int, base: float) -> float:
        return self.sc.swap_per_lot_usd(side, int(a.t[e]), int(a.t[x])) / (base * self.sc.cs)


def align(a: Asset, b: Asset) -> tuple[Asset, Asset, np.ndarray, np.ndarray]:
    t, ia, ib = np.intersect1d(a.t, b.t, return_indices=True)
    return Asset(a.sym, t, a.o[ia], a.c[ia]), Asset(b.sym, t, b.o[ib], b.c[ib]), ia, ib


def pair_slot(key: str, a: Asset, b: Asset, spans, cost_a, cost_b, stress_a, stress_b):
    """Сделки пары → ячейка (обе ноги по стоимости ячейки) и список сделок."""
    sl = Slot(key, a.t)
    trades = []
    for e, x, side_a, why, z0 in spans:
        legs = ((a, side_a, cost_a, stress_a), (b, -side_a, cost_b, stress_b))
        g = np.zeros(x - e + 1)
        cost_n, cost_s = np.zeros(x - e + 1), np.zeros(x - e + 1)
        for leg, side, cb, cs_ in legs:
            base = leg.o[e]
            g += side * leg_days(leg.o, leg.c, e, x, False) / base
            for arr, cm in ((cost_n, cb), (cost_s, cs_)):
                arr[0] += cm.entry(leg, side, e) / base
                arr[-1] += cm.exit(leg, side, x) / base + cm.commission(leg, base)
                carry = cm.carry(leg, side, e, x, base)              # знак: + доход, − расход
                held = max(1, x - e)
                arr[:held] -= carry / held
        sl.gross[e:x + 1] += g
        sl.net[e:x + 1] += g - cost_n
        sl.stress[e:x + 1] += g - cost_s
        sl.expo[e:x] += 1.0
        trades.append({"key": key, "side": side_a, "e": e, "x": x, "entry_t": int(a.t[e]), "exit_t": int(a.t[x]),
                       "reason": why, "hold": x - e, "z_entry": z0, "gross": float(g.sum()),
                       "net": float((g - cost_n).sum()), "stress": float((g - cost_s).sum())})
    return sl, trades


def run_pairs(pairs: dict[str, tuple[Asset, Asset]], costs: dict[str, tuple], p: dict, filt: dict[str, tuple]):
    """pairs: ключ → (A, B) уже выровненные; costs: ключ → (база A, база B, стресс A, стресс B);
    filt: ключ → (allow, brk). Прогрев PKG_F['warmup'] одинаков для всех вариантов."""
    ex = PKG_F["exit"]
    slots, trades = {}, []
    for key, (a, b) in pairs.items():
        allow, brk = filt[key] if p["filter"] == "on" else (None, None)
        spans = pair_spans(a.c, b.c, n=int(p["n"]), z_in=float(p["z_in"]), z_out=ex["z_out"], z_stop=ex["z_stop"],
                           max_bars=ex["max_bars"], start_k=PKG_F["warmup"], allow=allow, brk=brk)
        slots[key], tr = pair_slot(key, a, b, spans, *costs[key])
        trades += tr
    return slots, sorted(trades, key=lambda r: (r["entry_t"], r["key"]))


def random_pairs(pairs, costs, trades: list[dict], rng):
    slots, out = {}, []
    for key, (a, b) in pairs.items():
        mine = [r for r in trades if r["key"] == key]
        durs = [r["hold"] for r in mine]
        pl = random_entries(durs, PKG_F["warmup"] + 1, len(a) - 1, rng) or []
        share = float(np.mean([r["side"] > 0 for r in mine])) if mine else 0.5
        spans = [(e, x, 1 if rng.random() < share else -1, "random", 0.0) for e, x in pl]
        slots[key], tr = pair_slot(key, a, b, spans, *costs[key])
        out += tr
    return slots, out


def pair_stability(a: Asset, b: Asset, allow, extra: dict, split: int) -> dict:
    """Описательно: доля дней, когда связь «устойчива» (фильтр), корреляция и ADF по годам, эпизоды разрыва."""
    f = PKG_F["filter"]
    w = PKG_F["warmup"]
    corr, adf = extra["corr"][w:], extra["adf_t"][w:]
    tt = a.t[w:]
    yrs = np.array([time.gmtime(int(t)).tm_year for t in tt])
    per_year = {}
    for y in np.unique(yrs):
        m = yrs == y
        per_year[int(y)] = {"corr_median": round(float(np.nanmedian(corr[m])), 3),
                            "adf_t_median": round(float(np.nanmedian(adf[m])), 2),
                            "stable_share": round(float(np.mean(allow[w:][m])), 3)}
    with np.errstate(invalid="ignore"):
        low = corr < f["corr_break"]
    episodes = int(np.sum(low[1:] & ~low[:-1])) + int(bool(len(low) and low[0]))
    return {"stable_share_all": round(float(np.mean(allow[w:])), 3),
            "stable_share_dev": round(float(np.mean(allow[w:][tt < split])), 3) if np.any(tt < split) else None,
            "stable_share_holdout": round(float(np.mean(allow[w:][tt >= split])), 3) if np.any(tt >= split) else None,
            "breakdown_episodes": episodes, "per_year": per_year}


# --------------------------------------------------------------------------------------------- E: ночь/день
def parse_auctions(docs: list[dict]) -> dict[str, dict[str, dict]]:
    out: dict[str, dict[str, dict]] = {}
    for doc in docs:
        for sym, days in (doc.get("auctions") or {}).items():
            m = out.setdefault(sym, {})
            for dd in days or []:
                rec = m.setdefault(dd["d"], {"o": [], "c": []})
                rec["o"] += list(dd.get("o") or [])
                rec["c"] += list(dd.get("c") or [])
    return out


def parse_bars(docs: list[dict]) -> dict[str, dict[str, dict]]:
    out: dict[str, dict[str, dict]] = {}
    for doc in docs:
        for sym, rows in (doc.get("bars") or {}).items():
            m = out.setdefault(sym, {})
            for b in rows or []:
                m[b["t"][:10]] = {"o": float(b["o"]), "h": float(b["h"]), "l": float(b["l"]), "c": float(b["c"])}
    return out


def primary_exchange(days: dict[str, dict]) -> str | None:
    """Основная биржа листинга (для отчёта) = код биржи с наибольшим суммарным объёмом аукционных записей."""
    vol: dict[str, float] = {}
    for rec in days.values():
        for r in rec["o"] + rec["c"]:
            vol[r.get("x")] = vol.get(r.get("x"), 0.0) + float(r.get("s") or 0)
    return max(vol, key=vol.get) if vol else None


def _best(recs: list[dict]) -> dict | None:
    ok = [r for r in recs if float(r.get("p") or 0) > 0]
    return max(ok, key=lambda r: float(r.get("s") or 0)) if ok else None


def official_prices(days: dict[str, dict], px: str | None = None) -> dict[str, tuple[float | None, float | None]]:
    """Официальные цены открытия/закрытия дня: аукционная запись с наибольшим объёмом за день (это аукцион биржи
    листинга: у других площадок закрывающие записи на порядки меньше; правило выдерживает смену биржи листинга,
    например HON и WMT → Nasdaq). px — только для совместимости, не используется."""
    out = {}
    for d, rec in days.items():
        bo, bc = _best(rec["o"]), _best(rec["c"])
        out[d] = (float(bo["p"]) if bo else None, float(bc["p"]) if bc else None)
    return out


def chosen_exchanges(days: dict[str, dict]) -> dict[str, dict[str, int]]:
    """Сколько дней выбранная запись открытия/закрытия пришлась на каждую биржу (для проверки данных)."""
    out = {"open": {}, "close": {}}
    for rec in days.values():
        for side, recs in (("open", rec["o"]), ("close", rec["c"])):
            b = _best(recs)
            if b:
                out[side][b.get("x")] = out[side].get(b.get("x"), 0) + 1
    return out


def date_s(d: str) -> int:
    return calendar.timegm(time.strptime(d, "%Y-%m-%d"))


def yahoo_daily(doc: dict) -> dict[str, dict]:
    """Сырые поля графика Yahoo по датам (Нью-Йорк): open/close (с поправкой на сплиты), adjclose, события."""
    r = doc["chart"]["result"][0]
    ts = r.get("timestamp") or []
    q = r["indicators"]["quote"][0]
    adj = (r["indicators"].get("adjclose") or [{}])[0].get("adjclose") or [None] * len(ts)
    out = {}
    for i, t in enumerate(ts):
        d = time.strftime("%Y-%m-%d", time.gmtime(int(t) - 5 * 3600))
        o, c, a = q["open"][i], q["close"][i], adj[i]
        if o is None or c is None or a is None or c <= 0:
            continue
        out[d] = {"o": float(o), "c": float(c), "f": float(a) / float(c)}
    return out


def yahoo_events(doc: dict) -> tuple[dict[str, float], dict[str, float]]:
    ev = doc["chart"]["result"][0].get("events") or {}
    divs = {time.strftime("%Y-%m-%d", time.gmtime(int(v["date"]) - 5 * 3600)): float(v["amount"])
            for v in (ev.get("dividends") or {}).values()}
    spl = {time.strftime("%Y-%m-%d", time.gmtime(int(v["date"]) - 5 * 3600)):
           float(v["numerator"]) / float(v["denominator"]) for v in (ev.get("splits") or {}).values()
           if float(v.get("denominator") or 0) > 0}
    return divs, spl


def check_symbol(days: dict, raw: dict, adj: dict, ydoc: dict | None) -> dict:
    """Проверка данных одного символа (до прогона; доходности правил не считаются)."""
    dc = PKG_E["data_check"]
    px = primary_exchange(days)
    off = official_prices(days)
    dates = sorted(raw)
    res = {"primary_exchange": px, "chosen_exchanges": chosen_exchanges(days), "bar_days": len(dates)}
    if not dates:
        res.update({"ok": False, "reasons": ["нет дневных свечей SIP"]})
        return res
    co = sum(1 for d in dates if (off.get(d) or (None, None))[0] is not None) / len(dates)
    cc = sum(1 for d in dates if (off.get(d) or (None, None))[1] is not None) / len(dates)
    inr, tot = 0, 0
    tol = dc["in_range_tol"]
    for d in dates:
        o, c = off.get(d) or (None, None)
        b = raw[d]
        for v in (o, c):
            if v is None:
                continue
            tot += 1
            inr += int(b["l"] * (1 - tol) <= v <= b["h"] * (1 + tol))
    conds_o, conds_c = {}, {}
    for rec in days.values():
        for r in rec["o"]:
            if r.get("x") == px:
                conds_o[r.get("c")] = conds_o.get(r.get("c"), 0) + 1
        for r in rec["c"]:
            if r.get("x") == px:
                conds_c[r.get("c")] = conds_c.get(r.get("c"), 0) + 1
    # множитель поправки Alpaca и его скачки
    fdates = [d for d in dates if d in adj and raw[d]["c"] > 0]
    f = np.array([adj[d]["c"] / raw[d]["c"] for d in fdates])
    jumps = {fdates[i]: float(f[i] / f[i - 1] - 1) for i in range(1, len(f))}
    res.update({"coverage_open": round(co, 5), "coverage_close": round(cc, 5),
                "in_range": round(inr / tot, 5) if tot else None, "conditions_open": conds_o,
                "conditions_close": conds_c, "factor_days": len(fdates)})
    reasons = []
    if co < dc["min_coverage"] or cc < dc["min_coverage"]:
        reasons.append(f"покрытие официальных цен {co:.3f}/{cc:.3f} < {dc['min_coverage']}")
    if tot and inr / tot < dc["min_in_range"]:
        reasons.append(f"официальные цены вне диапазона свечи SIP: доля внутри {inr / tot:.4f}")
    if ydoc is not None:
        yd = yahoo_daily(ydoc)
        divs, spl = yahoo_events(ydoc)
        lo = fdates[0] if fdates else "9999"
        ev_div = [d for d in divs if d > lo and d in jumps]
        match = 0
        for d in ev_div:
            ydates = sorted(x for x in yd if x <= d)
            if len(ydates) < 2 or ydates[-1] != d:
                continue
            jy = yd[d]["f"] / yd[ydates[-2]]["f"] - 1
            ja = (1 + jumps[d]) / spl.get(d, 1.0) - 1
            match += int(abs(ja - jy) <= max(dc["div_tol_rel"] * abs(jy), dc["div_tol_abs"]))
        sp_ok = []
        for d, ratio in spl.items():
            if d in jumps:
                sp_ok.append(abs((1 + jumps[d]) / ratio - 1) <= dc["split_tol"])
        near = set()
        for d in list(divs) + list(spl):
            t0 = date_s(d)
            for k in range(-3, 4):
                near.add(time.strftime("%Y-%m-%d", time.gmtime(t0 + k * DAY)))
        unexplained = sorted(d for d, j in jumps.items() if abs(j) > dc["jump_eps"] and d not in near)
        # совпадение внутридневной доходности Yahoo и официальной (не зависит от поправок) — описательно
        diffs = []
        for d in dates:
            o, c = off.get(d) or (None, None)
            if o and c and d in yd and yd[d]["o"] > 0:
                diffs.append(abs((yd[d]["c"] / yd[d]["o"] - 1) - (c / o - 1)) * 1e4)
        diffs = np.array(diffs)
        res.update({"dividend_events": len(ev_div), "dividend_match": round(match / len(ev_div), 4) if ev_div else None,
                    "split_events": len(sp_ok), "splits_ok": all(sp_ok) if sp_ok else None,
                    "unexplained_jumps": len(unexplained), "unexplained_examples": unexplained[:5],
                    "yahoo_intraday_diff_bp": ({"days": int(len(diffs)), "median": round(float(np.median(diffs)), 2),
                                                "p95": round(float(np.quantile(diffs, 0.95)), 2),
                                                "share_gt_10bp": round(float(np.mean(diffs > 10)), 4)}
                                               if len(diffs) else None)})
        if ev_div and match / len(ev_div) < dc["min_div_match"]:
            reasons.append(f"дивиденды Yahoo и множитель Alpaca совпали в {match}/{len(ev_div)}")
        if sp_ok and not all(sp_ok):
            reasons.append("сплит Yahoo не совпал со скачком множителя Alpaca")
        if len(unexplained) > dc["max_unexplained_jumps"]:
            reasons.append(f"необъяснённых скачков множителя {len(unexplained)} > {dc['max_unexplained_jumps']}")
    else:
        reasons.append("нет данных Yahoo для сверки дивидендов")
    res.update({"ok": not reasons, "reasons": reasons})
    return res


def e_asset(sym: str, days: dict, raw: dict, adj: dict) -> Asset:
    """Официальные цены × множитель поправки дня → ряд для разложения ночь/день."""
    off = official_prices(days)
    t, o, c = [], [], []
    for d in sorted(off):
        oo, cc = off[d]
        if oo is None or cc is None or d not in raw or d not in adj or raw[d]["c"] <= 0:
            continue
        f = adj[d]["c"] / raw[d]["c"]
        t.append(date_s(d))
        o.append(oo * f)
        c.append(cc * f)
    return Asset(sym, t, o, c)


def e_panel(assets: dict[str, Asset], start_t: int = 0):
    """Ночные и дневные доходности по символам на общем календаре (объединение дат). Ночь d требует, чтобы у
    символа был и предыдущий торговый день календаря."""
    cal = np.unique(np.concatenate([a.t for a in assets.values()]))
    cal = cal[cal >= start_t]
    pos = {int(t): i for i, t in enumerate(cal)}
    n, k = len(cal), len(assets)
    on, idr = np.full((n, k), np.nan), np.full((n, k), np.nan)
    for j, a in enumerate(assets.values()):
        idx = np.array([pos.get(int(t), -1) for t in a.t])
        for i in range(len(a)):
            if idx[i] < 0:
                continue
            idr[idx[i], j] = a.c[i] / a.o[i] - 1
            if i > 0 and idx[i - 1] >= 0 and idx[i] - idx[i - 1] == 1:
                on[idx[i], j] = a.o[i] / a.c[i - 1] - 1
    return cal, on, idr


def e_series(cal, mat: np.ndarray, cost_side: float, stress_side: float):
    """Равные доли по доступным символам; каждый день — круг (2 стороны)."""
    have = np.isfinite(mat)
    cnt = have.sum(axis=1)
    g = np.where(cnt > 0, np.nansum(mat, axis=1) / np.maximum(cnt, 1), 0.0)
    act = cnt > 0
    ser = {"gross": g, "net": g - 2 * cost_side * act, "stress": g - 2 * stress_side * act, "expo": act.astype(float)}
    trades_n = int(have.sum())
    return ser, trades_n


def e_trade_stats(cal, mat: np.ndarray, cost_side: float, stress_side: float, mask) -> dict:
    x = mat[mask]
    v = x[np.isfinite(x)]
    if not len(v):
        return {"trades": 0, "clusters": 0}
    net = v - 2 * cost_side
    gain, loss = net[net > 0].sum(), -net[net < 0].sum()
    days = int(np.isfinite(mat[mask]).any(axis=1).sum())
    return {"trades": int(len(v)), "clusters": days, "mean_gross": float(v.mean()), "mean_net": float(net.mean()),
            "mean_stress": float((v - 2 * stress_side).mean()), "median_net": float(np.median(net)),
            "win_rate": float(np.mean(net > 0)), "profit_factor": float(gain / loss) if loss > 0 else None,
            "avg_hold": 1.0, "long_share": 1.0}


def breakeven_side_cost(mean_gross_daily: float) -> float:
    """Издержки на сторону, при которых средняя чистая доходность дня = 0 (2 стороны в день)."""
    return mean_gross_daily / 2.0


def per_symbol_decomp(cal, on, idr, syms: list[str], split: int, ppy: int) -> dict:
    out = {}
    dev, ho = cal < split, cal >= split
    for j, s in enumerate(syms):
        row = {}
        for name, mat in (("overnight", on), ("intraday", idr)):
            col = mat[:, j]
            v = col[np.isfinite(col)]
            vd, vh = col[dev & np.isfinite(col)], col[ho & np.isfinite(col)]
            row[name] = {"days": int(len(v)), "ann_mean": float(v.mean() * ppy) if len(v) else None,
                         "t": float(v.mean() / v.std(ddof=1) * math.sqrt(len(v))) if len(v) > 2 else None,
                         "dev_ann_mean": float(vd.mean() * ppy) if len(vd) else None,
                         "holdout_ann_mean": float(vh.mean() * ppy) if len(vh) else None}
        out[s] = row
    return out


def spearman(x, y) -> float | None:
    x, y = np.asarray(x, float), np.asarray(y, float)
    m = np.isfinite(x) & np.isfinite(y)
    if m.sum() < 3:
        return None
    rx, ry = pd.Series(x[m]).rank().to_numpy(), pd.Series(y[m]).rank().to_numpy()
    return float(np.corrcoef(rx, ry)[0, 1])


# --------------------------------------------------------------------------------------------- решение
def select(variants: dict[str, dict]) -> str | None:
    """Выбор на первых 70 %: наибольший чистый Sharpe среди вариантов с ≥ 30 сделок."""
    ok = {k: v for k, v in variants.items() if (v["dev"]["trades"].get("trades") or 0) >= 30
          and v["dev"]["net"].get("sharpe") is not None}
    if not ok:
        return None
    return max(sorted(ok), key=lambda k: ok[k]["dev"]["net"]["sharpe"])


def verdict(res: dict, *, control_p95: float | None, dsr: float | None) -> dict:
    """Критерии S1–S7 (см. CRITERIA)."""
    dev, ho, full = res["dev"], res["holdout"], res["full"]
    s = {
        "S1_clusters": (dev["trades"].get("clusters") or 0) >= MIN_CLUSTERS["dev"]
        and (ho["trades"].get("clusters") or 0) >= MIN_CLUSTERS["holdout"],
        "S2_dev_positive": (dev["net"].get("mean_daily") or -1) > 0,
        "S3_holdout_positive": (ho["net"].get("mean_daily") or -1) > 0,
        "S4_ci_above_zero": ((full["net"].get("ci_mean_daily") or [-1])[0]) > 0,
        "S5_stress_positive": (full["stress"].get("mean_daily") or -1) > 0,
        "S6_beats_random": None if control_p95 is None else (full["trades"].get("mean_net") or -9) > control_p95,
        "S7_dsr": None if dsr is None else dsr >= DSR_MIN,
    }
    full_pos = (full["net"].get("mean_daily") or -1) > 0
    hard_fail = (not s["S2_dev_positive"] or not s["S3_holdout_positive"] or not s["S5_stress_positive"]
                 or s["S6_beats_random"] is False or not full_pos)
    if all(v is not False for v in s.values()) and all(v is not None for k, v in s.items() if k != "S6_beats_random"):
        status = "shadow_candidate"
    elif hard_fail:
        status = "rejected"
    else:
        status = "inconclusive"
    return {"criteria": s, "status": status}


def control_summary(stats_list: list[dict]) -> dict:
    mn = np.array([s["mean_net"] for s in stats_list if s.get("mean_net") is not None])
    sh = np.array([s["sharpe"] for s in stats_list if s.get("sharpe") is not None])
    q = (lambda a, p: float(np.quantile(a, p)) if len(a) else None)
    return {"reps": len(stats_list), "mean_net_trade": {"p5": q(mn, 0.05), "p50": q(mn, 0.5), "p95": q(mn, 0.95)},
            "sharpe": {"p5": q(sh, 0.05), "p50": q(sh, 0.5), "p95": q(sh, 0.95)}}


def percentile_of(value: float | None, arr) -> float | None:
    arr = np.asarray([a for a in arr if a is not None], float)
    if value is None or not len(arr):
        return None
    return float(np.mean(arr < value))


def dsr_block(x, n_trials: float, var_sr: float) -> dict:
    return O.dsr(np.asarray(x, float), max(1.0, float(n_trials)), var_sr)


def write_series_csv(path: Path, tt, ser: dict) -> None:
    lines = ["date,gross_ret,net_ret"]
    for t, g, nt in zip(tt, ser["gross"], ser["net"]):
        lines.append(f"{iso(t)},{g:.10g},{nt:.10g}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
