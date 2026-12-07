"""Data Agent — совместимый фасад над Market Data Engine (Phase 03).

Интерфейс прежний (get_klines, get_ticker_24h, …, формат строк Binance), но запросы идут через
единый транспорт `market_data` (источник Binance spot):
- одна HTTP-сессия и пул соединений на процесс (раньше — новая сессия на каждый запрос);
- одинаковые одновременные запросы схлопываются в один (single-flight) — график, теханализ и сканер
  получают ОДИНАКОВЫЕ свечи;
- лимит веса Binance с запасом 50 %, backoff с jitter, пауза при 429/418, гео-блок не обходится;
- хосты: публичное зеркало data-api.binance.vision → api.binance.com (как и раньше).

Для истории/бэктеста используйте `drop_unclosed()` — последняя (текущая) свеча ещё не закрыта.
"""
from __future__ import annotations

import asyncio
import time
from typing import Any

from market_data.adapters.binance import BinanceAdapter
from market_data.errors import BadRequest, DataAgentError, MarketDataError

from core import data_policy
from market_data import source_policy

#: Таймфреймы, доступные через этот фасад (как раньше; 5m — для Монте-Карло Машины времени).
#: 1m доступен только через Market Data Engine (`market_data`) — пользовательский интерфейс не меняется.
ALLOWED_INTERVALS = ("5m", "15m", "1h", "4h", "1d")


class DataPolicyError(source_policy.PolicyDenied):
    """Использование данных запрещено Source Policy. Текст — для пользователя.

    Подкласс `PolicyDenied` (а значит и `DataAgentError`): ловится и прежним кодом фасада, и кодом MDE."""

    def __init__(self, message: str, purpose: str, detail: str = ""):
        super().__init__(message)
        self.purpose = purpose
        self.detail = detail


def _gate(market: str = "spot") -> None:
    """Source Policy фасада — ДО кэша и сети. Проверяются ОБЕ политики:
    1) `core/data_policy.py` (решение владельца для production: показ и эталон Binance запрещены);
    2) `market_data/source_policy.py` (политика MDE) — по тому же виду использования.
    Диагностика оператора (`purpose("diagnostic")` любой из политик) не является показом пользователям;
    транспорт MDE при этом сам проверяет разрешение на запрос (collect/diagnostic) и хосты."""
    pu = data_policy.current_purpose()
    try:
        data_policy.check("binance", market=market)
    except data_policy.DataPolicyDenied as exc:
        raise DataPolicyError(str(exc), exc.purpose, exc.detail) from None
    if pu == "diagnostic" or source_policy.current_purpose() == "diagnostic":
        return
    ok, why = source_policy.decision("binance", pu if pu in source_policy.PURPOSES else "display", market)
    if not ok:
        msg = data_policy.REFERENCE_MESSAGE if pu == "reference" else data_policy.USER_MESSAGE
        raise DataPolicyError(msg, pu, why)


#: Длительность интервала в миллисекундах (для оконной выборки истории).
_INTERVAL_MS = {
    "1m": 60_000,
    "5m": 5 * 60_000,
    "15m": 15 * 60_000,
    "1h": 60 * 60_000,
    "4h": 4 * 60 * 60_000,
    "1d": 24 * 60 * 60_000,
}

__all__ = ["DataAgentError", "DataPolicyError", "ALLOWED_INTERVALS", "get_reference_price", "get_klines", "get_klines_history", "get_klines_range",
           "get_ticker_24h", "get_agg_trades", "get_all_tickers_24h", "get_funding_rate", "drop_unclosed"]


def _binance() -> BinanceAdapter:
    """Адаптер Binance из общего движка (тот же пул соединений, лимиты и кэш, что у остальных модулей)."""
    from market_data.engine import engine
    # Фасад отдаёт данные пользовательским функциям (сканер, графики, бот) — это «показ» (display), эталонная
    # цена — «reference». Исключение — явная диагностика оператора (selftest, verify_deploy): тогда транспорт
    # проверяет разрешение diagnostic/collect. Резервный адаптер подчиняется той же политике.
    _gate("spot")
    try:
        ad = engine().adapter("binance")
    except MarketDataError:
        ad = None
    if not isinstance(ad, BinanceAdapter):
        global _FALLBACK
        if _FALLBACK is None:
            _FALLBACK = BinanceAdapter()
        return _FALLBACK
    return ad


_FALLBACK: BinanceAdapter | None = None


def _check_interval(interval: str) -> str:
    interval = interval.lower()
    if interval not in ALLOWED_INTERVALS:
        raise DataAgentError(f"Неподдерживаемый таймфрейм: {interval}. Доступны: {', '.join(ALLOWED_INTERVALS)}.")
    return interval


def _friendly(exc: MarketDataError) -> DataAgentError:
    if isinstance(exc, BadRequest):
        return BadRequest("Неверный запрос (возможно, неизвестный тикер).")
    return exc


async def _klines(symbol: str, interval: str, limit: int, start: int | None = None, end: int | None = None) -> list:
    try:
        rows, _ = await _binance().raw_klines("spot", symbol, interval, limit, start, end)
    except MarketDataError as exc:
        raise _friendly(exc) from exc
    return rows if isinstance(rows, list) else []


def drop_unclosed(rows: list[list], interval: str, ref_ms: int | None = None) -> list[list]:
    """Убрать свечи, интервал которых ещё не завершён (для истории, бэктеста и подтверждённых гипотез)."""
    step = _INTERVAL_MS[_check_interval(interval)]
    ref = int(time.time() * 1000) if ref_ms is None else ref_ms
    return [r for r in rows if int(r[0]) + step <= ref]


