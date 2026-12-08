"""Низкочастотные исследования (дневные данные, удержание от недели): Trend Following, Relative Strength,
Portfolio Rotation, Regime-Based — с издержками Exchange Economics Engine и моделью maker-исполнения.

Методология (защита от подгонки — та же схема реестра, что у 14 гипотез Phase 04; они не изменяются):
1. Исследование и сетка параметров фиксируются в реестре ДО расчётов (create_study + config).
2. Перебор только на in-sample, весь перебор сохраняется (is_grid).
3. Из каждой семьи выбирается один набор по in-sample; гипотеза регистрируется (параметры заморожены триггером)
   ДО прогона на отложенном периоде.
4. Отложенный период (OOS) прогоняется один раз. Если он уже использовался раньше (журнал периодов) —
   статус `oos_reused`: это только разведка, подтверждением быть не может.
5. Решение принимается после издержек: комиссия площадки исполнения (по умолчанию Gemini, базовый уровень),
   половина спреда и проскальзывание; плюс проверка на удвоенных издержках.

Исполнение: решение по закрытию дня t, сделка — по закрытию дня t+1 (taker) или лимитной заявкой по цене
закрытия t на дне t+1 (maker, только при проходе цены сквозь уровень, остаток — taker на t+2). Последняя цена
не считается гарантированным исполнением для maker.

Данные: источник данных (например, Binance, исследовательское использование) и площадка исполнения (Gemini)
указываются раздельно. Вселенная монет, существующих сегодня, содержит ошибку выжившего — это отмечается.
"""
from __future__ import annotations

import hashlib
import inspect
import json
import math
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

from economics.costs import Venue
from economics.maker import simulate_maker_order
from strategy_lab.montecarlo import mc_summary
from strategy_lab.montecarlo import rank as mc_rank

DAY_MS = 86_400_000
METHODOLOGY = "lf1"
VERSION = "1"


# ---------------------------------------------------------------------------------------------- данные
@dataclass
class Panel:
    """Дневные данные по инструментам на общей оси дней (NaN — инструмента ещё/уже нет)."""
    days: np.ndarray                    # open_time (ms), возрастающие
    symbols: list[str]
    open: np.ndarray                    # [T, N]
    high: np.ndarray
    low: np.ndarray
    close: np.ndarray
    volume: np.ndarray                  # в единицах базового актива
    source: str = ""
    market: str = "spot"

    def slice(self, start_ms: int, end_ms: int) -> "Panel":
        m = (self.days >= start_ms) & (self.days < end_ms)
        return Panel(self.days[m], list(self.symbols), self.open[m], self.high[m], self.low[m], self.close[m],
                     self.volume[m], self.source, self.market)

    def cols(self, symbols) -> "Panel":
        idx = [self.symbols.index(s) for s in symbols]
        return Panel(self.days, list(symbols), self.open[:, idx], self.high[:, idx], self.low[:, idx],
                     self.close[:, idx], self.volume[:, idx], self.source, self.market)


def panel_from_candles(by_symbol: dict, *, source: str, market: str = "spot") -> Panel:
    days = sorted({int(c.open_time) for rows in by_symbol.values() for c in rows if c.closed})
    pos = {d: i for i, d in enumerate(days)}
    syms = sorted(by_symbol)
    shape = (len(days), len(syms))
    arr = {k: np.full(shape, np.nan) for k in ("open", "high", "low", "close", "volume")}
    for j, s in enumerate(syms):
        for c in by_symbol[s]:
            if not c.closed:
                continue
            i = pos[int(c.open_time)]
            arr["open"][i, j], arr["high"][i, j], arr["low"][i, j] = c.open, c.high, c.low
            arr["close"][i, j], arr["volume"][i, j] = c.close, c.volume
    return Panel(np.array(days, dtype=np.int64), syms, arr["open"], arr["high"], arr["low"], arr["close"],
                 arr["volume"], source, market)


