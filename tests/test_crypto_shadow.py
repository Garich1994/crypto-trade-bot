"""Crypto Shadow: правила, сопровождение, издержки, лимит позиций, хранилище (без сети)."""
import math

from strategy_lab import crypto_shadow as cs

D = cs.D_MS
T0 = 1_700_006_400_000 - (1_700_006_400_000 % D)


def bars(closes, rng=0.01, start=T0):
    out = []
    prev = closes[0]
    for i, c in enumerate(closes):
        o = prev
        out.append({"t": start + i * D, "o": o, "h": max(o, c) * (1 + rng), "l": min(o, c) * (1 - rng),
                    "c": c, "v": 1.0})
        prev = c
    return out


def vb_rule():
    return cs.RULES[0]


def trend_rule():
    return cs.RULES[1]


def test_indicators():
    assert cs.sma([1, 2, 3, 4], 2)[1:] == [1.5, 2.5, 3.5]
    a = cs.atr([2, 2, 2], [1, 1, 1], [1.5, 1.5, 1.5], 2)
    assert math.isnan(a[0]) and a[1] == 1.0 and a[2] == 1.0


def test_vb_signal_and_target():
    b = bars([100.0] * 30)
    b.append({"t": T0 + 30 * D, "o": 100, "h": 110, "l": 99.5, "c": 109.5, "v": 1})   # широкий бар, закрытие у max
    for k in range(10):
        c = 110 + 3 * k
        b.append({"t": T0 + (31 + k) * D, "o": c - 1, "h": c + 1, "l": c - 1.5, "c": c, "v": 1})
    tr = cs.trades_for(vb_rule(), "BTCUSD", b, start_ms=0)
    assert len(tr) >= 1 and tr[0]["entry"] == 109.5 and tr[0]["reason"] == "target"
    assert tr[0]["r_base"] < 2.5 and tr[0]["r_stress"] < tr[0]["r_base"]


def test_forward_start_excludes_past_signals():
    b = bars([100.0] * 30)
    b.append({"t": T0 + 30 * D, "o": 100, "h": 110, "l": 99.5, "c": 109.5, "v": 1})
    assert cs.trades_for(vb_rule(), "BTCUSD", b, start_ms=T0 + 40 * D) == []


def test_stop_first_and_gap():
    b = bars([100.0] * 30)
    b.append({"t": T0 + 30 * D, "o": 100, "h": 110, "l": 99.5, "c": 109.5, "v": 1})
    b.append({"t": T0 + 31 * D, "o": 90, "h": 200, "l": 80, "c": 100, "v": 1})        # гэп вниз, стоп и цель
    t = cs.trades_for(vb_rule(), "BTCUSD", b, start_ms=0)[0]
    assert t["reason"] == "stop" and t["exit"] == 90


def test_time_exit():
    b = bars([100.0] * 30, rng=0.001)
    b.append({"t": T0 + 30 * D, "o": 100, "h": 101, "l": 99.9, "c": 100.95, "v": 1})
    b += bars([100.95] * 25, rng=0.0005, start=T0 + 31 * D)
    t = cs.trades_for(vb_rule(), "BTCUSD", b, start_ms=0)[0]
    assert t["reason"] == "time" and t["bars"] == 20


def test_trend_cross_and_exit():
    closes = [100 - 0.1 * i for i in range(120)] + [101, 103, 105, 107] + [80]
    t = cs.trades_for(trend_rule(), "ETHUSD", bars(closes, rng=0.002), start_ms=0)
    assert t and t[0]["entry"] == 101
    assert t[0]["reason"] in ("stop", "trend_exit")


def test_open_position_marked():
    closes = [100 - 0.1 * i for i in range(120)] + [101, 103, 105, 107]
    t = cs.trades_for(trend_rule(), "ETHUSD", bars(closes, rng=0.002), start_ms=0)
    assert t[-1]["status"] == "open" and "open_r" in t[-1]


def test_gap_in_series_resets():
    b = bars([100.0] * 10) + bars([100.0] * 5, start=T0 + 20 * D)
    assert len(cs.contiguous(b)) == 5


def test_open_limit():
    mk = lambda s, t: {"rule": "r", "symbol": s, "entry_t": t, "exit_t": None}  # noqa: E731
    kept = cs.apply_open_limit([mk("A", 1), mk("B", 2), mk("C", 3), mk("D", 4)])
    assert [k["symbol"] for k in kept] == ["A", "B", "C"]


def test_summary_statuses():
    def tr(r, i):
        return {"status": "closed", "r_base": r, "r_stress": r - 0.1, "usd_base": r, "entry_t": i * D,
                "exit_t": i * D + D}
    obs = cs.summary([tr(1.0, i) for i in range(5)])
    assert obs["status"] == "observe"
    rej = cs.summary([tr(-0.2, i) for i in range(80)])
    assert rej["status"] == "reject"
    good = cs.summary([tr([2, -1, 2, -1, -1][i % 5], i) for i in range(45)])
    assert good["status"] == "candidate" and good["pf"] == 1.333


def test_store_conflicts(tmp_path):
    con = cs.connect(tmp_path / "s.db")
    b = bars([100.0, 101.0])
    assert cs.store_bars(con, "gemini", "BTCUSD", b, 1) == (2, 0)
    b2 = [dict(b[0], c=99.0), b[1]]
    assert cs.store_bars(con, "gemini", "BTCUSD", b2, 2) == (0, 1)
    assert cs.load_bars(con, "gemini", "BTCUSD")[0]["c"] == 100.0           # первая версия побеждает
    rep = cs.journal(con, "gemini", start_ms=0)
    assert set(rep["rules"]) == {"vb_long_d1", "trend_sma100_d1"}


def test_forward_start_is_registration_bar():
    assert cs.FORWARD_START_MS == 1_796_947_200_000 and cs.FORWARD_START_MS % D == 0
