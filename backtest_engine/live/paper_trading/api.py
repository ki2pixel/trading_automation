import os
import json
import asyncio
import logging
import math
import collections
import threading
import secrets
import time
import hmac
import hashlib
import uuid
from datetime import date, datetime, time as dt_time, timezone, timedelta
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo
import asyncpg
from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import StreamingResponse, RedirectResponse, JSONResponse
from pydantic import BaseModel, ConfigDict, model_validator, Field
from typing import Any

from backtest_engine.live.paper_trading.reporting import (
    PERFORMANCE_MIN_SINCE,
    PERFORMANCE_REFERENCE_CAPITAL,
    PERFORMANCE_REFERENCE_SINCE,
    T212_FEE_RATE,
    Transaction,
    compute_kpis,
    compute_portfolio_performance,
    max_drawdown as compute_max_drawdown,
    pair_trades_fifo,
)

router = APIRouter(prefix="/api")


REDIS_CACHE_TIMEOUT = 0.5  # 500ms for cache get/set operations

def _is_production() -> bool:
    """Q3-FIX: Centralized production detection supporting both RENDER and ENVIRONMENT."""
    return (
        os.getenv("ENVIRONMENT", "").lower() == "production"
        or os.getenv("RENDER") is not None
    )

# Global thread-safe logs buffer with monotonic sequence counter (PT-09)
log_buffer = collections.deque(maxlen=1000)
log_lock = threading.Lock()
_log_seq_counter = 0
_log_seq_lock = threading.Lock()
_LOG_BOOT_ID = uuid.uuid4().hex
SSE_POLL_INTERVAL_SECONDS = 0.5
SSE_KEEPALIVE_INTERVAL_SECONDS = 15.0
_sse_connections_lock = threading.Lock()
_sse_active_connections = 0
DEFAULT_SSE_MAX_CONNECTIONS = 5

HEARTBEAT_DEFAULT_INGEST_INTERVAL_SECONDS = 60
HEARTBEAT_FRESH_MULTIPLIER = 1.5
HEARTBEAT_STALE_MULTIPLIER = 3.0

def _sse_max_connections() -> int:
    raw = os.getenv("SSE_MAX_CONNECTIONS", str(DEFAULT_SSE_MAX_CONNECTIONS))
    try:
        value = int(raw)
    except ValueError:
        return DEFAULT_SSE_MAX_CONNECTIONS
    return max(1, value)

def _try_acquire_sse_slot() -> bool:
    global _sse_active_connections
    with _sse_connections_lock:
        if _sse_active_connections >= _sse_max_connections():
            return False
        _sse_active_connections += 1
        return True

def _release_sse_slot() -> None:
    global _sse_active_connections
    with _sse_connections_lock:
        if _sse_active_connections > 0:
            _sse_active_connections -= 1

def _heartbeat_thresholds() -> tuple[float, float]:
    raw = os.getenv("T212_POLLING_INTERVAL", str(HEARTBEAT_DEFAULT_INGEST_INTERVAL_SECONDS))
    try:
        interval = float(raw)
    except ValueError:
        interval = float(HEARTBEAT_DEFAULT_INGEST_INTERVAL_SECONDS)
    if not math.isfinite(interval) or interval <= 0:
        interval = float(HEARTBEAT_DEFAULT_INGEST_INTERVAL_SECONDS)
    return interval * HEARTBEAT_FRESH_MULTIPLIER, interval * HEARTBEAT_STALE_MULTIPLIER

class _SseStreamingResponse(StreamingResponse):
    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            _release_sse_slot()

class DequeLogHandler(logging.Handler):
    def emit(self, record):
        global _log_seq_counter
        with _log_seq_lock:
            _log_seq_counter += 1
            seq = _log_seq_counter
        entry = {
            "seq": seq,
            "boot_id": _LOG_BOOT_ID,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "level": record.levelname,
            "message": record.getMessage()
        }
        with log_lock:
            log_buffer.append(entry)

# Setup Logger
logger = logging.getLogger("papertrader")
logger.setLevel(logging.INFO)
deque_handler = DequeLogHandler()
logger.addHandler(deque_handler)


async def _get_pool():
    """Get the asyncpg pool. Raises a safe, retryable HTTPException if unavailable."""
    from backtest_engine.live.connection import get_async_pool
    try:
        return await get_async_pool()
    except RuntimeError:
        logger.warning("[API] Async database pool unavailable.")
        raise HTTPException(
            status_code=503,
            detail="Database temporarily unavailable. Please retry.",
            headers={"Retry-After": "5", "Cache-Control": "no-store"},
        )


MAX_INDICATOR_NUMBER = 1e12
MAX_INDICATOR_STRING_LENGTH = 256


class IndicatorParamsModel(BaseModel):
    """
    Validated indicator parameters for paper trading strategy configs.

    Common engine keys are typed explicitly. Strategy-specific keys
    from overrides_from_mapping_function are allowed via extra='allow'
    but all values must be finite primitive types (no nested dicts/lists).
    """
    model_config = ConfigDict(extra='allow', allow_inf_nan=False)

    # Precision & currency keys (used directly by engine.py)
    quantity_precision: int | None = Field(default=None, ge=0, le=12)
    account_currency: str | None = Field(default=None, max_length=16)
    asset_currency: str | None = Field(default=None, max_length=16)
    point_value: float | None = Field(default=None, gt=0, le=MAX_INDICATOR_NUMBER)

    # Bracket exit keys
    use_net_bracket_exits: bool | None = None
    enable_stop_loss: bool | None = None
    enable_take_profit: bool | None = None
    take_profit_pct: float | None = Field(default=None, ge=0, le=1000)
    stop_loss_pct: float | None = Field(default=None, ge=0, le=1000)
    take_profit_net_percent: float | None = Field(default=None, ge=0, le=1000)
    stop_loss_net_percent: float | None = Field(default=None, ge=0, le=1000)

    # Trailing stop keys
    enable_trailing_stop: bool | None = None
    trail_profit_pct: float | None = Field(default=None, ge=0, le=1000)
    trail_loss_pct: float | None = Field(default=None, ge=0, le=1000)

    # Safety stop keys
    use_safety_stop: bool | None = None
    safety_stop_applies_to: str | None = Field(default=None, max_length=64)
    safety_stop_mode: str | None = Field(default=None, max_length=64)
    safety_max_net_loss_mode: str | None = Field(default=None, max_length=64)
    safety_max_net_loss_cash: float | None = Field(default=None, ge=0, le=MAX_INDICATOR_NUMBER)
    safety_max_net_loss_percent: float | None = Field(default=None, ge=0, le=1000)
    safety_max_bars_in_trade: int | None = Field(default=None, ge=0, le=100000)

    # Execution guard keys (EX-07)
    max_entry_price_buffer_pct: float | None = Field(default=None, ge=0, le=100)   # default 0.30
    min_holding_bars: int | None = Field(default=None, ge=0, le=100000)            # default 3; 0 = MHP disabled
    atr_gate_enabled: bool | None = None                                           # default True
    atr_gate_length: int | None = Field(default=None, ge=1, le=10000)              # default 14
    atr_gate_lookback: int | None = Field(default=None, ge=1, le=100000)           # default 100
    atr_gate_percentile: float | None = Field(default=None, gt=0, lt=100)          # default 25.0
    atr_gate_min_bars: int | None = Field(default=None, ge=1, le=100000)           # default 20

    @model_validator(mode='before')
    @classmethod
    def validate_primitive_types(cls, data: Any) -> Any:
        """Reject nested, oversized or non-finite values in any input field."""
        if isinstance(data, dict):
            for k, v in data.items():
                if isinstance(v, (dict, list)):
                    raise ValueError(
                        f"Nested structures are not allowed in indicator_params (key: {k}), got {type(v).__name__}"
                    )
                if isinstance(v, bool) or v is None:
                    continue
                if isinstance(v, (int, float)):
                    if abs(v) > MAX_INDICATOR_NUMBER or not math.isfinite(v):
                        raise ValueError(
                            f"Indicator parameter {k} must be a finite bounded number"
                        )
                elif isinstance(v, str):
                    if len(v) > MAX_INDICATOR_STRING_LENGTH:
                        raise ValueError(
                            f"Indicator parameter {k} exceeds {MAX_INDICATOR_STRING_LENGTH} characters"
                        )
        return data


