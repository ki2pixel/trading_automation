import os
import sys
import asyncio
import time
import logging
import secrets
from typing import Any
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
import uvicorn
from contextlib import asynccontextmanager
import hmac
import hashlib
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import Response
from fastapi.responses import RedirectResponse, JSONResponse
from pydantic import BaseModel
from backtest_engine.live.utils import build_safe_error_response, handle_http_or_internal_exception

# Import API router and engine
from backtest_engine.live.paper_trading.api import router as paper_trading_router
from backtest_engine.live.paper_trading.engine import PaperTradingEngine
from backtest_engine.live.paper_trading.db_setup import init_db

logger = logging.getLogger("papertrader")


class JSONFormatter(logging.Formatter):
    def format(self, record):
        log_entry = {
            "timestamp": self.formatTime(record, self.datefmt),
            "level": record.levelname,
            "message": record.getMessage(),
            "logger": record.name,
            "filename": record.filename,
            "lineno": record.lineno,
        }
        if record.exc_info:
            log_entry["exception"] = self.formatException(record.exc_info)
        return json.dumps(log_entry)


def setup_siem_logging():
    audit_logger = logging.getLogger("trading_audit")
    audit_logger.setLevel(logging.INFO)

    if audit_logger.handlers:
        return audit_logger

    log_path = os.getenv("TRADING_AUDIT_LOG_PATH", "/var/log/trading_audit.log")

    try:
        # Test write access to directory
        dir_name = os.path.dirname(log_path) or "."
        os.makedirs(dir_name, exist_ok=True)
        handler = logging.FileHandler(log_path, encoding="utf-8")
    except (PermissionError, FileNotFoundError):
        fallback_path = "./trading_audit.log"
        logger.warning(
            "[SECURITY] Permission denied or directory missing for %s. Falling back to: %s",
            log_path,
            fallback_path,
        )
        handler = logging.FileHandler(fallback_path, encoding="utf-8")

    handler.setFormatter(JSONFormatter())
    audit_logger.addHandler(handler)
    return audit_logger


def setup_papertrader_console_logging() -> logging.Logger:
    """Attach a single structured JSON stdout handler to the papertrader logger."""
    pt_logger = logging.getLogger("papertrader")
    pt_logger.setLevel(logging.INFO)
    has_console_handler = any(type(h) is logging.StreamHandler for h in pt_logger.handlers)
    if not has_console_handler:
        handler = logging.StreamHandler(sys.stdout)
        handler.setFormatter(JSONFormatter())
        pt_logger.addHandler(handler)
    return pt_logger


# Initialize SIEM audit logger and structured stdout logger for papertrader
setup_siem_logging()
setup_papertrader_console_logging()
import json


# Check Basic Auth Configuration
PAPER_TRADER_USER = os.getenv("PAPER_TRADER_USER", "admin")
PAPER_TRADER_PASSWORD = os.getenv("PAPER_TRADER_PASSWORD")

is_testing = "pytest" in sys.modules or "unittest" in sys.modules or os.getenv("PYTEST_CURRENT_TEST") is not None
is_production = os.getenv("ENVIRONMENT", "").lower() == "production" or os.getenv("RENDER") is not None

if not PAPER_TRADER_PASSWORD and not is_testing:
    msg = "PAPER_TRADER_PASSWORD environment variable is missing!"
    if is_production:
        logger.critical(f"[CONFIG ERROR] {msg}")
        raise ValueError(f"Configuration Error: {msg} This is required in production.")
    else:
        logger.critical(f"[CONFIG ERROR] {msg}")
        raise ValueError(f"Configuration Error: {msg} Please set it in your environment or .env file.")

# Fallback for testing environment
if is_testing and not PAPER_TRADER_PASSWORD:
    PAPER_TRADER_PASSWORD = "test_password"

# HMAC Secret for session token signing and verify helpers from api router
from backtest_engine.live.paper_trading.api import (
    create_session_token,
    verify_session_token,
    verify_session_token_with_jti,
    get_hmac_secret,
    _is_session_revoked,
    _is_session_in_rotation_grace,
    _revoke_session,
    _rotate_session,
    SessionStoreUnavailable,
)
from backtest_engine.live.paper_trading.api import SESSION_TTL_SECONDS, SESSION_REFRESH_WINDOW
HMAC_SECRET = get_hmac_secret()

class CookieSessionAuthMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        path = request.url.path
        if len(path) > 1 and path.endswith("/"):
            path = path.rstrip("/")

        # Exclude public monitoring endpoints, styles, login page/endpoint, favicon
        if path in ("/health", "/keep-alive", "/login.html", "/style.css", "/js/login.js", "/api/login", "/favicon.ico"):
            return await call_next(request)

        session_token = request.cookies.get("paper_trader_session")

        authenticated = False
        rotation_grace = False
        username = None
        token_expires = None
        jti = None

        if session_token:
            valid, username, token_expires, jti = verify_session_token_with_jti(
                session_token, get_hmac_secret()
            )
            if valid:
                try:
                    revoked = await _is_session_revoked(jti)
                    if revoked:
                        rotation_grace = await _is_session_in_rotation_grace(jti)
                    authenticated = (not revoked) or rotation_grace
                except SessionStoreUnavailable:
                    logger.error("[Session] Revocation store unavailable; rejecting request.")
                    return JSONResponse(
                        content={"detail": "Authentication service unavailable"},
                        status_code=503,
                    )

        if not authenticated:
            # For API requests, return JSON 401
            if path.startswith("/api/"):
                return Response(
                    content='{"detail":"Unauthorized"}',
                    status_code=401,
                    media_type="application/json"
                )
            # For pages, redirect to login
            is_prod = os.getenv("ENVIRONMENT", "").lower() == "production" or os.getenv("RENDER") is not None
            response = RedirectResponse(url="/login.html", status_code=303)
            response.delete_cookie(
                key="paper_trader_session",
                path="/",
                secure=is_prod,
                httponly=True,
                samesite="strict",
            )
            return response

        response = await call_next(request)

        # Sliding rotation: atomically revoke the old jti with a short grace
        # window, then emit a fresh token. Requests already authenticated via
        # the grace window must not rotate again.
        if authenticated and not rotation_grace and token_expires and username and jti and response.status_code < 500:
            remaining = token_expires - int(time.time())
            if 0 < remaining < SESSION_REFRESH_WINDOW:
                new_expires = int(time.time()) + SESSION_TTL_SECONDS
                new_token, _ = create_session_token(
                    username, new_expires, get_hmac_secret()
                )
                try:
                    rotated = await _rotate_session(jti, remaining)
                except SessionStoreUnavailable:
                    logger.error("[Session] Rotation unavailable; rejecting request.")
                    return JSONResponse(
                        content={"detail": "Authentication service unavailable"},
                        status_code=503,
                    )
                if rotated:
                    is_prod = os.getenv("ENVIRONMENT", "").lower() == "production" or os.getenv("RENDER") is not None
                    response.set_cookie(
                        key="paper_trader_session",
                        value=new_token,
                        max_age=SESSION_TTL_SECONDS,
                        expires=new_expires,
                        path="/",
                        domain=None,
                        secure=is_prod,
                        httponly=True,
                        samesite="strict"
                    )

        return response


class CSRFMiddleware(BaseHTTPMiddleware):
    """
    Double Submit Cookie pattern for CSRF protection.

    Sets a `csrftoken` cookie (HttpOnly=True so JS cannot read it directly).
    Verifies that mutating requests (POST/PUT/DELETE/PATCH) carry a
    matching X-CSRFToken header. Login and csrf-token endpoints are exempt.
    """
    EXEMPT_PATHS = frozenset({"/api/login", "/api/csrf-token"})
    MUTATING_METHODS = frozenset({"POST", "PUT", "DELETE", "PATCH"})

    async def dispatch(self, request: Request, call_next):
        # Skip CSRF for safe methods — just ensure cookie is set
        if request.method not in self.MUTATING_METHODS:
            response = await call_next(request)
            self._ensure_csrf_cookie(request, response)
            return response

        path = request.url.path
        if len(path) > 1 and path.endswith("/"):
            path = path.rstrip("/")

        # Skip CSRF for exempt paths
        if path in self.EXEMPT_PATHS:
            response = await call_next(request)
            self._ensure_csrf_cookie(request, response)
            return response

        # Security hardening: reject mutating request if Content-Type is not application/json
        # (prevents CORS bypass via Blob, FormData, or text/plain POSTs)
        content_type = request.headers.get("Content-Type", "")
        client_ip = _get_real_client_ip(request)
        if path.startswith("/api/") and not content_type.startswith("application/json"):
            logging.getLogger("trading_audit").error(
                f"Content-Type violation: IP={client_ip}, path={path}, content_type={content_type}"
            )
            return JSONResponse(
                content={"detail": "Content-Type must be application/json for mutating requests"},
                status_code=415
            )

        # Validate CSRF token: cookie must match header
        cookie_token = request.cookies.get("csrftoken")
        header_token = request.headers.get("X-CSRFToken")

        if not cookie_token or not header_token or not hmac.compare_digest(cookie_token, header_token):
            logging.getLogger("trading_audit").error(
                f"CSRF token failure: IP={client_ip}, path={path}"
            )
            return JSONResponse(
                content={"detail": "CSRF token missing or invalid"},
                status_code=403
            )

        response = await call_next(request)
        return response

    def _ensure_csrf_cookie(self, request: Request, response: Response):
        """Set CSRF cookie if not already present on request or response."""
        if request.cookies.get("csrftoken"):
            return
        for header_name, header_value in getattr(response, "raw_headers", []):
            if header_name.lower() == b"set-cookie" and b"csrftoken=" in header_value.lower():
                return
        is_prod = os.getenv("ENVIRONMENT", "").lower() == "production" or os.getenv("RENDER") is not None
        csrf_token = secrets.token_hex(32)
        response.set_cookie(
            key="csrftoken",
            value=csrf_token,
            max_age=30 * 24 * 3600,
            path="/",
            httponly=True,  # JS cannot read this cookie directly
            secure=is_prod,
            samesite="strict"
        )


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    """Add security headers to every response."""
    async def dispatch(self, request: Request, call_next):
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; "
            "script-src 'self'; "
            "style-src 'self' 'unsafe-inline'; "
            "img-src 'self' data:; "
            "font-src 'self'; "
            "connect-src 'self'; "
            "object-src 'none'; "
            "base-uri 'none'; "
            "frame-ancestors 'none'; "
            "form-action 'self'"
        )
        normalized_path = request.url.path.rstrip("/") or "/"
        if normalized_path.startswith("/api/") and normalized_path != "/api/logs/stream":
            response.headers["Cache-Control"] = "no-store"
        is_prod = os.getenv("ENVIRONMENT", "").lower() == "production" or os.getenv("RENDER") is not None
        if is_prod:
            response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
        return response


