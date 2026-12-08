"""Рыночный отдел личной AI-корпорации владельца: workflow `market_review` (BTC/USD, ETH/USD, SOL/USD, Gemini).

Цепочка (каждый шаг — отдельный агент реестра, вход и выход проверяемы):
  collect_market (Data Center) → data_quality (Data Center) → market_scan (Market Scanner)
  → technical_analysis → liquidity_analysis → volatility_analysis → regime_analysis → correlation_analysis
  → market_risk (Risk Manager) → market_validation (Independent Validator, пересчёт с нуля) → market_report.

Правила:
- workflow запускается только для владельца: каждый шаг, читающий данные Gemini, выполняется внутри
  `source_policy.owner_scope(owner_user_id)` — для другого пользователя шаг завершается отказом;
- только реальные данные: свечи Gemini (закрытые), снимок стакана Gemini; ничего не дорисовывается;
- недостаток данных — явный статус `insufficient_data` с порогом, а не вывод;
- никаких торговых рекомендаций и разрешений: `trading_permission` всегда "none"; формулировки нейтральные;
- данные не передаются сторонним AI (market_data/rights.py), отчёт строится детерминированно;
- большие массивы между агентами не передаются: свечи лежат в отдельном хранилище владельца (private_store),
  агенты получают ссылку (источник, символ, таймфрейм, интервал).
"""
from __future__ import annotations

import asyncio
import math
import os
import sqlite3
import threading
import time
from datetime import datetime, timezone

import numpy as np

from market_data import rights, source_policy

SYMBOLS = ("BTCUSD", "ETHUSD", "SOLUSD")
SOURCE, MARKET = "gemini", "spot"
TF = "1h"
LOOKBACK_DAYS = 59                     # Gemini отдаёт ~60 дней часовых свечей
STEP_MS = 3_600_000
MIN_COVERAGE = 0.95
from corp.ai_provider import FORBIDDEN  # noqa: E402 — единый словарь запретов формулировок

AGENTS = {
    "collect_market": "data_center.private_market_collector",
    "data_quality": "data_center.data_quality_inspector",
    "market_scan": "market_research.market_scanner",
    "technical_analysis": "intelligence.technical_analyst",
    "liquidity_analysis": "intelligence.liquidity_analyst",
    "volatility_analysis": "intelligence.volatility_analyst",
    "regime_analysis": "intelligence.regime_analyst",
    "correlation_analysis": "intelligence.correlation_analyst",
    "market_risk": "risk.risk_manager",
    "market_validation": "risk.independent_validator",
    "market_report": "ai_management.ai_coordinator",
}
CHAIN = tuple(AGENTS)


def _fmt(ms) -> str:
    return "—" if ms is None else datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def _r(x, nd=4):
    return None if x is None or (isinstance(x, float) and not math.isfinite(x)) else round(float(x), nd)


class GeminiMarketProvider:
    """Доступ к данным Gemini через `PrivateMarketData` (личный режим). Подменяется в тестах."""

    def __init__(self, live=None):
        self.live = live

    def _svc(self):
        from market_data.private import PrivateMarketData
        from market_data.adapters.gemini import GeminiAdapter
        return PrivateMarketData({"gemini": GeminiAdapter()})

    def candles(self, owner: int, symbol: str, start_ms: int, end_ms: int) -> list:
        async def go():
            svc = self._svc()
            try:
                return await svc.research_candles(owner, SOURCE, MARKET, symbol, TF, start_ms, end_ms)
            finally:
                await svc.aclose()
        return asyncio.run(go())

    def orderbook(self, owner: int, symbol: str):
        async def go():
            svc = self._svc()
            try:
                return await svc.orderbook(owner, symbol, 50)
            finally:
                await svc.aclose()
        return asyncio.run(go())