class ConfigUpdate(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)

    initial_capital: float = Field(gt=0, le=MAX_INDICATOR_NUMBER)
    initial_capital_bucket: float = Field(gt=0, le=MAX_INDICATOR_NUMBER)
    max_capital_bucket: float = Field(gt=0, le=MAX_INDICATOR_NUMBER)
    max_entry_price: float = Field(gt=0, le=MAX_INDICATOR_NUMBER)
    is_active: bool
    indicator_params: IndicatorParamsModel | None = None

    @model_validator(mode='after')
    def validate_bucket_ordering(self):
        if self.initial_capital_bucket > self.max_capital_bucket:
            raise ValueError("initial_capital_bucket must not exceed max_capital_bucket")
        return self


class ConfigToggle(BaseModel):
    is_active: bool


MARKET_HOURS_PATH = os.path.join(
    os.path.dirname(__file__), "../../../configs/market_hours.json"
)

def load_market_hours():
    try:
        with open(MARKET_HOURS_PATH, 'r') as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError, PermissionError) as e:
        logger.exception("[API] Error loading market hours")
        return {}

_market_hours = load_market_hours()

from backtest_engine.live.utils import (
    get_effective_market_hours as _utils_get_effective_market_hours,
    is_market_open as _utils_is_market_open,
)

def is_market_open(asset: str) -> bool:
    return _utils_is_market_open(asset, _utils_get_effective_market_hours(_market_hours))


# ─── Async API Endpoints (asyncpg) ───────────────────────────────────────────

@router.get("/portfolio")
async def get_portfolio():
    pool = await _get_pool()
    try:
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT source, paper_cash_balance, allocated_balance, total_nav, last_updated "
                "FROM paper_portfolio_balance"
            )
            portfolio = {}
            for r in rows:
                source = r["source"]
                portfolio[source] = {
                    "cash_balance": float(r["paper_cash_balance"]),
                    "allocated_balance": float(r["allocated_balance"]),
                    "total_nav": float(r["total_nav"]),
                    "last_updated": r["last_updated"].replace(tzinfo=timezone.utc).isoformat() if r["last_updated"] else None,
                }
            if "trading212" not in portfolio:
                portfolio["trading212"] = {"cash_balance": 0.0, "allocated_balance": 0.0, "total_nav": 0.0, "last_updated": None}
            return portfolio
    except HTTPException:
        raise
    except asyncpg.PostgresError as e:
        logger.exception("[API] Database error fetching portfolio")
        raise


_PARIS_TZ = ZoneInfo("Europe/Paris")


def _parse_performance_since(since: date | None) -> datetime:
    """Valide la date de référence (>= 2026-07-26, <= aujourd'hui, heure de Paris)."""
    if since is None:
        return PERFORMANCE_REFERENCE_SINCE
    candidate = datetime.combine(since, dt_time.min, tzinfo=_PARIS_TZ)
    min_since = PERFORMANCE_MIN_SINCE.astimezone(_PARIS_TZ)
    if candidate < min_since:
        raise HTTPException(
            status_code=400,
            detail=f"since must be on or after {min_since.date().isoformat()}",
        )
    if since > datetime.now(_PARIS_TZ).date():
        raise HTTPException(status_code=400, detail="since must not be in the future")
    return candidate


@router.get("/portfolio/performance")
async def get_portfolio_performance(since: date | None = None):
    """Performance stratégie paper : réalisé FIFO + latent, base 2 400 € figée."""
    reference_since = _parse_performance_since(since)
    pool = await _get_pool()
    try:
        async with pool.acquire() as conn:
            tx_rows = await conn.fetch(
                "SELECT timestamp, asset, strategy_name, action, qty, price, total_value "
                "FROM paper_transactions "
                "WHERE timestamp >= $1 "
                "ORDER BY timestamp ASC, id ASC",
                PERFORMANCE_MIN_SINCE,
            )
            open_row = await conn.fetchrow(
                "SELECT COALESCE(SUM(pnl), 0) AS open_pnl FROM paper_positions"
            )

        transactions = [
            Transaction(
                timestamp=r["timestamp"],
                asset=r["asset"],
                strategy_name=r["strategy_name"],
                action=r["action"],
                qty=Decimal(str(r["qty"])),
                price=Decimal(str(r["price"])),
                total_value=Decimal(str(r["total_value"])),
            )
            for r in tx_rows
        ]
        raw_open_pnl = open_row["open_pnl"] if open_row is not None else 0
        open_pnl = Decimal(str(raw_open_pnl if raw_open_pnl is not None else 0))
        performance = await asyncio.to_thread(
            compute_portfolio_performance,
            transactions,
            open_pnl,
            reference_capital=PERFORMANCE_REFERENCE_CAPITAL,
            reference_since=reference_since,
            fee_rate=T212_FEE_RATE,
        )
        return {
            "reference_since": performance.reference_since.isoformat(),
            "reference_capital": float(performance.reference_capital),
            "realized_pnl": float(performance.realized_pnl),
            "open_pnl": float(performance.open_pnl),
            "total_pnl": float(performance.total_pnl),
            "performance_pct": float(performance.performance_pct),
            "closed_trades_count": performance.closed_trades_count,
            "orphan_sells_count": performance.orphan_sells_count,
        }
    except HTTPException:
        raise
    except asyncpg.PostgresError:
        logger.exception("[API] Database error fetching portfolio performance")
        raise


@router.get("/positions")
async def get_positions():
    pool = await _get_pool()
    try:
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT id, asset, strategy_name, qty, entry_price, current_price, pnl, updated_at "
                "FROM paper_positions"
            )
            return [
                {
                    "id": r["id"], "asset": r["asset"], "strategy_name": r["strategy_name"],
                    "qty": float(r["qty"]), "entry_price": float(r["entry_price"]),
                    "current_price": float(r["current_price"]), "pnl": float(r["pnl"]),
                    "updated_at": r["updated_at"].replace(tzinfo=timezone.utc).isoformat() if r["updated_at"] else None,
                } for r in rows
            ]
    except HTTPException:
        raise
    except asyncpg.PostgresError as e:
        logger.exception("[API] Database error fetching positions")
        raise


