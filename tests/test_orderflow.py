"""Order Flow: стакан, сторона агрессора, сборщик (переподключение, ресинхронизация, дубли, восстановление сделок),
хранилище, архив, защита диска, метрики, причинность, исследовательские функции. Без сети."""
import contextlib
import inspect
import math
import os
import shutil
import tempfile
import unittest
from pathlib import Path

import asyncio
import gzip
import json
from collections import namedtuple

import numpy as np
import pandas as pd

from market_data import source_policy as sp
from market_data.ws import ConnectionClosed
from orderflow import archive, collector as C, metrics as M, research as R
from orderflow.book import Book
from orderflow.store import FlowDB, RawWriter, iter_raw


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


def du(U, u, b=(), a=()):
    return {"e": "depthUpdate", "E": 1, "s": "btcusd", "U": U, "u": u,
            "b": [[str(p), str(q)] for p, q in b], "a": [[str(p), str(q)] for p, q in a]}


# ── стакан ──
def case_book_sequence_rules():
    bk = Book("BTCUSD")
    assert bk.apply(du(100, 100, b=[(99, 1), (98, 2)], a=[(101, 1), (102, 3)])) == "snapshot"
    assert bk.apply(du(90, 105, b=[(99, 5)])) == "applied"             # перекрытие со снимком (U < u_snap ≤ u)
    assert bk.apply(du(105, 110, b=[(98, 0)], a=[(101, 2)])) == "applied"   # U == предыдущий u
    assert bk.apply(du(100, 108)) == "stale"
    assert bk.bids == {99: 5} and bk.asks == {101: 2, 102: 3}
    assert bk.apply(du(111, 120)) == "gap" and not bk.synced
    assert bk.apply(du(120, 121)) == "ignored"
    bk.reset()
    assert bk.apply(du(500, 500, b=[(97, 1)], a=[(103, 1)])) == "snapshot" and bk.bids == {97: 1}
    assert bk.apply({"U": "x"}) == "invalid" and bk.apply(du(600, 599)) == "invalid"


def case_book_zero_price_removal_is_not_a_gap():
    """Живой поток 2026-12-10: уровень ["0.00000","0"] отбрасывал всё сообщение → ложный разрыв и ресинхронизация."""
    bk = Book("BTCUSD")
    bk.apply(du(1, 1, b=[(99, 1)], a=[(101, 1)]))
    assert bk.apply(du(1, 2, a=[(0, 0), (101, 3)])) == "applied" and bk.asks == {101: 3}
    assert bk.apply(du(2, 3, a=[(0, 5)])) == "invalid"


def case_book_features():
    bk = Book("BTCUSD")
    bk.apply(du(1, 1, b=[(100, 1), (99.95, 2), (99.5, 50), (90, 9)], a=[(100.1, 1), (100.2, 1)]))
    f = bk.features()
    assert f["bid"] == 100 and f["ask"] == 100.1
    assert f["bid_d10"] == 3 and f["bid_d100"] == 53                    # 90 — за пределами ±1 %
    assert f["wall_bid_p"] == 99.5 and f["n_bid_band"] == 3
    bk.synced = False
    assert bk.features() is None


def case_aggressor_semantics():
    assert C.aggressor_ws(True) == "sell" and C.aggressor_ws(False) == "buy" and C.aggressor_ws(None) is None
    assert C.aggressor_rest("buy") == "buy" and C.aggressor_rest("sell") == "sell" and C.aggressor_rest("x") is None


# ── хранилище ──
def case_raw_multimember_and_truncated(tmp_path):
    w = RawWriter(tmp_path)
    t = 1_800_000_000 * 10**9
    for k in range(3):
        w.add({"r": k})
        w.flush(t)
    p = w.path_for(t)
    assert [x["r"] for x in iter_raw(p)] == [0, 1, 2]
    data = p.read_bytes()
    p.write_bytes(data + gzip.compress(b'{"r": 3}\n{"r": 4}\n')[:-6])   # оборванный хвост
    assert [x["r"] for x in iter_raw(p)][:3] == [0, 1, 2]


def case_trades_dedupe(tmp_path):
    db = FlowDB(tmp_path / "f.db")
    row = ("BTCUSD", 1, 100.0, 0.1, "buy", 1, 1, "ws")
    assert db.add_trades([row, row]) == 1
    assert db.add_trades([row, ("BTCUSD", 2, 100.0, 0.1, "sell", 2, 2, "rest")]) == 1
    assert db.last_tid("BTCUSD") == 2


