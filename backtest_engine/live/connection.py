import asyncio
import logging
import os
import ssl
import psycopg2
from psycopg2 import pool
from contextlib import contextmanager
import redis
import threading
from typing import Generator, Optional, Any, Union
from urllib.parse import urlparse, parse_qs

logger = logging.getLogger("papertrader")

__all__ = [
    "init_async_pool",
    "get_async_pool",
    "close_async_pool",
    "get_db_pool",
    "get_db_connection",
    "get_sync_connection",
    "get_redis_client",
    "get_async_redis_client",
    "run_postgres_keep_alive_task",
    "FailoverRedisClient",
    "FailoverPipeline",
]

# Load env variables if python-dotenv is available
try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

from backtest_engine.live.utils import NETWORK_TIMEOUT_DEFAULT

# PostgreSQL Pool (Synchronous — psycopg2)
_db_pool: Optional[pool.ThreadedConnectionPool] = None

# PostgreSQL Pool (Asynchronous — asyncpg, FastAPI only)
_async_pool: Optional[Any] = None  # Optional[asyncpg.Pool], lazy-imported


def _build_asyncpg_ssl(dsn: str) -> Union[ssl.SSLContext, bool]:
    """Parse sslmode from DSN and return an ssl.SSLContext if required."""
    parsed = urlparse(dsn)
    qs = parse_qs(parsed.query)
    sslmode = qs.get("sslmode", ["prefer"])[0]

    # mTLS environment support
    ssl_cert = os.getenv("DB_SSL_CERT")
    ssl_key = os.getenv("DB_SSL_KEY")
    ssl_ca = os.getenv("DB_SSL_CA")

    if ssl_cert and ssl_key:
        ctx = ssl.create_default_context(ssl.Purpose.SERVER_AUTH)
        ctx.load_cert_chain(certfile=ssl_cert, keyfile=ssl_key)
        if ssl_ca:
            ctx.load_verify_locations(cafile=ssl_ca)
            ctx.verify_mode = ssl.CERT_REQUIRED
        else:
            raise ValueError(
                "DB_SSL_CA is required when DB_SSL_CERT and DB_SSL_KEY are configured "
                "(mTLS authentication requires server certificate verification)."
            )
        # Preserve hostname verification unless verify-ca/require explicitly disables it.
        ctx.check_hostname = sslmode not in ("verify-ca", "require")
        return ctx

    if sslmode in ("require", "verify-ca", "verify-full"):
        ctx = ssl.create_default_context()
        if sslmode == "require":
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
        elif sslmode in ("verify-ca", "verify-full"):
            if ssl_ca:
                ctx.load_verify_locations(cafile=ssl_ca)
            ctx.verify_mode = ssl.CERT_REQUIRED
            if sslmode == "verify-ca":
                ctx.check_hostname = False
        return ctx
    return False  # asyncpg interprets False as "no SSL"


async def init_async_pool(dsn: str, min_size: int = 2, max_size: int = 10) -> Any:
    """
    Initialize the asyncpg connection pool for FastAPI async endpoints.

    Must be called once during application startup (lifespan).
    The existing psycopg2 pool is NOT affected.
    """
    import asyncpg

    global _async_pool
    if _async_pool is not None:
        return _async_pool

    ssl_ctx = _build_asyncpg_ssl(dsn)

    min_sz = int(os.getenv("ASYNC_DB_POOL_MIN", str(min_size)))
    max_sz = int(os.getenv("ASYNC_DB_POOL_MAX", str(max_size)))
    connect_timeout = float(os.getenv("ASYNC_DB_CONNECT_TIMEOUT", str(NETWORK_TIMEOUT_DEFAULT)))
    command_timeout = float(os.getenv("ASYNC_DB_COMMAND_TIMEOUT", "15"))
    inactive_lifetime = float(os.getenv("ASYNC_DB_MAX_INACTIVE_LIFETIME", "300"))

    _async_pool = await asyncpg.create_pool(
        dsn,
        min_size=min_sz,
        max_size=max_sz,
        ssl=ssl_ctx,
        timeout=connect_timeout,
        command_timeout=command_timeout,
        max_inactive_connection_lifetime=inactive_lifetime,
        server_settings={"timezone": "UTC"},
    )
    logger.info(
        "[ConnectionManager] asyncpg Pool initialized (min=%s, max=%s, ssl=%s, timeout=%ss, command_timeout=%ss)",
        min_sz,
        max_sz,
        ssl_ctx is not False,
        connect_timeout,
        command_timeout,
    )
    return _async_pool


