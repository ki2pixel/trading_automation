import os
import json
import time
from datetime import datetime
import logging
import threading
from decimal import Decimal
import requests
from backtest_engine.live.utils import (
    EXCHANGES_RETRY_INTERVAL_SECONDS,
    EXCHANGES_SYNC_INTERVAL_SECONDS,
    PeriodicGate,
    get_effective_market_hours,
    is_market_open,
    load_exchanges_cache,
    merge_market_hours_with_exchanges,
    save_exchanges_cache,
)
from backtest_engine.live.trading212.config import Trading212FailsafeError

logger = logging.getLogger("papertrader")

EVAL_PURGE_INTERVAL_SECONDS = 3600.0
CLIENT_RETRY_INTERVAL_SECONDS = 60.0
WARMUP_LOCK_TIMEOUT_SECONDS = 40.0

#: Rétention (heures) du journal d'évaluations `paper_evaluations` (Anti-Bloat).
EVAL_RETENTION_HOURS_ENV = "PAPER_EVAL_RETENTION_HOURS"
DEFAULT_EVAL_RETENTION_HOURS = 168


def resolve_eval_retention_hours() -> int:
    """Résout la rétention du journal d'évaluations depuis l'environnement.

    Raises:
        ValueError: valeur non entière ou inférieure à une heure. L'erreur est
            volontairement explicite : aucune rétention par défaut silencieuse
            ne doit masquer une configuration erronée.
    """
    raw = os.getenv(EVAL_RETENTION_HOURS_ENV)
    if raw is None or raw.strip() == "":
        return DEFAULT_EVAL_RETENTION_HOURS
    try:
        hours = int(raw)
    except ValueError as exc:
        raise ValueError(f"{EVAL_RETENTION_HOURS_ENV} must be an integer, got {raw!r}") from exc
    if hours < 1:
        raise ValueError(f"{EVAL_RETENTION_HOURS_ENV} must be >= 1, got {hours}")
    return hours


def purge_old_evaluations(conn) -> None:
    """Purge les évaluations au-delà de la rétention configurée."""
    with conn.cursor() as cur:
        cur.execute(
            "DELETE FROM paper_evaluations WHERE timestamp < NOW() - make_interval(hours => %s)",
            (resolve_eval_retention_hours(),),
        )


