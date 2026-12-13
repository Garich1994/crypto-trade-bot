"""Точечный отзыв ОДНОГО допуска владельца без остановки торгового отдела MT5 Demo.

`deactivate` переводит в наблюдение весь отдел. Отзыв одного допуска действует только на одну гипотезу:
* новых позиций по ней отдел не открывает — `TradingDesk.step()` на каждом шаге заново читает допуски из базы
  отдела (`DeskStore.admissions()`, отозванные пропускаются), перезапуск цикла не нужен;
* открытые позиции этой гипотезы остаются под SL/TP брокера и закрываются как обычно (выход по времени отдел
  считает по журналу исполнения, а не по допускам);
* остальные допущенные стратегии продолжают работу.

Только владелец (`actor="owner"`), с подтверждением ДА. Повторный отзыв ничего не меняет. Строки не удаляются:
в допуске ставятся `revoked_at`/`revoked_by`, в неизменяемый журнал решений отдела пишется запись
`ADMISSION_REVOKED`. Вернуть допуск можно только заново через `activate-experimental` (DeskStore.grant).
Терминал MT5 не нужен, заявок нет; настройки `execution` и `risk_engine` не меняются.
"""
from __future__ import annotations

import sqlite3
import time
from pathlib import Path

CONFIRM_WORD = "ДА"
OPEN_STATES = ("open", "pending", "unknown")


class RevocationRefused(Exception):
    pass


def _iso(ms) -> str | None:
    return time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(int(ms) / 1000)) if ms else None


def ledger_intents_ro(path: str | Path) -> list[dict]:
    """Заявки отдела из локального журнала исполнения — только чтение (файла нет — пусто)."""
    p = Path(path)
    if not p.exists():
        return []
    con = sqlite3.connect(f"file:{p.as_posix()}?mode=ro", uri=True, timeout=30)
    con.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in con.execute("SELECT * FROM intents ORDER BY created_ms")]
    except sqlite3.OperationalError:
        return []
    finally:
        con.close()


def desk_positions(intents, hypothesis_id: str) -> list[dict]:
    """Открытые (и неясные) позиции отдела по гипотезе: decision_id = desk:{режим}:{гипотеза}:{символ}:{бар}."""
    out = []
    for i in intents or ():
        did = str(i.get("decision_id") or "")
        parts = did.split(":")
        if len(parts) >= 3 and parts[0] == "desk" and parts[2] == hypothesis_id and i.get("state") in OPEN_STATES:
            out.append({"decision_id": did, "symbol": i.get("symbol"), "side": i.get("side"),
                        "state": i.get("state"), "volume": i.get("volume")})
    return out


def preview(store, hypothesis_id: str, intents=()) -> dict:
    """Что изменит отзыв: сам допуск, уже отозван ли он, какие допуски продолжают работу, открытые позиции."""
    hid = (hypothesis_id or "").strip()
    rows = store.admissions(active_only=False)
    a = next((x for x in rows if x["hypothesis_id"] == hid), None)
    if a is None:
        known = ", ".join(f"{x['hypothesis_id']} ({x['strategy']} {x['tf']})" for x in rows) or "нет допусков"
        raise RevocationRefused(f"допуск {hid or '(пусто)'} не найден; допуски отдела: {known}")
    return {"hypothesis_id": hid, "strategy": a["strategy"], "version": a["version"], "tf": a["tf"],
            "mode": a["mode"], "symbols": list(a["symbols"]), "granted_at": _iso(a["granted_at"]),
            "revoked": bool(a["revoked_at"]), "revoked_at": _iso(a["revoked_at"]), "revoked_by": a["revoked_by"],
            "others_active": [{"hypothesis_id": x["hypothesis_id"], "strategy": x["strategy"], "tf": x["tf"],
                               "mode": x["mode"]} for x in rows if x["hypothesis_id"] != hid and not x["revoked_at"]],
            "open_positions": desk_positions(intents, hid)}


def revoke_strategy(store, hypothesis_id: str, *, typed_word: str, intents=()) -> dict:
    """Отозвать один допуск. Уже отозван — ничего не меняется (`changed: False`), подтверждение не нужно."""
    pv = preview(store, hypothesis_id, intents)
    if pv["revoked"]:
        return {**pv, "changed": False}
    if (typed_word or "").strip().upper() != CONFIRM_WORD:
        raise RevocationRefused(f"подтверждение не получено (нужно {CONFIRM_WORD}) — допуск не изменён")
    hid = pv["hypothesis_id"]
    store.revoke(hid, actor="owner")
    n = len(pv["open_positions"])
    store.log("owner", "admission", "owner", "revoked",
              f"владелец отозвал допуск {pv['strategy']} {pv['tf']} ({pv['mode']}): новых позиций по этой стратегии "
              f"нет со следующего шага; открытых позиций {n} — остаются под SL/TP брокера и закрываются как обычно; "
              f"остальные допуски ({len(pv['others_active'])}) продолжают работу",
              code="ADMISSION_REVOKED", mode=pv["mode"], hypothesis_id=hid, strategy=pv["strategy"], tf=pv["tf"],
              detail={"open_positions": n, "open_decision_ids": [p["decision_id"] for p in pv["open_positions"]],
                      "others_active": [x["hypothesis_id"] for x in pv["others_active"]]})
    return {**preview(store, hid, intents), "changed": True}
