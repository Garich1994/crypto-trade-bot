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


def _latest_market(rt, owner: int) -> dict | None:
    for w in rt.orch.workflows(owner_user_id=owner, is_owner=True, limit=100):
        if w["kind"] == "market_review" and w["status"] == "succeeded":
            rep = rt.orch.result(w["workflow_id"], "market_report") or {}
            return {"workflow_id": w["workflow_id"], "finished_ms": w.get("finished_ms"), "text": rep.get("text"),
                    "verdict": rep.get("validation_verdict"), "usable": rep.get("usable_symbols"),
                    "missing": rep.get("missing_data"), "risk": rt.orch.result(w["workflow_id"], "market_risk"),
                    "window": rep.get("data_window")}
    return None


def _charts(rt, owner: int) -> dict:
    desk = getattr(rt, "market", None)
    if desk is None or not Path(desk.store_path).exists():
        return {"status": "no_data", "reason": "личное хранилище свечей ещё не создано (запустите обзор рынка)"}
    out = {}
    with source_policy.owner_scope(owner):
        for s in SYMBOLS:
            rows = desk.store().query("gemini", "spot", s, "1h")[-CHART_BARS:]
            out[s] = [[c.open_time, c.open, c.high, c.low, c.close] for c in rows if c.closed]
    return {"status": "ok", "tf": "1h", "source": "Gemini spot (USD)", "series": out}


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
    st = Store(os.environ.get("BACKTEST_DB_PATH") or None)
    with st._db() as con:
        rows = [dict(r) for r in con.execute("SELECT hash, created, body FROM bt_protocols WHERE owner_user_id=? "
                                             "ORDER BY created DESC LIMIT 50", (int(owner),))]
    out = []
    for r in rows:
        b = json.loads(r["body"])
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


def build(rt, owner: int, quotes_block: dict | None = None) -> dict:
    if not source_policy.owner_scope_allowed(owner):
        raise PermissionError("панель доступна только владельцу")
    rights.require("owner_display")
    agents = [a for a in rt.registry.all() if "market_review" in a["supported_workflows"]]
    return {
        "quotes": quotes_block or {"status": "not_running", "reason": "поток WebSocket Gemini не запущен"},
        "charts": _safe(lambda: _charts(rt, owner)),
        "market_report": _safe(lambda: _latest_market(rt, owner)),
        "agents": [{k: a[k] for k in ("agent_id", "display_name", "department_name", "operational_status",
                                      "enabled")} for a in agents],
        "workflows": [w for w in rt.orch.workflows(owner_user_id=owner, is_owner=True, limit=30)
                      if w["kind"] == "market_review"],
        "lab": _safe(_lab),
        "forward": _safe(lambda: _forward(owner)),
        "paper": _safe(lambda: _paper(owner)),
        "collector": _safe(_collector),
        "sources": _sources(owner),
        "rights": rights.matrix(),
        "costs": {"usd": 0.0, "note": "публичные данные без ключей; платных API, подписок и моделей нет"},
        "disclaimer": "Личная панель владельца. Данные Gemini — для личного использования (Market Data Agreement). "
                      "Это описание рынка и виртуального счёта, не прогноз и не рекомендация. Реальных сделок нет.",
    }
