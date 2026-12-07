"""Событийный портфельный движок (Phase 05).

Время течёт по событиям двух видов (по каждому инструменту отдельно):
- `close` — свеча стала известна (open_time + шаг + data_delay_ms): обновляется последняя известная цена,
  счётчик баров позиций, выход по времени; стратегии получают окно истории ДО этого бара включительно;
- `open` — начало бара: исполняются заявки, срок которых наступил (задержка), затем внутри бара
  проверяются стоп и тейк (оба задеты → стоп; гэп через стоп → по открытию).
В одной метке времени сначала обрабатываются все `close` (решения), затем Risk Engine распределяет капитал между
всеми намерениями этой метки (конкуренция стратегий — детерминированный порядок), затем `open` (исполнение).

Защита от заглядывания вперёд:
1. стратегия получает `HistoryView` — срез ряда только до последнего ИЗВЕСТНОГО бара (только чтение);
2. размер заявки и ликвидность считаются по последнему известному бару, а не по бару исполнения;
3. стратегии с заранее посчитанными признаками (адаптер Strategy Lab) проходят аудит причинности:
   признак на баре i, посчитанный по полному ряду, совпадает с признаком по ряду, обрезанному на баре i.

Остановка и восстановление: каждые `checkpoint_every` шагов состояние пишется в JSON (атомарно); прогон
с контрольной точки даёт тот же результат, что и непрерывный (проверяется тестом). Отмена — через `cancel()`.
"""
from __future__ import annotations

import hashlib
import json
import os
import tempfile
from collections import Counter
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Callable

import numpy as np

from backtest_engine.data import HistoryView, Instrument, Series
from backtest_engine.execution import EPS, ExecutionConfig, Fill, Reject, limit_sell_fill, market_fill
from backtest_engine.portfolio import Portfolio
from backtest_engine.risk import RiskConfig, RiskManager, RiskState


class Cancelled(Exception):
    def __init__(self, cursor: int):
        super().__init__(f"прогон отменён на шаге {cursor}")
        self.cursor = cursor


@dataclass
class Intent:
    symbol: str
    side: str = "buy"                 # buy — вход (long), sell — выход стратегии из своей позиции
    stop: float | None = None
    take: float | None = None
    max_bars: int | None = None
    score: float = 0.0                # приоритет при конкуренции за капитал (больше — раньше)


@dataclass
class Order:
    oid: int
    kind: str                         # entry | exit
    strategy: str
    symbol: str
    created: int
    due: int
    notional: float = 0.0
    stop: float | None = None
    take: float | None = None
    max_bars: int | None = None
    pid: str | None = None
    reason: str = ""


@dataclass(frozen=True)
class EngineConfig:
    data_delay_ms: int = 0            # задержка публикации свечи после закрытия
    close_at_end: bool = True         # закрыть остатки по последней цене с издержками (в отчёте отдельно)
    checkpoint_every: int = 0         # 0 — без контрольных точек
    max_events: int = 20_000_000      # предохранитель ресурсов


class Context:
    """То, что видит стратегия в момент решения. Только прошлое и своё состояние."""

    def __init__(self, engine: "Engine", t: int, symbol: str, strategy: str):
        self._e, self.t, self.symbol, self.strategy = engine, t, symbol, strategy

    def view(self, symbol: str | None = None) -> HistoryView | None:
        sym = symbol or self.symbol
        i = self._e._known.get(sym, -1)
        if i < 0:
            return None
        return HistoryView(self._e.series[sym], i)

    def index(self, symbol: str | None = None) -> int:
        return self._e._known.get(symbol or self.symbol, -1)

    def position(self) -> dict | None:
        p = self._e.pf.holding(self.strategy, self.symbol)
        return None if p is None else {"qty": p.qty, "entry_price": p.entry_price, "bars_held": p.bars_held,
                                       "stop": p.stop, "take": p.take}

    @property
    def equity(self) -> float:
        return self._e.pf.equity()


