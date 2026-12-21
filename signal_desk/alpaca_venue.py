"""Вторая демоплощадка терминала: криптовалюты Alpaca на paper-счёте владельца (комиссия 0,25% taker против 1,20%
у Gemini).

Монеты — все торгуемые пары Alpaca к USD (ответ /v2/assets 2026-12-11: 36 пар) без стейблкоинов (USDC, USDT, USDG) и
токена золота (PAXG) — 32 монеты; порядок — медианный суточный оборот на площадке Alpaca за 30 дней (2026-12-11).
Оборот площадки Alpaca невелик: больше $25 тыс. за сутки в замере только у BTC, ETH, SOL, XRP — правило «тонкий рынок»
(`universe.MIN_LIQ_USD`) то же, что у Gemini, поэтому демосделки реально возможны в основном по ним; анализ — по всем.

Данные: свечи 1H, 4H (свечи Alpaca 4Hour, UTC 00/04/…), 1D и стакан — brokers.alpaca.crypto.CryptoData. Свечи
держатся в памяти процесса (`BarStore`): после запуска история загружается постепенно (`BACKFILL_PER_TICK` монет за
минуту), дальше раз в час догружаются только новые свечи одним запросом на все монеты.

Демосделки — по тем же зарегистрированным правилам и настройкам владельца, что у Gemini (docs/DEMO_FORWARD_PREREG.md),
но настоящими заявками на paper-счёте Alpaca (brokers.alpaca.crypto.CryptoPaper). Лимиты (сумма сделки, число
открытых позиций, дневной убыток, общий объём не больше капитала Safety Engine) считаются отдельно для этой площадки.
Стоп и цель проверяются каждую минуту по лучшей цене стакана (bid) — между проверками цена может уйти дальше
стопа; выход — продажей по рынку. Через 48 свечей без стопа и цели — выход по рынку (как у Gemini).
"""
from __future__ import annotations

import logging
import threading
import time

from brokers.alpaca import crypto as AC
from market_data import source_policy
from signal_desk import engine, strategies, tfview, universe
from signal_desk.scanner import (BATCH, CHASE_ATR, START_DELAY_MS, SCAN_TFS, Terminal, book_limits, position_id,
                                 settings, setup_id, tf_summary)

log = logging.getLogger(__name__)
VENUE, NAME = "alpaca", "Alpaca"
COINS = ("BTC", "ETH", "SOL", "XRP", "LINK", "UNI", "BCH", "ADA", "LTC", "HYPE", "AAVE", "AVAX", "DOT", "DOGE", "ONDO",
         "PEPE", "ARB", "CRV", "BAT", "RENDER", "SKY", "SHIB", "FIL", "XTZ", "YFI", "LDO", "GRT", "TRUMP", "BONK",
         "SUSHI", "WIF", "POL")
SYMBOLS = tuple(c + "/USD" for c in COINS)
HISTORY_BARS = 420                      # глубина загрузки по каждому таймфрейму (анализ берёт последние 400)
BACKFILL_PER_TICK = 3                   # монет за минуту при первой загрузке (≈ 13 запросов на монету)
MAX_SPREAD_BPS = 100.0
ACTIVE = ("pending", "unknown", "open", "closing", "closing_unknown")
#: правило распределения R4 (signal_desk.trend_r4): свой бюджет и учёт; без стопа и цели — сканер его позиции не трогает
R4_STRATEGY = "trend_btc_eth_w28"
SOURCE_TEXT = "Alpaca Crypto (площадка Alpaca) · личный режим владельца · только закрытые свечи"
EXIT_NOTE = ("стоп и цель проверяются раз в минуту по лучшей цене покупателя; между проверками цена может уйти "
             "дальше стопа; выход — продажей по рынку")


def symbol(raw: str) -> str:
    """BTC, btc/usd, BTCUSD, BTC-USD → BTC/USD; монета не из списка — ValueError."""
    s = str(raw or "").upper().replace("-", "/").strip()
    if "/" not in s:
        s = s[:-3] if s.endswith("USD") and s[:-3] in COINS else s
        s += "/USD"
    if s not in SYMBOLS:
        raise ValueError(f"монета {raw}: нет пары Alpaca к USD в списке терминала")
    return s


