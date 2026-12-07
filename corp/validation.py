"""Независимая проверка (Strategy Skeptic для отчётов) и риск-ревью.

Независимость: валидатор не использует результаты расчёта аналитика как истину — он заново читает исходные версии
из хранилища по ссылкам и пересчитывает показатели отдельным кодом. Расхождение = провал проверки.
Риск-менеджер: отчёт никогда не даёт торговых разрешений, не обещает доходности и не делает выводов за пределами
данных.
"""
from __future__ import annotations

from corp import sources

FORBIDDEN = ("покупай", "продавай", "входи", "сигнал", "гарантир", "прибыль гарант", "buy now", "sell now")


def _recompute(store, ind: dict, as_of_ms: int) -> tuple[bool, str]:
    refs = ind.get("inputs") or []
    rows = []
    for ref in refs:
        hist = store.history(ref["series"], ref["period"])
        cand = [h for h in hist if h["vintage"] == ref["vintage"]]
        if not cand:
            return False, f"версия {ref['series']} {ref['period']} v{ref['vintage']} не найдена"
        row = cand[0]
        if row["known_by_ms"] > as_of_ms:
            return False, f"{ref['series']} {ref['period']}: значение получено после as_of (заглядывание вперёд)"
        later = [h for h in hist if h["vintage"] > row["vintage"] and h["known_by_ms"] <= as_of_ms]
        if later:
            return False, f"{ref['series']} {ref['period']}: использована устаревшая версия"
        if not sources.allowed(row["source"], "research"):
            return False, f"источник {row['source']} не разрешён для исследования"
        if not row["attribution"]:
            return False, "нет атрибуции источника"
        rows.append(row)
    if ind["id"] in ("us_cpi_yoy", "us_core_cpi_yoy"):
        cur, prev = rows[0]["value"], rows[1]["value"]
        val = round((cur / prev - 1) * 100, 2)
        return (abs(val - ind["value"]) < 1e-9, f"пересчёт г/г {val} vs {ind['value']}")
    if rows and abs(rows[0]["value"] - ind["value"]) > 1e-9:
        return False, "значение не совпадает с исходной версией"
    return True, "совпадает с исходной версией"


def validate(store, macro: dict, mi: dict, as_of_ms: int, *, collector_reports: dict | None = None) -> dict:
    checks = []
    ok_count = 0
    for ind in macro["indicators"]:
        if ind["status"] != "ok":
            declared = any(m.get("indicator") == ind["id"] for m in mi["missing_data"])
            checks.append({"check": f"{ind['id']}: отсутствие данных объявлено", "passed": declared})
            continue
        passed, why = _recompute(store, ind, as_of_ms)
        ok_count += passed
        checks.append({"check": f"{ind['id']}: независимый пересчёт", "passed": passed, "detail": why})
    text = " ".join(o["text"] for o in mi["observations"]).lower()
    checks.append({"check": "нет запрещённых формулировок", "passed": not any(w in text for w in FORBIDDEN)})
    checks.append({"check": "отсутствие котировок объявлено (или котировки доступны)",
                   "passed": mi.get("crypto_research_available", False)
                   or any(m["indicator"] == "crypto_quotes" for m in mi["missing_data"])})
    checks.append({"check": "оговорка о времени публикации присутствует", "passed": bool(mi.get("publication_time_note"))})
    ch = mi.get("changes")
    if ch is not None:                     # список изменений пересчитывается по хранилищу заново
        again = store.changes(ch["since_ms"], ch["as_of_ms"])
        ok = {"new": sum(c["kind"] == "new" for c in again),
              "revision": sum(c["kind"] == "revision" for c in again)} == ch["counts"] and all(
            any(a["series"] == i["series"] and a["period"] == i["period"] and a["vintage"] == i["vintage"]
                and a["value"] == i["value"] for a in again) for i in ch["items"])
        checks.append({"check": "изменения с прошлого отчёта подтверждены хранилищем", "passed": ok})
    if collector_reports:
        for name, rep in collector_reports.items():
            checks.append({"check": f"{name}: источник разрешён и указана атрибуция",
                           "passed": sources.allowed(rep.get("source", ""), "collect") and bool(rep.get("attribution"))})
    failed = [c for c in checks if not c["passed"]]
    verdict = "failed" if failed else ("passed_with_limitations" if mi["missing_data"] else "passed")
    return {"verdict": verdict, "checks": checks, "failed": failed, "indicators_verified": ok_count,
            "validated_observations": mi["observations"] if not failed else [], "mi": mi,
            "collectors": collector_reports or {},
            "independence": "пересчёт по исходным версиям из хранилища отдельным кодом"}


def risk_review(validation: dict) -> dict:
    mi = validation["mi"]
    constraints = ["trading_permission = none: отчёт не разрешает и не запрещает сделки",
                   "без обещаний доходности и прогнозов цены",
                   "выводы ограничены фактическими значениями официальных источников"]
    blocked = validation["verdict"] == "failed"
    return {"trading_permission": "none", "publishable_to_owner": not blocked,
            "reason": "проверка не пройдена — отчёт содержит только ошибки проверки" if blocked else "ok",
            "constraints": constraints, "validation": {k: validation[k] for k in ("verdict", "checks", "failed",
                                                                                 "indicators_verified")},
            "observations": validation["validated_observations"], "missing_data": mi["missing_data"],
            "not_concluded": mi["not_concluded"], "calendar_upcoming": mi["calendar_upcoming"],
            "revisions_known": mi["revisions_known"], "publication_time_note": mi["publication_time_note"],
            "collectors": validation.get("collectors", {}), "as_of_ms": mi["as_of_ms"],
            "changes": mi.get("changes") if not blocked else None}
