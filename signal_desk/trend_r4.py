"""Проверка вперёд R4 (docs/METHODS_R4_PREREG.md, часть B): тренд BTC/ETH, правило M5_L28 без изменений.

Правило: BTC и ETH отдельно; в первый запуск расписания после понедельника 00:00 UTC (+ START_DELAY_MS) — доходность
за 28 дней по закрытию воскресенья (закрытая свеча 1D площадки за воскресенье против свечи на 28 дней раньше);
больше 0 — держать монету, иначе вне рынка. Бюджет площадки — настройка терминала «сумма на сделку» × 2, по 50% на
монету. Позиция меняется только при смене состояния (в рынке / вне рынка); стопа и цели нет — это правило
распределения, не сценарий.

Гипотеза выбрана после исследования R3 (после просмотра VAL и HOLD) — это проверка, а не доказательство: оценка не
раньше 2027-06-14 (26 недель), около 25 решений — наблюдение, а не вывод.

Площадки — у каждой свой учёт с меткой стратегии `trend_btc_eth_w28` и площадки:
- Gemini — виртуальный счёт private_paper, отдельный контур `trend` (стакан и комиссия Gemini, реальных заявок нет);
- Alpaca Paper — заявки на paper-api.alpaca.markets (только когда ключи paper заданы на сервере).

Ограничения владельца действуют как у остальной демоторговли: выключатель автоторговли (выключен — новые позиции не
открываются; выход из рынка по правилу и ручное закрытие работают всегда), аварийная остановка (kill switch),
дневной убыток и размеры позиции Safety Engine. Решение недели по монете — одно: (площадка, неделя, монета)
идемпотентно, переживает перезапуск (идентификатор заявки детерминирован, состояние берётся из позиций).
Пропущен понедельник — исполняется в первый запуск той же недели; неделя закончилась — запись «пропущено».
Первое решение площадки — только в первые сутки недели (иначе неделя записывается как пропущенная: проверка не
начинается с середины недели).
"""
from __future__ import annotations

import asyncio
import hashlib
import time

from market_data import source_policy
from signal_desk import scanner
from signal_desk.store import Journal

STRATEGY, VERSION = "trend_btc_eth_w28", "m5-l28"
BOOK = "trend"                                       # контур виртуального счёта Gemini
COINS = ("BTC", "ETH")
L_DAYS = 28
DAY_MS = 86_400_000
WEEK_MS = 7 * DAY_MS
START_DELAY_MS = scanner.START_DELAY_MS              # после закрытия свечи — подождать, пока площадка её отдаст
FIRST_START_MS = DAY_MS                              # первое решение площадки — не позже первых суток недели
LATE_MS = 15 * 60_000                                # исполнение позже — помечается как запоздавшее
GAP_WEEKS = 26                                       # сколько прошлых недель дописывается как «пропущено»
MAX_ATTEMPTS = 12                                    # заявок на открытие за неделю по монете (дальше — «пропущено»)
RETRY_MS = 10 * 60_000                               # пауза между попытками открытия
FINAL = ("done", "missed")
IN_FLIGHT = ("pending", "unknown", "closing", "closing_unknown")

TITLE = "Проверка вперёд: тренд BTC/ETH (R4)"
HYPOTHESIS = "гипотеза после исследования R3; оценка не раньше 2027-06-14; не доказанная стратегия"
EVAL_NOT_BEFORE = "2027-06-14"
RULE_TEXT = ("BTC и ETH отдельно: держать монету, если доходность за 28 дней по закрытию воскресенья (закрытые свечи "
             "1D площадки) больше 0, иначе вне рынка. Решение — в первый запуск после понедельника 00:00 UTC; бюджет — "
             "сумма на сделку × 2, по 50% на монету; позиция меняется только при смене состояния; стопа и цели нет. "
             "Сравнение — BTC/ETH 50/50 без изменений с начала проверки.")
assert STRATEGY == "trend_btc_eth_w28"


def week_of(now_ms: int) -> int:
    """Понедельник 00:00 UTC недели, решение которой принимается в момент `now_ms` (с учётом START_DELAY_MS)."""
    t = int(now_ms) - START_DELAY_MS
    return (t - 4 * DAY_MS) // WEEK_MS * WEEK_MS + 4 * DAY_MS        # 1970-01-05 — понедельник


