"""Проверка вне вселенной разработки: допущенные владельцем правила MT5 D1 на НОВЫХ инструментах.

Предрегистрация (ветка trading/research-xinst, 2026-12-09) — фиксируется в git ДО любого прогона правил на
истории новых инструментов. Прогон: `scripts/mt5_research_xinst.py --run` (один раз; повтор запрещён).

Зачем. Владелец допустил экспериментально два правила D1 (`volatility_breakout`, `supply_demand`), отобранных
на 14 инструментах (`protocol.UNIVERSE`). Если те же правила с ТЕМИ ЖЕ параметрами сохраняют положительное
ожидание после издержек на инструментах, которые при их разработке не использовались, это подтверждение вне
вселенной (out-of-universe), а не оптимизация: параметры не перебираются, на семейство — одна фиксированная
конфигурация, поэтому число испытаний минимально (2 на весь пакет). Отрицательный результат — тоже результат.

Ограничения независимости (честно): кроссы G8 — отношения тех же валют, что и мажоры вселенной (EURAUD =
EURUSD / AUDUSD), а кроссы металлов — того же золота и серебра; выборка «вне вселенной» коррелирована с исходной.
Ранняя история сервера (2000–2010) — редкие тики и широкие спреды; модель издержек берёт спред бара, если он
больше медианы ряда (то есть там издержки выше). Свопы — ТЕКУЩИЕ ставки на всю историю (допущение протокола;
×2 в стресс-сценарии).

Что неизменно: функции семейств, features.py, simulator.py, costs.py (от них зависит `desk.rule_hash`),
параметры из реестра. Новое здесь: отбор инструментов по заранее заданным критериям, разбор издержек сделки
(без изменения расчёта), курс валюты прибыли за годы до начала часовой истории (D1-закрытия; R от курса не
зависит — и прибыль, и риск сделки пересчитываются по одному курсу), сводки и запись в реестр БЕЗ гипотез:
новая гипотеза в реестре стала бы кандидатом отдела (`desk.candidates`) и могла бы попасть в допуск при
следующем включении — допуски, права и лимиты меняет только владелец.
"""
from __future__ import annotations

import hashlib
import json
import time

import numpy as np

from brokers.mt5.research import features as F
from brokers.mt5.research import portfolio as P
from brokers.mt5.research import protocol as PR
from brokers.mt5.research.costs import BASE, DAY, FX, STRESS, USD_PAIRS, SymbolCosts
from strategy_lab import stats as st

TITLE = "Out-of-universe D1 confirmation 2026-12-09"
TF = "1d"
NOTE_TAG = "xinst"

#: допущенные владельцем гипотезы (реестр ~/cp-private/mt5/strategy_lab_mt5.db) — параметры НЕ меняются;
#: прогон сверяет их с реестром и отпечатки правил с desk.rule_hash и останавливается при расхождении
ADMITTED = {
    "volatility_breakout": {"hypothesis_id": "hy_c9a53c9f2f9d4e0e", "params": {"k": 2.0, "rr": 2.5, "stop_atr": 1.5},
                            "rule_hash": "7b14c79e57e1d719",
                            "original_oos": {"trades": 236, "expectancy_r": 0.048, "profit_factor": 1.08}},
    "supply_demand": {"hypothesis_id": "hy_6c6338eaa6374b86",
                      "params": {"k": 2.0, "life": 60, "rr": 2.5, "stop_atr": 2.5},
                      "rule_hash": "ded264596f1a26a6",
                      "original_oos": {"trades": 17, "expectancy_r": 0.091, "profit_factor": 1.19}},
}
#: исходная граница разработка/OOS допущенных исследований (2023-09-01 UTC)
ORIGINAL_OOS_START = 1693526400

G8 = ("USD", "EUR", "GBP", "JPY", "CHF", "AUD", "CAD", "NZD")

