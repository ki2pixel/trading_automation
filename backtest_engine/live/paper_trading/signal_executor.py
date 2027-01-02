import gc
import json
import logging
import math
import os
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from decimal import Decimal, InvalidOperation, ROUND_DOWN
from datetime import datetime, timedelta, timezone
import threading
from typing import Any, Optional, Union, Callable, Dict, Tuple
import numpy as np
import pandas as pd

import psycopg2
import requests
from backtest_engine.live.utils import (
    PeriodicGate,
    is_market_open,
    lookup_market_hours_config,
    trim_process_heap,
)
from backtest_engine.live.paper_trading.exceptions import PortfolioUpdateError
from backtest_engine.live.paper_trading.execution_guards import (
    resolve_max_entry_price,
    is_entry_blocked_by_atr_gate,
    is_exit_blocked_by_mhp,
    count_bars_since_entry,
)

logger = logging.getLogger("papertrader")

EVAL_WORKERS_ENV = "PAPER_TRADER_EVAL_WORKERS"
DEFAULT_EVAL_WORKERS = 1
_STRATEGY_CACHE_MAX_ENTRIES = 128
EVAL_BUFFER_MAX_SIZE = 5000


def resolve_eval_workers() -> int:
    """Resolve the maximum worker count for strategy evaluation cycles.

    Defaults to ``1`` (sequential execution) to avoid concurrent Pandas/Numba
    working-set spikes and glibc heap fragmentation on 512 MiB instances.
    """
    raw = os.getenv(EVAL_WORKERS_ENV)
    if raw is None or raw.strip() == "":
        return DEFAULT_EVAL_WORKERS
    try:
        workers = int(raw)
    except ValueError as exc:
        raise ValueError(f"{EVAL_WORKERS_ENV} must be an integer, got {raw!r}") from exc
    if workers < 1:
        raise ValueError(f"{EVAL_WORKERS_ENV} must be >= 1, got {workers}")
    return workers


def _extract_t212_error_detail(exc: Exception) -> str:
    """Extrait le detail de l'erreur Trading 212 depuis l'exception pour un fail_reason lisible.

    Priorité : attribut ``t212_detail`` attaché par le client, puis corps JSON de la
    réponse HTTP (``detail``/``type``/``title``), puis ``str(exc)`` en fallback.
    """
    # 1. Detail pré-parsé par Trading212Client (attribut optionnel sur l'exception)
    attached = getattr(exc, "t212_detail", None)
    if attached:
        if isinstance(attached, dict):
            detail = attached.get("detail") or attached.get("title") or attached.get("type") or ""
            if detail:
                return str(detail)
        elif isinstance(attached, str) and attached.strip():
            return attached

    # 2. Parcours de la chaîne d'exceptions pour un corps JSON (HTTPError → response)
    current: Optional[Exception] = exc
    visited = 0
    while current is not None and visited < 10:
        response = getattr(current, "response", None)
        if response is not None:
            try:
                err_data = response.json()
                if isinstance(err_data, dict):
                    detail = err_data.get("detail") or err_data.get("title") or err_data.get("type") or ""
                    if detail:
                        return str(detail)
            except Exception:
                pass
        current = getattr(current, "__cause__", None) or getattr(current, "__context__", None)
        visited += 1

    # 3. Fallback : représentation brute de l'exception
    return str(exc)


