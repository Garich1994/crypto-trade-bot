"""Ворота Shadow → внешний демо-эксперимент (Gate g1). Только чтение журнала Shadow; заявок, допусков и параметров
стратегий не меняет. Решение о любом внешнем допуске принимает владелец.

Критерии зарегистрированы ДО первого применения (docs/SHADOW_GATE.md) и меняются только новой версией GATE_VERSION.

Единица — вариант текущей модели Shadow (семейство × таймфрейм × правило ведения), контур shadow, закрытые
сделки, R после издержек (спред, проскальзывание, комиссия, своп уже в R — policies.simulate_policy).

Статусы:
* observe      — наблюдение: мало сделок или торговых дней;
* reject       — отклонено: ожидание отрицательно с уверенностью или после большой выборки;
* candidate    — кандидат на ограниченный внешний демо-эксперимент: положительный результат в ДВУХ независимых
                 (последовательных) окнах, запас по издержкам, просадка и концентрация под контролем;
* confirmed    — подтверждено: только на сделках ПОСЛЕ даты, когда вариант впервые стал кандидатом (независимая
                 выборка), с поправкой Holm на число одновременно подтверждаемых вариантов.

Экспериментальный допуск — не доказательство прибыльности. Подбор параметров после убыточных сделок здесь
невозможен: ворота только читают итоги замороженных вариантов.
"""
from __future__ import annotations

import json
import os
import time
from collections import Counter, defaultdict
from pathlib import Path

import numpy as np

from strategy_lab import stats as st

GATE_VERSION = "g1"

# --- критерии g1 (не менять без новой версии) ---------------------------------------------------------------------
OBS_MIN_TRADES = 40             # меньше — только наблюдение
OBS_MIN_DAYS = 10               # разных торговых дней (UTC) со входами
WINDOW_MIN_TRADES = 20          # в каждом из двух последовательных окон
CAND_MIN_EXP_R = 0.10           # ожидание всей выборки, R
CAND_MIN_PF = 1.15
CAND_COST_STRESS = 1.5          # издержки × 1.5: ожидание − 0.5·средние издержки > 0
CAND_MAX_DD_R = 12.0
CAND_MAX_TOP_SHARE = 0.35       # доля лучшей сделки в чистом R
CAND_MIN_CONTEXTS = 2           # разных сессий или режимов рынка с ≥ 5 сделками
REJ_CI_TRADES = 40              # отклонение: верх ДИ ожидания < 0
REJ_LARGE_TRADES = 80           # или ожидание ≤ 0 на большой выборке
CONF_MIN_TRADES = 100           # после даты кандидата
CONF_MIN_DAYS = 20
CONF_MIN_PF = 1.2
CONF_ALPHA = 0.05               # Holm по всем вариантам, проверяемым на подтверждение
#: Правила, внешний допуск которых владелец отозвал 2026-12-10: повторно — только с новым обоснованием.
REVOKED = {("volatility_breakout", "1d"), ("supply_demand", "1d")}

SESSIONS = (("asia", 0, 7), ("london", 7, 13), ("new_york", 13, 21), ("late", 21, 24))


def session(t: int) -> str:
    h = time.gmtime(int(t)).tm_hour
    return next(name for name, a, b in SESSIONS if a <= h < b)


def asset_class(symbol: str) -> str:
    s = symbol.upper()
    if s.startswith(("XAU", "XAG", "XPT", "XPD")):
        return "metals"
    if s.startswith(("BTC", "ETH", "LTC", "XRP")):
        return "crypto"
    if len(s) == 6 and s.isalpha():
        return "fx"
    return "index_other"


def _r(trades) -> np.ndarray:
    return np.array([t["r"] for t in trades], float)


def _stats(trades: list[dict], *, ci: bool = False) -> dict:
    rs = _r(trades)
    s = st.summarize(rs, n_boot=1000 if ci and len(rs) >= 2 else 0)
    pf = s["profit_factor"]
    return {"trades": len(rs), "win_rate": None if s["win_rate"] is None else round(s["win_rate"], 3),
            "expectancy_r": None if s["expectancy_r"] is None else round(s["expectancy_r"], 4),
            "net_r": round(float(rs.sum()), 3), "profit_factor": pf if pf in (None, "inf") else round(pf, 3),
            "max_drawdown_r": round(s["max_drawdown_r"], 3),
            "ci_expectancy": [round(x, 4) for x in s["ci_expectancy"]] if s.get("ci_expectancy") else None,
            "p_value": s.get("p_value")}


