from fastapi import HTTPException as FastAPIHTTPException
from fastapi.testclient import TestClient
import json
import os
import threading
import time
import uuid
from unittest.mock import patch, MagicMock
import pytest

# Given: FastAPI apps imported from runners
import run_ingestor
from run_ingestor import app as ingestor_app
from run_paper_trader import app as paper_trader_app, create_session_token, HMAC_SECRET
from backtest_engine.live.utils import build_safe_error_response, handle_http_or_internal_exception

@patch("run_ingestor.get_redis_client")
def test_ingestor_keep_alive(mock_get_redis_client):
    # Given: Mock Redis client
    mock_redis = MagicMock()
    mock_get_redis_client.return_value = mock_redis

    # Given: Ingestor TestClient
    client = TestClient(ingestor_app)

    # When: Querying GET /keep-alive
    response = client.get("/keep-alive")

    # Then: Expect status 200, Cache-Control: no-store and dynamic timestamp
    assert response.status_code == 200
    assert response.headers.get("Cache-Control") == "no-store"
    data = response.json()
    assert data["status"] == "alive"
    assert "timestamp" in data
    assert isinstance(data["timestamp"], (int, float))
    assert time.time() - data["timestamp"] < 10  # check it's recent

    # Then: verify that Redis set keep-alive was triggered
    mock_redis.set.assert_called_once()
    args, kwargs = mock_redis.set.call_args
    assert args[0] == "ping:keepalive"

def test_ingestor_keep_alive_head():
    # Given: Ingestor TestClient with Redis unavailable
    with patch("run_ingestor.get_redis_client", return_value=None):
        client = TestClient(ingestor_app)

        # When: Querying HEAD /keep-alive
        response = client.head("/keep-alive")

    # Then: Expect status 200, Cache-Control: no-store and empty content
    assert response.status_code == 200
    assert response.headers.get("Cache-Control") == "no-store"
    assert response.text == ""

def test_ingestor_health_get():
    # Given: Ingestor TestClient
    client = TestClient(ingestor_app)

    # When: Querying GET /health and GET /health/
    response = client.get("/health")
    response_slash = client.get("/health/")

    # Then: Expect status 200, Cache-Control: no-store and health status check
    assert response.status_code == 200
    assert response.headers.get("Cache-Control") == "no-store"
    assert response.json()["status"] == "healthy"
    assert response_slash.status_code == 200
    assert response_slash.headers.get("Cache-Control") == "no-store"
    assert response_slash.json()["status"] == "healthy"

def test_ingestor_health_head():
    # Given: Ingestor TestClient
    client = TestClient(ingestor_app)

    # When: Querying HEAD /health
    response = client.head("/health")

    # Then: Expect status 200, Cache-Control: no-store and empty content
    assert response.status_code == 200
    assert response.headers.get("Cache-Control") == "no-store"
    assert response.text == ""

def test_paper_trader_keep_alive():
    # Given: Paper Trader TestClient
    client = TestClient(paper_trader_app)

    # When: Querying GET /keep-alive and GET /keep-alive/
    response = client.get("/keep-alive")
    response_slash = client.get("/keep-alive/")

    # Then: Expect status 200, Cache-Control: no-store and dynamic timestamp
    assert response.status_code == 200
    assert response.headers.get("Cache-Control") == "no-store"
    data = response.json()
    assert data["status"] == "alive"
    assert "timestamp" in data
    assert isinstance(data["timestamp"], (int, float))
    assert time.time() - data["timestamp"] < 10  # check it's recent
    assert response_slash.status_code == 200
    assert response_slash.headers.get("Cache-Control") == "no-store"

def test_paper_trader_keep_alive_head():
    # Given: Paper Trader TestClient
    client = TestClient(paper_trader_app)

    # When: Querying HEAD /keep-alive
    response = client.head("/keep-alive")

    # Then: Expect status 200, Cache-Control: no-store and empty content
    assert response.status_code == 200
    assert response.headers.get("Cache-Control") == "no-store"
    assert response.text == ""

def test_paper_trader_health_get():
    # Given: Paper Trader TestClient
    client = TestClient(paper_trader_app)

    # When: Querying GET /health and GET /health/
    response = client.get("/health")
    response_slash = client.get("/health/")

    # Then: Expect status 200, Cache-Control: no-store and health status check
    assert response.status_code == 200
    assert response.headers.get("Cache-Control") == "no-store"
    assert response.json()["status"] == "healthy"
    assert response_slash.status_code == 200
    assert response_slash.headers.get("Cache-Control") == "no-store"

