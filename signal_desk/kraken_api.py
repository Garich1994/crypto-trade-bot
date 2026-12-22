"""Экраны «Рынок» и «Анализ» по монетам обхода Kraken (виртуальные фьючерсы агентов). Только владелец, только чтение.

Списки строятся из журнала — последнего обхода (signal_desk.fast_scan), без запросов к бирже; свечи загружаются только
для графика открытой монеты. Карточка — одна строка уровней и причина: разбор ста монет не отправляется в браузер.
"""
from __future__ import annotations

import threading
import time

from signal_desk import engine, overlay, scanner, tfview
from signal_desk import fast_scan as FS
from signal_desk import futures as F
from signal_desk import futures_auto as A
from signal_desk import kraken_public as KP
from signal_desk import kraken_universe as KU

VENUE = "kraken"
CHART_TFS = ("5m", "15m", "1h", "4h", "1d")
CHART_CACHE_MS, CHART_CACHE_MAX = 60_000, 8
STATUS_RANK = {"LONG SETUP": 0, "SHORT SETUP": 0, "BLOCKED BY COSTS": 1, "BLOCKED BY RISK": 2, "WAIT": 3}
KIND_ORDER = {"active": 0, "futures": 1, "cost": 2, "wait": 3}
NOTE = ("Агенты — правила и расчёты (без языковой модели): график, сценарии стратегий, риск и издержки. Сделки — только "
        "виртуальные фьючерсы (демо), заявки брокеру не отправляются.")
_CHART: dict = {}
_CHART_LOCK = threading.Lock()


def scopes() -> dict:
    return {"main": f"Основные {len(F.SYMBOLS)}", "all": f"Топ-{KU.size()} (Kraken)"}


def coins(j, now_ms: int) -> list[dict]:
    """Монеты обхода в порядке списка. Разбор ТФ, чья свеча уже не последняя, не показывается как текущий."""
    market, fast, out = (j.get_cache(FS.MARKET) or {}).get("body") or {}, j.fast_states(), []
    for s in KU.symbols(j):
        m = market.get(s) or {}
        tfs = {tf: st for tf, st in (fast.get(s) or {}).items() if now_ms - st["last_close_ms"] < A.FRESH_MS[tf]}
        if not m and not tfs:
            continue                                              # первый обход до монеты ещё не дошёл
        price = m.get("price") or next((st.get("price") for st in tfs.values() if st.get("price")), None)
        out.append({"symbol": s, "base": s.split("/")[0], "price": price, "chg24h_pct": m.get("chg24h_pct"),
                    "liq_usd": m.get("vol_usd"), "spread_bps": m.get("spread_bps"), "state": m.get("state") or FS.OK,
                    "main": s in F.SYMBOLS, "tfs": tfs,
                    "updated_at_ms": max((st["updated_at_ms"] for st in tfs.values()), default=None)})
    return out


def why_skipped(c: dict) -> str | None:
    if c["state"] == FS.WIDE:
        return (f"широкий спред {c['spread_bps']:.0f} б.п. (предел {FS.MAX_SPREAD_BPS:.0f}): тонкий рынок, "
                "разбор на этом проходе пропущен")
    return "нет котировки Kraken: разбор на этом проходе пропущен" if c["state"] == FS.NO_QUOTE else None


def _best(c: dict, tfs) -> tuple:
    """(ТФ, сценарий) — сначала рабочие сценарии торгуемых ТФ, затем не окупающие комиссию."""
    rows = [(STATUS_RANK.get(sc["status"], 3), i, tf, sc) for i, tf in enumerate(tfs)
            if (sc := (c["tfs"].get(tf) or {}).get("scenario"))]
    if not rows:
        return None, None
    _, _, tf, sc = min(rows, key=lambda r: r[:2])
    return tf, sc


def _money(v) -> str:
    if not v:
        return "—"
    return (f"${v / 1e6:.1f} млн" if v >= 999_500 else f"${v / 1e3:.0f} тыс.").replace(".", ",", 1)


