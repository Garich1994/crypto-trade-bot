"""Карточки «Агенты»: формат цен без экспоненты, уровни ≤ 0 или не с той стороны входа, фильтры и порядок.

Чистые функции без журнала и сети: карточка строится из готового разбора монеты (сценарий — как его отдаёт scanner._pick).
"""
from __future__ import annotations

import json
import unittest

from signal_desk import terminal_api as T
from signal_desk import universe as U

NOW = 1_800_000_000_000
HYGIENE = ("покупай", "продавай", "входи", "сигнал")
MAIN = frozenset({"BTCUSD", "ETHUSD", "SOLUSD", "XRPUSD"})


def scen(direction="long", status=None, entry=100.0, stop=97.0, take=106.0, rr=2.0, rr_net=1.2,
         strategy="trend_pullback", tf_title="Trend Pullback"):
    """Фейковый сценарий: поля как у scanner._pick (уровни уже округлены, rr и rr_net — из assess)."""
    if status is None:
        status = "LONG SETUP" if direction == "long" else "SHORT SETUP"
    return {"strategy": strategy, "version": "v1", "title": tf_title, "direction": direction, "status": status,
            "entry": entry, "stop": stop, "take": take, "rr": rr, "rr_net": rr_net, "why": "тест"}


def coin(scenario=None, tf="4h", symbol="BTCUSD", thin=False, demo=None, price=100.0):
    tfs = {k: {"trend": "восходящий", "patterns": [], "costs_round_trip_pct": 0.9, "scenario": None}
           for k in ("4h", "1d", "1h")}
    if scenario is not None:
        tfs[tf]["scenario"] = scenario
    return {"symbol": symbol, "base": symbol[:-3], "price": price, "chg24h_pct": 1.5, "tfs": tfs, "liq_usd": 2e6,
            "thin": thin, "demo": demo or [], "updated_at_ms": NOW, "venue": "gemini"}


SETT = {"cost_filter": "gemini"}


def card(c, auto=True, sett=SETT):
    return T.agent_card(c, sett, auto, "Gemini")


class FmtPriceTests(unittest.TestCase):
    def test_examples(self):
        cases = {4e-06: "0.000004", 3.65087e-06: "0.00000365087", 2400.5: "2400.5", 0: "0", -0.569: "-0.569",
                 1.0: "1", 0.5: "0.5", 100.0: "100", 123456789.4: "123456790", 1234567.9: "1234567.9"}
        for x, want in cases.items():
            self.assertEqual(T.fmt_price(x), want, x)

    def test_missing_or_non_finite_is_dash_not_zero(self):
        for x in (None, float("nan"), float("inf"), "abc", True):
            self.assertEqual(T.fmt_price(x), "—", x)

    def test_never_exponent_and_keeps_8_significant_digits(self):
        for exp in range(-12, 10):
            for m in (1, 2.5, 9.87654321):
                x = m * 10 ** exp
                s = T.fmt_price(x)
                self.assertNotIn("e", s.lower(), (x, s))
                self.assertAlmostEqual(float(s) / x, 1.0, delta=1e-7, msg=(x, s))   # 8 значащих цифр, без хвоста


class MainSymbolsTests(unittest.TestCase):
    def test_main_coins_per_venue(self):
        self.assertEqual(T._main_symbols("gemini"), MAIN)
        self.assertEqual(T._main_symbols("alpaca"), frozenset({"BTC/USD", "ETH/USD", "SOL/USD", "XRP/USD"}))
        self.assertTrue(MAIN <= set(U.SYMBOLS))


class SelectCardsTests(unittest.TestCase):
    syms = ("BTCUSD", "ETHUSD", "SOLUSD", "XRPUSD", "DOGEUSD", "PEPEUSD")
    cards = [{"symbol": "BTCUSD", "kind": "long"}, {"symbol": "ETHUSD", "kind": "wait"},
             {"symbol": "SOLUSD", "kind": "cost"}, {"symbol": "XRPUSD", "kind": "watch"},
             {"symbol": "DOGEUSD", "kind": "long"}, {"symbol": "PEPEUSD", "kind": "wait"}]

    def pick(self, scope, status):
        kept, hidden = T._select_cards(self.cards, self.syms, MAIN, scope, status)
        return [c["symbol"] for c in kept], hidden

    def test_default_main_active(self):
        self.assertEqual(self.pick("main", "active"), (["BTCUSD", "SOLUSD"], 4))

    def test_all_coins_active_keeps_kind_order_then_rank(self):
        self.assertEqual(self.pick("all", "active"), (["BTCUSD", "DOGEUSD", "SOLUSD"], 3))

    def test_main_all_kinds(self):
        self.assertEqual(self.pick("main", "all"), (["BTCUSD", "SOLUSD", "XRPUSD", "ETHUSD"], 2))

    def test_everything_shown_when_all_and_all(self):
        kept, hidden = T._select_cards(self.cards, self.syms, MAIN, "all", "all")
        self.assertEqual(len(kept), 6)
        self.assertEqual(hidden, 0)


