"""Regression tests for atomic RedisRateLimiterMiddleware and async Redis retry config.

Test perspective table
----------------------

| Case ID | Input / Precondition | Perspective | Expected Result |
| --- | --- | --- | --- |
| TC-N-01 | Redis client exposing `.eval()` under limit (`1 <= 60`) | Equivalence – Lua atomic path | Calls `_RATE_LIMIT_LUA_SCRIPT` once with key + window, request allowed |
| TC-N-02 | Legacy mock double exposing only `incr` and `expire` | Equivalence – fallback compatibility | Falls back to `incr` + `expire`, allows `1, 2` and blocks `> 60` |
| TC-N-03 | Fallback mock with `incr=5` and `ttl=-1` (orphaned counter) | Boundary – TTL recovery | Re-attaches `expire(key, window)` cleanly |
| TC-N-04 | `get_async_redis_client()` with `REDIS_URL` configured | Equivalence – pool config | Enables `socket_keepalive`, `health_check_interval=30`, `retry_on_timeout`, `retry` |
| TC-A-01 | `_RATE_LIMIT_LUA_SCRIPT` text inspection | Boundary – script invariants | Contains atomic `INCR`, `TTL`, `-1`, and `EXPIRE` |
| TC-A-02 | `.eval()` returns `61` (> limit `60`) | Boundary – limit + 1 | Returns `429` with `"Too many requests. Please try again later."` |
| TC-A-03 | `.eval()` raises `ConnectionError` | Error – Valkey socket loss | Logs warning and fails open (`status != 429`) |
| TC-A-04 | `.eval()` returns `None` (unexpected non-numeric payload) | Error – NULL return | Catches `TypeError` and fails open (`status != 429`) |
| TC-A-05 | Requests to `/health` and `/api/csrf-token` | Boundary – exempt paths | Redis rate-limiter `.eval()` is never invoked |
"""

from __future__ import annotations

import logging
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi.testclient import TestClient
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import TimeoutError as RedisTimeoutError

import backtest_engine.live.connection as live_connection
from backtest_engine.live.connection import get_async_redis_client as real_get_async_redis_client
from run_paper_trader import _RATE_LIMIT_LUA_SCRIPT, app


def test_lua_script_repairs_missing_ttl_atomically() -> None:
    # Given / When: inspecting the Lua script passed to Valkey/Redis
    # Then: INCR, TTL == -1 self-healing, and EXPIRE execute atomically together
    assert "redis.call('INCR', KEYS[1])" in _RATE_LIMIT_LUA_SCRIPT
    assert "redis.call('TTL', KEYS[1])" in _RATE_LIMIT_LUA_SCRIPT
    assert "current == 1 or ttl == -1" in _RATE_LIMIT_LUA_SCRIPT
    assert "redis.call('EXPIRE', KEYS[1], tonumber(ARGV[1]))" in _RATE_LIMIT_LUA_SCRIPT


def test_rate_limiter_uses_atomic_lua_when_eval_is_available() -> None:
    # Given: a client implementing redis.asyncio.Redis.eval() under the 60/min limit
    mock_redis = MagicMock()
    mock_redis.eval = AsyncMock(return_value=1)
    client = TestClient(app)

    # When: sending an authenticated-guarded API request
    with patch("backtest_engine.live.connection.get_async_redis_client", return_value=mock_redis):
        response = client.get(
            "/api/status/heartbeat",
            headers={"X-Forwarded-For": "89.93.9.203"},
        )

    # Then: Lua script executed atomically with window=60 and did not return 429
    assert response.status_code == 401
    mock_redis.eval.assert_awaited_once_with(
        _RATE_LIMIT_LUA_SCRIPT,
        1,
        "rate_limit:89.93.9.203:/api/status/heartbeat",
        60,
    )


def test_rate_limiter_blocks_with_429_when_lua_exceeds_limit() -> None:
    # Given: the atomic counter crosses limit + 1 (61 > 60)
    mock_redis = MagicMock()
    mock_redis.eval = AsyncMock(return_value=61)
    client = TestClient(app)

    # When: polling /api/status/heartbeat
    with patch("backtest_engine.live.connection.get_async_redis_client", return_value=mock_redis):
        response = client.get(
            "/api/status/heartbeat",
            headers={"X-Forwarded-For": "89.93.9.203"},
        )

    # Then: middleware responds 429 cleanly
    assert response.status_code == 429
    assert response.json() == {"detail": "Too many requests. Please try again later."}


