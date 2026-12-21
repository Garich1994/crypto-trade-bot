"""Статическая проверка экранов терминала (без браузера): «Рынок», «Сделки», «Журнал», «Сделка», «Анализ», «Настройки».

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
    def test_positions_first_everything_else_folded(self):
        s = src("demo.js")
        for t in ("Открытые", "Заявки", "История"):
            self.assertIn(f'"{t}"', s)
        for t in ("Открыть сделку вручную", "Статистика и комиссии", "Журнал агентов", "Другие демосчета: Gemini, Alpaca Paper"):
            self.assertRegex(s, r'fold\("[\w-]+", "' + re.escape(t))

    def test_row_opens_the_trade_chart(self):
        s = src("demo.js")
        self.assertIn('location.hash = "#/trade?id=" + p.position_id', s)
        self.assertIn('!ev.target.closest("button")', s)           # «Закрыть» не открывает график


class TradeScreen(unittest.TestCase):
    def test_pattern_levels_entry_exit_and_warning(self):
        s = src("trade.js")
        for t in ("/api/owner/terminal/futures/trade", "f.points", '"Стоп"', '"Цель"', '"Вход"', "s.exit", "warning", "steps"):
            self.assertIn(t, s)

    def test_live_pnl_every_five_seconds_without_rebuilding_the_chart(self):
        s, app = src("trade.js"), (ROOT / "js" / "app.js").read_text(encoding="utf-8")
        for t in ("/api/owner/terminal/futures/live?id=", "LIVE_MS = 5000", '"Маржа"', '"Позиция"', '"Риск до стопа"',
                  '"До цели"', "applyOptions({ price })", "s.update(LIVE.bar)", "clearInterval(LIVE.timer)"):
            self.assertIn(t, s)
        self.assertRegex(app, r'id: "trade",[^}]*live: true')
        self.assertIn("!live()) render(true)", app)                    # общее автообновление не перестраивает график


class JournalScreen(unittest.TestCase):
    def test_table_filters_summary_and_chart_link(self):
        s, app = src("journal.js"), (ROOT / "js" / "app.js").read_text(encoding="utf-8")
        self.assertRegex(app, r'id: "demo".*\n.*id: "journal", title: "Журнал"')
        for t in ("/api/owner/terminal/futures/journal", '"Монета"', '"ТФ"', '"Статус"', '"Результат"', '"Дата"', '"Пара"',
                  '"Направление"', '"Маржа / объём"', '"Вход → выход"', '"Закрытие"', '"Чистый PnL"', '"График"',
                  "побед среди закрытых", "чистый PnL закрытых", '"лучшая"', '"худшая"', 'take: "Цель"', 'stop: "Стоп"',
                  '"вручную": "Вручную"'):
            self.assertIn(t, s)



class PendingTab(unittest.TestCase):
    def test_expired_and_cancelled_orders_are_folded_under_orders_tab(self):
        s = src("demo.js")
        for t in ('FX.tab === "pending" ? fxEnded(d.ended || [])', 'fold("fx-ended", `Истёкшие и отменённые за 24 ч',
                  '"Цена заявки"', '"Причина"', "r.reason"):
            self.assertIn(t, s)

class DataSourceCaptions(unittest.TestCase):
    """Фактический источник цены виден на «Сделках», странице сделки, «Анализе» и «Рынке»."""

    def test_source_is_shown(self):
        self.assertIn('"Котировки: " + d.quotes_source', src("demo.js"))
        t = src("trade.js")
        self.assertIn('"цена " + src', t)
        self.assertIn("r.quotes_source", t)
        self.assertIn('"свечи: " + d.candles_source', t)
        self.assertIn("d.futures_source", src("agents.js"))
        self.assertIn("d.source", src("market.js"))


class AgentsScreen(unittest.TestCase):
    def test_levels_do_not_break(self):
        s, css = src("agents.js"), (ROOT / "platform.css").read_text(encoding="utf-8")
        self.assertNotIn("overflow-wrap:anywhere", s)
        self.assertRegex(css, r"\.decision \.lvls \.num \{[^}]*white-space: nowrap")
        self.assertRegex(css, r"\.tm \.num \{[^}]*font-variant-numeric: tabular-nums")

    def test_live_status_and_decisions(self):
        s = src("agents.js")
        for t in ("Живой статус анализа", "Решения агентов", "c.futures"):
            self.assertIn(t, s)


class SettingsScreen(unittest.TestCase):
    def test_agents_settings_and_corporation_links(self):
        s = src("settings.js")
        for t in ("Таймфреймы", "all_tfs", "/api/owner/terminal/futures/auto", "Корпорация и отчёты", "Монеты (до 10 ликвидных)",
                  "coins: picked(coins)"):
            self.assertIn(t, s)


class MarketChart(unittest.TestCase):
    def test_intraday_buttons_and_folded_details(self):
        s = src("market.js")
        self.assertIn('"5m": "5M"', s)
        self.assertIn('"15m": "15M"', s)
        for t in ("Подробный разбор", "Слои графика"):
            self.assertRegex(s, r'fold\("[\w-]+", "' + t)


class Phone(unittest.TestCase):
    def test_sections_are_at_the_bottom_and_do_not_cover_content(self):
        css = (ROOT / "platform.css").read_text(encoding="utf-8").replace("\r\n", "\n")
        phone = css[css.index("@media (max-width: 760px)"):]
        self.assertRegex(phone, r"\.nav \{ position: fixed;[^}]*bottom: 0")
        self.assertRegex(phone, r"main\.view \{ padding:[^}]*calc\(76px \+ env\(safe-area-inset-bottom\)\)")


class Hygiene(unittest.TestCase):
    def test_no_banned_words_in_texts(self):
        for name in ("agents.js", "demo.js", "journal.js", "market.js", "settings.js", "trade.js"):
            for a, b in strings(src(name)):
                text = (a or b).lower()
                for w in BANNED:
                    self.assertNotIn(w, text, (name, text[:80]))


if __name__ == "__main__":
    unittest.main()
