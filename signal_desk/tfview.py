"""Самостоятельный анализ одного таймфрейма: структура, тренд, уровни, подтверждённые паттерны, сценарии LONG/SHORT,
условия входа, уровни отмены, цели, время анализа и качество данных.

Аналитическое направление рынка и разрешение на исполнение — разные поля: этот анализ демосделок не открывает.
Демоконтур исполняет только решения правила mtf15_pullback v1 (15M, LONG, BTC/ETH/SOL) — оно показывается отдельно.
Статусы: LONG SETUP, SHORT SETUP, WAIT, NO DATA, BLOCKED BY RISK, BLOCKED BY COSTS.
"""
from __future__ import annotations

from signal_desk import engine, quality, strategies, ta_core

STATUSES = ("LONG SETUP", "SHORT SETUP", "WAIT", "NO DATA", "BLOCKED BY RISK", "BLOCKED BY COSTS")
EXECUTION_TEXT = ("Аналитический сценарий: демоисполнение по нему не выполняется. Демоконтур исполняет только решения "
                  "правила mtf15_pullback v1 (15M, только LONG, BTC/ETH/SOL).")
SHORT_TEXT = "SHORT SETUP — аналитический сценарий: короткая позиция на споте не открывается (инструмента нет)."


def levels(df, price: float, atr: float, tf: str, n: int = 3) -> dict:
    """До трёх поддержек ниже цены и сопротивлений выше (подтверждённые свинги, близкие — объединены)."""
    win = 3 if tf in ("5m", "15m") else 5
    hs, ls = engine.swings(df, win, 300)
    tol = 0.25 * atr if atr else 0.0

    def cluster(xs: list[float], reverse: bool) -> list[float]:
        out: list[float] = []
        for x in sorted(xs, reverse=reverse):
            if not out or abs(x - out[-1]) > tol:
                out.append(x)
        return out[:n]
    sup = cluster([p for _, p in ls + hs if p < price], True)
    res = cluster([p for _, p in hs + ls if p > price], False)
    return {"supports": [engine._f(x) for x in sup], "resistances": [engine._f(x) for x in res]}


def direction(s: dict, t) -> dict:
    flat = abs(float(t["e50"].iat[-1] - t["e50"].iat[-11])) <= 0.5 * float(t["atr"].iat[-1]) if len(t) > 11 else False
    td, sd = s["trend_dir"], s["structure_dir"]
    if td == 1 and sd >= 0:
        d, txt = 1, "восходящий"
    elif td == -1 and sd <= 0:
        d, txt = -1, "нисходящий"
    elif flat:
        d, txt = 0, "боковой (EMA50 плоская)"
    else:
        d, txt = 0, "смешанный (тренд и структура расходятся)"
    return {"dir": d, "text": txt, "flat_ema50": bool(flat)}


def _main_status(rows: list[dict]) -> str:
    st = [r["status"] for r in rows]
    for k in ("LONG SETUP", "SHORT SETUP", "BLOCKED BY COSTS", "BLOCKED BY RISK"):
        if k in st:
            return k
    return "WAIT"


def scenario(direction_: str, rows: list[dict], lv: dict, price: float) -> dict:
    """Сводный сценарий направления: лучший статус среди стратегий, условие, отмена, цели."""
    mine = [r for r in rows if r["direction"] == direction_]
    fired = [r for r in mine if r["fired"] and r.get("entry") is not None]
    order = {"LONG SETUP": 0, "SHORT SETUP": 0, "BLOCKED BY COSTS": 1, "BLOCKED BY RISK": 2}
    fired.sort(key=lambda r: order.get(r["status"], 3))
    up = direction_ == "long"
    near = lv["resistances"] if up else lv["supports"]
    far_inv = (lv["supports"] or [None])[0] if up else (lv["resistances"] or [None])[0]
    if fired:
        r = fired[0]
        return {"direction": direction_, "status": r["status"], "strategy": r["strategy"], "version": r["version"],
                "trigger": "; ".join(r["conditions"]), "entry": r["entry"], "invalidation": r["stop"],
                "targets": [r["take"]] + [x for x in near if x and ((x > r["take"]) if up else (x < r["take"]))][:1],
                "rr": r.get("rr"), "rr_net": r.get("rr_net"), "why": r.get("why")}
    return {"direction": direction_, "status": "WAIT", "strategy": None,
            "trigger": " | ".join(f'{strategies.STRATEGIES[r["strategy"]]["title"]}: {r["watch"]}' for r in mine if r.get("watch")),
            "entry": None, "invalidation": far_inv, "targets": near[:2],
            "why": "сценарий не сформирован: условия ни одной стратегии не выполнены"}