#: критерии отбора инструментов (без результатов правил): только данные и спецификация
ELIGIBILITY = {
    "trade_mode": "full",                 # торговля на сервере полностью разрешена
    "min_years": 5.0,                     # история D1 ≥ 5 лет
    "min_bars": F.WARMUP + 1010,       # ≥ 1260 баров D1 (прогрев 250 + ~4 года)
    "max_spread_atr": 0.05,               # спред модели издержек ≤ 5 % медианного ATR(14) D1
    "swap_modes": (1,),                   # свопы в пунктах — единственный режим, который считает costs.py
    "max_tick_value_err": 0.02,           # стоимость тика сервера = шаг × контракт × курс → USD (±2 %)
    "natures": ("forex_otc", "cfd"),      # прибыль = Δцены × контракт (не биржевые акции/фьючерсы)
    # класс валют: база — G8 или драгметалл, валюта прибыли — G8. Экзотические валюты исключены классом: у
    # части нет пересчёта в USD в модели издержек, а у высокодоходных ставки свопа исторически менялись в разы —
    # допущение протокола «текущая ставка свопа на всю историю» для них неприемлемо
    "base_currencies": G8 + ("XAU", "XAG"),
    "profit_currencies": G8,
}

# ------------------------------------------------------------------------------------------- предрегистрация
#: инструменты пакета — результат отбора `eligibility` (scripts/mt5_research_xinst.py --screen, 2026-12-09 ~10:50Z)
#: ДО прогона: из 21 кандидата (кроссы G8 и металлов с режимом full) прошли 19
GROUPS: dict[str, tuple[str, ...]] = {
    "g8_crosses": ("AUDCAD", "AUDJPY", "CADCHF", "CADJPY", "CHFJPY", "EURAUD", "EURCAD", "EURCHF", "EURNZD", "GBPAUD",
                   "GBPCAD", "GBPCHF", "GBPNZD", "NZDCAD", "NZDCHF", "NZDJPY"),
    "metal_crosses": ("XAGEUR", "XAUAUD", "XAUEUR"),
}
SYMBOLS: tuple[str, ...] = tuple(sorted(s for g in GROUPS.values() for s in g))
#: исключённые классы и инструменты с причиной (каталог терминала 2026-12-09: 13 166 символов)
EXCLUDED: dict[str, str] = {
    "AUDCHF": "спред модели издержек 6.3 % медианного ATR(14) D1 > 5 % (у вселенной разработки максимум 3.4 %)",
    "AUDNZD": "спред модели издержек 6.8 % медианного ATR(14) D1 > 5 %",
    "Indexes (26 CFD на индексы: US500, US30, USTEC, DE40, UK100, JPN225, …)":
        "торговля на сервере выключена (режим disabled — только котировки); режимы свопа 0/2/3 вне модели издержек",
    "энергоносители, криптовалюты": "CFD на сервере MetaQuotes-Demo нет",
    "Nasdaq (≈ 13 000 акций и ETF)": "биржевые акции и фонды (тип расчёта exchange_stock, поток задержан ≈ 900 с), "
                                     "биржевые и брокерские комиссии моделью не описаны; вне задачи (форекс/CFD)",
    "экзотические валюты (SEK, NOK, DKK, PLN, HUF, CZK, MXN, ZAR, TRY, SGD, HKD, CNH, ILS, THB, RUB, …, в том числе "
    "их кроссы с JPY)": "класс валют вне G8: для валют прибыли вне G8 нет пересчёта в USD в модели издержек "
                        "(costs.USD_PAIRS), у многих сервер не даёт стоимость тика (0); ставки свопа высокодоходных "
                        "валют исторически менялись в разы — допущение «текущая ставка на всю историю» неприемлемо",
    "LEAD, NICKEL": "режим свопа 5 (проценты): модель издержек считает только пункты — свопы были бы нулевыми",
    "ALUMINIUM, COPPER": "только закрытие позиций (close_only)",
    "XAGAUD, XAUCHF, XAUGBP": "торговля на сервере выключена",
}

#: правила решения (заданы до прогона)
CRITERIA = (
    "Первичный анализ: каждое семейство отдельно, все инструменты пакета вместе, ВСЯ доступная история каждого "
    "инструмента (от первого бара после прогрева), базовые издержки протокола. Блокирующие условия — Skeptic "
    "протокола mt5-2 без изменений: ≥ 30 сделок; ожидание R > 0; PF ≥ 1.10; p (Holm по 2 семействам пакета) < 0.05; "
    "p (Бонферрони по всем OOS-проверкам реестра, включая эти 2) < 0.05; ожидание выше 95-го перцентиля случайного "
    "входа (те же инструменты, число сделок, доля лонгов, выходы). Дополнительно (до прогона): ожидание на "
    "последних 30 % общего окна (разбиение протокола 70/30 как есть) > 0. Статус: confirmed_xinst — нет блокирующих "
    "замечаний и выполнено дополнительное условие; positive_not_confirmed — ожидание > 0, но есть блокирующие; "
    "rejected_negative — ожидание ≤ 0; insufficient_sample — < 30 сделок. Разбивки по инструментам, группам, "
    "годам и отрезкам — ОПИСАТЕЛЬНЫЕ: инструменты по их результатам не отбираются. Кандидаты для владельца — "
    "только при confirmed_xinst: весь набор пакета, без группы с ожиданием ≤ 0 (две заранее заданные группы). "
    "Допуски, права и лимиты не меняются; решение — владельца.")

