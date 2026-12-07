"""Market Intelligence Director: прогон всех модулей на момент `as_of` с лимитами ресурсов и деградацией.

Порядок: допуск данных (Source Policy) → по инструментам: волатильность, ликвидность, режим, аномалии →
корреляции и разрывы закономерностей → макро / новости / on-chain (если переданы) → гипотезы.

Деградация: модуль без данных получает статус `insufficient_data` / `not_connected`; ошибка одного модуля не
останавливает остальные (статус `failed`); исчерпан бюджет времени — оставшиеся модули `skipped_budget`.
Отчёт всегда содержит `trading_permission: "none"` — Market Intelligence не разрешает и не запрещает сделки.
"""
from __future__ import annotations

import time
import tracemalloc
from dataclasses import dataclass

from market_intel import anomaly, correlation, hypotheses, liquidity, news as news_mod, pit, regime, volatility
from market_intel.roles import Recorder

LABELS_OK = ("historical", "synthetic", "scenario")


@dataclass(frozen=True)
class Limits:
    max_symbols: int = 30
    max_bars: int = 5000                # на инструмент: последние N закрытых баров к as_of
    time_budget_s: float = 60.0
    max_memory_mb: float = 256.0        # пик выделений Python во время прогона (tracemalloc)
    max_hypotheses: int = hypotheses.MAX_PER_RUN


def admit(s) -> tuple[bool, str]:
    """Допуск ряда: исторические данные — только из источника, разрешённого ОБЕИМИ политиками для research."""
    if s.label not in LABELS_OK:
        return False, "нет метки данных"
    if s.label != "historical":
        return True, f"метка {s.label} (не рыночные данные)"
    from market_data import source_policy as sp
    try:
        from core import data_policy
        core_ok = data_policy.allowed(s.source, "research", market="spot")
    except ImportError:
        core_ok = False
    if not s.source or not sp.allowed(s.source, "research") or not core_ok:
        return False, f"источник {s.source or '?'}: research не разрешён Source Policy"
    return True, "ok"