def _get_real_client_ip(request: Request) -> str:
    """Return the peer IP resolved by Uvicorn's trusted-proxy middleware.

    Raw X-Forwarded-For / X-Real-IP headers are never trusted here: an attacker
    controls the leftmost entries and could bypass rate limits or forge audit IPs.
    Uvicorn rewrites request.client only for peers listed in FORWARDED_ALLOW_IPS.
    """
    return request.client.host if request.client and request.client.host else "unknown"


_RATE_LIMIT_LUA_SCRIPT = """
local current = redis.call('INCR', KEYS[1])
local ttl = redis.call('TTL', KEYS[1])
if current == 1 or ttl == -1 then
    redis.call('EXPIRE', KEYS[1], tonumber(ARGV[1]))
end
return current
"""


class RedisRateLimiterMiddleware(BaseHTTPMiddleware):
    """
    Token Bucket / Counter rate limiter middleware using Redis.
    Limits request rates to prevent DoS attacks.
    """

    # Per-path rate limit overrides (migrated from slowapi)
    PATH_RATE_LIMITS = {
        "/api/control/panic": (3, 60),     # 3/minute
        "/api/control/resume": (3, 60),    # 3/minute
    }

    def __init__(self, app, rate_limit: int = 60, window_seconds: int = 60):
        super().__init__(app)
        self.rate_limit = rate_limit
        self.window_seconds = window_seconds

    @staticmethod
    async def _increment_with_window(
        redis_client: Any,
        key: str,
        window: int,
    ) -> int:
        """Increment rate-limit key atomically and ensure a positive TTL is attached."""
        eval_fn = getattr(redis_client, "eval", None)
        if callable(eval_fn):
            current = await asyncio.wait_for(
                eval_fn(_RATE_LIMIT_LUA_SCRIPT, 1, key, window),
                timeout=2.0,
            )
            return int(current)

        # Fallback for minimal test doubles implementing only incr/expire
        current_requests = await asyncio.wait_for(redis_client.incr(key), timeout=2.0)
        needs_ttl = current_requests == 1
        ttl_fn = getattr(redis_client, "ttl", None)
        if not needs_ttl and callable(ttl_fn):
            current_ttl = await asyncio.wait_for(ttl_fn(key), timeout=2.0)
            needs_ttl = int(current_ttl) == -1
        if needs_ttl:
            await asyncio.wait_for(redis_client.expire(key, window), timeout=2.0)
        return int(current_requests)

    @staticmethod
    async def _retry_after_seconds(
        redis_client: Any,
        key: str,
        fallback_window: int,
    ) -> int:
        """Return the remaining window TTL for Retry-After, with a safe fallback."""
        ttl_fn = getattr(redis_client, "ttl", None)
        if callable(ttl_fn):
            try:
                raw_ttl = await asyncio.wait_for(ttl_fn(key), timeout=2.0)
                ttl = int(raw_ttl)
                if ttl > 0:
                    return ttl
            except Exception:
                pass
        return max(1, int(fallback_window))

    async def dispatch(self, request: Request, call_next):
        path = request.url.path
        if len(path) > 1:
            path = path.rstrip("/")
        if not path.startswith("/api/"):
            return await call_next(request)

        # Exclude rate limiting for auth/csrf initialization
        if path == "/api/csrf-token":
            return await call_next(request)

        client_ip = _get_real_client_ip(request)

        # Bounded Redis key space: only known routes get their own counter.
        # Arbitrary pre-auth paths share a single per-IP bucket so an attacker
        # cannot create one Redis key per random URL.
        if path in self.PATH_RATE_LIMITS:
            limit, window = self.PATH_RATE_LIMITS[path]
            key = f"rate_limit:path:{path}:{client_ip}"
        elif path == "/api/login":
            key = f"rate_limit:login:{client_ip}"
            limit = 5
            window = 300
        else:
            key = f"rate_limit:ip:{client_ip}"
            limit = self.rate_limit
            window = self.window_seconds

        try:
            from backtest_engine.live.connection import get_async_redis_client
            redis_client = get_async_redis_client()
        except Exception as e:
            # Fail open: if Redis client initialization fails, let the request through
            logger.warning(f"[RateLimiter] Redis client init failed (fail-open): {e}")
            return await call_next(request)

        if redis_client:
            try:
                # Single atomic round-trip (2.0s timeout) preventing ttl=-1 orphan counters
                current_requests = await self._increment_with_window(
                    redis_client,
                    key,
                    window,
                )

                if current_requests > limit:
                    retry_after = await self._retry_after_seconds(redis_client, key, window)
                    logging.getLogger("trading_audit").warning(
                        f"Rate limit exceeded: IP={client_ip}, path={path}, requests={current_requests}, limit={limit}"
                    )
                    return JSONResponse(
                        content={"detail": "Too many requests. Please try again later."},
                        status_code=429,
                        headers={"Retry-After": str(retry_after)},
                    )
            except Exception as e:
                # Fail open to prevent complete outage if Redis is down
                logger.warning(f"[RateLimiter] Redis error ({type(e).__name__}): {e}")

        return await call_next(request)