def card(c: dict, fstat: dict | None, pos: dict | None, cfg: dict, profile: str) -> dict:
    """Компактная карточка: направление, вход, стоп, цель (по R:R настроек), причина и состояние у агентов."""
    from signal_desk.terminal_api import _move_text, fmt_price
    tf, sc = _best(c, [t for t in A.TFS if t in cfg["tfs"]] + [t for t in A.TFS if t not in cfg["tfs"]])
    kind, direction, entry, stop, take, move, reason = "wait", "—", None, None, None, None, None
    if pos:
        kind, tf, direction = "active", F.scenario_tf(pos["scenario"]), pos["side"]
        entry, stop, take = pos["entry_price"], pos["stop_price"], pos["take_price"]
        reason = "сделка агентов" if pos["source"] == A.SOURCE else "сделка, открытая вручную"
    elif why_skipped(c):
        tf, reason = None, why_skipped(c)
    elif sc:
        direction, entry, stop = sc["direction"], sc["entry"], sc["stop"]
        take = A.target(entry, stop, direction, cfg["rr"])
        reason = sc.get("title") or sc["strategy"]
        if sc["status"] in FS.SETUPS:
            kind = "futures"
            if tf not in cfg["tfs"]:
                kind, reason = "wait", f"{reason}: {tf.upper()} агенты не торгуют (настройки)"
        elif sc["status"] == "BLOCKED BY COSTS":
            kind, reason = "cost", f"{reason}: после издержек не окупает комиссию"
        else:
            reason = f"{reason}: риск вне правил"
    else:
        reason = "условия стратегий не выполнены на закрытых свечах"
    if entry and kind != "active":
        move = A.move_pct(entry, stop, take, direction, cfg["leverage"], profile, cfg["entry"])
    facts = [f"спред {c['spread_bps']:.1f} б.п.".replace(".", ",", 1) if c["spread_bps"] is not None else None,
             f"оборот {_money(c['liq_usd'])}/сутки" if c["liq_usd"] else None]
    return {"symbol": c["symbol"], "base": c["base"], "price": c["price"], "chg24h_pct": c["chg24h_pct"], "kind": kind,
            "venue": VENUE, "tf": tf, "direction": direction.upper(), "entry": fmt_price(entry) if entry else None,
            "stop": fmt_price(stop) if stop else None, "take": fmt_price(take) if take else None,
            "quality": ", ".join(x for x in facts if x), "reason": reason, "move_text": _move_text(move) if move else None,
            "futures": fstat, "updated_at_ms": c["updated_at_ms"], "main": c["main"]}


def agents(j, scope: str, status: str, now_ms: int) -> dict:
    from signal_desk.terminal_api import MAIN_BASES, futures_source_text, live_status
    cfg, sim = A.settings(j), F.FuturesSim(j)
    profile = sim.settings()["profile"]
    board = A.board(j, A.coins_state(j))
    pos = {p["symbol"]: p for p in sim._all("WHERE status IN (?,?)", F.ACTIVE)}  # noqa: SLF001
    cs = coins(j, now_ms)
    cards = [card(c, board.get(c["symbol"]), pos.get(c["symbol"]), cfg, profile) for c in cs]
    rank = {c["symbol"]: (c["spread_bps"] if c["spread_bps"] is not None else 1e9, -(c["liq_usd"] or 0)) for c in cs}
    shown = [c for c in cards if (scope == "all" or c["main"]) and (status == "all" or c["kind"] != "wait")]
    shown.sort(key=lambda c: (KIND_ORDER[c["kind"]], rank[c["symbol"]]))
    by_base = {c["base"]: c for c in cs}
    return {"cards": shown, "hidden_count": len(cards) - len(shown), "venue": VENUE, "scopes": scopes(),
            "live": [live_status(by_base[b]) for b in MAIN_BASES if b in by_base], "futures_auto": bool(cfg["enabled"]),
            "futures_source": futures_source_text({s: t for s, t in j.fast_states().items()}, venue=VENUE),
            "scan": scan_text(j, now_ms), "news": "", "note": NOTE}


def scan_text(j, now_ms: int) -> str:
    """Последний проход самого частого ТФ обхода: сколько монет, сколько прошло фильтр спреда, длительность."""
    tf = FS.scan_tfs(j)[0]
    p = FS.pass_state(j, tf)
    if not p:
        return "Первый обход монет ещё не начался."
    head = f"Обход {tf.upper()}: монет {p['coins']}, прошли фильтр спреда {p['passed']} (шире {FS.MAX_SPREAD_BPS:.0f} б.п. — {p['wide']})"
    if FS.running(j, tf, now_ms):
        return head + ", идёт сейчас."
    return head + (f", {p['sec']:.0f} с." if p.get("sec") is not None else ", прерван.")