def case_archive_roundtrip(tmp_path):
    db = FlowDB(tmp_path / "flow.db")
    day0 = 1_800_000_000 // 86400 * 86400
    f = {"bid": 1.0, "ask": 2.0, "bid_qty": 1.0, "ask_qty": 1.0, "last_u": 1794984120302814}
    for t in (day0 + 5, day0 + 6, day0 + 3 * 86400):
        db.add_book("BTCUSD", t, f)
    db.commit()
    done = archive.archive_due(db.con, tmp_path, now_s=day0 + 3 * 86400 + 10)
    assert len(done) == 1
    assert db.con.execute("select count(*) from book_1s").fetchone()[0] == 1
    rows = archive.load_book(db.con, tmp_path, "BTCUSD", day0, day0 + 4 * 86400)
    assert [r["t_s"] for r in rows] == [day0 + 5, day0 + 6, day0 + 3 * 86400]
    assert rows[0]["last_u"] == 1794984120302814 and rows[0]["synced"] == 1


# ── сборщик ──
class FakeConn:
    def __init__(self, msgs):
        self.msgs = list(msgs)
        self.sent = []

    async def send_str(self, s):
        self.sent.append(s)

    async def receive_text(self, timeout):
        if not self.msgs:
            raise ConnectionClosed("конец сценария")
        return json.dumps(self.msgs.pop(0))

    async def close(self):
        pass


class FakeRest:
    def __init__(self, pages):
        self.pages, self.calls = list(pages), []

    async def get_json(self, path, params, ttl=0):
        self.calls.append((path, dict(params)))
        return (self.pages.pop(0) if self.pages else []), 0.0


def tr(t, m, s="btcusd", p="100", q="0.5"):
    return {"E": 10**18, "s": s, "t": t, "p": p, "q": q, "m": m}


def run_sessions(col, n):
    async def go():
        with sp.owner_scope(1):
            await col.stream.run(max_sessions=n)
            if col._backfill_task:
                await col._backfill_task
    asyncio.run(go())


def case_policy_denies_outside_owner_scope(tmp_path, owner):
    async def connect(url):
        raise AssertionError("подключение без личного режима недопустимо")
    col = C.Collector(tmp_path, ("BTCUSD",), connect=connect)
    with raises(sp.PolicyDenied):
        asyncio.run(col.stream.run(max_sessions=1))
    col.db.close()


def case_collector_resync_duplicates_and_backfill(tmp_path, owner):
    s1 = [{"id": "1", "status": 200}, du(100, 100, b=[(99, 1)], a=[(101, 1)]), tr(10, True), tr(11, False),
          tr(11, False), {"u": 5, "E": 1, "s": "btcusd", "b": "99", "B": "1", "a": "101", "A": "1"},
          du(100, 103, b=[(99, 2)]), du(200, 210)]                  # разрыв последовательности → ресинхронизация
    s2 = [du(300, 300, b=[(98, 1)], a=[(102, 1)]), tr(15, False)]
    conns = [FakeConn(s1), FakeConn(s2)]

    async def connect(url):
        assert url.endswith("?snapshot=-1")
        return conns.pop(0)

    async def nosleep(_):
        return None
    rest = FakeRest([[{"tid": 12, "price": "100", "amount": "1", "timestampms": 5, "type": "sell"},
                      {"tid": 13, "price": "100", "amount": "1", "timestampms": 6, "type": "buy", "broken": True},
                      {"tid": 11, "price": "100", "amount": "1", "timestampms": 4, "type": "buy"}]])
    col = C.Collector(tmp_path, ("BTCUSD",), connect=connect, rest=rest, sleep=nosleep)
    run_sessions(col, 2)
    col.tick(1_800_000_000)
    con = col.db.con
    trades = con.execute("select tid, aggressor, src from trades order by tid").fetchall()
    assert trades == [(10, "sell", "ws"), (11, "buy", "ws"), (12, "sell", "rest"), (15, "buy", "ws")]
    assert col.counters["trades_dup"] == 1 and col.counters["resyncs"] == 1
    assert rest.calls[0][1]["since_tid"] == 11
    gaps = con.execute("select stream, reason, status from gaps order by id").fetchall()
    assert ("book", "sequence", "unrecoverable") in gaps
    assert ("trade", "disconnect", "recovered") in gaps
    assert col.books["BTCUSD"].bids == {98: 1}
    row = con.execute("select synced, bid, bt_bid from book_1s").fetchone()
    assert row == (0, None, None)                                    # после финального разрыва — не синхронизирован
    assert any("raw" in str(p) for p in tmp_path.rglob("*.jsonl.gz"))


