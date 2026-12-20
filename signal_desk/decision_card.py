"""Карточка решения агента: что открыто, на каких уровнях и почему. Одна и та же для платформы и Telegram.

Собирается в момент, когда агент открыл демосделку на виртуальных фьючерсах (или выставил лимитную заявку), из
сценария, плана размера (futures_auto.plan) и последнего разбора таймфрейма (тренд, структура, уровни, выносы стопов,
фигуры — ta_core). Цель 2 — ближайший уровень за целью 1, только ориентир: позиция закрывается по цели 1.
"""
from __future__ import annotations

from signal_desk import futures as F
from signal_desk.trade_story import px

TRIGGER = {"trend_pullback": "откат к EMA20 в сторону тренда и возобновление движения",
           "breakout": "пробой экстремума 20 свечей с объёмом",
           "range_reversal": "отбой от границы диапазона",
           "baseline_ema_cross": "пересечение EMA20 и EMA50"}


def _pct(x: float) -> str:
    return f"{x:.2f}".rstrip("0").rstrip(".").replace(".", ",")


def build(c: dict, p: dict, cfg: dict, tf_state: dict | None, rr_net: float | None) -> dict:
    """c — сценарий (futures_auto.candidates), p — план (futures_auto.plan), tf_state — снимок ТФ монеты."""
    st = tf_state or {}
    ta = st.get("ta") or {}
    long = c["side"] == "long"
    entry, take, stop = p["entry"], p["take"], c["stop"]
    lev = p.get("leverage") or cfg["leverage"]
    liq = F.liquidation_price(c["side"], entry, lev)
    levels = st.get("resistances" if long else "supports") or []
    take2 = next((x for x in levels if x and ((x > take) if long else (x < take))), None)
    trend = st.get("trend")
    why_trend = f"{c['tf'].upper()} — " + ", ".join(x for x in (f"тренд {trend}" if trend else None, ta.get("structure")) if x)
    trig = [TRIGGER.get(c.get("strategy") or "", "условия стратегии выполнены")]
    sw = ta.get("sweep")
    if sw and sw["bias"] == (1 if long else -1):
        trig.append(sw["text"][0].lower() + sw["text"][1:])
    for f in ta.get("figures") or []:
        if f["bias"] == (1 if long else -1):
            trig.append(f["title"].lower())
    if ta.get("position_text"):
        trig.append("цена " + ta["position_text"])
    gap = abs(entry - liq) / abs(entry - stop) if entry != stop else 0
    risk = [f"R:R 1:{cfg['rr']}" + (f" (после комиссий {_pct(rr_net)})" if rr_net is not None else ""),
            f"ликвидация {px(liq)} — в {gap:.1f} раза дальше стопа".replace(".", ",")]
    if p.get("lev_note"):
        risk.append(p["lev_note"])
    if p.get("capped"):
        risk.append("риск меньше заданного: объём упёрся в лимит позиции")
    return {"symbol": c["symbol"], "side": c["side"], "tf": c["tf"], "leverage": lev, "entry": entry, "take": take,
            "take2": take2, "stop": stop, "stop_pct": p["stop_pct"], "risk_usd": p.get("risk_usd"), "rr": cfg["rr"],
            "liq": liq, "strategy": c.get("strategy"),
            "why": [{"title": "Тренд / структура", "text": why_trend},
                    {"title": "Триггер", "text": "; ".join(trig)},
                    {"title": "Риск и комиссии", "text": "; ".join(risk)}]}


def lines(card: dict) -> list[str]:
    """Строки карточки (для платформы и Telegram)."""
    risk = f" · риск ${card['risk_usd']:.2f}".replace(".", ",") if card.get("risk_usd") else ""
    out = [card["symbol"], f"{card['side'].upper()} (плечо x{card['leverage']} · демо · {card['tf'].upper()})",
           f"Вход: {px(card['entry'])}", f"Цель 1 (1:{card['rr']}): {px(card['take'])}"]
    if card.get("take2"):
        out.append(f"Цель 2 (уровень, ориентир): {px(card['take2'])}")
    out.append(f"Стоп: {px(card['stop'])} (−{_pct(card['stop_pct'])}%{risk})")
    out += ["", "Почему принято решение:"] + [f"• {w['title']}: {w['text']}" for w in card["why"]]
    return out


def text(card: dict) -> str:
    return "\n".join(lines(card)) + "\n\nВиртуальные фьючерсы, заявки брокеру не отправляются."
