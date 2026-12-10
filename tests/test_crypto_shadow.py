"""Crypto Shadow v2: правила, сопровождение, издержки, лимит позиций, хранилище и регрессии аудита v1 (без сети)."""
import contextlib
import inspect
import math
import os
import shutil
import tempfile
import unittest
from pathlib import Path

import math

from strategy_lab import crypto_shadow as cs

def approx(x, rel=1e-9, abs_=1e-12):
    class _A:
        def __eq__(self, o):
            return math.isclose(o, x, rel_tol=rel, abs_tol=abs_)

        def __repr__(self):
            return f"approx({x})"
    return _A()


@contextlib.contextmanager
def raises(exc):
    try:
        yield
    except exc:
        return
    raise AssertionError(f"ожидалось {exc.__name__}")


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


VB, TREND = cs.RULES


def vb_series(after):
    """30 спокойных баров, широкий сигнальный бар (индекс 30), затем бары `after`."""
    b = bars([100.0] * 30)
    b.append({"t": T0 + 30 * D, "o": 100, "h": 110, "l": 99.5, "c": 109.5, "v": 1})
    for k, x in enumerate(after):
        b.append({"t": T0 + (31 + k) * D, "v": 1, **x})
    return b


def case_indicators():
    assert cs.sma([1, 2, 3, 4], 2)[1:] == [1.5, 2.5, 3.5]
    a = cs.atr([2, 2, 2], [1, 1, 1], [1.5, 1.5, 1.5], 2)
    assert math.isnan(a[0]) and a[1] == 1.0 and a[2] == 1.0


def case_vb_entry_next_open_and_target():
    after = [{"o": 110 + 3 * k, "h": 112 + 3 * k, "l": 109 + 3 * k, "c": 111 + 3 * k} for k in range(10)]
    t = cs.trades_for(VB, "BTCUSD", vb_series(after), start_ms=0)[0]
    assert t["entry"] == 110 and t["entry_t"] == T0 + 31 * D          # вход по открытию следующего бара
    assert t["reason"] == "target" and t["r_stress"] < t["r_base"] < 2.5


def case_stop_first_and_gap_fill():
    t = cs.trades_for(VB, "BTCUSD", vb_series([{"o": 110, "h": 110, "l": 110, "c": 110},
                                              {"o": 90, "h": 200, "l": 80, "c": 100}]), start_ms=0)[0]
    assert t["reason"] == "stop" and t["exit"] == 90


def case_time_exit_counts_entry_bar():
    b = bars([100.0] * 30, rng=0.001)
    b.append({"t": T0 + 30 * D, "o": 100, "h": 101, "l": 99.9, "c": 100.95, "v": 1})
    b += bars([100.95] * 25, rng=0.0005, start=T0 + 31 * D)
    t = cs.trades_for(VB, "BTCUSD", b, start_ms=0)[0]
    assert t["reason"] == "time" and t["bars"] == 20


def case_trend_cross_and_exit():
    closes = [100 - 0.1 * i for i in range(120)] + [101, 103, 105, 107] + [80]
    t = cs.trades_for(TREND, "ETHUSD", bars(closes, rng=0.002), start_ms=0)
    assert t and t[0]["entry"] == 101                                 # открытие бара после пересечения
    assert t[0]["reason"] in ("stop", "trend_exit")


def case_signal_on_last_bar_is_pending():
    t = cs.trades_for(VB, "BTCUSD", vb_series([]), start_ms=0)
    assert [x["status"] for x in t] == ["pending"]


def case_open_limit():
    mk = lambda s, t: {"rule": "r", "symbol": s, "signal_t": t, "entry_t": t, "exit_t": None}  # noqa: E731
    kept = cs.apply_open_limit([mk("A", 1), mk("B", 2), mk("C", 3), mk("D", 4)])
    assert [k.get("status") for k in kept] == [None, None, None, "skipped_limit"]


def case_summary_statuses():
    def tr(r, i):
        return {"status": "closed", "r_base": r, "r_stress": r - 0.1, "usd_base": r, "entry_t": i * D,
                "exit_t": i * D + D}
    assert cs.summary([tr(1.0, i) for i in range(5)])["status"] == "observe"
    assert cs.summary([tr(-0.2, i) for i in range(80)])["status"] == "reject"
    good = cs.summary([tr([2, -1, 2, -1, -1][i % 5], i) for i in range(45)])
    assert good["status"] == "candidate" and good["pf"] == 1.333


def case_store_conflicts_first_wins(tmp_path):
    con = cs.connect(tmp_path / "s.db")
    b = bars([100.0, 101.0])
    assert cs.store_bars(con, "gemini", "BTCUSD", b, 1) == (2, 0)
    assert cs.store_bars(con, "gemini", "BTCUSD", [dict(b[0], c=99.0), b[1]], 2) == (0, 1)
    assert cs.load_bars(con, "gemini", "BTCUSD")[0]["c"] == 100.0
    assert set(cs.journal(con, "gemini", start_ms=0)["rules"]) == {"vb_long_d1", "trend_sma100_d1"}


# ── регрессии аудита v1 (docs/CRYPTO_SHADOW.md §6) ─────────────────────────────────────────────────────────
def case_reg1_forward_start_inclusive():
    """v1: бар, закрывшийся ровно в FORWARD_START_MS, исключался (tclose <= start)."""
    b = vb_series([{"o": 110, "h": 111, "l": 109, "c": 110}])
    start = T0 + 31 * D                                               # = закрытие сигнального бара
    assert len(cs.trades_for(VB, "BTCUSD", b, start_ms=start)) == 1
    assert cs.trades_for(VB, "BTCUSD", b, start_ms=start + 1) == []


