import ctypes
import ctypes.util
import os
import json
import time
import threading
import logging
from datetime import datetime
import datetime as dt
from typing import Any, Callable, Hashable

logger = logging.getLogger("papertrader")

NETWORK_TIMEOUT_DEFAULT = 10.0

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
    """Check if the market is open for a given asset based on Mon-Fri and defined hours."""
    if market_hours is None:
        market_hours = get_market_hours()

    if not market_hours or asset not in market_hours:
        return False

    config = market_hours[asset]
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
    if local_time.weekday() >= 5:
        return False

    current_time_str = local_time.strftime("%H:%M")
    return config["open"] <= current_time_str <= config["close"]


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