def next_decision_ms(now_ms: int) -> int:
    return week_of(now_ms) + WEEK_MS + START_DELAY_MS


def day_iso(ms: int) -> str:
    return time.strftime("%Y-%m-%d", time.gmtime(ms / 1000))


def decision_id(venue: str, week_ms: int, coin: str) -> str:
    return f"{venue}:{day_iso(week_ms)}:{coin}"


def signal(rows: list, week_ms: int) -> tuple[dict | None, str | None]:
    """Решение недели по закрытым свечам 1D: только свечи, закрытые к понедельнику 00:00 UTC (без заглядывания)."""
    sun, ref = week_ms - DAY_MS, week_ms - DAY_MS - L_DAYS * DAY_MS
    by = {int(r[0]): r for r in rows or [] if int(r[0]) + DAY_MS <= week_ms}
    a, b = by.get(sun), by.get(ref)
    if a is None:
        return None, "нет закрытой свечи 1D за воскресенье — решение в следующий запуск"
    if b is None:
        return None, "нет свечи 1D 28 дней назад — решение невозможно"
    cs, cr = float(a[4]), float(b[4])
    if cs <= 0 or cr <= 0:
        return None, "некорректная цена закрытия"
    ret = cs / cr - 1.0
    return {"sun_ms": sun, "close_sun": cs, "ref_ms": ref, "close_ref": cr, "ret28": ret,
            "target": "in" if ret > 0 else "out"}, None


def _pid(prefix: str, venue: str, week_ms: int, coin: str, attempt: int) -> str:
    return prefix + hashlib.sha256(f"r4:{venue}:{week_ms}:{coin}:{attempt}".encode()).hexdigest()[:20]


def _killed() -> bool:
    """Аварийная остановка (общая для платформы). Не удалось прочитать — считается включённой."""
    try:
        from agents.broker_agent import broker
        return bool(broker.is_killed())
    except Exception:                                                 # noqa: BLE001
        return True