@router.get("/transactions")
async def get_transactions(limit: int = 50, offset: int = 0, cursor_timestamp: str | None = None, cursor_id: int | None = None, asset: str | None = None):
    pool = await _get_pool()
    try:
        limit = min(max(1, limit), 10000)
        offset = max(0, offset)
        cursor_dt = None
        if cursor_timestamp and cursor_id is not None:
            try:
                dt_str = cursor_timestamp
                if dt_str.endswith("Z"):
                    dt_str = dt_str[:-1] + "+00:00"
                cursor_dt = datetime.fromisoformat(dt_str)
            except ValueError:
                raise HTTPException(status_code=400, detail="Invalid cursor_timestamp format")

        async with pool.acquire() as conn:
            if cursor_dt is not None and cursor_id is not None:
                if asset:
                    rows = await conn.fetch(
                        "SELECT id, timestamp, asset, strategy_name, action, qty, price, total_value, exit_reason "
                        "FROM paper_transactions WHERE (timestamp, id) < ($1, $2) AND LOWER(asset) = LOWER($3) ORDER BY timestamp DESC, id DESC LIMIT $4",
                        cursor_dt, cursor_id, asset, limit
                    )
                else:
                    rows = await conn.fetch(
                        "SELECT id, timestamp, asset, strategy_name, action, qty, price, total_value, exit_reason "
                        "FROM paper_transactions WHERE (timestamp, id) < ($1, $2) ORDER BY timestamp DESC, id DESC LIMIT $3",
                        cursor_dt, cursor_id, limit
                    )
            else:
                if asset:
                    rows = await conn.fetch(
                        "SELECT id, timestamp, asset, strategy_name, action, qty, price, total_value, exit_reason "
                        "FROM paper_transactions WHERE LOWER(asset) = LOWER($1) ORDER BY timestamp DESC, id DESC LIMIT $2 OFFSET $3",
                        asset, limit, offset
                    )
                else:
                    rows = await conn.fetch(
                        "SELECT id, timestamp, asset, strategy_name, action, qty, price, total_value, exit_reason "
                        "FROM paper_transactions ORDER BY timestamp DESC, id DESC LIMIT $1 OFFSET $2",
                        limit, offset
                    )
            return [
                {
                    "id": r["id"],
                    "timestamp": r["timestamp"].replace(tzinfo=timezone.utc).isoformat() if r["timestamp"] else None,
                    "asset": r["asset"], "strategy_name": r["strategy_name"],
                    "action": r["action"], "qty": float(r["qty"]),
                    "price": float(r["price"]), "total_value": float(r["total_value"]),
                    "exit_reason": r["exit_reason"],
                } for r in rows
            ]
    except HTTPException:
        raise
    except asyncpg.PostgresError as e:
        logger.exception("[API] Database error fetching transactions")
        raise


@router.get("/evaluations")
async def get_evaluations(limit: int = 100, offset: int = 0, status: str | None = None, asset: str | None = None,
                          cursor_timestamp: str | None = None, cursor_id: int | None = None):
    pool = await _get_pool()
    try:
        limit = min(max(1, limit), 10000)
        offset = max(0, offset)
        cursor_dt = None
        if cursor_timestamp and cursor_id is not None:
            try:
                dt_str = cursor_timestamp
                if dt_str.endswith("Z"):
                    dt_str = dt_str[:-1] + "+00:00"
                cursor_dt = datetime.fromisoformat(dt_str)
            except ValueError:
                raise HTTPException(status_code=400, detail="Invalid cursor_timestamp format")

        query = (
            "SELECT id, timestamp, strategy_name, asset, timeframe, price, "
            "signal_type, signal_triggered, status, fail_reason, details "
            "FROM paper_evaluations"
        )
        conditions = []
        params = []
        param_idx = 1

        # Composite cursor takes precedence over offset
        if cursor_dt is not None and cursor_id is not None:
            conditions.append(f"(timestamp, id) < (${param_idx}, ${param_idx + 1})")
            params.extend([cursor_dt, cursor_id])
            param_idx += 2

        if status:
            conditions.append(f"status = ${param_idx}")
            params.append(status)
            param_idx += 1
        if asset:
            conditions.append(f"LOWER(asset) = LOWER(${param_idx})")
            params.append(asset)
            param_idx += 1

        if conditions:
            query += " WHERE " + " AND ".join(conditions)

        if cursor_dt is not None and cursor_id is not None:
            query += f" ORDER BY timestamp DESC, id DESC LIMIT ${param_idx}"
            params.append(limit)
        else:
            query += f" ORDER BY timestamp DESC LIMIT ${param_idx} OFFSET ${param_idx + 1}"
            params.append(limit)
            params.append(offset)

        async with pool.acquire() as conn:
            rows = await conn.fetch(query, *params)
            return [
                {
                    "id": r["id"],
                    "timestamp": r["timestamp"].replace(tzinfo=timezone.utc).isoformat() if r["timestamp"] else None,
                    "strategy_name": r["strategy_name"],
                    "asset": r["asset"],
                    "timeframe": r["timeframe"],
                    "price": float(r["price"]) if r["price"] is not None else None,
                    "signal_type": r["signal_type"],
                    "signal_triggered": r["signal_triggered"],
                    "status": r["status"],
                    "fail_reason": r["fail_reason"],
                    "details": json.loads(r["details"]) if isinstance(r["details"], str) else (r["details"] if r["details"] else {}),
                } for r in rows
            ]
    except HTTPException:
        raise
    except asyncpg.PostgresError as e:
        logger.exception("[API] Database error fetching evaluations")
        raise


@router.get("/configs")
async def get_configs():
    pool = await _get_pool()
    try:
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT id, strategy_name, asset, timeframe, kelly_weight, "
                "initial_capital, initial_capital_bucket, max_capital_bucket, "
                "max_entry_price, is_active, indicator_params, run_status, last_error, warmup_progress "
                "FROM paper_strategy_configs ORDER BY id ASC"
            )
            result = []
            for r in rows:
                indicator_params = r["indicator_params"]
                # asyncpg returns JSONB as Python dict/list directly
                if isinstance(indicator_params, str):
                    indicator_params = json.loads(indicator_params)
                elif indicator_params is None:
                    indicator_params = {}

                result.append({
                    "id": r["id"], "strategy_name": r["strategy_name"],
                    "asset": r["asset"], "timeframe": r["timeframe"],
                    "kelly_weight": float(r["kelly_weight"]),
                    "initial_capital": float(r["initial_capital"]),
                    "initial_capital_bucket": float(r["initial_capital_bucket"]),
                    "max_capital_bucket": float(r["max_capital_bucket"]),
                    "max_entry_price": float(r["max_entry_price"]),
                    "is_active": r["is_active"],
                    "indicator_params": indicator_params,
                    "status": "inactive" if not r["is_active"] else (r["run_status"] if r["run_status"] else "active"),
                    "last_error": r["last_error"],
                    "warmup_progress": json.loads(r["warmup_progress"]) if isinstance(r["warmup_progress"], str) else r["warmup_progress"],
                    "market_open": is_market_open(r["asset"]),
                })
            return result
    except HTTPException:
        raise
    except asyncpg.PostgresError as e:
        logger.exception("[API] Database error fetching configs")
        raise


