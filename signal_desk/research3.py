"""Исследование R3 — методы анализа на широком наборе монет (регистрация docs/METHODS_R3_PREREG.md, коммит c345816).

Данные: архив Binance spot, дневные свечи 2019-01-01 … 2026-11-30, только через публичное зеркало
data-api.binance.vision (Source Policy: binance / collect + store + research). Сырые данные хранятся только
локально у владельца (по умолчанию C:/Users/apkar/cp-private/research-r3), в git — код, тесты и агрегаты.

Механика (из регистрации, без подбора): решение по закрытию дневной свечи t (00:00 UTC), исполнение по открытию
свечи t+1; только LONG; равные доли между выбранными монетами; деньги без позиции — доход 0; издержки на каждое
изменение доли = комиссия профиля + проскальзывание (0,05% для 20 самых оборотных монет даты, 0,15% для остальных)
на сторону, от изменённого объёма. Вселенная на дату — 50 монет с наибольшим медианным дневным оборотом в USDT за
30 дней, закрытых к моменту решения (не меньше 20 дней истории). Каждая выборка DEV / VAL / HOLD начинается с денег;
позиции закрываются на границе по цене закрытия.

Запуск:
  python -m signal_desk.research3 fetch [--dir DIR] [--rate 15]
  python -m signal_desk.research3 run [--dir DIR] [--out docs/METHODS_R3_RESULTS.json]
"""
from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import re
import statistics
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone

import numpy as np
import pandas as pd

DEFAULT_DIR = os.path.join("C:/Users/apkar", "cp-private", "research-r3")
DB_NAME = "binance_spot_1d.db"
HOST = "https://data-api.binance.vision"
DAY_MS = 86_400_000


def _ms(s: str) -> int:
    return int(datetime.fromisoformat(s).replace(tzinfo=timezone.utc).timestamp() * 1000)