async def get_async_pool() -> Any:
    """Return the asyncpg pool. Raises RuntimeError if not initialized."""
    if _async_pool is None:
        raise RuntimeError(
            "asyncpg pool not initialized. Call init_async_pool() during app startup."
        )
    return _async_pool


async def close_async_pool() -> None:
    """Gracefully close the asyncpg pool during application shutdown."""
    global _async_pool
    if _async_pool is not None:
        await _async_pool.close()
        _async_pool = None
        logger.info("[ConnectionManager] asyncpg Pool closed.")

_db_pool_lock = threading.Lock()
_db_pool_semaphore: Optional[threading.Semaphore] = None


def _build_psycopg_ssl_params(dsn: str) -> dict[str, Any]:
    """Build psycopg2 TLS keyword arguments consistent with asyncpg/mTLS settings."""
    cert = os.getenv("DB_SSL_CERT")
    key = os.getenv("DB_SSL_KEY")
    ca = os.getenv("DB_SSL_CA")
    qs = parse_qs(urlparse(dsn).query)
    dsn_mode = qs.get("sslmode", [None])[0]
    if not any((cert, key, ca)):
        return {}

    if bool(cert) != bool(key):
        raise ValueError("DB_SSL_CERT and DB_SSL_KEY must both be configured for PostgreSQL mTLS.")
    if not ca:
        raise ValueError(
            "DB_SSL_CA is required when PostgreSQL TLS client certificates are configured."
        )
    params: dict[str, Any] = {
        "sslmode": dsn_mode or "verify-full",
        "sslrootcert": ca,
    }
    if cert and key:
        params["sslcert"] = cert
        params["sslkey"] = key
    return params


def get_db_pool() -> Optional[pool.ThreadedConnectionPool]:
    global _db_pool, _db_pool_semaphore
    if _db_pool is None:
        with _db_pool_lock:
            if _db_pool is None:
                db_url = os.getenv("DATABASE_URL")
                if db_url:
                    try:
                        min_conn = int(os.getenv("DB_POOL_MIN", "2"))
                        max_conn = int(os.getenv("DB_POOL_MAX", "5"))
                        connect_timeout = int(os.getenv("DB_CONNECT_TIMEOUT", str(int(NETWORK_TIMEOUT_DEFAULT))))
                        statement_timeout_ms = int(os.getenv("DB_STATEMENT_TIMEOUT_MS", "30000"))
                        keepalives_idle = int(os.getenv("DB_KEEPALIVES_IDLE", "30"))
                        keepalives_interval = int(os.getenv("DB_KEEPALIVES_INTERVAL", "10"))
                        keepalives_count = int(os.getenv("DB_KEEPALIVES_COUNT", "3"))
                        ssl_params = _build_psycopg_ssl_params(db_url)
                        _db_pool = pool.ThreadedConnectionPool(
                            min_conn,
                            max_conn,
                            db_url,
                            connect_timeout=connect_timeout,
                            keepalives=1,
                            keepalives_idle=keepalives_idle,
                            keepalives_interval=keepalives_interval,
                            keepalives_count=keepalives_count,
                            options=f"-c statement_timeout={statement_timeout_ms}",
                            **ssl_params,
                        )
                        _db_pool_semaphore = threading.Semaphore(max_conn)
                        logger.info(
                            "[ConnectionManager] PostgreSQL ThreadedConnectionPool initialized "
                            "(min=%s, max=%s, connect_timeout=%ss, statement_timeout=%sms, keepalives=%s/%sx%s)",
                            min_conn,
                            max_conn,
                            connect_timeout,
                            statement_timeout_ms,
                            keepalives_idle,
                            keepalives_interval,
                            keepalives_count,
                        )
                    except Exception as e:
                        logger.error(
                            "[ConnectionManager] Failed to initialize PostgreSQL pool (%s).",
                            type(e).__name__,
                        )
    return _db_pool