# ---------------------------------------------------------------------------------------------- целевые доли
def _sma(x: np.ndarray, n: int) -> np.ndarray:
    out = np.full_like(x, np.nan)
    for j in range(x.shape[1]):
        col = x[:, j]
        ok = ~np.isnan(col)
        c = np.where(ok, col, 0.0).cumsum()
        k = ok.astype(int).cumsum()
        for t in range(n - 1, len(col)):
            cnt = k[t] - (k[t - n] if t >= n else 0)
            if cnt == n:
                out[t, j] = (c[t] - (c[t - n] if t >= n else 0.0)) / n
    return out


def _ret(x: np.ndarray, n: int) -> np.ndarray:
    out = np.full_like(x, np.nan)
    out[n:] = x[n:] / x[:-n] - 1.0
    return out


def _rv(x: np.ndarray, n: int) -> np.ndarray:
    lr = np.full_like(x, np.nan)
    lr[1:] = np.log(x[1:] / x[:-1])
    out = np.full_like(x, np.nan)
    for t in range(n, len(x)):
        w = lr[t - n + 1:t + 1]
        out[t] = np.nanstd(w, axis=0) * math.sqrt(365) if np.all(~np.isnan(w)) else np.nan
    return out


def weights_trend(p: Panel, *, sma: int, **_) -> np.ndarray:
    """Trend Following: каждая монета — равная доля, пока закрытие выше SMA(n); иначе эта доля в деньгах."""
    c = p.close
    s = _sma(c, sma)
    on = (c > s) & ~np.isnan(s)
    return on.astype(float) / p.close.shape[1]


def weights_rel_strength(p: Panel, *, lookback: int, top_k: int, **_) -> np.ndarray:
    """Relative Strength: top-k по доходности за lookback дней, только с положительной доходностью."""
    r = _ret(p.close, lookback)
    w = np.zeros_like(r)
    for t in range(len(r)):
        row = r[t]
        ok = np.where(~np.isnan(row) & (row > 0))[0]
        if len(ok) == 0:
            continue
        best = ok[np.argsort(-row[ok])][:top_k]
        w[t, best] = 1.0 / top_k
    return w


def weights_rotation(p: Panel, *, lookback: int, **_) -> np.ndarray:
    """Portfolio Rotation: вся доля в одном инструменте с лучшей доходностью за lookback, если она > 0; иначе деньги."""
    return weights_rel_strength(p, lookback=lookback, top_k=1)


def weights_regime(p: Panel, *, sma: int, vol_filter: bool, anchor: str = "BTCUSDT", **_) -> np.ndarray:
    """Regime-Based: режим «рост» — якорь (BTC) выше SMA(n) [и его 30-дневная волатильность не выше медианы
    за предыдущий год]; в режиме «рост» — равные доли всех доступных инструментов, иначе деньги."""
    j = p.symbols.index(anchor) if anchor in p.symbols else 0
    c = p.close[:, j:j + 1]
    on = (c > _sma(c, sma)).ravel()
    if vol_filter:
        rv = _rv(c, 30).ravel()
        med = np.full_like(rv, np.nan)
        for t in range(365, len(rv)):
            med[t] = np.nanmedian(rv[t - 365:t])
        on &= ~np.isnan(med) & (rv <= med)
    avail = ~np.isnan(p.close)
    n = avail.sum(axis=1).clip(min=1)
    return (avail * on[:, None]) / n[:, None]


def weights_buy_hold(p: Panel, **_) -> np.ndarray:
    avail = ~np.isnan(p.close)
    n = avail.sum(axis=1).clip(min=1)
    return avail / n[:, None]


@dataclass(frozen=True)
class Family:
    name: str
    title: str
    fn: object
    grid: tuple
    universe: str                         # "core" (BTC/ETH/SOL) или "wide" (вся вселенная)
    rebalance_days: tuple = (7,)


