"""Kraken — основной источник фьючерсного контура, Alpaca — резерв: пары, закрытые свечи, один запрос котировок
на все монеты, переход на резерв, симулятор и автоторговля на резервных данных.

Сеть не используется: HTTP-клиент Kraken и данные Alpaca — подставные.
"""
from __future__ import annotations

import contextvars
import tempfile
import unittest
import urllib.parse
from pathlib import Path
from unittest import mock

from market_data import source_policy as SP
from signal_desk import alpaca_venue as AV
from signal_desk import fast_scan as FS
from signal_desk import futures as F
from signal_desk import futures_auto as A
from signal_desk import kraken_public as KP
from signal_desk.store import Journal

OWNER = 777
T0 = 1_797_000_000                       # секунды; кратно 15 минутам с запасом ниже
NOW_S = T0 // 900 * 900 + 70             # 70 с после закрытия свечи 15M
PX = {"BTC/USD": 90000.0, "ETH/USD": 3000.0, "SOL/USD": 150.0, "XRP/USD": 2.0, "LINK/USD": 15.0, "LTC/USD": 80.0,
      "AVAX/USD": 25.0, "DOGE/USD": 0.2, "UNI/USD": 7.0, "BCH/USD": 400.0}


class FakeKraken:
    """Ответы api.kraken.com/0/public: Ticker (ключи — канонические имена пар) и OHLC с незакрытой последней свечой."""

    def __init__(self, clock):
        self.clock, self.calls, self.fail, self.ohlc_fail = clock, [], None, set()

    def __call__(self, url, timeout):
        u = urllib.parse.urlparse(url)
        method, q = u.path.rsplit("/", 1)[-1], dict(urllib.parse.parse_qsl(u.query))
        self.calls.append((method, q))
        if self.fail == "http":
            return 503, None
        if self.fail == "error":
            return 200, {"error": ["EService:Unavailable"]}
        if method == "Ticker":
            res = {}
            for sym, (alt, key) in KP.PAIRS.items():
                if alt not in q["pair"].split(","):
                    continue
                p = PX[sym]
                res[key] = {"a": [f"{p * 1.0001:.8f}", "1", "1.000"], "b": [f"{p:.8f}", "2", "2.000"],
                            "c": [f"{p:.8f}", "0.1"]}
            return 200, {"error": [], "result": res}
        if method == "OHLC":
            sym = next(s for s, (alt, _) in KP.PAIRS.items() if alt == q["pair"])
            if sym in self.ohlc_fail:
                return 200, {"error": ["EQuery:Unknown asset pair"]}
            step = int(q["interval"]) * 60
            now = int(self.clock())
            cur = now // step * step                       # открытая (незакрытая) свеча — Kraken отдаёт и её
            rows, px = [], PX[sym]
            for i in range(450, -1, -1):
                t = cur - i * step
                c = px * (1.001 if (t // step) % 5 else 0.998)
                rows.append([t, f"{px}", f"{max(px, c) * 1.001}", f"{min(px, c) * 0.999}", f"{c}", f"{c}", "5.0", 10])
                px = c
            since = int(q.get("since", 0))
            return 200, {"error": [], "result": {KP.PAIRS[sym][1]: [r for r in rows if r[0] > since], "last": cur}}
        return 404, None


class FakeAlpaca:
    def __init__(self, clock):
        self.clock, self.calls, self.fail = clock, [], False

    def orderbooks(self, symbols):
        self.calls.append(("orderbooks", tuple(symbols)))
        if self.fail:
            raise RuntimeError("alpaca down")
        return {s: {"bid": PX[s] * 0.995, "ask": PX[s] * 1.005, "spread_bps": 100.0, "t_ms": 1} for s in symbols}

    def bars(self, symbols, tf, start_ms, end_ms=None, **_):
        self.calls.append(("bars", tuple(symbols), tf))
        step = AV.engine.TF_MS[tf]
        last = int(self.clock() * 1000) // step * step - step
        out = {}
        for s in symbols:
            rows, px, t = [], PX[s] * 1.02, last - 449 * step
            while t <= last:
                c = px * (1.001 if (t // step) % 5 else 0.998)
                rows.append([t, px, max(px, c) * 1.001, min(px, c) * 0.999, c, 3.0])
                t, px = t + step, c
            out[s] = [r for r in rows if r[0] >= start_ms]
        return out


class Base(unittest.TestCase):
    def setUp(self):
        self.t = {"s": float(NOW_S)}
        self.clock = lambda: self.t["s"]  # noqa: E731
        self.mono = {"v": 1000.0}
        KP.KrakenPublic._ticker, KP.KrakenPublic._last_call = {}, 0.0
        KP._WARNED.clear()
        self.http = FakeKraken(self.clock)
        self.kraken = KP.KrakenPublic(self.http, clock=self.clock, sleep=lambda s: None,
                                      monotonic=lambda: self.mono["v"])
        self.alpaca = FakeAlpaca(self.clock)
        self.feed = KP.Feed(self.kraken, self.alpaca, primary_="kraken")
        p = mock.patch("core.roles.owner_ids", return_value={OWNER})
        p.start()
        self.addCleanup(p.stop)
        self.scope = SP.owner_scope(OWNER)
        self.scope.__enter__()
        self.addCleanup(self.scope.__exit__, None, None, None)


class Pairs(Base):
    def test_every_futures_coin_has_a_kraken_pair(self):
        self.assertEqual(set(KP.PAIRS), set(F.SYMBOLS))
        self.assertEqual(KP.PAIRS["BTC/USD"], ("XBTUSD", "XXBTZUSD"))
        self.assertEqual(KP.PAIRS["DOGE/USD"][0], "XDGUSD")

    def test_one_request_for_all_ten_quotes_and_short_cache(self):
        q = self.feed.orderbooks(F.SYMBOLS)
        self.assertEqual(set(q), set(F.SYMBOLS))
        self.assertEqual([c[0] for c in self.http.calls], ["Ticker"])
        self.assertEqual(len(self.http.calls[0][1]["pair"].split(",")), 10)
        self.assertEqual(q["BTC/USD"]["bid"], 90000.0)
        self.assertEqual(q["BTC/USD"]["src"], "kraken")
        self.assertNotIn("fallback", q["BTC/USD"])
        self.assertAlmostEqual(q["BTC/USD"]["spread_bps"], 1.0, places=1)
        self.feed.orderbooks(["ETH/USD"])                                     # в пределах 2 с — из кэша
        self.assertEqual(len(self.http.calls), 1)
        self.mono["v"] += KP.TICKER_TTL_S + 0.1
        self.feed.orderbooks(["ETH/USD"])
        self.assertEqual(len(self.http.calls), 2)

    def test_policy_requires_owner_scope(self):
        with self.assertRaises(SP.PolicyDenied):
            contextvars.Context().run(self.kraken.tickers)                   # чистый контекст: личного режима нет
        self.assertEqual(self.http.calls, [])                                 # в сеть не пошли


class Candles(Base):
    def test_open_candle_is_dropped_only_closed_ones_remain(self):
        now_ms = int(self.clock() * 1000)
        for tf in ("5m", "15m", "1h", "4h", "1d"):
            step = KP.INTERVAL_MIN[tf] * 60_000
            rows = self.kraken.ohlc("BTC/USD", tf, now_ms - 100 * step)
            self.assertTrue(rows, tf)
            self.assertLessEqual(rows[-1][0] + step, now_ms, tf)              # последняя — закрытая
            self.assertEqual(rows[-1][0], now_ms // step * step - step, tf)
            self.assertTrue(all(r[0] % step == 0 for r in rows), tf)
            self.assertEqual(len(rows[0]), 6)

    def test_since_is_passed_and_window_respected(self):
        now_ms = int(self.clock() * 1000)
        rows = self.kraken.ohlc("ETH/USD", "15m", now_ms - 10 * 900_000)
        self.assertEqual(self.http.calls[-1][1]["since"], str((now_ms - 10 * 900_000) // 1000 - 1))
        self.assertGreaterEqual(rows[0][0], now_ms - 10 * 900_000)

    def test_error_in_body_and_http_error(self):
        self.http.fail = "error"
        with self.assertRaises(KP.KrakenError):
            self.kraken.tickers()
        self.http.fail = "http"
        with self.assertRaises(KP.KrakenError):
            self.kraken.ohlc("BTC/USD", "15m", 0)

    def test_failed_coin_is_left_out_and_logged(self):
        self.http.ohlc_fail = {"LTC/USD"}
        with self.assertLogs("signal_desk.kraken_public", level="WARNING") as cm:
            got = self.kraken.bars(["BTC/USD", "LTC/USD"], "4h", 0)
        self.assertEqual(set(got), {"BTC/USD"})
        self.assertTrue(any("LTC/USD" in m for m in cm.output))


class Fallback(Base):
    def test_kraken_down_quotes_come_from_alpaca_marked(self):
        self.http.fail = "http"
        with self.assertLogs("signal_desk.kraken_public", level="WARNING") as cm:
            q = self.feed.orderbooks(["BTC/USD", "LTC/USD"])
        self.assertEqual(q["LTC/USD"]["src"], "alpaca")
        self.assertTrue(q["LTC/USD"]["fallback"])
        self.assertTrue(any("резерв Alpaca" in m for m in cm.output))
        self.assertEqual(KP.describe(q, "kraken"), "Alpaca (резерв)")

    def test_both_down_raises(self):
        self.http.fail, self.alpaca.fail = "http", True
        with self.assertLogs("signal_desk.kraken_public", level="WARNING"), self.assertRaises(KP.KrakenError):
            self.feed.orderbooks(["BTC/USD"])

    def test_alpaca_primary_never_calls_kraken(self):
        feed = KP.Feed(self.kraken, self.alpaca, primary_="alpaca")
        q = feed.orderbooks(["BTC/USD"])
        self.assertEqual(q["BTC/USD"]["src"], "alpaca")
        self.assertNotIn("fallback", q["BTC/USD"])
        self.assertEqual(self.http.calls, [])
        self.assertEqual(feed.fallback_bars(["BTC/USD"], "15m", 0), {})

    def test_bars_any_uses_alpaca_only_where_kraken_failed(self):
        self.http.ohlc_fail = {"BCH/USD"}
        with self.assertLogs("signal_desk.kraken_public", level="WARNING"):
            rows, src = self.feed.bars_any(["BTC/USD", "BCH/USD"], "1h", 0)
        self.assertEqual(src, {"BTC/USD": "kraken", "BCH/USD": "alpaca"})
        self.assertTrue(rows["BCH/USD"])

    def test_describe_and_labels(self):
        self.assertEqual(KP.label("kraken", "kraken"), "Kraken")
        self.assertEqual(KP.label("alpaca", "kraken"), "Alpaca (резерв)")
        self.assertEqual(KP.label("alpaca", "alpaca"), "Alpaca")
        q = {"BTC/USD": {"src": "kraken"}, "LTC/USD": {"src": "alpaca", "fallback": True}}
        self.assertEqual(KP.describe(q, "kraken"), "Kraken; Alpaca (резерв): LTC")

    def test_bad_env_value_falls_back_to_kraken(self):
        with mock.patch.dict("os.environ", {"MARKET_DATA_PRIMARY": "binance"}):
            self.assertEqual(KP.primary(), "kraken")


class FastScan(Base):
    """Разбор монет фьючерсов: 5M, 15M, 4H и 1D по Kraken; монета без ответа Kraken — по резерву, без смешивания."""

    def setUp(self):
        super().setUp()
        self.tmp = tempfile.mkdtemp()
        self.journal = Journal(Path(self.tmp) / "j.db")
        self.addCleanup(self.journal.close)
        env = mock.patch.dict("os.environ", {"MARKET_DATA_PRIMARY": "kraken"})
        env.start()
        self.addCleanup(env.stop)

    def scan(self):
        return FS.scan(self.journal, self.feed, clock=self.clock)

    def test_all_coins_all_tfs_from_kraken(self):
        A.set_settings(self.journal, tfs=list(FS.FAST_TFS), by="t")
        out = self.scan()
        self.assertEqual([out["passes"][tf]["analyzed"] for tf in FS.FAST_TFS], [10, 10, 10, 10])
        st = self.journal.fast_states()
        for s in F.SYMBOLS:
            for tf in FS.FAST_TFS:
                self.assertEqual(st[s][tf]["data_source"], "kraken", (s, tf))
        self.assertIn("Kraken", st["BTC/USD"]["4h"]["source"])
        self.assertFalse([c for c in self.alpaca.calls if c[0] == "bars"])
        n = len(self.http.calls)
        self.assertEqual(self.scan()["status"], "skipped")                    # до следующей свечи запросов нет
        self.assertEqual(len(self.http.calls), n)

    def test_kraken_failure_for_one_coin_uses_alpaca_history_separately(self):
        self.http.ohlc_fail = {"AVAX/USD"}
        with self.assertLogs("signal_desk.kraken_public", level="WARNING"):
            self.scan()
        st = self.journal.fast_states()
        self.assertEqual(st["AVAX/USD"]["15m"]["data_source"], "alpaca")
        self.assertIn("резерв", st["AVAX/USD"]["15m"]["source"])
        self.assertEqual(st["BTC/USD"]["15m"]["data_source"], "kraken")
        self.assertEqual(FS.pass_state(self.journal, "15m")["status"], "late")   # свеча Kraken по AVAX ещё ожидается
        n = len(self.http.calls)
        self.http.ohlc_fail = set()
        self.t["s"] += 60
        self.scan()                                                           # Kraken вернулся: разбор заново
        self.assertEqual([c[1]["pair"] for c in self.http.calls[n:] if c[0] == "OHLC"], ["AVAXUSD"])   # только опоздавшая
        self.assertEqual(self.journal.fast_states()["AVAX/USD"]["15m"]["data_source"], "kraken")


class SimOnFallback(unittest.TestCase):
    """Резервная котировка не закрывает позицию сразу: стоп исполняется, только если держится WIDE_CONFIRM_MS."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.journal = Journal(Path(self.tmp) / "j.db")
        self.addCleanup(self.journal.close)
        self.sim = F.FuturesSim(self.journal, clock=lambda: T0)
        q = {"BTC/USD": {"bid": 99.99, "ask": 100.0}}
        self.pid = self.sim.open(symbol="BTC/USD", side="long", leverage=1, size=10, stop=99.0, take=103.0,
                                 quotes=q, now_ms=T0 * 1000)["position_id"]

    def test_fallback_quote_waits_for_confirmation(self):
        fb = {"BTC/USD": {"bid": 98.9, "ask": 99.0, "src": "alpaca", "fallback": True}}
        with self.assertLogs("signal_desk.futures", level="WARNING") as cm:
            self.assertEqual(self.sim.tick(fb, T0 * 1000 + 15_000)["events"], [])
        self.assertTrue(any("резервного источника" in m for m in cm.output))
        self.assertEqual(self.sim.get(self.pid)["status"], F.OPEN)
        ok = {"BTC/USD": {"bid": 99.5, "ask": 99.51, "src": "kraken"}}       # Kraken вернулся — ложного стопа нет
        self.assertEqual(self.sim.tick(ok, T0 * 1000 + 30_000)["events"], [])
        self.assertEqual(self.sim.get(self.pid)["status"], F.OPEN)

    def test_persistent_fallback_still_protects_with_stop(self):
        fb = {"BTC/USD": {"bid": 98.9, "ask": 99.0, "src": "alpaca", "fallback": True}}
        with self.assertLogs("signal_desk.futures", level="WARNING"):
            self.sim.tick(fb, T0 * 1000 + 15_000)
        ev = self.sim.tick(fb, T0 * 1000 + 15_000 + F.WIDE_CONFIRM_MS)["events"]
        self.assertEqual([e["event"] for e in ev], ["stop"])

    def test_primary_quote_stops_at_once(self):
        ev = self.sim.tick({"BTC/USD": {"bid": 98.9, "ask": 99.0, "src": "kraken"}}, T0 * 1000 + 15_000)["events"]
        self.assertEqual([e["event"] for e in ev], ["stop"])


class AutoOnFallback(unittest.TestCase):
    """Агенты не открывают сделки на резервных данных (котировка или анализ не из основного источника)."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.journal = Journal(Path(self.tmp) / "j.db")
        self.addCleanup(self.journal.close)
        bar = T0 * 1000 - 3_600_000
        self.state = {"scenario": {"status": "LONG SETUP", "direction": "long", "entry": 100.0, "stop": 98.0,
                                   "take": 106.0}, "last_close_ms": bar}
        self.journal.coins = lambda: {"BTC/USD": {"tfs": {"4h": self.state}}}
        A.set_settings(self.journal, enabled=True, by="t")
        env = mock.patch.dict("os.environ", {"MARKET_DATA_PRIMARY": "kraken"})
        env.start()
        self.addCleanup(env.stop)

    def run_once(self, quotes):
        return A.run(self.journal, quotes, clock=lambda: T0)

    def test_fallback_quote_blocks_new_trade(self):
        q = {"BTC/USD": {"bid": 99.9, "ask": 100.0, "src": "alpaca", "fallback": True}}
        self.assertEqual(self.run_once(q)["opened"], 0)
        self.assertIn("резерва Alpaca", A.recent_log(self.journal)[0]["detail"])
        self.assertEqual(self.run_once({"BTC/USD": {"bid": 99.9, "ask": 100.0, "src": "kraken"}})["opened"], 1)

    def test_analysis_from_fallback_blocks_new_trade(self):
        self.state["data_source"] = "alpaca"
        self.assertEqual(self.run_once({"BTC/USD": {"bid": 99.9, "ask": 100.0, "src": "kraken"}})["opened"], 0)
        self.assertIn("анализ по резерву Alpaca", A.recent_log(self.journal)[0]["detail"])

    def test_analysis_from_kraken_trades(self):
        self.state["data_source"] = "kraken"
        self.assertEqual(self.run_once({"BTC/USD": {"bid": 99.9, "ask": 100.0, "src": "kraken"}})["opened"], 1)


class Captions(unittest.TestCase):
    def test_analysis_and_market_captions_name_the_source(self):
        from signal_desk import terminal_api as TA
        with mock.patch.dict("os.environ", {"MARKET_DATA_PRIMARY": "kraken"}):
            self.assertIn("котировки — Kraken.", TA.futures_source_text({"BTC/USD": {"4h": {"data_source": "kraken"}}}))
            txt = TA.futures_source_text({"BTC/USD": {"4h": {"data_source": "kraken"}},
                                          "LTC/USD": {"15m": {"data_source": "alpaca"}}})
            self.assertIn("Kraken; Alpaca (резерв): LTC", txt)
            self.assertIn("обход площадки Alpaca", txt)
            self.assertIn("по свечам и котировкам Kraken", TA._futures_note("LTC/USD"))  # noqa: SLF001
            self.assertEqual(TA._futures_note("PEPE/USD"), "")  # noqa: SLF001
        for w in ("покупай", "продавай", "входи", "сигнал"):
            self.assertNotIn(w, txt.lower())


if __name__ == "__main__":
    unittest.main()
