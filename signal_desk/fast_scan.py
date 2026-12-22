"""Обход монет виртуальных фьючерсов по закрытым свечам 5M, 15M, 4H и 1D — для автоторговли агентов.

Два этапа на каждом закрытии свечи:
1. Один запрос котировок по всем монетам списка (kraken_universe). Монета со спредом шире MAX_SPREAD_BPS помечается
   «широкий спред», её свечи на этом проходе не загружаются.
2. По остальным — по одной: свечи → разбор → компактный итог в журнал (coin_fast) → свечи отбрасываются. В памяти
   одновременно только одна монета. Частоту запросов (~1 в секунду) и повторы держит kraken_public.
Таймфрейм обходится только после закрытия своей свечи; 5M — ещё и только если он включён в настройках агентов. Все
проходы идут в одном потоке строго по очереди: 5M, 15M, 4H, 1D. После каждого прохода очередь проверяется заново,
поэтому новая свеча 5M обходится раньше оставшихся 4H и 1D, а два прохода одновременно к Kraken не обращаются. Проходы
одной очереди берут один снимок котировок, пока он не старше BOOKS_TTL_MS. Ход обхода
хранится в журнале: перезапуск не повторяет уже сделанное, прерванный проход продолжается с непройденных монет.
Пока проход таймфрейма не закончен, автоторговля его сценарии не исполняет — сначала собираются все, затем
выбираются лучшие (futures_auto.run).

Если Kraken по монете не ответил, она разбирается по истории резерва (Alpaca, если монета там есть) с пометкой
источника: новых сделок по такому разбору нет. После BREAK_AFTER отказов подряд остаток прохода к Kraken не обращается.
Обход идёт в своём потоке, отдельно от расписания R4 и paper-счёта Alpaca: их проверки он не задерживает.
"""
from __future__ import annotations

import asyncio
import ctypes
import gc
import logging
import sys
import threading
import time

from signal_desk import engine, futures_auto, tfview
from signal_desk import futures as F
from signal_desk import kraken_public as KP
from signal_desk import kraken_universe as KU
from signal_desk.alpaca_venue import HISTORY_BARS, _boundary
from signal_desk.scanner import tf_summary

log = logging.getLogger(__name__)
FAST_TFS = ("5m", "15m", "4h", "1d")     # порядок очереди: короткий сценарий живёт меньше
BOOKS_TTL_MS = 2 * 60_000               # столько один снимок котировок служит проходам одной очереди
MAX_SPREAD_BPS = 25.0                   # шире — монета пропускается на этом проходе
WAIT_MS = 5 * 60_000                    # столько после закрытия свечи ждём опоздавшие монеты
RETRY_MS = 60_000                       # повтор по опоздавшим — не чаще
RUN_CAP_MS = 10 * 60_000                # проход дольше этого считается прерванным (перезапуск процесса)
BREAK_AFTER = 5                         # отказов Kraken подряд — остаток прохода без него
KEEP_FAST_MS = 3 * 86_400_000           # разбор монеты, выбывшей из списка, хранится трое суток
LOOP_SEC, START_SEC = 15, 20
MARKET = "fast_market"                  # снимок котировок последнего обхода
SETUPS = ("LONG SETUP", "SHORT SETUP")
WIDE, NO_QUOTE, OK = "wide", "no_quote", "ok"


def pass_state(j, tf: str) -> dict:
    return (j.get_cache("fast_pass:" + tf) or {}).get("body") or {}


def running(j, tf: str, now_ms: int) -> bool:
    """Идёт ли сейчас обход таймфрейма: его сценарии ещё не все собраны."""
    st = pass_state(j, tf)
    return st.get("status") == "run" and 0 <= now_ms - int(st.get("started_ms") or 0) < RUN_CAP_MS


def reset_running(j) -> None:
    """При запуске процесса: проход, прерванный остановкой прошлого процесса, продолжается сразу."""
    for tf in FAST_TFS:
        st = pass_state(j, tf)
        if st.get("status") == "run":
            j.put_cache("fast_pass:" + tf, int(st["started_ms"]), {**st, "status": "stopped"})


def scan_tfs(j) -> tuple:
    """Таймфреймы обхода: 5M — самый частый — запрашивается, только если агенты им торгуют."""
    return FAST_TFS if "5m" in futures_auto.settings(j)["tfs"] else FAST_TFS[1:]


def due(j, now_ms: int, tfs=FAST_TFS) -> list[str]:
    """Таймфреймы, по которым закрылась новая свеча (или остались опоздавшие монеты)."""
    out = []
    for tf in tfs:
        st, close = pass_state(j, tf), _boundary(now_ms, tf) + engine.TF_MS[tf]
        if int(st.get("close_ms") or 0) >= close:
            if st["status"] == "done" or running(j, tf, now_ms):
                continue
            if st["status"] == "late" and now_ms - int(st.get("finished_ms") or 0) < RETRY_MS:
                continue
        out.append(tf)
    return out