# ---------------------------------------------------------------------------------------------- площадки
class GeminiLeg:
    """Внутренний демосчёт Gemini: контур `trend` private_paper (стакан и комиссия Gemini, реальных заявок нет)."""
    venue, name, prefix = "gemini", "Gemini · виртуальный счёт", "pp_r4_"

    def __init__(self, owner: int, journal: Journal, *, adapter=None, paper_factory=None, clock=time.time):
        self.owner, self.journal, self.clock = owner, journal, clock
        self._adapter, self.paper_factory = adapter, paper_factory

    def symbol(self, coin: str) -> str:
        return coin + "USD"

    def taker(self) -> float:
        from signal_desk import engine
        return engine.taker_fee()

    def unavailable(self) -> str | None:
        return None if self.paper_factory is not None else "нет потока котировок Gemini — исполнение невозможно"

    @property
    def adapter(self):
        if self._adapter is None:
            from market_data.adapters.gemini import GeminiAdapter
            self._adapter = GeminiAdapter()
        return self._adapter

    async def daily(self, coins, week_ms: int) -> dict:
        from signal_desk import data
        out = {}
        with source_policy.owner_scope(self.owner):
            for c in coins:
                snap = await data.fetch_wide(self.adapter, self.symbol(c), now_ms=int(self.clock() * 1000),
                                             use_cache=True, with_quote=False)
                out[c] = snap["rows"].get("1d") or []
        return out

    def positions(self) -> list[dict]:
        from private_paper import PrivatePaper
        ro = PrivatePaper(market=None)
        try:
            with ro._db() as con:
                rows = [dict(r) for r in con.execute("SELECT * FROM positions WHERE book=? AND strategy=? "
                                                     "ORDER BY opened_at", (BOOK, STRATEGY))]
        finally:
            ro.close()
        out = []
        for p in rows:
            qty, e, x = float(p["qty"]), float(p["entry_price"]), p.get("exit_price")
            out.append({"position_id": p["position_id"], "coin": p["symbol"][:-3], "symbol": p["symbol"],
                        "status": p["status"], "qty": qty, "entry": e, "cost": float(p["cost_usd"]),
                        "entry_fee": float(p["entry_fee"] or 0), "exit": x, "exit_fee": float(p["exit_fee"] or 0),
                        "gross": qty * (float(x) - e) if x is not None else None, "net": p.get("pnl_usd"),
                        "opened_at_ms": int(p["opened_at"] * 1000),
                        "closed_at_ms": int(p["closed_at"] * 1000) if p.get("closed_at") else None})
        return out

    def limits_reason(self, usd: float, st: dict) -> str | None:
        return None                         # контур `trend`: лимиты проверяет сам симулятор (book_limits владельца)

    def reconcile(self) -> None:
        return None

    async def refresh_mark(self) -> None:
        if self.paper_factory is None:
            return
        from signal_desk import risk as RK
        pp = self.paper_factory()
        try:
            with source_policy.owner_scope(self.owner):
                await RK.refresh_gemini_mark(self.journal, pp, self.owner)
        finally:
            pp.close()

    async def open(self, coin: str, usd: float, pid: str, reason: str) -> dict:
        pp = self.paper_factory()
        pp.limits = scanner.book_limits(self.journal)
        from signal_desk import risk as RK
        res_id = None
        try:
            with source_policy.owner_scope(self.owner):
                own = await RK.gemini_unrealized(pp, self.owner)        # Risk Manager: лимиты всех контуров
                res_id = RK.manager(self.journal).reserve(contour="trend_r4", account="gemini", symbol=self.symbol(coin),
                                                          usd=float(usd), own_unrealized=own, position_id=pid)
                res = await pp.open(self.owner, book=BOOK, strategy=STRATEGY, version=VERSION, symbol=self.symbol(coin),
                                    usd=float(usd), reason=reason, position_id=pid)
        except Exception as e:                                          # noqa: BLE001 — резерв закрывается, исключение уходит выше
            RK.manager(self.journal).settle(res_id, pid, f"{getattr(e, 'code', type(e).__name__)}: {e}")
            raise
        finally:
            pp.close()
        RK.manager(self.journal).settle(res_id, pid, "открыто")
        f = res["fill"]
        return {"status": "open", "price": float(f["avg_price"]), "qty": float(f["qty"]), "fee": float(f["fee"])}

    async def close(self, pos: dict, reason: str) -> dict:
        pp = self.paper_factory()
        try:
            with source_policy.owner_scope(self.owner):
                r = await pp.close_position(self.owner, pos["position_id"], reason)
        finally:
            pp.close()
        f = r["fill"]
        return {"status": "partial" if r["partial"] else "closed", "price": float(f["avg_price"]),
                "qty": float(f["qty"]), "fee": float(f["fee"])}

    async def marks(self, coins) -> dict:
        if self.paper_factory is None:
            return {}
        pp = self.paper_factory()
        out = {}
        try:
            with source_policy.owner_scope(self.owner):
                for c in coins:
                    try:
                        out[c] = float((await pp._ref(self.owner, self.symbol(c)))["bid"])
                    except Exception:                                 # noqa: BLE001 — без оценки
                        pass
        finally:
            pp.close()
        return out


