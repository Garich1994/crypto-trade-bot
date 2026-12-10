"""Результаты для владельца в сводке MT5: три контура, которые никогда не смешиваются.

* ``desk.trades`` — внешняя демо-торговля у брокера (контур ``demo_exec``): позиции отдела из журнала исполнения
  демо-движка и сделок брокера — открытые и закрытые, причина открытия (обоснование решения отдела) и причина
  закрытия (причина сделки у брокера: SL, TP, stop-out, вручную; для прежних записей — журнал событий и цена
  закрытия), результаты по стратегиям;
* ``shadow`` — Shadow Trading (контур ``shadow``): ВИРТУАЛЬНЫЕ позиции из журнала shadow.db, заявок брокеру нет;
  агрегаты «семейство × ТФ × сопровождение», топ по числу закрытых сделок и итоги;
* ``agents_activity`` — активность программных агентов: цепочка отдела, проходы Shadow, пакеты исследования.

Исторические тесты и исследования (контур research) остаются в прежних полях сводки (results, trials …).

Только чтение личных баз (SQLite ``mode=ro``) — без терминала MT5, без заявок, без записи. В выгрузку не попадают
цены (вход, SL/TP, котировки), номер счёта, логин, имя сервера и тикеты: план сделки показывается в R
(стоп = 1R, цель = R:R), результат — в $ и R. Так сводку принимает приёмник на сервере (запрет цен и SL/TP).
"""
from __future__ import annotations

import calendar
import glob
import json
import sqlite3
import time
from pathlib import Path

DEMO_LABEL = "Внешняя демо-торговля у брокера (MT5 Demo): реальные заявки на демо-счёте, деньги учебные"
SHADOW_LABEL = "Shadow Trading: виртуальные позиции, заявок брокеру нет"
RESEARCH_LABEL = "Исторические тесты и исследования: расчёт на истории, не сделки"
MAX_POSITIONS = 200
SHADOW_TOP = 40
TF_ORDER = ("5m", "15m", "30m", "1h", "4h", "1d", "1w")
#: MT5 DEAL_REASON_*: 0 клиент, 1 мобильный, 2 веб, 3 советник (отдел), 4 SL, 5 TP, 6 stop-out, 7 ролловер, 8 вариационная
#: маржа, 9 сплит
DEAL_REASON = {0: "manual", 1: "manual", 2: "manual", 3: "desk", 4: "sl", 5: "tp", 6: "stop_out"}
CLOSE_RU = {"sl": "стоп-лосс (SL)", "tp": "тейк-профит (TP)", "stop_out": "stop-out брокера (нехватка маржи)",
            "manual": "закрыта вручную в терминале", "desk": "закрыта отделом", "time": "выход по времени",
            "emergency": "аварийная остановка", "other": "закрыта брокером (служебная операция)",
            "unknown": "закрыта у брокера, причина не записана"}


def iso(ms) -> str | None:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(int(ms) / 1000)) if ms else None


def ro(path) -> sqlite3.Connection | None:
    """Только чтение: база не создаётся и не меняется (у отсутствующего файла — None)."""
    p = Path(path) if path else None
    if p is None or not p.exists():
        return None
    con = sqlite3.connect(f"{p.resolve().as_uri()}?mode=ro", uri=True, timeout=10)
    con.row_factory = sqlite3.Row
    return con


def _rows(con, q: str, args=()) -> list[dict]:
    # ошибка чтения не превращается в «пусто»: раздел целиком получает статус error (safe)
    return [dict(r) for r in con.execute(q, args)]


def safe(fn, *a, **kw):
    """Новый раздел не ломает выгрузку: ошибка показывается владельцу как «нет данных», а не как ноль."""
    try:
        return fn(*a, **kw)
    except Exception as e:  # noqa: BLE001
        return {"status": "error", "detail": f"{type(e).__name__}"}


