import hashlib
import json
import logging
import math
import os
import re
import tempfile
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_DOWN
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, urlparse

import requests
from requests.auth import HTTPBasicAuth

from backtest_engine.live.trading212.config import Trading212Config
from backtest_engine.live.utils import NETWORK_TIMEOUT_DEFAULT

logger = logging.getLogger("papertrader")


class Trading212ExecutionError(RuntimeError):
    """Base error for broker execution failures that must not be silently ignored."""


class Trading212PositionUnavailableError(Trading212ExecutionError):
    """Raised when broker holdings cannot be fetched; callers must fail closed."""


class Trading212OrderUncertainError(Trading212ExecutionError):
    """Raised when a non-idempotent order submission has an unknown broker outcome."""


class Trading212DuplicateOrderError(ValueError):
    """Raised when another execution is already in progress for the same instrument."""


def _parse_400_detail(e: Exception) -> Optional[Dict[str, Any]]:
    """Extrait le corps JSON d'une erreur 400 T212 (``type``/``detail``/``title``) si disponible."""
    response = getattr(e, "response", None)
    if response is None:
        return None
    try:
        err_data = response.json()
    except Exception:
        return None
    if not isinstance(err_data, dict):
        return None
    return {
        "type": str(err_data.get("type", "") or ""),
        "detail": str(err_data.get("detail", "") or ""),
        "title": str(err_data.get("title", "") or ""),
    }


def _parse_datetime(value: Any) -> Optional[datetime]:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _as_decimal(value: Any, field: str) -> Decimal:
    try:
        dec = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise Trading212ExecutionError(f"Invalid {field}: {value!r}") from exc
    if not dec.is_finite():
        raise Trading212ExecutionError(f"Non-finite {field}: {value!r}")
    return dec


