import ctypes
import ctypes.util
import os
import json
import time
import threading
import logging
from decimal import Decimal
from datetime import datetime
import datetime as dt
from typing import Any, Callable, Hashable

logger = logging.getLogger("papertrader")

NETWORK_TIMEOUT_DEFAULT = 10.0

def is_crypto_asset(asset: str) -> bool:
    """
    Centralized utility to check if an asset is a cryptocurrency.
    Matches Bybit crypto assets ending in 'usdt' or 'usdc' (case-insensitive).
    """
    if not asset or not isinstance(asset, str):
        return False
    return asset.lower().endswith(("usdt", "usdc"))

# Static validated mappings for the 21 unique assets to T212 EUR tickers
T212_STATIC_MAPPING = {
    "ZEAL.CO": "TIMd_EQ",             # Zeal Network (Xetra, EUR)
    "NVO": "NOVCd_EQ",                 # Novo Nordisk (Xetra, EUR)
    "EVD.DE": "EVDd_EQ",               # CTS Eventim (Xetra, EUR)
    "GMAB": "GE9d_EQ",                 # Genmab (Xetra, EUR)
    "FPE.DE": "FPEd_EQ",               # Fuchs (Xetra, EUR)
    "dpwdeeur": "DPWd_EQ",             # DHL Group / Deutsche Post (Xetra, EUR)
    "teniteur": "TW10d_EQ",             # Tenaris (Xetra, EUR)
    "akzanleur": "AKZAa_EQ",           # Akzo Nobel (Amsterdam, EUR)
    "daideeur": "DAId_EQ",             # Mercedes-Benz Group / Daimler (Xetra, EUR)
    "SAP": "SAPd_EQ",                  # SAP (Xetra, EUR)
    "mrkdeeur": "MRKd_EQ",             # Merck KGaA (Xetra, EUR)
    "AMS.MC": "AMSe_EQ",               # Amadeus IT (Madrid, EUR)
    "vnadeeur": "VNAd_EQ",             # Vonovia (Xetra, EUR)
    "acfreur": "ACp_EQ",               # Accor (Paris, EUR)
    "lxsdeeur": "LXSd_EQ",             # LANXESS (Xetra, EUR)
    "randnleur": "RANDa_EQ",           # Randstad (Amsterdam, EUR)
    "rifreur": "RUIp_EQ",              # Rubis (Paris, EUR)
    "abibeeur": "ABI_BE_EQ",           # AB InBev (Brussels, EUR)
    "belgbeeur": "PROX_BE_EQ",         # Proximus (Brussels, EUR)
    "cafreur": "CAp_EQ",               # Carrefour (Paris, EUR)
    "NVS": "NOTd1_EQ"                  # Novartis (Xetra, EUR)
}

# Ticker Mapping: Trading 212 -> MarketFlow format (EXCHANGE:SYMBOL)
TICKER_MAPPING = {
    "ZEAL.CO": "FWB:TIMA",  # Zeal Network
    "NVO": "NYSE:NVO",
    "EVD.DE": "FWB:EVD",
    "GMAB": "NASDAQ:GMAB",
    "FPE.DE": "FWB:FPE",
    "SAP": "FWB:SAP",
    "NVS": "NYSE:NVS",
    "AMS.MC": "BME:AMS",
    "dpwdeeur": "FWB:DPW",
    "teniteur": "MIL:TEN",
    "akzanleur": "EURONEXT:AKZA",
    "daideeur": "FWB:MBG",
    "mrkdeeur": "FWB:MRK",
    "vnadeeur": "FWB:VNA",
    "acfreur": "EURONEXT:AC",
    "lxsdeeur": "FWB:LXS",
    "randnleur": "EURONEXT:RAND",
    "rifreur": "EURONEXT:RI",
    "abibeeur": "EURONEXT:ABI",
    "belgbeeur": "EURONEXT:PROX", # Proximus
    "cafreur": "EURONEXT:CA"
}

_market_hours_cache = None

def load_market_hours() -> dict:
    path = os.path.join(os.path.dirname(__file__), "../../configs/market_hours.json")
    try:
        with open(path, 'r') as f:
            return json.load(f)
    except Exception as e:
        print(f"[utils] Error loading market hours from {path}: {e}")
        return {}

def get_market_hours() -> dict:
    global _market_hours_cache
    if _market_hours_cache is None:
        _market_hours_cache = load_market_hours()
    return _market_hours_cache

