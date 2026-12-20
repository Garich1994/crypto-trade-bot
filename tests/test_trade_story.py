"""Разметка сделки на графике: паттерн, вход, выход и пояснения восстанавливаются по свечам теми же правилами."""
from __future__ import annotations

import json
import unittest
from unittest import mock

from signal_desk import engine as E
from signal_desk import futures_api as FA
from signal_desk import strategies as S
from signal_desk import trade_story as TS
from tests.test_futures_api import FuturesApi

STEP = E.TF_MS["4h"]
T0 = 1_797_163_200_000 // STEP * STEP


def candles(n: int = 460, drift: float = -0.12) -> list:
    """Плавный тренд с регулярными откатами: на нём срабатывает Trend Pullback."""
    rows, px = [], 100.0 if drift < 0 else 40.0
    for k in range(n):
        c = px + (drift if k % 9 < 5 else -drift * 0.9)
        rows.append([T0 - (n - k) * STEP, px, max(px, c) + 0.05, min(px, c) - 0.05, c, 10.0])
        px = c
    return rows


def trade(rows: list, side: str, **kw) -> tuple[dict, int]:
    """Сделка по последнему срабатыванию правила, после которого остаётся ещё не меньше 10 свечей."""
    t = S.table(E.frame(rows))
    i = [k for k in range(S.MIN_BARS, len(rows) - 10) if t[f"tp_{side}"].iat[k]][-1]
    entry, stop, take = S.levels_at(t, i, "trend_pullback", side)
    close = rows[i][0] + STEP
    p = {"position_id": "fut_1", "symbol": "BTC/USD", "side": side, "status": "open", "source": "agent",
         "strategy": "trend_pullback", "scenario": f"BTC/USD:4h:{side}:{close}", "created_at_ms": close + 60_000,
         "filled_at_ms": close + 60_000, "closed_at_ms": None, "entry_price": entry, "limit_price": None,
         "stop_price": stop, "take_price": take, "exit_price": None, "exit_reason": None}
    return {**p, **kw}, i


class Story(unittest.TestCase):
    def setUp(self):
        self.rows = candles()

    def test_pullback_is_drawn_on_the_decision_candle(self):
        for side, drift in (("short", -0.12), ("long", 0.12)):
            with self.subTest(side=side):
                rows = candles(drift=drift)
                p, i = trade(rows, side)
                s = TS.build(p, rows, "4h")
                self.assertEqual(s["decision"]["time"], rows[i][0] // 1000)
                self.assertEqual(s["pattern"]["key"], "trend_pullback")
                times = [x["time"] for x in s["pattern"]["points"]]
                self.assertEqual(times, sorted(set(times)))              # библиотека графика требует строгого порядка
                self.assertEqual(times[-1], s["decision"]["time"])
                self.assertIsNone(s["warning"])

    def test_one_candle_spike_is_not_the_top_of_the_trend(self):
        """Регрессия: XRP 10.12 — единичный выброс котировки стал началом линии тренда, а откат не подписался."""
        p, i = trade(self.rows, "short")
        rows = [list(r) for r in self.rows]
        rows[i - 20][2] *= 1.1                                           # ложный максимум одной свечи
        s = TS.build({**p, "strategy": None}, rows, "4h")["pattern"]
        self.assertNotIn(rows[i - 20][0] // 1000, [x["time"] for x in s["points"]])
        self.assertEqual([x["text"] for x in s["points"]][:3], ["", "тренд вниз", "откат"])

    def test_old_trade_without_strategy_is_recognised_by_its_stop(self):
        p, _ = trade(self.rows, "short", strategy=None)
        self.assertEqual(TS.build(p, self.rows, "4h")["pattern"]["key"], "trend_pullback")

    def test_pattern_is_not_invented_when_the_rule_does_not_repeat(self):
        p, _ = trade(self.rows, "short")
        s = TS.build({**p, "stop_price": p["stop_price"] * 1.05}, self.rows, "4h")
        self.assertIsNone(s["pattern"])
        self.assertIn("не повторяются", s["warning"])

    def test_exit_at_a_price_outside_the_candle_is_called_a_glitch(self):
        """Регрессия: шорт SOL закрыт по 59.46, а свеча выхода прошла 55.32 – 57.50."""
        p, i = trade(self.rows, "short")
        bar = self.rows[i + 3]
        closed = {"status": "closed", "closed_at_ms": bar[0] + 1000, "exit_reason": "stop"}
        bad = TS.build({**p, **closed, "exit_price": bar[2] * 1.05}, self.rows, "4h")
        self.assertIn("сбой котировки", bad["warning"])
        good = TS.build({**p, **closed, "exit_price": bar[2]}, self.rows, "4h")
        self.assertIsNone(good["warning"])
        self.assertEqual(good["exit"]["time"], bar[0] // 1000)

    def test_manual_and_unfilled_trades(self):
        p, _ = trade(self.rows, "short")
        manual = TS.build({**p, "source": "manual", "scenario": None, "strategy": None}, self.rows, "4h")
        self.assertIsNone(manual["pattern"])
        self.assertEqual(manual["steps"][0]["title"], "Открыта вручную")
        exp = TS.build({**p, "status": "expired", "filled_at_ms": None, "limit_price": p["entry_price"]}, self.rows, "4h")
        self.assertIsNone(exp["entry"])
        self.assertIn("сделки не было", json.dumps(exp["steps"], ensure_ascii=False))

    def test_breakout_and_range_shapes(self):
        t = S.table(E.frame(self.rows))
        for key in ("breakout", "range_reversal"):
            for side in ("long", "short"):
                with self.subTest(key=key, side=side):
                    f = TS._pattern(t, 300, key, side)                   # noqa: SLF001
                    self.assertLess(f["points"][0]["time"], f["points"][-1]["time"])
                    self.assertLess(f["boxes"][0]["low"], f["boxes"][0]["high"])

    def test_no_candles_is_said_and_result_is_json(self):
        p, _ = trade(self.rows, "short")
        self.assertIn("недоступны", TS.build(p, [], "4h")["warning"])
        json.dumps(TS.build(p, self.rows, "4h"), allow_nan=False)


class TradeApi(FuturesApi):
    async def test_trade_by_id(self):
        body = {"symbol": "BTC/USD", "side": "long", "leverage": 10, "size_mode": "usd", "size": 100, "stop": 95.0, "take": 110.0}
        pid = (await (await self.client.post("/api/owner/terminal/futures/open", json=body)).json())["position_id"]
        with mock.patch.object(FA, "_trade_rows", lambda uid, p, now: ("4h", candles())):
            r = await self.client.get("/api/owner/terminal/futures/trade", params={"id": pid})
            d = await r.json()
        self.assertEqual((r.status, d["position"]["position_id"]), (200, pid))
        self.assertNotIn("wide_since_ms", d["position"])
        self.assertIsNone(d["card"])                     # ручная сделка: карточки решения агента нет
        with mock.patch.object(FA, "_trade_rows", side_effect=OSError("сеть")):
            d = await (await self.client.get("/api/owner/terminal/futures/trade", params={"id": pid})).json()
        self.assertIn("недоступны", d["story"]["warning"])
        self.assertEqual((await self.client.get("/api/owner/terminal/futures/trade?id=нет")).status, 404)


if __name__ == "__main__":
    unittest.main()