def _change_24h(rows: list, tf: str) -> float | None:
    n = 86_400_000 // engine.TF_MS[tf]
    return round((rows[-1][4] / rows[-1 - n][4] - 1) * 100, 2) if tf == "15m" and len(rows) > n else None


def trim_memory() -> None:
    """Вернуть системе память, освобождённую после прохода (glibc сам держит её у себя)."""
    gc.collect()
    if sys.platform.startswith("linux"):
        try:
            ctypes.CDLL("libc.so.6").malloc_trim(0)
        except (OSError, AttributeError) as exc:
            log.debug("malloc_trim недоступен: %s", exc)


class _Pass:
    """Один проход одного таймфрейма."""

    def __init__(self, j, feed, tf: str, books: dict, market: dict, fee: float, clock, stop):
        self.j, self.feed, self.tf, self.books, self.market = j, feed, tf, books, market
        self.fee, self.clock, self.stop = fee, clock, stop
        self.primary = getattr(feed, "primary", None) or "alpaca"
        self.step = engine.TF_MS[tf]
        self.close = _boundary(self.now(), tf) + self.step
        self.fails = 0

    def now(self) -> int:
        return int(self.clock() * 1000)

    def _primary_rows(self, sym: str) -> list | None:
        """Свечи основного источника; None — не ответил (или уже не отвечает подряд BREAK_AFTER раз)."""
        if self.fails >= BREAK_AFTER:
            return None
        got = self.feed.bars([sym], self.tf, self.now() - HISTORY_BARS * self.step)
        self.fails = 0 if sym in got else self.fails + 1
        if self.fails == BREAK_AFTER:
            log.warning("обход %s: %d отказов источника подряд — остаток прохода без него", self.tf, self.fails)
        return got.get(sym)

    def _fallback_rows(self, sym: str) -> list:
        if not hasattr(self.feed, "fallback_bars"):
            return []
        try:
            return self.feed.fallback_bars([sym], self.tf, self.now() - HISTORY_BARS * self.step).get(sym) or []
        except Exception as e:                                    # noqa: BLE001 — резерв тоже недоступен
            KP._warn("fb:" + self.tf, f"резерв свечей {self.tf} не получен ({type(e).__name__}): {str(e)[:200]}")  # noqa: SLF001
            return []

    def coin(self, sym: str, have: dict) -> str:
        """Разобрать одну монету. Возвращает: ok | setup | same | late | none."""
        rows, src = self._primary_rows(sym), self.primary
        missed = rows is None
        if missed:
            rows, src = self._fallback_rows(sym), "alpaca"
        if not rows:
            return "none"
        close = rows[-1][0] + self.step
        if close <= int(have.get("last_close_ms") or 0) and have.get("data_source") == src:
            return "late" if missed or close < self.close else "same"
        sp = (self.books.get(sym) or {}).get("spread_bps")
        if sp is not None and sp > F.MAX_SPREAD_BPS:
            sp = None                                             # сбой стакана: в издержки не берём
        text = KP.SOURCE_TEXT[src] + (" · резерв: Kraken не ответил" if src != self.primary else "")
        a = tfview.analyze(sym, self.tf, rows, now_ms=self.now(), spread_bps=sp,
                           spread_source="live" if sp is not None else "assumption", fee=self.fee,
                           venue="Виртуальные фьючерсы (демо)", source=text)
        self.j.put_fast(sym, self.tf, close, {**tf_summary(a), "data_source": src, "source": text})
        chg = _change_24h(rows, self.tf)
        if chg is not None and sym in self.market:
            self.market[sym]["chg24h_pct"] = chg
        if missed or close < self.close:
            return "late"
        return "setup" if a["status"] in SETUPS else "ok"

    def run(self, syms: list[str], info: dict) -> dict:
        t0, before = self.now(), dict(KP.KrakenPublic.stats)
        body = {"tf": self.tf, "close_ms": self.close, "status": "run", "started_ms": t0, **info}
        self.j.put_cache("fast_pass:" + self.tf, t0, body)
        have, n = self.j.fast_states(), {"ok": 0, "setup": 0, "same": 0, "late": 0, "none": 0}
        for s in syms:
            if self.stop():
                return {**body, "status": "stopped"}              # остановка процесса: продолжим после запуска
            st = (have.get(s) or {}).get(self.tf) or {}
            if int(st.get("last_close_ms") or 0) >= self.close and st.get("data_source") == self.primary:
                n["same"] += 1                                    # уже разобрана (продолжение прерванного прохода)
                continue
            try:
                n[self.coin(s, st)] += 1
            except Exception:                                     # noqa: BLE001 — одна монета не срывает обход
                log.exception("обход %s: разбор %s не выполнен", self.tf, s)
                n["none"] += 1
        now = self.now()
        done = not (n["late"] or n["none"]) or now - self.close >= WAIT_MS
        body.update(status="done" if done else "late", finished_ms=now, sec=round((now - t0) / 1000, 1),
                    analyzed=n["ok"] + n["setup"] + n["same"], setups=n["setup"], late=n["late"], failed=n["none"],
                    **{k: KP.KrakenPublic.stats[k] - before[k] for k in before})
        self.j.put_cache("fast_pass:" + self.tf, now, body)
        return body


