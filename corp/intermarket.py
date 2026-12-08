"""Intermarket Intelligence Engine: межрыночные связи как чистое вычисление над входной структурой.

Модуль НЕ ходит в сеть, НЕ пишет в базы и НЕ зависит от того, какие сборщики данных установлены. На вход —
словарь рядов:

    series = {name: {"kind": "price" | "index" | "fx" | "yield_pct" | "rate_pct",
                     "calendar": "crypto_24x7" | "us_equity" | "us_treasury" | "fx_24x5" | "monthly",
                     "points": [(obs, value, known_by_ms), ...],
                     # необязательно: "label", "source", "store_id", "notes"
                     }}

obs — дата наблюдения "YYYY-MM-DD", месяц "YYYY-MM" / "YYYYMmm" (как у World Bank) или мс UTC (начало суток
свечи). known_by_ms — момент, когда значение стало известно системе (версия из MacroStore, закрытие свечи).

Правила честной истории (подробно — docs/INTERMARKET.md):
- всё, что стало известно ПОЗЖЕ as_of_ms, отбрасывается внутри run() (и учитывается в отчёте), даже если
  вызывающий код передал такие точки;
- сетка: рабочие дни (пн–пт, UTC) для дневных пар и последние календарные дни месяцев для месячных пар;
  день d «закрыт» в момент (d + 1) · 86 400 000 мс; в сетку попадают только закрытые к as_of дни;
- режим выравнивания "availability" (по умолчанию): значение пригодно в день d, только если
  max(конец периода наблюдения, known_by_ms) ≤ конец дня d. Месячное значение никогда не попадает внутрь своего
  месяца (конец периода = конец месяца) и появляется не раньше known_by;
- режим "observation": значение ставится на дату наблюдения (для месяца — на его конец), но используется только
  версия, известная к as_of. Это описание связи «задним числом», а не то, что было известно в реальном времени;
- перенос последнего значения вперёд (forward fill) — не дальше max_gap_days календарных дней от конца периода
  наблюдения; всё, что старше, считается пропуском. Количества fresh / filled / stale / superseded — в отчёте;
- цены, индексы, валютные курсы → логарифмические доходности; доходности облигаций и ставки → первые разности
  в базисных пунктах (доходность — не цена, процентное изменение доходности не считается никогда).

Статистика: скользящая корреляция с доверительными интервалами Фишера по эффективному размеру выборки (поправка
Бартлетта на автокорреляцию), корреляция всей выборки с интервалом блочного бутстрепа (moving block bootstrap,
seed фиксирован и записан), лаговая корреляция с нулевым распределением круговых сдвигов и поправкой на
множественное тестирование (Holm / Benjamini–Hochberg по лагам и парам), корреляция по режимам волатильности и
risk-on/risk-off (пороги без заглядывания вперёд), относительная сила и межрыночные расхождения.

Все результаты — описательные наблюдения о статистической связи/корреляции. Это не причинность, не прогноз и не
рекомендация к сделке.
"""
from __future__ import annotations

import bisect
import calendar as _calendar
import copy
import math
import re
import zlib
from datetime import date, timedelta
from statistics import NormalDist

import numpy as np

from strategy_lab.stats import benjamini_hochberg, block_len, holm, spearman

VERSION = 1
DAY_MS = 86_400_000
_EPOCH = date(1970, 1, 1)
LOG_KINDS = ("price", "index", "fx")
BP_KINDS = ("yield_pct", "rate_pct")
CALENDARS = ("crypto_24x7", "us_equity", "us_treasury", "fx_24x5", "monthly")

DISCLAIMER = ("Отчёт описывает статистическую связь (корреляцию) между рядами на исторических данных. Корреляция "
              "не означает причинность, не является прогнозом и не является рекомендацией совершать сделки. "
              "Связи между рынками нестабильны и меняются со временем; p-value и интервалы описывают только "
              "использованную выборку и принятые допущения.")

DEFAULT_PARAMS: dict = {
    "alignment": "availability",                       # availability | observation
    "lookback_days": {"daily": 1100, "monthly": 3700},
    "max_gap_days": {"daily": 5, "monthly": 45},       # предел переноса значения вперёд, календарные дни
    "min_obs": {"daily": 60, "monthly": 24},
    "windows": {"daily": (30, 90, 250), "monthly": (12, 36)},
    "rolling_min_frac": 0.8,
    "rolling_history_step": {"daily": 21, "monthly": 1},
    "rolling_history_max": 60,
    "acf_max_lag": 10,
    "bootstrap_B": 1000,
    "seed": 20261208,
    "alpha": 0.05,
    "correction": "holm",                              # holm | bh — по нему ставится флаг significant
    "max_lag": {"daily": 10, "monthly": 3},
    "null_min": 50,                                    # минимум круговых сдвигов для нулевого распределения
    "vol_ref": "BTC",
    "vol_window": {"daily": 30, "monthly": 6},
    "vol_min_history": {"daily": 60, "monthly": 12},
    "risk_proxies": (("SP500", 1), ("NASDAQ", 1), ("USD_BROAD", -1)),
    "risk_window": {"daily": 20, "monthly": 3},
    "regime_min_obs": {"daily": 30, "monthly": 8},
    "rs_lookbacks": {"daily": (20, 60, 120), "monthly": (1, 3, 6)},
    "div_horizon": {"daily": 5, "monthly": 1},
    "div_std_window": {"daily": 60, "monthly": 12},
    "div_history": {"daily": 250, "monthly": 36},
    "div_threshold": 2.0,
}

# Производные ряды: считаются на сетке из уровней компонент (спред — в п.п., дальше — разности в б.п.).
DEFAULT_DERIVED: dict = {
    "UST_2S10S": {"op": "spread", "a": "UST_10Y", "b": "UST_2Y", "kind": "yield_pct",
                  "label": "Наклон кривой UST 2s10s: доходность 10Y минус 2Y, п.п."},
    "BREAKEVEN_5Y": {"op": "spread", "a": "UST_5Y", "b": "UST_REAL_5Y", "kind": "yield_pct",
                     "label": "Инфляционные ожидания 5 лет (breakeven): номинальная 5Y минус реальная 5Y, п.п."},
    "US2Y_MINUS_EUR": {"op": "spread", "a": "UST_2Y", "b": "EUR_SHORT_RATE", "kind": "rate_pct",
                       "label": "Разница ставок: UST 2Y минус краткосрочная ставка в евро (прокси), п.п."},
}

_WB_NOTE = ("World Bank (Pink Sheet) публикует СРЕДНЕМЕСЯЧНЫЕ цены: изменение средних сглажено и не равно "
            "изменению цен закрытия месяца; корреляция со скоростью смещена.")
_PAXG_NOTE = ("PAXG — токен, обеспеченный золотом (прокси золота), а не спот-цена золота: возможны премия/дисконт, "
              "риск эмитента и иная ликвидность; торгуется 24/7.")
_H10_NOTE = ("Fed H.10 публикуется раз в неделю: в режиме availability дневные значения доступны с задержкой "
             "до недели, и часть дней сетки может оказаться пропуском.")