def base(sym: str) -> str:
    return sym.split("/")[0]


def fee_taker() -> float:
    from economics.fees import ALPACA_CRYPTO
    return float(ALPACA_CRYPTO.base.taker)


def _boundary(now_ms: int, tf: str) -> int:
    """Начало последней ЗАКРЫТОЙ свечи таймфрейма с учётом задержки публикации."""
    step = engine.TF_MS[tf]
    b = (now_ms - START_DELAY_MS) // step * step
    return b - step


class BarStore:
    """Свечи Alpaca в памяти процесса: {(символ, тф): {open_ms: row}}; общая для графика и обхода."""
    KEEP = 2000

    def __init__(self):
        self._lock = threading.Lock()
        self._bars: dict[tuple, dict] = {}
        self._ready: set[str] = set()
        self._synced: dict[str, int] = {}                    # тф → граница последней общей догрузки

    def reset(self) -> None:
        with self._lock:
            self._bars.clear()
            self._ready.clear()
            self._synced.clear()

    def rows(self, sym: str, tf: str) -> list:
        with self._lock:
            d = self._bars.get((sym, tf)) or {}
            return [d[k] for k in sorted(d)]

    def merge(self, sym: str, tf: str, rows: list) -> None:
        with self._lock:
            d = self._bars.setdefault((sym, tf), {})
            for r in rows:
                d[int(r[0])] = r
            if len(d) > self.KEEP:
                for k in sorted(d)[:len(d) - self.KEEP]:
                    del d[k]

    def is_ready(self, sym: str) -> bool:
        return sym in self._ready

    def ready(self) -> list:
        return [s for s in SYMBOLS if s in self._ready]

    def backfill(self, data: AC.CryptoData, sym: str, now_ms: int) -> None:
        for tf in ("1h", "4h"):
            got = data.bars([sym], tf, now_ms - HISTORY_BARS * engine.TF_MS[tf])
            self.merge(sym, tf, got.get(sym, []))
        with self._lock:
            self._ready.add(sym)
            for tf in ("1h", "4h"):
                self._synced.setdefault(tf, _boundary(now_ms, tf))

    def refresh(self, data: AC.CryptoData, now_ms: int, *, backfill: int = BACKFILL_PER_TICK,
                symbols=SYMBOLS) -> dict:
        """Догрузить новые свечи всех готовых монет и загрузить историю ещё `backfill` монет. Возвращает сводку."""
        out = {"backfilled": [], "synced": [], "errors": {}}
        # 1D — одним запросом на все монеты (история ≈ 2 страницы)
        b1d = _boundary(now_ms, "1d")
        if self._synced.get("1d", -1) < b1d:
            start = (now_ms - HISTORY_BARS * engine.TF_MS["1d"] if "1d" not in self._synced
                     else self._synced["1d"] - 2 * engine.TF_MS["1d"])
            try:
                got = data.bars(list(symbols), "1d", start)
                for s, rows in got.items():
                    self.merge(s, "1d", rows)
                self._synced["1d"] = b1d
                out["synced"].append("1d")
            except Exception as e:                                    # noqa: BLE001 — повтор в следующую минуту
                out["errors"]["1d"] = f"{type(e).__name__}: {e}"[:200]
        ready = [s for s in symbols if s in self._ready]
        for tf in ("1h", "4h"):
            b = _boundary(now_ms, tf)
            if ready and self._synced.get(tf, b) < b:
                start = max(now_ms - HISTORY_BARS * engine.TF_MS[tf], self._synced[tf] - 2 * engine.TF_MS[tf])
                try:
                    got = data.bars(ready, tf, start)
                    for s, rows in got.items():
                        self.merge(s, tf, rows)
                    self._synced[tf] = b
                    out["synced"].append(tf)
                except Exception as e:                                # noqa: BLE001
                    out["errors"][tf] = f"{type(e).__name__}: {e}"[:200]
        if "1d" in self._synced:
            for s in [s for s in symbols if s not in self._ready][:backfill]:
                try:
                    self.backfill(data, s, now_ms)
                    out["backfilled"].append(s)
                except Exception as e:                                # noqa: BLE001
                    out["errors"][s] = f"{type(e).__name__}: {e}"[:200]
        out["ready"] = len([s for s in symbols if s in self._ready])
        return out


