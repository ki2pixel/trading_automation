import os
import json
from decimal import Decimal
import pytest
from unittest.mock import AsyncMock, MagicMock, patch
from requests.exceptions import RequestException

from backtest_engine.live.trading212.config import Trading212Config
from backtest_engine.live.trading212.client import Trading212Client
from backtest_engine.live.trading212.resolver import Trading212TickerResolver
from backtest_engine.live.trading212.bootstrapper import Trading212Bootstrapper
from backtest_engine.live.trading212.ingestor import Trading212PriceIngestor
from backtest_engine.live.trading212.tracker import Trading212PositionTracker


# =====================================================================
# FIXTURES
# =====================================================================

@pytest.fixture
def mock_config():
    # Given: Set environment variables for tests
    with patch("dotenv.load_dotenv"):
        env_copy = os.environ.copy()
        for k in ["T212_DEMO_API_KEY_ID", "T212_DEMO_API_SECRET", "T212_LIVE_API_KEY_ID", "T212_LIVE_API_SECRET", "T212_API_KEY_ID", "T212_API_SECRET"]:
            if k in env_copy:
                del env_copy[k]
        env_copy.update({
            "T212_API_KEY_ID": "test_key",
            "T212_API_SECRET": "test_secret",
            "T212_ENV": "demo"
        })
        with patch.dict(os.environ, env_copy, clear=True):
            config = Trading212Config(dotenv_path="/nonexistent_env")
            yield config


@pytest.fixture
def mock_client(mock_config):
    # Given: Client with mocked requests
    client = Trading212Client(mock_config)
    # Speed up tests by disabling throttle delay
    client._endpoint_delays = {k: 0.0 for k in client._endpoint_delays}
    return client


# =====================================================================
# CONFIGURATION TESTS
# =====================================================================

def test_config_demo(mock_config):
    # Given: Environment variables configured for demo
    # When: Configuration is initialized and validated
    mock_config.validate()
    # Then: Configuration matches expected values
    assert mock_config.api_key_id == "test_key"
    assert mock_config.api_secret == "test_secret"
    assert mock_config.env == "demo"
    assert mock_config.base_url == "https://demo.trading212.com"


def test_config_live():
    # Given: Environment variables configured for live with failsafe hash
    import hashlib
    expected_hash = hashlib.sha256(b"live_secret").hexdigest()
    with patch("dotenv.load_dotenv"):
        env_copy = os.environ.copy()
        for k in ["T212_DEMO_API_KEY_ID", "T212_DEMO_API_SECRET", "T212_LIVE_API_KEY_ID", "T212_LIVE_API_SECRET", "T212_API_KEY_ID", "T212_API_SECRET"]:
            if k in env_copy:
                del env_copy[k]
        env_copy.update({
            "T212_API_KEY_ID": "live_key",
            "T212_API_SECRET": "live_secret",
            "T212_ENV": "live",
            "T212_INGESTOR_ENV": "live",
            "EXPECTED_T212_LIVE_KEY_HASH": expected_hash
        })
        with patch.dict(os.environ, env_copy, clear=True):
            # When: Configuration is loaded
            config = Trading212Config(dotenv_path="/nonexistent_env")
            config.validate()
            # Then: Configuration matches live URL
            assert config.env == "live"
            assert config.base_url == "https://live.trading212.com"


def test_config_missing_keys():
    # Given: Missing environment variables
    with patch("dotenv.load_dotenv"):
        with patch.dict(os.environ, {}, clear=True):
            # When: Configuration is initialized and validated
            config = Trading212Config(dotenv_path="/nonexistent_env")
            # Then: Raises ValueError on validation
            with pytest.raises(ValueError) as excinfo:
                config.validate()
            assert "Missing Trading 212 credentials" in str(excinfo.value)


