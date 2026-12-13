"""Сводка MT5 для панели владельца и 3D: статусы, причины, метрики — без цен, котировок и номера счёта.

Источник — личные файлы на ПК владельца (~/cp-private/mt5): последний отчёт исследования, состояние
демо-цикла и проспективного журнала. Экспорт пишет `research_summary.json`; сервер читает его только на
чтение (MT5_RESEARCH_SUMMARY). Нет файла — «не подключено», а не ноль.
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
CONTRACT = "cp-mt5-research/1"
_FORBIDDEN_KEYS = {"login", "password", "bid", "ask", "price", "entry_px", "exit_px", "stop", "target", "open",
                   "high", "low", "close", "buy_and_hold_by_symbol", "sl", "tp", "allowed_login",
                   # счёт, сервер и тикеты брокера владельцу на сервере не нужны (позиция — по своей метке)
                   "account", "server", "login_tail", "ticket", "deal_ticket", "position_ticket", "order_ticket"}


def _scrub(x):
    if isinstance(x, dict):
        return {k: _scrub(v) for k, v in x.items() if k not in _FORBIDDEN_KEYS}
    if isinstance(x, list):
        return [_scrub(v) for v in x]
    return x


def build(report: dict | None, cycle: dict | None = None, forward: list[dict] | None = None,
          connection: dict | None = None, desk: dict | None = None, shadow: dict | None = None,
          agents_activity: dict | None = None, alpaca: dict | None = None) -> dict:
    """Контуры не смешиваются: исследование (results, trials … — исторические тесты), внешняя демо-торговля MT5
    (desk, desk.trades), MT5 Shadow (shadow — виртуальные позиции), Alpaca Paper и Alpaca Shadow (alpaca.paper,
    alpaca.shadow). Новые разделы только добавлены: прежний сервер их не читает."""
    res = (report or {}).get("results") or []
    rows = []
    for r in res:
        o, w, i = r.get("oos") or {}, r.get("walk_forward") or {}, r.get("in_sample") or {}
        reasons = r.get("reasons") or [x["detail"] for x in (r.get("skeptic") or []) if x["severity"] == "block"] \
            or ([r["reason"]] if r.get("reason") else [])
        rows.append({
            "family": r.get("family"), "type": r.get("label"), "tf": r.get("tf"), "status": r.get("status"),
            "hypothesis_id": r.get("hypothesis_id"), "study_id": r.get("study_id"),
            "params": r.get("selected_params"), "param_stability": r.get("param_stability"),
            "in_sample": {k: i.get(k) for k in ("trades", "expectancy_r", "profit_factor")},
            "walk_forward": {k: w.get(k) for k in ("trades", "expectancy_r", "profit_factor")},
            "oos": {k: o.get(k) for k in ("trades", "expectancy_r", "win_rate", "profit_factor", "ci_expectancy",
                                          "p_value")},
            "p_holm": r.get("p_holm"), "reasons": reasons,
            "warnings": [x["detail"] for x in (r.get("skeptic") or []) if x["severity"] == "warn"],
            "profiles": {k: {m: v.get(m) for m in ("label", "trades", "offered", "net_profit", "roi", "win_rate",
                                                   "profit_factor", "sharpe", "sortino", "max_drawdown_pct",
                                                   "expectancy_usd", "skipped")}
                         for k, v in (r.get("profiles") or {}).items()},
        })
    by: dict[str, int] = {}
    for r in rows:
        by[r["status"]] = by.get(r["status"], 0) + 1
    return _scrub({
        "contract": CONTRACT, "generated_at": (report or {}).get("generated_at"),
        "source": (report or {}).get("source"), "code_hash": (report or {}).get("code_hash"),
        "scratch": (report or {}).get("scratch"),
        # учёт всех испытаний (поправка на множественные проверки) и уже исследованные «семейство×ТФ» — без цен
        "methodology": (report or {}).get("methodology"),
        "trials": (report or {}).get("trials"),
        "skipped_known": [{k: x.get(k) for k in ("key", "prior", "last")} for x in (report or {}).get("skipped_known") or []],
        "connection": connection or {"status": "unknown"},
        "studies": len(rows), "by_status": by, "confirmed": [r for r in rows if r["status"] == "confirmed_oos"],
        "results": rows, "journal": (report or {}).get("journal") or [],
        "datasets": (report or {}).get("datasets"),
        "demo_cycle": {k: (cycle or {}).get(k) for k in ("mode", "status", "ts", "admitted", "decisions", "reason")}
        if cycle else {"status": "not_running"},
        "forward": forward or [],
        "desk": desk or {"status": "not_running"},
        "shadow": shadow or {"status": "not_connected"},
        "agents_activity": agents_activity or {"status": "not_connected"},
        "alpaca": alpaca or {"status": "not_connected"},
        "agents_note": (report or {}).get("agents_note"),
        "note": "Исследование на исторических котировках демо-сервера MetaQuotes; не прогноз и не рекомендация. "
                "Внешних демо-ордеров нет; реальная торговля заблокирована.",
    })


def counts_3d(s: dict | None) -> dict:
    """Только счётчики и состояния для 3D (контракт cp-3d-finance): без названий инструментов и метрик.
    Поля, которых нет в сводке, остаются None (клиент показывает «нет данных»), а не превращаются в ноль."""
    if not s:
        return {"status": "not_connected"}
    desk = s.get("desk") or {}
    perf = desk.get("performance") or {}
    adm = desk.get("admissions")
    emp = desk.get("employees")
    props = desk.get("proposals")
    ks = desk.get("kill_switch") or {}
    sent = desk.get("orders_sent_total")
    return {"status": "ok", "studies": s.get("studies"), "by_status": s.get("by_status") or {},
            "confirmed": len(s["confirmed"]) if isinstance(s.get("confirmed"), list) else None,
            "forward_observing": len(s["forward"]) if isinstance(s.get("forward"), list) else None,
            "external_orders": int(sent) if isinstance(sent, (int, float)) else None,
            # свежесть сводки и подключение терминала на ПК — чтобы «данные устарели» не выглядели как «работает»
            "age_s": s.get("file_age_s"), "exported_at": s.get("exported_at"),
            "connection": (s.get("connection") or {}).get("status") or "unknown",
            "desk": {"mode": desk.get("mode") or "not_running",
                     "execution_setting": desk.get("execution_setting"),
                     "kill_switch_engaged": bool(ks.get("engaged")) if desk.get("kill_switch") is not None else None,
                     "stopped": desk.get("stopped"),
                     "admitted": {m: sum(1 for a in adm if a.get("mode") == m) for m in ("experimental", "validated")}
                     if isinstance(adm, list) else None,
                     "trades": {m: (perf.get(m) or {}).get("trades") for m in ("experimental", "validated")},
                     "expectancy_r": {m: (perf.get(m) or {}).get("expectancy_r") for m in ("experimental",
                                                                                           "validated")},
                     "employees_active": sum(1 for e in emp if e.get("decisions")) if isinstance(emp, list) else None,
                     "open_proposals": sum(1 for p in props if p.get("status") == "proposed")
                     if isinstance(props, list) else None}}


def path(env=None) -> Path:
    e = env if env is not None else os.environ
    return Path(e.get("MT5_RESEARCH_SUMMARY") or ROOT / "data" / "mt5" / "research_summary.json")


def load(env=None) -> dict | None:
    p = path(env)
    if not p.exists():
        return None
    s = json.loads(p.read_text(encoding="utf-8"))
    s["file_age_s"] = round(time.time() - p.stat().st_mtime)
    return s
