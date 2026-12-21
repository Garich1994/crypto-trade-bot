"""Автопилот владельца: круглосуточная работа корпорации в личном режиме (виртуальная торговля, без реальных сделок).

Включается одним флагом `CORP_OWNER_AUTOPILOT=1` (и `OWNER_TELEGRAM_IDS`). Что делает в процессе сервера:
- держит поток котировок Gemini WebSocket (личный режим владельца, Market Data Agreement — личное использование);
- по расписанию запускает workflow владельца: `market_review` каждый час, `trading_research` раз в сутки;
- каждую минуту проверяет стоп-лоссы и тейк-профиты виртуальных позиций по живой котировке;
- после закрытия каждой свечи 15M анализирует BTC, ETH, SOL, XRP, DOGE (Signal Desk) и исполняет решения LONG
  по BTC/ETH/SOL в отдельном демоконтуре `signals` (симулятор, реальных заявок нет);
- каждую минуту (`market_scan`) разбирает монеты Gemini (1H/4H/1D) для терминала и исполняет зарегистрированные
  сценарии 4H/1D в том же контуре `signals` (docs/DEMO_FORWARD_PREREG.md); поток котировок — 20 самых торгуемых;
- каждую минуту (`alpaca_scan`) — то же для монет Alpaca (вторая площадка): свечи и стакан Alpaca Crypto, демосделки —
  заявками на paper-счёте Alpaca (только paper-api; без ключей в .env — только анализ), стоп/цель/срок, сверка заявок.
- каждую минуту (`trend_r4`) — проверка вперёд R4 (docs/METHODS_R4_PREREG.md, часть B): тренд BTC/ETH, решение раз в
  неделю после понедельника 00:00 UTC; Gemini — контур `trend` симулятора, Alpaca Paper — paper-счёт (если ключи есть).

Расписание хранится в SQLite и переживает перезапуск; запуск под арендой и с ключом слота (без дублей).
Ошибка одного задания не останавливает другие. Реальных ордеров, ключей и торговых разрешений нет.
"""
from __future__ import annotations

import asyncio
import logging
import os
import threading

from market_data import source_policy

logger = logging.getLogger(__name__)

#: имя → (интервал, с; лимит запусков в сутки)
JOBS = {"market_review": (3600, 30), "trading_research": (24 * 3600, 2), "paper_exits": (60, 1500),
        "news_scan": (12 * 3600, 2), "director_review": (24 * 3600, 2), "global_markets": (12 * 3600, 2),
        "onchain_review": (6 * 3600, 4), "signal_desk": (60, 1500), "market_scan": (60, 1500),
        "alpaca_scan": (60, 1500), "trend_r4": (60, 1500)}


def enabled() -> bool:
    return os.environ.get("CORP_OWNER_AUTOPILOT", "").strip() == "1"


def owner_id() -> int | None:
    from core import roles
    ids = sorted(roles.owner_ids())
    return ids[0] if ids else None