def _pf(x) -> float:
    return float("inf") if x == "inf" else (x or 0.0)


def conditions(trades: list[dict]) -> dict:
    """Где вариант работает лучше или хуже: сессия, режим рынка, класс инструмента; выходы и упущенное движение."""
    out = {}
    for key, fn in (("session", lambda t: session(t["entry_t"])), ("regime", lambda t: t.get("regime") or "—"),
                    ("asset_class", lambda t: asset_class(t["symbol"]))):
        g = defaultdict(list)
        for t in trades:
            g[fn(t)].append(t)
        out[key] = {k: {"trades": len(v), "expectancy_r": round(float(_r(v).mean()), 4)} for k, v in sorted(g.items())}
    stops = [t for t in trades if t.get("reason") == "stop"]
    cost = [t["cost_r"] for t in trades if t.get("cost_r") is not None]
    out["exits"] = dict(Counter(t.get("reason") or "—" for t in trades))
    out["mean_mfe_r"] = round(float(np.mean([t["mfe_r"] for t in trades if t.get("mfe_r") is not None] or [0])), 3)
    out["mean_mae_r"] = round(float(np.mean([t["mae_r"] for t in trades if t.get("mae_r") is not None] or [0])), 3)
    out["stops_after_1r_mfe"] = round(sum(1 for t in stops if (t.get("mfe_r") or 0) >= 1.0) / len(stops), 3) if stops else None
    out["mean_cost_r"] = round(float(np.mean(cost)), 4) if cost else None
    return out


def _contexts(trades: list[dict]) -> int:
    ses = Counter(session(t["entry_t"]) for t in trades)
    reg = Counter(t.get("regime") or "—" for t in trades)
    return max(sum(1 for v in ses.values() if v >= 5), sum(1 for v in reg.values() if v >= 5))


