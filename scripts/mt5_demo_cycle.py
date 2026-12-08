"""Торговый отдел MT5 в цикле — на компьютере с терминалом владельца (brokers/mt5/desk.py).

    C:/Users/apkar/cp-mt5-venv/Scripts/python.exe scripts/mt5_demo_cycle.py --once
    C:/Users/apkar/cp-mt5-venv/Scripts/python.exe scripts/mt5_demo_cycle.py --loop 60

По умолчанию — режим наблюдения (observe): решения и кандидаты пишутся в журнал, заявки НЕ отправляются.
Исполнение на демо-счёте включает только владелец одной командой:
    scripts/mt5_trading.py activate-experimental
(проверка счёта …986, подтверждение в терминале, расширенная техническая проверка). Ключи исполнения из файлов
окружения здесь не действуют — только решение владельца в журнале отдела. Реальных счетов и денег нет.

Журнал решений, допуски, ошибки, предложения — ~/cp-private/mt5/trading_desk.db; журнал исполнения и аварийная
остановка — ~/cp-private/brokers (вне git). Состояние шага — ~/cp-private/brokers/mt5_desk.json (без номера счёта).
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from brokers.mt5 import activation as A  # noqa: E402
from brokers.mt5 import desk as D  # noqa: E402
from brokers.mt5.client import MT5Client, MT5Unavailable  # noqa: E402
from brokers.mt5.demo_engine import DemoLimits, Ledger, MT5DemoEngine  # noqa: E402
from execution.killswitch import KillSwitch  # noqa: E402
from scripts.mt5_trading import paths  # noqa: E402
from strategy_lab.registry import Registry  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--once", action="store_true")
    g.add_argument("--loop", type=int, metavar="SEC", help="повторять каждые SEC секунд (≥ 30)")
    a = ap.parse_args()
    P = paths(os.environ)
    store = D.DeskStore(P["desk"])
    c = MT5Client()
    try:
        c.connect()
    except MT5Unavailable as e:
        print(f"[x] {e}")
        return 2
    while True:
        env = A.executor_env(store, dict(os.environ))          # решение владельца перечитывается на каждом шаге
        eng = MT5DemoEngine(c, Ledger(P["ledger"]), KillSwitch(P["ks"]), env=env, limits=DemoLimits.owner(env))
        desk = D.TradingDesk(c, eng, Registry(P["lab"]), store, env=env,
                             forward_stats=D.forward_stats_from(P["forward"]), status_path=P["status"])
        try:
            rep = desk.step()
            brief = {k: rep.get(k) for k in ("ts_utc", "mode", "idle_reason", "stopped")}
            brief.update(rep.get("director") or {}, errors=rep["errors"][:3])
            print(json.dumps(brief, ensure_ascii=False), flush=True)
        except MT5Unavailable as e:
            store.error(None, "terminal", f"терминал недоступен: {e}")
            print(f"[!] терминал недоступен: {e} — переподключение на следующем шаге", flush=True)
            try:
                eng.recover()
            except Exception as e2:  # noqa: BLE001
                print(f"[!] переподключение не удалось: {e2}", flush=True)
        finally:
            eng.ledger.close()
        if a.once:
            break
        time.sleep(max(30, a.loop))
    c.shutdown()
    return 0


if __name__ == "__main__":
    sys.exit(main())
