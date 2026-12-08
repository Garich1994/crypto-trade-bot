"""Owner Intelligence Center — данные панели владельца (личный режим). Только владелец; лицензированные данные
Gemini показываются только ему (режим owner_display) и не передаются сторонним AI.

Разделы: котировки (если на сервере включён поток WebSocket — иначе честно «поток не запущен»), графики (свечи
из личного хранилища), отчёт рыночного отдела, работа агентов, история исследований, активные гипотезы,
отклонённые стратегии, перспективные проверки, виртуальные позиции и результат, комиссии, риски и просадка,
состояние источников и сборщика 24/7, матрица прав.
"""
from __future__ import annotations

import json
import os
from pathlib import Path

from market_data import rights, source_policy

SYMBOLS = ("BTCUSD", "ETHUSD", "SOLUSD")
CHART_BARS = 240
ROOT = Path(__file__).resolve().parent.parent


def _safe(fn, default=None):
    try:
        return fn()
    except Exception as e:  # noqa: BLE001 — раздел без данных показывается как недоступный, а не роняет панель
        return {"status": "unavailable", "reason": f"{type(e).__name__}: {e}"[:200]} if default is None else default


def _latest_trading(rt, owner: int) -> dict | None:
    for w in rt.orch.workflows(owner_user_id=owner, is_owner=True, limit=100):
        if w["kind"] == "trading_research" and w["status"] == "succeeded":
            rep = rt.orch.result(w["workflow_id"], "trading_report") or {}
            return {"workflow_id": w["workflow_id"], "finished_ms": w.get("finished_ms"), "text": rep.get("text"),
                    "study_id": rep.get("study_id"), "experimental_eligible": rep.get("experimental_eligible"),
                    "trading_permission": rep.get("trading_permission")}
    return None


def _latest_market(rt, owner: int) -> dict | None:
    for w in rt.orch.workflows(owner_user_id=owner, is_owner=True, limit=100):
        if w["kind"] == "market_review" and w["status"] == "succeeded":
            rep = rt.orch.result(w["workflow_id"], "market_report") or {}
            return {"workflow_id": w["workflow_id"], "finished_ms": w.get("finished_ms"), "text": rep.get("text"),
                    "verdict": rep.get("validation_verdict"), "usable": rep.get("usable_symbols"),
                    "missing": rep.get("missing_data"), "risk": rt.orch.result(w["workflow_id"], "market_risk"),
                    "window": rep.get("data_window")}
    return None


TIMEFRAMES = {"1h": 3_600_000, "4h": 14_400_000, "1d": 86_400_000}


def aggregate(rows: list, tf: str) -> tuple[list, int]:
    """1h → 4h/1d (UTC-границы). Корзина попадает в график, только если в ней все часовые свечи закрыты и
    присутствуют; неполные корзины не дорисовываются (возвращается их число)."""
    step = TIMEFRAMES[tf]
    if tf == "1h":
        return [r for r in rows], 0
    need = step // TIMEFRAMES["1h"]
    buckets: dict[int, list] = {}
    for r in rows:
        buckets.setdefault(r[0] - r[0] % step, []).append(r)
    out, partial = [], 0
    for t in sorted(buckets):
        b = sorted(buckets[t], key=lambda r: r[0])
        if len(b) != need or len({r[0] for r in b}) != need:
            partial += 1
            continue
        out.append([t, b[0][1], max(r[2] for r in b), min(r[3] for r in b), b[-1][4], sum(r[5] for r in b)])
    return out, partial


def _charts(rt, owner: int, tf: str = "1h") -> dict:
    if tf not in TIMEFRAMES:
        raise ValueError("таймфрейм: 1h, 4h или 1d")
    desk = getattr(rt, "market", None)
    if desk is None or not Path(desk.store_path).exists():
        return {"status": "no_data", "reason": "личное хранилище свечей ещё не создано (запустите обзор рынка)"}
    out, partial, last = {}, {}, None
    span = CHART_BARS * TIMEFRAMES[tf] // TIMEFRAMES["1h"]          # сколько часовых свечей нужно для tf
    with source_policy.owner_scope(owner):
        for s in SYMBOLS:
            rows = [c for c in desk.store().query("gemini", "spot", s, "1h") if c.closed][-span:]
            base = [[c.open_time, c.open, c.high, c.low, c.close, c.volume] for c in rows]
            out[s], partial[s] = aggregate(base, tf)
            out[s] = out[s][-CHART_BARS:]
            if rows:
                last = max(last or 0, rows[-1].close_time)
    return {"status": "ok", "tf": tf, "timeframes": list(TIMEFRAMES), "source": "Gemini spot (USD), личное хранилище",
            "built_from": "1h" if tf != "1h" else None, "partial_buckets_skipped": partial,
            "last_closed_ms": last, "volume_unit": "базовый актив", "series": out,
            "note": "Только закрытые свечи из собственного бэкенда; 4h и 1d собраны из часовых по UTC-границам."}


def _lab() -> dict:
    from strategy_lab.registry import Registry
    reg = Registry()
    hyps = reg.hypotheses()
    rejected = [h for h in hyps if h["status"] in ("not_confirmed", "insufficient_sample", "insufficient_is",
                                                   "oos_reused")]
    active = [h for h in hyps if h["status"] == "registered"]
    confirmed = [h for h in hyps if h["status"] == "confirmed_oos"]
    keep = ("hypothesis_id", "study_id", "strategy", "strategy_version", "status", "created_at")
    return {"studies": [{k: s.get(k) for k in ("study_id", "title", "created_at", "tf", "symbols")}
                        for s in reg.studies(30)],
            "summary": reg.summary(), "active": [{k: h.get(k) for k in keep} for h in active],
            "confirmed": [{k: h.get(k) for k in keep} for h in confirmed],
            "rejected": [{k: h.get(k) for k in keep} for h in rejected][:100],
            "note": "Отклонённые гипотезы хранятся навсегда (удаление запрещено триггером реестра)."}


