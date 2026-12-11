"""Постоянный сборщик публичных рыночных данных Gemini (BTCUSD, ETHUSD, SOLUSD) — личный режим владельца.

Потоки одного соединения `wss://ws.gemini.com?snapshot=-1`: `{s}@trade`, `{s}@bookTicker`, `{s}@depth`
(1 с; `@depth@100ms` предусмотрен параметром `depth_speed`, по умолчанию выключен).

Надёжность:
- переподключение, backoff, контроль тишины — существующий `market_data.ws.ManagedStream` (Source Policy
  `collect` проверяется перед каждым подключением);
- стакан: снимок при подключении → изменения с проверкой U/u (`orderflow.book`); разрыв последовательности →
  принудительное переподключение ради нового снимка; интервал без стакана записывается в `gaps`
  как невосстановимый (истории стакана у Gemini нет);
- сделки: дедупликация по (symbol, tid); после разрыва — восстановление через REST `/v1/trades?since_tid`
  (до 7 дней по документации; замер 2026-12-10: since_tid отдаёт САМЫЕ РАННИЕ 500 сделок после tid, поэтому
  постраничный проход вперёд непрерывен; id сделок REST и WS — одно пространство), исход — в `gaps`
  (recovered / recovered_unverified / unrecovered);
- сторона агрессора: WS `m` = «Is buyer the maker» → m=true — агрессор продавец (`sell`), m=false — покупатель;
  REST `type`: «buy means that an ask was removed… by an incoming buy order» → type=buy — агрессор покупатель;
- запись пакетами раз в секунду; защита диска — пауза сырой записи при нехватке места, остановка при критической
  нехватке; данные НЕ удаляются.
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import statistics
import time
from collections import deque
from pathlib import Path

from market_data.adapters.gemini import SYMBOLS as GEMINI_SYMBOLS, WS_URL
from market_data.ws import ConnectionClosed, ManagedStream, aiohttp_connect
from orderflow.archive import archive_due
from orderflow.book import Book
from orderflow.store import FlowDB, RawWriter, now_ns

DEFAULT_SYMBOLS = ("BTCUSD", "ETHUSD", "SOLUSD")
MIN_FREE_RAW_GB = float(os.environ.get("ORDERFLOW_MIN_FREE_RAW_GB", "20"))   # ниже — пауза сырой записи
MIN_FREE_ALL_GB = float(os.environ.get("ORDERFLOW_MIN_FREE_ALL_GB", "5"))    # ниже — остановка сборщика
RAW_CAP_GB = float(os.environ.get("ORDERFLOW_RAW_CAP_GB", "30"))             # потолок сырых данных
BACKFILL_MAX_PAGES = 40                                                       # 40 × 500 сделок на символ


def aggressor_ws(m) -> str | None:
    if m is True:
        return "sell"
    if m is False:
        return "buy"
    return None


def aggressor_rest(t) -> str | None:
    return t if t in ("buy", "sell") else None


def dir_size(p: Path) -> int:
    return sum(f.stat().st_size for f in p.rglob("*") if f.is_file()) if p.exists() else 0


class _ResyncConn:
    """Обёртка соединения: позволяет сборщику потребовать переподключение (новый снимок стакана)."""

    def __init__(self, inner, owner: "Collector"):
        self.inner, self.owner = inner, owner

    async def send_str(self, s: str) -> None:
        await self.inner.send_str(s)

    async def receive_text(self, timeout: float):
        if self.owner.resync_requested:
            self.owner.resync_requested = False
            raise ConnectionClosed("ресинхронизация стакана")
        return await self.inner.receive_text(timeout)

    async def close(self) -> None:
        await self.inner.close()


class Collector:
    def __init__(self, root: Path, symbols=DEFAULT_SYMBOLS, *, connect=aiohttp_connect, rest=None,
                 depth_speed: str = "1s", sleep=None, stale_after: float = 30.0):
        if depth_speed not in ("1s", "100ms"):
            raise ValueError("depth_speed: 1s | 100ms")
        self.root = root
        self._inner_connect = connect
        self.symbols = [s.upper() for s in symbols]
        self.native = {GEMINI_SYMBOLS[s]: s for s in self.symbols}
        self.db = FlowDB(root / "flow.db")
        self.raw = RawWriter(root / "raw")
        self.rest = rest                          # объект с async get_json(path, params, ttl=0) (транспорт Gemini)
        self.books = {s: Book(s) for s in self.symbols}
        self.bt: dict[str, tuple] = {}
        self.bt_u: dict[str, int] = {}
        self.trade_rows: list[tuple] = []
        self.last_tid = {s: self.db.last_tid(s) for s in self.symbols}
        self.conn_seq = 0
        self.resync_requested = False
        self.down_since: int | None = None
        self.down_tid: dict[str, int | None] = {}
        self.open_gaps: dict[tuple[str, str], int] = {}
        self.lat = {"trade": deque(maxlen=2000), "depth": deque(maxlen=2000), "bookTicker": deque(maxlen=2000)}
        self.last_msg = {}
        self.counters = {"trades_ws": 0, "trades_rest": 0, "trades_dup": 0, "bad_trades": 0, "bt": 0,
                         "unknown": 0, "resyncs": 0, "backfills": 0, "book_rows": 0}
        self.fatal: str | None = None
        self.started_ns = now_ns()
        self.raw_size = dir_size(root / "raw")
        suffix = "@depth" if depth_speed == "1s" else "@depth@100ms"
        subs = [f"{g}@{k}" for g in self.native for k in ("trade", "bookTicker")] + [g + suffix for g in self.native]
        kw = {"sleep": sleep} if sleep else {}
        self.stream = ManagedStream("gemini:spot", WS_URL + "?snapshot=-1", subs, self.on_message, ping=None,
                                    ping_interval=3600, stale_after=stale_after, connect=self._connect,
                                    on_state=self._on_state, **kw)
        self._tasks: list[asyncio.Task] = []
        self._backfill_task: asyncio.Task | None = None
        if any(v is not None for v in self.last_tid.values()):
            # перезапуск процесса: всё между прошлой остановкой и первым подключением — пропуск;
            # сделки восстанавливаются через REST при первом подключении, стакан — нет
            last = self.db.con.execute("select max(t_s) from book_1s").fetchone()[0]
            t_last = max(int((last + 1) * 1e9) if last else 0,
                         self.db.con.execute("select coalesce(max(rcv_ns), 0) from trades").fetchone()[0])
            self.down_since, self.down_tid = t_last or self.started_ns, dict(self.last_tid)
            for s in self.symbols:
                self._gap(s, "book", "restart", self.down_since)
                self._gap(s, "trade", "restart", self.down_since)

    # ── соединение ──
    async def _connect(self, url: str):
        return _ResyncConn(await self._inner_connect(url), self)

    def _gap(self, symbol: str, stream: str, reason: str, t: int) -> None:
        if (symbol, stream) not in self.open_gaps:
            self.open_gaps[(symbol, stream)] = self.db.open_gap(symbol, stream, t, reason)

    def _end_gap(self, symbol: str, stream: str, t: int, status: str, detail: str = "") -> None:
        gid = self.open_gaps.pop((symbol, stream), None)
        if gid is not None:
            self.db.close_gap(gid, t, status, detail)

    def _on_state(self, state: str, info: dict) -> None:
        t = now_ns()
        self.raw.add({"r": t, "c": self.conn_seq, "ev": {"state": state, **{k: str(v) for k, v in info.items()}}})
        self.db.event(state, {k: str(v) for k, v in info.items()})
        if state == "connected":
            self.conn_seq += 1
            for b in self.books.values():
                b.reset()
            if self.down_since is not None and self.rest is not None:
                self._backfill_task = asyncio.ensure_future(self.backfill(dict(self.down_tid), self.down_since))
            self.down_since = None
        elif state in ("disconnected", "connect_failed"):
            if self.down_since is None:
                self.down_since = t
                self.down_tid = dict(self.last_tid)
                for s in self.symbols:
                    self._gap(s, "book", "disconnect", t)
                    self._gap(s, "trade", "disconnect", t)
            for b in self.books.values():
                b.synced = False
            self.bt.clear()                       # лучшие цены до разрыва не выдаются за текущие

    # ── сообщения ──
    def on_message(self, msg: dict, rcv: float) -> None:
        r = int(rcv * 1e9)
        self.raw.add({"r": r, "c": self.conn_seq, "m": msg})
        sym = self.native.get(str(msg.get("s", "")).lower())
        if sym is None:
            self.counters["unknown"] += 1
            return
        e_ns = msg.get("E")
        kind = ("depth" if msg.get("e") == "depthUpdate" else "trade" if "m" in msg and "t" in msg
                else "bookTicker" if "u" in msg and "b" in msg else None)
        if kind is None:
            self.counters["unknown"] += 1
            return
        self.last_msg[(sym, kind)] = r
        if isinstance(e_ns, int) and e_ns > 0:
            self.lat[kind].append((r - e_ns) / 1e6)
        if kind == "depth":
            res = self.books[sym].apply(msg)
            if res == "snapshot":
                self._end_gap(sym, "book", r, "unrecoverable", "история стакана у Gemini недоступна")
            elif res == "gap":
                self._gap(sym, "book", "sequence", r)
                self.counters["resyncs"] += 1
                self.resync_requested = True
        elif kind == "trade":
            side = aggressor_ws(msg.get("m"))
            try:
                tid, p, q = int(msg["t"]), float(msg["p"]), float(msg["q"])
            except (KeyError, TypeError, ValueError):
                side = None
            if side is None or p <= 0 or q <= 0:
                self.counters["bad_trades"] += 1
                return
            if self.last_tid[sym] is not None and tid <= self.last_tid[sym]:
                self.counters["trades_dup"] += 1          # повтор/старый id — запись всё равно идемпотентна
            else:
                self.last_tid[sym] = tid
            self.counters["trades_ws"] += 1
            self.trade_rows.append((sym, tid, p, q, side, e_ns if isinstance(e_ns, int) else None, r, "ws"))
            if (sym, "trade") in self.open_gaps and self.rest is None:
                self._end_gap(sym, "trade", r, "unrecovered", "REST-восстановление недоступно")
        else:
            try:
                u = int(msg["u"])
                vals = (float(msg["b"]), float(msg["B"]), float(msg["a"]), float(msg["A"]))
            except (KeyError, TypeError, ValueError):
                self.counters["unknown"] += 1
                return
            if u >= self.bt_u.get(sym, -1):
                self.bt_u[sym] = u
                self.bt[sym] = (*vals, r)
                self.counters["bt"] += 1

    # ── восстановление сделок ──
    async def backfill(self, since: dict[str, int | None], down_ns: int | None = None) -> None:
        """Сделки после последнего известного tid (или, если сделок ещё не было, после момента разрыва)."""
        for sym in self.symbols:
            tid0 = since.get(sym)
            if tid0 is None and down_ns is None:
                self._end_gap(sym, "trade", now_ns(), "unrecovered", "нет точки отсчёта")
                continue
            g = [k for k, v in self.native.items() if v == sym][0]
            cursor, got, status, detail = tid0, 0, "recovered", ""
            tid0 = tid0 if tid0 is not None else -1
            try:
                for page in range(BACKFILL_MAX_PAGES):
                    q = ({"since_tid": cursor} if cursor is not None else {"timestamp": int(down_ns // 1_000_000)})
                    body, _ = await self.rest.get_json(f"/v1/trades/{g}", {**q, "limit_trades": 500}, ttl=0)
                    rows = []
                    for x in body or []:
                        side = aggressor_rest(x.get("type"))
                        try:
                            tid, p, q, ms = int(x["tid"]), float(x["price"]), float(x["amount"]), int(x["timestampms"])
                        except (KeyError, TypeError, ValueError):
                            continue
                        if side and tid > tid0 and not x.get("broken"):
                            rows.append((sym, tid, p, q, side, ms * 1_000_000, now_ns(), "rest"))
                    got += self.db.add_trades(rows)
                    if len(body or []) < 500:
                        break
                    cursor = max(r[1] for r in rows) if rows else cursor
                    await asyncio.sleep(1.1)              # ≤ 1 запроса/с (рекомендация Gemini)
                else:
                    status, detail = "recovered_unverified", f"достигнут предел {BACKFILL_MAX_PAGES} страниц"
            except Exception as exc:  # noqa: BLE001
                status, detail = "unrecovered", f"{type(exc).__name__}: {str(exc)[:150]}"
            self.counters["trades_rest"] += got
            self.counters["backfills"] += 1
            self._end_gap(sym, "trade", now_ns(), status, detail or f"восстановлено {got}")
            self.db.commit()

    # ── посекундная запись ──
    def tick(self, t_s: int) -> None:
        r = now_ns()
        for s in self.symbols:
            f = self.books[s].features()
            bt = self.bt.get(s)
            if bt is not None:
                f = dict(f or {})
                f.update(bt_bid=bt[0], bt_bid_qty=bt[1], bt_ask=bt[2], bt_ask_qty=bt[3], bt_age_ms=(r - bt[4]) / 1e6)
            self.db.add_book(s, t_s, f)
            self.counters["book_rows"] += 1
        if self.trade_rows:
            self.db.add_trades(self.trade_rows)
            self.trade_rows = []
        self.db.commit()
        before = self.raw.bytes_written
        self.raw.flush(r)
        self.raw_size += self.raw.bytes_written - before

    def check_disk(self) -> None:
        free_gb = shutil.disk_usage(self.root).free / 1e9
        raw_gb = self.raw_size / 1e9
        want_pause = free_gb < MIN_FREE_RAW_GB or raw_gb > RAW_CAP_GB
        if want_pause and not self.raw.paused:
            self.raw.flush()
            self.raw.paused = True
            self.db.event("raw_paused", {"free_gb": round(free_gb, 1), "raw_gb": round(raw_gb, 2)})
            for s in self.symbols:
                self._gap(s, "raw", "disk_guard", now_ns())
        elif not want_pause and self.raw.paused:
            self.raw.paused = False
            self.db.event("raw_resumed", {"free_gb": round(free_gb, 1)})
            for s in self.symbols:
                self._end_gap(s, "raw", now_ns(), "unrecoverable", "сырые сообщения не записывались")
        if free_gb < MIN_FREE_ALL_GB:
            self.fatal = f"свободно {free_gb:.1f} ГБ < {MIN_FREE_ALL_GB} ГБ — сборщик остановлен"

    def status(self) -> dict:
        def pct(d, q):
            v = sorted(d)
            return round(v[min(len(v) - 1, int(q * len(v)))], 1) if v else None
        t = now_ns()
        return {"generated_ns": t, "uptime_s": round((t - self.started_ns) / 1e9), "conn_seq": self.conn_seq,
                "connected": self.stream.connected, "stream": self.stream.stats.snapshot(),
                "counters": self.counters, "books": {s: {"synced": b.synced, **b.counters, "levels":
                                                         len(b.bids) + len(b.asks)} for s, b in self.books.items()},
                "latency_ms": {k: {"p50": pct(v, 0.5), "p99": pct(v, 0.99),
                                   "median": round(statistics.median(v), 1) if v else None}
                               for k, v in self.lat.items()},
                "age_s": {f"{s}:{k}": round((t - v) / 1e9, 1) for (s, k), v in self.last_msg.items()},
                "open_gaps": [f"{s}:{k}" for (s, k) in self.open_gaps],
                "raw": {"paused": self.raw.paused, "lines": self.raw.lines_written,
                        "bytes": self.raw.bytes_written, "dir_gb": round(self.raw_size / 1e9, 3)},
                "disk_free_gb": round(shutil.disk_usage(self.root).free / 1e9, 1), "fatal": self.fatal}

    async def _ticker(self, status_every: int = 10, disk_every: int = 60) -> None:
        n = 0
        while self.fatal is None:
            now = time.time()
            await asyncio.sleep(max(0.0, 1.0 - (now - int(now))))
            self.tick(int(time.time()))
            n += 1
            if n % disk_every == 1:
                self.check_disk()
            if n % 3600 == 30:
                try:
                    done = archive_due(self.db.con, self.root)
                    if done:
                        self.db.event("archived", {"files": done})
                except Exception as exc:  # noqa: BLE001 — архивирование не должно останавливать сбор
                    self.db.event("archive_error", f"{type(exc).__name__}: {str(exc)[:150]}")
            if n % status_every == 0:
                p = self.root / "status.json"
                tmp = p.with_suffix(".tmp")
                tmp.write_text(json.dumps(self.status(), ensure_ascii=False, indent=1), encoding="utf-8")
                tmp.replace(p)

    async def run(self, duration_s: float | None = None) -> str | None:
        self.db.event("start", {"symbols": self.symbols})
        self._tasks = [self.stream.start(), asyncio.ensure_future(self._ticker())]
        t0 = time.time()
        try:
            while self.fatal is None and (duration_s is None or time.time() - t0 < duration_s):
                if self._tasks[0].done() and self._tasks[0].exception() is not None:
                    self.fatal = f"поток остановлен: {self._tasks[0].exception()}"
                    break
                await asyncio.sleep(0.5)
        finally:
            await self.stream.stop()
            for t in self._tasks[1:] + ([self._backfill_task] if self._backfill_task else []):
                t.cancel()
            self.tick(int(time.time()))
            self.db.event("stop", {"fatal": self.fatal})
            self.db.close()
        return self.fatal
