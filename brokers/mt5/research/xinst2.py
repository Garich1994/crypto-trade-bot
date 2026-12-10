"""Новые классы активов: допущенные владельцем правила D1 на криптовалютах, ETF США и акциях США.

Предрегистрация (ветка trading/research-xinst, 2026-12-09) — фиксируется в git ДО загрузки данных и ДО любого
прогона правил на них. Прогон: `scripts/mt5_research_xinst2.py --run` (один раз; повтор запрещён).

Зачем. Пакет «вне вселенной» (xinst.py, коммит 264b082) проверял те же правила на кроссах G8 и металлов —
это отношения тех же валют и металлов, что и во вселенной разработки. Здесь — классы активов, которые эти
правила не видели НИКОГДА: криптовалюты (публичные свечи Binance), ETF и крупные акции США (публичный график
Yahoo). Параметры не перебираются: одна фиксированная конфигурация на семейство, 2 семейства × 3 набора = 6
проверок (6 испытаний в журнале). Отрицательный результат — тоже результат.

Что неизменно: функции семейств, features.py, simulator.py, costs.py (от них зависит `desk.rule_hash`),
параметры из реестра. Новое здесь (отдельный файл): модель издержек площадки в долях цены (`VenueCosts` —
подкласс SymbolCosts, расчёт симулятора тот же), загрузчики публичных данных, сводки и учёт в реестре БЕЗ гипотез
(новая гипотеза стала бы кандидатом отдела). Допуски, права, лимиты, настройки отдела и Alpaca не меняются.

Данные — недоверенные: только числа из ответов, ремонт и отбраковка баров по заранее заданным правилам
(`clean_rows`), хеш каждого сырого файла в отчёте. Ключей API нет, стоимость $0.
"""
from __future__ import annotations

import calendar
import hashlib
import json
import time
from pathlib import Path

import numpy as np

from brokers.mt5.research import features as F
from brokers.mt5.research import protocol as PR
from brokers.mt5.research import xinst as X
from brokers.mt5.research.costs import BASE, DAY, STRESS, CostScenario, SymbolCosts
from strategy_lab import stats as st

TITLE = "New asset classes D1 (crypto, US ETFs, US stocks) 2026-12-09"
TF = "1d"
NOTE_TAG = "xinst2"
#: допущенные гипотезы и отпечатки правил — те же, что в пакете xinst (сверяются с реестром перед прогоном)
ADMITTED = X.ADMITTED

