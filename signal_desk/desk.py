"""Signal Desk: анализ → решение → проверка риска → демосделка (симулятор) → журнал. Только личный режим владельца.

- `analyze(symbol)` — свежие закрытые свечи Gemini, проверка качества данных на всех таймфреймах, решение правила
  mtf15_pullback v1, запись в журнал (одно решение на свечу 15M). Ручной анализ только записывает решение;
- `cycle()` — задание планировщика (раз в минуту):
  * после закрытия свечи 15M — решения v1 по всем монетам и исполнение LONG по BTC/ETH/SOL в контуре `signals`
    симулятора private_paper (стакан Gemini, комиссия, проскальзывание, лимиты владельца). Обработка циклом
    отмечается отдельно от факта анализа (ручной анализ свечи не мешает исполнению);
  * после закрытия свечи 5M — самостоятельный анализ каждого таймфрейма, запись сценариев стратегий в их журналы
    и исходы ранее записанных сценариев по последующим закрытым свечам (live forward);
- выключатель автоматического демоисполнения (`set_auto_exec`) останавливает только новые демооткрытия: анализ,
  журнал и закрытие уже открытых позиций по стопу и цели продолжаются;
- `replay(...)` — исторический прогон v1 по уже закрытым свечам: вход по открытию следующей свечи 15M, стоп и цель —
  технические уровни решения; спред — предположение (исторического спреда нет). Помечен «replay», хранится отдельно.
"""
from __future__ import annotations

import asyncio
import hashlib
import os
import time
import uuid

from market_data import source_policy
from signal_desk import data, engine, quality, strategies, tfview
from signal_desk.store import Journal

BOOK = "signals"
MAX_DECISION_AGE_MS = engine.VALID_MS    # решение старше срока действия не исполняется (тот же срок, что в интерфейсе)
AUTO_EXEC_KEY = "auto_exec"


