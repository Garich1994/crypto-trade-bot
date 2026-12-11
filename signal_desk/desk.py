"""Signal Desk: анализ → решение → проверка риска → демосделка (симулятор) → журнал. Только личный режим владельца.

- `analyze(symbol)` — свежие закрытые свечи Gemini, решение движка, запись в журнал (одно решение на свечу 15M);
- `cycle()` — задание планировщика: после закрытия свечи 15M анализирует все монеты и исполняет новые решения
  LONG по BTC/ETH/SOL в контуре `signals` симулятора private_paper (стакан Gemini, комиссия, проскальзывание,
  лимиты владельца). Одно решение — не больше одной демосделки (атомарный claim в журнале);
- `replay(...)` — исторический прогон того же правила по уже закрытым свечам: вход по открытию следующей свечи 15M,
  выход по стопу/цели (при одновременном касании — стоп). Результат помечен «replay» и хранится отдельно.
"""
from __future__ import annotations

import asyncio
import time
import uuid

from market_data import source_policy
from signal_desk import data, engine
from signal_desk.store import Journal

BOOK = "signals"
MAX_DECISION_AGE_MS = 10 * 60_000        # решение старше 10 минут не исполняется (после простоя/перезапуска)


class SignalDesk:
    def __init__(self, owner: int, *, journal: Journal | None = None, adapter=None, paper_factory=None,
                 clock=time.time):
        if not source_policy.owner_scope_allowed(owner):
            raise PermissionError("Signal Desk работает только от имени владельца")
        self.owner, self.clock = int(owner), clock
        self.journal = journal or Journal()
        self._adapter, self._own_adapter = adapter, adapter is None
        self.paper_factory = paper_factory

    @property
    def adapter(self):
        if self._adapter is None:
            self._adapter = data.adapter()
        return self._adapter

    def close(self) -> None:
        self.journal.close()

    async def aclose_adapter(self) -> None:
        """Закрыть HTTP-сессию адаптера, созданного этим объектом (переданный снаружи адаптер не трогается)."""
        if self._adapter is not None and self._own_adapter:
            try:
                await self._adapter.t.aclose()
            finally:
                self._adapter = None

    def _now_ms(self) -> int:
        return int(self.clock() * 1000)

    # ------------------------------------------------------------------ анализ
    async def snapshot(self, symbol: str, *, use_cache: bool = True) -> dict:
        with source_policy.owner_scope(self.owner):
            return await data.fetch(self.adapter, symbol, now_ms=self._now_ms(), use_cache=use_cache)

    def _decide(self, symbol: str, snap: dict) -> dict:
        now = self._now_ms()
        frames = {tf: engine.frame(snap["rows"].get(tf, [])[-400:]) for tf in engine.TFS}
        d = engine.decide(symbol, frames, now_ms=now, spread_bps=snap.get("spread_bps"),
                          tradable=symbol in data.TRADABLE)
        d["d1_rules"] = engine.d1_rules(snap["rows"].get("1d", []))
        d["data"]["errors"] = snap.get("errors", {})
        d["data"]["quote"] = snap.get("quote")
        d["data"]["fetched_at_ms"] = snap.get("fetched_at_ms")
        return d

    async def analyze(self, symbol: str, trigger: str = "manual", *, use_cache: bool = False) -> dict:
        symbol = data.norm(symbol)
        snap = await self.snapshot(symbol, use_cache=use_cache)
        d = self._decide(symbol, snap)
        row, created = self.journal.record(d, trigger)
        row["fresh_analysis"] = d                     # текущий расчёт (контекст по таймфреймам) — для экрана
        row["already_recorded"] = not created
        return row

    # ------------------------------------------------------------------ исполнение (демо)
    async def execute(self, row: dict) -> dict:
        did, body = row["decision_id"], row.get("body") or {}
        if row["action"] != "LONG":
            return {"decision_id": did, "status": "no_action"}
        if row.get("exec_status"):
            return {"decision_id": did, "status": "duplicate", "detail": row["exec_status"]}
        if row["symbol"] not in data.TRADABLE:
            self.journal.set_exec(did, "analysis_only", "демоисполнение — только BTC, ETH, SOL")
            return {"decision_id": did, "status": "analysis_only"}
        now = self._now_ms()
        if now - row["bar_close_ms"] > MAX_DECISION_AGE_MS:
            self.journal.set_exec(did, "expired", f"решению {(now - row['bar_close_ms']) / 60000:.0f} мин — не исполняется")
            return {"decision_id": did, "status": "expired"}
        if self.paper_factory is None:
            self.journal.set_exec(did, "no_market", "нет потока котировок Gemini — симулятор не может исполнить")
            return {"decision_id": did, "status": "no_market"}
        if not self.journal.claim(did, now):
            return {"decision_id": did, "status": "duplicate"}
        entry, stop, take = float(row["entry"]), float(row["stop"]), float(row["take"])
        atr15 = float(((body.get("context") or {}).get("15m") or {}).get("atr") or 0)
        pp = self.paper_factory()
        try:
            with source_policy.owner_scope(self.owner):
                ref = await pp._ref(self.owner, row["symbol"])          # та же проверенная котировка, что у симулятора
                ask = float(ref["ask"])
                if ask >= entry + 0.5 * atr15 or ask <= stop:
                    why = (f"цена {ask:.6g} ушла выше {entry + 0.5 * atr15:.6g} — не догонять" if ask > stop else
                           f"цена {ask:.6g} уже ниже стопа {stop:.6g}")
                    self.journal.set_exec(did, "cancelled", why)
                    return {"decision_id": did, "status": "cancelled", "detail": why}
                usd = min(1000.0, pp.limits.max_position_usd)
                r = await pp.open(self.owner, book=BOOK, strategy=row["strategy"], version=row["version"],
                                  symbol=row["symbol"], usd=usd, reason=f"решение {did}",
                                  stop_pct=(entry - stop) / entry, take_pct=(take - entry) / entry)
        except Exception as e:                                       # noqa: BLE001 — отказ риска/данных фиксируется
            code = getattr(e, "code", type(e).__name__)
            self.journal.set_exec(did, "rejected", f"{code}: {e}")
            return {"decision_id": did, "status": "rejected", "detail": f"{code}: {e}"}
        finally:
            pp.close()
        f = r["fill"]
        self.journal.set_exec(did, "opened", f"вход {f['avg_price']:.6g} × {f['qty']:.6g}, комиссия ${f['fee']:.2f}, "
                              f"проскальзывание ${f['slippage_usd']:.2f}; стоп {r['stop_price']:.6g}, цель "
                              f"{r['take_price']:.6g}", r["position_id"])
        return {"decision_id": did, "status": "opened", "position_id": r["position_id"], "fill": f}

    async def run_cycle(self) -> dict:
        try:
            return await self._run_cycle()
        finally:
            await self.aclose_adapter()

    async def _run_cycle(self) -> dict:
        now = self._now_ms()
        expected = now // engine.TF_MS["15m"] * engine.TF_MS["15m"]
        done = [s for s in data.ANALYSIS if self.journal.has(f"{s}:{engine.STRATEGY}:{engine.VERSION}:{expected}")]
        if len(done) == len(data.ANALYSIS):
            return {"status": "skipped", "reason": "свеча 15M уже проанализирована", "bar_close_ms": expected}
        out = {"status": "ok", "bar_close_ms": expected, "symbols": {}}
        for s in data.ANALYSIS:
            if s in done:
                continue
            try:
                row = await self.analyze(s, trigger="auto")
                res = {"action": row["action"], "bar_close_ms": row["bar_close_ms"],
                       "lagging": row["bar_close_ms"] < expected}
                if row["action"] == "LONG" and not row.get("exec_status"):
                    res["exec"] = await self.execute(row)
                out["symbols"][s] = res
            except Exception as e:                                   # noqa: BLE001 — одна монета не валит цикл
                out["symbols"][s] = {"error": f"{type(e).__name__}: {e}"[:300]}
        return out

    def cycle(self) -> dict:
        self.journal.recover()
        return asyncio.run(self.run_cycle())

    # ------------------------------------------------------------------ исторический replay
    async def replay(self, symbols=None, days: float = 4.5, notional: float = 1000.0) -> dict:
        symbols = [data.norm(s) for s in (symbols or data.TRADABLE)]
        snaps = {s: await self.snapshot(s, use_cache=True) for s in symbols}
        return self.replay_from(snaps, days=days, notional=notional)

    def replay_from(self, snaps: dict, days: float = 4.5, notional: float = 1000.0) -> dict:
        """Расчёт replay по уже полученным свечам (без сети) — можно выполнять в отдельном потоке."""
        trades, decisions, per = [], 0, {}
        t0 = time.time()
        for s, snap in snaps.items():
            r = replay_symbol(s, snap["rows"], days=days, spread_bps=snap.get("spread_bps"), notional=notional)
            trades += r["trades"]
            decisions += r["decisions"]
            per[s] = {k: r.get(k) for k in ("decisions", "long", "period", "blocked_by")}
        summ = replay_summary(trades, decisions, notional)
        summ.update(per_symbol=per, seconds=round(time.time() - t0, 1))
        run_id = "rp_" + uuid.uuid4().hex[:12]
        params = {"symbols": list(snaps), "days": days, "notional_usd": notional, "strategy": engine.STRATEGY,
                  "version": engine.VERSION, "fee_side": engine.taker_fee(),
                  "note": "ИСТОРИЧЕСКИЙ REPLAY: закрытые свечи Gemini, вход по открытию следующей свечи 15M; не live"}
        self.journal.save_replay(run_id, params, summ, trades)
        return {"run_id": run_id, "mode": "replay", "params": params, "summary": summ, "trades": trades}


