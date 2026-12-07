"""Market Intelligence Director: прогон всех модулей на момент `as_of` с лимитами ресурсов и деградацией.

Порядок: допуск данных (Source Policy) → по инструментам: волатильность, ликвидность, режим, аномалии →
корреляции и разрывы закономерностей → макро / новости / on-chain (если переданы) → гипотезы.

Правила исполнения (Phase 07, исправления §13):
- каждый модуль — через один и тот же охранник `_guard`: проверка бюджета времени и памяти ДО запуска,
  одинаковая изоляция исключений (`failed`, детали — только в логе), проверка point-in-time на границе
  получения результата (любая отметка времени результата позже as_of → `pit_violation`, результат отброшен);
- память: пик tracemalloc проверяется перед каждым модулем; превышен — оставшиеся модули `skipped_memory`;
- новости и on-chain проходят Source Policy так же, как свечи; on-chain свечи, закрывшиеся после as_of, отбрасываются;
- метка «historical» без источника и идентификатора набора данных (provenance) не даёт допуска;
- синтетические/сценарные и исторические ряды не смешиваются: корреляции и гипотезы считаются только внутри
  одной группы происхождения; гипотезы из синтетики помечаются и не допускаются к подтверждающим протоколам.

Отчёт всегда содержит `trading_permission: "none"` — Market Intelligence не разрешает и не запрещает сделки.
"""
from __future__ import annotations

import logging
import time
import tracemalloc
from dataclasses import dataclass

from market_intel import anomaly, correlation, hypotheses, liquidity, news as news_mod, onchain as onchain_mod, \
    pit, regime, volatility
from market_intel.roles import Recorder

logger = logging.getLogger(__name__)
LABELS_OK = ("historical", "synthetic", "scenario")
#: ключи результата, которые являются отметками времени (а не длительностями)
_TS_KEYS_SKIP = {"as_of_ms", "tf_ms", "step_ms", "window_ms", "horizon_ms", "complete_to_ms"}


@dataclass(frozen=True)
class Limits:
    max_symbols: int = 30
    max_bars: int = 5000                # на инструмент: последние N закрытых баров к as_of
    time_budget_s: float = 60.0
    max_memory_mb: float = 256.0        # пик выделений Python во время прогона (tracemalloc), проверка перед модулем
    max_hypotheses: int = hypotheses.MAX_PER_RUN


def admit(s) -> tuple[bool, str]:
    """Допуск ряда: исторические данные — только с происхождением (источник + набор данных) и из источника,
    разрешённого ОБЕИМИ политиками для research. Метка «historical» сама по себе допуска не даёт."""
    if s.label not in LABELS_OK:
        return False, "нет метки данных"
    if s.label != "historical":
        return True, f"метка {s.label} (не рыночные данные)"
    if not s.source:
        return False, "источник ?: research не разрешён Source Policy (нет источника)"
    if not s.dataset_id:
        return False, f"источник {s.source}: нет идентификатора набора данных (provenance) — допуск невозможен"
    from market_data import source_policy as sp
    try:
        from core import data_policy
        core_ok = data_policy.allowed(s.source, "research", market="spot")
    except ImportError:
        core_ok = False
    if not sp.allowed(s.source, "research") or not core_ok:
        return False, f"источник {s.source}: research не разрешён Source Policy"
    return True, "ok"


def admit_news(items: list) -> tuple[list, list]:
    """Новости: только из источника со статусом approved в market_intel.news.SOURCES; синтетика — с меткой."""
    ok, rejected = [], []
    for it in items or []:
        src = news_mod.SOURCES.get(it.get("source_key") or "")
        if it.get("label") == "synthetic":
            ok.append(it)
        elif src and src.get("status") == "approved":
            ok.append(it)
        else:
            rejected.append({"title": it.get("title"), "reason": "источник новости не разрешён Source Policy "
                                                                 f"({(src or {}).get('status', 'не описан')})"})
    return ok, rejected


