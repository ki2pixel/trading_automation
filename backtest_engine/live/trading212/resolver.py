import os
import json
import logging
import tempfile
import time
import fcntl
from typing import Dict, List, Any
from backtest_engine.live.trading212.client import Trading212Client
from backtest_engine.live.utils import T212_STATIC_MAPPING

logger = logging.getLogger("papertrader")


class Trading212TickerResolver:
    """Service to map shortlist assets to precise Trading 212 tickers in EUR."""

    # Static validated mappings for the 21 unique assets to T212 EUR tickers
    STATIC_MAPPING = T212_STATIC_MAPPING


    def __init__(
        self,
        client: Trading212Client,
        cache_paths: List[str] = ["/tmp/t212_instruments.json", "/tmp/instruments.json"],
    ):
        self.client = client
        self.cache_paths = cache_paths
        self.instruments: List[Dict[str, Any]] = []
        self._static_mapping_lower = {
            str(asset).strip().lower(): ticker
            for asset, ticker in self.STATIC_MAPPING.items()
        }

    def get_instruments_cache_path(self) -> str:
        """Returns the primary cache path or the first available writeable path."""
        for path in self.cache_paths:
            if os.path.exists(path):
                return path
        return self.cache_paths[0]

    def _load_instruments(self, force_refresh: bool = False) -> List[Dict[str, Any]]:
        """Loads instruments from cache or fetches from API if cache is stale or missing."""
        cache_path = self.get_instruments_cache_path()
        now = time.time()

        # Check if cache exists and is fresh (< 1 hour old)
        if not force_refresh and os.path.exists(cache_path):
            mtime = os.path.getmtime(cache_path)
            if now - mtime < 3600:
                try:
                    with open(cache_path, "r") as f:
                        # L1-FIX: Shared lock for concurrent reads
                        fcntl.flock(f.fileno(), fcntl.LOCK_SH)
                        self.instruments = json.load(f)
                        fcntl.flock(f.fileno(), fcntl.LOCK_UN)
                    if self.instruments:
                        return self.instruments
                except Exception as e:
                    logger.warning("[TickerResolver] Stale instruments cache read error: %s", e)

        # Cache missing, stale, or refresh forced -> fetch from API
        logger.info("[TickerResolver] Fetching and caching instruments list...")
        tmp_path = None
        try:
            self.instruments = self.client.get_instruments()
            os.makedirs(os.path.dirname(cache_path), exist_ok=True)
            # Atomic write via unique temp file + rename to avoid cross-process collisions.
            with tempfile.NamedTemporaryFile(
                mode="w",
                dir=os.path.dirname(cache_path) or ".",
                prefix=os.path.basename(cache_path) + ".",
                suffix=".tmp",
                delete=False,
            ) as f:
                tmp_path = f.name
                fcntl.flock(f.fileno(), fcntl.LOCK_EX)
                try:
                    json.dump(self.instruments, f)
                    f.flush()
                finally:
                    fcntl.flock(f.fileno(), fcntl.LOCK_UN)
            os.replace(tmp_path, cache_path)
            tmp_path = None
            return self.instruments
        except Exception as e:
            logger.warning("[TickerResolver] Failed to refresh instruments list: %s", e)
            # Fallback to loading whatever exists in cache even if stale
            if os.path.exists(cache_path):
                try:
                    with open(cache_path, "r") as f:
                        self.instruments = json.load(f)
                    return self.instruments
                except Exception:
                    pass
            raise e
        finally:
            if tmp_path:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass

    def resolve(self, asset: str) -> str:
        """Resolves an asset string to its precise Trading 212 ticker symbol."""
        normalized_asset = str(asset).strip().lower()
        # 1. First check the static mapping (case-insensitive canonical lookup)
        if normalized_asset in self._static_mapping_lower:
            return self._static_mapping_lower[normalized_asset]

        # 2. Dynamic lookup fallback using cache
        if not self.instruments:
            self._load_instruments()

        # Standard cleaning of queries (removing suffixes like .DE, deeur, etc.)
        query = normalized_asset
        for suffix in [".de", ".co", ".mc", "deeur", "iteur", "nleur", "freur", "beeur"]:
            if query.endswith(suffix):
                query = query[:-len(suffix)]
                break

        account_currency = os.getenv("T212_ACCOUNT_CURRENCY", "EUR").upper()
        currency_mismatches = []
        matches = []
        for inst in self.instruments:
            ticker = str(inst.get("ticker", "")).lower()
            name = str(inst.get("name", "")).lower()
            short_name = str(inst.get("shortName", "")).lower()
            isin = str(inst.get("isin", "")).lower()
            inst_currency = str(inst.get("currencyCode", "")).upper()

            if query == ticker or query == short_name or query == isin:
                score = 100
            elif query in ticker or query in name or query in short_name:
                score = 50
            else:
                continue

            if inst_currency != account_currency:
                currency_mismatches.append(inst.get("ticker"))
                continue
            if inst_currency == "EUR":
                score += 10
            matches.append((score, inst))

        if matches:
            # Sort by score descending, then deterministically by ticker.
            matches.sort(key=lambda x: (-x[0], str(x[1].get("ticker", ""))))
            resolved = matches[0][1].get("ticker")
            logger.info("[TickerResolver] Dynamic mapping fallback: %s -> %s", asset, resolved)
            return resolved

        if currency_mismatches:
            raise ValueError(
                f"[TickerResolver] No {account_currency} instrument found for {asset}; "
                f"rejected currency mismatches: {sorted(set(currency_mismatches))}. "
                "Aborting to respect single-currency account constraint."
            )

        raise ValueError(f"Could not resolve Trading 212 ticker for asset: {asset}")