engine = None
background_task = None
keepalive_task = None
kill_switch_listener = None


async def _stop_background_task(task: asyncio.Task, name: str, timeout: float) -> None:
    """Cancel a background task without letting shutdown hang indefinitely."""
    task.cancel()
    done, pending = await asyncio.wait({task}, timeout=timeout)
    if pending:
        logger.warning("[PaperTrader] %s did not stop within %.1fs.", name, timeout)
        return
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        logger.error(
            "[PaperTrader] %s failed during shutdown (%s).",
            name,
            type(exc).__name__,
        )


@asynccontextmanager
async def lifespan(app: FastAPI):
    global background_task, keepalive_task, engine, kill_switch_listener

    # Fail fast on invalid Trading 212 environment or failsafe hash mismatch.
    from backtest_engine.live.trading212.config import ensure_t212_startup_safe
    routing_enabled = os.getenv("T212_PAPER_ROUTING_ENABLED", "false").lower() == "true"
    ensure_t212_startup_safe(require_credentials=routing_enabled)

    # Run DB schema check/seed
    logger.info("[PaperTrader] Initializing database...")
    await asyncio.to_thread(init_db)

    # Initialize asyncpg pool for async API endpoints
    from backtest_engine.live.connection import init_async_pool, close_async_pool
    db_url = os.getenv("DATABASE_URL")
    if db_url:
        await init_async_pool(db_url)
    else:
        logger.warning("[PaperTrader] DATABASE_URL not set, asyncpg pool not initialized.")

    # Initialize engine if not already initialized
    if engine is None:
        engine = PaperTradingEngine()

    # Start Kill Switch listener (ESMA RTS 6 compliance)
    from backtest_engine.live.kill_switch import KillSwitchListener
    kill_switch_listener = KillSwitchListener(engine)
    await kill_switch_listener.start()

    polling_interval = int(os.getenv("PAPER_TRADER_POLLING_INTERVAL", "60"))
    if engine is not None:
        background_task = asyncio.create_task(
            engine.start_loop_async(interval_seconds=polling_interval)
        )
        logger.info("[PaperTrader] Started background async engine task.")

    # Start database keep-alive heartbeat task
    from backtest_engine.live.connection import run_postgres_keep_alive_task
    keepalive_task = asyncio.create_task(
        run_postgres_keep_alive_task()
    )
    logger.info("[PaperTrader] Started background async PostgreSQL keep-alive task.")

    yield

    # Shutdown: stop producers before closing shared resources.
    if engine is not None:
        engine.stop()

    if background_task is not None:
        await _stop_background_task(background_task, "Background engine task", 10.0)
        logger.info("[PaperTrader] Stopped background async engine task.")

    if keepalive_task is not None:
        await _stop_background_task(keepalive_task, "Keep-alive task", 5.0)
        logger.info("[PaperTrader] Stopped background async PostgreSQL keep-alive task.")

    if kill_switch_listener is not None:
        await kill_switch_listener.stop()

    await close_async_pool()