@contextmanager
def get_db_connection() -> Generator[psycopg2.extensions.connection, None, None]:
    """Context manager for obtaining a database connection from the pool."""
    pool_obj = get_db_pool()
    if not pool_obj:
        raise RuntimeError("[ConnectionManager] ThreadedConnectionPool is uninitialized. Refusing to fallback to direct unmanaged connections to prevent DB exhaustion.")

    # A4-FIX: Timeout on connection acquisition to prevent indefinite blocking
    acquire_timeout = float(os.getenv("DB_POOL_ACQUIRE_TIMEOUT", "10"))
    if _db_pool_semaphore and not _db_pool_semaphore.acquire(timeout=acquire_timeout):
        raise RuntimeError(
            f"[ConnectionManager] Failed to acquire DB connection within {acquire_timeout}s. Pool exhausted."
        )

    try:
        conn = pool_obj.getconn()
        if conn.closed:
            try:
                pool_obj.putconn(conn, close=True)
            except Exception:
                pass
            conn = pool_obj.getconn()

        is_operational_error = False
        try:
            yield conn
        except (psycopg2.OperationalError, psycopg2.InterfaceError):
            is_operational_error = True
            try:
                conn.rollback()
            except Exception:
                pass
            raise
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            raise
        finally:
            try:
                if is_operational_error or conn.closed:
                    pool_obj.putconn(conn, close=True)
                else:
                    pool_obj.putconn(conn)
            except Exception:
                try:
                    conn.close()
                except Exception:
                    pass
    finally:
        if _db_pool_semaphore:
            _db_pool_semaphore.release()

async def run_postgres_keep_alive_task(interval_seconds: int = 14400) -> None:
    """Heartbeat task to keep PostgreSQL alive on Aiven (preventing 24h idle spindown)."""
    import asyncio, logging
    _keepalive_logger = logging.getLogger("keepalive")
    _keepalive_logger.info("Starting PostgreSQL keep-alive loop (interval: %ds)...", interval_seconds)
    while True:
        try:
            db_url = os.getenv("DATABASE_URL")
            if db_url:
                def _heartbeat_once():
                    with get_db_connection() as conn:
                        with conn.cursor() as cur:
                            cur.execute("SELECT 1;")
                            cur.fetchone()
                await asyncio.to_thread(_heartbeat_once)
                _keepalive_logger.info("PostgreSQL heartbeat (SELECT 1;) executed successfully.")
            else:
                _keepalive_logger.warning("DATABASE_URL not set, skipping heartbeat.")
        except Exception as e:
            _keepalive_logger.warning("PostgreSQL heartbeat failed: %s", e)
        
        await asyncio.sleep(interval_seconds)

# Redis Client
_redis_client: Optional[redis.Redis] = None

