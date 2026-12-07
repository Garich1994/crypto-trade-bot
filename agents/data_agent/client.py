"""Data Agent — сбор рыночных данных с публичного API Binance (без ключей).

Кэш в памяти с TTL 60 секунд, таймаут и 1 повтор при сетевой ошибке.
Наружу отдаётся понятное исключение DataAgentError, без трейсбека.

Для рыночных данных используется публичный mirror data-api.binance.vision
(тот же формат, без ключей, доступен из регионов, где основной api.binance.com
закрыт по гео-ограничению 451). Основной хост остаётся запасным.
"""
from __future__ import annotations

import asyncio
import time
from typing import Any, Sequence

import aiohttp

from core import data_policy
from core.config import HTTP_TIMEOUT

# Хосты спотовых рыночных данных (пробуются по порядку).
SPOT_HOSTS = (
    "https://data-api.binance.vision",  # публичный mirror рыночных данных
    "https://api.binance.com",          # основной API (может быть закрыт по региону)
)
# Хосты фьючерсов USDT-M (для funding rate).
FUTURES_HOSTS = ("https://fapi.binance.com",)

#: Разрешённые таймфреймы свечей. 5m — для Монте-Карло Машины времени
#: (в UI-переключателе таймфреймов не используется).
ALLOWED_INTERVALS = ("5m", "15m", "1h", "4h", "1d")

_CACHE_TTL = 60  # секунд
_RETRIES = 1     # один повтор после первой сетевой неудачи

# Кэш в памяти: ключ -> (expires_at_monotonic, data). Ключ не зависит от хоста.
_cache: dict[tuple, tuple[float, Any]] = {}
_CACHE_MAX = 3000  # записей; сверх — удаляем протухшие, затем самые старые


def _prune_cache(now: float) -> None:
    for k in [k for k, (exp, _) in _cache.items() if exp <= now]:
        _cache.pop(k, None)
    if len(_cache) > _CACHE_MAX:
        for k, _ in sorted(_cache.items(), key=lambda kv: kv[1][0])[: len(_cache) - _CACHE_MAX]:
            _cache.pop(k, None)


class DataAgentError(Exception):
    """Понятная наружу ошибка сбора данных (без трейсбека для пользователя)."""


class DataPolicyError(DataAgentError):
    """Использование данных запрещено Source Policy (`core/data_policy.py`). Текст — для пользователя."""

    def __init__(self, exc: data_policy.DataPolicyDenied):
        super().__init__(str(exc))
        self.purpose = exc.purpose


def _policy_hosts(hosts: Sequence[str], market: str) -> tuple:
    """Проверка Source Policy ДО кэша и сети: вид использования (контекст) + разрешённые хосты/рынок."""
    try:
        data_policy.check("binance", market=market)
    except data_policy.DataPolicyDenied as exc:
        raise DataPolicyError(exc) from None
    ok = data_policy.allowed_hosts("binance", hosts, market=market)
    if not ok:
        raise DataPolicyError(data_policy.DataPolicyDenied("binance", data_policy.current_purpose(),
                                                           f"нет разрешённых хостов для {market}"))
    return ok


def _cache_key(path: str, params: dict[str, Any]) -> tuple:
    return (path, tuple(sorted(params.items())))


def _extract_msg(body: Any) -> str:
    if isinstance(body, dict):
        return str(body.get("msg", "")).strip()
    return ""


