"""Единый список исключений и проверка ликвидности для исследований (QUANT_AUDIT #13, #19; §2 п.8).

Исключаются: стейблкоины и фиатные «пары», токены активов (золото, фонды, токенизированные акции),
плечевые токены. Ликвидность проверяется point-in-time: медианный суточный оборот за 30 дней ДО начала
выборки. Решение по символу всегда сопровождается причиной.
"""
from __future__ import annotations

import numpy as np

from agents.scanner_agent.scanner import _STABLE_BASES
from market_data.models import tf_ms
from market_data.symbols import FIAT, STABLECOINS, split_symbol

#: Токены реальных активов и токенизированные бумаги — их динамика не описывает крипторынок.
ASSET_TOKENS = {"XAUT", "PAXG", "RWUSD", "SPYB", "MSTRB", "NVDAB", "TSLAB", "AAPLB", "COINB", "QQQB"}
LEVERAGED_MARKERS = ("UP", "DOWN", "BULL", "BEAR")
EXCLUDED_BASES = set(STABLECOINS) | set(_STABLE_BASES) | set(FIAT) | ASSET_TOKENS
MIN_DAILY_QUOTE_VOLUME = 1_000_000.0


def classify_symbol(symbol: str, quote_asset: str = "USDT") -> tuple[bool, str]:
    """(допущен, причина) — только по названию инструмента. Котируемый актив исследования один на всё исследование
    (USDT для Binance; USD для личного режима на Gemini): USD ≠ USDT ≠ USDC — смешивать нельзя."""
    parts = split_symbol(symbol)
    if parts is None:
        return False, "не удалось определить базовый и котируемый актив"
    base, quote = parts
    if quote != quote_asset:
        return False, f"котируемый актив {quote}: исследование ведётся в {quote_asset}-парах (USD ≠ USDT ≠ USDC)"
    if base in EXCLUDED_BASES:
        return False, f"{base} — стейблкоин, фиат или токен актива"
    if any(base.endswith(m) and len(base) > len(m) for m in LEVERAGED_MARKERS):
        return False, f"{base} — плечевой токен"
    return True, "ok"


def liquidity(candles, tf: str, before_ms: int, days: int = 30,
              min_daily: float = MIN_DAILY_QUOTE_VOLUME) -> dict:
    """Медианный суточный оборот (в котируемом активе) за `days` суток до `before_ms` (point-in-time)."""
    step = tf_ms(tf)
    lo = before_ms - days * 86_400_000
    per_day: dict[int, float] = {}
    for c in candles:
        if lo <= c.open_time and c.open_time + step <= before_ms:
            qv = c.quote_volume if c.quote_volume is not None else c.volume * c.close
            per_day[c.open_time // 86_400_000] = per_day.get(c.open_time // 86_400_000, 0.0) + float(qv)
    if len(per_day) < max(5, days // 2):
        return {"ok": False, "median_daily": None, "days": len(per_day),
                "reason": f"мало данных для оценки ликвидности ({len(per_day)} сут.)"}
    med = float(np.median(list(per_day.values())))
    ok = med >= min_daily
    return {"ok": ok, "median_daily": round(med, 2), "days": len(per_day),
            "reason": "ok" if ok else f"медианный оборот {med:,.0f} < {min_daily:,.0f} в сутки"}
