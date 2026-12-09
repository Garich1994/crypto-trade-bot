"""Risk Engine v2 (P1): размер по уровню риска, издержки, минимальный лот, экспозиция, дневной бюджет, атомарный резерв."""
import tempfile
import threading
import unittest
from pathlib import Path

from brokers.mt5 import risk_engine as R

EURUSD = R.SymbolSpec("EURUSD", 0.00001, 0.00001, 1.0, 100_000, 0.01, 0.01, 100.0, "EUR", "USD", 1_160.0)
EURJPY = R.SymbolSpec("EURJPY", 0.001, 0.001, 0.6410, 100_000, 0.01, 0.01, 100.0, "EUR", "JPY", 1_160.0)
GBPUSD = R.SymbolSpec("GBPUSD", 0.00001, 0.00001, 1.0, 100_000, 0.01, 0.01, 100.0, "GBP", "USD", 1_300.0)
XAUUSD = R.SymbolSpec("XAUUSD", 0.01, 0.01, 1.0, 100, 0.01, 0.01, 100.0, "XAU", "USD", 3_760.0)
ACCT = R.Account("USD", 1_000_000.0, 0.0, 0.0)
Q = R.Quote(1.16000, 1.16002, 1.0)


def req(did="d1", sym="EURUSD", side="buy", entry=1.16002, sl=1.15402, tp=1.17802, mode="experimental", tier=None):
    return R.TradeRequest(did, sym, side, entry, sl, tp, mode, tier)


class Config(unittest.TestCase):
    def test_owner_caps_cannot_be_exceeded(self):
        for kw in ({"max_trade_risk_usd": 500}, {"daily_risk_budget_usd": 20_000}, {"min_rr": 1.5},
                   {"require_sl": False}):
            with self.assertRaises(ValueError, msg=kw):
                R.RiskConfig(**kw)
        c = R.RiskConfig()
        self.assertEqual((c.daily_risk_budget_usd, c.max_trade_risk_usd, c.min_rr, c.target_rr), (10_000, 100, 2.0, 3.0))

    def test_tick_value_check(self):
        self.assertTrue(R.tick_value_check(EURUSD, "USD", None)["ok"])
        self.assertTrue(R.tick_value_check(EURJPY, "USD", 1 / 156.0)["ok"])          # 0.001×100000/156 ≈ 0.641
        self.assertFalse(R.tick_value_check(EURJPY, "USD", 1 / 120.0)["ok"])
        self.assertIsNone(R.tick_value_check(EURJPY, "USD", None)["ok"])