def _market(j, feed, syms: list[str]) -> tuple[dict, dict, list[str]]:
    """Этап 1: один запрос котировок. (котировки, снимок для экранов, монеты, прошедшие фильтр спреда)."""
    primary = getattr(feed, "primary", None) or "alpaca"
    try:
        books = feed.orderbooks(syms)
    except Exception as e:                                        # noqa: BLE001 — без котировок спред — предположение
        log.warning("обход: котировки не получены (%s): %s", type(e).__name__, str(e)[:200])
        books = {}
    prev = (j.get_cache(MARKET) or {}).get("body") or {}
    market, go = {}, []
    for s in syms:
        q = books.get(s)
        live = q is not None and primary == "kraken" and q.get("src") == "kraken"
        state = WIDE if live and q["spread_bps"] > MAX_SPREAD_BPS else NO_QUOTE if books and q is None else OK
        if state == OK:
            go.append(s)
        market[s] = {"state": state, "price": (q or {}).get("last") or ((q["bid"] + q["ask"]) / 2 if q else None),
                     "spread_bps": (q or {}).get("spread_bps"), "vol_usd": round((q or {}).get("vol_usd") or 0) or None,
                     "src": (q or {}).get("src") or primary, "chg24h_pct": (prev.get(s) or {}).get("chg24h_pct")}
    return books, market, go


def scan(j, feed, *, clock=time.time, tfs=None, stop=lambda: False) -> dict:
    """Проходы по таймфреймам, на которых закрылась свеча, — по одному, пока очередь не пуста.
    {"status": ok|skipped, "passes": {тф: итог}}."""
    now = lambda: int(clock() * 1000)  # noqa: E731
    tfs = tfs or scan_tfs(j)
    todo = due(j, now(), tfs)
    if not todo:
        return {"status": "skipped", "passes": {}}
    fee = F.fee_profiles()[F.FuturesSim(j).settings()["profile"]].taker
    out: dict = {"status": "ok", "passes": {}}
    syms, at = KU.symbols(j), None
    try:
        while todo:
            if at is None or now() - at >= BOOKS_TTL_MS:
                (books, market, go), at = _market(j, feed, syms), now()
                j.put_cache(MARKET, now(), market)
            tf = todo[0]
            p = _Pass(j, feed, tf, books, market, fee, clock, stop).run(go, _counts(market, go))
            out["passes"][tf] = p
            log.info("обход монет фьючерсов %s: %s", tf.upper(), describe(p))
            j.put_cache(MARKET, now(), market)                    # теперь и с изменением за 24 ч
            if stop():
                break
            todo = due(j, now(), tfs)
        j.drop_fast(int(time.time() * 1000) - KEEP_FAST_MS)
        futures_auto.prune_marks(j, int(time.time() * 1000))
    finally:
        trim_memory()
    return out


def _counts(market: dict, go: list) -> dict:
    return {"coins": len(market), "passed": len(go), "wide": sum(m["state"] == WIDE for m in market.values()),
            "no_quote": sum(m["state"] == NO_QUOTE for m in market.values())}


def run_once(owner: int, stop=lambda: False) -> dict:
    """Один шаг фонового обхода от имени владельца: список монет раз в сутки и проход, если закрылась свеча."""
    from market_data import source_policy
    from signal_desk.store import Journal
    j = Journal()
    try:
        with source_policy.owner_scope(owner):
            feed = KP.Feed()
            KU.ensure(j, feed.kraken, int(time.time() * 1000))
            return scan(j, feed, stop=stop)
    finally:
        j.close()


def _resume() -> None:
    from signal_desk.store import Journal
    j = Journal()
    try:
        reset_running(j)
    finally:
        j.close()


async def loop(owner: int, stop: threading.Event) -> None:
    """Фоновый обход в отдельном потоке. Сбой прохода не останавливает цикл."""
    await asyncio.sleep(START_SEC)
    await asyncio.to_thread(_resume)
    while not stop.is_set():
        try:
            await asyncio.to_thread(run_once, owner, stop.is_set)
        except Exception:                                         # noqa: BLE001 — повтор на следующем шаге
            log.exception("обход монет фьючерсов не выполнен")
        await asyncio.sleep(LOOP_SEC)


def describe(p: dict) -> str:
    """Итог прохода одной строкой — для лога."""
    return (f"{p['status']}, {p.get('sec', '—')} с, монет {p['coins']}, прошли спред {p['passed']} (широкий {p['wide']}, "
            f"без котировки {p['no_quote']}), разобрано {p.get('analyzed', 0)}, сценариев {p.get('setups', 0)}, опоздали "
            f"{p.get('late', 0)}, без свечей {p.get('failed', 0)}, запросов {p.get('requests', 0)}, ошибок "
            f"{p.get('errors', 0)}, отказов по частоте {p.get('rate_limited', 0)}")
