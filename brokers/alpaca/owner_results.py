"""Alpaca на панели владельца: два контура, которые никогда не смешиваются.

* ``paper`` — «Alpaca Paper (внешняя демо-торговля)»: сводка paper-счёта (средства, деньги, изменение за день, число
  открытых позиций и заявок, просадка по истории счёта), результат технической проверки исполнения и итоги стратегий
  из журнала исполнителя (автоматическая торговля Alpaca не включена — сделок стратегий нет, это показывается прямо);
* ``shadow`` — «Alpaca Shadow (виртуально)»: книги теневого отдела (контроль и кандидаты), виртуальные позиции,
  P&L, доходность, просадка, Win Rate, PF, ребалансировки и лимиты, которые ограничили целевой портфель.

Сводку paper-счёта обновляет ТОЛЬКО выгрузка (``python -m brokers.mt5.sync export``) — чтением через
:class:`~brokers.alpaca.shadow_desk.ReadOnlyHTTP` (только GET: счёт, позиции, открытые заявки, история средств) в файл
``~/cp-private/alpaca/paper_snapshot.json``; сама сводка для сервера собирается из локальных файлов без сети.
Номер счёта, идентификаторы, ключи и цены за акцию не выгружаются.
"""
from __future__ import annotations

import calendar
import glob
import json
import os
import sqlite3
import time
from pathlib import Path

from brokers.alpaca import shadow_desk as SD
from brokers.alpaca.data import IEX_NOTE, PAPER_BASE
from brokers.alpaca.http import AlpacaHTTPError, AlpacaNetworkError
from brokers.alpaca.paper import FEES_NOTE, PaperLimits
from brokers.guards import alpaca_trading_base

PAPER_LABEL = "Alpaca Paper (внешняя демо-торговля)"
SHADOW_LABEL = "Alpaca Shadow (виртуально)"
SNAPSHOT = "paper_snapshot.json"
PAPER_STALE_S = 3600                  # выгрузка обновляет сводку счёта раз в 15 мин
SHADOW_STALE_S = 26 * 3600            # теневой отдел — раз в день после закрытия биржи
PAPER_READ_PATHS = frozenset({"/v2/account", "/v2/positions", "/v2/orders", "/v2/account/portfolio/history"})
TECH_PREFIX = "tech_exec:"
MAX_POSITIONS = 50


