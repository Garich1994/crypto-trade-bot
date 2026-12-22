"""Топ-100 Kraken: список монет, потоковый двухэтапный обход, очередь сценариев по качеству, точечные котировки, экраны.

Сеть не используется: ответы Kraken и Alpaca — подставные.
"""
from __future__ import annotations

import json
import os
import re
import tempfile
import time
import unittest
import urllib.parse
from pathlib import Path
from unittest import mock

from market_data import source_policy as SP
from signal_desk import engine as E
from signal_desk import fast_scan as FS
from signal_desk import futures as F
from signal_desk import futures_auto as A
from signal_desk import kraken_api as KA
from signal_desk import kraken_public as KP
from signal_desk import kraken_universe as KU
from signal_desk.store import Journal

OWNER = 777
M15 = 900
#: 00:00 UTC + 70 с: закрылись сразу 15M, 4H и 1D
MIDNIGHT = 1_797_000_000 // 86_400 * 86_400 + 70


def pair(base: str, vol: float, *, px: float = 5.0, spread: float = 5.0, status: str = "online", rng: float = 0.05) -> dict:
    return {"base": base, "vol": vol, "px": px, "spread": spread, "status": status, "rng": rng}


BASES = ("XBT", "ETH", "SOL", "XRP", "LINK", "LTC", "AVAX", "XDG", "UNI", "BCH")


def market(extra: int = 12) -> list[dict]:
    """10 основных монет, `extra` прочих и пары, которые должны отсеяться."""
    out = [pair(b, 1e6 - i) for i, b in enumerate(BASES)]
    out += [pair(f"C{i:03d}", 9e5 - i * 1000) for i in range(extra)]
    out += [pair("USDT", 9e9, px=1.0, rng=0.0005), pair("USDC", 8e9, px=1.0, rng=0.0005), pair("EUR", 7e9, px=1.07),
            pair("WBTC", 6e9), pair("STETH", 5e9), pair("PAXG", 4e9), pair("NEWUSD", 3e9, px=1.0, rng=0.0005),
            pair("PEGX", 2e9, px=0.999, rng=0.001), pair("DEAD", 1e9, status="cancel_only")]
    return out


class Kraken:
    """api.kraken.com/0/public: AssetPairs, Ticker (по списку или все), OHLC с незакрытой последней свечой."""

    def __init__(self, clock, pairs):
        self.clock, self.calls = clock, []
        self.pairs = {p["base"]: p for p in pairs}
        self.limit, self.down, self.ohlc_down = 0, False, set()

    def names(self, method: str) -> list:
        return [q.get("pair") for m, q in self.calls if m == method]

    def ticker(self, p: dict) -> dict:
        half = p["px"] * p["spread"] / 2e4
        return {"a": [f"{p['px'] + half:.10f}", "1", "1.0"], "b": [f"{p['px'] - half:.10f}", "1", "1.0"],
                "c": [str(p["px"]), "1"], "v": ["1", str(p["vol"] / p["px"])], "p": ["1", str(p["px"])],
                "h": ["1", str(p["px"] * (1 + p["rng"] / 2))], "l": ["1", str(p["px"] * (1 - p["rng"] / 2))]}

    def __call__(self, url, timeout):
        u = urllib.parse.urlparse(url)
        method, q = u.path.rsplit("/", 1)[-1], dict(urllib.parse.parse_qsl(u.query))
        self.calls.append((method, q))
        if self.down:
            return 503, None
        if method == "AssetPairs":
            return 200, {"error": [], "result": {b + "USD": {"wsname": b + "/USD", "altname": b + "USD", "status": p["status"],
                                                            "aclass_base": "currency"} for b, p in self.pairs.items()}}
        if method == "Ticker":
            want = q["pair"].split(",") if "pair" in q else [b + "USD" for b in self.pairs]
            if any(w[:-3] not in self.pairs for w in want):
                return 200, {"error": ["EQuery:Unknown asset pair"]}
            return 200, {"error": [], "result": {w: self.ticker(self.pairs[w[:-3]]) for w in want}}
        if self.limit:
            self.limit -= 1
            return 200, {"error": ["EGeneral:Too many requests"]}
        base = q["pair"][:-3]
        if base in self.ohlc_down:
            return 200, {"error": ["EService:Unavailable"]}
        step, since = int(q["interval"]) * 60, int(q["since"])
        cur, rows, px = int(self.clock()) // step * step, [], self.pairs[base]["px"]
        for i in range(450, -1, -1):
            c = px * (1.001 if i % 5 else 0.997)
            rows.append([cur - i * step, str(px), str(max(px, c) * 1.001), str(min(px, c) * 0.999), str(c), str(c), "5", 9])
            px = c
        return 200, {"error": [], "result": {q["pair"]: [r for r in rows if r[0] > since], "last": cur}}


