"""Risk Engine v2: потолки режимов без повышения, проверка входных чисел, gross/net R:R без двойного учёта спреда,
атомарный резерв ВСЕХ ограничений (бюджет, концентрация, маржа, номинал), частичное исполнение и закрытие, потеря
ответа, перезапуск, переход суток, изменение стопа, восстановление по истории брокера."""
import tempfile
import threading
import unittest
from pathlib import Path

from brokers.mt5 import risk_engine as R

EURUSD = R.SymbolSpec("EURUSD", 0.00001, 0.00001, 1.0, 100_000, 0.01, 0.01, 100.0, "EUR", "USD", 1_160.0)
EURJPY = R.SymbolSpec("EURJPY", 0.001, 0.001, 0.6410, 100_000, 0.01, 0.01, 100.0, "EUR", "JPY", 1_160.0)
XAUUSD = R.SymbolSpec("XAUUSD", 0.01, 0.01, 1.0, 100, 0.01, 0.01, 100.0, "XAU", "USD", 3_760.0)
ACCT = R.Account("USD", 1_000_000.0, 0.0, 0.0)
Q = R.Quote(1.16000, 1.16002, 1.0)
NAN, INF = float("nan"), float("inf")


def req(did="d1", sym="EURUSD", side="buy", entry=1.16002, sl=1.15402, tp=1.17802, mode="experimental", tier=None):
    return R.TradeRequest(did, sym, side, entry, sl, tp, mode, tier)


class Config(unittest.TestCase):
    def test_owner_caps_cannot_be_exceeded_or_weakened(self):
        bad = [{"daily_risk_budget_usd": 10_001}, {"mode_caps": {"experimental": 26}},
               {"mode_caps": {"experimental": 25, "validated": 101}}, {"mode_caps": {"shadow": 1}}, {"mode_caps": {}},
               {"min_rr": 1.9}, {"target_rr": 1.5}, {"require_sl": False}, {"max_leverage": 5.1},
               {"max_margin_use": 0.31}, {"min_margin_level": 499}, {"currency_risk_cap_usd": 1_501},
               {"group_risk_cap_usd": 1_001}, {"max_open_positions": 41}, {"max_orders_per_minute": 21},
               {"max_data_age_s": 61}, {"daily_risk_budget_usd": NAN}, {"daily_risk_budget_usd": INF},
               {"daily_risk_budget_usd": -1}, {"daily_risk_budget_usd": 0}, {"max_leverage": True},
               {"stop_slippage_spreads": -0.5}, {"stop_slippage_spreads": NAN}]
        for kw in bad:
            with self.assertRaises(ValueError, msg=kw):
                R.RiskConfig(**kw)
        c = R.RiskConfig()
        self.assertEqual((c.daily_risk_budget_usd, c.mode_caps, c.min_rr, c.target_rr),
                         (10_000, {"experimental": 25.0, "validated": 100.0}, 2.0, 3.0))
        R.RiskConfig(daily_risk_budget_usd=500, mode_caps={"experimental": 10})          # строже — можно

    def test_effective_margin_limit_is_20_percent(self):
        self.assertAlmostEqual(R.RiskConfig().effective_margin_fraction, 0.20)

    def test_tick_value_check(self):
        self.assertTrue(R.tick_value_check(EURUSD, "USD", None)["ok"])
        self.assertTrue(R.tick_value_check(EURJPY, "USD", 1 / 156.0)["ok"])
        self.assertFalse(R.tick_value_check(EURJPY, "USD", 1 / 120.0)["ok"])
        self.assertIsNone(R.tick_value_check(EURJPY, "USD", None)["ok"])