# ------------------------------------------------------------------------------------------- предрегистрация
#: наборы инструментов. Отбор — по ликвидности и длине истории, БЕЗ результатов правил:
#: * crypto — 14 крупнейших монет с парой USDT на Binance spot, торгуемых там с 2020 года или раньше;
#: * us_etf — 25 самых ликвидных ETF США (широкий рынок, страны, сырьё, облигации, сектора SPDR);
#: * us_stocks — 30 акций индекса Dow Jones (состав на ноябрь 2024). ОГРАНИЧЕНИЕ: это нынешние члены индекса —
#:   ошибка выжившего (компании, выпавшие из индекса, не учтены); вывод по набору — с этой оговоркой.
UNIVERSES: dict[str, dict] = {
    "crypto": {
        "source": "binance-vision:spot", "market": "crypto_spot",
        "symbols": ("BTCUSDT", "ETHUSDT", "BNBUSDT", "XRPUSDT", "ADAUSDT", "DOGEUSDT", "LTCUSDT", "LINKUSDT",
                    "TRXUSDT", "XLMUSDT", "ETCUSDT", "SOLUSDT", "DOTUSDT", "AVAXUSDT"),
        "start": "history start",
        # издержки на сторону, доли цены; финансирование позиции — годовая ставка на стоимость, ОБЕ стороны
        "costs": {"fee_side": 0.0025, "spread_slip_side": 0.0005, "financing_annual": 0.10},
        "venues": "MetaQuotes-Demo: криптовалютных CFD нет. Демо-площадки: Binance Spot Testnet (только лонг), "
                  "Binance USDⓈ-M Futures Testnet (лонг и шорт, ставка финансирования), Alpaca paper (крипто — "
                  "только лонг). Подключение любой площадки — решение владельца.",
    },
    "us_etf": {
        "source": "yahoo:chart", "market": "us_etf",
        "symbols": ("SPY", "QQQ", "DIA", "IWM", "EFA", "EEM", "EWJ", "FXI", "EWZ", "GLD", "SLV", "TLT", "IEF", "LQD",
                    "HYG", "XLE", "XLF", "XLK", "XLV", "XLI", "XLU", "XLP", "XLY", "XLB", "VNQ"),
        "start": "2003-01-01",
        "costs": {"fee_side": 0.0001, "spread_slip_side": 0.0005, "financing_annual": 0.03},
        "venues": "MetaQuotes-Demo, раздел Nasdaq: 22 из 25 в режиме full (SPY, QQQ, DIA — disabled), биржевой тип "
                  "расчёта, поток с задержкой 900 с; возможность шорта на сервере не проверялась. Alpaca paper "
                  "(акции/ETF, шорт — по доступности бумаг).",
    },
    "us_stocks": {
        "source": "yahoo:chart", "market": "us_stock",
        "symbols": ("AAPL", "AMGN", "AMZN", "AXP", "BA", "CAT", "CRM", "CSCO", "CVX", "DIS", "GS", "HD", "HON", "IBM",
                    "JNJ", "JPM", "KO", "MCD", "MMM", "MRK", "MSFT", "NKE", "NVDA", "PG", "SHW", "TRV", "UNH", "V",
                    "VZ", "WMT"),
        "start": "2003-01-01",
        "costs": {"fee_side": 0.0001, "spread_slip_side": 0.0010, "financing_annual": 0.03},
        "venues": "MetaQuotes-Demo, раздел Nasdaq: все 30 в режиме full, биржевой тип расчёта, поток с задержкой "
                  "900 с; возможность шорта на сервере не проверялась. Alpaca paper (шорт — по доступности бумаг).",
    },
}
#: стресс-сценарий: все компоненты издержек × 2
STRESS_MULT = 2.0

#: отбор инструментов внутри набора (только данные): ≥ 5 лет и ≥ 1260 баров D1 после ремонта; отремонтировано
#: или отброшено ≤ 1 % баров
ELIGIBILITY = {"min_years": 5.0, "min_bars": F.WARMUP + 1010, "max_bad_share": 0.01}

#: граница 70/30: 70 % календарного окна набора — от первого бара после прогрева (самый ранний инструмент) до
#: последнего бара; округление вниз до начала месяца (как в протоколе)
DEV_SHARE = 0.70

CRITERIA = (
    "Проверки: 2 семейства × 3 набора = 6, каждая — все инструменты набора вместе, вся история после прогрева, "
    "фиксированные параметры владельца, базовые издержки набора. Кандидат для ЭКСПЕРИМЕНТАЛЬНОГО допуска — весь "
    "набор (инструменты по результатам не отбираются), если выполнено A или B и ожидание при издержках ×2 > 0. "
    "A (сильный): ≥ 30 сделок и нижняя граница 95 % ДИ ожидания R (блочный бутстреп) > 0. "
    "B (слабый): ожидание R > 0 и в первых 70 %, и в последних 30 % окна, в каждой части ≥ 30 сделок. "
    "Отдельно сообщается p с поправкой Holm по 6 проверкам и Бонферрони по реестру — как информация (для A "
    "ожидается Holm p < 0.05; если нет — это указывается). Описательно: по инструментам (концентрация: доля лучшего "
    "в положительной сумме R, худший инструмент, ожидание без лучшего), по годам, лонги/шорты отдельно, случайный "
    "вход (95-й перцентиль). Допуски, права, лимиты и настройки отдела не меняются; решение — владельца.")


def definition() -> dict:
    return {"title": TITLE, "tf": TF, "admitted": ADMITTED, "universes": UNIVERSES, "stress_mult": STRESS_MULT,
            "eligibility": ELIGIBILITY, "dev_share": DEV_SHARE, "criteria": CRITERIA, "warmup": F.WARMUP}


