"""Сборка виртуальной корпорации: журнал, реестр, хранилище макроданных, HTTP-клиент, оркестратор, координатор.

Все базы — SQLite-файлы в `CORP_DATA_DIR` (по умолчанию data/corp). Новых серверов, очередей и баз нет.
Ни один обработчик не имеет доступа к брокеру, ключам бирж или исполнению ордеров.
"""
from __future__ import annotations

import os
import threading
import time
from datetime import datetime, timezone

from corp import analysts, director, news, onchain, regulatory, validation
from corp.collectors import bls, eurostat, fed, nyfed
from corp.coordinator import Coordinator, build_calendar_report, build_report
from corp.arbitrage_desk import ArbitrageDesk
from corp.global_desk import GlobalDesk
from corp.http import Fetcher, FetchError, QuotaExceeded, TemporaryFetchError
from corp.journal import EventJournal
from corp.macro_store import MacroStore
from corp.market_desk import MarketDesk
from corp.trading_desk import TradingDesk
from corp.orchestrator import Orchestrator, RetryableError, human_gate
from corp.registry import AgentRegistry
from corp.scheduler import Scheduler
from corp.sources import SourceDenied


def _wrap_fetch(fn):
    def run(ctx):
        try:
            return fn(ctx)
        except TemporaryFetchError as e:
            raise RetryableError(str(e)) from None
        except QuotaExceeded as e:
            raise RuntimeError(str(e)) from None
        except FetchError as e:
            raise RuntimeError(str(e)) from None
    return run


