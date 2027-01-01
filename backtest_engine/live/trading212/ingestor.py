import json
import logging
import os
import tempfile
import time
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Dict, Optional
from backtest_engine.live.trading212.client import Trading212Client
from backtest_engine.live.connection import get_db_connection, get_redis_client
from backtest_engine.live.ingestion.base import BasePriceIngestor, resolve_candles_retention_days
from backtest_engine.live.utils import (
    T212_STATIC_MAPPING,
    get_effective_market_hours,
    is_market_open,
)

logger = logging.getLogger("papertrader")


class Trading212PriceIngestor(BasePriceIngestor):
    """Tâche d'ingestion de prix pour récupérer les cotations via positions."""

    def __init__(self, client: Trading212Client, cache_path: Optional[str] = None):
        self.client = client
        self.cache_path = cache_path or os.getenv("T212_PRICE_CACHE_PATH") or "/tmp/t212_prices.json"
        self._market_hours = self._load_market_hours()
        self._init_db()

    @staticmethod
    def _load_market_hours() -> Dict[str, Any]:
        path = os.path.join(os.path.dirname(__file__), "../../../configs/market_hours.json")
        try:
            with open(path, "r", encoding="utf-8") as f:
                base_hours = json.load(f)
            return get_effective_market_hours(base_hours)
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            logger.warning("[PriceIngestor] Unable to load market hours; no candles will be written: %s", exc)
            return {}

    def _is_market_open(self, ticker: str) -> bool:
        return is_market_open(
            ticker,
            self._market_hours,
            current_time=datetime.now(timezone.utc),
        )

    def _init_db(self) -> None:
        """Creates the prices table if DATABASE_URL is set."""
        if not os.getenv("DATABASE_URL"):
            logger.info("[PriceIngestor] PostgreSQL database not configured. Skipping initialization.")
            return
        try:
            with get_db_connection() as conn:
                with conn.cursor() as cur:
                    cur.execute("""
                        CREATE TABLE IF NOT EXISTS live_prices (
                            ticker VARCHAR(50) PRIMARY KEY,
                            price NUMERIC(15, 6) NOT NULL,
                            source VARCHAR(50) NOT NULL DEFAULT 'trading212',
                            updated_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
                        );
                    """)
                    cur.execute("""
                        CREATE TABLE IF NOT EXISTS live_candles_1m (
                            ticker VARCHAR(50),
                            timestamp_minute TIMESTAMP WITH TIME ZONE,
                            open NUMERIC(15, 6) NOT NULL,
                            high NUMERIC(15, 6) NOT NULL,
                            low NUMERIC(15, 6) NOT NULL,
                            close NUMERIC(15, 6) NOT NULL,
                            PRIMARY KEY (ticker, timestamp_minute)
                        );
                    """)
                    conn.commit()
                logger.info("[PriceIngestor] PostgreSQL prices table initialized.")
        except Exception as exc:
            logger.exception("[PriceIngestor] Failed to initialize PostgreSQL table: %s", exc)

    def poll_and_cache(self) -> Dict[str, float]:
        """Polls open positions, extracts current prices, and saves them to the cache file."""
        logger.debug("[PriceIngestor] Polling Trading 212 positions for realtime prices...")
        try:
            positions = self.client.get_positions()
        except Exception as e:
            logger.warning("[PriceIngestor] Error fetching positions: %s", e)
            return self.read_cache()

        # Translation map: Internal T212 API tickers -> canonical lower-case frontend tickers
        ticker_translation = {str(v).lower(): str(k).lower() for k, v in T212_STATIC_MAPPING.items()}

        decimal_prices: Dict[str, Decimal] = {}
        for pos in positions:
            raw_ticker = pos.get("instrument", {}).get("ticker")
            normalized_raw = str(raw_ticker).lower() if raw_ticker is not None else ""
            if normalized_raw not in ticker_translation:
                logger.warning("[PriceIngestor] Ignoring unauthorized raw ticker: %s", raw_ticker)
                continue
            ticker = ticker_translation[normalized_raw]

            price = pos.get("currentPrice")
            if price is None:
                price = pos.get("price")

            if price is not None:
                try:
                    dec_price = Decimal(str(price))
                    if not dec_price.is_finite() or dec_price <= 0:
                        continue
                    decimal_prices[ticker] = dec_price
                except (InvalidOperation, ValueError, TypeError):
                    continue

        if decimal_prices:
            self._write_cache(decimal_prices)
            logger.info("[PriceIngestor] Successfully ingested and cached %d prices.", len(decimal_prices))
        else:
            logger.info("[PriceIngestor] No pricing data found in positions.")

        # External JSON/API boundary keeps numeric floats.
        return {ticker: float(price) for ticker, price in decimal_prices.items()}

    def _write_cache(self, prices: Dict[str, Any]) -> None:
        """Writes price dictionary to DB, Redis, and local JSON (in consistency order)."""
        normalized_prices: Dict[str, Decimal] = {}
        for ticker, raw_price in prices.items():
            try:
                dec_price = Decimal(str(raw_price))
            except (InvalidOperation, TypeError, ValueError):
                logger.warning("[PriceIngestor] Ignoring invalid price for %s: %r", ticker, raw_price)
                continue
            if not dec_price.is_finite() or dec_price <= 0:
                logger.warning("[PriceIngestor] Ignoring non-positive price for %s: %r", ticker, raw_price)
                continue
            normalized_prices[str(ticker).strip().lower()] = dec_price

        open_prices = {
            ticker: price
            for ticker, price in normalized_prices.items()
            if self._is_market_open(ticker)
        }
        if normalized_prices and not open_prices:
            logger.info("[PriceIngestor] Market closed for all polled assets; skipping price/candle writes.")

        # ── Phase 1: PostgreSQL (must succeed first, single transaction) ──
        pg_succeeded = False
        retention_days = resolve_candles_retention_days()
        purge_ran = False
        if not os.getenv("DATABASE_URL"):
            pg_succeeded = True
        elif open_prices:
            try:
                with get_db_connection() as conn:
                    with conn.cursor() as cur:
                        tickers = list(open_prices.keys())
                        cur.executemany(
                            """
                            INSERT INTO live_prices (ticker, price, source, updated_at)
                            VALUES (%s, %s, 'trading212', CURRENT_TIMESTAMP)
                            ON CONFLICT (ticker)
                            DO UPDATE SET price = EXCLUDED.price, source = 'trading212', updated_at = CURRENT_TIMESTAMP;
                            """,
                            [(ticker, open_prices[ticker]) for ticker in tickers],
                        )
                        cur.executemany(
                            """
                            INSERT INTO live_candles_1m (ticker, timestamp_minute, open, high, low, close)
                            VALUES (%s, date_trunc('minute', CURRENT_TIMESTAMP), %s, %s, %s, %s)
                            ON CONFLICT (ticker, timestamp_minute)
                            DO UPDATE SET
                                high = GREATEST(live_candles_1m.high, EXCLUDED.high),
                                low = LEAST(live_candles_1m.low, EXCLUDED.low),
                                close = EXCLUDED.close;
                            """,
                            [
                                (ticker, open_prices[ticker], open_prices[ticker], open_prices[ticker], open_prices[ticker])
                                for ticker in tickers
                            ],
                        )
                        purge_ran = self._should_purge_candles()
                        if purge_ran:
                            cur.execute(
                                "DELETE FROM live_candles_1m WHERE timestamp_minute < NOW() - make_interval(days => %s)",
                                (retention_days,),
                            )
                        conn.commit()
                    if purge_ran:
                        self._mark_candles_purged()
                    pg_succeeded = True
                    logger.info(
                        "[PriceIngestor] Updated %d prices and 1m candles in PostgreSQL.",
                        len(open_prices),
                    )
            except Exception as exc:
                logger.exception("[PriceIngestor] Failed to write to PostgreSQL cache: %s", exc)
        else:
            pg_succeeded = True

        # ── Phase 2: Redis (only after PG commits successfully) ──
        if pg_succeeded and open_prices:
            redis_client = get_redis_client()
            if redis_client:
                try:
                    pipe = redis_client.pipeline()
                    now_str = datetime.now(timezone.utc).isoformat()
                    for ticker, price in open_prices.items():
                        price_payload = json.dumps({
                            "price": str(price),
                            "timestamp": now_str
                        })
                        pipe.set(f"price:{ticker}", price_payload, ex=180)
                    pipe.execute()
                    logger.info("[PriceIngestor] Published %d prices to Redis.", len(open_prices))
                except Exception as exc:
                    logger.warning("[PriceIngestor] Failed to write to Redis cache: %s", exc)

        # ── Phase 3: Local JSON cache (best-effort, non-critical) ──
        if not open_prices:
            return
        temp_path = None
        try:
            target_dir = os.path.dirname(os.path.abspath(self.cache_path)) or "."
            os.makedirs(target_dir, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                mode="w",
                dir=target_dir,
                prefix=os.path.basename(self.cache_path) + ".",
                suffix=".tmp",
                delete=False,
            ) as f:
                temp_path = f.name
                # JSON has no decimal type: serialize as numbers at the external boundary.
                json.dump({ticker: float(price) for ticker, price in open_prices.items()}, f)
            os.replace(temp_path, self.cache_path)
            temp_path = None
        except Exception as exc:
            logger.warning("[PriceIngestor] Failed to write price cache: %s", exc)
        finally:
            if temp_path:
                try:
                    os.unlink(temp_path)
                except OSError:
                    pass

    def read_cache(self) -> Dict[str, float]:
        """Reads cached prices from the JSON file."""
        if not os.path.exists(self.cache_path):
            return {}
        try:
            with open(self.cache_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                return {}
            return {str(k).lower(): float(v) for k, v in data.items()}
        except Exception as exc:
            logger.warning("[PriceIngestor] Failed to read price cache: %s", exc)
            return {}

    def start_loop(self, interval_seconds: int = 60) -> None:
        """Starts a blocking loop that polls prices at the specified interval."""
        logger.info("[PriceIngestor] Starting polling loop. Interval: %ss", interval_seconds)
        import signal
        self._running = True

        def handle_signal(signum, frame):
            logger.info("[PriceIngestor] Received signal %s. Stopping loop gracefully...", signum)
            self._running = False

        try:
            signal.signal(signal.SIGTERM, handle_signal)
            signal.signal(signal.SIGINT, handle_signal)
        except ValueError:
            pass

        while self._running:
            try:
                self.poll_and_cache()
            except Exception as exc:
                logger.exception("[PriceIngestor] Unexpected error in polling loop: %s", exc)

            for _ in range(interval_seconds):
                if not self._running:
                    break
                time.sleep(1)
        logger.info("[PriceIngestor] Polling loop stopped cleanly.")

    async def start_loop_async(self, interval_seconds: int = 60) -> None:
        """Starts a non-blocking async loop that polls prices at the specified interval."""
        logger.info("[PriceIngestor] Starting async polling loop. Interval: %ss", interval_seconds)
        import asyncio
        self._running = True

        while self._running:
            try:
                await asyncio.to_thread(self.poll_and_cache)
            except Exception as exc:
                logger.exception("[PriceIngestor] Unexpected error in async polling loop: %s", exc)

            for _ in range(interval_seconds):
                if not self._running:
                    break
                await asyncio.sleep(1)
        logger.info("[PriceIngestor] Async polling loop stopped cleanly.")


if __name__ == "__main__":
    # Executable entry point for manual validation
    from backtest_engine.live.trading212.config import Trading212Config

    config = Trading212Config()
    client = Trading212Client(config)
    ingestor = Trading212PriceIngestor(client)
    ingestor.poll_and_cache()