def definition_sha() -> str:
    return hashlib.sha256(json.dumps(definition(), sort_keys=True, default=str).encode()).hexdigest()[:16]


def _date_s(s: str) -> int:
    return 0 if s == "history start" else calendar.timegm(time.strptime(s, "%Y-%m-%d"))


# --------------------------------------------------------------------------------------------- загрузка
def binance_url(symbol: str, start_ms: int) -> str:
    return (f"https://data-api.binance.vision/api/v3/klines?symbol={symbol}&interval=1d&startTime={int(start_ms)}"
            "&limit=1000")


def yahoo_url(symbol: str) -> str:
    return (f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}?period1=0&period2=9999999999"
            "&interval=1d&events=div%2Csplit&includeAdjustedClose=true")


def parse_binance(pages: list, now_ms: int) -> list[dict]:
    """Свечи klines → бары; только закрытые (время закрытия < момента загрузки)."""
    rows = []
    for page in pages:
        for k in page:
            if int(k[6]) >= now_ms:
                continue
            rows.append({"t": int(k[0]) // 1000, "o": float(k[1]), "h": float(k[2]), "l": float(k[3]),
                         "c": float(k[4])})
    return rows


def parse_yahoo(doc: dict, now_s: int) -> list[dict]:
    """График Yahoo → бары. Цены корректируются на дивиденды и сплиты (множитель adjclose/close на весь бар) —
    тогда и лонг, и шорт учитывают дивиденды. Бар дня загрузки (возможно незакрытый) и позже — отбрасываются."""
    r = doc["chart"]["result"][0]
    ts = r.get("timestamp") or []
    q = r["indicators"]["quote"][0]
    adj = (r["indicators"].get("adjclose") or [{}])[0].get("adjclose") or [None] * len(ts)
    today = now_s // DAY * DAY
    rows = []
    for i, t in enumerate(ts):
        vals = (q["open"][i], q["high"][i], q["low"][i], q["close"][i], adj[i])
        d = int(t) // DAY * DAY
        if d >= today:
            continue
        if any(v is None for v in vals):
            rows.append({"t": d, "o": float("nan"), "h": float("nan"), "l": float("nan"), "c": float("nan")})
            continue
        o, h, lo, c, a = (float(v) for v in vals)
        f = a / c if c > 0 else float("nan")
        rows.append({"t": d, "o": o * f, "h": h * f, "l": lo * f, "c": c * f})
    return rows


def clean_rows(rows: list[dict], start_s: int = 0) -> tuple[list[dict], dict]:
    """Ремонт и отбраковка (правила заданы заранее): бары с нечисловыми или неположительными ценами отбрасываются;
    максимум/минимум расширяются до открытия/закрытия; дубли времени — последний; порядок по времени."""
    by_t: dict[int, dict] = {}
    for r in rows:
        if r["t"] >= start_s:
            by_t[r["t"]] = r
    out, dropped, repaired = [], 0, 0
    for t in sorted(by_t):
        r = by_t[t]
        v = np.array([r["o"], r["h"], r["l"], r["c"]], float)
        if not np.all(np.isfinite(v)) or np.any(v <= 0):
            dropped += 1
            continue
        h, lo = max(v), min(v)
        if h != r["h"] or lo != r["l"]:
            repaired += 1
        out.append({"open_time_ms": t * 1000, "open": float(v[0]), "high": float(h), "low": float(lo),
                    "close": float(v[3]), "spread_points": 0})
    n = len(by_t)
    return out, {"raw": n, "dropped": dropped, "repaired": repaired,
                 "bad_share": round((dropped + repaired) / n, 5) if n else None}


def eligibility(rows: list[dict], qa: dict) -> dict:
    reasons, m = [], {"bars": len(rows), **qa}
    if rows:
        t0, t1 = rows[0]["open_time_ms"] // 1000, rows[-1]["open_time_ms"] // 1000
        m["first"], m["last"] = PR._iso(t0), PR._iso(t1)
        m["years"] = round((t1 - t0) / (365.25 * DAY), 2)
    if len(rows) < ELIGIBILITY["min_bars"] or (m.get("years") or 0) < ELIGIBILITY["min_years"]:
        reasons.append(f"история {m.get('years')} лет / {len(rows)} баров < {ELIGIBILITY['min_years']} лет / "
                       f"{ELIGIBILITY['min_bars']}")
    if (qa.get("bad_share") or 0) > ELIGIBILITY["max_bad_share"]:
        reasons.append(f"отремонтировано/отброшено {qa['bad_share']:.1%} баров > {ELIGIBILITY['max_bad_share']:.0%}")
    return {"ok": not reasons, "reasons": reasons, "metrics": m}


