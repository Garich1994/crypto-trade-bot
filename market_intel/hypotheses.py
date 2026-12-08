"""Hypothesis Researcher: генератор гипотез по наблюдениям Market Intelligence (НЕ торговые решения).

Каждая гипотеза содержит: источник наблюдения, режим, паттерн, условия, горизонт, критерии проверки, возможные
причины неудачи, необходимые данные, уникальный идентификатор и версию.

Защита от множественных проверок:
1. Каждая сгенерированная гипотеза включается в семейство СРАЗУ (даже если её никогда не проверят) — нельзя
   «нагенерировать сотню и показать лучшую».
2. Поправка Бонферрони с ЗАРАНЕЕ объявленным размером семейства (`FAMILY_DECLARED` на владельца и версию
   шаблонов): α каждой гипотезы = 0,05 / FAMILY_DECLARED — одинаково для всех членов семейства, независимо от
   порядка регистрации (Phase 07: прежнее α = 0,05 / размер на момент регистрации давало первым гипотезам более
   мягкий порог). Когда семейство заполнено, новые гипотезы получают статус `family_budget_exhausted` и не
   проверяются, пока владелец не объявит новое семейство. Дополнительно сообщается поправка Бенджамини–Хохберга
   (`bh_adjust`) с тем же m = FAMILY_DECLARED.
5. Гипотеза из синтетических/сценарных наблюдений не может быть связана с правилом и перспективным протоколом
   (`link_lab`/`forward_spec` отказывают): подтверждающая проверка — только для наблюдений на исторических данных.
3. Число новых гипотез за прогон ограничено (`MAX_PER_RUN`).
4. Гипотеза с теми же материальными полями не создаётся повторно; изменённые условия — новая ВЕРСИЯ той же линии.

Связь с исследовательским контуром: гипотеза → реализация правила в Strategy Lab (человек/разработчик) →
`link_lab` (регистрация в реестре Strategy Lab с параметрами, замороженными триггером) → перспективный протокол
Backtesting Engine (`forward_spec` → `prospective.make_forward_protocol`, ≥ 90 дней и ≥ 30 сделок — это минимумы,
а не подтверждение). Автоматического торгового решения нет ни на одном шаге.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from contextlib import contextmanager
from dataclasses import asdict, dataclass

from backtest_engine import prospective

TEMPLATE_VERSION = "mi-templates-1"
MAX_PER_RUN = 5
ALPHA = 0.05
FAMILY_DECLARED = 50
STATUSES = ("proposed", "blocked_data", "linked_strategy", "forward_registered", "retired", "family_budget_exhausted")
_TRANSITIONS = {"proposed": {"linked_strategy", "retired", "blocked_data"},
                "blocked_data": {"proposed", "retired"},
                "linked_strategy": {"forward_registered", "retired"},
                "forward_registered": {"retired"}, "retired": set(), "family_budget_exhausted": {"retired"}}


class HypothesisError(Exception):
    pass


@dataclass(frozen=True)
class Hypothesis:
    template: str
    observation_source: dict          # модуль, id наблюдения, происхождение данных
    regime: str
    pattern: str
    conditions: dict
    horizon_bars: int
    tf: str
    universe: tuple
    test_criteria: dict
    failure_reasons: tuple
    required_data: tuple
    missing_data: tuple = ()
    template_version: str = TEMPLATE_VERSION
    is_trade_decision: bool = False

    def material(self) -> dict:
        d = asdict(self)
        d.pop("observation_source")   # одно и то же предположение из разных наблюдений — одна гипотеза
        return d

    @property
    def lineage_id(self) -> str:
        key = json.dumps([self.template, self.pattern, self.tf, sorted(self.universe)], ensure_ascii=False)
        return "ml_" + hashlib.sha256(key.encode()).hexdigest()[:12]

    @property
    def hypothesis_id(self) -> str:
        return "mh_" + hashlib.sha256(json.dumps(self.material(), sort_keys=True, ensure_ascii=False,
                                                 default=str).encode()).hexdigest()[:16]


def _criteria(horizon: int) -> dict:
    return {"protocol": "prospective", "min_days": prospective.MIN_DAYS, "min_trades": prospective.MIN_TRADES,
            "min_coverage": prospective.MIN_COVERAGE, "primary_metric": "средний результат в R после комиссий",
            "success": "нижняя граница 95 % ДИ (блочный бутстрэп) > 0 при α семейства",
            "horizon_bars": horizon, "costs": "комиссии и проскальзывание по модели Backtesting Engine",
            "dependence": "блочный бутстрэп и эффективный размер выборки (n_eff) — сделки зависимы",
            "pre_registered": True}


_BASE_FAIL = ("эффект — следствие малой выборки или множественных сравнений",
              "издержки (комиссия, проскальзывание) больше эффекта",
              "смена режима рынка после наблюдения")


def generate(observations: dict, *, tf: str, max_per_run: int = MAX_PER_RUN,
             data_labels: tuple = ()) -> list[Hypothesis]:
    """observations: {"regime": {sym: regime-result}, "anomalies": [items], "correlation": result}.
    Детерминированно: одинаковые наблюдения → одинаковые гипотезы в одинаковом порядке."""
    out: list[Hypothesis] = []
    regimes = observations.get("regime", {}) or {}
    for a in sorted(observations.get("anomalies", []) or [], key=lambda x: (x["anomaly_id"])):
        if a.get("confidence") not in ("medium", "high"):
            continue
        sym = a["symbol"]
        reg = (regimes.get(sym) or {}).get("regime", "Undetermined")
        if a["kind"] == "price" and a.get("z") is not None:
            direction = "up" if a["z"] > 0 else "down"
            out.append(Hypothesis(
                "post_shock_reversal", {"module": "anomaly", "anomaly_id": a["anomaly_id"],
                                        "provenance": a.get("provenance")},
                reg, "экстремальное изменение цены за бар (|z| ≥ 4)",
                {"abs_return_z_min": 4.0, "shock_direction": direction, "regime": reg}, 6, tf, (sym,),
                _criteria(6), _BASE_FAIL + ("движение отражает новую информацию (переоценку), а не перегиб",),
                ("закрытые свечи " + tf, "объём"), ()))
        elif a["kind"] == "volume" and a.get("z") is not None and a["z"] > 0 and reg in ("Bullish", "Bearish"):
            out.append(Hypothesis(
                "volume_trend_continuation", {"module": "anomaly", "anomaly_id": a["anomaly_id"],
                                              "provenance": a.get("provenance")},
                reg, "аномальный объём в трендовом режиме",
                {"volume_z_min": 4.0, "regime": reg}, 12, tf, (sym,), _criteria(12),
                _BASE_FAIL + ("всплеск объёма — разовое событие (листинг, ребалансировка), не продолжение",),
                ("закрытые свечи " + tf, "объём в валюте котировки"), ()))
    for sym in sorted(regimes):
        r = regimes[sym]
        if r.get("regime") == "Low Liquidity":
            out.append(Hypothesis(
                "low_liquidity_costs", {"module": "regime", "symbol": sym, "rules": r.get("rules_version")},
                "Low Liquidity", "низкий оборот относительно собственной истории",
                {"turnover_percentile_max": 10.0}, 6, tf, (sym,), _criteria(6),
                _BASE_FAIL + ("свечной объём не отражает стакан",),
                ("закрытые свечи " + tf, "снимки стакана (спред, глубина)"), ("снимки стакана",)))
    corr = observations.get("correlation") or {}
    for br in observations.get("pattern_breaks", []) or []:
        pair = tuple(br["symbol"].split("/"))
        out.append(Hypothesis(
            "correlation_reconvergence", {"module": "anomaly.pattern_break", "anomaly_id": br["anomaly_id"]},
            "n/a", "резкое изменение корреляции пары", {"corr_change_min": 0.5, "window": corr.get("window")},
            24, tf, pair, _criteria(24),
            _BASE_FAIL + ("структурный сдвиг (делистинг, изменение токеномики) — связь не восстановится",),
            ("закрытые свечи " + tf + " обоих инструментов",), ()))
    uniq, seen = [], set()
    for h in out:
        if h.hypothesis_id not in seen:
            seen.add(h.hypothesis_id)
            uniq.append(Hypothesis(**{**h.__dict__, "observation_source": {**h.observation_source,
                                                                           "data_labels": list(data_labels)}}))
    return uniq[:max_per_run]


def bh_adjust(pvalues: list[float], m: int = FAMILY_DECLARED) -> list[float]:
    """Поправка Бенджамини–Хохберга (q-значения) при размере семейства m (≥ числа p-значений)."""
    n = len(pvalues)
    m = max(int(m), n)
    order = sorted(range(n), key=lambda i: pvalues[i])
    q = [0.0] * n
    prev = 1.0
    for rank in range(n, 0, -1):
        i = order[rank - 1]
        prev = min(prev, pvalues[i] * m / rank)
        q[i] = min(1.0, prev)
    return q


SCHEMA = """
CREATE TABLE IF NOT EXISTS mi_hypotheses (
    hypothesis_id TEXT NOT NULL, owner_user_id INTEGER NOT NULL, lineage_id TEXT NOT NULL, version INTEGER NOT NULL,
    created_ms INTEGER NOT NULL, material TEXT NOT NULL, observation TEXT NOT NULL, family_size_at INTEGER NOT NULL,
    alpha REAL NOT NULL, status TEXT NOT NULL, lab_hypothesis_id TEXT, note TEXT,
    PRIMARY KEY (owner_user_id, hypothesis_id)
);
CREATE TRIGGER IF NOT EXISTS mi_hyp_frozen BEFORE UPDATE OF hypothesis_id, owner_user_id, lineage_id, version,
    created_ms, material, observation, family_size_at, alpha ON mi_hypotheses
    BEGIN SELECT RAISE(ABORT, 'гипотеза зафиксирована'); END;