async def get_klines(symbol: str, interval: str, limit: int = 300) -> list[list]:
    """Свечи OHLCV в формате Binance. Последняя свеча может быть незакрытой (для графиков — это норма)."""
    interval = _check_interval(interval)
    data = await _klines(symbol.upper(), interval, limit)
    if not data:
        raise DataAgentError("Binance вернул пустой набор свечей.")
    return data


async def get_klines_history(symbol: str, interval: str, total: int, batch: int = 1000) -> list[list]:
    """Исторические свечи глубиной до `total` штук (пагинация назад по endTime), по возрастанию времени."""
    interval = _check_interval(interval)
    symbol = symbol.upper()
    per_req = max(1, min(batch, 1000))
    collected: list[list] = []
    end_time: int | None = None
    while len(collected) < total:
        data = await _klines(symbol, interval, per_req, end=end_time)
        if not data:
            break
        collected = data + collected
        next_end = int(data[0][0]) - 1
        if end_time is not None and next_end >= end_time:
            break
        end_time = next_end
        if len(data) < per_req:
            break
    if not collected:
        raise DataAgentError("Binance вернул пустой набор свечей.")
    # дедупликация по времени открытия на стыке страниц
    uniq = {int(r[0]): r for r in collected}
    return [uniq[k] for k in sorted(uniq)][-total:]


async def get_klines_range(symbol: str, interval: str, total: int, concurrency: int = 10) -> list[list]:
    """Исторические свечи глубиной `total` — окнами по startTime, параллельно (с общим лимитом запросов)."""
    interval = _check_interval(interval)
    step = _INTERVAL_MS[interval]
    symbol = symbol.upper()
    total = max(1, int(total))
    _gate("spot")   # запрет политики — честная ошибка, а не «пустой набор свечей»
    # Якорь — последний ДОСТУПНЫЙ бар пары, а не стенные часы: для пар с
    # замороженной/прекращённой историей окна по «сейчас» были бы пустыми.
    try:
        probe = await _klines(symbol, interval, 1)
        anchor_ms = int(probe[-1][0]) + step if probe else int(time.time() * 1000)
    except DataAgentError:
        anchor_ms = int(time.time() * 1000)
    start_ms = anchor_ms - total * step
    n_windows = (total + 999) // 1000
    sem = asyncio.Semaphore(max(1, concurrency))

    async def _window(w: int) -> list[list]:
        async with sem:
            try:
                return await _klines(symbol, interval, 1000, start=start_ms + w * 1000 * step)
            except DataAgentError:
                return []

    chunks = await asyncio.gather(*(_window(w) for w in range(n_windows)))
    merged: dict[int, list] = {}
    for chunk in chunks:
        for row in chunk:
            try:
                merged[int(row[0])] = row
            except (TypeError, ValueError, IndexError):
                continue
    if not merged:
        raise DataAgentError("Binance вернул пустой набор свечей.")
    return [merged[k] for k in sorted(merged)][-total:]


async def _spot_json(path: str, params: dict, ttl: float, cost: float) -> Any:
    try:
        body, _ = await _binance().t.get_json(path, params, ttl=ttl, cost=cost)
    except MarketDataError as exc:
        raise _friendly(exc) from exc
    return body


async def get_ticker_24h(symbol: str) -> dict:
    """24-часовая статистика по паре (кэш 30 с; для Safety Engine — market_data.engine().safety_quote)."""
    data = await _spot_json("/api/v3/ticker/24hr", {"symbol": symbol.upper()}, ttl=30, cost=2)
    if not isinstance(data, dict):
        raise DataAgentError("Неожиданный ответ тикера от Binance.")
    return data


async def get_reference_price(symbol: str) -> float:
    """Эталонная цена для Paper Trading (вид использования «reference»).

    Проверяются обе политики (`_gate`); при разрешении цена берётся из эталонного источника исполнения
    MDE с проверкой качества и свежести (`engine().safety_quote`), а не из 24ч-статистики."""
    with data_policy.purpose("reference"):
        _gate("spot")
    from market_data.engine import engine
    try:
        price, _ = await engine().safety_quote(symbol.upper(), max_age=60.0)
    except MarketDataError as exc:
        raise _friendly(exc) from exc
    return float(price)


async def get_agg_trades(symbol: str, limit: int = 1000) -> list[dict]:
    """Агрегированные сделки (aggTrades): p — цена, q — объём, T — время, m — buyer is maker."""
    limit = max(1, min(int(limit), 1000))
    data = await _spot_json("/api/v3/aggTrades", {"symbol": symbol.upper(), "limit": limit}, ttl=60, cost=4)
    if not isinstance(data, list) or not data:
        raise DataAgentError("Binance вернул пустой список сделок.")
    return data


async def get_all_tickers_24h() -> list[dict]:
    """24-часовая статистика по всем парам (для выбора вселенной сканером)."""
    data = await _spot_json("/api/v3/ticker/24hr", {}, ttl=60, cost=80)
    if not isinstance(data, list):
        raise DataAgentError("Неожиданный ответ списка тикеров от Binance.")
    return data


async def get_funding_rate(symbol: str) -> float | None:
    """Текущий funding rate (USDT-M), в долях. Нет фьючерса/недоступен из региона → None (не ошибка)."""
    try:
        _gate("linear")          # фьючерсы политикой не разрешены → None (без запроса), как и при гео-блоке
        body, _ = await _binance().lt.get_json("/fapi/v1/premiumIndex", {"symbol": symbol.upper()}, ttl=60, cost=1)
    except MarketDataError:
        return None
    if not isinstance(body, dict) or "lastFundingRate" not in body:
        return None
    try:
        return float(body["lastFundingRate"])
    except (TypeError, ValueError):
        return None
