import asyncio
import hmac
import json
import logging
import os
import sys
import time
from decimal import Decimal, InvalidOperation
from typing import Any
from fastapi import FastAPI, HTTPException, Request
import uvicorn

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

from backtest_engine.live.trading212.config import (
    Trading212Config,
    Trading212FailsafeError,
    resolve_t212_env,
)
from backtest_engine.live.trading212.client import Trading212Client
from backtest_engine.live.trading212.resolver import Trading212TickerResolver
from backtest_engine.live.trading212.bootstrapper import Trading212Bootstrapper
from backtest_engine.live.trading212.ingestor import Trading212PriceIngestor

from backtest_engine.live.connection import (
    close_async_pool,
    get_async_pool,
    get_db_connection,
    get_redis_client,
    init_async_pool,
    run_postgres_keep_alive_task,
)
from backtest_engine.live.utils import (
    T212_STATIC_MAPPING,
    build_safe_error_response,
    handle_http_or_internal_exception,
)

from contextlib import asynccontextmanager

logger = logging.getLogger("ingestor")
KEEPALIVE_REDIS_TIMEOUT_SECONDS = 2.0
_NO_STORE_PATHS = frozenset({"/health", "/keep-alive"})

@asynccontextmanager
async def lifespan(app: FastAPI):
    global background_tasks, t212_ingestor
    import asyncio

    # Initialize Trading 212 Client and Ingestor dynamically if not initialized (Uvicorn worker re-import)
    if t212_ingestor is None:
        t212_env = resolve_t212_env(enforce_ingestor_match=True)
        t212_config = Trading212Config(env=t212_env)
        try:
            t212_config.validate()
            t212_client = Trading212Client(t212_config)
            t212_ingestor = Trading212PriceIngestor(t212_client)
            logger.info("[Runner] Trading 212 client and ingestor initialized in lifespan (env=%s).", t212_env)
        except Trading212FailsafeError:
            raise
        except Exception as e:
            logger.warning("[Runner] Trading 212 not configured (env=%s): %s. Skipping.", t212_env, e)
            t212_ingestor = None

    polling_interval = int(os.getenv("T212_POLLING_INTERVAL", "60"))

    if t212_ingestor is not None:
        background_tasks.append(
            asyncio.create_task(
                t212_ingestor.start_loop_async(interval_seconds=polling_interval)
            )
        )
        logger.info("[Runner] Started background async Trading 212 polling task.")

    # Initialize asyncpg pool for /prices fallback in web mode
    db_url = os.getenv("DATABASE_URL")
    if db_url:
        await init_async_pool(db_url)

    # Start database keep-alive heartbeat task
    background_tasks.append(
        asyncio.create_task(
            run_postgres_keep_alive_task()
        )
    )
    logger.info("[Runner] Started background async PostgreSQL keep-alive task.")

    yield

    if t212_ingestor is not None:
        t212_ingestor._running = False

    # Cancel all background tasks to ensure clean exit
    for task in background_tasks:
        task.cancel()

    for task in background_tasks:
        try:
            await task
        except asyncio.CancelledError:
            pass
    await close_async_pool()
    logger.info("[Runner] Stopped background async polling tasks.")

app = FastAPI(title="Trading 212 Price Ingestor API", lifespan=lifespan)
t212_ingestor = None
background_tasks = []


def safe_error_response(exc: Exception, request: Request) -> Any:
    """Return a masked 500 JSONResponse in production or detailed trace when DEBUG=true."""
    return build_safe_error_response(exc, request, error_logger=logger)


@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception) -> Any:
    """Preserve HTTPException status/headers and mask unexpected internal errors."""
    return handle_http_or_internal_exception(request, exc, error_logger=logger)


@app.middleware("http")
async def add_monitoring_cache_headers(request: Request, call_next):
    """Ensure liveness and keep-alive responses are never cached by edge/intermediaries."""
    response = await call_next(request)
    path = request.url.path
    if len(path) > 1 and path.endswith("/"):
        path = path.rstrip("/")
    if path in _NO_STORE_PATHS:
        response.headers["Cache-Control"] = "no-store"
    return response


def _record_redis_keepalive() -> None:
    """Write keep-alive heartbeat key to Redis synchronously (intended for thread offload)."""
    redis_client = get_redis_client()
    if redis_client:
        redis_client.set("ping:keepalive", str(time.time()))


@app.api_route("/health", methods=["GET", "HEAD"])
@app.api_route("/health/", methods=["GET", "HEAD"])
def health_check() -> dict[str, str]:
    """Static dependency-free liveness probe."""
    return {"status": "healthy"}


@app.api_route("/keep-alive", methods=["GET", "HEAD"])
@app.api_route("/keep-alive/", methods=["GET", "HEAD"])
async def keep_alive() -> dict[str, Any]:
    """Keep-alive probe with non-blocking bounded-timeout Redis heartbeat."""
    try:
        await asyncio.wait_for(
            asyncio.to_thread(_record_redis_keepalive),
            timeout=KEEPALIVE_REDIS_TIMEOUT_SECONDS,
        )
    except asyncio.TimeoutError:
        logger.warning(
            "[KeepAlive] Timed out writing keep-alive to Redis after %.1fs.",
            KEEPALIVE_REDIS_TIMEOUT_SECONDS,
        )
    except Exception as exc:
        logger.warning(
            "[KeepAlive] Failed to write keep-alive to Redis (%s): %s",
            type(exc).__name__,
            exc,
        )
    return {"status": "alive", "timestamp": time.time()}

