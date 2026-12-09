"""Autonomous Alpha Discovery Lab (директива QUANT INTELLIGENCE, P2) — на существующих ролях и модулях.

Цикл (`run_cycle`), каждый шаг журналируется существующими ролями:
1. Market Research / Quant Researcher — гипотеза из КАТАЛОГА с экономическим обоснованием (`CATALOG`);
2. база знаний (реестр): уже исследованное семейство × таймфрейм не повторяется, отклонённое — только с
   записанным обоснованием нового варианта (`justification`); гипотезы без достоверных данных — `blocked_data`;
3. регистрация в каталоге реестра ДО тестирования (`registered`);
4. ограниченная сетка (≤ `MAX_GRID` сочетаний, задана в семействе заранее);
5–7. исторический протокол mt5-2 (`protocol.study` + `finalize`): IS, walk-forward, стабильность, единственный OOS,
   стресс издержек, случайный контроль, CSCV/PBO, CPCV, DSR, глобальная поправка;
8. результат (успех и неудача) — в реестр и каталог (`tested`, `rejected`, `promising`);
9. предложения следующего шага (`proposals`) — текстом для владельца/исследователя, без автоматического действия;
10. перспективное — только в существующий процесс допуска: проспективное наблюдение (forward) и решение
   владельца. Цикл НЕ меняет код, торговые разрешения, допуски отдела и лимиты (проверяется тестом).

Ограничения ресурсов (`Budget`): число исследований за цикл, время, свободный диск, доля CPU (один процесс),
источники — только личное хранилище истории (терминал не нужен). Бесконечный перебор исключён: каталог
конечен, каждая гипотеза исследуется один раз, сетки фиксированы.
"""
from __future__ import annotations

import os
import shutil
import time
from dataclasses import dataclass, field

from brokers.mt5.research import families as FAM
from brokers.mt5.research import protocol as PR
from brokers.mt5.research.pipeline import Journal

MAX_GRID = 48


@dataclass(frozen=True)
class Hypothesis:
    key: str
    family: str
    tf: str
    rationale: str
    priority: int = 5
    needs_data: str | None = None          # если задано — данных нет, гипотеза не тестируется


#: Каталог: сначала уже реализованные функции (директива §9), затем новые экономически обоснованные семейства.
CATALOG: tuple[Hypothesis, ...] = (
    Hypothesis("tsmom|1d", "tsmom", "1d", "Time-series momentum: продолжение 3–12-месячных трендов во многих "
               "классах активов (Moskowitz, Ooi, Pedersen 2012); проверка на валютах и металлах MT5", 1),
    Hypothesis("xsmom|1d", "xsmom", "1d", "Cross-sectional momentum: относительная сила внутри вселенной валют и "
               "металлов (Asness, Moskowitz, Pedersen 2013)", 1),
    Hypothesis("trend_ema|4h", "trend_ema", "4h", "Trend following на 4h — уже реализовано (проверка статуса)", 3),
    Hypothesis("donchian_breakout|4h", "donchian_breakout", "4h", "Пробой канала — классика CTA (реализовано)", 3),
    Hypothesis("stat_arb_pairs|1h", "stat_arb_pairs", "1h", "Statistical arbitrage коинтегрированных пар (реализовано)", 3),
    Hypothesis("mean_reversion_rsi|1h", "mean_reversion_rsi", "1h", "Краткосрочный возврат после перепроданности "
               "(реализовано)", 3),
    Hypothesis("regime_switch|4h", "regime_switch", "4h", "Адаптация к режиму рынка (реализовано)", 3),
    Hypothesis("carry|1d", "carry", "1d", "Carry: доход от разницы ставок (своп) — экономически обоснован",
               4, needs_data="исторические ставки свопов MT5 недоступны (только текущие) — достоверной истории "
                             "издержек нет, проверка отложена"),
)


@dataclass
class Budget:
    max_studies: int = 3
    max_seconds: int = 3600
    min_free_disk_gb: float = 2.0
    nice: bool = True                           # понизить приоритет процесса (не мешать терминалу MT5)
    started: float = field(default_factory=time.time)

    def check(self, path) -> str | None:
        free = shutil.disk_usage(path).free / 1e9
        if free < self.min_free_disk_gb:
            return f"свободно {free:.1f} ГБ < {self.min_free_disk_gb} ГБ"
        if time.time() - self.started > self.max_seconds:
            return f"исчерпан лимит времени цикла {self.max_seconds} с"
        return None


def knowledge(reg, h: Hypothesis) -> dict:
    """Что корпорация уже знает: статус каталога и прошлые исследования семейства на таймфрейме."""
    item = reg.catalog_item(h.key)
    prior = reg.prior_studies(h.family, h.tf, PR.SOURCE)
    return {"catalog": item, "prior": prior}


