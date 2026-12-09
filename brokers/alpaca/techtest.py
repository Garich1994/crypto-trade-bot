"""Техническая проверка исполнения на Alpaca Paper — перед включением экспериментов. Проверяется МЕХАНИКА, не доходность.

Шаги (любая неудача — проверка НЕ пройдена, позиции проверки закрываются):
  0. preflight          — рынок США открыт; счёт paper активен; по символу нет чужой позиции и открытых заявок
  1. open_with_stops    — заявка bracket (1 акция, R:R 2) исполнена, у брокера есть стоп и тейк
  2. duplicate_blocked  — повтор того же решения не создаёт вторую заявку
  3. restart_recovery   — новый движок на том же журнале после сверки видит позицию
  4. close_reconciled   — закрытие исполнено, позиции у брокера нет, в журнале вход и выход
  5. emergency_stop     — аварийная остановка закрывает позицию и запрещает новые заявки (отдельный файл остановки)
  6. no_leftovers       — нет открытых позиций и заявок по символу

Те же лимиты владельца, что и у рабочего контура (PaperLimits.owner): позиция ≤ 1000 USD, дневной убыток ≤ 100 USD,
котировка ≤ 60 с, R:R ≥ 1.5. Технические сделки идут в отдельный журнал и в результаты стратегий не входят.
"""
from __future__ import annotations

import time
from pathlib import Path

from brokers.alpaca.data import AlpacaData
from brokers.alpaca.http import AlpacaHTTP, AlpacaHTTPError
from brokers.alpaca.paper import AlpacaPaperEngine, PaperBlocked, PaperDecision, PaperLedger, PaperLimits
from brokers.guards import GuardDenied
from execution.killswitch import KillSwitch

ALLOWED = ("SPY", "QQQ", "DIA")                      # ликвидные ETF: 1 акция ≤ 1000 USD, узкий спред IEX
PREFIX = "tech_exec:"
SL_PCT, TP_PCT = 0.005, 0.010                        # R:R = 2


class _Fail(Exception):
    def __init__(self, code: str, msg: str = ""):
        super().__init__(msg or code)
        self.code = code


