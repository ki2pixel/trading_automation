import json
import logging
import os
import types
from unittest.mock import AsyncMock, MagicMock, patch

import psycopg2
import pytest
from fastapi import HTTPException as FastAPIHTTPException

from backtest_engine.live import connection
from backtest_engine.live.utils import (
    handle_http_or_internal_exception,
    is_transient_db_error,
)


def _make_exc(module_name: str, class_name: str, msg: str = "err") -> Exception:
    exc_cls = type(class_name, (Exception,), {"__module__": module_name})
    return exc_cls(msg)


# ---------------------------------------------------------------------------
# 1. asyncpg pool timeouts & inactive lifetime
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_init_async_pool_applies_default_timeouts_and_lifetime():
    """
    // Given: No ASYNC_DB_* overrides in environment and _async_pool is None
    // When:  init_async_pool is called
    // Then:  asyncpg.create_pool receives timeout=10.0, command_timeout=15.0,
    //        and max_inactive_connection_lifetime=300.0
    """
    orig_pool = connection._async_pool
    connection._async_pool = None
    fake_asyncpg = types.SimpleNamespace(create_pool=AsyncMock(return_value=MagicMock()))
    try:
        with (
            patch.dict(os.environ, {}, clear=True),
            patch.dict("sys.modules", {"asyncpg": fake_asyncpg}),
        ):
            pool = await connection.init_async_pool("postgresql://user:pass@localhost:5432/db")
            assert pool is not None
            _, kwargs = fake_asyncpg.create_pool.call_args
            assert kwargs["timeout"] == 10.0
            assert kwargs["command_timeout"] == 15.0
            assert kwargs["max_inactive_connection_lifetime"] == 300.0
    finally:
        connection._async_pool = orig_pool


@pytest.mark.asyncio
async def test_init_async_pool_applies_env_overrides_and_reuses_existing():
    """
    // Given: Custom ASYNC_DB_* env overrides
    // When:  init_async_pool is called twice
    // Then:  First call applies overrides; second call reuses existing pool
    """
    orig_pool = connection._async_pool
    connection._async_pool = None
    mock_pool = MagicMock()
    fake_asyncpg = types.SimpleNamespace(create_pool=AsyncMock(return_value=mock_pool))
    try:
        with (
            patch.dict(
                os.environ,
                {
                    "ASYNC_DB_POOL_MIN": "1",
                    "ASYNC_DB_POOL_MAX": "4",
                    "ASYNC_DB_CONNECT_TIMEOUT": "7",
                    "ASYNC_DB_COMMAND_TIMEOUT": "20",
                    "ASYNC_DB_MAX_INACTIVE_LIFETIME": "120",
                },
                clear=True,
            ),
            patch.dict("sys.modules", {"asyncpg": fake_asyncpg}),
        ):
            first = await connection.init_async_pool("postgresql://user:pass@localhost:5432/db")
            second = await connection.init_async_pool("postgresql://user:pass@localhost:5432/db")
            assert first is mock_pool
            assert second is mock_pool
            assert fake_asyncpg.create_pool.call_count == 1
            _, kwargs = fake_asyncpg.create_pool.call_args
            assert kwargs["min_size"] == 1
            assert kwargs["max_size"] == 4
            assert kwargs["timeout"] == 7.0
            assert kwargs["command_timeout"] == 20.0
            assert kwargs["max_inactive_connection_lifetime"] == 120.0
    finally:
        connection._async_pool = orig_pool


# ---------------------------------------------------------------------------
# 2. psycopg2 ThreadedConnectionPool timeouts & TCP keepalives
# ---------------------------------------------------------------------------

def test_get_db_pool_applies_default_timeouts_and_keepalives():
    """
    // Given: DATABASE_URL set without DB_* timeout/keepalive overrides
    // When:  get_db_pool() initializes ThreadedConnectionPool
    // Then:  Explicit connect_timeout, keepalives, and statement_timeout are passed
    """
    orig_pool = connection._db_pool
    orig_sem = connection._db_pool_semaphore
    connection._db_pool = None
    connection._db_pool_semaphore = None
    try:
        with (
            patch.dict(os.environ, {"DATABASE_URL": "postgresql://localhost:5432/db"}, clear=True),
            patch("psycopg2.pool.ThreadedConnectionPool", return_value=MagicMock()) as mock_cls,
        ):
            pool = connection.get_db_pool()
            assert pool is not None
            _, kwargs = mock_cls.call_args
            assert kwargs["connect_timeout"] == 10
            assert kwargs["keepalives"] == 1
            assert kwargs["keepalives_idle"] == 30
            assert kwargs["keepalives_interval"] == 10
            assert kwargs["keepalives_count"] == 3
            assert kwargs["options"] == "-c statement_timeout=30000"
    finally:
        connection._db_pool = orig_pool
        connection._db_pool_semaphore = orig_sem