def _iso(t: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


def _ts(iso: str | None) -> float | None:
    if not iso:
        return None
    try:
        return calendar.timegm(time.strptime(iso, "%Y-%m-%dT%H:%M:%SZ"))
    except (TypeError, ValueError):
        return None


def freshness(updated_at: str | None, stale_after_s: int, now: float) -> dict:
    t = _ts(updated_at)
    age = round(now - t) if t is not None else None
    return {"updated_at": updated_at, "age_s": age, "stale_after_s": stale_after_s,
            "stale": True if age is None else age > stale_after_s}


def _ro(path: Path) -> sqlite3.Connection | None:
    if not path or not Path(path).exists():
        return None
    con = sqlite3.connect(f"{Path(path).resolve().as_uri()}?mode=ro", uri=True, timeout=10)
    con.row_factory = sqlite3.Row
    return con


def _f(x) -> float | None:
    try:
        return float(x) if x not in (None, "") else None
    except (TypeError, ValueError):
        return None


def _write(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, path)


# ============================================================================================ снимок paper-счёта
def refresh_paper_snapshot(http, alpaca_dir: Path, *, env=None, clock=time.time) -> dict:
    """Чтение paper-счёта (только GET, белый список адресов) → снимок без номера счёта и идентификаторов."""
    ro = SD.ReadOnlyHTTP(http, PAPER_READ_PATHS)
    base = alpaca_trading_base(PAPER_BASE, env=env, require_enabled=False)
    snap: dict = {"fetched_at": _iso(clock()), "status": "ok"}
    try:
        a = ro.call("GET", f"{base}/v2/account") or {}
        positions = ro.call("GET", f"{base}/v2/positions") or []
        orders = ro.call("GET", f"{base}/v2/orders", params={"status": "open", "limit": 500}) or []
    except (AlpacaHTTPError, AlpacaNetworkError) as e:
        snap.update(status="unavailable", detail=type(e).__name__ + (f" {e.status}" if hasattr(e, "status") else ""))
        _write(Path(alpaca_dir) / SNAPSHOT, snap)
        return snap
    eq, last = _f(a.get("equity")), _f(a.get("last_equity"))
    snap.update({
        "account_status": a.get("status"), "currency": a.get("currency"),
        "trading_blocked": bool(a.get("trading_blocked") or a.get("account_blocked")),
        "equity_usd": eq, "cash_usd": _f(a.get("cash")), "last_equity_usd": last,
        "buying_power_usd": _f(a.get("buying_power")),
        "day_change_usd": round(eq - last, 2) if eq is not None and last is not None else None,
        "day_change_pct": round((eq - last) / last * 100, 4) + 0.0 if eq is not None and last else None,
        "positions_open": len(positions), "orders_open": len(orders),
        "positions": [{"symbol": p.get("symbol"), "side": p.get("side"), "qty": _f(p.get("qty")),
                       "value_usd": _f(p.get("market_value")), "unrealized_usd": _f(p.get("unrealized_pl"))}
                      for p in positions[:MAX_POSITIONS]]})
    try:
        h = ro.call("GET", f"{base}/v2/account/portfolio/history", params={"period": "1M", "timeframe": "1D"}) or {}
        curve = [float(x) for x in (h.get("equity") or []) if x not in (None, 0, "")]
        stamps = [int(x) for x in (h.get("timestamp") or [])]
        snap["history"] = {"period": "1M", "points": len(curve),
                           "max_drawdown_pct": SD._dd(curve) if curve else None,
                           "return_pct": round((curve[-1] - curve[0]) / curve[0] * 100, 4) if len(curve) > 1 else None,
                           "from": _iso(stamps[0])[:10] if stamps else None,
                           "to": _iso(stamps[-1])[:10] if stamps else None}
    except (AlpacaHTTPError, AlpacaNetworkError, TypeError, ValueError) as e:
        snap["history"] = {"status": "unavailable", "detail": type(e).__name__}
    _write(Path(alpaca_dir) / SNAPSHOT, snap)
    return snap


def refresh_from_private(private_root: Path, *, clock=time.time) -> dict:
    """Ключи — существующим загрузчиком (scripts/alpaca_probe.py). Нет ключей — честный статус, без исключения."""
    from brokers.alpaca.http import AlpacaHTTP, AlpacaNotConfigured, keys_from_env
    from scripts.alpaca_probe import default_env_file, read_env_file
    alpaca_dir = Path(private_root) / "alpaca"
    env = {**os.environ, **read_env_file(default_env_file())}
    try:
        key, secret = keys_from_env(env)
    except AlpacaNotConfigured:
        snap = {"fetched_at": _iso(clock()), "status": "no_keys"}
        _write(alpaca_dir / SNAPSHOT, snap)
        return snap
    try:
        return refresh_paper_snapshot(AlpacaHTTP(key, secret), alpaca_dir, env=env, clock=clock)
    except Exception as e:  # noqa: BLE001 — выгрузка остального не зависит от Alpaca
        snap = {"fetched_at": _iso(clock()), "status": "error", "detail": type(e).__name__}
        _write(alpaca_dir / SNAPSHOT, snap)
        return snap


# ============================================================================================ Alpaca Paper
def techtest_view(alpaca_dir: Path) -> dict:
    files = sorted((Path(f) for f in glob.glob(str(Path(alpaca_dir) / "techtest-*.json"))),
                   key=lambda f: (f.stat().st_mtime, f.name))
    if not files:
        return {"status": "not_run"}
    d = json.loads(files[-1].read_text(encoding="utf-8"))
    checks = d.get("checks") or []
    close = next((c.get("detail") or {} for c in checks if c.get("name") == "close_reconciled"), {})
    stamp = str(d.get("stamp") or "")
    ran = (f"{stamp[:4]}-{stamp[4:6]}-{stamp[6:8]}T{stamp[9:11]}:{stamp[11:13]}:{stamp[13:15]}Z"
           if len(stamp) == 15 else None)
    out = {"status": "passed" if d.get("passed") else "failed", "ran_at": ran, "symbol": d.get("symbol"),
           "checks_ok": sum(1 for c in checks if c.get("ok")), "checks_total": len(checks),
           "checks": [{"name": c.get("name"), "ok": bool(c.get("ok"))} for c in checks],
           "failed_at": d.get("failed_at"), "latency_open_s": d.get("latency_open_s"),
           "latency_close_s": d.get("latency_close_s"), "close_check_gross_usd": close.get("gross_pnl_usd"),
           "fees_usd": close.get("fees_usd"), "tech_trades": None, "tech_trades_gross_usd": None,
           "note": "Технические сделки проверяют механику исполнения (открытие со стопом и тейком, дубликат, "
                   "перезапуск, закрытие, аварийная остановка), а не стратегию; в результаты стратегий не входят."}
    con = _ro(Path(alpaca_dir) / "tech_exec.db")
    if con is not None and stamp:
        try:
            rows = [dict(r) for r in con.execute("SELECT decision_id, side, qty, state, entry_price, exit_price FROM "
                                                 "intents WHERE decision_id LIKE ?", (f"{TECH_PREFIX}%:{stamp}:%",))]
        finally:
            con.close()
        closed = [r for r in rows if r["state"] == "closed" and r["entry_price"] is not None
                  and r["exit_price"] is not None]
        out["tech_trades"] = len(closed)
        out["tech_trades_gross_usd"] = round(sum((r["exit_price"] - r["entry_price"]) * r["qty"]
                                                 * (1 if r["side"] == "buy" else -1) for r in closed), 2)
    return out


def strategies_view(ledger: Path) -> dict:
    """Итоги стратегий из журнала исполнителя Alpaca Paper (технические сделки исключены)."""
    con = _ro(ledger)
    if con is None:
        return {"status": "not_activated",
                "detail": "автоматическая торговля Alpaca Paper не включена — сделок стратегий нет"}
    try:
        rows = [dict(r) for r in con.execute("SELECT decision_id, strategy, side, qty, state, entry_price, exit_price, "
                                             "exit_reason FROM intents ORDER BY created_ms")]
    finally:
        con.close()
    rows = [r for r in rows if not str(r["decision_id"]).startswith(TECH_PREFIX)]
    groups: dict[str, dict] = {}
    for r in rows:
        g = groups.setdefault(r["strategy"], {"strategy": r["strategy"], "nets": [], "open_positions": 0})
        if r["state"] == "closed" and r["entry_price"] is not None and r["exit_price"] is not None:
            g["nets"].append((r["exit_price"] - r["entry_price"]) * r["qty"] * (1 if r["side"] == "buy" else -1))
        elif r["state"] in ("open", "closing_unknown"):
            g["open_positions"] += 1
    out = []
    for g in groups.values():
        nets = g.pop("nets")
        gw, gl = sum(x for x in nets if x > 0), -sum(x for x in nets if x < 0)
        out.append({**g, "trades": len(nets), "wins": sum(1 for x in nets if x > 0),
                    "losses": sum(1 for x in nets if x <= 0), "net_usd": round(sum(nets), 2),
                    "win_rate": round(sum(1 for x in nets if x > 0) / len(nets), 3) if nets else None,
                    "profit_factor": round(gw / gl, 3) if gl > 0 else None})
    nets_all = [s["net_usd"] for s in out]
    return {"status": "ok", "by_strategy": out, "trades": sum(s["trades"] for s in out),
            "net_usd": round(sum(nets_all), 2), "open_positions": sum(s["open_positions"] for s in out)}


def paper_view(private_root: Path, *, now: float | None = None, env=None) -> dict:
    now = time.time() if now is None else now
    e = env if env is not None else os.environ
    alpaca_dir = Path(private_root) / "alpaca"
    snap_path = alpaca_dir / SNAPSHOT
    snap = json.loads(snap_path.read_text(encoding="utf-8")) if snap_path.exists() else {"status": "no_data"}
    data_dir = Path(e.get("BROKERS_DATA_DIR") or Path(private_root) / "brokers")
    return {"contour": "alpaca_paper", "label": PAPER_LABEL, "external": True, "real_money": False,
            "status": "ok",
            "execution": "enabled" if (e.get("ALPACA_PAPER_EXECUTION") or "").strip() == "1" else "not_activated",
            "balance": snap, **freshness(snap.get("fetched_at"), PAPER_STALE_S, now),
            "techtest": safe(techtest_view, alpaca_dir),
            "strategies": safe(strategies_view, data_dir / "alpaca_paper.db"),
            "fees_note": FEES_NOTE, "data_note": IEX_NOTE,
            "note": "Внешний учебный счёт Alpaca Paper: деньги учебные, реальных денег нет. Номер счёта не показывается."}


# ============================================================================================ Alpaca Shadow
def shadow_view(path: Path, *, now: float | None = None) -> dict:
    now = time.time() if now is None else now
    base = {"contour": "alpaca_shadow", "label": SHADOW_LABEL, "virtual": True,
            "note": "Виртуальные заявки и исполнения по открытию следующей сессии с моделью издержек; заявок брокеру "
                    "нет. Не доказательство прибыльности. Контрольная стратегия — эталон для будущих кандидатов."}
    con = _ro(path)
    if con is None:
        return {**base, "status": "no_journal", **freshness(None, SHADOW_STALE_S, now)}
    try:
        s = SD.summarize(con, now=now)
    finally:
        con.close()
    L = PaperLimits.owner()
    runs = s.get("runs") or {}
    return {**base, "status": "ok", **s, **freshness(runs.get("last_ok_at"), SHADOW_STALE_S, now),
            "limits": {"max_open_positions": L.max_open_positions, "max_position_usd": L.max_position_usd,
                       "max_position_pct": L.max_position_pct, "max_daily_loss_usd": L.max_daily_loss_usd,
                       "daily_loss_pct": L.daily_loss_pct},
            "paper_transfer_blockers": list(SD.PAPER_TRANSFER_BLOCKERS),
            "costs_note": SD.CostModel().note, "data_note": IEX_NOTE,
            "universe_info": SD.UNIVERSE_INFO}


def safe(fn, *a, **kw):
    """Новый раздел не ломает выгрузку: ошибка — «нет данных» с причиной, а не ноль."""
    try:
        return fn(*a, **kw)
    except Exception as e:  # noqa: BLE001
        return {"status": "error", "detail": type(e).__name__}


def section(private_root: Path, *, now: float | None = None, env=None) -> dict:
    """Раздел сводки ``alpaca``: два контура раздельно; ошибка одного не мешает другому."""
    return {"paper": safe(paper_view, private_root, now=now, env=env),
            "shadow": safe(shadow_view, Path(private_root) / "alpaca" / "shadow_desk.db", now=now)}