def _is_upstash_quota_exhausted(redis_url: str, api_key: str, email: str) -> bool:
    """Queries the Upstash Developer API to check if the database limit is reached."""
    if "upstash" not in redis_url.lower():
        return False

    if not email or not api_key:
        logger.info("[UpstashAPI] Missing email or API key, skipping Upstash API check.")
        return False

    import urllib.request
    import urllib.parse
    import json
    import base64

    host = "unknown"
    try:
        parsed_url = urllib.parse.urlparse(redis_url)
        host = parsed_url.hostname or "unknown"
        if host == "unknown":
            return False

        # Get database list
        auth_str = base64.b64encode(f"{email}:{api_key}".encode()).decode()
        req_db = urllib.request.Request("https://api.upstash.com/v2/redis/databases")
        req_db.add_header("Authorization", f"Basic {auth_str}")

        with urllib.request.urlopen(req_db, timeout=5) as response:
            databases = json.loads(response.read())

        db_id = None
        db_limit = 0
        for db in databases:
            db_endpoint = db.get("endpoint", "")
            if db_endpoint in host or host in db_endpoint:
                db_id = db.get("database_id")
                db_limit = db.get("db_request_limit", 0)
                db_state = db.get("state", "active")
                if db_state == "suspended":
                    logger.warning("[UpstashAPI] Database host %s is suspended.", host)
                    return True
                break

        if not db_id:
            logger.warning("[UpstashAPI] Could not find database matching host %s in Upstash account.", host)
            return False

        if db_limit <= 0:
            return False

        # Get database stats
        req_stats = urllib.request.Request(f"https://api.upstash.com/v2/redis/stats/{db_id}")
        req_stats.add_header("Authorization", f"Basic {auth_str}")

        with urllib.request.urlopen(req_stats, timeout=5) as response:
            stats = json.loads(response.read())

        monthly_requests = stats.get("total_monthly_requests", 0)
        logger.info("[UpstashAPI] Database host %s usage: %s/%s requests.", host, monthly_requests, db_limit)
        return monthly_requests >= db_limit

    except Exception as e:
        logger.warning("[UpstashAPI] Error querying Upstash API for host %s: %s", host, type(e).__name__)
        return False


class FailoverPipeline:
    """Proxy pipeline that records commands and replays them on failover if execution fails."""
    def __init__(self, failover_client: "FailoverRedisClient", *args: Any, **kwargs: Any) -> None:
        self._failover_client = failover_client
        self._args = args
        self._kwargs = kwargs
        self._pipeline_client = self._failover_client._active_client
        self._active_pipeline = self._pipeline_client.pipeline(*args, **kwargs)
        self._commands: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []

    def __enter__(self) -> "FailoverPipeline":
        self._active_pipeline.__enter__()
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> Any:
        return self._active_pipeline.__exit__(exc_type, exc_val, exc_tb)

    def __getattr__(self, name: str) -> Any:
        attr = getattr(self._active_pipeline, name)
        if name == "execute":
            def wrapper(*args: Any, **kwargs: Any) -> Any:
                try:
                    return attr(*args, **kwargs)
                except (redis.exceptions.ConnectionError, redis.exceptions.TimeoutError) as e:
                    if (
                        self._pipeline_client is not self._failover_client._secondary_client
                        and self._failover_client._secondary_client is not None
                    ):
                        # _failover is idempotent under its lock: if another thread already
                        # switched to secondary we simply replay on the new active client.
                        self._failover_client._failover(e)
                        self._rebuild_and_replay()
                        return self._active_pipeline.execute(*args, **kwargs)
                    raise
                except redis.exceptions.ResponseError as e:
                    err_msg = str(e).lower()
                    is_quota_error = any(keyword in err_msg for keyword in ("quota", "limit", "max"))
                    if (
                        is_quota_error
                        and self._pipeline_client is not self._failover_client._secondary_client
                        and self._failover_client._secondary_client is not None
                    ):
                        self._failover_client._failover(e)
                        self._rebuild_and_replay()
                        return self._active_pipeline.execute(*args, **kwargs)
                    raise
            return wrapper

        if callable(attr):
            def command_recorder(*args: Any, **kwargs: Any) -> Any:
                self._commands.append((name, args, kwargs))
                return attr(*args, **kwargs)
            return command_recorder

        return attr

    def _rebuild_and_replay(self) -> None:
        """Rebuild the pipeline on the current active client and replay recorded commands."""
        self._pipeline_client = self._failover_client._active_client
        self._active_pipeline = self._pipeline_client.pipeline(*self._args, **self._kwargs)
        for cmd_name, cmd_args, cmd_kwargs in self._commands:
            getattr(self._active_pipeline, cmd_name)(*cmd_args, **cmd_kwargs)