@router.put("/configs/{config_id}")
async def update_config(config_id: int, payload: ConfigUpdate):
    pool = await _get_pool()
    try:
        run_status = "active" if payload.is_active else "inactive"
        asset_to_invalidate = None
        async with pool.acquire() as conn:
            async with conn.transaction():
                config_row = await conn.fetchrow(
                    "SELECT LOWER(asset) AS asset, indicator_params "
                    "FROM paper_strategy_configs WHERE id = $1 FOR UPDATE",
                    config_id,
                )
                if config_row is None:
                    raise HTTPException(status_code=404, detail="Config not found")
                asset_to_invalidate = str(config_row["asset"]).lower()
                if payload.indicator_params is not None:
                    stored_params = config_row["indicator_params"]
                    if isinstance(stored_params, str):
                        stored_params = json.loads(stored_params)
                    merged_params = dict(stored_params or {})
                    incoming = payload.indicator_params.model_dump(exclude_unset=True)
                    for key, value in incoming.items():
                        if value is None:
                            merged_params.pop(key, None)
                        else:
                            merged_params[key] = value
                    params_json = json.dumps(merged_params)
                    result = await conn.execute(
                        "UPDATE paper_strategy_configs "
                        "SET initial_capital = $1, initial_capital_bucket = $2, "
                        "    max_capital_bucket = $3, max_entry_price = $4, is_active = $5, "
                        "    indicator_params = $6, run_status = $7, last_error = NULL "
                        "WHERE id = $8",
                        payload.initial_capital, payload.initial_capital_bucket,
                        payload.max_capital_bucket, payload.max_entry_price, payload.is_active,
                        params_json, run_status, config_id,
                    )
                else:
                    result = await conn.execute(
                        "UPDATE paper_strategy_configs "
                        "SET initial_capital = $1, initial_capital_bucket = $2, "
                        "    max_capital_bucket = $3, max_entry_price = $4, is_active = $5, "
                        "    run_status = $6, last_error = NULL "
                        "WHERE id = $7",
                        payload.initial_capital, payload.initial_capital_bucket,
                        payload.max_capital_bucket, payload.max_entry_price, payload.is_active,
                        run_status, config_id,
                    )
                if result == "UPDATE 0":
                    raise HTTPException(status_code=404, detail="Config not found")
        if asset_to_invalidate:
            try:
                from backtest_engine.live.connection import get_async_redis_client
                redis_client = get_async_redis_client()
                if redis_client:
                    await asyncio.wait_for(
                        redis_client.delete(f"perf_metrics:{asset_to_invalidate}"),
                        timeout=REDIS_CACHE_TIMEOUT,
                    )
            except Exception as exc:
                logger.debug("[API] /configs: metrics cache invalidation failed: %s", exc)
        return {"status": "success", "message": "Configuration updated"}
    except HTTPException:
        raise
    except asyncpg.PostgresError as e:
        logger.exception("[API] Database error updating config")
        raise


@router.get("/candles")
async def get_candles(ticker: str, limit: int = 1000):
    from backtest_engine.live.connection import get_async_redis_client
    redis_client = None
    try:
        redis_client = get_async_redis_client()
    except Exception as e:
        logger.warning("[API] /candles: Redis client init failed: %s", e)

    limit = min(max(1, limit), 10000)
    cache_key = f"candles:{ticker.lower()}:{limit}"

    if redis_client:
        try:
            cached = await asyncio.wait_for(redis_client.get(cache_key), timeout=REDIS_CACHE_TIMEOUT)
            if cached:
                return json.loads(cached)
        except Exception as e:
            logger.debug("[API] /candles: Redis cache read failed: %s", e)

    pool = await _get_pool()
    try:
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT timestamp_minute, open, high, low, close "
                "FROM live_candles_1m "
                "WHERE ticker = LOWER($1) "
                "ORDER BY timestamp_minute DESC "
                "LIMIT $2",
                ticker, limit,
            )
            result = [
                {
                    "time": int(r["timestamp_minute"].replace(tzinfo=timezone.utc).timestamp()),
                    "open": float(r["open"]),
                    "high": float(r["high"]),
                    "low": float(r["low"]),
                    "close": float(r["close"]),
                } for r in reversed(rows)
            ]

            if redis_client and result:
                try:
                    await asyncio.wait_for(redis_client.setex(cache_key, 20, json.dumps(result)), timeout=REDIS_CACHE_TIMEOUT)
                except Exception as e:
                    logger.debug("[API] /candles: Redis cache write failed: %s", e)
                    
            return result
    except HTTPException:
        raise
    except asyncpg.PostgresError as e:
        logger.exception("[API] Database error fetching candles")
        raise


@router.get("/status/heartbeat")
async def get_heartbeat():
    pool = await _get_pool()
    try:
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT source, MAX(updated_at) AS max_updated "
                "FROM live_prices GROUP BY source"
            )
            now = datetime.now(timezone.utc)
            fresh_threshold, stale_threshold = _heartbeat_thresholds()
            status_map = {}
            last_price = None

            for r in rows:
                source = r["source"]
                max_updated = r["max_updated"]
                if not max_updated:
                    status_map[source] = {"status": "offline", "last_update": None, "seconds_ago": None}
                    continue
                
                if not last_price or max_updated > last_price:
                    last_price = max_updated

                if max_updated.tzinfo is None:
                    max_updated = max_updated.replace(tzinfo=timezone.utc)
                else:
                    max_updated = max_updated.astimezone(timezone.utc)
                seconds_ago = (now - max_updated).total_seconds()

                if seconds_ago < fresh_threshold:
                    feed_status = "fresh"
                elif seconds_ago < stale_threshold:
                    feed_status = "stale"
                else:
                    feed_status = "offline"

                status_map[source] = {
                    "status": feed_status,
                    "last_update": max_updated.isoformat(),
                    "seconds_ago": seconds_ago,
                }
            if 'trading212' not in status_map:
                status_map['trading212'] = {"status": "offline", "last_update": None, "seconds_ago": None}

            # Fetch max timestamp from paper_transactions and paper_evaluations
            tx_row = await conn.fetchrow("SELECT MAX(timestamp) FROM paper_transactions")
            eval_row = await conn.fetchrow("SELECT MAX(timestamp) FROM paper_evaluations")
            
            last_tx = tx_row[0] if tx_row else None
            last_eval = eval_row[0] if eval_row else None
            
            # Format outputs
            last_tx_str = last_tx.replace(tzinfo=timezone.utc).isoformat() if last_tx else None
            last_eval_str = last_eval.replace(tzinfo=timezone.utc).isoformat() if last_eval else None
            
            if last_price:
                if last_price.tzinfo is None:
                    last_price = last_price.replace(tzinfo=timezone.utc)
                else:
                    last_price = last_price.astimezone(timezone.utc)
                last_price_str = last_price.isoformat()
            else:
                last_price_str = None
                
            status_map["last_transaction_time"] = last_tx_str
            status_map["last_evaluation_time"] = last_eval_str
            status_map["last_price_time"] = last_price_str

            return status_map
    except HTTPException:
        raise
    except asyncpg.PostgresError as e:
        logger.exception("[API] Database error fetching heartbeat")
        raise
@router.get("/status/kill-switch")
async def get_kill_switch_state():
    from backtest_engine.live.kill_switch import get_kill_switch_status_async

    status = await get_kill_switch_status_async()
    return status.as_dict()