# Initialize app
app = FastAPI(title="Paper Trading Dashboard API", lifespan=lifespan)

# Middlewares in Starlette LIFO order (last added = first executed):
# Execution order: CORS → SecurityHeaders → RateLimiter → Auth → CSRF
# SecurityHeaders wraps RateLimiter so 429 responses receive security headers.
app.add_middleware(CSRFMiddleware)               # 1st added → last executed
app.add_middleware(CookieSessionAuthMiddleware)  # 2nd added → 4th executed
app.add_middleware(RedisRateLimiterMiddleware)   # 3rd added → 3rd executed
app.add_middleware(SecurityHeadersMiddleware)    # 4th added → 2nd executed


# CORS must execute first — added last (LIFO)
_allowed_origins: list[str] = []
if is_production:
    _render_url = os.getenv("RENDER_EXTERNAL_URL", "")
    if _render_url:
        _allowed_origins.append(_render_url)
else:
    _allowed_origins = ["http://localhost:8081", "http://127.0.0.1:8081"]

app.add_middleware(
    CORSMiddleware,
    allow_origins=_allowed_origins,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "DELETE"],
    allow_headers=["X-CSRFToken", "Content-Type"],
)

# Include API endpoints
app.include_router(paper_trading_router)

def safe_error_response(exc: Exception, request: Request) -> JSONResponse:
    """Return a masked 500 JSONResponse in production or detailed trace when DEBUG=true."""
    return build_safe_error_response(exc, request, error_logger=logger)


@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception):
    """Preserve HTTPException status/headers (404/405/429) and mask unexpected 500 errors."""
    return handle_http_or_internal_exception(request, exc, error_logger=logger)


@app.api_route("/health", methods=["GET", "HEAD"])
@app.api_route("/health/", methods=["GET", "HEAD"])
async def health_check(response: Response):
    """Static dependency-free non-blocking liveness probe."""
    response.headers["Cache-Control"] = "no-store"
    return {"status": "healthy"}


@app.api_route("/keep-alive", methods=["GET", "HEAD"])
@app.api_route("/keep-alive/", methods=["GET", "HEAD"])
async def keep_alive(response: Response):
    """Static dependency-free non-blocking keep-alive endpoint."""
    response.headers["Cache-Control"] = "no-store"
    return {"status": "alive", "timestamp": time.time()}

@app.get("/status")
def status():
    global engine
    if engine is None:
        return {"status": "error", "message": "Engine not initialized"}
    return {
        "status": "online",
        "t212_client_active": engine.t212_client is not None,
        "t212_init_error": getattr(engine, "t212_init_error", None),
        "database_url_configured": bool(engine.db_url),
    }

# Mount static files for the frontend dashboard
static_dir = os.path.join(os.path.dirname(__file__), "backtest_engine/live/paper_trading/static")
# Create static directory dynamically if not exists (should be created by now)
if not os.path.exists(static_dir):
    os.makedirs(static_dir, exist_ok=True)

app.mount("/", StaticFiles(directory=static_dir, html=True), name="static")

def main():
    global engine
    engine = PaperTradingEngine()

    port = int(os.getenv("PORT", "8081")) # Different default port to not clash if run locally with ingestor
    host = os.getenv("HOST", "0.0.0.0")
    forwarded_allow_ips = os.getenv("FORWARDED_ALLOW_IPS", "127.0.0.1,::1").strip()
    if is_production and forwarded_allow_ips == "*":
        raise ValueError(
            "FORWARDED_ALLOW_IPS='*' is forbidden in production: configure trusted reverse-proxy IPs."
        )

    logger.info("[PaperTrader] Starting Paper Trading Web Server on %s:%s...", host, port)
    uvicorn.run(app, host=host, port=port, log_level="info",
                proxy_headers=True, forwarded_allow_ips=forwarded_allow_ips)

if __name__ == "__main__":
    main()
