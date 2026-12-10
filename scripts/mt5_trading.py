"""Торговый отдел MT5 — команды владельца (на компьютере с терминалом MetaTrader 5).

    C:/Users/apkar/cp-mt5-venv/Scripts/python.exe scripts/mt5_trading.py status
    C:/Users/apkar/cp-mt5-venv/Scripts/python.exe scripts/mt5_trading.py activate-experimental
    C:/Users/apkar/cp-mt5-venv/Scripts/python.exe scripts/mt5_trading.py deactivate
    C:/Users/apkar/cp-mt5-venv/Scripts/python.exe scripts/mt5_trading.py revoke-strategy <hypothesis_id>
    C:/Users/apkar/cp-mt5-venv/Scripts/python.exe scripts/mt5_trading.py stop
    C:/Users/apkar/cp-mt5-venv/Scripts/python.exe scripts/mt5_trading.py release-stop

status                 — счёт (только окончание номера), режим, допуски, кандидаты по режимам с причинами, последний шаг.
activate-experimental  — ЕДИНСТВЕННЫЙ способ включить экспериментальную демо-торговлю. ОТПРАВЛЯЕТ ДЕМО-ОРДЕРА.
                         Проверка счёта (MetaQuotes-Demo, демо, ПОЛНЫЙ номер вводите вы, должен совпасть с терминалом
                         и оканчиваться на 986), расширенная техническая проверка (SL/TP, дубликаты, перезапуск,
                         закрытие и сверка, аварийная остановка; потерянный ответ брокера, частичное исполнение и
                         незакрытая позиция — не пройдено), затем допуски, включение и автозапуск. Лимиты не меняются.
deactivate             — вернуть режим наблюдения (заявки больше не отправляются; открытые позиции остаются со SL/TP).
revoke-strategy <id>   — отозвать допуск ОДНОЙ гипотезы, не останавливая отдел: новых позиций по ней нет со следующего
                         шага; её открытые позиции остаются под SL/TP и закрываются как обычно; остальные стратегии
                         продолжают. Терминал не нужен; показ того, что изменится, и ввод ДА. Повторный отзыв ничего
                         не меняет. Вернуть допуск — только activate-experimental.
stop                   — аварийная остановка: новые заявки запрещены, позиции отдела закрываются.
release-stop           — снять аварийную остановку (только владелец, с подтверждением).
install-autostart / remove-autostart — задание Планировщика Windows: цикл после входа в Windows и при сбое.
techtest-cleanup       — закрыть остатки технической проверки (после сбоя), сверка с брокером.
activate-risk-v2       — включить Risk Engine v2 (подтверждён владельцем 2026-12-09, только MT5 Demo): бюджет риска
                         дня $10 000, риск до стопа ≤ $25 (эксперимент) / ≤ $100 (подтверждённые), R:R ≥ 1:2.
                         Нужна версия кода с v2 (сначала restart-desk); пробный расчёт без заявок; ввод ДА.
deactivate-risk-v2     — вернуть прежние лимиты (v1) со следующего шага; позиции остаются под SL/TP.
restart-desk           — перезапустить цикл отдела (после обновления кода); первый шаг — сверка с брокером.
reset-account          — забыть разрешённый номер счёта и выключить исполнение.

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
from brokers.mt5 import autostart as AU  # noqa: E402
from brokers.mt5 import sync as SY  # noqa: E402
from brokers.mt5 import techtest  # noqa: E402
from brokers.mt5 import desk as D  # noqa: E402
from brokers.mt5 import revocation as RV  # noqa: E402
from brokers.mt5 import risk_activation as RA  # noqa: E402
from execution.killswitch import KillSwitch  # noqa: E402
from strategy_lab.registry import Registry  # noqa: E402

PRIVATE = Path.home() / "cp-private"


def paths(env) -> dict:
    data = Path(env.get("BROKERS_DATA_DIR") or PRIVATE / "brokers")
    return {"data": data, "ledger": data / "mt5_demo.db", "ks": data / "mt5_demo.killswitch.json",
            "status": data / "mt5_desk.json", "desk": PRIVATE / "mt5" / "trading_desk.db",
            "lab": Path(env.get("MT5_LAB_DB_PATH") or PRIVATE / "mt5" / "strategy_lab_mt5.db"),
            "forward": PRIVATE / "mt5" / "forward.db", "risk": PRIVATE / "mt5" / "risk_v2.db"}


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
    for st in (sys.stdout, sys.stderr):                  # вывод в файл/конвейер на Windows (cp1252) — без падения
        if st is not None and hasattr(st, "reconfigure"):
            st.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=("status", "activate-experimental", "deactivate", "stop", "release-stop",
                                    "install-autostart", "remove-autostart", "techtest-cleanup", "reset-account",
                                    "activate-risk-v2", "deactivate-risk-v2", "restart-desk", "revoke-strategy"))
    ap.add_argument("hypothesis_id", nargs="?", help="для revoke-strategy: id гипотезы допуска (см. status)")
    ap.add_argument("--symbol", default="AUDUSD", choices=("AUDUSD", "NZDUSD", "USDJPY", "USDCHF", "USDCAD"),
                    help="символ технической проверки (номинал минимального лота ≤ $1000)")
    ap.add_argument("--no-autostart", action="store_true", help="не создавать задание автозапуска при включении")
    a = ap.parse_args()
    env = dict(os.environ)
    P = paths(env)
    store = D.DeskStore(P["desk"])
    ks = KillSwitch(P["ks"])
    reg = Registry(P["lab"])
    fwd = D.forward_stats_from(P["forward"])
    repo = Path(__file__).resolve().parent.parent
    log = P["data"] / "mt5_desk.log"

    if a.cmd == "status":
        login = store.setting("allowed_login") or ""
        print(f"Исполнение: {store.setting('execution', 'off')}; разрешённый счёт: "
              f"{'…' + login[-3:] if login else 'не задан'}; аварийная остановка: "
              f"{'ВКЛЮЧЕНА — ' + str(ks.state().get('reason')) if ks.engaged else 'нет'}")
        print(f"Автозапуск: {AU.status()}")
        print(f"Синхронизация с платформой: {'настроена' if SY.load_cfg(PRIVATE / 'mt5' / 'sync.env') else 'нет'}")
        print("Допуски владельца:")
        for x in store.admissions():
            print(f"  {x['mode']}: {x['hypothesis_id']} {x['strategy']} {x['tf']} {', '.join(x['symbols'])} "
                  f"(с {x['granted_at']})")
        for x in store.admissions(active_only=False):
            if x["revoked_at"]:
                print(f"  отозван: {x['hypothesis_id']} {x['strategy']} {x['tf']} ({x['revoked_at']})")
        print("Гипотезы исследования MT5 по режимам:")
        show_candidates([c for c in D.candidates(reg, forward_stats=fwd) if c["status"] != "insufficient_is"])
        print(f"Risk Engine: настройка {store.setting('risk_engine', 'v1')}")
        if P["status"].exists():
            last = json.loads(P["status"].read_text(encoding="utf-8"))
            print("Последний шаг отдела:", json.dumps(last.get("director"), ensure_ascii=False))
            print(f"  исполнитель: {last.get('risk_engine', 'прежняя версия кода (без v2)')}; бюджет риска v2: "
                  f"{json.dumps(last.get('risk_v2'), ensure_ascii=False) if last.get('risk_v2') else '—'}")
        return 0

    if a.cmd == "deactivate-risk-v2":
        if input("Вернуть прежние лимиты (Risk Engine v1)? Введите ДА: ").strip().upper() != "ДА":
            print("Отменено.")
            return 1
        RA.deactivate(store)
        print("Risk Engine v1 со следующего шага (≤ 1 мин). Открытые позиции остаются под своими SL/TP.")
        return 0

    if a.cmd == "restart-desk":
        if input("Перезапустить цикл торгового отдела? Введите ДА: ").strip().upper() != "ДА":
            print("Отменено.")
            return 1
        r = AU.restart()
        print(f"Перезапуск: {'выполнен' if r['ok'] else 'НЕ выполнен: ' + r['stderr']}. Проверка через 2 минуты: status")
        return 0 if r["ok"] else 6

    if a.cmd == "revoke-strategy":
        return revoke_cmd(store, a.hypothesis_id, P["ledger"])

    if a.cmd == "deactivate":
        A.deactivate(store)
        print("Режим наблюдения: заявки больше не отправляются. Открытые позиции остаются со своими SL/TP; "
              "закрыть их немедленно — команда stop. Цикл (автозапуск) продолжает наблюдение и сверку.")
        return 0

    if a.cmd == "reset-account":
        if input("Забыть разрешённый номер счёта и выключить исполнение? Введите ДА: ").strip().upper() != "ДА":
            print("Отменено.")
            return 1
        A.reset_account(store)
        print("Исполнение выключено, номер счёта забыт. Новый счёт — только через activate-experimental.")
        return 0

    if a.cmd == "release-stop":
        if input("Снять аварийную остановку торгового отдела? Введите ДА: ").strip().upper() != "ДА":
            print("Отменено.")
            return 1
        ks.release(by="owner")
        print("Аварийная остановка снята. Режим исполнения не изменён (см. status).")
        return 0

    if a.cmd == "install-autostart":
        r = AU.install(sys.executable, repo, log)
        print(f"Автозапуск: {'создан и запущен' if r['ok'] else 'НЕ создан: ' + r['stderr']} ({r['task']}); журнал {log}")
        return 0 if r["ok"] else 6

    if a.cmd == "remove-autostart":
        r = AU.remove()
        print(f"Автозапуск {'удалён' if r['ok'] else 'не удалён: ' + r['stderr']}")
        return 0 if r["ok"] else 6

    c = connect()
    if a.cmd == "techtest-cleanup":
        login = store.setting("allowed_login") or ""
        if not login:
            print("[x] разрешённый счёт не задан — уборка не нужна (проверка не запускалась)")
            return 1
        r = techtest.cleanup(c, P["data"] / "tech_exec",
                             env={**env, "MT5_DEMO_EXECUTION": "1", "MT5_DEMO_ALLOWED_LOGIN": login})
        print(json.dumps(r, ensure_ascii=False))
        c.shutdown()
        return 0 if r["clean"] else 7

    if a.cmd == "activate-risk-v2":
        pre = RA.preflight(P["status"])
        print("Предварительная проверка: " + ("OK, исполнитель поддерживает v2" if pre["ok"] else "НЕТ — " + pre["why"]))
        if not pre["ok"]:
            c.shutdown()
            return 3
        cfg = RA.RE.RiskConfig()
        print(RISK_V2_TEXT.format(budget=cfg.daily_risk_budget_usd, exp=cfg.mode_caps["experimental"],
                                  val=cfg.mode_caps["validated"], marg=100 * cfg.effective_margin_fraction))
        print("Пробный расчёт по допущенным гипотезам (покупка на текущих котировках, заявки НЕ отправляются):")
        desk = D.TradingDesk(c, None, reg, store)
        for r in RA.dry_run(desk, store.admissions()):
            what = (f"объём {r['volume']}, риск ${r['risk_usd']}, R:R {r['gross_rr']} (после издержек {r['net_rr']})"
                    if "volume" in r else f"пропуск: {r.get('refused') or r.get('error')}"
                    + (f" (минимальный лот ≈ ${r['minlot_risk_usd']})" if r.get("minlot_risk_usd") else ""))
            print(f"  {r['strategy']} {r['tf']} {r['symbol']}: {what}")
        c.shutdown()
        word = input("Включить Risk Engine v2 для MT5 Demo? Введите ДА: ")
        try:
            RA.activate(store, typed_word=word, pre=pre)
        except RA.RiskActivationRefused as e:
            print(f"[x] Не включено: {e}")
            return 4
        print("Включено: Risk Engine v2 со следующего шага (≤ 1 мин). Откат: deactivate-risk-v2")
        return 0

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
    print(WARNING.format(symbol=a.symbol))
    login = input("Введите ПОЛНЫЙ номер демо-счёта (как в терминале MT5): ")
    word = input("Отправлять ДЕМОНСТРАЦИОННЫЕ ордера на этот счёт? Введите ДА: ")
    try:
        out = A.activate_experimental(c, store, reg, P["data"], typed_login=login, typed_word=word, env=env,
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
        if out["techtest"].get("leftovers_note"):
            print("[!] " + out["techtest"]["leftovers_note"])
        return 5
    print(f"Включено. Допущено гипотез: {len(out['admitted'])}. Отчёт: {out['report_path']}")
    if a.no_autostart:
        print("Автозапуск не создан (--no-autostart): запустите цикл сами — scripts/mt5_demo_cycle.py --loop 60")
    else:
        r = AU.install(sys.executable, repo, log)
        print(f"Автозапуск: {'создан и запущен' if r['ok'] else 'НЕ создан: ' + r['stderr']} — цикл будет "
              f"работать после входа в Windows и перезапускаться при сбое. Журнал: {log}")
    return 0


def revoke_cmd(store, hypothesis_id: str | None, ledger_path, ask=input) -> int:
    """Отзыв допуска одной гипотезы: показ, ввод ДА, запись в журнал отдела. Терминал не нужен."""
    if not hypothesis_id:
        print("[x] Укажите id гипотезы: revoke-strategy <hypothesis_id> (список — команда status)")
        return 2
    intents = RV.ledger_intents_ro(ledger_path)
    try:
        pv = RV.preview(store, hypothesis_id, intents)
    except RV.RevocationRefused as e:
        print(f"[x] Не отозвано: {e}")
        return 4
    print(f"Допуск: {pv['hypothesis_id']} — {pv['strategy']} {pv['tf']} ({pv['mode']}), инструменты: "
          f"{', '.join(pv['symbols'])}; выдан {pv['granted_at']}")
    if pv["revoked"]:
        print(f"Уже отозван {pv['revoked_at']} ({pv['revoked_by']}) — ничего не изменено.")
        return 0
    print(f"Открытые позиции этой стратегии: {len(pv['open_positions'])}"
          + "".join(f"\n  {p['symbol']} {p['side']} {p['volume']} ({p['state']})" for p in pv["open_positions"]))
    print("  — остаются под SL/TP брокера и закрываются как обычно (стоп, цель или выход по времени).")
    print("Продолжают работу: " + (", ".join(f"{x['strategy']} {x['tf']} ({x['hypothesis_id']})"
                                              for x in pv["others_active"]) or "других допусков нет"))
    word = ask("Отозвать допуск этой стратегии? Введите ДА: ")
    try:
        r = RV.revoke_strategy(store, hypothesis_id, typed_word=word, intents=intents)
    except RV.RevocationRefused as e:
        print(f"[x] Не отозвано: {e}")
        return 1
    print(f"Отозвано ({r['revoked_at']}): новых позиций по этой стратегии не будет со следующего шага (≤ 1 мин); "
          "открытые позиции остаются под SL/TP и закрываются как обычно; остальные стратегии продолжают. "
          "Запись ADMISSION_REVOKED — в журнале решений отдела.")
    return 0


WARNING = """
================================ ВНИМАНИЕ ================================
Эта команда ОТПРАВЛЯЕТ ДЕМОНСТРАЦИОННЫЕ ОРДЕРА на ваш демо-счёт MetaQuotes-Demo:
  1) сейчас — техническая проверка на {symbol}: 2 позиции минимального объёма
     открываются и закрываются (демо-издержки: спред и комиссия, около $5–10);
  2) после успешной проверки — торговый отдел сам открывает и закрывает демо-позиции
     по допущенным гипотезам (эксперимент, НЕ доказанная прибыльность).