async def _request(hosts: Sequence[str], path: str, params: dict[str, Any], market: str = "spot") -> Any:
    """GET с кэшем (TTL 60с), таймаутом, одним повтором и перебором хостов.

    - Source Policy проверяется первой: запрещённое использование → DataPolicyError, без кэша и сети;
      перебираются только разрешённые политикой хосты.
    - 200 -> данные кэшируются и возвращаются.
    - 400 -> немедленно DataAgentError (напр. неизвестный тикер), без перебора.
    - иной статус (451/403/429/5xx) или сетевая ошибка -> пробуем следующий хост.
    """
    hosts = _policy_hosts(hosts, market)
    key = _cache_key(path, params)
    now = time.monotonic()

    cached = _cache.get(key)
    if cached is not None and cached[0] > now:
        return cached[1]

    timeout = aiohttp.ClientTimeout(total=HTTP_TIMEOUT)
    last_error: DataAgentError | None = None

    for base in hosts:
        url = f"{base}{path}"
        for attempt in range(_RETRIES + 1):
            try:
                async with aiohttp.ClientSession(timeout=timeout) as session:
                    async with session.get(url, params=params) as resp:
                        body = await resp.json(content_type=None)
                        if resp.status == 200:
                            _cache[key] = (now + _CACHE_TTL, body)
                            if len(_cache) > _CACHE_MAX:  # контроль памяти
                                _prune_cache(now)
                            return body
                        msg = _extract_msg(body)
                        if resp.status == 400:
                            # Ошибка запроса (неизвестный тикер и т.п.) — перебор не поможет.
                            raise DataAgentError(
                                msg or "Неверный запрос (возможно, неизвестный тикер)."
                            )
                        # Гео-ограничение / лимит / сбой — пробуем следующий хост.
                        last_error = DataAgentError(
                            msg or f"Binance вернул статус {resp.status}."
                        )
                        break
            except DataAgentError:
                raise
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                last_error = DataAgentError(
                    "Не удалось получить данные от Binance (сеть недоступна или таймаут)."
                )
                last_error.__cause__ = exc
                if attempt < _RETRIES:
                    await asyncio.sleep(1)
                    continue
                break  # повторы исчерпаны — к следующему хосту

    raise last_error or DataAgentError("Не удалось получить данные от Binance.")


async def get_klines(symbol: str, interval: str, limit: int = 300) -> list[list]:
    """Свечи OHLCV. Возвращает список массивов в формате Binance."""
    interval = interval.lower()
    if interval not in ALLOWED_INTERVALS:
        raise DataAgentError(
            f"Неподдерживаемый таймфрейм: {interval}. "
            f"Доступны: {', '.join(ALLOWED_INTERVALS)}."
        )
    params = {"symbol": symbol.upper(), "interval": interval, "limit": limit}
    data = await _request(SPOT_HOSTS, "/api/v3/klines", params)
    if not isinstance(data, list) or not data:
        raise DataAgentError("Binance вернул пустой набор свечей.")
    return data


async def get_klines_history(
    symbol: str,
    interval: str,
    total: int,
    batch: int = 1000,
) -> list[list]:
    """Исторические свечи глубиной до `total` штук с пагинацией.

    Binance отдаёт максимум 1000 свечей за запрос, поэтому для большей глубины
    делаем несколько запросов назад по времени (через endTime). Возвращает список
    в хронологическом порядке (от старых к новым), не длиннее `total`.
    """
    interval = interval.lower()
    if interval not in ALLOWED_INTERVALS:
        raise DataAgentError(
            f"Неподдерживаемый таймфрейм: {interval}. "
            f"Доступны: {', '.join(ALLOWED_INTERVALS)}."
        )
    symbol = symbol.upper()
    per_req = max(1, min(batch, 1000))

    collected: list[list] = []
    end_time: int | None = None

    while len(collected) < total:
        params: dict[str, Any] = {
            "symbol": symbol,
            "interval": interval,
            "limit": per_req,
        }
        if end_time is not None:
            params["endTime"] = end_time

        data = await _request(SPOT_HOSTS, "/api/v3/klines", params)
        if not isinstance(data, list) or not data:
            break

        collected = data + collected  # более старые свечи идут в начало
        earliest_open = int(data[0][0])
        next_end = earliest_open - 1
        if end_time is not None and next_end >= end_time:
            break  # нет прогресса — выходим, чтобы не зациклиться
        end_time = next_end
        if len(data) < per_req:
            break  # история закончилась

    if not collected:
        raise DataAgentError("Binance вернул пустой набор свечей.")
    return collected[-total:]


#: Длительность интервала в миллисекундах (для оконной выборки истории).
_INTERVAL_MS = {
    "5m": 5 * 60_000,
    "15m": 15 * 60_000,
    "1h": 60 * 60_000,
    "4h": 4 * 60 * 60_000,
    "1d": 24 * 60 * 60_000,
}