class AgentCardTests(unittest.TestCase):
    def test_long_card_fields(self):
        c = card(coin(scen()))
        self.assertEqual(c["kind"], "long")
        self.assertEqual((c["direction"], c["entry_mode"]), ("LONG", "рынок"))
        self.assertEqual((c["entry"], c["stop"], c["take"]), ("100", "97", "106"))
        self.assertEqual(c["quality"], "R:R 2.00 до издержек, 1.20 после")
        self.assertEqual(c["tf"], "4h")
        self.assertEqual(c["reason"], "правило демоторговли, автоторговля включена")
        self.assertEqual(c["lines"][-1], {"agent": "Итог", "text": "LONG — ждёт исполнения"})

    def test_auto_off_reason(self):
        self.assertEqual(card(coin(scen()), auto=False)["reason"], "правило демоторговли, автоторговля выключена")

    def test_short_card_stop_above_entry_and_take_below(self):
        c = card(coin(scen(direction="short", entry=100.0, stop=103.0, take=94.0, rr=2.0, rr_net=1.5)))
        self.assertEqual(c["direction"], "SHORT")
        self.assertGreater(float(c["stop"]), float(c["entry"]))
        self.assertLess(float(c["take"]), float(c["entry"]))
        self.assertEqual(c["kind"], "watch")
        self.assertEqual(c["quality"], "R:R 2.00 до издержек, 1.50 после")

    def test_non_positive_target_is_shown_as_missing(self):
        # фейк из скриншота: SHORT с отрицательной целью (TRUMP −0.569) и LONG с нулевой (SHIB/BONK 0)
        short = card(coin(scen(direction="short", entry=0.6, stop=0.7, take=-0.569, rr=None, rr_net=None)))
        long_ = card(coin(scen(entry=0.00001, stop=0.000009, take=0.0, rr=None, rr_net=None)))
        for c in (short, long_):
            self.assertIsNone(c["take"])
            self.assertEqual(c["quality"], "—")
            self.assertEqual(c["kind"], "wait")
            self.assertTrue(c["reason"].startswith("Цель сценария не годится"), c["reason"])
            self.assertNotIn("-0.569", json.dumps(c, ensure_ascii=False))
        self.assertEqual(short["direction"], "SHORT")
        self.assertEqual(short["entry"], "0.6")

    def test_target_on_wrong_side_of_entry_is_missing(self):
        c = card(coin(scen(entry=100.0, stop=97.0, take=99.0, rr=None, rr_net=None)))     # LONG, цель ниже входа
        self.assertIsNone(c["take"])
        self.assertEqual(c["kind"], "wait")
        c = card(coin(scen(direction="short", entry=100.0, stop=103.0, take=101.0, rr=None, rr_net=None)))  # SHORT, цель выше
        self.assertIsNone(c["take"])

    def test_stop_on_wrong_side_is_missing(self):
        c = card(coin(scen(entry=100.0, stop=101.0, take=106.0, rr=None, rr_net=None)))   # LONG, стоп выше входа
        self.assertIsNone(c["stop"])
        self.assertEqual(c["take"], "106")
        self.assertTrue(c["reason"].startswith("Стоп сценария не годится"), c["reason"])
        self.assertEqual(c["kind"], "wait")

    def test_micro_price_full_decimal_strings(self):
        c = card(coin(scen(entry=4e-06, stop=3.5e-06, take=5.5e-06, rr=3.0, rr_net=2.5)))
        self.assertEqual((c["entry"], c["stop"], c["take"]), ("0.000004", "0.0000035", "0.0000055"))
        c = card(coin(scen(entry=3.65087e-06, stop=3.2e-06, take=4.5e-06, rr=2.0, rr_net=1.5)))
        self.assertEqual(c["entry"], "0.00000365087")
        for v in (c["entry"], c["stop"], c["take"]):
            self.assertNotIn("e", v.lower())

    def test_cost_card(self):
        c = card(coin(scen(status="BLOCKED BY COSTS", rr=2.0, rr_net=0.8)))
        self.assertEqual(c["kind"], "cost")
        self.assertEqual(c["lines"][-1]["text"], "не окупает комиссию Gemini")
        self.assertEqual(c["quality"], "R:R 2.00 до издержек, 0.80 после")

    def test_opened_demo_position(self):
        c = card(coin(scen(), demo=[{"tf": "4h", "status": "opened", "text": "открыта"}]))
        self.assertEqual((c["kind"], c["reason"]), ("long", "демопозиция открыта по правилу"))

    def test_watch_when_rule_not_in_demo(self):
        c = card(coin(scen(strategy="range_reversal", tf_title="Range Reversal")))
        self.assertEqual(c["kind"], "watch")

    def test_no_scenario_card(self):
        c = card(coin(None))
        self.assertEqual((c["kind"], c["direction"], c["entry"], c["entry_mode"], c["quality"]),
                         ("wait", "—", None, "—", "—"))
        self.assertEqual(c["lines"][1]["text"], "нет сценария")

    def test_thin_market_risk_line(self):
        c = card(coin(scen(), thin=True))
        self.assertTrue(c["lines"][2]["text"].startswith("тонкий рынок"))

    def test_lines_are_short_and_no_banned_words(self):
        for c in (card(coin(scen())), card(coin(scen(direction="short", entry=100, stop=103, take=94))),
                  card(coin(scen(status="BLOCKED BY COSTS"))), card(coin(None))):
            for line in c["lines"]:
                self.assertLessEqual(len(line["text"]), 90, line)
            blob = json.dumps(c, ensure_ascii=False).lower()
            for w in HYGIENE:
                self.assertNotIn(w, blob, (c["symbol"], w))


