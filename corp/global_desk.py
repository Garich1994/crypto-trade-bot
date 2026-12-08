"""Глобальный рыночный отдел: workflow `global_markets` — официальные данные по облигациям, валютам, энергоносителям,
металлам и сырью → межрыночный анализ.

Цепочка: collect_treasury · collect_h10 · collect_eia · collect_worldbank (data_center.global_markets_collector) и
collect_ecb (data_center.ecb_collector) параллельно → intermarket_analysis (intelligence.correlation_analyst).

- Рыночные ряды пишутся в ОТДЕЛЬНОЕ хранилище `multiasset.db` (не в macro.db: там макро-бриф отслеживает
  изменения каждого ряда, десятки тысяч рыночных точек его бы затопили).
- Недоступность одного источника — честная отметка `unavailable` в его задаче, остальные продолжают работу.
- BTC для межрыночных пар — дневные закрытые свечи из журнала сборщика 24/7 (только для владельца, только чтение).
- Межрыночный отчёт строится в описательном режиме «по дате наблюдения» (значение относится к своей дате) и
  помечается так; режим «по времени доступности» (без заглядывания вперёд) — для проверки стратегий.
  Корреляция не означает причинности. Ничего здесь не является рекомендацией.
"""
from __future__ import annotations

import os
import sqlite3
import threading
from datetime import datetime, timezone

from corp.collectors import ecb, eia, h10, treasury, worldbank
from corp.orchestrator import TaskSpec

COLLECTOR = "data_center.global_markets_collector"
ECB_AGENT = "data_center.ecb_collector"
ANALYST = "intelligence.correlation_analyst"
TASKS = (("collect_treasury", COLLECTOR), ("collect_h10", COLLECTOR), ("collect_eia", COLLECTOR),
         ("collect_worldbank", COLLECTOR), ("collect_ecb", ECB_AGENT))


def task_specs(params: dict) -> list[TaskSpec]:
    names = tuple(n for n, _ in TASKS)
    specs = [TaskSpec(n, a, priority=8, input=params, max_attempts=2, backoff_s=3.0, timeout_s=180) for n, a in TASKS]
    specs.append(TaskSpec("intermarket_analysis", ANALYST, deps=names, priority=5, input=params, timeout_s=120))
    return specs