def is_market_open(asset: str, market_hours: dict = None, current_time: datetime = None) -> bool:
    """
    Check if the market is open for a given asset based on Mon-Fri and defined hours,
    or 24/7 if it is a crypto asset.
    """
    if is_crypto_asset(asset):
        return True

    if market_hours is None:
        market_hours = get_market_hours()

    if not market_hours or asset not in market_hours:
        return False

    config = market_hours[asset]
    if config.get("is_crypto", False) or config.get("exchange") == "CRYPTO":
        return True

    timezone_name = config.get("timezone")

    if current_time is not None:
        utc_now = current_time
    else:
        utc_now = datetime.now(dt.timezone.utc)

    local_time = None
    if timezone_name:
        try:
            from zoneinfo import ZoneInfo
            local_time = utc_now.astimezone(ZoneInfo(timezone_name))
        except Exception:
            try:
                import pytz
                local_time = utc_now.astimezone(pytz.timezone(timezone_name))
            except Exception:
                pass

    if local_time is None:
        tz_offset_str = config.get("tz_offset", "+00:00")
        sign = 1 if tz_offset_str[0] == "+" else -1
        try:
            hours_offset = int(tz_offset_str[1:3])
            mins_offset = int(tz_offset_str[4:6])
            import pytz
            local_time = utc_now.astimezone(pytz.FixedOffset(sign * (hours_offset * 60 + mins_offset)))
        except Exception:
            local_time = utc_now

    # Check if it's weekend (Monday = 0, Sunday = 6)
    if not config.get("is_crypto", False) and config.get("exchange") != "CRYPTO":
        if local_time.weekday() >= 5:
            return False

    current_time_str = local_time.strftime("%H:%M")
    return config["open"] <= current_time_str <= config["close"]


_eurusd_cache_rate = None
_eurusd_cache_expiry = 0.0
_eurusd_cache_lock = threading.Lock()

def get_eurusd_rate(conn=None):
    """
    Retrieve the EUR/USD exchange rate (1 EUR = X USD) with thread-safe memory caching.
    Queries the live_prices table first. If unavailable, falls back to a public API
    with a standard network timeout, and finally to a static fallback (1.08).
    Cache TTL is set to 10 minutes (600s).
    """
    global _eurusd_cache_rate, _eurusd_cache_expiry

    current_time = time.time()

    # 0. Check cache first
    with _eurusd_cache_lock:
        if _eurusd_cache_rate is not None and current_time < _eurusd_cache_expiry:
            return _eurusd_cache_rate

    # If cache is expired or empty, fetch rate
    rate = None

    # 1. Query the database first
    if conn:
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT price FROM live_prices WHERE ticker = 'eurusd'")
                row = cur.fetchone()
                if row and row[0] is not None:
                    rate = Decimal(str(row[0]))
        except Exception as e:
            logger.exception("[PaperTrader] DB query for eurusd failed")

    # 2. Query public API with standard timeout
    if rate is None:
        import urllib.request
        import urllib.error
        import json

        urls = [
            "https://open.er-api.com/v6/latest/EUR",
            "https://api.exchangerate-api.com/v4/latest/EUR"
        ]
        for url in urls:
            try:
                req = urllib.request.Request(
                    url,
                    headers={'User-Agent': 'AntigravityPaperTrader/1.0'}
                )
                # Use standard network timeout (10s)
                with urllib.request.urlopen(req, timeout=NETWORK_TIMEOUT_DEFAULT) as response:
                    if response.status == 200:
                        data = json.loads(response.read().decode('utf-8'))
                        rates = data.get("rates", {})
                        usd_rate = rates.get("USD")
                        if usd_rate is not None:
                            rate = Decimal(str(usd_rate))
                            break
            except Exception as api_err:
                logger.warning("[PaperTrader] Public API call to %s failed: %s", url, api_err)

    # 3. Static fallback
    if rate is None:
        logger.info("[PaperTrader] Using static fallback (1.08) for EUR/USD rate.")
        rate = Decimal("1.08")

    # Update cache
    with _eurusd_cache_lock:
        _eurusd_cache_rate = rate
        _eurusd_cache_expiry = current_time + 600.0  # 10 minutes TTL

    return rate


