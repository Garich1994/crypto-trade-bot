"""Заранее зарегистрированные критерии успеха и их явная проверка (Phase 05.1 §6.2).

Критерий — `{"metric": "<путь>", "op": ">=", "value": число}`. Путь — ключи через точку в контексте отчёта:
`metrics.sharpe`, `metrics.max_drawdown`, `metrics.n_trades`, `metrics.ci.sharpe.0` (нижняя граница интервала),
`stress.combined.net_pnl`, `benchmarks.table.exposure_matched.sharpe`, `validation.walk_forward.oos.sharpe` и т. д.
Имена с точкой внутри (`liquidity_x0.25`) разбираются: на каждом уровне берётся самый длинный совпадающий ключ.

Правила:
- критерии фиксируются в протоколе ДО прогона и входят в его хеш; после прогона их нельзя поменять;
- значение, которого нет (метрика не посчитана, мало данных) → NOT_EVALUABLE и считается НЕ пройденным;
- итог «PASSED» — только если пройдены ВСЕ критерии и выборка не меньше заявленного минимума;
- PASSED означает лишь «результат прошлого периода удовлетворил заранее заданным порогам». Это не разрешение на
  торговлю и не доказательство будущей прибыльности.

Старый формат `{"sharpe_min": 1.0, "max_drawdown_max": 0.2}` поддерживается: `<имя>_min` → `metrics.<имя> >=`,
`<имя>_max` → `metrics.<имя> <=`.
"""
from __future__ import annotations

import math
import operator

OPS = {">=": operator.ge, ">": operator.gt, "<=": operator.le, "<": operator.lt}


class CriteriaError(ValueError):
    pass


def normalize(criteria) -> list[dict]:
    """Привести критерии к списку `{"metric", "op", "value"}`. Пустые или некорректные — ошибка."""
    if not criteria:
        raise CriteriaError("критерии успеха не заданы")
    items: list[dict] = []
    if isinstance(criteria, dict) and "all" in criteria:
        raw = criteria["all"]
    elif isinstance(criteria, (list, tuple)):
        raw = criteria
    elif isinstance(criteria, dict):
        raw = []
        for k, v in criteria.items():
            if k.endswith("_min"):
                raw.append({"metric": f"metrics.{k[:-4]}", "op": ">=", "value": v})
            elif k.endswith("_max"):
                raw.append({"metric": f"metrics.{k[:-4]}", "op": "<=", "value": v})
            else:
                raise CriteriaError(f"непонятный критерий {k!r} (ожидается <имя>_min / <имя>_max)")
    else:
        raise CriteriaError("критерии: список или словарь")
    for c in raw:
        if not isinstance(c, dict) or set(c) - {"metric", "op", "value", "note"}:
            raise CriteriaError(f"критерий {c!r}: нужны metric, op, value")
        if c.get("op") not in OPS:
            raise CriteriaError(f"оператор {c.get('op')!r} не из {list(OPS)}")
        if not isinstance(c.get("metric"), str) or not c["metric"]:
            raise CriteriaError("metric — непустой путь")
        v = c.get("value")
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(float(v)):
            raise CriteriaError(f"value критерия {c['metric']} — конечное число")
        items.append({"metric": c["metric"], "op": c["op"], "value": float(v), **({"note": c["note"]} if "note" in c else {})})
    if not items:
        raise CriteriaError("критерии успеха не заданы")
    return items


def resolve(ctx, path: str):
    """Значение по пути с точками; ключи с точкой внутри разбираются жадно. Нет значения → None."""
    parts = path.split(".")
    cur = ctx
    i = 0
    while i < len(parts):
        if isinstance(cur, (list, tuple)):
            try:
                cur = cur[int(parts[i])]
            except (ValueError, IndexError):
                return None
            i += 1
            continue
        if not isinstance(cur, dict):
            return None
        for j in range(len(parts), i, -1):
            key = ".".join(parts[i:j])
            if key in cur:
                cur = cur[key]
                i = j
                break
        else:
            return None
    return cur


def evaluate(criteria, ctx: dict, *, min_trades: int = 0, min_days: float = 0.0) -> dict:
    items = normalize(criteria)
    out = []
    for c in items:
        v = resolve(ctx, c["metric"])
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(float(v)):
            out.append({**c, "actual": None, "status": "NOT_EVALUABLE"})
            continue
        ok = OPS[c["op"]](float(v), c["value"])
        out.append({**c, "actual": float(v), "status": "PASSED" if ok else "FAILED"})
    n_pass = sum(1 for x in out if x["status"] == "PASSED")
    n_fail = sum(1 for x in out if x["status"] == "FAILED")
    n_na = sum(1 for x in out if x["status"] == "NOT_EVALUABLE")
    m = ctx.get("metrics") or {}
    sample = []
    if min_trades and (m.get("n_trades") or 0) < min_trades:
        sample.append(f"сделок {m.get('n_trades') or 0} < заявленного минимума {min_trades}")
    if min_days and (m.get("days") or 0) < min_days:
        sample.append(f"период {m.get('days') or 0:.0f} дн. < заявленного минимума {min_days:.0f}")
    if sample:
        status = "INSUFFICIENT_SAMPLE"
    elif n_fail:
        status = "FAILED"
    elif n_na:
        status = "NOT_EVALUABLE"
    else:
        status = "PASSED"
    return {"status": status, "items": out, "passed": n_pass, "failed": n_fail, "not_evaluable": n_na,
            "sample_issues": sample,
            "meaning": "PASSED — прошлый период удовлетворил заранее заданным порогам; это не разрешение на "
                       "торговлю и не доказательство будущей прибыльности."}