def run(series: dict, *, as_of_ms: int, owner_user_id: int, tf: str | None = None, macro_store=None,
        macro_series: tuple = (), news_items: list | None = None, news_tiers: dict | None = None,
        onchain: dict | None = None, book: hypotheses.HypothesisBook | None = None, bus=None,
        limits: Limits = Limits(), clock=time.monotonic) -> dict:
    t0, cpu0 = clock(), time.process_time()
    tracemalloc.start()
    rec = Recorder(bus, owner_user_id=owner_user_id)
    status: dict[str, str] = {}
    out: dict = {"as_of_ms": int(as_of_ms), "owner_user_id": owner_user_id, "trading_permission": "none",
                 "workflow_id": rec.workflow_id, "symbols": {}, "excluded": {}}

    def budget_left() -> bool:
        return clock() - t0 < limits.time_budget_s

    with rec.task("market_intelligence_director", "market_intel.run") as director:
        admitted = {}
        for sym in sorted(series):
            ok, why = admit(series[sym])
            if not ok:
                out["excluded"][sym] = why
                rec.emit("market_intelligence_director", "data.unavailable", status="failed",
                         payload={"symbol": sym, "reason": why}, error={"code": "SOURCE_POLICY", "message": why,
                                                                       "retryable": False})
            elif len(admitted) >= limits.max_symbols:
                out["excluded"][sym] = f"лимит инструментов {limits.max_symbols}"
            else:
                admitted[sym] = series[sym]
        tf = tf or (next(iter(admitted.values())).tf if admitted else None)
        out["tf"] = tf
        out["contains_non_market_data"] = sorted(s for s, x in admitted.items() if x.label != "historical")
        anomalies_all, regimes = [], {}
        for sym, s in admitted.items():
            if not budget_left():
                out["symbols"][sym] = {"status": "skipped_budget"}
                status[f"symbol:{sym}"] = "skipped_budget"
                continue
            row = {}
            for role, key, fn in (("volatility_analyst", "volatility", volatility.analyze),
                                  ("liquidity_analyst", "liquidity", liquidity.analyze),
                                  ("market_regime_analyst", "regime", regime.classify),
                                  ("anomaly_detector", "anomalies", anomaly.scan)):
                if pit.closed_count(s, as_of_ms) == 0:
                    row[key] = {"status": "no_data"}
                    continue
                try:
                    with rec.task(role, f"{key}:{sym}") as t:
                        res = fn(s, as_of_ms, max_bars=limits.max_bars)
                        t.result = {"symbol": sym, "status": res.get("status", res.get("regime"))}
                        if key == "anomalies":
                            t.result["count"] = len(res.get("items", []))
                    row[key] = res
                except Exception as e:  # noqa: BLE001 — деградация: модуль упал, остальные продолжают
                    row[key] = {"status": "failed", "error": type(e).__name__}
            regimes[sym] = row.get("regime", {})
            anomalies_all.extend((row.get("anomalies") or {}).get("items", []))
            out["symbols"][sym] = row
        corr = {"status": "insufficient_data"}
        breaks = {"items": []}
        if len(admitted) >= 2 and budget_left():
            with rec.task("market_intelligence_director", "correlation") as t:
                corr = correlation.analyze(admitted, as_of_ms, max_bars=limits.max_bars)
                breaks = anomaly.pattern_break(corr)
                t.result = {"status": corr["status"], "pattern_breaks": len(breaks["items"])}
        elif len(admitted) >= 2:
            corr = {"status": "skipped_budget"}
        out["correlation"] = corr
        out["pattern_breaks"] = breaks["items"]
        # макро
        if macro_store is None or not macro_series:
            out["macro"] = {"status": "not_connected"}
        else:
            with rec.task("macro_analyst", "macro.latest") as t:
                out["macro"] = {"status": "ok", "calendar": macro_store.calendar(as_of_ms),
                                "latest": {sid: macro_store.latest_as_of(sid, as_of_ms) for sid in macro_series}}
                t.result = {"series": len(macro_series)}
        # новости
        if news_items is None:
            out["news"] = {"status": "not_connected", "reason": "лента не подключена: права на автоматическую "
                                                                "обработку RSS не подтверждены"}
            rec.emit("news_analyst", "data.unavailable", status="failed", payload={"reason": "not_connected"})
        else:
            with rec.task("news_analyst", "news.process") as t:
                out["news"] = news_mod.process(news_items, as_of_ms=as_of_ms, source_tiers=news_tiers)
                t.result = {"items": len(out["news"]["items"]), "duplicates": len(out["news"]["duplicates"])}
        # on-chain (переданные свечи пула; загрузка — вне директора)
        if onchain is None:
            out["onchain"] = {"status": "not_connected"}
        else:
            with rec.task("onchain_analyst", "onchain.summary") as t:
                c = onchain.get("candles", [])
                out["onchain"] = {"status": "ok" if c else "no_data", "pool_id": onchain.get("pool_id"),
                                  "quote": onchain.get("quote"), "closed_candles": len(c),
                                  "last_close": c[-1]["close"] if c else None,
                                  "note": "цена DEX-пула, не котировка биржи"}
                t.result = {"candles": len(c)}
        # гипотезы
        hyps = []
        has_observations = bool(anomalies_all or breaks["items"] or
                                any(r.get("regime") not in (None, "Undetermined") for r in regimes.values()))
        if budget_left() and has_observations:          # нет наблюдений — нет работы и нет событий
            with rec.task("hypothesis_researcher", "hypotheses.generate") as t:
                hyps = hypotheses.generate({"regime": regimes, "anomalies": anomalies_all,
                                            "correlation": corr, "pattern_breaks": breaks["items"]},
                                           tf=tf or "?", max_per_run=limits.max_hypotheses)
                created = []
                for h in hyps:
                    if book is not None:
                        hid, new = book.add(h, owner_user_id=owner_user_id)
                        if new:
                            created.append(hid)
                            rec.emit("hypothesis_researcher", "hypothesis.created",
                                     payload={"hypothesis_id": hid, "template": h.template})
                t.result = {"generated": len(hyps), "new": len(created)}
        out["hypotheses"] = [{"hypothesis_id": h.hypothesis_id, "template": h.template, "pattern": h.pattern,
                              "universe": list(h.universe), "horizon_bars": h.horizon_bars, "regime": h.regime,
                              "missing_data": list(h.missing_data), "is_trade_decision": False} for h in hyps]
        if book is not None:
            out["hypothesis_family_size"] = book.family_size(owner_user_id)
        director.result = {"symbols": len(admitted), "excluded": len(out["excluded"])}
    _cur, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    out["resources"] = {"wall_s": round(clock() - t0, 3), "cpu_s": round(time.process_time() - cpu0, 3),
                        "peak_mem_mb": round(peak / 2 ** 20, 2), "api_requests": 0,
                        "within_limits": (peak / 2 ** 20) <= limits.max_memory_mb and budget_left()}
    out["events"] = rec.events
    out["events_dropped"] = rec.dropped
    return out