class CollectorJournalReader:
    """Чтение журнала сборщика 24/7 (`scripts/private_collector.py`) ТОЛЬКО на чтение.

    Сборщик — единственный, кто регулярно запрашивает свечи Gemini; приложение берёт закрытые свечи из его журнала,
    чтобы не дублировать сбор. Журнал открывается в режиме `mode=ro` (на сервере каталог смонтирован только на
    чтение), ничего в нём не меняется. Нет журнала или он устарел — `None`, и отдел обращается к Gemini сам.
    """

    def __init__(self, path: str | None = None):
        self.path = path or os.environ.get("PRIVATE_FORWARD_DB_PATH") or os.path.join("data", "private",
                                                                                         "forward_journal.db")
        self._lock = threading.Lock()

    def candles(self, symbol: str, start_ms: int, end_ms: int, *, fresh_until_ms: int) -> list | None:
        """Закрытые часовые свечи [start, end) из журнала, если последняя закрытая свеча не старше fresh_until_ms."""
        if not os.path.exists(self.path):
            return None
        from market_data.models import Candle
        try:
            with self._lock:
                con = sqlite3.connect(f"file:{self.path}?mode=ro", uri=True, timeout=5)
                try:
                    rows = con.execute("SELECT open_time, o, h, l, c, v, qv FROM fw_candles WHERE source=? AND "
                                       "market=? AND symbol=? AND tf=? AND open_time>=? AND open_time<? ORDER BY "
                                       "open_time", (SOURCE, MARKET, symbol, TF, start_ms, end_ms)).fetchall()
                finally:
                    con.close()
        except sqlite3.Error:
            return None
        if not rows or rows[-1][0] + STEP_MS < fresh_until_ms:
            return None
        return [Candle(SOURCE, MARKET, symbol, TF, int(r[0]), float(r[1]), float(r[2]), float(r[3]), float(r[4]),
                       float(r[5]), None if r[6] is None else float(r[6]), True) for r in rows]