def _redact_redis_url(url: str) -> str:
    """Return a credential-free Redis URL representation for logs."""
    try:
        parsed = urlparse(url)
        host = parsed.hostname or "redis"
        port = f":{parsed.port}" if parsed.port else ""
        return f"{parsed.scheme}://{host}{port}"
    except Exception:
        return "redis://<redacted>"


def _redis_connection_kwargs(
    url: str,
    *,
    secondary: bool = False,
    async_client: bool = False,
) -> dict[str, Any]:
    """Build credential and mTLS aware client kwargs for primary or secondary Redis."""
    pool_max = int(os.getenv("REDIS_POOL_MAX", "40"))
    suffix = "_2" if secondary else ""
    user = os.getenv(f"REDIS_USER{suffix}") or os.getenv("REDIS_USER")
    password = os.getenv(f"REDIS_PASSWORD{suffix}") or os.getenv("REDIS_PASSWORD")

    timeout = NETWORK_TIMEOUT_DEFAULT if async_client else 5
    kwargs: dict[str, Any] = {
        "decode_responses": True,
        "max_connections": pool_max,
        "socket_timeout": timeout,
        "socket_connect_timeout": timeout,
        "retry_on_timeout": True,
    }
    if async_client:
        kwargs["socket_keepalive"] = True
        kwargs["health_check_interval"] = 30
    if user:
        kwargs["username"] = user
    if password:
        kwargs["password"] = password

    if url.startswith("rediss://"):
        cert = os.getenv(f"REDIS_SSL_CERT{suffix}") or os.getenv("REDIS_SSL_CERT")
        key = os.getenv(f"REDIS_SSL_KEY{suffix}") or os.getenv("REDIS_SSL_KEY")
        ca = os.getenv(f"REDIS_SSL_CA{suffix}") or os.getenv("REDIS_SSL_CA")
        if cert and key:
            kwargs["ssl_certfile"] = cert
            kwargs["ssl_keyfile"] = key
        if ca:
            kwargs["ssl_ca_certs"] = ca
            kwargs["ssl_cert_reqs"] = "required"
    return kwargs


class FailoverRedisClient:
    """Wrapper that proxies calls to active Redis database and transparently fails over to secondary client."""
    def __init__(self, primary_url: str, secondary_url: Optional[str] = None) -> None:
        self._primary_url = primary_url
        self._secondary_url = secondary_url

        primary_kwargs = _redis_connection_kwargs(primary_url)
        self._primary_client = redis.Redis.from_url(primary_url, **primary_kwargs)
        self._secondary_client = None
        if secondary_url:
            secondary_kwargs = _redis_connection_kwargs(secondary_url, secondary=True)
            self._secondary_client = redis.Redis.from_url(secondary_url, **secondary_kwargs)

        self._active_client = self._primary_client
        self._is_failed_over = False
        self._failover_lock = threading.Lock()

    def _failover(self, error: Exception) -> None:
        if self._secondary_client is None:
            raise error

        with self._failover_lock:
            if self._is_failed_over:
                # Another thread completed the failover; caller retries on secondary.
                return

            logger.warning(
                "[FailoverRedisClient] Primary Redis (%s) failed (%s); probing secondary (%s).",
                _redact_redis_url(self._primary_url),
                type(error).__name__,
                _redact_redis_url(self._secondary_url or ""),
            )
            try:
                self._secondary_client.ping()
            except Exception as ping_err:
                logger.error(
                    "[FailoverRedisClient] Secondary Redis ping failed (%s); staying on primary.",
                    type(ping_err).__name__,
                )
                raise ping_err

            self._active_client = self._secondary_client
            self._is_failed_over = True
            logger.info("[FailoverRedisClient] Secondary Redis connected successfully.")

    def pipeline(self, *args: Any, **kwargs: Any) -> FailoverPipeline:
        return FailoverPipeline(self, *args, **kwargs)

    def __getattr__(self, name: str) -> Any:
        # A1: Non-callable attributes (properties, etc.) are returned directly
        # at the bottom of this method. Callables get the failover wrapper.
        attr = getattr(self._active_client, name)
        if callable(attr):
            def wrapper(*args: Any, **kwargs: Any) -> Any:
                origin_client = self._active_client
                method = getattr(origin_client, name)
                try:
                    return method(*args, **kwargs)
                except (redis.exceptions.ConnectionError, redis.exceptions.TimeoutError) as e:
                    if (
                        origin_client is not self._secondary_client
                        and self._secondary_client is not None
                    ):
                        # Idempotent under lock: a concurrent thread may already have
                        # switched to the secondary; in that case retry on the active client.
                        self._failover(e)
                        return getattr(self._active_client, name)(*args, **kwargs)
                    raise
                except redis.exceptions.ResponseError as e:
                    err_msg = str(e).lower()
                    is_quota_error = any(keyword in err_msg for keyword in ("quota", "limit", "max"))
                    if (
                        is_quota_error
                        and origin_client is not self._secondary_client
                        and self._secondary_client is not None
                    ):
                        self._failover(e)
                        return getattr(self._active_client, name)(*args, **kwargs)
                    raise
            return wrapper
        return attr


