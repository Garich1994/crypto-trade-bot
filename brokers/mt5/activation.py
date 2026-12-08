"""Единственный способ включить экспериментальную демо-торговлю MT5 — решение владельца в терминале.

`activate_experimental` выполняется ТОЛЬКО из `scripts/mt5_trading.py activate-experimental`, после того как владелец
сам ввёл окончание номера счёта и слово ДА. Порядок (любая неудача — ничего не включается):
  1. подключён демо-счёт сервера MetaQuotes-Demo, номер оканчивается на 986 (счёт 903 и любые другие — отказ);
  2. аварийная остановка отдела не включена;
  3. есть гипотезы, проходящие условия режима experimental (иначе включать нечего — сделок ради активности нет);
  4. расширенная техническая проверка (brokers/mt5/techtest.py) пройдена полностью;
  5. только тогда: допуски владельца для этих гипотез, номер счёта (в личной базе, не в git) и execution=experimental_on.
Лимиты владельца не меняются; деньги только демонстрационные.
"""
from __future__ import annotations

import json
import time
from pathlib import Path

from brokers.mt5 import desk as D
from brokers.mt5 import techtest

OWNER_SERVER = "MetaQuotes-Demo"
OWNER_TAIL = "986"            # второй демо-счёт владельца, созданный для CryptoPilot AI (подтверждение владельца)
FORBIDDEN_TAILS = ("903",)    # первый демо-счёт владельца — не использовать
CONFIRM_WORD = "ДА"


class ActivationRefused(Exception):
    pass


def account_check(client) -> dict:
    st = client.status()
    acc = st.get("account") or {}
    tail = str(acc.get("login_tail") or "")
    problems = []
    if acc.get("mode") != "demo":
        problems.append("счёт не демонстрационный")
    if acc.get("server") != OWNER_SERVER:
        problems.append(f"сервер {acc.get('server')} ≠ {OWNER_SERVER}")
    if tail in FORBIDDEN_TAILS:
        problems.append(f"счёт …{tail} использовать запрещено владельцем")
    elif tail != OWNER_TAIL:
        problems.append(f"подключён счёт …{tail}, а не …{OWNER_TAIL}")
    return {"ok": not problems, "problems": problems, "tail": tail, "server": acc.get("server"),
            "mode": acc.get("mode"), "currency": acc.get("currency"), "equity": acc.get("equity")}


def executor_env(store: D.DeskStore, env: dict) -> dict:
    """Окружение исполнителя: ключи исполнения берутся ТОЛЬКО из решения владельца в журнале отдела.
    Без активации — исполнения нет, даже если ключи заданы где-то ещё."""
    e = {k: v for k, v in env.items() if k not in ("MT5_DEMO_EXECUTION", "MT5_DEMO_ALLOWED_LOGIN")}
    login = store.setting("allowed_login") or ""
    if store.setting("execution", "off") == "experimental_on" and login.isdigit():
        e.update(MT5_DEMO_EXECUTION="1", MT5_DEMO_ALLOWED_LOGIN=login)
    return e


def check_full_login(client, store: D.DeskStore, typed_login: str) -> str:
    """Полный номер счёта, введённый владельцем, = номер подключённого терминала; оканчивается на 986; совпадает с
    ранее разрешённым (если был). Полный номер хранится только в личной базе отдела на этом компьютере."""
    typed = (typed_login or "").strip()
    if not typed.isdigit():
        raise ActivationRefused("введите полный номер демо-счёта цифрами")
    if typed[-3:] in FORBIDDEN_TAILS or not typed.endswith(OWNER_TAIL):
        raise ActivationRefused(f"разрешён только демо-счёт с окончанием {OWNER_TAIL}")
    live = str(getattr(client.mt5.account_info(), "login", "") or "")
    if live != typed:
        raise ActivationRefused("введённый номер не совпадает с номером счёта, к которому подключён терминал")
    prev = store.setting("allowed_login")
    if prev and prev != typed:
        raise ActivationRefused("ранее разрешён другой счёт — смена счёта только отдельным решением владельца "
                                "(reset-account)")
    return typed


def activate_experimental(client, store: D.DeskStore, registry, data_dir: str | Path, *, typed_login: str,
                          typed_word: str, env: dict, killswitch, symbol: str = "AUDUSD", forward_stats=None,
                          clock=time.time) -> dict:
    acc = account_check(client)
    if not acc["ok"]:
        raise ActivationRefused("; ".join(acc["problems"]))
    if typed_word.strip().upper() != CONFIRM_WORD:
        raise ActivationRefused("подтверждение владельца не получено (слово ДА)")
    login = check_full_login(client, store, typed_login)
    if killswitch.engaged:
        raise ActivationRefused("включена аварийная остановка отдела — сначала снимите её (release-stop)")
    elig = [c for c in D.candidates(registry, forward_stats=forward_stats) if c["eligible"]["experimental"]]
    if not elig:
        raise ActivationRefused("нет гипотез, проходящих условия режима experimental — включать нечего")
    t_env = {**env, "MT5_DEMO_EXECUTION": "1", "MT5_DEMO_ALLOWED_LOGIN": login}
    res = techtest.run(client, Path(data_dir) / "tech_exec", symbol=symbol, env=t_env, clock=clock)
    out = {"account": {k: acc[k] for k in ("tail", "server", "mode", "currency")}, "techtest": res,
           "admitted": [], "activated": False}
    p = Path(data_dir) / "tech_exec" / f"activation-{int(clock())}.json"
    if res.get("passed"):
        for c in elig:
            store.grant(c, "experimental", actor="owner", note="activate-experimental")
            out["admitted"].append({k: c[k] for k in ("hypothesis_id", "strategy", "tf", "symbols")})
        store.set_setting("allowed_login", login, actor="owner")
        store.set_setting("execution", "experimental_on", actor="owner")
        out["activated"] = True
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(out, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    out["report_path"] = str(p)
    return out


def deactivate(store: D.DeskStore) -> None:
    store.set_setting("execution", "off", actor="owner")


def reset_account(store: D.DeskStore) -> None:
    """Смена разрешённого счёта — отдельное решение владельца: исполнение выключается, номер забывается."""
    store.set_setting("execution", "off", actor="owner")
    store.set_setting("allowed_login", "", actor="owner")