@router.post("/control/panic")
async def panic_close_all(request: Request):
    from backtest_engine.live.kill_switch import KillSwitchStateError, suspend_trading
    from backtest_engine.live.paper_trading.runtime import get_runtime_engine

    try:
        kill_switch_status = await suspend_trading(
            "Dashboard panic liquidation",
            "dashboard",
        )
    except KillSwitchStateError as exc:
        logger.exception("[API] Failed to synchronize panic suspension")
        raise HTTPException(
            status_code=503,
            detail="Unable to synchronize the Kill Switch state. Trading remains suspended.",
        ) from exc

    routing_enabled = os.getenv("T212_PAPER_ROUTING_ENABLED", "false").lower() == "true"

    async def _invalidate_metrics(assets: list[str]) -> None:
        keys = sorted({f"perf_metrics:{asset.lower()}" for asset in assets if asset})
        if not keys:
            return
        try:
            from backtest_engine.live.connection import get_async_redis_client
            redis_client = get_async_redis_client()
            if redis_client:
                await asyncio.wait_for(redis_client.delete(*keys), timeout=1.0)
        except Exception as exc:
            logger.debug("[API] /panic: batch cache invalidation failed: %s", exc)

    if routing_enabled:
        engine = get_runtime_engine()
        client = getattr(engine, "t212_client", None) if engine is not None else None
        if client is None:
            raise HTTPException(
                status_code=503,
                detail="Trading remains suspended: routed panic liquidation requires an initialized Trading 212 client.",
            )
        resolver = getattr(getattr(engine, "executor", None), "t212_resolver", None)
        if resolver is None:
            raise HTTPException(
                status_code=503,
                detail="Trading remains suspended: Trading 212 ticker resolver is unavailable.",
            )
        from backtest_engine.live.paper_trading.order_execution import execute_panic_liquidation
        cycle_lock = getattr(engine, "_cycle_lock", None)

        def _run_panic():
            if cycle_lock is not None:
                if not cycle_lock.acquire(timeout=30.0):
                    return {
                        "status": "failure",
                        "stage": "cycle_lock",
                        "error": "Evaluation cycle still active; panic liquidation not started",
                        "closed_positions_count": 0,
                        "closed_assets": [],
                        "failed_positions": [],
                    }
                try:
                    return execute_panic_liquidation(client, resolver)
                finally:
                    cycle_lock.release()
            return execute_panic_liquidation(client, resolver)

        result = await asyncio.to_thread(_run_panic)
        await _invalidate_metrics(result.get("closed_assets", []))
        result["kill_switch"] = kill_switch_status.as_dict()
        if result.get("status") != "success":
            return JSONResponse(status_code=502, content={"detail": "Panic liquidation incomplete", **result})
        return result

    # Paper-only mode: close paper positions atomically (no real broker orders expected).
    pool = await _get_pool()
    try:
        async with pool.acquire() as conn:
            async with conn.transaction():
                await conn.execute("SET LOCAL lock_timeout = '5000'")
                await conn.execute("SELECT 1 FROM paper_portfolio_balance WHERE source = 'trading212' FOR UPDATE")

                positions = await conn.fetch(
                    "SELECT id, asset, strategy_name, timeframe, qty, entry_price, current_price "
                    "FROM paper_positions FOR UPDATE"
                )
                if not positions:
                    return {"status": "success", "closed_positions_count": 0, "kill_switch": kill_switch_status.as_dict()}

                assets_lower = [pos["asset"].lower() for pos in positions]
                price_rows = await conn.fetch(
                    "SELECT ticker, price, updated_at FROM live_prices WHERE LOWER(ticker) = ANY($1::text[])",
                    assets_lower,
                )
                now = datetime.now(timezone.utc)
                price_map: dict[str, Decimal] = {}
                for r in price_rows:
                    if r["price"] is None:
                        continue
                    updated_at = r["updated_at"]
                    if updated_at is None:
                        continue
                    if updated_at.tzinfo is None:
                        updated_at = updated_at.replace(tzinfo=timezone.utc)
                    if now - updated_at > timedelta(minutes=3):
                        continue
                    price_map[r["ticker"].lower()] = Decimal(str(r["price"]))

                stale_assets = sorted({pos["asset"] for pos in positions if pos["asset"].lower() not in price_map})
                if stale_assets:
                    raise HTTPException(
                        status_code=409,
                        detail="Fresh live price required before panic close for: " + ", ".join(stale_assets),
                    )

                closed_count = 0
                closed_assets: list[str] = []
                for pos in positions:
                    pos_id = pos["id"]
                    asset = pos["asset"]
                    strategy_name = pos["strategy_name"]
                    timeframe = pos["timeframe"]
                    qty = Decimal(str(pos["qty"]))
                    entry_price = Decimal(str(pos["entry_price"]))
                    live_price = price_map[asset.lower()]

                    actual_revenue = qty * live_price
                    total_entry_cost = qty * entry_price
                    pnl = actual_revenue - total_entry_cost

                    deleted_pos = await conn.fetchrow(
                        "DELETE FROM paper_positions WHERE id = $1 RETURNING id",
                        pos_id
                    )
                    if not deleted_pos:
                        logger.warning("[PaperTrader] Position %s already closed/deleted by concurrent task. Skipping balance credit.", pos_id)
                        continue

                    await conn.execute(
                        "UPDATE paper_portfolio_balance "
                        "SET paper_cash_balance = paper_cash_balance + $1, "
                        "    allocated_balance = GREATEST(0, allocated_balance - $2), "
                        "    last_updated = CURRENT_TIMESTAMP "
                        "WHERE source = $3",
                        actual_revenue, qty * entry_price, 'trading212',
                    )

                    await conn.execute(
                        "INSERT INTO paper_transactions (asset, strategy_name, action, qty, price, total_value, exit_reason, timestamp) "
                        "VALUES ($1, $2, 'SELL', $3, $4, $5, 'PANIC_CLOSE', CURRENT_TIMESTAMP)",
                        asset, strategy_name, qty, live_price, actual_revenue,
                    )

                    details_json = json.dumps({
                        "qty": float(qty),
                        "entry_price": float(entry_price),
                        "revenue": float(actual_revenue),
                        "pnl": float(pnl),
                        "exit_reason": "PANIC_CLOSE",
                    })
                    await conn.execute(
                        "INSERT INTO paper_evaluations "
                        "(strategy_name, asset, timeframe, price, signal_type, signal_triggered, status, fail_reason, details, timestamp) "
                        "VALUES ($1, $2, $3, $4, 'EXIT', TRUE, 'EXECUTED', 'PANIC CLOSE ALL', $5::jsonb, CURRENT_TIMESTAMP)",
                        strategy_name, asset, timeframe, live_price, details_json,
                    )

                    logger.warning("[PaperTrader] PANIC CLOSE: Sold %s units of %s @ %s € (PnL: %s €)", qty, asset, live_price, pnl)
                    closed_count += 1
                    closed_assets.append(asset)

                await conn.execute(
                    "UPDATE paper_portfolio_balance SET total_nav = paper_cash_balance, "
                    "last_updated = CURRENT_TIMESTAMP WHERE source = 'trading212'"
                )

        await _invalidate_metrics(closed_assets)
        return {
            "status": "success",
            "closed_positions_count": closed_count,
            "kill_switch": kill_switch_status.as_dict(),
        }
    except HTTPException:
        raise
    except asyncpg.PostgresError:
        logger.exception("[API] Database error executing panic close all")
        raise


@router.put("/configs/{config_id}/toggle")
async def toggle_config(config_id: int, payload: ConfigToggle):
    pool = await _get_pool()
    try:
        run_status = "active" if payload.is_active else "inactive"
        async with pool.acquire() as conn:
            result = await conn.execute(
                "UPDATE paper_strategy_configs "
                "SET is_active = $1, run_status = $2, last_error = NULL "
                "WHERE id = $3",
                payload.is_active, run_status, config_id,
            )
            if result == "UPDATE 0":
                raise HTTPException(status_code=404, detail="Config not found")
            return {"status": "success", "message": f"Config active status set to {payload.is_active}"}
    except HTTPException:
        raise
    except asyncpg.PostgresError as e:
        logger.exception("[API] Database error toggling config")
        raise