class NoAlpaca:
    """Резерв, который отвечает по своим монетам (для проверки, что чужих монет у него не спрашивают)."""

    def __init__(self):
        self.asked = []

    def orderbooks(self, symbols):
        self.asked += symbols
        return {s: {"bid": 1.0, "ask": 1.01, "spread_bps": 99.5, "t_ms": 1} for s in symbols}

    def bars(self, symbols, tf, start_ms, end_ms=None, **_):
        self.asked += symbols
        return {}


class Base(unittest.TestCase):
    def setUp(self):
        self.t = {"s": float(MIDNIGHT)}
        self.slept: list = []
        KP.KrakenPublic._ticker, KP.KrakenPublic._last_call = {}, 0.0
        KP._WARNED.clear()
        self.http = Kraken(self.now, market())
        self.kraken = KP.KrakenPublic(self.http, clock=self.now, sleep=self.slept.append, monotonic=self.now)
        self.alpaca = NoAlpaca()
        self.feed = KP.Feed(self.kraken, self.alpaca, primary_="kraken")
        self.journal = Journal(Path(tempfile.mkdtemp()) / "j.db")
        self.addCleanup(self.journal.close)
        for p in (mock.patch("core.roles.owner_ids", return_value={OWNER}),
                  mock.patch.dict("os.environ", {"MARKET_DATA_PRIMARY": "kraken", "KRAKEN_UNIVERSE_SIZE": "20"})):
            p.start()
            self.addCleanup(p.stop)
        scope = SP.owner_scope(OWNER)
        scope.__enter__()
        self.addCleanup(scope.__exit__, None, None, None)

    def now(self):
        return self.t["s"]

    def ms(self):
        return int(self.t["s"] * 1000)

    def ensure(self):
        return KU.ensure(self.journal, self.kraken, self.ms())

    def scan(self, **kw):
        return FS.scan(self.journal, self.feed, clock=self.now, **kw)

    def ohlc(self) -> list:
        return [(q["pair"], q["interval"]) for m, q in self.http.calls if m == "OHLC"]


class Universe(Base):
    def test_ranked_by_turnover_without_stables_fiat_wrapped_and_closed_pairs(self):
        self.assertTrue(self.ensure())
        got = KU.listed(self.journal)
        self.assertEqual(len(got), 20)                                        # KRAKEN_UNIVERSE_SIZE
        self.assertEqual(got[:2], ["BTC/USD", "ETH/USD"])                     # XBT → BTC
        self.assertIn("DOGE/USD", got)
        self.assertEqual(got[10:12], ["C000/USD", "C001/USD"])
        for b in ("USDT", "USDC", "EUR", "WBTC", "STETH", "PAXG", "NEWUSD", "PEGX", "DEAD"):
            self.assertNotIn(b + "/USD", got)

    def test_real_coins_with_similar_names_are_kept(self):
        for b in ("ETHFI", "SOLV", "AUDIO", "AIXBT", "TRX", "ALGO", "GEN"):
            self.assertIsNone(KU.excluded(b, 0.5, 0.51, 0.49), b)
        self.assertIsNone(KU.excluded("NEAR", 1.0, 1.04, 0.97))               # около $1, но с обычным размахом
        for b in ("RLUSD", "USDE", "EURC", "TGBP", "ZCHF", "DAI", "FIDD", "BRL1", "METH", "TBTC", "XAUT"):
            self.assertIsNotNone(KU.excluded(b), b)

    def test_refreshed_once_a_day_and_survives_kraken_outage(self):
        self.ensure()
        n = len(self.http.calls)
        self.t["s"] += 23 * 3600
        self.assertFalse(self.ensure())
        self.assertEqual(len(self.http.calls), n)
        before = KU.listed(self.journal)
        self.t["s"] += 2 * 3600
        self.http.down = True
        with self.assertLogs("signal_desk.kraken_universe", level="WARNING"):
            self.assertFalse(self.ensure())
        self.assertEqual(KU.listed(self.journal), before)
        n = len(self.http.calls)
        self.ensure()                                                         # повтор — не раньше чем через 15 минут
        self.assertEqual(len(self.http.calls), n)

    def test_size_from_env_applies_without_new_request(self):
        self.ensure()
        n = len(self.http.calls)
        for raw, want in (("12", 12), ("3", 10), ("", 22), ("999", 22), ("abc", 22)):   # пусто и мусор — 100 (есть 22)
            with mock.patch.dict("os.environ", {"KRAKEN_UNIVERSE_SIZE": raw}):
                self.assertEqual(len(KU.listed(self.journal)), want, raw)
        self.assertEqual(len(self.http.calls), n)

    def test_main_coins_and_active_positions_are_always_included(self):
        self.ensure()
        q = {"C015/USD": {"bid": 99.9, "ask": 100.0}}
        self.journal.put_cache(KU.KEY, self.ms(), [{"symbol": "C015/USD", "vol_usd": 1}])
        F.FuturesSim(self.journal, clock=self.now).open(symbol="C015/USD", side="long", leverage=1, size=10, stop=99, take=103, quotes=q)
        self.journal.put_cache(KU.KEY, self.ms(), [{"symbol": "C001/USD", "vol_usd": 1}])
        self.assertEqual(KU.symbols(self.journal), [*F.SYMBOLS, "C001/USD", "C015/USD"])

    def test_alpaca_primary_keeps_ten_coins(self):
        self.ensure()
        with mock.patch.dict("os.environ", {"MARKET_DATA_PRIMARY": "alpaca"}):
            self.assertEqual(KU.symbols(self.journal), list(F.SYMBOLS))

    def test_unknown_symbol_is_not_tradable(self):
        self.ensure()
        with self.assertRaises(F.FuturesError):
            F.FuturesSim(self.journal).open(symbol="NOPE/USD", side="long", leverage=1, size=10, stop=99, take=103,
                                            quotes={"NOPE/USD": {"bid": 99.9, "ask": 100.0}})