class Runtime:
    def __init__(self, data_dir: str | None = None, *, clock=time.time, fetcher: Fetcher | None = None,
                 memory: bool = False, market_desk=None, trading_desk=None):
        self.clock = clock
        d = data_dir or os.environ.get("CORP_DATA_DIR", os.path.join("data", "corp"))
        if not memory:
            os.makedirs(d, exist_ok=True)
        path = (lambda name: ":memory:") if memory else (lambda name: os.path.join(d, name))
        self.data_dir = None if memory else d
        self.journal = EventJournal(path("agent_events.db"), clock=clock)
        self.market = market_desk or MarketDesk(clock=clock)
        self.trading = trading_desk or TradingDesk(market_desk=self.market, clock=clock)
        self.registry = AgentRegistry(path("agent_registry.db"))
        self.store = MacroStore(path("macro.db"))
        self.multi_store = MacroStore(path("multiasset.db"))       # рыночные ряды: облигации, валюты, сырьё
        self.fetcher = fetcher or Fetcher(path("http_quota.db"), clock=clock)
        self.global_desk = GlobalDesk(self)
        self.onchain = onchain.OnchainAnalyst()
        self.arbitrage = ArbitrageDesk()
        self.orch = Orchestrator(path("orchestrator.db"), self.journal, self.registry, self._handlers(), clock=clock)
        self.coordinator = Coordinator(self.orch, self.registry)
        self.scheduler = Scheduler(path("schedule.db"), clock=clock,
                                   journal_emit=lambda et, aid, **kw: self.orch.emit(et, aid, **kw))
        self._run_lock = threading.Lock()

    # ------------------------------------------------------------------ обработчики задач
    def _now_ms(self) -> int:
        return int(self.clock() * 1000)

    def _handlers(self) -> dict:
        def h_bls(ctx):
            if ctx.name == "collect_bls_calendar":            # workflow «календарь»: только ICS (1 запрос)
                try:                                          # Fetcher уже сделал повторы; отказ — честная отметка
                    rep = bls.collect_calendar(self.fetcher, self.store)
                except (TemporaryFetchError, FetchError, QuotaExceeded) as e:
                    return {"source": "bls", "status": "unavailable", "reason": str(e)[:200],
                            "attribution": "Source: U.S. Bureau of Labor Statistics"}
                ctx.provenance = [{"source": "bls", "url": rep.get("url")}]
                return {**rep, "source": "bls", "attribution": "Source: U.S. Bureau of Labor Statistics"}
            year = datetime.fromtimestamp(self.clock(), tz=timezone.utc).year
            rep = bls.collect(self.fetcher, self.store, end_year=year, years=3)
            try:
                rep["calendar"] = bls.collect_calendar(self.fetcher, self.store)
            except (TemporaryFetchError, FetchError, QuotaExceeded) as e:
                rep["calendar"] = {"status": "unavailable", "reason": str(e)}
            ctx.provenance = [{"source": "bls", "url": rep["url"], "fetch_id": rep["fetch_id"],
                               "fetched_ms": rep["fetched_ms"]}]
            return rep

        def h_nyfed(ctx):
            rep = nyfed.collect(self.fetcher, self.store, last_n=60)
            ctx.provenance = [{"source": "nyfed", "url": rep["url"], "fetch_id": rep["fetch_id"],
                               "fetched_ms": rep["fetched_ms"]}]
            return rep

        def h_eurostat(ctx):
            rep = eurostat.collect(self.fetcher, self.store, geo="EA", since="2024-01")
            ctx.provenance = [{"source": "eurostat", "url": rep["url"], "fetch_id": rep["fetch_id"],
                               "fetched_ms": rep["fetched_ms"], "data_version": rep["data_version"]}]
            return rep

        def h_fed(ctx):
            cal = fed.load_calendar(self.store)
            if ctx.name == "load_fomc_calendar":              # без сети: статический календарь FOMC
                cal["attribution"] = "Source: Board of Governors of the Federal Reserve System"
                cal["source"] = "fed_board"
                ctx.provenance = [{"source": "fed_board", "url": cal["url"], "read_on": cal["read_on"]}]
                return cal
            try:
                press = fed.collect_press(self.fetcher)
                cal["press_monetary"] = {"fetched_ms": press["fetched_ms"], "items": press["items"][:10],
                                         "url": press["url"]}
                cal["fetched_ms"] = press["fetched_ms"]
            except (TemporaryFetchError, FetchError, QuotaExceeded) as e:
                cal["press_monetary"] = {"status": "unavailable", "reason": str(e)}
            cal["attribution"] = "Source: Board of Governors of the Federal Reserve System"
            ctx.provenance = [{"source": "fed_board", "url": cal["url"], "read_on": cal["read_on"]}]
            return cal

        def h_macro(ctx):
            as_of = ctx.input.get("as_of_ms") or self._now_ms()
            out = analysts.macro_analyst(self.store, int(as_of), changes_since_ms=ctx.input.get("changes_since_ms"))
            ch = out["changes"]
            if not ch["first_collection"]:                    # уведомления об изменениях — события журнала
                for c in ch["items"][:20]:
                    ctx.emit("data.changed", payload={k: c[k] for k in ("series", "period", "kind", "vintage", "value",
                                                                       "prev_value", "source")})
            ctx.provenance = [i for x in out["indicators"] for i in x.get("inputs", [])]
            ctx.limitations = [out["publication_time_note"]]
            return out

        def h_mi(ctx):
            out = analysts.mi_coordinator(ctx.inputs["macro_analysis"],
                                          crypto_research_available=bool(ctx.input.get("crypto_research_available")))
            ctx.limitations = [m["reason"] for m in out["missing_data"]]
            return out

        def h_validate(ctx):
            if ctx.name == "market_validation":
                return self.market.h_validate(ctx)
            macro, mi = ctx.inputs["macro_analysis"], ctx.inputs["mi_coordination"]
            reports = {k: v for k, v in ctx.inputs.items() if k.startswith(("collect_", "load_"))}
            out = validation.validate(self.store, macro, mi, macro["as_of_ms"], collector_reports=reports)
            ctx.confidence = out["verdict"]
            return out

        def h_risk(ctx):
            if ctx.name == "market_risk":
                return self.market.h_risk(ctx)
            if ctx.name == "strategy_risk":
                return self.trading.h_risk(ctx)
            return validation.risk_review(ctx.inputs["independent_validation"])

        def h_regulatory(ctx):
            try:
                out = regulatory.scan(self.fetcher)
            except (TemporaryFetchError, FetchError, QuotaExceeded, SourceDenied) as e:
                # отказ ленты не останавливает отчёт: раздел помечается как недоступный
                out = {"status": "unavailable", "reason": str(e)[:200], "items": [], "legal_opinion": False,
                       "skipped_regulators": []}
            ctx.provenance = [{"source": "fed_board", "url": regulatory.REGULATORS["fed_board"]["feed"]}]
            ctx.limitations = [regulatory.NOTE]
            return out

        def h_calendar_report(ctx):
            as_of = ctx.input.get("as_of_ms") or self._now_ms()
            return build_calendar_report(self.store, workflow_id=ctx.workflow_id, as_of_ms=int(as_of),
                                         collectors=ctx.inputs)

        def h_report(ctx):
            if ctx.name == "calendar_report":
                return h_calendar_report(ctx)
            if ctx.name == "market_report":
                return self.market.build_report(ctx)
            if ctx.name == "trading_report":
                return self.trading.build_report(ctx)
            risk = ctx.inputs["risk_review"]
            return build_report(risk, workflow_id=ctx.workflow_id, as_of_ms=risk["as_of_ms"],
                                plan_missing=ctx.input.get("plan_missing", []), collectors=risk["collectors"],
                                regulatory=ctx.inputs.get("regulatory_scan"))

        return {"ai_management.ai_director": director.make_handler(self),
                "intelligence.news_analyst": news.make_handler(self),
                "intelligence.onchain_analyst": self.onchain.h_onchain,
                "market_research.arbitrage_analyst": self.arbitrage.h_watch,
                "data_center.bls_collector": _wrap_fetch(h_bls), "data_center.nyfed_collector": _wrap_fetch(h_nyfed),
                "data_center.eurostat_collector": _wrap_fetch(h_eurostat), "data_center.fed_calendar": _wrap_fetch(h_fed),
                "intelligence.macro_analyst": h_macro, "intelligence.market_intelligence_coordinator": h_mi,
                "risk.independent_validator": h_validate, "risk.risk_manager": h_risk,
                "ai_management.ai_coordinator": h_report, "owner_office.owner_approval": human_gate,
                "regulatory.regulatory_monitor": h_regulatory, **self.market.handlers(),
                **self.trading.handlers(), **self.global_desk.handlers(self.market.handlers())}

    # ------------------------------------------------------------------ запуск
    def start_macro_brief(self, *, owner_user_id: int | None, idempotency_key: str | None = None,
                          as_of_ms: int | None = None, require_owner_approval: bool = False) -> dict:
        return self.coordinator.submit("macro_brief", owner_user_id=owner_user_id,
                                       params={"as_of_ms": as_of_ms}, idempotency_key=idempotency_key,
                                       require_owner_approval=require_owner_approval)

    def start(self, kind: str, *, owner_user_id: int | None, idempotency_key: str | None = None,
              as_of_ms: int | None = None, require_owner_approval: bool = False) -> dict:
        return self.coordinator.submit(kind, owner_user_id=owner_user_id, params={"as_of_ms": as_of_ms},
                                       idempotency_key=idempotency_key, require_owner_approval=require_owner_approval)

    def drain(self, *, workers: int = 2, max_rounds: int = 50, sleep=time.sleep) -> int:
        """Исполнять задачи до опустошения очереди (включая паузы повторов, не дольше max_rounds циклов)."""
        with self._run_lock:
            total = 0
            for _ in range(max_rounds):
                n = self.orch.run_until_idle(workers=workers)
                total += n
                pending = self.orch.queue(is_owner=True)["counts"] or {}
                if not pending.get("queued") and not pending.get("running"):
                    break
                if n == 0:
                    sleep(1.0)
            return total