def test_config_custom_env():
    # Given: T212_ENV set to live but custom env parameter is demo
    with patch.dict(os.environ, {
        "T212_API_KEY_ID": "test_key",
        "T212_API_SECRET": "test_secret",
        "T212_ENV": "live"
    }):
        # When: Configuration is loaded with env="demo"
        config = Trading212Config(env="demo")
        config.validate()
        # Then: Environment is demo
        assert config.env == "demo"
        assert config.base_url == "https://demo.trading212.com"


# =====================================================================
# CLIENT API TESTS
# =====================================================================

@patch("requests.request")
def test_client_get_positions(mock_request, mock_client):
    # Given: Mock API response for positions
    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.json.return_value = [{"instrument": {"ticker": "SAPd_EQ"}, "quantity": 10.0}]
    mock_request.return_value = mock_resp

    # When: Client fetches positions
    positions = mock_client.get_positions()

    # Then: Output matches expected list
    assert len(positions) == 1
    assert positions[0]["instrument"]["ticker"] == "SAPd_EQ"
    mock_request.assert_called_once_with(
        "GET",
        "https://demo.trading212.com/api/v0/equity/positions",
        auth=mock_client.auth,
        headers=mock_client.headers,
        params=None,
        json=None,
        timeout=10.0
    )


@patch("requests.request")
def test_client_retry_on_429(mock_request, mock_client):
    # Given: API returns 429 (rate limit) first, then 200
    mock_resp_429 = MagicMock()
    mock_resp_429.status_code = 429
    mock_resp_429.headers = {"retry-after": "0.1"}

    mock_resp_200 = MagicMock()
    mock_resp_200.status_code = 200
    mock_resp_200.json.return_value = {"status": "success"}

    mock_request.side_effect = [mock_resp_429, mock_resp_200]

    # When: Request is made
    res = mock_client.get_portfolio()

    # Then: It succeeds after retrying once
    assert res == {"status": "success"}
    assert mock_request.call_count == 2


@patch("requests.request")
def test_client_retry_on_500(mock_request, mock_client):
    # Given: API returns 500 (internal server error) first, then 200
    mock_resp_500 = MagicMock()
    mock_resp_500.status_code = 500

    mock_resp_200 = MagicMock()
    mock_resp_200.status_code = 200
    mock_resp_200.json.return_value = {"status": "ok"}

    mock_request.side_effect = [mock_resp_500, mock_resp_200]

    # When: Request is made
    res = mock_client.get_portfolio()

    # Then: It succeeds after retrying once
    assert res == {"status": "ok"}
    assert mock_request.call_count == 2


@patch("requests.request")
def test_client_max_retries_fail(mock_request, mock_client):
    # Given: API consistently returns 500 errors
    mock_resp_500 = MagicMock()
    mock_resp_500.status_code = 500
    mock_request.return_value = mock_resp_500

    # When: Request is made
    # Then: Raises RequestException
    with pytest.raises(RequestException):
        mock_client.get_portfolio()
    assert mock_request.call_count == 3


# =====================================================================
# TICKER RESOLVER TESTS
# =====================================================================

def test_resolver_static_mapping(mock_client):
    # Given: Resolver with static mapping
    resolver = Trading212TickerResolver(mock_client)

    # When: Resolving assets from shortlist
    t1 = resolver.resolve("ZEAL.CO")
    t2 = resolver.resolve("SAP")
    t3 = resolver.resolve("dpwdeeur")

    # Then: Predefined exact tickers are returned
    assert t1 == "TIMd_EQ"
    assert t2 == "SAPd_EQ"
    assert t3 == "DPWd_EQ"


@patch("backtest_engine.live.trading212.client.Trading212Client.get_instruments")
def test_resolver_dynamic_fallback(mock_get_instruments, mock_client, tmp_path):
    # Given: Dummy instruments cache and resolver
    cache_file = str(tmp_path / "instruments.json")
    resolver = Trading212TickerResolver(mock_client, cache_paths=[cache_file])

    mock_get_instruments.return_value = [
        {"ticker": "NOTd1_EQ", "name": "Novartis", "isin": "CH0012005267", "currencyCode": "EUR"}
    ]

    # When: Resolving an unmapped asset like Novartis (name query)
    res = resolver.resolve("Novartis")

    # Then: Resolves correctly using cached dynamic fallback
    assert res == "NOTd1_EQ"
    assert os.path.exists(cache_file)