@router.get("/logs/stream")
async def stream_logs(request: Request):
    if not _try_acquire_sse_slot():
        raise HTTPException(
            status_code=429,
            detail="Too many concurrent log streams",
            headers={"Retry-After": "5"},
        )

    async def log_generator():
        # Send up to the last 100 logs from buffer for immediate context on connect
        last_sent_seq = 0
        with log_lock:
            buffered_logs = list(log_buffer)[-100:]
            if buffered_logs:
                last_sent_seq = buffered_logs[-1]["seq"]
            
        for log in buffered_logs:
            yield f"data: {json.dumps(log)}\n\n"

        loop = asyncio.get_running_loop()
        last_keepalive_at = loop.time()
        while True:
            if await request.is_disconnected():
                logger.info("[API] Client disconnected from log stream. Stopping generator.")
                break
            await asyncio.sleep(SSE_POLL_INTERVAL_SECONDS)
            new_logs = []
            with log_lock:
                # PT-09: Use monotonic seq counter instead of index-based tracking.
                # Index-based tracking breaks once deque(maxlen=1000) wraps around.
                for entry in log_buffer:
                    if entry["seq"] > last_sent_seq:
                        new_logs.append(entry)
                        last_sent_seq = entry["seq"]
            if new_logs:
                for log in new_logs:
                    yield f"data: {json.dumps(log)}\n\n"
                last_keepalive_at = loop.time()
            elif loop.time() - last_keepalive_at >= SSE_KEEPALIVE_INTERVAL_SECONDS:
                yield ": keepalive\n\n"
                last_keepalive_at = loop.time()

    try:
        return _SseStreamingResponse(
            log_generator(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache, no-store",
                "X-Accel-Buffering": "no",
            },
        )
    except Exception:
        _release_sse_slot()
        raise


@router.get("/performance/metrics")
async def get_performance_metrics(ticker: str):
    from backtest_engine.live.connection import get_async_redis_client
    redis_client = None
    try:
        redis_client = get_async_redis_client()
    except Exception as e:
        logger.warning("[API] /performance/metrics: Redis client init failed: %s", e)


    # 1. Cache lookup
    if redis_client:
        try:
            cached = await asyncio.wait_for(redis_client.get(f"perf_metrics:{ticker.lower()}"), timeout=REDIS_CACHE_TIMEOUT)
            if cached:
                return json.loads(cached)
        except Exception as e:
            logger.debug("[API] /performance/metrics: Redis cache read failed: %s", e)
            
    pool = await _get_pool()
    try:
        async with pool.acquire() as conn:
            # 1. Deterministic aggregate initial capital across all strategies on the asset.
            config_row = await conn.fetchrow(
                "SELECT COALESCE(SUM(initial_capital), 0) AS initial_capital "
                "FROM paper_strategy_configs WHERE LOWER(asset) = LOWER($1)",
                ticker
            )
            raw_initial_capital = config_row["initial_capital"] if config_row else None
            initial_capital = Decimal("1000")
            if raw_initial_capital is not None:
                try:
                    candidate_capital = (
                        raw_initial_capital
                        if isinstance(raw_initial_capital, Decimal)
                        else Decimal(str(raw_initial_capital))
                    )
                    if candidate_capital.is_finite() and candidate_capital > Decimal("0"):
                        initial_capital = candidate_capital
                except (InvalidOperation, TypeError, ValueError):
                    logger.warning(
                        "[API] /performance/metrics: invalid initial_capital for %s; using default",
                        ticker,
                    )
            
            # 2. Fetch candles (limit 5000 to have a complete picture)
            candle_rows = await conn.fetch(
                "SELECT timestamp_minute, open, high, low, close "
                "FROM live_candles_1m "
                "WHERE ticker = LOWER($1) "
                "ORDER BY timestamp_minute DESC "
                "LIMIT 5000",
                ticker
            )
            candles = [
                {
                    "time": int(r["timestamp_minute"].replace(tzinfo=timezone.utc).timestamp()),
                    "open": r["open"],
                    "high": r["high"],
                    "low": r["low"],
                    "close": r["close"],
                } for r in reversed(candle_rows)
            ]
            
            if not candles:
                return {
                    "win_rate": 0.0,
                    "profit_factor": 1.0,
                    "max_drawdown": 0.0,
                    "current_drawdown": 0.0,
                    "net_profit": 0.0,
                    "total_trades": 0,
                    "orphan_sells_count": 0,
                    "strategy_curve": [],
                    "buy_hold_curve": []
                }
                
            # 3. Fetch transactions with deterministic ordering and strategy identity.
            tx_rows = await conn.fetch(
                "SELECT id, asset, strategy_name, timestamp, action, qty, price, total_value "
                "FROM paper_transactions "
                "WHERE LOWER(asset) = LOWER($1) "
                "ORDER BY timestamp ASC, id ASC",
                ticker
            )

            txs = []
            for r in tx_rows:
                row = dict(r)
                ts = row.get("timestamp")
                if ts is not None and ts.tzinfo is None:
                    ts = ts.replace(tzinfo=timezone.utc)
                txs.append(
                    {
                        "id": row.get("id"),
                        "asset": row.get("asset") or ticker,
                        "strategy_name": row.get("strategy_name") or "default",
                        "timestamp": ts,
                        "timestamp_ms": (
                            ts.timestamp() * 1000
                            if ts is not None
                            else row.get("timestamp_ms")
                        ),
                        "action": row["action"],
                        "qty": row["qty"],
                        "price": row["price"],
                        "total_value": row["total_value"],
                    }
                )
            
        # 2. Cache miss -> compute in thread pool (non-blocking)
        result = await asyncio.to_thread(
            _compute_performance_metrics_sync, initial_capital, candles, txs
        )
        
        # 3. Populate cache
        if redis_client:
            try:
                await asyncio.wait_for(redis_client.setex(f"perf_metrics:{ticker.lower()}", 300, json.dumps(result)), timeout=REDIS_CACHE_TIMEOUT)
            except Exception as e:
                logger.debug("[API] /performance/metrics: Redis cache write failed: %s", e)
                
        return result
        
    except asyncpg.PostgresError:
        # Propagate to the global handler: transient errors become 503 + Retry-After,
        # non-transient ones become masked 500 responses with a correlation UUID.
        raise