def planned_position_id(decision_id: str) -> str:
    """Идентификатор демопозиции назначается до открытия и однозначно связан с решением."""
    return "pp_sd_" + hashlib.sha256(decision_id.encode()).hexdigest()[:20]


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

    # ------------------------------------------------------------------ выключатель демоисполнения
    def auto_exec(self) -> dict:
        env = os.environ.get("SIGNAL_DESK_AUTO_EXEC", "").strip().lower()
        if env in ("0", "off", "false", "no"):
            return {"enabled": False, "source": "env", "locked": True,
                    "text": "выключено на сервере (SIGNAL_DESK_AUTO_EXEC=0); из интерфейса не включается"}
        s = self.journal.get_setting(AUTO_EXEC_KEY)
        if s:
            on, how = s["value"] == "on", ("включено владельцем" if s["value"] == "on" else "выключено владельцем")
        else:                                       # пока владелец не включил — выключено (SIGNAL_DESK_AUTO_EXEC=1 — включено)
            on = env in ("1", "on", "true", "yes")
            how = "включено настройкой сервера" if on else "выключено (по умолчанию; включает владелец кнопкой)"
        return {"enabled": on, "source": "owner" if s else "default", "locked": False,
                "changed_at_ms": s["changed_at_ms"] if s else None,
                "text": how + ": анализ, журнал и закрытие открытых позиций по стопу и цели работают всегда"}

    def set_auto_exec(self, enabled: bool, by: str = "") -> dict:
        self.journal.set_setting(AUTO_EXEC_KEY, "on" if enabled else "off", by)
        return self.auto_exec()

    # ------------------------------------------------------------------ анализ
    async def snapshot(self, symbol: str, *, use_cache: bool = True) -> dict:
        with source_policy.owner_scope(self.owner):
            return await data.fetch(self.adapter, symbol, now_ms=self._now_ms(), use_cache=use_cache)

    def _decide(self, symbol: str, snap: dict) -> dict:
        now = self._now_ms()
        frames = {tf: engine.frame(snap["rows"].get(tf, [])[-400:]) for tf in engine.TFS}
        sp = snap.get("spread_bps")
        d = engine.decide(symbol, frames, now_ms=now, spread_bps=sp, tradable=symbol in data.TRADABLE,
                          spread_source="live" if sp is not None else "assumption")
        q = quality.all_tfs(snap["rows"], now, engine.MIN_BARS)
        d["data"]["quality"] = q
        bad = {tf: v["notes"] for tf, v in q.items() if v["status"] == "bad"}
        warn = {tf: v["notes"] for tf, v in q.items() if v["status"] == "warn"}
        if bad:
            text = "; ".join(f"{tf.upper()}: {', '.join(n)}" for tf, n in bad.items())
            d["checks"].insert(0, {"step": "качество данных", "ok": False, "text": text})
            if d["status"] != "NO DATA":
                d.update(action="WAIT", status="NO DATA", entry=None, entry_zone=None, stop=None, take=None,
                         rr_gross=None, rr_net=None, cancel=[])
                d["reasons"] = [f"Качество данных: {text} — решение не принимается"]
        else:
            d["checks"].insert(0, {"step": "качество данных", "ok": True,
                                   "text": "все таймфреймы: свежие, по порядку, без пропусков" +
                                           ("; " + "; ".join(f"{tf.upper()}: {', '.join(n)}" for tf, n in warn.items())
                                            if warn else "")})
        d["d1_rules"] = engine.d1_rules(snap["rows"].get("1d", []))
        d["data"]["errors"] = snap.get("errors", {})
        d["data"]["quote"] = snap.get("quote")
        d["data"]["fetched_at_ms"] = snap.get("fetched_at_ms")
        return d

    @staticmethod
    def source_gap(d: dict) -> bool:
        """NO DATA из-за пропущенных свечей у источника (а не из-за малой истории или устаревания)."""
        q = (d.get("data") or {}).get("quality") or {}
        return d.get("status") == "NO DATA" and any(v["status"] == "bad" and v.get("missing") for v in q.values())

    def _record(self, symbol: str, snap: dict, trigger: str, d: dict | None = None) -> dict:
        d = d or self._decide(symbol, snap)
        row, created = self.journal.record(d, trigger)
        row["fresh_analysis"] = d                     # текущий расчёт (контекст по таймфреймам) — для экрана
        row["already_recorded"] = not created
        return row

    async def analyze(self, symbol: str, trigger: str = "manual", *, use_cache: bool = False) -> dict:
        """Анализ и запись решения. Исполнение — только автоматическим циклом (`cycle`), не здесь."""
        symbol = data.norm(symbol)
        snap = await self.snapshot(symbol, use_cache=use_cache)
        return self._record(symbol, snap, trigger)

    def tf_analysis(self, symbol: str, tf: str, snap: dict) -> dict:
        sp = snap.get("spread_bps")
        an = tfview.analyze(symbol, tf, snap["rows"].get(tf, []), now_ms=self._now_ms(), spread_bps=sp,
                            spread_source="live" if sp is not None else "assumption",
                            tradable=symbol in data.TRADABLE)
        src = "1h" if tf == "4h" else tf                                   # 4H собирается из 1H
        fe = ((snap.get("retried") or {}).get(src) or {}).get("from_earlier")
        if fe and isinstance(an.get("quality"), dict):
            an["quality"].setdefault("notes", []).append(
                f"{fe} закрытых свечей {src.upper()} взяты из предыдущего ответа Gemini (в последнем ответе был пропуск)")
        return an

    # ------------------------------------------------------------------ исполнение (демо)
    async def execute(self, row: dict) -> dict:
        did, body = row["decision_id"], row.get("body") or {}
        if row["action"] != "LONG":
            return {"decision_id": did, "status": "no_action"}
        if row.get("exec_status"):
            return {"decision_id": did, "status": "duplicate", "detail": row["exec_status"]}
        from signal_desk import risk as RK
        why_tf = RK.exec_block_reason(row["tf"], row["symbol"])
        if why_tf:
            self.journal.set_exec(did, "analysis_only", why_tf)
            return {"decision_id": did, "status": "analysis_only"}
        ax = self.auto_exec()
        if not ax["enabled"]:
            self.journal.set_exec(did, "auto_off", "автоматическое демоисполнение выключено (" + ax["text"] + ")")
            return {"decision_id": did, "status": "auto_off"}
        now = self._now_ms()
        if now - row["bar_close_ms"] > MAX_DECISION_AGE_MS:
            self.journal.set_exec(did, "expired", f"решению {(now - row['bar_close_ms']) / 60000:.0f} мин — срок "
                                  f"действия {MAX_DECISION_AGE_MS // 60000} мин истёк, не исполняется")
            return {"decision_id": did, "status": "expired"}
        if self.paper_factory is None:
            self.journal.set_exec(did, "no_market", "нет потока котировок Gemini — симулятор не может исполнить")
            return {"decision_id": did, "status": "no_market"}
        pid = planned_position_id(did)
        if not self.journal.claim(did, now, pid):
            return {"decision_id": did, "status": "duplicate"}
        entry, stop, take = float(row["entry"]), float(row["stop"]), float(row["take"])
        atr15 = float(((body.get("context") or {}).get("15m") or {}).get("atr") or 0)
        cst = body.get("costs") or engine.costs(None)
        c_exit = float(cst["fee_side"]) + float(cst["slip_side"])
        check: dict = {}

        def accept(fill: dict) -> None:
            """Повторная проверка по фактическому исполнению: стоп и цель — те же технические уровни решения."""
            from private_paper import PaperError
            avg, qty = float(fill["avg_price"]), float(fill["qty"])
            fee_u = float(fill["fee"]) / qty if qty else 0.0
            risk, reward = avg - stop, take - avg
            rr = reward / risk if risk > 0 else 0.0
            cost_take, cost_stop = fee_u + take * c_exit, fee_u + stop * c_exit
            rr_net = (reward - cost_take) / (risk + cost_stop) if risk > 0 else 0.0
            check.update(fill_price=avg, rr_fill=round(rr, 2), rr_net_fill=round(rr_net, 2),
                         shift_pct=round((avg / entry - 1) * 100, 3))
            if rr < engine.min_rr():
                raise PaperError("BLOCKED_BY_RISK", f"по цене исполнения {avg:.6g} R:R {rr:.2f} ниже лимита "
                                                    f"{engine.min_rr():.1f} — не открыто")
            if reward <= cost_take:
                raise PaperError("BLOCKED_BY_COSTS", f"по цене исполнения {avg:.6g} цель не покрывает издержки — не открыто")

        from signal_desk import scanner
        pp = self.paper_factory()
        pp.limits = scanner.book_limits(self.journal)                   # настройки владельца: только сужение
        res_id = None
        try:
            with source_policy.owner_scope(self.owner):
                ref = await pp._ref(self.owner, row["symbol"])          # та же проверенная котировка, что у симулятора
                ask = float(ref["ask"])
                if ask >= entry + 0.5 * atr15 or ask <= stop:
                    why = (f"цена {ask:.6g} ушла выше {entry + 0.5 * atr15:.6g} — не догонять" if ask > stop else
                           f"цена {ask:.6g} уже ниже стопа {stop:.6g}")
                    self.journal.set_exec(did, "cancelled", why)
                    return {"decision_id": did, "status": "cancelled", "detail": why}
                usd = min(float(scanner.settings(self.journal)["usd"]), pp.limits.max_position_usd)
                own = await RK.gemini_unrealized(pp, self.owner)        # Risk Manager: лимиты всех контуров
                res_id = RK.manager(self.journal).reserve(contour="signal_desk", account="gemini", symbol=row["symbol"],
                                                          usd=usd, own_unrealized=own, position_id=pid)
                r = await pp.open(self.owner, book=BOOK, strategy=row["strategy"], version=row["version"],
                                  symbol=row["symbol"], usd=usd, reason=f"решение {did}", stop_price=stop,
                                  take_price=take, position_id=pid, accept=accept)
            RK.manager(self.journal).settle(res_id, pid, "открыто")
        except Exception as e:                                       # noqa: BLE001 — отказ риска/данных фиксируется
            code = getattr(e, "code", type(e).__name__)
            extra = f" (исполнение {check['fill_price']:.6g}, R:R {check['rr_fill']})" if check.get("fill_price") else ""
            RK.manager(self.journal).settle(res_id, pid, f"{code}: {e}")
            self.journal.set_exec(did, "rejected", f"{code}: {e}{extra}")
            return {"decision_id": did, "status": "rejected", "detail": f"{code}: {e}", "check": check}
        finally:
            pp.close()
        f = r["fill"]
        self.journal.set_exec(did, "opened", f"вход {f['avg_price']:.6g} × {f['qty']:.6g} (от решения "
                              f"{check.get('shift_pct', 0):+.3f}%), комиссия ${f['fee']:.2f}, проскальзывание "
                              f"${f['slippage_usd']:.2f}; стоп {r['stop_price']:.6g} и цель {r['take_price']:.6g} — "
                              f"уровни решения; R:R по исполнению {check.get('rr_fill')} до издержек, "
                              f"{check.get('rr_net_fill')} после", r["position_id"])
        return {"decision_id": did, "status": "opened", "position_id": r["position_id"], "fill": f, "check": check}

    def _lookup_position(self, position_id: str):
        from private_paper import PrivatePaper
        pp = self.paper_factory() if self.paper_factory else PrivatePaper(market=None)
        try:
            return pp.get_position(position_id)
        finally:
            pp.close()

    # ------------------------------------------------------------------ сценарии стратегий (live forward)
    def scan_setups(self, symbol: str, snap: dict) -> dict:
        """Самостоятельный анализ всех ТФ: запись сценариев в журналы стратегий и исходы прежних сценариев."""
        now = self._now_ms()
        new, statuses = 0, {}
        for tf in engine.TFS:
            a = self.tf_analysis(symbol, tf, snap)
            statuses[tf] = a["status"]
            if a["status"] == "NO DATA":
                continue
            cost_side = a["costs"]["fee_side"] + a["costs"]["slip_side"]
            for r in a["strategies"] + a.get("baseline", []):
                if r["fired"] and r.get("entry") is not None and r["status"] != "BLOCKED BY RISK":
                    new += self.journal.record_setup({**r, "symbol": symbol, "tf": tf, "cost_side": cost_side,
                                                      "bar_close_ms": a["last_close_ms"], "created_at_ms": now})
        closed = 0
        for s in self.journal.pending_setups(symbol):
            rows = snap["rows"].get(s["tf"], [])
            bars = [r for r in rows if int(r[0]) >= s["bar_close_ms"]]
            o = strategies.simulate(bars, s["direction"], s["stop"], s["take"])
            if o["outcome"] == "pending":
                continue
            if o["outcome"] != "no_entry":
                o["r_gross"] = round(strategies.r_multiple(s["direction"], o["entry"], s["stop"], o["exit"]), 4)
                o["r_net"] = round(strategies.r_multiple(s["direction"], o["entry"], s["stop"], o["exit"],
                                                         s["cost_side"]), 4)
                o["exit_ms"] = o["exit_bar_open_ms"] + engine.TF_MS[s["tf"]]
            self.journal.set_outcome(s["setup_id"], o, now)
            closed += 1
        return {"new_setups": new, "outcomes": closed, "status": statuses}

    # ------------------------------------------------------------------ цикл
    async def _refresh_risk_mark(self) -> None:
        """Оценка открытых позиций Gemini для Risk Manager: второй счёт читает её при своём открытии."""
        if self.paper_factory is None:
            return
        from signal_desk import risk as RK
        pp = self.paper_factory()
        try:
            with source_policy.owner_scope(self.owner):
                await RK.refresh_gemini_mark(self.journal, pp, self.owner)
        finally:
            pp.close()

    async def run_cycle(self) -> dict:
        try:
            return await self._run_cycle()
        finally:
            await self.aclose_adapter()

    async def _run_cycle(self) -> dict:
        await self._refresh_risk_mark()
        now = self._now_ms()
        b15 = now // engine.TF_MS["15m"] * engine.TF_MS["15m"]
        b5 = now // engine.TF_MS["5m"] * engine.TF_MS["5m"]
        todo = {}
        for s in data.ANALYSIS:
            v1 = not self.journal.auto_done(f"{s}:{engine.STRATEGY}:{engine.VERSION}:{b15}")
            st = self.journal.get_setting(f"tf_scan:{s}")
            tf = not st or st["value"] != str(b5)
            if v1 or tf:
                todo[s] = (v1, tf)
        if not todo:
            return {"status": "skipped", "reason": "свечи 15M и 5M уже обработаны", "bar_close_ms": b15}
        out = {"status": "ok", "bar_close_ms": b15, "symbols": {}}
        for s, (v1, tf) in todo.items():
            try:
                snap = await self.snapshot(s, use_cache=False)
                res: dict = {}
                d = self._decide(s, snap) if v1 else None
                if v1 and self.source_gap(d) and d["bar_close_ms"] >= b15 and \
                        now < d["bar_close_ms"] + engine.VALID_MS - 60_000:
                    # Gemini временно отдаёт серию с «дырой» — решение не фиксируется, анализ повторяется через минуту,
                    # пока решение по этой свече ещё может действовать; после — записывается NO DATA
                    res.update(action="WAIT", status="NO DATA", bar_close_ms=d["bar_close_ms"],
                               retry="пропуск свечей у источника — повтор анализа через минуту")
                elif v1:
                    row = self._record(s, snap, "auto", d)
                    lag = row["bar_close_ms"] < b15                  # площадка ещё не отдала свечу — повтор через минуту
                    res.update(action=row["action"], status=row["status"], bar_close_ms=row["bar_close_ms"], lagging=lag)
                    if not lag:
                        if row["action"] == "LONG" and not row.get("exec_status"):
                            res["exec"] = await self.execute(row)
                        self.journal.mark_auto(row["decision_id"], now)
                if tf:
                    last5 = (snap["rows"].get("5m") or [[0]])[-1][0] + engine.TF_MS["5m"]
                    res["setups"] = self.scan_setups(s, snap)
                    if last5 >= b5:
                        self.journal.set_setting(f"tf_scan:{s}", str(b5), "auto")
                out["symbols"][s] = res
            except Exception as e:                                   # noqa: BLE001 — одна монета не валит цикл
                out["symbols"][s] = {"error": f"{type(e).__name__}: {e}"[:300]}
        return out

    def cycle(self) -> dict:
        rec = self.journal.recover(self._lookup_position)
        from market_data.transport import run_io
        out = run_io(self.run_cycle())
        if rec["opened"] or rec["interrupted"]:
            out["recovered"] = rec
        return out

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
            r = replay_symbol(s, snap["rows"], days=days, notional=notional)
            trades += r["trades"]
            decisions += r["decisions"]
            per[s] = {k: r.get(k) for k in ("decisions", "long", "period", "blocked_by", "skipped")}
        summ = replay_summary(trades, decisions, notional)
        summ.update(per_symbol=per, seconds=round(time.time() - t0, 1))
        run_id = "rp_" + uuid.uuid4().hex[:12]
        cst = engine.costs(None, "assumption")
        params = {"symbols": list(snaps), "days": days, "notional_usd": notional, "strategy": engine.STRATEGY,
                  "version": engine.VERSION, "fee_side": engine.taker_fee(), "cost_model": cst,
                  "note": "ИСТОРИЧЕСКИЙ REPLAY: закрытые свечи Gemini, вход по открытию следующей свечи 15M, стоп и цель — "
                          "уровни решения; спред — предположение; не live"}
        self.journal.save_replay(run_id, params, summ, trades)
        return {"run_id": run_id, "mode": "replay", "params": params, "summary": summ, "trades": trades}


