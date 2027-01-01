import ctypes
import ctypes.util
import fcntl
import os
import json
import tempfile
import time
import threading
import logging
from urllib.parse import urlparse
from collections import Counter
from datetime import date, datetime, timedelta
import datetime as dt
from typing import Any, Callable, Dict, Hashable, List, Mapping, Optional, Tuple
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

logger = logging.getLogger("papertrader")

NETWORK_TIMEOUT_DEFAULT = 10.0


def redact_url(url: str) -> str:
    """Mask credentials and query strings from a URL before logging."""
    if not isinstance(url, str) or not url:
        return "<redacted-url>"
    try:
        parsed = urlparse(url)
        if not parsed.scheme or not parsed.hostname:
            return "<redacted-url>"
        port = f":{parsed.port}" if parsed.port else ""
        return f"{parsed.scheme}://{parsed.hostname}{port}"
    except Exception:
        return "<redacted-url>"

# Static validated mappings for the 21 unique assets to T212 EUR tickers
T212_STATIC_MAPPING = {
    "ZEAL.CO": "TIMd_EQ",             # Zeal Network (Xetra, EUR)
    "NVO": "NOVCd_EQ",                 # Novo Nordisk (Xetra, EUR)
    "EVD.DE": "EVDd_EQ",               # CTS Eventim (Xetra, EUR)
    "GMAB": "GE9d_EQ",                 # Genmab (Xetra, EUR)
    "FPE.DE": "FPEd_EQ",               # Fuchs (Xetra, EUR)
    "dpwdeeur": "DPWd_EQ",             # DHL Group / Deutsche Post (Xetra, EUR)
    "teniteur": "TW10d_EQ",             # Tenaris (Gettex, EUR)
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
    "ZEAL.CO": "FWB:TIMA",  # Zeal Network (Xetra execution: TIMd_EQ)
    "NVO": "XETR:NOV",      # Novo Nordisk (Xetra execution: NOVCd_EQ)
    "EVD.DE": "FWB:EVD",
    "GMAB": "XETR:GE9",     # Genmab (Xetra execution: GE9d_EQ)
    "FPE.DE": "FWB:FPE",
    "SAP": "FWB:SAP",
    "NVS": "XETR:NOT",      # Novartis (Xetra execution: NOTd1_EQ)
    "AMS.MC": "BME:AMS",
    "dpwdeeur": "FWB:DPW",
    "teniteur": "GETTEX:TW10",  # Tenaris (Gettex execution: TW10d_EQ)
    "akzanleur": "EURONEXT:AKZA",
    "daideeur": "FWB:MBG",
    "mrkdeeur": "FWB:MRK",
    "vnadeeur": "FWB:VNA",
    "acfreur": "EURONEXT:AC",
    "lxsdeeur": "FWB:LXS",
    "randnleur": "EURONEXT:RAND",
    "rifreur": "EURONEXT:RUI",  # Rubis (aligned with T212 RUIp_EQ)
    "abibeeur": "EURONEXT:ABI",
    "belgbeeur": "EURONEXT:PROX", # Proximus
    "cafreur": "EURONEXT:CA"
}

_market_hours_cache: Optional[Dict[str, Any]] = None

EXCHANGES_CACHE_PATH_ENV = "T212_EXCHANGES_CACHE_PATH"
DEFAULT_EXCHANGES_CACHE_PATH = "/tmp/t212_exchanges_cache.json"
EXCHANGES_SYNC_INTERVAL_SECONDS = 86400.0
EXCHANGES_RETRY_INTERVAL_SECONDS = 3600.0

_effective_hours_lock = threading.Lock()
_effective_hours_memo: Dict[str, Tuple[float, Mapping[str, Any], Dict[str, Any]]] = {}