def _compute_performance_metrics_sync(initial_capital: Decimal, candles: list, txs: list) -> dict:
    """Compute ticker metrics with Decimal-reporting FIFO separated by strategy."""
    zero = Decimal("0")

    def _dec(value: Any, default: Decimal = zero) -> Decimal:
        if value is None:
            return default
        if isinstance(value, Decimal):
            result = value
        else:
            try:
                result = Decimal(str(value))
            except (InvalidOperation, TypeError, ValueError):
                return default
        return result if result.is_finite() else default

    def _tx_datetime(tx: dict, fallback_index: int) -> datetime:
        ts = tx.get("timestamp")
        if isinstance(ts, datetime):
            return ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)
        if isinstance(ts, str) and ts.strip():
            try:
                parsed = datetime.fromisoformat(ts.replace("Z", "+00:00"))
                return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
            except ValueError:
                pass
        ts_ms = tx.get("timestamp_ms")
        if ts_ms is not None:
            try:
                return datetime.fromtimestamp(float(ts_ms) / 1000.0, tz=timezone.utc)
            except (TypeError, ValueError, OverflowError, OSError):
                pass
        return datetime.fromtimestamp(fallback_index, tz=timezone.utc)

    indexed_txs = list(enumerate(txs))
    normalized: list[tuple[datetime, int, int, dict]] = []
    for original_index, tx in indexed_txs:
        ts = _tx_datetime(tx, original_index)
        raw_id = tx.get("id")
        try:
            id_key = int(raw_id) if raw_id is not None else original_index
        except (TypeError, ValueError):
            id_key = original_index
        normalized.append((ts, id_key, original_index, tx))
    normalized.sort(key=lambda item: (item[0], item[1], item[2]))

    report_transactions: list[Transaction] = []
    ordered_txs: list[tuple[datetime, dict]] = []
    for ts, _id_key, _idx, tx in normalized:
        action = str(tx.get("action", "")).upper()
        qty = _dec(tx.get("qty"))
        price = _dec(tx.get("price"))
        total_value = _dec(tx.get("total_value"))
        strategy_name = str(tx.get("strategy_name") or "default")
        report_transactions.append(
            Transaction(
                timestamp=ts,
                asset=str(tx.get("asset") or "_"),
                strategy_name=strategy_name,
                action=action,
                qty=qty,
                price=price,
                total_value=total_value,
            )
        )
        ordered_txs.append((ts, tx))

    # FIFO is computed on the full history, grouped by (asset, strategy_name) inside
    # reporting. Only the equity/drawdown curve is bounded to the candle window;
    # metrics keep the full historical trades and orphans.
    pairing = pair_trades_fifo(report_transactions)
    candles_ordered = sorted(candles, key=lambda c: c["time"])
    all_trades = pairing.trades
    selected_orphans = pairing.orphans
    kpis = compute_kpis(all_trades)

    total_trades = kpis.trades_count
    win_rate = (
        float(Decimal(kpis.wins) / Decimal(total_trades))
        if total_trades
        else 0.0
    )
    if total_trades == 0:
        profit_factor: float | None = 1.0
    elif kpis.profit_factor is None:
        profit_factor = None if kpis.gross_profit > 0 else 1.0
    else:
        profit_factor = float(kpis.profit_factor)
    net_profit = float(kpis.net_pnl)

    # Equity curve: initial capital aggregated over configs; opening balance at the
    # first candle is obtained by replaying all prior transactions before that candle.
    initial = _dec(initial_capital)
    cash = initial
    qty = zero
    tx_idx = 0
    window_first_close: Decimal | None = (
        _dec(candles_ordered[0].get("close")) if candles_ordered else None
    )

    strategy_curve: list[dict[str, Any]] = []
    buy_hold_curve: list[dict[str, Any]] = []
    drawdown_curve: list[tuple[datetime, Decimal]] = []
    peak = None
    current_drawdown = zero
    max_drawdown_pct = zero

    for c in candles_ordered:
        candle_time = datetime.fromtimestamp(int(c["time"]), tz=timezone.utc)
        while tx_idx < len(ordered_txs) and ordered_txs[tx_idx][0] <= candle_time:
            _ts, tx = ordered_txs[tx_idx]
            action = str(tx.get("action", "")).upper()
            total_value = _dec(tx.get("total_value"))
            tx_qty = _dec(tx.get("qty"))
            if action == "BUY":
                cash -= total_value
                qty += tx_qty
            elif action == "SELL":
                cash += total_value
                qty -= tx_qty
            tx_idx += 1

        close_price = _dec(c.get("close"))
        current_nav = cash + qty * close_price
        strategy_curve.append({"time": c["time"], "value": float(current_nav)})
        drawdown_curve.append((candle_time, current_nav))

        if window_first_close is not None and window_first_close > zero:
            bh_nav = initial * (close_price / window_first_close)
        else:
            bh_nav = initial
        buy_hold_curve.append({"time": c["time"], "value": float(bh_nav)})

        if peak is None or current_nav > peak:
            peak = current_nav
        if peak is not None and peak > zero:
            dd_pct = ((peak - current_nav) / peak) * Decimal("100")
            current_drawdown = dd_pct
            if dd_pct > max_drawdown_pct:
                max_drawdown_pct = dd_pct
        else:
            current_drawdown = zero

    if drawdown_curve:
        max_drawdown_pct = compute_max_drawdown(drawdown_curve).max_pct

    return {
        "win_rate": win_rate,
        "profit_factor": profit_factor,
        "max_drawdown": float(max_drawdown_pct),
        "current_drawdown": float(current_drawdown),
        "net_profit": net_profit,
        "total_trades": total_trades,
        "orphan_sells_count": len(selected_orphans),
        "strategy_curve": strategy_curve,
        "buy_hold_curve": buy_hold_curve,
    }


@router.post("/control/resume")
async def resume_trading(request: Request):
    from backtest_engine.live.kill_switch import KillSwitchStateError, resume_trading as resume_kill_switch

    try:
        kill_switch_status = await resume_kill_switch("dashboard")
    except KillSwitchStateError as exc:
        logger.exception("[API] Failed to synchronize Kill Switch resume")
        raise HTTPException(
            status_code=503,
            detail="Unable to synchronize the Kill Switch state. Trading remains suspended.",
        ) from exc

    return {
        "status": "success",
        "message": "Trading resumed",
        "kill_switch": kill_switch_status.as_dict(),
    }


# --- Authentication Helpers and Endpoints ---

_hmac_secret: str | None = None
_hmac_lock = threading.Lock()

def get_hmac_secret() -> str:
    global _hmac_secret
    if _hmac_secret is None:
        with _hmac_lock:
            if _hmac_secret is None:
                secret = os.getenv("HMAC_SECRET")
                if not secret:
                    import sys
                    is_testing = "pytest" in sys.modules or "unittest" in sys.modules or os.getenv("PYTEST_CURRENT_TEST") is not None
                    if _is_production() and not is_testing:
                        raise ValueError("Configuration Error: HMAC_SECRET environment variable is missing!")
                    else:
                        secret = secrets.token_hex(32)
                        os.environ["HMAC_SECRET"] = secret
                _hmac_secret = secret
    return _hmac_secret

def create_session_token(username: str, expires: int, secret: str, jti: str | None = None) -> tuple[str, str]:
    """Returns (token, jti). jti is generated if not provided."""
    if jti is None:
        jti = uuid.uuid4().hex
    message = f"{username}:{expires}:{jti}".encode("utf-8")
    sig = hmac.new(secret.encode("utf-8"), message, hashlib.sha256).hexdigest()
    return f"{username}:{expires}:{jti}:{sig}", jti

def verify_session_token_with_jti(
    token: str, secret: str
) -> tuple[bool, str | None, int | None, str | None]:
    """Verify a signed v2 session token and return (valid, username, expires, jti)."""
    try:
        if not isinstance(token, str) or not token:
            return False, None, None, None
        parts = token.rsplit(":", 3)
        if len(parts) != 4:
            return False, None, None, None
        username, expires_str, jti, sig = parts
        if not username or not expires_str or not jti or not sig:
            return False, None, None, None
        expires = int(expires_str)
        if expires < time.time():
            return False, None, None, None
        message = f"{username}:{expires_str}:{jti}".encode("utf-8")
        expected_sig = hmac.new(secret.encode("utf-8"), message, hashlib.sha256).hexdigest()
        if hmac.compare_digest(sig, expected_sig):
            return True, username, expires, jti
        return False, None, None, None
    except (AttributeError, TypeError, ValueError):
        return False, None, None, None


def verify_session_token(token: str, secret: str) -> tuple[bool, str | None, int | None]:
    """Returns (valid, username, expires). Legacy tokens without jti are rejected."""
    valid, username, expires, _ = verify_session_token_with_jti(token, secret)
    return valid, username, expires


SESSION_TTL_SECONDS = 12 * 3600       # 12 hours
SESSION_REFRESH_WINDOW = 4 * 3600     # Re-sign when less than 4h remain
SESSION_COOKIE_MAX_AGE = SESSION_TTL_SECONDS
SESSION_ROTATION_GRACE_SECONDS = 30   # Concurrent requests may finish with the rotated jti


class SessionStoreUnavailable(RuntimeError):
    """Raised when the session revocation store is required but unavailable."""


def _session_store_required() -> bool:
    return _is_production() or bool(
        os.getenv("REDIS_URL", "").strip() or os.getenv("REDIS_URL_2", "").strip()
    )