def _server_to_utc(server_name: str | None):
    """Время сделок брокера — время торгового сервера; перевод в UTC по проверенной модели сервера."""
    from brokers.mt5.servertime import ServerTZ
    try:
        tz = ServerTZ(server_name or "")
    except KeyError:
        return None
    return lambda ms: tz.to_utc(int(ms) / 1000) * 1000 + int(ms) % 1000


def _agg(nets: list[float], rs: list[float]) -> dict:
    gw, gl = sum(v for v in nets if v > 0), -sum(v for v in nets if v < 0)
    return {"trades": len(nets), "wins": sum(1 for v in nets if v > 0), "losses": sum(1 for v in nets if v <= 0),
            "win_rate": round(sum(1 for v in nets if v > 0) / len(nets), 3) if nets else None,
            "profit_factor": round(gw / gl, 3) if gl > 0 else None, "net_usd": round(sum(nets), 2),
            "net_r": round(sum(rs), 3) if rs else None,
            "expectancy_r": round(sum(rs) / len(rs), 4) if rs else None}


# ======================================================================================== внешняя демо-торговля
def desk_trades(ledger_path, store, status: dict | None) -> dict:
    """Позиции отдела (открытые и закрытые, последние ≤ 200) и итоги по стратегиям и режимам."""
    con = ro(ledger_path)
    base = {"contour": "demo_exec", "label": DEMO_LABEL, "positions": [], "by_strategy": [], "by_mode": {},
            "note": "Сделка = позиция: вход, частичные и полное закрытие у брокера с комиссией и свопом. Цены не "
                    "выгружаются: стоп = 1R, цель — в R; результат — в $ и R."}
    if con is None:
        return {**base, "status": "no_ledger"}
    st = status or {}
    acc = st.get("account") or {}
    to_utc = _server_to_utc(acc.get("server"))
    try:
        intents = [i for i in _rows(con, "SELECT * FROM intents ORDER BY created_ms")
                   if str(i.get("decision_id") or "").startswith("desk:") and i.get("state") in ("open", "closed",
                                                                                                 "unknown")]
        deals: dict[str, list] = {}
        for x in _rows(con, "SELECT * FROM deals ORDER BY time_ms"):
            deals.setdefault(x.get("tag"), []).append(x)
        closes: dict[str, str] = {}
        for e in _rows(con, "SELECT kind, payload FROM events WHERE kind IN ('close', 'emergency_stop') ORDER BY id"):
            try:
                p = json.loads(e["payload"])
            except (TypeError, ValueError):
                continue
            if e["kind"] == "close" and p.get("decision"):
                closes[p["decision"]] = str(p.get("reason") or "")
    finally:
        con.close()

    out = []
    for it in intents:
        did = it["decision_id"]
        row = store.decision_by_id(did) or {}
        ds = deals.get(it["tag"], [])
        ins = [x for x in ds if x.get("entry") == "in"]
        outs = [x for x in ds if x.get("entry") == "out"]
        try:
            risk = float((json.loads(it.get("risk") or "{}") or {}).get("risk_to_stop") or 0) or None
        except (TypeError, ValueError):
            risk = None
        fill = it.get("price") or (ins[0].get("price") if ins else None)
        sl, tp = it.get("sl"), it.get("tp")
        rr = None
        if fill and sl and tp and abs(fill - sl) > 0:
            rr = round(abs(tp - fill) / abs(fill - sl), 2)
        costs = sum((x.get("commission") or 0) + (x.get("swap") or 0) + (x.get("fee") or 0) for x in ds)
        net = sum((x.get("profit") or 0) for x in ds) + costs
        closed = it["state"] == "closed" and bool(outs)

        def t(x):
            ms = x.get("time_ms")
            return iso(to_utc(ms) if to_utc else ms) if ms else None
        p = {"key": it["tag"], "state": "closed" if closed else ("open" if it["state"] == "open" else "unknown"),
             "mode": row.get("mode") or (did.split(":")[1] if did.count(":") >= 2 else None),
             "strategy": row.get("strategy") or str(it.get("strategy") or "").split("@")[0],
             "hypothesis_id": row.get("hypothesis_id"), "tf": row.get("tf"), "regime": row.get("regime"),
             "symbol": it["symbol"], "side": it["side"], "volume": it.get("volume"),
             "opened_at": t(ins[0]) if ins else iso(it.get("created_ms")),
             "closed_at": t(outs[-1]) if closed else None,
             "risk_usd": round(risk, 2) if risk else None, "target_rr": rr,
             "result_usd": round(net, 2) if closed else (round(net, 2) if outs else None),
             "result_r": round(net / risk, 3) if (closed and risk) else None,
             "costs_usd": round(costs, 2) if ds else None,
             "open_reason": str(it.get("reason") or "")[:400]}
        if closed:
            p.update(_close_reason(outs[-1], closes.get(did), fill, sl, tp))
        elif outs:
            p["note"] = "частично закрыта: в результате — только зафиксированная часть"
        out.append(p)

    out.sort(key=lambda p: p["opened_at"] or "", reverse=True)
    opened = [p for p in out if p["state"] != "closed"]
    shown = opened + [p for p in out if p["state"] == "closed"][:max(0, MAX_POSITIONS - len(opened))]

    eq = acc.get("equity")
    closed_all = [p for p in out if p["state"] == "closed"]
    total = sum(p["result_usd"] for p in closed_all)
    base_eq = (float(eq) - total) if eq else None

    def pct(v):
        return round(v / base_eq * 100, 4) if base_eq and base_eq > 0 else None
    groups: dict[tuple, list] = {}
    for p in out:
        groups.setdefault((p["mode"], p["strategy"], p["hypothesis_id"], p["tf"]), []).append(p)
    by_strategy = []
    for (mode, strat, hid, tf), ps in groups.items():
        cl = [p for p in ps if p["state"] == "closed"]
        a = _agg([p["result_usd"] for p in cl], [p["result_r"] for p in cl if p["result_r"] is not None])
        by_strategy.append({"mode": mode, "strategy": strat, "hypothesis_id": hid, "tf": tf, **a,
                            "return_pct": pct(a["net_usd"]),
                            "open_positions": sum(1 for p in ps if p["state"] != "closed")})
    by_strategy.sort(key=lambda s: (s["mode"] or "", -s["trades"], s["strategy"] or ""))
    by_mode = {}
    for m in ("experimental", "validated"):
        cl = [p for p in closed_all if p["mode"] == m]
        a = _agg([p["result_usd"] for p in cl], [p["result_r"] for p in cl if p["result_r"] is not None])
        by_mode[m] = {**a, "return_pct": pct(a["net_usd"]),
                      "open_positions": sum(1 for p in opened if p["mode"] == m)}
    return {**base, "status": "ok", "positions": shown, "positions_total": len(out), "open_total": len(opened),
            "closed_total": len(closed_all), "by_strategy": by_strategy, "by_mode": by_mode,
            **_drawdown(closed_all, base_eq), "return_pct": pct(total) if closed_all else None,
            "net_usd": round(total, 2) if closed_all else None,
            "time_basis": "utc" if to_utc else "server_time_unconverted"}


