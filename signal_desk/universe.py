"""Монеты терминала: все рынки Gemini «монета/USD» (личный режим владельца, Source Policy: gemini).

Список — ответ Gemini /v1/symbols от 2026-12-11: пары к USD без стейблкоинов, фиата и токенов золота (71 монета),
по убыванию оборота за сутки в тот же день (/v1/pubticker). Ликвидность у Gemini сильно неравная: в замере только у
11 монет оборот больше $25 тыс. за сутки, у большинства — меньше $5 тыс. Поэтому:

- анализ (1H/4H/1D) строится по всем монетам; тонкий рынок помечается и в демоторговлю не попадает;
- поток котировок WebSocket и демоисполнение — только `LIVE` (20 самых торгуемых в замере); дополнительно в момент
  решения нужны медианный суточный оборот за 30 дней не ниже `MIN_LIQ_USD`, свежая котировка и спред не шире 1 %.

Цены — только Gemini; другие площадки (Binance, Binance.US, Kraken) по Source Policy для этого не разрешены.
"""
from __future__ import annotations

import statistics

#: все монеты (база), порядок — оборот за сутки 2026-12-11
COINS = ("BTC", "ZEC", "ETH", "SOL", "XRP", "LINK", "AVAX", "DOGE", "HYPE", "QNT", "BNB", "LTC", "AAVE", "PEPE", "BCH",
         "POL", "UNI", "FIL", "CTX", "DOT", "ELON", "MON", "ATOM", "FET", "AMP", "WLD", "INJ", "SHIB", "CRV", "NEAR",
         "SUI", "CHILLGUY", "SAND", "TRX", "PENGU", "WLFI", "BAT", "MANA", "BONK", "SKY", "OP", "ARB", "WIF", "PUMP",
         "PYTH", "KMNO", "ALI", "JUP", "XTZ", "GRT", "FTM", "JTO", "ENS", "RNDR", "TRUMP", "GRAM", "2Z", "WCT", "HNT",
         "JITOSOL", "YFI", "APE", "CUBE", "DRIFT", "EUL", "FARTCOIN", "GALA", "IMX", "POPCAT", "SKL", "UMA")
#: поток котировок и возможное демоисполнение
LIVE = COINS[:20]
#: медианный суточный оборот (USD) за 30 дней, ниже — «тонкий рынок» (анализ только для сведения, без демосделок)
MIN_LIQ_USD = 25_000.0
LIQ_DAYS = 30

SYMBOLS = tuple(c + "USD" for c in COINS)
LIVE_SYMBOLS = tuple(c + "USD" for c in LIVE)


def symbol(raw: str) -> str:
    """BTC, btcusd, BTC/USD → BTCUSD; монета не из списка — ValueError."""
    s = str(raw or "").upper().replace("/", "").replace("-", "").strip()
    if s and not s.endswith("USD"):
        s += "USD"
    if s not in SYMBOLS:
        raise ValueError(f"монета {raw}: нет рынка Gemini к USD в списке терминала")
    return s


def base(sym: str) -> str:
    return sym[:-3]


def liquidity_usd(rows_1d: list, days: int = LIQ_DAYS) -> float | None:
    """Медиана суточного оборота в USD (close × объём) по последним закрытым дневным свечам; нет данных — None."""
    vals = [float(r[4]) * float(r[5]) for r in rows_1d[-days:] if r and r[4] and r[5] is not None]
    return round(statistics.median(vals), 0) if len(vals) >= 5 else None


def register() -> None:
    """Регистрация рынков в адаптере Gemini, эталоне личной виртуальной торговли и симуляторе (идемпотентно)."""
    from market_data import private
    from market_data.adapters import gemini as G
    import private_paper.simulator as S
    for s in SYMBOLS:
        if s not in G.SYMBOLS:
            G.EXTRA.setdefault(s, (s.lower(), s[:-3], "USD"))
    private.register_gemini_usd(LIVE_SYMBOLS)
    S.register_symbols(LIVE_SYMBOLS)