def test_resolver_not_found(mock_client, tmp_path):
    # Given: Resolver with empty cache path and mocked client response
    cache_file = str(tmp_path / "empty_instruments.json")
    resolver = Trading212TickerResolver(mock_client, cache_paths=[cache_file])
    resolver.instruments = []
    mock_client.get_instruments = MagicMock(return_value=[])

    # When: Resolving nonexistent asset
    # Then: Raises ValueError
    with pytest.raises(ValueError) as excinfo:
        resolver.resolve("NONEXISTENT_STOCK")
    assert "Could not resolve Trading 212 ticker" in str(excinfo.value)



# =====================================================================
# PORTFOLIO BOOTSTRAPPER TESTS
# =====================================================================

def test_bootstrapper_all_held(mock_client):
    # Given: Portfolio has all 21 micro positions already opened
    resolver = Trading212TickerResolver(mock_client)
    bootstrapper = Trading212Bootstrapper(mock_client, resolver)

    target_tickers = bootstrapper.get_target_tickers()

    # Mock positions returns all targets
    mock_positions = [{"instrument": {"ticker": ticker}, "quantity": 0.0001} for ticker in target_tickers]
    mock_client.get_positions = MagicMock(return_value=mock_positions)
    mock_client.get_pending_orders = MagicMock(return_value=[])
    mock_client.place_market_order = MagicMock()

    # When: Running bootstrap
    placed = bootstrapper.bootstrap()

    # Then: No buy order is placed
    assert len(placed) == 0
    mock_client.place_market_order.assert_not_called()


def test_bootstrapper_missing_placed(mock_client, tmp_path):
    # Given: Portfolio is missing SAPd_EQ, no pending order
    resolver = Trading212TickerResolver(
        mock_client, cache_paths=[str(tmp_path / "instruments.json")]
    )
    bootstrapper = Trading212Bootstrapper(mock_client, resolver)

    target_tickers = bootstrapper.get_target_tickers()
    assert "SAPd_EQ" in target_tickers

    # Mock positions returns all targets EXCEPT SAPd_EQ
    mock_positions = [{"instrument": {"ticker": ticker}, "quantity": 0.0001} for ticker in target_tickers if ticker != "SAPd_EQ"]
    mock_client.get_instruments = MagicMock(
        return_value=[{"ticker": ticker, "currencyCode": "EUR"} for ticker in target_tickers]
    )
    mock_client.get_positions = MagicMock(return_value=mock_positions)
    mock_client.get_pending_orders = MagicMock(return_value=[])
    mock_client.place_bootstrap_market_order = MagicMock(
        return_value={"id": 123, "status": "PENDING"}
    )

    # When: Running bootstrap
    placed = bootstrapper.bootstrap()

    # Then: Dedicated capped bootstrap order is called for SAPd_EQ
    assert len(placed) == 1
    assert placed[0] == "SAPd_EQ"
    call = mock_client.place_bootstrap_market_order.call_args
    assert call.args[0] == "SAPd_EQ"
    assert call.args[1] == Decimal("0.0001")
    assert call.kwargs["max_quantity"] == bootstrapper.max_qty
    assert call.kwargs["max_notional"] == bootstrapper.max_notional


