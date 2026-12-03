from abc import ABC, abstractmethod
import os
from typing import Dict, Hashable, Optional

from backtest_engine.live.utils import PeriodicGate


CANDLES_RETENTION_DAYS_ENV = "LIVE_CANDLES_RETENTION_DAYS"
DEFAULT_CANDLES_RETENTION_DAYS = 30
CANDLES_PURGE_INTERVAL_SECONDS = 3600.0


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

    _candles_purge_gate: Optional[PeriodicGate] = None

    def _get_candles_purge_gate(self) -> PeriodicGate:
        if self._candles_purge_gate is None:
            self._candles_purge_gate = PeriodicGate(CANDLES_PURGE_INTERVAL_SECONDS)
        return self._candles_purge_gate

    def _should_purge_candles(self, key: Hashable = None) -> bool:
        """Return True when the hourly `live_candles_1m` retention delete is due."""
        return self._get_candles_purge_gate().is_due(key)

    def _mark_candles_purged(self, key: Hashable = None) -> None:
        """Record a committed `live_candles_1m` retention delete."""
        self._get_candles_purge_gate().record(key)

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