def case_collector_restart_resumes_last_tid(tmp_path, owner):
    db = FlowDB(tmp_path / "flow.db")
    db.add_trades([("BTCUSD", 77, 1.0, 1.0, "buy", 1, 1, "ws")])
    db.close()
    async def connect(url):
        return FakeConn([du(1, 1, b=[(99, 1)], a=[(101, 1)])])
    rest = FakeRest([[{"tid": 78, "price": "1", "amount": "1", "timestampms": 9, "type": "sell"}]])
    col = C.Collector(tmp_path, ("BTCUSD",), connect=connect, rest=rest)
    assert col.last_tid["BTCUSD"] == 77 and ("BTCUSD", "trade") in col.open_gaps
    run_sessions(col, 1)
    assert rest.calls[0][1]["since_tid"] == 77
    gaps = col.db.con.execute("select stream, reason, status from gaps order by id").fetchall()
    assert ("trade", "restart", "recovered") in gaps and ("book", "restart", "unrecoverable") in gaps
    col.db.close()


def case_backfill_by_timestamp_without_prior_trades(tmp_path, owner):
    conns = [FakeConn([du(1, 1, b=[(99, 1)], a=[(101, 1)])]), FakeConn([du(5, 5, b=[(99, 1)], a=[(101, 1)])])]

    async def connect(url):
        return conns.pop(0)

    async def nosleep(_):
        return None
    rest = FakeRest([[{"tid": 5, "price": "1", "amount": "1", "timestampms": 9, "type": "buy"}]])
    col = C.Collector(tmp_path, ("BTCUSD",), connect=connect, rest=rest, sleep=nosleep)
    run_sessions(col, 2)
    assert "timestamp" in rest.calls[0][1] and "since_tid" not in rest.calls[0][1]
    assert col.db.con.execute("select tid, src from trades").fetchall() == [(5, "rest")]
    col.db.close()


def case_disk_guard(tmp_path, monkeypatch):
    col = C.Collector(tmp_path, ("BTCUSD",))
    U = namedtuple("U", "total used free")
    monkeypatch.setattr(C.shutil, "disk_usage", lambda p: U(0, 0, 10e9))
    col.check_disk()
    assert col.raw.paused and col.fatal is None and ("BTCUSD", "raw") in col.open_gaps
    monkeypatch.setattr(C.shutil, "disk_usage", lambda p: U(0, 0, 50e9))
    col.check_disk()
    assert not col.raw.paused
    monkeypatch.setattr(C.shutil, "disk_usage", lambda p: U(0, 0, 1e9))
    col.check_disk()
    assert col.fatal
    col.db.close()


def case_depth_speed_option(tmp_path):
    col = C.Collector(tmp_path, ("BTCUSD",), depth_speed="100ms")
    assert "btcusd@depth@100ms" in col.stream.subscribe
    col.db.close()
    with raises(ValueError):
        C.Collector(tmp_path, ("BTCUSD",), depth_speed="10ms")


# ── метрики ──
def case_trade_bars_formulas():
    tr_ = M.trades_frame([(0.5, 100, 1, "buy"), (0.7, 102, 3, "sell"), (2.2, 101, 2, "buy")])
    b = M.trade_bars(tr_, 1, 0, 3)
    assert list(b["delta"]) == [-2, 0, 2] and list(b["cvd"]) == [-2, -2, 0]
    assert b.loc[0, "vwap"] == approx((100 + 306) / 4) and np.isnan(b.loc[1, "vwap"])
    assert b.loc[0, "bs_ratio"] == approx(1 / 3) and b.loc[1, "n"] == 0


def book_rows(n, t0=0, bid=100.0, ask=100.1, bq=1.0, aq=1.0):
    return [{"t_s": t0 + i, "synced": 1, "bid": bid, "ask": ask, "bid_qty": bq, "ask_qty": aq,
             "bt_bid": None, "bt_ask": None, "bt_bid_qty": None, "bt_ask_qty": None,
             "bid_d10": 2.0, "ask_d10": 1.0, "bid_d50": 2.0, "ask_d50": 1.0, "bid_d100": 10.0, "ask_d100": 10.0,
             "n_bid_band": 10, "n_ask_band": 10, "wall_bid_p": 99.0, "wall_bid_q": 1.0, "wall_ask_p": 101.0,
             "wall_ask_q": 1.0} for i in range(n)]


