"""Торговый отдел MT5 (контур `mt5_demo`): реальная цепочка ролей от рынка до отчёта директору.

Market Scanner → Analysts → Strategy Developer → Quant Researcher → Skeptic → Risk Manager → Portfolio Manager →
Execution → Performance Analyst → Director. Каждая роль выполняет вычисление и передаёт дальше фактический результат;
каждое решение (в том числе отказ и «ничего не делать») записывается в журнал решений `trading_desk.db`.

Два режима — учитываются РАЗДЕЛЬНО (отдельные решения, отдельная статистика, разные метки в журнале исполнения):
  * experimental — гипотеза прошла исследование на истории ЭТОГО сервера MT5 (IS, walk-forward, устойчивость
    соседей), её финальная выборка (OOS) её НЕ опровергла: ожидание OOS > 0, при стресс-издержках ≥ 0, PF OOS ≥ 1.
    Это не доказанная прибыльность — ограниченный эксперимент на демо-счёте.
  * validated — гипотеза `confirmed_oos` (все проверки Skeptic) И проспективное наблюдение ≥ 30 сделок с
    ожиданием > 0 И право `paper` владельца в реестре.
Допуск выдаёт только владелец (`grant(..., actor="owner")`); программа сама себе допуск не выдаёт, лимиты не меняет,
код стратегий не меняет. Предложения по улучшению (Performance Analyst) записываются как `proposed` и требуют
нового исследования на свежих данных.

Исполнение: только `observe` (кандидаты в журнал), пока владелец не включил эксперимент (`settings.execution` =
`experimental_on`, команда `scripts/mt5_trading.py activate-experimental`) И в окружении задан
`MT5_DEMO_ALLOWED_LOGIN`, совпадающий с подключённым демо-счётом. Каждая заявка проходит все проверки
`MT5DemoEngine` (демо, сервер, счёт, лимиты владельца, свежесть котировки, риск, дневной бюджет, kill switch).
"""
from __future__ import annotations

import hashlib
import importlib
import inspect
import json
import math
import os
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

import numpy as np

from brokers.guards import GuardDenied
from brokers.mt5.client import TF_SECONDS, MT5Unavailable
from brokers.mt5 import risk_engine as RE
from brokers.mt5.demo_engine import MAGIC, Decision, DemoBlocked
from brokers.mt5.research import families as FAM
from brokers.mt5.research import features as F

SOURCE = "mt5:MetaQuotes-Demo"
MARKET = "mt5_cfd"
MODES = ("experimental", "validated")
FORWARD_MIN_TRADES = 30
#: окно входа после закрытия бара: решение по закрытому бару исполняется как «открытие следующего бара»
#: (так проверено в исследовании); опоздавший вход — уже другая сделка, поэтому пропускается
ENTRY_WINDOW_S = {"5m": 120, "15m": 300, "30m": 600, "1h": 900, "4h": 1800, "1d": 7200}
SPREAD_ANOMALY_X = 3.0
#: битая свеча брокера (пример: XPDUSD D1 2026-10-26 — максимум 48 307 при цене ≈ 1 000, минимум 0,001) искажает ATR,
#: а значит стоп и размер: диапазон свечи в окне ATR больше BAR_ANOMALY_X медиан диапазона — отказ по инструменту
BAR_ANOMALY_X = 20.0
BAR_ANOMALY_LOOKBACK = 42           # ≈ 3 периода ATR(14): после этого влияние свечи на ATR < 5 %


def bar_anomaly(b, t: int) -> dict | None:
    """Аномальная свеча в окне, влияющем на ATR (причинно: только бары ≤ t)."""
    lo = max(0, t - 200)
    rng = np.asarray(b.h[lo:t + 1], float) - np.asarray(b.l[lo:t + 1], float)
    if len(rng) < 30:
        return None
    med = float(np.median(rng))
    tail = rng[-BAR_ANOMALY_LOOKBACK:]
    if med <= 0:
        return None
    k = int(np.argmax(tail))
    if tail[k] > BAR_ANOMALY_X * med or float(np.min(np.asarray(b.l[lo:t + 1], float)[-BAR_ANOMALY_LOOKBACK:])) <= 0:
        i = t + 1 - len(tail) + k
        return {"bar_ms": int(b.t[i]) * 1000, "range": round(float(tail[k]), 6), "median_range": round(med, 6)}
    return None
PROPOSAL_MIN_TRADES = 20

CHAIN = ("market_research.market_scanner", "intelligence.regime_analyst", "intelligence.volatility_analyst",
         "strategy_lab.strategy_developer", "market_research.quant_researcher", "strategy_lab.skeptic",
         "risk.risk_manager", "risk.portfolio_manager", "risk.paper_execution", "risk.performance_analyst",
         "ai_management.ai_director")

SCHEMA = """
CREATE TABLE IF NOT EXISTS admissions (
    hypothesis_id TEXT PRIMARY KEY, mode TEXT NOT NULL, strategy TEXT NOT NULL, version TEXT NOT NULL, tf TEXT NOT NULL,
    params TEXT NOT NULL, symbols TEXT NOT NULL, evidence TEXT NOT NULL, granted_by TEXT NOT NULL,
    granted_at INTEGER NOT NULL, revoked_at INTEGER, revoked_by TEXT, note TEXT);
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_by TEXT NOT NULL,
    updated_at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS settings_log (id INTEGER PRIMARY KEY AUTOINCREMENT, key TEXT NOT NULL, value TEXT NOT NULL,
    updated_by TEXT NOT NULL, updated_at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS decisions (
    id INTEGER PRIMARY KEY AUTOINCREMENT, ts_ms INTEGER NOT NULL, cycle_id TEXT NOT NULL, stage TEXT NOT NULL,
    agent TEXT NOT NULL, outcome TEXT NOT NULL, code TEXT, reason TEXT NOT NULL, mode TEXT, hypothesis_id TEXT,
    strategy TEXT, tf TEXT, symbol TEXT, bar_ms INTEGER, regime TEXT, side TEXT, volume REAL, sl REAL, tp REAL,
    decision_id TEXT, detail TEXT);
CREATE INDEX IF NOT EXISTS decisions_did ON decisions (decision_id);
CREATE TABLE IF NOT EXISTS errors (id INTEGER PRIMARY KEY AUTOINCREMENT, ts_ms INTEGER NOT NULL, cycle_id TEXT,
    stage TEXT NOT NULL, symbol TEXT, message TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS proposals (
    proposal_id TEXT PRIMARY KEY, created_ms INTEGER NOT NULL, kind TEXT NOT NULL, hypothesis_id TEXT,
    regime TEXT, evidence TEXT NOT NULL, text TEXT NOT NULL, status TEXT NOT NULL, decided_by TEXT, decided_ms INTEGER);
CREATE TRIGGER IF NOT EXISTS decisions_immutable BEFORE UPDATE ON decisions
    BEGIN SELECT RAISE(ABORT, 'журнал решений неизменяем'); END;
CREATE TRIGGER IF NOT EXISTS decisions_kept BEFORE DELETE ON decisions
    BEGIN SELECT RAISE(ABORT, 'журнал решений неизменяем'); END;
CREATE TRIGGER IF NOT EXISTS errors_kept BEFORE DELETE ON errors BEGIN SELECT RAISE(ABORT, 'история ошибок хранится'); END;
CREATE TRIGGER IF NOT EXISTS admissions_kept BEFORE DELETE ON admissions
    BEGIN SELECT RAISE(ABORT, 'допуски не удаляются (только отзыв)'); END;
CREATE TRIGGER IF NOT EXISTS settings_log_kept BEFORE DELETE ON settings_log
    BEGIN SELECT RAISE(ABORT, 'журнал настроек неизменяем'); END;
"""


class DeskError(Exception):
    pass


def _j(x) -> str:
    return json.dumps(x, ensure_ascii=False, default=str, sort_keys=True)


