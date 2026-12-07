"""Ошибки Market Data Engine. Наследуются от DataAgentError — старый код ловит их без изменений."""
from __future__ import annotations


class DataAgentError(Exception):
    """Понятная наружу ошибка сбора данных (без трейсбека для пользователя)."""


class MarketDataError(DataAgentError):
    code = "DATA_ERROR"
    retryable = True


class BadRequest(MarketDataError):
    """Запрос отклонён биржей (неизвестный тикер, неверный параметр) — повтор не поможет."""
    code = "BAD_REQUEST"
    retryable = False


class SourceRestricted(MarketDataError):
    """Источник недоступен из текущего региона (HTTP 451/403 гео-блок). Ограничение НЕ обходится."""
    code = "SOURCE_RESTRICTED"
    retryable = False


class RateLimited(MarketDataError):
    """Биржа ограничила частоту (429/418/403 «too frequent»). Источник уходит на паузу."""
    code = "RATE_LIMITED"

    def __init__(self, msg: str, retry_after: float | None = None):
        super().__init__(msg)
        self.retry_after = retry_after


class SourceUnavailable(MarketDataError):
    """Сеть/таймаут/5xx или источник временно выключен автоматом-предохранителем."""
    code = "SOURCE_UNAVAILABLE"


class DataStale(MarketDataError):
    """Данные есть, но старше допустимого возраста."""
    code = "DATA_STALE"


class StorageLimit(MarketDataError):
    """Историческое хранилище достигло лимита размера — загрузка остановлена."""
    code = "STORAGE_LIMIT"
    retryable = False