def resolve_exchanges_cache_path(cache_path: Optional[str] = None) -> str:
    """Return the exchanges cache file path (explicit arg, env var, or default)."""
    if cache_path:
        return cache_path
    env_path = os.getenv(EXCHANGES_CACHE_PATH_ENV)
    if env_path and env_path.strip():
        return env_path.strip()
    return DEFAULT_EXCHANGES_CACHE_PATH


def extract_schedule_calendar(
    exchanges: Any,
    tz_by_schedule_id: Mapping[int, str],
) -> Dict[int, Dict[str, Any]]:
    """Extract regular hours, holidays, and early closes from T212 ``/exchanges``.

    Only ``OPEN`` and ``CLOSE`` regular-session events are processed.  Weekdays
    within the returned ``[window_start, window_end]`` range without any event
    are recorded as holidays.
    """
    if not isinstance(exchanges, list) or not tz_by_schedule_id:
        return {}

    calendars: Dict[int, Dict[str, Any]] = {}
    for exchange in exchanges:
        if not isinstance(exchange, Mapping):
            continue
        schedules = exchange.get("workingSchedules")
        if not isinstance(schedules, list):
            continue
        for schedule in schedules:
            if not isinstance(schedule, Mapping):
                continue
            ws_id = schedule.get("id")
            if isinstance(ws_id, bool) or not isinstance(ws_id, int):
                continue
            tz_name = tz_by_schedule_id.get(ws_id)
            if not tz_name:
                continue
            events = schedule.get("timeEvents")
            if not isinstance(events, list) or not events:
                continue
            parsed = _parse_schedule_events(ws_id, tz_name, events)
            if parsed is not None:
                calendars[ws_id] = parsed
    return calendars


def _parse_schedule_events(
    ws_id: int,
    tz_name: str,
    events: List[Any],
) -> Optional[Dict[str, Any]]:
    """Parse one working schedule's ``timeEvents`` into a local-tz calendar dict."""
    try:
        tz = ZoneInfo(tz_name)
    except (ZoneInfoNotFoundError, ValueError, KeyError):
        logger.warning("[utils] Unknown timezone '%s' for workingScheduleId=%s.", tz_name, ws_id)
        return None

    by_day: Dict[str, Dict[str, List[str]]] = {}
    for event in events:
        if not isinstance(event, Mapping):
            continue
        ev_type = event.get("type")
        if ev_type not in ("OPEN", "CLOSE"):
            continue
        raw_date = event.get("date")
        if not isinstance(raw_date, str) or not raw_date:
            continue
        try:
            dt_utc = datetime.fromisoformat(raw_date.replace("Z", "+00:00"))
        except ValueError:
            logger.warning("[utils] Skipping malformed T212 event date %r (ws=%s).", raw_date, ws_id)
            continue
        if dt_utc.tzinfo is None:
            dt_utc = dt_utc.replace(tzinfo=dt.timezone.utc)
        dt_local = dt_utc.astimezone(tz)
        day_str = dt_local.date().isoformat()
        hhmm = dt_local.strftime("%H:%M")
        bucket = by_day.setdefault(day_str, {"OPEN": [], "CLOSE": []})
        bucket[ev_type].append(hhmm)

    opens = [t for day in by_day.values() for t in day["OPEN"]]
    closes = [t for day in by_day.values() for t in day["CLOSE"]]
    if not opens or not closes:
        return None

    all_days = sorted(by_day.keys())
    window_start_str = all_days[0]
    window_end_str = all_days[-1]
    start_date = date.fromisoformat(window_start_str)
    end_date = date.fromisoformat(window_end_str)

    reg_open = Counter(opens).most_common(1)[0][0]
    reg_close = Counter(closes).most_common(1)[0][0]

    holidays: List[str] = []
    cursor = start_date
    while cursor <= end_date:
        day_str = cursor.isoformat()
        if cursor.weekday() < 5 and day_str not in by_day:
            holidays.append(day_str)
        cursor += timedelta(days=1)

    early_closes: Dict[str, str] = {}
    for day_str in all_days:
        day_closes = by_day[day_str]["CLOSE"]
        if not day_closes:
            continue
        last_close = max(day_closes)
        if last_close != reg_close and _is_valid_hhmm(last_close):
            early_closes[day_str] = last_close

    return {
        "open": reg_open,
        "close": reg_close,
        "day_count": len(by_day),
        "holidays": holidays,
        "early_closes": early_closes,
        "window_start": window_start_str,
        "window_end": window_end_str,
    }