def replay_symbol(symbol: str, rows: dict, *, days: float, notional: float = 1000.0, spread_bps=None) -> dict:
    """Пошаговый прогон правила: на каждом закрытии 15M — решение по срезу «на тот момент» (без заглядывания вперёд).
    Издержки — базовая комиссия Gemini и ПРЕДПОЛОЖЕНИЕ о спреде (текущий спред за исторический не выдаётся;
    `spread_bps` оставлен только для явного сценария «что если»)."""
    m15 = sorted(rows.get("15m", []), key=lambda r: r[0])
    five = rows.get("5m", [])
    if not m15 or not five:
        return {"trades": [], "decisions": 0, "long": 0, "period": None, "blocked_by": {}, "skipped": {}}
    step = engine.TF_MS["15m"]
    last_close = int(m15[-1][0]) + step
    start = max(last_close - int(days * 86_400_000), int(five[0][0]) + 130 * engine.TF_MS["5m"])
    cst = engine.costs(spread_bps, "scenario" if spread_bps is not None else "assumption")
    cost_side = cst["fee_side"] + cst["slip_side"]
    by_open = {int(r[0]): i for i, r in enumerate(m15)}
    trades, n_dec, n_long, busy_until, blocked, skipped = [], 0, 0, 0, {}, {}
    for r in m15:
        t = int(r[0]) + step                                     # момент закрытия свечи = момент решения
        if t < start or t <= busy_until:
            continue
        d = engine.decide(symbol, engine.frames_asof(rows, t), now_ms=t, spread_bps=spread_bps,
                          spread_source=cst["spread_source"])
        n_dec += 1
        if d["action"] != "LONG":
            bad = next((c["step"] for c in d["checks"] if not c["ok"]), "нет проверок")
            blocked[bad] = blocked.get(bad, 0) + 1
            continue
        n_long += 1
        i = by_open.get(t)                                       # следующая свеча открывается в момент решения
        if i is None:
            skipped["нет следующей свечи"] = skipped.get("нет следующей свечи", 0) + 1
            continue
        stop, take = float(d["stop"]), float(d["take"])          # технические уровни решения — не смещаются
        entry_px = float(m15[i][1]) * (1 + cst["slip_side"])
        if entry_px <= stop or entry_px >= take:
            skipped["открытие за уровнями"] = skipped.get("открытие за уровнями", 0) + 1
            continue
        rr_fill = (take - entry_px) / (entry_px - stop)
        if rr_fill < engine.min_rr() or take - entry_px <= cost_side * (entry_px + take):
            skipped["после исполнения R:R/издержки"] = skipped.get("после исполнения R:R/издержки", 0) + 1
            continue
        exit_px, why, exit_t = None, None, None
        for j in range(i, len(m15)):
            o, lo, hi = float(m15[j][1]), float(m15[j][3]), float(m15[j][2])
            if lo <= stop:
                exit_px, why = (o if j > i and o < stop else stop) * (1 - cst["slip_side"]), "стоп-лосс"
            elif hi >= take:
                exit_px, why = take * (1 - cst["slip_side"]), "тейк-профит"
            if why:
                exit_t = int(m15[j][0]) + step
                break
        qty = notional / entry_px
        tr = {"mode": "replay", "symbol": symbol, "decision_id": d["decision_id"], "decision_ms": t,
              "entry_ms": t, "entry": round(entry_px, 8), "stop": round(stop, 8), "take": round(take, 8),
              "rr_gross": d["rr_gross"], "rr_net": d["rr_net"], "rr_fill": round(rr_fill, 2), "reasons": d["reasons"][:3]}
        if why is None:
            tr.update(status="open_at_end", exit=None, exit_ms=None, pnl_usd=None, net_r=None)
            busy_until = 10 ** 15
        else:
            fees = notional * cst["fee_side"] + qty * exit_px * cst["fee_side"]
            gross = qty * exit_px - notional
            pnl = gross - fees
            risk_usd = notional * (1 - stop / entry_px) + notional * 2 * cost_side
            tr.update(status="closed", exit=round(exit_px, 8), exit_ms=exit_t, exit_reason=why, fees_usd=round(fees, 2),
                      gross_usd=round(gross, 2), pnl_usd=round(pnl, 2),
                      net_r=round(pnl / risk_usd, 3) if risk_usd else None)
            busy_until = exit_t
        trades.append(tr)
    return {"trades": trades, "decisions": n_dec, "long": n_long, "period": [start, last_close], "blocked_by": blocked,
            "skipped": skipped}


