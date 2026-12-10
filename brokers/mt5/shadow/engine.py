"""Ядро Shadow Trading (модель p2-shadow-2): все исполнимые по одному ряду семейства исследования × M15, M30, H1,
H4, D1 × 14 инструментов отдела × варианты сопровождения, обе стороны, только ЗАКРЫТЫЕ бары.

Параметры условия — последней зарегистрированной в реестре гипотезы семейства на этом таймфрейме (только чтение);
нет записи — первая точка сетки семейства. Подбора параметров здесь нет.

Без заглядывания вперёд (см. `causal.py`): фильтр ошибочных баров смотрит только на прошлые бары; опорный спред и
проскальзывание — по барам до момента бара; окно загрузки баров привязано к старту варианта, а не к текущему
моменту (расчёт на префиксе и на полном ряде совпадает). Издержки (сценарий SHADOW): спред бара не ниже опорного,
проскальзывание входа 0.25 опорного спреда, выход по стопу хуже на 1 спред бара, комиссия $7 за лот за круг
(у контрактов дешевле $50k за лот — пропорционально), свопы по текущим ставкам.

Журнал (см. `store.py`): каждое условие решается один раз (отметка `decided_t` по варианту и инструменту),
открытая позиция продолжается после перезапуска из своей записи (`policies.continue_position`), записанные
значения не перезаписываются; расхождение повторного расчёта — строка в `trade_corrections`.
W1 — только контекст: направление последнего закрытого недельного бара записывается в сделку.
"""
from __future__ import annotations

import json
import math
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

from brokers.mt5 import mtf
from brokers.mt5.desk import regime_at
from brokers.mt5.research import families as FAM
from brokers.mt5.research import features as F
from brokers.mt5.research import protocol as PR
from brokers.mt5.research.costs import CostScenario
from brokers.mt5.shadow.causal import CausalCosts, clean_rows, ref_spread_series  # noqa: F401 — clean_rows: API
from brokers.mt5.shadow.policies import continue_position, next_free_index, simulate_policy
from brokers.mt5.shadow.store import cluster_key

TFS = ("15m", "30m", "1h", "4h", "1d")
CONTEXT_TF = "1w"
SYMBOLS = PR.UNIVERSE
VERSION = "p2-shadow-2"
SHADOW = CostScenario("shadow", spread_mult=1.0, slip_frac=0.25, commission_per_lot=7.0, swap_mult=1.0)
STOP_SLIP_SPREADS = 1.0
REF_SPREAD_TFS = ("4h", "1d")
#: (политика, R:R) — общие для всех семейств: фиксированные 1:2 и 1:3, безубыток, лестница, трейлинг
VARIANTS = (("fixed", 2.0), ("fixed", 3.0), ("be1r", 2.0), ("be1r", 3.0), ("ladder", 3.0), ("atr_trail", 3.0))
#: Семейства модели p2-shadow-2 — список зафиксирован на момент модели. Новые исследовательские семейства
#: (например, обёртки htf_* пакета MTF) в Shadow сами не попадают: изменение набора = новая версия модели.
SHADOW_FAMILIES = ("trend_ema", "mean_reversion_rsi", "bollinger_reversion", "donchian_breakout", "momentum",
                   "volatility_breakout", "market_structure", "support_resistance", "supply_demand", "liquidity_sweep",
                   "price_action", "session_orb", "mtf_trend", "regime_switch", "scalping_m5",
                   "correlation_divergence", "tsmom", "xsmom")
#: выходы, согласованные с механизмом семейства (не перебор всех сочетаний; обоснование — docs/SHADOW_TRADING_P2.md)
MEAN_REVERSION = ("mean_reversion_rsi", "bollinger_reversion", "support_resistance", "supply_demand",
                  "liquidity_sweep", "correlation_divergence")
TREND = ("trend_ema", "donchian_breakout", "momentum", "volatility_breakout", "market_structure", "session_orb",
         "mtf_trend", "price_action", "tsmom", "xsmom")
EXTRA_EXITS = {"mean_reversion": (("fixed", 1.0), ("time_exit", 0.0)), "trend": (("reversal", 0.0),)}
VOL_EXIT_FAMILIES = ("volatility_breakout",)
WARMUP_BARS = 600
#: окно загрузки привязано к старту варианта; если вариант старше MAX_SPAN_DAYS, точка привязки сдвигается
#: целыми шагами ANCHOR_STEP_DAYS (не каждый проход), а уже решённые бары не пересматриваются (отметка decided_t)
MAX_SPAN_DAYS = 180
ANCHOR_STEP_DAYS = 30


