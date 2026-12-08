"""Торговый отдел MT5 — команды владельца (на компьютере с терминалом MetaTrader 5).

    C:/Users/apkar/cp-mt5-venv/Scripts/python.exe scripts/mt5_trading.py status
    C:/Users/apkar/cp-mt5-venv/Scripts/python.exe scripts/mt5_trading.py activate-experimental
    C:/Users/apkar/cp-mt5-venv/Scripts/python.exe scripts/mt5_trading.py deactivate
    C:/Users/apkar/cp-mt5-venv/Scripts/python.exe scripts/mt5_trading.py stop
    C:/Users/apkar/cp-mt5-venv/Scripts/python.exe scripts/mt5_trading.py release-stop

status                 — счёт (только окончание номера), режим, допуски, кандидаты по режимам с причинами, последний шаг.
activate-experimental  — ЕДИНСТВЕННЫЙ способ включить экспериментальную демо-торговлю: проверка счёта (…986,
                         MetaQuotes-Demo, демо), ваше подтверждение в терминале, расширенная техническая проверка
                         (открытие с SL/TP, защита от дубликатов, восстановление после перезапуска, закрытие и сверка,
                         аварийная остановка), затем допуски и включение. Лимиты не меняются.
deactivate             — вернуть режим наблюдения (заявки больше не отправляются; открытые позиции остаются со SL/TP).
stop                   — аварийная остановка: новые заявки запрещены, позиции отдела закрываются.
release-stop           — снять аварийную остановку (только владелец, с подтверждением).

Пароль здесь не нужен и не запрашивается: терминал уже вошёл в счёт.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from brokers.mt5 import activation as A  # noqa: E402
from brokers.mt5 import desk as D  # noqa: E402
from execution.killswitch import KillSwitch  # noqa: E402
from strategy_lab.registry import Registry  # noqa: E402

PRIVATE = Path.home() / "cp-private"


def paths(env) -> dict:
    data = Path(env.get("BROKERS_DATA_DIR") or PRIVATE / "brokers")
    return {"data": data, "ledger": data / "mt5_demo.db", "ks": data / "mt5_demo.killswitch.json",
            "status": data / "mt5_desk.json", "desk": PRIVATE / "mt5" / "trading_desk.db",
            "lab": Path(env.get("MT5_LAB_DB_PATH") or PRIVATE / "mt5" / "strategy_lab_mt5.db"),
            "forward": PRIVATE / "mt5" / "forward.db"}


def show_candidates(cands) -> None:
    for c in cands:
        e = c["evidence"]["oos"] or {}
        print(f"  {c['strategy']} {c['tf']} [{c['status']}] OOS: ожидание {e.get('expectancy_r')} R, "
              f"PF {e.get('profit_factor')}, сделок {e.get('trades')}")
        for m in D.MODES:
            print(f"    {m}: " + ("проходит" if c["eligible"][m] else "нет — " + "; ".join(c["why_not"][m][:3])))


def connect():
    from brokers.mt5.client import MT5Client, MT5Unavailable
    c = MT5Client()
    try:
        c.connect()
    except MT5Unavailable as e:
        raise SystemExit(f"[x] терминал недоступен: {e}")
    return c


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=("status", "activate-experimental", "deactivate", "stop", "release-stop"))
    ap.add_argument("--symbol", default="AUDUSD", choices=("AUDUSD", "NZDUSD", "USDJPY", "USDCHF", "USDCAD"),
                    help="символ технической проверки (номинал минимального лота ≤ $1000)")
    a = ap.parse_args()
    env = dict(os.environ)
    P = paths(env)
    store = D.DeskStore(P["desk"])
    ks = KillSwitch(P["ks"])
    reg = Registry(P["lab"])
    fwd = D.forward_stats_from(P["forward"])

    if a.cmd == "status":
        print(f"Исполнение: {store.setting('execution', 'off')}; аварийная остановка: "
              f"{'ВКЛЮЧЕНА — ' + str(ks.state().get('reason')) if ks.engaged else 'нет'}")
        print("Допуски владельца:")
        for x in store.admissions():
            print(f"  {x['mode']}: {x['strategy']} {x['tf']} {', '.join(x['symbols'])} (с {x['granted_at']})")
        print("Гипотезы исследования MT5 по режимам:")
        show_candidates([c for c in D.candidates(reg, forward_stats=fwd) if c["status"] != "insufficient_is"])
        if P["status"].exists():
            last = json.loads(P["status"].read_text(encoding="utf-8"))
            print("Последний шаг отдела:", json.dumps(last.get("director"), ensure_ascii=False))
        return 0

    if a.cmd == "deactivate":
        A.deactivate(store)
        print("Режим наблюдения: заявки больше не отправляются. Открытые позиции остаются со своими SL/TP; "
              "закрыть их немедленно — команда stop.")
        return 0

    if a.cmd == "release-stop":
        if input("Снять аварийную остановку торгового отдела? Введите ДА: ").strip().upper() != "ДА":
            print("Отменено.")
            return 1
        ks.release(by="owner")
        print("Аварийная остановка снята. Режим исполнения не изменён (см. status).")
        return 0

    c = connect()
    if a.cmd == "stop":
        from brokers.mt5.demo_engine import DemoLimits, Ledger, MT5DemoEngine
        e_env = A.executor_env(store, env)
        eng = MT5DemoEngine(c, Ledger(P["ledger"]), ks, env=e_env, limits=DemoLimits.owner(e_env))
        A.deactivate(store)
        r = eng.emergency_stop("команда владельца stop", close=True)
        print(f"Аварийная остановка включена; закрыто позиций: {r['closed']} {r.get('note') or ''}")
        c.shutdown()
        return 0

    # activate-experimental
    acc = A.account_check(c)
    print(f"Счёт: …{acc['tail']} | {acc['server']} | {acc['mode']} | {acc['currency']}")
    if not acc["ok"]:
        print("[x] Включение невозможно: " + "; ".join(acc["problems"]))
        return 3
    cands = [x for x in D.candidates(reg, forward_stats=fwd) if x["eligible"]["experimental"]]
    print("Будут допущены к ЭКСПЕРИМЕНТУ (это не доказанная прибыльность):")
    show_candidates(cands)
    print(f"Сначала — техническая проверка: на {a.symbol} откроются и закроются 2 позиции минимального объёма "
          "(издержки — спред и комиссия демо-счёта). Лимиты владельца не меняются.")
    tail = input("Введите последние 3 цифры номера демо-счёта: ")
    word = input("Включить экспериментальную демо-торговлю? Введите ДА: ")
    try:
        out = A.activate_experimental(c, store, reg, P["data"], typed_tail=tail, typed_word=word, env=env,
                                      killswitch=ks, symbol=a.symbol, forward_stats=fwd)
    except A.ActivationRefused as e:
        print(f"[x] Не включено: {e}")
        return 4
    finally:
        c.shutdown()
    for ch in out["techtest"]["checks"]:
        print(f"  {'OK ' if ch['passed'] else 'НЕТ'} {ch['check']}")
    if not out["activated"]:
        print(f"[x] Техническая проверка не пройдена ({out['techtest'].get('failed_at')}) — ничего не включено. "
              f"Отчёт: {out['report_path']}")
        return 5
    print(f"Включено. Допущено гипотез: {len(out['admitted'])}. Отчёт: {out['report_path']}")
    print("Отдел работает в цикле: scripts/mt5_demo_cycle.py --loop 60 (или задача планировщика Windows).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