class GlobalDesk:
    def __init__(self, runtime, *, journal_path: str | None = None):
        self.rt = runtime
        self.journal_path = journal_path or os.environ.get("PRIVATE_FORWARD_DB_PATH") or os.path.join(
            "data", "private", "forward_journal.db")
        self._lock = threading.Lock()

    # ------------------------------------------------------------------ сбор
    def _collect(self, name: str, fn, ctx) -> dict:
        from corp.http import FetchError, QuotaExceeded, TemporaryFetchError
        from corp.sources import SourceDenied
        parse_errors = (treasury.TreasuryParseError, h10.H10ParseError, ecb.ECBParseError, eia.XLSParseError,
                        worldbank.WBParseError)
        try:
            rep = fn()
        except (TemporaryFetchError, FetchError, QuotaExceeded, SourceDenied, ValueError, *parse_errors) as e:
            return {"task": name, "status": "unavailable", "reason": f"{type(e).__name__}: {e}"[:300]}
        fetches = rep.get("fetches") or [{"url": rep.get("url"), "fetch_id": rep.get("fetch_id"),
                                          "fetched_ms": rep.get("fetched_ms")}]
        ctx.provenance = [{"source": rep.get("source"), **{k: f.get(k) for k in ("url", "fetch_id", "fetched_ms")}}
                          for f in fetches]
        return {"task": name, "status": "ok", **{k: rep.get(k) for k in ("source", "attribution", "values_seen",
                                                                          "new_vintages", "revisions", "series")}}

    def _first_run(self, prefix: str) -> bool:
        """В хранилище ещё нет рядов источника → первый прогон загружает доступную историю целиком."""
        return not any(s.startswith(prefix) for s in self.rt.multi_store.series_list())

    def h_collect(self, ctx) -> dict:
        st, f = self.rt.multi_store, self.rt.fetcher
        prefix = {"collect_treasury": "UST_", "collect_h10": "H10_", "collect_eia": "EIA_",
                  "collect_worldbank": "WB_"}.get(ctx.name, "")
        full = bool(ctx.input.get("backfill")) or (bool(prefix) and self._first_run(prefix))
        def tsy():
            if not full:
                return treasury.collect(f, st, last_n=30)
            year = datetime.fromtimestamp(self.rt.clock(), tz=timezone.utc).year
            prev = treasury.collect(f, st, year=year - 1, last_n=None)       # первый прогон: прошлый год целиком
            cur = treasury.collect(f, st, year=year, last_n=None)
            cur["fetches"] = (prev.get("fetches") or []) + (cur.get("fetches") or [])
            for k in ("values_seen", "new_vintages", "revisions"):
                if isinstance(cur.get(k), int) and isinstance(prev.get(k), int):
                    cur[k] += prev[k]
            return cur
        fns = {"collect_treasury": tsy,
               "collect_h10": lambda: h10.collect(f, st, last_obs=260 if full else 30),
               "collect_eia": lambda: eia.collect(f, st, last_n=None if full else 30),
               "collect_worldbank": lambda: worldbank.collect(f, st, last_n=None if full else 24)}
        if ctx.name not in fns:
            raise ValueError(f"неизвестная задача сбора {ctx.name}")
        return self._collect(ctx.name, fns[ctx.name], ctx)

    def h_ecb(self, ctx) -> dict:
        full = bool(ctx.input.get("backfill")) or self._first_run("ECB_")
        return self._collect("collect_ecb", lambda: ecb.collect(self.rt.fetcher, self.rt.multi_store,
                                                                last_n=260 if full else 30), ctx)

    # ------------------------------------------------------------------ BTC из журнала сборщика
    def btc_daily(self, as_of_ms: int) -> dict | None:
        if not os.path.exists(self.journal_path):
            return None
        try:
            with self._lock:
                con = sqlite3.connect(f"file:{self.journal_path}?mode=ro", uri=True, timeout=5)
                try:
                    rows = con.execute("SELECT open_time, c FROM fw_candles WHERE source='gemini' AND market='spot' "
                                       "AND symbol='BTCUSD' AND tf='1d' AND open_time + 86400000 <= ? ORDER BY "
                                       "open_time", (as_of_ms,)).fetchall()
                finally:
                    con.close()
        except sqlite3.Error:
            return None
        if not rows:
            return None
        pts = [(datetime.fromtimestamp(t / 1000, tz=timezone.utc).strftime("%Y-%m-%d"), float(c), int(t) + 86_400_000)
               for t, c in rows]
        return {"kind": "price", "calendar": "crypto_24x7", "points": pts}

    # ------------------------------------------------------------------ анализ
    def h_intermarket(self, ctx) -> dict:
        from corp import intermarket
        as_of = int(ctx.input.get("as_of_ms") or self.rt.clock() * 1000)
        series = intermarket.series_from_macro_store(self.rt.multi_store, as_of)
        btc = self.btc_daily(as_of) if ctx.owner_user_id is not None else None
        if btc:
            series["BTC"] = btc
        mode = ctx.input.get("alignment") or "observation"
        rep = intermarket.run(series, as_of, params={"alignment": mode})
        collectors = {k: v for k, v in ctx.inputs.items() if k.startswith("collect_")}
        rep["collectors"] = {k: {"status": v.get("status"), "reason": v.get("reason"),
                                 "values_seen": v.get("values_seen")} for k, v in collectors.items()}
        rep["btc_source"] = ("журнал сборщика 24/7 (Gemini, дневные закрытые свечи)" if btc else
                             "нет: журнал сборщика 24/7 недоступен или пуст")
        rep["mode_note"] = ("описательный режим: значение относится к дате наблюдения; для проверки стратегий "
                            "используется режим «по времени доступности»" if mode == "observation" else
                            "режим «по времени доступности»: только то, что было известно на каждую дату")
        ctx.limitations = [rep["mode_note"]]
        return rep

    def handlers(self, market_handlers: dict) -> dict:
        corr = market_handlers.get(ANALYST)

        def h_corr(ctx):
            if ctx.name == "intermarket_analysis":
                return self.h_intermarket(ctx)
            return corr(ctx)
        return {COLLECTOR: self.h_collect, ECB_AGENT: self.h_ecb, ANALYST: h_corr}