STORE = BarStore()
FAST_TF = "15m"
#: монеты виртуальных фьючерсов разбираются отдельно от обхода площадки Alpaca: 15M, 4H и 1D по данным фьючерсного
#: контура (Kraken, резерв — Alpaca, signal_desk.kraken_public). Разбор пишется в coin_fast и для автоторговли
#: перекрывает разбор обхода (futures_auto.coins_state). Обход площадки Alpaca и paper-счёт Alpaca его не используют.
FAST_TFS = ("15m", "4h", "1d")
FAST_WAIT_MS = 5 * 60_000               # столько ждём опоздавшую свечу, потом берём то, что есть
FSTORE = BarStore()                     # свечи основного источника фьючерсного контура (Kraken), отдельно от STORE


def scan_fast(journal, data, store: BarStore, now_ms: int, *, tfs=FAST_TFS) -> dict:
    """Разбор монет виртуальных фьючерсов после каждой закрытой свечи 15M, 4H и 1D — для автоторговли.

    `data` — источник фьючерсного контура (kraken_public.Feed: Kraken, резерв Alpaca) или любой объект с bars и
    orderbooks. Свечи основного источника копятся в `store`; если основной источник по монете не ответил, история
    берётся из резерва целиком, разбирается отдельно (в хранилище не смешивается) и помечается источником —
    автоторговля по такому разбору новых сделок не открывает. Издержки — по профилю виртуальных фьючерсов."""
    from signal_desk import futures as F
    from signal_desk import kraken_public as KP
    primary = getattr(data, "primary", None)
    have = journal.fast_states()
    out: dict = {"status": "skipped", "coins": {}}
    books = None
    fee = None
    for tf in tfs:
        step, b = engine.TF_MS[tf], _boundary(now_ms, tf)
        done = store._synced.get(tf, -1)  # noqa: SLF001
        if done >= b:
            continue
        out["status"] = "ok"
        if books is None:
            try:
                books = data.orderbooks(F.SYMBOLS)
            except Exception as e:                                # noqa: BLE001 — без стакана: спред — предположение
                log.warning("фьючерсы: котировки не получены (%s): %s", type(e).__name__, str(e)[:200])
                books = {}
            fee = F.fee_profiles()[F.FuturesSim(journal).settings()["profile"]].taker
        got: dict = {}
        for s in F.SYMBOLS:                                       # с последней своей свечи: дыра не возникает
            rows = store.rows(s, tf)
            start = rows[-1][0] - step if rows else now_ms - HISTORY_BARS * step
            got.update(data.bars([s], tf, start))
        for s, rows in got.items():
            store.merge(s, tf, rows)
        miss = [s for s in F.SYMBOLS if s not in got] if primary else []
        fb = {}
        if miss and hasattr(data, "fallback_bars"):
            try:
                fb = data.fallback_bars(miss, tf, now_ms - HISTORY_BARS * step)
            except Exception as e:                                # noqa: BLE001 — резерв тоже недоступен
                log.warning("фьючерсы: резерв свечей %s не получен (%s): %s", tf, type(e).__name__, str(e)[:200])
        complete = not miss
        for s in F.SYMBOLS:
            src = "alpaca" if s in fb else (primary or "alpaca")
            rows = fb.get(s) or ([] if s in miss else store.rows(s, tf))
            close = rows[-1][0] + step if rows else 0
            if s not in miss:
                complete &= close >= b + step
            last = ((have.get(s) or {}).get(tf) or {}).get("last_close_ms") or 0
            if not rows or (close <= last and ((have.get(s) or {}).get(tf) or {}).get("data_source") == src):
                continue
            sp = (books.get(s) or {}).get("spread_bps")
            if sp is not None and sp > MAX_SPREAD_BPS:
                sp = None                                         # сбой стакана: в издержки не берём
            text = (KP.SOURCE_TEXT[src] + ("" if not primary or src == primary else " · резерв: Kraken не ответил")
                    if primary else SOURCE_TEXT)
            a = tfview.analyze(s, tf, rows, now_ms=now_ms, spread_bps=sp,
                               spread_source="live" if sp is not None else "assumption", fee=fee,
                               venue="Виртуальные фьючерсы (демо)", source=text)
            journal.put_fast(s, tf, close, {**tf_summary(a), "data_source": src, "source": text})
            out["coins"].setdefault(s, {})[tf] = a["status"]
        if complete or now_ms - (b + step) >= FAST_WAIT_MS:
            with store._lock:  # noqa: SLF001
                store._synced[tf] = b  # noqa: SLF001
    return out


