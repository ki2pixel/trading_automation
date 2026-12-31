import time
import threading
import requests
from requests.auth import HTTPBasicAuth
from typing import Any, Dict, List, Optional
from backtest_engine.live.trading212.config import Trading212Config
from backtest_engine.live.utils import NETWORK_TIMEOUT_DEFAULT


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


class Trading212Client:
    """HTTP client wrapper for the Trading 212 official REST API (Beta)."""

    def __init__(self, config: Trading212Config):
        self.config = config
        self.config.validate()
        self.auth = HTTPBasicAuth(self.config.api_key_id, self.config.api_secret)
        self.headers = {"Content-Type": "application/json"}
        
        # Throttling trackers (timestamps of last calls)
        self._last_call_times: Dict[str, float] = {}
        self._throttle_lock = threading.Lock()
        
        # Min delays between calls in seconds
        self._endpoint_delays = {
            "/equity/metadata/instruments": 50.0,
            "/equity/metadata/exchanges": 50.0,
            "/equity/positions": 1.0,
            "/equity/portfolio": 1.0,
            "/equity/account/summary": 5.0,
            "/equity/orders": 5.0,
            "/equity/orders/market": 1.2, # 50/min is 1.2s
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
                reraise=True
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
                    
                    # Raise temporary HTTPError to trigger Tenacity retry
                    if response.status_code == 429 or response.status_code >= 500:
                        raise requests.exceptions.HTTPError(
                            f"Temporary error {response.status_code}",
                            response=response
                        )
                        
                    response.raise_for_status()
                    return response
        except Exception as e:
            if isinstance(e, requests.exceptions.HTTPError) and e.response is not None and e.response.status_code == 400:
                print(f"[Trading212Client] Order request returned 400 Bad Request for {url}: {e}")
            else:
                print(f"[Trading212Client] Request failed after tenacity retries: {e}")
            raise e

    def get_instruments(self) -> List[Dict[str, Any]]:
        """Retrieves all available market instruments."""
        response = self._request("GET", "/equity/metadata/instruments")
        return response.json()

    def get_exchanges(self) -> List[Dict[str, Any]]:
        """Retrieves all exchanges and their working-schedule time events."""
        response = self._request("GET", "/equity/metadata/exchanges")
        return response.json()

    def get_positions(self) -> List[Dict[str, Any]]:
        """Retrieves all open portfolio positions."""
        response = self._request("GET", "/equity/positions")
        return response.json()

    def get_portfolio(self) -> List[Dict[str, Any]]:
        """Retrieves portfolio summary statistics for all assets."""
        response = self._request("GET", "/equity/portfolio")
        return response.json()

    def get_pending_orders(self) -> List[Dict[str, Any]]:
        """Retrieves active pending orders."""
        response = self._request("GET", "/equity/orders")
        return response.json()

    def cancel_order(self, order_id: str) -> Dict[str, Any]:
        """Cancels a pending order by its ID."""
        response = self._request("DELETE", f"/equity/orders/{order_id}")
        return response.json()

    def _get_instrument_currency(self, ticker: str) -> Optional[str]:
        """Tries to find the currency of a ticker from cached instruments data."""
        import json
        import os
        cache_paths = ["/tmp/t212_instruments.json", "/tmp/instruments.json"]
        for path in cache_paths:
            if os.path.exists(path):
                try:
                    with open(path, "r") as f:
                        instruments = json.load(f)
                        for inst in instruments:
                            if inst.get("ticker", "").lower() == ticker.lower():
                                return inst.get("currencyCode")
                except Exception as e:
                    print(f"[Trading212Client] Failed to read cached instrument currency from {path}: {e}")
        
        # If cache miss, fetch via API (throttled)
        try:
            instruments = self.get_instruments()
            for inst in instruments:
                if inst.get("ticker", "").lower() == ticker.lower():
                    return inst.get("currencyCode")
        except Exception as e:
            print(f"[Trading212Client] Failed to fetch instrument currency via API: {e}")
        return None

    def place_market_order(self, ticker: str, quantity: float, client_order_id: Optional[str] = None) -> Dict[str, Any]:
        """Places a market order idempotently with a Redis SETNX lock and a pre-trade/retry portfolio reconciliation."""
        from backtest_engine.live.connection import get_redis_client
        
        redis_client = None
        lock_acquired = False
        lock_key = f"lock:t212:order:{client_order_id or ticker}"
        
        try:
            redis_client = get_redis_client()
        except Exception as e:
            print(f"[Trading212Client] WARNING: Could not connect to Redis: {e}")
            
        if redis_client:
            # K1-FIX: Reduce TTL from 15s to 5s (sufficient for API round-trip)
            lock_acquired = redis_client.set(lock_key, "locked", ex=5, nx=True)
            if not lock_acquired:
                # K1-FIX: Check if a prior order already succeeded before blocking
                try:
                    pending = self.get_pending_orders()
                    existing = [
                        o for o in pending
                        if o.get("clientOrderId") == client_order_id
                        or o.get("ticker") == ticker
                    ]
                    if existing:
                        print(
                            "[Trading212Client] Lock held but matching order already "
                            "exists on broker — returning reconciled result."
                        )
                        return {"ticker": ticker, "quantity": quantity, "status": "FILLED", "reconciled": True}
                except Exception:
                    pass
                raise ValueError(
                    f"Duplicate concurrent order blocked for ticker {ticker} "
                    f"(client_order_id: {client_order_id})"
                )
                
        try:
            # Currency validation
            import os
            account_currency = os.getenv("T212_ACCOUNT_CURRENCY", "EUR").upper()
            inst_currency = self._get_instrument_currency(ticker)
            if inst_currency and inst_currency.upper() != account_currency:
                raise ValueError(
                    f"[T212] Currency mismatch: {ticker} is denominated in {inst_currency}, "
                    f"but account currency is {account_currency}. Order rejected."
                )
                
            # Pre-Trade Controls check
            from backtest_engine.live.controls import PreTradeController, Decimal
            from backtest_engine.live.connection import get_db_connection
            from backtest_engine.live.utils import T212_STATIC_MAPPING
            
            nav = None
            price = None
            current_qty = Decimal("0.0")
            
            # Resolve T212 ticker back to original asset for database queries
            original_asset = ticker
            try:
                rev_mapping = {v.lower(): k for k, v in T212_STATIC_MAPPING.items()}
                if ticker.lower() in rev_mapping:
                    original_asset = rev_mapping[ticker.lower()]
            except Exception as me:
                print(f"[Trading212Client] Failed to load reverse asset mapping: {me}")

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
                            
                        cur.execute("SELECT qty FROM paper_positions WHERE LOWER(asset) = LOWER(%s)", (original_asset,))
                        row = cur.fetchone()
                        if row and row[0] is not None:
                            current_qty = Decimal(str(row[0]))
            except Exception as dbe:
                raise ValueError(f"[Trading212Client] PTC Fail: Failed to query DB for risk controls: {dbe}")
                
            if nav is None or nav <= Decimal("0") or price is None or price <= Decimal("0"):
                raise ValueError(f"[Trading212Client] PTC Fail: Fresh positive NAV ({nav}) and price ({price}) are required.")
                
            ptc = PreTradeController()
            ptc.check_limits(
                ticker=ticker,
                quantity=Decimal(str(quantity)),
                price=price,
                current_nav=nav,
                current_position_qty=current_qty,
                reference_price=price
            )

            # Fetch initial quantity of the ticker
            initial_qty = 0.0
            try:
                positions = self.get_positions()
                matching = [p for p in positions if p.get("instrument", {}).get("ticker", "").lower() == ticker.lower()]
                if matching:
                    initial_qty = float(matching[0].get("quantity", 0.0))
            except Exception as pe:
                print(f"[Trading212Client] Pre-trade check positions fetch failed: {pe}")

            # If it's a sell order (negative quantity), cap it by broker holdings to avoid 400 Bad Request
            if quantity < 0:
                abs_qty = abs(float(quantity))
                if initial_qty <= 0:
                    print(f"[Trading212Client] Capping SELL order: Broker holds 0 units of {ticker} (requested {quantity}). Skipping real order.")
                    return {"ticker": ticker, "quantity": 0.0, "status": "FILLED", "reconciled": True, "comment": "Skipped real order (0 held)"}
                elif initial_qty < abs_qty:
                    # T212-FIX: L'API interprète une quantité négative comme la quantité TOTALE de
                    # position à vendre et exige qu'une position restante >= 1.00 subsiste.
                    # Vendre initial_qty (position entière) provoquerait un 400
                    # "must have opened position at least 1.00" et détruirait la micro-position.
                    # On ne vend donc que le surplus au-dessus de 1.00.
                    max_sellable = initial_qty - 1.00
                    if max_sellable < 0.000001:
                        print(f"[Trading212Client] Skipping SELL: Broker holds {initial_qty} units of {ticker}, below T212 1.00 minimum (requested {quantity}).")
                        return {"ticker": ticker, "quantity": 0.0, "status": "FILLED", "reconciled": True, "comment": "Skipped real order (position below 1.00 minimum)"}
                    adjusted_qty = -max_sellable
                    print(f"[Trading212Client] Capping SELL order: Broker holds {initial_qty} units of {ticker} (requested {quantity}). Adjusting to {adjusted_qty}.")
                    quantity = adjusted_qty

            payload = {
                "ticker": ticker,
                "quantity": float(quantity)
            }
            
            max_attempts = 3
            last_error = None
            
            for attempt in range(max_attempts):
                if attempt > 0:
                    print(f"[Trading212Client] Reconciling state before retry attempt {attempt + 1}...")
                    try:
                        positions = self.get_positions()
                        matching = [p for p in positions if p.get("instrument", {}).get("ticker", "").lower() == ticker.lower()]
                        current_qty = float(matching[0].get("quantity", 0.0)) if matching else 0.0
                        
                        expected_qty = initial_qty + float(quantity)
                        if abs(current_qty - expected_qty) < 1e-7:
                            print(f"[Trading212Client] Reconciliation SUCCESS: Position quantity matches expected {expected_qty}. Aborting retry to prevent duplicate.")
                            return {"ticker": ticker, "quantity": quantity, "status": "FILLED", "reconciled": True}
                    except Exception as re:
                        print(f"[Trading212Client] Reconciliation failed during retry: {re}")
                
                try:
                    response = self._request("POST", "/equity/orders/market", json_data=payload, max_retries=1)
                    return response.json()
                except Exception as e:
                    last_error = e
                    print(f"[Trading212Client] Order attempt {attempt + 1} failed: {e}")
                    
                    if hasattr(e, "response") and e.response is not None:
                        status_code = e.response.status_code
                        if status_code == 400:
                            err_data = _parse_400_detail(e) or {}
                            err_type = err_data.get("type", "")
                            err_detail = err_data.get("detail", "")
                            
                            if "quantity-precision" in err_type or "invalid quantity precision" in err_detail:
                                import re
                                match = re.search(r"invalid quantity precision (\d+)", err_detail)
                                if match:
                                    allowed_precision = int(match.group(1))
                                    import math
                                    factor = 10 ** allowed_precision
                                    sign = 1 if quantity >= 0 else -1
                                    new_qty = sign * (math.ceil(abs(quantity) * factor) / factor)
                                    print(f"[Trading212Client] Precision mismatch detected. Re-rounding quantity from {quantity} to {new_qty} (precision: {allowed_precision}).")
                                    quantity = new_qty
                                    payload["quantity"] = float(quantity)
                                    continue

                        if status_code < 500 and status_code != 429:
                            # Attacher le détail parsé pour que le caller puisse remonter la raison exacte
                            if err_data:
                                setattr(e, "t212_detail", err_data)
                            raise e
                    
                    import time
                    time.sleep(0.1 * (2 ** attempt)) # Fast backoff for testing and live speed
            
            if last_error is not None:
                parsed = _parse_400_detail(last_error)
                if parsed:
                    setattr(last_error, "t212_detail", parsed)
            raise last_error or RuntimeError("Order execution failed after multiple reconciled attempts.")
            
        finally:
            if redis_client and lock_acquired:
                try:
                    redis_client.delete(lock_key)
                except Exception as de:
                    print(f"[Trading212Client] Failed to release lock {lock_key}: {de}")

    def get_account_summary(self) -> Dict[str, Any]:
        """Retrieves trading account details including cash and investments."""
        response = self._request("GET", "/equity/account/summary")
        return response.json()