def test_paper_trader_health_head():
    # Given: Paper Trader TestClient
    client = TestClient(paper_trader_app)

    # When: Querying HEAD /health
    response = client.head("/health")

    # Then: Expect status 200, Cache-Control: no-store and empty content
    assert response.status_code == 200
    assert response.headers.get("Cache-Control") == "no-store"
    assert response.text == ""


@patch("run_ingestor.get_redis_client")
def test_ingestor_keep_alive_redis_set_failure(mock_get_redis_client, caplog):
    # Given: Redis client whose .set() fails with ConnectionError
    mock_redis = MagicMock()
    mock_redis.set.side_effect = ConnectionError("Redis connection lost")
    mock_get_redis_client.return_value = mock_redis
    client = TestClient(ingestor_app)

    # When: Querying GET /keep-alive
    with caplog.at_level("WARNING", logger="ingestor"):
        response = client.get("/keep-alive")

    # Then: Endpoint still returns 200 no-store and logs ConnectionError warning
    assert response.status_code == 200
    assert response.headers.get("Cache-Control") == "no-store"
    assert response.json()["status"] == "alive"
    assert any("ConnectionError" in rec.message and "Redis connection lost" in rec.message for rec in caplog.records)


@patch("run_ingestor.get_redis_client", side_effect=RuntimeError("Upstash API failure"))
def test_ingestor_keep_alive_redis_init_failure(mock_get_redis_client, caplog):
    # Given: get_redis_client() raises RuntimeError
    client = TestClient(ingestor_app)

    # When: Querying GET /keep-alive/
    with caplog.at_level("WARNING", logger="ingestor"):
        response = client.get("/keep-alive/")

    # Then: Endpoint still returns 200 no-store and logs RuntimeError warning
    assert response.status_code == 200
    assert response.headers.get("Cache-Control") == "no-store"
    assert any("RuntimeError" in rec.message and "Upstash API failure" in rec.message for rec in caplog.records)


@pytest.mark.asyncio
async def test_ingestor_keep_alive_redis_timeout(caplog):
    # Given: Slow Redis write blocked on a threading.Event exceeding KEEPALIVE_REDIS_TIMEOUT_SECONDS
    release_event = threading.Event()

    def slow_redis():
        release_event.wait(timeout=1.0)
        return MagicMock()

    try:
        with patch.object(run_ingestor, "KEEPALIVE_REDIS_TIMEOUT_SECONDS", 0.02), \
             patch("run_ingestor.get_redis_client", side_effect=slow_redis):
            # When: Invoking keep_alive() directly in async context
            start = time.monotonic()
            with caplog.at_level("WARNING", logger="ingestor"):
                payload = await run_ingestor.keep_alive()
            elapsed = time.monotonic() - start
    finally:
        release_event.set()

    # Then: Timeout aborts wait quickly, returns alive payload, and logs timeout warning
    assert payload["status"] == "alive"
    assert isinstance(payload["timestamp"], float)
    assert elapsed < 0.15
    assert any("Timed out writing keep-alive to Redis" in rec.message for rec in caplog.records)


def test_ingestor_preserves_404_and_405():
    # Given: Ingestor TestClient
    client = TestClient(ingestor_app, raise_server_exceptions=False)

    # When: Requesting unknown path and disallowed HTTP method on /health
    resp_404 = client.get("/nonexistent-monitoring-path")
    resp_405 = client.post("/health")

    # Then: 404 and 405 are preserved (never converted to 500), with Allow: GET, HEAD on 405
    assert resp_404.status_code == 404
    assert resp_404.json()["detail"] == "Not Found"
    assert resp_405.status_code == 405
    assert resp_405.json()["detail"] == "Method Not Allowed"
    allow_header = resp_405.headers.get("Allow", "")
    assert "GET" in allow_header and "HEAD" in allow_header