def test_bootstrapper_pending_skipped(mock_client):
    # Given: Portfolio is missing SAPd_EQ, but a pending buy order exists
    resolver = Trading212TickerResolver(mock_client)
    bootstrapper = Trading212Bootstrapper(mock_client, resolver)

    target_tickers = bootstrapper.get_target_tickers()

    mock_positions = [{"instrument": {"ticker": ticker}, "quantity": 0.0001} for ticker in target_tickers if ticker != "SAPd_EQ"]
    mock_client.get_positions = MagicMock(return_value=mock_positions)

    # Pending order exists for SAPd_EQ
    mock_orders = [{"ticker": "SAPd_EQ", "side": "BUY", "status": "NEW"}]
    mock_client.get_pending_orders = MagicMock(return_value=mock_orders)
    mock_client.place_market_order = MagicMock()

    # When: Running bootstrap
    placed = bootstrapper.bootstrap()

    # Then: SAPd_EQ is skipped to avoid double buying
    assert len(placed) == 0
    mock_client.place_market_order.assert_not_called()


# =====================================================================
# PRICE INGESTOR TESTS
# =====================================================================

def test_ingestor_success(mock_client, tmp_path):
    # Given: Price ingestor with dummy cache path and mock positions
    cache_file = str(tmp_path / "prices.json")
    ingestor = Trading212PriceIngestor(mock_client, cache_path=cache_file)
    ingestor._is_market_open = MagicMock(return_value=True)

    mock_positions = [
        {"instrument": {"ticker": "SAPd_EQ"}, "currentPrice": 185.5},
        {"instrument": {"ticker": "TIMd_EQ"}, "price": 25.2}
    ]
    mock_client.get_positions = MagicMock(return_value=mock_positions)

    # When: Running poll and cache
    prices = ingestor.poll_and_cache()

    # Then: Prices are resolved to canonical lowercase keys and cached to file
    assert prices == {"sap": 185.5, "zeal.co": 25.2}
    assert os.path.exists(cache_file)
    with open(cache_file, "r") as f:
        cached_data = json.load(f)
    assert cached_data == {"sap": 185.5, "zeal.co": 25.2}


def test_ingestor_empty(mock_client, tmp_path):
    # Given: Price ingestor and empty positions return
    cache_file = str(tmp_path / "prices.json")
    ingestor = Trading212PriceIngestor(mock_client, cache_path=cache_file)

    mock_client.get_positions = MagicMock(return_value=[])

    # When: Running poll
    prices = ingestor.poll_and_cache()

    # Then: Prices dictionary is empty, cache file not created
    assert prices == {}
    assert not os.path.exists(cache_file)


def test_ingestor_ignores_unauthorized(mock_client, tmp_path):
    # Given: Price ingestor with mock positions including an unauthorized one
    cache_file = str(tmp_path / "prices.json")
    ingestor = Trading212PriceIngestor(mock_client, cache_path=cache_file)
    ingestor._is_market_open = MagicMock(return_value=True)

    mock_positions = [
        {"instrument": {"ticker": "SAPd_EQ"}, "currentPrice": 185.5},
        {"instrument": {"ticker": "SAP_US_EQ"}, "price": 149.6}
    ]
    mock_client.get_positions = MagicMock(return_value=mock_positions)

    # When: Running poll and cache
    prices = ingestor.poll_and_cache()

    # Then: SAP_US_EQ is ignored, only canonical lowercase sap is processed
    assert prices == {"sap": 185.5}
    assert os.path.exists(cache_file)
    with open(cache_file, "r") as f:
        cached_data = json.load(f)
    assert cached_data == {"sap": 185.5}


# =====================================================================
# POSITION TRACKER TESTS
# =====================================================================

