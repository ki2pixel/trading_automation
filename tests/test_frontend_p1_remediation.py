"""Tests de remédiation P1 frontend paper trading (audit 2026-01-02).

Table de perspectives (partitionnement d'équivalence / valeurs limites, charte §5.1) :

| Case ID | Input / Precondition | Perspective (Equivalence / Boundary) | Expected Result | Notes |
| :--- | :--- | :--- | :--- | :--- |
| TC-FE01-N01 | Token dans la fenêtre de rotation, Redis indisponible en dev | Équivalence - rotation sans store | HTTP 200 + nouveau cookie émis | FE-01 |
| TC-FE01-N02 | 5 requêtes concurrentes avec le même ancien jti | Concurrence - fenêtre de grâce | 200 pour toutes, un seul gagnant émet le cookie | FE-01 |
| TC-FE01-B01 | Ancien jti après expiration de la clé `session_rotated` | Limite - fin de grâce | HTTP 401 | FE-01 |
| TC-FE01-E01 | Logout explicite (`_revoke_session` sans clé de grâce) | Erreur - révocation immédiate | HTTP 401 immédiat | FE-01 |
| TC-FE02-N01 | `GET /api/csrf-token` sans cookie csrftoken | Équivalence - cookie/body | JSON == cookie, un seul Set-Cookie csrftoken | FE-02 |
| TC-FE02-E01 | `GET /api/csrf-token` sans session | Erreur - auth | HTTP 401 | FE-02 |
| TC-FE09-N01 | Réponse `/api/*` authentifiée ou non | Équivalence - en-têtes sécurité | `Cache-Control: no-store`, `Referrer-Policy`, CSP frame/form | FE-09 |
| TC-FE09-N02 | Logout prod avec CSRF + JSON | Équivalence - suppression cookies | 303, cookies session et csrf supprimés avec Secure/HttpOnly/SameSite=strict | FE-09 |
| TC-FE09-E01 | Logout sans CSRF ou mauvais Content-Type | Erreur - protection CSRF | 403 / 415 | FE-09 |
| TC-FE09-E02 | Redirection non authentifiée vers login | Erreur - cookie résiduel | Suppression session avec attributs stricts | FE-09 |
| TC-FE07-N01 | Flux SSE replay + log incrémental + keepalive | Équivalence - temps réel | `boot_id`, log incrémental, `: keepalive`, headers proxy | FE-07 / COV-03 |
| TC-FE07-E01 | Annulation/déconnexion d'une réponse SSE | Erreur - libération slot | Compteur `_sse_active_connections` revient à 0 | COV-03 |
| TC-FE08-N01 | Limiteur Redis au-dessus du quota avec TTL 37 s | Équivalence - Retry-After | 429 + `Retry-After: 37` + headers sécurité | FE-08 |
| TC-FE08-B01 | TTL Redis `-1` (compteur orphelin) | Limite - repli fenêtre | `Retry-After` == fenêtre de la route | FE-08 |
| TC-FE14-E01 | Pool asyncpg non initialisé | Erreur - fail-closed | 503 message sûr + Retry-After 5 + no-store | FE-14 |
| TC-FE14-E02 | `PostgresConnectionError` sur `/api/performance/metrics` | Erreur - transitoire | 503 + Retry-After 5 + no-store | FE-14 |
| TC-FE14-E03 | `PostgresError` non transitoire sur `/api/performance/metrics` | Erreur - non transitoire | 500 masqué avec UUID, aucun détail SQL | FE-14 |
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from unittest.mock import AsyncMock, MagicMock, patch

import asyncpg
import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import backtest_engine.live.paper_trading.api as api_module
from backtest_engine.live.paper_trading.api import (
    _release_sse_slot,
    _revoke_session,
    _rotate_session,
    create_session_token,
    get_hmac_secret,
    stream_logs,
)
from run_paper_trader import CookieSessionAuthMiddleware, HMAC_SECRET, app


class _FakeAsyncRedis:
    def __init__(self) -> None:
        self.keys: set[str] = set()
        self.ttls: dict[str, int | None] = {}

    async def exists(self, key: str) -> int:
        return 1 if key in self.keys else 0

    async def set(self, key: str, value: str, nx: bool = False, ex: int | None = None):
        if nx and key in self.keys:
            return None
        self.keys.add(key)
        self.ttls[key] = ex
        return True

    async def setex(self, key: str, ttl: int, value: str):
        self.keys.add(key)
        self.ttls[key] = ttl
        return True


def _build_rotation_app() -> FastAPI:
    test_app = FastAPI()
    test_app.add_middleware(CookieSessionAuthMiddleware)

    @test_app.get("/api/protected")
    async def protected():
        return {"ok": True}

    return test_app


# ---------------------------------------------------------------------------
# FE-01 — Rotation session avec fenêtre de grâce et mode sans Redis
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_fe01_rotation_emits_cookie_without_redis_in_dev():
    # Given: a valid session token inside the rotation window and no Redis configured (non-prod)
    test_app = _build_rotation_app()
    secret = get_hmac_secret()
    old_token, _ = create_session_token("admin", int(time.time()) + 600, secret)
    transport = httpx.ASGITransport(app=test_app)
    with patch.dict(os.environ, {"REDIS_URL": "", "REDIS_URL_2": "", "ENVIRONMENT": ""}, clear=False), \
         patch("backtest_engine.live.connection.get_async_redis_client", return_value=None):
        # When: calling the protected endpoint with the old token
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            response = await client.get(
                "/api/protected",
                headers={"Cookie": f"paper_trader_session={old_token}"},
            )

    # Then: rotation is allowed without Redis and emits a fresh cookie
    assert response.status_code == 200
    new_token = response.cookies.get("paper_trader_session")
    assert new_token and new_token != old_token


@pytest.mark.asyncio
async def test_fe01_concurrent_rotation_grace_single_winner_then_expiry():
    # Given: 5 concurrent HTTP requests sharing a rotating jti and a fake Redis store
    fake_redis = _FakeAsyncRedis()
    test_app = _build_rotation_app()
    secret = get_hmac_secret()
    old_token, old_jti = create_session_token("admin", int(time.time()) + 600, secret)
    transport = httpx.ASGITransport(app=test_app)
    headers = {"Cookie": f"paper_trader_session={old_token}"}
    with patch.dict(os.environ, {"REDIS_URL": "", "REDIS_URL_2": "", "ENVIRONMENT": ""}, clear=False), \
         patch("backtest_engine.live.connection.get_async_redis_client", return_value=fake_redis):
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            # When: sending concurrent requests with the same old jti
            responses = await asyncio.gather(
                *[client.get("/api/protected", headers=headers) for _ in range(5)]
            )
            assert all(r.status_code == 200 for r in responses)
            emitted_cookies = [
                r.cookies.get("paper_trader_session")
                for r in responses
                if r.cookies.get("paper_trader_session")
            ]
            assert len(emitted_cookies) == 1
            assert emitted_cookies[0] != old_token
            assert f"session_revoked:{old_jti}" in fake_redis.keys
            assert f"session_rotated:{old_jti}" in fake_redis.keys
            assert fake_redis.ttls[f"session_rotated:{old_jti}"] == api_module.SESSION_ROTATION_GRACE_SECONDS

            # Given: the grace key still exists, an in-flight old request must succeed
            grace_response = await client.get("/api/protected", headers=headers)
            assert grace_response.status_code == 200

            # When: the grace window expires
            fake_redis.keys.discard(f"session_rotated:{old_jti}")
            expired_response = await client.get("/api/protected", headers=headers)

    # Then: the revoked old jti is rejected immediately after grace expiry
    assert expired_response.status_code == 401


@pytest.mark.asyncio
async def test_fe01_explicit_logout_revocation_has_no_grace():
    # Given: a valid token and an explicit logout revocation (no session_rotated key)
    fake_redis = _FakeAsyncRedis()
    test_app = _build_rotation_app()
    secret = get_hmac_secret()
    token, jti = create_session_token("admin", int(time.time()) + 3600, secret)
    transport = httpx.ASGITransport(app=test_app)
    with patch.dict(os.environ, {"REDIS_URL": "", "REDIS_URL_2": "", "ENVIRONMENT": ""}, clear=False), \
         patch("backtest_engine.live.connection.get_async_redis_client", return_value=fake_redis):
        assert await _revoke_session(jti, 3600) is True
        assert f"session_revoked:{jti}" in fake_redis.keys
        assert f"session_rotated:{jti}" not in fake_redis.keys

        # When: calling the protected endpoint with the revoked token
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            response = await client.get(
                "/api/protected",
                headers={"Cookie": f"paper_trader_session={token}"},
            )

    # Then: no grace is granted on explicit logout
    assert response.status_code == 401


# ---------------------------------------------------------------------------
# FE-02 / COV-02 — CSRF cookie/body consistency
# ---------------------------------------------------------------------------

def test_fe02_csrf_token_single_cookie_matches_json_body():
    # Given: an authenticated client without any csrftoken cookie
    client = TestClient(app)
    client.cookies.clear()
    token, _ = create_session_token("admin", int(time.time()) + 3600, HMAC_SECRET)
    client.cookies.set("paper_trader_session", token)

    # When: requesting GET /api/csrf-token
    response = client.get("/api/csrf-token")

    # Then: JSON token equals the cookie value and only one csrftoken Set-Cookie is emitted
    assert response.status_code == 200
    body_token = response.json()["csrf_token"]
    set_cookie_headers = [
        value for value in response.headers.get_list("set-cookie")
        if value.lower().startswith("csrftoken=")
    ]
    assert len(set_cookie_headers) == 1
    cookie_token = response.cookies.get("csrftoken")
    assert cookie_token == body_token
    assert f"csrftoken={body_token}" in set_cookie_headers[0]
    assert "Cache-Control" in response.headers
    assert response.headers["Cache-Control"] == "no-store"


def test_fe02_csrf_token_remains_authenticated():
    # Given: an unauthenticated client
    client = TestClient(app)
    client.cookies.clear()

    # When: requesting /api/csrf-token
    response = client.get("/api/csrf-token")

    # Then: authentication middleware still protects the endpoint
    assert response.status_code == 401


# ---------------------------------------------------------------------------
# FE-09 — Security headers, cache control, logout cookies
# ---------------------------------------------------------------------------

def test_fe09_security_headers_and_cache_control():
    # Given: a client calling both assigned and public endpoints
    client = TestClient(app)
    client.cookies.clear()

    # When: requesting an API endpoint without auth and the health endpoint
    api_response = client.get("/api/portfolio")
    health_response = client.get("/health")

    # Then: security headers are present and API responses are not cacheable
    for response in (api_response, health_response):
        assert response.headers["Referrer-Policy"] == "strict-origin-when-cross-origin"
        csp = response.headers["Content-Security-Policy"]
        assert "frame-ancestors 'none'" in csp
        assert "form-action 'self'" in csp
    assert api_response.status_code == 401
    assert api_response.headers["Cache-Control"] == "no-store"
    assert health_response.headers["Cache-Control"] == "no-store"


def test_fe09_logout_requires_csrf_and_deletes_cookies_with_strict_attributes():
    # Given: an authenticated production-mode client with a valid CSRF token
    client = TestClient(app, base_url="https://testserver")
    client.cookies.clear()
    token, _ = create_session_token("admin", int(time.time()) + 3600, HMAC_SECRET)
    with patch.dict(os.environ, {"RENDER": "true"}, clear=False), \
         patch("backtest_engine.live.paper_trading.api._session_store_required", return_value=False), \
         patch("backtest_engine.live.connection.get_async_redis_client", return_value=None):
        client.cookies.set("paper_trader_session", token)
        csrf_response = client.get("/api/csrf-token")
        assert csrf_response.status_code == 200
        csrf_token = csrf_response.json()["csrf_token"]

        # When: logging out without CSRF / Content-Type then with both
        no_csrf = client.post("/api/logout", json={}, follow_redirects=False)
        assert no_csrf.status_code == 403
        wrong_type = client.post(
            "/api/logout",
            content="",
            headers={"X-CSRFToken": csrf_token},
            follow_redirects=False,
        )
        assert wrong_type.status_code == 415
        logout_response = client.post(
            "/api/logout",
            json={},
            headers={"X-CSRFToken": csrf_token},
            follow_redirects=False,
        )

    # Then: cookies are deleted with Secure, HttpOnly and SameSite=strict
    assert logout_response.status_code == 303
    cookies = logout_response.headers.get_list("set-cookie")
    session_cookie = next(c for c in cookies if c.startswith("paper_trader_session="))
    csrf_cookie = next(c for c in cookies if c.startswith("csrftoken="))
    for cookie_header in (session_cookie, csrf_cookie):
        assert "HttpOnly" in cookie_header
        assert "SameSite=strict" in cookie_header
        assert "Secure" in cookie_header


def test_fe09_unauthenticated_redirect_deletes_session_cookie_with_strict_attributes():
    # Given: an unauthenticated page request in production mode
    client = TestClient(app)
    client.cookies.clear()
    with patch.dict(os.environ, {"RENDER": "true"}, clear=False):
        # When: requesting the dashboard page
        response = client.get("/", follow_redirects=False)

    # Then: the redirect expires the session cookie with strict attributes
    assert response.status_code == 303
    session_cookie = next(
        c for c in response.headers.get_list("set-cookie")
        if c.startswith("paper_trader_session=")
    )
    assert "HttpOnly" in session_cookie
    assert "SameSite=strict" in session_cookie
    assert "Secure" in session_cookie


# ---------------------------------------------------------------------------
# FE-07 / COV-03 — SSE generator, keepalive, headers, boot_id, slot release
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_fe07_sse_stream_replay_incremental_keepalive_and_headers():
    # Given: an empty log buffer and a connected SSE route
    request = MagicMock()
    request.is_disconnected = AsyncMock(return_value=False)
    api_module.log_buffer.clear()
    api_module._sse_active_connections = 0
    api_module._log_seq_counter = 0

    def _record(message: str) -> None:
        record = logging.LogRecord(
            name="papertrader",
            level=logging.INFO,
            pathname=__file__,
            lineno=1,
            msg=message,
            args=(),
            exc_info=None,
        )
        api_module.deque_handler.emit(record)

    _record("first")
    response = None
    generator = None
    try:
        with patch.object(api_module, "SSE_POLL_INTERVAL_SECONDS", 0.01), \
             patch.object(api_module, "SSE_KEEPALIVE_INTERVAL_SECONDS", 0.02):
            # When: opening the stream and consuming replay, incremental log and keepalive
            response = await stream_logs(request)
            assert response.status_code == 200
            assert response.headers["cache-control"] == "no-cache, no-store"
            assert response.headers["x-accel-buffering"] == "no"
            assert response.media_type == "text/event-stream"
            assert api_module._sse_active_connections == 1

            generator = response.body_iterator
            first_chunk = await asyncio.wait_for(anext(generator), timeout=1.0)
            first_data = json.loads(first_chunk.removeprefix("data: ").strip())
            assert first_data["message"] == "first"
            assert first_data["boot_id"] == api_module._LOG_BOOT_ID

            _record("second")
            second_chunk = await asyncio.wait_for(anext(generator), timeout=1.0)
            second_data = json.loads(second_chunk.removeprefix("data: ").strip())
            assert second_data["message"] == "second"
            assert second_data["seq"] > first_data["seq"]
            assert second_data["boot_id"] == api_module._LOG_BOOT_ID

            keepalive = await asyncio.wait_for(anext(generator), timeout=1.0)
            assert keepalive == ": keepalive\n\n"
    finally:
        if generator is not None:
            await generator.aclose()
        api_module._release_sse_slot()
        api_module._sse_active_connections = 0


@pytest.mark.asyncio
async def test_cov03_sse_slot_is_released_on_cancellation():
    # Given: an SSE response holding one active slot and a disconnect receive stream
    api_module._sse_active_connections = 1

    async def body():
        yield b"data: {\"seq\": 1}\n\n"
        await asyncio.Event().wait()

    response = api_module._SseStreamingResponse(body(), media_type="text/event-stream")
    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": "/api/logs/stream",
        "raw_path": b"/api/logs/stream",
        "query_string": b"",
        "root_path": "",
        "headers": [],
        "client": ("127.0.0.1", 1234),
        "server": ("testserver", 80),
    }
    sent = []

    async def receive():
        return {"type": "http.disconnect"}

    async def send(message):
        sent.append(message)

    try:
        # When: the response is cancelled by client disconnect
        await asyncio.wait_for(response(scope, receive, send), timeout=1.0)
        # Then: the slot counter is released in the finally block
        assert api_module._sse_active_connections == 0
        assert any(m["type"] == "http.response.start" for m in sent)
    finally:
        api_module._sse_active_connections = 0


# ---------------------------------------------------------------------------
# FE-08 — Rate limiter Retry-After
# ---------------------------------------------------------------------------

def test_fe08_rate_limiter_429_returns_remaining_ttl_and_security_headers():
    # Given: a Redis limiter above quota with 37 seconds remaining
    redis_mock = MagicMock()
    redis_mock.eval = AsyncMock(return_value=61)
    redis_mock.ttl = AsyncMock(return_value=37)
    client = TestClient(app)
    client.cookies.clear()

    with patch("backtest_engine.live.connection.get_async_redis_client", return_value=redis_mock):
        # When: calling an API route
        response = client.get("/api/configs")

    # Then: 429 carries Retry-After from the TTL and security headers
    assert response.status_code == 429
    assert response.headers["Retry-After"] == "37"
    assert response.headers["X-Content-Type-Options"] == "nosniff"
    assert response.headers["Cache-Control"] == "no-store"


def test_fe08_rate_limiter_429_falls_back_to_window_when_ttl_invalid():
    # Given: a Redis limiter above quota with an orphan TTL (-1)
    redis_mock = MagicMock()
    redis_mock.eval = AsyncMock(return_value=6)
    redis_mock.ttl = AsyncMock(return_value=-1)
    client = TestClient(app)
    client.cookies.clear()

    with patch("backtest_engine.live.connection.get_async_redis_client", return_value=redis_mock):
        # When: calling /api/login (5 requests / 300 s window)
        response = client.get("/api/login")

    # Then: Retry-After falls back to the configured window
    assert response.status_code == 429
    assert response.headers["Retry-After"] == "300"


# ---------------------------------------------------------------------------
# FE-14 — Safe DB error contract
# ---------------------------------------------------------------------------

def _full_app_client() -> tuple[TestClient, str]:
    client = TestClient(app, raise_server_exceptions=False)
    client.cookies.clear()
    token, _ = create_session_token("admin", int(time.time()) + 3600, HMAC_SECRET)
    client.cookies.set("paper_trader_session", token)
    return client, token


def test_fe14_get_pool_unavailable_returns_safe_503():
    # Given: an authenticated client and an uninitialized asyncpg pool
    client, _ = _full_app_client()
    with patch(
        "backtest_engine.live.connection.get_async_pool",
        new=AsyncMock(side_effect=RuntimeError("asyncpg pool not initialized: secret-dsn")),
    ):
        # When: calling a DB-backed endpoint
        response = client.get("/api/portfolio")

    # Then: 503 safe message, no internal details, retry headers present
    assert response.status_code == 503
    assert response.json()["detail"] == "Database temporarily unavailable. Please retry."
    assert "secret-dsn" not in response.text
    assert response.headers["Retry-After"] == "5"
    assert response.headers["Cache-Control"] == "no-store"


def test_fe14_performance_metrics_transient_postgres_error_maps_to_503():
    # Given: get_performance_metrics hits a transient PostgresConnectionError
    client, _ = _full_app_client()
    conn = AsyncMock()
    conn.fetchrow.side_effect = asyncpg.PostgresConnectionError("connection lost")
    conn.__aenter__ = AsyncMock(return_value=conn)
    conn.__aexit__ = AsyncMock(return_value=False)
    pool = AsyncMock()
    pool.acquire = MagicMock(return_value=conn)
    with patch("backtest_engine.live.paper_trading.api._get_pool", new=AsyncMock(return_value=pool)):
        # When: calling /api/performance/metrics via the full app
        response = client.get("/api/performance/metrics?ticker=SAP")

    # Then: transient error maps to 503 + Retry-After 5 + no-store
    assert response.status_code == 503
    assert response.headers["Retry-After"] == "5"
    assert response.headers["Cache-Control"] == "no-store"
    assert response.json()["detail"] == "Database temporarily unavailable. Please retry."


def test_fe14_performance_metrics_non_transient_error_is_masked_500():
    # Given: get_performance_metrics hits a non-transient PostgresError
    client, _ = _full_app_client()
    conn = AsyncMock()
    conn.fetchrow.side_effect = asyncpg.PostgresError("syntax error secret sql")
    conn.__aenter__ = AsyncMock(return_value=conn)
    conn.__aexit__ = AsyncMock(return_value=False)
    pool = AsyncMock()
    pool.acquire = MagicMock(return_value=conn)
    with patch("backtest_engine.live.paper_trading.api._get_pool", new=AsyncMock(return_value=pool)):
        # When: calling /api/performance/metrics via the full app
        response = client.get("/api/performance/metrics?ticker=SAP")

    # Then: masked 500 with correlation UUID, no SQL detail
    assert response.status_code == 500
    payload = response.json()
    assert payload["error"].startswith("An internal error occurred. Reference: ")
    assert "secret sql" not in response.text
    assert "syntax error" not in response.text