class PaperTradingEngine:
    def __init__(self, db_url=None):
        self.db_url = db_url or os.getenv("DATABASE_URL")
        self.market_hours_path = os.path.join(
            os.path.dirname(__file__), "../../../configs/market_hours.json"
        )
        self._base_market_hours = self._load_market_hours()
        self.market_hours = get_effective_market_hours(self._base_market_hours)
        self._running = False
        self._cycle_lock = threading.Lock()
        self._skipped_cycles = 0  # O1-FIX
        self._clients_warmed_up = False  # True once the Trading 212 client is initialized
        self._t212_warmed_up = False
        self._warmup_lock = threading.Lock()
        self._t212_retry_gate = PeriodicGate(CLIENT_RETRY_INTERVAL_SECONDS)
        self._eval_purge_gate = PeriodicGate(EVAL_PURGE_INTERVAL_SECONDS)
        self._exchanges_sync_gate = PeriodicGate(EXCHANGES_SYNC_INTERVAL_SECONDS)
        self._exchanges_retry_gate = PeriodicGate(EXCHANGES_RETRY_INTERVAL_SECONDS)
        self._exchanges_sync_lock = threading.Lock()

        # O3-FIX: Defer broker client init to _warmup_clients()
        self.t212_client = None
        self.t212_init_error = None

        # Initialize Signal Executor (pass lambda for dynamic mocking of is_market_open)
        from backtest_engine.live.paper_trading.signal_executor import SignalExecutor
        self.executor = SignalExecutor(
            engine=self,
            t212_client=self.t212_client,
            market_hours=self.market_hours,
            is_market_open_func=lambda asset: self.is_market_open(asset)
        )
        try:
            from backtest_engine.live.paper_trading.runtime import set_runtime_engine
            set_runtime_engine(self)
        except Exception:
            logger.debug("[PaperTrader] Runtime engine registry unavailable", exc_info=True)

    def _init_t212_client(self) -> None:
        """Initialize Trading 212 client atomically; never overwrite an active client."""
        from backtest_engine.live.trading212.config import Trading212Config, Trading212FailsafeError
        from backtest_engine.live.trading212.client import Trading212Client
        try:
            config = Trading212Config()
            config.validate()
            candidate_client = Trading212Client(config)
            candidate_client.get_pending_orders()
            if os.getenv("T212_PAPER_ROUTING_ENABLED", "false").lower() == "true":
                try:
                    from backtest_engine.live.trading212.resolver import Trading212TickerResolver
                    Trading212TickerResolver(candidate_client)._load_instruments()
                except Exception as metadata_exc:
                    logger.warning(
                        "[PaperTrader] Instruments metadata warmup failed (orders fail closed until cache refresh): %s",
                        metadata_exc,
                    )
            self.t212_client = candidate_client
            self.executor.t212_client = candidate_client
            self.t212_init_error = None
            self._t212_warmed_up = True
            self._t212_retry_gate.reset()
            logger.info("[PaperTrader] Trading 212 API client successfully initialized and pending orders recovered.")
        except Trading212FailsafeError:
            raise
        except ValueError as e:
            self.t212_init_error = str(e)
            self._t212_retry_gate.record()
            logger.warning("[PaperTrader] Trading 212 credentials not configured or invalid: %s", e)
        except requests.exceptions.RequestException as e:
            self.t212_init_error = str(e)
            self._t212_retry_gate.record()
            logger.warning("[PaperTrader] Transient Trading 212 error during warmup (will retry): %s", e)
        except Exception as e:
            self.t212_init_error = str(e)
            self._t212_retry_gate.record()
            logger.exception("[PaperTrader] Unexpected error initializing Trading 212 Client")

    def _warmup_clients(self) -> None:
        """Thread-safe lazy initialization of the Trading 212 client with throttled retries."""
        if self._clients_warmed_up:
            return

        if not self._warmup_lock.acquire(timeout=WARMUP_LOCK_TIMEOUT_SECONDS):
            logger.warning(
                "[PaperTrader] Timed out waiting for broker client warmup lock after %.1fs; skipping this cycle.",
                WARMUP_LOCK_TIMEOUT_SECONDS,
            )
            return

        try:
            if self._clients_warmed_up:
                return

            attempted = False
            if not self._t212_warmed_up and self._t212_retry_gate.is_due():
                attempted = True
                self._init_t212_client()

            self._clients_warmed_up = self._t212_warmed_up
            if attempted and not self._clients_warmed_up:
                logger.warning(
                    "[PaperTrader] Broker client warmup incomplete (t212_ready=%s). "
                    "Pending client will retry after %.0fs (error: T212=%s).",
                    self._t212_warmed_up,
                    CLIENT_RETRY_INTERVAL_SECONDS,
                    self.t212_init_error,
                )
        finally:
            self._warmup_lock.release()

    def _load_market_hours(self):
        try:
            with open(self.market_hours_path, 'r') as f:
                return json.load(f)
        except (FileNotFoundError, PermissionError, json.JSONDecodeError) as e:
            logger.exception("[PaperTrader] Error loading market hours")
            return {}

    def is_market_open(self, asset):
        """
        Check if the market is open for a given asset based on Mon-Fri and defined hours.
        """
        import datetime as dt
        current_time = None
        try:
            current_time = datetime.now(dt.timezone.utc)
        except (ValueError, TypeError, OSError) as e:
            logger.exception("[PaperTrader] Error getting current time")
        return is_market_open(asset, self.market_hours, current_time=current_time)

    def _apply_market_hours(self, hours: dict) -> None:
        """Atomically update engine and executor market-hours reference."""
        self.market_hours = hours
        self.executor.market_hours = hours

    def _maybe_refresh_market_hours(self) -> None:
        """Refresh T212 exchange holidays/early closes at most once per 24h.

        Reads the shared disk cache if still fresh (< 24h); otherwise fetches
        ``/equity/metadata/exchanges`` from Trading 212 and persists atomically.
        On failure, retains current hours (static fallback) and retries in 1h.
        """
        if not self._exchanges_sync_gate.is_due() or not self._exchanges_retry_gate.is_due():
            return
        if self.t212_client is None:
            return
        if not self._exchanges_sync_lock.acquire(blocking=False):
            return
        try:
            if not self._exchanges_sync_gate.is_due() or not self._exchanges_retry_gate.is_due():
                return

            fresh_cached = load_exchanges_cache(max_age_seconds=EXCHANGES_SYNC_INTERVAL_SECONDS)
            if fresh_cached is not None:
                self._apply_market_hours(
                    merge_market_hours_with_exchanges(self._base_market_hours, fresh_cached)
                )
                self._exchanges_sync_gate.record()
                self._exchanges_retry_gate.reset()
                logger.info("[PaperTrader] Loaded fresh Trading 212 exchange calendar from local cache.")
                return

            exchanges = self.t212_client.get_exchanges()
            if not isinstance(exchanges, list):
                raise ValueError(f"Expected list from get_exchanges(), got {type(exchanges).__name__}")
            save_exchanges_cache(exchanges)
            self._apply_market_hours(
                merge_market_hours_with_exchanges(self._base_market_hours, exchanges)
            )
            self._exchanges_sync_gate.record()
            self._exchanges_retry_gate.reset()
            logger.info(
                "[PaperTrader] Synced %d Trading 212 exchange schedules into local cache.",
                len(exchanges),
            )
        except Trading212FailsafeError:
            raise
        except (requests.exceptions.RequestException, ValueError, KeyError, TypeError, OSError) as exc:
            self._exchanges_retry_gate.record()
            logger.warning(
                "[PaperTrader] Failed to sync Trading 212 exchange calendar; keeping fallback (retry in %.0fs): %s",
                EXCHANGES_RETRY_INTERVAL_SECONDS,
                exc,
            )
        finally:
            self._exchanges_sync_lock.release()

    def _commit_with_periodic_eval_purge(self, conn) -> None:
        """Purge expired evaluations at most once per hour and commit the transaction."""
        eval_purged = self._eval_purge_gate.is_due()
        if eval_purged:
            purge_old_evaluations(conn)
        conn.commit()
        if eval_purged:
            self._eval_purge_gate.record()

    def run_cycle(self):
        """Single execution cycle for the paper trader."""
        # O3-FIX: Deferred broker client initialization on first cycle
        if not self._clients_warmed_up:
            self._warmup_clients()
        self._maybe_refresh_market_hours()

        if not self._cycle_lock.acquire(blocking=False):
            self._skipped_cycles += 1
            logger.warning(
                "[PaperTrader] Cycle already in progress, skipping (total skipped: %d).",
                self._skipped_cycles,
            )
            if self._skipped_cycles >= 3:
                logger.error(
                    "[PaperTrader] ALERT: %d consecutive cycles skipped. "
                    "Possible deadlock or slow cycle.",
                    self._skipped_cycles,
                )
            return

        try:
            from backtest_engine.live.connection import get_db_connection

            try:
                with get_db_connection() as conn:
                    # 1. Update NAV and active position prices
                    self.executor.update_portfolio_nav(conn)
                    # 1b. Reconcile any routed orders whose broker outcome was pending/unknown
                    self.executor.reconcile_pending_orders(conn)
                    # 2. Evaluate active strategies and execute signals
                    self.executor.evaluate_and_execute_strategies(conn)
                    # 3. Clean up old evaluations (Anti-Bloat, throttled to hourly)
                    self._commit_with_periodic_eval_purge(conn)
            except Trading212FailsafeError:
                raise
            except Exception as e:
                logger.exception("[PaperTrader] Error in run_cycle database operations")
        finally:
            self._skipped_cycles = 0  # O1-FIX: reset on successful lock acquisition
            self._cycle_lock.release()

    def start_loop(self, interval_seconds=60):
        self._running = True
        logger.info("[PaperTrader] Starting paper trading loop (interval: %ds)...", interval_seconds)
        while self._running:
            cycle_start = time.monotonic()
            self.run_cycle()
            elapsed = time.monotonic() - cycle_start
            remaining = max(0, interval_seconds - elapsed)
            if remaining == 0:
                logger.warning(
                    "[PaperTrader] Cycle took %.1fs (> %ds interval). No sleep.",
                    elapsed, interval_seconds,
                )
            else:
                time.sleep(remaining)

    async def start_loop_async(self, fast_interval=30, eval_interval=60, interval_seconds=None):
        """Phase 3: Decoupled dual-loop execution.
        - Fast loop (30s): update_portfolio_nav + cleanup only
        - Eval loop (60s): evaluate_and_execute_strategies + conversion pipeline

        This guarantees NAV updates are never blocked by a slow evaluation cycle.
        Pass interval_seconds= as a backward-compatible shorthand (sets eval_interval).
        """
        import asyncio
        from backtest_engine.live.connection import get_db_connection
        if interval_seconds is not None:
            eval_interval = interval_seconds
        logger.info("[PaperTrader] Starting decoupled async loops (fast: %ds, eval: %ds)...",
                     fast_interval, eval_interval)
        self._running = True

        from backtest_engine.live.trading212.config import Trading212FailsafeError

        async def _fast_loop():
            while self._running:
                cycle_start = time.monotonic()
                try:
                    await asyncio.to_thread(self._run_fast_cycle)
                except Trading212FailsafeError:
                    logger.critical("[PaperTrader] Trading 212 failsafe triggered; aborting fast loop.")
                    raise
                except Exception:
                    logger.exception("[PaperTrader] Fast cycle error")
                elapsed = time.monotonic() - cycle_start
                if elapsed > fast_interval:
                    logger.warning("[PaperTrader] Fast cycle took %.1fs (> %ds interval).", elapsed, fast_interval)
                await asyncio.sleep(fast_interval)

        async def _eval_loop():
            while self._running:
                cycle_start = time.monotonic()
                try:
                    await asyncio.to_thread(self._run_evaluation_cycle)
                except Trading212FailsafeError:
                    logger.critical("[PaperTrader] Trading 212 failsafe triggered; aborting evaluation loop.")
                    raise
                except Exception:
                    logger.exception("[PaperTrader] Evaluation cycle error")
                elapsed = time.monotonic() - cycle_start
                remaining = max(0, eval_interval - elapsed)
                if remaining == 0:
                    logger.warning("[PaperTrader] Eval cycle took %.1fs (> %ds interval).", elapsed, eval_interval)
                await asyncio.sleep(remaining)

        await asyncio.gather(_fast_loop(), _eval_loop())

    def _run_fast_cycle(self) -> None:
        """Phase 3: Fast NAV-only cycle (no strategy evaluation)."""
        if not self._cycle_lock.acquire(blocking=False):
            logger.info("[PaperTrader] Evaluation cycle in progress; skipping overlapping fast NAV cycle.")
            return
        try:
            if not self._clients_warmed_up:
                self._warmup_clients()
            from backtest_engine.live.connection import get_db_connection
            with get_db_connection() as conn:
                self.executor.update_portfolio_nav(conn)
                self._commit_with_periodic_eval_purge(conn)
            logger.debug("[PaperTrader] Fast cycle (NAV) completed.")
        finally:
            self._cycle_lock.release()

    def _run_evaluation_cycle(self) -> None:
        """Phase 3: Strategy evaluation cycle (no NAV update)."""
        if not self._cycle_lock.acquire(timeout=30.0):
            logger.warning("[PaperTrader] Timed out waiting for cycle lock; skipping evaluation cycle.")
            return
        try:
            if not self._clients_warmed_up:
                self._warmup_clients()
            self._maybe_refresh_market_hours()
            from backtest_engine.live.connection import get_db_connection
            with get_db_connection() as conn:
                self.executor.reconcile_pending_orders(conn)
                self.executor.evaluate_and_execute_strategies(conn)
            logger.debug("[PaperTrader] Eval cycle completed.")
        finally:
            self._cycle_lock.release()

    def stop(self):
        self._running = False

    # ── Backward Compatibility Delegations ───────────────────────
    def _update_portfolio_nav(self, conn):
        return self.executor.update_portfolio_nav(conn)

    def _evaluate_and_execute_strategies(self, conn):
        return self.executor.evaluate_and_execute_strategies(conn)

    def _log_evaluation(self, *args, **kwargs):
        # A-02: Strip legacy 'conn' first positional arg for backward compat
        if args and hasattr(args[0], 'cursor'):
            args = args[1:]
        return self.executor.log_evaluation(*args, **kwargs)