class Client(Base):
    def test_delisted_pair_does_not_break_all_quotes(self):
        """Kraken отвергает весь запрос из-за одной снятой пары: котировки остальных позиций не должны пропасть."""
        got = self.kraken.tickers(["BTC/USD", "GONE/USD"])
        self.assertEqual(list(got), ["BTC/USD"])
        self.assertEqual(self.http.names("Ticker"), ["XBTUSD,GONEUSD", None])

    def test_quotes_of_fifteen_positions_are_one_request(self):
        """Стопы, цели и лимитные заявки 15 позиций проверяются по одному запросу Ticker, а не по запросу на монету."""
        syms = [*F.SYMBOLS, *(f"C{i:03d}/USD" for i in range(5))]
        got = self.feed.orderbooks(syms)
        self.assertEqual(len(got), 15)
        self.assertEqual([len(p.split(",")) for p in self.http.names("Ticker")], [15])
        self.feed.orderbooks(syms[:3])                                         # экран сразу после цикла — из кэша
        self.assertEqual(len(self.http.calls), 1)

    def test_too_many_requests_waits_and_retries(self):
        self.http.limit = 2
        before = KP.KrakenPublic.stats["rate_limited"]
        rows = self.kraken.ohlc("C001/USD", "15m", self.ms() - 100 * M15 * 1000)
        self.assertTrue(rows)
        self.assertEqual([s for s in self.slept if s >= 3], [3.0, 6.0])
        self.assertEqual(KP.KrakenPublic.stats["rate_limited"] - before, 2)

    def test_coin_missing_on_alpaca_is_not_asked_there(self):
        self.http.down = True
        with self.assertLogs("signal_desk.kraken_public", level="WARNING") as cm:
            got = self.feed.orderbooks(["BTC/USD", "C001/USD"])
        self.assertEqual(self.alpaca.asked, ["BTC/USD"])
        self.assertTrue(got["BTC/USD"]["fallback"])
        self.assertTrue(any("стопы и цели не проверяются" in m for m in cm.output))
        with self.assertRaises(KP.KrakenError):
            self.feed.orderbooks(["C001/USD"])