DEFAULT_PAIRS: list = [
    {"id": "btc_paxg", "a": "BTC", "b": "PAXG", "rs": True, "label": "BTC – золото (токен-прокси PAXG), день",
     "notes": [_PAXG_NOTE]},
    {"id": "btc_gold_monthly", "a": "BTC", "b": "GOLD_WB", "rs": True,
     "label": "BTC – золото (World Bank, месяц)", "notes": [_WB_NOTE]},
    {"id": "btc_nasdaq", "a": "BTC", "b": "NASDAQ", "rs": True, "label": "BTC – Nasdaq Composite, день",
     "notes": ["Индексные данные на сервере могут отсутствовать: тогда пара помечается unavailable."]},
    {"id": "btc_sp500", "a": "BTC", "b": "SP500", "rs": True, "label": "BTC – S&P 500, день",
     "notes": ["Индексные данные на сервере могут отсутствовать: тогда пара помечается unavailable."]},
    {"id": "gold_usd", "a": "PAXG", "b": "USD_BROAD", "label": "Золото (PAXG) – широкий индекс доллара (Fed H.10)",
     "notes": [_PAXG_NOTE, _H10_NOTE]},
    {"id": "gold_usd_monthly", "a": "GOLD_WB", "b": "USD_BROAD", "label": "Золото (World Bank) – индекс доллара, месяц",
     "notes": [_WB_NOTE]},
    {"id": "gold_real10y", "a": "PAXG", "b": "UST_REAL_10Y", "label": "Золото (PAXG) – реальная доходность UST 10Y",
     "notes": [_PAXG_NOTE, "Реальная доходность — разности в б.п., не проценты изменения."]},
    {"id": "gold_real10y_monthly", "a": "GOLD_WB", "b": "UST_REAL_10Y",
     "label": "Золото (World Bank) – реальная доходность UST 10Y, месяц", "notes": [_WB_NOTE]},
    {"id": "silver_copper", "a": "SILVER_WB", "b": "COPPER_WB", "rs": True,
     "label": "Серебро – медь (прокси промышленного спроса), месяц",
     "notes": [_WB_NOTE, "Медь — грубый прокси промышленного спроса; связь не изолирует его от других факторов."]},
    {"id": "oil_breakeven", "a": "WTI", "b": "BREAKEVEN_5Y",
     "label": "Нефть WTI – инфляционные ожидания 5Y (breakeven)",
     "notes": ["Breakeven = номинальная 5Y минус реальная 5Y; содержит премии за ликвидность TIPS и инфл. риск.",
               "EIA обновляет файл спот-цен еженедельно: в режиме availability дневные значения — с задержкой."]},
    {"id": "ust10y_btc", "a": "UST_10Y", "b": "BTC", "label": "Изменения доходности UST 10Y (б.п.) – BTC",
     "notes": []},
    {"id": "curve_2s10s_btc", "a": "UST_2S10S", "b": "BTC", "label": "Наклон кривой 2s10s (б.п.) – BTC",
     "notes": ["Уровень наклона кривой — в разделе levels; корреляция считается по изменениям в б.п."]},
    {"id": "eurusd_rate_diff", "a": "EURUSD", "b": "US2Y_MINUS_EUR",
     "label": "EUR/USD – разница ставок (UST 2Y минус ставка в евро)",
     "notes": ["Сроки не совпадают (2 года против краткосрочной ставки) — грубый прокси дифференциала ставок."]},
]

# Каталог для сборщика входной структуры. store_id совпадают с series_id каталога corp/instruments.py (Treasury,
# H.10, EIA, World Bank); BTC/PAXG — свечи Gemini из HistoryStore (PAXG пока не собирается). Индексы акций и
# ставка в евро — заглушки: таких рядов нет, пары с ними будут unavailable. Отсутствующий в хранилище ряд →
# пустые points → unavailable (см. docs/INTERMARKET.md).
DEFAULT_CATALOG: dict = {
    "BTC": {"origin": "history", "source": "gemini", "market": "spot", "symbol": "BTCUSD", "kind": "price",
            "calendar": "crypto_24x7", "label": "Bitcoin, дневные закрытия (Gemini)"},
    "PAXG": {"origin": "history", "source": "gemini", "market": "spot", "symbol": "PAXGUSD", "kind": "price",
             "calendar": "crypto_24x7", "label": "PAX Gold — токен-прокси золота (Gemini)"},
    "GOLD_WB": {"origin": "macro", "store_id": "WB_GOLD_M", "kind": "price", "calendar": "monthly",
                "label": "Золото, среднемесячная цена (World Bank)"},
    "SILVER_WB": {"origin": "macro", "store_id": "WB_SILVER_M", "kind": "price", "calendar": "monthly",
                  "label": "Серебро, среднемесячная цена (World Bank)"},
    "COPPER_WB": {"origin": "macro", "store_id": "WB_COPPER_M", "kind": "price", "calendar": "monthly",
                  "label": "Медь, среднемесячная цена (World Bank)"},
    "WTI": {"origin": "macro", "store_id": "EIA_WTI_SPOT", "kind": "price", "calendar": "us_equity",
            "label": "Нефть WTI, спот (EIA)"},
    "BRENT": {"origin": "macro", "store_id": "EIA_BRENT_SPOT", "kind": "price", "calendar": "us_equity",
              "label": "Нефть Brent, спот (EIA)"},
    "HENRY_HUB": {"origin": "macro", "store_id": "EIA_HENRYHUB_SPOT", "kind": "price", "calendar": "us_equity",
                  "label": "Природный газ Henry Hub, спот (EIA)"},
    "USD_BROAD": {"origin": "macro", "store_id": "H10_USD_BROAD_NOMINAL", "kind": "index", "calendar": "fx_24x5",
                  "label": "Широкий номинальный индекс доллара (Fed H.10)"},
    "EURUSD": {"origin": "macro", "store_id": "H10_EURUSD", "kind": "fx", "calendar": "fx_24x5",
               "label": "EUR/USD, USD за 1 EUR (Fed H.10)"},
    "UST_2Y": {"origin": "macro", "store_id": "UST_YLD_NOM_2Y", "kind": "yield_pct", "calendar": "us_treasury",
               "label": "UST 2Y, номинальная доходность, % (U.S. Treasury)"},
    "UST_5Y": {"origin": "macro", "store_id": "UST_YLD_NOM_5Y", "kind": "yield_pct", "calendar": "us_treasury",
               "label": "UST 5Y, номинальная доходность, %"},
    "UST_10Y": {"origin": "macro", "store_id": "UST_YLD_NOM_10Y", "kind": "yield_pct", "calendar": "us_treasury",
                "label": "UST 10Y, номинальная доходность, %"},
    "UST_REAL_5Y": {"origin": "macro", "store_id": "UST_YLD_REAL_5Y", "kind": "yield_pct", "calendar": "us_treasury",
                    "label": "UST 5Y, реальная доходность, % (кривая TIPS)"},
    "UST_REAL_10Y": {"origin": "macro", "store_id": "UST_YLD_REAL_10Y", "kind": "yield_pct", "calendar": "us_treasury",
                     "label": "UST 10Y, реальная доходность, %"},
    "NASDAQ": {"origin": "macro", "store_id": "NASDAQCOM", "kind": "index", "calendar": "us_equity",
               "label": "Nasdaq Composite (может отсутствовать)"},
    "SP500": {"origin": "macro", "store_id": "SP500", "kind": "index", "calendar": "us_equity",
              "label": "S&P 500 (может отсутствовать)"},
    "EUR_SHORT_RATE": {"origin": "macro", "store_id": "EUR_SHORT_RATE", "kind": "rate_pct", "calendar": "monthly",
                       "label": "Краткосрочная ставка в евро — прокси (источник не подключён по умолчанию)"},
}


# ====================================================================== даты
def _day_str(d: int) -> str:
    return (_EPOCH + timedelta(days=int(d))).isoformat()


def _weekday(d: int) -> int:
    """0 = понедельник (1970-01-01 — четверг)."""
    return (int(d) + 3) % 7