FAMILIES = (
    Family("lf_trend_sma", "Trend Following (цена выше SMA)", weights_trend,
           tuple({"sma": n} for n in (50, 100, 200)), "core", (7, 28)),
    Family("lf_rel_strength", "Relative Strength (top-k по доходности)", weights_rel_strength,
           tuple({"lookback": l, "top_k": k} for l in (28, 84, 182) for k in (1, 3)), "wide", (7,)),
    Family("lf_rotation", "Portfolio Rotation (BTC/ETH/SOL или деньги)", weights_rotation,
           tuple({"lookback": l} for l in (28, 84)), "core", (7, 28)),
    Family("lf_regime", "Regime-Based (режим BTC)", weights_regime,
           tuple({"sma": n, "vol_filter": v} for n in (100, 200) for v in (False, True)), "core", (7,)),
)
BENCHMARKS = {"bh_btc": ("Купить и держать BTC", ["BTCUSDT"]),
              "bh_core": ("Равные доли BTC/ETH/SOL, ребаланс раз в 28 дней", None)}


# ---------------------------------------------------------------------------------------------- исполнение
@dataclass(frozen=True)
class ExecCosts:
    venue: Venue
    spread_bps: float = 10.0              # полный спред площадки исполнения (оценка), б.п.
    slippage_bps: float = 5.0
    route: str = "taker"                  # taker | maker
    queue_ahead_frac: float = 0.02        # доля дневного объёма впереди нас в очереди (консервативно)
    cost_mult: float = 1.0                # стресс-проверка (×2)

    def taker_rate(self) -> float:
        return (self.venue.tier.taker + self.spread_bps / 20_000 + self.slippage_bps / 10_000) * self.cost_mult

    def maker_rate(self) -> float:
        return self.venue.tier.maker * self.cost_mult

    def describe(self) -> dict:
        return {"venue": self.venue.exchange, "tier": self.venue.tier.to_dict(), "tier_basis": self.venue.tier_basis,
                "spread_bps": self.spread_bps, "slippage_bps": self.slippage_bps, "route": self.route,
                "queue_ahead_frac": self.queue_ahead_frac, "cost_mult": self.cost_mult}


def simulate(p: Panel, target: np.ndarray, *, rebalance_days: int, costs: ExecCosts,
             capital: float = 10_000.0, min_trade_usd: float = 10.0, band: float = 0.0,
             keep_equity: bool = False) -> dict:
    """Портфель по целевым долям; решение на закрытии t, исполнение на t+1 (см. описание модуля)."""
    T, N = p.close.shape
    cash, units = capital, np.zeros(N)
    equity = np.full(T, np.nan)
    fees = spread_slip = 0.0
    trades = maker_fills = maker_missed = 0
    adverse = []
    pending: list[tuple[int, int, float]] = []       # (день исполнения taker, инструмент, Δ единиц)
    traded_notional = 0.0
    last_reb = -10 ** 9
    for t in range(T):
        px = p.close[t]
        # 1) исполнение отложенного (taker на этом закрытии)
        for (day, j, du) in [x for x in pending if x[0] == t]:
            if math.isnan(px[j]):
                continue
            notional = abs(du) * px[j]
            rate = costs.taker_rate()
            cash -= du * px[j] + notional * rate
            units[j] += du
            fees += notional * costs.venue.tier.taker * costs.cost_mult
            spread_slip += notional * (rate - costs.venue.tier.taker * costs.cost_mult)
            traded_notional += notional
            trades += 1
        pending = [x for x in pending if x[0] > t]
        eq = cash + float(np.nansum(units * np.nan_to_num(px)))
        equity[t] = eq
        # 2) решение по закрытию t → исполнение на t+1
        if t + 1 >= T or t - last_reb < rebalance_days or np.all(np.isnan(target[t])):
            continue
        last_reb = t
        w = np.nan_to_num(target[t])
        cur_val = units * np.nan_to_num(px)
        tgt_val = w * eq
        nxt = p.close[t + 1]
        for j in range(N):
            if math.isnan(px[j]) or math.isnan(nxt[j]):
                continue
            dv = tgt_val[j] - cur_val[j]
            if abs(dv) < min_trade_usd:
                continue
            # полоса без сделок (v2): дрейф долей не торгуется; вход в позицию и полный выход — всегда
            if band > 0 and w[j] > 0 and cur_val[j] > 0 and abs(dv) < band * eq:
                continue
            du = dv / px[j]
            if costs.route == "maker":
                side = "buy" if du > 0 else "sell"
                bar = (p.open[t + 1, j], p.high[t + 1, j], p.low[t + 1, j], p.close[t + 1, j], p.volume[t + 1, j])
                m = simulate_maker_order(side, float(px[j]), abs(du), [bar],
                                         maker_fee=costs.maker_rate(),
                                         queue_ahead_qty=costs.queue_ahead_frac * float(np.nan_to_num(bar[4])),
                                         max_bars=1, adverse_bars=0)
                if m.filled_qty > 0:
                    q = m.filled_qty if du > 0 else -m.filled_qty
                    notional = m.filled_qty * px[j]
                    cash -= q * px[j] + m.fee_usd
                    units[j] += q
                    fees += m.fee_usd
                    traded_notional += notional
                    trades += 1
                    maker_fills += 1
                    adverse.append((p.close[t + 1, j] - px[j]) / px[j] * 1e4 * (-1 if du > 0 else 1))
                if m.unfilled_qty > 0:
                    maker_missed += 1
                    if t + 2 < T:
                        pending.append((t + 2, j, m.unfilled_qty if du > 0 else -m.unfilled_qty))
            else:
                pending.append((t + 1, j, du))
    eq = equity[~np.isnan(equity)]
    out = _metrics(eq, p.days[:len(eq)], capital, fees, spread_slip, trades, traded_notional,
                   maker_fills, maker_missed, adverse)
    if keep_equity and out.get("status") != "no_data":
        out["equity"] = [float(x) for x in eq]          # для Монте-Карло (strategy_lab/montecarlo.py)
    return out