class AlpacaLeg:
    """Paper-счёт Alpaca: заявки только на paper-api.alpaca.markets, позиции — в журнале alpaca_positions."""
    venue, name, prefix = "alpaca", "Alpaca Paper", "ap_r4_"

    def __init__(self, owner: int, journal: Journal, *, data=None, executor_=None, env=None, clock=time.time):
        from brokers.alpaca import crypto as AC
        self.owner, self.journal, self.clock, self.env = owner, journal, clock, env
        self.data = data or AC.CryptoData(clock=clock)
        self._exec, self._built = executor_, executor_ is not None

    def executor(self):
        if not self._built:
            from signal_desk import alpaca_venue as AV
            self._exec, self._built = AV.executor(self.journal, self.env), True
        return self._exec

    def symbol(self, coin: str) -> str:
        return coin + "/USD"

    def taker(self) -> float:
        from signal_desk import alpaca_venue as AV
        return AV.fee_taker()

    def unavailable(self) -> str | None:
        from brokers.alpaca import crypto as AC
        return None if self.executor() is not None else AC.status(self.env)["text"]

    async def daily(self, coins, week_ms: int) -> dict:
        syms = [self.symbol(c) for c in coins]
        with source_policy.owner_scope(self.owner):
            got = await asyncio.to_thread(self.data.bars, syms, "1d", week_ms - (L_DAYS + 4) * DAY_MS, week_ms)
        return {c: got.get(self.symbol(c)) or [] for c in coins}

    def positions(self) -> list[dict]:
        out = []
        for p in sorted(self.journal.apos_list(limit=5000), key=lambda r: r["opened_at_ms"]):
            if p["strategy"] != STRATEGY:
                continue
            out.append({"position_id": p["position_id"], "coin": p["symbol"].split("/")[0], "symbol": p["symbol"],
                        "status": p["status"], "qty": float(p["qty"] or 0), "entry": p["entry_price"],
                        "cost": float(p["qty"] or 0) * float(p["entry_price"] or 0),
                        "entry_fee": float(p["entry_fee"] or 0), "exit": p["exit_price"],
                        "exit_fee": float(p["exit_fee"] or 0), "gross": p["gross_usd"], "net": p["net_usd"],
                        "opened_at_ms": p["opened_at_ms"], "closed_at_ms": p["closed_at_ms"], "detail": p["detail"]})
        return out

    def limits_reason(self, usd: float, st: dict) -> str | None:
        from signal_desk import alpaca_venue as AV
        lim = scanner.book_limits(self.journal)
        led = AV.ledger_summary(self.journal, int(self.clock() * 1000), r4=True)
        if len(led["open"]) >= int(st["max_open"]):
            return f"лимит открытых позиций R4 на Alpaca: {len(led['open'])} из {int(st['max_open'])}"
        if led["today_usd"] <= -float(st["daily_loss"]):
            return f"дневной убыток R4 на Alpaca ${-led['today_usd']:.2f} ≥ ${float(st['daily_loss']):.2f}"
        if sum(float(p["usd"]) for p in led["open"]) + usd > lim.capital_usd:
            return f"объём позиций R4 превысил бы капитал Safety Engine ${lim.capital_usd:,.0f}"
        if usd > lim.max_position_usd:
            return f"сумма ${usd:,.0f} больше лимита позиции ${lim.max_position_usd:,.0f}"
        return None

    def reconcile(self) -> None:
        ex = self.executor()
        if ex is not None and any(p["status"] in IN_FLIGHT for p in self.positions()):
            with source_policy.owner_scope(self.owner):
                ex.reconcile()

    def _book(self, sym: str) -> tuple[str | None, dict | None]:
        from signal_desk import alpaca_venue as AV
        lim = scanner.book_limits(self.journal)
        with source_policy.owner_scope(self.owner):
            b = self.data.orderbooks([sym]).get(sym)
        if not b:
            return "нет стакана Alpaca — заявка не отправляется", None
        if b.get("t_ms") is None or int(self.clock() * 1000) - int(b["t_ms"]) > lim.max_quote_age_sec * 1000:
            return "котировка Alpaca устарела — заявка не отправляется", None
        if b["spread_bps"] > AV.MAX_SPREAD_BPS:
            return f"спред {b['spread_bps'] / 100:.2f}% шире 1% — заявка не отправляется", None
        return None, b

    async def refresh_mark(self) -> None:
        from signal_desk import risk as RK
        with source_policy.owner_scope(self.owner):
            await asyncio.to_thread(RK.refresh_alpaca_mark, self.journal, self.data)

    async def open(self, coin: str, usd: float, pid: str, reason: str) -> dict:
        why, _ = await asyncio.to_thread(self._book, self.symbol(coin))
        if why:
            return {"status": "blocked", "text": why}
        from signal_desk import risk as RK
        from signal_desk import alpaca_venue as AV
        res_id = None
        try:
            with source_policy.owner_scope(self.owner):                 # Risk Manager: открытые позиции Alpaca по свежим BID
                bids = await asyncio.to_thread(RK.alpaca_open_bids, self.journal, self.data)
            own = RK.alpaca_unrealized(self.journal, bids, AV.fee_taker())
            res_id = RK.manager(self.journal).reserve(contour="trend_r4", account="alpaca", symbol=self.symbol(coin),
                                                      usd=float(usd), own_unrealized=own, position_id=pid)
            out = await self._open_checked(self.executor(), coin, usd, pid, reason)
        except Exception as e:                                          # noqa: BLE001 — резерв закрывается, исключение уходит выше
            RK.manager(self.journal).settle(res_id, pid, f"{getattr(e, 'code', type(e).__name__)}: {e}")
            raise
        RK.manager(self.journal).settle(res_id, pid, out.get("status", ""))
        return out

    async def _open_checked(self, ex, coin: str, usd: float, pid: str, reason: str) -> dict:
        with source_policy.owner_scope(self.owner):
            r = await asyncio.to_thread(lambda: ex.open(position_id=pid, symbol=self.symbol(coin), usd=float(usd),
                                                        stop=0.0, take=0.0, strategy=STRATEGY, version=VERSION,
                                                        reason=reason))
        return {"status": r["status"], "price": r.get("price"), "qty": r.get("qty"), "fee": r.get("fee"),
                "text": r.get("text")}

    async def close(self, pos: dict, reason: str) -> dict:
        ex = self.executor()
        with source_policy.owner_scope(self.owner):
            r = await asyncio.to_thread(ex.close, pos["position_id"], reason)
        st = r["status"]
        return {"status": "closed" if st == "closed" else ("open" if st == "open" else "unknown"),
                "price": r.get("price"), "qty": r.get("qty"), "fee": r.get("fee"), "text": r.get("note")}

    async def marks(self, coins) -> dict:
        try:
            with source_policy.owner_scope(self.owner):
                b = await asyncio.to_thread(self.data.orderbooks, [self.symbol(c) for c in coins])
        except Exception:                                             # noqa: BLE001 — без оценки
            return {}
        return {c: float(b[self.symbol(c)]["bid"]) for c in coins if self.symbol(c) in b}


