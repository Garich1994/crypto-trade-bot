"""ОТДЕЛЬНАЯ ограниченная техническая проверка исполнения на демо-счёте владельца — ТОЛЬКО после его решения.

НЕ ЗАПУСКАЕТСЯ автоматически и не является частью цикла. Цель — проверить механику (заявка, исполнение, задержка,
проскальзывание, частичное исполнение, SL/TP, закрытие, сверка), а НЕ доходность: результат пишется в
отдельный журнал `tech_exec` и в статистику стратегий не попадает.

Условия запуска (все одновременно):
  * флаг --i-have-owner-approval;
  * MT5_EXEC_TEST_APPROVED=<YYYY-MM-DD> — дата решения владельца, не старше 7 дней;
  * MT5_DEMO_ALLOWED_LOGIN совпадает с подключённым счётом, счёт — демо;
  * символ реального времени из списка, номинал минимального лота ≤ $1000 (лимит владельца);
  * все проверки демо-движка (kill switch, дневной убыток, свежесть котировки, риск) — без исключений.
Одна позиция минимального объёма открывается и сразу закрывается; итог — JSON в ~/cp-private/brokers/tech_exec/.

    C:/Users/apkar/cp-mt5-venv/Scripts/python.exe scripts/mt5_exec_test.py --i-have-owner-approval --symbol AUDUSD
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

ALLOWED = ("AUDUSD", "NZDUSD", "USDJPY", "USDCHF", "USDCAD")
PRIVATE = Path(os.path.expanduser("~")) / "cp-private" / "brokers"


def approval_ok(env, today: dt.date) -> str | None:
    v = (env.get("MT5_EXEC_TEST_APPROVED") or "").strip()
    try:
        d = dt.date.fromisoformat(v)
    except ValueError:
        return "нет MT5_EXEC_TEST_APPROVED=<дата решения владельца>"
    if not (0 <= (today - d).days <= 7):
        return "решение владельца старше 7 дней или в будущем"
    if not (env.get("MT5_DEMO_ALLOWED_LOGIN") or "").strip().isdigit():
        return "нет MT5_DEMO_ALLOWED_LOGIN"
    return None


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--i-have-owner-approval", action="store_true")
    ap.add_argument("--symbol", default="AUDUSD", choices=ALLOWED)
    a = ap.parse_args()
    if not a.i_have_owner_approval:
        print("Остановлено: нужен флаг --i-have-owner-approval (решение владельца).")
        return 2
    why = approval_ok(os.environ, dt.date.today())
    if why:
        print(f"Остановлено: {why}.")
        return 2
    from brokers.mt5.client import MT5Client
    from brokers.mt5.demo_engine import Decision, DemoLimits, Ledger, MT5DemoEngine
    from execution.killswitch import KillSwitch
    c = MT5Client()
    st = c.connect()
    acc = st.get("account") or {}
    if acc.get("mode") != "demo":
        print("Остановлено: счёт не демонстрационный.")
        return 3
    if str(acc.get("login_tail") or "") != os.environ["MT5_DEMO_ALLOWED_LOGIN"].strip()[-3:]:
        print("Остановлено: подключён не тот счёт, что указан в MT5_DEMO_ALLOWED_LOGIN.")
        return 3
    d_ = PRIVATE / "tech_exec"
    d_.mkdir(parents=True, exist_ok=True)
    eng = MT5DemoEngine(c, Ledger(d_ / "tech_exec.db"), KillSwitch(d_ / "tech_exec.killswitch.json"),
                        env=os.environ, limits=DemoLimits.owner(os.environ))
    info = c.mt5.symbol_info(a.symbol)
    tick = c.mt5.symbol_info_tick(a.symbol)
    vol = float(info.volume_min)
    if vol * float(info.trade_contract_size) * (1.0 if a.symbol.startswith("USD") else float(tick.ask)) > 1000:
        print("Остановлено: номинал минимального лота выше лимита владельца $1000.")
        return 4
    pt = float(info.point)
    did = f"tech_exec:{a.symbol}:{int(time.time())}"
    d = Decision(did, a.symbol, "buy", vol, round(tick.ask - 300 * pt, info.digits),
                 round(tick.ask + 450 * pt, info.digits), "tech_exec", "техническая проверка исполнения (не стратегия)")
    t0 = time.time()
    opened = eng.open(d)
    t1 = time.time()
    closed = eng.close(did, reason="техническая проверка: немедленное закрытие")
    t2 = time.time()
    rec = eng.reconcile()
    out = {"kind": "tech_execution", "not_profitability": True, "symbol": a.symbol, "volume": vol,
           "open": opened, "close": closed, "latency_open_s": round(t1 - t0, 3), "latency_close_s": round(t2 - t1, 3),
           "reconcile": rec, "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    p = PRIVATE / "tech_exec" / f"tech-exec-{int(t0)}.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(out, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    print(f"Готово; журнал {p}")
    c.shutdown()
    return 0


if __name__ == "__main__":
    sys.exit(main())