def replay_summary(trades: list, decisions: int, notional: float) -> dict:
    closed = [t for t in trades if t["status"] == "closed"]
    wins = [t for t in closed if t["pnl_usd"] > 0]
    gp = sum(t["pnl_usd"] for t in wins)
    gl = -sum(t["pnl_usd"] for t in closed if t["pnl_usd"] <= 0)
    return {"mode": "replay", "decisions": decisions, "long_decisions": len(trades),
            "trades_closed": len(closed), "trades_open_at_end": len(trades) - len(closed), "wins": len(wins),
            "losses": len(closed) - len(wins), "net_pnl_usd": round(sum(t["pnl_usd"] for t in closed), 2),
            "gross_pnl_usd": round(sum(t.get("gross_usd", 0) for t in closed), 2),
            "fees_usd": round(sum(t.get("fees_usd", 0) for t in closed), 2),
            "profit_factor": round(gp / gl, 3) if gl > 0 else None,
            "avg_net_r": round(sum(t["net_r"] for t in closed) / len(closed), 3) if closed else None,
            "notional_usd": notional,
            "verdict": "insufficient_sample" if len(closed) < 30 else "descriptive_only",
            "note": "Исторический replay на коротком окне Gemini (5M ≈ 5 дней) — техническая проверка, не доказательство "
                    "прибыльности; спред — предположение; результаты не смешиваются с live forward."}