def evaluate(trades: list[dict], *, family: str, tf: str, first_candidate_t: int | None = None) -> dict:
    """Статус одного варианта по критериям g1 (без поправки на множественность — она в review())."""
    tr = sorted(trades, key=lambda t: (t["exit_t"], t["entry_t"]))
    days = len({int(t["entry_t"]) // 86400 for t in tr})
    allst = _stats(tr, ci=len(tr) >= REJ_CI_TRADES)
    why, status = [], "observe"
    flags = ["ранее отозвано владельцем: нужен новый довод"] if (family, tf) in REVOKED else []
    exp = allst["expectancy_r"]
    if len(tr) >= REJ_CI_TRADES and allst["ci_expectancy"] and allst["ci_expectancy"][1] < 0:
        status, why = "reject", [f"верх 95 % ДИ ожидания {allst['ci_expectancy'][1]} R < 0"]
    elif len(tr) >= REJ_LARGE_TRADES and (exp or 0) <= 0:
        status, why = "reject", [f"{len(tr)} сделок, ожидание {exp} R ≤ 0"]
    elif len(tr) < OBS_MIN_TRADES or days < OBS_MIN_DAYS:
        why = [f"сделок {len(tr)} из {OBS_MIN_TRADES}, торговых дней {days} из {OBS_MIN_DAYS}"]
    out = {"family": family, "tf": tf, "trades": len(tr), "days": days, "all": allst, "flags": flags}
    if status == "observe" and not why:
        half = len(tr) // 2
        a, b = _stats(tr[:half]), _stats(tr[half:])
        out["window_a"], out["window_b"] = a, b
        cost = [t["cost_r"] for t in tr if t.get("cost_r") is not None]
        stress = (exp or 0) - (CAND_COST_STRESS - 1) * (float(np.mean(cost)) if cost else 0.0)
        net = allst["net_r"]
        top = max(_r(tr)) / net if net > 0 else 1.0
        checks = {
            "два окна ≥ 20 сделок": half >= WINDOW_MIN_TRADES and len(tr) - half >= WINDOW_MIN_TRADES,
            "окно A: ожидание > 0": (a["expectancy_r"] or 0) > 0,
            "окно B: ожидание > 0": (b["expectancy_r"] or 0) > 0,
            f"ожидание ≥ {CAND_MIN_EXP_R} R": (exp or 0) >= CAND_MIN_EXP_R,
            f"PF ≥ {CAND_MIN_PF}": _pf(allst["profit_factor"]) >= CAND_MIN_PF,
            f"издержки ×{CAND_COST_STRESS}: ожидание > 0": stress > 0,
            f"просадка ≤ {CAND_MAX_DD_R} R": allst["max_drawdown_r"] <= CAND_MAX_DD_R,
            f"лучшая сделка ≤ {int(CAND_MAX_TOP_SHARE * 100)} % чистого R": top <= CAND_MAX_TOP_SHARE,
            f"≥ {CAND_MIN_CONTEXTS} сессии или режима": _contexts(tr) >= CAND_MIN_CONTEXTS}
        out["checks"] = checks
        failed = [k for k, v in checks.items() if not v]
        status, why = ("candidate", []) if not failed else ("observe", failed)
    if first_candidate_t is not None:
        post = [t for t in tr if t["entry_t"] > first_candidate_t]
        out["since_candidate"] = _stats(post, ci=len(post) >= 2)
        out["since_candidate"]["days"] = len({int(t["entry_t"]) // 86400 for t in post})
        if status == "reject":
            pass
        elif status != "candidate":
            status = "candidate_lost"          # был кандидатом, сейчас критерии не выполнены
    out["status"], out["why"] = status, why
    return out


def review(trades: list[dict], *, history: dict | None = None, now: int | None = None) -> dict:
    """Все варианты одной модели: статусы, подтверждение с поправкой Holm, история «впервые кандидат»."""
    now = int(now or time.time())
    hist = dict(history or {})
    groups: dict[tuple, list[dict]] = defaultdict(list)
    for t in trades:
        groups[(t["family"], t["tf"], t["policy"])].append(t)
    res = []
    for (fam, tf, pol), tr in sorted(groups.items()):
        key = f"{fam}|{tf}|{pol}"
        h = hist.get(key) or {}
        r = evaluate(tr, family=fam, tf=tf, first_candidate_t=h.get("first_candidate_t"))
        r.update({"variant": key, "policy": pol, "conditions": conditions(tr)})
        if r["status"] == "candidate" and not h.get("first_candidate_t"):
            h = {**h, "first_candidate_t": now}
        h["last_status"] = r["status"]
        hist[key] = h
        res.append(r)
    # подтверждение: только независимая выборка после даты кандидата; Holm по всем, кто её набрал
    pool = [r for r in res if (r.get("since_candidate") or {}).get("trades", 0) >= CONF_MIN_TRADES
            and r["since_candidate"]["days"] >= CONF_MIN_DAYS]
    adj = st.holm([r["since_candidate"].get("p_value") for r in pool])
    for r, p in zip(pool, adj):
        sc = r["since_candidate"]
        sc["p_holm"] = p
        if (p is not None and p < CONF_ALPHA and (sc["expectancy_r"] or 0) > 0 and _pf(sc["profit_factor"]) >= CONF_MIN_PF
                and r["status"] != "reject"):
            r["status"] = "confirmed"
    counts = Counter(r["status"] for r in res)
    return {"gate_version": GATE_VERSION, "generated_at": now, "variants": len(res), "by_status": dict(counts),
            "note": "экспериментальный допуск — не доказательство прибыльности; решение о внешнем допуске — владелец",
            "results": res}, hist


def run(store_path: str | Path, out_dir: str | Path, *, version: str | None = None, now: int | None = None) -> dict:
    """Читает журнал Shadow (только чтение), пишет shadow-gate.json и историю статусов в out_dir."""
    import sqlite3
    out_dir = Path(out_dir)
    c = sqlite3.connect(f"file:{Path(store_path).as_posix()}?mode=ro", uri=True)
    c.row_factory = sqlite3.Row
    try:
        if version is None:
            row = c.execute("SELECT version FROM model_versions WHERE status='current' ORDER BY introduced_at DESC "
                            "LIMIT 1").fetchone()
            version = row[0] if row else None
        trades = [dict(r) for r in c.execute(
            "SELECT t.* FROM trades t JOIN variants v USING(variant_id) WHERE v.version=? AND t.contour='shadow' "
            "AND t.status='closed'", (version,))]
    finally:
        c.close()
    hp = out_dir / "shadow-gate-history.json"
    hist = json.loads(hp.read_text(encoding="utf-8")) if hp.exists() else {}
    rep, hist = review(trades, history=hist.get(version) if isinstance(hist.get(version), dict) else {}, now=now)
    rep["model_version"] = version
    full = json.loads(hp.read_text(encoding="utf-8")) if hp.exists() else {}
    full[version] = hist
    _atomic(hp, full)
    _atomic(out_dir / "shadow-gate.json", rep)
    return rep


def _atomic(p: Path, obj) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    os.replace(tmp, p)
