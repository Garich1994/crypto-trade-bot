"""Семейства правил для исследования на MT5 (лонг и шорт).

Каждое семейство — функция `signals(bars, params) -> (long, short)` с булевыми массивами: True на баре t
означает, что условие выполнилось по ЗАКРЫТОМУ бару t; вход моделируется на открытии бара t+1.
Популярность семейства не является доводом: каждое проходит один и тот же протокол и отвергается при провале.

Сетки параметров намеренно малы (8–12 сочетаний на семейство): чем больше перебор, тем выше шанс
случайной «находки»; размер перебора учитывается поправкой на множественные проверки.
"""
from __future__ import annotations

import itertools
from dataclasses import dataclass

import numpy as np

from brokers.mt5.research import features as F
from brokers.mt5.servertime import eu_summer, us_summer

TF_SECONDS = {"1m": 60, "5m": 300, "15m": 900, "30m": 1800, "1h": 3600, "4h": 14400, "1d": 86400}

VERSION = "mt5-1"


@dataclass(frozen=True)
class Family:
    name: str
    label: str            # тип по классификации задания
    description: str
    grid: dict            # параметр -> значения
    intraday_only: bool = False
    pair: bool = False
    tfs: tuple = ()       # если задано — семейство исследуется ТОЛЬКО на этих таймфреймах
    exit_grid: dict | None = None   # если задано — сетка выходов семейства вместо общей EXIT_GRID

    def combos(self) -> list[dict]:
        keys = list(self.grid)
        return [dict(zip(keys, v)) for v in itertools.product(*(self.grid[k] for k in keys))]


#: выходы общие для всех одиночных семейств: стоп в ATR, цель как R:R (≥ 1.5 — как min_rr движка), время
EXIT_GRID = {"stop_atr": (1.5, 2.5), "rr": (1.5, 2.5)}
MAX_BARS = {"5m": 12, "15m": 32, "30m": 24, "1h": 48, "4h": 30, "1d": 20}


def _mask(b, long, short):
    v = F.valid(b)
    return np.nan_to_num(long, nan=0).astype(bool) & v, np.nan_to_num(short, nan=0).astype(bool) & v


def _gt(a, b_):
    with np.errstate(invalid="ignore"):
        return np.greater(a, b_)


def _lt(a, b_):
    with np.errstate(invalid="ignore"):
        return np.less(a, b_)


def _cross_up(x, y):
    return _gt(x, y) & ~_gt(np.r_[np.nan, x[:-1]], np.r_[np.nan, y[:-1]])


def _cross_dn(x, y):
    return _lt(x, y) & ~_lt(np.r_[np.nan, x[:-1]], np.r_[np.nan, y[:-1]])


# ---------------------------------------------------------------------------------------------- семейства
def trend_ema(b, p):
    f, s, t = F.ema(b, p["fast"]), F.ema(b, p["slow"]), F.ema(b, 200)
    return _mask(b, _cross_up(f, s) & _gt(b.c, t), _cross_dn(f, s) & _lt(b.c, t))


def mean_reversion_rsi(b, p):
    r, t = F.rsi(b, 2), F.ema(b, 200)
    return _mask(b, _lt(r, p["level"]) & _gt(b.c, t), _gt(r, 100 - p["level"]) & _lt(b.c, t))


def bollinger_reversion(b, p):
    m, s = F.sma(b, p["n"]), F.std(b, p["n"])
    er = F.efficiency(b, p["n"])
    calm = _lt(er, 0.3)                                     # только в «боковом» окне
    return _mask(b, _cross_up(b.c, m - p["k"] * s) & calm, _cross_dn(b.c, m + p["k"] * s) & calm)


def donchian_breakout(b, p):
    hi, lo = F.prev_max(b.h, p["n"]), F.prev_min(b.l, p["n"])
    return _mask(b, _gt(b.c, hi), _lt(b.c, lo))


def momentum(b, p):
    r = F.roc(b, p["n"])
    t = F.ema(b, 200)
    return _mask(b, _cross_up(r, np.full(len(b), p["thr"])) & _gt(b.c, t),
                 _cross_dn(r, np.full(len(b), -p["thr"])) & _lt(b.c, t))


