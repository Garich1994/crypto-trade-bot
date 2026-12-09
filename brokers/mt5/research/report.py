"""Отчёт исследования для владельца (Markdown, русский язык, нейтральные формулировки)."""
from __future__ import annotations

STATUS_RU = {"confirmed_oos": "подтверждено OOS (кандидат для наблюдения)",
             "not_confirmed": "отклонено на OOS", "insufficient_sample": "отклонено: мало сделок OOS",
             "rejected_in_sample": "отклонено до OOS", "oos_reused": "не проверялось: OOS уже использован",
             "passed_gate_no_oos": "прошло допуск (OOS не открывался — проверка кода)"}


def _f(x, nd=3, pct=False):
    if x is None:
        return "—"
    if isinstance(x, str):
        return x
    return f"{x * 100:.{max(0, nd - 2)}f} %" if pct else f"{x:+.{nd}f}" if isinstance(x, float) else str(x)


def markdown(rep: dict) -> str:
    res = rep["results"]
    lines = [f"# Исследование стратегий на истории MT5 — {rep['generated_at']}", "",
             f"Источник: {rep['source']} · методика {rep['methodology']} · код {rep['code_hash']}"
             + (" · ВРЕМЕННЫЙ реестр (проверка кода)" if rep.get("scratch") else ""), "",
             f"Роли: {rep['agents_note']}.", "", "## Данные", ""]
    for tf, d in rep["datasets"].items():
        lines.append(f"* {tf}: {len(d['symbols'])} инструментов; разработка {d['dev']}, финальная проверка {d['oos']}"
                     + (f"; исключены: {', '.join(d['excluded'])}" if d["excluded"] else ""))
    conf = [r for r in res if r.get("status") == "confirmed_oos"]
    lines += ["", "## Итог", "",
              f"Исследований: {len(res)}; дошли до OOS: {sum(1 for r in res if r.get('oos'))}; "
              f"подтверждено: {len(conf)}.", ""]
    lines += ["| Семейство | Тип | ТФ | Итог | IS ожид. R | WF ожид. R (сделок) | OOS ожид. R (сделок) | PF OOS | p Holm | Причина |",
              "|---|---|---|---|---|---|---|---|---|---|"]
    for r in res:
        o, w, i = r.get("oos") or {}, r.get("walk_forward") or {}, r.get("in_sample") or {}
        why = ""
        if r.get("reasons"):
            why = "; ".join(r["reasons"])
        elif r.get("skeptic"):
            why = "; ".join(x["detail"] for x in r["skeptic"] if x["severity"] == "block") or \
                  "предупреждения: " + ", ".join(x["code"] for x in r["skeptic"])
        elif r.get("reason"):
            why = r["reason"]
        lines.append(f"| {r['family']} | {r['label']} | {r['tf']} | {STATUS_RU.get(r.get('status'), r.get('status'))} | "
                     f"{_f(i.get('expectancy_r'))} | {_f(w.get('expectancy_r'))} ({w.get('trades', '—')}) | "
                     f"{_f(o.get('expectancy_r'))} ({o.get('trades', '—')}) | {_f(o.get('profit_factor'), 2)} | "
                     f"{_f(r.get('p_holm'), 3)} | {why} |")
    for r in res:
        if not r.get("oos"):
            continue
        lines += ["", f"### {r['family']} {r['tf']} — {STATUS_RU.get(r.get('status'))}", "",
                  f"Параметры (выбраны только на разработке): `{r['selected_params']}`; стабильность соседей "
                  f"{r.get('param_stability')}.", ""]
        o = r["oos"]
        lines.append(f"OOS: сделок {o['trades']}, доля прибыльных {_f(o.get('win_rate'), 3, True)}, "
                     f"ожидание {_f(o.get('expectancy_r'))} R, 95 % интервал {o.get('ci_expectancy')}, "
                     f"p = {o.get('p_value')}; при стресс-издержках {_f((r.get('oos_stress_costs') or {}).get('expectancy_r'))} R.")
        rc = r.get("random_control")
        if rc:
            lines.append(f"Контроль «случайный вход»: медиана {_f(rc.get('p50'))} R, 95-й перцентиль {_f(rc.get('p95'))} R.")
        pas = r.get("passive") or {}
        lines.append(f"Пассивный эталон (покупка и удержание, среднее по инструментам): {_f(pas.get('buy_and_hold_mean'), 4)}.")
        lines += ["", "| Профиль | Сделок исполнимо | Чистый результат $ | ROI | PF | Sharpe | Sortino | Макс. просадка | Пропуски |",
                  "|---|---|---|---|---|---|---|---|---|"]
        for p in r["profiles"].values():
            lines.append(f"| {p['label']} | {p['trades']} из {p['offered']} | {p.get('net_profit')} | "
                         f"{_f(p.get('roi'), 4, True)} | {_f(p.get('profit_factor'), 2)} | {_f(p.get('sharpe'), 2)} | "
                         f"{_f(p.get('sortino'), 2)} | {_f(p.get('max_drawdown_pct'), 4, True)} | {p.get('skipped')} |")
        if r.get("skeptic"):
            lines += ["", "Замечания Skeptic: " + "; ".join(f"[{x['severity']}] {x['detail']}" for x in r["skeptic"])]
    lines += ["", "## Журнал решений", ""]
    for j in rep["journal"]:
        lines.append(f"* {j['role_ru']} ({j['kind']}): {j['text']}")
    lines += ["", "Исторические результаты не гарантируют будущих. Ордера не отправлялись."]
    return "\n".join(lines) + "\n"
