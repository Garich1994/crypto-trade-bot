"""Статическая проверка экранов терминала (без браузера): «Демосчёт», «Агенты», «Рынок».

Вёрстка проверяется в браузере на 1360 и 1920 px; здесь — что нужные элементы есть, разрывающего перенос цифр
нет, а в текстах нет запрещённых слов.
"""
from __future__ import annotations

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1] / "miniapp" / "platform"
JS = ROOT / "js" / "sections"
BANNED = ("покупай", "продавай", "входи", "сигнал")


def src(name: str) -> str:
    return (JS / name).read_text(encoding="utf-8")


def strings(text: str) -> list[str]:
    """Строковые литералы JS (то, что видит владелец), без комментариев."""
    body = re.sub(r"//[^\n]*", "", text)
    return re.findall(r'"([^"\\]*(?:\\.[^"\\]*)*)"|`([^`]*)`', body)


class DemoScreen(unittest.TestCase):
    def test_positions_first_log_collapsed(self):
        s = src("demo.js")
        order = s[s.index("FX.root = el(\"div\", { class: \"fx-panel\" }"):]
        self.assertLess(order.index("FX.posBox"), order.index("FX.formBox"))
        self.assertLess(order.index("FX.formBox"), order.index("FX.logBox"))
        self.assertIn('el("details", { class: "card fx-log" }', s)

    def test_tf_strategy_and_chart_button(self):
        s = src("demo.js")
        for t in ('["ТФ", fxTf]', '["Стратегия", fxStrategy', '"График"', '0, "act"]'):
            self.assertIn(t, s)


class AgentsScreen(unittest.TestCase):
    def test_levels_do_not_break(self):
        s, css = src("agents.js"), (ROOT / "platform.css").read_text(encoding="utf-8")
        self.assertNotIn("overflow-wrap:anywhere", s)
        rule = re.search(r"\.tm \.kp\.lv b \{([^}]*)\}", css)
        self.assertIsNotNone(rule)
        for prop in ("white-space: nowrap", "font-variant-numeric: tabular-nums"):
            self.assertIn(prop, rule.group(1))

    def test_work_strip_and_live_status(self):
        s = src("agents.js")
        for t in ("Сейчас в работе", "Живой статус анализа", "/api/owner/terminal/futures", "openTrade"):
            self.assertIn(t, s)


class MarketChart(unittest.TestCase):
    def test_intraday_buttons_and_trade_focus(self):
        s = src("market.js")
        self.assertIn('"5m": "5M"', s)
        self.assertIn('"15m": "15M"', s)
        self.assertIn("Показать индикаторы", s)
        self.assertIn("const ta = d.ta && d.ta.ok && !focus ? d.ta : null;", s)


class Hygiene(unittest.TestCase):
    def test_no_banned_words_in_texts(self):
        for name in ("agents.js", "demo.js", "market.js"):
            for a, b in strings(src(name)):
                text = (a or b).lower()
                for w in BANNED:
                    self.assertNotIn(w, text, (name, text[:80]))


if __name__ == "__main__":
    unittest.main()