class MarketDesk:
    def __init__(self, *, store_path: str | None = None, provider=None, clock=time.time, journal=None):
        self.store_path = store_path or os.environ.get("PRIVATE_MDE_DB_PATH") or os.path.join("data",
                                                                                               "private_market.db")
        self.provider = provider or GeminiMarketProvider()
        self.clock = clock
        self.journal = journal if journal is not None else CollectorJournalReader()
        self._store = None

    # ------------------------------------------------------------------ общее
    def store(self):
        if self._store is None:
            from market_data.history import HistoryStore
            self._store = HistoryStore(self.store_path, store_purpose="private_store")
        return self._store

    @staticmethod
    def _owner(ctx) -> int:
        if ctx.owner_user_id is None or not source_policy.owner_scope_allowed(ctx.owner_user_id):
            raise source_policy.PolicyDenied("рыночный отдел работает только для владельца (личный режим)")
        rights.require("private_market_intelligence")
        rights.require("local_agents")
        return int(ctx.owner_user_id)

    def _candles(self, owner: int, ref: dict, symbol: str) -> list:
        with source_policy.owner_scope(owner):
            rows = self.store().query(SOURCE, MARKET, symbol, TF, ref["start_ms"], ref["end_ms"])
        return [c for c in rows if c.closed]

    def _series(self, owner: int, ref: dict, symbol: str):
        from backtest_engine.data import series_from_candles
        rows = self._candles(owner, ref, symbol)
        if not rows:
            return None
        return series_from_candles(rows, symbol, TF, label="historical", source=SOURCE,
                                   dataset_id=f"{SOURCE}:{MARKET}:{symbol}:{TF}:{ref['start_ms']}-{ref['end_ms']}")

    @staticmethod
    def _usable(ctx) -> list[str]:
        q = ctx.inputs.get("data_quality") or {}
        return list(q.get("usable", []))

    # ------------------------------------------------------------------ 1. сбор
    def h_collect(self, ctx) -> dict:
        owner = self._owner(ctx)
        now = int(self.clock() * 1000)
        end = now - now % STEP_MS                      # только закрытые часовые свечи
        start = end - LOOKBACK_DAYS * 86_400_000
        out = {"source": SOURCE, "market": MARKET, "tf": TF, "start_ms": start, "end_ms": end, "symbols": {},
               "books": {}, "store": "private_store"}
        expected = (end - start) // STEP_MS
        for sym in SYMBOLS:
            try:
                origin = "gemini_rest"
                jr = self.journal.candles(sym, start, end, fresh_until_ms=end) if self.journal else None
                if jr:                                         # сборщик 24/7 свеж — без повторного запроса к Gemini
                    with source_policy.owner_scope(owner):
                        w = self.store().write(jr, "collector-journal")
                        have = len([c for c in self.store().query(SOURCE, MARKET, sym, TF, start, end) if c.closed])
                    rows, origin = jr, "collector_journal"
                    if have < MIN_COVERAGE * expected:         # журнал короче окна анализа — догрузить из Gemini
                        jr = None
                if not jr:
                    rows = [c for c in self.provider.candles(owner, sym, start, end) if c.closed]
                    with source_policy.owner_scope(owner):
                        w = self.store().write(rows, "gemini-rest-1") if rows else {"new": 0}
                    origin = "gemini_rest"
                out["symbols"][sym] = {"received": len(rows), "new": w.get("new", 0), "origin": origin,
                                       "first": _fmt(rows[0].open_time) if rows else None,
                                       "last": _fmt(rows[-1].open_time) if rows else None}
            except Exception as e:  # noqa: BLE001 — недоступность источника = отметка, а не выдумка
                out["symbols"][sym] = {"received": 0, "error": f"{type(e).__name__}: {e}"[:200]}
            try:
                ob = self.provider.orderbook(owner, sym)
                out["books"][sym] = {"bids": [[p, q] for p, q in ob.bids[:50]], "asks": [[p, q] for p, q in ob.asks[:50]],
                                     "received_at": getattr(ob, "received_at", None),
                                     "note": "снимок REST без времени события биржи — только для оценки глубины"}
            except Exception as e:  # noqa: BLE001
                out["books"][sym] = {"error": f"{type(e).__name__}: {e}"[:200]}
        ctx.provenance = [{"source": SOURCE, "market": MARKET, "tf": TF, "endpoint": "/v2/candles, /v1/book",
                           "terms": "Gemini Market Data Agreement: personal/internal use"}]
        return out

    # ------------------------------------------------------------------ 2. качество
    def h_quality(self, ctx) -> dict:
        from market_data.quality import check_candles
        owner = self._owner(ctx)
        ref = ctx.inputs["collect_market"]
        expected = (ref["end_ms"] - ref["start_ms"]) // STEP_MS
        res, usable = {}, []
        for sym in SYMBOLS:
            rows = self._candles(owner, ref, sym)
            rep = check_candles(rows, TF, expect_closed=True, start_ms=ref["start_ms"], end_ms=ref["end_ms"],
                                now=int(self.clock() * 1000)) if rows else None
            cov = len(rows) / expected if expected else 0.0
            issues = [] if rep is None else [{"code": i.code, "severity": i.severity, "detail": i.detail}
                                             for i in rep.issues][:20]
            rejected = any(i["severity"] == "rejected" for i in issues)
            ok = bool(rows) and cov >= MIN_COVERAGE and not rejected
            res[sym] = {"candles": len(rows), "expected": expected, "coverage": _r(cov, 4), "issues": issues,
                        "status": "usable" if ok else "insufficient_data",
                        "reason": None if ok else ("нет данных" if not rows else
                                                   f"покрытие {cov:.1%} < {MIN_COVERAGE:.0%}" if cov < MIN_COVERAGE
                                                   else "отклонено проверкой качества")}
            if ok:
                usable.append(sym)
        return {"symbols": res, "usable": usable, "min_coverage": MIN_COVERAGE, "ref": ref_only(ref)}

    # ------------------------------------------------------------------ 3. сканер
    def h_scan(self, ctx) -> dict:
        from strategy_lab import features as ft
        owner = self._owner(ctx)
        ref = ctx.inputs["data_quality"]["ref"]
        out = {}
        for sym in self._usable(ctx):
            f = ft.compute(self._candles(owner, ref, sym), sym, TF)
            t = len(f) - 1
            if not f.valid[t]:
                out[sym] = {"status": "insufficient_data", "reason": "индикаторы не прогреты (нужно ≥ 200 свечей)"}
                continue
            score, side = ft.scanner_score(f, t)
            st = ft.structure(f)[t] or None
            out[sym] = {"status": "ok", "as_of": _fmt(int(f.open_time[t]) + STEP_MS), "rule_score": score,
                        "context_side": side, "structure": st,
                        "rules_matched": [n for n, m in (("пробой 20 баров", ft.breakout(f, 20)),
                                                         ("возврат выше MA20", ft.ma_reclaim(f)),
                                                         ("RSI ниже 30, затем рост", ft.oversold_bounce(f)),
                                                         ("бычий флаг", ft.bull_flag(f))) if bool(m[t])],
                        "note": "совпадение с правилом сканера — не прогноз и не рекомендация"}
        return {"symbols": out, "ref": ref}

    # ------------------------------------------------------------------ 4. теханализ
    def h_ta(self, ctx) -> dict:
        import pandas as pd
        from agents.ta_agent import indicators as ind
        owner = self._owner(ctx)
        ref = ctx.inputs["data_quality"]["ref"]
        out = {}
        for sym in self._usable(ctx):
            rows = self._candles(owner, ref, sym)
            if len(rows) < 210:
                out[sym] = {"status": "insufficient_data", "reason": "нужно ≥ 210 часовых свечей", "bars": len(rows)}
                continue
            c = pd.Series([x.close for x in rows])
            h = pd.Series([x.high for x in rows])
            lo = pd.Series([x.low for x in rows])
            e20, e50, e200 = (float(ind.ema(c, n).iloc[-1]) for n in (20, 50, 200))
            rsi = float(ind.rsi(c, 14).iloc[-1])
            line, avg, hist = ind.macd(c)
            atr = float(ind.atr(h, lo, c, 14).iloc[-1])
            price = float(c.iloc[-1])
            sh, sl = ind.swing_levels(h, lo)
            sup, res = ind.nearest_support_resistance(sh, sl, price)
            trend = ("цена выше EMA20/50/200" if price > e20 > e50 > e200 else
                     "цена ниже EMA20/50/200" if price < e20 < e50 < e200 else "смешанный (EMA не упорядочены)")
            out[sym] = {"status": "ok", "close": _r(price, 6), "as_of": _fmt(rows[-1].open_time + STEP_MS),
                        "ema20": _r(e20, 6), "ema50": _r(e50, 6), "ema200": _r(e200, 6), "trend": trend,
                        "rsi14": _r(rsi, 2), "rsi_zone": "выше 70" if rsi > 70 else "ниже 30" if rsi < 30 else "30–70",
                        "macd_hist": _r(float(hist.iloc[-1]), 6),
                        "macd_state": "линия MACD выше средней" if float(line.iloc[-1]) > float(avg.iloc[-1])
                        else "линия MACD ниже средней",
                        "atr14": _r(atr, 6), "atr_pct": _r(atr / price * 100, 3),
                        "support": _r(sup, 6) if sup else None, "resistance": _r(res, 6) if res else None}
        return {"symbols": out, "ref": ref}

    # ------------------------------------------------------------------ 5. ликвидность
    def h_liquidity(self, ctx) -> dict:
        from market_intel import liquidity
        from private_paper import ExecModel, FeeModel, PaperError, simulate_market_fill
        owner = self._owner(ctx)
        ref = ctx.inputs["data_quality"]["ref"]
        books = (ctx.inputs.get("collect_market") or {}).get("books", {})
        out = {}
        for sym in self._usable(ctx):
            s = self._series(owner, ref, sym)
            b = books.get(sym) or {}
            book = {"bids": b.get("bids"), "asks": b.get("asks")} if b.get("bids") else None
            a = liquidity.analyze(s, ref["end_ms"], book=book)
            cost = None
            if book:
                from types import SimpleNamespace
                ob = SimpleNamespace(bids=[tuple(x) for x in b["bids"]], asks=[tuple(x) for x in b["asks"]])
                rq = {"bid": ob.bids[0][0], "ask": ob.asks[0][0], "event_ts": None}
                try:
                    buy = simulate_market_fill("buy", usd=1000.0, ref=rq, book=ob, fees=FeeModel(), ex=ExecModel())
                    sell = simulate_market_fill("sell", qty=buy.qty, ref=rq, book=ob, fees=FeeModel(), ex=ExecModel())
                    rt = buy.notional + buy.fee - (sell.notional - sell.fee)
                    cost = {"notional_usd": 1000.0, "round_trip_cost_usd": _r(rt, 2),
                            "round_trip_cost_pct": _r(rt / 1000 * 100, 3), "fees_usd": _r(buy.fee + sell.fee, 2),
                            "partial": buy.partial or sell.partial,
                            "model": "стакан REST, видимый объём 50 %, задержка 300 мс, комиссия taker 1.20 %"}
                except PaperError as e:
                    cost = {"status": "not_available", "reason": str(e)}
            out[sym] = {k: a.get(k) for k in ("status", "bars", "turnover_window", "turnover_percentile",
                                              "amihud_illiquidity", "last_volume_z", "volume_anomaly",
                                              "zero_volume_bars", "thin_market", "order_book", "min_bars",
                                              "data_status") if k in a}
            out[sym]["round_trip_estimate"] = cost
        return {"symbols": out, "ref": ref}

    # ------------------------------------------------------------------ 6. волатильность
    def h_volatility(self, ctx) -> dict:
        from market_intel import volatility
        owner = self._owner(ctx)
        ref = ctx.inputs["data_quality"]["ref"]
        out = {}
        for sym in self._usable(ctx):
            a = volatility.analyze(self._series(owner, ref, sym), ref["end_ms"])
            out[sym] = {k: (_r(v, 6) if isinstance(v, float) else v) for k, v in a.items() if k != "provenance"}
        return {"symbols": out, "ref": ref}

    # ------------------------------------------------------------------ 7. режим
    def h_regime(self, ctx) -> dict:
        from market_intel import regime
        owner = self._owner(ctx)
        ref = ctx.inputs["data_quality"]["ref"]
        out = {}
        for sym in self._usable(ctx):
            a = regime.classify(self._series(owner, ref, sym), ref["end_ms"])
            out[sym] = {k: v for k, v in a.items() if k != "provenance"}
        return {"symbols": out, "ref": ref}

    # ------------------------------------------------------------------ 8. корреляции
    def h_correlation(self, ctx) -> dict:
        from market_intel import correlation
        owner = self._owner(ctx)
        ref = ctx.inputs["data_quality"]["ref"]
        usable = self._usable(ctx)
        if len(usable) < 2:
            return {"status": "insufficient_data", "reason": "нужно ≥ 2 инструментов с данными", "ref": ref}
        a = correlation.analyze({s: self._series(owner, ref, s) for s in usable}, ref["end_ms"])
        return {**{k: v for k, v in a.items() if k != "provenance"}, "ref": ref}

    # ------------------------------------------------------------------ 9. риск
    def h_risk(self, ctx) -> dict:
        from private_paper import Limits
        lim = Limits.approved()
        q = ctx.inputs["data_quality"]
        vol = ctx.inputs["volatility_analysis"]["symbols"]
        liq = ctx.inputs["liquidity_analysis"]["symbols"]
        per = {}
        for sym in SYMBOLS:
            if sym not in q["usable"]:
                per[sym] = {"status": "insufficient_data", "reason": q["symbols"][sym]["reason"]}
                continue
            v, lq = vol.get(sym, {}), liq.get(sym, {})
            atr_pct = v.get("atr_pct")
            rt = (lq.get("round_trip_estimate") or {}).get("round_trip_cost_pct")
            per[sym] = {"status": "ok", "atr_pct_1h": atr_pct, "realized_vol_annual": v.get("realized_vol_annual"),
                        "round_trip_cost_pct": rt,
                        "cost_in_atr": _r(rt / atr_pct, 2) if (rt and atr_pct) else None,
                        "max_virtual_position_usd": lim.max_position_usd,
                        "loss_at_1atr_on_max_position_usd": _r(lim.max_position_usd * atr_pct / 100, 2)
                        if atr_pct else None}
        notes = ["Разрешения на сделки нет: стратегий с допуском владельца — 0 (Strategy Lab).",
                 "Live Trading запрещён; реальные средства и торговые ключи не используются.",
                 f"Лимиты виртуальной торговли: капитал ${lim.capital_usd:,.0f}, дневной убыток ${lim.daily_loss_usd:.0f},"
                 f" позиция ≤ ${lim.max_position_usd:,.0f}, не больше {lim.max_open} позиций, котировка ≤ "
                 f"{lim.max_quote_age_sec:.0f} с."]
        hi = [s for s, p in per.items() if p.get("cost_in_atr") and p["cost_in_atr"] > 1]
        if hi:
            notes.append("Издержки полного круга (комиссия Gemini базового уровня + спред) больше часового ATR для: "
                         + ", ".join(hi) + " — короткие внутридневные движения не покрывают издержки.")
        return {"trading_permission": "none", "per_symbol": per, "notes": notes, "limits": lim.__dict__,
                "publishable_to_owner": True}

    # ------------------------------------------------------------------ 10. независимая проверка
    def h_validate(self, ctx) -> dict:
        """Пересчёт с нуля из хранилища (свой код, не модули аналитиков) и проверка формулировок."""
        owner = self._owner(ctx)
        q = ctx.inputs["data_quality"]
        ref = q["ref"]
        checks = []

        def add(name, ok, detail=""):
            checks.append({"check": name, "ok": bool(ok), "detail": detail})
        ta = ctx.inputs["technical_analysis"]["symbols"]
        vol = ctx.inputs["volatility_analysis"]["symbols"]
        for sym in q["usable"]:
            rows = self._candles(owner, ref, sym)
            add(f"{sym}: число свечей совпадает", len(rows) == q["symbols"][sym]["candles"],
                f"{len(rows)} / {q['symbols'][sym]['candles']}")
            add(f"{sym}: время строго растёт, свечи закрыты",
                all(b.open_time > a.open_time for a, b in zip(rows, rows[1:])) and all(c.closed for c in rows))
            if ta.get(sym, {}).get("status") == "ok":
                add(f"{sym}: последнее закрытие совпадает", abs(rows[-1].close - ta[sym]["close"]) <= 1e-6 * rows[-1].close)
            v = vol.get(sym, {})
            if v.get("status") in ("ok", "stale_data") and v.get("realized_vol_annual"):
                c = np.array([x.close for x in rows], dtype=float)
                r = np.diff(np.log(c))[-int(v.get("window", 30)):]
                rv = float(np.std(r, ddof=1) * math.sqrt(365.0 * 24))
                add(f"{sym}: волатильность пересчитана независимо", abs(rv / v["realized_vol_annual"] - 1) < 0.01,
                    f"{rv:.4f} vs {v['realized_vol_annual']:.4f}")
        texts = repr({k: ctx.inputs.get(k) for k in CHAIN if k in ctx.inputs}).lower()
        bad = [w for w in FORBIDDEN if w in texts]
        add("нет запрещённых формулировок", not bad, ", ".join(bad))
        add("торговое разрешение отсутствует", ctx.inputs["market_risk"]["trading_permission"] == "none")
        add("источник данных — Gemini (личный режим)", ref.get("source") == SOURCE)
        verdict = "pass" if all(c["ok"] for c in checks) else "fail"
        ctx.confidence = verdict
        return {"verdict": verdict, "checks": checks, "independent": "пересчёт из хранилища собственным кодом"}

    # ------------------------------------------------------------------ 11. отчёт владельцу
    def build_report(self, ctx) -> dict:
        I = ctx.inputs
        q, scan, ta = I["data_quality"], I["market_scan"]["symbols"], I["technical_analysis"]["symbols"]
        liq, vol = I["liquidity_analysis"]["symbols"], I["volatility_analysis"]["symbols"]
        reg, cor, risk, val = I["regime_analysis"]["symbols"], I["correlation_analysis"], I["market_risk"], \
            I["market_validation"]
        ref = q["ref"]
        L = [f"Обзор рынка (личный режим) · Gemini spot USD · свечи 1 час · {_fmt(ref['start_ms'])} — {_fmt(ref['end_ms'])}",
             f"Независимая проверка: {'пройдена' if val['verdict'] == 'pass' else 'НЕ пройдена'} "
             f"({sum(c['ok'] for c in val['checks'])}/{len(val['checks'])}). Торговое разрешение: нет.", ""]
        for sym in SYMBOLS:
            qs = q["symbols"][sym]
            if sym not in q["usable"]:
                L.append(f"{sym}: данных недостаточно — {qs['reason']}. Выводы не делались.")
                continue
            t, v, rg, lq, sc = ta.get(sym, {}), vol.get(sym, {}), reg.get(sym, {}), liq.get(sym, {}), scan.get(sym, {})
            L.append(f"{sym}: закрытие {t.get('close')} · {t.get('trend', '—')} · RSI14 {t.get('rsi14')} "
                     f"({t.get('rsi_zone', '—')}) · {t.get('macd_state', '—')}")
            L.append(f"  волатильность: годовая {_pct(v.get('realized_vol_annual'))}, перцентиль "
                     f"{_r(v.get('rv_percentile'), 2)}, ATR {_r(v.get('atr_pct'), 3)} % за час; режим (правила): "
                     f"{rg.get('regime_ru') or rg.get('regime')}")
            rt = (lq.get("round_trip_estimate") or {})
            ob = lq.get("order_book") or {}
            L.append(f"  ликвидность: спред {_r(ob.get('spread_bps'), 2)} б.п., издержки полного круга на $1000 ≈ "
                     f"${rt.get('round_trip_cost_usd')} ({rt.get('round_trip_cost_pct')} %)")
            L.append(f"  сканер: оценка правил {sc.get('rule_score')}, совпавшие правила: "
                     f"{', '.join(sc.get('rules_matched') or []) or 'нет'}")
        if cor.get("status") == "ok":
            L.append("")
            names, m = cor["symbols"], cor["matrix"]
            pairs = [f"{names[i]}–{names[j]} {m[i][j]:.2f}" for i in range(len(names)) for j in range(i + 1, len(names))
                     if m[i][j] is not None]
            L.append(f"Корреляции часовых доходностей (последние {cor['window']} ч): " + ", ".join(pairs))
        else:
            L.append("")
            L.append(f"Корреляции: данных недостаточно ({cor.get('reason') or cor.get('status')}).")
        L += ["", *risk["notes"],
              "Это описание состояния рынка по проверенным данным, не прогноз и не рекомендация."]
        text = "\n".join(L)
        if any(w in text.lower() for w in FORBIDDEN):
            raise RuntimeError("отчёт содержит запрещённую формулировку — не публикуется")
        return {"report_kind": "market_review", "text": text, "trading_permission": "none",
                "validation_verdict": val["verdict"], "data_window": ref_only(ref),
                "usable_symbols": q["usable"], "missing_data": [{"symbol": s, "reason": q["symbols"][s]["reason"]}
                                                                for s in SYMBOLS if s not in q["usable"]],
                "sections": {"risk": risk["per_symbol"], "validation": val["checks"]}}

    def handlers(self) -> dict:
        return {"data_center.private_market_collector": self.h_collect,
                "data_center.data_quality_inspector": self.h_quality,
                "market_research.market_scanner": self.h_scan,
                "intelligence.technical_analyst": self.h_ta,
                "intelligence.liquidity_analyst": self.h_liquidity,
                "intelligence.volatility_analyst": self.h_volatility,
                "intelligence.regime_analyst": self.h_regime,
                "intelligence.correlation_analyst": self.h_correlation}