CREATE TRIGGER IF NOT EXISTS mi_hyp_no_delete BEFORE DELETE ON mi_hypotheses
    BEGIN SELECT RAISE(ABORT, 'гипотезы не удаляются'); END;
"""


class HypothesisBook:
    """Журнал гипотез Market Intelligence. Изоляция: каждая запись принадлежит owner_user_id, чтение — по нему."""

    def __init__(self, path: str = ":memory:"):
        self._con = sqlite3.connect(path, isolation_level=None)
        self._con.row_factory = sqlite3.Row
        self._con.executescript(SCHEMA)

    @contextmanager
    def _tx(self):
        try:
            self._con.execute("BEGIN IMMEDIATE")
            yield self._con
            self._con.commit()
        except Exception:
            self._con.rollback()
            raise

    def family_size(self, owner_user_id: int) -> int:
        return int(self._con.execute("SELECT COUNT(*) FROM mi_hypotheses WHERE owner_user_id=?",
                                     (int(owner_user_id),)).fetchone()[0])

    def add(self, h: Hypothesis, *, owner_user_id: int, now_ms: int | None = None) -> tuple[str, bool]:
        if h.is_trade_decision:
            raise HypothesisError("гипотеза не может быть торговым решением")
        now = int(time.time() * 1000) if now_ms is None else int(now_ms)
        with self._tx() as con:
            hid = h.hypothesis_id
            if con.execute("SELECT 1 FROM mi_hypotheses WHERE owner_user_id=? AND hypothesis_id=?",
                           (int(owner_user_id), hid)).fetchone():
                return hid, False
            ver = 1 + con.execute("SELECT COUNT(*) FROM mi_hypotheses WHERE owner_user_id=? AND lineage_id=?",
                                  (int(owner_user_id), h.lineage_id)).fetchone()[0]
            fam = 1 + con.execute("SELECT COUNT(*) FROM mi_hypotheses WHERE owner_user_id=?",
                                  (int(owner_user_id),)).fetchone()[0]
            status = ("family_budget_exhausted" if fam > FAMILY_DECLARED else
                      "blocked_data" if h.missing_data else "proposed")
            con.execute("INSERT INTO mi_hypotheses VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                        (hid, int(owner_user_id), h.lineage_id, ver, now,
                         json.dumps(h.material(), ensure_ascii=False, sort_keys=True, default=str),
                         json.dumps(h.observation_source, ensure_ascii=False, sort_keys=True, default=str),
                         fam, ALPHA / FAMILY_DECLARED, status, None, None))
        return hid, True

    def get(self, hid: str, *, owner_user_id: int) -> dict | None:
        r = self._con.execute("SELECT * FROM mi_hypotheses WHERE owner_user_id=? AND hypothesis_id=?",
                              (int(owner_user_id), hid)).fetchone()
        if not r:
            return None
        d = dict(r)
        d["material"] = json.loads(d["material"])
        d["observation"] = json.loads(d["observation"])
        return d

    def list(self, *, owner_user_id: int) -> list[dict]:
        rows = self._con.execute("SELECT hypothesis_id FROM mi_hypotheses WHERE owner_user_id=? ORDER BY created_ms",
                                 (int(owner_user_id),)).fetchall()
        return [self.get(r[0], owner_user_id=owner_user_id) for r in rows]

    def set_status(self, hid: str, to: str, *, owner_user_id: int, note: str = "", lab_id: str | None = None) -> None:
        cur = self.get(hid, owner_user_id=owner_user_id)
        if cur is None:
            raise HypothesisError("гипотеза не найдена")
        if to not in _TRANSITIONS[cur["status"]]:
            raise HypothesisError(f"переход {cur['status']} → {to} не разрешён")
        with self._tx() as con:
            con.execute("UPDATE mi_hypotheses SET status=?, note=?, lab_hypothesis_id=COALESCE(?, lab_hypothesis_id) "
                        "WHERE owner_user_id=? AND hypothesis_id=?", (to, note, lab_id, int(owner_user_id), hid))

    @staticmethod
    def _require_historical(h: dict) -> None:
        labels = h["observation"].get("data_labels")
        if labels != ["historical"]:
            raise HypothesisError("подтверждающая проверка запрещена: наблюдение не на исторических данных "
                                  f"(метки {labels or 'не указаны'})")

    def link_lab(self, hid: str, *, owner_user_id: int, registry, study_id: str, strategy: str, version: str,
                 code_hash: str, params: dict) -> str:
        """Регистрация реализованного правила в Strategy Lab (параметры там замораживаются триггером)."""
        h = self.get(hid, owner_user_id=owner_user_id)
        if h is None:
            raise HypothesisError("гипотеза не найдена")
        if h["status"] != "proposed":
            raise HypothesisError(f"связать можно только гипотезу в статусе proposed (сейчас {h['status']})")
        self._require_historical(h)
        lab_id = registry.register(study_id, strategy, version, code_hash, params,
                                   note=f"market_intel:{hid} α={h['alpha']:.5f}")
        self.set_status(hid, "linked_strategy", owner_user_id=owner_user_id, lab_id=lab_id,
                        note=f"{strategy}@{version}")
        return lab_id

    def forward_spec(self, hid: str, *, owner_user_id: int, source: str, market: str) -> dict:
        """Параметры для prospective.make_forward_protocol (стратегия передаётся отдельно)."""
        h = self.get(hid, owner_user_id=owner_user_id)
        if h is None or h["status"] != "linked_strategy":
            raise HypothesisError("перспективная проверка — только для гипотезы, связанной с реализованным правилом")
        self._require_historical(h)
        m = h["material"]
        return {"tf": m["tf"], "symbols": list(m["universe"]), "source": source, "market": market,
                "min_days": max(prospective.MIN_DAYS, m["test_criteria"]["min_days"]),
                "min_trades": max(prospective.MIN_TRADES, m["test_criteria"]["min_trades"]),
                "alpha": h["alpha"], "hypothesis_id": hid, "lab_hypothesis_id": h["lab_hypothesis_id"]}