class Engine:
    def __init__(self, series: list[Series], strategies: list, *, instruments: dict[str, Instrument] | None = None,
                 execution: ExecutionConfig | None = None, risk: RiskConfig | None = None,
                 config: EngineConfig | None = None, checkpoint_path: str | Path | None = None,
                 on_progress: Callable[[int, int], None] | None = None, audit: bool = True):
        if not series:
            raise ValueError("нет данных")
        tfs = {s.tf for s in series}
        if len(tfs) != 1:
            raise ValueError("все ряды должны иметь один таймфрейм")
        names = [s.name for s in strategies]
        if len(set(names)) != len(names):
            raise ValueError("имена стратегий должны быть уникальны")
        self.series = {s.symbol: s for s in series}
        if len(self.series) != len(series):
            raise ValueError("инструменты повторяются")
        self.labels = sorted({s.label for s in series})
        self.strategies = list(strategies)
        self.instruments = {sym: (instruments or {}).get(sym) or Instrument.auto(sym, float(s.open[0]))
                            for sym, s in self.series.items()}
        quotes = {i.quote for i in self.instruments.values()}
        if len(quotes) != 1:
            raise ValueError(f"валюты котировки не смешиваются (USD ≠ USDT ≠ USDC): {sorted(quotes)}")
        self.ex = execution or ExecutionConfig()
        self.rcfg = risk or RiskConfig()
        self.cfg = config or EngineConfig()
        self.checkpoint_path = Path(checkpoint_path) if checkpoint_path else None
        self.on_progress = on_progress
        self._cancel = False
        self.step = next(iter(self.series.values())).step
        self.events = self._build_events()
        if len(self.events) > self.cfg.max_events:
            raise ValueError(f"слишком много событий ({len(self.events)}) — уменьшите период или число инструментов")
        self._reset()
        self.audit = {}
        for s in self.strategies:
            prep = getattr(s, "prepare", None)
            if prep:
                prep(self.series)
            aud = getattr(s, "causality_audit", None)
            if aud and audit:
                self.audit[s.name] = aud(self.series)
                if not self.audit[s.name]["ok"]:
                    raise ValueError(f"стратегия {s.name}: признаки зависят от будущих данных — {self.audit[s.name]}")

    # ------------------------------------------------------------------ подготовка
    def _build_events(self) -> list[tuple[int, int, str, int]]:
        ev = []
        delay = int(self.cfg.data_delay_ms)
        for sym, s in self.series.items():
            for i, ot in enumerate(s.open_time.tolist()):
                ev.append((int(ot), 1, sym, i))                         # open
                ev.append((int(ot) + s.step + delay, 0, sym, i))        # close (решение)
        ev.sort()
        return ev

    def _reset(self) -> None:
        self.cursor = 0
        self._groups = 0
        self.pf = Portfolio(self.rcfg.initial_capital)
        self.rm = RiskManager(self.rcfg)
        self.orders: list[Order] = []
        self._oid = 0
        self._known: dict[str, int] = {}
        self.curve: list[tuple[int, float, float]] = []      # (t, капитал, доля в рынке)
        self.counters: Counter = Counter()
        self.exec_rejections: Counter = Counter()
        self.fills: list[dict] = []
        self.delisted: list[dict] = []

    def cancel(self) -> None:
        self._cancel = True

    # ------------------------------------------------------------------ вспомогательное
    def _qv_known(self, sym: str) -> float:
        i = self._known.get(sym, -1)
        return self.series[sym].quote_volume_at(i) if i >= 0 else float("nan")

    def _history(self) -> dict:
        out = {}
        w = self.rcfg.corr_window + 1
        for sym, i in self._known.items():
            s = self.series[sym]
            a = max(0, i + 1 - w)
            out[sym] = (s.open_time[a:i + 1], s.close[a:i + 1])
        return out

    def _record_fill(self, f: Fill, kind: str, strategy: str, reason: str) -> None:
        self.fills.append({**f.to_dict(), "order_kind": kind, "strategy": strategy, "reason": reason})
        self.counters["fills"] += 1
        if f.partial:
            self.counters[f"partial_{kind}"] += 1
        if f.unknown_volume:
            self.counters["unknown_volume_fills"] += 1
        if f.dust:
            self.counters["dust_exits"] += 1

    def _sell(self, pid: str, fill: Fill | Reject | None, reason: str) -> bool:
        if fill is None:
            return False
        pos = self.pf.positions[pid]
        if isinstance(fill, Reject):
            self.exec_rejections[f"exit_{fill.reason}"] += 1
            pos.pending_exit = pos.pending_exit or reason      # попробуем на следующем баре по рынку
            return False
        self._record_fill(fill, "exit", pos.strategy, reason)
        self.pf.reduce(pid, fill, reason, min_qty=self.instruments[pos.symbol].step_size)
        return True

    # ------------------------------------------------------------------ обработка событий
    def _on_close(self, t: int, sym: str, i: int, intents: list) -> None:
        s = self.series[sym]
        self._known[sym] = i
        self.pf.last_price[sym] = float(s.close[i])
        self.pf.last_bar_time[sym] = int(s.open_time[i])
        inst = self.instruments[sym]
        for p in list(self.pf.positions.values()):
            if p.symbol != sym:
                continue
            if p.entry_time <= int(s.open_time[i]):
                p.bars_held += 1
            if p.max_bars and p.bars_held >= p.max_bars and not p.pending_exit and \
                    not any(o.pid == p.pid for o in self.orders):
                self._new_order("exit", p.strategy, sym, t, pid=p.pid, reason="time")
        if not inst.listed(t):
            return
        for pri, st in enumerate(self.strategies):
            ctx = Context(self, t, sym, st.name)
            for it in st.on_bar(ctx) or []:
                if it.symbol != sym:
                    self.counters["foreign_symbol_intents"] += 1
                    continue
                intents.append((pri, st.name, it))

    def _new_order(self, kind: str, strategy: str, sym: str, t: int, **kw) -> Order:
        self._oid += 1
        o = Order(self._oid, kind, strategy, sym, t, t + int(self.ex.latency_ms), **kw)
        self.orders.append(o)
        return o

    def _allocate(self, t: int, intents: list) -> None:
        if not intents:
            return
        equity = self.pf.equity()
        hist = None
        intents.sort(key=lambda x: (-x[2].score, x[0], x[2].symbol))
        for _pri, name, it in intents:
            self.counters["intents"] += 1
            pos = self.pf.holding(name, it.symbol)
            if it.side == "sell":
                if pos is not None and not pos.pending_exit and not any(o.pid == pos.pid for o in self.orders):
                    self._new_order("exit", name, it.symbol, t, pid=pos.pid, reason="strategy")
                continue
            if pos is not None or any(o.kind == "entry" and o.strategy == name and o.symbol == it.symbol
                                      for o in self.orders):
                self.counters["intent_already_in_position"] += 1
                continue
            price = self.pf.last_price[it.symbol]
            if hist is None:
                hist = self._history()
            reserved = sum(o.notional for o in self.orders if o.kind == "entry")
            notional, why = self.rm.size_entry(strategy=name, symbol=it.symbol, price=price, stop=it.stop,
                                               equity=equity, portfolio=_Reserved(self.pf, self.orders, reserved),
                                               history=hist)
            if why:
                continue
            self._new_order("entry", name, it.symbol, t, notional=notional, stop=it.stop, take=it.take,
                            max_bars=it.max_bars)
            self.counters["orders_entry"] += 1

    def _on_open(self, t: int, sym: str, i: int) -> None:
        s = self.series[sym]
        inst = self.instruments[sym]
        o_, h, lo = float(s.open[i]), float(s.high[i]), float(s.low[i])
        qv = self._qv_known(sym)
        bar_t = int(s.open_time[i])
        # 1) заявки, срок которых наступил
        for od in [x for x in self.orders if x.symbol == sym and x.due <= bar_t]:
            self.orders.remove(od)
            if bar_t - od.due > self.ex.max_order_age_bars * self.step:
                self.exec_rejections["STALE_ORDER"] += 1
                if od.kind == "exit" and od.pid in self.pf.positions:
                    self.pf.positions[od.pid].pending_exit = od.reason   # выход не отменяется, только переносится
                continue
            if od.kind == "exit":
                if od.pid in self.pf.positions:
                    pos = self.pf.positions[od.pid]
                    self._sell(od.pid, market_fill("sell", o_, pos.qty, qv, inst, self.ex, bar_t, exit_=True),
                               od.reason)
                continue
            if not inst.listed(bar_t):
                self.exec_rejections["DELISTED"] += 1
                continue
            if od.stop is not None and o_ <= od.stop:
                self.exec_rejections["GAP_THROUGH_STOP"] += 1     # план входа уже недействителен
                continue
            qty_req = od.notional / o_
            f = market_fill("buy", o_, qty_req, qv, inst, self.ex, bar_t)
            if isinstance(f, Fill) and f.notional + f.fee > self.pf.cash:
                f = market_fill("buy", o_, qty_req * self.pf.cash / (f.notional + f.fee) * 0.999, qv, inst, self.ex,
                                bar_t)
                self.counters["entry_cut_by_cash"] += 1
            if isinstance(f, Reject):
                self.exec_rejections[f.reason] += 1
                continue
            self._record_fill(f, "entry", od.strategy, "entry")
            self.pf.open(f, strategy=od.strategy, stop=od.stop, take=od.take, max_bars=od.max_bars,
                         equity_before=self.pf.equity())
        # 2) позиции внутри бара: незавершённый выход → гэп → стоп → тейк
        for pid in [p.pid for p in self.pf.positions.values() if p.symbol == sym]:
            pos = self.pf.positions.get(pid)
            if pos is None:
                continue
            if pos.pending_exit:
                self._sell(pid, market_fill("sell", o_, pos.qty, qv, inst, self.ex, bar_t, exit_=True),
                           pos.pending_exit)
                continue
            if pos.stop is not None and o_ <= pos.stop:
                self._sell(pid, market_fill("sell", o_, pos.qty, qv, inst, self.ex, bar_t, exit_=True), "gap_stop")
                continue
            if pos.take is not None and o_ >= pos.take:
                self._sell(pid, limit_sell_fill(pos.take, float("inf"), pos.qty, qv, inst, self.ex, bar_t), "take")
                continue
            if pos.stop is not None and lo <= pos.stop:
                self._sell(pid, market_fill("sell", pos.stop, pos.qty, qv, inst, self.ex, bar_t, exit_=True), "stop")
                continue
            if pos.take is not None:
                self._sell(pid, limit_sell_fill(pos.take, h, pos.qty, qv, inst, self.ex, bar_t), "take")

    def _delist(self, t: int) -> None:
        for p in list(self.pf.positions.values()):
            inst = self.instruments[p.symbol]
            if inst.listed_to is not None and t >= inst.listed_to:
                last = self.pf.last_price.get(p.symbol, p.entry_price)
                px = last * (1 - self.ex.delist_haircut)
                fee = p.qty * px * self.ex.fee_rate
                f = Fill(p.symbol, "sell", p.qty, px, last, t, fee, 0.0, p.qty * (last - px), 0.0, 0.0, False,
                         "forced")
                self._record_fill(f, "exit", p.strategy, "delisted")
                self.delisted.append({"symbol": p.symbol, "t": t, "price": px, "last": last})
                self.pf.reduce(p.pid, f, "delisted")
        for o in [o for o in self.orders if not self.instruments[o.symbol].listed(t)]:
            self.orders.remove(o)
            self.exec_rejections["DELISTED"] += 1

    def _mark(self, t: int) -> None:
        eq = self.pf.equity()
        expo = self.pf.exposure()
        self.curve.append((t, eq, expo / eq if eq > 0 else 0.0))
        for p in self.pf.positions.values():
            lb = self.pf.last_bar_time.get(p.symbol)
            if lb is not None and t - (lb + self.step) > 2 * self.step:
                self.counters["stale_marks"] += 1
                break

    # ------------------------------------------------------------------ цикл
    def run(self) -> dict:
        ev, n = self.events, len(self.events)
        k = self.cursor
        while k < n:
            if self._cancel:
                self.cursor = k
                self.save_checkpoint()
                raise Cancelled(k)
            t = ev[k][0]
            j = k
            while j < n and ev[j][0] == t:
                j += 1
            group = ev[k:j]
            self._delist(t)
            intents: list = []
            closes = [e for e in group if e[1] == 0]
            for _, _, sym, i in closes:
                self._on_close(t, sym, i, intents)
            if closes:
                self.rm.update(t, self.pf.equity())
            self._allocate(t, intents)
            for _, _, sym, i in (e for e in group if e[1] == 1):
                self._on_open(t, sym, i)
            if closes:
                self._mark(t)
            k = j
            self.cursor = k
            self._groups += 1
            if self.cfg.checkpoint_every and self._groups % self.cfg.checkpoint_every == 0:
                self.save_checkpoint()
            if self.on_progress:
                self.on_progress(k, n)
        return self._finish()

    def _finish(self) -> dict:
        end_t = self.curve[-1][0] if self.curve else 0
        open_at_end = [{"strategy": p.strategy, "symbol": p.symbol, "qty": p.qty,
                        "value": p.qty * self.pf.last_price.get(p.symbol, p.entry_price)}
                       for p in self.pf.positions.values()]
        unfilled = len(self.orders)
        if self.cfg.close_at_end:
            for p in list(self.pf.positions.values()):
                last = self.pf.last_price.get(p.symbol, p.entry_price)
                adj = self.ex.half_spread + self.ex.slip
                px = last * (1 - adj)
                f = Fill(p.symbol, "sell", p.qty, px, last, end_t, p.qty * px * self.ex.fee_rate,
                         p.qty * last * self.ex.half_spread, p.qty * last * self.ex.slip, 0.0, 0.0, False, "market")
                self._record_fill(f, "exit", p.strategy, "period_end")
                self.pf.reduce(p.pid, f, "period_end")
            if self.curve:
                eq = self.pf.equity()
                self.curve[-1] = (end_t, eq, 0.0)
        self.orders.clear()
        return {
            "labels": self.labels,
            "trades": [t.to_dict() for t in self.pf.trades],
            "curve": [list(c) for c in self.curve],
            "final_equity": self.pf.equity(),
            "initial_capital": self.pf.initial,
            "traded_notional": self.pf.traded_notional,
            "open_at_end": open_at_end,
            "open_after_close": len(self.pf.positions),
            "unfilled_orders_at_end": unfilled,
            "counters": dict(self.counters),
            "risk_rejections": dict(self.rm.state.rejections),
            "execution_rejections": dict(self.exec_rejections),
            "halts": list(self.rm.state.halts),
            "corr_unknown": self.rm.state.corr_unknown,
            "delisted": self.delisted,
            "fills": self.fills,
            "causality_audit": self.audit,
            "data_gaps": {sym: len(s.gaps()) for sym, s in self.series.items()},
            "config": {"execution": self.ex.to_dict(), "risk": self.rcfg.to_dict(), "engine": asdict(self.cfg),
                       "strategies": [{"name": s.name, "version": getattr(s, "version", "")} for s in self.strategies],
                       "symbols": sorted(self.series), "tf": next(iter(self.series.values())).tf},
            "result_sha": self._sha(),
        }

    def _sha(self) -> str:
        h = hashlib.sha256()
        for t in self.pf.trades:
            h.update(f"{t.strategy},{t.symbol},{t.entry_time},{t.exit_time},{t.entry_price!r},{t.exit_price!r},"
                     f"{t.qty!r},{t.pnl!r}\n".encode())
        h.update(repr(self.pf.equity()).encode())
        return h.hexdigest()

    # ------------------------------------------------------------------ контрольные точки
    def state(self) -> dict:
        return {"cursor": self.cursor, "portfolio": self.pf.state(), "risk": self.rm.state.to_dict(),
                "orders": [asdict(o) for o in self.orders], "oid": self._oid, "known": self._known,
                "curve": self.curve, "counters": dict(self.counters), "exec_rejections": dict(self.exec_rejections),
                "fills": self.fills, "delisted": self.delisted, "fingerprint": self.fingerprint()}

    def fingerprint(self) -> str:
        """Чем определяется прогон: данные, стратегии, настройки. Контрольная точка чужого прогона не подходит."""
        h = hashlib.sha256()
        for sym in sorted(self.series):
            s = self.series[sym]
            h.update(sym.encode())
            h.update(s.open_time.tobytes())
            h.update(s.close.tobytes())
        h.update(json.dumps([[s.name, getattr(s, "version", "")] for s in self.strategies]).encode())
        h.update(json.dumps([self.ex.to_dict(), self.rcfg.to_dict(), asdict(self.cfg)], sort_keys=True,
                            default=str).encode())
        return h.hexdigest()[:24]

    def save_checkpoint(self) -> None:
        if not self.checkpoint_path:
            return
        self.checkpoint_path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.checkpoint_path.parent, suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(self.state(), fh)
        os.replace(tmp, self.checkpoint_path)

    def resume(self) -> bool:
        """Продолжить с контрольной точки, если она есть и относится к этому же прогону."""
        if not self.checkpoint_path or not self.checkpoint_path.exists():
            return False
        st = json.loads(self.checkpoint_path.read_text(encoding="utf-8"))
        if st.get("fingerprint") != self.fingerprint():
            raise ValueError("контрольная точка относится к другому прогону (данные или настройки изменились)")
        self.cursor = int(st["cursor"])
        self.pf = Portfolio.from_state(st["portfolio"])
        self.rm = RiskManager(self.rcfg, RiskState.from_dict(st["risk"]))
        self.orders = [Order(**o) for o in st["orders"]]
        self._oid = int(st["oid"])
        self._known = {k: int(v) for k, v in st["known"].items()}
        self.curve = [tuple(c) for c in st["curve"]]
        self.counters = Counter(st["counters"])
        self.exec_rejections = Counter(st["exec_rejections"])
        self.fills = list(st["fills"])
        self.delisted = list(st["delisted"])
        return True


class _Reserved:
    """Портфель глазами Risk Engine с учётом уже поданных, но не исполненных входов (деньги зарезервированы)."""

    def __init__(self, pf: Portfolio, orders: list[Order], reserved: float):
        self._pf, self._orders = pf, orders
        # поданные входы считаются занятыми слотами позиций и занятыми деньгами
        self.positions = {**pf.positions, **{f"order{o.oid}": o for o in orders if o.kind == "entry"}}
        self.cash = pf.cash - reserved

    def exposure(self, symbol: str | None = None, strategy: str | None = None) -> float:
        extra = sum(o.notional for o in self._orders if o.kind == "entry"
                    and (symbol is None or o.symbol == symbol) and (strategy is None or o.strategy == strategy))
        return self._pf.exposure(symbol=symbol, strategy=strategy) + extra