def run(http: AlpacaHTTP, d: Path, *, symbol: str = "SPY", env: dict, clock=time.time, sleep=time.sleep,
        base: str = "https://paper-api.alpaca.markets") -> dict:
    if symbol not in ALLOWED:
        raise ValueError(f"символ проверки — один из {ALLOWED}")
    d.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime(clock()))
    out: dict = {"contour": "alpaca_paper_techtest", "symbol": symbol, "stamp": stamp, "checks": [], "passed": False,
                 "real_money": False}
    data = AlpacaData(http, clock=clock)
    limits = PaperLimits.owner(env)
    ledger_path = d / "tech_exec.db"
    ks_path = d / f"tech_exec.killswitch-{stamp}.json"
    opened: list[str] = []

    def check(name: str, ok: bool, detail=None, code: str | None = None):
        out["checks"].append({"name": name, "ok": bool(ok), "detail": detail})
        if not ok:
            raise _Fail(code or name.upper(), name)

    def engine() -> AlpacaPaperEngine:
        return AlpacaPaperEngine(http, PaperLedger(ledger_path, clock=clock), KillSwitch(ks_path), data=data, env=env,
                                 limits=limits, base_url=base)

    def broker(path: str, **params):
        return http.call("GET", f"{base}{path}", params=params or None)

    def left() -> dict:
        pos = [p for p in (broker("/v2/positions") or []) if p.get("symbol") == symbol]
        orders = [o for o in (broker("/v2/orders", status="open", symbols=symbol, nested="true") or [])]
        return {"positions": len(pos), "open_orders": len(orders)}

    def wait_state(eng: AlpacaPaperEngine, did: str, want: str, tries: int = 20) -> str:
        st = (eng.ledger.get(did) or {}).get("state")
        for _ in range(tries):
            if st == want:
                break
            sleep(1.0)
            eng.reconcile()
            st = (eng.ledger.get(did) or {}).get("state")
        return st

    def decision(n: int) -> PaperDecision:
        q = data.latest_quotes([symbol]).get(symbol)
        if not q or not q.ask:
            raise _Fail("NO_QUOTE", "нет котировки IEX")
        px = q.ask
        return PaperDecision(f"{PREFIX}{symbol}:{stamp}:{n}", symbol, "buy", 1, round(px * (1 - SL_PCT), 2),
                             round(px * (1 + TP_PCT), 2), "tech_exec", "техническая проверка исполнения (не стратегия)")

    try:
        # 0. preflight
        clk = broker("/v2/clock")
        acc = broker("/v2/account")
        pre = left()
        check("preflight", bool(clk.get("is_open")) and acc.get("status") == "ACTIVE"
              and not acc.get("trading_blocked") and pre == {"positions": 0, "open_orders": 0},
              {"market_open": bool(clk.get("is_open")), "account_status": acc.get("status"), **pre},
              code="MARKET_CLOSED" if not clk.get("is_open") else "PREFLIGHT")
        eng = engine()
        eng.recover()
        # 1. открытие с брекетом
        dec = decision(1)
        t0 = time.monotonic()
        r = eng.open(dec)
        opened.append(dec.decision_id)
        st = wait_state(eng, dec.decision_id, "open")
        out["latency_open_s"] = round(time.monotonic() - t0, 3)
        it = eng.ledger.get(dec.decision_id)
        full = eng._order_full(base, it["order_id"]) if it and it.get("order_id") else {}
        kinds = sorted((leg.get("type") for leg in full.get("legs") or []))
        check("open_with_stops", st == "open" and kinds == ["limit", "stop"] and it["entry_price"],
              {"status": r["status"], "state": st, "legs": kinds, "entry": it and it["entry_price"],
               "risk": it and it["risk"]})
        # 2. дубликат
        r2 = eng.open(dec)
        check("duplicate_blocked", r2["status"] == "duplicate", {"status": r2["status"]})
        # 3. перезапуск
        eng = engine()
        rec = eng.recover()
        st = (eng.ledger.get(dec.decision_id) or {}).get("state")
        check("restart_recovery", st == "open", {"state_after_restart": st, "foreign_positions": rec.get("foreign_positions")})
        # 4. закрытие
        t0 = time.monotonic()
        eng.close(dec.decision_id, reason="техническая проверка: закрытие")
        st = wait_state(eng, dec.decision_id, "closed")
        out["latency_close_s"] = round(time.monotonic() - t0, 3)
        it = eng.ledger.get(dec.decision_id)
        fills = [f for f in eng.ledger.fills() if f["decision_id"] == dec.decision_id]
        no_pos = left()["positions"] == 0
        pnl = round((it["exit_price"] - it["entry_price"]) * it["qty"], 4) if st == "closed" else None
        check("close_reconciled", st == "closed" and no_pos and {f["leg"] for f in fills} >= {"entry", "exit"},
              {"state": st, "fills": [f["leg"] for f in fills], "gross_pnl_usd": pnl,
               "fees_usd": 0.0, "note": "Alpaca Paper не моделирует комиссии и проскальзывание"}, code="CLOSE_FAILED")
        opened.remove(dec.decision_id)
        # 5. аварийная остановка
        dec2 = decision(2)
        eng.open(dec2)
        opened.append(dec2.decision_id)
        wait_state(eng, dec2.decision_id, "open")
        es = eng.emergency_stop("техническая проверка аварийной остановки", close=True)
        st = wait_state(eng, dec2.decision_id, "closed")
        try:
            eng.open(decision(3))
            blocked = None
        except PaperBlocked as e:
            blocked = e.code
        check("emergency_stop", st == "closed" and blocked == "KILL_SWITCH",
              {"closed": es["closed"], "state": st, "new_order": blocked}, code="CLOSE_FAILED" if st != "closed" else None)
        opened.remove(dec2.decision_id)
        # 6. ничего не осталось
        lf = left()
        bad = [(i["decision_id"], i["state"]) for i in eng.ledger.intents()
               if i["decision_id"].startswith(f"{PREFIX}{symbol}:{stamp}:") and i["state"] not in ("closed", "rejected")]
        check("no_leftovers", lf == {"positions": 0, "open_orders": 0} and not bad, {**lf, "non_final_states": bad},
              code="LEFTOVERS")
        out["passed"] = True
    except (_Fail, PaperBlocked, GuardDenied, AlpacaHTTPError) as e:
        out["failed_at"] = getattr(e, "code", None) or type(e).__name__
        out["error"] = str(e)[:200]
        cleanup: dict = {}
        try:
            eng = engine()
            eng.ks.engage("техническая проверка не пройдена — очистка", by="alpaca_paper_techtest")
            for did in list(opened):
                try:
                    eng.close(did, reason="очистка после сбоя проверки")
                except (PaperBlocked, GuardDenied, AlpacaHTTPError):
                    pass
            for _ in range(10):
                eng.reconcile()
                if not eng.ledger.intents(("pending", "submitted", "open", "unknown", "closing_unknown")):
                    break
                sleep(1.0)
            cleanup = left()
        except Exception as e2:  # noqa: BLE001 — очистка не должна скрывать исходную причину
            cleanup = {"error": type(e2).__name__}
        out["cleanup"] = cleanup
        if cleanup.get("positions") or cleanup.get("open_orders") or cleanup.get("error"):
            out["leftovers_note"] = ("позиции/заявки проверки могли остаться: у позиций стоят стоп и тейк у брокера; "
                                     "закройте их на панели Alpaca Paper")
    return out