def test_tracker_filtering(mock_client):
    # Given: Portfolio has real positions and micro monitoring positions
    tracker = Trading212PositionTracker(mock_client)

    mock_positions = [
        {"instrument": {"ticker": "SAPd_EQ"}, "quantity": 10.0},
        {"instrument": {"ticker": "TIMd_EQ"}, "quantity": 0.0001},
        {"instrument": {"ticker": "NOVCd_EQ"}, "quantity": 0.00005},
        {"instrument": {"ticker": "EVDd_EQ"}, "quantity": 5.5}
    ]
    mock_client.get_positions = MagicMock(return_value=mock_positions)

    # When: Tracking positions
    real_pos = tracker.get_real_positions()
    micro_pos = tracker.get_micro_positions()

    # Then: Real positions filter matches quantity threshold (> 0.0001)
    assert len(real_pos) == 2
    assert real_pos[0]["instrument"]["ticker"] == "SAPd_EQ"
    assert real_pos[1]["instrument"]["ticker"] == "EVDd_EQ"

    # Then: Micro positions filter matches quantity threshold (<= 0.0001)
    assert len(micro_pos) == 2
    assert micro_pos[0]["instrument"]["ticker"] == "TIMd_EQ"
    assert micro_pos[1]["instrument"]["ticker"] == "NOVCd_EQ"


# =====================================================================
# DEPLOYMENT & INTEGRATION TESTS
# =====================================================================

def test_ingestor_env_cache_path(mock_client):
    # Given: T212_PRICE_CACHE_PATH is set in environment
    with patch.dict(os.environ, {"T212_PRICE_CACHE_PATH": "/tmp/custom_env_path.json"}):
        # When: Ingestor is initialized without explicit cache_path
        ingestor = Trading212PriceIngestor(mock_client)
        # Then: cache_path matches env var
        assert ingestor.cache_path == "/tmp/custom_env_path.json"


def test_ingestor_graceful_shutdown(mock_client, tmp_path):
    # Given: Price ingestor
    cache_file = str(tmp_path / "prices.json")
    ingestor = Trading212PriceIngestor(mock_client, cache_path=cache_file)
    mock_client.get_positions = MagicMock(return_value=[])

    # When: Running loop, but a thread sets _running = False or we interrupt immediately
    # We mock poll_and_cache to change _running to False to simulate signal received
    original_poll = ingestor.poll_and_cache
    def mock_poll():
        ingestor._running = False
        return original_poll()

    ingestor.poll_and_cache = mock_poll

    # start_loop should terminate immediately after one poll
    ingestor.start_loop(interval_seconds=1)

    # Then: Loop stops cleanly without hanging
    assert ingestor._running is False


@patch("run_ingestor.get_redis_client")
def test_run_ingestor_web_app(mock_get_redis):
    from fastapi.testclient import TestClient
    import run_ingestor
    from run_ingestor import health_check

    mock_get_redis.return_value = None

    # Given: We mock run_ingestor's ingestor instance
    mock_ing = MagicMock()
    mock_ing.read_cache.return_value = {"aapl": 150.0}
    run_ingestor.t212_ingestor = mock_ing

    # When: Calling health_check
    resp_health = health_check()
    # Then: Health is OK
    assert resp_health == {"status": "healthy"}

    # When: Calling authenticated /prices
    client = TestClient(run_ingestor.app)
    with patch.dict(
        os.environ,
        {"DATABASE_URL": "", "INGESTOR_API_KEY": "test-ingestor-key"},
    ):
        resp_prices = client.get(
            "/prices",
            headers={"Authorization": "Bearer test-ingestor-key"},
        )
    # Then: Prices are returned
    assert resp_prices.status_code == 200
    assert resp_prices.json() == {"aapl": 150.0}


def test_bootstrapper_env_quantity(mock_client):
    resolver = Trading212TickerResolver(mock_client)
    # Given: T212_BOOTSTRAP_QTY is set in environment
    with patch.dict(os.environ, {"T212_BOOTSTRAP_QTY": "0.015"}):
        bootstrapper = Trading212Bootstrapper(mock_client, resolver)
        # Then: micro_qty is resolved to the env value
        assert bootstrapper.micro_qty == Decimal("0.015")