# --------------------------------------------------------------------------------------------- издержки площадки
def _mult(scenario: CostScenario) -> float:
    return STRESS_MULT if scenario.name == "stress" else 1.0


class VenueCosts(SymbolCosts):
    """Издержки площадки в долях цены для того же симулятора (1 «лот» = 1 единица актива, прибыль в USD).

    Круг (комиссия обеих сторон + спред и проскальзывание обеих сторон) задаётся как «спред» бара в цене:
    `rt × open бара`. Симулятор берёт его один раз за сделку: лонг — на входе, шорт — на выходе (как спред MT5);
    отдельное проскальзывание = 0 (уже внутри круга и берётся и при выходе по цели — консервативно).
    Финансирование: `financing_annual × дни удержания / 365 × цена входа`, списывается с ОБЕИХ сторон."""

    def __init__(self, b: F.Bars, venue_costs: dict, scenario: CostScenario = BASE):
        k = _mult(scenario)
        self.spec = {"name": b.symbol, "point": 1.0, "trade_contract_size": 1.0, "currency_profit": "USD"}
        self.sc = scenario
        self.pt, self.cs = 1.0, 1.0
        self.rt = 2.0 * (venue_costs["fee_side"] + venue_costs["spread_slip_side"]) * k
        self.spread_pts = self.rt * b.o
        self.med_spread = float(np.median(self.spread_pts))
        self.slip = 0.0
        self.fin = float(venue_costs["financing_annual"]) * k
        self.tz, self.fx, self.ccy, self.swap_ok = None, None, "USD", True
        self._t, self._o = b.t, b.o

    def usd(self, amount_profit_ccy, t_s):
        return amount_profit_ccy

    def convertible(self) -> bool:
        return True

    def rollovers(self, entry_utc: int, exit_utc: int) -> float:
        return max(0.0, (int(exit_utc) - int(entry_utc)) / DAY)

    def swap_per_lot_usd(self, side: int, entry_utc: int, exit_utc: int) -> float:
        i = int(np.clip(np.searchsorted(self._t, int(entry_utc)), 0, len(self._o) - 1))
        return -self.fin * self.rollovers(entry_utc, exit_utc) / 365.0 * float(self._o[i]) * self.cs

    def commission_per_lot(self) -> float:
        return 0.0


class ExtData:
    """Набор внешних данных с интерфейсом protocol.Data, который используют run_single, random_control, regimes."""

    def __init__(self, name: str, rows_by_symbol: dict[str, list[dict]]):
        u = UNIVERSES[name]
        self.name, self.tf, self.source, self.market = name, TF, u["source"], u["market"]
        self.venue_costs = u["costs"]
        self.bars: dict[str, F.Bars] = {s: F.from_rows(s, TF, r) for s, r in sorted(rows_by_symbol.items())}
        self.specs = {s: {"name": s, "volume_min": 1, "volume_step": 1, "trade_contract_size": 1.0}
                      for s in self.bars}
        self.excluded: dict[str, str] = {}
        for b in self.bars.values():
            b.cache["universe"] = self.bars
        self.start = min(int(b.t[F.WARMUP]) for b in self.bars.values())
        self.end = max(int(b.t[-1]) for b in self.bars.values())
        self.oos_start = PR._month_floor(int(self.start + DEV_SHARE * (self.end - self.start)))

    def costs(self, s: str, scenario: CostScenario = BASE) -> VenueCosts:
        return VenueCosts(self.bars[s], self.venue_costs, scenario)

    def idx(self, s: str, t_s: int) -> int:
        return int(np.searchsorted(self.bars[s].t, t_s))

    def dataset_meta(self) -> list[dict]:
        return [{"symbol": s, "tf": TF, "source": self.source, "bars": len(b), "first": int(b.t[0]),
                 "last": int(b.t[-1]), "sha256": PR.data_sha(b)} for s, b in self.bars.items()]