class TechLine(unittest.TestCase):
    def test_shared_analysis_line_on_card(self):
        c = coin()
        c["tfs"]["4h"]["ta"] = {"structure_dir": 1, "sweep": {"bias": 1}, "figures": [{"title": "Двойное дно"}],
                                "position": "S1"}
        line = next(x for x in card(c)["lines"] if x["agent"] == "Теханализ")
        self.assertEqual(line["text"], "4H: структура ↑, вынос стопов снизу, двойное дно, у S1")

    def test_no_line_without_analysis(self):
        self.assertNotIn("Теханализ", [x["agent"] for x in card(coin())["lines"]])


class CardWithoutScenario(unittest.TestCase):
    """Регрессия: монета без сценария с переданными параметрами фьючерсов не должна ронять экран «Агенты»."""

    def test_no_scenario_with_futures_params_does_not_raise(self):
        from signal_desk import terminal_api as T
        coin = {"symbol": "BTC/USD", "base": "BTC", "price": 100.0, "tfs": {"4h": {}, "1d": {}, "1h": {}}}
        card = T.agent_card(coin, {"cost_filter": "gemini"}, False, "Alpaca",
                            {"leverage": 5, "entry": "limit", "profile": "virtual"})
        self.assertIsNone(card["move"])
        self.assertIsNone(card["move_text"])


def fstat(state="open", text="Позиция открыта в фьючерсах: SHORT 4H", side="short", tf="4h"):
    return {"symbol": "BTC/USD", "state": state, "text": text, "side": side, "tf": tf}