class PeriodicGate:
    """Thread-safe monotonic cooldown gate for periodic live tasks and logs."""

    def __init__(
        self,
        interval_seconds: float,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if interval_seconds < 0:
            raise ValueError(f"interval_seconds must be >= 0, got {interval_seconds}")
        self._interval_seconds: float = float(interval_seconds)
        self._clock: Callable[[], float] = clock
        self._last_run_by_key: dict[Hashable, float] = {}
        self._lock = threading.Lock()

    def is_due(self, key: Hashable = None) -> bool:
        """Return True on first check or once interval_seconds has elapsed since record()."""
        if self._interval_seconds == 0:
            return True
        with self._lock:
            last = self._last_run_by_key.get(key)
            if last is None:
                return True
            return (self._clock() - last) >= self._interval_seconds

    def record(self, key: Hashable = None) -> None:
        """Record successful execution time for key."""
        with self._lock:
            self._last_run_by_key[key] = self._clock()

    def reset(self, key: Hashable = None) -> None:
        """Clear recorded timestamp for key so the next event fires immediately."""
        with self._lock:
            self._last_run_by_key.pop(key, None)


def build_safe_error_response(
    exc: Exception,
    request: Any,
    error_logger: logging.Logger = logger,
) -> Any:
    """Return a masked 500 JSONResponse in production or detailed trace when DEBUG=true."""
    import traceback
    import uuid
    from fastapi.responses import JSONResponse

    correlation_id = str(uuid.uuid4())
    path = getattr(getattr(request, "url", None), "path", "unknown")
    error_logger.exception(
        "Unhandled exception occurred. Reference: %s | Path: %s",
        correlation_id,
        path,
    )

    is_debug = os.getenv("DEBUG", "false").lower() == "true"
    if not is_debug:
        return JSONResponse(
            status_code=500,
            content={"error": f"An internal error occurred. Reference: {correlation_id}"},
        )
    return JSONResponse(
        status_code=500,
        content={
            "error": str(exc),
            "traceback": traceback.format_exc(),
            "correlation_id": correlation_id,
        },
    )


def is_transient_db_error(exc: Exception) -> bool:
    """Return True for transient database connectivity or timeout failures."""
    if isinstance(exc, (TimeoutError, ConnectionError)):
        return True
    exc_module = type(exc).__module__ or ""
    exc_name = type(exc).__name__
    return (
        (exc_module == "asyncpg" or exc_module.startswith("asyncpg."))
        and exc_name in (
            "PostgresConnectionError",
            "CannotConnectNowError",
            "TooManyConnectionsError",
            "ConnectionDoesNotExistError",
            "InterfaceError",
        )
    )


def handle_http_or_internal_exception(
    request: Any,
    exc: Exception,
    error_logger: logging.Logger = logger,
) -> Any:
    """Preserve HTTPException status/headers, map transient DB errors to 503, and mask 500s."""
    from fastapi import HTTPException as FastAPIHTTPException
    from fastapi.responses import JSONResponse
    from starlette.exceptions import HTTPException as StarletteHTTPException

    if isinstance(exc, (FastAPIHTTPException, StarletteHTTPException)):
        return JSONResponse(
            status_code=exc.status_code,
            content={"detail": exc.detail},
            headers=getattr(exc, "headers", None),
        )
    if is_transient_db_error(exc):
        path = getattr(getattr(request, "url", None), "path", "unknown")
        error_logger.warning(
            "Transient database outage (%s) | Path: %s",
            type(exc).__name__,
            path,
        )
        return JSONResponse(
            status_code=503,
            content={"detail": "Database temporarily unavailable. Please retry."},
            headers={"Retry-After": "5", "Cache-Control": "no-store"},
        )
    return build_safe_error_response(exc, request, error_logger=error_logger)


_MALLOC_TRIM_UNRESOLVED = object()
_MALLOC_TRIM_LOCK = threading.Lock()
_malloc_trim_fn: Any = _MALLOC_TRIM_UNRESOLVED


def _resolve_malloc_trim() -> Any:
    """Resolve glibc's ``malloc_trim`` once (returns ``None`` on non-glibc hosts)."""
    global _malloc_trim_fn
    if _malloc_trim_fn is not _MALLOC_TRIM_UNRESOLVED:
        return _malloc_trim_fn

    with _MALLOC_TRIM_LOCK:
        if _malloc_trim_fn is not _MALLOC_TRIM_UNRESOLVED:
            return _malloc_trim_fn
        trim_fn = None
        try:
            libc_path = ctypes.util.find_library("c")
            if libc_path:
                libc = ctypes.CDLL(libc_path)
                candidate = getattr(libc, "malloc_trim", None)
                if candidate is not None:
                    candidate.argtypes = [ctypes.c_size_t]
                    candidate.restype = ctypes.c_int
                    trim_fn = candidate
        except (OSError, AttributeError, ValueError):
            trim_fn = None
        _malloc_trim_fn = trim_fn
        return _malloc_trim_fn


def trim_process_heap() -> bool:
    """Release freed glibc heap arenas back to the OS kernel when available."""
    trim_fn = _resolve_malloc_trim()
    if trim_fn is None:
        return False
    try:
        return bool(trim_fn(0))
    except (OSError, ctypes.ArgumentError):
        return False