# --------------------------------------------------------------------------------------------- оценка
def run_family(data: ExtData, fam: str, params: dict, scenario: CostScenario = BASE) -> list:
    return PR.run_single(data, fam, params, t0=0, t1=2 ** 62, scenario=scenario)


def summarize(trades, data: ExtData, stress=None) -> dict:
    out = {**PR._brief(PR._summ(trades)), "costs": X.cost_stats(trades, data)}
    if trades:
        out["long_share"] = round(float(np.mean([t.side > 0 for t in trades])), 3)
        out["first_entry"], out["last_entry"] = PR._iso(trades[0].entry_t), PR._iso(trades[-1].entry_t)
    if stress is not None:
        out["stress_expectancy_r"] = PR._summ(stress)["expectancy_r"]
    return out


def concentration(trades) -> dict:
    by = PR.by_symbol(trades)
    if not by:
        return {}
    pos = {s: v["sum_r"] for s, v in by.items() if v["sum_r"] > 0}
    best = max(by, key=lambda s: by[s]["sum_r"])
    worst = min(by, key=lambda s: by[s]["sum_r"])
    rest = [t.r for t in trades if t.symbol != best]
    return {"symbols_with_trades": len(by), "positive_symbols": len(pos),
            "best_symbol": best, "best_sum_r": by[best]["sum_r"],
            "best_share_of_positive": round(max(pos.values()) / sum(pos.values()), 3) if pos else None,
            "worst_symbol": worst, "worst_sum_r": by[worst]["sum_r"],
            "expectancy_without_best": round(float(np.mean(rest)), 4) if rest else None}


def evaluate(data: ExtData, fam: str, params: dict, *, random_reps: int = PR.RANDOM_REPS) -> dict:
    tr = run_family(data, fam, params)
    tr_s = run_family(data, fam, params, scenario=STRESS)
    a = data.oos_start
    res = {"universe": data.name, "family": fam, "tf": TF, "params": params, "symbols": sorted(data.bars),
           "primary": summarize(tr, data, tr_s),
           "first70": summarize([t for t in tr if t.entry_t < a], data, [t for t in tr_s if t.entry_t < a]),
           "last30": summarize([t for t in tr if t.entry_t >= a], data, [t for t in tr_s if t.entry_t >= a]),
           "split_utc": PR._iso(a),
           "longs": summarize([t for t in tr if t.side > 0], data, [t for t in tr_s if t.side > 0]),
           "shorts": summarize([t for t in tr if t.side < 0], data, [t for t in tr_s if t.side < 0]),
           "concentration": concentration(tr), "by_symbol": PR.by_symbol(tr), "by_year": PR.by_year(tr),
           "regimes": PR.regimes(data, tr),
           "random_control": PR.random_control(data, params, tr, t0=0, t1=2 ** 62, reps=random_reps),
           "trades_sha": PR._sha([t.to_dict() for t in tr])}
    return res


def decide(results: list[dict], global_family_size: int) -> list[dict]:
    holm = st.holm([r["primary"].get("p_value") for r in results])
    for r, ph in zip(results, holm):
        p, f, la = r["primary"], r["first70"], r["last30"]
        n = p.get("trades") or 0
        ci = p.get("ci_expectancy") or [None, None]
        stress_ok = (p.get("stress_expectancy_r") or -1) > 0
        crit_a = n >= PR.MIN_TRADES and ci[0] is not None and ci[0] > 0
        crit_b = all((s.get("trades") or 0) >= PR.MIN_TRADES and (s.get("expectancy_r") or -1) > 0 for s in (f, la))
        if (crit_a or crit_b) and stress_ok:
            status = "candidate_A" if crit_a else "candidate_B"
        elif n < PR.MIN_TRADES:
            status = "insufficient_sample"
        elif (p.get("expectancy_r") or -1) <= 0:
            status = "rejected_negative"
        else:
            status = "positive_not_confirmed"
        rc = r["random_control"].get("p95")
        r.update({"p_holm": ph, "p_global": st.bonferroni_global(p.get("p_value"), global_family_size),
                  "global_family_size": global_family_size, "criterion_a": crit_a, "criterion_b": crit_b,
                  "stress_positive": stress_ok, "holm_significant": ph is not None and ph < PR.ALPHA,
                  "beats_random_p95": rc is not None and (p.get("expectancy_r") or -9) > rc, "status": status,
                  "candidate_symbols": r["symbols"] if status.startswith("candidate") else []})
    return results


