"""Ядро Shadow Trading: все исполнимые по одному ряду семейства исследования × M15, M30, H1, H4, D1 × 14
инструментов отдела × варианты сопровождения (R:R 1:2 и 1:3), обе стороны, только ЗАКРЫТЫЕ бары.

Параметры условия — последней зарегистрированной в реестре гипотезы семейства на этом таймфрейме (только чтение);
нет записи — первая точка сетки семейства. Подбора параметров здесь нет.
Издержки (сценарий SHADOW): спред бара (не ниже медианы; у D1/H4 — не ниже медианы спреда M15, так как MT5
отдаёт у бара минимальный спред за бар), проскальзывание входа 0.25 спреда, выход по стопу хуже на 1 спред бара,
комиссия $7 за лот за круг, свопы по текущим ставкам.
W1 — только контекст: направление последнего закрытого недельного бара записывается в сделку.
"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import numpy as np

from brokers.mt5 import mtf
from brokers.mt5.desk import regime_at
from brokers.mt5.research import families as FAM
from brokers.mt5.research import features as F
from brokers.mt5.research import protocol as PR
from brokers.mt5.research.costs import CostScenario, SymbolCosts
from brokers.mt5.shadow.policies import simulate_policy
from brokers.mt5.shadow.store import cluster_key

TFS = ("15m", "30m", "1h", "4h", "1d")
CONTEXT_TF = "1w"
SYMBOLS = PR.UNIVERSE
VERSION = "p2-shadow-1"
SHADOW = CostScenario("shadow", spread_mult=1.0, slip_frac=0.25, commission_per_lot=7.0, swap_mult=1.0)
STOP_SLIP_SPREADS = 1.0
REF_SPREAD_TFS = ("4h", "1d")
#: (политика, R:R): фиксированные стоп и цель при 1:2 и 1:3 + безубыток, лестница и трейлинг как отдельные варианты
VARIANTS = (("fixed", 2.0), ("fixed", 3.0), ("be1r", 2.0), ("be1r", 3.0), ("ladder", 3.0), ("atr_trail", 3.0))
#: Семейства модели p2-shadow-1 — список зафиксирован на момент модели. Новые исследовательские семейства
#: (например, обёртки htf_* пакета MTF) в Shadow сами не попадают: изменение набора = новая версия модели.
SHADOW_FAMILIES = ("trend_ema", "mean_reversion_rsi", "bollinger_reversion", "donchian_breakout", "momentum",
                   "volatility_breakout", "market_structure", "support_resistance", "supply_demand", "liquidity_sweep",
                   "price_action", "session_orb", "mtf_trend", "regime_switch", "scalping_m5",
                   "correlation_divergence", "tsmom", "xsmom")
WARMUP_BARS = 600


def label(policy: str, rr: float) -> str:
    return "atr_trail" if policy == "atr_trail" else f"{policy}_rr{rr:g}"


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
            for policy, rr in VARIANTS:
                out.append({"family": name, "tf": tf, "policy": label(policy, rr), "base_policy": policy,
                            "signal": signal, "params": {**signal, "stop_atr": p.get("stop_atr", 1.5), "rr": rr},
                            "version": VERSION, "params_source": src})
    return out


def ref_spread(spread: np.ndarray) -> float:
    nz = spread[-500:][spread[-500:] > 0]
    return float(np.median(nz)) if len(nz) else 0.0


def costs_for(spec: dict, b: F.Bars, *, fx=None, ref_pts: float | None = None, scenario=SHADOW) -> SymbolCosts:
    return SymbolCosts(spec, np.maximum(b.spread, ref_pts) if ref_pts else b.spread, scenario, fx=fx)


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

    def costs(self, symbol: str, tf: str) -> SymbolCosts:
        key = (symbol, tf)
        if key not in self._costs:
            b = self.bars[tf][symbol]
            ref = None
            if tf in REF_SPREAD_TFS and symbol in self.bars.get("15m", {}):
                ref = ref_spread(self.bars["15m"][symbol].spread)
            self._costs[key] = costs_for(self.specs[symbol], b, fx=self.fx, ref_pts=ref)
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


def run_variant(m: Market, spec: dict, contour: str, *, start_s: int, resume: dict[str, int] | None = None,
                end_s: int | None = None) -> tuple[list[dict], dict]:
    """Сделки варианта по всем инструментам: условие на барах, открытых не раньше start_s (и после выхода
    предыдущей закрытой сделки — resume); позиция, не закрытая к последнему закрытому бару, — status open."""
    out, skipped = [], {}
    p = spec["params"]
    for s, b in sorted(m.bars.get(spec["tf"], {}).items()):
        if s not in m.specs:
            skipped[s] = "нет спецификации"
            continue
        c = m.costs(s, spec["tf"])
        if not c.convertible():
            skipped[s] = "нет курса к USD"
            continue
        try:
            lo, sh = m.cond(spec, s)
        except Exception as e:  # noqa: BLE001 — нехватка данных у семейства не останавливает остальные
            skipped[s] = f"условие: {type(e).__name__}"
            continue
        start_i = int(np.searchsorted(b.t, start_s)) + 1
        if resume and s in resume:
            start_i = max(start_i, int(np.searchsorted(b.t, resume[s])))
        end_i = None if end_s is None else int(np.searchsorted(b.t, end_s)) + 1
        tr = simulate_policy(b, lo, sh, c, stop_atr=p["stop_atr"], rr=p["rr"], max_bars=FAM.MAX_BARS[spec["tf"]],
                             policy=spec["base_policy"], start_i=start_i, end_i=end_i, last_closed_i=len(b) - 1,
                             stop_slip_spreads=STOP_SLIP_SPREADS)
        ctx = m.w1_ctx(s, spec["tf"])
        for t in tr:
            i = t["signal_i"]
            t["contour"] = contour
            t["signal_t"] = int(b.t[i])
            t["cluster"] = cluster_key(spec["family"], spec["signal"], spec["tf"], s, t["signal_t"])
            t["regime"] = regime_at(b, i)
            v = int(ctx[i])
            t["w1"] = "with" if v == t["side"] else "against" if v == -t["side"] else "flat"
            if t.get("risk_usd"):
                t["cost_r"] = round(t["cost_usd"] / t["risk_usd"], 5)
        out += tr
    return out, skipped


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


def fetch(feed, symbols, tfs, now_s: int, *, since_s: dict[str, int]) -> dict[tuple[str, str], list[dict]]:
    """Закрытые бары из терминала (через обёртку только чтения). since_s[tf] — самый ранний нужный бар условия;
    к нему добавляется разогрев WARMUP_BARS баров (с запасом на выходные)."""
    out = {}
    for tf in tfs:
        span = int((now_s - since_s.get(tf, now_s)) + WARMUP_BARS * mtf.TF_SECONDS[tf] * 7 / 5) + 10 * 86400
        if tf == "1d":
            span = max(span, 3 * 365 * 86400)        # tsmom/xsmom: доходность за 252 дня + месячный шаг
        for s in symbols:
            try:
                rows = feed.candles(s, tf, now_s - span, now_s)
            except Exception:  # noqa: BLE001 — инструмент без данных пропускается
                continue
            rows = [r for r in mtf.closed_rows(rows, tf, now_s) if r.get("closed", True) and not r.get("tz_uncertain")]
            if rows:
                out[(s, tf)] = rows
    return out


SPIKE_X = 1.5
MAX_SPREAD_SHARE = 0.05


def clean_rows(rows: list[dict], window: int = 3, point: float | None = None) -> tuple[list[dict], int]:
    """Ошибочные бары терминала — вне данных: нулевая цена; максимум/минимум бара дальше чем в SPIKE_X раз от его
    же открытия/закрытия; открытие/закрытие дальше чем в SPIKE_X раз от медианы закрытий соседних баров; спред бара
    больше MAX_SPREAD_SHARE цены (XPTUSD 27.10.2026: спред в миллионы пунктов при нормальных ценах).
    Настоящие резкие движения (серебро, январь 2026: −27 % за сутки) и широкий праздничный спред остаются."""
    if not rows:
        return rows, 0
    c = np.array([r["close"] for r in rows], float)
    out, bad = [], 0
    for i, r in enumerate(rows):
        nb = np.r_[c[max(0, i - window):i], c[i + 1:i + 1 + window]]
        nb = nb[nb > 0]
        ref = float(np.median(nb)) if len(nb) else r["close"]
        o, h, lo, cl = r["open"], r["high"], r["low"], r["close"]
        if (min(o, h, lo, cl) <= 0 or h > max(o, cl) * SPIKE_X or lo < min(o, cl) / SPIKE_X
                or max(o, cl) > ref * SPIKE_X or min(o, cl) < ref / SPIKE_X
                or (point and (r.get("spread_points") or 0) * point > MAX_SPREAD_SHARE * cl)):
            bad += 1
            continue
        out.append(r)
    return out, bad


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
