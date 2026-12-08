"""Наблюдение треугольного арбитража внутри одной площадки (Gemini) на РЕАЛЬНЫХ стаканах.

Второй разрешённый живой источник для межбиржевого арбитража пока не подключён, но треугольник внутри Gemini
считается по данным одной площадки, которые разрешены владельцу (личный режим). Модуль:
- строит циклы USD → A → B → USD в обе стороны для пар, которые есть на Gemini (BTC, ETH, SOL, LTC, LINK);
- для каждого опроса считает цикл дважды: без комиссий (валовое расхождение — мера неэффективности цен) и с
  комиссией выбранного уровня (по умолчанию базовый taker Gemini 1,2% на ногу);
- ведёт окна возможностей (`economics.arb_windows.WindowTracker`) и считает «безубыточную» комиссию на ногу —
  при какой ставке цикл был бы в плюсе.

Это наблюдение, а не исполнение: стаканы — снимки REST без времени события, ноги последовательны, глубина не
гарантирована. Ничего не отправляется на биржу.
"""
from __future__ import annotations

import time

import numpy as np

from economics.arb_windows import WindowTracker
from economics.arbitrage import Book, LegCosts, triangular

GEMINI_BASE_TAKER = 0.012

# (A, B): цикл USD→A→B→USD покупает A за USD, покупает B за A (пара B/A), продаёт B за USD; обратный — наоборот
PAIRS = (("BTC", "ETH"), ("BTC", "SOL"), ("ETH", "SOL"), ("BTC", "LTC"), ("BTC", "LINK"), ("ETH", "LINK"))


def symbols_needed(pairs=PAIRS) -> list[str]:
    out = set()
    for a, b in pairs:
        out |= {f"{a}USD", f"{b}USD", f"{b}{a}"}
    return sorted(out)


def cycles(pairs=PAIRS) -> list[tuple[str, list[tuple[str, str]]]]:
    """[(имя, [(символ, сторона), ...])]; символ в виде BASEQUOTE (как у Gemini)."""
    out = []
    for a, b in pairs:
        out.append((f"USD>{a}>{b}>USD", [(f"{a}USD", "buy"), (f"{b}{a}", "buy"), (f"{b}USD", "sell")]))
        out.append((f"USD>{b}>{a}>USD", [(f"{b}USD", "buy"), (f"{b}{a}", "sell"), (f"{a}USD", "sell")]))
    return out


def to_book(venue: str, symbol: str, base: str, quote: str, bids, asks, ts_ms: int) -> Book:
    return Book(venue, f"{base}/{quote}", tuple((float(p), float(q)) for p, q in bids if q > 0),
                tuple((float(p), float(q)) for p, q in asks if q > 0), int(ts_ms), source=venue, synthetic=False)


def evaluate(books: dict, *, fee: float = GEMINI_BASE_TAKER, start_quote: float = 1_000.0,
             pairs=PAIRS) -> dict:
    """books: {символ: Book}. Для каждого цикла — результат с комиссией и валовое расхождение (без комиссий)."""
    out = {}
    for name, legs in cycles(pairs):
        if any(s not in books for s, _ in legs):
            out[name] = {"status": "unavailable", "reason": "нет стакана: " + ", ".join(s for s, _ in legs
                                                                                       if s not in books)}
            continue
        seq = [(books[s], side) for s, side in legs]
        gross = triangular(seq, start_quote, LegCosts(taker_fee=0.0), vol_per_s=0.0)
        net = triangular(seq, start_quote, LegCosts(taker_fee=fee), vol_per_s=0.0)
        g_bps = gross.net_bps if gross.status != "insufficient_depth" else None
        out[name] = {"status": net.status, "net_bps": round(net.net_bps, 2), "gross_bps": None if g_bps is None
                     else round(g_bps, 2),
                     # (1−f)^3 ≈ 1−3f: безубыточная ставка на ногу при данном валовом расхождении
                     "breakeven_fee_per_leg": None if g_bps is None or g_bps <= 0 else round(g_bps / 3 / 1e4, 6),
                     "result": net}
    return out


def watch(fetch_books, *, polls: int, interval_s: float, fee: float = GEMINI_BASE_TAKER,
          start_quote: float = 1_000.0, pairs=PAIRS, sleep=time.sleep, clock=time.time) -> dict:
    """fetch_books() → {символ: Book}. Опрос polls раз с паузой interval_s; окна и статистика по циклам."""
    tracker = WindowTracker(max_gap_ms=int(interval_s * 1000 * 3))
    gross: dict[str, list] = {}
    errors = 0
    for i in range(polls):
        ts = int(clock() * 1000)
        try:
            books = fetch_books()
        except Exception:  # noqa: BLE001 — сбой опроса = пропуск данных, а не выдуманное значение
            errors += 1
            books = None
        if books:
            for name, r in evaluate(books, fee=fee, start_quote=start_quote, pairs=pairs).items():
                if r["status"] == "unavailable":
                    continue
                tracker.observe(name, ts, r["result"])
                if r["gross_bps"] is not None:
                    gross.setdefault(name, []).append(r["gross_bps"])
        if i + 1 < polls:
            sleep(interval_s)
    tracker.finish()
    per = {}
    for name, xs in gross.items():
        a = np.array(xs)
        per[name] = {"polls": len(a), "gross_bps_p50": round(float(np.median(a)), 2),
                     "gross_bps_max": round(float(a.max()), 2), "share_gross_positive": round(float(np.mean(a > 0)), 4),
                     "breakeven_fee_per_leg_at_max": round(float(a.max()) / 3 / 1e4, 6) if a.max() > 0 else None}
    return {"venue_fee_per_leg": fee, "start_quote_usd": start_quote, "polls": polls, "interval_s": interval_s,
            "poll_errors": errors, "cycles": per, "windows": tracker.summary(exec_latency_ms=int(interval_s * 1000)),
            "note": "наблюдение по снимкам стакана REST; ноги последовательны, исполнение не гарантировано"}