_redis_client_lock = threading.Lock()

def get_redis_client() -> Optional[Union[redis.Redis, FailoverRedisClient]]:
    global _redis_client
    if _redis_client is None:
        with _redis_client_lock:
            if _redis_client is None:
                redis_url = os.getenv("REDIS_URL")
                redis_url_2 = os.getenv("REDIS_URL_2")

                if not redis_url:
                    return None

                if redis_url_2:
                    # Load Upstash credentials
                    redis_api = os.getenv("REDIS_API")
                    redis_2_api = os.getenv("REDIS_2_API")
                    upstash_email = os.getenv("UPSTASH_EMAIL")
                    upstash_2_email = os.getenv("UPSTASH_2_EMAIL")

                    # Default route
                    use_secondary = False

                    if redis_api and upstash_email:
                        logger.info("[ConnectionManager] Checking primary Redis database quota via Upstash API...")
                        if _is_upstash_quota_exhausted(redis_url, redis_api, upstash_email):
                            logger.warning("[ConnectionManager] Primary Redis quota exhausted; routing directly to secondary.")
                            use_secondary = True
                        else:
                            logger.info("[ConnectionManager] Primary Redis quota is OK.")
                    elif redis_api:
                        logger.warning("[ConnectionManager] REDIS_API set without UPSTASH_EMAIL; skipping quota check.")

                    try:
                        client = FailoverRedisClient(redis_url, redis_url_2)
                        if use_secondary:
                            # Force failover immediately without checking primary
                            client._secondary_client.ping()
                            client._active_client = client._secondary_client
                            client._is_failed_over = True
                        else:
                            try:
                                client.ping()
                                logger.info("[ConnectionManager] Primary Redis client connected successfully.")
                            except Exception as e:
                                logger.warning(
                                    "[ConnectionManager] Primary Redis ping failed (%s); failing over.",
                                    type(e).__name__,
                                )
                                client._failover(e)
                        _redis_client = client
                    except Exception as e:
                        logger.error(
                            "[ConnectionManager] Failed to initialize FailoverRedisClient (%s).",
                            type(e).__name__,
                        )
                        _redis_client = None
                else:
                    try:
                        redis_kwargs = _redis_connection_kwargs(redis_url)
                        _redis_client = redis.Redis.from_url(redis_url, **redis_kwargs)
                        _redis_client.ping()
                        logger.info("[ConnectionManager] Redis client connected successfully.")
                    except Exception as e:
                        logger.error(
                            "[ConnectionManager] Failed to connect to Redis (%s).",
                            type(e).__name__,
                        )
                        _redis_client = None
    return _redis_client

get_sync_connection = get_db_connection

_async_redis_client = None
# A3: threading.Lock is correct here — get_async_redis_client() is a synchronous
# function called from both sync and async contexts. Using asyncio.Lock would
# require `await`, making the function async and breaking sync callers.
_async_redis_client_lock = threading.Lock()