def _metrics(eq, days, capital, fees, spread_slip, trades, traded, mf, mm, adverse) -> dict:
    if len(eq) < 2:
        return {"status": "no_data"}
    lr = np.diff(np.log(eq))
    years = max((days[-1] - days[0]) / DAY_MS / 365.0, 1e-9)
    total = eq[-1] / capital - 1
    peak = np.maximum.accumulate(eq)
    dd = float(np.max(1 - eq / peak))
    sd = float(np.std(lr))
    return {"days": int(len(eq)), "total_return": round(float(total), 4),
            "cagr": round(float((eq[-1] / capital) ** (1 / years) - 1), 4),
            "sharpe": round(float(np.mean(lr) / sd * math.sqrt(365)), 3) if sd > 0 else 0.0,
            "max_drawdown": round(dd, 4), "trades": int(trades), "fees_usd": round(float(fees), 2),
            "spread_slippage_usd": round(float(spread_slip), 2),
            "turnover_per_year": round(float(traded / capital / years), 2),
            "maker_fills": int(mf), "maker_missed": int(mm),
            "maker_adverse_bps_mean": round(float(np.mean(adverse)), 2) if adverse else None,
            "final_equity": round(float(eq[-1]), 2)}


def run_config(p: Panel, fam: Family, params: dict, rebalance: int, costs: ExecCosts, *,
               core: list[str], band: float = 0.0, keep_equity: bool = False) -> dict:
    sub = p.cols(core) if fam.universe == "core" else p
    w = fam.fn(sub, **params)
    return simulate(sub, w, rebalance_days=rebalance, costs=costs, band=band, keep_equity=keep_equity)


def benchmark(p: Panel, name: str, costs: ExecCosts, *, core: list[str], keep_equity: bool = False) -> dict:
    title, syms = BENCHMARKS[name]
    sub = p.cols(syms or core)
    return simulate(sub, weights_buy_hold(sub), rebalance_days=28 if syms is None else 10 ** 6, costs=costs,
                    keep_equity=keep_equity)


def code_hash() -> str:
    return hashlib.sha256(Path(inspect.getsourcefile(simulate)).read_bytes()).hexdigest()[:16]


def _oos_montecarlo(eq, bench_eq) -> dict | None:
    """Монте-Карло отложенного периода против эталона; None, если рядов нет или они разной длины."""
    if not eq or not bench_eq or len(eq) != len(bench_eq) or len(eq) < 30:
        return None
    try:
        return mc_summary(eq, bench_eq, n_paths=2000, seed=23)
    except ValueError:
        return None