def _g(o, k, d=None):
    return o.get(k, d) if isinstance(o, dict) else getattr(o, k, d)


# ============================================================================================ журнал и допуски
class DeskStore:
    """Память торгового отдела: допуски, настройки владельца, журнал решений, ошибки, предложения."""

    def __init__(self, path: str | Path, clock=time.time):
        self.path, self.clock = str(path), clock
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._con = sqlite3.connect(self.path, check_same_thread=False, timeout=30)
        self._con.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        with self._lock:
            self._con.executescript(SCHEMA)

    def ms(self) -> int:
        return int(self.clock() * 1000)

    def close(self) -> None:
        with self._lock:
            self._con.close()

    @contextmanager
    def _tx(self):
        with self._lock:
            try:
                yield self._con
                self._con.commit()
            except BaseException:
                self._con.rollback()
                raise

    # ---- настройки владельца (только actor="owner"), каждое изменение в неизменяемом журнале
    def setting(self, key: str, default: str | None = None) -> str | None:
        with self._lock:
            r = self._con.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return r[0] if r else default

    def set_setting(self, key: str, value: str, *, actor: str) -> None:
        if actor != "owner":
            raise DeskError("настройки торгового отдела меняет только владелец")
        now = self.ms()
        with self._tx() as con:
            con.execute("INSERT INTO settings VALUES (?,?,?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value, "
                        "updated_by=excluded.updated_by, updated_at=excluded.updated_at", (key, value, actor, now))
            con.execute("INSERT INTO settings_log (key, value, updated_by, updated_at) VALUES (?,?,?,?)",
                        (key, value, actor, now))

    def settings_log(self) -> list[dict]:
        with self._lock:
            return [dict(r) for r in self._con.execute("SELECT * FROM settings_log ORDER BY id")]

    # ---- допуски
    def grant(self, cand: dict, mode: str, *, actor: str, note: str = "") -> None:
        if actor != "owner":
            raise DeskError("допуск к демо-торговле выдаёт только владелец")
        if mode not in MODES:
            raise DeskError(f"режим {mode} неизвестен")
        if not cand["eligible"].get(mode):
            raise DeskError(f"гипотеза {cand['hypothesis_id']} не проходит условия режима {mode}: "
                            + "; ".join(cand["why_not"].get(mode, [])))
        with self._tx() as con:
            con.execute("INSERT INTO admissions VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(hypothesis_id) DO UPDATE "
                        "SET mode=excluded.mode, evidence=excluded.evidence, granted_by=excluded.granted_by, "
                        "granted_at=excluded.granted_at, revoked_at=NULL, revoked_by=NULL, note=excluded.note",
                        (cand["hypothesis_id"], mode, cand["strategy"], cand["version"], cand["tf"],
                         _j(cand["params"]), _j(cand["symbols"]), _j(cand["evidence"]), actor, self.ms(), None, None,
                         note))

    def revoke(self, hypothesis_id: str, *, actor: str) -> None:
        if actor != "owner":
            raise DeskError("отзыв допуска — решение владельца")
        with self._tx() as con:
            con.execute("UPDATE admissions SET revoked_at=?, revoked_by=? WHERE hypothesis_id=?",
                        (self.ms(), actor, hypothesis_id))

    def admissions(self, active_only: bool = True) -> list[dict]:
        with self._lock:
            rows = self._con.execute("SELECT * FROM admissions ORDER BY granted_at").fetchall()
        out = []
        for r in rows:
            d = dict(r)
            if active_only and d["revoked_at"]:
                continue
            for k in ("params", "symbols", "evidence"):
                d[k] = json.loads(d[k])
            out.append(d)
        return out

    # ---- журнал решений и ошибок
    def log(self, cycle_id: str, stage: str, agent: str, outcome: str, reason: str, **kv) -> None:
        cols = ("mode", "hypothesis_id", "strategy", "tf", "symbol", "bar_ms", "regime", "side", "volume", "sl", "tp",
                "decision_id", "code")
        vals = {k: kv.get(k) for k in cols}
        detail = kv.get("detail")
        with self._tx() as con:
            con.execute("INSERT INTO decisions (ts_ms, cycle_id, stage, agent, outcome, code, reason, mode, hypothesis_id, "
                        "strategy, tf, symbol, bar_ms, regime, side, volume, sl, tp, decision_id, detail) "
                        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (self.ms(), cycle_id, stage, agent, outcome, vals["code"], reason, vals["mode"],
                         vals["hypothesis_id"], vals["strategy"], vals["tf"], vals["symbol"], vals["bar_ms"],
                         vals["regime"], vals["side"], vals["volume"], vals["sl"], vals["tp"], vals["decision_id"],
                         _j(detail) if detail is not None else None))

    def error(self, cycle_id: str | None, stage: str, message: str, symbol: str | None = None) -> None:
        with self._tx() as con:
            con.execute("INSERT INTO errors (ts_ms, cycle_id, stage, symbol, message) VALUES (?,?,?,?,?)",
                        (self.ms(), cycle_id, stage, symbol, message[:500]))

    def decisions(self, limit: int = 200, **where) -> list[dict]:
        q, args = "SELECT * FROM decisions", []
        if where:
            q += " WHERE " + " AND ".join(f"{k}=?" for k in where)
            args = list(where.values())
        q += " ORDER BY id DESC LIMIT ?"
        with self._lock:
            rows = self._con.execute(q, (*args, limit)).fetchall()
        return [dict(r) for r in rows]

    def errors(self, limit: int = 100) -> list[dict]:
        with self._lock:
            return [dict(r) for r in self._con.execute("SELECT * FROM errors ORDER BY id DESC LIMIT ?", (limit,))]

    def decision_by_id(self, decision_id: str) -> dict | None:
        with self._lock:
            r = self._con.execute("SELECT * FROM decisions WHERE decision_id=? AND stage='execution' ORDER BY id LIMIT 1",
                                  (decision_id,)).fetchone()
            if r is None:
                r = self._con.execute("SELECT * FROM decisions WHERE decision_id=? ORDER BY id LIMIT 1",
                                      (decision_id,)).fetchone()
        return dict(r) if r else None

    # ---- предложения (никогда не применяются автоматически)
    def propose(self, kind: str, text: str, evidence: dict, *, hypothesis_id: str | None = None,
                regime: str | None = None) -> bool:
        pid = f"{kind}:{hypothesis_id}:{regime}"
        with self._tx() as con:
            cur = con.execute("INSERT OR IGNORE INTO proposals VALUES (?,?,?,?,?,?,?,?,?,?)",
                              (pid, self.ms(), kind, hypothesis_id, regime, _j(evidence), text, "proposed", None, None))
            return cur.rowcount == 1

    def proposals(self) -> list[dict]:
        with self._lock:
            return [dict(r) for r in self._con.execute("SELECT * FROM proposals ORDER BY created_ms DESC")]


# ============================================================================================ квант + скептик
_RESEARCH_DIR = Path(FAM.__file__).resolve().parent


def rule_hash(strategy: str) -> str | None:
    """Отпечаток исполняемого правила: исходный код функции семейства + признаки, симулятор и модель издержек.
    Изменилось после допуска — допуск недействителен до повторной проверки (изменённая стратегия = новая)."""
    if strategy not in FAM.FAMILIES:
        return None
    fn = FAM.FAMILIES[strategy][1]
    h = hashlib.sha256(inspect.getsource(fn).encode())
    # семейства-обёртки (HTF-фильтр): исходник базового правила и контекста старшего таймфрейма — тоже часть
    # правила; у прежних семейств `rule_deps` нет, их отпечаток не меняется
    for ref in getattr(fn, "rule_deps", ()):
        mod, _, attr = ref.partition(":")
        obj = importlib.import_module(mod)
        h.update(inspect.getsource(getattr(obj, attr) if attr else obj).encode())
    for f in ("features.py", "simulator.py", "costs.py"):
        h.update((_RESEARCH_DIR / f).read_bytes())
    return h.hexdigest()[:16]