def _drawdown(closed: list[dict], base_eq: float | None) -> dict:
    """Максимальная просадка по закрытым сделкам в порядке закрытия: $ от пика накопленного результата и % от средств
    на пике (база — средства до этих сделок). Открытые позиции не входят."""
    seq = sorted(closed, key=lambda p: p.get("closed_at") or "")
    cum = peak = mdd = 0.0
    mdd_pct = 0.0
    for p in seq:
        cum += p["result_usd"] or 0.0
        peak = max(peak, cum)
        mdd = max(mdd, peak - cum)
        if base_eq and base_eq > 0:
            mdd_pct = max(mdd_pct, (peak - cum) / (base_eq + peak) * 100)
    return {"max_drawdown_usd": round(mdd, 2) if seq else None,
            "max_drawdown_pct": round(mdd_pct, 4) if seq and base_eq and base_eq > 0 else None}


def _close_reason(last_out: dict, event_reason: str | None, fill, sl, tp) -> dict:
    code = DEAL_REASON.get(last_out.get("reason")) if last_out.get("reason") is not None else None
    if code is None and last_out.get("reason") is not None:
        code = "other"
    if code is not None and code != "desk":
        return {"close_code": code, "close_reason": CLOSE_RU[code], "close_basis": "broker"}
    if event_reason is not None:                         # заявка закрытия от отдела: причина из журнала событий
        low = event_reason.lower()
        c = "time" if "времен" in low else "emergency" if "emergency" in low or "аварий" in low else "desk"
        return {"close_code": c, "close_reason": event_reason[:200] or CLOSE_RU[c], "close_basis": "journal"}
    if code == "desk":
        return {"close_code": "desk", "close_reason": CLOSE_RU["desk"], "close_basis": "broker"}
    px = last_out.get("price")
    if px and fill and sl and abs(fill - sl) > 0:                # прежние записи без причины: по цене закрытия
        tol = 0.15 * abs(fill - sl)
        if abs(px - sl) <= tol:
            return {"close_code": "sl", "close_reason": CLOSE_RU["sl"] + " — по цене закрытия", "close_basis": "price"}
        if tp and abs(px - tp) <= tol:
            return {"close_code": "tp", "close_reason": CLOSE_RU["tp"] + " — по цене закрытия", "close_basis": "price"}
    return {"close_code": "unknown", "close_reason": CLOSE_RU["unknown"], "close_basis": "none"}


