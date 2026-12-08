"""Цикл учебной торговли MT5 Demo на компьютере с терминалом владельца.

    C:/Users/apkar/cp-mt5-venv/Scripts/python.exe scripts/mt5_demo_cycle.py --once
    C:/Users/apkar/cp-mt5-venv/Scripts/python.exe scripts/mt5_demo_cycle.py --loop 300

По умолчанию — режим наблюдения (observe): кандидаты записываются, заявки НЕ отправляются.
Исполнение на демо-счёте включает только владелец, тремя строками в файле ~/cp-private/mt5_demo.env:
    MT5_DEMO_EXECUTION=1
    MT5_DEMO_ALLOWED_LOGIN=<номер ВАШЕГО демо-счёта>
    MT5_DEMO_AUTOCYCLE=1
и кнопкой «Алготорговля» в терминале. Сделки возможны только по стратегиям, которым владелец выдал право paper
в Strategy Lab после подтверждения на истории MT5. Реальных счетов и реальных денег нет.

Журнал, аварийная остановка и состояние — в ~/cp-private/brokers (вне git).
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from brokers.mt5.client import MT5Client, MT5Unavailable  # noqa: E402
from brokers.mt5.cycle import DemoCycle, mode  # noqa: E402
from brokers.mt5.demo_engine import DemoLimits, Ledger, MT5DemoEngine  # noqa: E402
from execution.killswitch import KillSwitch  # noqa: E402
from strategy_lab.registry import Registry  # noqa: E402

PRIVATE = Path.home() / "cp-private"


def owner_env() -> dict:
    """Окружение + файл владельца ~/cp-private/mt5_demo.env (пароля там нет и быть не должно)."""
    env = dict(os.environ)
    f = PRIVATE / "mt5_demo.env"
    if f.exists():
        for line in f.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                if "PASSWORD" in k.upper():
                    raise SystemExit("[x] пароль в файле не нужен и не допускается — удалите строку")
                env[k.strip()] = v.strip()
    return env


def main() -> int:
    ap = argparse.ArgumentParser()
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--once", action="store_true")
    g.add_argument("--loop", type=int, metavar="SEC", help="повторять каждые SEC секунд (≥ 60)")
    ap.add_argument("--tf", default="1h")
    a = ap.parse_args()
    env = owner_env()
    data = Path(env.get("BROKERS_DATA_DIR") or PRIVATE / "brokers")
    c = MT5Client()
    try:
        c.connect()
    except MT5Unavailable as e:
        print(f"[x] {e}")
        return 2
    eng = MT5DemoEngine(c, Ledger(data / "mt5_demo.db"), KillSwitch(data / "mt5_demo.killswitch.json"), env=env,
                        limits=DemoLimits.owner(env))
    lab = Path(env.get("MT5_LAB_DB_PATH") or PRIVATE / "mt5" / "strategy_lab_mt5.db")   # исследования на данных MT5
    cyc = DemoCycle(c, eng, Registry(lab), env=env, tf=a.tf,
                    status_path=data / "mt5_demo_cycle.json")
    print(f"Режим: {mode(env)}; лимиты: номинал ≤ {eng.limits.max_position_usd:.0f} USD, дневной убыток ≤ "
          f"{eng.limits.max_daily_loss_usd:.0f} USD, позиций ≤ {eng.limits.max_open_positions}, котировка ≤ "
          f"{eng.limits.max_data_age_s:.0f} с")
    while True:
        try:
            rep = cyc.step()
            brief = {k: rep.get(k) for k in ("ts_utc", "mode", "idle_reason", "stopped")}
            brief.update(admitted=len(rep["admitted"]), candidates=len(rep["candidates"]),
                         actions=len(rep["actions"]), blocked=len(rep["blocked"]), errors=rep["errors"][:3])
            print(json.dumps(brief, ensure_ascii=False))
        except MT5Unavailable as e:
            print(f"[!] терминал недоступен: {e} — переподключение на следующем шаге")
            try:
                eng.recover()
            except Exception as e2:  # noqa: BLE001
                print(f"[!] переподключение не удалось: {e2}")
        if a.once:
            break
        time.sleep(max(60, a.loop))
    c.shutdown()
    return 0


if __name__ == "__main__":
    sys.exit(main())