class Trading212Client:
    """HTTP client wrapper for the Trading 212 official REST API (Beta)."""

    LOCK_TTL_SECONDS = 120
    POSITION_MATCH_EPSILON = Decimal("1e-7")

    def __init__(self, config: Trading212Config):
        self.config = config
        self.config.validate()
        self.auth = HTTPBasicAuth(self.config.api_key_id, self.config.api_secret)
        self.headers = {"Content-Type": "application/json"}

        self._last_call_times: Dict[str, float] = {}
        self._throttle_lock = threading.Lock()

        self._endpoint_delays = {
            "/equity/metadata/instruments": 50.0,
            "/equity/metadata/exchanges": 50.0,
            "/equity/positions": 1.0,
            "/equity/portfolio": 1.0,
            "/equity/account/summary": 5.0,
            "/equity/orders": 5.0,
            "/equity/orders/market": 1.2,
        }

    def _throttle(self, endpoint: str) -> None:
        """Enforces client-side rate limits to prevent 429s."""
        with self._throttle_lock:
            min_delay = self._endpoint_delays.get(endpoint, 1.0)
            last_call = self._last_call_times.get(endpoint, 0.0)
            elapsed = time.time() - last_call
            if elapsed < min_delay:
                time.sleep(min_delay - elapsed)
            self._last_call_times[endpoint] = time.time()

    def _request(
        self,
        method: str,
        endpoint: str,
        params: Optional[Dict[str, Any]] = None,
        json_data: Optional[Dict[str, Any]] = None,
        max_retries: int = 3,
        backoff_factor: float = 1.5,
    ) -> requests.Response:
        """Sends an HTTP request with automatic rate limiting and tenacity retries."""
        from tenacity import Retrying, stop_after_attempt, wait_random_exponential, retry_if_exception
        url = f"{self.config.base_url}/api/v0{endpoint}"

        def is_temporary_error(exception: Exception) -> bool:
            if isinstance(exception, requests.exceptions.RequestException):
                if isinstance(exception, (requests.exceptions.Timeout, requests.exceptions.ConnectionError)):
                    return True
                if hasattr(exception, "response") and exception.response is not None:
                    status_code = exception.response.status_code
                    return status_code == 429 or status_code >= 500
            return False

        try:
            for attempt in Retrying(
                stop=stop_after_attempt(max_retries),
                wait=wait_random_exponential(multiplier=backoff_factor, max=10),
                retry=retry_if_exception(is_temporary_error),
                reraise=True,
            ):
                with attempt:
                    self._throttle(endpoint)
                    response = requests.request(
                        method,
                        url,
                        auth=self.auth,
                        headers=self.headers,
                        params=params,
                        json=json_data,
                        timeout=NETWORK_TIMEOUT_DEFAULT,
                    )

                    if response.status_code == 429 or response.status_code >= 500:
                        raise requests.exceptions.HTTPError(
                            f"Temporary error {response.status_code}",
                            response=response,
                        )

                    response.raise_for_status()
                    return response
        except Exception as exc:
            if isinstance(exc, requests.exceptions.HTTPError) and exc.response is not None and exc.response.status_code == 400:
                logger.warning("[Trading212Client] Order request returned 400 Bad Request for %s: %s", endpoint, exc)
            else:
                logger.warning("[Trading212Client] Request failed after retries for %s: %s", endpoint, exc)
            raise

    def get_instruments(self) -> List[Dict[str, Any]]:
        response = self._request("GET", "/equity/metadata/instruments")
        return response.json()

    def get_exchanges(self) -> List[Dict[str, Any]]:
        response = self._request("GET", "/equity/metadata/exchanges")
        return response.json()

    def get_positions(self) -> List[Dict[str, Any]]:
        response = self._request("GET", "/equity/positions")
        data = response.json()
        if not isinstance(data, list):
            raise Trading212PositionUnavailableError(
                f"Unexpected /equity/positions payload type: {type(data).__name__}"
            )
        return data

    def get_portfolio(self) -> List[Dict[str, Any]]:
        response = self._request("GET", "/equity/portfolio")
        return response.json()

    def get_pending_orders(self) -> List[Dict[str, Any]]:
        response = self._request("GET", "/equity/orders")
        data = response.json()
        if not isinstance(data, list):
            raise Trading212ExecutionError(
                f"Unexpected /equity/orders payload type: {type(data).__name__}"
            )
        return data

    def get_order(self, order_id: str) -> Dict[str, Any]:
        response = self._request("GET", f"/equity/orders/{order_id}")
        return response.json() if response.content else {}

    def find_order_by_id_history(self, order_id: str) -> Optional[Dict[str, Any]]:
        """Locate a (possibly filled/cancelled) order in history with its fill price."""
        cursor = None
        for _ in range(5):
            params: Dict[str, Any] = {"limit": 50}
            if cursor:
                params["cursor"] = cursor
            try:
                page = self._request("GET", "/equity/history/orders", params=params).json()
            except Exception:
                return None
            for item in page.get("items", []) if isinstance(page, dict) else []:
                order = item.get("order") if isinstance(item.get("order"), dict) else item
                if order and str(order.get("id")) == str(order_id):
                    order_copy = dict(order)
                    fill = item.get("fill") if isinstance(item.get("fill"), dict) else {}
                    if fill.get("price") is not None:
                        order_copy["_fill_price"] = fill["price"]
                    return order_copy
            next_path = page.get("nextPagePath") if isinstance(page, dict) else None
            if not next_path:
                break
            cursor = (parse_qs(urlparse(next_path).query).get("cursor") or [None])[0]
            if not cursor:
                break
        return None

    def cancel_order(self, order_id: str) -> Dict[str, Any]:
        """Cancels a pending order by its ID. An empty 200 body is a valid success."""
        response = self._request("DELETE", f"/equity/orders/{order_id}")
        if not response.content:
            return {}
        try:
            data = response.json()
            return data if isinstance(data, dict) else {}
        except ValueError:
            return {}

    def cancel_pending_orders(self) -> Dict[str, Any]:
        """Cancel every pending broker order, isolating per-order failures."""
        report: Dict[str, Any] = {
            "cancelled_ids": [],
            "skipped_ids": [],
            "failures": [],
            "total_open": 0,
        }
        try:
            orders = self.get_pending_orders()
        except Exception as exc:
            report["failures"].append({"order_id": None, "error": str(exc)})
            return report

        report["total_open"] = len(orders)
        for order in orders:
            order_id = order.get("id") or order.get("orderId")
            if order_id in (None, ""):
                report["skipped_ids"].append(order)
                continue
            try:
                self.cancel_order(str(order_id))
                report["cancelled_ids"].append(order_id)
            except Exception as exc:
                logger.exception("[Trading212Client] Cancel failed for order %s", order_id)
                report["failures"].append({"order_id": order_id, "error": str(exc)})
        return report

    def _get_instrument_currency(self, ticker: str) -> Optional[str]:
        """Tries to find the currency of a ticker from cached instruments data."""
        cache_paths = ["/tmp/t212_instruments.json", "/tmp/instruments.json"]
        for path in cache_paths:
            if os.path.exists(path):
                try:
                    with open(path, "r") as f:
                        instruments = json.load(f)
                        for inst in instruments:
                            if inst.get("ticker", "").lower() == ticker.lower():
                                return inst.get("currencyCode")
                except Exception as exc:
                    logger.warning("[Trading212Client] Failed to read cached instrument currency from %s: %s", path, exc)

        try:
            instruments = self.get_instruments()
            for inst in instruments:
                if inst.get("ticker", "").lower() == ticker.lower():
                    return inst.get("currencyCode")
        except Exception as exc:
            logger.warning("[Trading212Client] Failed to fetch instrument currency via API: %s", exc)
        return None

    def _order_lock_key(self, ticker: str) -> str:
        account_tag = hashlib.sha256(str(self.config.api_key_id).encode("utf-8")).hexdigest()[:12]
        return f"lock:t212:order:{self.config.env}:{account_tag}:{ticker.lower()}"

    def _lookup_risk_context_from_db(self, ticker: str) -> Tuple[Optional[Decimal], Optional[Decimal], Optional[Decimal]]:
        from backtest_engine.live.connection import get_db_connection
        from backtest_engine.live.utils import T212_STATIC_MAPPING

        nav: Optional[Decimal] = None
        price: Optional[Decimal] = None
        current_qty: Optional[Decimal] = Decimal("0")

        original_asset = ticker
        rev_mapping = {v.lower(): k for k, v in T212_STATIC_MAPPING.items()}
        if ticker.lower() in rev_mapping:
            original_asset = rev_mapping[ticker.lower()]

        try:
            with get_db_connection() as conn:
                with conn.cursor() as cur:
                    cur.execute("SELECT total_nav FROM paper_portfolio_balance WHERE source = 'trading212'")
                    row = cur.fetchone()
                    if row and row[0] is not None:
                        nav = Decimal(str(row[0]))

                    cur.execute("SELECT price FROM live_prices WHERE LOWER(ticker) = %s", (original_asset.lower(),))
                    row = cur.fetchone()
                    if row and row[0] is not None:
                        price = Decimal(str(row[0]))

                    cur.execute(
                        "SELECT COALESCE(SUM(qty), 0) FROM paper_positions WHERE LOWER(asset) = LOWER(%s)",
                        (original_asset,),
                    )
                    row = cur.fetchone()
                    if row and row[0] is not None:
                        current_qty = Decimal(str(row[0]))
        except Exception as dbe:
            raise ValueError(f"[Trading212Client] PTC Fail: Failed to query DB for risk controls: {dbe}") from dbe
        return nav, price, current_qty

    def _find_matching_order(
        self,
        ticker: str,
        side: str,
        abs_quantity: Decimal,
        started_at: datetime,
    ) -> Optional[Dict[str, Any]]:
        """Find a single broker order matching an ambiguous submission.

        T212 does not expose a client order id. Matching therefore uses ticker, side,
        requested quantity and creation time. Any ambiguity raises instead of guessing.
        """
        candidates: Dict[Any, Dict[str, Any]] = {}
        earliest = started_at - timedelta(seconds=5)

        try:
            pending = self.get_pending_orders()
        except Exception as exc:
            raise Trading212OrderUncertainError(
                f"Unable to query pending orders while reconciling {ticker}: {exc}"
            ) from exc

        for order in pending:
            if not isinstance(order, dict):
                continue
            self._collect_matching_candidate(candidates, order, ticker, side, abs_quantity, earliest, fill_price=None)

        cursor = None
        for _ in range(5):
            params: Dict[str, Any] = {"limit": 50}
            if cursor:
                params["cursor"] = cursor
            try:
                response = self._request("GET", "/equity/history/orders", params=params)
                page = response.json()
            except Exception as exc:
                if candidates:
                    break
                raise Trading212OrderUncertainError(
                    f"Unable to query order history while reconciling {ticker}: {exc}"
                ) from exc

            items = page.get("items", []) if isinstance(page, dict) else []
            stop_paging = False
            for item in items:
                if not isinstance(item, dict):
                    continue
                order = item.get("order") if isinstance(item.get("order"), dict) else item
                fill = item.get("fill") if isinstance(item.get("fill"), dict) else {}
                if not order:
                    continue
                created = _parse_datetime(order.get("createdAt"))
                if created is not None and created < earliest and not candidates:
                    stop_paging = True
                    break
                fill_price = fill.get("price")
                self._collect_matching_candidate(
                    candidates, order, ticker, side, abs_quantity, earliest, fill_price=fill_price
                )
            if stop_paging:
                break
            next_path = page.get("nextPagePath") if isinstance(page, dict) else None
            if not next_path:
                break
            cursor = (parse_qs(urlparse(next_path).query).get("cursor") or [None])[0]
            if not cursor:
                break

        if len(candidates) > 1:
            raise Trading212OrderUncertainError(
                f"Multiple broker orders match ambiguous submission for {ticker} {side} {abs_quantity}; manual reconciliation required."
            )
        return next(iter(candidates.values()), None)

    def _collect_matching_candidate(
        self,
        candidates: Dict[Any, Dict[str, Any]],
        order: Dict[str, Any],
        ticker: str,
        side: str,
        abs_quantity: Decimal,
        earliest: datetime,
        fill_price: Any,
    ) -> None:
        order_ticker = str(order.get("ticker") or order.get("instrument", {}).get("ticker") or "")
        if order_ticker.lower() != ticker.lower():
            return
        if str(order.get("side", "")).upper() != side.upper():
            return
        try:
            qty = abs(Decimal(str(order.get("quantity", 0))))
        except (InvalidOperation, TypeError, ValueError):
            return
        if abs(qty - abs_quantity) > self.POSITION_MATCH_EPSILON:
            return
        created = _parse_datetime(order.get("createdAt"))
        if created is not None and created < earliest:
            return
        order_copy = dict(order)
        if fill_price is not None:
            order_copy["_fill_price"] = fill_price
        oid = order.get("id") or order.get("orderId")
        candidates[oid if oid is not None else id(order_copy)] = order_copy

    def _normalize_order_result(
        self,
        order: Dict[str, Any],
        requested_qty: Decimal,
        *,
        reconciled: bool = False,
        fallback_price: Optional[Decimal] = None,
    ) -> Dict[str, Any]:
        status = str(order.get("status") or "").upper()
        raw_filled = order.get("filledQuantity")
        if raw_filled is None and order.get("_fill_quantity") is not None:
            raw_filled = order.get("_fill_quantity")
        try:
            filled = abs(Decimal(str(raw_filled))) if raw_filled is not None else Decimal("0")
        except (InvalidOperation, TypeError, ValueError):
            filled = Decimal("0")
        if status == "FILLED" and filled <= 0:
            filled = abs(requested_qty)

        fill_price = order.get("_fill_price")
        fill_price_is_estimate = False
        if fill_price is None:
            fill_price = order.get("fillPrice") or order.get("price")
        if fill_price is None:
            fill_price = fallback_price
            fill_price_is_estimate = fill_price is not None

        if status in ("CANCELLED", "REJECTED", "REPLACED"):
            # A terminal rejection with no fill is not a success.
            normalized_status = status
        elif status == "PARTIALLY_FILLED":
            normalized_status = "PARTIALLY_FILLED"
        elif status == "FILLED":
            normalized_status = "FILLED"
        elif status in ("NEW", "CONFIRMED", "LOCAL", "UNCONFIRMED", "CANCELLING", "REPLACING"):
            normalized_status = "PENDING"
        else:
            normalized_status = status or "UNKNOWN"

        result: Dict[str, Any] = {
            "id": order.get("id") or order.get("orderId"),
            "ticker": order.get("ticker"),
            "currency": order.get("currency"),
            "status": normalized_status,
            "broker_status": status or "UNKNOWN",
            "requested_quantity": float(requested_qty),
            "quantity": float(requested_qty),
            "filled_quantity": float(filled),
            "fill_price": float(fill_price) if fill_price is not None else None,
            "fill_price_is_estimate": fill_price_is_estimate,
            "reconciled": reconciled,
        }
        return result

    def _enrich_fill_price(self, result: Dict[str, Any]) -> Dict[str, Any]:
        if result.get("fill_price") is not None and not result.get("fill_price_is_estimate"):
            return result
        order_id = result.get("id")
        if order_id in (None, ""):
            return result
        try:
            response = self._request("GET", "/equity/history/orders", params={"limit": 50})
            page = response.json()
            for item in page.get("items", []) if isinstance(page, dict) else []:
                order = item.get("order") if isinstance(item.get("order"), dict) else item
                if str(order.get("id")) == str(order_id):
                    fill = item.get("fill") if isinstance(item.get("fill"), dict) else {}
                    if fill.get("price") is not None:
                        result["fill_price"] = float(fill["price"])
                        result["fill_price_is_estimate"] = False
                    break
        except Exception as exc:
            logger.warning("[Trading212Client] Unable to enrich fill price for order %s: %s", order_id, exc)
        return result

    def place_market_order(
        self,
        ticker: str,
        quantity: float,
        client_order_id: Optional[str] = None,
        *,
        reference_price: Optional[Decimal] = None,
        current_nav: Optional[Decimal] = None,
        current_position_qty: Optional[Decimal] = None,
        price: Optional[Decimal] = None,
        require_lock: bool = False,
    ) -> Dict[str, Any]:
        """Place a market order and return only broker-confirmed quantities/status.

        T212 has no clientOrderId field. The lock is therefore per instrument and
        fences concurrent local submissions. A non-idempotent POST is never blindly
        retried after a timeout: the broker is queried first and an unresolved
        outcome raises ``Trading212OrderUncertainError``.
        """
        from backtest_engine.live.connection import get_redis_client
        from backtest_engine.live.controls import PreTradeController, PreTradeControlError

        dec_qty = _as_decimal(quantity, "quantity")
        if dec_qty == 0:
            raise Trading212ExecutionError("Order quantity must be non-zero")

        account_currency = os.getenv("T212_ACCOUNT_CURRENCY", "EUR").upper()
        inst_currency = self._get_instrument_currency(ticker)
        if inst_currency is None:
            raise Trading212ExecutionError(
                f"[T212] Unable to verify instrument currency for {ticker}; refusing order."
            )
        if inst_currency.upper() != account_currency:
            raise Trading212ExecutionError(
                f"[T212] Currency mismatch: {ticker} is denominated in {inst_currency}, "
                f"but account currency is {account_currency}. Order rejected."
            )

        # Pre-trade controls: callers with a coherent risk snapshot pass it explicitly.
        if current_nav is None or price is None or current_position_qty is None:
            db_nav, db_price, db_qty = self._lookup_risk_context_from_db(ticker)
            current_nav = db_nav if current_nav is None else current_nav
            price = db_price if price is None else price
            current_position_qty = db_qty if current_position_qty is None else current_position_qty
        if price is None or price <= Decimal("0"):
            qty_sign = "BUY" if dec_qty > 0 else "SELL"
            raise PreTradeControlError(f"Fresh positive price is required before {qty_sign} for {ticker}")
        if current_nav is None or current_nav <= Decimal("0"):
            raise PreTradeControlError("Fresh positive NAV is required")
        if reference_price is None:
            reference_price = price

        ptc = PreTradeController()
        ptc.check_limits(
            ticker=ticker,
            quantity=dec_qty,
            price=price,
            current_nav=current_nav,
            current_position_qty=current_position_qty,
            reference_price=reference_price,
        )

        redis_client = None
        try:
            redis_client = get_redis_client()
        except Exception as exc:
            if require_lock:
                raise Trading212ExecutionError(f"Redis order lock unavailable: {exc}") from exc
            logger.warning("[Trading212Client] WARNING: Could not connect to Redis: %s", exc)

        lock_key = self._order_lock_key(ticker)
        lock_acquired = False
        lock_token = uuid.uuid4().hex
        if redis_client:
            try:
                lock_acquired = bool(redis_client.set(lock_key, lock_token, ex=self.LOCK_TTL_SECONDS, nx=True))
            except Exception as exc:
                if require_lock:
                    raise Trading212ExecutionError(f"Redis order lock failed: {exc}") from exc
                logger.warning("[Trading212Client] Redis order lock error: %s", exc)
        if require_lock and not redis_client:
            raise Trading212ExecutionError("Redis is unavailable; refusing routed order without distributed lock")
        if redis_client and not lock_acquired:
            try:
                pending = self.get_pending_orders()
                existing = [
                    o for o in pending
                    if str(o.get("ticker") or o.get("instrument", {}).get("ticker") or "").lower() == ticker.lower()
                    and ((dec_qty > 0 and str(o.get("side", "")).upper() == "BUY") or (dec_qty < 0 and str(o.get("side", "")).upper() == "SELL"))
                    and abs(abs(Decimal(str(o.get("quantity", 0)))) - abs(dec_qty)) <= self.POSITION_MATCH_EPSILON
                ]
                if existing:
                    return self._normalize_order_result(existing[0], dec_qty, reconciled=True, fallback_price=price)
            except Exception:
                pass
            raise Trading212DuplicateOrderError(
                f"Duplicate concurrent order blocked for ticker {ticker} "
                f"(client_order_id: {client_order_id})"
            )

        try:
            # Fetch broker holdings BEFORE a SELL. Fail closed on transport/parsing errors.
            broker_qty: Optional[Decimal] = None
            if dec_qty < 0:
                try:
                    positions = self.get_positions()
                except Exception as exc:
                    raise Trading212PositionUnavailableError(
                        f"Unable to read broker positions before SELL on {ticker}: {exc}"
                    ) from exc
                broker_qty = Decimal("0")
                for pos in positions:
                    pos_ticker = str(pos.get("instrument", {}).get("ticker", ""))
                    if pos_ticker.lower() == ticker.lower():
                        broker_qty += _as_decimal(pos.get("quantity", 0), "broker quantity")
                if broker_qty <= 0:
                    return {
                        "id": None,
                        "ticker": ticker,
                        "status": "SKIPPED",
                        "broker_status": "NO_POSITION",
                        "requested_quantity": float(dec_qty),
                        "quantity": 0.0,
                        "filled_quantity": 0.0,
                        "fill_price": None,
                        "reconciled": False,
                        "comment": "No broker position to sell",
                    }
                requested_abs = abs(dec_qty)
                if broker_qty < requested_abs:
                    logger.info(
                        "[Trading212Client] Capping SELL %s from %s to broker holdings %s",
                        ticker, requested_abs, broker_qty,
                    )
                    dec_qty = -broker_qty

            payload = {"ticker": ticker, "quantity": float(dec_qty)}
            attempts = 0

            while attempts < 3:
                attempts += 1
                started_at = datetime.now(timezone.utc)
                try:
                    response = self._request(
                        "POST",
                        "/equity/orders/market",
                        json_data=payload,
                        max_retries=1,
                    )
                    order = response.json() if response.content else {}
                    result = self._normalize_order_result(order, dec_qty, fallback_price=price)
                    if result["status"] in ("FILLED", "PARTIALLY_FILLED"):
                        result = self._enrich_fill_price(result)
                    return result
                except requests.exceptions.HTTPError as exc:
                    response = getattr(exc, "response", None)
                    status_code = response.status_code if response is not None else None
                    if status_code == 400:
                        err_data = _parse_400_detail(exc) or {}
                        err_type = err_data.get("type", "")
                        err_detail = err_data.get("detail", "")
                        if "quantity-precision" in err_type or "invalid quantity precision" in err_detail:
                            match = re.search(r"invalid quantity precision (\d+)", err_detail)
                            if not match:
                                setattr(exc, "t212_detail", err_data)
                                raise
                            allowed_precision = int(match.group(1))
                            quantum = Decimal("1").scaleb(-allowed_precision)
                            magnitude = abs(dec_qty).quantize(quantum, rounding=ROUND_DOWN)
                            if magnitude == 0:
                                raise Trading212ExecutionError(
                                    f"Quantity {dec_qty} rounds to zero at precision {allowed_precision}"
                                )
                            new_qty = -magnitude if dec_qty < 0 else magnitude
                            if new_qty == dec_qty:
                                setattr(exc, "t212_detail", err_data)
                                raise
                            logger.info(
                                "[Trading212Client] Precision mismatch for %s: %s -> %s (precision=%d)",
                                ticker, dec_qty, new_qty, allowed_precision,
                            )
                            dec_qty = new_qty
                            payload["quantity"] = float(dec_qty)
                            # Revalidate risk limits on the re-rounded quantity.
                            ptc.check_limits(
                                ticker=ticker,
                                quantity=dec_qty,
                                price=price,
                                current_nav=current_nav,
                                current_position_qty=current_position_qty,
                                reference_price=reference_price,
                            )
                            continue
                        setattr(exc, "t212_detail", err_data)
                        raise
                    if status_code is not None and status_code < 500 and status_code != 429:
                        setattr(exc, "t212_detail", _parse_400_detail(exc) or {})
                        raise

                    # Timeout, 429, 5xx: the request may have reached the broker.
                    side = "BUY" if dec_qty > 0 else "SELL"
                    try:
                        matched = self._find_matching_order(ticker, side, abs(dec_qty), started_at)
                    except Trading212OrderUncertainError:
                        raise
                    if matched is not None:
                        result = self._normalize_order_result(
                            matched, dec_qty, reconciled=True, fallback_price=price
                        )
                        if result["status"] in ("FILLED", "PARTIALLY_FILLED"):
                            result = self._enrich_fill_price(result)
                        return result
                    raise Trading212OrderUncertainError(
                        f"Order {side} {ticker} outcome unknown after {exc}; no duplicate retry attempted"
                    ) from exc
                except (requests.exceptions.Timeout, requests.exceptions.ConnectionError) as exc:
                    side = "BUY" if dec_qty > 0 else "SELL"
                    matched = self._find_matching_order(ticker, side, abs(dec_qty), started_at)
                    if matched is not None:
                        result = self._normalize_order_result(
                            matched, dec_qty, reconciled=True, fallback_price=price
                        )
                        if result["status"] in ("FILLED", "PARTIALLY_FILLED"):
                            result = self._enrich_fill_price(result)
                        return result
                    raise Trading212OrderUncertainError(
                        f"Order {side} {ticker} outcome unknown after {exc}; no duplicate retry attempted"
                    ) from exc

            raise Trading212ExecutionError("Order execution failed after precision validation attempts.")
        finally:
            if redis_client and lock_acquired:
                try:
                    redis_client.delete(lock_key)
                except Exception as de:
                    logger.warning("[Trading212Client] Failed to release lock %s: %s", lock_key, de)

    def get_account_summary(self) -> Dict[str, Any]:
        response = self._request("GET", "/equity/account/summary")
        return response.json()