# ---------------------------------------------------------------------------------------------- правило
class TrendR4:
    def __init__(self, owner: int, *, journal: Journal | None = None, legs=None, paper_factory=None, env=None,
                 clock=time.time):
        if not source_policy.owner_scope_allowed(owner):
            raise PermissionError("проверка R4 работает только от имени владельца")
        self.owner, self.clock = int(owner), clock
        self._own_journal = journal is None
        self.journal = journal or Journal()
        self.legs = legs if legs is not None else [
            GeminiLeg(self.owner, self.journal, paper_factory=paper_factory, clock=clock),
            AlpacaLeg(self.owner, self.journal, env=env, clock=clock)]

    def close(self) -> None:
        if self._own_journal:
            self.journal.close()

    def _now_ms(self) -> int:
        return int(self.clock() * 1000)

    def auto_exec(self) -> dict:
        from signal_desk.desk import SignalDesk
        return SignalDesk(self.owner, journal=self.journal).auto_exec()

    async def tick(self) -> dict:
        out = {}
        for leg in self.legs:                       # свежие оценки открытых позиций для лимитов второго счёта
            try:
                await leg.refresh_mark()
            except Exception:                       # noqa: BLE001 — устаревшая оценка сама закроет новые открытия
                pass
        for leg in self.legs:
            try:
                out[leg.venue] = await self.tick_leg(leg)
            except Exception as e:                                    # noqa: BLE001 — повтор в следующую минуту
                out[leg.venue] = {"error": f"{type(e).__name__}: {e}"[:300]}
        return out

    def cycle(self) -> dict:
        from market_data.transport import run_io
        return run_io(self.tick())

    # ------------------------------------------------------------------ неделя площадки
    def _finish_old_weeks(self, leg, week_ms: int) -> list[str]:
        venue = leg.venue
        rows = self.journal.r4_list(venue, limit=2000)
        if not rows:
            return []
        done = []
        for r in rows:
            if r["week_ms"] < week_ms and r["status"] not in FINAL:
                self.journal.r4_update(r["decision_id"], status="missed",
                                       detail=("неделя закончилась — не исполнено: " + (r["detail"] or ""))[:300])
                done.append(r["decision_id"])
        have = {(r["week_ms"], r["coin"]) for r in rows}
        first = min(r["week_ms"] for r in rows)
        for w in range(max(first, week_ms - GAP_WEEKS * WEEK_MS), week_ms, WEEK_MS):
            for c in COINS:
                if (w, c) not in have:
                    self.journal.r4_insert({
                        "decision_id": decision_id(venue, w, c), "venue": venue, "week_ms": w, "coin": c,
                        "symbol": leg.symbol(c), "strategy": STRATEGY, "version": VERSION, "status": "missed",
                        "detail": "пропущено: в эту неделю решение не принято (не было запуска или свечей)",
                        "decided_at_ms": self._now_ms()})
                    done.append(decision_id(venue, w, c))
        return done

    async def tick_leg(self, leg) -> dict:
        why = leg.unavailable()
        if why:
            return {"status": "skipped", "text": why}
        now = self._now_ms()
        wk = week_of(now)
        out = {"week": day_iso(wk), "missed": self._finish_old_weeks(leg, wk), "coins": {}}
        rows = {c: self.journal.r4_get(decision_id(leg.venue, wk, c)) for c in COINS}
        need = [c for c in COINS if rows[c] is None]
        if need:
            prior = any(r["week_ms"] < wk for r in self.journal.r4_list(leg.venue, limit=20))
            late_first = not prior and now - wk > FIRST_START_MS
            bars = await leg.daily(need, wk)
            st = scanner.settings(self.journal)
            for c in need:
                sig, why = signal(bars.get(c) or [], wk)
                if sig is None:
                    out["coins"][c] = {"status": "waiting", "text": why}
                    continue
                self.journal.r4_insert({
                    "decision_id": decision_id(leg.venue, wk, c), "venue": leg.venue, "week_ms": wk, "coin": c,
                    "symbol": leg.symbol(c), "strategy": STRATEGY, "version": VERSION, **sig,
                    "status": "missed" if late_first else "pending",
                    "detail": ("проверка запущена не в начале недели — первое решение в понедельник" if late_first
                               else None),
                    "budget_usd": 2 * float(st["usd"]), "decided_at_ms": now})
                rows[c] = self.journal.r4_get(decision_id(leg.venue, wk, c))
        todo = [rows[c] for c in COINS if rows[c] is not None and rows[c]["status"] not in FINAL]
        if todo:
            leg.reconcile()
            for r in todo:
                out["coins"][r["coin"]] = await self.execute(leg, r, now)
        for c in COINS:
            if c not in out["coins"] and rows[c] is not None:
                out["coins"][c] = {"status": rows[c]["status"], "text": rows[c]["detail"]}
        return out

    async def execute(self, leg, row: dict, now: int) -> dict:
        did, coin, target = row["decision_id"], row["coin"], row["target"]
        allp = [p for p in leg.positions() if p["coin"] == coin]
        mine = [p for p in allp if p["status"] not in ("closed", "rejected")]
        if any(p["status"] in IN_FLIGHT for p in mine):
            self.journal.r4_update(did, detail="заявка ждёт сверки — повтор не отправляется")
            return {"status": "pending", "text": "сверка заявки"}
        held = [p for p in mine if p["status"] == "open"]
        state = "in" if held else "out"
        late = now - (row["week_ms"] + START_DELAY_MS) > LATE_MS
        note = (f" (исполнено с опозданием: {(now - row['week_ms']) / 3_600_000:.1f} ч после понедельника 00:00 UTC)"
                if late else "")
        ret = f"доходность за 28 дней {row['ret28'] * 100:+.2f}%"
        own = {p["position_id"]: p for p in allp}.get(row["position_id"] or "")
        if own is not None and target == state:                     # заявка этой недели прошла до перезапуска
            if target == "in":
                self.journal.r4_update(did, status="done", action="open", price=own["entry"], qty=own["qty"],
                                       fee=own["entry_fee"], executed_at_ms=now,
                                       detail=f"{ret} > 0 — открыта (сверка после перезапуска){note}")
                return {"status": "done", "action": "open", "position_id": own["position_id"]}
            if own["status"] == "closed":
                self.journal.r4_update(did, status="done", action="close", price=own["exit"], qty=own["qty"],
                                       fee=own["exit_fee"], executed_at_ms=now,
                                       detail=f"{ret} ≤ 0 — закрыта (сверка после перезапуска){note}")
                return {"status": "done", "action": "close", "position_id": own["position_id"]}
        if target == state:
            self.journal.r4_update(did, status="done", action="hold" if state == "in" else "stay_out",
                                   state_before=state, executed_at_ms=now,
                                   detail=f"{ret}: без изменений — " + ("в рынке" if state == "in" else "вне рынка"))
            return {"status": "done", "action": "hold" if state == "in" else "stay_out"}
        if target == "in":
            st = scanner.settings(self.journal)
            usd = float(row["budget_usd"] or 2 * float(st["usd"])) / 2
            why = None
            if not self.auto_exec()["enabled"]:
                why = "автоторговля выключена — позиция не открыта"
            elif _killed():
                why = "аварийная остановка активна — новые позиции не открываются"
            else:
                why = leg.limits_reason(usd, st)
            if why:
                self.journal.r4_update(did, state_before=state, detail=f"{ret}: {why}")
                return {"status": "pending", "text": why}
            attempt = int(row["attempts"] or 0) + 1
            if attempt > MAX_ATTEMPTS:
                return {"status": "pending", "text": "попытки этой недели исчерпаны"}
            if row["attempted_at_ms"] and now - int(row["attempted_at_ms"]) < RETRY_MS:
                return {"status": "pending", "text": "повтор не раньше чем через 10 минут"}
            pid = _pid(leg.prefix, leg.venue, row["week_ms"], coin, attempt)
            self.journal.r4_update(did, attempts=attempt, position_id=pid, state_before=state, attempted_at_ms=now)
            try:
                r = await leg.open(coin, usd, pid, f"R4 {day_iso(row['week_ms'])}: {ret} > 0 — в рынке")
            except Exception as e:                                    # noqa: BLE001 — повтор в следующую минуту
                t = f"{getattr(e, 'code', type(e).__name__)}: {e}"[:250]
                if getattr(e, "code", "") == "RISK_BLOCKED":          # лимит риска — не исполнение, попытка не расходуется
                    self.journal.r4_update(did, attempts=attempt - 1, detail=f"{ret}: риск-лимит — {e}"[:300])
                    return {"status": "pending", "text": t}
                self.journal.r4_update(did, detail=f"{ret}: не открыто — {t}")
                return {"status": "pending", "text": t}
            if r["status"] != "open":
                t = {"blocked": r.get("text") or "заявка не отправлена", "unknown": "исход заявки неизвестен — сверка",
                     "pending": "заявка ждёт исполнения — сверка"}.get(r["status"], r.get("text") or r["status"])
                self.journal.r4_update(did, detail=f"{ret}: {t}")
                return {"status": "pending", "text": t}
            self.journal.r4_update(did, status="done", action="open", price=r["price"], qty=r["qty"], fee=r["fee"],
                                   executed_at_ms=now, detail=f"{ret} > 0 — открыта на ${usd:,.2f}{note}")
            return {"status": "done", "action": "open", "position_id": pid}
        pos = held[0]                                                 # target == "out", в рынке — выход по рынку
        self.journal.r4_update(did, state_before=state, position_id=pos["position_id"])
        try:
            r = await leg.close(pos, f"R4 {day_iso(row['week_ms'])}: {ret} ≤ 0 — вне рынка")
        except Exception as e:                                        # noqa: BLE001
            t = f"{getattr(e, 'code', type(e).__name__)}: {e}"[:250]
            self.journal.r4_update(did, detail=f"{ret}: не закрыто — {t}")
            return {"status": "pending", "text": t}
        if r["status"] != "closed":
            t = "закрыто частично — остаток в следующий запуск" if r["status"] == "partial" else "сверка закрытия"
            self.journal.r4_update(did, detail=f"{ret}: {t}")
            return {"status": "pending", "text": t}
        self.journal.r4_update(did, status="done", action="close", price=r["price"], qty=r["qty"], fee=r["fee"],
                               executed_at_ms=now, detail=f"{ret} ≤ 0 — закрыта по рынку{note}")
        return {"status": "done", "action": "close", "position_id": pos["position_id"]}