def replay_symbol(symbol: str, rows: dict, *, days: float, spread_bps: float | None, notional: float = 1000.0) -> dict:
    """Пошаговый прогон правила: на каждом закрытии 15M — решение по срезу «на тот момент» (без заглядывания вперёд)."""
    m15 = sorted(rows.get("15m", []), key=lambda r: r[0])
    five = rows.get("5m", [])
    if not m15 or not five:
        return {"trades": [], "decisions": 0, "long": 0, "period": None, "blocked_by": {}}
    step = engine.TF_MS["15m"]
    last_close = int(m15[-1][0]) + step
    start = max(last_close - int(days * 86_400_000), int(five[0][0]) + 130 * engine.TF_MS["5m"])
    cst = engine.costs(spread_bps)
    cost_side = cst["fee_side"] + cst["slip_side"]
    by_open = {int(r[0]): i for i, r in enumerate(m15)}
    trades, n_dec, n_long, busy_until, blocked = [], 0, 0, 0, {}
    for r in m15:
        t = int(r[0]) + step                                     # момент закрытия свечи = момент решения
        if t < start or t <= busy_until:
            continue
        d = engine.decide(symbol, engine.frames_asof(rows, t), now_ms=t, spread_bps=spread_bps)
        n_dec += 1
        if d["action"] != "LONG":
            bad = next((c["step"] for c in d["checks"] if not c["ok"]), "нет проверок")
            blocked[bad] = blocked.get(bad, 0) + 1
            continue
        n_long += 1
        i = by_open.get(t)                                       # следующая свеча открывается в момент решения
        if i is None:
            continue
        entry_px = float(m15[i][1]) * (1 + cst["slip_side"])
        stop = entry_px * (1 - (d["entry"] - d["stop"]) / d["entry"])
        take = entry_px * (1 + (d["take"] - d["entry"]) / d["entry"])
        exit_px, why, exit_t = None, None, None
        for j in range(i, len(m15)):
            lo, hi = float(m15[j][3]), float(m15[j][2])
            if lo <= stop:
                exit_px, why = min(stop, float(m15[j][1])) * (1 - cst["slip_side"]), "стоп-лосс"
            elif hi >= take:
                exit_px, why = take * (1 - cst["slip_side"]), "тейк-профит"
            if why:
                exit_t = int(m15[j][0]) + step
                break
        qty = notional / entry_px
        tr = {"mode": "replay", "symbol": symbol, "decision_id": d["decision_id"], "decision_ms": t,
              "entry_ms": t, "entry": round(entry_px, 8), "stop": round(stop, 8), "take": round(take, 8),
              "rr_gross": d["rr_gross"], "rr_net": d["rr_net"], "reasons": d["reasons"][:3]}
        if why is None:
            tr.update(status="open_at_end", exit=None, exit_ms=None, pnl_usd=None, net_r=None)
            busy_until = 10 ** 15
        else:
            fees = notional * cst["fee_side"] + qty * exit_px * cst["fee_side"]
            pnl = qty * exit_px - notional - fees
            risk_usd = notional * (1 - stop / entry_px) + notional * 2 * cost_side
            tr.update(status="closed", exit=round(exit_px, 8), exit_ms=exit_t, exit_reason=why, fees_usd=round(fees, 2),
                      pnl_usd=round(pnl, 2), net_r=round(pnl / risk_usd, 3) if risk_usd else None)
            busy_until = exit_t
        trades.append(tr)
    return {"trades": trades, "decisions": n_dec, "long": n_long, "period": [start, last_close], "blocked_by": blocked}


def replay_summary(trades: list, decisions: int, notional: float) -> dict:
    closed = [t for t in trades if t["status"] == "closed"]
    wins = [t for t in closed if t["pnl_usd"] > 0]
    gp = sum(t["pnl_usd"] for t in wins)
    gl = -sum(t["pnl_usd"] for t in closed if t["pnl_usd"] <= 0)
    return {"mode": "replay", "decisions": decisions, "long_decisions": len(trades),
            "trades_closed": len(closed), "trades_open_at_end": len(trades) - len(closed), "wins": len(wins),
            "losses": len(closed) - len(wins), "net_pnl_usd": round(sum(t["pnl_usd"] for t in closed), 2),
            "fees_usd": round(sum(t.get("fees_usd", 0) for t in closed), 2),
            "profit_factor": round(gp / gl, 3) if gl > 0 else None,
            "avg_net_r": round(sum(t["net_r"] for t in closed) / len(closed), 3) if closed else None,
            "notional_usd": notional,
            "verdict": "insufficient_sample" if len(closed) < 30 else "descriptive_only",
            "note": "Исторический replay на коротком окне Gemini (5M ≈ 5 дней) — техническая проверка, не доказательство "
                    "прибыльности; результаты не смешиваются с live forward."}