def test_tracker_env_threshold(mock_client):
    # Given: T212_MICRO_POSITION_THRESHOLD is set in environment
    with patch.dict(os.environ, {"T212_MICRO_POSITION_THRESHOLD": "0.005"}):
        tracker = Trading212PositionTracker(mock_client)
        # Then: micro_threshold matches env value as an exact Decimal
        assert tracker.micro_threshold == Decimal("0.005")

    # Given: Only T212_BOOTSTRAP_QTY is set in environment
    with patch.dict(os.environ, {"T212_BOOTSTRAP_QTY": "0.02"}):
        tracker = Trading212PositionTracker(mock_client)
        # Then: micro_threshold falls back to T212_BOOTSTRAP_QTY value
        assert tracker.micro_threshold == Decimal("0.02")


@patch("backtest_engine.live.trading212.client.Trading212Client.place_bootstrap_market_order")
def test_bootstrapper_adaptive_retry_precision(mock_place, mock_client):
    resolver = Trading212TickerResolver(mock_client)
    bootstrapper = Trading212Bootstrapper(mock_client, resolver)

    from requests.exceptions import HTTPError

    # 1st response: min-quantity-exceeded
    resp_min_qty = MagicMock()
    resp_min_qty.status_code = 400
    resp_min_qty.json.return_value = {
        "type": "/api-errors/min-quantity-exceeded",
        "detail": "must trade at least 0.04016064"
    }
    err_min_qty = HTTPError(response=resp_min_qty)

    # 2nd response: quantity-precision-mismatch
    resp_precision = MagicMock()
    resp_precision.status_code = 400
    resp_precision.json.return_value = {
        "type": "/api-errors/quantity-precision-mismatch",
        "detail": "invalid quantity precision 3"
    }
    err_precision = HTTPError(response=resp_precision)

    # 3rd response: success
    resp_success = {"id": 999, "status": "PENDING"}

    mock_place.side_effect = [err_min_qty, err_precision, resp_success]

    # When: we place adaptive market order
    res = bootstrapper._place_adaptive_market_order("TW10d_EQ", 0.0001)

    # Then: it succeeds and returns the success dict after 3 calls
    assert res == resp_success
    assert mock_place.call_count == 3

    quantities = [call.args[1] for call in mock_place.call_args_list]
    assert quantities == [
        Decimal("0.00010000"),
        Decimal("0.04016164"),
        Decimal("0.040"),
    ]
    assert all(call.args[0] == "TW10d_EQ" for call in mock_place.call_args_list)


# =====================================================================
# POSTGRESQL CACHE INTEGRATION TESTS
# =====================================================================

@patch("psycopg2.connect")
def test_ingestor_postgres_init_no_db_url(mock_connect, mock_client):
    # Given: DATABASE_URL is not set
    with patch.dict(os.environ, {}, clear=True):
        ingestor = Trading212PriceIngestor(mock_client)
        # Then: psycopg2.connect is not called
        mock_connect.assert_not_called()


@patch("backtest_engine.live.trading212.ingestor.get_db_connection")
def test_ingestor_postgres_init_success(mock_get_db_conn, mock_client):
    # Given: DATABASE_URL is set and connection is successful
    mock_conn = MagicMock()
    mock_cur = MagicMock()
    mock_conn.cursor.return_value.__enter__.return_value = mock_cur
    mock_get_db_conn.return_value.__enter__.return_value = mock_conn

    with patch.dict(os.environ, {"DATABASE_URL": "postgresql://mock_url"}):
        ingestor = Trading212PriceIngestor(mock_client)
        # Then: get_db_connection is called
        mock_get_db_conn.assert_called_once()
        # And: table creation query is executed
        mock_cur.execute.assert_called()
        assert "CREATE TABLE IF NOT EXISTS live_prices" in mock_cur.execute.call_args_list[0][0][0]
        # And: connection commits
        mock_conn.commit.assert_called_once()


@patch("backtest_engine.live.trading212.ingestor.get_db_connection")
def test_ingestor_postgres_init_failure(mock_get_db_conn, mock_client):
    # Given: DATABASE_URL is set, but connection fails
    mock_get_db_conn.side_effect = RuntimeError("DATABASE_URL not configured")

    with patch.dict(os.environ, {"DATABASE_URL": "postgresql://mock_url"}):
        # When: initializing the ingestor, it should not crash
        ingestor = Trading212PriceIngestor(mock_client)
        # Then: get_db_connection is called
        mock_get_db_conn.assert_called_once()


