"""Включение Risk Engine v2 в торговом отделе MT5 Demo — ТОЛЬКО командой владельца (`mt5_trading.py activate-risk-v2`).

Порядок (docs/OWNER_ACTIVATE_RISK_V2.md):
1. на ПК запущена версия кода с поддержкой v2 (цикл пишет в отчёт шага поле `risk_engine`) — иначе отказ;
2. пробный расчёт размеров по допущенным гипотезам на текущих котировках (без заявок);
3. владелец вводит ДА — настройка `risk_engine = v2` в журнале настроек отдела (кто и когда);
4. цикл перечитывает настройку на следующем шаге: лимиты исполнителя DemoLimits.v2() и учёт бюджета RiskBook.
Откат — `deactivate-risk-v2` (настройка v1 со следующего шага). Позиции остаются под своими SL/TP.
"""
from __future__ import annotations

import calendar
import json
import time
from pathlib import Path

from brokers.mt5 import risk_engine as RE

STATUS_MAX_AGE_S = 300


class RiskActivationRefused(Exception):
    pass


def preflight(status_path: Path, now: float | None = None) -> dict:
    """Работает ли на ПК цикл с поддержкой v2: свежий отчёт шага с полем risk_engine."""
    now = time.time() if now is None else now
    if not status_path.exists():
        return {"ok": False, "why": "нет отчёта шага торгового отдела — автозапуск не работает"}
    st = json.loads(status_path.read_text(encoding="utf-8"))
    ts = st.get("ts_utc")
    try:
        age = now - calendar.timegm(time.strptime(ts, "%Y-%m-%dT%H:%M:%SZ"))
    except (TypeError, ValueError):
        return {"ok": False, "why": "в отчёте шага нет времени"}
    if age > STATUS_MAX_AGE_S:
        return {"ok": False, "why": f"последний шаг отдела {age:.0f} с назад — цикл не работает"}
    if "risk_engine" not in st:
        return {"ok": False, "why": "цикл работает на прежней версии кода без Risk Engine v2 — сначала обновите код "
                                    "и перезапустите отдел (restart-desk)"}
    if st.get("stopped"):
        return {"ok": False, "why": f"отдел остановлен: {st['stopped']}"}
    return {"ok": True, "risk_engine": st["risk_engine"], "mode": st.get("mode"), "age_s": round(age)}


def activate(store, *, typed_word: str, pre: dict) -> dict:
    if not pre.get("ok"):
        raise RiskActivationRefused(pre.get("why") or "предварительная проверка не пройдена")
    if (typed_word or "").strip().upper() != "ДА":
        raise RiskActivationRefused("подтверждение не получено (нужно ДА)")
    store.set_setting("risk_engine", "v2", actor="owner")
    return {"risk_engine": "v2", "config": RE.config_dict(RE.RiskConfig())}


def deactivate(store) -> dict:
    store.set_setting("risk_engine", "v1", actor="owner")
    return {"risk_engine": "v1"}


def dry_run(desk, admissions: list[dict]) -> list[dict]:
    """Пробный расчёт размера по каждому допущенному инструменту на текущих котировках: покупка, стоп k·ATR на
    закрытых барах таймфрейма гипотезы, цель rr·стоп. Заявки не отправляются, бюджет не резервируется."""
    from brokers.mt5.research import features as F
    cfg = RE.RiskConfig()
    acct = desk._acct_v2()
    out = []
    for a in admissions:
        params = a.get("params") or {}
        k, rr = float(params.get("stop_atr", 1.5)), float(params.get("rr", 2.0))
        for sym in a["symbols"]:
            row = {"strategy": a["strategy"], "tf": a["tf"], "mode": a["mode"], "symbol": sym}
            try:
                b = desk._load(sym, a["tf"])
                info, tick = desk.c.mt5.symbol_info(sym), desk.c.mt5.symbol_info_tick(sym)
                px = float(tick.ask if hasattr(tick, "ask") else tick["ask"])
                dist = k * float(F.atr(b)[len(b) - 1])
                req = RE.TradeRequest(f"dry:{sym}", sym, "buy", px, px - dist, px + rr * dist, a["mode"])
                c = RE.assess(cfg, req, desk._spec(sym, info, px), desk._quote(sym, tick), acct)
                row.update({k_: c[k_] for k_ in ("volume", "risk_usd", "gross_rr", "net_rr", "notional_usd")})
            except RE.RiskRefused as e:
                row.update({"refused": e.code, "minlot_risk_usd": e.detail.get("minlot_risk_usd")})
            except Exception as e:  # noqa: BLE001
                row["error"] = f"{type(e).__name__}: {e}"[:160]
            out.append(row)
    return out