def test_get_db_pool_applies_env_overrides_and_handles_failure():
    """
    // Given: Custom DB_* overrides and then a failing ThreadedConnectionPool constructor
    // When:  get_db_pool() is called
    // Then:  Overrides are forwarded on success; OperationalError returns None cleanly
    """
    orig_pool = connection._db_pool
    orig_sem = connection._db_pool_semaphore
    connection._db_pool = None
    connection._db_pool_semaphore = None
    try:
        with (
            patch.dict(
                os.environ,
                {
                    "DATABASE_URL": "postgresql://localhost:5432/db",
                    "DB_POOL_MIN": "1",
                    "DB_POOL_MAX": "3",
                    "DB_CONNECT_TIMEOUT": "5",
                    "DB_STATEMENT_TIMEOUT_MS": "15000",
                    "DB_KEEPALIVES_IDLE": "20",
                    "DB_KEEPALIVES_INTERVAL": "5",
                    "DB_KEEPALIVES_COUNT": "4",
                },
                clear=True,
            ),
            patch("psycopg2.pool.ThreadedConnectionPool", return_value=MagicMock()) as mock_cls,
        ):
            connection.get_db_pool()
            args, kwargs = mock_cls.call_args
            assert args[:2] == (1, 3)
            assert kwargs["connect_timeout"] == 5
            assert kwargs["keepalives_idle"] == 20
            assert kwargs["keepalives_interval"] == 5
            assert kwargs["keepalives_count"] == 4
            assert kwargs["options"] == "-c statement_timeout=15000"

        connection._db_pool = None
        connection._db_pool_semaphore = None
        with (
            patch.dict(os.environ, {"DATABASE_URL": "postgresql://localhost:5432/db"}, clear=True),
            patch(
                "psycopg2.pool.ThreadedConnectionPool",
                side_effect=psycopg2.OperationalError("SSL EOF"),
            ),
        ):
            assert connection.get_db_pool() is None
            assert connection._db_pool is None
    finally:
        connection._db_pool = orig_pool
        connection._db_pool_semaphore = orig_sem


# ---------------------------------------------------------------------------
# 3. Transient DB errors -> HTTP 503 mapping (without traceback spam)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "exc",
    [
        TimeoutError("start_tls timed out"),
        ConnectionResetError("connection reset by peer"),
        _make_exc("asyncpg.exceptions", "PostgresConnectionError"),
        _make_exc("asyncpg.exceptions", "CannotConnectNowError"),
        _make_exc("asyncpg.exceptions", "TooManyConnectionsError"),
        _make_exc("asyncpg.exceptions", "ConnectionDoesNotExistError"),
        _make_exc("asyncpg.exceptions", "InterfaceError"),
    ],
)
def test_handle_transient_db_errors_returns_503_with_warning(exc: Exception, caplog):
    """
    // Given: A transient DB timeout or connectivity error
    // When:  handle_http_or_internal_exception processes it
    // Then:  Returns HTTP 503 with Retry-After: 5 and Cache-Control: no-store,
    //        and logs WARNING without traceback
    """
    assert is_transient_db_error(exc) is True
    test_logger = logging.getLogger("test_transient_db")
    with caplog.at_level(logging.WARNING, logger="test_transient_db"):
        resp = handle_http_or_internal_exception(None, exc, error_logger=test_logger)

    assert resp.status_code == 503
    assert resp.headers.get("Retry-After") == "5"
    assert resp.headers.get("Cache-Control") == "no-store"
    assert json.loads(resp.body.decode("utf-8")) == {
        "detail": "Database temporarily unavailable. Please retry."
    }
    assert len(caplog.records) == 1
    assert caplog.records[0].levelno == logging.WARNING
    assert caplog.records[0].exc_info is None
    assert "Path: unknown" in caplog.records[0].message


@pytest.mark.parametrize(
    "exc",
    [
        _make_exc("asyncpg.exceptions", "PostgresSyntaxError"),
        _make_exc("asyncpg_other", "PostgresConnectionError"),
        ValueError("application bug"),
        FileNotFoundError("missing asset"),
    ],
)
def test_handle_non_transient_errors_still_return_masked_500(exc: Exception):
    """
    // Given: A non-transient SQL bug, lookalike module error, ValueError, or FileNotFoundError
    // When:  handle_http_or_internal_exception processes it
    // Then:  It is NOT classified as transient and returns masked HTTP 500
    """
    assert is_transient_db_error(exc) is False
    with patch.dict(os.environ, {"DEBUG": "false"}):
        resp = handle_http_or_internal_exception(None, exc)
    assert resp.status_code == 500
    payload = json.loads(resp.body.decode("utf-8"))
    assert payload["error"].startswith("An internal error occurred. Reference: ")


def test_handle_http_exception_preserved_over_503():
    """
    // Given: An explicit FastAPIHTTPException 429
    // When:  handle_http_or_internal_exception processes it
    // Then:  429 status and Retry-After header are preserved verbatim
    """
    exc = FastAPIHTTPException(status_code=429, detail="rate limited", headers={"Retry-After": "60"})
    resp = handle_http_or_internal_exception(None, exc)
    assert resp.status_code == 429
    assert resp.headers.get("Retry-After") == "60"
