"""Исследование гипотез: in-sample перебор → фиксация → однократная проверка на отложенной выборке (OOS).

Порядок (каждый шаг пишется в реестр):
1. Для каждого символа — снимок данных Market Data Engine (dataset_id + SHA-256, только закрытые свечи на
   момент `as_of`), проверка качества, правило исключений и ликвидность point-in-time.
2. Хронологическое разделение: in-sample [start, t1), эмбарго, OOS [t1 + эмбарго, end). Без перемешивания.
3. In-sample: перебор сетки параметров (все конфигурации сохраняются), выбор по среднему чистому R среди
   конфигураций с ≥ 30 сделками. Нет такой — гипотеза «insufficient_is», OOS не проводится.
4. Регистрация гипотезы с ЗАМОРОЖЕННЫМИ параметрами → один OOS-прогон.
5. Семейство OOS-проверок исследования → поправка Holm. Вердикт:
   - < 30 сделок OOS → insufficient_sample;
   - нижняя граница 95% CI среднего R > 0 и p(Holm) < 0,05 → confirmed_oos;
   - иначе → not_confirmed.
«confirmed_oos» означает только «гипотеза не опровергнута на отложенных данных при заданных издержках».
Это не обещание прибыли и не рекомендация.
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

import numpy as np

from market_data.events import BUS, SCHEMA_VERSION
from market_data.models import tf_ms
from market_data.quality import check_candles
from strategy_lab import calibration, eligibility
from strategy_lab import features as fx
from strategy_lab import stats as st
from strategy_lab import strategies as sx
from strategy_lab.registry import Registry
from strategy_lab.simulator import Costs, simulate

ALPHA = 0.05
SURVIVORSHIP_NOTE = ("Список инструментов задан на момент исследования: делистингованные пары в выборку не "
                     "попали (survivorship bias не устранён, результаты могут быть завышены).")
LIMITATIONS = [
    "Барная модель: внутри бара порядок цен неизвестен — при касании стопа и тейка в одном баре берётся стоп.",
    "Ликвидность стакана и частичные исполнения не моделируются; размер позиции не ограничен объёмом.",
    "Только long на споте; funding и займ не моделируются (шорт-гипотезы — этап Professional Backtesting).",
    "Комиссия и проскальзывание — параметры исследования, а не фактические условия конкретного счёта.",
    SURVIVORSHIP_NOTE,
]


def code_version() -> str | None:
    v = os.environ.get("APP_VERSION", "").strip()
    if v:
        return v
    try:
        return subprocess.run(["git", "rev-parse", "--short", "HEAD"], capture_output=True, text=True, timeout=5,
                              cwd=Path(__file__).resolve().parent.parent).stdout.strip() or None
    except Exception:  # noqa: BLE001
        return None


def _event(bus, etype: str, *, study_id: str, hypothesis_id: str | None = None, strategy: str | None = None,
           version: str | None = None, status: str = "succeeded", payload: dict | None = None) -> None:
    """Событие отдела strategy_lab в формате AGENT_EVENT_ARCHITECTURE (только по реальным действиям)."""
    if bus is None:
        return
    ev = {
        "event_id": str(uuid.uuid4()), "seq": None,
        "ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
        "type": etype, "visibility": "public", "owner_user_id": None,
        "agent_id": f"strategy_lab.{strategy}" if strategy else "strategy_lab.study",
        "agent_kind": "research_process", "department_id": "strategy_lab",
        "task_id": study_id, "workflow_id": study_id, "correlation_id": study_id, "parent_task_id": None,
        "strategy_id": strategy, "strategy_version": version, "hypothesis_id": hypothesis_id,
        "status": status, "data_sources": None, "handoff": None, "error": None,
        "payload": {"schema_version": SCHEMA_VERSION, **(payload or {})},
    }
    bus._deliver(ev)


def _trades_sha(trades) -> str:
    h = hashlib.sha256()
    for t in trades:
        h.update(f"{t.symbol},{t.entry_time},{t.exit_time},{t.entry!r},{t.exit!r},{t.r_net!r}\n".encode())
    return h.hexdigest()


def _pooled(feats, masks, params, costs, segs) -> tuple[list, dict]:
    trades, agg = [], {"setups": 0, "skipped_in_position": 0, "open_at_end": 0, "no_entry_bar": 0}
    for f in feats:
        a, b = segs[f.symbol]
        tr, s = simulate(f, masks[f.symbol], params, costs, start=a, end=b)
        trades += tr
        for k in agg:
            agg[k] += s[k]
    trades.sort(key=lambda t: (t.exit_time, t.symbol))
    return trades, agg


def _strip(m: dict) -> dict:
    return {k: (round(v, 6) if isinstance(v, float) else v) for k, v in m.items()}


def run_study(store, *, symbols: list[str], tf: str, start_ms: int, end_ms: int, as_of_ms: int | None = None,
              strategies: list[str] | None = None, source: str = "binance", market: str = "spot",
              in_sample: float = 0.7, embargo_bars: int | None = None, costs: Costs | None = None,
              seed: int = 19, n_boot: int = 2000, registry: Registry | None = None, bus=BUS,
              title: str = "", check_liquidity: bool = True, calibrate_score: bool = True,
              warmup: int = fx.DEFAULT_WARMUP) -> dict:
    """Провести исследование на данных хранилища истории `store` (market_data.history.HistoryStore)."""
    t_start = time.time()
    costs = costs or Costs()
    reg = registry or Registry()
    strat_list = [sx.get(n) for n in (strategies or list(sx.STRATEGIES))]
    if not 0.3 <= in_sample <= 0.9:
        raise ValueError("доля in-sample должна быть в [0,3; 0,9]")
    step = tf_ms(tf)
    max_hold = max(int(p["max_bars"]) for s in strat_list for p in s.param_grid())
    embargo = max_hold if embargo_bars is None else int(embargo_bars)
    n_bars = (end_ms - start_ms) // step
    t1 = start_ms + int(n_bars * in_sample) * step
    split = {"in_sample": [start_ms, t1], "embargo_bars": embargo, "oos": [t1 + embargo * step, end_ms],
             "tf": tf, "in_sample_share": in_sample}
    if split["oos"][0] >= split["oos"][1]:
        raise ValueError("OOS-диапазон пуст: увеличьте период или уменьшите эмбарго")

    # 1. Данные
    datasets, feats, excluded = [], [], []
    for sym in [s.upper() for s in symbols]:
        ok, why = eligibility.classify_symbol(sym)
        if not ok:
            excluded.append({"symbol": sym, "reason": why})
            continue
        snap = store.create_snapshot(source, market, sym, tf, start_ms, end_ms, as_of_ms,
                                     purpose="strategy_lab", bus=bus, requested_by="strategy_lab.study")
        candles = store.load_snapshot(snap["dataset_id"])   # проверка SHA-256 — без молчаливой подмены
        q = check_candles(candles, tf, expect_closed=True, start_ms=start_ms, end_ms=end_ms)
        ds = {"symbol": sym, **{k: snap[k] for k in ("dataset_id", "rows", "sha256", "as_of", "source_versions")},
              "quality": q.status, "quality_codes": sorted({i.code for i in q.issues})}
        if q.status == "rejected" or len(candles) < warmup + 100:
            excluded.append({"symbol": sym, "reason": f"данные: качество {q.status}, свечей {len(candles)}"})
            datasets.append(ds)
            continue
        if check_liquidity:
            liq_days = int(min(30, max(5, warmup * step // 86_400_000)))   # окно прогрева, но не больше 30 сут.
            liq = eligibility.liquidity(candles, tf, before_ms=start_ms + warmup * step, days=liq_days)
            ds["liquidity"] = liq
            if not liq["ok"]:
                excluded.append({"symbol": sym, "reason": liq["reason"]})
                datasets.append(ds)
                continue
        datasets.append(ds)
        feats.append(fx.compute(candles, sym, tf, warmup=warmup))
    if not feats:
        raise ValueError("нет пригодных инструментов: " + "; ".join(f"{e['symbol']}: {e['reason']}" for e in excluded))

    def seg(lo_ms, hi_ms):
        return {f.symbol: (int(np.searchsorted(f.open_time, lo_ms)), int(np.searchsorted(f.open_time, hi_ms)))
                for f in feats}
    seg_is, seg_oos = seg(*split["in_sample"]), seg(*split["oos"])
    config = {"strategies": [s.name for s in strat_list], "costs": {"fee_rate": costs.fee_rate,
              "slippage_bps": costs.slippage_bps}, "seed": seed, "n_boot": n_boot, "alpha": ALPHA,
              "selection": "max средний чистый R in-sample среди конфигураций с ≥ 30 сделками",
              "warmup_bars": warmup, "min_trades": st.MIN_TRADES, "excluded": excluded}
    study_id = reg.create_study(title=title, tf=tf, source=source, market=market,
                                symbols=[f.symbol for f in feats], split=split, config=config,
                                datasets=datasets, code_version=code_version())
    _event(bus, "task.started", study_id=study_id, payload={"symbols": len(feats), "strategies": len(strat_list),
                                                             "tf": tf})

    # 2–4. Перебор in-sample, фиксация, OOS
    results = []
    for s in strat_list:
        grid = s.param_grid()
        masks_cache: dict[str, dict] = {}
        rows = []
        for p in grid:
            cond_key = json.dumps({k: p[k] for k in s.defaults}, sort_keys=True)
            masks = masks_cache.get(cond_key)
            if masks is None:
                masks = masks_cache[cond_key] = {f.symbol: s.mask(f, p) for f in feats}
            tr, agg = _pooled(feats, masks, p, costs, seg_is)
            m = st.summarize([t.r_net for t in tr], seed=seed, n_boot=0)
            m.update(agg)
            reg.record_grid(study_id, s.name, s.version, p, _strip(m))
            rows.append((p, m))
        eligible = [(p, m) for p, m in rows if m["trades"] >= st.MIN_TRADES]
        res = {"strategy": s.name, "version": s.version, "code_hash": s.code_hash, "title": s.title,
               "origin": s.origin, "grid_size": len(grid)}
        if not eligible:
            hid = reg.register(study_id, s.name, s.version, s.code_hash, s.params(),
                               selection={"reason": "ни одна конфигурация не дала ≥ 30 сделок in-sample"},
                               status="insufficient_is")
            _event(bus, "hypothesis.rejected", study_id=study_id, hypothesis_id=hid, strategy=s.name,
                   version=s.version, payload={"verdict": "insufficient_is"})
            res.update({"hypothesis_id": hid, "verdict": "insufficient_is", "params": None,
                        "in_sample": {"max_trades": max(m["trades"] for _, m in rows)}, "oos": None})
            results.append(res)
            continue
        eligible.sort(key=lambda pm: (-pm[1]["expectancy_r"], json.dumps(pm[0], sort_keys=True)))
        best_p, best_m = eligible[0]
        is_full = st.summarize([t.r_net for t in _pooled(feats, masks_cache[json.dumps(
            {k: best_p[k] for k in s.defaults}, sort_keys=True)], best_p, costs, seg_is)[0]], seed=seed,
            n_boot=n_boot)
        hid = reg.register(study_id, s.name, s.version, s.code_hash, best_p,
                           selection={"rule": config["selection"], "grid_size": len(grid),
                                      "eligible": len(eligible), "in_sample": _strip(is_full)})
        reg.record_run(hid, "in_sample", seed, datasets, _strip(is_full), "-")
        _event(bus, "hypothesis.created", study_id=study_id, hypothesis_id=hid, strategy=s.name, version=s.version,
               payload={"params": best_p, "grid_size": len(grid)})
        masks = masks_cache[json.dumps({k: best_p[k] for k in s.defaults}, sort_keys=True)]
        tr_oos, agg_oos = _pooled(feats, masks, best_p, costs, seg_oos)
        m_oos = st.summarize([t.r_net for t in tr_oos], seed=seed, n_boot=n_boot)
        m_oos.update(agg_oos)
        per_symbol = {}
        for f in feats:
            rs = [t.r_net for t in tr_oos if t.symbol == f.symbol]
            per_symbol[f.symbol] = {"trades": len(rs), "expectancy_r": (round(float(np.mean(rs)), 4) if rs else None)}
        m_oos["per_symbol"] = per_symbol
        m_oos["exit_reasons"] = {r: sum(1 for t in tr_oos if t.reason == r) for r in ("stop", "gap_stop", "take",
                                                                                         "time")}
        reg.record_run(hid, "oos", seed, datasets, _strip(m_oos), _trades_sha(tr_oos))
        _event(bus, "hypothesis.tested", study_id=study_id, hypothesis_id=hid, strategy=s.name, version=s.version,
               payload={"segment": "oos", "trades": m_oos["trades"], "expectancy_r": m_oos["expectancy_r"]})
        res.update({"hypothesis_id": hid, "params": best_p, "in_sample": _strip(is_full), "oos": _strip(m_oos)})
        results.append(res)

    # 5. Поправка на множественное тестирование и вердикты
    tested = [r for r in results if r.get("oos")]
    pv = [r["oos"]["p_value"] if r["oos"]["trades"] >= st.MIN_TRADES else None for r in tested]
    p_holm, p_bh = st.holm(pv), st.benjamini_hochberg(pv)
    for r, ph, pb in zip(tested, p_holm, p_bh):
        o = r["oos"]
        r["p_holm"], r["p_bh"], r["family_size"] = ph, pb, sum(p is not None for p in pv)
        if o["trades"] < st.MIN_TRADES:
            v, why = "insufficient_sample", f"OOS: {o['trades']} сделок < {st.MIN_TRADES}"
        elif o["ci_expectancy"] and o["ci_expectancy"][0] > 0 and ph is not None and ph < ALPHA:
            v, why = "confirmed_oos", "нижняя граница CI > 0 и p(Holm) < 0,05"
        else:
            v, why = "not_confirmed", ("CI среднего R включает 0 или отрицателен" if not o["ci_expectancy"] or
                                       o["ci_expectancy"][0] <= 0 else "не прошла поправку Holm")
        r["verdict"], r["verdict_reason"] = v, why
        reg.set_status(r["hypothesis_id"], v, note=why)
        _event(bus, "hypothesis.accepted" if v == "confirmed_oos" else "hypothesis.rejected", study_id=study_id,
               hypothesis_id=r["hypothesis_id"], strategy=r["strategy"], version=r["version"],
               payload={"verdict": v, "reason": why, "note": "не рекомендация и не прогноз"})

    calib = None
    if calibrate_score:
        calib = {"in_sample": calibration.calibrate(feats, seg_is, sx.EXIT_DEFAULTS, costs, seed=seed),
                 "oos": calibration.calibrate(feats, seg_oos, sx.EXIT_DEFAULTS, costs, seed=seed)}

    core = {"split": split, "datasets": [{k: d[k] for k in ("symbol", "sha256", "rows")}
                                          for d in datasets], "costs": config["costs"], "seed": seed,
            "results": [{k: r.get(k) for k in ("strategy", "version", "code_hash", "params", "in_sample", "oos",
                                               "verdict", "p_holm")} for r in results],
            "calibration": calib}
    result_sha = hashlib.sha256(json.dumps(core, sort_keys=True, default=str).encode()).hexdigest()
    report = {"study_id": study_id, "title": title, "tf": tf, "source": source, "market": market,
              "symbols": [f.symbol for f in feats], "excluded": excluded, "split": split, "datasets": datasets,
              "costs": config["costs"], "seed": seed, "code_version": code_version(), "results": results,
              "calibration": calib, "summary": {
                  "hypotheses": len(results), "tested_oos": len(tested),
                  "confirmed_oos": sum(r["verdict"] == "confirmed_oos" for r in results),
                  "not_confirmed": sum(r["verdict"] == "not_confirmed" for r in results),
                  "insufficient": sum(r["verdict"] in ("insufficient_sample", "insufficient_is") for r in results)},
              "limitations": LIMITATIONS, "result_sha": result_sha,
              "disclaimer": "Исследование прошлых данных. Не прогноз, не рекомендация, не обещание прибыли.",
              "seconds": round(time.time() - t_start, 2)}
    reg.finish_study(study_id, report, result_sha)
    _event(bus, "task.succeeded", study_id=study_id, payload={**report["summary"], "result_sha": result_sha})
    return report