def volatility_breakout(b, p):
    a = F.atr(b)
    pa = np.r_[np.nan, a[:-1]]
    rng = b.h - b.l
    with np.errstate(invalid="ignore", divide="ignore"):
        pos = (b.c - b.l) / np.where(rng > 0, rng, np.nan)
    wide = _gt(rng, p["k"] * pa)
    return _mask(b, wide & _gt(pos, 0.75), wide & _lt(pos, 0.25))


def market_structure(b, p):
    h1, h2, l1, l2 = F.swings(b, p["w"])
    up = _gt(h1, h2) & _gt(l1, l2)                         # повышающиеся максимумы и минимумы
    dn = _lt(h1, h2) & _lt(l1, l2)
    return _mask(b, up & _cross_up(b.c, h1), dn & _cross_dn(b.c, l1))


def support_resistance(b, p):
    h1, _, l1, _ = F.swings(b, p["w"])
    a = F.atr(b)
    near_s = _lt(b.l, l1 + p["touch"] * a) & _gt(b.c, l1) & _gt(b.c, b.o)
    near_r = _gt(b.h, h1 - p["touch"] * a) & _lt(b.c, h1) & _lt(b.c, b.o)
    return _mask(b, near_s, near_r)


def supply_demand(b, p):
    """Зона спроса: бар-основание перед импульсом вверх (тело ≥ k·ATR). Вход при первом возврате к зоне
    в течение `life` баров и закрытии выше зоны. Зона предложения — зеркально."""
    a = F.atr(b)
    body = b.c - b.o
    n = len(b)
    long = np.zeros(n, bool)
    short = np.zeros(n, bool)
    imp_up = np.flatnonzero(_gt(body, p["k"] * a))
    imp_dn = np.flatnonzero(_lt(body, -p["k"] * a))
    for i in imp_up:
        if i < 1:
            continue
        zl, zh = b.l[i - 1], max(b.o[i - 1], b.c[i - 1])
        for t in range(i + 2, min(n, i + 1 + p["life"])):
            if b.l[t] <= zh:
                if b.l[t] >= zl and b.c[t] > zh:
                    long[t] = True
                break
    for i in imp_dn:
        if i < 1:
            continue
        zh, zl = b.h[i - 1], min(b.o[i - 1], b.c[i - 1])
        for t in range(i + 2, min(n, i + 1 + p["life"])):
            if b.h[t] >= zl:
                if b.h[t] <= zh and b.c[t] < zl:
                    short[t] = True
                break
    return _mask(b, long, short)


def liquidity_sweep(b, p):
    lo, hi = F.prev_min(b.l, p["n"]), F.prev_max(b.h, p["n"])
    return _mask(b, _lt(b.l, lo) & _gt(b.c, lo), _gt(b.h, hi) & _lt(b.c, hi))


def price_action(b, p):
    po, pc = np.r_[np.nan, b.o[:-1]], np.r_[np.nan, b.c[:-1]]
    t = F.ema(b, p["trend"])
    bull = _lt(pc, po) & _gt(b.c, b.o) & _gt(b.c, po) & _lt(b.o, pc)      # бычье поглощение
    bear = _gt(pc, po) & _lt(b.c, b.o) & _lt(b.c, po) & _gt(b.o, pc)
    return _mask(b, bull & _gt(b.c, t), bear & _lt(b.c, t))


def _session_open_utc(day_start_utc: np.ndarray, session: str) -> np.ndarray:
    if session == "london":                                   # 08:00 Лондона: 08:00 UTC зимой, 07:00 летом
        return np.array([d + (7 if eu_summer(d + 7 * 3600) else 8) * 3600 for d in day_start_utc])
    return np.array([d + (13 if us_summer(d + 13 * 3600) else 14) * 3600 + 1800 for d in day_start_utc])  # 09:30 NY


