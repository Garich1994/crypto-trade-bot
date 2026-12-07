"""CryptoPilot Market Data Engine — единый источник рыночных данных (Phase 03). См. docs/MARKET_DATA_ENGINE.md."""
from market_data.engine import EXECUTION_REFERENCE, MarketDataEngine, engine, set_engine
from market_data.errors import (BadRequest, DataAgentError, DataStale, MarketDataError, RateLimited,
                                SourceRestricted, SourceUnavailable, StorageLimit)
from market_data.models import TIMEFRAMES, Candle, Instrument, Quote

__all__ = ["MarketDataEngine", "engine", "set_engine", "EXECUTION_REFERENCE", "BadRequest", "DataAgentError",
           "DataStale", "MarketDataError", "RateLimited", "SourceRestricted", "SourceUnavailable", "StorageLimit",
           "TIMEFRAMES", "Candle", "Instrument", "Quote"]