@patch("backtest_engine.live.trading212.ingestor.get_db_connection")
def test_ingestor_postgres_write(mock_get_db_conn, mock_client):
    # Given: DATABASE_URL is set
    mock_conn = MagicMock()
    mock_cur = MagicMock()
    mock_conn.cursor.return_value.__enter__.return_value = mock_cur
    mock_get_db_conn.return_value.__enter__.return_value = mock_conn

    # Setup ingestor with DATABASE_URL enabled while forcing markets open
    with patch.dict(os.environ, {"DATABASE_URL": "postgresql://mock_url"}):
        ingestor = Trading212PriceIngestor(mock_client)
        ingestor._is_market_open = MagicMock(return_value=True)
        mock_get_db_conn.reset_mock()
        mock_cur.execute.reset_mock()
        mock_cur.executemany.reset_mock()
        mock_conn.commit.reset_mock()

        # When: writing price updates to cache
        prices = {"AAPL": 150.0, "MSFT": 300.0}
        ingestor._write_cache(prices)

        # Then: it writes to PostgreSQL using batched executemany calls
        assert mock_get_db_conn.call_count == 1
        assert mock_cur.executemany.call_count == 2

        # Verify the UPSERT statement is formatted correctly
        calls = mock_cur.executemany.call_args_list
        prices_query, prices_params = calls[0].args
        assert "INSERT INTO live_prices" in prices_query
        assert "ON CONFLICT (ticker)" in prices_query
        assert "DO UPDATE SET price = EXCLUDED.price" in prices_query
        assert prices_params == [("aapl", Decimal("150.0")), ("msft", Decimal("300.0"))]

        candles_query, candles_params = calls[1].args
        assert "INSERT INTO live_candles_1m" in candles_query
        assert len(candles_params) == 2
        assert candles_params[0][0] == "aapl"

        # And connection commits
        mock_conn.commit.assert_called_once()


@patch("run_ingestor.get_redis_client")
@pytest.mark.asyncio
async def test_run_ingestor_postgres_read(mock_get_redis):
    import run_ingestor
    from run_ingestor import get_prices
    from starlette.requests import Request

    # Ensure Redis client is None (fallback to DB)
    mock_get_redis.return_value = None

    # Mock ingestor fallback just in case
    mock_ing = MagicMock()
    mock_ing.read_cache.return_value = {"aapl": 150.0}
    run_ingestor.t212_ingestor = mock_ing

    request = Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/prices",
            "headers": [(b"authorization", b"Bearer test-key")],
        }
    )

    # Case 1: DATABASE_URL is set, asyncpg query succeeds
    mock_conn = MagicMock()
    mock_conn.fetch = AsyncMock(
        return_value=[("AAPL", 155.0), ("MSFT", 305.0)]
    )
    acquire_ctx = MagicMock()
    acquire_ctx.__aenter__ = AsyncMock(return_value=mock_conn)
    acquire_ctx.__aexit__ = AsyncMock(return_value=False)
    mock_pool = MagicMock()
    mock_pool.acquire = MagicMock(return_value=acquire_ctx)
    mock_get_pool = AsyncMock(return_value=mock_pool)

    with patch("run_ingestor.get_async_pool", mock_get_pool), patch.dict(
        os.environ,
        {
            "DATABASE_URL": "postgresql://mock_url",
            "INGESTOR_API_KEY": "test-key",
        },
    ):
        res = await get_prices(request)
        assert res == {"aapl": 155.0, "msft": 305.0}
        mock_get_pool.assert_awaited_once()
        mock_conn.fetch.assert_awaited_once_with(
            "SELECT ticker, price FROM live_prices"
        )

    # Case 2: DATABASE_URL is set, but DB query fails (should fallback to cache)
    mock_get_pool.reset_mock()
    mock_get_pool.side_effect = Exception("DB error")
    with patch("run_ingestor.get_async_pool", mock_get_pool), patch.dict(
        os.environ,
        {
            "DATABASE_URL": "postgresql://mock_url",
            "INGESTOR_API_KEY": "test-key",
        },
    ):
        res = await get_prices(request)
        # Should fallback to local JSON cache
        assert res == {"aapl": 150.0}