def session_orb(b, p):
    """Пробой диапазона первых `range_min` минут сессии (Лондон/Нью-Йорк, с учётом перехода на летнее время
    каждой страны), только в течение `window_h` часов после открытия, не более одного входа в день."""
    n = len(b)
    long = np.zeros(n, bool)
    short = np.zeros(n, bool)
    tf_s = TF_SECONDS.get(b.tf) or 3600                      # по имени таймфрейма (не по будущим барам ряда)
    day = b.t // 86400
    days = np.unique(day)
    opens = _session_open_utc(days * 86400, p["session"])
    idx_day = np.searchsorted(days, day)
    o_t = opens[idx_day]
    in_range = (b.t >= o_t) & (b.t + tf_s <= o_t + p["range_min"] * 60)
    after = (b.t >= o_t + p["range_min"] * 60) & (b.t < o_t + p["window_h"] * 3600)
    for d in np.unique(day[after]):
        sel = np.flatnonzero(day == d)
        r = sel[in_range[sel]]
        if len(r) < max(1, p["range_min"] * 60 // tf_s):
            continue                                          # нет полного диапазона (выходной, пропуск)
        hi, lo = b.h[r].max(), b.l[r].min()
        for t in sel[after[sel]]:
            if b.c[t] > hi:
                long[t] = True
                break
            if b.c[t] < lo:
                short[t] = True
                break
    return _mask(b, long, short)


def mtf_trend(b, p):
    """Тренд старшего таймфрейма (EMA дневных закрытий ЗАВЕРШЁННЫХ дней) + откат на рабочем: RSI(14)
    возвращается из зоны отката в направлении тренда."""
    d_ema, d_close = F.daily_close_ema(b, p["d_ema"])
    up, dn = _gt(d_close, d_ema), _lt(d_close, d_ema)
    r = F.rsi(b, 14)
    return _mask(b, up & _cross_up(r, np.full(len(b), p["pull"])),
                 dn & _cross_dn(r, np.full(len(b), 100 - p["pull"])))


def regime_switch(b, p):
    """Режим по коэффициенту эффективности: направленный — пробой Дончиана, боковой — RSI(2)-возврат."""
    er = F.efficiency(b, p["er_n"])
    trend = _gt(er, p["er_thr"])
    dl, ds = donchian_breakout(b, {"n": 20})
    ml, ms = mean_reversion_rsi(b, {"level": 10})
    return _mask(b, (trend & dl) | (~trend & ml), (trend & ds) | (~trend & ms))


def scalping_m5(b, p):
    """Скальпинг M5: короткий откат RSI(3) в крайнюю зону ПО направлению EMA(100), только в ликвидные часы
    (`hours`: Лондон 07–16 UTC или пересечение Лондон/Нью-Йорк 12–16 UTC). Спред и проскальзывание здесь
    съедают большую часть хода — именно это и проверяется."""
    hr = (b.t // 3600) % 24
    lo_h, hi_h = (12, 16) if p["hours"] == "overlap" else (7, 16)
    live = (hr >= lo_h) & (hr < hi_h)
    r, t = F.rsi(b, 3), F.ema(b, 100)
    return _mask(b, live & _lt(r, p["level"]) & _gt(b.c, t), live & _gt(r, 100 - p["level"]) & _lt(b.c, t))


#: положительно коррелированные пары для семейства correlation_divergence (одна нога — сам инструмент)
CORR_PEERS = {"EURUSD": "GBPUSD", "GBPUSD": "EURUSD", "AUDUSD": "NZDUSD", "NZDUSD": "AUDUSD",
              "XAUUSD": "XAGUSD", "XAGUSD": "XAUUSD", "EURJPY": "GBPJPY", "GBPJPY": "EURJPY"}
CORR_WINDOW = 100


def _peer_close(b) -> np.ndarray | None:
    """Закрытия коррелированного инструмента на ТЕХ ЖЕ барах (точное совпадение времени), иначе NaN."""
    peer = CORR_PEERS.get(b.symbol)
    uni = b.cache.get("universe") or {}
    if peer is None or peer not in uni:
        return None
    pb = uni[peer]
    i = np.searchsorted(pb.t, b.t, side="right") - 1
    ok = (i >= 0) & (pb.t[np.clip(i, 0, None)] == b.t)
    out = np.full(len(b), np.nan)
    out[ok] = pb.c[i[ok]]
    return out


def correlation_divergence(b, p):
    """Корреляция: инструмент отстал от коррелированного соседа. При корреляции доходностей за 100 баров
    ≥ `corr` и расхождении n-барных доходностей (z-оценка по 100 барам) за пределами ±z_in — сделка ТОЛЬКО
    по отставшему инструменту в сторону соседа (догоняющее движение). Без соседа — условий нет."""
    pc = _peer_close(b)
    n = len(b)
    if pc is None:
        z = np.zeros(n, bool)
        return _mask(b, z, z)
    import pandas as pd
    la, lb = np.log(b.c), np.log(pc)
    ra, rb = pd.Series(np.r_[np.nan, np.diff(la)]), pd.Series(np.r_[np.nan, np.diff(lb)])
    corr = ra.rolling(CORR_WINDOW, min_periods=CORR_WINDOW).corr(rb).to_numpy()
    k = p["n"]
    d = pd.Series((la - np.r_[np.full(k, np.nan), la[:-k]]) - (lb - np.r_[np.full(k, np.nan), lb[:-k]]))
    z = ((d - d.rolling(CORR_WINDOW, min_periods=CORR_WINDOW).mean())
         / d.rolling(CORR_WINDOW, min_periods=CORR_WINDOW).std()).to_numpy()
    hi = _gt(corr, p["corr"])
    return _mask(b, hi & _lt(z, -p["z_in"]), hi & _gt(z, p["z_in"]))


def _month_start(b) -> np.ndarray:
    """True на ПЕРВОМ баре нового календарного месяца (UTC) — известно на этом баре без следующих баров."""
    import time as _t
    m = np.array([_t.gmtime(int(x)).tm_mon for x in b.t])
    return np.r_[False, m[1:] != m[:-1]]


def tsmom(b, p):
    """Time-series momentum (Moskowitz, Ooi, Pedersen 2012): раз в месяц — в сторону знака доходности
    инструмента за `lb` баров. Экономика: медленное включение информации и хеджирующие потоки создают
    продолжение трендов на горизонтах 1–12 месяцев во многих классах активов."""
    r = F.roc(b, p["lb"])
    ms = _month_start(b)
    return _mask(b, ms & _gt(r, 0), ms & _lt(r, 0))


def _universe_returns(b, lb: int) -> tuple[np.ndarray, np.ndarray] | None:
    """Доходности за lb баров всех инструментов вселенной на ТЕХ ЖЕ барах (точное совпадение времени)."""
    uni = b.cache.get("universe") or {}
    if len(uni) < 3:
        return None
    cols = []
    for s, x in sorted(uni.items()):
        i = np.searchsorted(x.t, b.t, side="right") - 1
        ok = (i >= 0) & (x.t[np.clip(i, 0, None)] == b.t)
        rr = np.full(len(b), np.nan)
        rx = F.roc(x, lb)
        rr[ok] = rx[i[ok]]
        cols.append(rr)
    return np.vstack(cols), np.array(sorted(uni))


def xsmom(b, p):
    """Cross-sectional momentum (Jegadeesh, Titman 1993; Asness, Moskowitz, Pedersen 2013 — валюты и сырьё):
    раз в месяц инструмент из верхней доли `q` вселенной по доходности за `lb` баров — лонг, из нижней — шорт.
    Нужна вселенная ≥ 6 инструментов с котировкой на этом баре."""
    ur = _universe_returns(b, p["lb"])
    n = len(b)
    if ur is None:
        z = np.zeros(n, bool)
        return _mask(b, z, z)
    mat, names = ur
    me = int(np.flatnonzero(names == b.symbol)[0]) if b.symbol in names else None
    ms = _month_start(b)
    long = np.zeros(n, bool)
    short = np.zeros(n, bool)
    if me is None:
        return _mask(b, long, short)
    for t in np.flatnonzero(ms):
        col = mat[:, t]
        ok = np.isfinite(col)
        if ok.sum() < 6 or not ok[me]:
            continue
        rank = (col[ok] < col[me]).sum() / (ok.sum() - 1)          # доля инструментов ниже этого
        long[t] = rank >= 1 - p["q"]
        short[t] = rank <= p["q"]
    return _mask(b, long, short)


FAMILIES: dict[str, tuple[Family, object]] = {}
#: семейства, которым для условия нужна вся вселенная инструментов (отдел загружает её целиком)
NEEDS_UNIVERSE = {"xsmom"}


def _reg(fam: Family, fn):
    FAMILIES[fam.name] = (fam, fn)


_reg(Family("trend_ema", "Trend Following", "пересечение EMA в направлении EMA200",
            {"fast": (20, 50), "slow": (100, 200)}), trend_ema)
_reg(Family("mean_reversion_rsi", "Mean Reversion", "RSI(2) в крайней зоне по направлению EMA200",
            {"level": (5, 10, 20)}), mean_reversion_rsi)
_reg(Family("bollinger_reversion", "Mean Reversion", "возврат внутрь полос Боллинджера в боковом режиме",
            {"n": (20, 50), "k": (2.0, 2.5)}), bollinger_reversion)
_reg(Family("donchian_breakout", "Breakout", "закрытие за пределами канала Дончиана",
            {"n": (20, 55, 100)}), donchian_breakout)
_reg(Family("momentum", "Momentum", "изменение цены за n баров выше порога по направлению EMA200",
            {"n": (20, 60), "thr": (0.01, 0.03)}), momentum)
_reg(Family("volatility_breakout", "Volatility Breakout", "широкий бар (диапазон ≥ k·ATR) с закрытием у края",
            {"k": (1.5, 2.0, 2.5)}), volatility_breakout)
_reg(Family("market_structure", "Market Structure", "слом структуры: пробой последнего свинга при HH/HL",
            {"w": (3, 5)}), market_structure)
_reg(Family("support_resistance", "Support/Resistance", "отбой от подтверждённого свинг-уровня",
            {"w": (3, 5), "touch": (0.1, 0.3)}), support_resistance)
_reg(Family("supply_demand", "Supply/Demand", "возврат к основанию импульса",
            {"k": (1.5, 2.0), "life": (20, 60)}), supply_demand)
_reg(Family("liquidity_sweep", "Liquidity", "вынос n-барного экстремума с возвратом",
            {"n": (20, 50)}), liquidity_sweep)
_reg(Family("price_action", "Price Action", "поглощение по направлению тренда", {"trend": (50, 200)}),
     price_action)
_reg(Family("session_orb", "Session Trading", "пробой диапазона открытия сессии (DST каждой страны)",
            {"session": ("london", "newyork"), "range_min": (30, 60), "window_h": (3,)}, intraday_only=True),
     session_orb)
_reg(Family("mtf_trend", "Multi-Timeframe", "тренд D1 + откат RSI на рабочем таймфрейме",
            {"d_ema": (20, 50), "pull": (35, 40)}, intraday_only=True), mtf_trend)
_reg(Family("regime_switch", "Market Regime", "переключение пробой/возврат по коэффициенту эффективности",
            {"er_n": (20, 50), "er_thr": (0.3, 0.4)}), regime_switch)
_reg(Family("scalping_m5", "Scalping", "откат RSI(3) по EMA(100) в ликвидные часы, M5, выход ≤ 1 часа",
            {"level": (10, 20), "hours": ("london", "overlap")}, tfs=("5m",)), scalping_m5)
_reg(Family("correlation_divergence", "Correlation", "отставание от коррелированного соседа, сделка по отставшему",
            {"n": (5, 20), "z_in": (1.5, 2.0), "corr": (0.6,)}, tfs=("1h", "4h", "1d")), correlation_divergence)

_reg(Family("tsmom", "Multi-Asset Time-Series Momentum", "раз в месяц по знаку доходности за lb баров",
            {"lb": (63, 126, 252)}, tfs=("1d",)), tsmom)
_reg(Family("xsmom", "Cross-Sectional Momentum", "раз в месяц: верхняя/нижняя доля вселенной по доходности",
            {"lb": (63, 126, 252), "q": (0.3,)}, tfs=("1d",)), xsmom)

#: статистический арбитраж / корреляции — пары с исполнимостью обеих ног (см. simulator.simulate_pair)
PAIRS = {"pair_audnzd": ("AUDUSD", "NZDUSD"), "pair_xauxag": ("XAUUSD", "XAGUSD"), "pair_eurgbp": ("EURUSD", "GBPUSD")}
PAIR_FAMILY = Family("stat_arb_pairs", "Statistical Arbitrage / Correlation",
                     "z-оценка логарифма отношения двух коррелированных инструментов, обе ноги с издержками",
                     {"n": (60, 120), "z_in": (2.0, 2.5)}, pair=True)
PAIR_EXIT = {"z_out": 0.0, "z_stop": 4.0}
PAIR_MAX_BARS = {"1h": 120, "4h": 60, "1d": 30}


def combos(fam: Family) -> list[dict]:
    if fam.pair:
        return fam.combos()
    eg = fam.exit_grid or EXIT_GRID
    ex = [dict(zip(eg, v)) for v in itertools.product(*eg.values())]
    return [{**c, **e} for c in fam.combos() for e in ex]


# ============================================================================================== HTF-фильтр
# Пакет 2026-12-09 (ветка trading/research-mtf). Новые семейства-обёртки: условие СУЩЕСТВУЮЩЕГО семейства на
# рабочем таймфрейме принимается только в сторону тренда старшего таймфрейма (D1 или W1). Исходники
# существующих функций семейств, признаков, симулятора и модели издержек не меняются.
#
# * Старший бар собирается из баров рабочего таймфрейма по СЕРВЕРНЫМ суткам (1d) или неделям с воскресенья
#   (1w) — как D1/W1 MetaQuotes-Demo (сверка H1→D1 по серверным суткам: 0 расхождений, QUANT_INTELLIGENCE §2).
#   Своих данных старшего таймфрейма обёртке не нужно, поэтому усечение истории (lookahead.py) проверяет и
#   контекст: он считается заново по усечённым барам.
# * Контекст на рабочем баре t — только старший бар, ЗАКРЫТЫЙ к закрытию бара t (`mtf.htf_index`); тренд —
#   `mtf.trend_context` (закрытие выше/ниже EMA(50) и наклон EMA); первые 50 старших баров — без контекста
#   (EMA ещё не установилась). Незакрытый старший бар (текущие сутки/неделя) не используется.
# * Выходы — R:R владельца: не меньше 2, цель 3; стоп 1.5 или 2.5 ATR рабочего таймфрейма.

HTF_EMA = 50
HTF_SERVER = "MetaQuotes-Demo"
HTF_EXIT_GRID = {"stop_atr": (1.5, 2.5), "rr": (2.0, 3.0)}
_DAY = 86400


def _server_offset(t: np.ndarray, server: str = HTF_SERVER) -> np.ndarray:
    """Сдвиг времени сервера относительно UTC для каждого момента (как ServerTZ.offset_at_utc), векторно."""
    import calendar

    from brokers.mt5 import servertime as ST
    winter, summer, rule = ST.MODELS[server]
    if rule != "eu":
        raise KeyError(f"правило перехода {rule!r} для {server} не поддержано")
    t = np.asarray(t, dtype=np.int64)
    yr = t.astype("datetime64[s]").astype("datetime64[Y]").astype(np.int64) + 1970
    ys = np.unique(yr)
    a = np.array([calendar.timegm((int(y), 3, ST._last_sunday(int(y), 3), 1, 0, 0)) for y in ys], dtype=np.int64)
    z = np.array([calendar.timegm((int(y), 10, ST._last_sunday(int(y), 10), 1, 0, 0)) for y in ys], dtype=np.int64)
    k = np.searchsorted(ys, yr)
    return np.where((t >= a[k]) & (t < z[k]), summer, winter).astype(np.int64)


def _server_to_utc(s: np.ndarray, server: str = HTF_SERVER) -> np.ndarray:
    """Серверное время («как будто UTC») → UTC (как ServerTZ.to_utc), векторно."""
    from brokers.mt5 import servertime as ST
    winter, summer, _ = ST.MODELS[server]
    s = np.asarray(s, dtype=np.int64)
    u = s - summer
    return np.where(_server_offset(u, server) == summer, u, s - winter).astype(np.int64)


def htf_bars(b, htf: str) -> F.Bars:
    """Бары старшего таймфрейма из баров `b`: серверные сутки (1d) или недели с воскресенья (1w). Время бара —
    начало суток/недели сервера в UTC. Последний бар ряда может быть незавершённым — контекст его не берёт."""
    key = f"htf_bars_{htf}"
    if key not in b.cache:
        if htf not in ("1d", "1w"):
            raise ValueError(f"старший таймфрейм {htf} не поддержан")
        day = (b.t + _server_offset(b.t)) // _DAY
        g = day if htf == "1d" else day - (day + 4) % 7     # 1970-01-01 — четверг: (day + 4) % 7 == 0 — воскресенье
        first = np.flatnonzero(np.r_[True, g[1:] != g[:-1]])
        last = np.r_[first[1:] - 1, len(b) - 1]
        b.cache[key] = F.Bars(b.symbol, htf, _server_to_utc(g[first] * _DAY), b.o[first].copy(),
                              np.maximum.reduceat(b.h, first), np.minimum.reduceat(b.l, first), b.c[last].copy(),
                              np.zeros(len(first)))
    return b.cache[key]


def htf_trend(b, htf: str, n: int = HTF_EMA) -> np.ndarray:
    """Направление старшего таймфрейма на закрытии каждого рабочего бара: +1, −1 или 0 (нет закрытого старшего
    бара, EMA не установилась или тренда нет)."""
    key = f"htf_trend_{htf}_{n}"
    if key not in b.cache:
        from brokers.mt5 import mtf as M                    # mtf импортирует этот модуль — импорт при вызове
        hb = htf_bars(b, htf)
        tr = M.trend_context(hb, n).copy()
        tr[:n] = 0
        j = M.htf_index(b.t, b.tf, hb.t, htf)
        b.cache[key] = np.where(j >= 0, tr[np.clip(j, 0, None)], 0)
    return b.cache[key]


def _htf_filtered(b, sig, htf: str):
    long, short = sig
    ctx = htf_trend(b, htf)
    return long & (ctx > 0), short & (ctx < 0)


def htf_d1_volatility_breakout(b, p):
    return _htf_filtered(b, volatility_breakout(b, p), "1d")


def htf_d1_supply_demand(b, p):
    return _htf_filtered(b, supply_demand(b, p), "1d")


def htf_d1_donchian_breakout(b, p):
    return _htf_filtered(b, donchian_breakout(b, p), "1d")


def htf_d1_market_structure(b, p):
    return _htf_filtered(b, market_structure(b, p), "1d")


def htf_d1_liquidity_sweep(b, p):
    return _htf_filtered(b, liquidity_sweep(b, p), "1d")


def htf_w1_volatility_breakout(b, p):
    return _htf_filtered(b, volatility_breakout(b, p), "1w")


def htf_w1_supply_demand(b, p):
    return _htf_filtered(b, supply_demand(b, p), "1w")


def htf_w1_donchian_breakout(b, p):
    return _htf_filtered(b, donchian_breakout(b, p), "1w")


def htf_w1_market_structure(b, p):
    return _htf_filtered(b, market_structure(b, p), "1w")


def htf_w1_liquidity_sweep(b, p):
    return _htf_filtered(b, liquidity_sweep(b, p), "1w")


#: отпечаток правила обёртки (desk.rule_hash) включает исходник базового семейства и всего контекста
HTF_RULE_DEPS = tuple(f"brokers.mt5.research.families:{f}" for f in
                      ("_htf_filtered", "htf_trend", "htf_bars", "_server_offset", "_server_to_utc")) + (
    "brokers.mt5.mtf:htf_index", "brokers.mt5.mtf:trend_context", "brokers.mt5.servertime")
#: семейство-обёртка → (базовое семейство, старший таймфрейм, рабочие таймфреймы)
HTF_FAMILIES = {}


def _reg_htf(fn, base: str, htf: str, tfs: tuple) -> None:
    fam0 = FAMILIES[base][0]
    fn.rule_deps = (f"brokers.mt5.research.families:{base}",) + HTF_RULE_DEPS
    HTF_FAMILIES[fn.__name__] = (base, htf, tfs)
    _reg(Family(fn.__name__, f"{fam0.label} + HTF {htf.upper()}",
                f"{fam0.description}; только по тренду {htf.upper()} (EMA{HTF_EMA} закрытого старшего бара)",
                dict(fam0.grid), tfs=tfs, exit_grid=HTF_EXIT_GRID), fn)


for _fn, _base in ((htf_d1_volatility_breakout, "volatility_breakout"), (htf_d1_supply_demand, "supply_demand"),
                   (htf_d1_donchian_breakout, "donchian_breakout"), (htf_d1_market_structure, "market_structure"),
                   (htf_d1_liquidity_sweep, "liquidity_sweep")):
    _reg_htf(_fn, _base, "1d", ("30m", "1h", "4h"))
for _fn, _base in ((htf_w1_volatility_breakout, "volatility_breakout"), (htf_w1_supply_demand, "supply_demand"),
                   (htf_w1_donchian_breakout, "donchian_breakout"), (htf_w1_market_structure, "market_structure"),
                   (htf_w1_liquidity_sweep, "liquidity_sweep")):
    _reg_htf(_fn, _base, "1w", ("4h",))


# ============================================================================================== intraday cost
# Пакет 2026-12-09 (ветка trading/research-intraday): новые семейства с структурным стопом / стопом H4 на недорогих
# инструментах и варианты сопровождения — `brokers/mt5/research/intraday.py` (прежние функции не меняются).
from brokers.mt5.research import intraday as _intraday  # noqa: E402

_intraday.register()