def _day(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d")


START_MS = _ms("2019-01-01")
END_MS = _ms("2026-12-01")                 # исключительно: последняя свеча — 2026-11-30
#: (имя, первый день, последний день) — включительно, UTC
SEGMENTS = (("DEV", "2019-01-01", "2022-12-31"), ("VAL", "2023-01-01", "2024-06-30"),
            ("HOLD", "2024-07-01", "2026-11-30"))
#: комиссия на сторону (регистрация, «Профили издержек»)
PROFILES = {"P1": 0.012, "P2": 0.006, "P3": 0.004, "P4": 0.0025, "P5": 0.001, "P6": 0.0002}
SLIP_TOP, SLIP_REST, SLIP_TOP_N = 0.0005, 0.0015, 20      # ПРЕДПОЛОЖЕНИЕ регистрации
UNIVERSE_N, LIQ_DAYS, LIQ_MIN_DAYS = 50, 30, 20
N_TRIALS = 24

# ------------------------------------------------------------------ исключения из набора символов
#: стейблкоины и фиатные токены (регистрация: USDC, FDUSD, TUSD, BUSD, DAI, USDP, EUR, AEUR, USDE «и т. п.»);
#: дополнено по списку exchangeInfo зеркала от 2026-12-11 — все USD/EUR/фиат-привязанные базовые активы
STABLE_FIAT = frozenset({
    "USDC", "FDUSD", "TUSD", "BUSD", "DAI", "USDP", "PAX", "EUR", "AEUR", "USDE", "EURI", "GBP", "AUD", "BKRW",
    "BFUSD", "RLUSD", "RWUSD", "SUSD", "USD1", "USDEB", "USDS", "USDSB", "USDSOLD", "XUSD", "FRAX", "UST", "USTC",
    "KGST", "U",
})
#: обёртки и ликвидный стейкинг (регистрация: WBTC, WBETH, BETH; BNSOL — та же природа, см. «Отклонения»)
WRAPPED = frozenset({"WBTC", "WBETH", "BETH", "BNSOL"})
#: золото (регистрация: PAXG; XAUT — тот же класс)
GOLD = frozenset({"PAXG", "XAUT"})
#: токены с плечом: суффиксы UP/DOWN/BULL/BEAR при существующем базовом активе; BULL/BEAR — сами токены с плечом
LEVERAGED_SUFFIX = ("UP", "DOWN", "BULL", "BEAR")
LEVERAGED_STANDALONE = frozenset({"BULL", "BEAR"})
#: монеты, у которых суффикс совпадает случайно (JUP — Jupiter, SYRUP — Maple), — не токены с плечом
NOT_LEVERAGED = frozenset({"JUP", "SYRUP"})
#: токенизированные акции и фонды (не криптовалюты; та же логика, что исключение золота PAXG) — см. «Отклонения».
#: Правило (по датам листинга, до расчёта результатов): базовый актив оканчивается на «B», первая дневная свеча —
#: не раньше 2026-06-11 (волна листинга токенов акций: CRCLB, MUB, NVDAB, SNDKB, TSLAB), не стейблкоин.
#: Токены акций без истории в периоде (COSTB, MINIMAXB, TENCENTB, XIAOMIB, ZHIPUB, ZHONGJIB) — в списке «нет данных».
TOKENIZED_SINCE = "2026-06-11"


def tokenized_equity(raw: dict, meta: dict) -> frozenset:
    bases = {b for b, _ in meta.values()}
    since = _ms(TOKENIZED_SINCE)
    return frozenset(b for s, (b, _) in meta.items()
                     if b.endswith("B") and s in raw and raw[s][0][0] >= since and exclusion(b, bases) is None)

#: Gemini «монета/USD», ответ /v1/symbols от 2026-12-11, без стейблкоинов, фиата и золота (71 монета) —
#: из ветки product/simple-terminal, signal_desk/universe.py; список сегодняшний (ошибка выжившего)
GEMINI_COINS = (
    "BTC", "ZEC", "ETH", "SOL", "XRP", "LINK", "AVAX", "DOGE", "HYPE", "QNT", "BNB", "LTC", "AAVE", "PEPE", "BCH",
    "POL", "UNI", "FIL", "CTX", "DOT", "ELON", "MON", "ATOM", "FET", "AMP", "WLD", "INJ", "SHIB", "CRV", "NEAR",
    "SUI", "CHILLGUY", "SAND", "TRX", "PENGU", "WLFI", "BAT", "MANA", "BONK", "SKY", "OP", "ARB", "WIF", "PUMP",
    "PYTH", "KMNO", "ALI", "JUP", "XTZ", "GRT", "FTM", "JTO", "ENS", "RNDR", "TRUMP", "GRAM", "2Z", "WCT", "HNT",
    "JITOSOL", "YFI", "APE", "CUBE", "DRIFT", "EUL", "FARTCOIN", "GALA", "IMX", "POPCAT", "SKL", "UMA")


def exclusion(base: str, all_bases: set, tokenized: frozenset | set = frozenset()) -> str | None:
    """Причина исключения базового актива или None."""
    b = base.upper()
    if b in STABLE_FIAT:
        return "stable_fiat"
    if b in WRAPPED:
        return "wrapped"
    if b in GOLD:
        return "gold"
    if b in LEVERAGED_STANDALONE:
        return "leveraged"
    for suf in LEVERAGED_SUFFIX:
        if b not in NOT_LEVERAGED and b.endswith(suf) and len(b) > len(suf) and b[: -len(suf)] in all_bases:
            return "leveraged"
    if b in tokenized:
        return "tokenized_equity"
    return None


# ------------------------------------------------------------------ загрузка (только зеркало, Source Policy до сети)
def policy_check() -> None:
    from market_data import source_policy
    for pu in ("collect", "store", "research"):
        source_policy.check("binance", pu, "spot")
    source_policy.check("binance", "collect", "spot", HOST)


async def fetch(dest: str, rate: float = 15.0, only: list | None = None) -> dict:
    """exchangeInfo зеркала → все пары к USDT (включая BREAK) → дневные закрытые свечи в HistoryStore (dest)."""
    policy_check()                                              # до сети
    from market_data.adapters.binance import BinanceAdapter
    from market_data.errors import MarketDataError
    from market_data.history import HistoryStore, sync
    from market_data.transport import SourceTransport
    os.makedirs(dest, exist_ok=True)
    store = HistoryStore(os.path.join(dest, DB_NAME), max_mb=1500)
    # klines limit=1000 стоит 5 токенов: rate 15 → ≤ 3 запроса/с (лимит Binance ~100 запросов/с по весу)
    t = SourceTransport("binance.spot", (HOST,), capacity=max(5.0, rate), rate=rate, timeout=60)
    ad = BinanceAdapter(spot=t)
    t0 = time.time()
    info, _ = await t.get_json("/api/v3/exchangeInfo", cost=20)
    with open(os.path.join(dest, "exchangeInfo.json"), "w", encoding="utf-8") as f:
        json.dump(info, f, ensure_ascii=False)
    pairs = [s for s in info.get("symbols", []) if s.get("quoteAsset") == "USDT"]
    if only:
        pairs = [s for s in pairs if s["symbol"] in only]
    log = []
    for i, s in enumerate(pairs):
        sym = s["symbol"]
        rec = {"symbol": sym, "base": s["baseAsset"], "status": s["status"]}
        try:
            r = await sync(store, ad, "spot", sym, "1d", START_MS, END_MS)
            rec.update(ok=True, new=r.get("new"), rejected=r.get("rejected"), conflicts=r.get("conflicts"),
                       quality=r.get("quality_status"))
        except MarketDataError as exc:
            rec.update(ok=False, error=f"{exc.code}: {exc}"[:200])
        rows = store.query("binance", "spot", sym, "1d", START_MS, END_MS)
        rec.update(rows=len(rows), first=_day(rows[0].open_time) if rows else None,
                   last=_day(rows[-1].open_time) if rows else None)
        log.append(rec)
        if i % 25 == 0 or not rec.get("ok"):
            print(json.dumps({"i": i, "n": len(pairs), **rec, "sec": round(time.time() - t0)}, ensure_ascii=False),
                  flush=True)
    st = t.stats
    await t.aclose()
    manifest = {"created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "host": HOST,
                "endpoint": "/api/v3/klines 1d; /api/v3/exchangeInfo", "range": ["2019-01-01", "2026-11-30"],
                "pairs_usdt": len(pairs), "requests": getattr(st, "requests", None),
                "errors": dict(getattr(st, "errors", {}) or {}), "wall_sec": round(time.time() - t0),
                "license": "Binance Vision — CC BY-NC-SA 4.0, некоммерческое внутреннее исследование",
                "log": log}
    with open(os.path.join(dest, "fetch_manifest.json"), "w", encoding="utf-8") as f:
        json.dump(manifest, f, ensure_ascii=False, indent=1)
    return manifest


def load_raw(dest: str) -> tuple[dict, dict]:
    """{symbol: [[open_time, o, h, l, c, quote_volume], ...]} и {symbol: (base, status)} из локального хранилища."""
    from market_data import source_policy
    from market_data.history import HistoryStore
    source_policy.check("binance", "research", "spot")
    with open(os.path.join(dest, "exchangeInfo.json"), encoding="utf-8") as f:
        info = json.load(f)
    meta = {s["symbol"]: (s["baseAsset"], s["status"]) for s in info["symbols"] if s.get("quoteAsset") == "USDT"}
    hs = HistoryStore(os.path.join(dest, DB_NAME))
    out = {}
    for sym in meta:
        rows = hs.query("binance", "spot", sym, "1d", START_MS, END_MS)
        if rows:
            out[sym] = [[c.open_time, c.open, c.high, c.low, c.close,
                         c.quote_volume if c.quote_volume is not None else math.nan] for c in rows]
    return out, meta


# ------------------------------------------------------------------ панель (дни × столбцы)
@dataclass
class Panel:
    """Дневная панель. Столбец — непрерывный участок истории символа: при любом пропуске дней ряд делится, и участок
    после пропуска — отдельный столбец «SYMBOL#k» (повторное использование тикера, например LUNAUSDT 2022, не
    склеивается со старой монетой; индикаторы и история после пропуска начинаются заново)."""
    days: np.ndarray                       # int64, open_time дня (мс UTC), шаг 1 день
    cols: list
    sym: list
    base: list
    O: np.ndarray
    H: np.ndarray
    L: np.ndarray
    C: np.ndarray
    QV: np.ndarray
    col_index: dict = field(default_factory=dict)

    def __post_init__(self):
        self.col_index = {c: j for j, c in enumerate(self.cols)}

    @property
    def weekday(self) -> np.ndarray:       # 0 = понедельник … 6 = воскресенье (1970-01-01 — четверг)
        return ((self.days // DAY_MS) + 3) % 7

    def day_index(self, s: str) -> int:
        return int((_ms(s) - int(self.days[0])) // DAY_MS)


def build_panel(raw: dict, meta: dict | None = None, start_ms: int = START_MS, end_ms: int = END_MS) -> Panel:
    days = np.arange(start_ms, end_ms, DAY_MS, dtype=np.int64)
    T = len(days)
    cols, syms, bases, blocks = [], [], [], []
    for sym in sorted(raw):
        rows = [r for r in raw[sym] if start_ms <= r[0] < end_ms]
        if not rows:
            continue
        t = np.array([r[0] for r in rows], np.int64)
        idx = (t - start_ms) // DAY_MS
        vals = np.array([r[1:6] for r in rows], float)
        cuts = list(np.flatnonzero(np.diff(idx) > 1) + 1)
        for k, (a, b) in enumerate(zip([0, *cuts], [*cuts, len(idx)])):
            col = np.full((T, 5), np.nan)
            col[idx[a:b]] = vals[a:b]
            cols.append(sym if k == 0 else f"{sym}#{k + 1}")
            syms.append(sym)
            bases.append((meta or {}).get(sym, (sym[:-4], ""))[0])
            blocks.append(col)
    if blocks:
        arr = np.stack(blocks, axis=1)     # (T, N, 5)
    else:
        arr = np.full((T, 0, 5), np.nan)
    return Panel(days, cols, syms, bases, *(np.ascontiguousarray(arr[:, :, i]) for i in range(5)))


# ------------------------------------------------------------------ индикаторы (только прошлое по построению)
def _shift(a: np.ndarray, k: int) -> np.ndarray:
    out = np.full_like(a, np.nan)
    if k < len(a):
        out[k:] = a[: len(a) - k]
    return out


class Ind:
    """Вселенная и индикаторы на каждый день t — только по свечам, закрытым к концу дня t.

    eligible — столбцы после исключений; restrict — дополнительное ограничение вселенной (строка Gemini).
    Ранг оборота для уровня проскальзывания всегда считается по всем допустимым монетам (ликвидность — свойство
    монеты, а не набора)."""

    def __init__(self, p: Panel, eligible: np.ndarray, restrict: np.ndarray | None = None):
        self.p = p
        T, N = p.C.shape
        has = ~np.isnan(p.C)
        liq = pd.DataFrame(p.QV).rolling(LIQ_DAYS, min_periods=LIQ_MIN_DAYS).median().to_numpy(copy=True)
        liq[:, ~eligible] = np.nan
        liq[~has] = np.nan                                 # нет свечи дня t — монета не торгуется на дату решения
        self.liq = liq
        key = np.where(np.isnan(liq), np.inf, -liq)
        order = np.argsort(key, axis=1, kind="stable")
        nvalid = (~np.isnan(liq)).sum(axis=1)
        self.top_slip = np.zeros((T, N), bool)             # 20 самых оборотных монет даты (по всем допустимым)
        self.universe: list[np.ndarray] = []
        allowed = eligible if restrict is None else (eligible & restrict)
        for t in range(T):
            o = order[t, : nvalid[t]]
            self.top_slip[t, o[:SLIP_TOP_N]] = True
            u = o[allowed[o]] if restrict is not None else o
            self.universe.append(np.sort(u[:UNIVERSE_N]))
        self._ema: dict = {}
        self._ret: dict = {}
        self._hh: dict = {}
        self._ll: dict = {}
        self.btc = p.col_index.get("BTCUSDT")
        self.eth = p.col_index.get("ETHUSDT")

    def ema(self, n: int) -> np.ndarray:
        if n not in self._ema:
            e = pd.DataFrame(self.p.C).ewm(span=n, adjust=False, min_periods=n).mean().to_numpy(copy=True)
            e[np.isnan(self.p.C)] = np.nan
            self._ema[n] = e
        return self._ema[n]

    def ret(self, n: int) -> np.ndarray:
        """Доходность за n дней по закрытиям: C[t] / C[t-n] − 1."""
        if n not in self._ret:
            self._ret[n] = self.p.C / _shift(self.p.C, n) - 1
        return self._ret[n]

    def mom_skip(self, n: int) -> np.ndarray:
        """Доходность за n дней без последнего дня: C[t-1] / C[t-1-n] − 1."""
        return _shift(self.ret(n), 1)

    def hh(self, n: int) -> np.ndarray:
        """Максимум high за n дней ДО дня t (без самого дня t)."""
        if n not in self._hh:
            self._hh[n] = _shift(pd.DataFrame(self.p.H).rolling(n, min_periods=n).max().to_numpy(), 1)
        return self._hh[n]

    def ll(self, n: int) -> np.ndarray:
        """Минимум low за n дней ДО дня t (без самого дня t)."""
        if n not in self._ll:
            self._ll[n] = _shift(pd.DataFrame(self.p.L).rolling(n, min_periods=n).min().to_numpy(), 1)
        return self._ll[n]


# ------------------------------------------------------------------ методы (24 варианта) и контроль
def variants() -> list[dict]:
    v = []
    for L in (14, 28, 56):
        for k in (5, 10):
            for flt in (False, True):
                v.append({"code": f"M1_L{L}_k{k}_{'btc' if flt else 'nf'}", "method": "M1", "L": L, "k": k,
                          "filter": flt})
    for N in (20, 50, 100):
        v.append({"code": f"M2_N{N}", "method": "M2", "N": N})
    for N in (20, 55):
        v.append({"code": f"M3_N{N}", "method": "M3", "N": N})
    for L in (1, 3):
        for k in (5, 10):
            v.append({"code": f"M4_L{L}_k{k}", "method": "M4", "L": L, "k": k})
    for L in (28, 56, 112):
        v.append({"code": f"M5_L{L}", "method": "M5", "L": L})
    assert len(v) == N_TRIALS
    return v


CONTROLS = ({"code": "B1", "method": "B1"}, {"code": "B2", "method": "B2"})
MAX_POS = 10
RANK_RET = 28


def _eq(cols) -> dict:
    cols = list(cols)
    return {int(j): 1.0 / len(cols) for j in cols} if cols else {}


def _top(cands: np.ndarray, score: np.ndarray, k: int, ascending: bool = False) -> np.ndarray:
    """k столбцов по score (NaN — в конце), при равенстве — по номеру столбца (детерминированно)."""
    if len(cands) <= k:
        return cands
    s = np.where(np.isnan(score), np.inf, score if ascending else -score)
    order = np.lexsort((cands, s))
    return cands[order[:k]]


class Decider:
    """Решение на закрытии дня t → (доли, режим) или None (без изменений).
    режим "rebalance" — привести к долям (недельная ребалансировка); "set" — торговать, только если набор монет
    отличается от текущего (ежедневные методы)."""

    def __init__(self, var: dict, ind: Ind):
        self.v, self.ind, self.p = var, ind, ind.p
        self.wd = self.p.weekday
        self.held: set = set()             # M3: намеченные позиции
        m = var["method"]
        if m == "M1":
            self.mom = ind.mom_skip(var["L"])
            self.btc_ema = ind.ema(100)
        elif m == "M2":
            self.e = ind.ema(var["N"])
            self.r28 = ind.ret(RANK_RET)
        elif m == "M3":
            self.hhN, self.llN = ind.hh(var["N"]), ind.ll(var["N"] // 2)
            self.r28 = ind.ret(RANK_RET)
        elif m == "M4":
            self.r = ind.ret(var["L"])
        elif m == "M5":
            self.r = ind.ret(var["L"])

    def reset(self) -> None:
        self.held = set()

    def __call__(self, t: int):
        m, C, U = self.v["method"], self.p.C, self.ind.universe[t]
        sunday = self.wd[t] == 6           # решение по закрытию воскресенья → исполнение в понедельник
        if m == "M1":
            if not sunday:
                return None
            if self.v["filter"]:
                b = self.ind.btc
                e = self.btc_ema[t, b] if b is not None else np.nan
                if np.isnan(e) or not C[t, b] > e:
                    return {}, "rebalance"
            sc = self.mom[t, U]
            ok = ~np.isnan(sc)
            return _eq(_top(U[ok], sc[ok], self.v["k"])), "rebalance"
        if m == "M2":
            e = self.e[t, U]
            sel = U[~np.isnan(e) & (C[t, U] > e)]
            return _eq(_top(sel, self.r28[t, sel], MAX_POS)), "set"
        if m == "M3":
            keep = set()
            for j in self.held:
                c, lo = C[t, j], self.llN[t, j]
                if np.isnan(c) or (not np.isnan(lo) and c < lo):
                    continue
                keep.add(j)
            hh = self.hhN[t, U]
            cand = np.array([j for j, h in zip(U, hh) if j not in keep and not np.isnan(h) and C[t, j] > h], int)
            free = MAX_POS - len(keep)
            if len(cand) and free > 0:
                keep |= {int(j) for j in _top(cand, self.r28[t, cand], free)}
            self.held = keep
            return _eq(sorted(keep)), "set"
        if m == "M4":
            sc = self.r[t, U]
            ok = ~np.isnan(sc)
            return _eq(_top(U[ok], sc[ok], self.v["k"], ascending=True)), "set"
        if m == "M5":
            if not sunday:
                return None
            w = {}
            for j in (self.ind.btc, self.ind.eth):
                if j is not None and not np.isnan(self.r[t, j]) and self.r[t, j] > 0:
                    w[int(j)] = 0.5
            return w, "rebalance"
        if m == "B1":
            if not sunday:
                return None
            return _eq(U), "rebalance"
        if m == "B2":
            return ({int(self.ind.btc): 1.0} if self.ind.btc is not None else {}), "set"
        raise ValueError(m)


def decisions(var: dict, ind: Ind, a: int, b: int) -> list:
    """Решения для дней исполнения a..b: элемент i — решение на закрытии дня a+i−1 (состояние M3 — с нуля)."""
    dec = Decider(var, ind)
    dec.reset()
    return [dec(d - 1) if d >= 1 else None for d in range(a, b + 1)]


# ------------------------------------------------------------------ симуляция выборки
@dataclass
class SimResult:
    values: np.ndarray                     # стоимость на закрытии каждого дня выборки (старт = 1)
    returns: np.ndarray
    turnover: float                        # сумма |изменений| / стоимость до сделки, за всю выборку
    entries: int
    exits: int
    forced_exits: int
    rebalances: int                        # дни исполнения, в которые решение изменило набор позиций
    realigns: int                          # дни, когда только выравнивались доли (набор тот же)
    exposure: float                        # средняя доля в монетах на закрытии
    costs: float                           # сумма издержек (доля начального капитала, без сложного процента)


def _cost_rate(fee: float, top: bool, slip: bool = True) -> float:
    return fee + ((SLIP_TOP if top else SLIP_REST) if slip else 0.0)


def simulate(p: Panel, ind: Ind, dec: list, a: int, b: int, fee: float, exit_cost_at_end: bool,
             slip: bool = True) -> SimResult:
    """Дни исполнения a..b (включительно). Начало — деньги; исполнение по open[d] решения дня d−1; оценка по close.
    В конце выборки позиции закрываются по close[b]; издержки выхода — только если exit_cost_at_end.
    slip=False вместе с fee=0 — расчёт «без издержек» (только описание, вне регистрации и критериев)."""
    O, C = p.O, p.C
    cash, hold = 1.0, {}
    n = b - a + 1
    vals = np.empty(n)
    expo = np.empty(n)
    turnover = costs = 0.0
    entries = exits = forced = rebal = realign = 0
    for i, d in enumerate(range(a, b + 1)):
        t = d - 1
        # 1) переоценка к открытию; монета без свечи дня d (конец истории) — выход по последнему close
        for j in list(hold):
            o = O[d, j]
            if np.isnan(o):
                v = hold.pop(j)
                c = v * _cost_rate(fee, False, slip)
                tot = cash + v + sum(hold.values())
                turnover += v / tot if tot > 0 else 0.0
                cash += v - c
                costs += c
                exits += 1
                forced += 1
            else:
                hold[j] *= o / C[t, j]
        # 2) исполнение решения дня t
        tgt = dec[i]
        if tgt is not None:
            w, mode = tgt
            w = {j: x for j, x in w.items() if not np.isnan(O[d, j])}   # не торгуется в день d — доля в деньгах
            if not (mode == "set" and set(w) == set(hold)):
                V = cash + sum(hold.values())
                keys = set(w) | set(hold)
                rate = {j: _cost_rate(fee, bool(t >= 0 and ind.top_slip[t, j]), slip) for j in keys}
                Vp = V
                for _ in range(8):                                   # V' = V − Σ c_j·|w_j·V' − h_j|
                    Vp = V - sum(rate[j] * abs(w.get(j, 0.0) * Vp - hold.get(j, 0.0)) for j in keys)
                traded = sum(abs(w.get(j, 0.0) * Vp - hold.get(j, 0.0)) for j in keys)
                ne = sum(1 for j in w if j not in hold)
                nx = sum(1 for j in hold if j not in w)
                if traded > 1e-12:
                    turnover += traded / V
                    costs += V - Vp
                    hold = {j: x * Vp for j, x in w.items() if x > 0}
                    cash = Vp - sum(hold.values())
                    entries += ne
                    exits += nx
                    if ne or nx:
                        rebal += 1
                    else:
                        realign += 1
        # 3) до закрытия дня d
        for j in hold:
            hold[j] *= C[d, j] / O[d, j]
        inv = sum(hold.values())
        vals[i] = cash + inv
        expo[i] = inv / vals[i] if vals[i] > 0 else 0.0
    if exit_cost_at_end and hold:
        c = sum(v * _cost_rate(fee, bool(ind.top_slip[b, j]), slip) for j, v in hold.items())
        turnover += sum(hold.values()) / vals[-1]
        vals[-1] -= c
        costs += c
    rets = vals / np.r_[1.0, vals[:-1]] - 1
    return SimResult(vals, rets, turnover, entries, exits, forced, rebal, realign, float(expo.mean()), costs)


# ------------------------------------------------------------------ метрики и статистика
EULER = 0.5772156649015329
_ND = statistics.NormalDist()


def sharpe_d(r: np.ndarray) -> float:
    """Дневной Sharpe (без годового множителя); нулевой разброс → 0."""
    sd = float(np.std(r, ddof=1)) if len(r) > 1 else 0.0
    return float(np.mean(r)) / sd if sd > 0 else 0.0


def max_dd(values: np.ndarray) -> float:
    peak = np.maximum.accumulate(np.r_[1.0, values])[1:]
    return float((values / peak - 1).min()) if len(values) else 0.0


def weekly_win(r: np.ndarray, day_idx: np.ndarray, p: Panel) -> float:
    wk = (p.days[day_idx] // DAY_MS + 3) // 7                          # номер недели с понедельника
    g = pd.Series(1 + r).groupby(wk).prod() - 1
    return float((g > 0).mean()) if len(g) else 0.0


def metrics(res: SimResult, day_idx: np.ndarray, p: Panel) -> dict:
    r, n = res.returns, len(res.returns)
    sd = float(np.std(r, ddof=1)) if n > 1 else 0.0
    return {"days": n, "ann_return": float(res.values[-1] ** (365 / n) - 1), "vol": sd * math.sqrt(365),
            "sharpe": sharpe_d(r) * math.sqrt(365), "mdd": max_dd(res.values),
            "turnover_yr": res.turnover * 365 / n, "rebalances": res.rebalances, "realigns": res.realigns,
            "trades": res.entries + res.exits, "entries": res.entries, "exits": res.exits,
            "forced_exits": res.forced_exits, "exposure": res.exposure, "costs": res.costs,
            "win_weeks": weekly_win(r, day_idx, p), "total_return": float(res.values[-1] - 1)}


def block_bootstrap(x: np.ndarray, block: int = 20, reps: int = 5000, seed: int = 20261211,
                    alpha: float = 0.05) -> dict:
    """Циклический блочный бутстреп среднего (блоки по `block` дней): среднее и 95% интервал."""
    x = np.asarray(x, float)
    n = len(x)
    rng = np.random.default_rng(seed)
    nb = -(-n // block)
    starts = rng.integers(0, n, size=(reps, nb))
    idx = ((starts[:, :, None] + np.arange(block)) % n).reshape(reps, nb * block)[:, :n]
    means = x[idx].mean(axis=1)
    return {"mean": float(x.mean()), "lo": float(np.quantile(means, alpha / 2)),
            "hi": float(np.quantile(means, 1 - alpha / 2)), "p_le0": float((means <= 0).mean())}


def expected_max_sr(var_sr: float, n_trials: int) -> float:
    """Ожидаемый максимум Sharpe из n_trials независимых попыток при нулевом истинном Sharpe (Bailey, López de Prado)."""
    if var_sr <= 0 or n_trials < 2:
        return 0.0
    return math.sqrt(var_sr) * ((1 - EULER) * _ND.inv_cdf(1 - 1 / n_trials)
                                + EULER * _ND.inv_cdf(1 - 1 / (n_trials * math.e)))


def psr(sr: float, sr0: float, T: int, skew: float, kurt: float) -> float:
    """Probabilistic Sharpe Ratio: P(истинный SR > sr0); sr — дневной, kurt — обычный (у нормального 3)."""
    den = 1 - skew * sr + (kurt - 1) / 4 * sr * sr
    if T < 2 or den <= 0:
        return float("nan")
    return _ND.cdf((sr - sr0) * math.sqrt(T - 1) / math.sqrt(den))


def moments(r: np.ndarray) -> tuple[float, float]:
    r = np.asarray(r, float)
    mu, sd = r.mean(), r.std()
    if sd == 0:
        return 0.0, 3.0
    z = (r - mu) / sd
    return float((z ** 3).mean()), float((z ** 4).mean())


def deflated_sharpe(series: dict, n_trials: int = N_TRIALS) -> dict:
    """DSR каждого варианта: PSR против ожидаемого максимума Sharpe n_trials попыток (разброс Sharpe — по вариантам)."""
    srs = {k: sharpe_d(r) for k, r in series.items()}
    var = float(np.var(list(srs.values()), ddof=1)) if len(srs) > 1 else 0.0
    sr0 = expected_max_sr(var, n_trials)
    out = {}
    for k, r in series.items():
        sk, ku = moments(r)
        out[k] = {"sr_daily": srs[k], "sr0_daily": sr0, "T": len(r), "skew": sk, "kurt": ku,
                  "dsr": psr(srs[k], sr0, len(r), sk, ku), "psr0": psr(srs[k], 0.0, len(r), sk, ku)}
    return out


# ------------------------------------------------------------------ подготовка данных и прогон
def data_checks(raw: dict, meta: dict) -> dict:
    """Сводка покрытия и проверки данных (без цен): пропуски, скачки open/close внутри участка, «привязанные» токены."""
    out = {"pairs_usdt": len(meta), "status": {}, "with_rows": 0, "with_rows_by_status": {}, "no_rows": [],
           "gaps": [], "jumps": [], "low_vol": []}
    for sym, (base, st) in meta.items():
        out["status"][st] = out["status"].get(st, 0) + 1
        rows = raw.get(sym)
        if not rows:
            out["no_rows"].append(sym)
            continue
        out["with_rows"] += 1
        out["with_rows_by_status"][st] = out["with_rows_by_status"].get(st, 0) + 1
        t = np.array([r[0] for r in rows], np.int64)
        o = np.array([r[1] for r in rows], float)
        c = np.array([r[4] for r in rows], float)
        dd = np.diff(t) // DAY_MS
        for i in np.flatnonzero(dd > 1):
            out["gaps"].append({"symbol": sym, "after": _day(int(t[i])), "missing_days": int(dd[i] - 1),
                                "ratio_open_to_prev_close": float(o[i + 1] / c[i])})
        cont = dd == 1
        jr = o[1:] / c[:-1]
        for i in np.flatnonzero(cont & ((jr > 1.5) | (jr < 1 / 1.5))):
            out["jumps"].append({"symbol": sym, "day": _day(int(t[i + 1])), "ratio_open_to_prev_close": float(jr[i])})
        if len(c) >= 30:
            lr = np.abs(np.diff(np.log(c)))
            if float(np.median(lr)) < 0.002:
                out["low_vol"].append({"symbol": sym, "base": base, "median_abs_logret": float(np.median(lr))})
    return out


def prepare(dest: str) -> dict:
    raw, meta = load_raw(dest)
    bases = {b for b, _ in meta.values()}
    tok = tokenized_equity(raw, meta)
    excl = {sym: exclusion(b, bases, tok) for sym, (b, _) in meta.items()}
    keep = {s: r for s, r in raw.items() if excl.get(s) is None}
    p = build_panel(keep, meta)
    eligible = np.ones(len(p.cols), bool)
    gem = np.array([b in GEMINI_COINS for b in p.base], bool)
    return {"raw": raw, "meta": meta, "excl": excl, "panel": p, "eligible": eligible, "gemini_mask": gem}


def _segs(p: Panel) -> list:
    return [(name, p.day_index(s), p.day_index(e)) for name, s, e in SEGMENTS]


def run_study(p: Panel, ind_main: Ind, ind_gem: Ind | None = None, profiles: dict | None = None,
              gem_profiles: tuple = ("P4", "P1"), log=print, gross: bool = True) -> dict:
    profiles = profiles or PROFILES
    allv = variants() + list(CONTROLS)
    segs = _segs(p)
    rows, series = [], {}
    jobs = [("main", ind_main, list(profiles))]
    if ind_gem is not None:
        jobs.append(("gemini", ind_gem, [k for k in gem_profiles if k in profiles]))
    t0 = time.time()
    for uni, ind, profs in jobs:
        for v in allv:
            for seg, a, b in segs:
                dec = decisions(v, ind, a, b)
                for pk in profs:
                    res = simulate(p, ind, dec, a, b, profiles[pk], exit_cost_at_end=(seg == "HOLD"))
                    m = metrics(res, np.arange(a, b + 1), p)
                    rows.append({"universe": uni, "variant": v["code"], "method": v["method"], "profile": pk,
                                 "seg": seg, **m})
                    series[(uni, v["code"], pk, seg)] = res.returns
                if uni == "main" and gross:                      # описание: без комиссии и проскальзывания
                    res = simulate(p, ind, dec, a, b, 0.0, seg == "HOLD", slip=False)
                    rows.append({"universe": uni, "variant": v["code"], "method": v["method"], "profile": "gross",
                                 "seg": seg, **metrics(res, np.arange(a, b + 1), p)})
            log(f"{uni} {v['code']} {round(time.time() - t0, 1)} с")
    idx = {(r["universe"], r["variant"], r["profile"], r["seg"]): r for r in rows}
    for r in rows:
        b1 = idx.get((r["universe"], "B1", r["profile"], r["seg"]))
        r["sharpe_minus_b1"] = r["sharpe"] - b1["sharpe"] if b1 else None
        r["ann_minus_b1"] = r["ann_return"] - b1["ann_return"] if b1 else None
    # Deflated Sharpe (VAL+HOLD) и критерии по каждому профилю
    dsr, crit, boot = {}, {}, {}
    codes = [v["code"] for v in variants()]
    for uni, _, profs in jobs:
        for pk in profs:
            comb = {c: np.r_[series[(uni, c, pk, "VAL")], series[(uni, c, pk, "HOLD")]] for c in codes}
            d = deflated_sharpe(comb, N_TRIALS)
            dsr[f"{uni}|{pk}"] = d
            for c in codes:
                val, hold = idx[(uni, c, pk, "VAL")], idx[(uni, c, pk, "HOLD")]
                bv, bh = idx[(uni, "B1", pk, "VAL")], idx[(uni, "B1", pk, "HOLD")]
                k = [val["sharpe"] > 0 and hold["sharpe"] > 0,
                     val["sharpe"] > bv["sharpe"] and hold["sharpe"] > bh["sharpe"],
                     hold["mdd"] >= bh["mdd"],
                     all(x["rebalances"] >= 50 or x["trades"] >= 100 for x in (val, hold)),
                     bool(d[c]["dsr"] >= 0.90)]
                crit[f"{uni}|{pk}|{c}"] = {"c1": k[0], "c2": k[1], "c3": k[2], "c4": k[3], "c5": k[4],
                                           "all": all(k), "dsr": d[c]["dsr"]}
            if pk in ("P4", "P1"):
                for c in codes + ["B2"]:
                    for seg in ("VAL", "HOLD", "VAL+HOLD"):
                        parts = ("VAL", "HOLD") if seg == "VAL+HOLD" else (seg,)
                        x = np.concatenate([series[(uni, c, pk, s)] - series[(uni, "B1", pk, s)] for s in parts])
                        boot[f"{uni}|{pk}|{c}|{seg}"] = block_bootstrap(x)
    return {"rows": rows, "dsr": dsr, "criteria": crit, "bootstrap": boot, "seconds": round(time.time() - t0, 1)}


# ------------------------------------------------------------------ таблицы отчёта (только агрегаты)
def _pct(x, d=1):
    return "—" if x is None or (isinstance(x, float) and math.isnan(x)) else f"{x * 100:+.{d}f}%".replace(".", ",")


def _num(x, d=2):
    return "—" if x is None or (isinstance(x, float) and math.isnan(x)) else f"{x:+.{d}f}".replace(".", ",")


def _f(x, d=1):
    return "—" if x is None else f"{x:.{d}f}".replace(".", ",")


def table_metrics(res: dict, uni: str, pk: str, segs=("DEV", "VAL", "HOLD")) -> str:
    idx = {(r["universe"], r["variant"], r["profile"], r["seg"]): r for r in res["rows"]}
    head = ("| вариант | выборка | доходность, год | волатильность | Sharpe | макс. просадка | оборот, раз/год "
            "| ребаланс. / сделки | Sharpe − B1 | доходность − B1 | прибыльных недель | доля в монетах |\n"
            "|---|---|---|---|---|---|---|---|---|---|---|---|\n")
    out = [head]
    for v in [x["code"] for x in variants()] + ["B1", "B2"]:
        for s in segs:
            r = idx.get((uni, v, pk, s))
            if not r:
                continue
            b1 = v != "B1"
            out.append(f"| {v} | {s} | {_pct(r['ann_return'])} | {_f(r['vol'] * 100, 0)}% | {_num(r['sharpe'])} | "
                       f"{_pct(r['mdd'])} | {_f(r['turnover_yr'])} | {r['rebalances']} / {r['trades']} | "
                       f"{_num(r['sharpe_minus_b1']) if b1 else '—'} | {_pct(r['ann_minus_b1']) if b1 else '—'} | "
                       f"{_f(r['win_weeks'] * 100, 0)}% | {_f(r['exposure'] * 100, 0)}% |\n")
    return "".join(out)


def table_criteria(res: dict, uni: str, pk: str) -> str:
    out = ["| вариант | 1 Sharpe>0 | 2 >B1 | 3 просадка | 4 число | 5 DSR | DSR | превышение над B1 VAL+HOLD, б.п./день "
           "[95% ДИ] | итог |\n|---|---|---|---|---|---|---|---|---|\n"]
    for v in [x["code"] for x in variants()]:
        c = res["criteria"][f"{uni}|{pk}|{v}"]
        b = res["bootstrap"].get(f"{uni}|{pk}|{v}|VAL+HOLD")
        bs = (f"{b['mean'] * 1e4:+.1f} [{b['lo'] * 1e4:+.1f}; {b['hi'] * 1e4:+.1f}]".replace(".", ",") if b else "—")
        mk = lambda x: "да" if x else "нет"  # noqa: E731
        out.append(f"| {v} | {mk(c['c1'])} | {mk(c['c2'])} | {mk(c['c3'])} | {mk(c['c4'])} | {mk(c['c5'])} | "
                   f"{_f(c['dsr'], 3)} | {bs} | **{'КАНДИДАТ' if c['all'] else 'нет'}** |\n")
    return "".join(out)


def table_profiles(res: dict, uni: str = "main") -> str:
    idx = {(r["universe"], r["variant"], r["profile"], r["seg"]): r for r in res["rows"]}
    profs = [k for k in (*PROFILES, "gross") if any(r["profile"] == k and r["universe"] == uni
                                                   for r in res["rows"])]
    label = {"gross": "без издержек"}
    out = ["| вариант | " + " | ".join(f"{label.get(k, k)} VAL / HOLD" for k in profs) + " |\n|---|"
           + "---|" * len(profs) + "\n"]
    for v in [x["code"] for x in variants()] + ["B1", "B2"]:
        cells = []
        for k in profs:
            a, b = idx.get((uni, v, k, "VAL")), idx.get((uni, v, k, "HOLD"))
            cells.append(f"{_num(a['sharpe'])} / {_num(b['sharpe'])}" if a and b else "—")
        out.append(f"| {v} | " + " | ".join(cells) + " |\n")
    passed = []
    for k in profs:
        if k == "gross":
            passed.append("вне критериев")
            continue
        n = sum(1 for v in variants() if res["criteria"].get(f"{uni}|{k}|{v['code']}", {}).get("all"))
        passed.append(str(n))
    out.append("| **прошли все 5 критериев** | " + " | ".join(passed) + " |\n")
    return "".join(out)


def table_gemini(res: dict) -> str:
    idx = {(r["universe"], r["variant"], r["profile"], r["seg"]): r for r in res["rows"]}
    out = ["| вариант | P4 Sharpe VAL / HOLD | P4 − B1 (Gemini) VAL / HOLD | P4 критериев | P1 Sharpe VAL / HOLD | "
           "P1 критериев |\n|---|---|---|---|---|---|\n"]
    for v in [x["code"] for x in variants()] + ["B1", "B2"]:
        cells = []
        for k in ("P4", "P1"):
            a, b = idx.get(("gemini", v, k, "VAL")), idx.get(("gemini", v, k, "HOLD"))
            if not (a and b):
                cells.append("—")
                continue
            cells.append(f"{_num(a['sharpe'])} / {_num(b['sharpe'])}")
            if k == "P4":
                cells.append(f"{_num(a['sharpe_minus_b1'])} / {_num(b['sharpe_minus_b1'])}" if v != "B1" else "—")
            c = res["criteria"].get(f"gemini|{k}|{v}")
            cells.append(f"{sum(c[x] for x in ('c1', 'c2', 'c3', 'c4', 'c5'))}/5" if c else "—")
        out.append(f"| {v} | " + " | ".join(cells) + " |\n")
    return "".join(out)


def run_cli(a) -> int:
    t0 = time.time()
    prep = prepare(a.dir)
    p = prep["panel"]
    checks = data_checks(prep["raw"], prep["meta"])
    ind = Ind(p, prep["eligible"])
    gind = Ind(p, prep["eligible"], restrict=prep["gemini_mask"])
    res = run_study(p, ind, gind)
    excl = prep["excl"]
    gem_found = sorted({b for b in p.base if b in GEMINI_COINS})
    umain = [len(u) for u in ind.universe]
    ugem = [len(u) for u in gind.universe]
    segs = _segs(p)
    cover = {
        "pairs_usdt": checks["pairs_usdt"], "status": checks["status"], "with_rows": checks["with_rows"],
        "with_rows_by_status": checks["with_rows_by_status"], "no_rows": checks["no_rows"],
        "excluded": {k: sorted(s for s, x in excl.items() if x == k) for k in sorted({x for x in excl.values() if x})},
        "panel_symbols": len(set(p.sym)), "panel_columns": len(p.cols),
        "panel_break_symbols": sum(1 for s in set(p.sym) if prep["meta"][s][1] == "BREAK"),
        "gaps": checks["gaps"], "jumps": checks["jumps"], "low_vol": checks["low_vol"],
        "universe_size": {name: {"min": int(min(umain[a:b + 1])), "median": float(np.median(umain[a:b + 1]))}
                          for name, a, b in segs},
        "gemini_universe_size": {name: {"min": int(min(ugem[a:b + 1])), "median": float(np.median(ugem[a:b + 1]))}
                                 for name, a, b in segs},
        "gemini_found": gem_found, "gemini_missing": sorted(set(GEMINI_COINS) - set(gem_found)),
        "ever_in_universe": int(len({int(j) for u in ind.universe for j in u})),
    }
    out = {"registration": "docs/METHODS_R3_PREREG.md (c345816)", "created_at":
           datetime.now(timezone.utc).isoformat(timespec="seconds"), "coverage": cover, "profiles": PROFILES,
           "slippage": {"top20": SLIP_TOP, "rest": SLIP_REST}, "variants": variants(),
           "rows": res["rows"], "criteria": res["criteria"], "dsr": res["dsr"], "bootstrap": res["bootstrap"],
           "seconds": round(time.time() - t0, 1)}
    with open(a.out, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=1, default=float)
    if a.tables:
        with open(a.tables, "w", encoding="utf-8") as f:
            for pk in ("P4", "P1"):
                f.write(f"\n### Метрики, {pk}\n\n" + table_metrics(res, "main", pk))
                f.write(f"\n### Критерии, {pk}\n\n" + table_criteria(res, "main", pk))
            f.write("\n### Профили\n\n" + table_profiles(res))
            f.write("\n### Gemini\n\n" + table_gemini(res))
    print(json.dumps({"out": a.out, "seconds": out["seconds"],
                      "candidates": {k: [c.split("|")[2] for c, v in res["criteria"].items()
                                         if v["all"] and c.startswith(k)] for k in ("main|P4", "main|P1")}},
                     ensure_ascii=False))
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
    ap.add_argument("--only", nargs="*")
    ap.add_argument("--out", default=os.path.join("docs", "METHODS_R3_RESULTS.json"))
    ap.add_argument("--tables", default=None, help="файл markdown с таблицами для отчёта")
    a = ap.parse_args()
    if a.cmd == "fetch":
        m = asyncio.run(fetch(a.dir, a.rate, a.only))
        ok = sum(1 for r in m["log"] if r.get("ok"))
        print(json.dumps({"pairs": m["pairs_usdt"], "ok": ok, "requests": m["requests"], "errors": m["errors"],
                          "wall_sec": m["wall_sec"]}, ensure_ascii=False))
        return 0
    return run_cli(a)


if __name__ == "__main__":
    sys.exit(_main())