def admit_onchain(oc: dict, as_of_ms: int) -> tuple[dict | None, str]:
    src = oc.get("source")
    if oc.get("label") != "synthetic" and "research" not in onchain_mod.RIGHTS.get(src or "", ()):
        return None, f"on-chain источник {src or '?'}: research не разрешён"
    tf = int(oc.get("tf_ms") or 0)
    candles = [c for c in oc.get("candles", []) if tf and int(c["open_time"]) + tf <= int(as_of_ms)]
    return {**oc, "candles": candles, "dropped_after_as_of": len(oc.get("candles", [])) - len(candles)}, "ok"


def pit_violations(res, as_of_ms: int, path: str = "") -> list[str]:
    """Отметки времени результата позже as_of (заглядывание вперёд на границе получения результата)."""
    out = []
    if isinstance(res, dict):
        for k, v in res.items():
            p = f"{path}.{k}" if path else str(k)
            if isinstance(v, (int, float)) and not isinstance(v, bool) and str(k).endswith("_ms") \
                    and k not in _TS_KEYS_SKIP and v > as_of_ms:
                out.append(p)
            elif k in ("open_time",) and isinstance(v, (int, float)) and v >= as_of_ms:
                out.append(p)
            elif isinstance(v, (dict, list)):
                out.extend(pit_violations(v, as_of_ms, p))
    elif isinstance(res, list):
        for i, x in enumerate(res[:2000]):
            out.extend(pit_violations(x, as_of_ms, f"{path}[{i}]"))
    return out