def snapshot_from(store: BarStore, sym: str, book: dict | None, now_ms: int, errors: dict | None = None) -> dict:
    rows = {tf: store.rows(sym, tf) for tf in ("1h", "4h", "1d")}
    quote = ({"bid": book["bid"], "ask": book["ask"], "last": None, "received_at": book.get("t_ms")}
             if book else None)
    return {"symbol": sym, "rows": rows, "spread_bps": book["spread_bps"] if book else None, "quote": quote,
            "fetched_at_ms": now_ms, "errors": errors or {}, "retried": {}, "source": "alpaca_crypto"}


def analyze_tf(sym: str, tf: str, rows: list, now_ms: int, spread_bps: float | None) -> dict:
    return tfview.analyze(sym, tf, rows, now_ms=now_ms, spread_bps=spread_bps,
                          spread_source="live" if spread_bps is not None else "assumption", tradable=True,
                          fee=fee_taker(), venue="Alpaca Crypto",
                          source=SOURCE_TEXT + (" · 4H — свечи Alpaca 4Hour" if tf == "4h" else ""))


def ledger_summary(journal, now_ms: int, *, r4: bool = False) -> dict:
    """Итоги демосчёта Alpaca по журналу позиций (деньги — по фактическим исполнениям). `r4=False` — сценарии и
    ручные сделки терминала; `r4=True` — только проверка вперёд R4 (отдельный бюджет и лимиты)."""
    rows = [p for p in journal.apos_list(limit=5000) if (p["strategy"] == R4_STRATEGY) == r4]
    day = now_ms // 86_400_000 * 86_400_000
    closed = [p for p in rows if p["status"] == "closed" and p["net_usd"] is not None]
    return {"open": [p for p in rows if p["status"] in ACTIVE], "closed": closed,
            "realized_usd": round(sum(p["net_usd"] for p in closed), 2),
            "gross_usd": round(sum(p["gross_usd"] or 0 for p in closed), 2),
            "fees_usd": round(sum((p["entry_fee"] or 0) + (p["exit_fee"] or 0) for p in closed), 2),
            "today_usd": round(sum(p["net_usd"] for p in closed if (p["closed_at_ms"] or 0) >= day), 2)}


def executor(journal, env=None):
    """Исполнитель paper-счёта или None, если не настроено (ключей нет / выключено)."""
    try:
        return AC.CryptoPaper.from_env(journal, fee_taker=fee_taker(), env=env)
    except (AC.NotConfigured, PermissionError):
        return None