class Scan(Base):
    def setUp(self):
        super().setUp()
        self.http.pairs["C003"]["spread"] = 40.0
        self.http.pairs["LTC"]["spread"] = 26.0
        self.ensure()
        self.http.calls.clear()

    def test_one_quote_request_then_candles_only_for_tight_spreads(self):
        out = self.scan()
        self.assertEqual(len(self.http.names("Ticker")), 1)
        self.assertEqual(len(self.http.names("Ticker")[0].split(",")), 20)
        p = out["passes"]["15m"]
        self.assertEqual((p["coins"], p["passed"], p["wide"], p["analyzed"], p["status"]), (20, 18, 2, 18, "done"))
        self.assertEqual((p["requests"], p["errors"], p["rate_limited"]), (18, 0, 0))
        self.assertFalse([x for x in self.ohlc() if x[0] in ("C003USD", "LTCUSD")])
        m = self.journal.get_cache(FS.MARKET)["body"]
        self.assertEqual((m["C003/USD"]["state"], m["LTC/USD"]["state"], m["BTC/USD"]["state"]), ("wide", "wide", "ok"))
        self.assertIsNotNone(m["BTC/USD"]["chg24h_pct"])

    def test_4h_and_1d_only_on_their_own_close(self):
        self.assertEqual(list(self.scan()["passes"]), ["15m", "4h", "1d"])    # полночь: закрылись все три
        self.assertEqual({i for _, i in self.ohlc()}, {"15", "240", "1440"})
        self.assertEqual(self.scan()["status"], "skipped")
        self.http.calls.clear()
        self.t["s"] += M15
        self.assertEqual(list(self.scan()["passes"]), ["15m"])
        self.assertEqual({i for _, i in self.ohlc()}, {"15"})
        self.t["s"] += 4 * 3600 - M15
        self.assertEqual(list(self.scan()["passes"]), ["15m", "4h"])

    def test_5m_is_scanned_only_when_agents_trade_it(self):
        self.assertNotIn("5m", self.scan()["passes"])
        A.set_settings(self.journal, tfs=["5m", "15m"], by="t")
        self.assertEqual(list(self.scan()["passes"]), ["5m"])
        self.t["s"] += 300                                                     # закрылась только 5M
        self.http.calls.clear()
        self.assertEqual(list(self.scan()["passes"]), ["5m"])
        self.assertEqual({i for _, i in self.ohlc()}, {"5"})
        for row in self.journal.fast_states().values():
            self.assertLessEqual(row["5m"]["last_close_ms"], self.ms())       # незакрытая свеча не разбирается

    def slow(self, sec: float) -> list:
        """Каждый запрос свечей занимает `sec` секунд. Возвращает журнал (время, интервал)."""
        log, real = [], self.kraken.get

        def http(url, timeout):
            if "/OHLC" in url:
                self.t["s"] += sec
                log.append((self.t["s"], re.search(r"interval=(\d+)", url)[1]))
            return real(url, timeout)
        self.kraken.get = http
        return log

    def order(self, log: list) -> list:
        return [i for n, (_, i) in enumerate(log) if n == 0 or log[n - 1][1] != i]

    def test_5m_and_15m_share_one_queue_and_one_quote_snapshot(self):
        """:00/:15/:30/:45 — сначала весь 5M, потом 15M, без чередования и с одним запросом котировок."""
        A.set_settings(self.journal, tfs=["5m", "15m", "4h"], by="t")
        self.scan()
        self.t["s"] += M15
        self.http.calls.clear()
        log = self.slow(2)
        out = self.scan()
        self.assertEqual(list(out["passes"]), ["5m", "15m"])
        self.assertEqual(self.order(log), ["5", "15"])
        self.assertEqual(len(self.http.names("Ticker")), 1)
        self.assertEqual([p["rate_limited"] for p in out["passes"].values()], [0, 0])
        self.assertLess(out["passes"]["5m"]["finished_ms"], out["passes"]["15m"]["finished_ms"])
        self.assertGreaterEqual(out["passes"]["15m"]["started_ms"], out["passes"]["5m"]["finished_ms"])

    def test_new_5m_candle_goes_before_the_rest_of_a_long_queue(self):
        """Полночь: четыре прохода длиннее 5 минут. Новая 5M ждёт конца текущего прохода и обходится раньше 1D."""
        A.set_settings(self.journal, tfs=["5m", "15m", "4h", "1d"], by="t")
        log = self.slow(6)                                                      # 18 монет × 6 с = 108 с на проход
        self.scan()
        self.assertEqual(self.order(log), ["5", "15", "240", "5", "1440"])
        self.assertEqual(len(log), 18 * 5)                                      # ни одна монета не запрошена дважды
        fives = [t for t, i in log if i == "5"][18:]
        self.assertLess(fives[-1] - (MIDNIGHT - 70 + 300), 7 * 60)             # вторая 5M готова в пределах свежести

    def test_quote_snapshot_is_renewed_in_a_long_queue(self):
        A.set_settings(self.journal, tfs=["5m", "15m", "4h", "1d"], by="t")
        self.slow(6)
        self.scan()
        self.assertEqual(len(self.http.names("Ticker")), 3)                     # 0, 216 и 432 с

    def test_only_compact_result_is_kept(self):
        self.scan()
        body = json.dumps(self.journal.fast_states()["C001/USD"]["15m"], ensure_ascii=False)
        self.assertLess(len(body), 4000)
        self.assertNotIn("rows", body)
        self.assertFalse(hasattr(FS, "FSTORE"))

    def test_interrupted_pass_continues_with_remaining_coins(self):
        n = {"v": 0}

        def stop():
            n["v"] += 1
            return n["v"] > 5
        self.scan(tfs=("15m",), stop=stop)
        self.assertTrue(FS.running(self.journal, "15m", self.ms()))
        first = [p for p, _ in self.ohlc()]
        self.t["s"] += 30
        self.assertEqual(FS.due(self.journal, self.ms(), ("15m",)), [])        # пока считается идущим
        self.t["s"] += FS.RUN_CAP_MS / 1000
        self.assertEqual(FS.due(self.journal, self.ms(), ("15m",)), ["15m"])   # завис — продолжить
        self.scan(tfs=("15m",))
        second = [p for p, _ in self.ohlc()][len(first):]
        self.assertFalse(set(first) & set(second))
        self.assertEqual(len(first) + len(second), 18)

    def test_restart_resumes_a_stopped_pass_at_once(self):
        """После перезапуска процесса незаконченный проход продолжается сразу, а не через RUN_CAP_MS."""
        self.scan(tfs=("15m",), stop=lambda: True)
        FS.reset_running(self.journal)
        self.assertEqual(FS.due(self.journal, self.ms(), ("15m",)), ["15m"])

    def test_outage_stops_asking_kraken_and_retries_later(self):
        self.http.ohlc_down = set(self.http.pairs)
        with self.assertLogs("signal_desk", level="WARNING"):
            p = self.scan(tfs=("15m",))["passes"]["15m"]
        self.assertEqual(len(self.ohlc()), FS.BREAK_AFTER)
        self.assertEqual((p["status"], p["failed"]), ("late", 18))
        self.assertTrue(set(self.alpaca.asked) <= set(F.SYMBOLS))
        self.assertEqual(self.scan(tfs=("15m",))["status"], "skipped")          # повтор — через минуту
        self.http.ohlc_down = set()
        self.t["s"] += 61
        self.assertEqual(self.scan(tfs=("15m",))["passes"]["15m"]["analyzed"], 18)

    def test_scan_is_not_in_the_alpaca_and_r4_schedule(self):
        """Обход ста монет идёт минутами: в общем расписании он задержал бы стопы paper-счёта Alpaca и R4."""
        src = Path("signal_desk/alpaca_venue.py").read_text(encoding="utf-8")
        self.assertNotIn("kraken", src.lower())
        self.assertIn("fast_scan.loop", Path("corp/autopilot.py").read_text(encoding="utf-8"))


