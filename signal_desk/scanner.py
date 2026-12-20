"""Терминал: обход монет Gemini (1H, 4H, 1D) и демосделки по заранее зарегистрированным правилам.

Каждую минуту (задание `market_scan`) обрабатывается до `BATCH` монет, у которых ещё не разобрана последняя закрытая
свеча 1H: свечи Gemini (личный режим владельца) → анализ каждого таймфрейма (tfview) → сценарии в журнал стратегий
(live forward, исход по последующим свечам) → состояние монеты для экранов «Рынок» и «Агенты».

Демосделки (контур `signals` симулятора private_paper — стакан Gemini, комиссия, проскальзывание, реальных заявок нет)
открываются ТОЛЬКО так, как записано в docs/DEMO_FORWARD_PREREG.md:
- правила `DEMO_RULES` (параметры стратегий не меняются), только LONG (спот), только свежая свеча (`FRESH_MS`);
- монета из списка демоторговли владельца, рынок не тонкий, котировка свежая, спред не шире 1 %;
- выключатель демоторговли включён (тот же, что у правила v1); фильтр комиссии — настройка владельца:
  `gemini` — сценарий должен окупать комиссию Gemini; `analysis` — проверка анализа: комиссия считается и видна,
  но открытие не запрещает (результат показывается до и после комиссий);
- одна позиция на монету; лимиты счёта — утверждённые Safety Engine, владелец может только сузить;
- выход: стоп или цель (проверка каждую минуту по bid), иначе — по рынку через `MAX_HOLD` свечей.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import time
from dataclasses import replace

from market_data import source_policy
from signal_desk import data, engine, strategies, tfview, universe
from signal_desk.store import Journal

BOOK = "signals"
SCAN_TFS = ("1h", "4h", "1d")
#: зарегистрированные правила демоторговли: (стратегия, таймфрейм) — только LONG
DEMO_RULES = (("trend_pullback", "4h"), ("trend_pullback", "1d"), ("breakout", "4h"), ("breakout", "1d"),
              ("baseline_ema_cross", "4h"))
#: сценарий исполняется, только если свеча закрылась не раньше, чем столько назад
FRESH_MS = {"4h": 30 * 60_000, "1d": 2 * 3_600_000}
CHASE_ATR = 0.5                        # цена ушла выше входа больше чем на 0.5 ATR — не догонять
BATCH = 8                              # монет за один запуск задания (≈ 3 запроса на монету, 1 запрос/с)
START_DELAY_MS = 60_000                # после закрытия часа — подождать, пока площадка отдаст свечу
MAX_ATTEMPTS = 3                       # повтор, если площадка ещё не отдала свечу

K_USD, K_OPEN, K_LOSS, K_COST, K_COINS = "demo:usd", "demo:max_open", "demo:daily_loss", "demo:cost_filter", "demo:coins"
K_ACOINS = "demo:alpaca_coins"
COST_FILTERS = {"gemini": "сценарий должен окупать комиссию площадки (Gemini 1,20%, Alpaca 0,25% за сторону)",
                "analysis": "комиссия считается, но не запрещает открытие сделки"}
MIN_USD, MIN_OPEN, MIN_LOSS = 50.0, 1, 10.0


def position_id(setup_id: str) -> str:
    return "pp_tm_" + hashlib.sha256(setup_id.encode()).hexdigest()[:20]


def setup_id(s: dict) -> str:
    return f"{s['strategy']}:{s['version']}:{s['symbol']}:{s['tf']}:{s['bar_close_ms']}:{s['direction']}"


def _approved():
    from private_paper.simulator import Limits
    return Limits.approved()


def settings(journal: Journal) -> dict:
    """Действующие настройки демоторговли. Лимиты — не выше утверждённых Safety Engine (владелец может только сузить)."""
    lim = _approved()

    def num(key, default, lo, hi, cast=float):
        s = journal.get_setting(key)
        try:
            v = cast(s["value"]) if s else default
        except (TypeError, ValueError):
            v = default
        return min(max(v, lo), hi)
    from signal_desk import alpaca_venue as AV
    cf = (journal.get_setting(K_COST) or {}).get("value") or "gemini"
    raw = (journal.get_setting(K_COINS) or {}).get("value")
    coins = [c for c in (json.loads(raw) if raw else list(universe.LIVE)) if c in universe.LIVE]
    raw = (journal.get_setting(K_ACOINS) or {}).get("value")
    acoins = [c for c in (json.loads(raw) if raw else list(AV.COINS)) if c in AV.COINS]
    return {"usd": num(K_USD, min(1000.0, lim.max_position_usd), MIN_USD, lim.max_position_usd),
            "max_open": num(K_OPEN, lim.max_open, MIN_OPEN, lim.max_open, int),
            "daily_loss": num(K_LOSS, lim.daily_loss_usd, MIN_LOSS, lim.daily_loss_usd),
            "cost_filter": cf if cf in COST_FILTERS else "gemini", "coins": coins,
            "approved": {"usd": lim.max_position_usd, "max_open": lim.max_open, "daily_loss": lim.daily_loss_usd,
                         "capital": lim.capital_usd},
            "rules": [{"strategy": s, "tf": tf, "title": strategies.STRATEGIES[s]["title"]} for s, tf in DEMO_RULES],
            "live_coins": list(universe.LIVE), "cost_filters": COST_FILTERS,
            "alpaca_coins": acoins, "alpaca_all_coins": list(AV.COINS)}


def set_settings(journal: Journal, patch: dict, by: str) -> dict:
    """Проверка и запись настроек; значение вне допустимого — ValueError с текстом для владельца (ничего не пишется)."""
    lim, todo = _approved(), []
    for key, k, lo, hi, cast, unit in (("usd", K_USD, MIN_USD, lim.max_position_usd, float, "$"),
                                       ("max_open", K_OPEN, MIN_OPEN, lim.max_open, int, ""),
                                       ("daily_loss", K_LOSS, MIN_LOSS, lim.daily_loss_usd, float, "$")):
        if key in patch:
            v = patch[key]
            if isinstance(v, bool) or not isinstance(v, (int, float)) or v != v or (cast is int and int(v) != v):
                raise ValueError(f"{key}: нужно число")
            if not lo <= v <= hi:
                raise ValueError(f"{key}: от {unit}{lo:g} до {unit}{hi:g} (верхняя граница — утверждённый лимит "
                                 f"Safety Engine; выше — только отдельным решением владельца)")
            todo.append((k, str(cast(v))))
    if "cost_filter" in patch:
        if patch["cost_filter"] not in COST_FILTERS:
            raise ValueError("cost_filter: gemini или analysis")
        todo.append((K_COST, patch["cost_filter"]))
    if "coins" in patch:
        cs = patch["coins"]
        if not isinstance(cs, list) or any(c not in universe.LIVE for c in cs):
            raise ValueError("coins: монеты из списка " + ", ".join(universe.LIVE))
        todo.append((K_COINS, json.dumps(sorted(set(cs), key=universe.LIVE.index))))
    if "alpaca_coins" in patch:
        from signal_desk import alpaca_venue as AV
        cs = patch["alpaca_coins"]
        if not isinstance(cs, list) or any(c not in AV.COINS for c in cs):
            raise ValueError("alpaca_coins: монеты из списка " + ", ".join(AV.COINS))
        todo.append((K_ACOINS, json.dumps(sorted(set(cs), key=AV.COINS.index))))
    for k, v in todo:
        journal.set_setting(k, v, by)
    return settings(journal)


def book_limits(journal: Journal):
    """Лимиты контура `signals` с учётом настроек владельца (только сужение утверждённых)."""
    lim, st = _approved(), settings(journal)
    return replace(lim, max_open=int(st["max_open"]), daily_loss_usd=float(st["daily_loss"]))


def _pick(a: dict) -> dict | None:
    """Главный сценарий таймфрейма: сработавший с лучшим статусом (LONG раньше SHORT при равных)."""
    order = {"LONG SETUP": 0, "SHORT SETUP": 1, "BLOCKED BY COSTS": 2, "BLOCKED BY RISK": 3}
    rows = [r for r in a.get("strategies", []) + a.get("baseline", []) if r.get("fired") and r.get("entry") is not None]
    rows.sort(key=lambda r: (order.get(r["status"], 4), r["direction"] != "long"))
    if not rows:
        return None
    r = rows[0]
    return {k: r.get(k) for k in ("strategy", "version", "title", "direction", "status", "entry", "stop", "take", "rr",
                                  "rr_net", "why", "risk_pct", "reward_pct")}


def tf_summary(a: dict) -> dict:
    d = a.get("direction") or {}
    return {"status": a.get("status"), "quality": (a.get("quality") or {}).get("status"),
            "quality_notes": (a.get("quality") or {}).get("notes", []), "trend": d.get("text"), "dir": d.get("dir"),
            "structure": a.get("structure"), "rsi": a.get("rsi"), "atr_pct": a.get("atr_pct"),
            "patterns": [p["name"] for p in a.get("patterns") or []], "scenario": _pick(a),
            "supports": ((a.get("levels") or {}).get("supports") or [])[:2],
            "resistances": ((a.get("levels") or {}).get("resistances") or [])[:2], "price": a.get("price"),
            "costs_round_trip_pct": round((a.get("costs") or {}).get("round_trip", 0) * 100, 3) if a.get("costs") else None,
            "last_close_ms": a.get("last_close_ms"), "ta": a.get("ta")}


class Terminal:
    """Площадка Gemini (виртуальный счёт private_paper). Другие площадки — подклассы (alpaca_venue.AlpacaTerminal)."""
    VENUE, NAME = "gemini", "Gemini"

    def __init__(self, owner: int, *, journal: Journal | None = None, adapter=None, paper_factory=None,
                 clock=time.time):
        if not source_policy.owner_scope_allowed(owner):
            raise PermissionError("терминал работает только от имени владельца")
        universe.register()
        self.owner, self.clock = int(owner), clock
        self.journal = journal or Journal()
        self._adapter, self._own = adapter, adapter is None
        self.paper_factory = paper_factory

    def close(self) -> None:
        self.journal.close()

    def _now_ms(self) -> int:
        return int(self.clock() * 1000)

    @property
    def adapter(self):
        if self._adapter is None:
            from market_data.adapters.gemini import GeminiAdapter
            self._adapter = GeminiAdapter()
        return self._adapter

    async def aclose_adapter(self) -> None:
        if self._adapter is not None and self._own:
            try:
                await self._adapter.t.aclose()
            finally:
                self._adapter = None

    def auto_exec(self) -> dict:
        from signal_desk.desk import SignalDesk
        return SignalDesk(self.owner, journal=self.journal).auto_exec()

    # ------------------------------------------------------------------ площадка
    def symbols(self) -> tuple:
        return universe.SYMBOLS

    def is_live(self, sym: str) -> bool:
        return sym in universe.LIVE_SYMBOLS

    def base(self, sym: str) -> str:
        return universe.base(sym)

    def demo_coins(self, st: dict) -> list:
        return st["coins"]

    def can_execute(self) -> str | None:
        """Причина, по которой исполнение невозможно (None — можно)."""
        return None if self.paper_factory is not None else "нет потока котировок — исполнение невозможно"

    # ------------------------------------------------------------------ обход
    def due(self, now_ms: int) -> list[str]:
        """Монеты, у которых не разобрана последняя закрытая свеча 1H (порядок — оборот, самые торгуемые первыми)."""
        b1h = now_ms // engine.TF_MS["1h"] * engine.TF_MS["1h"]
        if now_ms - b1h < START_DELAY_MS:
            b1h -= engine.TF_MS["1h"]
        st = self.journal.coins()
        out = []
        for s in self.symbols():
            c = st.get(s)
            if c is None or c["bar_1h_ms"] < b1h or (c.get("lagging") and c.get("attempts", 0) < MAX_ATTEMPTS
                                                     and c["bar_1h_ms"] == b1h):
                out.append(s)
        return out

    async def snapshot(self, sym: str, *, use_cache: bool = False) -> dict:
        with source_policy.owner_scope(self.owner):
            return await data.fetch_wide(self.adapter, sym, now_ms=self._now_ms(), use_cache=use_cache,
                                         with_quote=sym in universe.LIVE_SYMBOLS)

    def analyze(self, sym: str, snap: dict) -> dict:
        now, sp = self._now_ms(), snap.get("spread_bps")
        return {tf: tfview.analyze(sym, tf, snap["rows"].get(tf, []), now_ms=now, spread_bps=sp,
                                   spread_source="live" if sp is not None else "assumption",
                                   tradable=sym in universe.LIVE_SYMBOLS) for tf in SCAN_TFS}

    async def scan(self, max_coins: int = BATCH) -> dict:
        now = self._now_ms()
        todo = self.due(now)[:max_coins]
        out = {"status": "ok" if todo else "skipped", "coins": {}}
        st = settings(self.journal)
        for s in todo:
            try:
                out["coins"][s] = await self.scan_coin(s, now, st)
            except Exception as e:                                    # noqa: BLE001 — одна монета не валит обход
                out["coins"][s] = {"error": f"{type(e).__name__}: {e}"[:300]}
        out["exits"] = await self.time_exits()
        return out

    async def scan_coin(self, sym: str, now: int, st: dict) -> dict:
        snap = await self.snapshot(sym)
        an = self.analyze(sym, snap)
        rows1h, rows1d = snap["rows"].get("1h", []), snap["rows"].get("1d", [])
        b1h = now // engine.TF_MS["1h"] * engine.TF_MS["1h"]
        if now - b1h < START_DELAY_MS:
            b1h -= engine.TF_MS["1h"]
        last1h = rows1h[-1][0] + engine.TF_MS["1h"] if rows1h else 0
        lag = last1h < b1h
        prev = self.journal.coins().get(sym) or {}
        attempts = (prev.get("attempts", 0) + 1) if (lag and prev.get("bar_1h_ms") == b1h) else (1 if lag else 0)
        # сценарии в журнал стратегий и исходы прежних (как scan_setups у Signal Desk, только 1H/4H/1D)
        new = 0
        for tf, a in an.items():
            if a["status"] == "NO DATA":
                continue
            cost_side = a["costs"]["fee_side"] + a["costs"]["slip_side"]
            for r in a["strategies"] + a.get("baseline", []):
                if r["fired"] and r.get("entry") is not None and r["status"] != "BLOCKED BY RISK":
                    new += self.journal.record_setup({**r, "symbol": sym, "tf": tf, "cost_side": cost_side,
                                                      "bar_close_ms": a["last_close_ms"], "created_at_ms": now,
                                                      "venue": self.VENUE})
        outcomes = 0
        for s in self.journal.pending_setups(sym):
            if s["tf"] not in SCAN_TFS:
                continue
            bars = [r for r in snap["rows"].get(s["tf"], []) if int(r[0]) >= s["bar_close_ms"]]
            o = strategies.simulate(bars, s["direction"], s["stop"], s["take"])
            if o["outcome"] == "pending":
                continue
            if o["outcome"] != "no_entry":
                o["r_gross"] = round(strategies.r_multiple(s["direction"], o["entry"], s["stop"], o["exit"]), 4)
                o["r_net"] = round(strategies.r_multiple(s["direction"], o["entry"], s["stop"], o["exit"],
                                                         s["cost_side"]), 4)
                o["exit_ms"] = o["exit_bar_open_ms"] + engine.TF_MS[s["tf"]]
            self.journal.set_outcome(s["setup_id"], o, now)
            outcomes += 1
        liq = universe.liquidity_usd(rows1d)
        price = rows1h[-1][4] if rows1h else None
        chg = (rows1h[-1][4] / rows1h[-25][4] - 1) * 100 if len(rows1h) >= 25 and rows1h[-25][4] else None
        demo = []
        for tf, a in an.items():
            if a["status"] == "NO DATA":
                continue
            for r in a["strategies"] + a.get("baseline", []):
                if (r["strategy"], tf) in DEMO_RULES and r["direction"] == "long" and r["fired"] \
                        and r.get("entry") is not None:
                    demo.append(await self.execute_setup(sym, tf, r, a, liq, st))
        body = {"symbol": sym, "base": self.base(sym), "venue": self.VENUE, "price": price,
                "chg24h_pct": round(chg, 2) if chg is not None else None, "liq_usd": liq,
                "thin": liq is None or liq < universe.MIN_LIQ_USD, "live": self.is_live(sym),
                "demo_coin": self.base(sym) in self.demo_coins(st), "spread_bps": snap.get("spread_bps"),
                "tfs": {tf: tf_summary(a) for tf, a in an.items()}, "demo": demo,
                "errors": snap.get("errors") or {}, "lagging": lag, "attempts": attempts, "last_1h_close_ms": last1h}
        self.journal.put_coin(sym, b1h, body)
        return {"new_setups": new, "outcomes": outcomes, "demo": [d.get("status") for d in demo], "lagging": lag}

    # ------------------------------------------------------------------ демосделки
    def gate(self, sym: str, tf: str, r: dict, a: dict, liq: float | None, st: dict) -> str | None:
        """Общие правила демоторговли (docs/DEMO_FORWARD_PREREG.md) для любой площадки; None — можно исполнять."""
        allowed = {"LONG SETUP"} | ({"BLOCKED BY COSTS"} if st["cost_filter"] == "analysis" else set())
        if r["status"] not in allowed:
            return (f"не окупает комиссию {self.NAME}" if r["status"] == "BLOCKED BY COSTS"
                    else r.get("why") or r["status"])
        from signal_desk import risk as RK
        why_tf = RK.exec_block_reason(tf, sym)
        if why_tf:
            return why_tf
        if self.base(sym) not in self.demo_coins(st):
            return "монета не в списке демоторговли"
        if liq is None or liq < universe.MIN_LIQ_USD:
            return f"тонкий рынок: оборот ${liq or 0:,.0f}/сутки < ${universe.MIN_LIQ_USD:,.0f}"
        if self._now_ms() - a["last_close_ms"] > FRESH_MS[tf]:
            return "свеча закрылась давно — сценарий не догоняется"
        if not self.auto_exec()["enabled"]:
            return "автоторговля выключена"
        return self.can_execute()

    def claim(self, sid: str, sym: str, tf: str, r: dict, a: dict, st: dict) -> bool:
        return self.journal.demo_claim({"setup_id": sid, "symbol": sym, "tf": tf, "strategy": r["strategy"],
                                        "version": r["version"], "bar_close_ms": a["last_close_ms"],
                                        "deadline_ms": a["last_close_ms"] + strategies.MAX_HOLD * engine.TF_MS[tf],
                                        "stop": float(r["stop"]), "take": float(r["take"]),
                                        "entry_plan": float(r["entry"]), "cost_filter": st["cost_filter"],
                                        "venue": self.VENUE})

    async def execute_setup(self, sym: str, tf: str, r: dict, a: dict, liq: float | None, st: dict) -> dict:
        sid = setup_id({**r, "symbol": sym, "tf": tf, "bar_close_ms": a["last_close_ms"]})
        base = {"setup_id": sid, "strategy": r["strategy"], "tf": tf}
        why = self.gate(sym, tf, r, a, liq, st)
        if why:
            return {**base, "status": "skipped", "text": why}
        if any(p["symbol"] == sym for p in self._open_positions()):
            return {**base, "status": "skipped", "text": "по монете уже есть открытая демопозиция"}
        entry, stop, take = float(r["entry"]), float(r["stop"]), float(r["take"])
        if not self.claim(sid, sym, tf, r, a, st):
            return {**base, "status": "duplicate", "text": "сценарий уже обработан"}
        cst = a.get("costs") or engine.costs(None)
        c_exit = float(cst["fee_side"]) + float(cst["slip_side"])
        atr = float(a.get("atr") or 0)

        def accept(fill: dict) -> None:
            from private_paper import PaperError
            avg, qty = float(fill["avg_price"]), float(fill["qty"])
            fee_u = float(fill["fee"]) / qty if qty else 0.0
            risk, reward = avg - stop, take - avg
            rr = reward / risk if risk > 0 else 0.0
            if rr < engine.min_rr():
                raise PaperError("BLOCKED_BY_RISK", f"по цене исполнения {avg:.6g} R:R {rr:.2f} ниже "
                                                    f"{engine.min_rr():.1f} — не открыто")
            if st["cost_filter"] == "gemini" and reward <= fee_u + take * c_exit:
                raise PaperError("BLOCKED_BY_COSTS", f"по цене исполнения {avg:.6g} цель не покрывает комиссию")

        from signal_desk import risk as RK
        pp = self.paper_factory()
        pp.limits = book_limits(self.journal)
        res_id = None
        try:
            with source_policy.owner_scope(self.owner):
                ask = float((await pp._ref(self.owner, sym))["ask"])
                if ask >= entry + CHASE_ATR * atr or ask <= stop:
                    t = (f"цена {ask:.6g} ушла выше {entry + CHASE_ATR * atr:.6g} — не догонять" if ask > stop else
                         f"цена {ask:.6g} уже ниже стопа {stop:.6g}")
                    self.journal.demo_set(sid, "cancelled", t, closed=True)
                    return {**base, "status": "cancelled", "text": t}
                own = await RK.gemini_unrealized(pp, self.owner)        # Risk Manager: лимиты всех контуров
                res_id = RK.manager(self.journal).reserve(contour="terminal", account="gemini", symbol=sym,
                                                          usd=float(st["usd"]), own_unrealized=own,
                                                          position_id=position_id(sid))
                res = await pp.open(self.owner, book=BOOK, strategy=r["strategy"], version=f"{r['version']}-{tf}",
                                    symbol=sym, usd=float(st["usd"]), reason=f"сценарий {sid}", stop_price=stop,
                                    take_price=take, position_id=position_id(sid), accept=accept)
            RK.manager(self.journal).settle(res_id, position_id(sid), "открыто")
        except Exception as e:                                        # noqa: BLE001 — отказ фиксируется в журнале
            t = f"{getattr(e, 'code', type(e).__name__)}: {e}"[:300]
            RK.manager(self.journal).settle(res_id, position_id(sid), t)
            self.journal.demo_set(sid, "rejected", t, closed=True)
            return {**base, "status": "rejected", "text": t}
        finally:
            pp.close()
        f = res["fill"]
        t = (f"открыта: {f['qty']:.6g} по {f['avg_price']:.6g}, комиссия ${f['fee']:.2f}; стоп {stop:.6g}, "
             f"цель {take:.6g}")
        self.journal.demo_set(sid, "opened", t, res["position_id"])
        return {**base, "status": "opened", "text": t, "position_id": res["position_id"]}

    def _open_positions(self) -> list[dict]:
        from private_paper import PrivatePaper
        pp = PrivatePaper(market=None)
        try:
            return pp.ledger(self.owner, BOOK)["open_positions"]
        finally:
            pp.close()

    async def time_exits(self) -> dict:
        """Сверка демосделок с симулятором; позиции старше MAX_HOLD свечей закрываются по рынку."""
        from private_paper import PrivatePaper
        now, done, closed = self._now_ms(), 0, []
        opened = self.journal.demo_trades("opened", venue=self.VENUE)
        if not opened:
            return {"checked": 0}
        ro = PrivatePaper(market=None)
        try:
            for t in opened:
                p = ro.get_position(t["position_id"]) if t["position_id"] else None
                if p is not None and p["status"] == "closed":
                    self.journal.demo_set(t["setup_id"], "closed", "закрыта по стопу или цели", closed=True)
                    done += 1
        finally:
            ro.close()
        late = [t for t in self.journal.demo_trades("opened", venue=self.VENUE) if t["deadline_ms"] <= now]
        if late and self.paper_factory is not None:
            pp = self.paper_factory()
            try:
                with source_policy.owner_scope(self.owner):
                    for t in late:
                        try:
                            r = await pp.close_position(self.owner, t["position_id"],
                                                        f"срок сценария {strategies.MAX_HOLD} свечей {t['tf'].upper()}")
                            if not r["partial"]:
                                self.journal.demo_set(t["setup_id"], "closed", "закрыта по сроку", closed=True)
                            closed.append(t["position_id"])
                        except Exception as e:                        # noqa: BLE001 — повтор в следующую минуту
                            closed.append(f"{t['position_id']}: {e}"[:200])
            finally:
                pp.close()
        return {"checked": len(opened), "synced": done, "time_exit": closed}

    async def run(self, max_coins: int = BATCH) -> dict:
        try:
            return await self.scan(max_coins)
        finally:
            await self.aclose_adapter()

    def cycle(self) -> dict:
        from market_data.transport import run_io
        return run_io(self.run())