# ======================================================================================== Shadow Trading
SHADOW_STALE_S = 3600                 # проход Shadow — раз в 15 минут; старше часа — «данные устарели»
SHADOW_RISK_USD = 25.0                # = brokers.mt5.shadow.analytics.RISK_USD (тест следит за совпадением)
OLD_MODEL_LABEL = "устаревшая модель, ограниченная достоверность"
CURRENT_MODEL_LABEL = "текущая модель"
#: известные ограничения версий, если в журнале нет таблицы model_versions с описанием
KNOWN_LIMITATIONS = {"p2-shadow-1": "известные ограничения модели: заглядывание вперёд (look-ahead) в части расчётов — "
                                    "результаты ограниченно достоверны"}
_AGG = ("COUNT(CASE WHEN t.status='closed' THEN 1 END) AS closed_trades, "
        "COUNT(CASE WHEN t.status='open' THEN 1 END) AS open_positions, "
        "COUNT(CASE WHEN t.status='closed' AND t.r>0 THEN 1 END) AS wins, "
        "SUM(CASE WHEN t.status='closed' AND t.r>0 THEN t.r ELSE 0 END) AS gw, "
        "SUM(CASE WHEN t.status='closed' AND t.r<0 THEN -t.r ELSE 0 END) AS gl, "
        "SUM(CASE WHEN t.status='closed' THEN t.r END) AS net_r, "
        "COUNT(DISTINCT CASE WHEN t.status='closed' THEN t.cluster END) AS effective_n")


def freshness(updated_at: str | None, stale_after_s: int, now: float) -> dict:
    t = calendar.timegm(time.strptime(updated_at, "%Y-%m-%dT%H:%M:%SZ")) if updated_at else None
    age = round(now - t) if t is not None else None
    return {"updated_at": updated_at, "age_s": age, "stale_after_s": stale_after_s,
            "stale": True if age is None else age > stale_after_s}