class OwnerAutopilot:
    def __init__(self, runtime, owner: int, *, live=None, paper_factory=None):
        if not source_policy.owner_scope_allowed(owner):
            raise PermissionError("автопилот работает только от имени владельца")
        self.rt, self.owner, self.live = runtime, int(owner), live
        self.paper_factory = paper_factory or (self._default_paper if live is not None else None)
        if self.paper_factory is not None:
            self.rt.trading.paper_factory = self.paper_factory      # исполнение в workflow — по живой котировке

    def _default_paper(self):
        from market_data.adapters.gemini import GeminiAdapter
        from market_data.private import PrivateMarketData
        from private_paper import PrivatePaper
        return PrivatePaper(market=PrivateMarketData({"gemini": GeminiAdapter()}, live=self.live))

    def _slot(self, name: str) -> str:
        return str(int(self.rt.clock() // JOBS[name][0]))

    def run_workflow(self, kind: str) -> dict:
        with source_policy.owner_scope(self.owner):
            sub = self.rt.start(kind, owner_user_id=self.owner, idempotency_key=f"auto:{kind}:{self._slot(kind)}")
            self.rt.drain()
            wf = self.rt.orch.workflow(sub["workflow_id"])
        if wf["status"] != "succeeded":
            raise RuntimeError(f"workflow {sub['workflow_id']}: {wf['status']}")
        return {"workflow_id": sub["workflow_id"], "status": wf["status"]}

    def check_exits(self) -> dict:
        if self.paper_factory is None:
            return {"status": "skipped", "reason": "нет потока котировок — уровни не проверяются"}
        pp = self.paper_factory()

        async def go():
            return {b: await pp.check_exits(self.owner, b) for b in ("experimental", "main", "signals")}
        try:
            with source_policy.owner_scope(self.owner):
                res = asyncio.run(go())
        finally:
            pp.close()
        closed = sum(len(r["closed"]) for r in res.values())
        if closed:
            self.rt.orch.emit("action.recorded", "risk.paper_execution", owner_user_id=self.owner,
                              status="succeeded", payload={"kind": "paper_exits", "closed": closed})
        return res

    def functions(self) -> dict:
        """Каждое задание расписания JOBS получает исполнителя: workflow от имени владельца, кроме проверки уровней."""
        out = {k: (lambda k=k: self.run_workflow(k)) for k in JOBS
               if k not in ("paper_exits", "signal_desk", "market_scan", "alpaca_scan", "trend_r4")}
        out["paper_exits"] = self.check_exits
        out["signal_desk"] = self.signal_cycle
        out["market_scan"] = self.market_scan
        out["alpaca_scan"] = self.alpaca_scan
        out["trend_r4"] = self.trend_r4
        return out

    def trend_r4(self) -> dict:
        """Проверка вперёд R4 (тренд BTC/ETH, решение раз в неделю): Gemini — виртуальный контур `trend`,
        Alpaca Paper — paper-счёт (если ключи заданы). Большую часть минут — только проверка журнала, без сети."""
        from signal_desk.trend_r4 import TrendR4
        r4 = TrendR4(self.owner, paper_factory=self.paper_factory)
        try:
            return r4.cycle()
        finally:
            r4.close()

    def alpaca_scan(self) -> dict:
        """Терминал, вторая площадка: монеты Alpaca (1H/4H/1D), сценарии, демосделки на paper-счёте Alpaca."""
        from signal_desk.alpaca_venue import AlpacaTerminal
        term = AlpacaTerminal(self.owner)
        try:
            return term.cycle()
        finally:
            term.close()

    def market_scan(self) -> dict:
        """Терминал: обход монет Gemini (1H/4H/1D), сценарии, демосделки по зарегистрированным правилам."""
        from signal_desk.scanner import Terminal
        term = Terminal(self.owner, paper_factory=self.paper_factory)
        try:
            return term.cycle()
        finally:
            term.close()

    def signal_cycle(self) -> dict:
        """Анализ графиков после закрытия свечи 15M и демоисполнение решений LONG (контур `signals`)."""
        from signal_desk.desk import SignalDesk
        desk = SignalDesk(self.owner, paper_factory=self.paper_factory)
        try:
            return desk.cycle()
        finally:
            desk.close()


async def start(app) -> None:
    """Запуск из aiohttp on_startup. Без флага — ничего не делает."""
    if not enabled():
        return
    owner = owner_id()
    if owner is None:
        logger.warning("автопилот: OWNER_TELEGRAM_IDS не задан — не запускается")
        return
    from market_data.adapters.gemini import GeminiLiveQuotes
    from signal_desk import universe
    universe.register()
    live = GeminiLiveQuotes(universe.LIVE_SYMBOLS)
    with source_policy.owner_scope(owner):          # контекст владельца копируется в задачу потока
        live.start()
    app["owner_live"] = live
    pilot = OwnerAutopilot(app["corp"], owner, live=live)
    app["owner_autopilot"] = pilot
    app["corp_service"].add_functions(pilot.functions(), JOBS)
    if app.get("corp_loop") is None:
        app["corp_stop"] = asyncio.Event()
        app["corp_loop"] = asyncio.create_task(app["corp_service"].loop(app["corp_stop"]))
    from signal_desk import fast_scan
    app["fast_scan_stop"] = threading.Event()       # обход монет фьючерсов — своим потоком, не в расписании JOBS
    app["fast_scan"] = asyncio.create_task(fast_scan.loop(owner, app["fast_scan_stop"]))
    logger.info("автопилот владельца запущен: %s", ", ".join(JOBS))


async def stop(app) -> None:
    if app.get("fast_scan") is not None:
        app["fast_scan_stop"].set()                 # поток выходит после текущей монеты
        app["fast_scan"].cancel()
    live = app.get("owner_live")
    if live is not None:
        await live.stop()