def case_reg2_entry_not_at_signal_close():
    """v1 входил по закрытию сигнального бара — цене, недоступной в момент, когда сигнал стал известен."""
    t = cs.trades_for(VB, "BTCUSD", vb_series([{"o": 112, "h": 113, "l": 111, "c": 112}]), start_ms=0)[0]
    assert t["entry"] == 112 != 109.5


def case_reg3_drawdown_by_exit_chronology():
    """v1 считал просадку в порядке входов."""
    long_win = {"status": "closed", "r_base": 3.0, "r_stress": 2.9, "usd_base": 0, "entry_t": 0, "exit_t": 10 * D}
    l1 = {"status": "closed", "r_base": -1.0, "r_stress": -1.1, "usd_base": 0, "entry_t": 1 * D, "exit_t": 2 * D}
    l2 = {"status": "closed", "r_base": -1.0, "r_stress": -1.1, "usd_base": 0, "entry_t": 3 * D, "exit_t": 4 * D}
    assert cs.summary([long_win, l1, l2])["max_dd_r"] == 2.0          # по входам было бы 2.0 после +3 → тоже
    assert cs.summary([l1, long_win, l2])["max_dd_r"] == 2.0
    w2 = dict(long_win, exit_t=3 * D)                                 # выигрыш закрыт между убытками
    assert cs.summary([w2, l1, l2])["max_dd_r"] == 1.0


def case_reg4_gap_keeps_earlier_trades():
    """v1 (contiguous) отбрасывал всё до пропуска — уже записанные сделки исчезали из журнала."""
    after = [{"o": 110 + 3 * k, "h": 112 + 3 * k, "l": 109 + 3 * k, "c": 111 + 3 * k} for k in range(10)]
    b = vb_series(after)
    before = cs.trades_for(VB, "BTCUSD", b, start_ms=0)
    later = b + bars([150.0] * 3, start=b[-1]["t"] + 5 * D)           # пропуск 4 дня, затем новые бары
    assert cs.trades_for(VB, "BTCUSD", later, start_ms=0)[:len(before)] == before


def case_reg4_open_position_into_gap_is_flagged():
    b = vb_series([{"o": 110, "h": 111, "l": 109, "c": 110}]) + bars([110.0] * 3, start=T0 + 40 * D)
    t = cs.trades_for(VB, "BTCUSD", b, start_ms=0)[0]
    assert t["status"] == "data_gap"


def case_reg8_observed_trades_never_vanish(tmp_path):
    con = cs.connect(tmp_path / "s.db")
    tr = {"version": cs.VERSION, "rule": "vb_long_d1", "symbol": "BTCUSD", "signal_t": T0, "status": "open"}
    cs.record_observed(con, [tr], now_ms=T0 + D + 3_600_000)
    rec = cs.reconcile(con, [])
    assert rec["vanished"] and rec["observed_live"] == 1
    cs.record_observed(con, [dict(tr, signal_t=T0 - 10 * D)], now_ms=T0 + D)   # записана через 10 дней
    assert cs.reconcile(con, [tr])["reconstructed_late"] == 1


def case_reg7_stale_flag(tmp_path):
    con = cs.connect(tmp_path / "s.db")
    cs.store_bars(con, "gemini", "BTCUSD", bars([100.0] * 3), 1)
    rep = cs.journal(con, "gemini", start_ms=0, now_ms=T0 + 3 * D + 1)
    assert rep["stale"]["BTCUSD"] is False and rep["stale"]["ETHUSD"] is True
    assert cs.journal(con, "gemini", start_ms=0, now_ms=T0 + 10 * D)["stale"]["BTCUSD"] is True


def case_v2_forward_start():
    assert cs.VERSION == "v2" and cs.FORWARD_START_MS == 1_797_033_600_000 and cs.FORWARD_START_MS % D == 0


# ── запуск через unittest (CI: python -m unittest discover) ──────────────────────────────────────────────────
class _MonkeyPatch:
    def __init__(self):
        self._undo = []

    def setattr(self, obj, name, value):
        old = getattr(obj, name)
        self._undo.append(lambda: setattr(obj, name, old))
        setattr(obj, name, value)

    def setenv(self, key, value):
        old = os.environ.get(key)
        self._undo.append(lambda: os.environ.pop(key, None) if old is None else os.environ.__setitem__(key, old))
        os.environ[key] = value

    def undo(self):
        while self._undo:
            self._undo.pop()()


class Cases(unittest.TestCase):
    pass


def _make(fn):
    params = inspect.signature(fn).parameters

    def run(self):
        mp, tmp = _MonkeyPatch(), tempfile.mkdtemp()
        kw = {}
        if "tmp_path" in params:
            kw["tmp_path"] = Path(tmp)
        if "monkeypatch" in params:
            kw["monkeypatch"] = mp
        if "owner" in params:
            mp.setenv("OWNER_TELEGRAM_IDS", "1")
            kw["owner"] = None
        try:
            fn(**kw)
        finally:
            mp.undo()
            shutil.rmtree(tmp, ignore_errors=True)
    return run


for _n, _f in list(globals().items()):
    if _n.startswith("case_") and callable(_f):
        setattr(Cases, "test_" + _n[5:], _make(_f))
