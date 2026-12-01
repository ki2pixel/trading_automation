from abc import ABC, abstractmethod
import os
from typing import Dict


CANDLES_RETENTION_DAYS_ENV = "LIVE_CANDLES_RETENTION_DAYS"
DEFAULT_CANDLES_RETENTION_DAYS = 30


def resolve_candles_retention_days() -> int:
    """Return the `live_candles_1m` retention window in days.

    Mirrors ``resolve_eval_retention_hours`` in ``paper_trading/engine.py``:
    unset or blank falls back to the default, malformed values fail fast instead
    of silently truncating (or never purging) live history.
    """
    raw = os.getenv(CANDLES_RETENTION_DAYS_ENV)
    if raw is None or raw.strip() == "":
        return DEFAULT_CANDLES_RETENTION_DAYS
    try:
        days = int(raw)
    except ValueError as exc:
        raise ValueError(
            f"{CANDLES_RETENTION_DAYS_ENV} must be an integer, got {raw!r}"
        ) from exc
    if days < 1:
        raise ValueError(f"{CANDLES_RETENTION_DAYS_ENV} must be >= 1, got {days}")
    return days


class BasePriceIngestor(ABC):
    """Base class defining the contract for real-time price ingestors."""

    @abstractmethod
    def poll_and_cache(self) -> Dict[str, float]:
        """Polls prices from the API and caches them locally, to Redis, and PostgreSQL."""
        pass

    @abstractmethod
    def start_loop(self, interval_seconds: int = 60) -> None:
        """Starts a blocking loop to poll prices periodically."""
        pass

    @abstractmethod
    async def start_loop_async(self, interval_seconds: int = 60) -> None:
        """Starts an async loop to poll prices periodically."""
        pass