# --------------------------------------------------------------------------------------------- реестр
def record(reg, results: list[dict], datas: dict[str, ExtData], *, series_id: str | None,
           git_commit: str | None) -> dict:
    """Учёт без гипотез: исследование, 1 точка «сетки» (испытание) на проверку, журнал периодов, +N внешних
    OOS-проверок. Допуски, права, статусы гипотез не трогаются."""
    before = reg.total_trials()
    for r in results:
        d = datas[r["universe"]]
        syms = sorted(d.bars)
        sid = reg.create_study(
            title=f"{NOTE_TAG} {r['universe']} {r['family']} {TF}", tf=TF, source=d.source, market=d.market,
            symbols=syms, split={"first70": [0, d.oos_start], "last30": [d.oos_start, 2 ** 62], "primary": "full"},
            config={"family": r["family"], "kind": "new_asset_class_confirmation", "params": r["params"],
                    "admitted_hypothesis": ADMITTED[r["family"]]["hypothesis_id"], "batch": TITLE,
                    "universe": r["universe"], "costs": d.venue_costs, "definition_sha": definition_sha(),
                    "git_commit": git_commit},
            datasets=d.dataset_meta(), code_version=PR.code_hash(), methodology_version=PR.METHODOLOGY)
        p = r["primary"]
        reg.record_grid(sid, r["family"], PR.FAM.VERSION, r["params"],
                        {k: p.get(k) for k in ("trades", "expectancy_r", "win_rate", "profit_factor", "p_value")})
        for s in syms:
            reg.record_usage(source=d.source, market=d.market, symbol=s, tf=TF, segment="oos",
                             start_ms=int(d.bars[s].t[0]) * 1000, end_ms=(int(d.bars[s].t[-1]) + DAY) * 1000,
                             study_id=sid, note=f"{r['family']}|{TF}|{NOTE_TAG}")
        body = {k: v for k, v in r.items() if not k.startswith("_")}
        body["decision"] = r["status"]
        reg.finish_study(sid, body, PR._sha(body))
        if series_id:
            reg.link_study(sid, series_id)
        r["study_id"] = sid
    reg.record_external_tests(len(results), f"{time.strftime('%Y-%m-%d', time.gmtime())}: {TITLE} — "
                              f"{len(results)} проверок фиксированных допущенных правил на новых классах активов "
                              "(без гипотез в реестре)")
    return {"before": before, "after": reg.total_trials()}


# --------------------------------------------------------------------------------------------- отчёт
def _row(name: str, s: dict) -> str:
    ci = s.get("ci_expectancy") or [None, None]
    pf = s.get("profit_factor")
    pf = f"{pf:.2f}" if isinstance(pf, (int, float)) else (pf or "—")
    wr = s.get("win_rate")
    return (f"| {name} | {s.get('trades', 0)} | {'—' if wr is None else f'{wr:.1%}'} | {X._fmt(s.get('expectancy_r'))} "
            f"| [{X._fmt(ci[0])}; {X._fmt(ci[1])}] | {pf} | {X._fmt(s.get('sum_r'), 1)} | "
            f"{(s.get('costs') or {}).get('cost_pct_of_r', '—')} | {X._fmt(s.get('stress_expectancy_r'))} |")


HEAD = ("| | сделок | win | ожидание R | 95 % ДИ | PF | сумма R | издержки, % R | издержки ×2: R |\n"
        "|---|---|---|---|---|---|---|---|---|")