class Sizing(unittest.TestCase):
    cfg = R.RiskConfig()

    def a(self, r, spec=EURUSD, q=Q, acct=ACCT, cfg=None):
        return R.assess(cfg or self.cfg, r, spec, q, acct)

    def code(self, *args, **kw):
        with self.assertRaises(R.RiskRefused) as e:
            self.a(*args, **kw)
        return e.exception.code

    def test_experimental_cap_25(self):
        c = self.a(req())                                         # стоп 600 п. = $600/лот + запас 1 спред $2
        self.assertEqual((c["cap_usd"], c["volume"]), (25.0, 0.04))
        self.assertLessEqual(c["risk_usd"], 25.0)
        self.assertGreater(c["notional_usd"], 25.0 * 100)          # номинал ≠ риску

    def test_validated_cap_100_and_smaller_explicit_tier(self):
        self.assertEqual(self.a(req(mode="validated"))["volume"], 0.16)
        self.assertEqual(self.a(req(tier=10))["volume"], 0.01)
        self.assertEqual(self.a(req(mode="validated", tier=50))["volume"], 0.08)

    def test_explicit_tier_cannot_bypass_mode_cap(self):
        c = self.a(req(tier=100))
        self.assertEqual((c["cap_usd"], c["volume"]), (25.0, 0.04))
        for t in (NAN, INF, -10, 0):
            self.assertEqual(self.code(req(tier=t)), "BAD_INPUT")

    def test_no_step_up_for_min_lot(self):
        q = R.Quote(3760.00, 3760.30, 1.0)
        r = req(sym="XAUUSD", entry=3760.30, sl=3730.30, tp=3820.30)     # минимальный лот ≈ $30,3 > $25
        with self.assertRaises(R.RiskRefused) as e:
            self.a(r, XAUUSD, q)
        self.assertEqual(e.exception.code, "MIN_LOT_ABOVE_RISK")
        self.assertIn("Shadow", str(e.exception))
        self.assertEqual(self.a(req(sym="XAUUSD", entry=3760.30, sl=3730.30, tp=3820.30, mode="validated"),
                                XAUUSD, q)["volume"], 0.03)
        self.assertEqual(self.code(req(sym="XAUUSD", entry=3760.30, sl=3587.30, tp=4106.30, mode="validated"),
                                   XAUUSD, q), "MIN_LOT_ABOVE_RISK")

    def test_shadow_and_unknown_modes_never_execute(self):
        self.assertEqual(self.code(req(mode="shadow")), "SHADOW_NO_EXECUTION")
        self.assertEqual(self.code(req(mode="live")), "UNKNOWN_MODE")
        self.assertEqual(self.code(req(mode="validated"), cfg=R.RiskConfig(mode_caps={"experimental": 25})),
                         "UNKNOWN_MODE")

    def test_spread_not_double_counted_and_exec_price_used(self):
        cfg = R.RiskConfig(stop_slippage_spreads=0)
        c = self.a(req(entry=1.16000), cfg=cfg)                 # ожидание по mid, исполнение по ask 1.16002
        self.assertEqual(c["exec_price"], 1.16002)
        self.assertEqual(c["risk_usd"], c["risk_to_stop_usd"])  # спред входа внутри расстояния, не добавлен
        self.assertAlmostEqual(c["risk_usd"], 0.04 * 600, places=6)
        s = self.a(req(side="sell", entry=1.16, sl=1.166, tp=1.142), cfg=cfg)
        self.assertEqual(s["exec_price"], 1.16000)              # продажа — по bid

    def test_gross_and_net_rr(self):
        spec = R.SymbolSpec("EURUSD", 0.00001, 0.00001, 1.0, 100_000, 0.01, 0.01, 100.0, "EUR", "USD", 1160.0, 3.5)
        c = self.a(req(tp=1.17202), spec)                       # цель 1200 п. = 2R по ценам
        self.assertEqual(c["gross_rr"], 2.0)
        self.assertAlmostEqual(c["net_rr"], (1200 - 7) / (600 + 7 + 2), places=3)
        self.assertLess(c["net_rr"], c["gross_rr"])
        self.assertEqual(self.code(req(tp=1.16902)), "RR_TOO_LOW")   # 1,5R

    def test_bad_inputs(self):
        cases = [req(entry=NAN), req(sl=INF), req(tp=NAN), req(entry=-1.0), req(tp="1.2")]
        for r in cases:
            self.assertEqual(self.code(r), "BAD_INPUT", r)
        self.assertEqual(self.code(req(sl=0.0)), "NO_SL")
        self.assertEqual(self.code(req(sl=1.17)), "BAD_LEVELS")
        for q in (R.Quote(NAN, 1.16, 1), R.Quote(1.16, INF, 1), R.Quote(1.16002, 1.16, 1), R.Quote(1.16, 1.16002, NAN)):
            self.assertEqual(self.code(req(), q=q), "BAD_INPUT", q)
        self.assertEqual(self.code(req(), q=R.Quote(1.16, 1.16002, 61)), "STALE_QUOTE")
        for acct in (R.Account("USD", 0, 0, 0), R.Account("USD", NAN, 0, 0), R.Account("USD", 1e6, -1, 0),
                     R.Account("USD", 1e6, 0, INF)):
            self.assertEqual(self.code(req(), acct=acct), "BAD_INPUT", acct)
        for k in ("tick_value", "tick_size", "volume_step", "volume_min"):
            for v in (0.0, -1.0, NAN, INF):
                spec = R.SymbolSpec(**{**EURUSD.__dict__, k: v})
                self.assertEqual(self.code(req(), spec), "BAD_INPUT", (k, v))
        self.assertEqual(self.code(req(), R.SymbolSpec(**{**EURUSD.__dict__, "volume_max": 0.001})), "BAD_INPUT")

    def test_leverage_and_margin_precheck(self):
        self.assertEqual(self.code(req(), acct=R.Account("USD", 1_000_000, 0, 4_999_000)), "LEVERAGE")
        self.assertEqual(self.code(req(), acct=R.Account("USD", 1_000_000, 199_990, 0)), "MARGIN")

    def test_volume_floor_is_exact(self):
        self.assertEqual(R.floor_volume(0.29999999999, EURUSD), 0.29)
        self.assertEqual(R.floor_volume(0.3, EURUSD), 0.3)
        self.assertEqual(R.floor_volume(1e6, EURUSD), 100.0)