def _month_last(y: int, m: int) -> int:
    return (date(y, m, _calendar.monthrange(y, m)[1]) - _EPOCH).days


_RE_DAY = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")
_RE_MONTH = re.compile(r"^(\d{4})(?:-|M)(\d{1,2})$")


def obs_last_day(obs, monthly: bool = False) -> int | None:
    """Последние сутки периода наблюдения (номер суток UTC от 1970-01-01) или None, если формат не распознан.

    Месячное наблюдение ("YYYY-MM", "YYYYMmm" или любая дата при monthly=True) заканчивается последним днём месяца."""
    try:
        if isinstance(obs, (int, float, np.integer, np.floating)) and not isinstance(obs, bool):
            d = int(obs) // DAY_MS
        else:
            s = str(obs).strip()
            if _RE_DAY.match(s):
                d = (date.fromisoformat(s) - _EPOCH).days
            else:
                m = _RE_MONTH.match(s)
                if not m:
                    return None
                y, mo = int(m.group(1)), int(m.group(2))
                return _month_last(y, mo) if 1 <= mo <= 12 else None
    except (ValueError, OverflowError):
        return None
    if monthly:
        dt = _EPOCH + timedelta(days=d)
        return _month_last(dt.year, dt.month)
    return d


def make_grid(freq: str, as_of_ms: int, lookback_days: int) -> np.ndarray:
    """Сетка дней: рабочие дни (daily) или последние календарные дни месяцев (monthly), закрытые к as_of."""
    last = int(as_of_ms) // DAY_MS - 1          # (d + 1) · DAY ≤ as_of
    first = last - int(lookback_days)
    if freq == "daily":
        return np.array([d for d in range(first, last + 1) if _weekday(d) < 5], dtype=np.int64)
    if freq != "monthly":
        raise ValueError("частота сетки: daily или monthly")
    a, b = _EPOCH + timedelta(days=first), _EPOCH + timedelta(days=last)
    out, y, m = [], a.year, a.month
    while (y, m) <= (b.year, b.month):
        ld = _month_last(y, m)
        if first <= ld <= last:
            out.append(ld)
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return np.array(out, dtype=np.int64)


# ====================================================================== выравнивание
def align_series(spec: dict, grid: np.ndarray, as_of_ms: int, *, mode: str = "availability",
                 max_gap_days: int = 5) -> dict:
    """As-of join ряда на сетку без заглядывания вперёд.

    Возвращает {"levels": float[G] (NaN — пропуск), "obs": int[G] (последний день наблюдения или -1),
    "fresh": bool[G] (новое наблюдение в этот день), "stats": {...}}.
    В день d используется наблюдение с наибольшей датой среди доступных к концу d, в последней версии, известной к
    концу d. Значение старше max_gap_days (от конца периода) — пропуск (stale), а не перенос."""
    if mode not in ("availability", "observation"):
        raise ValueError("режим выравнивания: availability или observation")
    monthly = spec.get("calendar") == "monthly"
    st = {"points_total": 0, "invalid": 0, "future_vintages_ignored": 0, "outside_window": 0, "superseded": 0,
          "fresh": 0, "filled": 0, "stale": 0, "missing": 0}
    recs = []
    for p in spec.get("points") or []:
        st["points_total"] += 1
        try:
            obs, val, kb = p[0], p[1], p[2]
            val = float(val)
            kb = int(kb)
        except (TypeError, ValueError, IndexError):
            st["invalid"] += 1
            continue
        od = obs_last_day(obs, monthly)
        if od is None or not math.isfinite(val):
            st["invalid"] += 1
            continue
        if kb > as_of_ms:                       # версия появилась позже момента отчёта — её не существует
            st["future_vintages_ignored"] += 1
            continue
        pend = (od + 1) * DAY_MS
        avail = max(pend, kb) if mode == "availability" else pend
        recs.append((avail, kb, od, val))
    recs.sort()
    G = len(grid)
    levels = np.full(G, np.nan)
    obs_of = np.full(G, -1, dtype=np.int64)
    fresh = np.zeros(G, dtype=bool)
    known: dict[int, float] = {}
    cur = None
    used: set[int] = set()
    i = 0
    for g in range(G):
        end = (int(grid[g]) + 1) * DAY_MS
        while i < len(recs) and recs[i][0] <= end:
            _, _, od, v = recs[i]
            known[od] = v                       # позже по порядку = более поздняя версия
            cur = od if cur is None or od > cur else cur
            i += 1
        if cur is None:
            st["missing"] += 1
            continue
        if int(grid[g]) - cur > max_gap_days:
            st["stale"] += 1
            continue
        levels[g] = known[cur]
        obs_of[g] = cur
        if g > 0 and obs_of[g - 1] == cur:
            st["filled"] += 1
        else:
            fresh[g] = True
            st["fresh"] += 1
        used.add(cur)
    if G:
        keys = {r[2] for r in recs}
        st["outside_window"] = sum(1 for k in keys if k < grid[0] and k not in used)
        st["superseded"] = sum(1 for k in keys if k >= grid[0] and k not in used)
    lags = [(r[1] - (r[2] + 1) * DAY_MS) / DAY_MS for r in recs]
    st["median_known_lag_days"] = float(np.median(lags)) if lags else None
    return {"levels": levels, "obs": obs_of, "fresh": fresh, "stats": st}


def transform_levels(levels, kind: str) -> tuple[np.ndarray, dict]:
    """Преобразование уровней сетки в изменения (элемент t — изменение от t-1 к t; t=0 — NaN).

    price / index / fx → логарифмическая доходность; yield_pct / rate_pct → разность в базисных пунктах
    (1 п.п. = 100 б.п.). Доходность облигации — не цена: процентное изменение доходности не вычисляется."""
    lv = np.asarray(levels, dtype=float)
    info = {"transform": None, "nonpositive_levels": 0}
    out = np.full(len(lv), np.nan)
    if kind in LOG_KINDS:
        fin = np.isfinite(lv)
        pos = fin & (lv > 0)
        info["transform"] = "log_return"
        info["nonpositive_levels"] = int((fin & ~pos).sum())
        lg = np.full(len(lv), np.nan)
        lg[pos] = np.log(lv[pos])
        out[1:] = lg[1:] - lg[:-1]
    elif kind in BP_KINDS:
        info["transform"] = "diff_bp"
        out[1:] = (lv[1:] - lv[:-1]) * 100.0
    else:
        raise ValueError(f"неизвестный вид ряда: {kind}")
    return out, info


# ====================================================================== статистика
def _pearson(x, y) -> float:
    n = len(x)
    if n < 3:
        return float("nan")
    xm, ym = x - x.mean(), y - y.mean()
    den = math.sqrt(float(np.dot(xm, xm)) * float(np.dot(ym, ym)))
    return float(np.clip(np.dot(xm, ym) / den, -1.0, 1.0)) if den > 0 else float("nan")


def _acf(x, kmax: int) -> np.ndarray:
    x = x - x.mean()
    v = float(np.dot(x, x))
    if v <= 0:
        return np.zeros(kmax)
    return np.array([float(np.dot(x[:-k], x[k:])) / v for k in range(1, kmax + 1)])