def run(series: dict, *, as_of_ms: int, owner_user_id: int, tf: str | None = None, macro_store=None,
        macro_series: tuple = (), news_items: list | None = None, news_tiers: dict | None = None,
        onchain: dict | None = None, book: hypotheses.HypothesisBook | None = None, journal=None, bus=None,
        limits: Limits = Limits(), clock=time.monotonic) -> dict:
    t0, cpu0 = clock(), time.process_time()
    started_tm = not tracemalloc.is_tracing()
    if started_tm:
        tracemalloc.start()
    tracemalloc.reset_peak()
    rec = Recorder(journal if journal is not None else bus, owner_user_id=owner_user_id)
    out: dict = {"as_of_ms": int(as_of_ms), "owner_user_id": owner_user_id, "trading_permission": "none",
                 "workflow_id": rec.workflow_id, "symbols": {}, "excluded": {}, "skipped": []}
    stop = {"reason": None}

    def peak_mb() -> float:
        return tracemalloc.get_traced_memory()[1] / 2 ** 20

    def can_run() -> str | None:
        if clock() - t0 >= limits.time_budget_s:
            return "skipped_budget"
        if peak_mb() > limits.max_memory_mb:
            return "skipped_memory"
        return None

    def guard(role: str, what: str, fn, summarize=None):
        """Единый охранник модуля: ресурсы до запуска, изоляция ошибок, PIT на границе результата."""
        why = can_run()
        if why:
            stop["reason"] = stop["reason"] or why
            out["skipped"].append({"module": what, "status": why})
            return {"status": why}
        try:
            with rec.task(role, what) as t:
                res = fn()
                bad = pit_violations(res, as_of_ms)
                if bad:
                    raise _PitViolation(", ".join(bad[:5]))
                t.result = summarize(res) if summarize else {"status": (res or {}).get("status")}
            return res
        except _PitViolation as e:
            logger.error("PIT: %s %s", what, e)
            return {"status": "pit_violation", "fields": str(e)[:200]}
        except Exception as e:  # noqa: BLE001 — деградация: модуль упал, остальные продолжают
            logger.warning("модуль %s упал: %s", what, type(e).__name__)
            return {"status": "failed", "error": type(e).__name__}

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
        groups: dict[str, dict] = {}
        for sym, s in admitted.items():
            groups.setdefault(s.label, {})[sym] = s
        out["provenance_groups"] = {k: sorted(v) for k, v in groups.items()}
        anomalies_by_label: dict[str, list] = {}
        regimes_by_label: dict[str, dict] = {}
        for sym, s in admitted.items():
            if can_run():
                st = can_run()
                stop["reason"] = stop["reason"] or st
                out["symbols"][sym] = {"status": st}
                out["skipped"].append({"module": f"symbol:{sym}", "status": st})
                continue
            row = {}
            for role, key, fn in (("volatility_analyst", "volatility", volatility.analyze),
                                  ("liquidity_analyst", "liquidity", liquidity.analyze),
                                  ("market_regime_analyst", "regime", regime.classify),
                                  ("anomaly_detector", "anomalies", anomaly.scan)):
                if pit.closed_count(s, as_of_ms) == 0:
                    row[key] = {"status": "no_data"}
                    continue
                summ = (lambda r, sym=sym: {"symbol": sym, "count": len(r.get("items", []))}) if key == "anomalies" \
                    else (lambda r, sym=sym: {"symbol": sym, "status": r.get("status", r.get("regime"))})
                row[key] = guard(role, f"{key}:{sym}", lambda fn=fn, s=s: fn(s, as_of_ms, max_bars=limits.max_bars),
                                 summ)
            regimes_by_label.setdefault(s.label, {})[sym] = row.get("regime", {})
            anomalies_by_label.setdefault(s.label, []).extend((row.get("anomalies") or {}).get("items", []))
            out["symbols"][sym] = row
        # корреляции — только внутри одной группы происхождения
        corr_by_label, breaks_by_label = {}, {}
        for label, grp in groups.items():
            if len(grp) < 2:
                continue
            res = guard("market_intelligence_director", f"correlation:{label}",
                        lambda grp=grp: correlation.analyze(grp, as_of_ms, max_bars=limits.max_bars))
            corr_by_label[label] = res
            br = guard("anomaly_detector", f"pattern_break:{label}", lambda res=res: anomaly.pattern_break(res),
                       lambda r: {"pattern_breaks": len(r.get("items", []))}) if res.get("status") == "ok" \
                else {"items": []}
            breaks_by_label[label] = br.get("items", []) if isinstance(br, dict) else []
        main_label = "historical" if "historical" in corr_by_label else next(iter(corr_by_label), None)
        out["correlation"] = corr_by_label.get(main_label, {"status": "insufficient_data"})
        if len(groups) > 1:
            out["correlation"] = {**out["correlation"], "provenance_label": main_label,
                                  "note": "ряды разного происхождения не смешиваются; другие группы — в "
                                          "correlation_by_label"}
            out["correlation_by_label"] = corr_by_label
        out["pattern_breaks"] = [b for lab in breaks_by_label.values() for b in lab]
        # макро
        if macro_store is None or not macro_series:
            out["macro"] = {"status": "not_connected"}
        else:
            out["macro"] = guard("macro_analyst", "macro.latest", lambda: {
                "status": "ok", "calendar": macro_store.calendar(as_of_ms),
                "latest": {sid: macro_store.latest_as_of(sid, as_of_ms) for sid in macro_series}},
                lambda r: {"series": len(macro_series)})
        # новости — Source Policy для каждого элемента
        if news_items is None:
            out["news"] = {"status": "not_connected", "reason": "лента не подключена: права на автоматическую "
                                                                "обработку RSS не подтверждены"}
            rec.emit("news_analyst", "data.unavailable", status="failed", payload={"reason": "not_connected"})
        else:
            ok_items, rejected = admit_news(news_items)
            if not ok_items:
                out["news"] = {"status": "source_policy", "rejected": rejected}
                rec.emit("news_analyst", "data.unavailable", status="failed",
                         payload={"reason": "source_policy", "rejected": len(rejected)},
                         error={"code": "SOURCE_POLICY", "message": "источник новостей не разрешён",
                                "retryable": False})
            else:
                res = guard("news_analyst", "news.process",
                            lambda: news_mod.process(ok_items, as_of_ms=as_of_ms, source_tiers=news_tiers),
                            lambda r: {"items": len(r.get("items", [])), "duplicates": len(r.get("duplicates", []))})
                if isinstance(res, dict) and "items" in res:
                    res["rejected"] = list(res.get("rejected", [])) + rejected
                out["news"] = res
        # on-chain (переданные свечи пула; загрузка — вне директора)
        if onchain is None:
            out["onchain"] = {"status": "not_connected"}
        else:
            oc, why = admit_onchain(onchain, as_of_ms)
            if oc is None:
                out["onchain"] = {"status": "source_policy", "reason": why}
                rec.emit("onchain_analyst", "data.unavailable", status="failed", payload={"reason": why},
                         error={"code": "SOURCE_POLICY", "message": why, "retryable": False})
            else:
                c = oc["candles"]
                out["onchain"] = guard("onchain_analyst", "onchain.summary", lambda: {
                    "status": "ok" if c else "no_data", "pool_id": oc.get("pool_id"), "quote": oc.get("quote"),
                    "closed_candles": len(c), "last_close": c[-1]["close"] if c else None,
                    "dropped_after_as_of": oc["dropped_after_as_of"], "label": oc.get("label"),
                    "note": "цена DEX-пула, не котировка биржи"}, lambda r: {"candles": len(c)})
        # гипотезы — по группам происхождения, без смешения
        hyps, created = [], []
        for label in sorted(set(regimes_by_label) | set(anomalies_by_label)):
            regs = regimes_by_label.get(label, {})
            anoms = anomalies_by_label.get(label, [])
            brks = breaks_by_label.get(label, [])
            has_obs = bool(anoms or brks or any(r.get("regime") not in (None, "Undetermined") for r in regs.values()))
            if not has_obs:                              # нет наблюдений — нет работы и нет событий
                continue
            left = limits.max_hypotheses - len(hyps)
            if left <= 0:
                break
            gen = guard("hypothesis_researcher", f"hypotheses.generate:{label}",
                        lambda regs=regs, anoms=anoms, brks=brks, label=label, left=left: {
                            "status": "ok", "items": hypotheses.generate(
                                {"regime": regs, "anomalies": anoms,
                                 "correlation": corr_by_label.get(label, {}), "pattern_breaks": brks},
                                tf=tf or "?", max_per_run=left, data_labels=(label,))},
                        lambda r: {"generated": len(r.get("items", []))})
            for h in (gen.get("items") or []) if isinstance(gen, dict) else []:
                hyps.append(h)
                if book is not None:
                    hid, new = book.add(h, owner_user_id=owner_user_id)
                    if new:
                        created.append(hid)
                        rec.emit("hypothesis_researcher", "hypothesis.created",
                                 payload={"hypothesis_id": hid, "template": h.template, "data_labels": [label]})
        out["hypotheses"] = [{"hypothesis_id": h.hypothesis_id, "template": h.template, "pattern": h.pattern,
                              "universe": list(h.universe), "horizon_bars": h.horizon_bars, "regime": h.regime,
                              "missing_data": list(h.missing_data),
                              "data_labels": list(h.observation_source.get("data_labels", [])),
                              "confirmatory_allowed": h.observation_source.get("data_labels") == ["historical"],
                              "is_trade_decision": False} for h in hyps]
        if book is not None:
            out["hypothesis_family_size"] = book.family_size(owner_user_id)
        director.result = {"symbols": len(admitted), "excluded": len(out["excluded"]), "skipped": len(out["skipped"])}
    peak = peak_mb()
    if started_tm:
        tracemalloc.stop()
    out["resources"] = {"wall_s": round(clock() - t0, 3), "cpu_s": round(time.process_time() - cpu0, 3),
                        "peak_mem_mb": round(peak, 2), "api_requests": 0,
                        "within_limits": stop["reason"] is None and peak <= limits.max_memory_mb
                        and clock() - t0 < limits.time_budget_s, "stopped_by": stop["reason"]}
    out["events"] = rec.events
    out["events_dropped"] = rec.dropped
    out["events_undelivered"] = rec.delivery_errors
    return out


class _PitViolation(Exception):
    pass