def state(side: str, entry: float, stop: float, last: int, status: str | None = None) -> dict:
    take = entry + 3 * (entry - stop)
    return {"status": status or f"{side.upper()} SETUP", "data_source": "kraken", "price": entry, "last_close_ms": last,
            "scenario": {"status": status or f"{side.upper()} SETUP", "direction": side, "entry": entry, "stop": stop, "take": take,
                         "strategy": "trend_pullback", "title": "Откат в тренде"}}


class Queue(Base):
    """Сценариев больше, чем мест: первыми — меньший спред, больший оборот, лучший R:R; не по алфавиту."""

    def setUp(self):
        super().setUp()
        self.ensure()
        self.close = self.ms() // (M15 * 1000) * (M15 * 1000)
        A.set_settings(self.journal, enabled=True, tfs=["15m"], by="t")
        self.quotes = {}

    def put(self, sym, spread=5.0, vol=1e6, stop=99.0):
        self.journal.put_fast(sym, "15m", self.close, state("long", 100.0, stop, self.close))
        self.quotes[sym] = {"bid": 100 - spread / 200, "ask": 100 + spread / 200, "src": "kraken", "vol_usd": vol}

    def run_once(self, **kw):
        return A.run(self.journal, self.quotes, clock=self.now, **kw)

    def opened(self) -> list:
        return [p["symbol"] for p in F.FuturesSim(self.journal)._all("ORDER BY rowid")]

    def test_three_slots_go_to_the_best(self):
        A.set_settings(self.journal, max_open=3, by="t")
        self.put("BTC/USD", spread=20)
        self.put("C000/USD", spread=9)
        self.put("C001/USD", spread=2, vol=1e5)
        self.put("C002/USD", spread=2, vol=9e5)
        self.put("C003/USD", spread=2, vol=1e5, stop=98.95)                     # тот же спред и оборот, R:R после комиссий лучше
        self.assertEqual(self.run_once()["opened"], 3)
        self.assertEqual(self.opened(), ["C002/USD", "C003/USD", "C001/USD"])

    def test_15m_stop_up_to_2_2_percent_keeps_the_dollar_risk(self):
        """Шире стоп — меньше объём: риск сделки остаётся $15."""
        A.set_settings(self.journal, size_mode="risk_usd", size=15, leverage=10, entry="limit", by="t")
        self.put("C001/USD", spread=2, stop=97.85)                             # 2,15%
        self.put("C002/USD", spread=2, stop=97.75)                             # 2,25% — шире предела
        self.put("C003/USD", spread=2, stop=99.0)
        self.assertEqual(self.run_once()["opened"], 1 + 1)
        got = {p["symbol"]: p for p in F.FuturesSim(self.journal)._all()}
        self.assertEqual(set(got), {"C001/USD", "C003/USD"})
        p = got["C001/USD"]
        self.assertAlmostEqual(p["notional_usd"] * 0.0215, 15.0, delta=0.1)
        self.assertLess(p["notional_usd"], 700)
        self.assertEqual(got["C003/USD"]["notional_usd"], 1000.0)              # лимит позиции прежний
        self.assertIn("шире предела 2,2% для 15M", A.recent_log(self.journal, 1)[0]["detail"] + A.recent_log(self.journal, 3)[-1]["detail"]
                      + A.recent_log(self.journal, 3)[1]["detail"])

    def test_waits_until_the_pass_is_finished(self):
        self.put("BTC/USD")
        self.journal.put_cache("fast_pass:15m", self.ms(), {"status": "run", "started_ms": self.ms(), "close_ms": self.close})
        self.assertEqual(self.run_once()["opened"], 0)
        self.assertEqual(A.recent_log(self.journal), [])                       # это ожидание, а не отказ
        syms, busy = A.watch(self.journal, clock=self.now)
        self.assertEqual((syms, busy), ([], {"15m"}))
        self.journal.put_cache("fast_pass:15m", self.ms(), {"status": "done", "started_ms": self.ms(), "close_ms": self.close})
        self.assertEqual(self.run_once(busy=busy)["opened"], 0)               # обход закончился между watch и run
        self.assertEqual(self.run_once()["opened"], 1)

    def test_quotes_only_for_positions_and_fresh_setups(self):
        self.put("C001/USD")
        self.put("C002/USD")
        self.journal.put_fast("C004/USD", "15m", self.close, {"status": "WAIT", "last_close_ms": self.close, "scenario": None})
        self.assertEqual(A.watch(self.journal, clock=self.now)[0], ["C001/USD", "C002/USD"])
        self.run_once()
        self.t["s"] += 30 * 60                                                 # сценарии устарели — остались позиции
        self.assertEqual(A.watch(self.journal, clock=self.now)[0], ["C001/USD", "C002/USD"])
        for p in F.FuturesSim(self.journal)._all():
            F.FuturesSim(self.journal).close(p["position_id"], self.quotes)
        self.assertEqual(A.watch(self.journal, clock=self.now)[0], [])

    def test_coin_that_became_thin_after_the_scan_is_not_opened(self):
        self.put("C001/USD", spread=26, stop=98.95)                            # до четверти стопа далеко, но шире 25 б.п.
        self.assertEqual(self.run_once()["opened"], 0)
        self.assertIn("тонкий рынок: спред 26 б.п.", A.recent_log(self.journal)[0]["detail"])
        self.put("C001/USD", spread=24, stop=98.95)
        self.assertEqual(self.run_once()["opened"], 1)

    def test_ten_positions_by_default(self):
        for i in range(12):
            self.put(f"C{i:03d}/USD")
        self.run_once()
        self.assertEqual(len(self.opened()), 10)
        for p in F.FuturesSim(self.journal)._all():
            self.assertLessEqual(p["notional_usd"], 1000.0)

    def test_5m_has_three_places_and_the_rest_seven(self):
        """Регрессия: позиции 15M заняли все 10 мест, и 5M не открыл ни одной сделки."""
        A.set_settings(self.journal, tfs=["5m", "15m", "4h"], by="t")
        self.assertEqual(A.settings(self.journal)["places"], {"5m": 3, "other": 7})
        for i in range(10):
            self.put(f"C{i:03d}/USD")
        self.assertEqual(self.run_once()["opened"], 7)                          # три места ждут 5M
        self.assertIn("места 15M, 4H и 1D заняты: 7 из 7", A.recent_log(self.journal, 1)[0]["detail"])
        for i, s in enumerate(("BTC/USD", "ETH/USD", "SOL/USD", "XRP/USD")):
            self.journal.put_fast(s, "5m", self.close, state("long", 100.0, 99.0, self.close))
            self.quotes[s] = {"bid": 99.99, "ask": 100.01, "src": "kraken", "vol_usd": 1e6 - i}
        self.assertEqual(self.run_once()["opened"], 3)
        self.assertIn("места 5M заняты: 3 из 3", A.recent_log(self.journal, 1)[0]["detail"])
        sim = F.FuturesSim(self.journal)
        tfs = [F.scenario_tf(p["scenario"]) for p in sim._all()]
        self.assertEqual((tfs.count("5m"), tfs.count("15m")), (3, 7))
        five = next(p for p in sim._all() if F.scenario_tf(p["scenario"]) == "5m")
        sim.close(five["position_id"], self.quotes)
        self.assertEqual(self.run_once()["opened"], 1)                          # место 5M достаётся 5M, а не 15M
        self.assertEqual([F.scenario_tf(p["scenario"]) for p in sim._all("ORDER BY rowid")][-1], "5m")

    def test_old_excess_of_15m_is_kept_and_only_blocks_new_15m(self):
        """Позиции, открытые до раздела мест, не закрываются; общий предел 10 действует."""
        for i in range(9):
            self.put(f"C{i:03d}/USD")
        self.assertEqual(self.run_once()["opened"], 9)
        A.set_settings(self.journal, tfs=["5m", "15m"], by="t")
        self.put("C009/USD")
        for s in ("BTC/USD", "ETH/USD"):
            self.journal.put_fast(s, "5m", self.close, state("long", 100.0, 99.0, self.close))
            self.quotes[s] = {"bid": 99.99, "ask": 100.01, "src": "kraken", "vol_usd": 1e6}
        self.assertEqual(self.run_once()["opened"], 1)
        self.assertEqual(len(self.opened()), 10)
        self.assertEqual(self.run_once()["opened"], 0)

    def test_places_are_split_only_when_5m_trades_with_others(self):
        self.assertIsNone(A.places(["15m", "4h"], 10))
        self.assertIsNone(A.places(["5m"], 10))
        self.assertEqual(A.places(["5m", "15m"], 15), {"5m": 3, "other": 12})
        self.assertEqual(A.places(["5m", "15m"], 2), {"5m": 1, "other": 1})

    def test_list_mode_trades_only_chosen(self):
        self.put("C001/USD")
        self.put("BTC/USD", spread=20)
        A.set_settings(self.journal, universe="list", coins=["BTC/USD"], by="t")
        self.run_once()
        self.assertEqual(self.opened(), ["BTC/USD"])
        with self.assertRaises(F.FuturesError):
            A.set_settings(self.journal, universe="all", by="t")

    def test_old_marks_are_pruned(self):
        self.journal.set_setting("fut_auto:x", "stale", "agent")
        self.journal.set_setting("futures_auto_rr", "3", "owner")
        A.prune_marks(self.journal, int(time.time() * 1000) + A.MARKS_KEEP_MS + 1000)
        self.assertIsNone(self.journal.get_setting("fut_auto:x"))
        self.assertEqual(self.journal.get_setting("futures_auto_rr")["value"], "3")


