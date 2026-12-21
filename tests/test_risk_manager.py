"""Единый Risk Manager криптодемо и связанная политика: 4H/1D, BTC/ETH/SOL/XRP, без утечек HTTP-сессий и
с сохранением точности цен."""
from __future__ import annotations

import shutil
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path

from tests.helpers import fresh_env  # noqa: F401

from market_data import transport as T
from private_paper import PrivatePaper
from signal_desk import futures as F
from signal_desk import futures_auto as A
from signal_desk import risk as RK
from signal_desk import strategies as S
from signal_desk.store import Journal

NOW = 1_800_000_000.0  # секунды


class Clock:
    def __init__(self, t: float):
        self.t = t

    def __call__(self) -> float:
        return self.t


class FakeData:
    """Стакан: {символ: {bid, ask}} — как CryptoData.orderbooks."""

    def __init__(self, bids: dict):
        self.bids = bids

    def orderbooks(self, symbols):
        return {s: {"bid": self.bids[s], "ask": self.bids[s] * 1.001} for s in symbols if s in self.bids}


class FakeSession:
    def __init__(self):
        self.closed = False

    async def close(self):
        self.closed = True


class RiskTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.journal = Journal(Path(self.tmp) / "journal.db")
        self.gem = Path(self.tmp) / "private_paper.db"
        with PrivatePaper(market=None, path=self.gem)._db():  # создаёт схему Gemini
            pass
        self.clock = Clock(NOW)
        self.rm = RK.RiskManager(self.journal, gemini_path=self.gem, clock=self.clock)
        self.journal._risk_manager = self.rm  # noqa: SLF001 — manager(journal) берёт этот экземпляр

    def tearDown(self):
        self.journal.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    # --- вспомогательное
    def add_alpaca(self, pid, symbol, usd, status="open", qty=None, entry=None, entry_fee=0.0, net=None, closed_ms=None):
        db = self.journal._db()  # noqa: SLF001
        db.execute("INSERT INTO alpaca_positions(position_id, symbol, strategy, version, usd, stop, take, status, "
                   "entry_coid, opened_at_ms, qty, entry_price, entry_fee, net_usd, closed_at_ms) "
                   "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                   (pid, symbol, "trend_pullback", "v1", usd, 1.0, 2.0, status, "c_" + pid, 0, qty, entry,
                    entry_fee, net, closed_ms))
        db.commit()

    def add_gemini(self, pid, symbol, cost, status="open", pnl=None, closed_at=None, book="signals"):
        con = sqlite3.connect(self.gem)
        con.execute("INSERT INTO positions(position_id, book, strategy, version, symbol, qty, entry_price, entry_fee, "
                    "cost_usd, opened_at, status, closed_at, pnl_usd, label) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (pid, book, "trend_pullback", "v1", symbol, 1.0, 100.0, 0.1, cost, 0.0, status, closed_at, pnl, "t"))
        con.commit()
        con.close()

    def reserve(self, account="alpaca", symbol="ETH/USD", usd=500.0, own=0.0, pid=None):
        return self.rm.reserve(contour="test", account=account, symbol=symbol, usd=usd, own_unrealized=own,
                               position_id=pid)

    # --- лимиты владельца
    def test_position_cap_1000(self):
        with self.assertRaisesRegex(RK.RiskBlocked, "больше лимита позиции"):
            self.reserve(usd=1001)
        self.reserve(usd=1000)

    def test_max_three_open_counting_reservations(self):
        self.add_alpaca("ap_1", "BTC/USD", 500, qty=0.01, entry=50000)
        self.reserve(symbol="ETH/USD")                       # второе место — резерв
        self.reserve(symbol="SOL/USD")                       # третье место — резерв
        self.assertEqual(self.rm.snapshot()["count"], 3)
        with self.assertRaisesRegex(RK.RiskBlocked, "открыто 3 из 3"):
            self.reserve(symbol="XRP/USD")                   # четвёртая позиция запрещена

    def test_exposure_cap_3000(self):
        self.add_alpaca("ap_1", "BTC/USD", 2500, qty=0.05, entry=50000)
        with self.assertRaisesRegex(RK.RiskBlocked, "экспозиция"):
            self.reserve(symbol="ETH/USD", usd=600)
        self.reserve(symbol="ETH/USD", usd=500)

    # --- виртуальные фьючерсы: свои места, настройка 1–15 (решение владельца, 21.12.2026)
    def add_futures(self, n, status="open", usd=1000.0, net=None, closed_ms=None):
        F.FuturesSim(self.journal, clock=self.clock, risk=self.rm)            # создаёт таблицу
        db = self.journal._db()  # noqa: SLF001
        cols = {r[1]: r for r in db.execute("PRAGMA table_info(futures_positions)")}
        for i in range(n):
            row = {"position_id": f"f{status}{i}", "symbol": f"F{i}/USD", "status": status, "notional_usd": usd,
                   "net_pnl_usd": net, "closed_at_ms": closed_ms}
            for name, c in cols.items():                                      # обязательные поля схемы — заглушки
                if c[3] and c[4] is None and name not in row:
                    row[name] = "long" if name == "side" else 1
            db.execute(f"INSERT INTO futures_positions({', '.join(row)}) VALUES({', '.join('?' * len(row))})", list(row.values()))
        db.commit()

    def test_futures_hold_ten_positions_and_ten_thousand_by_default(self):
        self.assertEqual(self.rm.limits("futures"), RK.Limits(1000.0, 10, 10_000.0, 100.0))
        self.add_futures(9)
        self.reserve(account="futures", symbol="X1/USD", usd=1000)            # десятая: ровно $10 000
        with self.assertRaisesRegex(RK.RiskBlocked, "открыто 10 из 10"):
            self.reserve(account="futures", symbol="X2/USD", usd=10)

    def test_futures_limit_follows_the_setting(self):
        for n in (1, 4, 15):
            A.set_settings(self.journal, max_open=n, by="t")
            lim = self.rm.limits("futures")
            self.assertEqual((lim.max_open, lim.max_exposure_usd, lim.max_position_usd, lim.daily_loss_usd), (n, n * 1000.0, 1000.0, 100.0))
        self.add_futures(15)
        with self.assertRaisesRegex(RK.RiskBlocked, "открыто 15 из 15"):
            self.reserve(account="futures", symbol="X1/USD", usd=10)
        A.set_settings(self.journal, max_open=5, by="t")                      # уменьшили ниже открытого: новых нет
        with self.assertRaisesRegex(RK.RiskBlocked, "открыто 15 из 5"):
            self.reserve(account="futures", symbol="X1/USD", usd=10)

    def test_futures_setting_out_of_range_is_rejected(self):
        for bad in (0, 16, -1, 2.5, "abc", None.__class__, True):
            with self.assertRaises(F.FuturesError):
                A.set_settings(self.journal, max_open=bad, by="t")
        self.assertEqual(A.settings(self.journal)["max_open"], 10)
        self.journal.set_setting(RK.FUTURES_MAX_OPEN_KEY, "999", "t")          # повреждённое значение лимит не поднимает
        with self.assertLogs("signal_desk.risk", level="WARNING"):
            self.assertEqual(self.rm.limits("futures").max_open, 3)

    def test_futures_keep_position_cap_and_one_position_per_coin(self):
        with self.assertRaisesRegex(RK.RiskBlocked, "больше лимита позиции"):
            self.reserve(account="futures", usd=1001)
        self.reserve(account="futures", symbol="BTC/USD", usd=500)
        with self.assertRaisesRegex(RK.RiskBlocked, "уже есть активная позиция"):
            self.reserve(account="futures", symbol="BTC/USD", usd=500)

    def test_daily_stop_100_is_kept_for_futures(self):
        self.add_futures(4, status="closed", net=-15.0, closed_ms=int(NOW * 1000))   # −60 за день
        with self.assertRaisesRegex(RK.RiskBlocked, "дневной результат"):
            self.reserve(account="futures", usd=100, own=-40.0)
        self.reserve(account="futures", usd=100, own=-39.0)

    def test_other_accounts_keep_three_places_and_3000(self):
        """Десять фьючерсных позиций не отнимают места у Gemini, Alpaca Paper и R4 и не добавляют им новых."""
        self.assertEqual((self.rm.limits("alpaca"), self.rm.limits("gemini")), (RK.Limits(), RK.Limits()))
        self.add_futures(10)
        self.rm.refresh_mark("futures", 0.0)
        for s in ("BTC/USD", "ETH/USD", "SOL/USD"):
            self.reserve(symbol=s, usd=1000)
        with self.assertRaisesRegex(RK.RiskBlocked, "открыто 3 из 3"):
            self.reserve(symbol="XRP/USD", usd=10)
        self.assertEqual((self.rm.status("alpaca")["open"], self.rm.status("futures")["open"]), (3, 10))

    def test_one_position_per_coin_per_broker_account(self):
        self.add_alpaca("ap_1", "BTC/USD", 300, qty=0.005, entry=60000)
        with self.assertRaisesRegex(RK.RiskBlocked, "уже есть активная позиция"):
            self.reserve(account="alpaca", symbol="BTC/USD", usd=300)
        self.reserve(account="gemini", symbol="ETHUSD", usd=200)          # резерв Gemini: мест 2 из 3
        with self.assertRaisesRegex(RK.RiskBlocked, "уже есть активная позиция"):
            self.reserve(account="gemini", symbol="ETHUSD", usd=200)      # та же монета на том же счёте
        self.reserve(account="gemini", symbol="BTC/USD", usd=300)         # другой счёт, другая монета — разрешено

    def test_daily_loss_blocks_new_positions_including_unrealized(self):
        day_ms = int(NOW * 1000)
        self.add_alpaca("ap_1", "BTC/USD", 300, status="closed", net=-60.0, closed_ms=day_ms)
        with self.assertRaisesRegex(RK.RiskBlocked, "новые позиции запрещены"):
            self.reserve(symbol="ETH/USD", usd=300, own=-40.0)        # −60 реализовано, −40 нереализовано
        self.reserve(symbol="ETH/USD", usd=300, own=-39.0)            # −99 — ещё можно

    def test_pending_and_unknown_outcomes_count_as_exposure(self):
        self.add_alpaca("ap_u", "BTC/USD", 400, status="unknown")
        self.add_alpaca("ap_p", "SOL/USD", 400, status="pending")
        snap = self.rm.snapshot()
        self.assertEqual(snap["count"], 2)
        self.assertEqual(snap["exposure"], 800.0)

    # --- резерв: гонка, закрытие резерва, брошенные резервы
    def test_concurrent_agents_never_exceed_limits(self):
        ok, blocked = [], []
        lock = threading.Lock()

        def worker(i):
            try:
                self.reserve(symbol=f"C{i}/USD", usd=100)
                with lock:
                    ok.append(i)
            except RK.RiskBlocked:
                with lock:
                    blocked.append(i)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(10)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(len(ok), 3)
        self.assertEqual(len(blocked), 7)
        self.assertEqual(self.rm.snapshot()["count"], 3)

    def test_settle_without_position_frees_the_slot(self):
        rid = self.reserve(symbol="ETH/USD", usd=100)
        self.reserve(symbol="SOL/USD", usd=100)
        self.reserve(symbol="XRP/USD", usd=100)
        with self.assertRaises(RK.RiskBlocked):
            self.reserve(symbol="BTC/USD", usd=100)
        self.rm.settle(rid, None, "отказ до заявки")                  # позиции нет — место освобождается сразу
        self.reserve(symbol="BTC/USD", usd=100)

    def test_settle_with_position_counts_it_once(self):
        pid = "ap_tm_x1"
        rid = self.reserve(symbol="BTC/USD", usd=500, pid=pid)
        self.assertEqual(self.rm.snapshot()["count"], 1)
        self.add_alpaca(pid, "BTC/USD", 500, status="pending")          # заявка создала позицию
        self.rm.settle(rid, pid, "открыто")
        snap = self.rm.snapshot()
        self.assertEqual(snap["count"], 1)
        self.assertEqual(snap["exposure"], 500.0)

    def test_settle_none_is_noop(self):
        self.rm.settle(None, "x", "y")

    def test_abandoned_reservation_expires(self):
        self.reserve(symbol="BTC/USD", usd=500)
        self.clock.t = NOW + 11 * 60
        self.assertEqual(self.rm.snapshot()["count"], 0)

    def test_other_account_needs_fresh_mark(self):
        self.add_gemini("pp_1", "ETHUSD", 200)                          # открыта позиция Gemini, оценки нет
        with self.assertRaisesRegex(RK.RiskBlocked, "нет свежей оценки"):
            self.reserve(account="alpaca", symbol="BTC/USD", usd=100, own=0.0)
        self.reserve(account="gemini", symbol="SOL/USD", usd=100, own=0.0)   # открытие Gemini пишет свою оценку
        self.reserve(account="alpaca", symbol="BTC/USD", usd=100, own=0.0)   # оценка Gemini свежая

    def test_stale_mark_blocks_other_account_after_ttl(self):
        self.add_gemini("pp_1", "ETHUSD", 200)
        self.rm.refresh_mark("gemini", 0.0)
        self.clock.t = NOW + RK.MARK_TTL_S + 1
        with self.assertRaisesRegex(RK.RiskBlocked, "нет свежей оценки"):
            self.reserve(account="alpaca", symbol="BTC/USD", usd=100, own=0.0)

    # --- нереализованный результат Alpaca и оценки
    def test_alpaca_unrealized_is_net_of_fees(self):
        self.add_alpaca("ap_1", "BTC/USD", 100, qty=1.0, entry=100.0, entry_fee=0.25)
        total = RK.alpaca_unrealized(self.journal, {"BTC/USD": 110.0}, 0.0025)
        self.assertAlmostEqual(total, 110 - 110 * 0.0025 - 100 - 0.25, places=6)

    def test_alpaca_unrealized_without_quote_blocks(self):
        self.add_alpaca("ap_1", "BTC/USD", 100, qty=1.0, entry=100.0)
        with self.assertRaisesRegex(RK.RiskBlocked, "нет котировки"):
            RK.alpaca_unrealized(self.journal, {}, 0.0025)

    def test_alpaca_open_bids_cover_every_open_position(self):
        self.add_alpaca("ap_1", "BTC/USD", 100, qty=1.0, entry=100.0)
        self.add_alpaca("ap_2", "SOL/USD", 100, qty=5.0, entry=20.0)
        self.add_alpaca("ap_3", "XRP/USD", 100, status="closed", qty=5.0, entry=1.0)   # закрыта — не нужна
        bids = RK.alpaca_open_bids(self.journal, FakeData({"BTC/USD": 101.0, "SOL/USD": 19.0, "XRP/USD": 1.0}))
        self.assertEqual(bids, {"BTC/USD": 101.0, "SOL/USD": 19.0})

    def test_refresh_alpaca_mark_feeds_the_other_account(self):
        self.add_alpaca("ap_1", "BTC/USD", 100, qty=1.0, entry=100.0)
        RK.refresh_alpaca_mark(self.journal, FakeData({"BTC/USD": 110.0}))
        self.reserve(account="gemini", symbol="ETH/USD", usd=100, own=0.0)   # Gemini видит свежую оценку Alpaca

    def test_refresh_alpaca_mark_failure_leaves_no_mark(self):
        self.add_alpaca("ap_1", "BTC/USD", 100, qty=1.0, entry=100.0)
        RK.refresh_alpaca_mark(self.journal, FakeData({}))          # котировки нет — оценка не пишется
        self.assertIsNone(self.journal._db().execute(              # noqa: SLF001
            "SELECT 1 FROM risk_marks WHERE account='alpaca'").fetchone())

    # --- политика исполнения и точность
    def test_execution_policy_allows_only_4h_1d_liquid_coins(self):
        self.assertEqual(RK.EXEC_TFS, ("4h", "1d"))
        self.assertEqual(RK.EXEC_COINS, ("BTC", "ETH", "SOL", "XRP"))
        self.assertEqual(RK.base_coin("PEPEUSD"), "PEPE")
        self.assertEqual(RK.base_coin("BTC/USD"), "BTC")
        self.assertIsNone(RK.exec_block_reason("4h", "BTCUSD"))
        self.assertIsNone(RK.exec_block_reason("1d", "XRP/USD"))
        self.assertIn("только анализ", RK.exec_block_reason("15m", "BTCUSD"))
        self.assertIn("только анализ", RK.exec_block_reason("1h", "ETHUSD"))
        self.assertIn("только анализ", RK.exec_block_reason("4h", "PEPEUSD"))
        self.assertIn("только анализ", RK.exec_block_reason("1d", "DOGEUSD"))

    def test_small_price_levels_keep_precision(self):
        self.assertEqual(S._px(3.6508715e-06), 3.6508715e-06)            # noqa: SLF001
        self.assertEqual(S._px(4.0), 4.0)                                 # noqa: SLF001
        self.assertEqual(S._px(48003.912345678), 48003.912)               # noqa: SLF001
        self.assertIsNone(S._px(float("nan")))                            # noqa: SLF001

    # --- HTTP-сессии
    def test_run_io_closes_session_of_its_loop(self):
        transport = T.SourceTransport("test", ["example.invalid"], capacity=1, rate=1,
                                      session_factory=FakeSession)
        seen = {}

        async def work():
            seen["s"] = transport._session()  # noqa: SLF001
            return "ok"

        self.assertEqual(T.run_io(work()), "ok")
        self.assertTrue(seen["s"].closed)
        self.assertEqual(transport._sessions, {})  # noqa: SLF001

    def test_run_io_keeps_other_loops_sessions(self):
        transport = T.SourceTransport("test2", ["example.invalid"], capacity=1, rate=1,
                                      session_factory=FakeSession)
        other = FakeSession()
        transport._sessions[-1] = other  # noqa: SLF001 — сессия другого loop'а не трогается

        async def work():
            return 1

        T.run_io(work())
        self.assertFalse(other.closed)


if __name__ == "__main__":
    unittest.main()