class FuturesAwareCards(unittest.TestCase):
    """При автоторговле фьючерсами SHORT-карточка показывает статус фьючерсов, а не «на споте не исполняется»."""

    def short(self, fut):
        return T.agent_card(coin(scen(direction="short", entry=100.0, stop=103.0, take=94.0)), SETT, True, "Gemini",
                            None, fut)

    def test_short_with_futures_status_is_active(self):
        c = self.short(fstat())
        self.assertEqual(c["kind"], "futures")
        self.assertEqual(c["futures"]["text"], "Позиция открыта в фьючерсах: SHORT 4H")
        self.assertEqual([x["text"] for x in c["lines"] if x["agent"] == "Итог"], ["Позиция открыта в фьючерсах: SHORT 4H"])
        self.assertNotIn("на споте", c["reason"])

    def test_waiting_status(self):
        c = self.short(fstat("waiting", "Ждёт условия входа"))
        self.assertEqual((c["kind"], c["lines"][-1]["text"]), ("futures", "Ждёт условия входа"))

    def test_short_without_futures_or_off_stays_watch(self):
        for fut in (None, fstat("off", "автоторговля фьючерсами выключена"), fstat("none", "Сценария для фьючерсов нет")):
            c = self.short(fut)
            self.assertEqual(c["kind"], "watch", fut)
            self.assertIn("на споте", c["reason"])

    def test_long_card_keeps_kind_and_gets_futures_line(self):
        c = T.agent_card(coin(scen()), SETT, True, "Gemini", None, fstat("waiting", "Ждёт условия входа", "long"))
        self.assertEqual(c["kind"], "long")
        self.assertEqual(c["futures"]["text"], "Ждёт условия входа")
        self.assertIn({"agent": "Фьючерсы", "text": "Ждёт условия входа"}, c["lines"])

    def test_futures_kind_is_active_and_after_long(self):
        cards = [{"symbol": "BTCUSD", "kind": "cost"}, {"symbol": "ETHUSD", "kind": "futures"},
                 {"symbol": "SOLUSD", "kind": "long"}, {"symbol": "XRPUSD", "kind": "watch"}]
        kept, hidden = T._select_cards(cards, U.SYMBOLS, MAIN, "main", "active")
        self.assertEqual([c["kind"] for c in kept], ["long", "futures", "cost"])
        self.assertEqual(hidden, 1)


class LiveStatus(unittest.TestCase):
    """Блок «Живой статус анализа»: цена, тренд, ближайший уровень и расстояние до него, время разбора."""

    def c(self, **kw):
        x = coin(**kw)
        x["tfs"]["4h"].update(supports=[95.0, 90.0], resistances=[103.0, 110.0])
        return x

    def test_nearest_level_and_distance(self):
        s = T.live_status(self.c())
        self.assertEqual((s["base"], s["price"], s["trend"], s["updated_at_ms"]), ("BTC", 100.0, "восходящий", NOW))
        self.assertEqual((s["level"]["kind"], s["level"]["price"]), ("resistance", 103.0))
        self.assertAlmostEqual(s["level"]["dist_pct"], 3.0)
        self.assertIsNone(s["scenario"])

    def test_scenario_entry_distance(self):
        s = T.live_status(self.c(scenario=scen(direction="short", entry=102.0, stop=105.0, take=96.0)))
        self.assertEqual((s["scenario"]["direction"], s["scenario"]["tf"]), ("SHORT", "4h"))
        self.assertAlmostEqual(s["scenario"]["dist_pct"], 2.0)

    def test_no_levels_or_price(self):
        s = T.live_status(coin())
        self.assertIsNone(s["level"])
        s = T.live_status(coin(price=None))
        self.assertIsNone(s["level"])


class ChartTfs(unittest.TestCase):
    """Графики 5M и 15M — у основных монет; у остальных — 1H/4H/1D."""

    def test_gemini(self):
        self.assertEqual(T.chart_tfs("gemini", "BTCUSD"), ["5m", "15m", "1h", "4h", "1d"])
        self.assertEqual(T.chart_tfs("gemini", "DOGEUSD"), ["5m", "15m", "1h", "4h", "1d"])
        self.assertEqual(T.chart_tfs("gemini", "ZECUSD"), ["1h", "4h", "1d"])

    def test_alpaca(self):
        for s in ("BTC/USD", "ETH/USD", "SOL/USD", "XRP/USD"):
            self.assertEqual(T.chart_tfs("alpaca", s), ["5m", "15m", "1h", "4h", "1d"], s)
        self.assertEqual(T.chart_tfs("alpaca", "LINK/USD"), ["1h", "4h", "1d"])

    def test_auto_trading_tfs(self):
        """15M добавлен по решению владельца 20.12.2026, 5M — 21.12.2026 (включается в настройках)."""
        from signal_desk import futures_auto as FA
        self.assertEqual(FA.TFS, ("5m", "15m", "4h", "1d"))
        self.assertEqual(FA.DEFAULT_TFS, ("15m", "4h", "1d"))


if __name__ == "__main__":
    unittest.main()