def effective_n(x, y, kmax: int = 10) -> float:
    """Эффективный размер выборки для корреляции автокоррелированных рядов (Бартлетт / Bretherton):
    n_eff = n / (1 + 2 Σ_k (1 − k/n) ρx(k) ρy(k)), k ≤ min(kmax, n/4); ограничен сверху n (консервативно)."""
    x, y = np.asarray(x, float), np.asarray(y, float)
    n = len(x)
    K = min(int(kmax), n // 4)
    if K < 1:
        return float(n)
    ax, ay = _acf(x, K), _acf(y, K)
    k = np.arange(1, K + 1)
    den = 1.0 + 2.0 * float(np.sum((1 - k / n) * ax * ay))
    ne = n / den if den > 0 else float(n)
    return float(min(n, max(2.0, ne)))


def _zcrit(alpha: float) -> float:
    return NormalDist().inv_cdf(1 - alpha / 2)


def _p_norm(z: float) -> float:
    return float(math.erfc(abs(z) / math.sqrt(2)))


def fisher_ci(r: float, n_eff: float, alpha: float = 0.05) -> dict:
    """Интервал Фишера для корреляции и двусторонний p-value H0: ρ = 0 (по эффективному n)."""
    if r is None or not math.isfinite(r) or n_eff <= 3:
        return {"ci": [None, None], "p_value": None}
    z = math.atanh(max(-0.999999, min(0.999999, r)))
    se = 1 / math.sqrt(n_eff - 3)
    zc = _zcrit(alpha)
    return {"ci": [math.tanh(z - zc * se), math.tanh(z + zc * se)], "p_value": _p_norm(z / se)}


def mbb_corr_ci(x, y, *, B: int, seed: int, alpha: float = 0.05) -> dict:
    """Интервал корреляции блочным бутстрепом (moving block bootstrap, длина блока ≈ n^(1/3)), seed записан."""
    x, y = np.asarray(x, float), np.asarray(y, float)
    n = len(x)
    L = block_len(n)
    nb = -(-n // L)
    rng = np.random.default_rng(seed)
    starts = rng.integers(0, n - L + 1, size=(B, nb))
    idx = (starts[:, :, None] + np.arange(L)).reshape(B, -1)[:, :n]
    X, Y = x[idx], y[idx]
    X = X - X.mean(axis=1, keepdims=True)
    Y = Y - Y.mean(axis=1, keepdims=True)
    den = np.sqrt((X * X).sum(1) * (Y * Y).sum(1))
    with np.errstate(invalid="ignore", divide="ignore"):
        r = np.where(den > 0, (X * Y).sum(1) / den, np.nan)
    r = r[np.isfinite(r)]
    if len(r) < max(20, B // 2):
        return {"ci": [None, None], "block_len": L, "B": B, "seed": seed, "valid_resamples": int(len(r))}
    lo, hi = np.percentile(r, [100 * alpha / 2, 100 * (1 - alpha / 2)])
    return {"ci": [float(lo), float(hi)], "block_len": L, "B": B, "seed": seed, "valid_resamples": int(len(r))}


def _window_sums(x, w: int):
    """Суммы по окну, оканчивающемуся в t (включительно): (сумма, сумма квадратов, число значений)."""
    m = np.isfinite(x)
    x0 = np.where(m, x, 0.0)
    G = len(x)
    idx = np.arange(G)
    lo = np.maximum(0, idx - w + 1)
    c = np.concatenate(([0.0], np.cumsum(x0)))
    c2 = np.concatenate(([0.0], np.cumsum(x0 * x0)))
    cn = np.concatenate(([0], np.cumsum(m)))
    return c[idx + 1] - c[lo], c2[idx + 1] - c2[lo], cn[idx + 1] - cn[lo]


def _shift1(a):
    out = np.full(len(a), np.nan)
    out[1:] = a[:-1]
    return out


def past_mean_std(x, w: int, min_count: int):
    """Среднее и стандартное отклонение по окну t-w..t-1 (только прошлое)."""
    s, s2, n = _window_sums(np.asarray(x, float), w)
    s, s2, n = _shift1(s), _shift1(s2), _shift1(n.astype(float))
    with np.errstate(invalid="ignore", divide="ignore"):
        mean = s / n
        var = (s2 - n * mean * mean) / (n - 1)
        sd = np.sqrt(np.maximum(var, 0.0))
    ok = np.isfinite(n) & (n >= max(2, min_count))
    return np.where(ok, mean, np.nan), np.where(ok, sd, np.nan)


def rolling_corr(x, y, w: int, min_count: int):
    """Скользящая корреляция по окну, оканчивающемуся в t (пары, где оба значения есть)."""
    x, y = np.asarray(x, float), np.asarray(y, float)
    m = np.isfinite(x) & np.isfinite(y)
    xm, ym = np.where(m, x, np.nan), np.where(m, y, np.nan)
    sx, sxx, n = _window_sums(xm, w)
    sy, syy, _ = _window_sums(ym, w)
    sxy, _, _ = _window_sums(np.where(m, x * y, np.nan), w)
    with np.errstate(invalid="ignore", divide="ignore"):
        num = n * sxy - sx * sy
        den = np.sqrt(np.maximum(n * sxx - sx * sx, 0) * np.maximum(n * syy - sy * sy, 0))
        r = np.where((n >= max(3, min_count)) & (den > 0), num / den, np.nan)
    return np.clip(r, -1, 1), n


# ====================================================================== режимы
def vol_regime_labels(ref_returns, window: int, min_history: int) -> tuple[np.ndarray, np.ndarray]:
    """Метки режима волатильности без заглядывания вперёд.

    vol_t — стандартное отклонение доходностей опорного ряда за t-window..t-1; порог_t — медиана всех vol_s, s < t
    (расширяющееся окно, нужно ≥ min_history значений). Метка 1 — высокая волатильность (vol_t > порога), 0 — низкая,
    NaN — не определена. Добавление будущих данных не меняет уже выставленные метки."""
    _, vol = past_mean_std(ref_returns, window, int(math.ceil(0.8 * window)))
    labels = np.full(len(vol), np.nan)
    hist: list[float] = []
    for t, v in enumerate(vol):
        if not math.isfinite(v):
            continue
        if len(hist) >= min_history:
            k = len(hist)
            med = hist[k // 2] if k % 2 else 0.5 * (hist[k // 2 - 1] + hist[k // 2])
            labels[t] = 1.0 if v > med else 0.0
        bisect.insort(hist, float(v))
    return labels, vol


def risk_regime_labels(proxy_returns, window: int, sign: int) -> np.ndarray:
    """Метки risk-on (1) / risk-off (0): знак суммы изменений прокси за t-window..t-1, умноженный на sign
    (например, рост индекса акций = risk-on; рост доллара = risk-off → sign = -1)."""
    mean, _ = past_mean_std(proxy_returns, window, int(math.ceil(0.8 * window)))
    out = np.full(len(mean), np.nan)
    ok = np.isfinite(mean)
    out[ok] = (sign * mean[ok] > 0).astype(float)
    return out


# ====================================================================== контекст запуска
def _merge_params(params: dict | None) -> dict:
    P = copy.deepcopy(DEFAULT_PARAMS)
    for k, v in (params or {}).items():
        if isinstance(v, dict) and isinstance(P.get(k), dict):
            P[k] = dict(P[k], **v)
        else:
            P[k] = v
    return P


def _seed_for(base: int, key: str) -> int:
    return (int(base) + zlib.crc32(key.encode("utf-8"))) % (2 ** 32)


class _Ctx:
    def __init__(self, series: dict, as_of_ms: int, P: dict, derived: dict):
        self.series = series or {}
        self.as_of = int(as_of_ms)
        self.P = P
        self.derived = derived or {}
        self._grids: dict = {}
        self._aligned: dict = {}

    # ---- описание ряда
    def spec_problem(self, name: str) -> str | None:
        s = self.series.get(name)
        if s is None:
            return "ряд не передан"
        if s.get("kind") not in LOG_KINDS + BP_KINDS:
            return f"неизвестный kind: {s.get('kind')!r}"
        if s.get("calendar") not in CALENDARS:
            return f"неизвестный calendar: {s.get('calendar')!r}"
        if not s.get("points"):
            return "нет точек (ряд пуст или не загружен)"
        return None

    def components(self, name: str) -> list[str]:
        d = self.derived.get(name)
        return [d["a"], d["b"]] if d and name not in self.series else [name]

    def missing(self, name: str) -> list[dict]:
        return [{"series": c, "reason": p} for c in self.components(name) if (p := self.spec_problem(c))]

    def kind(self, name: str) -> str:
        d = self.derived.get(name)
        if d and name not in self.series:
            return d.get("kind") or ("index" if d.get("op") == "ratio" else "yield_pct")
        return self.series[name]["kind"]

    def is_monthly(self, name: str) -> bool:
        return any(self.series.get(c, {}).get("calendar") == "monthly" for c in self.components(name))

    def grid(self, freq: str) -> np.ndarray:
        if freq not in self._grids:
            self._grids[freq] = make_grid(freq, self.as_of, self.P["lookback_days"][freq])
        return self._grids[freq]

    # ---- выровненный ряд
    def aligned(self, name: str, freq: str) -> dict:
        key = (name, freq)
        if key in self._aligned:
            return self._aligned[key]
        grid = self.grid(freq)
        d = self.derived.get(name)
        if d and name not in self.series:
            A, Bv = self.aligned(d["a"], freq), self.aligned(d["b"], freq)
            ok = np.isfinite(A["levels"]) & np.isfinite(Bv["levels"])
            if d.get("op", "spread") == "spread":
                lv = A["levels"] - Bv["levels"]
            elif d["op"] == "ratio":
                with np.errstate(invalid="ignore", divide="ignore"):
                    lv = A["levels"] / Bv["levels"]
            else:
                raise ValueError(f"неизвестная операция производного ряда: {d['op']}")
            lv = np.where(ok, lv, np.nan)
            res = {"levels": lv, "fresh": ok & (A["fresh"] | Bv["fresh"]),
                   "stats": {"derived": f"{d.get('op', 'spread')}({d['a']}, {d['b']})",
                             "components": {d["a"]: A["stats"], d["b"]: Bv["stats"]}}}
        else:
            res = align_series(self.series[name], grid, self.as_of, mode=self.P["alignment"],
                               max_gap_days=self.P["max_gap_days"][freq])
        r, info = transform_levels(res["levels"], self.kind(name))
        res["returns"] = r
        res["transform"] = info
        self._aligned[key] = res
        return res

    def available(self, name: str) -> bool:
        return not self.missing(name)


# ====================================================================== блоки анализа пары
def _rolling_block(ra, rb, grid, w: int, P: dict, freq: str) -> dict:
    min_count = int(math.ceil(P["rolling_min_frac"] * w))
    r, n = rolling_corr(ra, rb, w, min_count)
    valid = np.where(np.isfinite(r))[0]
    if len(valid) == 0:
        return {"window": w, "status": "insufficient_data", "min_count": min_count}
    step = P["rolling_history_step"][freq]
    picks = list(range(int(valid[-1]), -1, -step))
    picks = [t for t in picks if math.isfinite(r[t])][:P["rolling_history_max"]][::-1]
    hist = []
    excl = 0
    for t in picks:
        lo = max(0, t - w + 1)
        m = np.isfinite(ra[lo:t + 1]) & np.isfinite(rb[lo:t + 1])
        ne = effective_n(ra[lo:t + 1][m], rb[lo:t + 1][m], P["acf_max_lag"])
        f = fisher_ci(float(r[t]), ne, P["alpha"])
        hist.append({"date": _day_str(grid[t]), "r": float(r[t]), "n": int(n[t]), "n_eff": ne, "ci": f["ci"]})
        if f["ci"][0] is not None and (f["ci"][0] > 0 or f["ci"][1] < 0):
            excl += 1
    rv = r[valid]
    return {"window": w, "status": "ok", "min_count": min_count, "last": hist[-1],
            "summary": {"windows_computed": int(len(valid)), "min": float(rv.min()), "median": float(np.median(rv)),
                        "max": float(rv.max()), "sampled_points": len(hist),
                        "share_sampled_ci_excluding_zero": excl / len(hist)},
            "history": [[h["date"], h["r"], h["ci"][0], h["ci"][1]] for h in hist]}


def _lead_lag_block(ra, rb, P: dict, freq: str, min_obs: int) -> dict:
    """Лаговая корреляция: lag k > 0 — corr(a_t, b_{t+k}), т. е. a опережает b на k шагов сетки.

    Нулевое распределение — корреляции при круговых сдвигах b относительно a далеко от нуля (|сдвиг| > guard):
    сохраняет автокорреляцию каждого ряда и разрушает взаимную связь. p-value — нормальная аппроксимация по
    дисперсии нулевого распределения (p_value) и эмпирическое (p_empirical, разрешение 1/(N+1))."""
    K = int(P["max_lag"][freq])
    G = len(ra)
    lags = []
    for k in range(-K, K + 1):
        x, y = (ra[:G - k], rb[k:]) if k >= 0 else (ra[-k:], rb[:G + k])
        m = np.isfinite(x) & np.isfinite(y)
        nk = int(m.sum())
        lags.append({"lag": k, "n": nk, "r": _pearson(x[m], y[m]) if nk >= max(3, min_obs // 2) else None})
    ma, mb = np.isfinite(ra), np.isfinite(rb)
    a = np.where(ma, (ra - np.nanmean(ra)) / (np.nanstd(ra) or 1.0), 0.0)
    b = np.where(mb, (rb - np.nanmean(rb)) / (np.nanstd(rb) or 1.0), 0.0)
    fa, fb = np.fft.rfft(a), np.fft.rfft(b)
    fma, fmb = np.fft.rfft(ma.astype(float)), np.fft.rfft(mb.astype(float))
    cc = np.fft.irfft(np.conj(fa) * fb, G)
    cnt = np.rint(np.fft.irfft(np.conj(fma) * fmb, G))
    guard = max(2 * K, K + 5)
    s = np.arange(G)
    sel = (np.minimum(s, G - s) > guard) & (cnt >= max(3, min_obs // 2))
    null = cc[sel] / cnt[sel]
    method = "circular_shift"
    mu = float(null.mean()) if len(null) else 0.0
    sd = float(null.std(ddof=1)) if len(null) > 1 else 0.0
    if len(null) < P["null_min"] or sd <= 0:
        method = "fisher_neff_fallback"
    m0 = ma & mb
    ne_ratio = effective_n(ra[m0], rb[m0], P["acf_max_lag"]) / max(1, int(m0.sum()))
    for L in lags:
        if L["r"] is None:
            L.update(p_value=None, p_empirical=None)
            continue
        if method == "circular_shift":
            dev = abs(L["r"] - mu)
            L["p_value"] = _p_norm(dev / sd)
            L["p_empirical"] = (1 + int(np.sum(np.abs(null - mu) >= dev))) / (len(null) + 1)
        else:
            L["p_value"] = fisher_ci(L["r"], L["n"] * ne_ratio, P["alpha"])["p_value"]
            L["p_empirical"] = None
    within = holm([L["p_value"] for L in lags])
    for L, h in zip(lags, within):
        L["p_holm_within_pair"] = h
    tested = [L for L in lags if L["p_value"] is not None]
    best = min(tested, key=lambda L: L["p_value"]) if tested else None
    return {"convention": "lag k > 0: corr(a_t, b_{t+k}) — a опережает b на k шагов сетки; k < 0 — наоборот",
            "max_lag": K, "null": {"method": method, "n_null": int(len(null)), "mean": mu, "sd": sd,
                                   "guard_steps": guard},
            "lags": lags, "best_lag": None if best is None else {"lag": best["lag"], "r": best["r"]}}


def _regime_split(ra, rb, labels, names: tuple, P: dict, freq: str, ne_ratio: float) -> dict:
    out = {"regimes": {}}
    zs = {}
    min_n = P["regime_min_obs"][freq]
    for val, nm in ((1.0, names[0]), (0.0, names[1])):
        m = np.isfinite(ra) & np.isfinite(rb) & (labels == val)
        n = int(m.sum())
        if n < min_n:
            out["regimes"][nm] = {"status": "insufficient_data", "n": n, "min_obs": min_n}
            continue
        r = _pearson(ra[m], rb[m])
        ne = max(2.0, n * ne_ratio)
        f = fisher_ci(r, ne, P["alpha"])
        out["regimes"][nm] = {"status": "ok", "n": n, "n_eff": ne, "r": r, "ci": f["ci"], "p_value": f["p_value"]}
        if math.isfinite(r) and ne > 3:
            zs[nm] = (math.atanh(max(-0.999999, min(0.999999, r))), 1 / (ne - 3))
    if len(zs) == 2:
        (z1, v1), (z0, v0) = zs[names[0]], zs[names[1]]
        z = (z1 - z0) / math.sqrt(v1 + v0)
        out["difference"] = {"test": "fisher_z_difference_neff", "z": z, "p_value": _p_norm(z)}
    else:
        out["difference"] = {"test": "fisher_z_difference_neff", "z": None, "p_value": None,
                             "note": "в одном из режимов недостаточно наблюдений"}
    return out


def _relative_strength(la, lb, grid, P: dict, freq: str, a: str, b: str) -> dict:
    with np.errstate(invalid="ignore", divide="ignore"):
        lr = np.where((la > 0) & (lb > 0), np.log(la) - np.log(lb), np.nan)
    valid = np.where(np.isfinite(lr))[0]
    if len(valid) == 0:
        return {"status": "insufficient_data"}
    t = int(valid[-1])
    rows = []
    for L in P["rs_lookbacks"][freq]:
        if t - L >= 0 and math.isfinite(lr[t - L]):
            ch = float(lr[t] - lr[t - L])
            rows.append({"lookback_steps": L, "from": _day_str(grid[t - L]), "log_change_ratio": ch,
                         "pct_change_ratio": math.expm1(ch) * 100,
                         "stronger": a if ch > 0 else (b if ch < 0 else None)})
        else:
            rows.append({"lookback_steps": L, "status": "insufficient_data"})
    pct = float(np.mean(lr[valid] <= lr[t]) * 100)
    return {"status": "ok", "ratio": f"{a}/{b}", "as_of_date": _day_str(grid[t]), "lookbacks": rows,
            "ratio_percentile_in_window": pct,
            "note": "Относительная сила — наблюдение за прошлым изменением отношения цен, не прогноз."}


def _divergence(ra, rb, grid, P: dict, freq: str) -> dict:
    w, h, H = P["div_std_window"][freq], P["div_horizon"][freq], P["div_history"][freq]
    thr = float(P["div_threshold"])
    mc = int(math.ceil(0.8 * w))
    _, sa = past_mean_std(ra, w, mc)
    _, sb = past_mean_std(rb, w, mc)
    with np.errstate(invalid="ignore", divide="ignore"):
        za = np.where(sa > 0, ra / sa, np.nan)
        zb = np.where(sb > 0, rb / sb, np.nan)
    rc, _ = rolling_corr(ra, rb, w, mc)
    sgn = np.sign(_shift1(rc))
    sgn = np.where(sgn == 0, 1.0, sgn)
    sp = za - sgn * zb
    s, _, n = _window_sums(sp, h)
    S = np.where(n == h, s, np.nan)
    mu, sd = past_mean_std(S, H, max(10, H // 2))
    with np.errstate(invalid="ignore", divide="ignore"):
        zS = np.where(sd > 0, (S - mu) / sd, np.nan)
    valid = np.where(np.isfinite(zS))[0]
    base = {"method": (f"спред стандартизованных изменений za − sign(ρ_прошл)·zb, сумма за {h} шаг(ов), z-оценка "
                       f"относительно предыдущих {H} шагов; всё по прошлым данным"),
            "threshold_abs_z": thr,
            "note": "Расхождение — наблюдение о необычности недавнего движения пары, не прогноз и не повод к сделке."}
    if len(valid) == 0:
        return dict(base, status="insufficient_data")
    t = int(valid[-1])
    recent = [int(i) for i in valid if i > t - H and abs(zS[i]) > thr]
    return dict(base, status="ok", last={"date": _day_str(grid[t]), "z": float(zS[t]),
                                         "above_threshold": bool(abs(zS[t]) > thr)},
                episodes_in_history_window=len(recent),
                recent_episode_dates=[_day_str(grid[i]) for i in recent[-5:]])


def _level_summary(levels, grid, kind: str) -> dict:
    v = np.where(np.isfinite(levels))[0]
    if len(v) == 0:
        return {"status": "no_levels"}
    t = int(v[-1])
    return {"last": float(levels[t]), "date": _day_str(grid[t]), "unit": "%" if kind in BP_KINDS else "level",
            "percentile_in_window": float(np.mean(levels[v] <= levels[t]) * 100),
            "min_in_window": float(np.min(levels[v])), "max_in_window": float(np.max(levels[v]))}


def _pick_risk_proxy(ctx: _Ctx) -> tuple[str, int] | None:
    for name, sign in ctx.P["risk_proxies"]:
        if ctx.available(name):
            return name, int(sign)
    return None


def _analyze_pair(ctx: _Ctx, pair: dict) -> dict:
    P = ctx.P
    a, b = pair["a"], pair["b"]
    out = {"id": pair.get("id") or f"{a}~{b}", "a": a, "b": b, "label": pair.get("label") or f"{a} – {b}",
           "notes": list(pair.get("notes") or [])}
    miss = ctx.missing(a) + ctx.missing(b)
    if miss:
        out.update(status="unavailable", reason="нет нужных рядов: " + ", ".join(m["series"] for m in miss),
                   missing=miss, expected_series=sorted({c for n in (a, b) for c in ctx.components(n)}))
        return out
    freq = pair.get("frequency") or ("monthly" if ctx.is_monthly(a) or ctx.is_monthly(b) else "daily")
    grid = ctx.grid(freq)
    A, Bs = ctx.aligned(a, freq), ctx.aligned(b, freq)
    ra, rb = A["returns"], Bs["returns"]
    m = np.isfinite(ra) & np.isfinite(rb)
    n = int(m.sum())
    min_obs = P["min_obs"][freq]
    out.update(frequency=freq, grid={"steps": int(len(grid)), "first": _day_str(grid[0]) if len(grid) else None,
                                     "last": _day_str(grid[-1]) if len(grid) else None},
               transforms={a: A["transform"]["transform"], b: Bs["transform"]["transform"]},
               alignment={a: A["stats"], b: Bs["stats"]},
               returns={a: {"valid": int(np.isfinite(ra).sum()), "from_filled_level": int(
                   (np.isfinite(ra) & ~A["fresh"]).sum()), "nonpositive_levels": A["transform"]["nonpositive_levels"]},
                        b: {"valid": int(np.isfinite(rb).sum()), "from_filled_level": int(
                            (np.isfinite(rb) & ~Bs["fresh"]).sum()),
                            "nonpositive_levels": Bs["transform"]["nonpositive_levels"]}},
               n=n, n_both_fresh=int((m & A["fresh"] & Bs["fresh"]).sum()), min_obs=min_obs,
               levels={a: _level_summary(A["levels"], grid, ctx.kind(a)),
                       b: _level_summary(Bs["levels"], grid, ctx.kind(b))})
    for nm in (a, b):
        for c in ctx.components(nm):
            lag = ctx.aligned(c, freq)["stats"].get("median_known_lag_days")
            if P["alignment"] == "availability" and lag is not None and lag > 7:
                out["notes"].append(f"{c}: значения становились известны в среднем через {lag:.0f} дн. после периода "
                                    "(вероятно, загрузка истории задним числом) — в режиме availability ранние "
                                    "наблюдения недоступны на сетке; для описательного анализа есть режим observation.")
    if n < min_obs:
        out.update(status="insufficient_data", reason=f"совместных изменений {n} < {min_obs}")
        return out
    x, y = ra[m], rb[m]
    r = _pearson(x, y)
    ne = effective_n(x, y, P["acf_max_lag"])
    f = fisher_ci(r, ne, P["alpha"])
    seed = _seed_for(P["seed"], out["id"])
    out["correlation"] = {"pearson": r, "spearman": spearman(x, y), "n": n, "n_eff": ne, "fisher_ci_neff": f["ci"],
                          "p_value": f["p_value"],
                          "mbb": mbb_corr_ci(x, y, B=int(P["bootstrap_B"]), seed=seed, alpha=P["alpha"])}
    out["rolling"] = [_rolling_block(ra, rb, grid, w, P, freq) for w in P["windows"][freq]]
    out["lead_lag"] = _lead_lag_block(ra, rb, P, freq, min_obs)
    ne_ratio = ne / n
    regimes = {}
    ref = P["vol_ref"] if ctx.available(P["vol_ref"]) else a
    lab, _ = vol_regime_labels(ctx.aligned(ref, freq)["returns"], P["vol_window"][freq], P["vol_min_history"][freq])
    regimes["volatility"] = dict(_regime_split(ra, rb, lab, ("high_vol", "low_vol"), P, freq, ne_ratio),
                                 reference=ref, rule=(f"vol = std изменений {ref} за прошлые {P['vol_window'][freq]} "
                                                      "шагов; порог — медиана всех прошлых vol (без будущих данных)"))
    if ref in (a, b):
        regimes["volatility"]["note"] = "опорный ряд режима — один из рядов пары"
    proxy = _pick_risk_proxy(ctx)
    if proxy is None:
        regimes["risk"] = {"status": "unavailable", "reason": "нет ни одного прокси risk-on/off: " +
                           ", ".join(p for p, _ in P["risk_proxies"])}
    else:
        pn, sign = proxy
        lab = risk_regime_labels(ctx.aligned(pn, freq)["returns"], P["risk_window"][freq], sign)
        regimes["risk"] = dict(_regime_split(ra, rb, lab, ("risk_on", "risk_off"), P, freq, ne_ratio), proxy=pn,
                               rule=(f"risk-on, если {'рост' if sign > 0 else 'снижение'} {pn} за прошлые "
                                     f"{P['risk_window'][freq]} шагов"))
        if pn in (a, b):
            regimes["risk"]["note"] = "прокси режима — один из рядов пары: разбиение зависит от самой пары"
    out["regimes"] = regimes
    if pair.get("rs") and ctx.kind(a) in LOG_KINDS and ctx.kind(b) in LOG_KINDS:
        out["relative_strength"] = _relative_strength(A["levels"], Bs["levels"], grid, P, freq, a, b)
    out["divergence"] = _divergence(ra, rb, grid, P, freq)
    out["status"] = "ok"
    return out


def _apply_corrections(pairs: list, P: dict) -> dict:
    """Поправки на множественное тестирование по семействам: корреляции пар, лаги всех пар, разности режимов."""
    fam = {"correlation": [], "lead_lag": [], "regime_difference": []}
    for p in pairs:
        if p.get("status") != "ok":
            continue
        if p["correlation"].get("p_value") is not None:
            fam["correlation"].append(p["correlation"])
        fam["lead_lag"].extend(L for L in p["lead_lag"]["lags"] if L.get("p_value") is not None)
        for key in ("volatility", "risk"):
            d = p["regimes"].get(key, {}).get("difference")
            if d and d.get("p_value") is not None:
                fam["regime_difference"].append(d)
    alpha, method = P["alpha"], P["correction"]
    summary = {}
    for name, items in fam.items():
        ps = [it["p_value"] for it in items]
        ho, bh = holm(ps), benjamini_hochberg(ps)
        for it, h, q in zip(items, ho, bh):
            it["p_holm"], it["q_bh"] = h, q
            it["significant"] = bool((h if method == "holm" else q) < alpha)
        summary[name] = {"family_size": len(items), "n_significant": sum(1 for it in items if it["significant"])}
    for p in pairs:
        if p.get("status") != "ok":
            continue
        sig = [L["lag"] for L in p["lead_lag"]["lags"] if L.get("significant")]
        p["lead_lag"]["significant_lags"] = sig
        bl = p["lead_lag"]["best_lag"]
        if bl is not None:
            Lb = next(L for L in p["lead_lag"]["lags"] if L["lag"] == bl["lag"])
            bl.update(p_value=Lb["p_value"], p_holm=Lb.get("p_holm"), q_bh=Lb.get("q_bh"),
                      significant=Lb.get("significant", False))
            p["lead_lag"]["observation"] = (
                f"наибольшая по модулю лаговая связь: lag {bl['lag']:+d}, r = {bl['r']:.3f}; после поправки "
                f"({method}) {'статистически различима' if bl['significant'] else 'не отличается от нуля'}. "
                "Лаговая корреляция — не доказательство причинности.")
        for key in ("volatility", "risk"):
            d = p["regimes"].get(key, {}).get("difference")
            if d is not None:
                d["distinguishable"] = bool(d.get("significant", False))
    return {"method": method, "alpha": alpha, "families": summary,
            "note": "Holm (FWER) и Benjamini–Hochberg (FDR) считаются по всем гипотезам семейства в этом отчёте; "
                    "флаг significant ставится по выбранному методу."}


def _series_summary(ctx: _Ctx) -> dict:
    out = {}
    for name, s in sorted(ctx.series.items()):
        prob = ctx.spec_problem(name)
        pts = s.get("points") or []
        days = [d for d in (obs_last_day(p[0], s.get("calendar") == "monthly") for p in pts if len(p) >= 3)
                if d is not None]
        out[name] = {"kind": s.get("kind"), "calendar": s.get("calendar"), "label": s.get("label"),
                     "source": s.get("source"), "points": len(pts),
                     "points_known_as_of": sum(1 for p in pts if len(p) >= 3 and p[2] is not None
                                               and int(p[2]) <= ctx.as_of),
                     "first_obs": _day_str(min(days)) if days else None,
                     "last_obs": _day_str(max(days)) if days else None,
                     "status": "unavailable" if prob else "ok", "reason": prob}
    for name, d in sorted(ctx.derived.items()):
        if name in ctx.series:
            continue
        miss = ctx.missing(name)
        out[name] = {"derived": f"{d.get('op', 'spread')}({d['a']}, {d['b']})", "kind": ctx.kind(name),
                     "label": d.get("label"), "status": "unavailable" if miss else "ok",
                     "reason": ", ".join(f"{m['series']}: {m['reason']}" for m in miss) or None}
    return out


def _clean(o):
    if isinstance(o, dict):
        return {str(k): _clean(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [_clean(v) for v in o]
    if isinstance(o, (bool, np.bool_)):
        return bool(o)
    if isinstance(o, (int, np.integer)):
        return int(o)
    if isinstance(o, (float, np.floating)):
        f = float(o)
        return float(f"{f:.6g}") if math.isfinite(f) else None
    return o


# ====================================================================== публичный запуск
def run(series: dict, as_of_ms: int, pairs: list | None = None, *, derived: dict | None = None,
        params: dict | None = None) -> dict:
    """Отчёт о межрыночных связях на момент as_of_ms (JSON-совместимый словарь).

    pairs — список {"id", "a", "b", ["label"], ["notes"], ["rs": bool], ["frequency": "daily" | "monthly"]}; имена —
    ключи series или производных рядов derived. Статус каждой пары: ok / insufficient_data / unavailable.
    Отсутствующий ряд никогда не вызывает исключения — пара помечается unavailable с перечнем недостающих рядов."""
    P = _merge_params(params)
    if P["alignment"] not in ("availability", "observation"):
        raise ValueError("alignment: availability или observation")
    if P["correction"] not in ("holm", "bh"):
        raise ValueError("correction: holm или bh")
    ctx = _Ctx(series, as_of_ms, P, DEFAULT_DERIVED if derived is None else derived)
    plist = DEFAULT_PAIRS if pairs is None else pairs
    out_pairs = [_analyze_pair(ctx, p) for p in plist]
    mt = _apply_corrections(out_pairs, P)
    counts = {s: sum(1 for p in out_pairs if p["status"] == s) for s in ("ok", "insufficient_data", "unavailable")}
    report = {
        "engine": "intermarket", "version": VERSION, "as_of_ms": int(as_of_ms),
        "as_of_date": _day_str(int(as_of_ms) // DAY_MS), "disclaimer": DISCLAIMER,
        "wording": "Все числа описывают связь/корреляцию в прошлом; причинность и прогноз не утверждаются.",
        "alignment": {"mode": P["alignment"],
                      "rule": ("значение пригодно в день d, если max(конец периода, known_by) ≤ конец дня d"
                               if P["alignment"] == "availability" else
                               "значение ставится на конец периода наблюдения; используются только версии, известные "
                               "к as_of (описание задним числом)"),
                      "max_gap_days": P["max_gap_days"], "lookback_days": P["lookback_days"]},
        "params": {k: (list(v) if isinstance(v, tuple) else v) for k, v in P.items()},
        "series": _series_summary(ctx), "pairs": out_pairs, "status_counts": counts, "multiple_testing": mt,
        "limitations": [
            "Корреляция и лаговая связь — статистические описания выборки, не причинность и не прогноз.",
            "Связи между рынками нестабильны: см. скользящие окна и режимы, а не одно число.",
            "Сетка — рабочие дни UTC: выходные криптовалют не используются, изменение понедельника охватывает "
            "выходные; праздники заполняются переносом значения не дальше max_gap_days.",
            "Изменения из перенесённых (filled) уровней равны нулю и слегка занижают корреляцию; их число — в "
            "returns.*.from_filled_level.",
            "Эффективный размер выборки — приближение Бартлетта; для режимов применяется доля n_eff/n всей выборки.",
            "p-value лагов опираются на нулевое распределение круговых сдвигов: значимость лага при сильной "
            "одновременной связи и автокорреляции может быть унаследованной, а не самостоятельной.",
            "Месячные данные World Bank — средние за месяц; PAXG — токен-прокси золота, а не спот.",
        ],
    }
    return _clean(report)


# ====================================================================== сборка входной структуры
def series_from_macro_store(store, as_of_ms: int, catalog: dict | None = None, names=None, *,
                            all_vintages: bool = True) -> dict:
    """Входная структура из MacroStore на момент as_of_ms (только версии с known_by_ms ≤ as_of).

    catalog: {name: {"store_id", "kind", "calendar", ["label"]}} — берутся записи с origin "macro" (или без origin).
    all_vintages=True — в points попадают и более ранние версии пересмотренных периодов: выравнивание само выберет
    версию, известную к каждому дню сетки. Ряд, которого нет в хранилище, возвращается с пустыми points."""
    catalog = DEFAULT_CATALOG if catalog is None else catalog
    out = {}
    for name in (names if names is not None else list(catalog)):
        spec = catalog.get(name)
        if spec is None or spec.get("origin", "macro") != "macro":
            continue
        sid = spec.get("store_id", name)
        pts, gaps = [], 0
        for row in store.series_as_of(sid, int(as_of_ms)):
            vint = [row]
            if all_vintages and row.get("vintage", 1) > 1:
                vint = [v for v in store.history(sid, row["period"]) if v["known_by_ms"] <= int(as_of_ms)]
            for v in vint:
                if v.get("value") is None:
                    gaps += 1
                    continue
                pts.append((v["period"], float(v["value"]), int(v["known_by_ms"])))
        out[name] = {"kind": spec["kind"], "calendar": spec["calendar"], "label": spec.get("label"),
                     "source": f"macro_store:{sid}", "store_id": sid, "points": pts, "missing_values": gaps}
    return out


def series_from_history(store, *, source: str, market: str, symbol: str, as_of_ms: int, tf: str = "1d",
                        start_ms: int | None = None, kind: str = "price", calendar: str = "crypto_24x7",
                        label: str | None = None) -> dict:
    """Один ряд из HistoryStore: дневные закрытия, известные в момент закрытия свечи (open_time + длительность).

    store.query(..., as_of_ms=...) уже отдаёт только свечи, закрытые к as_of."""
    if tf != "1d":
        raise ValueError("межрыночный анализ использует дневные свечи (tf='1d')")
    candles = store.query(source, market, symbol, tf, start_ms=start_ms, as_of_ms=int(as_of_ms))
    pts = []
    for c in candles:
        known = getattr(c, "close_time", None)
        known = int(known) if known is not None else int(c.open_time) + DAY_MS
        if known <= int(as_of_ms):
            pts.append((int(c.open_time), float(c.close), known))
    return {"kind": kind, "calendar": calendar, "label": label, "source": f"history:{source}/{market}/{symbol}/{tf}",
            "points": pts}


def build_series(as_of_ms: int, *, macro_store=None, history_store=None, catalog: dict | None = None) -> dict:
    """Собрать входную структуру по каталогу из доступных хранилищ. Нет хранилища — ряды не возвращаются
    (в отчёте они станут unavailable)."""
    catalog = DEFAULT_CATALOG if catalog is None else catalog
    out = {}
    if macro_store is not None:
        out.update(series_from_macro_store(macro_store, as_of_ms, catalog))
    if history_store is not None:
        for name, spec in catalog.items():
            if spec.get("origin") != "history":
                continue
            out[name] = series_from_history(history_store, source=spec["source"], market=spec["market"],
                                            symbol=spec["symbol"], as_of_ms=as_of_ms, kind=spec["kind"],
                                            calendar=spec["calendar"], label=spec.get("label"))
    return out


__all__ = ["run", "align_series", "transform_levels", "make_grid", "obs_last_day", "effective_n", "fisher_ci",
           "mbb_corr_ci", "rolling_corr", "vol_regime_labels", "risk_regime_labels", "series_from_macro_store",
           "series_from_history", "build_series", "DEFAULT_PAIRS", "DEFAULT_DERIVED", "DEFAULT_CATALOG",
           "DEFAULT_PARAMS", "DISCLAIMER"]
