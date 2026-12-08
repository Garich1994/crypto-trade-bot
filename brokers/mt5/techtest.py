"""Расширенная техническая проверка исполнения на демо-счёте MT5 — перед включением экспериментальной торговли.

Проверяется МЕХАНИКА, не доходность. Технические сделки учитываются отдельно (журнал tech_exec, своя метка
стратегии `tech_exec`) и в статистику стратегий не попадают.

Шаги (любая неудача — проверка НЕ пройдена, позиции проверки закрываются):
  0. preflight          — остатки прошлой проверки (аварийное завершение процесса): сверка с брокером; открытые
                          закрываются; если состояние какой-либо заявки неизвестно — проверка не начинается;
  1. open_with_stops    — заявка минимального объёма исполнена ПОЛНОСТЬЮ, ответ брокера получен, у брокера позиция
                          с теми же SL/TP и объёмом;
  2. duplicate_blocked  — повтор того же решения не создаёт вторую позицию и не отправляет заявку;
  3. restart_recovery   — новый процесс (новый журнал на том же файле, новый движок) после сверки видит позицию;
  4. close_reconciled   — закрытие исполнено (до 3 попыток), позиции нет, в журнале сделки входа и выхода,
                          намерение closed;
  5. emergency_stop     — аварийная остановка закрывает свою позицию и запрещает новые заявки (отдельный файл
                          остановки этой проверки — рабочая остановка отдела не затрагивается);
  6. no_leftovers       — у проверки нет открытых позиций и НЕТ заявок в неизвестном состоянии.

Неизвестное состояние заявки (потерян ответ брокера) никогда не считается успехом: даже если сверка затем нашла
позицию, проверка не пройдена (`LOST_REPLY`) — связь ненадёжна для автоматической торговли. Частичное
исполнение — не пройдена (`PARTIAL_FILL`). Невозможность закрыть — не пройдена (`CLOSE_FAILED`), позиция остаётся
у брокера со стопом и целью, её номер в отчёте; следующая проверка (или `techtest-cleanup`) закроет её первой.
"""
from __future__ import annotations

import time
from pathlib import Path

from brokers.guards import GuardDenied
from brokers.mt5.demo_engine import MAGIC, Decision, DemoBlocked, DemoLimits, Ledger, MT5DemoEngine
from execution.killswitch import KillSwitch

ALLOWED = ("AUDUSD", "NZDUSD", "USDJPY", "USDCHF", "USDCAD")
STOP_POINTS, TAKE_POINTS = 300, 450                       # R:R 1.5 — минимальный утверждённый
CLOSE_ATTEMPTS = 3
PREFIX = "tech_exec:"


class _Fail(Exception):
    def __init__(self, code: str, msg: str = ""):
        super().__init__(msg or code)
        self.code = code


def _g(o, k, d=None):
    return o.get(k, d) if isinstance(o, dict) else getattr(o, k, d)


class _Ctx:
    def __init__(self, client, d: Path, env, limits, clock, sleep):
        self.c, self.d, self.env, self.limits, self.clock, self.sleep = client, d, env, limits, clock, sleep
        self.ledgers: list[Ledger] = []

    def engine(self, ks_name: str) -> MT5DemoEngine:
        self.ledgers.append(Ledger(self.d / "tech_exec.db", clock=self.clock))
        return MT5DemoEngine(self.c, self.ledgers[-1], KillSwitch(self.d / ks_name), env=self.env,
                             limits=self.limits or DemoLimits.owner(self.env))

    def close_all(self):
        for lg in self.ledgers:
            lg.close()

    def close_with_retry(self, eng: MT5DemoEngine, did: str, reason: str) -> dict:
        last = None
        for i in range(CLOSE_ATTEMPTS):
            try:
                last = eng.close(did, reason=reason)
            except DemoBlocked as e:
                if e.code == "NOT_OPEN":                          # уже закрыта (сверка)
                    return {"status": "already_closed", "attempts": i + 1}
                last = {"status": f"blocked:{e.code}"}
            if last["status"] in ("closed", "already_closed"):
                return {**last, "attempts": i + 1}
            self.sleep(2.0)
            eng.reconcile()
        return {**(last or {}), "attempts": CLOSE_ATTEMPTS}