class Loop(unittest.IsolatedAsyncioTestCase):
    async def test_mark_is_refreshed_without_positions_and_quotes(self):
        """Без позиций котировки не запрашиваются, но оценка счёта обновляется: иначе она устарела бы, и Risk Manager
        остановил бы открытия на других счетах (Alpaca Paper)."""
        from bot import main as M
        db = Path(tempfile.mkdtemp()) / "sd.db"
        with mock.patch.dict("os.environ", {"SIGNAL_DESK_DB_PATH": str(db)}):
            j = Journal()
            A.set_settings(j, enabled=True, by="t")
            j.close()
            ticks = []

            async def nap(sec):
                if sec == M.FUTURES_TICK_SEC:
                    raise KeyboardInterrupt
            with mock.patch.object(M.asyncio, "sleep", nap), \
                    mock.patch("signal_desk.futures_api._quotes_sync", side_effect=AssertionError("лишний запрос")), \
                    mock.patch.object(M, "_send_cards", mock.AsyncMock()), \
                    mock.patch.object(F.FuturesSim, "tick", lambda s, q, now_ms=None: ticks.append(q) or {"events": []}):
                with self.assertRaises(KeyboardInterrupt):
                    await M._futures_loop(None)
        self.assertEqual(ticks, [{}])


class Screens(Base):
    def setUp(self):
        super().setUp()
        self.http.pairs["C003"]["spread"] = 40.0
        self.ensure()
        self.scan()
        self.close = self.ms() // (M15 * 1000) * (M15 * 1000)
        for s, tf in [(s, tf) for s in KU.symbols(self.journal) for tf in FS.FAST_TFS]:
            self.journal.put_fast(s, tf, self.close, {"status": "WAIT", "scenario": None, "price": 5.0})
        self.journal.put_fast("C001/USD", "15m", self.close, state("long", 100.0, 99.0, self.close))
        self.journal.put_fast("C002/USD", "4h", self.close, state("short", 0.00000456, 0.00000460, self.close, "BLOCKED BY COSTS"))

    def test_active_first_and_the_rest_behind_the_filter(self):
        d = KA.agents(self.journal, "all", "active", self.ms())
        self.assertEqual([c["base"] for c in d["cards"]], ["C001", "C002"])
        self.assertEqual(d["hidden_count"], 18)
        self.assertEqual(d["scopes"], {"main": "Основные 10", "all": "Топ-20 (Kraken)"})
        self.assertEqual([x["base"] for x in d["live"]], ["BTC", "ETH", "SOL", "XRP"])
        c = d["cards"][0]
        self.assertEqual((c["entry"], c["stop"], c["take"], c["tf"], c["direction"]), ("100", "99", "103", "15m", "LONG"))
        self.assertEqual(d["cards"][1]["entry"], "0.00000456")                 # мелкая цена — без экспоненты
        self.assertEqual(KA.agents(self.journal, "main", "active", self.ms())["cards"], [])
        self.assertIn("прошли фильтр спреда 19", d["scan"])

    def test_wide_spread_is_explained(self):
        cards = {c["base"]: c for c in KA.agents(self.journal, "all", "all", self.ms())["cards"]}
        self.assertEqual(len(cards), 20)
        self.assertIn("широкий спред 40 б.п. (предел 25)", cards["C003"]["reason"])

    def test_payload_is_light(self):
        self.assertLess(len(json.dumps(KA.overview(self.journal, self.ms()), ensure_ascii=False)) / 20, 500)
        self.assertLess(len(json.dumps(KA.agents(self.journal, "all", "all", self.ms()), ensure_ascii=False)) / 20, 1000)

    def test_overview_puts_setups_first(self):
        ov = KA.overview(self.journal, self.ms())
        self.assertEqual(ov["coins"][0]["base"], "C001")
        self.assertEqual(ov["coins"][1]["base"], "BTC")
        self.assertTrue(next(c for c in ov["coins"] if c["base"] == "C003")["thin"])

    def test_no_banned_words(self):
        text = json.dumps([KA.agents(self.journal, "all", "all", self.ms()), KA.overview(self.journal, self.ms())], ensure_ascii=False).lower()
        for w in ("покупай", "продавай", "входи", "сигнал"):
            self.assertNotIn(w, text)

    def test_chart_loads_on_demand_and_keeps_few_in_memory(self):
        KA._CHART.clear()
        with mock.patch.object(KP, "Feed", lambda: self.feed), mock.patch("signal_desk.kraken_api.time.time", self.now):
            d = KA.chart(self.journal, OWNER, "C001/USD", "15m")
            self.assertTrue(d["rows"] and d["ta"]["ok"])
            self.assertIn("Kraken", d["source"])
            n = len(self.ohlc())
            KA.chart(self.journal, OWNER, "C001/USD", "15m")
            self.assertEqual(len(self.ohlc()), n)                              # кэш на минуту
            for i in range(4, 12):
                KA.chart(self.journal, OWNER, f"C{i:03d}/USD" if i < 10 else F.SYMBOLS[i - 10], "15m")
        self.assertLessEqual(len(KA._CHART), KA.CHART_CACHE_MAX)


