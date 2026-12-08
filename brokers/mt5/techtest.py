"""Расширенная техническая проверка исполнения на демо-счёте MT5 — перед включением экспериментальной торговли.

Проверяется МЕХАНИКА, не доходность (результат не учитывается в статистике стратегий, отдельный журнал tech_exec):
  1. open_with_stops    — заявка минимального объёма исполнена, у брокера позиция с теми же SL и TP;
  2. duplicate_blocked  — повтор того же решения не создаёт вторую позицию и не отправляет заявку;
  3. restart_recovery   — новый процесс (новый журнал на том же файле, новый движок) после сверки видит позицию;
  4. close_reconciled   — закрытие исполнено, позиции у брокера нет, в журнале сделки входа и выхода с комиссией,
                          намерение в состоянии closed;
  5. emergency_stop     — аварийная остановка закрывает свою позицию и запрещает новые заявки (отдельный файл
                          аварийной остановки этой проверки — рабочая остановка отдела не затрагивается);
  6. no_leftovers       — после проверки у счёта нет открытых позиций проверки.
Любая неудача останавливает проверку; открытые позиции проверки закрываются.
"""
from __future__ import annotations

import time
from pathlib import Path

from brokers.guards import GuardDenied
from brokers.mt5.demo_engine import MAGIC, Decision, DemoBlocked, DemoLimits, Ledger, MT5DemoEngine
from execution.killswitch import KillSwitch

ALLOWED = ("AUDUSD", "NZDUSD", "USDJPY", "USDCHF", "USDCAD")
STOP_POINTS, TAKE_POINTS = 300, 450                       # R:R 1.5 — минимальный утверждённый


class _Fail(Exception):
    pass


def _g(o, k, d=None):
    return o.get(k, d) if isinstance(o, dict) else getattr(o, k, d)


