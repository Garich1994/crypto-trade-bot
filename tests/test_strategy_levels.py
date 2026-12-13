"""Уровни сценария: цель и стоп должны быть положительны и по нужную сторону от входа.

Регрессия: короткая позиция с широким стопом давала отрицательную цель (TRUMP −0.569).
Параметры стратегий не меняются; меняется только отказ от заведомо неверных уровней.
"""
from __future__ import annotations

import unittest
from unittest import mock

import pandas as pd

from signal_desk import strategies as S


def _frame(close: float, stop_short: float, stop_long: float = 0.0, rr_mid: float = 0.0) -> pd.DataFrame:
    return pd.DataFrame({
        "c": [close],
        "tp_short_stop": [stop_short],
        "tp_long_stop": [stop_long],
        "rr_mid": [rr_mid],
    })


class LevelsAtGuard(unittest.TestCase):
    def test_short_with_normal_risk_keeps_target_below_entry(self):
        t = _frame(close=100.0, stop_short=103.0)
        self.assertEqual(S.levels_at(t, 0, "trend_pullback", "short"), (100.0, 103.0, 94.0))

    def test_short_with_wide_stop_gives_no_scenario_instead_of_negative_target(self):
        # риск 60 при входе 100: цель 100 − 2·60 = −20 — недопустимо
        t = _frame(close=100.0, stop_short=160.0)
        self.assertIsNone(S.levels_at(t, 0, "trend_pullback", "short"))

    def test_zero_target_is_rejected(self):
        # риск 50 при входе 100: цель 100 − 2·50 = 0
        t = _frame(close=100.0, stop_short=150.0)
        self.assertIsNone(S.levels_at(t, 0, "trend_pullback", "short"))

    def test_long_with_non_positive_stop_is_rejected(self):
        t = _frame(close=1.0, stop_short=0.0, stop_long=0.0)
        self.assertIsNone(S.levels_at(t, 0, "trend_pullback", "long"))

    def test_range_reversal_target_on_wrong_side_is_rejected(self):
        # короткая позиция: цель обязана быть ниже входа; rr_mid выше входа — отказ
        t = pd.DataFrame({"c": [100.0], "rr_short_stop": [103.0], "rr_mid": [105.0]})
        self.assertIsNone(S.levels_at(t, 0, "range_reversal", "short"))

    def test_evaluate_last_reports_reason_for_invalid_levels(self):
        n = S.MIN_BARS + 5
        t = pd.DataFrame({"c": [100.0] * n, "atr": [5.0] * n})
        for other in ("tp", "bo", "rr", "bl"):
            for d in ("long", "short"):
                t[f"{other}_{d}"] = False
                t[f"{other}_{d}_stop"] = 0.0
        t["tp_short_stop"] = 160.0           # широкий стоп: цель 100 − 2·60 < 0
        t["tp_short"] = False
        t.loc[n - 1, "tp_short"] = True
        t["rr_mid"] = 0.0
        with mock.patch.object(S, "_watch", lambda *a, **k: ""):   # наблюдение не относится к проверке уровней
            rows = [r for r in S.evaluate_last(t, cost_side=0.0, strategies=("trend_pullback",))
                    if r["direction"] == "short"]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["status"], "BLOCKED BY RISK")
        self.assertIn("не положительны", rows[0]["why"])


if __name__ == "__main__":
    unittest.main()
