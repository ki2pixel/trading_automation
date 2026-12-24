import os
import json
import time
from datetime import datetime
import logging
import threading
from decimal import Decimal
import requests
from backtest_engine.live.utils import PeriodicGate, get_eurusd_rate, is_market_open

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
        self.market_hours = self._load_market_hours()
        self._running = False
        self._cycle_lock = threading.Lock()
        self._skipped_cycles = 0  # O1-FIX
        self._clients_warmed_up = False  # True only when both brokers are initialized
        self._t212_warmed_up = False
        self._bybit_warmed_up = False
        self._warmup_lock = threading.Lock()
        self._t212_retry_gate = PeriodicGate(CLIENT_RETRY_INTERVAL_SECONDS)
        self._bybit_retry_gate = PeriodicGate(CLIENT_RETRY_INTERVAL_SECONDS)
        self._eval_purge_gate = PeriodicGate(EVAL_PURGE_INTERVAL_SECONDS)

        # O3-FIX: Defer broker client init to _warmup_clients()
        self.t212_client = None
        self.t212_init_error = None
        self.bybit_client = None
        self.bybit_init_error = None

        # Initialize Signal Executor (pass lambda for dynamic mocking of is_market_open)
        from backtest_engine.live.paper_trading.signal_executor import SignalExecutor
        self.executor = SignalExecutor(
            engine=self,
            t212_client=self.t212_client,
            bybit_client=self.bybit_client,
            market_hours=self.market_hours,
            is_market_open_func=lambda asset: self.is_market_open(asset)
        )

    def _init_t212_client(self) -> None:
        """Initialize Trading 212 client atomically; never overwrite an active client."""
        from backtest_engine.live.trading212.config import Trading212Config
        from backtest_engine.live.trading212.client import Trading212Client
        try:
            config = Trading212Config()
            config.validate()
            candidate_client = Trading212Client(config)
            candidate_client.get_pending_orders()
            self.t212_client = candidate_client
            self.executor.t212_client = candidate_client
            self.t212_init_error = None
            self._t212_warmed_up = True
            self._t212_retry_gate.reset()
            logger.info("[PaperTrader] Trading 212 API client successfully initialized and pending orders recovered.")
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

    def _init_bybit_client(self) -> None:
        """Initialize Bybit client atomically; never overwrite an active client."""
        from backtest_engine.live.bybit.config import BybitConfig
        from backtest_engine.live.bybit.client import BybitClient
        try:
            bybit_config = BybitConfig()
            bybit_config.validate()
            candidate_client = BybitClient(bybit_config)
            self.bybit_client = candidate_client
            self.executor.bybit_client = candidate_client
            self.bybit_init_error = None
            self._bybit_warmed_up = True
            self._bybit_retry_gate.reset()
            logger.info("[PaperTrader] Bybit API client successfully initialized.")
        except ValueError as e:
            self.bybit_init_error = str(e)
            self._bybit_retry_gate.record()
            logger.warning("[PaperTrader] Bybit credentials not configured or invalid: %s", e)
        except requests.exceptions.RequestException as e:
            self.bybit_init_error = str(e)
            self._bybit_retry_gate.record()
            logger.warning("[PaperTrader] Transient Bybit error during warmup (will retry): %s", e)
        except Exception as e:
            self.bybit_init_error = str(e)
            self._bybit_retry_gate.record()
            logger.exception("[PaperTrader] Unexpected error initializing Bybit Client")

    def _warmup_clients(self) -> None:
        """Thread-safe, per-broker lazy initialization with throttled retries."""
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

            if not self._bybit_warmed_up and self._bybit_retry_gate.is_due():
                attempted = True
                self._init_bybit_client()

            self._clients_warmed_up = self._t212_warmed_up and self._bybit_warmed_up
            if attempted and not self._clients_warmed_up:
                logger.warning(
                    "[PaperTrader] Broker client warmup incomplete (t212_ready=%s, bybit_ready=%s). "
                    "Pending brokers will retry after %.0fs (errors: T212=%s, Bybit=%s).",
                    self._t212_warmed_up,
                    self._bybit_warmed_up,
                    CLIENT_RETRY_INTERVAL_SECONDS,
                    self.t212_init_error,
                    self.bybit_init_error,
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
                    # 2. Evaluate active strategies and execute signals
                    self.executor.evaluate_and_execute_strategies(conn)
                    # 3. Clean up old evaluations (Anti-Bloat, throttled to hourly)
                    self._commit_with_periodic_eval_purge(conn)
                    # 4. Run conversion pipeline (Live mode only)
                    if os.getenv("BYBIT_CONVERSION_ENABLED", "false").lower() == "true":
                        self.executor.run_conversion_pipeline(conn)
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

        async def _fast_loop():
            while self._running:
                cycle_start = time.monotonic()
                try:
                    await asyncio.to_thread(self._run_fast_cycle)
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
        if not self._clients_warmed_up:
            self._warmup_clients()
        from backtest_engine.live.connection import get_db_connection
        with get_db_connection() as conn:
            self.executor.update_portfolio_nav(conn)
            self._commit_with_periodic_eval_purge(conn)
        logger.debug("[PaperTrader] Fast cycle (NAV) completed.")

    def _run_evaluation_cycle(self) -> None:
        """Phase 3: Strategy evaluation cycle (no NAV update)."""
        if not self._clients_warmed_up:
            self._warmup_clients()
        from backtest_engine.live.connection import get_db_connection
        with get_db_connection() as conn:
            self.executor.evaluate_and_execute_strategies(conn)
            if os.getenv("BYBIT_CONVERSION_ENABLED", "false").lower() == "true":
                self.executor.run_conversion_pipeline(conn)
        logger.debug("[PaperTrader] Eval cycle completed.")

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

    def _run_conversion_pipeline(self, conn):
        return self.executor.run_conversion_pipeline(conn)





