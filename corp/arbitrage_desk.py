"""Аналитик арбитража как сотрудник оркестратора: workflow `arbitrage_watch` (только владелец, личный режим).

Одна задача `arbitrage_watch` (market_research.arbitrage_analyst) делает короткое наблюдение на РЕАЛЬНЫХ стаканах:
- межбиржевое Gemini ↔ Binance.US (BTC/USD, ETH/USD) — economics/xex_watch.py;
- треугольные циклы внутри Gemini — economics/tri_watch.py.

Сохраняются только сводки: расхождения в б.п., доли, окна и их длительности. Цены и стаканы не сохраняются и не
показываются. Ничего не отправляется на биржи. Отсутствие возможностей — нормальный результат, а не ошибка.
"""
from __future__ import annotations

import asyncio
import time

AGENT_ID = "market_research.arbitrage_analyst"
XEX_SYMBOLS = ("BTCUSD", "ETHUSD")
DEFAULTS = {"xex_polls": 6, "tri_polls": 3, "interval_s": 10.0, "tri_quote_usd": 100.0}
LIMITS = {"xex_polls": 30, "tri_polls": 10}
NOTE = ("Наблюдение на реальных стаканах (личный режим): цены не сохраняются; исполнение не гарантировано; "
        "реальных сделок нет. Отсутствие возможностей — нормальный результат.")


def _unavailable(reason: str) -> dict:
    return {"agent": AGENT_ID, "status": "unavailable", "reason": reason[:300], "trading_permission": "none"}


def _split(sym: str) -> tuple[str, str]:
    for q in ("USD", "BTC", "ETH"):
        if sym.endswith(q) and len(sym) > len(q):
            return sym[:-len(q)], q
    raise ValueError(sym)


class ArbitrageDesk:
    def __init__(self, *, fetchers=None, sleep=time.sleep):
        """fetchers(owner) → (fetch_xex, fetch_tri, close) — подмена сети в тестах."""
        self.fetchers = fetchers or self._live_fetchers
        self.sleep = sleep

    @staticmethod
    def _live_fetchers(owner: int):
        from economics.tri_watch import PAIRS, symbols_needed, to_book
        from market_data import source_policy
        from market_data.adapters.binance_us import BinanceUSAdapter
        from market_data.adapters.gemini import GeminiAdapter
        from market_data.private import PrivateMarketData
        loop = asyncio.new_event_loop()
        gem = PrivateMarketData({"gemini": GeminiAdapter()})
        bus = BinanceUSAdapter()
        tri_syms = symbols_needed(PAIRS)

        def fetch_xex():
            async def go():
                out = {}
                with source_policy.owner_scope(owner):
                    for s in XEX_SYMBOLS:
                        g = await gem.orderbook(owner, s, 50)
                        out[s] = {"gemini": to_book("gemini", s, s[:-3], "USD", g.bids, g.asks, int(time.time() * 1000)),
                                  "binance_us": await bus.arb_book(s)}
                return out
            return loop.run_until_complete(go())

        def fetch_tri():
            async def go():
                out = {}
                with source_policy.owner_scope(owner):
                    for s in tri_syms:
                        ob = await gem.orderbook(owner, s, 50)
                        b, q = _split(s)
                        out[s] = to_book("gemini", s, b, q, ob.bids, ob.asks, int(time.time() * 1000))
                return out
            return loop.run_until_complete(go())

        def close():
            try:
                loop.run_until_complete(gem.aclose())
                if hasattr(getattr(bus, "t", None), "aclose"):
                    loop.run_until_complete(bus.t.aclose())
            finally:
                loop.close()
        return fetch_xex, fetch_tri, close

    def h_watch(self, ctx) -> dict:
        from economics.arbitrage import LegCosts
        from economics.tri_watch import watch as tri_watch
        from economics.xex_watch import GEMINI_TAKER, watch as xex_watch
        from market_data import rights, source_policy
        from market_data.adapters import binance_us
        owner = ctx.owner_user_id
        if owner is None or not source_policy.owner_scope_allowed(owner):
            return _unavailable("только владелец (личный режим): стаканы Gemini и Binance.US — для личного использования")
        if not rights.allowed("private_research"):
            return _unavailable("режим private_research выключен (market_data.rights)")
        p = {**DEFAULTS, **{k: ctx.input[k] for k in DEFAULTS if ctx.input.get(k) is not None}}
        for k, cap in LIMITS.items():
            p[k] = max(1, min(int(p[k]), cap))
        try:
            fetch_xex, fetch_tri, close = self.fetchers(owner)
        except Exception as e:  # noqa: BLE001 — нет адаптера/политики → честная недоступность
            return _unavailable(f"источники не подключены: {type(e).__name__}: {e}")
        out = {"agent": AGENT_ID, "params": p, "note": NOTE, "trading_permission": "none"}
        try:
            costs = {s: {"gemini": LegCosts(taker_fee=GEMINI_TAKER), "binance_us": binance_us.leg_costs(s)}
                     for s in XEX_SYMBOLS}
            out["cross_exchange"] = xex_watch(fetch_xex, costs, polls=p["xex_polls"], interval_s=p["interval_s"],
                                              sleep=self.sleep)
            out["triangular"] = tri_watch(fetch_tri, polls=p["tri_polls"], interval_s=p["interval_s"],
                                          start_quote=p["tri_quote_usd"], sleep=self.sleep)
        finally:
            close()
        xw, tw = out["cross_exchange"]["windows"], out["triangular"]["windows"]
        errors = out["cross_exchange"]["poll_errors"] + out["triangular"]["poll_errors"]
        polls = p["xex_polls"] + p["tri_polls"]
        out["status"] = "unavailable" if errors >= polls else ("partial" if errors else "ok")
        best = {k: v.get("top_gap_bps_max") for k, v in out["cross_exchange"]["directions"].items()}
        out["text"] = (f"Арбитраж: межбиржевых опросов {p['xex_polls']}, треугольных {p['tri_polls']}, ошибок опроса "
                       f"{errors}. Окон с чистой выгодой: межбиржевых {xw.get('windows', 0)}, треугольных "
                       f"{tw.get('windows', 0)}. Макс. расхождение верха стаканов, б.п.: "
                       + ", ".join(f"{k} {v}" for k, v in best.items()) + ". " + NOTE)
        ctx.limitations = [NOTE]
        ctx.provenance = [{"source": "gemini", "kind": "orderbook_rest"}, {"source": "binance_us",
                                                                          "kind": "orderbook_rest"}]
        return out


def task_specs(params: dict):
    from corp.orchestrator import TaskSpec
    return [TaskSpec("arbitrage_watch", AGENT_ID, priority=5, input=params, max_attempts=1, timeout_s=300)]