def run(client, data_dir: str | Path, *, symbol: str = "AUDUSD", env=None, limits: DemoLimits | None = None,
        clock=time.time) -> dict:
    if symbol not in ALLOWED:
        raise ValueError(f"символ проверки: один из {ALLOWED}")
    d = Path(data_dir)
    d.mkdir(parents=True, exist_ok=True)
    stamp = int(clock())
    m = client.mt5
    checks: list[dict] = []
    out = {"kind": "tech_execution", "not_profitability": True, "symbol": symbol, "ts": stamp, "checks": checks}

    def check(name: str, passed: bool, detail) -> None:
        checks.append({"check": name, "passed": bool(passed), "detail": detail})
        if not passed:
            raise _Fail(name)

    ledgers: list[Ledger] = []

    def engine(ks_name: str) -> MT5DemoEngine:
        ledgers.append(Ledger(d / "tech_exec.db", clock=clock))
        return MT5DemoEngine(client, ledgers[-1], KillSwitch(d / ks_name), env=env,
                             limits=limits or DemoLimits.owner(env))

    def ours():
        return [p for p in (m.positions_get(symbol=symbol) or ()) if _g(p, "magic") == MAGIC]

    def decision(n: int) -> Decision:
        info, tick = m.symbol_info(symbol), m.symbol_info_tick(symbol)
        pt, dg = float(_g(info, "point")), int(_g(info, "digits"))
        ask = float(_g(tick, "ask"))
        return Decision(f"tech_exec:{symbol}:{stamp}:{n}", symbol, "buy", float(_g(info, "volume_min")),
                        round(ask - STOP_POINTS * pt, dg), round(ask + TAKE_POINTS * pt, dg), "tech_exec",
                        "техническая проверка исполнения (не стратегия)")

    ks_name = f"tech_exec.killswitch-{stamp}.json"
    eng = engine(ks_name)
    opened_ids: list[str] = []
    try:
        # 1. открытие с SL/TP
        dec = decision(1)
        t0 = time.monotonic()
        r = eng.open(dec)
        out["latency_open_s"] = round(time.monotonic() - t0, 3)
        if r["status"] == "open":
            opened_ids.append(dec.decision_id)
        pos = next((p for p in ours() if _g(p, "comment") == dec.tag), None)
        info = m.symbol_info(symbol)
        tol = float(_g(info, "point")) / 2
        check("open_with_stops", r["status"] == "open" and pos is not None
              and abs(float(_g(pos, "sl")) - dec.sl) <= tol and abs(float(_g(pos, "tp")) - dec.tp) <= tol,
              {"status": r["status"], "requested": {"sl": dec.sl, "tp": dec.tp, "volume": dec.volume},
               "at_broker": {"sl": _g(pos, "sl"), "tp": _g(pos, "tp"), "volume": _g(pos, "volume"),
                             "price_open": _g(pos, "price_open")} if pos else None,
               "risk": (r.get("intent") or {}).get("risk")})
        # 2. защита от дубликатов
        n_before = len([p for p in ours() if _g(p, "comment") == dec.tag])
        r2 = eng.open(dec)
        n_after = len([p for p in ours() if _g(p, "comment") == dec.tag])
        check("duplicate_blocked", r2["status"] == "duplicate" and n_before == n_after == 1,
              {"status": r2["status"], "positions_with_tag": n_after})
        # 3. восстановление после перезапуска: новый журнал на том же файле, новый движок
        eng = engine(ks_name)
        rec = eng.reconcile()
        st = (eng.ledger.get(dec.decision_id) or {}).get("state")
        check("restart_recovery", st == "open" and any(_g(p, "comment") == dec.tag for p in ours()),
              {"state_after_restart": st, "reconcile": rec})
        # 4. закрытие и сверка результата
        t0 = time.monotonic()
        rc = eng.close(dec.decision_id, reason="техническая проверка: закрытие")
        out["latency_close_s"] = round(time.monotonic() - t0, 3)
        eng.reconcile()
        deals = [x for x in eng.ledger.deals() if x["tag"] == dec.tag]
        st = (eng.ledger.get(dec.decision_id) or {}).get("state")
        check("close_reconciled", rc["status"] == "closed" and st == "closed" and not any(
            _g(p, "comment") == dec.tag for p in ours()) and {x["entry"] for x in deals} >= {"in", "out"},
              {"status": rc["status"], "state": st, "deals": [{k: x[k] for k in ("entry", "price", "profit",
                                                                              "commission", "swap")} for x in deals],
               "net_usd": round(sum((x["profit"] or 0) + (x["commission"] or 0) + (x["swap"] or 0) + (x["fee"] or 0)
                                    for x in deals), 2)})
        opened_ids.remove(dec.decision_id)
        # 5. аварийная остановка
        dec2 = decision(2)
        r = eng.open(dec2)
        if r["status"] == "open":
            opened_ids.append(dec2.decision_id)
        es = eng.emergency_stop("техническая проверка аварийной остановки", close=True)
        try:
            eng.open(decision(3))
            blocked = None
        except DemoBlocked as e:
            blocked = e.code
        left = [p for p in ours() if _g(p, "comment") == dec2.tag]
        check("emergency_stop", r["status"] == "open" and es["closed"] == ["closed"] and not left
              and blocked == "KILL_SWITCH", {"opened": r["status"], "closed": es["closed"], "new_order": blocked})
        opened_ids.remove(dec2.decision_id)
        eng.reconcile()
        check("no_leftovers", not [i for i in eng.ledger.intents(("open", "pending", "unknown"))
                                   if i["decision_id"].startswith(f"tech_exec:{symbol}:{stamp}:")],
              {"open_test_positions": len(ours())})
        out["passed"] = True
    except (_Fail, DemoBlocked, GuardDenied) as e:
        out["passed"] = False
        out["failed_at"] = getattr(e, "code", None) or str(e)
        out["error"] = str(e)
        cleanup = engine(f"tech_exec.cleanup-{stamp}.json")
        for did in opened_ids:                                     # не оставлять позиции проверки
            try:
                cleanup.close(did, reason="техническая проверка: уборка после неудачи")
            except (DemoBlocked, GuardDenied):
                pass
    finally:
        for lg in ledgers:
            lg.close()
    return out