def case_book_metrics_and_ofi():
    rows = book_rows(3)
    rows[1].update(bid=100.05, bid_qty=2.0)       # лучшая цена покупки выросла: OFI = +2
    rows[2].update(ask=100.08, ask_qty=4.0, bid=100.05, bid_qty=2.0)   # продавец улучшил цену: OFI = −4
    bk = M.book_frame(rows)
    assert np.isnan(bk["ofi"].iloc[0]) and bk["ofi"].iloc[1] == 2.0 and bk["ofi"].iloc[2] == -4.0
    assert bk["microprice"].iloc[0] == approx(100.05)
    assert bk["obi_d10"].iloc[0] == approx(1 / 3)
    assert bk["spread_bps"].iloc[0] == approx(0.1 / 100.05 * 1e4)


def case_wall_requires_persistence():
    rows = book_rows(70)
    for r in rows[5:]:
        r.update(wall_bid_q=20.0)                # 20 ≥ 10 × (10 / 10)
    bk = M.book_frame(rows)
    assert not bk["wall_bid"].iloc[30] and bk["wall_bid"].iloc[64]


def case_missing_book_is_nan():
    bk = M.book_frame(book_rows(10))
    b = M.book_bars(bk, 60, 0, 120)
    assert b.loc[0, "coverage"] == approx(10 / 60) and np.isnan(b.loc[0, "spread_bps"])


def synthetic(n=4000, seed=1):
    rng = np.random.default_rng(seed)
    t = np.sort(rng.uniform(0, n, n))
    p = 100 * np.exp(np.cumsum(rng.normal(0, 1e-4, n)))
    tr_ = M.trades_frame(zip(t, p, rng.exponential(1, n), np.where(rng.random(n) < 0.5, "buy", "sell")))
    rows = book_rows(n)
    mid = np.interp(np.arange(n), t, p)
    for i, r in enumerate(rows):
        r.update(bid=mid[i] - 0.05, ask=mid[i] + 0.05, bid_qty=float(rng.exponential(1)) + 0.1,
                 ask_qty=float(rng.exponential(1)) + 0.1)
    return tr_, M.book_frame(rows)


def case_no_lookahead_truncation():
    tr_, bk = synthetic()
    assert R.causality_check(tr_, bk, "1m", 0, 4000)
    assert R.causality_check(tr_, bk, "1s", 0, 1500, cuts=3)


def case_features_flags_present():
    tr_, bk = synthetic()
    f = M.features(tr_, bk, "1m", 0, 4000)
    for c in ("absorb_sell", "absorb_buy", "sweep_high", "sweep_low", "ofi", "obi_d50", "large_n", "cvd"):
        assert c in f


def case_regime_labels():
    up = pd.Series(np.linspace(100, 200, 300))
    r = M.regime(up)
    assert r.iloc[:23].eq("unknown").all() and r.iloc[-1] == "trend_up"


# ── исследования ──
def case_long_returns_use_future_ask_and_fee():
    bk = M.book_frame(book_rows(200, bid=100.0, ask=100.1))
    f = pd.DataFrame(index=pd.Index([0, 60], name="t"))
    r = R.long_returns(bk, f, 60, horizons=(1,))
    assert r["r1"].iloc[0] == approx(100.0 * (1 - R.TAKER_FEE) / (100.1 * (1 + R.TAKER_FEE)) - 1)
    assert r["r1"].iloc[0] < -0.005


def case_split_and_event_study():
    df = pd.DataFrame({"x": range(1000)})
    a, b = R.chrono_split(df, 0.6, embargo=50)
    assert a.index.max() < b.index.min() - 49
    ret = pd.Series(np.r_[np.full(10, 0.01), np.zeros(990)])
    mask = pd.Series(np.r_[np.ones(10, bool), np.zeros(990, bool)])
    es = R.event_study(ret, mask)
    assert es["n"] == 10 and es["placebo_pctl"] == 100.0 and es["status"] == "descriptive"
    assert R.event_study(ret, pd.Series(False, index=ret.index))["status"] == "insufficient"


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