class Sizing(unittest.TestCase):
    cfg = R.RiskConfig()

    def test_size_from_risk_tier_not_notional(self):
        c = R.assess(self.cfg, req(), EURUSD, Q, ACCT)          # стоп 600 пунктов = $600 на лот + спред + запас
        self.assertEqual(c["tier_usd"], 25.0)
        self.assertEqual(c["volume"], 0.04)
        self.assertLessEqual(c["risk_usd"], 25.0)
        self.assertGreater(c["notional_usd"], 25.0 * 100)        # номинал ≠ риску
        self.assertAlmostEqual(c["cost_in_r"], 2 / 600, places=4)

    def test_validated_uses_100_and_explicit_tier(self):
        self.assertEqual(R.assess(self.cfg, req(mode="validated"), EURUSD, Q, ACCT)["volume"], 0.16)
        self.assertEqual(R.assess(self.cfg, req(tier=10), EURUSD, Q, ACCT)["volume"], 0.01)

    def test_tier_steps_up_for_min_lot_but_never_above_100(self):
        q = R.Quote(3760.00, 3760.30, 1.0)
        c = R.assess(self.cfg, req(sym="XAUUSD", entry=3760.30, sl=3730.30, tp=3820.30), XAUUSD, q, ACCT)
        self.assertEqual(c["tier_usd"], 50.0)                    # минимальный лот ≈ $30.6 > $25 → уровень $50
        self.assertEqual(c["volume"], 0.01)
        with self.assertRaises(R.RiskRefused) as e:              # стоп 173 → минимальный лот ≈ $173 > $100
            R.assess(self.cfg, req(sym="XAUUSD", entry=3760.30, sl=3587.30, tp=4106.30), XAUUSD, q, ACCT)
        self.assertEqual(e.exception.code, "MIN_LOT_ABOVE_RISK")
        self.assertIn("Shadow", str(e.exception))

    def test_shadow_mode_never_sizes_real_risk(self):
        with self.assertRaises(R.RiskRefused) as e:
            R.assess(self.cfg, req(mode="shadow"), EURUSD, Q, ACCT)
        self.assertEqual(e.exception.code, "MIN_LOT_ABOVE_RISK")

    def test_refusals(self):
        cases = [(req(tp=1.16902), Q, "RR_TOO_LOW"), (req(sl=0.0), Q, "NO_SL"), (req(sl=1.17), Q, "BAD_LEVELS"),
                 (req(), R.Quote(1.16, 1.16002, 61), "STALE_QUOTE")]
        for r, q, code in cases:
            with self.assertRaises(R.RiskRefused) as e:
                R.assess(self.cfg, r, EURUSD, q, ACCT)
            self.assertEqual(e.exception.code, code)

    def test_leverage_and_margin(self):
        with self.assertRaises(R.RiskRefused) as e:
            R.assess(self.cfg, req(), EURUSD, Q, R.Account("USD", 1_000_000, 0, 4_999_000))
        self.assertEqual(e.exception.code, "LEVERAGE")
        with self.assertRaises(R.RiskRefused) as e:
            R.assess(self.cfg, req(), EURUSD, Q, R.Account("USD", 1_000_000, 299_990, 0))
        self.assertEqual(e.exception.code, "MARGIN_USE")

    def test_volume_floor_is_exact(self):
        self.assertEqual(R.floor_volume(0.29999999999, EURUSD), 0.29)
        self.assertEqual(R.floor_volume(0.3, EURUSD), 0.3)
        self.assertEqual(R.floor_volume(1e6, EURUSD), 100.0)