# ---------------------------------------------------------------------------------------------- карточка
def start_week(rows: list[dict]) -> int | None:
    """Начало проверки площадки: первая неделя, в которой решение исполнено по обеим монетам."""
    weeks = {}
    for r in rows:
        weeks.setdefault(r["week_ms"], {})[r["coin"]] = r
    for w in sorted(weeks):
        if all((weeks[w].get(c) or {}).get("status") == "done" for c in COINS):
            return w
    return None


def card(leg, journal: Journal, marks: dict, now_ms: int, *, auto_exec: bool, unavailable: str | None) -> dict:
    """Карточка экрана «Демосчёт»: состояние по монетам, доходность за 28 дней, результат до/после комиссий и сравнение
    с BTC/ETH 50/50 без изменений с начала проверки."""
    rows = journal.r4_list(leg.venue, limit=400)
    pos = leg.positions() if unavailable is None or rows else []
    taker = leg.taker()
    coins = []
    for c in COINS:
        last = next((r for r in rows if r["coin"] == c), None)
        used = next((r for r in rows if r["coin"] == c and r["ret28"] is not None), None)
        held = [p for p in pos if p["coin"] == c and p["status"] == "open"]
        flight = [p for p in pos if p["coin"] == c and p["status"] in IN_FLIGHT]
        bid = marks.get(c)
        cur = None
        if held:
            p = held[0]
            gross = p["qty"] * bid - p["cost"] if bid is not None else None
            cur = {"position_id": p["position_id"], "qty": p["qty"], "entry": p["entry"], "mark_bid": bid,
                   "gross_usd": round(gross, 2) if gross is not None else None,
                   "net_usd": round(gross - p["entry_fee"] - p["qty"] * bid * taker, 2) if gross is not None else None,
                   "opened_at_ms": p["opened_at_ms"]}
        coins.append({"coin": c, "state": "pending" if flight else ("in" if held else "out"),
                      "ret28": used["ret28"] if used else None, "sun_ms": used["sun_ms"] if used else None,
                      "target": used["target"] if used else None, "position": cur,
                      "last": {k: last[k] for k in ("week_ms", "action", "status", "detail", "executed_at_ms")}
                      if last else None})
    closed = [p for p in pos if p["status"] == "closed" and p["net"] is not None]
    real_g = sum(p["gross"] or 0 for p in closed)
    real_n = sum(p["net"] for p in closed)
    fees = sum(p["entry_fee"] + p["exit_fee"] for p in closed)
    un_g = [c["position"]["gross_usd"] for c in coins if c["position"]]
    un_n = [c["position"]["net_usd"] for c in coins if c["position"]]
    priced = all(v is not None for v in un_g)
    pnl = {"realized_gross_usd": round(real_g, 2), "realized_net_usd": round(real_n, 2), "fees_usd": round(fees, 2),
           "gross_usd": round(real_g + sum(un_g), 2) if priced else None,
           "net_usd": round(real_n + sum(un_n), 2) if priced else None,
           "open_fees_usd": round(sum(p["entry_fee"] for p in pos if p["status"] == "open"), 2),
           "fees_total_usd": round(fees + sum(p["entry_fee"] for p in pos if p["status"] == "open"), 2),
           "closed": len(closed)}
    sw = start_week(rows)
    bench = None
    if sw is not None:
        st_rows = {r["coin"]: r for r in rows if r["week_ms"] == sw}
        budget = float(st_rows[COINS[0]]["budget_usd"] or 0)
        if all(marks.get(c) for c in COINS) and budget > 0:
            g = sum(budget / 2 * (marks[c] / float(st_rows[c]["close_sun"]) - 1) for c in COINS)
            bench = {"start_week_ms": sw, "budget_usd": budget, "gross_usd": round(g, 2),
                     "net_usd": round(g - budget * taker - (budget + g) * taker, 2),
                     "text": "BTC/ETH 50/50 от закрытия воскресенья первой недели, без изменений; «после комиссий» — "
                             "вход и выход по тарифу площадки"}
        else:
            bench = {"start_week_ms": sw, "budget_usd": budget, "gross_usd": None, "net_usd": None,
                     "text": "нет свежей котировки — сравнение недоступно"}
    decided = [r["decided_at_ms"] for r in rows if r["ret28"] is not None]
    return {"title": TITLE, "hypothesis": HYPOTHESIS, "rule": RULE_TEXT, "eval_not_before": EVAL_NOT_BEFORE,
            "venue": leg.venue, "venue_name": leg.name, "configured": unavailable is None, "text": unavailable,
            "auto_exec": bool(auto_exec), "taker_pct": round(taker * 100, 3), "coins": coins, "pnl": pnl,
            "bench": bench, "start_week_ms": sw, "last_decision_ms": max(decided) if decided else None,
            "next_decision_ms": next_decision_ms(now_ms),
            "decisions": [{k: r[k] for k in ("week_ms", "coin", "ret28", "target", "action", "status", "detail",
                                             "price", "qty", "fee", "executed_at_ms")} for r in rows[:12]]}