def select(reg, catalog=CATALOG, justification: dict | None = None) -> tuple[list[Hypothesis], list[dict]]:
    """Отбор гипотез к тестированию с учётом базы знаний. Возвращает (к тестированию, пропущенные с причиной)."""
    justification = justification or {}
    todo, skipped = [], []
    for h in sorted(catalog, key=lambda x: x.priority):
        kn = knowledge(reg, h)
        st = (kn["catalog"] or {}).get("status")
        if h.needs_data:
            skipped.append({"key": h.key, "why": f"нет данных: {h.needs_data}", "status": "blocked_data"})
            continue
        fam = FAM.PAIR_FAMILY if h.family == FAM.PAIR_FAMILY.name else FAM.FAMILIES.get(h.family, (None,))[0]
        if fam is None:
            skipped.append({"key": h.key, "why": "семейство не реализовано", "status": "proposed"})
            continue
        if len(FAM.combos(fam)) > MAX_GRID:
            skipped.append({"key": h.key, "why": f"сетка {len(FAM.combos(fam))} > {MAX_GRID}", "status": "proposed"})
            continue
        if not PR.tf_allowed(fam, h.tf):
            skipped.append({"key": h.key, "why": f"таймфрейм {h.tf} не предусмотрен семейством", "status": "proposed"})
            continue
        if st in ("rejected", "retired") and h.key not in justification:
            skipped.append({"key": h.key, "why": "ранее отклонена — повтор только с обоснованием нового варианта",
                            "status": st})
            continue
        if kn["prior"] and h.key not in justification:
            skipped.append({"key": h.key, "why": f"уже исследовано ({len(kn['prior'])}): "
                            f"{kn['prior'][-1].get('decision')}", "status": "tested"})
            continue
        if st in ("tested", "promising") and h.key not in justification:
            skipped.append({"key": h.key, "why": f"в каталоге уже {st}", "status": st})
            continue
        todo.append(h)
    return todo, skipped


def _outcome_status(r: dict) -> str:
    s = r.get("status") or r.get("decision")
    if s == "confirmed_oos":
        return "promising"
    if s in ("rejected_in_sample",):
        return "rejected"
    return "tested"


def proposals(results: list[dict], skipped: list[dict]) -> list[str]:
    out = []
    for r in results:
        s = r.get("status") or r.get("decision")
        name = f"{r.get('family')} {r.get('tf')}"
        if s == "confirmed_oos":
            out.append(f"{name}: подтверждено OOS — регистрировать проспективное наблюдение (forward); "
                       "Validated только после ≥ 30 проспективных сделок и решения владельца")
        elif s in ("not_confirmed", "insufficient_sample") and ((r.get("oos") or {}).get("expectancy_r") or 0) > 0:
            out.append(f"{name}: положительное, но не доказанное ожидание — только проспективное наблюдение, без "
                       "перенастройки на уже просмотренном OOS")
        elif s == "rejected_in_sample":
            out.append(f"{name}: отклонено до OOS ({'; '.join(r.get('reasons') or [])}) — не повторять без нового "
                       "экономического обоснования")
    for k in skipped:
        if k["status"] == "blocked_data":
            out.append(f"{k['key']}: {k['why']}")
    return out


def run_cycle(reg, hist, *, budget: Budget | None = None, catalog=CATALOG, justification: dict | None = None,
              allow_oos: bool = True, journal: Journal | None = None, data_cache: dict | None = None) -> dict:
    budget = budget or Budget()
    j = journal or Journal()
    if budget.nice and hasattr(os, "nice"):
        try:
            os.nice(5)
        except OSError:
            pass
    todo, skipped = select(reg, catalog, justification)
    for k in skipped:
        if k["status"] == "blocked_data":
            h = next(x for x in catalog if x.key == k["key"])
            reg.catalog_upsert(h.key, family=h.family, tf=h.tf, rationale=h.rationale, status="blocked_data",
                               source="discovery", actor="market_research.quant_researcher", reason=k["why"])
    j.add("market_research.quant_researcher", f"каталог: к тестированию {len(todo)}, пропущено {len(skipped)}")
    results, stopped = [], None
    data_cache = data_cache if data_cache is not None else {}
    for h in todo[: budget.max_studies]:
        why = budget.check(reg.path.parent)
        if why:
            stopped = why
            break
        reg.catalog_upsert(h.key, family=h.family, tf=h.tf, rationale=h.rationale, status="registered",
                           source="discovery", actor="market_research.quant_researcher",
                           reason=(justification or {}).get(h.key, "новая гипотеза из каталога"))
        if h.tf not in data_cache:
            data_cache[h.tf] = PR.Data(hist, h.tf, PR.UNIVERSE)
        r = PR.study(reg, data_cache[h.tf], h.family, j, allow_oos=allow_oos)
        results.append(r)
    results = PR.finalize(reg, results, j) if results else []
    for r in results:
        h = next(x for x in todo if x.family == r["family"] and x.tf == r["tf"])
        reg.catalog_upsert(h.key, family=h.family, tf=h.tf, rationale=h.rationale, status=_outcome_status(r),
                           source="discovery", actor="strategy_lab.skeptic", study_id=r.get("study_id"),
                           reason=str(r.get("status") or r.get("decision")))
    props = proposals(results, skipped)
    for p in props:
        j.add("ai_management.ai_director", p)
    return {"tested": [{k: r.get(k) for k in ("family", "tf", "status", "decision", "study_id", "hypothesis_id",
                                               "oos_independence")} for r in results],
            "skipped": skipped, "remaining": [h.key for h in todo[budget.max_studies:]], "stopped": stopped,
            "proposals": props, "journal": j.to_list(), "results": results}