class Book(unittest.TestCase):
    DAY0 = 1_796_774_400.0                                        # 2026-12-09 00:00:00 UTC

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.t = [self.DAY0 + 10 * 3600]

    def tearDown(self):
        self.tmp.cleanup()

    def book(self, name="risk.db", **kw):
        return R.RiskBook(Path(self.tmp.name) / name, R.RiskConfig(**kw), clock=lambda: self.t[0])

    def calc(self, risk=25.0, ccy=None, group="eur_gbp_usd", margin=100.0, notional=10_000.0):
        return {"risk_usd": risk, "currencies": ccy or {"EUR": 1, "USD": -1}, "group": group, "margin_usd": margin,
                "notional_usd": notional, "volume": 0.04}

    def ms(self, dt=0.0):
        return int((self.t[0] + dt) * 1000)

    def test_losses_by_deal_profit_does_not_restore(self):
        b = self.book()
        b.reserve(req("a"), self.calc(), ACCT)
        b.fill("a", filled_volume=0.04, filled_risk_usd=25, filled_margin_usd=100, filled_notional_usd=1e4, final=True)
        b.record_deal("a", "D1", -26.4, self.ms(), closed=True)        # убыток больше риска (проскальзывание)
        b.reserve(req("b"), self.calc(), ACCT)
        b.fill("b", filled_volume=0.04, filled_risk_usd=25, filled_margin_usd=100, filled_notional_usd=1e4, final=True)
        b.record_deal("b", "D2", +75.0, self.ms(), closed=True)
        s = b.state()
        self.assertEqual((s["losses_today"], s["open_risk"], s["remaining"]), (26.4, 0.0, 9_973.6))

    def test_partial_fill_keeps_reserve_until_final(self):
        b = self.book()
        self.assertEqual(b.reserve(req("a"), self.calc(risk=25), ACCT)["status"], "reserved")
        self.assertEqual(b.reserve(req("a"), self.calc(risk=25), ACCT)["status"], "duplicate")
        self.assertEqual(b.fill("a", filled_volume=0.01, filled_risk_usd=6.25, filled_margin_usd=25,
                                filled_notional_usd=2500, final=False), "partial")
        self.assertEqual(b.state()["open_risk"], 25.0)             # остаток заявки ещё может исполниться
        with self.assertRaises(R.RiskRefused) as e:
            b.release("a", "отмена остатка без подтверждения исполненного")
        self.assertEqual(e.exception.code, "HAS_FILL")
        self.assertEqual(b.fill("a", filled_volume=0.01, filled_risk_usd=6.25, filled_margin_usd=25,
                                filled_notional_usd=2500, final=True), "committed")
        self.assertEqual(b.state()["open_risk"], 6.25)
        b.reserve(req("c"), self.calc(), ACCT)
        self.assertEqual(b.release("c", "отклонена брокером"), "released")
        self.assertEqual(b.release("c", "повтор"), "released")
        self.assertEqual(b.state()["open_risk"], 6.25)

    def test_lost_reply_unknown_state_keeps_reservation(self):
        b = self.book(daily_risk_budget_usd=40.0)
        b.reserve(req("a"), self.calc(), ACCT)                     # ответ брокера потерян — статус неизвестен
        with self.assertRaises(R.RiskRefused) as e:
            b.reserve(req("b"), self.calc(), ACCT)
        self.assertEqual(e.exception.code, "DAILY_BUDGET")

    def test_restart_keeps_state(self):
        b = self.book()
        b.reserve(req("a"), self.calc(), ACCT)
        b.record_deal("x", "D9", -10.0, self.ms(), closed=True)
        b2 = self.book()                                           # новый процесс, та же база
        s = b2.state()
        self.assertEqual((s["open_risk"], s["losses_today"]), (25.0, 10.0))
        self.assertEqual(b2.reserve(req("a"), self.calc(), ACCT)["status"], "duplicate")

    def test_day_rollover_uses_exec_time(self):
        b = self.book()
        b.reserve(req("a"), self.calc(), ACCT)
        b.fill("a", filled_volume=0.04, filled_risk_usd=25, filled_margin_usd=100, filled_notional_usd=1e4, final=True)
        self.t[0] = self.DAY0 + 86_400 + 5                         # обработка после полуночи
        b.record_deal("z", "D5", -30.0, int((self.DAY0 + 86_399) * 1000), closed=True)   # исполнена в 23:59:59
        s = b.state()
        self.assertEqual((s["losses_today"], s["open_risk"], s["remaining"]), (0.0, 25.0, 9_975.0))
        b.record_deal("z2", "D6", -12.0, int((self.DAY0 + 86_400 + 1) * 1000), closed=True)
        self.assertEqual(b.state()["losses_today"], 12.0)

    def test_floating_loss_beyond_stop_counts(self):
        b = self.book()
        b.reserve(req("a"), self.calc(), ACCT)
        self.assertEqual(b.state(floating={"a": -60.0})["remaining"], 9_940.0)

    def test_stop_change(self):
        b = self.book(daily_risk_budget_usd=60.0)
        b.reserve(req("a"), self.calc(), ACCT)
        with self.assertRaises(R.RiskRefused):
            b.amend_stop("a", 10.0)                                # ещё не исполнена
        b.fill("a", filled_volume=0.04, filled_risk_usd=25, filled_margin_usd=100, filled_notional_usd=1e4, final=True)
        self.assertEqual(b.amend_stop("a", 0.0)["risk_usd"], 0.0)  # безубыток
        self.assertEqual(b.amend_stop("a", 50.0)["delta"], 50.0)   # расширение в пределах бюджета
        with self.assertRaises(R.RiskRefused) as e:
            b.amend_stop("a", 70.0)
        self.assertEqual(e.exception.code, "DAILY_BUDGET")
        self.assertEqual(b.state()["open_risk"], 50.0)             # прежний стоп сохранён

    def test_partial_close_and_broker_history_replay(self):
        b = self.book()
        b.reserve(req("a"), self.calc(risk=24.0), ACCT)
        b.fill("a", filled_volume=0.04, filled_risk_usd=24, filled_margin_usd=100, filled_notional_usd=1e4, final=True)
        self.assertTrue(b.record_deal("a", "P1", -6.0, self.ms(), closed=False, remaining_risk_usd=18.0,
                                      remaining_margin_usd=75, remaining_notional_usd=7500))
        self.assertEqual((b.state()["open_risk"], b.state()["losses_today"]), (18.0, 6.0))
        # перезапуск: история сделок брокера проигрывается заново — повторов нет
        self.assertFalse(b.record_deal("a", "P1", -6.0, self.ms(), closed=False, remaining_risk_usd=18.0))
        self.assertTrue(b.record_deal("a", "P2", -19.0, self.ms(), closed=True))
        self.assertFalse(b.record_deal("a", "P2", -19.0, self.ms(), closed=True))
        s = b.state()
        self.assertEqual((s["open_risk"], s["losses_today"], s["positions"]), (0.0, 25.0, 0))

    def test_adopt_existing_positions(self):
        b = self.book()
        self.assertTrue(b.adopt("v1", symbol="AUDUSD", side="buy", mode="experimental", currencies={"AUD": 1, "USD": -1},
                                risk_usd=30.0, margin_usd=6.6, notional_usd=658.0, volume=0.01))
        self.assertFalse(b.adopt("v1", symbol="AUDUSD", side="buy", mode="experimental",
                                 currencies={"AUD": 1, "USD": -1}, risk_usd=30.0, margin_usd=6.6, notional_usd=658.0,
                                 volume=0.01))
        s = b.state()
        self.assertEqual((s["open_risk"], s["pending_margin_usd"]), (30.0, 0.0))   # маржа уже в снимке брокера

    def test_currency_and_group_concentration(self):
        b = self.book(currency_risk_cap_usd=60.0, group_risk_cap_usd=40.0)
        b.reserve(req("a"), self.calc(), ACCT)
        with self.assertRaises(R.RiskRefused) as e:
            b.reserve(req("b", "GBPUSD"), self.calc(ccy={"GBP": 1, "USD": -1}), ACCT)
        self.assertEqual(e.exception.code, "CORRELATION")
        b.reserve(req("c", "GBPUSD", "sell"), self.calc(ccy={"GBP": -1, "USD": 1}), ACCT)
        b.reserve(req("d", "EURJPY"), self.calc(ccy={"EUR": 1, "JPY": -1}, group="jpy_crosses"), ACCT)
        with self.assertRaises(R.RiskRefused) as e:
            b.reserve(req("e", "EURCHF"), self.calc(ccy={"EUR": 1, "CHF": -1}, group=None), ACCT)
        self.assertEqual(e.exception.code, "CURRENCY_CONCENTRATION")

    def test_capacity_and_rate(self):
        b = self.book(max_open_positions=2)
        b.reserve(req("a"), self.calc(group=None, ccy={"A": 1, "B": -1}), ACCT)
        b.reserve(req("b"), self.calc(group=None, ccy={"C": 1, "D": -1}), ACCT)
        with self.assertRaises(R.RiskRefused) as e:
            b.reserve(req("c"), self.calc(group=None, ccy={"E": 1, "F": -1}), ACCT)
        self.assertEqual(e.exception.code, "CAPACITY")
        b2 = self.book("r2.db", max_orders_per_minute=2)
        for i in range(2):
            b2.reserve(req(f"r{i}"), self.calc(group=None, ccy={f"X{i}": 1, f"Y{i}": -1}), ACCT)
            b2.release(f"r{i}", "тест")
        with self.assertRaises(R.RiskRefused) as e:
            b2.reserve(req("r9"), self.calc(group=None, ccy={"P": 1, "Q": -1}), ACCT)
        self.assertEqual(e.exception.code, "RATE")
        self.t[0] += 61
        b2.reserve(req("r9"), self.calc(group=None, ccy={"P": 1, "Q": -1}), ACCT)

    def test_pending_margin_and_notional_are_reserved(self):
        b = self.book()
        acct = R.Account("USD", 1_000_000, 150_000, 4_900_000, ts_ms=self.ms(-1))
        b.reserve(req("a"), self.calc(margin=40_000, notional=60_000, group=None, ccy={"A": 1, "B": -1}), acct)
        with self.assertRaises(R.RiskRefused) as e:                # ожидающая заявка уже занимает 60 000 номинала
            b.reserve(req("b"), self.calc(margin=1, notional=60_000, group=None, ccy={"C": 1, "D": -1}), acct)
        self.assertEqual(e.exception.code, "LEVERAGE")
        with self.assertRaises(R.RiskRefused) as e:                # 150k + 40k ожидающей + 20k > 20 %
            b.reserve(req("c"), self.calc(margin=20_000, notional=1, group=None, ccy={"E": 1, "F": -1}), acct)
        self.assertEqual(e.exception.code, "MARGIN")
        # исполнена до снимка счёта — маржа уже в снимке брокера и второй раз не считается
        b.fill("a", filled_volume=1, filled_risk_usd=25, filled_margin_usd=40_000, filled_notional_usd=60_000,
               final=True)
        later = R.Account("USD", 1_000_000, 190_000, 4_960_000, ts_ms=self.ms(+1))
        self.assertEqual(b.reserve(req("d"), self.calc(margin=5_000, notional=1_000, group=None,
                                                       ccy={"G": 1, "H": -1}), later)["status"], "reserved")

    def run_agents(self, n, cfg_kw, calc_for):
        path = Path(self.tmp.name) / "conc.db"
        cfg = R.RiskConfig(**cfg_kw)
        R.RiskBook(path, cfg)
        ok, refused, errors = [], [], []
        barrier = threading.Barrier(n)

        def agent(i):
            b = R.RiskBook(path, cfg, clock=lambda: self.t[0])
            barrier.wait()
            try:
                b.reserve(req(f"t{i}"), calc_for(i), ACCT)
                ok.append(i)
            except R.RiskRefused as e:
                refused.append(e.code)
            except Exception as e:  # noqa: BLE001
                errors.append(repr(e))

        th = [threading.Thread(target=agent, args=(i,)) for i in range(n)]
        [t.start() for t in th]
        [t.join() for t in th]
        self.assertEqual(errors, [])
        return ok, refused, R.RiskBook(path, cfg)

    def test_concurrent_agents_never_exceed_budget(self):
        ok, refused, b = self.run_agents(16, {"daily_risk_budget_usd": 250.0},
                                         lambda i: self.calc(group=None, ccy={f"A{i}": 1, f"B{i}": -1}))
        self.assertEqual((len(ok), set(refused)), (10, {"DAILY_BUDGET"}))
        self.assertEqual(b.state()["open_risk"], 250.0)

    def test_concurrent_agents_never_exceed_margin(self):
        ok, refused, b = self.run_agents(16, {}, lambda i: self.calc(group=None, ccy={f"A{i}": 1, f"B{i}": -1},
                                                                      margin=25_000, notional=1_000))
        self.assertEqual((len(ok), set(refused)), (8, {"MARGIN"}))   # 8 × 25 000 = 20 % средств
        self.assertEqual(b.state()["pending_margin_usd"], 200_000.0)


if __name__ == "__main__":
    unittest.main()