def merge_market_hours_with_exchanges(
    base_hours: Mapping[str, Any],
    exchanges: Any,
) -> Dict[str, Any]:
    """Return a new market-hours dict overlaid with live T212 schedule calendars.

    Preserves static holidays and early closes strictly outside each schedule's
    live ``[window_start, window_end]`` range while treating the live window as
    authoritative.  Regular ``open``/``close`` are updated only when at least 3
    session days are present so a short/holiday slice cannot distort defaults.
    """
    tz_by_ws: Dict[int, str] = {}
    for entry in base_hours.values():
        if not isinstance(entry, Mapping):
            continue
        ws_id = entry.get("working_schedule_id")
        tz_name = entry.get("timezone")
        if not isinstance(ws_id, bool) and isinstance(ws_id, int) and isinstance(tz_name, str) and tz_name:
            tz_by_ws.setdefault(ws_id, tz_name)

    calendars = extract_schedule_calendar(exchanges, tz_by_ws)
    merged: Dict[str, Any] = {}
    for asset, entry in base_hours.items():
        if not isinstance(entry, Mapping):
            merged[asset] = entry
            continue
        copied = dict(entry)
        ws_id = copied.get("working_schedule_id")
        cal = calendars.get(ws_id) if (not isinstance(ws_id, bool) and isinstance(ws_id, int)) else None
        if cal is None:
            merged[asset] = copied
            continue

        win_start = cal["window_start"]
        win_end = cal["window_end"]

        if cal["day_count"] >= 3 and _is_valid_hhmm(cal["open"]) and _is_valid_hhmm(cal["close"]) and cal["open"] < cal["close"]:
            copied["open"] = cal["open"]
            copied["close"] = cal["close"]

        static_holidays = copied.get("holidays")
        kept_holidays = [
            h for h in static_holidays
            if isinstance(h, str) and (h < win_start or h > win_end)
        ] if isinstance(static_holidays, (list, tuple, set, frozenset)) else []
        copied["holidays"] = sorted(set(kept_holidays) | set(cal["holidays"]))

        static_early = copied.get("early_closes")
        new_early: Dict[str, str] = {
            d: t for d, t in static_early.items()
            if isinstance(d, str) and isinstance(t, str) and (d < win_start or d > win_end)
        } if isinstance(static_early, Mapping) else {}
        new_early.update(cal["early_closes"])
        copied["early_closes"] = dict(sorted(new_early.items()))

        merged[asset] = copied
    return merged