def family_class(family: str) -> str:
    return "mean_reversion" if family in MEAN_REVERSION else "trend" if family in TREND else "mixed"


def hold_bars(tf: str) -> int:
    """N баров для выхода по времени у возвратных семейств: четверть горизонта исследования (не меньше 2)."""
    return max(2, FAM.MAX_BARS[tf] // 4)


def label(policy: str, rr: float) -> str:
    if policy in ("atr_trail", "time_exit", "reversal", "vol_regime"):
        return policy
    return f"{policy}_rr{rr:g}"


def variants_for(family: str) -> tuple[tuple[str, float], ...]:
    out = VARIANTS + EXTRA_EXITS.get(family_class(family), ())
    if family in VOL_EXIT_FAMILIES:
        out += (("vol_regime", 0.0),)
    return out


def registry_params(db: str | Path | None) -> dict[tuple[str, str], dict]:
    """(семейство, таймфрейм) → параметры последней гипотезы реестра MT5. Только чтение."""
    if not db or not Path(db).exists():
        return {}
    c = sqlite3.connect(f"file:{Path(db).as_posix()}?mode=ro", uri=True)
    try:
        rows = c.execute("SELECT h.strategy, s.tf, h.params FROM hypotheses h JOIN studies s USING(study_id) "
                         "WHERE s.source=? ORDER BY s.created_at", (PR.SOURCE,)).fetchall()
    finally:
        c.close()
    return {(f, tf): json.loads(p) for f, tf, p in rows}


def specs(reg_params: dict | None = None, tfs=TFS) -> list[dict]:
    reg_params = reg_params or {}
    out = []
    for tf in tfs:
        for name, (fam, _fn) in FAM.FAMILIES.items():
            if name not in SHADOW_FAMILIES or not PR.tf_allowed(fam, tf):
                continue
            p = reg_params.get((name, tf))
            src = "registry" if p else "grid_default"
            p = p or {**fam.combos()[0], "stop_atr": 1.5}
            signal = {k: v for k, v in p.items() if k not in ("rr", "stop_atr")}
            for policy, rr in variants_for(name):
                params = {**signal, "stop_atr": p.get("stop_atr", 1.5), "rr": rr}
                if policy == "time_exit":
                    params["hold_bars"] = hold_bars(tf)
                out.append({"family": name, "tf": tf, "policy": label(policy, rr), "base_policy": policy,
                            "signal": signal, "params": params, "version": VERSION, "params_source": src,
                            "family_class": family_class(name)})
    return out


def costs_for(spec: dict, b: F.Bars, *, fx=None, m15: F.Bars | None = None, scenario=SHADOW) -> CausalCosts:
    ref = ref_spread_series(b.t, b.spread, b.tf, m15_t=None if m15 is None else m15.t,
                            m15_spread=None if m15 is None else m15.spread)
    return CausalCosts(spec, b.spread, ref, scenario, fx=fx)


def w1_trend(b: F.Bars, w1: F.Bars | None) -> np.ndarray:
    """Направление по последнему ЗАКРЫТОМУ недельному бару к закрытию бара b (0 — нет данных)."""
    if w1 is None or len(w1) < 60:
        return np.zeros(len(b), int)
    idx = mtf.htf_index(b.t.astype(np.int64), b.tf, w1.t.astype(np.int64), CONTEXT_TF)
    tr = mtf.trend_context(w1)
    return np.where(idx >= 0, tr[np.clip(idx, 0, len(tr) - 1)], 0)


class Market:
    """Закрытые бары одного момента: {tf: {symbol: Bars}}, недельные бары, спецификации, курсы."""

    def __init__(self, bars: dict[str, dict[str, F.Bars]], w1: dict[str, F.Bars], specs_: dict[str, dict], fx):
        self.bars, self.w1, self.specs, self.fx = bars, w1, specs_, fx
        for uni in self.bars.values():          # соседи и вселенная — те же закрытые бары (как protocol.Data)
            for b in uni.values():
                b.cache["universe"] = uni
        self._cond: dict = {}
        self._costs: dict = {}
        self._w1: dict = {}
        self.dropped_bars: dict = {}

    def costs(self, symbol: str, tf: str) -> CausalCosts:
        key = (symbol, tf)
        if key not in self._costs:
            m15 = self.bars.get("15m", {}).get(symbol) if tf in REF_SPREAD_TFS else None
            self._costs[key] = costs_for(self.specs[symbol], self.bars[tf][symbol], fx=self.fx, m15=m15)
        return self._costs[key]

    def cond(self, spec: dict, symbol: str):
        key = (spec["family"], spec["tf"], json.dumps(spec["signal"], sort_keys=True), symbol)
        if key not in self._cond:
            b = self.bars[spec["tf"]][symbol]
            lo, sh = FAM.FAMILIES[spec["family"]][1](b, dict(spec["signal"]))
            self._cond[key] = (np.asarray(lo, bool), np.asarray(sh, bool))
        return self._cond[key]

    def w1_ctx(self, symbol: str, tf: str) -> np.ndarray:
        key = (symbol, tf)
        if key not in self._w1:
            self._w1[key] = w1_trend(self.bars[tf][symbol], self.w1.get(symbol))
        return self._w1[key]


@dataclass
class VariantRun:
    trades: list[dict] = field(default_factory=list)      # новые и продолженные сделки этого прохода
    skipped: dict[str, str] = field(default_factory=dict)
    marks: dict[str, int] = field(default_factory=dict)   # инструмент → время открытия последнего решённого бара
    fresh: list[dict] | None = None                       # независимый пересчёт с начала (сверка), если запрошен
    audited: set = field(default_factory=set)             # инструменты, по которым сверка выполнена


FROZEN_FROM_ROW = ("signal_t", "cluster", "regime", "w1", "side", "entry_t", "entry_px", "stop", "target", "risk_usd")


def _decorate(t: dict, b: F.Bars, spec: dict, contour: str, ctx: np.ndarray, s: str) -> dict:
    i = t["signal_i"]
    t["contour"] = contour
    t["signal_t"] = int(b.t[i])
    t["cluster"] = cluster_key(spec["family"], spec["signal"], spec["tf"], s, t["signal_t"])
    t["regime"] = regime_at(b, i)
    v = int(ctx[i])
    t["w1"] = "with" if v == t["side"] else "against" if v == -t["side"] else "flat"
    if t.get("risk_usd") and t.get("cost_usd") is not None:
        t["cost_r"] = round(t["cost_usd"] / t["risk_usd"], 5)
    return t


def run_variant(m: Market, spec: dict, contour: str, *, start_s: int, state: dict | None = None,
                end_s: int | None = None, audit: bool = False) -> VariantRun:
    """Сделки варианта по всем инструментам.

    state[symbol] = {"open": запись открытой позиции | None, "last_exit_t": …, "decided_t": …} — из журнала.
    Открытая позиция продолжается из записи; новые входы — только по условиям на барах после последнего решённого
    (decided_t) и после выхода предыдущей сделки; условия на барах, открытых раньше start_s, не берутся.
    Позиция, не закрытая к последнему закрытому бару, — status open. audit=True — дополнительно независимый
    пересчёт с начала варианта (для сверки с журналом)."""
    run = VariantRun(fresh=[] if audit else None)
    p = spec["params"]
    max_bars = int(p.get("hold_bars") or FAM.MAX_BARS[spec["tf"]])
    for s, b in sorted(m.bars.get(spec["tf"], {}).items()):
        if s not in m.specs:
            run.skipped[s] = "нет спецификации"
            continue
        c = m.costs(s, spec["tf"])
        if not c.convertible():
            run.skipped[s] = "нет курса к USD"
            continue
        try:
            lo, sh = m.cond(spec, s)
        except Exception as e:  # noqa: BLE001 — нехватка данных у семейства не останавливает остальные
            run.skipped[s] = f"условие: {type(e).__name__}"
            continue
        lc = len(b) - 1
        kw = dict(stop_atr=p["stop_atr"], rr=p.get("rr") or 0.0, max_bars=max_bars, policy=spec["base_policy"],
                  last_closed_i=lc, stop_slip_spreads=STOP_SLIP_SPREADS)
        ctx = m.w1_ctx(s, spec["tf"])
        st = (state or {}).get(s) or {}
        first_i = int(np.searchsorted(b.t, start_s)) + 1
        start_i = first_i
        if st.get("decided_t") is not None:
            start_i = max(start_i, int(np.searchsorted(b.t, int(st["decided_t"]), side="right")) + 1)
        end_i = None if end_s is None else int(np.searchsorted(b.t, end_s)) + 1
        new_ok = True
        op = st.get("open")
        if op is not None:
            cont = continue_position(b, lo, sh, c, op, **kw)
            if cont is None:
                run.skipped[s] = "открытая позиция: бара входа нет в данных — оставлена как записана"
                continue
            cont.update({k: op[k] for k in FROZEN_FROM_ROW}, contour=contour)
            if cont.get("risk_usd") and cont.get("cost_usd") is not None:
                cont["cost_r"] = round(cont["cost_usd"] / cont["risk_usd"], 5)
            run.trades.append(cont)
            if cont["status"] == "open":
                new_ok = False
            else:
                start_i = max(start_i, next_free_index(b, cont))
        elif st.get("last_exit_t") is not None:
            start_i = max(start_i, int(np.searchsorted(b.t, int(st["last_exit_t"]), side="left")))
        if new_ok:
            for t in simulate_policy(b, lo, sh, c, start_i=start_i, end_i=end_i, **kw):
                run.trades.append(_decorate(t, b, spec, contour, ctx, s))
        if lc >= 1:
            run.marks[s] = int(b.t[lc - 1])         # условие последнего бара ждёт бара входа — ещё не решено
        if audit:
            for t in simulate_policy(b, lo, sh, c, start_i=first_i, end_i=end_i, **kw):
                run.fresh.append(_decorate(t, b, spec, contour, ctx, s))
            run.audited.add(s)
    return run


# ------------------------------------------------------------------------------------------- загрузка данных
class RowsHistory:
    """Строки баров из терминала в форме MT5History.bars — для курсов FX (costs.FX.from_history)."""

    def __init__(self, rows: dict[tuple[str, str], list[dict]]):
        self.rows = rows

    def bars(self, symbol: str, tf: str, *a, **kw) -> list[dict]:
        return self.rows.get((symbol, tf), [])


def specs_from_history_db(path: str | Path, symbols) -> dict[str, dict]:
    """Спецификации инструментов из хранилища истории (только чтение)."""
    p = Path(path)
    if not p.exists():
        return {}
    c = sqlite3.connect(f"file:{p.as_posix()}?mode=ro", uri=True)
    try:
        rows = c.execute("SELECT symbol, spec FROM specs").fetchall()
    finally:
        c.close()
    return {s: json.loads(j) for s, j in rows if s in symbols and json.loads(j).get("tradable")}


def anchor(start_t: int, now_s: int) -> int:
    """Точка привязки окна загрузки: старт варианта; у варианта старше MAX_SPAN_DAYS — сдвиг целыми шагами."""
    over = now_s - MAX_SPAN_DAYS * 86400 - start_t
    if over <= 0:
        return int(start_t)
    step = ANCHOR_STEP_DAYS * 86400
    return int(start_t + math.ceil(over / step) * step)


def window_start(tf: str, since_s: int) -> int:
    """Начало окна загрузки ряда: за WARMUP_BARS баров (с запасом на выходные) до точки привязки; у D1 — не меньше
    3 лет (tsmom/xsmom: доходность за 252 дня + месячный шаг). Не зависит от текущего момента."""
    span = int(WARMUP_BARS * mtf.TF_SECONDS[tf] * 7 / 5) + 10 * 86400
    if tf == "1d":
        span = max(span, 3 * 365 * 86400)
    return int(since_s - span)


def fetch(feed, symbols, tfs, now_s: int, *, since_s: dict[str, int]) -> dict[tuple[str, str], list[dict]]:
    """Закрытые бары из терминала (через обёртку только чтения). since_s[tf] — точка привязки (самый ранний
    нужный бар условия); окно начинается за разогрев до неё и от текущего момента не зависит."""
    out = {}
    base = min(since_s.values()) if since_s else now_s
    for tf in tfs:
        frm = window_start(tf, since_s.get(tf, base))
        for s in symbols:
            try:
                rows = feed.candles(s, tf, frm, now_s)
            except Exception:  # noqa: BLE001 — инструмент без данных пропускается
                continue
            rows = [r for r in mtf.closed_rows(rows, tf, now_s) if r.get("closed", True) and not r.get("tz_uncertain")]
            if rows:
                out[(s, tf)] = rows
    return out


def market_from_rows(rows: dict[tuple[str, str], list[dict]], specs_: dict[str, dict]) -> Market:
    from brokers.mt5.research.costs import FX
    bars: dict[str, dict[str, F.Bars]] = {}
    w1: dict[str, F.Bars] = {}
    dropped = {}
    rows = dict(rows)
    for k in list(rows):
        rows[k], n = clean_rows(rows[k], point=(specs_.get(k[0]) or {}).get("point"))
        if n:
            dropped[f"{k[0]}/{k[1]}"] = n
    for (s, tf), rs in rows.items():
        if len(rs) < F.WARMUP + 20:
            continue
        b = F.from_rows(s, tf, rs)
        if tf == CONTEXT_TF:
            w1[s] = b
        else:
            bars.setdefault(tf, {})[s] = b
    m = Market(bars, w1, specs_, FX.from_history(RowsHistory(rows)))
    m.dropped_bars = dropped
    return m