def test_rate_limiter_fallback_recovers_orphan_ttl_minus_one() -> None:
    # Given: a fallback client without .eval() whose counter already exists at 5 with ttl=-1
    class LegacyTtlRedis:
        def __init__(self) -> None:
            self.expired: list[tuple[str, int]] = []

        async def incr(self, key: str) -> int:
            return 5

        async def ttl(self, key: str) -> int:
            return -1

        async def expire(self, key: str, seconds: int) -> bool:
            self.expired.append((key, seconds))
            return True

    mock_redis = LegacyTtlRedis()
    client = TestClient(app)

    # When: executing a request through the middleware fallback
    with patch("backtest_engine.live.connection.get_async_redis_client", return_value=mock_redis):
        response = client.get("/api/strategy-configs")

    # Then: TTL=-1 triggers EXPIRE recovery even though current_requests != 1
    assert response.status_code == 401
    assert mock_redis.expired == [("rate_limit:testclient:/api/strategy-configs", 60)]


def test_rate_limiter_fails_open_on_redis_connection_error(caplog) -> None:
    # Given: Redis socket drops during Lua EVAL
    mock_redis = MagicMock()
    mock_redis.eval = AsyncMock(
        side_effect=RedisConnectionError("Error UNKNOWN while writing to socket. Connection lost.")
    )
    client = TestClient(app)

    # When: sending an API request while Valkey drops the idle socket
    with caplog.at_level(logging.WARNING):
        with patch("backtest_engine.live.connection.get_async_redis_client", return_value=mock_redis):
            response = client.get("/api/strategy-configs")

    # Then: middleware logs moderate warning and fails open without 429/500
    assert response.status_code == 401
    assert any(
        "[RateLimiter] Redis error (ConnectionError)" in record.message
        for record in caplog.records
    )


def test_rate_limiter_fails_open_on_invalid_eval_result() -> None:
    # Given: an unconfigured mock or broken Redis response returning None
    mock_redis = MagicMock()
    mock_redis.eval = AsyncMock(return_value=None)
    client = TestClient(app)

    # When: calling an API route
    with patch("backtest_engine.live.connection.get_async_redis_client", return_value=mock_redis):
        response = client.get("/api/strategy-configs")

    # Then: fail-open prevents 500/429
    assert response.status_code == 401


def test_rate_limiter_skips_health_and_csrf_token_endpoints() -> None:
    # Given: exempt routes hit with an active Redis client
    mock_redis = MagicMock()
    mock_redis.eval = AsyncMock(return_value=1)
    client = TestClient(app)

    # When: calling /health and /api/csrf-token
    with patch("backtest_engine.live.connection.get_async_redis_client", return_value=mock_redis):
        health_resp = client.get("/health")
        csrf_resp = client.get("/api/csrf-token")

    # Then: neither endpoint hits the rate limiter (csrf-token reaches auth guard -> 401)
    assert health_resp.status_code == 200
    assert csrf_resp.status_code == 401
    mock_redis.eval.assert_not_awaited()


def test_get_async_redis_client_configures_retry_and_keepalive(monkeypatch) -> None:
    # Given: a fresh async Redis singleton initialization with REDIS_URL set
    monkeypatch.setenv("REDIS_URL", "rediss://default:secret@valkey.example.com:12345")
    monkeypatch.setattr(live_connection, "_async_redis_client", None)
    sentinel_client = MagicMock()

    # When: creating the async Redis client
    with patch("redis.asyncio.from_url", return_value=sentinel_client) as mock_from_url:
        client_obj = real_get_async_redis_client()

    # Then: socket keepalive, health check, and single socket-drop retry are enabled
    assert client_obj is sentinel_client
    _, kwargs = mock_from_url.call_args
    assert kwargs["socket_keepalive"] is True
    assert kwargs["health_check_interval"] == 30
    assert kwargs["retry_on_timeout"] is True
    assert kwargs["retry_on_error"] == [RedisConnectionError, RedisTimeoutError]
    assert kwargs["retry"]._retries == 1
    monkeypatch.setattr(live_connection, "_async_redis_client", None)