def forward_stats_from(path: str | Path):
    """Проспективное наблюдение (brokers/mt5/research/forward.py): последняя оценка по каждой гипотезе."""
    p = Path(path)
    if not p.exists():
        return lambda _hid: None
    con = sqlite3.connect(str(p))
    try:
        rows = con.execute("SELECT hypothesis_id, body FROM evaluations ORDER BY at").fetchall()
    finally:
        con.close()
    last = {hid: json.loads(body) for hid, body in rows}
    return last.get


def candidates(registry, *, forward_stats=None, source: str = SOURCE) -> list[dict]:
    """Quant Researcher + Skeptic: какие гипотезы реестра MT5 проходят условия каждого режима (с причинами)."""
    out = []
    for h in registry.hypotheses():
        study = registry.study(h["study_id"]) or {}
        if study.get("source") != source or study.get("market", MARKET) != MARKET:
            continue
        rep = study.get("report") or {}
        if isinstance(rep, str):
            rep = json.loads(rep or "{}")
        oos, stress = rep.get("oos") or {}, rep.get("oos_stress_costs") or {}
        st = h.get("status")
        fam = h["strategy"]
        params = h["params"] if isinstance(h["params"], dict) else json.loads(h["params"])
        why = {"experimental": [], "validated": []}
        if fam not in FAM.FAMILIES:
            why["experimental"].append(f"семейство {fam} не исполняется отделом (пары/неизвестно)")
        if st not in ("confirmed_oos", "not_confirmed", "insufficient_sample"):
            why["experimental"].append(f"статус {st}: не дошла до финальной выборки (или выборка не независимая)")
        e, es, pf = oos.get("expectancy_r"), stress.get("expectancy_r"), oos.get("profit_factor")
        if e is None or e <= 0:
            why["experimental"].append(f"ожидание OOS {e} ≤ 0 — финальная выборка опровергает")
        if es is None or es < 0:
            why["experimental"].append(f"при стресс-издержках ожидание {es} < 0")
        if pf is None or pf < 1.0:
            why["experimental"].append(f"PF OOS {pf} < 1.0")
        why["validated"] = list(why["experimental"])
        if st != "confirmed_oos":
            why["validated"].append(f"статус {st} ≠ confirmed_oos")
        fw = (forward_stats or (lambda _h: None))(h["hypothesis_id"]) or {}
        if (fw.get("status") != "passed" or (fw.get("trades") or 0) < FORWARD_MIN_TRADES
                or (fw.get("expectancy_r") or 0) <= 0):
            why["validated"].append(f"проспективное наблюдение: статус {fw.get('status')}, {fw.get('trades') or 0} "
                                    f"сделок, ожидание {fw.get('expectancy_r')} (нужно passed, ≥ {FORWARD_MIN_TRADES} "
                                    "сделок и > 0)")
        perm = registry.trading_permission(h["strategy"], h["strategy_version"]) if hasattr(
            registry, "trading_permission") else "none"
        if perm != "paper":
            why["validated"].append("нет права paper от владельца в реестре")
        out.append({"hypothesis_id": h["hypothesis_id"], "strategy": fam, "version": h["strategy_version"],
                    "tf": study.get("tf"), "params": params, "symbols": list(study.get("symbols") or []),
                    "status": st, "eligible": {m: not why[m] for m in MODES}, "why_not": why,
                    "evidence": {"oos": oos, "oos_stress_costs": stress, "random_control": rep.get("random_control"),
                                 "oos_regimes": rep.get("oos_regimes"), "forward": fw,
                                 "skeptic": rep.get("skeptic"), "study_id": h["study_id"],
                                 "rule_hash": rule_hash(fam)}})
    return out


# ============================================================================================ прозрачность
VIEW_CONTRACT = "cp-mt5-desk/1"
def _contour(role: str) -> str | None:
    from brokers.mt5.research.contours import contour_of
    return contour_of(role)


ROLE_TITLES = {
    "market_research.market_scanner": "Market Scanner — закрытые бары и котировки по допущенным символам",
    "intelligence.regime_analyst": "Regime Analyst — режим рынка (направленный/боковой) по определению исследования",
    "intelligence.volatility_analyst": "Volatility Analyst — ATR, высокая/низкая волатильность, аномалия спреда",
    "strategy_lab.strategy_developer": "Strategy Developer — правило семейства на последнем закрытом баре",
    "market_research.quant_researcher": "Quant Researcher — доказательства из исследования (IS, WF, OOS)",
    "strategy_lab.skeptic": "Skeptic — допуск по режиму, окно входа, неизменность правила, издержки",
    "risk.risk_manager": "Risk Manager — размер по риску и лимитам владельца, дневной бюджет",
    "risk.portfolio_manager": "Portfolio Manager — одна позиция на символ, коррелированные пары, итог решения",
    "risk.paper_execution": "Execution — заявка через демо-движок (или запись наблюдения)",
    "risk.performance_analyst": "Performance Analyst — результат по режимам, стратегиям и режимам рынка",
    "ai_management.ai_director": "Director — сводка владельцу, предложения на решение",
}
_DECISION_FIELDS = ("ts_ms", "cycle_id", "stage", "agent", "outcome", "code", "reason", "mode", "hypothesis_id",
                    "strategy", "tf", "symbol", "bar_ms", "regime", "side", "volume", "decision_id")


def owner_view(store: DeskStore, status: dict | None = None, *, limit: int = 100) -> dict:
    """Что делает каждый сотрудник отдела, решения с причинами, риск, результаты по режимам, ошибки, предложения.
    Без цен (SL/TP/котировки) и без номера счёта — пригодно для панели владельца на сервере."""
    roles: dict[str, dict] = {}
    for d in store.decisions(limit=5000):
        r = roles.setdefault(d["agent"], {"decisions": 0, "by_outcome": {}, "last": None})
        r["decisions"] += 1
        k = "opened" if d["outcome"] == "open" else d["outcome"]      # ключ "open" вычищается сводкой (цены)
        r["by_outcome"][k] = r["by_outcome"].get(k, 0) + 1
        if r["last"] is None:
            r["last"] = {"ts_ms": d["ts_ms"], "outcome": d["outcome"], "code": d["code"], "reason": d["reason"][:300]}
    decisions = []
    for d in store.decisions(limit=limit):
        x = {k: d[k] for k in _DECISION_FIELDS}
        det = json.loads(d["detail"]) if d["detail"] else None
        if isinstance(det, dict) and "risk_target_usd" in det:
            x["risk"] = {k: det.get(k) for k in ("risk_usd", "risk_target_usd", "notional_usd", "volume_min")}
            x["risk"]["remaining_daily_budget_usd"] = (det.get("budget") or {}).get("remaining")
        decisions.append(x)
    st = status or {}
    return {
        "contract": VIEW_CONTRACT, "generated_at_ms": store.ms(),
        "execution_setting": store.setting("execution", "off"), "mode": st.get("mode"),
        "mode_reason": st.get("mode_reason"), "last_step": st.get("ts_utc"), "stopped": st.get("stopped"),
        "kill_switch": {"engaged": bool((st.get("kill_switch") or {}).get("engaged"))},
        "employees": [{"role": a, "title": ROLE_TITLES[a], "kind": "algorithm", "contour": _contour(a),
                       **roles.get(a, {"decisions": 0, "by_outcome": {}, "last": None})} for a in CHAIN],
        "admissions": [{k: a[k] for k in ("hypothesis_id", "mode", "strategy", "version", "tf", "symbols",
                                          "granted_by", "granted_at")} for a in store.admissions()],
        "decisions": decisions,
        "orders_sent_total": sum(1 for d in store.decisions(limit=100000, stage="execution")
                                 if d["outcome"] in ("open", "unknown")),
        "performance": st.get("performance"),
        "proposals": [{k: p[k] for k in ("proposal_id", "kind", "hypothesis_id", "regime", "text", "status")}
                      for p in store.proposals()],
        "errors": [{k: e[k] for k in ("ts_ms", "stage", "symbol", "message")} for e in store.errors(20)],
        "note": "Все сотрудники отдела — программные алгоритмы (не LLM). Экспериментальный режим — проверка "
                "гипотез на демо-счёте, а не доказанная прибыльность. Реальные деньги не используются.",
    }