SEGMENTS = ("full", "early", "protocol_dev", "protocol_oos")


def batch_definition() -> dict:
    """Всё, что фиксируется до прогона (для хеша предрегистрации в отчёте)."""
    return {"title": TITLE, "tf": TF, "admitted": ADMITTED, "eligibility": ELIGIBILITY, "symbols": list(SYMBOLS),
            "groups": {k: list(v) for k, v in GROUPS.items()}, "excluded": EXCLUDED, "criteria": CRITERIA,
            "segments": SEGMENTS, "original_oos_start": ORIGINAL_OOS_START, "costs": {"base": BASE.__dict__,
                                                                                       "stress": STRESS.__dict__}}


def definition_sha() -> str:
    return hashlib.sha256(json.dumps(batch_definition(), sort_keys=True, default=str).encode()).hexdigest()[:16]


# --------------------------------------------------------------------------------------------- курсы валют
def fx_extended(hist, pairs=None) -> FX:
    """Курс валюты прибыли → USD: часовые закрытия (как `FX.from_history`), а ДО начала часовой истории —
    дневные закрытия (время закрытия = открытие + сутки: курс известен только после закрытия дня)."""
    out = {}
    for p in pairs or sorted({v[0] for v in USD_PAIRS.values()}):
        h1 = hist.bars(p, "1h")
        d1 = hist.bars(p, "1d")
        ts, px = [], []
        first_h1_close = h1[0]["open_time_ms"] // 1000 + 3600 if h1 else None
        for r in d1:
            tc = r["open_time_ms"] // 1000 + DAY
            if first_h1_close is None or tc < first_h1_close:
                ts.append(tc)
                px.append(r["close"])
        for r in h1:
            ts.append(r["open_time_ms"] // 1000 + 3600)
            px.append(r["close"])
        if ts:
            out[p] = (np.array(ts, dtype=np.int64), np.array(px, float))
    return FX(out)


# --------------------------------------------------------------------------------------------- отбор
def eligibility(spec: dict | None, rows: list[dict], fx: FX, *, now_s: float, universe=PR.UNIVERSE) -> dict:
    """Проходит ли инструмент критерии `ELIGIBILITY` (только спецификация и бары, без правил)."""
    reasons: list[str] = []
    m: dict = {}
    if spec is None:
        return {"ok": False, "reasons": ["нет спецификации в хранилище"], "metrics": m}
    name = spec.get("name")
    if name in universe:
        reasons.append("уже во вселенной разработки")
    if spec.get("trade_mode_label") != ELIGIBILITY["trade_mode"]:
        reasons.append(f"режим торговли {spec.get('trade_mode_label')} ≠ full")
    if spec.get("nature") not in ELIGIBILITY["natures"]:
        reasons.append(f"тип расчёта {spec.get('nature')}: прибыль не Δцены × контракт")
    if int(spec.get("swap_mode") or 0) not in ELIGIBILITY["swap_modes"]:
        reasons.append(f"режим свопа {spec.get('swap_mode')} не поддерживается моделью издержек (только пункты)")
    ccy = spec.get("currency_profit") or "USD"
    base = spec.get("currency_base")
    if base not in ELIGIBILITY["base_currencies"] or ccy not in ELIGIBILITY["profit_currencies"]:
        reasons.append(f"валюты {base}/{ccy} вне класса G8 (экзотические — исключены классом)")
    if ccy != "USD" and ccy not in USD_PAIRS:
        reasons.append(f"нет пересчёта {ccy}→USD в модели издержек")
    rows = [r for r in rows if not r.get("tz_uncertain")]
    m["bars"] = len(rows)
    if rows:
        t = np.array([r["open_time_ms"] // 1000 for r in rows])
        m["first"], m["last"] = PR._iso(t[0]), PR._iso(t[-1])
        m["years"] = round(float((t[-1] - t[0]) / (365.25 * DAY)), 2)
        gaps = np.diff(t) / DAY
        m["gaps_over_5d"] = int(np.sum(gaps > 5))          # дыры в истории (информация, не критерий)
        m["max_gap_days"] = round(float(gaps.max()), 1) if gaps.size else 0.0
    if len(rows) < ELIGIBILITY["min_bars"] or (m.get("years") or 0) < ELIGIBILITY["min_years"]:
        reasons.append(f"история D1 {m.get('years')} лет / {len(rows)} баров < {ELIGIBILITY['min_years']} лет / "
                       f"{ELIGIBILITY['min_bars']}")
    if len(rows) > 20 and spec.get("point"):
        b = F.from_rows(name or "?", TF, rows)
        sp = b.spread[b.spread > 0]
        med_sp = float(np.median(sp)) if sp.size else float(spec.get("spread") or 0)
        a = F.atr(b)
        med_atr = float(np.nanmedian(a)) if np.isfinite(a).any() else 0.0
        ratio = med_sp * float(spec["point"]) / med_atr if med_atr > 0 else float("inf")
        m["spread_model_points"], m["spread_atr"] = med_sp, round(ratio, 4)
        if ratio > ELIGIBILITY["max_spread_atr"]:
            reasons.append(f"спред модели {ratio:.1%} медианного ATR > {ELIGIBILITY['max_spread_atr']:.0%}")
    tv, tsz, cs = spec.get("trade_tick_value"), spec.get("trade_tick_size"), spec.get("trade_contract_size")
    k = 1.0 if ccy == "USD" else fx.usd_per_unit(ccy, now_s) if ccy in USD_PAIRS else None
    if tv and tsz and cs and k is not None:
        err = abs(float(tsz) * float(cs) * float(k) - float(tv)) / float(tv)
        m["tick_value_err"] = round(err, 4)
        if err > ELIGIBILITY["max_tick_value_err"]:
            reasons.append(f"стоимость тика сервера расходится с шаг × контракт × курс на {err:.1%}")
    else:
        reasons.append("нельзя сверить стоимость тика (нет данных сервера или курса)")
    return {"ok": not reasons, "reasons": reasons, "metrics": m}


# --------------------------------------------------------------------------------------------- издержки сделки
def trade_costs(t, c: SymbolCosts) -> dict:
    """Разбор издержек сделки симулятора (расчёт симулятора не меняется): спред (лонг платит на входе, шорт —
    на выходе по ask), проскальзывание (вход; выход по стопу/времени, цель — без него), своп, комиссия. USD на
    1 лот и в долях R. Тождество: gross_usd + цена_издержек = движение bid за сделку (проверяется тестом)."""
    sp = c.spread_pts * c.pt
    spread_px = float(sp[t.entry_i] if t.side > 0 else sp[t.exit_i])
    slip_px = c.slip * (1 + (t.reason != "target"))
    spread_usd = float(c.usd(spread_px * c.cs, t.exit_t))
    slip_usd = float(c.usd(slip_px * c.cs, t.exit_t))
    swap_cost = -float(t.swap_usd)
    total = spread_usd + slip_usd + swap_cost + float(t.commission_usd)
    risk = float(t.risk_usd) if t.risk_usd > 0 else float("nan")
    return {"spread_usd": spread_usd, "slip_usd": slip_usd, "swap_cost_usd": swap_cost,
            "commission_usd": float(t.commission_usd), "total_usd": total, "total_r": total / risk,
            "spread_r": spread_usd / risk, "slip_r": slip_usd / risk, "swap_r": swap_cost / risk,
            "commission_r": float(t.commission_usd) / risk}


def cost_stats(trades, data: PR.Data, scenario=BASE) -> dict:
    if not trades:
        return {"trades": 0}
    cs = {s: data.costs(s, scenario) for s in {t.symbol for t in trades}}
    rows = [trade_costs(t, cs[t.symbol]) for t in trades]
    out = {"trades": len(rows)}
    for k in ("total_r", "spread_r", "slip_r", "swap_r", "commission_r"):
        v = np.array([r[k] for r in rows], float)
        out[f"mean_{k}"] = round(float(np.nanmean(v)), 5)
    out["cost_pct_of_r"] = round(100 * out["mean_total_r"], 2)
    out["median_cost_pct_of_r"] = round(100 * float(np.nanmedian([r["total_r"] for r in rows])), 2)
    return out


# --------------------------------------------------------------------------------------------- оценка
def run_family(data: PR.Data, fam: str, params: dict, scenario=BASE) -> list:
    """Сделки фиксированного правила на ВСЕЙ истории каждого инструмента (условия — с первого бара после
    прогрева, `features.valid`); тот же путь, что у протокола (`protocol.run_single`)."""
    return PR.run_single(data, fam, params, t0=0, t1=2 ** 62, scenario=scenario)


def segment_bounds(data: PR.Data) -> dict[str, tuple[int, int]]:
    """Отрезки по времени входа: вся история; ранняя (до общего окна вселенной пакета); разбиение протокола
    70/30 общего окна как есть (`protocol.Data`). Последний отрезок — до конца истории каждого инструмента, так что
    отрезки делят сделки полной истории без пропусков."""
    return {"full": (0, 2 ** 62), "early": (0, data.start), "protocol_dev": (data.start, data.oos_start),
            "protocol_oos": (data.oos_start, 2 ** 62)}


def _brief(s: dict) -> dict:
    return PR._brief(s)


def summarize(trades, data: PR.Data, *, stress=None) -> dict:
    s = PR._summ(trades)
    out = {**_brief(s), "costs": cost_stats(trades, data)}
    if trades:
        out["long_share"] = round(float(np.mean([t.side > 0 for t in trades])), 3)
        out["first_entry"], out["last_entry"] = PR._iso(trades[0].entry_t), PR._iso(trades[-1].entry_t)
    if stress is not None:
        out["stress_expectancy_r"] = PR._summ(stress)["expectancy_r"]
    return out


def _in(trades, a: int, b: int):
    return [t for t in trades if a <= t.entry_t < b]


def evaluate_family(data: PR.Data, fam: str, params: dict, *, groups: dict | None = None,
                    random_reps: int = PR.RANDOM_REPS) -> dict:
    groups = groups if groups is not None else GROUPS
    tr = run_family(data, fam, params)
    tr_s = run_family(data, fam, params, scenario=STRESS)
    full = summarize(tr, data, stress=tr_s)
    res: dict = {"family": fam, "tf": data.tf, "params": params, "symbols": sorted(data.bars),
                 "excluded_at_load": data.excluded, "primary": full}
    seg = {}
    for k, (a, b) in segment_bounds(data).items():
        seg[k] = {"window": [PR._iso(a) if a else "history start", PR._iso(b) if b < 2 ** 62 else "history end"],
                  **summarize(_in(tr, a, b), data, stress=_in(tr_s, a, b))}
    res["segments"] = seg
    res["by_symbol"] = {s: summarize([t for t in tr if t.symbol == s], data,
                                     stress=[t for t in tr_s if t.symbol == s]) for s in sorted(data.bars)}
    res["by_group"] = {g: summarize([t for t in tr if t.symbol in syms], data,
                                    stress=[t for t in tr_s if t.symbol in syms]) for g, syms in groups.items()}
    res["by_year"] = PR.by_year(tr)
    res["regimes"] = PR.regimes(data, tr)
    res["random_control"] = PR.random_control(data, params, tr, t0=0, t1=2 ** 62, reps=random_reps)
    res["profiles"] = {}
    for k in ("standard", "owner_caps"):
        m = P.run(P.to_dicts(tr), dict(data.specs), P.PROFILES[k])
        m.pop("_equity", None)
        res["profiles"][k] = m
    res["trades_sha"] = PR._sha([t.to_dict() for t in tr])
    res["_r"] = PR._r(tr).tolist()
    return res


def decide(results: list[dict], global_family_size: int) -> list[dict]:
    """Holm по семействам пакета, Бонферрони по реестру, Skeptic протокола, статус и кандидаты."""
    holm = st.holm([r["primary"].get("p_value") for r in results])
    for r, ph in zip(results, holm):
        pg = st.bonferroni_global(r["primary"].get("p_value"), global_family_size)
        prim = r["primary"]
        sk_in = {"oos": prim, "oos_stress_costs": {"expectancy_r": prim.get("stress_expectancy_r")},
                 "random_control": r["random_control"], "in_sample": {},
                 "oos_by_symbol": {s: {"trades": v["trades"], "sum_r": v.get("sum_r") or 0.0,
                                       "expectancy_r": v.get("expectancy_r")} for s, v in r["by_symbol"].items()},
                 "oos_by_year": r["by_year"], "oos_regimes": r["regimes"], "profiles": r["profiles"],
                 "overfit": {}, "oos_independence": r.get("oos_independence") or {}}
        flags = PR.skeptic(sk_in, ph, pg)
        blocks = [f for f in flags if f["severity"] == "block"]
        e = prim.get("expectancy_r")
        oos_e = r["segments"]["protocol_oos"].get("expectancy_r")
        if any(f["code"] == "insufficient_sample" for f in blocks):
            status = "insufficient_sample"
        elif e is None or e <= 0:
            status = "rejected_negative"
        elif blocks or oos_e is None or oos_e <= 0:
            status = "positive_not_confirmed"
        else:
            status = "confirmed_xinst"
        cand = []
        if status == "confirmed_xinst":
            for g, v in r["by_group"].items():
                if (v.get("expectancy_r") or 0) > 0:
                    cand += [s for s in GROUPS.get(g, ()) if s in r["symbols"]]
        r.update({"p_holm": ph, "p_global": pg, "global_family_size": global_family_size, "skeptic": flags,
                  "status": status, "candidates_for_owner": sorted(cand),
                  "extra_condition_protocol_oos_positive": bool(oos_e is not None and oos_e > 0)})
    return results


# --------------------------------------------------------------------------------------------- реестр
def independence(reg, data: PR.Data) -> dict:
    """Видел ли реестр данные новых инструментов раньше (любой таймфрейм и отрезок)."""
    seen = reg.overlaps(source=PR.SOURCE, market=PR.MARKET, symbols=sorted(data.bars), start_ms=0,
                        end_ms=(data.end + 1) * 1000)
    return {"class": "shared_holdout" if seen else "first_use", "prior_usage_rows": len(seen),
            "prior_family_tf": sorted({u.get("note") or "?" for u in seen}),
            "note": "данные этих инструментов реестр раньше не использовал" if not seen else
                    "часть данных уже использовалась другими проверками"}


def record(reg, results: list[dict], data: PR.Data, *, series_id: str | None, git_commit: str | None) -> dict:
    """Учёт в реестре без гипотез: исследование (провенанс), 1 точка «сетки» на семейство (испытание), журнал
    периодов (данные новых инструментов увидены этим семейством → `oos`), +2 внешние OOS-проверки (глобальная
    поправка). Допуски, права, статусы гипотез не трогаются."""
    before = reg.total_trials()
    syms = sorted(data.bars)
    for r in results:
        sid = reg.create_study(
            title=f"MT5 {NOTE_TAG} {r['family']} {TF}", tf=TF, source=PR.SOURCE, market=PR.MARKET, symbols=syms,
            split={"segments": {k: list(v) for k, v in segment_bounds(data).items()}, "primary": "full"},
            config={"family": r["family"], "kind": "out_of_universe_confirmation", "params": r["params"],
                    "admitted_hypothesis": ADMITTED[r["family"]]["hypothesis_id"], "batch": TITLE,
                    "definition_sha": definition_sha(), "git_commit": git_commit},
            datasets=data.dataset_meta(), code_version=PR.code_hash(), methodology_version=PR.METHODOLOGY)
        prim = r["primary"]
        reg.record_grid(sid, r["family"], PR.FAM.VERSION, r["params"],
                        {k: prim.get(k) for k in ("trades", "expectancy_r", "win_rate", "profit_factor", "p_value")})
        for s in syms:
            reg.record_usage(source=PR.SOURCE, market=PR.MARKET, symbol=s, tf=TF, segment="oos",
                             start_ms=int(data.bars[s].t[0]) * 1000, end_ms=(data.end + 1) * 1000, study_id=sid,
                             note=f"{r['family']}|{TF}|{NOTE_TAG}")
        body = {k: v for k, v in r.items() if not k.startswith("_")}
        body["decision"] = r["status"]
        reg.finish_study(sid, body, PR._sha(body))
        if series_id:
            reg.link_study(sid, series_id)
        r["study_id"] = sid
    reg.record_external_tests(len(results), f"{time.strftime('%Y-%m-%d', time.gmtime())}: {TITLE} — "
                              f"{len(results)} проверки фиксированных допущенных правил на новых инструментах "
                              "(без гипотез в реестре)")
    return {"before": before, "after": reg.total_trials()}


# --------------------------------------------------------------------------------------------- отчёт
def _fmt(v, nd=3):
    if v is None:
        return "—"
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return f"{v:+.{nd}f}"
    return str(v)


def _row(name: str, s: dict) -> str:
    ci = s.get("ci_expectancy") or [None, None]
    pf = s.get("profit_factor")
    pf = f"{pf:.2f}" if isinstance(pf, (int, float)) else (pf or "—")
    wr = s.get("win_rate")
    return (f"| {name} | {s.get('trades', 0)} | {'—' if wr is None else f'{wr:.1%}'} | {_fmt(s.get('expectancy_r'))} | "
            f"[{_fmt(ci[0])}; {_fmt(ci[1])}] | {pf} | {_fmt(s.get('sum_r'), 1)} | {_fmt(s.get('max_drawdown_r'), 1)} | "
            f"{(s.get('costs') or {}).get('cost_pct_of_r', '—')} | {_fmt(s.get('stress_expectancy_r'))} |")


HEAD = ("| | сделок | win | ожидание R | 95 % ДИ | PF | сумма R | макс. просадка R | издержки, % R | стресс R |\n"
        "|---|---|---|---|---|---|---|---|---|---|")


def markdown(rep: dict) -> str:
    out = [f"# {TITLE}", "", f"Создан {rep['generated_at']}; коммит {rep.get('git_commit')}; предрегистрация "
           f"{rep.get('definition_sha')}; источник {PR.SOURCE}; методология {PR.METHODOLOGY}.", "",
           f"Инструменты ({len(rep['symbols'])}): {', '.join(rep['symbols'])}.", "",
           "Отрезки: " + "; ".join(f"{k} {v}" for k, v in rep.get("segments_utc", {}).items()), "",
           f"Испытаний в реестре: до {rep['trials']['before']['total_trials_lower_bound']}, после "
           f"{rep['trials']['after']['total_trials_lower_bound']}; глобальное семейство OOS {rep.get('global_family_size')}.",
           ""]
    for r in rep["results"]:
        o = ADMITTED[r["family"]]["original_oos"]
        out += [f"## {r['family']} {r['tf']} {json.dumps(r['params'])}", "",
                f"Статус: **{r['status']}**; p = {_fmt(r['primary'].get('p_value'))}, Holm {_fmt(r.get('p_holm'))}, "
                f"глобально {_fmt(r.get('p_global'))}. Исходный OOS (вселенная разработки): {o['trades']} сделок, "
                f"{o['expectancy_r']:+.3f} R, PF {o['profit_factor']}. Кандидаты для владельца: "
                f"{', '.join(r['candidates_for_owner']) or 'нет'}.", "",
                "Замечания Skeptic: " + ("; ".join(f"{f['code']} ({f['severity']}): {f['detail']}"
                                                   for f in r["skeptic"]) or "нет"), "",
                f"Случайный контроль: p50 {_fmt(r['random_control'].get('p50'))}, p95 "
                f"{_fmt(r['random_control'].get('p95'))}.", "",
                "Профили: " + "; ".join(f"{k}: {v.get('trades')} из {v.get('offered')} сделок, net ${v.get('net_profit')}, "
                                        f"просадка {v.get('max_drawdown_pct')}" for k, v in r["profiles"].items()), "",
                HEAD, _row("**всё (первичный)**", r["primary"])]
        out += [_row(f"отрезок {k}", v) for k, v in r["segments"].items() if k != "full"]
        out += [_row(f"группа {k}", v) for k, v in r["by_group"].items()]
        out += [_row(s, v) for s, v in r["by_symbol"].items()]
        out += ["", "По годам (сумма R): " + ", ".join(f"{y}: {v['sum_r']:+.1f} ({v['trades']})"
                                                      for y, v in r["by_year"].items()), ""]
    out += ["## Исключено", ""] + [f"- {k}: {v}" for k, v in rep.get("excluded", {}).items()]
    out += ["", "Разбивки по инструментам и годам — описательные; инструменты по результатам не отбираются. "
            "Допуски, права и лимиты не менялись."]
    return "\n".join(out) + "\n"