class SignalExecutor:
    """Encapsulates paper trading strategy evaluation, trade execution, and NAV calculations."""

    def __init__(
        self,
        engine: Any = None,
        t212_client: Any = None,
        market_hours: Optional[Dict[str, Any]] = None,
        is_market_open_func: Optional[Callable[[str], bool]] = None,
    ) -> None:
        self.engine: Any = engine
        self._t212_client: Any = t212_client
        self.market_hours: Dict[str, Any] = market_hours or {}
        self._is_market_open_func: Optional[Callable[[str], bool]] = is_market_open_func
        self._last_eval_timestamps: Dict[int, Any] = {}
        self._broker_simulators: Dict[tuple, Any] = {}
        self._exit_rule_position_ids: Dict[tuple, Any] = {}
        self._eval_buffer: list[tuple] = []  # A-02: batch evaluation inserts
        # A-03: (strategy, asset_lower, tf, params_sig) -> (bar_ts, (long_entry, long_exit))
        self._strategy_result_cache: Dict[Tuple[str, str, str, str], Tuple[Any, Tuple[bool, bool]]] = {}
        self._market_closed_log_gate = PeriodicGate(self._MARKET_CLOSED_LOG_INTERVAL_SECONDS)
        self._nav_heartbeat_gate = PeriodicGate(self._NAV_HEARTBEAT_INTERVAL_SECONDS)
        self._last_nav_snapshot: Optional[Decimal] = None
        self._bootstrap_lock = threading.Lock()
        self._bootstrap_inflight: set[str] = set()
        self._order_service: Optional[Any] = None

    @staticmethod
    def _routing_enabled() -> bool:
        return os.getenv("T212_PAPER_ROUTING_ENABLED", "false").lower() == "true"

    @staticmethod
    def _kill_switch_block_reason() -> Optional[str]:
        """Return a block reason if the Kill Switch is suspended or unavailable."""
        try:
            from backtest_engine.live.kill_switch import get_kill_switch_status
            status = get_kill_switch_status()
        except Exception as exc:
            logger.exception("[SignalExecutor] Kill Switch pre-order check failed closed")
            return f"Kill Switch unavailable ({type(exc).__name__})"
        if not status.suspended:
            return None
        return f"{status.source}: {status.reason}" if status.reason else status.source

    @staticmethod
    def _round_qty_down(value: Decimal, precision: int) -> Decimal:
        """Round a positive quantity toward zero; never increase an order size."""
        precision = int(precision)
        if precision < 0:
            raise ValueError("quantity_precision must be >= 0")
        quantum = Decimal("1").scaleb(-precision)
        return value.quantize(quantum, rounding=ROUND_DOWN)

    @staticmethod
    def _aggregate_asset_qty(active_positions: Dict[tuple, Any], asset: str) -> Decimal:
        asset_lower = asset.lower()
        total = Decimal("0")
        for key, row in active_positions.items():
            if key[0] == asset_lower:
                total += Decimal(str(row[1]))
        return total

    def _get_order_service(self) -> Optional[Any]:
        client = self.t212_client
        if client is None:
            return None
        if self._order_service is None or self._order_service.client is not client:
            from backtest_engine.live.paper_trading.order_execution import OrderExecutionService
            self._order_service = OrderExecutionService(client)
        return self._order_service

    def reconcile_pending_orders(self, conn: Any) -> None:
        """Resolve durable routed-order intents before evaluating new signals."""
        if not self._routing_enabled():
            return
        service = self._get_order_service()
        if service is None:
            return
        try:
            service.reconcile_pending_intents(conn)
        except Exception:
            logger.exception("[PaperTrader] Pending order reconciliation failed")

    def _schedule_targeted_bootstrap(self, asset: str) -> None:
        """Run reactive bootstrap for one asset off the evaluation thread when routing is ON."""
        if not self._routing_enabled():
            return
        bootstrapper = self.t212_bootstrapper
        if bootstrapper is None:
            return
        asset_key = asset.lower()
        with self._bootstrap_lock:
            if asset_key in self._bootstrap_inflight:
                return
            self._bootstrap_inflight.add(asset_key)

        def _run() -> None:
            try:
                logger.info("[PaperTrader] Triggering targeted reactive bootstrap for %s after EXIT.", asset)
                bootstrapper.bootstrap(assets=[asset])
            except Exception as exc:
                logger.error("[PaperTrader] Targeted bootstrap failed for %s: %s", asset, exc)
            finally:
                with self._bootstrap_lock:
                    self._bootstrap_inflight.discard(asset_key)

        threading.Thread(target=_run, name=f"bootstrap-{asset_key}", daemon=True).start()

    @property
    def t212_client(self) -> Any:
        if self.engine:
            return getattr(self.engine, "t212_client", None)
        return self._t212_client

    @t212_client.setter
    def t212_client(self, value: Any) -> None:
        self._t212_client = value
        self._t212_resolver = None

    @property
    def t212_resolver(self) -> Optional[Any]:
        if not hasattr(self, "_t212_resolver") or self._t212_resolver is None:
            self._t212_resolver = None
            client = self.t212_client
            if client:
                try:
                    from backtest_engine.live.trading212.resolver import Trading212TickerResolver
                    self._t212_resolver = Trading212TickerResolver(client)
                except Exception as e:
                    logger.warning(f"[PaperTrader] Failed to initialize Trading212TickerResolver: {e}")
        return self._t212_resolver

    @property
    def t212_bootstrapper(self) -> Optional[Any]:
        if not hasattr(self, "_t212_bootstrapper") or self._t212_bootstrapper is None:
            self._t212_bootstrapper = None
            client = self.t212_client
            resolver = self.t212_resolver
            if client and resolver:
                try:
                    from backtest_engine.live.trading212.bootstrapper import Trading212Bootstrapper
                    self._t212_bootstrapper = Trading212Bootstrapper(client, resolver)
                except Exception as e:
                    logger.warning(f"[PaperTrader] Failed to initialize Trading212Bootstrapper: {e}")
        return self._t212_bootstrapper

    @staticmethod
    def _parse_timeframe_minutes(tf_str: str) -> int:
        """Parse a timeframe string like '45m', '1h', '5' into integer minutes."""
        tf = str(tf_str).strip().lower()
        if tf.endswith("m"):
            return int(tf[:-1])
        if tf.endswith("h"):
            return int(tf[:-1]) * 60
        if tf.endswith("min"):
            return int(tf[:-3])
        return int(tf)

    _AVT_STRATEGY_NAME = "adaptive_volatility_trend"
    _MARKET_CLOSED_LOG_INTERVAL_SECONDS = 1800.0
    _NAV_HEARTBEAT_INTERVAL_SECONDS = 300.0
    _AVT_PRESET_WARMUP_LENGTHS: Dict[str, int] = {
        "Conservative": 30,
        "Aggressive": 12,
        "Scalping": 8,
    }
    _DEFAULT_SESSION_MINUTES = 480

    @classmethod
    def _compute_avt_warmup_bars(cls, indicator_params: dict) -> int:
        """Mirror `_effective_parameters` + `warmup_bars` from the AVT module."""
        preset = str(indicator_params.get("preset") or "Default")
        if preset in cls._AVT_PRESET_WARMUP_LENGTHS:
            effective_length = cls._AVT_PRESET_WARMUP_LENGTHS[preset]
        else:
            try:
                effective_length = int(indicator_params.get("length", 21))
            except (TypeError, ValueError):
                effective_length = 21
        return max(effective_length * 2, 50)

    @classmethod
    def _compute_min_bars_needed(
        cls,
        indicator_params: dict,
        strategy_name: Optional[str] = None,
    ) -> int:
        """Compute dynamic warmup period based on indicator lookback parameters.

        ``strategy_name`` is optional to stay backward compatible with legacy
        callers. It only adds the internal warmup floor of strategies that
        silently discard the first bars (currently A.V.T.).
        """
        min_bars_needed = 2
        if indicator_params:
            lookbacks = [50]
            for k, v in indicator_params.items():
                if isinstance(v, (int, float)) and not isinstance(v, bool):
                    k_lower = k.lower()
                    if any(term in k_lower for term in ["length", "period", "len", "lookback", "window", "bars"]):
                        lookbacks.append(int(v))
            min_bars_needed = max(lookbacks)
            if strategy_name == cls._AVT_STRATEGY_NAME:
                # +1 bar of index margin + 1 still-forming bar dropped by
                # `df_aggregated.iloc[:-1]` in the evaluation loop.
                min_bars_needed = max(
                    min_bars_needed,
                    cls._compute_avt_warmup_bars(indicator_params) + 2,
                )
        return min_bars_needed

    @classmethod
    def _session_minutes_from_config(cls, config: Optional[Dict[str, Any]]) -> int:
        """Return the trading session length in minutes, or the 480 min fallback."""
        if not config:
            return cls._DEFAULT_SESSION_MINUTES
        try:
            open_h, open_m = (int(part) for part in str(config.get("open", "")).split(":", 1))
            close_h, close_m = (int(part) for part in str(config.get("close", "")).split(":", 1))
        except (TypeError, ValueError):
            return cls._DEFAULT_SESSION_MINUTES
        session_minutes = (close_h * 60 + close_m) - (open_h * 60 + open_m)
        if session_minutes <= 0:
            return cls._DEFAULT_SESSION_MINUTES
        return session_minutes

    @staticmethod
    def _lookup_market_hours_config(
        hours_config: Optional[Dict[str, Any]],
        asset: str,
    ) -> Optional[Dict[str, Any]]:
        return lookup_market_hours_config(hours_config, asset)

    def _compute_calendar_lookback_minutes(
        self,
        tf_minutes: int,
        min_bars: int,
        asset: str,
        market_hours: Optional[Dict[str, Any]] = None,
    ) -> int:
        """Convert a bar count into a calendar-minute lookback window.

        Equities only trade during their session, so the naive
        ``min_bars * tf_minutes`` under-fetches history by the ratio of
        calendar time to session time and ignores weekends.
        """
        if tf_minutes <= 0 or min_bars <= 0:
            raise ValueError(
                f"tf_minutes and min_bars must be positive, got {tf_minutes} and {min_bars}"
            )

        hours_config = market_hours if market_hours is not None else self.market_hours
        config = self._lookup_market_hours_config(hours_config, asset)

        session_minutes = self._session_minutes_from_config(config)
        trading_days_needed = math.ceil((min_bars * tf_minutes) / session_minutes)
        # 5 trading days per calendar week + 2 days of margin for holidays and
        # partial sessions at the boundaries of the requested window.
        calendar_days = trading_days_needed + 2 * math.ceil(trading_days_needed / 5) + 2
        return calendar_days * 1440

    def is_market_open(self, asset: str) -> bool:
        if self._is_market_open_func:
            return self._is_market_open_func(asset)
        import datetime as dt
        current_time = None
        try:
            current_time = datetime.now(dt.timezone.utc)
        except Exception as e:
            logger.warning("[PaperTrader] Failed to get current UTC time: %s", e)
            return False
        return is_market_open(asset, self.market_hours, current_time=current_time)

    def log_evaluation(
        self,
        strategy_name: str,
        asset: str,
        timeframe: str,
        price: Optional[Union[float, Decimal]],
        signal_type: str,
        signal_triggered: bool,
        status: str,
        fail_reason: Optional[str] = None,
        details: Optional[Any] = None,
    ) -> None:
        """Accumulate evaluation log entry for batch flush (A-02 anti-N+1)."""
        def serialize_details(obj: Any) -> Any:
            if isinstance(obj, dict):
                return {k: serialize_details(v) for k, v in obj.items()}
            elif isinstance(obj, list):
                return [serialize_details(i) for i in obj]
            elif isinstance(obj, Decimal):
                return float(obj)
            elif isinstance(obj, (int, float)):
                return obj
            elif hasattr(obj, 'to_dict'):
                try:
                    return serialize_details(obj.to_dict())
                except Exception:
                    return str(obj)
            elif hasattr(obj, 'isoformat'):
                return obj.isoformat()
            try:
                json.dumps(obj)
                return obj
            except TypeError:
                return str(obj)

        details_json = None
        if details is not None:
            try:
                details_json = json.dumps(serialize_details(details))
            except (TypeError, ValueError) as e:
                logger.exception("[PaperTrader] JSON serialization error for details")
                details_json = "{}"

        self._eval_buffer.append((
            strategy_name, asset, timeframe,
            float(price) if price is not None else None,
            signal_type, signal_triggered, status,
            fail_reason, details_json,
        ))

    def _flush_evaluations(self, conn: Any) -> None:
        """Batch-insert accumulated evaluation logs without losing them on failure."""
        if not self._eval_buffer:
            return
        pending = list(self._eval_buffer)
        try:
            with conn.cursor() as cur:
                cur.executemany("""
                    INSERT INTO paper_evaluations (
                        strategy_name, asset, timeframe, price, signal_type,
                        signal_triggered, status, fail_reason, details, timestamp
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, CURRENT_TIMESTAMP)
                """, pending)
            conn.commit()
            logger.debug("[PaperTrader] Flushed %d evaluation entries in batch.", len(pending))
            del self._eval_buffer[:len(pending)]
        except psycopg2.Error:
            logger.exception("[PaperTrader] Error batch-flushing evaluations")
            try:
                conn.rollback()
            except psycopg2.Error:
                pass
            overflow = len(self._eval_buffer) - EVAL_BUFFER_MAX_SIZE
            if overflow > 0:
                del self._eval_buffer[:overflow]
                logger.warning(
                    "[PaperTrader] Evaluation buffer capped at %d entries; dropped %d oldest entries.",
                    EVAL_BUFFER_MAX_SIZE,
                    overflow,
                )

    def reconcile_allocated_balances(self, conn: Any = None) -> None:
        """
        Reconcile paper_portfolio_balance.allocated_balance with open paper_positions.
        """
        from backtest_engine.live.paper_trading.db_setup import reconcile_allocated_balances
        if conn is not None:
            reconcile_allocated_balances(conn)
        else:
            from backtest_engine.live.connection import get_db_connection
            with get_db_connection() as conn_obj:
                reconcile_allocated_balances(conn_obj)
                conn_obj.commit()

    def _fetch_t212_summary(self) -> Optional[Decimal]:
        """Fetch Trading 212 account summary and return available cash balance (or None on failure)."""
        if self.t212_client is None:
            return None
        summary = self.t212_client.get_account_summary()
        if not summary:
            return None
        if "cash" in summary and isinstance(summary["cash"], dict) and "availableToTrade" in summary["cash"]:
            return Decimal(str(summary["cash"]["availableToTrade"]))
        elif "free" in summary:
            return Decimal(str(summary["free"]))
        elif "balance" in summary:
            return Decimal(str(summary["balance"]))
        elif "totalValue" in summary:
            return Decimal(str(summary["totalValue"]))
        return None

    def _maybe_persist_nav_totals(
        self,
        cur: Any,
        conn: Any,
        t212_nav: Decimal,
        *,
        force_write: bool,
    ) -> None:
        """Persist NAV totals only when values/positions changed or the 5m heartbeat is due."""
        snapshot = t212_nav
        should_update = (
            force_write
            or self._last_nav_snapshot != snapshot
            or self._nav_heartbeat_gate.is_due()
        )
        if should_update:
            cur.execute(
                "UPDATE paper_portfolio_balance SET total_nav = %s, last_updated = CURRENT_TIMESTAMP WHERE source = 'trading212'",
                (t212_nav,),
            )
        conn.commit()
        if should_update:
            self._last_nav_snapshot = snapshot
            self._nav_heartbeat_gate.record()

    def update_portfolio_nav(self, conn: Any) -> None:
        """
        Update the total NAV of the Trading 212 portfolio based on current prices
        of positions and the cash balance.

        Batched I/O: uses Redis mget() + SQL ANY() + executemany() to avoid N+1 queries.
        """
        from backtest_engine.live.connection import get_redis_client
        redis_client = get_redis_client()
        
        try:
            routing_enabled = self._routing_enabled()
            # Fetch broker account summary only when real routing is enabled.
            # In pure paper mode the broker cash must never overwrite paper cash/NAV.
            t212_balance: Optional[Decimal] = None
            if self.t212_client is not None and routing_enabled:
                try:
                    t212_balance = self._fetch_t212_summary()
                except (requests.exceptions.RequestException, ValueError, KeyError, TypeError) as api_err:
                    logger.warning("[PaperTrader] Failed to fetch account summary from T212 API: %s", api_err)

            with conn.cursor() as cur:
                cash_updated = False
                # Lock the balance row before any read/write to prevent lost updates
                cur.execute(
                    "SELECT paper_cash_balance FROM paper_portfolio_balance "
                    "WHERE source = 'trading212' FOR UPDATE"
                )
                row = cur.fetchone()
                if row is None:
                    raise PortfolioUpdateError("No balance row found in paper_portfolio_balance for source trading212")

                # Apply Trading 212 balance only in routed mode; otherwise keep paper cash.
                if t212_balance is not None and routing_enabled:
                    cur.execute(
                        "UPDATE paper_portfolio_balance SET paper_cash_balance = %s, last_updated = CURRENT_TIMESTAMP WHERE source = 'trading212'",
                        (t212_balance,)
                    )
                    cash_updated = True
                    t212_nav = t212_balance
                else:
                    t212_nav = Decimal(str(row[0]))

                # Get open positions (single query)
                cur.execute("SELECT id, asset, qty, entry_price, current_price FROM paper_positions")
                positions = cur.fetchall()

                if not positions:
                    self._maybe_persist_nav_totals(
                        cur,
                        conn,
                        t212_nav,
                        force_write=cash_updated,
                    )
                    return

                # ── Batched price resolution ──────────────────────────────────
                # Classify positions by market open/closed
                open_positions = []   # (pos_id, asset, qty, entry_price, current_price)
                closed_positions = [] # same tuple shape

                for pos_id, asset, qty, entry_price, current_price in positions:
                    if self.is_market_open(asset):
                        open_positions.append((pos_id, asset, Decimal(str(qty)), Decimal(str(entry_price)), current_price))
                    else:
                        closed_positions.append((pos_id, asset, Decimal(str(qty)), Decimal(str(entry_price)), current_price))

                # Handle closed-market positions: use last known current_price (no DB query needed)
                for pos_id, asset, qty, entry_price, current_price in closed_positions:
                    if current_price is not None:
                        t212_nav += Decimal(str(current_price)) * qty

                # For open-market positions: batch Redis mget + batch SQL fallback
                if open_positions:
                    tickers = [asset.lower() for _, asset, _, _, _ in open_positions]
                    redis_keys = [f"price:{t}" for t in tickers]

                    # 1. Batch Redis mget (single round-trip)
                    redis_prices = {}
                    now_utc = datetime.now(timezone.utc)
                    if redis_client:
                        try:
                            redis_values = redis_client.mget(redis_keys)
                            for ticker, val in zip(tickers, redis_values):
                                if val is not None:
                                    try:
                                        data = json.loads(val)
                                        price_val = Decimal(data["price"])
                                        ts = datetime.fromisoformat(data["timestamp"])
                                        if now_utc - ts <= timedelta(minutes=3):
                                            redis_prices[ticker] = price_val
                                        else:
                                            logger.warning(f"[PaperTrader] Stale Redis price for {ticker} (age: {(now_utc - ts).total_seconds()}s). Ignoring.")
                                    except Exception as je:
                                        logger.error(f"[PaperTrader] Failed to parse Redis price for {ticker}: {je}")
                        except Exception as redis_err:
                            logger.warning("[PaperTrader] Redis mget error: %s", redis_err)

                    # 2. Batch SQL fallback for tickers not found in Redis (single query)
                    missing_tickers = [t for t in tickers if t not in redis_prices]
                    sql_prices = {}
                    if missing_tickers:
                        cur.execute(
                            "SELECT ticker, price, updated_at FROM live_prices WHERE ticker = ANY(%s)",
                            (missing_tickers,)
                        )
                        for row in cur.fetchall():
                            ticker, price, updated_at = row[0], row[1], row[2]
                            price_val = Decimal(str(price))
                            if updated_at:
                                if updated_at.tzinfo is None:
                                    updated_at = updated_at.replace(tzinfo=timezone.utc)
                                age = now_utc - updated_at
                                if age <= timedelta(minutes=3):
                                    sql_prices[ticker] = price_val
                                else:
                                    logger.error(f"[PaperTrader] Postgres price for {ticker} is stale (age: {age.total_seconds()}s). Ignoring.")

                    # 3. Merge prices: Redis takes priority, then SQL
                    all_prices = {**sql_prices, **redis_prices}

                    # 4. Compute PnL and collect batch updates
                    position_updates = []  # (current_price, pnl, pos_id)
                    for pos_id, asset, qty, entry_price, old_current_price in open_positions:
                        asset_lower = asset.lower()
                        current_price = all_prices.get(asset_lower)

                        if current_price is not None:
                            pnl = (current_price - entry_price) * qty
                            position_updates.append((current_price, pnl, pos_id))
                            val = current_price * qty
                        else:
                            # Fallback to last known position price (already fetched above)
                            val = Decimal(str(old_current_price)) * qty if old_current_price is not None else Decimal("0")

                        t212_nav += val

                    # 5. Batch UPDATE positions (single executemany round-trip)
                    if position_updates:
                        cur.executemany(
                            "UPDATE paper_positions SET current_price = %s, pnl = %s, updated_at = CURRENT_TIMESTAMP WHERE id = %s",
                            position_updates,
                        )
                else:
                    position_updates = []

                self._maybe_persist_nav_totals(
                    cur,
                    conn,
                    t212_nav,
                    force_write=cash_updated or bool(position_updates),
                )
        except psycopg2.Error as e:
            logger.exception("[PaperTrader] Database error updating NAV")
            conn.rollback()
            raise PortfolioUpdateError("Database error updating NAV") from e
        except Exception as e:
            logger.exception("[PaperTrader] Unexpected error updating NAV")
            conn.rollback()
            raise PortfolioUpdateError("Unexpected error updating NAV") from e

    @staticmethod
    def _build_candle_fetch_query(lookback_by_asset: Dict[str, int]) -> Tuple[str, Tuple[Any, ...]]:
        """Build a single batched SQL query respecting each asset's own lookback window."""
        if not lookback_by_asset:
            raise ValueError("lookback_by_asset must not be empty")
        sorted_items = sorted(lookback_by_asset.items())
        tickers = [ticker for ticker, _ in sorted_items]
        windows = [int(mins) for _, mins in sorted_items]
        distinct_windows = set(windows)
        if len(distinct_windows) == 1:
            single_window = windows[0]
            return (
                """
                        SELECT ticker, timestamp_minute, open, high, low, close
                        FROM live_candles_1m
                        WHERE ticker = ANY(%s)
                          AND timestamp_minute >= NOW() - make_interval(mins => %s)
                        ORDER BY ticker, timestamp_minute ASC
                    """,
                (tickers, single_window),
            )
        return (
            """
                        WITH asset_windows AS (
                            SELECT ticker, NOW() - make_interval(mins => lookback_mins) AS cutoff_ts
                            FROM unnest(%s::text[], %s::int[]) AS t(ticker, lookback_mins)
                        )
                        SELECT c.ticker, c.timestamp_minute, c.open, c.high, c.low, c.close
                        FROM live_candles_1m c
                        JOIN asset_windows w ON c.ticker = w.ticker
                        WHERE c.timestamp_minute >= w.cutoff_ts
                        ORDER BY c.ticker, c.timestamp_minute ASC
                    """,
            (tickers, windows),
        )

    @staticmethod
    def _candles_to_1m_dataframe(candle_rows: list) -> pd.DataFrame:
        """Convert raw (ts, o, h, l, c) tuples directly into a contiguous float64 UTC DataFrame."""
        if not candle_rows:
            empty_index = pd.DatetimeIndex([], tz="UTC", name="timestamp_minute")
            return pd.DataFrame(columns=["open", "high", "low", "close"], index=empty_index, dtype=np.float64)
        timestamps = pd.to_datetime([row[0] for row in candle_rows], utc=True).rename("timestamp_minute")
        ohlc = np.asarray(
            [(float(row[1]), float(row[2]), float(row[3]), float(row[4])) for row in candle_rows],
            dtype=np.float64,
        )
        df_1m = pd.DataFrame(ohlc, index=timestamps, columns=["open", "high", "low", "close"])
        del timestamps, ohlc
        return df_1m

    @staticmethod
    def _normalize_resample_rule(timeframe: str) -> str:
        """Normalize strategy timeframe tokens into non-deprecated pandas resample offsets."""
        if not timeframe or not isinstance(timeframe, str) or not timeframe.strip():
            raise ValueError(f"timeframe must be a non-empty string, got {timeframe!r}")
        tf_clean = timeframe.strip().lower()
        if tf_clean.endswith("m"):
            return f"{tf_clean[:-1]}min"
        return tf_clean

    @staticmethod
    def _run_strategy_worker(
        strat_info: Any,
        df_aggregated: pd.DataFrame,
        overrides: Any,
        asset: str,
        initial_capital_bucket: float,
        timeframe: str,
    ) -> Tuple[Any, Optional[Exception]]:
        """Thread-safe wrapper for strategy run_function (stateless computation)."""
        try:
            run_result = strat_info.run_function(
                data=df_aggregated,
                symbol=asset,
                overrides=overrides,
                initial_capital=initial_capital_bucket,
                timeframe_minutes=timeframe,
                compute_full_metrics=False,
            )
            return run_result, None
        except Exception as e:
            return None, e

    @staticmethod
    def _build_strategy_cache_key(
        strategy_name: str,
        asset: str,
        timeframe: str,
        indicator_params: Any,
    ) -> Tuple[str, str, str, str]:
        """Build a collision-free cache key per strategy, asset, timeframe, and params."""
        params_sig = json.dumps(indicator_params or {}, sort_keys=True, default=str)
        return (strategy_name, asset.lower(), timeframe, params_sig)

    @staticmethod
    def _build_live_bar(last_closed_bar: Any, current_price: Decimal) -> dict:
        """Return a coherent live OHLC bar anchored on the last closed bar."""
        live_bar_dict = last_closed_bar.to_dict()
        live_close = float(current_price)
        live_bar_dict["close"] = live_close
        live_bar_dict["high"] = max(
            float(live_bar_dict.get("high", live_close)), live_close
        )
        live_bar_dict["low"] = min(
            float(live_bar_dict.get("low", live_close)), live_close
        )
        live_bar_dict["timestamp"] = datetime.now(timezone.utc)
        return live_bar_dict

    @staticmethod
    def _extract_bar_signals(run_result: Any, last_closed_time: Any) -> Tuple[bool, bool]:
        """Extract (long_entry, long_exit) booleans for last_closed_time without retaining run_result."""
        result_bars = run_result.bars
        last_closed_result = result_bars.loc[last_closed_time]
        return (
            bool(last_closed_result.get("long_entry", False)),
            bool(last_closed_result.get("long_exit", False)),
        )

    def _record_strategy_outcome(
        self,
        config_id: int,
        cache_key: Tuple[str, str, str, str],
        last_closed_time: Any,
        run_result: Any,
        strat_err: Optional[Exception],
        parallel_results: Dict[int, Tuple[Optional[Tuple[bool, bool]], Optional[Exception]]],
    ) -> None:
        """Extract bar signals immediately and cache only lightweight booleans."""
        if strat_err is not None or run_result is None:
            parallel_results[config_id] = (None, strat_err)
            return

        try:
            signals = self._extract_bar_signals(run_result, last_closed_time)
        except Exception as extract_err:
            parallel_results[config_id] = (None, extract_err)
            return
        finally:
            del run_result

        parallel_results[config_id] = (signals, None)
        # Replace in-place so stale bar timestamps never accumulate in RAM
        if cache_key in self._strategy_result_cache:
            del self._strategy_result_cache[cache_key]
        self._strategy_result_cache[cache_key] = (last_closed_time, signals)
        while len(self._strategy_result_cache) > _STRATEGY_CACHE_MAX_ENTRIES:
            oldest_key = next(iter(self._strategy_result_cache))
            del self._strategy_result_cache[oldest_key]

    def _maybe_reset_exit_rules(self, sim_key: tuple, position_id: Any, broker: Any) -> bool:
        """Réinitialise les règles de sortie à état lors d'un changement de position.

        Les règles à état (trailing stop, stop de sécurité, échelles) ne sont
        évaluées qu'avec une position ouverte : leur mémoire n'est donc jamais
        remise à zéro par le chemin « position à plat » et survivrait à la
        clôture. L'identifiant de la position (``paper_positions.id``) sert de
        frontière ; le broker et ses règles étant mis en cache par couple
        (stratégie, actif, timeframe).

        Returns:
            True si une réinitialisation a été effectuée.
        """
        if self._exit_rule_position_ids.get(sim_key) == position_id:
            return False
        orchestrator = getattr(broker, "exit_orchestrator", None)
        if orchestrator is not None:
            orchestrator.reset()
        self._exit_rule_position_ids[sim_key] = position_id
        return True

    def evaluate_and_execute_strategies(self, conn: Any) -> None:
        """Run one evaluation cycle and always attempt to flush buffered logs."""
        try:
            self._evaluate_and_execute_strategies_impl(conn)
        except BaseException:
            try:
                conn.rollback()
            except psycopg2.Error:
                logger.exception("[PaperTrader] Rollback failed while handling evaluation cycle error")
            raise
        finally:
            try:
                self._flush_evaluations(conn)
            except Exception:
                logger.exception("[PaperTrader] Error flushing evaluations during cycle finalization")

    def _evaluate_and_execute_strategies_impl(self, conn: Any) -> None:
        """
        Evaluate active strategy configurations on recent price history and execute trade signals.

        Performance-optimized (P6 instrumented):
        - SQL: timestamp range scan instead of ROW_NUMBER() window
        - Resampling cache: shared (ticker, timeframe) DataFrames
        - Strategy eval: configurable via PAPER_TRADER_EVAL_WORKERS (sequential default=1)
        - Batch status updates: single executemany + commit
        """
        t_cycle_start = time.monotonic()
        eval_workers = resolve_eval_workers()
        from backtest_engine.strategy_registry import StrategyRegistry
        from backtest_engine.live.connection import get_redis_client
        redis_client = get_redis_client()
        
        from backtest_engine.live.kill_switch import get_kill_switch_status

        kill_switch_status = get_kill_switch_status(redis_client)
        if kill_switch_status.suspended:
            logger.warning(
                "[SignalExecutor] Trading is suspended by Kill Switch. source=%s reason=%s",
                kill_switch_status.source,
                kill_switch_status.reason,
            )
            return

        # 1. Fetch active configurations
        with conn.cursor() as cur:
            cur.execute("""
                SELECT id, strategy_name, asset, timeframe, kelly_weight, 
                       initial_capital, initial_capital_bucket, max_capital_bucket, max_entry_price, indicator_params
                FROM paper_strategy_configs
                WHERE is_active = TRUE
            """)
            configs = cur.fetchall()
            
             # Fetch all active positions to avoid N+1 queries in the loop
            cur.execute("SELECT id, asset, strategy_name, qty, entry_price, timeframe, opened_at FROM paper_positions")
            positions_rows = cur.fetchall()
            active_positions = {
                (r[1].lower(), r[2], r[5]): (r[0], Decimal(str(r[3])), Decimal(str(r[4])))
                for r in positions_rows
            }
            # Separate dict for opened_at to avoid breaking tuple consumers (PTC, SELL, NAV)
            positions_opened_at: Dict[tuple, Optional[datetime]] = {
                (r[1].lower(), r[2], r[5]): r[6]
                for r in positions_rows
            }
            
            # Fetch balances to avoid N+1 and fetchone shifts in the loop
            cur.execute("SELECT source, paper_cash_balance, total_nav FROM paper_portfolio_balance")
            balance_rows = cur.fetchall()
            balances = {
                r[0]: (Decimal(str(r[1])), Decimal(str(r[2])))
                for r in balance_rows
            }
        t_after_prefetch = time.monotonic()
            
        # N-01: Filter configs and extract per-asset calendar lookback windows
        # A-07: Pre-compute is_market_open per asset (avoid duplicate calls in filter + loop)
        lookback_by_asset: Dict[str, int] = {}
        market_open_status: Dict[str, bool] = {}
        for config in configs:
            asset = config[2]
            if asset not in market_open_status:
                market_open_status[asset] = self.is_market_open(asset)
            if not market_open_status[asset]:
                continue
            asset_lower = asset.lower()
            tf_minutes = self._parse_timeframe_minutes(config[3])
            indicator_params_config = config[9] or {}
            min_bars = self._compute_min_bars_needed(
                indicator_params_config,
                strategy_name=config[1],
            )
            asset_lookback = max(
                2000,
                self._compute_calendar_lookback_minutes(
                    tf_minutes=tf_minutes,
                    min_bars=min_bars,
                    asset=asset,
                ),
            )
            prev_lookback = lookback_by_asset.get(asset_lower)
            if prev_lookback is None or asset_lookback > prev_lookback:
                lookback_by_asset[asset_lower] = asset_lookback

        # Batch fetch all 1m candles for active assets (P2: per-asset sargable range scan)
        candles_by_ticker: Dict[str, list] = {}
        if lookback_by_asset:
            try:
                candle_query, candle_params = self._build_candle_fetch_query(lookback_by_asset)
                with conn.cursor() as cur:
                    cur.execute(candle_query, candle_params)
                    all_candle_rows = cur.fetchall()
                
                for row in all_candle_rows:
                    if len(row) == 6:
                        ticker, timestamp_val, o, h, l, c = row
                    elif len(row) == 5:
                        logger.warning("[PaperTrader] Candle row has 5 columns (ticker missing) — please run tickercase migration (PT-02)")
                        ticker = configs[0][2].lower() if configs else "unknown"
                        timestamp_val, o, h, l, c = row
                    else:
                        logger.error("[PaperTrader] Unexpected candle row length %d, skipping", len(row))
                        continue
                    ticker_lower = ticker.lower()
                    if ticker_lower not in candles_by_ticker:
                        candles_by_ticker[ticker_lower] = []
                    candles_by_ticker[ticker_lower].append((timestamp_val, o, h, l, c))
                del all_candle_rows
            except psycopg2.Error as db_err:
                logger.exception("[PaperTrader] Database error batch fetching live_candles_1m")
        t_after_sql = time.monotonic()
            
        # P2-FIX: Batch-fetch all live prices via Redis MGET before the config loop
        # B5-FIX: Use pre-computed market_open_status instead of redundant is_market_open() calls
        live_prices_cache: Dict[str, Optional[Decimal]] = {}
        active_asset_list = list(set(c[2].lower() for c in configs if market_open_status.get(c[2], False)))
        if redis_client and active_asset_list:
            try:
                redis_price_keys = [f"price:{t}" for t in active_asset_list]
                redis_values = redis_client.mget(redis_price_keys)
                now_utc = datetime.now(timezone.utc)
                for ticker, val in zip(active_asset_list, redis_values):
                    if val is not None:
                        try:
                            data = json.loads(val)
                            price_val = Decimal(data["price"])
                            ts = datetime.fromisoformat(data["timestamp"])
                            if now_utc - ts <= timedelta(minutes=3):
                                live_prices_cache[ticker] = price_val
                        except Exception as parse_err:
                            logger.warning("[PaperTrader] Failed to parse Redis price for %s: %s", ticker, parse_err)
            except Exception:
                logger.warning("[PaperTrader] Redis mget error for live prices batch: %s", "timeout or connection issue")

        # P2: Per-cycle resampling cache — keyed by (ticker_lower, timeframe)
        _df_1m_cache: Dict[str, pd.DataFrame] = {}
        _resampling_cache: Dict[Tuple[str, str], Tuple[pd.DataFrame, pd.DataFrame]] = {}
        # P3: Batch status update accumulator — (run_status, warmup_progress_json, last_error, config_id)
        _status_updates: list[tuple] = []

        # ── P4: Pre-compute strategy evaluations ─────────────────────────────
        # Build list of configs that need run_function() evaluation
        _parallel_tasks: list[tuple] = []  # (config_id, strat_info, df_aggregated, overrides, asset, initial_capital_bucket, timeframe, last_closed_time, cache_key)
        _parallel_results: Dict[int, Tuple[Optional[Tuple[bool, bool]], Optional[Exception]]] = {}  # config_id -> ((long_entry, long_exit), error)
        # Pre-built data for configs that pass all pre-eval checks
        _config_precomputed: Dict[int, Tuple[pd.DataFrame, pd.DataFrame, pd.Timestamp]] = {}  # config_id -> (df_1m, df_aggregated, last_closed_time)
        # Tracks whether strategy signals were evaluated on a fresh closed bar for this config
        _signal_bar_by_config: Dict[int, Optional[pd.Timestamp]] = {}

        t_after_redis = time.monotonic()

        for config_id, strategy_name, asset, timeframe, kelly_weight, initial_capital, initial_capital_bucket, max_capital_bucket, max_entry_price, indicator_params in configs:
            indicator_params = indicator_params or {}
            # Determine active position status (O(1) local dict check) — needed for signal_type in logs below
            position_row = active_positions.get((asset.lower(), strategy_name, timeframe))
            has_position = position_row is not None
            
            # Check market hours — throttle MARKET_CLOSED logs off-session (30 min)
            # A-07: Use pre-computed market_open_status map
            closed_gate_key = (config_id, has_position)
            if not market_open_status.get(asset, False):
                if self._market_closed_log_gate.is_due(closed_gate_key):
                    self.log_evaluation(
                        strategy_name, asset, timeframe,
                        price=None, signal_type='EXIT' if has_position else 'ENTRY',
                        signal_triggered=False, status='MARKET_CLOSED',
                        fail_reason='Market is closed'
                    )
                    self._market_closed_log_gate.record(closed_gate_key)
                continue
            self._market_closed_log_gate.reset((config_id, False))
            self._market_closed_log_gate.reset((config_id, True))
                
            asset_lower = asset.lower()

            # Reuse already-converted 1m DataFrame for this asset before checking raw rows
            df_1m = _df_1m_cache.get(asset_lower)
            candle_rows = candles_by_ticker.get(asset_lower, []) if df_1m is None else []

            if df_1m is None and len(candle_rows) < 10:
                # Not enough history (Warmup)
                tf_minutes = self._parse_timeframe_minutes(timeframe)
                min_bars_needed = self._compute_min_bars_needed(
                    indicator_params,
                    strategy_name=strategy_name,
                )
                warmup_progress = {
                    "current_bars": 0,
                    "required_bars": min_bars_needed,
                    "progress_pct": 0.0,
                    "timeframe_minutes": tf_minutes,
                }
                # P3: Defer status update to batch flush
                _status_updates.append(('waiting_data', json.dumps(warmup_progress), None, config_id))
                self.log_evaluation(
                    strategy_name, asset, timeframe, 
                    price=None, signal_type='EXIT' if has_position else 'ENTRY', 
                    signal_triggered=False, status='WAITING_DATA', 
                    fail_reason='Not enough candle history'
                )
                continue

            # P2: Resampling cache — share (df_1m, df_aggregated) across configs with same (ticker, timeframe)
            resample_key = (asset_lower, timeframe)
            cached_resample = _resampling_cache.get(resample_key)
            if cached_resample is not None:
                df_1m, df_aggregated = cached_resample
            else:
                if df_1m is None:
                    # Convert directly to float64 UTC DataFrame once per asset and drop raw tuples
                    df_1m = self._candles_to_1m_dataframe(candle_rows)
                    _df_1m_cache[asset_lower] = df_1m
                    candles_by_ticker.pop(asset_lower, None)
                    del candle_rows

                # Resample to strategy's timeframe
                rule = self._normalize_resample_rule(timeframe)
                df_aggregated = df_1m.resample(rule).agg({
                    "open": "first",
                    "high": "max",
                    "low": "min",
                    "close": "last"
                }).dropna()
                df_aggregated["volume"] = 0.0  # dummy volume
                _resampling_cache[resample_key] = (df_1m, df_aggregated)
            
            # Calculate dynamic warmup period based on indicator parameters
            tf_minutes = self._parse_timeframe_minutes(timeframe)
            min_bars_needed = self._compute_min_bars_needed(
                indicator_params,
                strategy_name=strategy_name,
            )

            if len(df_aggregated) < min_bars_needed:
                warmup_progress = {
                    "current_bars": len(df_aggregated),
                    "required_bars": min_bars_needed,
                    "progress_pct": round(min(100.0, len(df_aggregated) / min_bars_needed * 100), 1),
                    "timeframe_minutes": tf_minutes,
                }
                # P3: Defer status update to batch flush
                _status_updates.append(('waiting_data', json.dumps(warmup_progress), None, config_id))
                self.log_evaluation(
                    strategy_name, asset, timeframe, 
                    price=None, signal_type='EXIT' if has_position else 'ENTRY', 
                    signal_triggered=False, status='WAITING_DATA', 
                    fail_reason='Not enough candle history'
                )
                continue
                
            # Get latest closed bar timestamp (before the still-forming bar)
            last_closed_time = df_aggregated.index[-2]

            new_closed_bar = self._last_eval_timestamps.get(config_id) != last_closed_time

            # Strategy signals are evaluated once per closed bar. Open positions
            # must still be processed every cycle so ExitRules (SL/TP/trailing)
            # react to intrabar moves without waiting for the next candle close.
            if not new_closed_bar:
                if not has_position:
                    continue
                _config_precomputed[config_id] = (df_1m, df_aggregated, last_closed_time)
                _parallel_results[config_id] = ((False, False), None)
                _signal_bar_by_config[config_id] = None
                continue

            # P4: Queue for strategy evaluation
            try:
                strat_info = StrategyRegistry.get(strategy_name)

                # A-03/A-04: Check lightweight boolean cache for (strategy, asset, tf, params)
                cache_key = self._build_strategy_cache_key(
                    strategy_name, asset, timeframe, indicator_params,
                )
                cached = self._strategy_result_cache.get(cache_key)
                if cached is not None and cached[0] == last_closed_time:
                    # Cache hit — store precomputed boolean signals directly
                    _parallel_results[config_id] = (cached[1], None)
                    _config_precomputed[config_id] = (df_1m, df_aggregated, last_closed_time)
                    _signal_bar_by_config[config_id] = last_closed_time
                    logger.debug("[SignalExecutor] Cache hit for %s/%s @ %s", asset, timeframe, last_closed_time)
                else:
                    # Parse config overrides and queue for evaluation
                    overrides = strat_info.overrides_from_mapping_function(indicator_params)
                    _parallel_tasks.append((
                        config_id, strat_info, df_aggregated, overrides,
                        asset, float(initial_capital_bucket), timeframe, last_closed_time, cache_key,
                    ))
                    _config_precomputed[config_id] = (df_1m, df_aggregated, last_closed_time)
                    _signal_bar_by_config[config_id] = last_closed_time
            except Exception as strat_err:
                logger.exception(f"[PaperTrader] Error preparing strategy {strategy_name} for {asset}")
                # P3: Defer status update to batch flush
                _status_updates.append(('error', None, str(strat_err), config_id))
                self.log_evaluation(
                    strategy_name, asset, timeframe, 
                    price=None, signal_type='EXIT' if has_position else 'ENTRY', 
                    signal_triggered=False, status='ERROR', 
                    fail_reason=str(strat_err)
                )
                continue

        t_after_preprocess = time.monotonic()

        # ── P4: Execute strategy run_function() calls (sequential by default on 512MiB) ──
        _ran_strategy_evals = bool(_parallel_tasks)
        if _parallel_tasks:
            max_workers = min(eval_workers, len(_parallel_tasks))
            if max_workers <= 1:
                for task in _parallel_tasks:
                    config_id_f, strat_info_f, df_agg_f, overrides_f, asset_f, cap_f, tf_f, last_closed_time_f, cache_key_f = task
                    run_result, strat_err = self._run_strategy_worker(
                        strat_info_f, df_agg_f, overrides_f, asset_f, cap_f, tf_f,
                    )
                    self._record_strategy_outcome(
                        config_id_f, cache_key_f, last_closed_time_f,
                        run_result, strat_err, _parallel_results,
                    )
            else:
                with ThreadPoolExecutor(max_workers=max_workers) as pool:
                    futures = {
                        pool.submit(
                            self._run_strategy_worker,
                            task[1],   # strat_info
                            task[2],   # df_aggregated
                            task[3],   # overrides
                            task[4],   # asset
                            task[5],   # initial_capital_bucket
                            task[6],   # timeframe
                        ): task
                        for task in _parallel_tasks
                    }
                    for future in as_completed(futures):
                        task = futures[future]
                        config_id_f = task[0]
                        last_closed_time_f = task[7]
                        cache_key_f = task[8]
                        try:
                            run_result, strat_err = future.result()
                        except Exception as exec_err:
                            run_result, strat_err = None, exec_err
                        self._record_strategy_outcome(
                            config_id_f, cache_key_f, last_closed_time_f,
                            run_result, strat_err, _parallel_results,
                        )
            StrategyRegistry.clear_loaded_feature_caches()

        t_after_strat_eval = time.monotonic()

        # ── Sequential post-processing: signal extraction + trade execution ──
        for config_id, strategy_name, asset, timeframe, kelly_weight, initial_capital, initial_capital_bucket, max_capital_bucket, max_entry_price, indicator_params in configs:
            indicator_params = indicator_params or {}
            position_row = active_positions.get((asset.lower(), strategy_name, timeframe))
            has_position = position_row is not None

            # Skip configs that were filtered out during pre-processing
            if config_id not in _config_precomputed:
                continue

            df_1m, df_aggregated, last_closed_time = _config_precomputed[config_id]
            last_closed_bar = df_aggregated.loc[last_closed_time]
            source = 'trading212'

            # Retrieve parallel evaluation result
            parallel_result = _parallel_results.get(config_id)
            if parallel_result is None:
                continue  # Should not happen, but defensive guard

            signals, strat_err = parallel_result
            if strat_err is not None or signals is None:
                logger.exception(f"[PaperTrader] Error running strategy {strategy_name} for {asset}: {strat_err}")
                # P3: Defer status update to batch flush
                _status_updates.append(('error', None, str(strat_err), config_id))
                self.log_evaluation(
                    strategy_name, asset, timeframe, 
                    price=None, signal_type='EXIT' if has_position else 'ENTRY', 
                    signal_triggered=False, status='ERROR', 
                    fail_reason=str(strat_err)
                )
                continue

            long_entry_signal, long_exit_signal = signals

            # P3: Defer status update to batch flush
            _status_updates.append(('active', None, None, config_id))

            # Fetch current live price (P2-FIX: pre-batched Redis mget cache first, then Postgres)
            current_price = live_prices_cache.get(asset.lower())
            now_utc = datetime.now(timezone.utc)
            price_age_s = None
            price_row = None
            if current_price is None:
                with conn.cursor() as cur:
                    cur.execute("SELECT price, updated_at FROM live_prices WHERE ticker = %s", (asset.lower(),))
                    price_row = cur.fetchone()
                    if price_row:
                        price_val = Decimal(str(price_row[0]))
                        updated_at = price_row[1]
                        if updated_at:
                            if updated_at.tzinfo is None:
                                updated_at = updated_at.replace(tzinfo=timezone.utc)
                            age = now_utc - updated_at
                            price_age_s = age.total_seconds()
                            if age <= timedelta(minutes=3):
                                current_price = price_val
                            else:
                                logger.error(f"[PaperTrader] Postgres price for {asset} is stale (age: {price_age_s}s). Ignoring.")
            if current_price is None:
                if price_row is None:
                    fail_reason = 'No price in database'
                elif price_age_s is None:
                    fail_reason = 'No fresh price available (updated_at missing)'
                else:
                    fail_reason = f'No fresh price available (age: {price_age_s:.0f}s)'
                self.log_evaluation(
                    strategy_name, asset, timeframe,
                    price=None, signal_type='EXIT' if has_position else 'ENTRY',
                    signal_triggered=False, status='WAITING_DATA',
                    fail_reason=fail_reason
                )
                continue

            # A fresh price is available: only now consume the closed-bar signal.
            signal_bar = _signal_bar_by_config.get(config_id)
            if signal_bar is not None:
                self._last_eval_timestamps[config_id] = signal_bar
                
            if not has_position:
                # Evaluate Entry (Long Only)
                if long_entry_signal:
                    # Check maximum entry price rule (EX-03: dynamic MEP with static fallback)
                    buffer_pct = float(indicator_params.get("max_entry_price_buffer_pct", 0.30))
                    try:
                        cap, cap_mode = resolve_max_entry_price(
                            df_1m=df_1m,
                            static_max=Decimal(str(max_entry_price)),
                            buffer_pct=buffer_pct,
                            now_utc=now_utc,
                            asset=asset,
                        )
                    except (ValueError, KeyError, TypeError) as guard_err:
                        logger.exception("[PaperTrader] MEP guard error for %s — fallback static", asset)
                        cap, cap_mode = Decimal(str(max_entry_price)), "static_fallback"
                    if current_price > cap:
                        logger.info(
                            "[PaperTrader] Entry rejected for %s: price (%s) exceeds max_entry_price cap=%s (mode=%s, buffer=%.2f%%)",
                            asset, current_price, cap, cap_mode, buffer_pct * 100,
                        )
                        self.log_evaluation(
                            strategy_name, asset, timeframe,
                            price=current_price, signal_type='ENTRY',
                            signal_triggered=True, status='REJECTED',
                            fail_reason=f'Price {current_price} > cap {cap} (mode={cap_mode})',
                            details={
                                "price": float(current_price),
                                "cap": float(cap),
                                "mode": cap_mode,
                                "buffer_pct": buffer_pct,
                            }
                        )
                        continue

                    # EX-04: ATR Gate — block entry when volatility is abnormally low
                    if bool(indicator_params.get("atr_gate_enabled", True)):
                        atr_blocked: Optional[bool] = None
                        try:
                            atr_blocked = is_entry_blocked_by_atr_gate(
                                df_aggregated.iloc[:-1],
                                atr_length=int(indicator_params.get("atr_gate_length", 14)),
                                lookback=int(indicator_params.get("atr_gate_lookback", 100)),
                                percentile=float(indicator_params.get("atr_gate_percentile", 25.0)),
                                min_bars=int(indicator_params.get("atr_gate_min_bars", 20)),
                            )
                        except (ValueError, KeyError, TypeError) as atr_err:
                            logger.exception("[PaperTrader] ATR gate error for %s — fail-open", asset)
                            atr_blocked = None
                        if atr_blocked is True:
                            self.log_evaluation(
                                strategy_name, asset, timeframe,
                                price=current_price, signal_type='ENTRY',
                                signal_triggered=True, status='REJECTED',
                                fail_reason='ATR gate: volatility below percentile threshold',
                                details={
                                    "gate": "atr_gate",
                                    "price": float(current_price),
                                }
                            )
                            continue
                        if atr_blocked is None:
                            logger.info("[PaperTrader] ATR gate fail-open for %s (insufficient data)", asset)
                        
                    # Calculate quantity to buy
                    # First fetch total portfolio NAV and cash balance from loaded balances
                    balance_row = balances.get(source)
                    if not balance_row:
                        continue
                    cash_balance = balance_row[0]
                    total_nav = balance_row[1]
                    
                    # Kelly sizing: notional value = NAV * kelly_weight
                    kelly_size_cash = total_nav * Decimal(str(kelly_weight))
                    
                    # Capital allocated = min(Kelly Size, cash_balance, initial_capital_bucket, max_capital_bucket)
                    allocated_cash = min(
                        kelly_size_cash,
                        cash_balance,
                        Decimal(str(initial_capital_bucket)),
                        Decimal(str(max_capital_bucket))
                    )
                    if allocated_cash <= 0:
                        self.log_evaluation(
                            strategy_name, asset, timeframe,
                            price=current_price, signal_type='ENTRY',
                            signal_triggered=True, status='REJECTED',
                            fail_reason=f'Kelly size ({kelly_size_cash}) or cash availability ({cash_balance}) results in zero qty',
                            details={
                                "kelly_size": float(kelly_size_cash),
                                "cash_balance": float(cash_balance),
                                "initial_capital_bucket": float(initial_capital_bucket)
                            }
                        )
                        continue
                        
                    if current_price is None or current_price <= Decimal("0"):
                        logger.warning(f"[PaperTrader] Invalid current_price for {asset} on {strategy_name}: {current_price}")
                        self.log_evaluation(
                            strategy_name, asset, timeframe,
                            price=current_price, signal_type='ENTRY',
                            signal_triggered=True, status='FAILED',
                            fail_reason=f'Invalid price: {current_price}'
                        )
                        continue

                    qty = allocated_cash / current_price
                    # Handle fractional precision without ever rounding an order upward
                    qty_precision = indicator_params.get("quantity_precision", 6)
                    qty = self._round_qty_down(qty, qty_precision)
                    if qty <= 0:
                        self.log_evaluation(
                            strategy_name, asset, timeframe,
                            price=current_price, signal_type='ENTRY',
                            signal_triggered=True, status='REJECTED',
                            fail_reason='Kelly size or cash availability results in zero qty after precision rounding',
                            details={
                                "allocated_cash": float(allocated_cash),
                                "qty_before_round": float(allocated_cash / current_price),
                                "qty_precision": qty_precision
                            }
                        )
                        continue
                        
                    # Trading 212 commission is 0.0000% (AGENTS.md §2.2)
                    actual_cost = qty * current_price
                    total_buy_cost = actual_cost

                    if total_buy_cost > cash_balance:
                        # Safety adjust to available cash
                        qty = cash_balance / current_price
                        qty = self._round_qty_down(qty, qty_precision)
                        actual_cost = qty * current_price
                        total_buy_cost = actual_cost
                        if qty <= 0:
                            self.log_evaluation(
                                strategy_name, asset, timeframe,
                                price=current_price, signal_type='ENTRY',
                                signal_triggered=True, status='REJECTED',
                                fail_reason='Kelly size or cash availability results in zero qty after precision rounding',
                                details={
                                    "cash_balance": float(cash_balance),
                                    "qty_precision": qty_precision
                                }
                            )
                            continue
                    # Pre-Trade Controls check (aggregate all strategies on this asset)
                    try:
                        from backtest_engine.live.controls import PreTradeController
                        ptc = PreTradeController()
                        current_qty = self._aggregate_asset_qty(active_positions, asset)
                        ptc.check_limits(
                            ticker=asset,
                            quantity=qty,
                            price=current_price,
                            current_nav=total_nav,
                            current_position_qty=current_qty,
                            reference_price=Decimal(str(last_closed_bar["close"]))
                        )
                    except Exception as ptce:
                        logger.error(f"[PaperTrader] BUY Order REJECTED by Pre-Trade Controls for {asset} on {strategy_name}: {ptce}")
                        self.log_evaluation(
                            strategy_name, asset, timeframe,
                            price=current_price, signal_type='ENTRY',
                            signal_triggered=True, status='REJECTED',
                            fail_reason=f"Pre-Trade Controls Check Failed: {str(ptce)}",
                            details={
                                "qty": float(qty),
                                "price": float(current_price),
                                "current_qty": float(current_qty),
                                "nav": float(total_nav)
                            }
                        )
                        continue

                    kill_switch_reason = self._kill_switch_block_reason()
                    if kill_switch_reason:
                        self.log_evaluation(
                            strategy_name, asset, timeframe,
                            price=current_price, signal_type='ENTRY',
                            signal_triggered=True, status='REJECTED',
                            fail_reason=f"Kill Switch suspended trading ({kill_switch_reason})",
                        )
                        self._last_eval_timestamps.pop(config_id, None)
                        continue

                    # Execute BUY
                    if self._routing_enabled():
                        service = self._get_order_service()
                        if service is None:
                            logger.error("[PaperTrader] T212 client is missing while T212_PAPER_ROUTING_ENABLED is true")
                            self.log_evaluation(
                                strategy_name, asset, timeframe,
                                price=current_price, signal_type='ENTRY',
                                signal_triggered=True, status='FAILED',
                                fail_reason="T212 client is uninitialized"
                            )
                            continue
                        try:
                            t212_ticker = self.t212_resolver.resolve(asset)
                            outcome = service.submit_order(
                                conn,
                                side="BUY",
                                asset=asset,
                                broker_ticker=t212_ticker,
                                strategy_name=strategy_name,
                                timeframe=timeframe,
                                quantity=qty,
                                price=current_price,
                                reference_price=Decimal(str(last_closed_bar["close"])),
                            )
                        except Exception as e:
                            logger.exception(f"[PaperTrader] Routed BUY execution error for {asset}")
                            self._last_eval_timestamps.pop(config_id, None)
                            self.log_evaluation(
                                strategy_name, asset, timeframe,
                                price=current_price, signal_type='ENTRY',
                                signal_triggered=True, status='FAILED',
                                fail_reason=f"T212 API Order Error: {_extract_t212_error_detail(e)}"
                            )
                            continue

                        if outcome.cash_balance is not None:
                            balances[source] = (
                                outcome.cash_balance,
                                outcome.total_nav if outcome.total_nav is not None else total_nav,
                            )
                        if outcome.position_id is not None and outcome.position_qty > 0:
                            active_positions[(asset.lower(), strategy_name, timeframe)] = (
                                outcome.position_id,
                                outcome.position_qty,
                                outcome.position_entry_price or current_price,
                            )

                        if outcome.status in ("FILLED", "PARTIAL") and outcome.applied_qty > 0:
                            if redis_client:
                                try:
                                    redis_client.delete(f"perf_metrics:{asset.lower()}")
                                except Exception as re_err:
                                    logger.warning(f"[PaperTrader] Failed to clear metrics cache for {asset} on BUY: {re_err}")
                            self.log_evaluation(
                                strategy_name, asset, timeframe,
                                price=outcome.fill_price or current_price,
                                signal_type='ENTRY',
                                signal_triggered=True,
                                status='EXECUTED',
                                fail_reason=None if outcome.status == "FILLED" else (outcome.error or "Partial fill"),
                                details={
                                    "qty": float(outcome.applied_qty),
                                    "broker_filled_qty": float(outcome.filled_qty),
                                    "cost": float(outcome.applied_qty * (outcome.fill_price or current_price)),
                                    "broker_order_id": outcome.broker_order_id,
                                    "intent_id": outcome.intent_id,
                                    "partial": outcome.status == "PARTIAL",
                                    "indicator_values": {},
                                },
                            )
                        elif outcome.status == "PENDING":
                            self.log_evaluation(
                                strategy_name, asset, timeframe,
                                price=current_price, signal_type='ENTRY',
                                signal_triggered=True, status='PENDING',
                                fail_reason="Broker order submitted; waiting for fill confirmation",
                                details={
                                    "intent_id": outcome.intent_id,
                                    "broker_order_id": outcome.broker_order_id,
                                },
                            )
                        else:
                            if outcome.status == "FAILED":
                                self._last_eval_timestamps.pop(config_id, None)
                            self.log_evaluation(
                                strategy_name, asset, timeframe,
                                price=current_price, signal_type='ENTRY',
                                signal_triggered=True,
                                status='FAILED',
                                fail_reason=outcome.error or f"Broker order not filled ({outcome.status})",
                                details={
                                    "intent_id": outcome.intent_id,
                                    "broker_order_id": outcome.broker_order_id,
                                    "status": outcome.status,
                                },
                            )
                        continue

                    try:
                        with conn.cursor() as cur:
                            # Lock and re-read the live cash balance before committing a BUY
                            cur.execute("SELECT paper_cash_balance FROM paper_portfolio_balance WHERE source = %s FOR UPDATE", (source,))
                            locked_cash_row = cur.fetchone()
                            locked_cash = Decimal(str(locked_cash_row[0])) if locked_cash_row else Decimal("0")
                            if total_buy_cost > locked_cash:
                                conn.rollback()
                                self.log_evaluation(
                                    strategy_name, asset, timeframe,
                                    price=current_price, signal_type='ENTRY',
                                    signal_triggered=True, status='REJECTED',
                                    fail_reason=(
                                        f"Insufficient cash under lock: required={total_buy_cost}, "
                                        f"available={locked_cash}"
                                    ),
                                )
                                continue

                            # 1. Insert position with RETURNING id for intra-cycle dedup (P1-FIX)
                            cur.execute("""
                                INSERT INTO paper_positions (asset, strategy_name, timeframe, qty, entry_price, current_price, pnl, updated_at, opened_at)
                                VALUES (%s, %s, %s, %s, %s, %s, 0, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
                                RETURNING id
                            """, (asset, strategy_name, timeframe, qty, current_price, current_price))
                            new_pos_id = cur.fetchone()[0]
                            
                            # 2. Deduct cash and allocate the committed capital
                            cur.execute("""
                                UPDATE paper_portfolio_balance 
                                SET paper_cash_balance = paper_cash_balance - %s, 
                                    allocated_balance = allocated_balance + %s,
                                    last_updated = CURRENT_TIMESTAMP
                                WHERE source = %s
                            """, (total_buy_cost, actual_cost, source))
                            
                            # 3. Log transaction
                            cur.execute("""
                                INSERT INTO paper_transactions (asset, strategy_name, action, qty, price, total_value, timestamp)
                                VALUES (%s, %s, 'BUY', %s, %s, %s, CURRENT_TIMESTAMP)
                            """, (asset, strategy_name, qty, current_price, total_buy_cost))
                            
                        conn.commit()
                        # P1-FIX: Inject new position into local state to prevent intra-cycle duplicates
                        active_positions[(asset.lower(), strategy_name, timeframe)] = (new_pos_id, qty, current_price)
                        balances[source] = (max(Decimal("0"), locked_cash - total_buy_cost), total_nav)
                        if redis_client:
                            try:
                                redis_client.delete(f"perf_metrics:{asset.lower()}")
                            except Exception as re_err:
                                logger.warning(f"[PaperTrader] Failed to clear metrics cache for {asset} on BUY: {re_err}")
                        logger.info(f"[PaperTrader] Executed virtual BUY for {asset} ({strategy_name}): {qty} units @ {current_price} € (Cost: {actual_cost} €)")
                        
                        self.log_evaluation(
                            strategy_name, asset, timeframe, 
                            price=current_price, signal_type='ENTRY', 
                            signal_triggered=True, status='EXECUTED', 
                            fail_reason=None,
                            details={
                                "qty": float(qty),
                                "cost": float(actual_cost),
                                "indicator_values": {}
                            }
                        )
                    except psycopg2.Error as db_err:
                        logger.exception("[PaperTrader] Database error executing BUY")
                        conn.rollback()
                        self.log_evaluation(
                            strategy_name, asset, timeframe, 
                            price=current_price, signal_type='ENTRY', 
                            signal_triggered=True, status='ERROR', 
                            fail_reason=f"Database error executing BUY: {db_err}"
                        )
                else:
                    self.log_evaluation(
                        strategy_name, asset, timeframe, 
                        price=current_price, signal_type='ENTRY', 
                        signal_triggered=False, status='NO_SIGNAL', 
                        fail_reason='No long entry signal generated',
                        details={
                            "indicator_values": {}
                        }
                    )
            else:
                # Evaluate Exit
                pos_id, qty, entry_price = position_row
                qty = Decimal(str(qty))
                entry_price = Decimal(str(entry_price))
                
                # Check exit triggers
                trigger_exit = False
                exit_reason = ""
                mhp_block: Optional[dict] = None
                
                # 1. Check strategy's custom long_exit signal (EX-05b: with MHP guard for inverse signals only)
                if long_exit_signal:
                    min_bars = int(indicator_params.get("min_holding_bars", 3))
                    opened_at = positions_opened_at.get((asset.lower(), strategy_name, timeframe))
                    if min_bars > 0 and is_exit_blocked_by_mhp(
                        df_aggregated.index, opened_at, last_closed_time, min_bars,
                    ):
                        bars_since = count_bars_since_entry(df_aggregated.index, opened_at, last_closed_time)
                        mhp_block = {"bars_since": bars_since, "min_bars": min_bars}
                    else:
                        trigger_exit = True
                        exit_reason = "Strategy Exit Signal"
                    
                # 2. Check Broker ExitRules (fixed/net brackets, trailing stops, safety stops)
                if not trigger_exit:
                    from backtest_engine.broker import BrokerSimulator, BrokerConfig, Position as BrokerPosition

                    sim_key = self._build_strategy_cache_key(
                        strategy_name, asset, timeframe, indicator_params
                    )
                    cached_broker = self._broker_simulators.get(sim_key)

                    # A-05: Reuse broker + exit orchestrator if already cached, only update dynamic fields
                    if cached_broker is None:
                        broker_config = BrokerConfig(
                            account_currency=indicator_params.get("account_currency", "EUR"),
                            asset_currency=indicator_params.get("asset_currency", "EUR"),
                            point_value=indicator_params.get("point_value", 1.0)
                        )
                        broker = BrokerSimulator(broker_config)
                        exit_rules = []

                        use_bracket = indicator_params.get("use_net_bracket_exits", False) or indicator_params.get("enable_stop_loss", False) or indicator_params.get("enable_take_profit", False)
                        if use_bracket:
                            from backtest_engine.broker import NetBracketExitRule
                            tp = indicator_params.get("take_profit_pct") if indicator_params.get("enable_take_profit") else indicator_params.get("take_profit_net_percent")
                            sl = indicator_params.get("stop_loss_pct") if indicator_params.get("enable_stop_loss") else indicator_params.get("stop_loss_net_percent")
                            exit_rules.append(NetBracketExitRule(broker, tp_pct=tp, sl_pct=sl))
                        if indicator_params.get("enable_trailing_stop", False):
                            from backtest_engine.broker import TrailingStopExitRule
                            exit_rules.append(TrailingStopExitRule(
                                broker,
                                trail_profit_pct=indicator_params.get("trail_profit_pct", 0.5),
                                trail_loss_pct=indicator_params.get("trail_loss_pct", 0.5),
                            ))
                        if indicator_params.get("use_safety_stop", False):
                            from backtest_engine.broker import SafetyStopExitRule
                            exit_rules.append(SafetyStopExitRule(
                                broker,
                                applies_to=indicator_params.get("safety_stop_applies_to", "Both"),
                                mode=indicator_params.get("safety_stop_mode", "Net loss only"),
                                max_loss_mode=indicator_params.get("safety_max_net_loss_mode", "Cash amount"),
                                max_loss_cash=indicator_params.get("safety_max_net_loss_cash"),
                                max_loss_pct=indicator_params.get("safety_max_net_loss_percent"),
                                max_bars=indicator_params.get("safety_max_bars_in_trade", 0),
                            ))

                        if exit_rules:
                            from backtest_engine.broker import ExitOrchestrator
                            broker.exit_orchestrator = ExitOrchestrator(exit_rules)
                        else:
                            broker.exit_orchestrator = None
                        self._broker_simulators[sim_key] = (broker, exit_rules)
                    else:
                        broker, exit_rules = cached_broker
                        # Re-apply shared broker reference on cached rules (they hold a ref to the old broker)
                        if exit_rules:
                            for rule in exit_rules:
                                rule.broker = broker
                            broker.exit_orchestrator = broker.exit_orchestrator or broker.__dict__.get('exit_orchestrator')

                    # Update dynamic per-cycle fields on the (shared) broker instance
                    from backtest_engine.broker import _OpenPositionEntry
                    broker.cash = float(qty * entry_price)
                    opened_at = positions_opened_at.get((asset.lower(), strategy_name, timeframe))
                    broker._open_entry = _OpenPositionEntry(
                        timestamp=opened_at or last_closed_time,
                        order_id="dummy_entry",
                        remaining_commission=0.0
                    )
                    broker.position = BrokerPosition(signed_quantity=float(qty), average_price=float(entry_price))
                    self._maybe_reset_exit_rules(sim_key, pos_id, broker)

                    if exit_rules:
                        # Evaluate exactly once per cycle on a coherent live bar so
                        # ExitRules react intrabar and stateful counters advance once.
                        live_bar_dict = self._build_live_bar(last_closed_bar, current_price)
                        live_bar_dict["bar_id"] = last_closed_time

                        action = broker.exit_orchestrator.evaluate(live_bar_dict, broker.position)
                        if action:
                            trigger_exit = True
                            exit_reason = f"{action.rule_name}: {action.comment}"
                            
                if trigger_exit:
                    # Pre-Trade Controls check
                    try:
                        from backtest_engine.live.controls import PreTradeController
                        ptc = PreTradeController()
                        
                        # Fetch total portfolio NAV for PTC validation from loaded balances
                        balance_row = balances.get(source)
                        total_nav = balance_row[1] if balance_row else Decimal("0.0")
                        aggregate_qty = self._aggregate_asset_qty(active_positions, asset)

                        ptc.check_limits(
                            ticker=asset,
                            quantity=-qty,  # Negative for sell/exit
                            price=current_price,
                            current_nav=total_nav,
                            current_position_qty=aggregate_qty,
                            reference_price=Decimal(str(last_closed_bar["close"]))
                        )
                    except Exception as ptce:
                        logger.error(f"[PaperTrader] SELL Order REJECTED by Pre-Trade Controls for {asset} on {strategy_name}: {ptce}")
                        self.log_evaluation(
                            strategy_name, asset, timeframe,
                            price=current_price, signal_type='EXIT',
                            signal_triggered=True, status='REJECTED',
                            fail_reason=f"Pre-Trade Controls Check Failed: {str(ptce)}",
                            details={
                                "qty": float(-qty),
                                "price": float(current_price),
                                "current_qty": float(aggregate_qty),
                                "nav": float(total_nav)
                            }
                        )
                        continue

                    kill_switch_reason = self._kill_switch_block_reason()
                    if kill_switch_reason:
                        self.log_evaluation(
                            strategy_name, asset, timeframe,
                            price=current_price, signal_type='EXIT',
                            signal_triggered=True, status='REJECTED',
                            fail_reason=f"Kill Switch suspended trading ({kill_switch_reason})",
                        )
                        self._last_eval_timestamps.pop(config_id, None)
                        continue

                    # Execute SELL
                    if self._routing_enabled():
                        service = self._get_order_service()
                        if service is None:
                            logger.error("[PaperTrader] T212 client is missing while T212_PAPER_ROUTING_ENABLED is true")
                            self.log_evaluation(
                                strategy_name, asset, timeframe,
                                price=current_price, signal_type='EXIT',
                                signal_triggered=True, status='FAILED',
                                fail_reason="T212 client is uninitialized",
                                details={
                                    "qty": float(qty),
                                    "entry_price": float(entry_price),
                                    "current_price": float(current_price)
                                }
                            )
                            continue
                        try:
                            t212_ticker = self.t212_resolver.resolve(asset)
                            outcome = service.submit_order(
                                conn,
                                side="SELL",
                                asset=asset,
                                broker_ticker=t212_ticker,
                                strategy_name=strategy_name,
                                timeframe=timeframe,
                                quantity=qty,
                                price=current_price,
                                reference_price=Decimal(str(last_closed_bar["close"])),
                                exit_reason=exit_reason,
                            )
                        except Exception as e:
                            logger.exception(f"[PaperTrader] Routed SELL execution error for {asset}")
                            self._last_eval_timestamps.pop(config_id, None)
                            self.log_evaluation(
                                strategy_name, asset, timeframe,
                                price=current_price, signal_type='EXIT',
                                signal_triggered=True, status='FAILED',
                                fail_reason=f"T212 API Order Error: {_extract_t212_error_detail(e)}",
                                details={
                                    "qty": float(qty),
                                    "entry_price": float(entry_price),
                                    "current_price": float(current_price)
                                }
                            )
                            continue

                        if outcome.cash_balance is not None:
                            balances[source] = (
                                outcome.cash_balance,
                                outcome.total_nav if outcome.total_nav is not None else total_nav,
                            )

                        if outcome.status in ("FILLED", "PARTIAL") and outcome.applied_qty > 0:
                            if outcome.position_id is not None and outcome.position_qty > 0:
                                active_positions[(asset.lower(), strategy_name, timeframe)] = (
                                    outcome.position_id,
                                    outcome.position_qty,
                                    outcome.position_entry_price or entry_price,
                                )
                            else:
                                active_positions.pop((asset.lower(), strategy_name, timeframe), None)
                            if redis_client:
                                try:
                                    redis_client.delete(f"perf_metrics:{asset.lower()}")
                                except Exception as re_err:
                                    logger.warning(f"[PaperTrader] Failed to clear metrics cache for {asset} on SELL: {re_err}")
                            effective_price = outcome.fill_price or current_price
                            realized_pnl = (effective_price - entry_price) * outcome.applied_qty
                            self.log_evaluation(
                                strategy_name, asset, timeframe,
                                price=effective_price,
                                signal_type='EXIT',
                                signal_triggered=True,
                                status='EXECUTED',
                                fail_reason=f"Exit rule matched: {exit_reason}",
                                details={
                                    "qty": float(outcome.applied_qty),
                                    "broker_filled_qty": float(outcome.filled_qty),
                                    "entry_price": float(entry_price),
                                    "revenue": float(effective_price * outcome.applied_qty),
                                    "pnl": float(realized_pnl),
                                    "exit_reason": exit_reason,
                                    "broker_order_id": outcome.broker_order_id,
                                    "intent_id": outcome.intent_id,
                                    "partial": outcome.status == "PARTIAL",
                                },
                            )
                            if outcome.status == "FILLED":
                                self._schedule_targeted_bootstrap(asset)
                        elif outcome.status == "PENDING":
                            self.log_evaluation(
                                strategy_name, asset, timeframe,
                                price=current_price, signal_type='EXIT',
                                signal_triggered=True, status='PENDING',
                                fail_reason="Broker order submitted; waiting for fill confirmation",
                                details={
                                    "intent_id": outcome.intent_id,
                                    "broker_order_id": outcome.broker_order_id,
                                    "qty": float(qty),
                                },
                            )
                        else:
                            if outcome.status == "FAILED":
                                self._last_eval_timestamps.pop(config_id, None)
                            self.log_evaluation(
                                strategy_name, asset, timeframe,
                                price=current_price, signal_type='EXIT',
                                signal_triggered=True, status='FAILED',
                                fail_reason=outcome.error or f"Broker order not filled ({outcome.status})",
                                details={
                                    "intent_id": outcome.intent_id,
                                    "broker_order_id": outcome.broker_order_id,
                                    "status": outcome.status,
                                    "qty": float(qty),
                                    "entry_price": float(entry_price),
                                    "current_price": float(current_price),
                                },
                            )
                        continue

                    # Trading 212 commission is 0.0000% (AGENTS.md §2.2)
                    actual_revenue = qty * current_price
                    net_revenue = actual_revenue
                    total_entry_cost = qty * entry_price
                    pnl = net_revenue - total_entry_cost

                    try:
                        with conn.cursor() as cur:
                            # Lock the balance row first and use its live value
                            cur.execute("SELECT paper_cash_balance FROM paper_portfolio_balance WHERE source = %s FOR UPDATE", (source,))
                            locked_cash_row = cur.fetchone()
                            locked_cash = Decimal(str(locked_cash_row[0])) if locked_cash_row else Decimal("0")

                            # Remove position using RETURNING to verify it actually existed
                            cur.execute("DELETE FROM paper_positions WHERE id = %s RETURNING id", (pos_id,))
                            deleted_row = cur.fetchone()
                            if not deleted_row:
                                logger.warning(f"[PaperTrader] Position {pos_id} already closed/deleted by concurrent task. Skipping SELL credit.")
                                conn.rollback()
                                continue
                            
                            # 2. Add cash back and remove allocated balance
                            cur.execute("""
                                UPDATE paper_portfolio_balance
                                SET paper_cash_balance = paper_cash_balance + %s,
                                    allocated_balance = GREATEST(0, allocated_balance - %s),
                                    last_updated = CURRENT_TIMESTAMP
                                WHERE source = %s
                            """, (net_revenue, qty * entry_price, source))
                            
                            # 3. Log transaction (log net revenue received in total_value)
                            cur.execute("""
                                INSERT INTO paper_transactions (asset, strategy_name, action, qty, price, total_value, exit_reason, timestamp)
                                VALUES (%s, %s, 'SELL', %s, %s, %s, %s, CURRENT_TIMESTAMP)
                            """, (asset, strategy_name, qty, current_price, net_revenue, exit_reason))
                            
                        conn.commit()
                        # P1-FIX: Remove position from local state to prevent intra-cycle stale reads
                        active_positions.pop((asset.lower(), strategy_name, timeframe), None)
                        balances[source] = (locked_cash + net_revenue, total_nav + pnl)
                        if redis_client:
                            try:
                                redis_client.delete(f"perf_metrics:{asset.lower()}")
                            except Exception as re_err:
                                logger.warning(f"[PaperTrader] Failed to clear metrics cache for {asset} on SELL: {re_err}")
                        logger.info(f"[PaperTrader] Executed virtual SELL for {asset} ({strategy_name}) [Reason: {exit_reason}]: {qty} units @ {current_price} € (PnL: {pnl} €, Net Revenue: {net_revenue} €)")
                        
                        # Réactive bootstrap ciblée uniquement en mode routé, hors boucle d'évaluation
                        self._schedule_targeted_bootstrap(asset)
                        
                        self.log_evaluation(
                            strategy_name, asset, timeframe,
                            price=current_price, signal_type='EXIT',
                            signal_triggered=True, status='EXECUTED',
                            fail_reason=f"Exit rule matched: {exit_reason}",
                            details={
                                "qty": float(qty),
                                "entry_price": float(entry_price),
                                "revenue": float(net_revenue),
                                "pnl": float(pnl),
                                "exit_reason": exit_reason
                            }
                        )
                    except psycopg2.Error as db_err:
                        logger.exception("[PaperTrader] Database error executing SELL")
                        conn.rollback()
                        self.log_evaluation(
                            strategy_name, asset, timeframe,
                            price=current_price, signal_type='EXIT',
                            signal_triggered=True, status='ERROR',
                            fail_reason=f"Database error executing SELL: {db_err}"
                        )
                else:
                    # If MHP blocked the strategy exit signal, log BLOCKED_MHP; otherwise NO_SIGNAL
                    if mhp_block:
                        self.log_evaluation(
                            strategy_name, asset, timeframe,
                            price=current_price, signal_type='EXIT',
                            signal_triggered=True, status='BLOCKED_MHP',
                            fail_reason=f'Minimum holding period: {mhp_block["bars_since"]} < {mhp_block["min_bars"]} bars',
                            details={
                                "qty": float(qty),
                                "entry_price": float(entry_price),
                                "current_price": float(current_price),
                                "bars_since": mhp_block["bars_since"],
                                "min_bars": mhp_block["min_bars"],
                            }
                        )
                    else:
                        self.log_evaluation(
                            strategy_name, asset, timeframe,
                            price=current_price, signal_type='EXIT',
                            signal_triggered=False, status='NO_SIGNAL',
                            fail_reason='No exit trigger matched',
                            details={
                                "qty": float(qty),
                                "entry_price": float(entry_price),
                                "current_price": float(current_price),
                                "current_pnl": float((current_price - entry_price) * qty)
                            }
                        )

        # P3: Batch flush all deferred paper_strategy_configs status updates
        if _status_updates:
            try:
                with conn.cursor() as cur:
                    cur.executemany("""
                        UPDATE paper_strategy_configs
                        SET run_status = %s, warmup_progress = %s, last_error = %s
                        WHERE id = %s
                    """, _status_updates)
                conn.commit()
            except psycopg2.Error as e:
                logger.exception("[PaperTrader] Error batch-flushing strategy config status updates")
                try:
                    conn.rollback()
                except psycopg2.Error:
                    pass

        # Release per-cycle temporary DataFrames and buffers explicitly
        _resampling_cache.clear()
        _df_1m_cache.clear()
        _config_precomputed.clear()
        _parallel_results.clear()
        candles_by_ticker.clear()
        if _ran_strategy_evals:
            gc.collect()
            trim_process_heap()

        # P6: Timing instrumentation
        t_cycle_end = time.monotonic()
        logger.info(
            "[EvalCycle] Prefetch: %.1fs | SQL candles: %.1fs | Redis prices: %.1fs | "
            "Preprocess+resample: %.1fs | Strategy eval (parallel): %.1fs | "
            "Trade exec+DB: %.1fs | Total: %.1fs (configs=%d)",
            t_after_prefetch - t_cycle_start,
            t_after_sql - t_after_prefetch,
            t_after_redis - t_after_sql,
            t_after_preprocess - t_after_redis,
            t_after_strat_eval - t_after_preprocess,
            t_cycle_end - t_after_strat_eval,
            t_cycle_end - t_cycle_start,
            len(configs),
        )