Деньги демонстрационные; реальные счета запрещены и заблокированы. Лимиты не меняются:
дневной убыток $100, позиция ≤ $1000, не больше 3 позиций, котировка ≤ 60 с.
Выключить в любой момент: deactivate (наблюдение) или stop (закрыть всё).
==========================================================================
"""


RISK_V2_TEXT = """
=========================== RISK ENGINE v2 (MT5 Demo) ===========================
Бюджет риска дня ${budget:,.0f}: убытки дня его уменьшают, прибыль не увеличивает.
Риск до стопа на сделку: эксперимент ≤ ${exp:.0f}, подтверждённые стратегии ≤ ${val:.0f} — не номинал позиции.
Если минимальный лот рискованнее — сделка пропускается (только виртуальное наблюдение).
R:R ≥ 1:2; стоп у брокера обязателен; плечо ≤ 5; маржа ≤ {marg:.0f}% средств (уровень ≥ 500 %);
риск ≤ $1 500 на валюту и ≤ $1 000 на группу коррелированных; ≤ 40 позиций и ≤ 20 заявок в минуту.
Стоп не гарантирует точный убыток: при разрыве цены и проскальзывании он может быть больше.
Только демо-счёт; Live, Testnet и реальные деньги запрещены. Alpaca и сервер не меняются.
=================================================================================
"""


if __name__ == "__main__":
    sys.exit(main())
