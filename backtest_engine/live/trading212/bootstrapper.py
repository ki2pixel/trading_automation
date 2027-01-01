import json
import logging
import os
import re
from decimal import Decimal, InvalidOperation, ROUND_DOWN
from typing import Any, Dict, List, Optional, Set

import psycopg2

from backtest_engine.live.trading212.client import Trading212Client
from backtest_engine.live.trading212.resolver import Trading212TickerResolver
from backtest_engine.live.utils import T212_STATIC_MAPPING

logger = logging.getLogger("papertrader")


def _env_decimal(name: str, default: str) -> Decimal:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return Decimal(default)
    try:
        value = Decimal(raw.strip())
    except InvalidOperation:
        logger.warning("[Bootstrapper] Invalid %s=%r; using default %s", name, raw, default)
        return Decimal(default)
    if not value.is_finite() or value <= 0:
        logger.warning("[Bootstrapper] Non-positive %s=%r; using default %s", name, raw, default)
        return Decimal(default)
    return value


class Trading212Bootstrapper:
    """Bootstraps the portfolio by opening micro-positions for monitoring purposes."""

    def __init__(self, client: Trading212Client, resolver: Trading212TickerResolver):
        self.client = client
        self.resolver = resolver
        self.micro_qty = _env_decimal("T212_BOOTSTRAP_QTY", "0.0001")
        self.max_qty = _env_decimal("T212_BOOTSTRAP_MAX_QTY", "1")
        self.max_notional = _env_decimal("T212_BOOTSTRAP_MAX_NOTIONAL_EUR", "5")

    def get_target_tickers(self, assets: List[str] | None = None) -> Set[str]:
        """Resolves target assets (all by default) to their exact T212 tickers."""
        tickers = set()
        target_assets = assets if assets is not None else list(Trading212TickerResolver.STATIC_MAPPING.keys())
        for asset in target_assets:
            try:
                ticker = self.resolver.resolve(asset)
                tickers.add(ticker)
            except Exception as e:
                logger.warning("[Bootstrapper] Error resolving asset %s: %s", asset, e)
        return tickers

    def bootstrap(self, assets: List[str] | None = None) -> List[str]:
        """Runs the bootstrap check and submits market buy orders for missing micro-positions."""
        target_tickers = self.get_target_tickers(assets)
        logger.info("[Bootstrapper] Starting bootstrap for %d target tickers.", len(target_tickers))

        # 1. Fetch current open positions
        try:
            positions = self.client.get_positions()
        except Exception as e:
            logger.warning("[Bootstrapper] Failed to retrieve open positions: %s", e)
            return []

        held_tickers = set()
        for pos in positions:
            ticker = pos.get("instrument", {}).get("ticker")
            if ticker:
                held_tickers.add(ticker)

        # 2. Fetch current pending/NEW orders to avoid placing duplicates if market is closed
        try:
            orders = self.client.get_pending_orders()
        except Exception as e:
            logger.warning("[Bootstrapper] Failed to retrieve pending orders: %s", e)
            orders = []

        pending_tickers = set()
        for order in orders:
            if order.get("side") == "BUY" and order.get("status") in ("NEW", "UNCONFIRMED", "LOCAL"):
                ticker = order.get("ticker")
                if ticker:
                    pending_tickers.add(ticker)

        # 3. Place market orders for target tickers that are not held and not pending
        placed_tickers = []
        metadata_prepared = False
        reference_prices = self._load_reference_prices()
        reverse_mapping = {
            str(broker_ticker).lower(): str(asset).lower()
            for asset, broker_ticker in T212_STATIC_MAPPING.items()
        }
        for ticker in target_tickers:
            if ticker in held_tickers:
                logger.info("[Bootstrapper] Ticker %s is already held in portfolio. Skipping.", ticker)
                continue
            if ticker in pending_tickers:
                logger.info("[Bootstrapper] Ticker %s already has a pending buy order. Skipping.", ticker)
                continue

            if not metadata_prepared:
                # Ensure the instrument cache exists so the client can verify currency fail-closed.
                try:
                    self.resolver._load_instruments()
                except Exception as metadata_exc:
                    logger.warning(
                        "[Bootstrapper] Instrument metadata unavailable; bootstrap orders will fail closed: %s",
                        metadata_exc,
                    )
                metadata_prepared = True

            asset_key = reverse_mapping.get(str(ticker).lower(), str(ticker).lower())
            reference_price = reference_prices.get(asset_key)
            if reference_price is None:
                logger.warning(
                    "[Bootstrapper] No reference price available for %s; "
                    "quantity cap %s applies, notional cap %s cannot be evaluated.",
                    ticker,
                    self.max_qty,
                    self.max_notional,
                )
            logger.info(
                "[Bootstrapper] Ticker %s is missing. Placing capped micro market buy order of %s shares...",
                ticker,
                self.micro_qty,
            )
            try:
                result = self._place_adaptive_market_order(
                    ticker, self.micro_qty, reference_price=reference_price
                )
                logger.info(
                    "[Bootstrapper] Placed market order for %s: ID %s - Status %s",
                    ticker,
                    result.get("id"),
                    result.get("status"),
                )
                placed_tickers.append(ticker)
            except Exception as e:
                logger.error("[Bootstrapper] Failed to place order for %s: %s", ticker, e)

        logger.info(
            "[Bootstrapper] Bootstrap complete. Placed %d new micro-position orders.",
            len(placed_tickers),
        )
        return placed_tickers

    @staticmethod
    def _load_reference_prices() -> Dict[str, Decimal]:
        """Best-effort reference prices for the bootstrap notional cap.

        Reads the canonical local price cache and, when configured, the
        ``live_prices`` table. Missing prices do not block a cold bootstrap;
        the micro quantity cap remains enforced in all cases.
        """
        prices: Dict[str, Decimal] = {}
        cache_path = os.getenv("T212_PRICE_CACHE_PATH") or "/tmp/t212_prices.json"
        try:
            if os.path.exists(cache_path):
                with open(cache_path, "r", encoding="utf-8") as f:
                    raw_prices = json.load(f)
                if isinstance(raw_prices, dict):
                    for asset, raw_price in raw_prices.items():
                        try:
                            price = Decimal(str(raw_price))
                        except (InvalidOperation, TypeError, ValueError):
                            continue
                        if price.is_finite() and price > Decimal("0"):
                            prices[str(asset).strip().lower()] = price
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            logger.warning("[Bootstrapper] Unable to read local price cache: %s", exc)

        if os.getenv("DATABASE_URL"):
            try:
                from backtest_engine.live.connection import get_db_connection

                with get_db_connection() as conn:
                    with conn.cursor() as cur:
                        cur.execute("SELECT LOWER(ticker), price FROM live_prices")
                        for ticker, raw_price in cur.fetchall():
                            try:
                                price = Decimal(str(raw_price))
                            except (InvalidOperation, TypeError, ValueError):
                                continue
                            if price.is_finite() and price > Decimal("0"):
                                prices[str(ticker).strip().lower()] = price
            except (psycopg2.Error, OSError, RuntimeError, ValueError) as exc:
                logger.warning(
                    "[Bootstrapper] Reference price lookup from PostgreSQL unavailable: %s",
                    type(exc).__name__,
                )
        return prices

    def _quantize_down(self, quantity: Decimal, precision: int) -> Decimal:
        precision = max(0, int(precision))
        quantum = Decimal("1").scaleb(-precision)
        return quantity.quantize(quantum, rounding=ROUND_DOWN)

    def _place_adaptive_market_order(
        self,
        ticker: str,
        quantity: Decimal | str | float,
        precision: int = 8,
        depth: int = 0,
        reference_price: Optional[Decimal] = None,
    ) -> Dict[str, Any]:
        """Places a capped micro market order and adapts only to broker quantity constraints."""
        if depth > 3:
            raise RuntimeError(f"Max adaptive order retries exceeded for {ticker}")

        try:
            qty = Decimal(str(quantity))
        except (InvalidOperation, TypeError, ValueError) as exc:
            raise ValueError(f"Invalid bootstrap quantity for {ticker}: {quantity!r}") from exc
        if not qty.is_finite() or qty <= Decimal("0"):
            raise ValueError(f"Bootstrap quantity must be strictly positive for {ticker}")
        qty = self._quantize_down(qty, precision)

        try:
            return self.client.place_bootstrap_market_order(
                ticker,
                qty,
                max_quantity=self.max_qty,
                reference_price=reference_price,
                max_notional=self.max_notional,
            )
        except Exception as e:
            response = getattr(e, "response", None)
            if response is not None and response.status_code == 400:
                try:
                    err_data = response.json()
                    err_type = err_data.get("type", "")
                    err_detail = err_data.get("detail", "")

                    if "min-quantity" in err_type or "must trade at least" in err_detail:
                        match = re.search(r"must trade at least ([\d\.]+)", err_detail)
                        if match:
                            min_qty = Decimal(match.group(1))
                            target_qty = min_qty + Decimal("0.000001")
                            if reference_price is not None:
                                max_by_notional = (
                                    self.max_notional / reference_price
                                ).quantize(Decimal("0.00000001"), rounding=ROUND_DOWN)
                                if max_by_notional < min_qty:
                                    raise RuntimeError(
                                        f"Bootstrap minimum quantity {min_qty} exceeds notional cap "
                                        f"{self.max_notional} at reference price {reference_price} for {ticker}"
                                    ) from e
                                target_qty = min(target_qty, max_by_notional)
                            if target_qty > self.max_qty:
                                raise RuntimeError(
                                    f"Bootstrap minimum quantity {target_qty} exceeds cap {self.max_qty} for {ticker}"
                                ) from e
                            logger.info(
                                "[Bootstrapper] Ticker %s needs larger quantity. Retrying with target_qty=%s...",
                                ticker,
                                target_qty,
                            )
                            return self._place_adaptive_market_order(
                                ticker, target_qty, precision, depth + 1, reference_price
                            )

                    if "quantity-precision" in err_type or "invalid quantity precision" in err_detail:
                        match = re.search(r"invalid quantity precision (\d+)", err_detail)
                        if match:
                            allowed_precision = int(match.group(1))
                            logger.info(
                                "[Bootstrapper] Ticker %s has quantity precision limit of %d. Re-rounding down...",
                                ticker,
                                allowed_precision,
                            )
                            target_qty = self._quantize_down(qty, allowed_precision)
                            if target_qty <= Decimal("0"):
                                raise RuntimeError(
                                    f"Bootstrap quantity {qty} rounds to zero at precision {allowed_precision}"
                                ) from e
                            return self._place_adaptive_market_order(
                                ticker, target_qty, allowed_precision, depth + 1, reference_price
                            )
                except RuntimeError:
                    raise
                except Exception as inner_err:
                    logger.warning(
                        "[Bootstrapper] Inner adaptive logic failed for %s: %s",
                        ticker,
                        inner_err,
                    )

            raise e


if __name__ == "__main__":
    from backtest_engine.live.trading212.config import Trading212Config

    config = Trading212Config()
    client = Trading212Client(config)
    resolver = Trading212TickerResolver(client)
    bootstrapper = Trading212Bootstrapper(client, resolver)
    bootstrapper.bootstrap()