class ScreensHttp(unittest.IsolatedAsyncioTestCase):
    async def test_kraken_screens_are_owner_only(self):
        from tests import test_corp_api as tca
        from tests.test_http import A as USER, OWNER as HO, bearer
        with mock.patch.dict("os.environ", {"SIGNAL_DESK_DB_PATH": os.path.join(tempfile.mkdtemp(), "sd.db")}):
            base = type("B", (tca.CorpApiBase,), {"runTest": lambda s: None})()
            base.extra_env = {"CORP_API_ENABLED": "1"}
            await base.asyncSetUp()
            try:
                gets = [f"/api/owner/terminal/{x}" for x in ("overview?venue=kraken", "agents?venue=kraken&scope=all")]
                every = [*gets, "/api/owner/terminal/chart?venue=kraken&symbol=BTC/USD&tf=15m"]
                for g in every:
                    self.assertEqual((await base.client.get(g)).status, 401, g)     # до входа: клиент запоминает cookie
                user = await base.login(USER)
                for g in every:
                    self.assertEqual((await base.client.get(g, headers=bearer(user))).status, 403, g)
                owner = await base.login(HO)
                for g in gets:
                    r = await base.client.get(g, headers=bearer(owner))
                    self.assertEqual(r.status, 200, await r.text())
                    self.assertEqual((await r.json())["venue"], "kraken")
                for q in ("symbol=NOPE/USD&tf=15m", "symbol=BTC/USD&tf=3m"):
                    r = await base.client.get("/api/owner/terminal/chart?venue=kraken&" + q, headers=bearer(owner))
                    self.assertEqual(r.status, 400, q)
                self.assertEqual((await base.client.get("/api/owner/terminal/demo?venue=kraken", headers=bearer(owner))).status, 400)
            finally:
                await base.asyncTearDown()


class Ui(unittest.TestCase):
    """Сто монет не рисуются разом: порции, фильтр «Основные 10 / Топ-N», поиск."""

    @staticmethod
    def src(name: str) -> str:
        return Path("miniapp/platform/js", name).read_text(encoding="utf-8")

    def test_paging_filter_and_search(self):
        for name in ("sections/agents.js", "sections/market.js"):
            s = self.src(name)
            self.assertLessEqual(int(re.search(r"const PAGE = (\d+)", s).group(1)), 30, name)
            self.assertIn("Показать ещё", s)
            self.assertIn(".slice(0, limit)", s)
            self.assertIn("Поиск монеты", s)
            self.assertIn("scopes", s)

    def test_kraken_is_the_default_and_spot_accounts_do_not_offer_it(self):
        v = self.src("venue.js")
        self.assertIn('spot ? "gemini" : "kraken"', v)
        self.assertIn("venue(true)", self.src("sections/demo.js"))


if __name__ == "__main__":
    unittest.main()