def analyze(symbol: str, tf: str, rows: list, *, now_ms: int, spread_bps: float | None = None,
            spread_source: str = "assumption", tradable: bool = False, fee: float | None = None,
            venue: str | None = None, source: str | None = None) -> dict:
    """Разбор таймфрейма. `fee`/`venue`/`source` — для другой площадки (по умолчанию Gemini)."""
    q = quality.assess(rows, tf, now_ms, min_bars=strategies.MIN_BARS)
    out = {"symbol": symbol, "tf": tf, "analyzed_at_ms": int(now_ms), "quality": q, "status": "NO DATA",
           "direction": None, "structure": None, "trend": None, "levels": None, "patterns": [], "scenarios": [],
           "strategies": [], "baseline": [], "costs": None, "validation": strategies.VALIDATION_TEXT,
           "execution": {"allowed": False, "text": EXECUTION_TEXT, "short": SHORT_TEXT},
           "source": source or ("Gemini spot · личный режим владельца · только закрытые свечи" +
                                (" · 4H собрано из закрытых 1H" if tf == "4h" else ""))}
    if q["status"] == "bad":
        out["reasons"] = q["notes"]
        return out
    df = engine.frame(rows[-400:])
    s = engine.summary(df, tf)
    t = strategies.table(df)
    cst = engine.costs(spread_bps, fee=fee, venue=venue)
    cst["spread_source"] = spread_source
    cost_side = cst["fee_side"] + cst["slip_side"]
    rows_ = strategies.evaluate_last(t, cost_side)
    price, atr = float(df["c"].iat[-1]), float(t["atr"].iat[-1])
    lv = levels(df, price, atr, tf)
    from signal_desk.trade_story import px                # формат цены карточек; trade_story тяжелее, грузим по месту
    ta = ta_core.compact(ta_core.read(df, atr, lv["supports"], lv["resistances"], win=3 if tf in ("5m", "15m") else 5), px)
    sc = [scenario("long", rows_, lv, price), scenario("short", rows_, lv, price)]
    status = _main_status(rows_)
    reasons = [f"{r['title']} {'LONG' if r['direction'] == 'long' else 'SHORT'}: {r['why']}"
               for r in rows_ if r["fired"]] or ["ни одна стратегия не дала сценария на последней закрытой свече"]
    if q["status"] == "warn":
        reasons.append("качество данных: " + "; ".join(q["notes"]))
    out.update(status=status, direction=direction(s, t), structure=s["structure"], trend=s["trend"],
               trend_dir=s["trend_dir"], price=engine._f(price), atr=engine._f(atr), atr_pct=s["atr_pct"],
               rsi=s["rsi"], macd=s["macd"]["state"], volume=s["volume"], levels=lv,
               patterns=[{"name": p, "confirmed_at_ms": s["last_close_ms"]} for p in s["patterns"]],
               scenarios=sc, strategies=rows_, costs=cst,
               baseline=strategies.evaluate_last(t, cost_side, ("baseline_ema_cross",)), reasons=reasons, last_close_ms=s["last_close_ms"],
               ta=ta)
    if status == "SHORT SETUP":
        out["reasons"].append(SHORT_TEXT)
    return out