async def get_klines_range(
    symbol: str,
    interval: str,
    total: int,
    concurrency: int = 10,
) -> list[list]:
    """Исторические свечи глубиной `total` — окнами по startTime, ПАРАЛЛЕЛЬНО.

    В отличие от get_klines_history (последовательная пагинация назад по времени)
    делит диапазон на окна по 1000 свечей и забирает их одновременно — для
    глубокой истории (напр. 60 дней 5-мин баров) это в разы быстрее. Возвращает
    хронологический список без дублей, не длиннее `total`.
    """
    interval = interval.lower()
    if interval not in ALLOWED_INTERVALS:
        raise DataAgentError(
            f"Неподдерживаемый таймфрейм: {interval}. "
            f"Доступны: {', '.join(ALLOWED_INTERVALS)}."
        )
    step = _INTERVAL_MS.get(interval)
    if step is None:
        raise DataAgentError(f"Нет шага времени для интервала {interval}.")
    symbol = symbol.upper()
    total = max(1, int(total))
    _policy_hosts(SPOT_HOSTS, "spot")   # запрет политики — честная ошибка, а не «пустой набор свечей»

    # Якорь — последний ДОСТУПНЫЙ бар пары, а не стенные часы: для пар с
    # замороженной/прекращённой историей окна по «сейчас» были бы пустыми.
    try:
        probe = await _request(SPOT_HOSTS, "/api/v3/klines",
                               {"symbol": symbol, "interval": interval, "limit": 1})
        anchor_ms = int(probe[-1][0]) + step if isinstance(probe, list) and probe \
            else int(time.time() * 1000)
    except DataAgentError:
        anchor_ms = int(time.time() * 1000)

    span = total * step
    start_ms = anchor_ms - span
    n_windows = (total + 999) // 1000

    sem = asyncio.Semaphore(max(1, concurrency))

    async def _window(w: int) -> list[list]:
        win_start = start_ms + w * 1000 * step
        params = {
            "symbol": symbol,
            "interval": interval,
            "startTime": win_start,
            "limit": 1000,
        }
        async with sem:
            try:
                data = await _request(SPOT_HOSTS, "/api/v3/klines", params)
            except DataAgentError:
                return []
        return data if isinstance(data, list) else []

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
    ordered = [merged[k] for k in sorted(merged)]
    return ordered[-total:]


async def get_ticker_24h(symbol: str) -> dict:
    """24-часовая статистика по паре."""
    params = {"symbol": symbol.upper()}
    data = await _request(SPOT_HOSTS, "/api/v3/ticker/24hr", params)
    if not isinstance(data, dict):
        raise DataAgentError("Неожиданный ответ тикера от Binance.")
    return data


async def get_reference_price(symbol: str) -> float:
    """Эталонная цена для Paper Trading / Safety Engine (вид использования «reference»)."""
    with data_policy.purpose("reference"):
        ticker = await get_ticker_24h(symbol)
    return float(ticker["lastPrice"])


async def get_agg_trades(symbol: str, limit: int = 1000) -> list[dict]:
    """Агрегированные сделки (aggTrades) по паре — публично, без ключей.

    Поля Binance: p (цена), q (объём), T (время, мс), m (buyer is maker).
    Кэш TTL 60с не даёт долбить лимиты. Возвращает список последних сделок.
    """
    limit = max(1, min(int(limit), 1000))
    params = {"symbol": symbol.upper(), "limit": limit}
    data = await _request(SPOT_HOSTS, "/api/v3/aggTrades", params)
    if not isinstance(data, list) or not data:
        raise DataAgentError("Binance вернул пустой список сделок.")
    return data


async def get_all_tickers_24h() -> list[dict]:
    """24-часовая статистика по всем парам (для выбора вселенной сканером)."""
    data = await _request(SPOT_HOSTS, "/api/v3/ticker/24hr", {})
    if not isinstance(data, list):
        raise DataAgentError("Неожиданный ответ списка тикеров от Binance.")
    return data


async def get_funding_rate(symbol: str) -> float | None:
    """Текущий funding rate (фьючерсы USDT-M), в долях.

    Если фьючерсов для пары нет или рынок недоступен — возвращает None (не ошибка).
    """
    params = {"symbol": symbol.upper()}
    try:
        data = await _request(FUTURES_HOSTS, "/fapi/v1/premiumIndex", params, market="linear")
    except DataAgentError:
        return None
    if not isinstance(data, dict) or "lastFundingRate" not in data:
        return None
    try:
        return float(data["lastFundingRate"])
    except (TypeError, ValueError):
        return None