def markdown(rep: dict) -> str:
    out = [f"# {TITLE}", "", f"Создан {rep['generated_at']}; коммит {rep.get('git_commit')}; предрегистрация "
           f"{rep.get('definition_sha')}; данные {rep.get('data_dir')}.", "",
           f"Испытаний в реестре: до {rep['trials']['before']['total_trials_lower_bound']}, после "
           f"{rep['trials']['after']['total_trials_lower_bound']}; глобальное семейство OOS {rep.get('global_family_size')}.",
           "", "## Сводка", "",
           "| семейство | набор | сделок | win | PF | ожидание R | 95 % ДИ | первые 70 % | последние 30 % | ×2 | p Holm | статус |",
           "|---|---|---|---|---|---|---|---|---|---|---|---|"]
    for r in rep["results"]:
        p, ci = r["primary"], r["primary"].get("ci_expectancy") or [None, None]
        pf = p.get("profit_factor")
        pf = f"{pf:.2f}" if isinstance(pf, (int, float)) else pf
        wr = "—" if p.get("win_rate") is None else f"{p['win_rate']:.1%}"
        out.append(f"| {r['family']} | {r['universe']} | {p.get('trades')} | {wr} | "
                   f"{pf} | {X._fmt(p.get('expectancy_r'))} | "
                   f"[{X._fmt(ci[0])}; {X._fmt(ci[1])}] | {X._fmt(r['first70'].get('expectancy_r'))} "
                   f"({r['first70'].get('trades')}) | {X._fmt(r['last30'].get('expectancy_r'))} "
                   f"({r['last30'].get('trades')}) | {X._fmt(p.get('stress_expectancy_r'))} | {X._fmt(r.get('p_holm'))} "
                   f"| **{r['status']}** |")
    out.append("")
    for name, u in rep["universes"].items():
        out += [f"## Набор {name}", "", f"Издержки: {json.dumps(u['costs'])} (×{STRESS_MULT} в стрессе). "
                f"Граница 70/30: {u.get('split_utc')}. Инструменты ({len(u['symbols'])}): {', '.join(u['symbols'])}. "
                f"Исключены: {json.dumps(u.get('excluded') or {}, ensure_ascii=False)}.", "",
                f"Площадки: {UNIVERSES[name]['venues']}", ""]
    for r in rep["results"]:
        c = r["concentration"]
        out += [f"## {r['family']} — {r['universe']}", "",
                f"Статус **{r['status']}** (A: {r['criterion_a']}, B: {r['criterion_b']}, ×2 > 0: "
                f"{r['stress_positive']}); p {X._fmt(r['primary'].get('p_value'))}, Holm {X._fmt(r.get('p_holm'))}, "
                f"глобально {X._fmt(r.get('p_global'))}; случайный вход p95 {X._fmt(r['random_control'].get('p95'))} "
                f"(лучше: {r['beats_random_p95']}).", "",
                f"Концентрация: лучший {c.get('best_symbol')} ({X._fmt(c.get('best_sum_r'), 1)} R, доля "
                f"{c.get('best_share_of_positive')} положительной суммы), худший {c.get('worst_symbol')} "
                f"({X._fmt(c.get('worst_sum_r'), 1)} R); без лучшего {X._fmt(c.get('expectancy_without_best'))} R; "
                f"положительных инструментов {c.get('positive_symbols')} из {c.get('symbols_with_trades')}.", "",
                HEAD, _row("**всё**", r["primary"]), _row(f"первые 70 % (до {r['split_utc']})", r["first70"]),
                _row("последние 30 %", r["last30"]), _row("только лонги", r["longs"]), _row("только шорты", r["shorts"]),
                "", "По инструментам (сделок / сумма R): " + ", ".join(
                    f"{s} {v['trades']}/{v['sum_r']:+.1f}" for s, v in r["by_symbol"].items()), "",
                "По годам (сумма R): " + ", ".join(f"{y}: {v['sum_r']:+.1f} ({v['trades']})"
                                                  for y, v in r["by_year"].items()), ""]
    out += ["Разбивки — описательные; инструменты по результатам не отбираются. Допуски, права, лимиты, настройки "
            "отдела и Alpaca не менялись."]
    return "\n".join(out) + "\n"
