"""Монеты фьючерсного контура: самые ликвидные USD-пары Kraken по обороту за 24 часа (публичные данные, без ключей).

Раз в сутки — `AssetPairs` (какие пары торгуются) и `Ticker` по всем парам (оборот), два запроса. Отсеиваются фиатные
пары, стейблкоины, обёрнутые и стейкинговые копии монет, токены золота. Стейблкоин с незнакомым именем распознаётся
по цене: около $1 с суточным размахом меньше 1%. Список хранится в журнале (таблица futures_cache) и переживает
перезапуск; если Kraken не ответил, действует прежний.

`KRAKEN_UNIVERSE_SIZE` (.env, по умолчанию 100) — сколько монет брать; уменьшение действует сразу после перезапуска
контейнера, без выката. Сверх этого числа всегда включены 10 основных монет (futures.SYMBOLS) и монеты с открытыми
позициями и заявками. При MARKET_DATA_PRIMARY=alpaca — только 10 основных: у резерва остальных монет может не быть.
"""
from __future__ import annotations

import logging
import os

from signal_desk import futures as F
from signal_desk import kraken_public as KP

log = logging.getLogger(__name__)
SIZE_ENV = "KRAKEN_UNIVERSE_SIZE"
DEFAULT_SIZE, MIN_SIZE, MAX_SIZE = 100, 10, 150
KEY = "kraken_universe"
TTL_MS = 24 * 3_600_000
RETRY_MS = 15 * 60_000                  # Kraken не ответил: следующая попытка не раньше
FIAT = frozenset("EUR GBP AUD CAD CHF JPY NZD SEK NOK DKK PLN TRY BRL MXN SGD HKD CNH KRW INR ZAR AED".split())
#: стейблкоины, чьё имя не содержит USD/EUR/GBP/CHF, и привязанные к другим валютам
STABLE = frozenset("DAI DAIX SDAI FIDD SOFID FRNT CASH USTABLES BRL1 XSGD MXNB AUDX GHO FRAX LUSD GYEN".split())
WRAPPED = frozenset("WBTC WETH TBTC CBBTC LBTC KBTC RENBTC STETH WSTETH CBETH RETH LSETH METH CMETH EETH WEETH EZETH "
                    "RSETH ETH2 WBETH MSOL JITOSOL BNSOL LSSOL BSOL JUPSOL WSOL SAVAX STKAAVE".split())
GOLD = frozenset(("PAXG", "XAUT"))
PEG_BAND, PEG_RANGE = 0.03, 0.01        # цена в пределах 3% от $1 и размах за сутки меньше 1%


def size() -> int:
    raw = os.environ.get(SIZE_ENV, "").strip()
    if not raw:
        return DEFAULT_SIZE
    try:
        n = int(raw)
    except ValueError:
        KP._warn("universe-size", f"{SIZE_ENV}={raw!r} — не число: взято {DEFAULT_SIZE}")  # noqa: SLF001
        return DEFAULT_SIZE
    return min(max(n, MIN_SIZE), MAX_SIZE)


def excluded(base: str, price: float | None = None, high: float | None = None, low: float | None = None) -> str | None:
    """Почему монета не торгуется агентами: фиат, стейблкоин, обёрнутая копия, золото. None — подходит."""
    if base in FIAT:
        return "фиат"
    if base in STABLE or base.startswith(("USD", "EUR")) or base.endswith(("USD", "EUR", "GBP", "CHF")):
        return "стейблкоин"
    if base in WRAPPED:
        return "обёрнутый токен"
    if base in GOLD:
        return "токен золота"
    if price and high and low and abs(price - 1) <= PEG_BAND and (high - low) / price < PEG_RANGE:
        return "стейблкоин"
    return None


def rank(pairs: dict, tickers: dict) -> list[dict]:
    """[{symbol, vol_usd}] по убыванию оборота за 24 ч в USD (объём × средняя цена за 24 ч), не больше MAX_SIZE."""
    out = []
    for key, p in pairs.items():
        ws = str(p.get("wsname") or "")
        if not ws.endswith("/USD") or p.get("status") != "online" or p.get("aclass_base", "currency") != "currency":
            continue
        t = tickers.get(key)
        try:
            vol = float(t["v"][1]) * float(t["p"][1])
            last, high, low = float(t["c"][0]), float(t["h"][1]), float(t["l"][1])
        except (TypeError, KeyError, IndexError, ValueError):
            continue                                                      # по паре нет сделок за сутки
        sym = KP.from_kraken(ws)
        if vol <= 0 or excluded(sym.split("/")[0], last, high, low):
            continue
        out.append({"symbol": sym, "vol_usd": round(vol)})
    out.sort(key=lambda x: (-x["vol_usd"], x["symbol"]))
    return out[:MAX_SIZE]


def ensure(j, kraken: KP.KrakenPublic, now_ms: int) -> bool:
    """Обновить список, если ему больше суток. False — действует прежний (или его ещё нет)."""
    if KP.primary() != "kraken":
        return False
    cur = j.get_cache(KEY)
    if cur and now_ms - cur["at_ms"] < TTL_MS:
        return False
    tried = j.get_cache(KEY + ":try")
    if tried and now_ms - tried["at_ms"] < RETRY_MS:
        return False
    try:
        coins = rank(kraken.asset_pairs(), kraken.all_tickers())
        if len(coins) < MIN_SIZE:
            raise KP.KrakenError(f"подходящих пар всего {len(coins)}")
    except KP.KrakenError as exc:
        j.put_cache(KEY + ":try", now_ms, {})
        log.warning("список монет Kraken не обновлён (%s): действует %s", exc,
                    f"прежний, {len(cur['body'])} монет" if cur else "список из 10 основных монет")
        return False
    j.put_cache(KEY, now_ms, coins)
    log.info("список монет Kraken: %d подходящих, берутся первые %d; оборот последней взятой $%s за сутки",
             len(coins), size(), f"{coins[min(size(), len(coins)) - 1]['vol_usd']:,}")
    return True


def listed(j) -> list[str]:
    """Топ-N по обороту из сохранённого списка (без сети). При основном источнике Alpaca — пусто."""
    if KP.primary() != "kraken":
        return []
    cur = j.get_cache(KEY)
    return [c["symbol"] for c in (cur["body"] if cur else [])][:size()]


def symbols(j) -> list[str]:
    """Все монеты контура: 10 основных, затем Топ-N по обороту, затем монеты с активными позициями и заявками."""
    return list(dict.fromkeys([*F.SYMBOLS, *listed(j), *active(j)]))


def active(j) -> list[str]:
    """Монеты с открытыми позициями и лимитными заявками виртуальных фьючерсов."""
    F.FuturesSim(j)                                                       # таблица позиций, если её ещё нет
    with j._lock:  # noqa: SLF001
        return [r[0] for r in j._db().execute(  # noqa: SLF001
            "SELECT DISTINCT symbol FROM futures_positions WHERE status IN (?,?) ORDER BY symbol", F.ACTIVE).fetchall()]
