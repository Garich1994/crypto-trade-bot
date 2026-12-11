"""Качество исходных данных по таймфрейму: актуальность, последовательность, полнота, наличие сделок.

Проверяется ровно то окно свечей, по которому строится анализ (последние `window` закрытых свечей):
- актуальность: последняя закрытая свеча — последняя ожидаемая (допуск на публикацию свечи площадкой);
- последовательность: время строго растёт, без дублей, шаг ровно один интервал;
- полнота: нет пропущенных интервалов, свечей достаточно для индикаторов;
- сделки: доля свечей с нулевым объёмом (Gemini заполняет интервалы без сделок плоскими свечами).
Статус: ok — анализ строится; warn — строится с пометкой; bad — NO DATA (анализ не строится).
"""
from __future__ import annotations

TF_MS = {"5m": 300_000, "15m": 900_000, "1h": 3_600_000, "4h": 14_400_000, "1d": 86_400_000}
GRACE_MS = {"5m": 180_000, "15m": 300_000, "1h": 600_000, "4h": 900_000, "1d": 3_600_000}
ZERO_VOL_WARN, ZERO_VOL_BAD = 0.05, 0.25


def assess(rows: list, tf: str, now_ms: int, *, min_bars: int, window: int = 400) -> dict:
    step = TF_MS[tf]
    w = rows[-window:]
    ts = [int(r[0]) for r in w]
    notes, bad, warn = [], [], []
    n = len(w)
    out = {"tf": tf, "bars": n, "min_bars": min_bars, "window": window}
    if not n:
        return {**out, "status": "bad", "notes": ["нет закрытых свечей"], "fresh": False, "ordered": False,
                "missing": None, "zero_volume_share": None, "last_close_ms": None, "age_min": None}
    ordered = all(b > a for a, b in zip(ts, ts[1:]))
    dups = n - len(set(ts))
    missing = sum((b - a) // step - 1 for a, b in zip(ts, ts[1:]) if b - a > step)
    off_grid = sum(1 for x in ts if x % step) if tf != "1d" else sum(1 for x in ts if x % TF_MS["1d"])
    last_close = ts[-1] + step
    age = now_ms - last_close
    expected_last = (now_ms // step) * step                     # момент закрытия последней ожидаемой свечи
    # свежая: закрыта последняя ожидаемая свеча; предыдущая допускается, пока площадка публикует новую (GRACE)
    fresh = last_close >= expected_last or (last_close == expected_last - step and now_ms - expected_last <= GRACE_MS[tf])
    zv = sum(1 for r in w if float(r[5]) <= 0) / n
    if n < min_bars:
        bad.append(f"мало свечей: {n} < {min_bars}")
    if not ordered or dups:
        bad.append(f"нарушен порядок времени или дубли ({dups})")
    if off_grid:
        bad.append(f"свечи вне сетки интервала: {off_grid}")
    if missing:
        (bad if missing > max(2, n // 100) else warn).append(f"пропущено интервалов: {missing}")
    if not fresh:
        bad.append(f"последняя закрытая свеча {age / 60000:.0f} мин назад — данные устарели")
    if zv >= ZERO_VOL_BAD:
        bad.append(f"{zv * 100:.0f}% свечей без сделок — рынок слишком тонкий для анализа этого таймфрейма")
    elif zv >= ZERO_VOL_WARN:
        warn.append(f"{zv * 100:.0f}% свечей без сделок")
    notes = bad + warn
    status = "bad" if bad else "warn" if warn else "ok"
    if status == "ok":
        notes = [f"{n} закрытых свечей подряд, без пропусков, последняя закрыта {max(age, 0) / 60000:.0f} мин назад"]
    return {**out, "status": status, "notes": notes, "fresh": fresh, "ordered": ordered and not dups,
            "missing": missing, "zero_volume_share": round(zv, 4), "last_close_ms": last_close,
            "age_min": round(age / 60000, 1)}


def all_tfs(rows_by_tf: dict, now_ms: int, min_bars: dict) -> dict:
    return {tf: assess(rows_by_tf.get(tf, []), tf, now_ms, min_bars=min_bars[tf]) for tf in min_bars}