def test_ingestor_global_exception_handler_masks_in_prod_and_shows_in_debug():
    # Given: Ingestor app with fallback ingestor raising an unhandled exception out of /prices
    client = TestClient(ingestor_app, raise_server_exceptions=False)
    orig_ingestor = run_ingestor.t212_ingestor
    mock_ing = MagicMock()

    try:
        run_ingestor.t212_ingestor = mock_ing
        mock_ing.read_cache.side_effect = RuntimeError("postgres://secret:pass@host/db")

        with patch("run_ingestor.get_redis_client", return_value=None), \
             patch.dict(os.environ, {
                 "DATABASE_URL": "",
                 "DEBUG": "false",
                 "INGESTOR_API_KEY": "test-ingestor-key",
             }):
            # When: Calling /prices in production mode (DEBUG=false)
            resp_prod = client.get(
                "/prices",
                headers={"Authorization": "Bearer test-ingestor-key"},
            )

        # Then: 500 JSON hides internal error/credentials and includes correlation UUID
        assert resp_prod.status_code == 500
        prod_body = resp_prod.json()
        assert prod_body["error"].startswith("An internal error occurred. Reference: ")
        ref_id = prod_body["error"].split("Reference: ", 1)[1]
        uuid.UUID(ref_id)
        assert "postgres://" not in prod_body["error"]
        assert "traceback" not in prod_body

        mock_ing.read_cache.side_effect = ValueError("Diagnostic failure")
        with patch("run_ingestor.get_redis_client", return_value=None), \
             patch.dict(os.environ, {
                 "DATABASE_URL": "",
                 "DEBUG": "true",
                 "INGESTOR_API_KEY": "test-ingestor-key",
             }):
            # When: Calling /prices in debug mode (DEBUG=true)
            resp_debug = client.get(
                "/prices",
                headers={"Authorization": "Bearer test-ingestor-key"},
            )

        # Then: 500 JSON exposes error, traceback, and correlation_id
        assert resp_debug.status_code == 500
        debug_body = resp_debug.json()
        assert debug_body["error"] == "Diagnostic failure"
        assert "traceback" in debug_body
        uuid.UUID(debug_body["correlation_id"])
    finally:
        run_ingestor.t212_ingestor = orig_ingestor


def test_paper_trader_preserves_404_and_405():
    # Given: Authenticated Paper Trader client with CSRF cookie & header
    client = TestClient(paper_trader_app, raise_server_exceptions=False)
    session_token, _ = create_session_token("admin", int(time.time()) + 3600, HMAC_SECRET)
    client.cookies.set("paper_trader_session", session_token)
    csrf_resp = client.get("/api/csrf-token")
    assert csrf_resp.status_code == 200
    csrf_token = client.cookies.get("csrftoken")

    # When: Calling POST /health (405) and GET /api/nonexistent-endpoint (404)
    resp_405 = client.post("/health", headers={"X-CSRFToken": csrf_token})
    resp_404 = client.get("/api/nonexistent-endpoint")

    # Then: 405 and 404 are preserved (never converted to 500)
    assert resp_405.status_code == 405
    assert resp_405.json()["detail"] == "Method Not Allowed"
    assert resp_404.status_code == 404


def test_shared_error_helpers_boundary_and_headers():
    # Given: A NULL request and empty DEBUG env var
    with patch.dict(os.environ, {"DEBUG": ""}):
        # When: Building safe error response with request=None and via run_ingestor.safe_error_response
        resp = build_safe_error_response(RuntimeError("sensitive failure"), None)
        resp_ingestor = run_ingestor.safe_error_response(RuntimeError("sensitive failure"), None)

    # Then: Returns masked 500 JSON with valid correlation UUID
    assert resp.status_code == 500
    assert resp_ingestor.status_code == 500
    payload = json.loads(resp.body.decode("utf-8"))
    assert "sensitive failure" not in payload["error"]
    assert payload["error"].startswith("An internal error occurred. Reference: ")

    # Given: FastAPIHTTPException 429 with Retry-After header
    exc_429 = FastAPIHTTPException(
        status_code=429,
        detail="Too many requests",
        headers={"Retry-After": "60"},
    )
    # When: Handling via handle_http_or_internal_exception
    resp_429 = handle_http_or_internal_exception(None, exc_429)

    # Then: Status 429, detail, and Retry-After header are preserved
    assert resp_429.status_code == 429
    assert json.loads(resp_429.body.decode("utf-8")) == {"detail": "Too many requests"}
    assert resp_429.headers.get("Retry-After") == "60"