def _forward(owner: int) -> dict:
    from backtest_engine.store import Store
    out = []
    for r in Store(os.environ.get("BACKTEST_DB_PATH") or None).protocols(owner, 50):
        b = r["body"]
        if b.get("kind") == "prospective":
            out.append({"protocol": r["hash"], "registered_at": r["created"], "title": b.get("title"),
                        "source": b.get("source"), "symbols": b.get("symbols"), "tf": b.get("tf"),
                        "start_ms": b.get("start_ms"), "end_ms": b.get("end_ms"), "min_days": b.get("min_days"),
                        "min_trades": b.get("min_trades")})
    return {"protocols": out, "note": "Регистрация исследования и начало сбора данных фиксируются раздельно; "
                                      "90 дней и 30 сделок — минимумы, а не гарантия значимости."}


def _collector() -> dict:
    db = Path(os.environ.get("PRIVATE_FORWARD_DB_PATH") or ROOT / "data" / "private" / "forward_journal.db")
    p = db.with_name("collector_status.json")
    if not p.exists():
        return {"status": "not_installed", "reason": "сборщик 24/7 подготовлен, но не установлен "
                                                     "(deploy/private-collector/README.md)"}
    st = json.loads(p.read_text(encoding="utf-8"))
    return {k: st.get(k) for k in ("status", "ts", "last_success", "consecutive_failures", "disk", "backup",
                                   "series")}


def _mt5() -> dict:
    """MT5 (демо-счёт владельца): подключение, исследования, наблюдение — из сводки, без цен и номера счёта."""
    from brokers.mt5.research import summary
    s = summary.load()
    if s is None:
        return {"status": "not_connected", "reason": "сводка исследования MT5 ещё не выгружена "
                                                     "(торговый отдел scripts/mt5_demo_cycle.py на ПК владельца, sync.env)"}
    return {"status": "ok", **s}


def _paper(owner: int) -> dict:
    from private_paper import PrivatePaper
    pp = PrivatePaper(market=None)
    try:
        return {b: pp.ledger(owner, b) for b in ("main", "experimental")}
    finally:
        pp.close()


async def quotes(app, owner: int) -> dict:
    """Котировки из потока WebSocket (если он запущен в этом процессе). Вызывается в цикле событий приложения."""
    live = app.get("owner_live") if app is not None else None
    if live is None:
        return {"status": "not_running", "reason": "поток WebSocket Gemini на сервере не запущен "
                                                   "(включается только после отдельного разрешения владельца)"}
    from market_data.private import PrivateMarketData
    svc = PrivateMarketData(adapters={}, live=live)
    out = {}
    for s in SYMBOLS:
        try:
            r = await svc.reference_quote(owner, s)
            out[s] = {k: r.get(k) for k in ("bid", "ask", "price", "age_sec", "event_ts", "label")}
        except Exception as e:  # noqa: BLE001 — устаревшая/неверная котировка не подменяется, а показывается отказ
            out[s] = {"status": "unavailable", "reason": str(e)[:160]}
    return {"status": "ok", "quotes": out, "stream": _safe(live.status)}


def _sources(owner: int) -> list[dict]:
    with source_policy.owner_scope(owner):                    # разрешения «только для владельца» — в его режиме
        rows = source_policy.report()
    return [r for r in rows if r.get("source") in ("gemini", "chainlink", "uniswap_v3")]


def build(rt, owner: int, quotes_block: dict | None = None, tf: str = "1h") -> dict:
    if not source_policy.owner_scope_allowed(owner):
        raise PermissionError("панель доступна только владельцу")
    rights.require("owner_display")
    if tf not in TIMEFRAMES:
        raise ValueError("таймфрейм: 1h, 4h или 1d")
    agents = [a for a in rt.registry.all() if {"market_review", "trading_research"} & set(a["supported_workflows"])]
    return {
        "quotes": quotes_block or {"status": "not_running", "reason": "поток WebSocket Gemini не запущен"},
        "charts": _safe(lambda: _charts(rt, owner, tf)),
        "market_report": _safe(lambda: _latest_market(rt, owner)),
        "trading_report": _safe(lambda: _latest_trading(rt, owner)),
        "agents": [{k: a[k] for k in ("agent_id", "display_name", "department_name", "operational_status",
                                      "enabled")} for a in agents],
        "workflows": [w for w in rt.orch.workflows(owner_user_id=owner, is_owner=True, limit=30)
                      if w["kind"] in ("market_review", "trading_research")],
        "lab": _safe(_lab),
        "mt5": _safe(_mt5),
        "forward": _safe(lambda: _forward(owner)),
        "paper": _safe(lambda: _paper(owner)),
        "collector": _safe(_collector),
        "sources": _sources(owner),
        "rights": rights.matrix(),
        "costs": {"usd": 0.0, "note": "публичные данные без ключей; платных API, подписок и моделей нет"},
        "disclaimer": "Личная панель владельца. Данные Gemini — для личного использования (Market Data Agreement). "
                      "Это описание рынка и виртуального счёта, не прогноз и не рекомендация. Реальных сделок нет.",
    }