def _build_async_redis_client(url: str, *, secondary: bool = False) -> Any:
    import redis.asyncio as aioredis
    from redis.asyncio.retry import Retry
    from redis.backoff import ExponentialBackoff
    from redis.exceptions import (
        ConnectionError as RedisConnectionError,
        TimeoutError as RedisTimeoutError,
    )

    kwargs = _redis_connection_kwargs(url, secondary=secondary, async_client=True)
    kwargs.update(
        {
            "retry_on_error": [RedisConnectionError, RedisTimeoutError],
            "retry": Retry(ExponentialBackoff(cap=0.5, base=0.05), 1),
        }
    )
    return aioredis.from_url(url, **kwargs)


class AsyncFailoverRedisClient:
    """Async Redis proxy with secondary failover and mTLS-aware construction."""

    def __init__(self, primary_url: str, secondary_url: Optional[str] = None) -> None:
        self._primary_url = primary_url
        self._secondary_url = secondary_url
        self._primary_client = _build_async_redis_client(primary_url)
        self._secondary_client = (
            _build_async_redis_client(secondary_url, secondary=True) if secondary_url else None
        )
        self._active_client = self._primary_client
        self._is_failed_over = False
        self._failover_lock = asyncio.Lock()

    async def _failover(self, error: Exception) -> None:
        if self._secondary_client is None:
            raise error
        async with self._failover_lock:
            if self._is_failed_over:
                return
            logger.warning(
                "[AsyncFailoverRedis] Primary (%s) failed (%s); probing secondary (%s).",
                _redact_redis_url(self._primary_url),
                type(error).__name__,
                _redact_redis_url(self._secondary_url or ""),
            )
            try:
                await self._secondary_client.ping()
            except Exception as ping_err:
                logger.error(
                    "[AsyncFailoverRedis] Secondary ping failed (%s); staying on primary.",
                    type(ping_err).__name__,
                )
                raise ping_err
            self._active_client = self._secondary_client
            self._is_failed_over = True
            logger.info("[AsyncFailoverRedis] Secondary Redis connected successfully.")

    def pipeline(self, *args: Any, **kwargs: Any) -> Any:
        return self._active_client.pipeline(*args, **kwargs)

    def __getattr__(self, name: str) -> Any:
        async def wrapper(*args: Any, **kwargs: Any) -> Any:
            from redis.exceptions import (
                ConnectionError as RedisConnectionError,
                ResponseError as RedisResponseError,
                TimeoutError as RedisTimeoutError,
            )

            origin_client = self._active_client
            attr = getattr(origin_client, name)
            try:
                return await attr(*args, **kwargs)
            except (RedisConnectionError, RedisTimeoutError, RedisResponseError) as exc:
                is_retryable = isinstance(exc, (RedisConnectionError, RedisTimeoutError))
                if isinstance(exc, RedisResponseError):
                    err_msg = str(exc).lower()
                    is_retryable = any(k in err_msg for k in ("quota", "limit", "max"))
                if (
                    is_retryable
                    and origin_client is not self._secondary_client
                    and self._secondary_client is not None
                ):
                    await self._failover(exc)
                    return await getattr(self._active_client, name)(*args, **kwargs)
                raise
        return wrapper

    async def aclose(self) -> None:
        for client in (self._primary_client, self._secondary_client):
            if client is not None:
                try:
                    await client.aclose()
                except Exception:
                    pass


def get_async_redis_client():
    global _async_redis_client
    if _async_redis_client is None:
        with _async_redis_client_lock:
            if _async_redis_client is None:
                redis_url = os.getenv("REDIS_URL")
                redis_url_2 = os.getenv("REDIS_URL_2")
                if not redis_url:
                    return None
                if redis_url_2:
                    _async_redis_client = AsyncFailoverRedisClient(redis_url, redis_url_2)
                else:
                    _async_redis_client = _build_async_redis_client(redis_url)
    return _async_redis_client