# ============================================================================================ аналитики
def regime_at(b: F.Bars, i: int) -> str:
    """Regime Analyst: те же определения, что в исследовании (protocol.regimes): ER(50) ≥ 0.3 — направленный,
    ATR выше медианы 500 предыдущих баров — высокая волатильность."""
    er = F.efficiency(b, 50)[i]
    a = F.atr(b)
    med = np.nanmedian(a[max(0, i - 500):i]) if i > 20 else np.nan
    k1 = "trend" if (er == er and er >= 0.3) else "range"
    k2 = "high_vol" if (med == med and a[i] >= med) else "low_vol"
    return f"{k1}/{k2}"


# ============================================================================================ отдел
class TradingDesk:
    def __init__(self, client, engine, registry, store: DeskStore, *, env=None, forward_stats=None,
                 status_path: str | Path | None = None, history_bars: int = 700, risk_book: RE.RiskBook | None = None):
        self.c, self.eng, self.reg, self.store = client, engine, registry, store
        self.rb = risk_book                       # Risk Engine v2 — только после команды владельца activate-risk-v2
        self.env = env if env is not None else os.environ
        self.forward_stats = forward_stats
        self.status_path = Path(status_path) if status_path else None
        self.history_bars = history_bars
        self._deferred: set[str] = set()
        self._bars: dict[tuple[str, str], F.Bars] = {}

    # ---- режим исполнения
    def execution_mode(self, acc: dict) -> tuple[str, str]:
        if self.store.setting("execution", "off") != "experimental_on":
            return "observe", "эксперимент не включён владельцем (scripts/mt5_trading.py activate-experimental)"
        if (self.env.get("MT5_DEMO_EXECUTION") or "").strip() != "1":
            return "observe", "в окружении исполнителя нет MT5_DEMO_EXECUTION=1 — исполнение не разрешено"
        pin = (self.env.get("MT5_DEMO_ALLOWED_LOGIN") or "").strip()
        if not pin.isdigit():
            return "observe", "в окружении нет MT5_DEMO_ALLOWED_LOGIN — исполнение не разрешено"
        live = str(_g(self.c.mt5.account_info(), "login", "") or "")
        if live != pin or str(acc.get("login_tail") or "") != pin[-3:]:
            return "observe", "подключён не тот счёт, что разрешён владельцем (сверка полного номера)"
        return "execute", "эксперимент включён владельцем"

    # ---- Market Scanner
    def _load(self, symbol: str, tf: str) -> F.Bars:
        key = (symbol, tf)
        if key not in self._bars:
            now = int(self.c.clock())
            span = int(self.history_bars * TF_SECONDS[tf] * 7 / 5) + 10 * 86400
            rows = [r for r in self.c.candles(symbol, tf, now - span, now) if r.get("closed")]
            if len(rows) < F.WARMUP + 50:
                raise MT5Unavailable(f"{symbol} {tf}: мало закрытых баров ({len(rows)})")
            self._bars[key] = F.from_rows(symbol, tf, rows)
        return self._bars[key]

    def ref_spread(self, symbol: str, tf: str, b: F.Bars) -> float:
        """Обычный спред инструмента (пункты). Спред бара MT5 — минимальный за бар, у D1/H4 это минимум за
        день/4 часа, поэтому опорой служит медиана ненулевых спредов последних 500 закрытых баров M15; для
        внутридневных таймфреймов — медиана ненулевых спредов самого ряда."""
        src = b.spread
        if tf in ("4h", "1d"):
            try:
                src = self._load(symbol, "15m").spread
            except Exception:                                    # опора недоступна — спред самого ряда
                src = b.spread
        nz = src[-500:][src[-500:] > 0]
        return float(np.median(nz)) if len(nz) else 0.0

    def _universe(self, symbol: str, tf: str, family: str | None = None, symbols=()) -> F.Bars:
        """Ряд инструмента и нужные правилу соседи: коррелированный сосед или вся вселенная исследования."""
        b = self._load(symbol, tf)
        peer = FAM.CORR_PEERS.get(symbol)
        uni = {symbol: b}
        others = ([s for s in symbols if s != symbol] if family in FAM.NEEDS_UNIVERSE else ([peer] if peer else []))
        for o in others:
            try:
                uni[o] = self._load(o, tf)
            except (MT5Unavailable, ValueError):
                pass
        b.cache["universe"] = uni
        return b

    # ---- Risk Manager: размер позиции по риску и лимитам владельца
    def size(self, info, price: float, sl: float, acc: dict) -> tuple[float | None, dict]:
        L = self.eng.limits
        tsize, tval = float(_g(info, "trade_tick_size")), float(_g(info, "trade_tick_value"))
        vmin, vstep = float(_g(info, "volume_min")), float(_g(info, "volume_step"))
        risk_lot = abs(price - sl) / tsize * tval
        notional_lot = price / tsize * tval
        equity = float(acc.get("equity") or 0)
        budget = self.eng.risk_budget()
        daily_cap = budget["daily_cap"]
        target = min(equity * L.max_risk_pct / 100, daily_cap / max(1, L.max_open_positions))
        if budget["remaining"] is not None:
            target = min(target, budget["remaining"])
        by_risk = target / risk_lot if risk_lot > 0 else 0
        by_notional = (L.max_position_usd / notional_lot) if L.max_position_usd else math.inf
        vol = math.floor(min(by_risk, by_notional) / vstep + 1e-9) * vstep
        calc = {"risk_per_lot_usd": round(risk_lot, 2), "notional_per_lot_usd": round(notional_lot, 2),
                "risk_target_usd": round(target, 2), "by_risk_lots": round(by_risk, 4),
                "by_notional_lots": None if by_notional == math.inf else round(by_notional, 4),
                "volume_min": vmin, "budget": budget}
        if vol + 1e-12 < vmin:
            return None, calc
        vol = round(vol, 8)
        calc.update({"volume": vol, "risk_usd": round(risk_lot * vol, 2), "notional_usd": round(notional_lot * vol, 2)})
        return vol, calc

    # ---- один шаг цикла
    def step(self) -> dict:
        cid = uuid.uuid4().hex[:12]
        self._bars = {}
        S = self.store
        now = int(self.c.clock())
        rep = {"ts_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)), "cycle_id": cid, "real_money": False,
               "external_orders_sent": 0, "admitted": [], "candidates": [], "actions": [], "refused": [],
               "errors": [], "chain": list(CHAIN)}
        st = self.c.status()
        acc = st.get("account") or {}
        rep["account"] = {k: acc.get(k) for k in ("server", "mode", "currency", "balance", "equity")}
        if acc.get("mode") != "demo":
            rep["stopped"] = "счёт не демонстрационный — отдел остановлен"
            S.log(cid, "guard", "risk.risk_manager", "stopped", rep["stopped"], code="NOT_DEMO")
            return self._save(rep)
        md, why = self.execution_mode(acc)
        rep["mode"], rep["mode_reason"] = md, why
        rep["kill_switch"] = self.eng.ks.state()
        try:
            rep["reconcile"] = self.eng.reconcile()
        except Exception as e:  # noqa: BLE001
            msg = f"сверка: {type(e).__name__}: {e}"
            rep["errors"].append(msg)
            S.error(cid, "reconcile", msg)
            return self._save(rep)
        # неизвестное состояние своей заявки (потерян ответ брокера) после сверки — новых заявок нет
        pend = [i["decision_id"] for i in self.eng.ledger.intents(("pending", "unknown"))
                if i["decision_id"].startswith("desk:")]
        if pend and md == "execute":
            md = "observe"
            rep["mode"], rep["mode_reason"] = md, (f"состояние {len(pend)} заявок неизвестно после сверки — новые "
                                                   "заявки не отправляются до выяснения")
            S.log(cid, "guard", "risk.risk_manager", "blocked", rep["mode_reason"], code="UNKNOWN_ORDER_STATE",
                  detail={"decisions": pend})
        # отложенные ордера отдела (их быть не должно) и ручные ордера/позиции владельца
        try:
            if self.foreign_and_pending(cid, rep) and md == "execute":
                md = "observe"
                rep["mode"], rep["mode_reason"] = md, "отложенный ордер с меткой отдела — новые заявки не отправляются"
        except MT5Unavailable as e:
            if md == "execute":
                md = "observe"
                rep["mode"], rep["mode_reason"] = md, f"не удалось проверить отложенные ордера: {e}"[:300]
        # Risk Engine v2: включается только командой владельца; настройка и подключённый учёт бюджета должны совпадать
        want_v2 = S.setting("risk_engine", "v1") == "v2"
        rep["risk_engine"] = "v2" if self.rb is not None else "v1"
        floating, acct2 = {}, None
        if want_v2 != (self.rb is not None) and md == "execute":
            md = "observe"
            rep["mode"], rep["mode_reason"] = md, ("настройка Risk Engine владельца и запущенный исполнитель не "
                                                   "совпадают — заявки не отправляются до перезапуска цикла")
            S.log(cid, "guard", "risk.risk_manager", "blocked", rep["mode_reason"], code="RISK_ENGINE_MISMATCH")
        if self.rb is not None:
            try:
                rep["risk_v2"], floating = self._risk_sync(cid)
                acct2 = self._acct_v2()
            except Exception as e:  # noqa: BLE001 — без сверенного бюджета заявок нет
                msg = f"учёт бюджета риска v2: {type(e).__name__}: {e}"[:300]
                rep["errors"].append(msg)
                S.error(cid, "risk_v2", msg)
                if md == "execute":
                    md = "observe"
                    rep["mode"], rep["mode_reason"] = md, "учёт бюджета риска не сверен — заявки не отправляются"
        # Quant Researcher + Skeptic: допуски владельца перепроверяются по реестру на каждом шаге
        cands = {c["hypothesis_id"]: c for c in candidates(self.reg, forward_stats=self.forward_stats)}
        active = []
        for a in S.admissions():
            c = cands.get(a["hypothesis_id"])
            if c is None or not c["eligible"].get(a["mode"]):
                S.log(cid, "admission", "strategy_lab.skeptic", "refused", "допуск владельца больше не подтверждается "
                      "реестром: " + "; ".join((c or {}).get("why_not", {}).get(a["mode"], ["гипотеза не найдена"])),
                      mode=a["mode"], hypothesis_id=a["hypothesis_id"], strategy=a["strategy"], code="ADMISSION_STALE")
                continue
            if a["evidence"].get("rule_hash") != c["evidence"]["rule_hash"]:
                S.log(cid, "admission", "strategy_lab.skeptic", "refused", "код правила, симулятора или модели "
                      "издержек изменился после допуска — нужна повторная проверка и новый допуск владельца",
                      mode=a["mode"], hypothesis_id=a["hypothesis_id"], strategy=a["strategy"], code="RULE_CHANGED")
                continue
            active.append({**c, "mode": a["mode"]})
        rep["admitted"] = [{k: a[k] for k in ("hypothesis_id", "strategy", "tf", "mode", "symbols")} for a in active]
        if not active:
            rep["idle_reason"] = ("нет допущенных владельцем стратегий: допуск возможен только для гипотез, которые "
                                  "финальная выборка не опровергла; сделки ради активности не совершаются")
            S.log(cid, "portfolio", "risk.portfolio_manager", "idle", rep["idle_reason"])
        # выходы по времени (как в исследовании: max_bars таймфрейма)
        if md == "execute":
            self._time_exits(cid, rep)
        open_syms = {i["symbol"]: i for i in self.eng.ledger.intents(("open", "pending", "unknown"))}
        for h in active:
            fam, fn = FAM.FAMILIES[h["strategy"]]
            sig_p = {k: v for k, v in h["params"].items() if k not in ("stop_atr", "rr")}
            for sym in h["symbols"]:
                base = dict(mode=h["mode"], hypothesis_id=h["hypothesis_id"], strategy=h["strategy"], tf=h["tf"],
                            symbol=sym)
                try:
                    b = self._universe(sym, h["tf"], h["strategy"], h["symbols"])
                except (MT5Unavailable, ValueError) as e:
                    rep["errors"].append(f"{sym}: {e}")
                    S.error(cid, "scanner", str(e), sym)
                    continue
                t = len(b) - 1
                bar_ms = int(b.t[t]) * 1000
                regime = regime_at(b, t)
                lo, sh = fn(b, sig_p)                                            # Strategy Developer: правило семейства
                side = "buy" if lo[t] else ("sell" if sh[t] else None)
                if side is None:
                    continue                                                    # условие не выполнено — нет решения
                did = f"desk:{h['mode']}:{h['hypothesis_id']}:{sym}:{bar_ms}"
                base.update(bar_ms=bar_ms, regime=regime, side=side, decision_id=did)
                if S.decision_by_id(did):
                    continue                                                    # этот бар уже решён (повтор шага)
                closed_at = int(b.t[t]) + TF_SECONDS[h["tf"]]
                late = now - closed_at
                if late > ENTRY_WINDOW_S.get(h["tf"], 900):
                    why_late = (" — спред так и не вернулся к обычному" if did in self._deferred else "")
                    S.log(cid, "skeptic", "strategy_lab.skeptic", "refused", f"окно входа пропущено: прошло {late} с после "
                          f"закрытия бара (в исследовании вход — открытие следующего бара){why_late}", code="ENTRY_LATE",
                          **base)
                    rep["refused"].append({**base, "code": "ENTRY_LATE"})
                    continue
                info = self.c.mt5.symbol_info(sym)
                tick = self.c.mt5.symbol_info_tick(sym)
                if info is None or tick is None:
                    S.error(cid, "scanner", "нет спецификации или котировки", sym)
                    continue
                pt = float(_g(info, "point"))
                spread_now = (float(_g(tick, "ask")) - float(_g(tick, "bid"))) / pt
                med_spread = self.ref_spread(sym, h["tf"], b)
                if med_spread > 0 and spread_now > SPREAD_ANOMALY_X * med_spread:
                    # Аудит данных (P0): открытие дневного/4-часового бара = ролловер сервера, спред в 10–25 раз
                    # выше обычного. Отказ не окончательный: решение откладывается до нормализации спреда в пределах
                    # окна входа; по истечении окна — ENTRY_LATE. Одна запись «отложено» на бар.
                    if did not in self._deferred:
                        self._deferred.add(did)
                        S.log(cid, "skeptic", "strategy_lab.skeptic", "deferred", f"спред сейчас {spread_now:.0f} п. > "
                              f"{SPREAD_ANOMALY_X}× обычного {med_spread:.1f} п. — вход отложен до нормализации спреда "
                              f"(окно {ENTRY_WINDOW_S.get(h['tf'], 900)} с после закрытия бара)",
                              code="SPREAD_ANOMALY", **{**base, "decision_id": None})
                    rep["refused"].append({**base, "code": "SPREAD_ANOMALY", "final": False})
                    continue
                anom = bar_anomaly(b, t)
                if anom is not None:
                    S.log(cid, "risk", "risk.risk_manager", "refused", "в окне ATR есть аномальная свеча брокера "
                          f"(диапазон {anom['range']} при медиане {anom['median_range']}) — стоп и размер были бы "
                          "искажены", code="DATA_ANOMALY", detail=anom, **base)
                    rep["refused"].append({**base, "code": "DATA_ANOMALY"})
                    continue
                atr = float(F.atr(b)[t])
                price = float(_g(tick, "ask")) if side == "buy" else float(_g(tick, "bid"))
                dist = float(h["params"].get("stop_atr", 1.5)) * atr
                rr = float(h["params"].get("rr", 2.0))
                digits = int(_g(info, "digits", 5))
                sl = round(price - dist if side == "buy" else price + dist, digits)
                tp = round(price + rr * dist if side == "buy" else price - rr * dist, digits)
                base.update(sl=sl, tp=tp)
                req2 = None
                if self.rb is not None:                                        # Risk Manager (v2)
                    req2 = RE.TradeRequest(did, sym, side, price, sl, tp, h["mode"])
                    try:
                        if acct2 is None:
                            raise RE.RiskRefused("RISK_BOOK_UNAVAILABLE", "учёт бюджета риска не сверен")
                        calc = RE.assess(self.rb.cfg, req2, self._spec(sym, info, price), self._quote(sym, tick), acct2)
                        vol = calc["volume"]
                    except RE.RiskRefused as e:
                        self._v2_refused(cid, e, base, rep)
                        continue
                else:
                    vol, calc = self.size(info, price, sl, acc)                # Risk Manager (v1)
                    if vol is None:
                        S.log(cid, "risk", "risk.risk_manager", "refused", "минимальный лот превышает риск/номинал по "
                              "лимитам владельца — сделка не исполнима", code="MIN_LOT_ABOVE_CAP", detail=calc, **base)
                        rep["refused"].append({**base, "code": "MIN_LOT_ABOVE_CAP"})
                        continue
                # Portfolio Manager: одна позиция на символ, без однонаправленных позиций по коррелированным соседям
                peer = FAM.CORR_PEERS.get(sym)
                busy = open_syms.get(sym)
                peer_same = open_syms.get(peer) if peer else None
                if busy or (peer_same and peer_same["side"] == side):
                    why_p = (f"по {sym} уже есть позиция отдела" if busy else
                             f"уже открыта позиция в ту же сторону по коррелированному {peer}")
                    S.log(cid, "portfolio", "risk.portfolio_manager", "refused", why_p, code="PORTFOLIO_OVERLAP",
                          detail=calc, volume=vol, **base)
                    rep["refused"].append({**base, "code": "PORTFOLIO_OVERLAP"})
                    continue
                if req2 is not None and md == "execute":                       # атомарный резерв всех лимитов v2
                    try:
                        rv = self.rb.reserve(req2, calc, acct2, floating)
                    except RE.RiskRefused as e:
                        self._v2_refused(cid, e, base, rep, volume=vol)
                        continue
                    if rv["status"] == "duplicate":
                        continue
                reason = (f"{fam.label} «{fam.description}» ({h['mode']}): условие на закрытии бара "
                          f"{time.strftime('%Y-%m-%d %H:%M', time.gmtime(bar_ms / 1000))} UTC, режим рынка {regime}, "
                          f"стоп {h['params'].get('stop_atr')}·ATR, цель {rr}R, риск ≈ ${calc['risk_usd']}")
                cand = {**base, "volume": vol, "reason": reason, "risk": calc}
                rep["candidates"].append(cand)
                S.log(cid, "portfolio", "risk.portfolio_manager", "candidate", reason, volume=vol, detail=calc, **base)
                if md != "execute":
                    S.log(cid, "execution", "risk.paper_execution", "observed", "режим наблюдения: заявка не отправлена",
                          code="OBSERVE", volume=vol, **base)
                    continue
                d = Decision(did, sym, side, vol, sl, tp, f"{h['strategy']}@{h['version']}|{h['mode']}", reason,
                             CHAIN)
                try:
                    r = self.eng.open(d)
                    if req2 is not None and r["status"] == "rejected":       # окончательный отказ — резерв снимается
                        self.rb.release(did, "заявка отклонена (окончательный статус)")
                    rep["actions"].append({**base, "status": r["status"]})
                    if r["status"] in ("open", "unknown"):
                        rep["external_orders_sent"] += 1
                        open_syms[sym] = {"symbol": sym, "side": side}
                    S.log(cid, "execution", "risk.paper_execution", r["status"], f"исполнение: {r['status']}",
                          volume=vol, detail=(r.get("intent") or {}).get("risk"), **base)
                except (DemoBlocked, GuardDenied) as e:
                    if req2 is not None and e.code != "DUPLICATE_AT_BROKER":  # не отправлялась — резерв снимается
                        self.rb.release(did, f"заявка не отправлена: {e.code}")
                    rep["refused"].append({**base, "code": e.code})
                    S.log(cid, "execution", "risk.risk_manager", "blocked", str(e), code=e.code, volume=vol, **base)
        if self.rb is not None and acct2 is not None:
            try:
                rep["risk_v2"], _ = self._risk_sync(cid)                       # исполнения этого шага
            except Exception as e:  # noqa: BLE001
                rep["errors"].append(f"учёт бюджета риска v2: {type(e).__name__}: {e}"[:300])
                S.error(cid, "risk_v2", f"{type(e).__name__}: {e}"[:300])
        perf = self.performance(float(acc["equity"]) if acc.get("equity") else None)
        rep["performance"] = perf
        proposals = self._propose(perf)
        rep["new_proposals"] = proposals
        rep["director"] = self.director_summary(rep)
        return self._save(rep)

    def _v2_refused(self, cid: str, e: "RE.RiskRefused", base: dict, rep: dict, **kw) -> None:
        """Временный отказ v2 (лимит заявок в минуту, учёт не сверен, котировка не свежая, маржа не рассчитана)
        откладывает решение в пределах окна входа; остальные — окончательный отказ по этому бару."""
        did = base["decision_id"]
        if e.code in RE.TRANSIENT:
            if did not in self._deferred:
                self._deferred.add(did)
                self.store.log(cid, "risk", "risk.risk_manager", "deferred", f"{e} — решение отложено в пределах окна "
                               "входа", code=e.code, detail=e.detail, **{**base, "decision_id": None})
            rep["refused"].append({**base, "code": e.code, "final": False})
            return
        self.store.log(cid, "risk", "risk.risk_manager", "refused", str(e), code=e.code, detail=e.detail, **base, **kw)
        rep["refused"].append({**base, "code": e.code})

    # ---- Risk Engine v2: данные брокера для оценки и учёта бюджета
    def _spec(self, sym: str, info, price: float) -> RE.SymbolSpec:
        m = self.c.mt5
        mpl = m.order_calc_margin(m.ORDER_TYPE_BUY, sym, 1.0, price)
        if mpl is None:
            raise RE.RiskRefused("MARGIN_UNKNOWN", f"{sym}: маржа не рассчитана терминалом")
        return RE.SymbolSpec.from_mt5(info, float(mpl))

    def _quote(self, sym: str, tick) -> RE.Quote:
        age = (self.c.freshness(sym, tick) or {}).get("age_s")
        return RE.Quote(float(_g(tick, "bid")), float(_g(tick, "ask")), 1e9 if age is None else float(age))

    def _acct_v2(self) -> RE.Account:
        """Снимок счёта: время берётся ДО чтения — исполненное после снимка RiskBook считает ожидающим."""
        m = self.c.mt5
        ts = int(self.c.clock() * 1000)
        a = m.account_info()
        notional = 0.0
        for p in m.positions_get() or ():
            info = m.symbol_info(_g(p, "symbol"))
            if info is None:
                raise MT5Unavailable(f"{_g(p, 'symbol')}: нет спецификации — номинал счёта не посчитать")
            px = float(_g(p, "price_current", 0.0) or _g(p, "price_open"))
            notional += px / float(_g(info, "trade_tick_size")) * float(_g(info, "trade_tick_value")) * float(_g(p, "volume"))
        return RE.Account(str(_g(a, "currency")), float(_g(a, "equity")), float(_g(a, "margin", 0.0) or 0.0), notional, ts)

    def _pos_numbers(self, p) -> dict:
        """Фактический риск позиции у брокера: от цены открытия до текущего стопа + запас на проскальзывание стопа.
        Позиция без стопа занимает весь дневной бюджет (новых заявок не будет)."""
        m = self.c.mt5
        sym = _g(p, "symbol")
        info, tick = m.symbol_info(sym), m.symbol_info_tick(sym)
        per = float(_g(info, "trade_tick_value")) / float(_g(info, "trade_tick_size"))
        vol, po, sl = float(_g(p, "volume")), float(_g(p, "price_open")), float(_g(p, "sl") or 0.0)
        spread = max(0.0, float(_g(tick, "ask")) - float(_g(tick, "bid"))) if tick is not None else 0.0
        cfg = self.rb.cfg
        risk = ((abs(po - sl) + cfg.stop_slippage_spreads * spread) * per * vol) if sl else cfg.daily_risk_budget_usd
        buy = _g(p, "type") == m.POSITION_TYPE_BUY
        mg = m.order_calc_margin(m.ORDER_TYPE_BUY if buy else m.ORDER_TYPE_SELL, sym, vol, po) or 0.0
        s = 1 if buy else -1
        return {"symbol": sym, "side": "buy" if buy else "sell", "volume": vol, "risk": round(risk, 2),
                "margin": float(mg), "notional": po * per * vol,
                "legs": {str(_g(info, "currency_base")): s, str(_g(info, "currency_profit")): -s},
                "floating": float(_g(p, "profit", 0.0) or 0.0) + float(_g(p, "swap", 0.0) or 0.0)}

    def _utc_ms(self, server_ms) -> int:
        try:
            return int(self.c.utc_s(int(server_ms) / 1000) * 1000)
        except MT5Unavailable:
            return int(server_ms)

    def _risk_sync(self, cid: str) -> tuple[dict, dict]:
        """Учёт бюджета ↔ журнал исполнения ↔ брокер (после сверки движка): окончательные исполнения, частичные и
        полные закрытия по сделкам брокера (день убытка — по времени исполнения), изменение стопа, подтверждённые
        отказы, позиции отдела без резерва (миграция с v1, перезапуск). Неокончательный статус резерв не снимает."""
        rb, led, m, S = self.rb, self.eng.ledger, self.c.mt5, self.store
        pos_by_tag = {_g(p, "comment"): p for p in (m.positions_get() or ()) if _g(p, "magic") == MAGIC}
        pend_tags = {_g(o, "comment") for o in (m.orders_get() or ()) if _g(o, "magic") == MAGIC}
        deals_by_tag: dict[str, list] = {}
        for x in led.deals(0):
            deals_by_tag.setdefault(x["tag"], []).append(x)
        floating: dict[str, float] = {}

        def net(x):
            return float(sum((x[k] or 0.0) for k in ("profit", "commission", "swap", "fee")))

        for it in led.intents():
            did = it["decision_id"]
            if not did.startswith("desk:") or it["state"] in ("pending", "unknown"):
                continue                                                # статус не окончателен — резерв держится
            r = rb.reservation(did)
            deals = sorted(deals_by_tag.get(it["tag"], []), key=lambda x: x["time_ms"] or 0)
            if it["state"] in ("rejected", "blocked"):
                if r is not None and r["status"] == "reserved" and not deals:
                    rb.release(did, f"окончательный статус: {it['state']}")
                continue
            p = pos_by_tag.get(it["tag"])
            n = self._pos_numbers(p) if p is not None else None
            if n is not None:
                floating[did] = n["floating"]
                if r is None:
                    row = S.decision_by_id(did) or {}
                    rb.adopt(did, symbol=n["symbol"], side=n["side"], mode=row.get("mode") or did.split(":")[1],
                             currencies=n["legs"], risk_usd=n["risk"], margin_usd=n["margin"],
                             notional_usd=n["notional"], volume=n["volume"])
                    S.log(cid, "risk", "risk.risk_manager", "adopted", f"позиция отдела учтена в бюджете риска v2 по "
                          f"данным брокера: риск ${n['risk']:.2f}", code="RISK_ADOPT", decision_id=did, symbol=n["symbol"])
                elif r["status"] in ("reserved", "partial"):
                    rb.fill(did, filled_volume=n["volume"], filled_risk_usd=n["risk"], filled_margin_usd=n["margin"],
                            filled_notional_usd=n["notional"], final=it["tag"] not in pend_tags)
                elif r["status"] == "committed" and abs(n["risk"] - float(r["risk_usd"])) > 0.01:
                    try:
                        rb.amend_stop(did, n["risk"], floating)
                    except RE.RiskRefused as e:
                        S.error(cid, "risk_v2", f"{did}: стоп у брокера расширен сверх бюджета: {e}"[:300], n["symbol"])
            outs = [x for x in deals if x["entry"] == "out"]
            for x in deals:
                last_out = it["state"] == "closed" and outs and x is outs[-1]
                if x["entry"] == "out" and n is not None:               # частичное закрытие открытой позиции
                    rb.record_deal(did, str(x["deal_ticket"]), net(x), self._utc_ms(x["time_ms"]), closed=False,
                                   remaining_risk_usd=n["risk"], remaining_margin_usd=n["margin"],
                                   remaining_notional_usd=n["notional"])
                else:
                    rb.record_deal(did, str(x["deal_ticket"]), net(x), self._utc_ms(x["time_ms"]), closed=bool(last_out))
        # резерв без намерения в журнале (сбой между резервом и отправкой): снимается, только если у брокера нет
        # ни позиции, ни сделки с меткой этого решения
        now_ms = int(self.c.clock() * 1000)
        for r in rb.active():
            if r["status"] == "reserved" and led.get(r["decision_id"]) is None and now_ms - r["created_ms"] > 120_000:
                tag = "cp:" + hashlib.sha256(r["decision_id"].encode()).hexdigest()[:12]
                if not self.eng._find_by_tag(tag):
                    rb.release(r["decision_id"], "нет намерения в журнале и сделки у брокера")
        return rb.state(floating), floating

    def bars_held(self, symbol: str, tf: str, signal_bar_ms: int) -> int:
        """Сколько баров позиции уже закрылось — как в исследовании: вход на открытии бара, следующего за баром условия,
        выход по времени на закрытии max_bars-го бара начиная с бара входа (simulator.simulate: last = e+max_bars-1).
        Считаются закрытые бары сервера, а не календарное время: выходные и праздники баров не добавляют."""
        now = int(self.c.clock())
        start = signal_bar_ms // 1000
        rows = self.c.candles(symbol, tf, start, now)
        return sum(1 for r in rows if r.get("closed") and int(r["open_time_ms"]) > signal_bar_ms)

    def _time_exits(self, cid: str, rep: dict) -> None:
        for it in self.eng.ledger.intents(("open",)):
            if not it["decision_id"].startswith("desk:"):
                continue
            row = self.store.decision_by_id(it["decision_id"]) or {}
            tf = row.get("tf") or "1d"
            max_bars = FAM.MAX_BARS.get(tf, 20)
            try:
                sig_ms = int(row.get("bar_ms") or it["decision_id"].rsplit(":", 1)[1])
                held = self.bars_held(it["symbol"], tf, sig_ms)
            except (MT5Unavailable, ValueError, KeyError) as e:
                # история недоступна — досрочно не закрываем (иначе расхождение с моделью); позиция под SL/TP брокера
                rep["errors"].append(f"выход по времени {it['symbol']}: {type(e).__name__}: {e}"[:300])
                self.store.error(cid, "time_exit", f"{type(e).__name__}: {e}"[:300], it["symbol"])
                continue
            if held >= max_bars:
                try:
                    r = self.eng.close(it["decision_id"], reason=f"выход по времени: {max_bars} баров ({tf})")
                    self.store.log(cid, "execution", "risk.paper_execution", r["status"], f"выход по времени: "
                                   f"закрыто {held} из {max_bars} баров ({tf}), как в исследовании",
                                   decision_id=it["decision_id"], symbol=it["symbol"])
                except (DemoBlocked, GuardDenied) as e:
                    rep["refused"].append({"stage": "time_exit", "code": e.code})

    def foreign_and_pending(self, cid: str, rep: dict) -> bool:
        """Отложенные ордера и чужие позиции на счёте. Отдел шлёт только рыночные заявки, поэтому отложенный ордер
        с меткой отдела — неизвестное состояние (новые заявки блокируются). Ручные ордера и позиции владельца
        не трогаются, но показываются предупреждением. Возвращает True, если новые заявки надо заблокировать."""
        from brokers.mt5.demo_engine import MAGIC
        orders = self.c.mt5.orders_get() if hasattr(self.c.mt5, "orders_get") else ()
        if orders is None:
            raise MT5Unavailable(f"orders_get: {self.c.mt5.last_error()}")
        own = [o for o in orders if int(_g(o, "magic") or 0) == MAGIC]
        foreign = [o for o in orders if int(_g(o, "magic") or 0) != MAGIC]
        fpos = [x for x in (self.c.mt5.positions_get() or ()) if int(_g(x, "magic") or 0) != MAGIC]
        warn = []
        if foreign:
            warn.append(f"на счёте {len(foreign)} отложенных ордеров не от отдела (ручные) — отдел их не трогает")
        if fpos:
            warn.append(f"на счёте {len(fpos)} позиций не от отдела (ручные) — отдел их не трогает; маржа учитывается")
        if warn:
            rep.setdefault("warnings", []).extend(warn)
            self.store.log(cid, "guard", "risk.risk_manager", "warning", "; ".join(warn), code="FOREIGN_ON_ACCOUNT")
        if own:
            msg = (f"на счёте {len(own)} отложенных ордеров с меткой отдела, хотя отдел отправляет только рыночные "
                   "заявки — новые заявки не отправляются до выяснения")
            rep["errors"].append(msg)
            self.store.log(cid, "guard", "risk.risk_manager", "blocked", msg, code="UNKNOWN_PENDING_ORDER",
                           detail={"tickets": [int(_g(o, "ticket") or 0) for o in own]})
            return True
        return False

    # ---- Performance Analyst: отдельно по режимам, стратегиям и режимам рынка
    def performance(self, equity: float | None = None) -> dict:
        """Фактические результаты закрытых сделок отдела по режимам (журнал исполнения ↔ сделки брокера).
        Сделка = позиция: все её сделки брокера (вход, частичные и полное закрытие) с комиссией, свопом и сборами
        суммируются один раз. Открытые позиции не учитываются. Доходность — от средств счёта до этих результатов."""
        intents = {i["tag"]: i for i in self.eng.ledger.intents()}
        by_tag: dict[str, list] = {}
        for x in self.eng.ledger.deals():
            by_tag.setdefault(x["tag"], []).append(x)
        out = {m: {"trades": 0, "net_usd": 0.0, "r": [], "nets": [], "by_regime": {}, "by_strategy": {}} for m in MODES}
        for tag, deals in by_tag.items():
            it = intents.get(tag)
            if not it or not it["decision_id"].startswith("desk:") or it["state"] != "closed":
                continue
            if not any(x["entry"] == "out" for x in deals):
                continue
            row = self.store.decision_by_id(it["decision_id"]) or {}
            m = row.get("mode")
            if m not in out:
                continue
            net = float(sum((x["profit"] or 0) + (x["commission"] or 0) + (x["swap"] or 0) + (x["fee"] or 0)
                            for x in deals))
            risk = (json.loads(it["risk"] or "{}") or {}).get("risk_to_stop") or 0
            r = net / risk if risk else None
            for o in (out[m], out[m]["by_regime"].setdefault(row.get("regime") or "?", {"trades": 0, "net_usd": 0.0,
                                                                                         "r": [], "nets": []}),
                      out[m]["by_strategy"].setdefault(row.get("hypothesis_id") or "?", {"trades": 0, "net_usd": 0.0,
                                                                                          "r": [], "nets": []})):
                o["trades"] += 1
                o["net_usd"] += net
                o["nets"].append(net)
                if r is not None:
                    o["r"].append(r)

        def fin(s):
            rs, nets = s.pop("r"), s.pop("nets")
            s["net_usd"] = round(s["net_usd"], 2)
            s["wins"] = sum(1 for v in nets if v > 0)
            s["losses"] = sum(1 for v in nets if v <= 0)
            s["win_rate"] = round(s["wins"] / len(nets), 3) if nets else None
            gw, gl = sum(v for v in nets if v > 0), -sum(v for v in nets if v < 0)
            s["profit_factor"] = round(gw / gl, 3) if gl > 0 else None
            s["expectancy_r"] = round(float(np.mean(rs)), 4) if rs else None
            s["net_r"] = round(float(np.sum(rs)), 3) if rs else None
            return s
        total = sum(out[m]["net_usd"] for m in MODES)
        base = (equity - total) if equity else None
        for m in MODES:
            for key in ("by_regime", "by_strategy"):
                for k in out[m][key]:
                    fin(out[m][key][k])
            fin(out[m])
            out[m]["return_pct"] = round(out[m]["net_usd"] / base * 100, 4) if base and base > 0 else None
            out[m]["note"] = ("эксперимент: результат не является доказательством прибыльности" if m == "experimental"
                              else "проверенные стратегии")
        return out

    def _propose(self, perf: dict) -> list[str]:
        """Систематическое формирование улучшений: только предложения (новое исследование), без изменения кода/лимитов."""
        made = []
        for m in MODES:
            for hid, s in perf[m]["by_strategy"].items():
                if s["trades"] >= FORWARD_MIN_TRADES and (s["expectancy_r"] or 0) < 0:
                    if self.store.propose("revoke_admission", f"{hid}: {s['trades']} сделок в режиме {m}, ожидание "
                                          f"{s['expectancy_r']} R < 0 — предложено отозвать допуск", s,
                                          hypothesis_id=hid):
                        made.append(f"revoke_admission:{hid}")
            for reg, s in perf[m]["by_regime"].items():
                if s["trades"] >= PROPOSAL_MIN_TRADES and (s["expectancy_r"] or 0) < 0:
                    if self.store.propose("restudy_regime_filter", f"режим рынка {reg}: {s['trades']} сделок ({m}), "
                                          f"ожидание {s['expectancy_r']} R < 0 — предложено НОВОЕ исследование с "
                                          "фильтром режима на свежих данных (без изменения допущенной стратегии)", s,
                                          regime=reg):
                        made.append(f"restudy_regime_filter:{reg}")
        return made

    # ---- Director: сводка владельцу
    def director_summary(self, rep: dict) -> dict:
        p = rep.get("performance") or {}
        return {"mode": rep.get("mode"), "admitted": len(rep.get("admitted") or []),
                "candidates": len(rep.get("candidates") or []), "refused": len(rep.get("refused") or []),
                "orders_sent": rep.get("external_orders_sent", 0), "errors": len(rep.get("errors") or []),
                "experimental": {k: p.get("experimental", {}).get(k) for k in ("trades", "net_usd", "expectancy_r")},
                "validated": {k: p.get("validated", {}).get(k) for k in ("trades", "net_usd", "expectancy_r")},
                "open_proposals": sum(1 for x in self.store.proposals() if x["status"] == "proposed")}

    def _save(self, rep: dict) -> dict:
        if self.status_path:
            self.status_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.status_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(rep, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
            os.replace(tmp, self.status_path)
        return rep