# =====================================================================
# R-8 — live_candles_1m retention (30 days, env-overridable)
# =====================================================================

class TestCandlesRetention:
    def test_default_retention_is_30_days(self):
        # Given: no override in the environment
        from backtest_engine.live.ingestion.base import resolve_candles_retention_days

        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("LIVE_CANDLES_RETENTION_DAYS", None)

            # When / Then: the default window is 30 days
            assert resolve_candles_retention_days() == 30

    def test_env_override_is_honoured(self):
        # Given: an explicit 45-day window
        from backtest_engine.live.ingestion.base import resolve_candles_retention_days

        with patch.dict(os.environ, {"LIVE_CANDLES_RETENTION_DAYS": "45"}):

            # When / Then
            assert resolve_candles_retention_days() == 45

    def test_blank_env_falls_back_to_default(self):
        # Given: a whitespace-only override
        from backtest_engine.live.ingestion.base import resolve_candles_retention_days

        with patch.dict(os.environ, {"LIVE_CANDLES_RETENTION_DAYS": "   "}):

            # When / Then
            assert resolve_candles_retention_days() == 30

    def test_non_integer_env_raises(self):
        # Given: a malformed override
        from backtest_engine.live.ingestion.base import resolve_candles_retention_days

        with patch.dict(os.environ, {"LIVE_CANDLES_RETENTION_DAYS": "thirty"}):

            # When / Then: fail fast instead of silently keeping the default
            with pytest.raises(ValueError) as excinfo:
                resolve_candles_retention_days()
        assert "LIVE_CANDLES_RETENTION_DAYS must be an integer" in str(excinfo.value)
        assert "thirty" in str(excinfo.value)

    @pytest.mark.parametrize("raw", ["0", "-1"])
    def test_non_positive_env_raises(self, raw):
        # Given: a zero or negative window
        from backtest_engine.live.ingestion.base import resolve_candles_retention_days

        with patch.dict(os.environ, {"LIVE_CANDLES_RETENTION_DAYS": raw}):

            # When / Then
            with pytest.raises(ValueError) as excinfo:
                resolve_candles_retention_days()
        assert "must be >= 1" in str(excinfo.value)


@patch("backtest_engine.live.trading212.ingestor.get_db_connection")
def test_ingestor_delete_uses_configured_retention(mock_get_db_conn, mock_client):
    # Given: a 45-day retention override and a mocked database
    mock_conn = MagicMock()
    mock_cur = MagicMock()
    mock_conn.cursor.return_value.__enter__.return_value = mock_cur
    mock_get_db_conn.return_value.__enter__.return_value = mock_conn

    with patch.dict(
        os.environ,
        {"DATABASE_URL": "postgresql://mock_url", "LIVE_CANDLES_RETENTION_DAYS": "45"},
    ):
        ingestor = Trading212PriceIngestor(mock_client)
        ingestor._is_market_open = MagicMock(return_value=True)
        mock_get_db_conn.reset_mock()
        mock_cur.execute.reset_mock()

        # When: a price batch is persisted
        ingestor._write_cache({"AAPL": 150.0})

    # Then: exactly one parameterised DELETE runs with the configured window
    delete_calls = [
        call for call in mock_cur.execute.call_args_list
        if "DELETE FROM live_candles_1m" in call[0][0]
    ]
    assert len(delete_calls) == 1
    assert "make_interval(days => %s)" in delete_calls[0][0][0]
    assert delete_calls[0][0][1] == (45,)