_PRICE_KEY_TICKERS = tuple(sorted({str(asset).strip().lower() for asset in T212_STATIC_MAPPING}))


def _require_ingestor_auth(request: Request) -> None:
    expected = os.getenv("INGESTOR_API_KEY", "").strip()
    if not expected:
        raise HTTPException(
            status_code=503,
            detail="Price endpoint authentication is not configured",
        )
    header = request.headers.get("authorization", "")
    scheme, _, provided = header.partition(" ")
    if scheme.lower() != "bearer" or not provided:
        raise HTTPException(status_code=401, detail="Authentication required")
    if not hmac.compare_digest(provided.strip(), expected):
        raise HTTPException(status_code=401, detail="Invalid credentials")


def _parse_redis_price(raw_value: Any) -> float | None:
    if raw_value is None:
        return None
    try:
        if isinstance(raw_value, bytes):
            raw_value = raw_value.decode("utf-8")
        payload = json.loads(raw_value)
        raw_price = payload.get("price") if isinstance(payload, dict) else payload
        price = Decimal(str(raw_price))
        if not price.is_finite() or price <= 0:
            return None
        return float(price)
    except (InvalidOperation, TypeError, ValueError, json.JSONDecodeError):
        return None


@app.get("/prices")
async def get_prices(request: Request) -> dict[str, float]:
    _require_ingestor_auth(request)

    # 1. Single MGET round-trip on the known canonical price keys.
    redis_client = get_redis_client()
    if redis_client:
        try:
            keys = [f"price:{ticker}" for ticker in _PRICE_KEY_TICKERS]
            values = await asyncio.to_thread(redis_client.mget, keys)
            prices: dict[str, float] = {}
            for ticker, raw_value in zip(_PRICE_KEY_TICKERS, values):
                parsed = _parse_redis_price(raw_value)
                if parsed is not None:
                    prices[ticker] = parsed
            if prices:
                return prices
        except Exception as exc:
            logger.warning("[Runner] Failed to fetch prices from Redis: %s", type(exc).__name__)

    # 2. Fallback to PostgreSQL via asyncpg pool.
    db_url = os.getenv("DATABASE_URL")
    if db_url:
        try:
            try:
                pool = await get_async_pool()
            except RuntimeError:
                pool = await init_async_pool(db_url)
            async with pool.acquire() as conn:
                rows = await conn.fetch("SELECT ticker, price FROM live_prices")
            prices = {}
            for ticker, price in rows:
                try:
                    dec_price = Decimal(str(price))
                    if dec_price.is_finite():
                        prices[str(ticker).lower()] = float(dec_price)
                except (InvalidOperation, TypeError, ValueError):
                    continue
            return prices
        except Exception as exc:
            logger.warning("[Runner] Failed to fetch prices from PostgreSQL: %s", type(exc).__name__)

    # 3. Fallback to local JSON cache.
    prices = {}
    if t212_ingestor is not None:
        prices.update(t212_ingestor.read_cache())
    return prices

def main():
    global t212_ingestor

    # 1. Initialize Trading 212 Client and Ingestor
    t212_env = resolve_t212_env(enforce_ingestor_match=True)
    t212_config = Trading212Config(env=t212_env)
    try:
        t212_config.validate()
        t212_client = Trading212Client(t212_config)
        t212_ingestor = Trading212PriceIngestor(t212_client)
        logger.info("[Runner] Trading 212 client and ingestor initialized successfully (env=%s).", t212_env)
    except Trading212FailsafeError:
        raise
    except Exception as e:
        logger.error("[Runner] Trading 212 not configured (env=%s): %s. Skipping.", t212_env, e)
        t212_ingestor = None

    if t212_ingestor is None:
        logger.error("[Runner] Trading 212 is not configured. Exiting.")
        sys.exit(1)

    # 3. Bootstrapping (optional for T212, executed asynchronously in background)
    bootstrap_env = os.getenv("T212_BOOTSTRAP", "false").lower()
    if bootstrap_env in ("true", "1", "yes") and t212_ingestor is not None:
        import threading
        def _run_bootstrap():
            logger.info("[Runner] Running bootstrap procedure in background thread...")
            try:
                resolver = Trading212TickerResolver(t212_client)
                bootstrapper = Trading212Bootstrapper(t212_client, resolver)
                bootstrapper.bootstrap()
            except Exception as e:
                logger.exception("[Runner] Bootstrap failed: %s", e)
        threading.Thread(target=_run_bootstrap, daemon=True, name="t212-bootstrapper").start()

    # 4. Mode routing
    mode = os.getenv("T212_INGESTOR_MODE", "worker").lower()
    polling_interval = int(os.getenv("T212_POLLING_INTERVAL", "60"))

    if mode == "web":
        port = int(os.getenv("PORT", "8080"))
        host = os.getenv("HOST", "0.0.0.0")
        forwarded_allow_ips = os.getenv("FORWARDED_ALLOW_IPS", "*")
        logger.info("[Runner] Starting ingestor in WEB mode on %s:%s...", host, port)
        uvicorn.run(
            "run_ingestor:app",
            host=host,
            port=port,
            log_level="info",
            reload=False,
            proxy_headers=True,
            forwarded_allow_ips=forwarded_allow_ips,
        )
    else:
        logger.info("[Runner] Starting ingestor in WORKER mode (async)...")
        import asyncio
        async def run_loops():
            await t212_ingestor.start_loop_async(interval_seconds=polling_interval)
        try:
            asyncio.run(run_loops())
        except KeyboardInterrupt:
            logger.info("[Runner] Ingestor stopped by keyboard interrupt.")

if __name__ == "__main__":
    main()