def cleanup(client, data_dir: str | Path, *, env=None, limits=None, clock=time.time, sleep=time.sleep) -> dict:
    """Остатки прошлых проверок (в т.ч. после аварийного завершения): сверка, закрытие открытых, отчёт о неизвестных."""
    ctx = _Ctx(client, Path(data_dir), env, limits, clock, sleep)
    Path(data_dir).mkdir(parents=True, exist_ok=True)
    try:
        eng = ctx.engine(f"tech_exec.cleanup-{int(clock())}.json")
        eng.reconcile()
        closed, failed = [], []
        for it in eng.ledger.intents(("open",)):
            r = ctx.close_with_retry(eng, it["decision_id"], "техническая проверка: уборка остатков")
            (closed if r["status"] in ("closed", "already_closed") else failed).append(it["decision_id"])
        eng.reconcile()
        unknown = [i["decision_id"] for i in eng.ledger.intents(("pending", "unknown"))]
        still_open = [i["decision_id"] for i in eng.ledger.intents(("open",))]
        return {"closed": closed, "close_failed": failed, "unknown": unknown, "still_open": still_open,
                "clean": not unknown and not still_open}
    finally:
        ctx.close_all()


def run(client, data_dir: str | Path, *, symbol: str = "AUDUSD", env=None, limits: DemoLimits | None = None,
        clock=time.time, sleep=time.sleep) -> dict:
    if symbol not in ALLOWED:
        raise ValueError(f"символ проверки: один из {ALLOWED}")
    d = Path(data_dir)
    d.mkdir(parents=True, exist_ok=True)
    stamp = int(clock())
    m = client.mt5
    checks: list[dict] = []
    out = {"kind": "tech_execution", "not_profitability": True, "accounted_separately": True, "symbol": symbol,
           "ts": stamp, "checks": checks}

    def check(name: str, passed: bool, detail, code: str | None = None) -> None:
        checks.append({"check": name, "passed": bool(passed), "detail": detail})
        if not passed:
            raise _Fail(code or name)

    def ours():
        return [p for p in (m.positions_get(symbol=symbol) or ()) if _g(p, "magic") == MAGIC]

    def decision(n: int) -> Decision:
        info, tick = m.symbol_info(symbol), m.symbol_info_tick(symbol)
        pt, dg = float(_g(info, "point")), int(_g(info, "digits"))
        ask = float(_g(tick, "ask"))
        return Decision(f"{PREFIX}{symbol}:{stamp}:{n}", symbol, "buy", float(_g(info, "volume_min")),
                        round(ask - STOP_POINTS * pt, dg), round(ask + TAKE_POINTS * pt, dg), "tech_exec",
                        "техническая проверка исполнения (не стратегия)")

    def open_known(eng: MT5DemoEngine, dec: Decision) -> dict:
        """Открытие; ответ брокера обязателен. Потерянный ответ → сверка → проверка НЕ пройдена в любом случае."""
        r = eng.open(dec)
        if r["status"] == "unknown":
            eng.reconcile()
            st = (eng.ledger.get(dec.decision_id) or {}).get("state")
            if st == "open":
                opened.append(dec.decision_id)
            check("broker_reply", False, {"state_after_reconcile": st,
                                          "note": "ответ брокера потерян; неизвестное состояние успехом не считается"},
                  code="LOST_REPLY" if st in ("open", "rejected", "closed") else "UNKNOWN_ORDER_STATE")
        if r["status"] == "open":
            opened.append(dec.decision_id)
        return r

    ctx = _Ctx(client, d, env, limits, clock, sleep)
    ks_name = f"tech_exec.killswitch-{stamp}.json"
    opened: list[str] = []
    try:
        # 0. остатки прошлой проверки (аварийное завершение процесса)
        pre = cleanup(client, d, env=env, limits=limits, clock=clock, sleep=sleep)
        check("preflight", pre["clean"], pre, code="PREVIOUS_RUN_NOT_CLEAN")
        eng = ctx.engine(ks_name)
        # 1. открытие с SL/TP, полное исполнение
        dec = decision(1)
        t0 = time.monotonic()
        r = open_known(eng, dec)
        out["latency_open_s"] = round(time.monotonic() - t0, 3)
        pos = next((p for p in ours() if _g(p, "comment") == dec.tag), None)
        info = m.symbol_info(symbol)
        tol = float(_g(info, "point")) / 2
        it = r.get("intent") or {}
        partial = bool(it.get("error") and "частичное" in str(it.get("error"))) or (
            pos is not None and abs(float(_g(pos, "volume")) - dec.volume) > 1e-9)
        detail = {"status": r["status"], "requested": {"sl": dec.sl, "tp": dec.tp, "volume": dec.volume},
                  "at_broker": {"sl": _g(pos, "sl"), "tp": _g(pos, "tp"), "volume": _g(pos, "volume"),
                                "ticket": _g(pos, "ticket")} if pos else None, "risk": it.get("risk")}
        if partial:
            check("open_with_stops", False, detail, code="PARTIAL_FILL")
        check("open_with_stops", r["status"] == "open" and pos is not None
              and abs(float(_g(pos, "sl")) - dec.sl) <= tol and abs(float(_g(pos, "tp")) - dec.tp) <= tol, detail)
        # 2. защита от дубликатов
        n_sent = len(getattr(m, "sent", []) or [])
        r2 = eng.open(dec)
        n_after = len([p for p in ours() if _g(p, "comment") == dec.tag])
        check("duplicate_blocked", r2["status"] == "duplicate" and n_after == 1
              and len(getattr(m, "sent", []) or []) == n_sent, {"status": r2["status"], "positions_with_tag": n_after})
        # 3. восстановление после перезапуска: новый журнал на том же файле, новый движок
        eng = ctx.engine(ks_name)
        rec = eng.reconcile()
        st = (eng.ledger.get(dec.decision_id) or {}).get("state")
        check("restart_recovery", st == "open" and any(_g(p, "comment") == dec.tag for p in ours()),
              {"state_after_restart": st, "reconcile": rec})
        # 4. закрытие (с повторами) и сверка результата
        t0 = time.monotonic()
        rc = ctx.close_with_retry(eng, dec.decision_id, "техническая проверка: закрытие")
        out["latency_close_s"] = round(time.monotonic() - t0, 3)
        eng.reconcile()
        deals = [x for x in eng.ledger.deals() if x["tag"] == dec.tag]
        st = (eng.ledger.get(dec.decision_id) or {}).get("state")
        closed_ok = rc["status"] in ("closed", "already_closed") and st == "closed" and not any(
            _g(p, "comment") == dec.tag for p in ours())
        check("close_reconciled", closed_ok and {x["entry"] for x in deals} >= {"in", "out"},
              {"status": rc["status"], "attempts": rc.get("attempts"), "state": st,
               "deals": [{k: x[k] for k in ("entry", "profit", "commission", "swap")} for x in deals],
               "net_usd": round(sum((x["profit"] or 0) + (x["commission"] or 0) + (x["swap"] or 0) + (x["fee"] or 0)
                                    for x in deals), 2)},
              code=None if closed_ok else "CLOSE_FAILED")
        opened.remove(dec.decision_id)
        # 5. аварийная остановка
        dec2 = decision(2)
        r = open_known(eng, dec2)
        es = eng.emergency_stop("техническая проверка аварийной остановки", close=True)
        try:
            eng.open(decision(3))
            blocked = None
        except DemoBlocked as e:
            blocked = e.code
        eng.reconcile()
        left = [p for p in ours() if _g(p, "comment") == dec2.tag]
        check("emergency_stop", r["status"] == "open" and es["closed"] == ["closed"] and not left
              and blocked == "KILL_SWITCH", {"opened": r["status"], "closed": es["closed"], "new_order": blocked},
              code=None if not left else "CLOSE_FAILED")
        opened.remove(dec2.decision_id)
        # 6. ничего не осталось, неизвестных состояний нет
        mine = [i for i in eng.ledger.intents() if i["decision_id"].startswith(f"{PREFIX}{symbol}:{stamp}:")]
        bad = [(i["decision_id"], i["state"]) for i in mine if i["state"] not in ("closed", "rejected")]
        check("no_leftovers", not bad and not [p for p in ours() if _g(p, "comment", "").startswith("cp:")
                                              and any(_g(p, "comment") == i["tag"] for i in mine)],
              {"non_final_states": bad}, code="UNKNOWN_ORDER_STATE" if bad else None)
        out["passed"] = True
    except (_Fail, DemoBlocked, GuardDenied) as e:
        out["passed"] = False
        out["failed_at"] = getattr(e, "code", None) or str(e)
        out["error"] = str(e)
        try:
            cl = cleanup(client, d, env=env, limits=limits, clock=clock, sleep=sleep)
        except (DemoBlocked, GuardDenied) as e2:
            cl = {"clean": False, "error": str(e2)}
        out["cleanup"] = cl
        if not cl.get("clean"):
            out["leftovers_note"] = ("позиции/заявки проверки остались: у позиций стоят SL и TP у брокера; закройте в "
                                     "терминале или выполните `mt5_trading.py techtest-cleanup`")
    finally:
        ctx.close_all()
    return out
