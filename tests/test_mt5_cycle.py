"""MT5: анализ рынков агентами и автономный цикл демо-торговли (подменный терминал, без сети)."""
from __future__ import annotations

import json
import math
import tempfile
import unittest
from pathlib import Path

from brokers.mt5 import analysis
from brokers.mt5.client import MT5Client
from brokers.mt5.cycle import DemoCycle, admitted, mode
from brokers.mt5.demo_engine import DemoLimits, Ledger, MT5DemoEngine
from execution.killswitch import KillSwitch
from tests.fake_mt5 import FakeMT5

ENV_EXEC = {"MT5_DEMO_EXECUTION": "1", "MT5_DEMO_ALLOWED_LOGIN": "5012345", "MT5_DEMO_AUTOCYCLE": "1"}
FORBIDDEN = ("покупай", "продавай", "входи", "сигнал")


def bars(n: int, now: int, base: float = 1.0700, step: float = 1e-5) -> list[dict]:
    """Часовые закрытые свечи; последний бар — новый максимум 20 закрытий (условие breakout)."""
    out, prev = [], base
    for i in range(n):
        c = base + step * i + 0.0003 * math.sin(i / 5)
        if i == n - 1:
            c = max(b["close"] for b in out[-20:]) + 0.0002
        t = (now - (n - i + 1) * 3600) * 1000
        out.append({"listing_id": "EURUSD@mt5:MetaQuotes-Demo", "tf": "1h", "open_time_ms": t, "open": prev,
                    "high": max(prev, c) + 0.0002, "low": min(prev, c) - 0.0002, "close": c, "tick_volume": 100,
                    "spread_points": 2, "real_volume": 0, "closed": True})
        prev = c
    return out


class Reg:
    def __init__(self, hyps, studies, perms):
        self.h, self.s, self.p = hyps, studies, perms

    def hypotheses(self):
        return self.h

    def study(self, sid):
        return self.s.get(sid)

    def trading_permission(self, strategy, version):
        return self.p.get((strategy, version), "none")


def hyp(hid="h1", status="confirmed_oos", study="s1", strategy="breakout"):
    return {"hypothesis_id": hid, "study_id": study, "strategy": strategy, "strategy_version": "1.0.0",
            "status": status, "params": json.dumps({"lookback": 20, "stop_atr": 1.5, "rr": 2.0, "max_bars": 48})}


STUDIES = {"s1": {"source": "mt5:MetaQuotes-Demo", "tf": "1h", "symbols": ["EURUSD"]},
           "s2": {"source": "binance", "tf": "1h", "symbols": ["EURUSD"]}}


class Admission(unittest.TestCase):
    def test_only_confirmed_on_this_server_with_owner_paper_permission(self):
        reg = Reg([hyp("ok"), hyp("notconf", status="not_confirmed"), hyp("crypto", study="s2"),
                   hyp("noperm", strategy="donchian")], STUDIES, {("breakout", "1.0.0"): "paper"})
        self.assertEqual([h["hypothesis_id"] for h in admitted(reg, "MetaQuotes-Demo", "1h")], ["ok"])
        self.assertEqual(admitted(reg, "Other-Demo", "1h"), [])
        self.assertEqual(admitted(reg, "MetaQuotes-Demo", "4h"), [])

    def test_execute_mode_needs_all_three_owner_switches(self):
        self.assertEqual(mode(ENV_EXEC), "execute")
        for k in ENV_EXEC:
            self.assertEqual(mode({**ENV_EXEC, k: ""}), "observe")
        self.assertEqual(mode({}), "observe")