# ---------------------------------------------------------------------------------------------- исследование
@dataclass
class LowFreqConfig:
    is_range: tuple                       # (start_ms, end_ms)
    oos_range: tuple
    core: list = field(default_factory=lambda: ["BTCUSDT", "ETHUSDT", "SOLUSDT"])
    band: float = 0.0                     # v2: полоса без сделок (доля капитала)
    min_trades: int = 30
    sharpe_min: float = 0.5


def _verdict(oos: dict, bench: dict, stress: dict, cfg: LowFreqConfig, reused: bool) -> tuple[str, list]:
    why = []
    if oos.get("status") == "no_data":
        return "insufficient_sample", ["нет данных OOS"]
    if oos["trades"] < cfg.min_trades:
        return "insufficient_sample", [f"сделок {oos['trades']} < {cfg.min_trades}"]
    ok = True
    if oos["sharpe"] < cfg.sharpe_min:
        ok = False
        why.append(f"Sharpe после издержек {oos['sharpe']} < {cfg.sharpe_min}")
    if oos["sharpe"] <= bench.get("sharpe", 0):
        ok = False
        why.append(f"Sharpe не выше эталона «купить и держать» ({bench.get('sharpe')})")
    if stress.get("total_return", -1) <= 0:
        ok = False
        why.append("при удвоенных издержках результат не положителен")
    if reused:
        why.append("отложенный период уже использовался раньше — только разведка")
        return "oos_reused", why
    return ("confirmed_oos" if ok else "not_confirmed"), why