def overview(j, now_ms: int) -> dict:
    rows = []
    for c in coins(j, now_ms):
        best = "WAIT" if why_skipped(c) else min((st.get("status") or "NO DATA" for st in c["tfs"].values()), key=lambda s: STATUS_RANK.get(s, 4), default="NO DATA")
        tfs = {tf: {"status": st.get("status")} for tf, st in c["tfs"].items()}
        rows.append({k: c[k] for k in ("symbol", "base", "price", "chg24h_pct", "liq_usd", "spread_bps", "main", "updated_at_ms")}
                    | {"tfs": tfs, "best": best, "note": why_skipped(c), "thin": c["state"] == FS.WIDE})
    rows.sort(key=lambda r: (STATUS_RANK.get(r["best"], 4) > 0, -(r["liq_usd"] or 0)))    # рабочие сценарии, затем оборот
    return {"coins": rows, "total": len(KU.symbols(j)), "venue": VENUE, "scopes": scopes(), "scan": scan_text(j, now_ms),
            "source": KP.SOURCE_TEXT["kraken"]}


def _rows(sym: str, tf: str, now_ms: int) -> tuple[list, str | None]:
    """Свечи графика по требованию: кэш на минуту, не больше CHART_CACHE_MAX графиков в памяти."""
    hit = _CHART.get((sym, tf))
    if hit and now_ms - hit[0] < CHART_CACHE_MS:
        return hit[1], hit[2]
    feed = KP.Feed()
    got, src = feed.bars_any([sym], tf, now_ms - 700 * engine.TF_MS[tf], now_ms)
    rows, s = got.get(sym) or [], src.get(sym)
    if rows:
        with _CHART_LOCK:
            _CHART.pop((sym, tf), None)
            while len(_CHART) >= CHART_CACHE_MAX:
                _CHART.pop(next(iter(_CHART)))
            _CHART[(sym, tf)] = (now_ms, rows, s)
    return rows, s


def chart(j, uid: int, sym: str, tf: str) -> dict:
    """График монеты обхода: свечи Kraken (или резерва), разметка, вывод и уровни активной сделки агентов."""
    from market_data import source_policy
    now = int(time.time() * 1000)
    with source_policy.owner_scope(uid):
        rows, src = _rows(sym, tf, now)
        q = KP.Feed().orderbooks([sym]).get(sym)
    sp = (q or {}).get("spread_bps")
    sim = F.FuturesSim(j)
    fee = F.fee_profiles()[sim.settings()["profile"]].taker
    an = tfview.analyze(sym, tf, rows, now_ms=now, spread_bps=sp, spread_source="live" if sp is not None else "assumption",
                        fee=fee, venue="Виртуальные фьючерсы (демо)", source=KP.SOURCE_TEXT[src or "kraken"])
    fr = engine.frame(rows[-400:])
    levels = engine.chart_levels(engine.summary(fr, tf)) if len(fr) and an["status"] != "NO DATA" else []
    pos = [{"position_id": p["position_id"], "symbol": sym, "entry_price": p["entry_price"], "stop_price": p["stop_price"],
            "take_price": p["take_price"], "qty": p["qty"], "status": p["status"]}
           for p in sim._all("WHERE symbol=? AND status IN (?,?)", (sym, *F.ACTIVE))]  # noqa: SLF001
    ta = overlay.build(rows, tf, shown=overlay.SHOWN) if rows else {"ok": False, "reason": "нет свечей"}
    return {"symbol": sym, "base": sym.split("/")[0], "tf": tf, "rows": rows[-overlay.SHOWN:],
            "summary": scanner.tf_summary(an), "levels": levels, "positions": pos, "ta": ta,
            "quote": {"bid": q["bid"], "ask": q["ask"], "last": q.get("last"), "received_at": q.get("t_ms")} if q else None,
            "spread_bps": sp, "errors": {}, "tfs": list(CHART_TFS), "live": False, "venue": VENUE,
            "source": KP.SOURCE_TEXT[src] if src else "свечи не получены"}
