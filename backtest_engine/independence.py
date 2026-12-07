"""Независимость проверочной выборки (Phase 05.1 §6.3).

Журнал периодов Strategy Lab записывает (источник, рынок, символ, таймфрейм, период). Совпадение только по этой
тройке пропускает «те же рыночные события под другим именем»: BTCUSDT на Binance, BTCUSD на Binance.US, XBT/USD на
Kraken, BTC-PERP на фьючерсах — это одни и те же движения биткоина. Поэтому различаются четыре уровня:

- **техническая независимость** — этот же набор данных (источник + рынок + символ) за этот период ещё не
  использовался (любой таймфрейм);
- **экономическая независимость** — ни один из активов инструмента (BTC в BTCUSDT, ETH и BTC в ETHBTC) за этот
  период не использовался ни на какой бирже, рынке, с какой бы то ни было котировкой и таймфреймом;
- **общие рыночные факторы** — за этот период использовались ДРУГИЕ активы. Криптовалюты сильно коррелируют, так
  что такой период — не полностью «чистый»; это не запрещает подтверждение, но отмечается в отчёте и у Скептика;
- **статистическая независимость** — свойство выборки (автокорреляция, кластеры волатильности, общий фактор);
  её не доказывает журнал: в отчёте — только эффективный размер выборки и оговорка.

Подтверждающий прогон требует технической И экономической независимости. Исследовательские прогоны не
запрещаются — они просто никогда не маркируются как независимая проверка.
"""
from __future__ import annotations

import re

#: Котировочные валюты (самые длинные — первыми). Фиат и стейблкоины не считаются «рыночным активом» пары.
QUOTES = ("FDUSD", "USDT", "USDC", "BUSD", "TUSD", "USDP", "DAI", "USD", "EUR", "GBP", "TRY", "BRL", "JPY",
          "BTC", "ETH", "BNB")
CASH_LIKE = {"USDT", "USDC", "BUSD", "FDUSD", "TUSD", "USDP", "DAI", "USD", "EUR", "GBP", "TRY", "BRL", "JPY"}
ALIASES = {"XBT": "BTC", "WBTC": "BTC", "BTCB": "BTC", "WETH": "ETH", "STETH": "ETH", "WSOL": "SOL", "WBNB": "BNB"}
_SUFFIXES = ("PERP", "SWAP", "-PERPETUAL", "_PERP", ".P")


def _norm(a: str) -> str:
    a = a.upper()
    return ALIASES.get(a, a)


#: Известные базовые активы — для разбора символов без разделителя (XBTUSD — это XBT+USD, а не XB+TUSD).
KNOWN = {"BTC", "ETH", "SOL", "BNB", "XRP", "ADA", "DOGE", "TRX", "DOT", "LINK", "LTC", "BCH", "AVAX", "MATIC", "POL",
         "TON", "XLM", "ATOM", "NEAR", "APT", "ARB", "OP", "SUI", "UNI", "AAVE", "ETC", "FIL", "XMR", "SHIB", "PEPE"}


def _pair(base: str, quote: str) -> frozenset[str]:
    b, q = _norm(base), _norm(quote)
    return frozenset({b} if q in CASH_LIKE else {b, q})


def assets(symbol: str) -> frozenset[str]:
    """Рыночные активы инструмента: базовый актив и (если это не фиат/стейблкоин) котировочный.

    С разделителем (XBT/USD, BTC-PERP) — по разделителю. Без разделителя — все разборы по известным котировкам;
    если какой-то разбор даёт известный актив, берутся такие разборы, иначе — объединение всех (консервативно:
    больше пересечений — больше отказов, а не ложная независимость)."""
    s = symbol.upper().strip()
    for suf in _SUFFIXES:
        if s.endswith(suf) and len(s) > len(suf):
            s = s[: -len(suf)]
    s = re.sub(r"^(?:\d+)(?=[A-Z])", "", s) or s                 # 1000PEPE → PEPE (контрактный множитель)
    parts = [x for x in re.split(r"[-_/: .]+", s) if x]
    if len(parts) == 2:
        return _pair(parts[0], parts[1])
    s = "".join(parts) or s
    cands = [(s[: -len(q)], q) for q in QUOTES if s.endswith(q) and len(s) > len(q)]
    if not cands:
        return frozenset({_norm(s)})
    known = [c for c in cands if _norm(c[0]) in KNOWN]
    out: frozenset[str] = frozenset()
    for b, q in (known or cands):
        out |= _pair(b, q)
    return out


def _overlap(a0: int, a1: int, b0: int, b1: int) -> bool:
    return a0 < b1 and b0 < a1


def assess(entries: list[dict], *, source: str, market: str, symbols: list[str], start_ms: int,
           end_ms: int) -> dict:
    """Оценить независимость периода по записям журнала (`period_usage`) и активным резервированиям.

    `entries` — словари с ключами source, market, symbol, start_ms, end_ms (tf/segment — для отчёта)."""
    syms = {s.upper() for s in symbols}
    mine = frozenset().union(*(assets(s) for s in syms)) if syms else frozenset()
    same, economic, common = [], [], []
    for e in entries:
        if not _overlap(int(start_ms), int(end_ms), int(e["start_ms"]), int(e["end_ms"])):
            continue
        sym = str(e["symbol"]).upper()
        if e.get("source") == source and e.get("market") == market and sym in syms:
            same.append(e)
        if assets(sym) & mine:
            economic.append(e)
        else:
            common.append(e)
    ex = lambda rows: [{k: r.get(k) for k in ("source", "market", "symbol", "tf", "segment", "start_ms", "end_ms")}  # noqa: E731
                       for r in rows[:5]]
    return {
        "assets": sorted(mine),
        "technical_independent": not same,
        "economic_independent": not economic,
        "common_factor_overlap": bool(common),
        "same_dataset_overlaps": len(same),
        "economic_overlaps": len(economic),
        "other_asset_overlaps": len(common),
        "examples": {"same_dataset": ex(same), "economic": ex(economic), "other_assets": ex(common)},
        "statistical_note": "Журнал не доказывает статистическую независимость: доходности криптоактивов "
                            "автокоррелированы и зависят от общего рыночного фактора; эффективный размер выборки "
                            "меньше числа сделок.",
    }


def effective_sample(daily_returns, max_lag: int = 10) -> dict:
    """Эффективное число независимых дневных наблюдений с поправкой на автокорреляцию (Kish/Bartlett):
    n_eff = n / (1 + 2 Σ_{k=1..L} (1 − k/(L+1)) ρ_k), ρ_k ≥ 0 учитываются консервативно."""
    import numpy as np
    r = np.asarray(daily_returns, dtype=float)
    r = r[np.isfinite(r)]
    n = len(r)
    if n < 30 or r.std() == 0:
        return {"n": n, "n_eff": None, "note": "меньше 30 дней или нулевая дисперсия"}
    x = r - r.mean()
    den = float((x * x).sum())
    L = min(max_lag, n // 4)
    s = 0.0
    for k in range(1, L + 1):
        rho = float((x[k:] * x[:-k]).sum() / den)
        s += (1 - k / (L + 1)) * max(rho, 0.0)
    return {"n": n, "n_eff": round(n / (1 + 2 * s), 1), "max_lag": L}