def save_exchanges_cache(
    exchanges: List[Dict[str, Any]],
    cache_path: Optional[str] = None,
    fetched_at: Optional[datetime] = None,
) -> str:
    """Persist raw T212 ``/exchanges`` payload atomically with exclusive flock."""
    if not isinstance(exchanges, list):
        raise ValueError(f"exchanges payload must be a list, got {type(exchanges).__name__}")
    target_path = resolve_exchanges_cache_path(cache_path)
    parent = os.path.dirname(target_path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    ts = fetched_at if fetched_at is not None else datetime.now(dt.timezone.utc)
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=dt.timezone.utc)
    payload = {
        "fetched_at_utc": ts.astimezone(dt.timezone.utc).isoformat(),
        "exchanges": exchanges,
    }
    tmp_path = None
    try:
        target_dir = os.path.dirname(os.path.abspath(target_path)) or "."
        os.makedirs(target_dir, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=target_dir,
            prefix=os.path.basename(target_path) + ".",
            suffix=".tmp",
            delete=False,
        ) as f:
            tmp_path = f.name
            fcntl.flock(f.fileno(), fcntl.LOCK_EX)
            try:
                json.dump(payload, f)
                f.flush()
            finally:
                fcntl.flock(f.fileno(), fcntl.LOCK_UN)
        os.replace(tmp_path, target_path)
        tmp_path = None
        return target_path
    finally:
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def load_exchanges_cache(
    cache_path: Optional[str] = None,
    max_age_seconds: Optional[float] = None,
) -> Optional[List[Dict[str, Any]]]:
    """Load cached T212 ``/exchanges`` payload, returning ``None`` if absent, stale, or invalid."""
    target_path = resolve_exchanges_cache_path(cache_path)
    try:
        mtime = os.path.getmtime(target_path)
    except OSError:
        return None
    if max_age_seconds is not None and (time.time() - mtime) >= max_age_seconds:
        return None
    try:
        with open(target_path, "r", encoding="utf-8") as f:
            fcntl.flock(f.fileno(), fcntl.LOCK_SH)
            try:
                payload = json.load(f)
            finally:
                fcntl.flock(f.fileno(), fcntl.LOCK_UN)
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning("[utils] Failed to read exchanges cache %s: %s", target_path, exc)
        return None
    if not isinstance(payload, Mapping):
        logger.warning("[utils] Invalid exchanges cache root type in %s.", target_path)
        return None
    exchanges = payload.get("exchanges")
    if not isinstance(exchanges, list):
        logger.warning("[utils] Missing 'exchanges' list in cache %s.", target_path)
        return None
    return exchanges


def get_effective_market_hours(
    base_hours: Mapping[str, Any],
    cache_path: Optional[str] = None,
) -> Dict[str, Any]:
    """Return ``base_hours`` overlaid with cached T212 exchanges, memoized by file mtime.

    Never performs network I/O and falls back cleanly to ``base_hours`` when
    the cache file does not exist or cannot be parsed.
    """
    target_path = resolve_exchanges_cache_path(cache_path)
    try:
        mtime = os.path.getmtime(target_path)
    except OSError:
        return dict(base_hours)

    with _effective_hours_lock:
        cached = _effective_hours_memo.get(target_path)
        if cached is not None and cached[0] == mtime and cached[1] is base_hours:
            return cached[2]

    exchanges = load_exchanges_cache(target_path, max_age_seconds=None)
    if exchanges is None:
        return dict(base_hours)

    merged = merge_market_hours_with_exchanges(base_hours, exchanges)
    with _effective_hours_lock:
        _effective_hours_memo[target_path] = (mtime, base_hours, merged)
    return merged


def load_market_hours() -> Dict[str, Any]:
    path = os.path.join(os.path.dirname(__file__), "../../configs/market_hours.json")
    try:
        with open(path, 'r', encoding='utf-8') as f:
            return json.load(f)
    except (FileNotFoundError, PermissionError, json.JSONDecodeError):
        logger.exception("[utils] Error loading market hours from %s", path)
        return {}


def get_market_hours() -> Dict[str, Any]:
    global _market_hours_cache
    if _market_hours_cache is None:
        _market_hours_cache = load_market_hours()
    return _market_hours_cache


def lookup_market_hours_config(
    market_hours: Optional[Mapping[str, Any]],
    asset: str,
) -> Optional[Dict[str, Any]]:
    """Return the market-hours entry for ``asset`` using case-insensitive fallback."""
    if not market_hours or not isinstance(asset, str) or not asset:
        return None
    config = market_hours.get(asset)
    if config is not None:
        return config
    asset_lower = asset.lower()
    for key, value in market_hours.items():
        if str(key).lower() == asset_lower:
            return value
    return None