def _pct(x) -> str:
    return "—" if x is None else f"{x * 100:.1f} %"


def ref_only(ref: dict) -> dict:
    return {k: ref[k] for k in ("source", "market", "tf", "start_ms", "end_ms") if k in ref}


def task_specs(params: dict):
    """Последовательная цепочка; риск, проверка и отчёт получают результаты всех нужных шагов (разные агенты)."""
    from corp.orchestrator import TaskSpec
    deps = {"collect_market": (), "data_quality": ("collect_market",), "market_scan": ("data_quality",),
            "technical_analysis": ("market_scan", "data_quality"),
            "liquidity_analysis": ("technical_analysis", "data_quality", "collect_market"),
            "volatility_analysis": ("liquidity_analysis", "data_quality"),
            "regime_analysis": ("volatility_analysis", "data_quality"),
            "correlation_analysis": ("regime_analysis", "data_quality"),
            "market_risk": ("correlation_analysis", "data_quality", "volatility_analysis", "liquidity_analysis"),
            "market_validation": ("market_risk", "data_quality", "technical_analysis", "volatility_analysis",
                                  "market_scan", "liquidity_analysis", "regime_analysis", "correlation_analysis"),
            "market_report": CHAIN[:-1]}
    return [TaskSpec(n, AGENTS[n], deps=deps[n], priority=5, input=params, max_attempts=2 if n == "collect_market"
                     else 1, backoff_s=3.0, timeout_s=180 if n == "collect_market" else 60) for n in CHAIN]