def run_lowfreq_study(panel: Panel, cfg: LowFreqConfig, *, venue: Venue, registry, title: str,
                      data_source: str, market: str = "spot", spread_bps: float = 10.0,
                      slippage_bps: float = 5.0, families=FAMILIES) -> dict:
    """Полный цикл: регистрация → перебор in-sample → выбор и регистрация гипотез → OOS один раз → вердикт."""
    base = ExecCosts(venue, spread_bps, slippage_bps)
    config = {"methodology": METHODOLOGY, "families": [{"name": f.name, "grid": list(f.grid),
                                                        "rebalance_days": list(f.rebalance_days),
                                                        "universe": f.universe} for f in families],
              "costs": base.describe(), "data_source": data_source, "execution_venue": venue.exchange,
              "core": cfg.core, "band": cfg.band, "min_trades": cfg.min_trades, "sharpe_min": cfg.sharpe_min,
              "notes": ["вселенная монет, существующих сегодня: ошибка выжившего",
                        "решение на закрытии t, исполнение на t+1"]}
    split = {"in_sample": list(cfg.is_range), "oos": list(cfg.oos_range)}
    datasets = [{"source": data_source, "market": market, "symbols": panel.symbols, "tf": "1d",
                 "start_ms": int(panel.days[0]) if len(panel.days) else None,
                 "end_ms": int(panel.days[-1]) if len(panel.days) else None}]
    sid = registry.create_study(title=title, tf="1d", source=data_source, market=market, symbols=panel.symbols,
                                split=split, config=config, datasets=datasets, code_version=code_hash(),
                                methodology_version=METHODOLOGY + (f"-band{cfg.band}" if cfg.band else ""))
    ver = VERSION if not cfg.band else f"{VERSION}b"
    reused_rows = registry.overlaps(source=data_source, market=market, symbols=panel.symbols,
                                    start_ms=cfg.oos_range[0], end_ms=cfg.oos_range[1])
    reused = bool(reused_rows)
    for s in panel.symbols:                                # журнал периодов — до расчёта
        registry.record_usage(source=data_source, market=market, symbol=s, tf="1d", segment="lf_is",
                              start_ms=cfg.is_range[0], end_ms=cfg.is_range[1], study_id=sid)
    is_p = panel.slice(*cfg.is_range)
    oos_p = panel.slice(*cfg.oos_range)
    results = []
    for fam in families:
        best = None
        for params in fam.grid:
            for reb in fam.rebalance_days:
                m = run_config(is_p, fam, params, reb, base, core=cfg.core, band=cfg.band)
                registry.record_grid(sid, fam.name, ver, {**params, "rebalance_days": reb}, m)
                score = m.get("sharpe", -9) if m.get("status") != "no_data" else -9
                if best is None or score > best[0]:
                    best = (score, params, reb, m)
        _, params, reb, is_m = best
        chosen = {**params, "rebalance_days": reb}
        if is_m.get("status") == "no_data" or is_m.get("trades", 0) < 5:
            hid = registry.register(sid, fam.name, ver, code_hash(), chosen, selection={"by": "is_sharpe"},
                                    status="insufficient_is", note="мало данных in-sample")
            results.append({"family": fam.name, "title": fam.title, "hypothesis_id": hid, "status": "insufficient_is",
                            "params": chosen, "is": is_m})
            continue
        hid = registry.register(sid, fam.name, ver, code_hash(), chosen,
                                selection={"by": "is_sharpe", "is_sharpe": is_m["sharpe"],
                                           "grid_size": len(fam.grid) * len(fam.rebalance_days)})
        for s in panel.symbols:
            registry.record_usage(source=data_source, market=market, symbol=s, tf="1d", segment="lf_oos",
                                  start_ms=cfg.oos_range[0], end_ms=cfg.oos_range[1], study_id=sid,
                                  hypothesis_id=hid)
        oos = run_config(oos_p, fam, params, reb, base, core=cfg.core, band=cfg.band, keep_equity=True)
        stress = run_config(oos_p, fam, params, reb, ExecCosts(venue, spread_bps, slippage_bps, cost_mult=2.0),
                            core=cfg.core, band=cfg.band)
        maker = run_config(oos_p, fam, params, reb, ExecCosts(venue, spread_bps, slippage_bps, route="maker"),
                           core=cfg.core, band=cfg.band)
        bench = benchmark(oos_p, "bh_core" if fam.universe == "core" else "bh_btc", base, core=cfg.core,
                          keep_equity=True)
        # Монте-Карло — дополнительная оценка разброса; правило вердикта (зарегистрированное заранее) не меняет
        mc = _oos_montecarlo(oos.pop("equity", None), bench.pop("equity", None))
        status, why = _verdict(oos, bench, stress, cfg, reused)
        registry.record_run(hid, "oos", 0, datasets, {"oos": oos, "stress_x2": stress, "maker_route": maker,
                                                       "benchmark": bench, "montecarlo": mc},
                            hashlib.sha256(json.dumps(oos, sort_keys=True).encode()).hexdigest())
        registry.set_status(hid, status, note="; ".join(why)[:500])
        results.append({"family": fam.name, "title": fam.title, "hypothesis_id": hid, "status": status,
                        "params": chosen, "is": is_m, "oos": oos, "stress_x2": stress, "maker_route": maker,
                        "benchmark": bench, "montecarlo": mc, "reasons": why})
    ranking = mc_rank([{"id": r["family"], "mc": r.get("montecarlo") or {}} for r in results])
    benches = {k: benchmark(oos_p, k, base, core=cfg.core) for k in BENCHMARKS}
    report = {"study_id": sid, "title": title, "version": ver, "band": cfg.band, "data_source": data_source, "execution_venue": venue.exchange,
              "costs": base.describe(), "split": split, "oos_reused": reused,
              "oos_reused_by": sorted({r.get("study_id") or "" for r in reused_rows})[:10],
              "family_size_global": registry.global_family_size(), "results": results, "benchmarks_oos": benches,
              "ranking_montecarlo": ranking,
              "confirmed": [r["hypothesis_id"] for r in results if r["status"] == "confirmed_oos"],
              "disclaimer": "Исследование на исторических данных. Прошлое не гарантирует будущего. "
                            "Это не прогноз и не рекомендация; торговых разрешений нет."}
    sha = hashlib.sha256(json.dumps(report, sort_keys=True, default=str).encode()).hexdigest()
    registry.finish_study(sid, report, sha)
    return report