def _is_valid_hhmm(value: Any) -> bool:
    """Return True if ``value`` is a valid 24-hour ``HH:MM`` clock string."""
    if not isinstance(value, str) or len(value) != 5 or value[2] != ":":
        return False
    hh_str, mm_str = value[:2], value[3:]
    if not (hh_str.isdigit() and mm_str.isdigit()):
        return False
    return 0 <= int(hh_str) <= 23 and 0 <= int(mm_str) <= 59


def _parse_fixed_offset_minutes(tz_offset_str: Any) -> Optional[int]:
    """Parse a fixed offset string like ``'+01:00'`` or ``'-05:00'`` into minutes."""
    if not isinstance(tz_offset_str, str) or len(tz_offset_str) != 6 or tz_offset_str[3] != ":":
        return None
    sign_char = tz_offset_str[0]
    if sign_char not in ("+", "-"):
        return None
    hh_str, mm_str = tz_offset_str[1:3], tz_offset_str[4:6]
    if not (hh_str.isdigit() and mm_str.isdigit()):
        return None
    hours_offset = int(hh_str)
    mins_offset = int(mm_str)
    if hours_offset > 23 or mins_offset > 59:
        return None
    sign = 1 if sign_char == "+" else -1
    return sign * (hours_offset * 60 + mins_offset)


def _to_local_time(utc_now: datetime, config: Mapping[str, Any]) -> datetime:
    """Convert ``utc_now`` into the exchange's local wall-clock time (DST-aware)."""
    if utc_now.tzinfo is None:
        utc_now = utc_now.replace(tzinfo=dt.timezone.utc)
    else:
        utc_now = utc_now.astimezone(dt.timezone.utc)

    timezone_name = config.get("timezone")
    if isinstance(timezone_name, str) and timezone_name:
        try:
            return utc_now.astimezone(ZoneInfo(timezone_name))
        except (ZoneInfoNotFoundError, ValueError, KeyError):
            logger.warning("[utils] Unknown timezone '%s'; falling back to fixed offset.", timezone_name)

    offset_minutes = _parse_fixed_offset_minutes(config.get("tz_offset", "+00:00"))
    if offset_minutes is not None:
        return utc_now.astimezone(dt.timezone(dt.timedelta(minutes=offset_minutes)))
    return utc_now


def is_market_open(
    asset: str,
    market_hours: Optional[Dict[str, Any]] = None,
    current_time: Optional[datetime] = None,
) -> bool:
    """Check whether the exchange is open for ``asset`` at ``current_time``.

    Uses case-insensitive ticker lookup, DST-aware local timezone conversion,
    optional ``holidays`` (list of ``YYYY-MM-DD``) and ``early_closes``
    (mapping ``YYYY-MM-DD`` -> ``HH:MM``), and a half-open session window
    ``[open, close)``.
    """
    if market_hours is None:
        market_hours = get_market_hours()

    config = lookup_market_hours_config(market_hours, asset)
    if config is None:
        return False

    open_time = config.get("open")
    close_time = config.get("close")
    if not _is_valid_hhmm(open_time) or not _is_valid_hhmm(close_time):
        return False

    utc_now = current_time if current_time is not None else datetime.now(dt.timezone.utc)
    local_time = _to_local_time(utc_now, config)

    # Weekend check (Monday = 0, Sunday = 6)
    if local_time.weekday() >= 5:
        return False

    local_date_str = local_time.strftime("%Y-%m-%d")
    holidays = config.get("holidays")
    if isinstance(holidays, (list, tuple, set, frozenset)) and local_date_str in holidays:
        return False

    early_closes = config.get("early_closes")
    if isinstance(early_closes, Mapping) and local_date_str in early_closes:
        override_close = early_closes[local_date_str]
        if not _is_valid_hhmm(override_close):
            return False
        close_time = override_close

    if open_time >= close_time:
        return False

    current_time_str = local_time.strftime("%H:%M")
    return open_time <= current_time_str < close_time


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