class Cycle(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.f = FakeMT5()
        self.c = MT5Client(self.f, clock=lambda: self.f.now, sleep=lambda s: None)
        self.c.connect()
        self.c.candles = lambda *a, **k: bars(1000, self.f.now)
        self.reg = Reg([hyp()], STUDIES, {("breakout", "1.0.0"): "paper"})

    def tearDown(self):
        self.tmp.cleanup()

    def cycle(self, env, limits=None):
        eng = MT5DemoEngine(self.c, Ledger(":memory:", clock=lambda: self.f.now),
                            KillSwitch(Path(self.tmp.name) / "ks.json"), env=env, limits=limits)
        return DemoCycle(self.c, eng, self.reg, env=env, status_path=Path(self.tmp.name) / "st.json")

    def test_no_admitted_strategy_means_no_trades(self):
        self.reg = Reg([], STUDIES, {})
        rep = self.cycle(ENV_EXEC).step()
        self.assertIn("нет допущенных стратегий", rep["idle_reason"])
        self.assertEqual((rep["candidates"], rep["actions"], self.f.sent), ([], [], []))

    def test_observe_records_candidate_without_sending(self):
        rep = self.cycle({}).step()
        self.assertEqual(rep["mode"], "observe")
        self.assertEqual(len(rep["candidates"]), 1)
        self.assertEqual(self.f.sent, [])
        saved = json.loads((Path(self.tmp.name) / "st.json").read_text(encoding="utf-8"))
        self.assertNotIn("5012345", json.dumps(saved))                   # номер счёта не пишется

    def test_execute_respects_owner_caps_then_opens_once_per_bar(self):
        rep = self.cycle(ENV_EXEC).step()                                  # лимиты владельца по умолчанию
        self.assertEqual([b["code"] for b in rep["blocked"]], ["POSITION_SIZE"])   # 0.01 EURUSD = 1080 USD > 1000
        self.assertEqual(self.f.sent, [])
        cyc = self.cycle(ENV_EXEC, limits=DemoLimits(max_position_usd=None))
        rep = cyc.step()
        self.assertEqual([a["status"] for a in rep["actions"]], ["open"])
        sent = self.f.sent[0]
        self.assertLess(sent["sl"], sent["price"])
        self.assertGreater(sent["tp"], sent["price"])
        rep = cyc.step()                                                   # тот же бар — та же сделка
        self.assertEqual([a["status"] for a in rep["actions"]], ["duplicate"])
        self.assertEqual(len(self.f.sent), 1)

    def test_research_family_is_left_to_trading_desk(self):
        # семейства исследования MT5 (в т.ч. одноимённое momentum) исполняет только brokers/mt5/desk.py
        for fam in ("donchian_breakout", "momentum"):
            self.reg = Reg([hyp(strategy=fam)], STUDIES, {(fam, "1.0.0"): "paper"})
            self.assertEqual(admitted(self.reg, "MetaQuotes-Demo", "1h"), [])
            rep = self.cycle(ENV_EXEC).step()
            self.assertEqual((rep["candidates"], self.f.sent), ([], []))

    def test_non_demo_account_stops_cycle(self):
        self.f.acc["trade_mode"] = self.f.ACCOUNT_TRADE_MODE_REAL
        rep = self.cycle(ENV_EXEC).step()
        self.assertIn("не демонстрационный", rep["stopped"])
        self.assertEqual(self.f.sent, [])


class Analysis(unittest.TestCase):
    def test_review_neutral_with_feasibility_and_caveats(self):
        f = FakeMT5()
        c = MT5Client(f, clock=lambda: f.now, sleep=lambda s: None)
        c.connect()
        c.candles = lambda sym, tf, a, b: bars(1000, f.now) if tf == "1h" else bars(60, f.now)
        rep = analysis.review(c, ["EURUSD", "XAUUSD", "NOPE"], limits=DemoLimits.owner({}))
        r = {x["symbol"]: x for x in rep["results"]}
        self.assertEqual(r["EURUSD"]["status"], "ok")
        self.assertIn("breakout", r["EURUSD"]["strategy_lab"]["rules_matched_last_bar"])
        self.assertFalse(r["EURUSD"]["risk"]["executable"])               # минимальный лот > 1000 USD
        self.assertTrue(any("тиковый" in x for x in r["EURUSD"]["skeptic"]))
        self.assertEqual(rep["skipped"][0]["symbol"], "NOPE")
        self.assertEqual(rep["trading_permission"], "none")
        text = json.dumps(rep, ensure_ascii=False).lower()
        for w in FORBIDDEN:
            self.assertNotIn(w, text)


if __name__ == "__main__":
    unittest.main()
