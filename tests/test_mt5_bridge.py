"""Мост MQL5 → сервер: подпись, демо-режим, сервер, повтор, возраст, нормализация с происхождением."""
from __future__ import annotations

import unittest

from brokers.mt5.bridge import BridgeReceiver, BridgeRejected

SECRET = "s" * 40
NOW = 1_765_200_000


def payload(**kw):
    p = {"protocol": "cp-mt5-bridge/1", "seq": 5, "sent_gmt": NOW, "server_time": NOW + 7200,
         "account": {"login_tail": "345", "server": "MetaQuotes-Demo", "company": "MetaQuotes Ltd.", "trade_mode": 0,
                     "currency": "USD", "leverage": 100, "balance": 1e5, "equity": 1e5, "margin": 0, "margin_free": 1e5},
         "symbols": [{"symbol": "XAUUSD", "path": "Metals\XAUUSD", "calc_mode": 2, "trade_mode": 4, "bid": 2650.0,
                      "ask": 2650.25, "last": 0, "time_msc": (NOW + 7200) * 1000, "spread_points": 25,
                      "contract_size": 100, "tick_size": 0.01, "tick_value": 1, "volume_min": 0.01, "volume_step": 0.01,
                      "volume_max": 100, "swap_long": -12.5, "swap_short": 3.1, "stops_level": 10,
                      "currency_profit": "USD", "sessions": [[1, 3600, 86340]]},
                     {"symbol": "NOPE", "error": "unavailable"}]}
    p.update(kw)
    return p


class Bridge(unittest.TestCase):
    def rx(self):
        return BridgeReceiver(secret=SECRET, env={}, clock=lambda: NOW)

    def test_accepts_demo_and_normalizes(self):
        out = self.rx().accept("Bearer " + SECRET, payload())
        q = out["quotes"][0]
        self.assertEqual((q.listing_id, q.nature), ("XAUUSD@mt5:MetaQuotes-Demo", "cfd"))
        self.assertEqual(q.ts_source_ms, NOW * 1000)                    # время сервера → UTC
        self.assertEqual(out["specs"][0]["server_offset_s"], 7200)
        self.assertEqual(out["unavailable"], ["NOPE"])

    def test_rejections(self):
        cases = [("Bearer wrong", payload(), "AUTH"), ("Bearer " + SECRET, payload(protocol="x"), "PROTOCOL"),
                 ("Bearer " + SECRET, payload(account={**payload()["account"], "trade_mode": 2}), "NOT_DEMO"),
                 ("Bearer " + SECRET, payload(account={**payload()["account"], "server": "X-Live"}), "WRONG_SERVER"),
                 ("Bearer " + SECRET, payload(sent_gmt=NOW - 600), "STALE")]
        for auth, p, code in cases:
            with self.assertRaises(BridgeRejected) as cm:
                self.rx().accept(auth, p)
            self.assertEqual(cm.exception.code, code)
        rx = self.rx()
        rx.accept("Bearer " + SECRET, payload())
        with self.assertRaises(BridgeRejected) as cm:
            rx.accept("Bearer " + SECRET, payload())
        self.assertEqual(cm.exception.code, "REPLAY")
        with self.assertRaises(BridgeRejected) as cm:
            BridgeReceiver(secret="", env={}).accept("Bearer ", payload())
        self.assertEqual(cm.exception.code, "NOT_CONFIGURED")

    def test_ea_has_no_trading_calls(self):
        from pathlib import Path
        src = (Path(__file__).resolve().parent.parent / "mql5" / "CryptoPilotBridge.mq5").read_text(encoding="utf-8")
        for forbidden in ("OrderSend", "CTrade", "PositionClose", "OrderSendAsync"):
            self.assertNotIn(forbidden, src)
        self.assertIn("ACCOUNT_TRADE_MODE_DEMO", src)


if __name__ == "__main__":
    unittest.main()
