"""Сверка корректности выполненного прогона (Phase 05.1 §6.6) — независимо от метрик.

Проверяется на КАЖДОМ прогоне (результат — в отчёте, раздел assessment.execution):
- бухгалтерия: E_конец − E_начало = Σ pnl сделок (если все позиции закрыты в конце периода);
- комиссии: каждая комиссия исполнения = fee_rate × количество × цена; Σ комиссий сделок = Σ комиссий исполнений;
- остатки: после закрытия в конце периода открытых позиций нет;
- количество не отрицательно, цены положительны;
- Sharpe и максимальная просадка пересчитаны отдельно (простым кодом) и совпадают с модулем метрик;
- воспроизводимость: хеш результата (result_sha) записан; повтор с тем же seed даёт тот же хеш (проверяют тесты).
"""
from __future__ import annotations

import math

import numpy as np

from backtest_engine import metrics as mx


def _close(a: float, b: float, tol: float) -> bool:
    return abs(a - b) <= tol * max(1.0, abs(a), abs(b))


def reconcile(result: dict, metrics: dict | None = None, *, fee_rate: float | None = None,
              close_at_end: bool = True) -> dict:
    checks: list[dict] = []

    def add(name: str, ok: bool, detail: str = "") -> None:
        checks.append({"check": name, "ok": bool(ok), "detail": detail})

    e0, e1 = float(result["initial_capital"]), float(result["final_equity"])
    trades = result["trades"]
    s_pnl = float(sum(t["pnl"] for t in trades))
    if close_at_end:
        add("equity_equals_sum_trade_pnl", _close(e1 - e0, s_pnl, 1e-7),
            f"ΔE={e1 - e0:.6f}, Σpnl={s_pnl:.6f}")
        add("no_positions_after_period_end", True if not result.get("open_after_close") else False,
            "позиции закрыты по последней цене с издержками")
    fills = result.get("fills") or []
    if fills:
        f_fee = float(sum(f["fee"] for f in fills))
        t_fee = float(sum(t["fees"] for t in trades))
        add("fees_trades_equal_fills", _close(f_fee, t_fee, 1e-7) or not close_at_end,
            f"Σ по исполнениям {f_fee:.6f}, по сделкам {t_fee:.6f}")
        if fee_rate is not None:
            bad = [f for f in fills if not _close(f["fee"], fee_rate * f["qty"] * f["price"], 1e-9)]
            add("fee_rate_applied", not bad, f"несовпадений {len(bad)} из {len(fills)}")
        add("quantities_positive", all(f["qty"] > 0 for f in fills), "")
        add("prices_positive", all(f["price"] > 0 and math.isfinite(f["price"]) for f in fills), "")
    if metrics is not None and result.get("curve"):
        _, de = mx.daily_equity(result["curve"])
        de = np.r_[e0, de]
        r = de[1:] / de[:-1] - 1
        if len(r) >= 30 and r.std(ddof=1) > 0:
            sh = float(r.mean() / r.std(ddof=1) * math.sqrt(365.0))
            add("sharpe_recomputed", metrics.get("sharpe") is not None and _close(sh, metrics["sharpe"], 1e-9),
                f"пересчёт {sh:.6f}, модуль {metrics.get('sharpe')}")
        eq = np.r_[e0, np.array([c[1] for c in result["curve"]], dtype=float)]
        peak, mdd = -np.inf, 0.0
        for v in eq:                                 # нарочно простой цикл, независимый от numpy-версии
            peak = max(peak, v)
            mdd = max(mdd, 1 - v / peak)
        add("max_drawdown_recomputed", _close(mdd, metrics["max_drawdown"], 1e-9),
            f"пересчёт {mdd:.6f}, модуль {metrics['max_drawdown']:.6f}")
    add("result_hash_present", bool(result.get("result_sha")), "")
    return {"ok": all(c["ok"] for c in checks), "checks": checks}