def _model_versions(con) -> tuple[dict, str | None]:
    """Таблица model_versions (может отсутствовать; схема — у отдела Shadow): версия → ограничения; текущая — по флагу."""
    cols = [r[1] for r in con.execute("PRAGMA table_info(model_versions)").fetchall()]
    vcol = next((c for c in ("version", "model_version", "name") if c in cols), None)
    if not vcol:
        return {}, None
    lim = next((c for c in ("limitations", "limitations_text", "known_limitations", "limitation", "note", "notes",
                            "description") if c in cols), None)
    flag = next((c for c in ("is_current", "current", "active", "is_active") if c in cols), None)
    out, current = {}, None
    for r in _rows(con, "SELECT * FROM model_versions"):
        v = str(r[vcol])
        st = str(r.get("status") or "").lower()
        out[v] = {"limitations": str(r[lim])[:400] if lim and r.get(lim) else None,
                  "deprecated": st in ("deprecated", "obsolete", "superseded", "old", "retired")}
        if (flag and r.get(flag) not in (None, 0, "0", "", False)) or st in ("current", "active"):
            current = v
    return out, current


def _max_dd_r(rs: list[float]) -> float | None:
    if not rs:
        return None
    cum = peak = mdd = 0.0
    for r in rs:
        cum += r
        peak = max(peak, cum)
        mdd = max(mdd, peak - cum)
    return round(mdd, 3)


def _shadow_version(con, version: str, *, full: bool) -> dict:
    def q(cols: tuple) -> list[dict]:
        sel = "".join(f"t.{c} AS {c}, " for c in cols)
        grp = ("GROUP BY " + ", ".join(f"t.{c}" for c in cols)) if cols else ""
        return [_fin(r) for r in _rows(con, f"SELECT {sel}{_AGG} FROM trades t JOIN variants v ON "
                                            "v.variant_id=t.variant_id WHERE t.contour='shadow' AND v.version=? AND "
                                            f"(t.status<>'closed' OR t.r IS NOT NULL) {grp}", (version,))]
    totals = (q(()) or [{}])[0]
    by_tf, by_policy, by_family = q(("tf",)), q(("policy",)), q(("family",))
    by_tf.sort(key=lambda r: TF_ORDER.index(r["tf"]) if r["tf"] in TF_ORDER else len(TF_ORDER))
    by_family.sort(key=lambda r: (-r["closed_trades"], r["family"]))
    rs = [r["r"] for r in _rows(con, "SELECT t.r AS r FROM trades t JOIN variants v ON v.variant_id=t.variant_id "
                                     "WHERE t.contour='shadow' AND v.version=? AND t.status='closed' AND t.r IS NOT "
                                     "NULL ORDER BY t.exit_t, t.trade_id", (version,))]
    var = _rows(con, "SELECT COUNT(*) AS n, COUNT(DISTINCT family) AS families, MIN(registered_at) AS first_at, "
                     "MAX(registered_at) AS last_at FROM variants WHERE contour='shadow' AND version=?", (version,))[0]
    net = totals.get("net_r")
    out = {"version": version, "totals": totals, "by_tf": by_tf, "by_policy": by_policy, "by_family": by_family,
           "variants": {"n": var["n"], "families": var["families"]},
           "registered_from": iso(var["first_at"] * 1000) if var["first_at"] else None,
           "registered_to": iso(var["last_at"] * 1000) if var["last_at"] else None,
           "max_drawdown_r": _max_dd_r(rs), "net_usd_at_25": round(net * SHADOW_RISK_USD, 2) if net is not None else None}
    if full:
        rows = q(("family", "tf", "policy"))
        rows.sort(key=lambda r: (-r["closed_trades"], -r["open_positions"], r["family"], r["tf"], r["policy"]))
        out.update(top=rows[:SHADOW_TOP], rows_total=len(rows))
    return out