async def _get_session_redis_client():
    try:
        from backtest_engine.live.connection import get_async_redis_client
        client = get_async_redis_client()
    except Exception as exc:
        if _session_store_required():
            raise SessionStoreUnavailable("Session revocation store unavailable") from exc
        return None
    if client is None and _session_store_required():
        raise SessionStoreUnavailable("Session revocation store unavailable")
    return client


async def _is_session_revoked(jti: str) -> bool:
    """Check Redis for a revoked jti; fail closed when the store is configured."""
    if not jti:
        return False
    client = await _get_session_redis_client()
    if client is None:
        return False
    try:
        result = await asyncio.wait_for(
            client.exists(f"session_revoked:{jti}"), timeout=1.0
        )
        return bool(result)
    except Exception as exc:
        raise SessionStoreUnavailable("Session revocation check failed") from exc


async def _is_session_in_rotation_grace(jti: str) -> bool:
    """Return True while a rotated jti remains inside its short concurrency grace window."""
    if not jti:
        return False
    client = await _get_session_redis_client()
    if client is None:
        return False
    try:
        result = await asyncio.wait_for(
            client.exists(f"session_rotated:{jti}"), timeout=1.0
        )
        return bool(result)
    except Exception as exc:
        raise SessionStoreUnavailable("Session rotation grace check failed") from exc


async def _revoke_session(jti: str, ttl: int, *, only_if_new: bool = False) -> bool:
    """Revoke a jti with residual TTL; with only_if_new, atomically elect one winner."""
    if not jti or ttl <= 0:
        return False
    client = await _get_session_redis_client()
    if client is None:
        return False
    try:
        if only_if_new:
            result = await asyncio.wait_for(
                client.set(f"session_revoked:{jti}", "1", nx=True, ex=ttl), timeout=1.0
            )
            return bool(result)
        await asyncio.wait_for(
            client.setex(f"session_revoked:{jti}", ttl, "1"), timeout=1.0
        )
        return True
    except Exception as exc:
        raise SessionStoreUnavailable("Session revocation write failed") from exc


async def _rotate_session(
    jti: str,
    ttl: int,
    grace_ttl: int = SESSION_ROTATION_GRACE_SECONDS,
) -> bool:
    """Rotate a session jti atomically with a short concurrency grace window.

    The permanent revocation key prevents replay after the grace TTL. The short
    ``session_rotated`` key only lets in-flight requests using the previous jti
    complete instead of triggering a spurious 401/logout.

    Without Redis in local development (store not required), rotation is allowed
    so the new cookie can still be emitted; old tokens simply cannot be revoked.
    """
    if not jti or ttl <= 0:
        return False
    client = await _get_session_redis_client()
    if client is None:
        # _get_session_redis_client raises when a store is required (production
        # or REDIS_URL configured); reaching here means local dev without Redis.
        return True
    try:
        claimed = await asyncio.wait_for(
            client.set(f"session_revoked:{jti}", "1", nx=True, ex=ttl), timeout=1.0
        )
        if not claimed:
            return False
        if grace_ttl > 0:
            await asyncio.wait_for(
                client.set(
                    f"session_rotated:{jti}",
                    "1",
                    ex=min(grace_ttl, max(1, ttl)),
                ),
                timeout=1.0,
            )
        return True
    except Exception as exc:
        raise SessionStoreUnavailable("Session rotation write failed") from exc

def get_paper_trader_credentials() -> tuple[str, str]:
    user = os.getenv("PAPER_TRADER_USER", "admin")
    pwd = os.getenv("PAPER_TRADER_PASSWORD")
    if not pwd:
        import sys
        is_testing = "pytest" in sys.modules or "unittest" in sys.modules or os.getenv("PYTEST_CURRENT_TEST") is not None
        if is_testing:
            pwd = "test_password"
        else:
            raise ValueError("Configuration Error: PAPER_TRADER_PASSWORD environment variable is missing!")
    return user, pwd

@router.get("/csrf-token")
def get_csrf_token(request: Request, response: Response):
    token = request.cookies.get("csrftoken")
    if not token:
        token = secrets.token_hex(32)
        is_prod = _is_production()
        response.set_cookie(
            key="csrftoken",
            value=token,
            max_age=30 * 24 * 3600,
            path="/",
            httponly=True,
            secure=is_prod,
            samesite="strict"
        )
    return {"csrf_token": token}

class LoginRequest(BaseModel):
    username: str
    password: str

@router.post("/login")
async def login(request: Request):
    content_type = request.headers.get("content-type", "")
    username = None
    password = None
    is_form = False

    if "application/x-www-form-urlencoded" in content_type:
        is_form = True
        import urllib.parse
        try:
            body_bytes = await request.body()
            body_str = body_bytes.decode("utf-8")
            form_data = urllib.parse.parse_qs(body_str)
        except (UnicodeDecodeError, ValueError):
            return JSONResponse(
                content={"status": "error", "message": "Invalid request body"},
                status_code=400
            )
        username = form_data.get("username", [None])[0]
        password = form_data.get("password", [None])[0]
    else:
        try:
            payload = await request.json()
        except (ValueError, UnicodeDecodeError):
            return JSONResponse(
                content={"status": "error", "message": "Invalid request body"},
                status_code=400
            )
        if not isinstance(payload, dict):
            return JSONResponse(
                content={"status": "error", "message": "Invalid request body"},
                status_code=400
            )
        username = payload.get("username")
        password = payload.get("password")

    if not isinstance(username, str) or not isinstance(password, str):
        return JSONResponse(
            content={"status": "error", "message": "Invalid request body"},
            status_code=400
        )

    try:
        expected_user, expected_password = get_paper_trader_credentials()
    except ValueError:
        logger.exception("[API] Authentication configuration error")
        return JSONResponse(
            content={"status": "error", "message": "Authentication service unavailable"},
            status_code=500
        )

    user_ok = hmac.compare_digest(username.encode("utf-8"), expected_user.encode("utf-8"))
    pass_ok = hmac.compare_digest(password.encode("utf-8"), expected_password.encode("utf-8"))
    if not (user_ok and pass_ok):
        if is_form:
            return RedirectResponse(url="/login.html?error=true", status_code=303)
        return JSONResponse(
            content={"status": "error", "message": "Invalid username or password"},
            status_code=401
        )

    expires = int(time.time()) + SESSION_TTL_SECONDS
    token, jti = create_session_token(username, expires, get_hmac_secret())

    is_prod = _is_production()

    if is_form:
        response = RedirectResponse(url="/", status_code=303)
    else:
        response = JSONResponse(content={"status": "success", "message": "Logged in successfully"})

    response.set_cookie(
        key="paper_trader_session",
        value=token,
        max_age=SESSION_COOKIE_MAX_AGE,
        expires=expires,
        path="/",
        domain=None,
        secure=is_prod,
        httponly=True,
        samesite="strict"
    )
    return response

@router.post("/logout")
async def logout(request: Request):
    session_token = request.cookies.get("paper_trader_session")
    if session_token:
        valid, _, token_expires, jti = verify_session_token_with_jti(
            session_token, get_hmac_secret()
        )
        if valid and jti and token_expires:
            residual_ttl = max(0, token_expires - int(time.time()))
            if residual_ttl > 0:
                try:
                    await _revoke_session(jti, residual_ttl)
                except SessionStoreUnavailable:
                    logger.warning("[Session] Failed to revoke jti during logout")

    response = RedirectResponse(url="/login.html", status_code=303)
    is_prod = _is_production()
    response.delete_cookie(
        key="paper_trader_session",
        path="/",
        secure=is_prod,
        httponly=True,
        samesite="strict",
    )
    response.delete_cookie(
        key="csrftoken",
        path="/",
        secure=is_prod,
        httponly=True,
        samesite="strict",
    )
    return response