class Book(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.t = [1_796_810_000.0]

    def tearDown(self):
        self.tmp.cleanup()

    def book(self, **kw):
        return R.RiskBook(Path(self.tmp.name) / "risk.db", R.RiskConfig(**kw), clock=lambda: self.t[0])

    def calc(self, risk=100.0, ccy=None, group="eur_gbp_usd"):
        return {"risk_usd": risk, "currencies": ccy or {"EUR": 1, "USD": -1}, "group": group}

    def test_losses_reduce_budget_profit_does_not_restore_it(self):
        b = self.book()
        b.reserve(req("a"), self.calc())
        b.commit("a", 100.0)
        b.close("a", -103.5)                                     # убыток с издержками и проскальзыванием
        b.reserve(req("b"), self.calc())
        b.commit("b", 100.0)
        b.close("b", +300.0)
        s = b.state()
        self.assertEqual((s["losses_today"], s["open_risk"], s["remaining"]), (103.5, 0.0, 9_896.5))

    def test_reservation_idempotent_release_and_partial_commit(self):
        b = self.book()
        self.assertEqual(b.reserve(req("a"), self.calc())["status"], "reserved")
        self.assertEqual(b.reserve(req("a"), self.calc())["status"], "duplicate")
        self.assertEqual(b.state()["open_risk"], 100.0)
        b.commit("a", 40.0)                                      # частичное исполнение: фактический риск меньше
        self.assertEqual(b.state()["open_risk"], 40.0)
        b.reserve(req("c"), self.calc())
        b.release("c", "отклонена брокером")
        self.assertEqual(b.state()["open_risk"], 40.0)
        b.release("c", "повтор")                                 # окончательный статус не меняется
        b.close("a", -41.0)
        b.commit("a", 999.0)
        self.assertEqual(b.state()["open_risk"], 0.0)

    def test_unknown_order_keeps_reservation(self):
        b = self.book(daily_risk_budget_usd=150.0)
        b.reserve(req("a"), self.calc())                         # ответ брокера потерян: резерв не снимается
        with self.assertRaises(R.RiskRefused) as e:
            b.reserve(req("b"), self.calc())
        self.assertEqual(e.exception.code, "DAILY_BUDGET")

    def test_floating_loss_beyond_stop_counts(self):
        b = self.book()
        b.reserve(req("a"), self.calc())
        b.commit("a", 100.0)
        self.assertEqual(b.state(floating={"a": -180.0})["remaining"], 9_820.0)   # разрыв цены за стопом

    def test_currency_and_group_concentration(self):
        b = self.book(currency_risk_cap_usd=250.0, group_risk_cap_usd=150.0)
        b.reserve(req("a"), self.calc())
        with self.assertRaises(R.RiskRefused) as e:              # вторая покупка в группе EURUSD/GBPUSD
            b.reserve(req("b", "GBPUSD"), self.calc(ccy={"GBP": 1, "USD": -1}))
        self.assertEqual(e.exception.code, "CORRELATION")
        b.reserve(req("c", "GBPUSD", "sell"), self.calc(ccy={"GBP": -1, "USD": 1}))   # обратная сторона — можно
        b.reserve(req("d", "EURJPY"), self.calc(ccy={"EUR": 1, "JPY": -1}, group="jpy_crosses"))
        with self.assertRaises(R.RiskRefused) as e:              # EUR+ уже $200, ещё $100 > $250
            b.reserve(req("e", "EURCHF"), self.calc(ccy={"EUR": 1, "CHF": -1}, group=None))
        self.assertEqual(e.exception.code, "CURRENCY_CONCENTRATION")

    def test_capacity_and_rate(self):
        b = self.book(max_open_positions=2)
        b.reserve(req("a"), self.calc(group=None, ccy={"A": 1, "B": -1}))
        b.reserve(req("b"), self.calc(group=None, ccy={"C": 1, "D": -1}))
        with self.assertRaises(R.RiskRefused) as e:
            b.reserve(req("c"), self.calc(group=None, ccy={"E": 1, "F": -1}))
        self.assertEqual(e.exception.code, "CAPACITY")
        b2 = R.RiskBook(Path(self.tmp.name) / "r2.db", R.RiskConfig(max_orders_per_minute=2), clock=lambda: self.t[0])
        for i in range(2):
            b2.reserve(req(f"r{i}"), self.calc(group=None, ccy={f"X{i}": 1, f"Y{i}": -1}))
            b2.release(f"r{i}", "тест")
        with self.assertRaises(R.RiskRefused) as e:
            b2.reserve(req("r9"), self.calc(group=None, ccy={"P": 1, "Q": -1}))
        self.assertEqual(e.exception.code, "RATE")
        self.t[0] += 61
        b2.reserve(req("r9"), self.calc(group=None, ccy={"P": 1, "Q": -1}))

    def test_concurrent_agents_never_exceed_budget(self):
        path = Path(self.tmp.name) / "conc.db"
        cfg = R.RiskConfig(daily_risk_budget_usd=1_000.0, currency_risk_cap_usd=1e9, group_risk_cap_usd=1e9,
                           max_orders_per_minute=1_000)
        R.RiskBook(path, cfg)
        ok, refused, errors = [], [], []
        barrier = threading.Barrier(16)

        def agent(i):
            b = R.RiskBook(path, cfg, clock=lambda: self.t[0])
            barrier.wait()
            try:
                b.reserve(req(f"t{i}"), self.calc())
                ok.append(i)
            except R.RiskRefused as e:
                refused.append(e.code)
            except Exception as e:  # noqa: BLE001
                errors.append(repr(e))

        th = [threading.Thread(target=agent, args=(i,)) for i in range(16)]
        [t.start() for t in th]
        [t.join() for t in th]
        self.assertEqual(errors, [])
        self.assertEqual(len(ok), 10)
        self.assertEqual(set(refused), {"DAILY_BUDGET"})
        self.assertEqual(R.RiskBook(path, cfg).state()["open_risk"], 1_000.0)

    def test_new_day_keeps_open_risk_and_resets_losses(self):
        b = self.book()
        b.reserve(req("a"), self.calc())
        b.commit("a", 100.0)
        b.reserve(req("b"), self.calc())
        b.close("b", -50.0)
        self.t[0] += 86_400
        s = b.state()
        self.assertEqual((s["losses_today"], s["open_risk"], s["remaining"]), (0.0, 100.0, 9_900.0))


if __name__ == "__main__":
    unittest.main()