def shadow_view(path, *, now: float | None = None) -> dict:
    """Виртуальные результаты Shadow (только контур shadow; пересчитываемый replay сюда не включён) по версиям модели:
    текущая версия — в прежних полях (totals, by_tf …) и первой в ``versions``; прежние — с пометкой
    «устаревшая модель, ограниченная достоверность». Таблица model_versions может отсутствовать."""
    base = {"contour": "shadow", "label": SHADOW_LABEL, "virtual": True,
            "note": "Виртуальные позиции по новым закрытым барам после регистрации варианта. Варианты одной сделки "
                    "(R:R, сопровождение) не независимы — смотрите число независимых наблюдений. Не доказательство "
                    "прибыльности; заявок брокеру нет. Деньги — условно при риске $25 на сделку; доходности в % нет: "
                    "у виртуальных вариантов нет капитала."}
    con = ro(path)
    now = time.time() if now is None else now
    if con is None:
        return {**base, "status": "no_journal", **freshness(None, SHADOW_STALE_S, now)}
    try:
        meta, flagged = _model_versions(con)
        vrows = _rows(con, "SELECT version, MAX(registered_at) AS last_at FROM variants WHERE contour='shadow' "
                           "GROUP BY version")
        known = {r["version"]: r["last_at"] or 0 for r in vrows}
        current = flagged if flagged in known else (max(known, key=lambda v: (known[v], v)) if known else None)
        order = ([current] if current else []) + sorted((v for v in known if v != current),
                                                        key=lambda v: (-known[v], v))
        versions = []
        for v in order:
            x = _shadow_version(con, v, full=v == current)
            m = meta.get(v) or {}
            old = v != current
            x.update(current=not old, label=OLD_MODEL_LABEL if old else CURRENT_MODEL_LABEL,
                     limitations=m.get("limitations") or KNOWN_LIMITATIONS.get(v),
                     reliability="limited" if (old or m.get("deprecated")) else "normal")
            versions.append(x)
        runs = _rows(con, "SELECT started_at, finished_at, note FROM runs WHERE contour='shadow' "
                          "ORDER BY started_at DESC LIMIT 200")
    finally:
        con.close()
    cur = versions[0] if versions else {"totals": {}, "by_tf": [], "by_policy": [], "top": [], "rows_total": 0,
                                        "variants": {}}
    day0 = int(now // 86400 * 86400)
    last = runs[0] if runs else None
    last_note = {}
    if last and last.get("note"):
        try:
            last_note = json.loads(last["note"])
        except ValueError:
            last_note = {}
    fin = next((r for r in runs if r.get("finished_at")), None)
    return {**base, "status": "ok", "current_version": current, "model_versions_table": bool(meta),
            "totals": cur["totals"], "by_tf": cur["by_tf"], "by_policy": cur["by_policy"],
            "top": cur.get("top") or [], "rows_total": cur.get("rows_total", 0),
            "top_rule": f"первые {SHADOW_TOP} строк по числу закрытых виртуальных сделок (не по прибыли)",
            "variants": cur.get("variants") or {}, "versions": versions,
            **freshness(iso(fin["finished_at"] * 1000) if fin else None, SHADOW_STALE_S, now),
            "runs": {"last_started_at": iso(last["started_at"] * 1000) if last else None,
                     "last_finished_at": iso(last["finished_at"] * 1000) if last and last.get("finished_at") else None,
                     "last_closed_this_pass": last_note.get("closed_trades_this_pass"),
                     "passes_today": sum(1 for r in runs if r["started_at"] >= day0),
                     "unfinished_today": sum(1 for r in runs if r["started_at"] >= day0 and not r.get("finished_at"))}}


def _fin(r: dict) -> dict:
    gw, gl, n = r.pop("gw") or 0.0, r.pop("gl") or 0.0, r["closed_trades"]
    net = r.get("net_r")
    r["win_rate"] = round(r["wins"] / n, 3) if n else None
    r["losses"] = n - r["wins"]
    r["profit_factor"] = round(gw / gl, 3) if gl > 0 else None
    r["net_r"] = round(net, 3) if net is not None else None
    r["expectancy_r"] = round(net / n, 4) if n and net is not None else None
    return r


# ======================================================================================== активность агентов
def research_batches(private: Path, lab_path=None, *, keep: int = 6) -> dict:
    files = [Path(f) for f in glob.glob(str(Path(private) / "research" / "report-*.json"))
             if "scratch" not in Path(f).name]
    files.sort(key=lambda f: (f.stat().st_mtime, f.name), reverse=True)
    batches = []
    for f in files[:keep]:
        try:
            d = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        tr = d.get("trials") or {}
        tr = tr.get("after") or tr
        by: dict[str, int] = {}
        for r in d.get("results") or []:
            by[str(r.get("status"))] = by.get(str(r.get("status")), 0) + 1
        parts = f.stem.split("-")
        batches.append({"batch": parts[1] if len(parts) > 3 else "base", "generated_at": d.get("generated_at"),
                        "methodology": d.get("methodology"), "studies": len(d.get("results") or []),
                        "by_status": by, "trials_total": tr.get("total_trials_lower_bound")})
    hyp: dict[str, int] | None = None                           # нет реестра — «нет данных», а не пусто
    con = ro(lab_path) if lab_path else None
    if con is not None:
        try:
            hyp = {r["status"]: r["n"] for r in _rows(con, "SELECT status, COUNT(*) AS n FROM hypotheses GROUP BY status")}
        except sqlite3.Error:
            hyp = None
        finally:
            con.close()
    trials = next((b["trials_total"] for b in batches if b["trials_total"] is not None), None)
    return {"contour": "research", "label": RESEARCH_LABEL, "last_report_at": batches[0]["generated_at"] if batches
            else None, "reports_total": len(files), "trials_total": trials, "hypotheses_by_status": hyp,
            "batches": batches}


def desk_agents(store, status: dict | None, *, status_age_s: int | None = None, now: float | None = None) -> dict:
    st = status or {}
    now_ms = int((time.time() if now is None else now) * 1000)
    since = now_ms - 86_400_000
    errs = [e for e in store.errors(500) if e["ts_ms"] >= since]
    decs = [d for d in store.decisions(limit=5000) if d["ts_ms"] >= since]
    by: dict[str, int] = {}
    for d in decs:
        k = "opened" if d["outcome"] == "open" else d["outcome"]
        by[k] = by.get(k, 0) + 1
    return {"last_step": st.get("ts_utc"), "status_age_s": status_age_s, "mode": st.get("mode"),
            "risk_engine": st.get("risk_engine") or "v1", "stopped": st.get("stopped"),
            "cycle_errors": len(st.get("errors") or []), "errors_24h": len(errs), "decisions_24h": len(decs),
            "outcomes_24h": by, "kill_switch_engaged": bool((st.get("kill_switch") or {}).get("engaged")),
            "chain_length": len(st.get("chain") or [])}


def agents_activity(private: Path, store, status: dict | None, *, lab_path=None, shadow: dict | None = None,
                    status_age_s: int | None = None, alpaca_shadow: dict | None = None) -> dict:
    sh = shadow if isinstance(shadow, dict) else {}
    ash = alpaca_shadow if isinstance(alpaca_shadow, dict) else {}
    return {"desk": safe(desk_agents, store, status, status_age_s=status_age_s),
            "shadow": {"status": sh.get("status"), **(sh.get("runs") or {}),
                       "current_version": sh.get("current_version"),
                       "open_positions": (sh.get("totals") or {}).get("open_positions"),
                       "closed_trades": (sh.get("totals") or {}).get("closed_trades")},
            "alpaca_shadow": {"status": ash.get("status"), **(ash.get("runs") or {}),
                              "books": len(ash.get("books") or []), "stale": ash.get("stale"),
                              "core_books": len((ash.get("core") or {}).get("books") or [])},
            "research": safe(research_batches, private, lab_path),
            "note": "Все агенты — программные алгоритмы на ПК владельца; LLM в торговых решениях не участвует."}