class AlpacaTerminal(Terminal):
    VENUE, NAME = VENUE, NAME

    def __init__(self, owner: int, *, journal=None, data: AC.CryptoData | None = None, executor_=None,
                 store: BarStore | None = None, clock=time.time, env=None):
        super().__init__(owner, journal=journal, adapter=None, paper_factory=None, clock=clock)
        self.data = data or AC.CryptoData(clock=clock)
        self.store = store or STORE
        self.env = env
        self._exec, self._exec_built = executor_, executor_ is not None
        self._books: dict = {}
        self._book_err: dict = {}

    # ------------------------------------------------------------------ площадка
    def symbols(self) -> tuple:
        return SYMBOLS

    def is_live(self, sym: str) -> bool:
        return sym in SYMBOLS

    def base(self, sym: str) -> str:
        return base(sym)

    def demo_coins(self, st: dict) -> list:
        return st["alpaca_coins"]

    def executor(self):
        if not self._exec_built:
            self._exec, self._exec_built = executor(self.journal, self.env), True
        return self._exec

    def can_execute(self) -> str | None:
        if self.executor() is None:
            return AC.status(self.env)["text"]
        return None

    def due(self, now_ms: int) -> list[str]:
        return [s for s in super().due(now_ms) if self.store.is_ready(s)]

    async def snapshot(self, sym: str, *, use_cache: bool = False) -> dict:
        return snapshot_from(self.store, sym, self._books.get(sym), self._now_ms(), self._book_err)

    def analyze(self, sym: str, snap: dict) -> dict:
        now, sp = self._now_ms(), snap.get("spread_bps")
        return {tf: analyze_tf(sym, tf, snap["rows"].get(tf, []), now, sp) for tf in SCAN_TFS}

    # ------------------------------------------------------------------ обход
    async def scan(self, max_coins: int = BATCH) -> dict:
        now = self._now_ms()
        with source_policy.owner_scope(self.owner):
            sync = self.store.refresh(self.data, now)
            todo = self.due(now)[:max_coins]
            self._books, self._book_err = {}, {}
            if todo:
                try:
                    self._books = self.data.orderbooks(todo)
                except Exception as e:                                # noqa: BLE001 — без стакана: спред — предположение
                    self._book_err = {"quote": f"{type(e).__name__}: {e}"[:200]}
            from signal_desk import risk as RK
            RK.refresh_alpaca_mark(self.journal, self.data)          # оценка для лимитов второго счёта
            out = {"status": "ok" if todo else "skipped", "venue": VENUE, "sync": sync, "coins": {}}
            st = settings(self.journal)
            for s in todo:
                try:
                    out["coins"][s] = await self.scan_coin(s, now, st)
                except Exception as e:                                # noqa: BLE001
                    out["coins"][s] = {"error": f"{type(e).__name__}: {e}"[:300]}
            try:
                from signal_desk import kraken_public as KP
                out["fast"] = scan_fast(self.journal, KP.Feed(alpaca=self.data), FSTORE, now)
            except Exception as e:                                    # noqa: BLE001 — повтор в следующую минуту
                log.warning("разбор 15M не выполнен (%s): %s", type(e).__name__, str(e)[:200])
                out["fast"] = {"error": f"{type(e).__name__}: {e}"[:300]}
            out["exits"] = await self.time_exits()
        return out

    async def run(self, max_coins: int = BATCH) -> dict:
        return await self.scan(max_coins)

    # ------------------------------------------------------------------ демосделки
    def _open_positions(self) -> list[dict]:
        return [p for p in self.journal.apos_list(ACTIVE) if p["strategy"] != R4_STRATEGY]

    def _own_unrealized(self) -> float:
        """Нереализованный результат всех открытых позиций Alpaca по свежим BID; нет котировки — открытие запрещено."""
        from signal_desk import risk as RK
        return RK.alpaca_unrealized(self.journal, RK.alpaca_open_bids(self.journal, self.data), fee_taker())

    def limits_reason(self, st: dict, usd: float) -> str | None:
        """Лимиты Safety Engine для площадки Alpaca (отдельно от виртуального счёта Gemini)."""
        lim = book_limits(self.journal)
        led = ledger_summary(self.journal, self._now_ms())
        if len(led["open"]) >= int(st["max_open"]):
            return f"лимит открытых позиций Alpaca: {len(led['open'])} из {int(st['max_open'])}"
        if led["today_usd"] <= -float(st["daily_loss"]):
            return f"дневной убыток Alpaca ${-led['today_usd']:.2f} ≥ ${float(st['daily_loss']):.2f} — новые сделки не открываются"
        if sum(float(p["usd"]) for p in led["open"]) + usd > lim.capital_usd:
            return f"общий объём позиций Alpaca превысил бы капитал Safety Engine ${lim.capital_usd:,.0f}"
        if usd > lim.max_position_usd:
            return f"сумма ${usd:,.0f} больше лимита позиции ${lim.max_position_usd:,.0f}"
        return None

    def book_reason(self, sym: str) -> tuple[str | None, dict | None]:
        b = self._books.get(sym)
        lim = book_limits(self.journal)
        if not b:
            return "нет стакана Alpaca — цену исполнения не проверить", None
        if b.get("t_ms") is None or self._now_ms() - int(b["t_ms"]) > lim.max_quote_age_sec * 1000:
            return "котировка Alpaca устарела — заявка не отправляется", None
        if b["spread_bps"] > MAX_SPREAD_BPS:
            return f"спред {b['spread_bps'] / 100:.2f}% шире 1%", None
        return None, b

    def gate(self, sym: str, tf: str, r: dict, a: dict, liq: float | None, st: dict) -> str | None:
        from signal_desk import risk as RK
        why = RK.exec_block_reason(tf, sym)                   # единая политика демоисполнения (4H/1D, BTC/ETH/SOL/XRP)
        if why:
            return why
        return super().gate(sym, tf, r, a, liq, st)

    async def execute_setup(self, sym: str, tf: str, r: dict, a: dict, liq: float | None, st: dict) -> dict:
        sid = setup_id({**r, "symbol": sym, "tf": tf, "bar_close_ms": a["last_close_ms"]})
        out = {"setup_id": sid, "strategy": r["strategy"], "tf": tf}
        why = self.gate(sym, tf, r, a, liq, st)
        if why:
            return {**out, "status": "skipped", "text": why}
        if any(p["symbol"] == sym for p in self._open_positions()):
            return {**out, "status": "skipped", "text": "по монете уже есть открытая демопозиция Alpaca"}
        why = self.limits_reason(st, float(st["usd"]))
        why, book = (why, None) if why else self.book_reason(sym)
        if why:
            return {**out, "status": "skipped", "text": why}
        if not self.claim(sid, sym, tf, r, a, st):
            return {**out, "status": "duplicate", "text": "сценарий уже обработан"}
        entry, stop, take = float(r["entry"]), float(r["stop"]), float(r["take"])
        ask, atr = float(book["ask"]), float(a.get("atr") or 0)
        t = None
        if ask >= entry + CHASE_ATR * atr:
            t = f"цена {ask:.6g} ушла выше {entry + CHASE_ATR * atr:.6g} — не догонять"
        elif ask <= stop:
            t = f"цена {ask:.6g} уже ниже стопа {stop:.6g}"
        else:
            rr = (take - ask) / (ask - stop)
            cost = (fee_taker() + book["spread_bps"] / 2e4) * (ask + take)
            if rr < engine.min_rr():
                t = f"по текущей цене {ask:.6g} R:R {rr:.2f} ниже {engine.min_rr():.1f} — не открыто"
            elif st["cost_filter"] == "gemini" and take - ask <= cost:
                t = f"по текущей цене {ask:.6g} цель не покрывает комиссию Alpaca"
        if t:
            self.journal.demo_set(sid, "cancelled", t, closed=True)
            return {**out, "status": "cancelled", "text": t}
        pid = position_id(sid).replace("pp_tm_", "ap_tm_")
        from signal_desk import risk as RK
        res_id = None
        try:
            res_id = RK.manager(self.journal).reserve(contour="terminal", account="alpaca", symbol=sym,
                                                      usd=float(st["usd"]), own_unrealized=self._own_unrealized(),
                                                      position_id=pid)
            with source_policy.owner_scope(self.owner):
                res = self.executor().open(position_id=pid, symbol=sym, usd=float(st["usd"]), stop=stop, take=take,
                                           strategy=r["strategy"], version=f"{r['version']}-{tf}", tf=tf, setup_id=sid,
                                           deadline_ms=a["last_close_ms"] + strategies.MAX_HOLD * engine.TF_MS[tf],
                                           reason=f"сценарий {sid}")
        except Exception as e:                                        # noqa: BLE001 — отказ фиксируется в журнале
            t = f"{getattr(e, 'code', type(e).__name__)}: {e}"[:300]
            RK.manager(self.journal).settle(res_id, pid, t)
            self.journal.demo_set(sid, "rejected", t, closed=True)
            return {**out, "status": "rejected", "text": t}
        RK.manager(self.journal).settle(res_id, pid, res.get("status", ""))
        if res["status"] == "rejected":
            self.journal.demo_set(sid, "rejected", res.get("text", "заявка не исполнена"), pid, closed=True)
            return {**out, "status": "rejected", "text": res.get("text", "")}
        if res["status"] == "open":
            t = (f"открыта на Alpaca Paper: {res['qty']:.6g} по {res['price']:.6g}, комиссия ${res['fee']:.2f} "
                 f"({res['fee_source']}); стоп {stop:.6g}, цель {take:.6g}")
        else:
            t = "заявка отправлена на Alpaca Paper, исполнение сверяется"
        self.journal.demo_set(sid, "opened", t, pid)
        return {**out, "status": "opened", "text": t, "position_id": pid}

    async def time_exits(self) -> dict:
        """Сверка заявок, стоп/цель по стакану (bid) и выход по сроку; сделки по сценариям синхронизируются с журналом."""
        ex = self.executor()
        active = self.journal.apos_list(ACTIVE)
        if not active:
            return {"checked": 0}
        if ex is None:
            return {"checked": len(active), "status": "не настроено", "text": AC.status(self.env)["text"]}
        out = {"checked": len(active), "closed": [], "errors": []}
        with source_policy.owner_scope(self.owner):
            out["reconcile"] = ex.reconcile()["reconciled"]
            opened = self.journal.apos_list(("open",))
            books = {}
            try:
                books = self.data.orderbooks(sorted({p["symbol"] for p in opened})) if opened else {}
            except Exception as e:                                    # noqa: BLE001 — без стакана: только срок
                out["errors"].append(f"стакан: {e}"[:200])
            now = self._now_ms()
            for p in opened:
                b = books.get(p["symbol"])
                why = None
                if not (float(p["stop"] or 0) > 0 and float(p["take"] or 0) > 0) and not p["deadline_ms"]:
                    continue                                          # распределение R4: без стопа, цели и срока
                if p["deadline_ms"] and now >= int(p["deadline_ms"]):
                    why = f"срок сценария {strategies.MAX_HOLD} свечей {str(p['tf'] or '').upper()}".strip()
                elif b and b.get("t_ms") and now - int(b["t_ms"]) <= 120_000:
                    if b["bid"] <= float(p["stop"]):
                        why = f"стоп: лучшая цена покупателя {b['bid']:.6g} ≤ {float(p['stop']):.6g}"
                    elif b["bid"] >= float(p["take"]):
                        why = f"цель: лучшая цена покупателя {b['bid']:.6g} ≥ {float(p['take']):.6g}"
                if not why:
                    continue
                try:
                    r = ex.close(p["position_id"], why)
                    out["closed"].append((p["position_id"], r["status"]))
                except Exception as e:                                # noqa: BLE001 — повтор в следующую минуту
                    out["errors"].append(f"{p['position_id']}: {e}"[:200])
        links = self.journal.demo_by_position()
        for p in self.journal.apos_list(("closed", "rejected"), limit=200):
            link = links.get(p["position_id"])
            if link and link["status"] == "opened":
                if p["status"] == "closed":
                    self.journal.demo_set(link["setup_id"], "closed", p.get("exit_reason") or "закрыта", closed=True)
                else:
                    self.journal.demo_set(link["setup_id"], "rejected", p.get("detail") or "заявка не исполнена",
                                          closed=True)
        return out

    def cycle(self) -> dict:
        import asyncio
        from market_data.transport import run_io
        return run_io(self.run())
