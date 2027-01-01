import asyncio
import copy
import hashlib
import logging
import os
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import requests
from fastapi.testclient import TestClient

from backtest_engine.live.controls import PreTradeController, PreTradeControlError
from backtest_engine.live.kill_switch import KillSwitchListener, set_trading_suspended
from backtest_engine.live.paper_trading.order_execution import (
    OrderExecutionService,
    OrderOutcome,
    execute_panic_liquidation,
)
from backtest_engine.live.paper_trading.signal_executor import SignalExecutor
from backtest_engine.live.trading212.client import (
    Trading212Client,
    Trading212DuplicateOrderError,
    Trading212OrderUncertainError,
    Trading212PositionUnavailableError,
    Trading212ExecutionError,
)
from backtest_engine.live.trading212.config import Trading212Config
from run_paper_trader import RedisRateLimiterMiddleware, app


def _make_client(monkeypatch, secret="demo_secret"):
    digest = hashlib.sha256(secret.encode()).hexdigest()
    monkeypatch.setenv("T212_ENV", "demo")
    monkeypatch.setenv("T212_API_KEY_ID", "demo_key")
    monkeypatch.setenv("T212_API_SECRET", secret)
    monkeypatch.setenv("T212_DEMO_API_KEY_ID", "demo_key")
    monkeypatch.setenv("T212_DEMO_API_SECRET", secret)
    monkeypatch.setenv("EXPECTED_T212_DEMO_KEY_HASH", digest)
    monkeypatch.setenv("EXPECTED_T212_LIVE_KEY_HASH", hashlib.sha256(b"live_other").hexdigest())
    config = Trading212Config(dotenv_path="/nonexistent", env="demo")
    return Trading212Client(config)


# ── AUD-01 ──────────────────────────────────────────────────────────────
def test_aud01_cancel_order_empty_200_returns_empty_dict(monkeypatch):
    """
    // Given: A T212 DELETE order response with a 200 status and an empty body
    // When:  cancel_order() parses the response
    // Then:  It returns an empty dict instead of raising a JSON decoding error
    """
    client = _make_client(monkeypatch)
    response = MagicMock()
    response.content = b""
    with patch.object(client, "_request", return_value=response):
        assert client.cancel_order("123") == {}


@pytest.mark.asyncio
async def test_aud01_kill_switch_uses_id_and_isolates_cancel_failures(monkeypatch, caplog):
    """
    // Given: Three pending orders using either "id" or legacy "orderId", with the first cancellation failing
    // When:  KillSwitchListener.trigger_kill() executes
    // Then:  All three orders are attempted in order, the failure is logged and no global success is claimed
    """
    monkeypatch.setenv("PAPER_TRADER_ENV", "p0-test")
    set_trading_suspended(False)
    mock_client = MagicMock()
    mock_client.get_pending_orders.return_value = [
        {"id": 111, "ticker": "A"},
        {"orderId": 222, "ticker": "B"},
        {"id": 333, "ticker": "C"},
    ]
    mock_client.cancel_order.side_effect = [RuntimeError("404"), {}, {}]
    engine = MagicMock()
    engine.t212_client = mock_client
    listener = KillSwitchListener(engine, redis_url="redis://localhost:6379")

    with patch("backtest_engine.live.kill_switch.suspend_trading", new=AsyncMock()), \
         patch("backtest_engine.live.kill_switch._write_confirmation"), \
         caplog.at_level(logging.ERROR):
        await listener.trigger_kill()

    assert [c.args[0] for c in mock_client.cancel_order.call_args_list] == ["111", "222", "333"]
    assert "cancellation incomplete" in caplog.text
    set_trading_suspended(False)


# ── AUD-02 / AUD-03 ────────────────────────────────────────────────────
def test_aud02_positions_failure_is_fail_closed_for_sell(monkeypatch):
    """
    // Given: A SELL order and a broker positions endpoint failing with a runtime error
    // When:  place_market_order() checks broker holdings
    // Then:  Trading212PositionUnavailableError is raised and no order POST is sent
    """
    client = _make_client(monkeypatch)
    client._get_instrument_currency = MagicMock(return_value="EUR")
    client.get_positions = MagicMock(side_effect=RuntimeError("timeout"))
    client._request = MagicMock()
    with patch("backtest_engine.live.connection.get_redis_client", return_value=None):
        with pytest.raises(Trading212PositionUnavailableError):
            client.place_market_order(
                "SAPd_EQ", -1.0,
                current_nav=Decimal("10000"), price=Decimal("100"),
                current_position_qty=Decimal("1"), reference_price=Decimal("100"),
            )
    client._request.assert_not_called()


def test_aud02_zero_broker_position_never_returns_filled(monkeypatch):
    """
    // Given: A SELL order while the broker reports no position on the instrument
    // When:  place_market_order() validates broker holdings
    // Then:  It returns SKIPPED with zero filled quantity and sends no POST
    """
    client = _make_client(monkeypatch)
    client._get_instrument_currency = MagicMock(return_value="EUR")
    client.get_positions = MagicMock(return_value=[])
    client._request = MagicMock()
    with patch("backtest_engine.live.connection.get_redis_client", return_value=None):
        result = client.place_market_order(
            "SAPd_EQ", -1.0,
            current_nav=Decimal("10000"), price=Decimal("100"),
            current_position_qty=Decimal("1"), reference_price=Decimal("100"),
        )
    assert result["status"] == "SKIPPED"
    assert result["filled_quantity"] == 0.0
    client._request.assert_not_called()


def test_aud03_non_400_4xx_does_not_raise_unbound_local(monkeypatch):
    """
    // Given: An order POST rejected with HTTP 422 (non-400 4xx)
    // When:  place_market_order() handles the HTTPError
    // Then:  The original HTTPError propagates with broker detail instead of an UnboundLocalError
    """
    client = _make_client(monkeypatch)
    client._get_instrument_currency = MagicMock(return_value="EUR")
    response = requests.Response()
    response.status_code = 422
    response._content = b'{"detail":"unprocessable"}'
    client._request = MagicMock(side_effect=requests.exceptions.HTTPError("422", response=response))
    with patch("backtest_engine.live.connection.get_redis_client", return_value=None):
        with pytest.raises(requests.exceptions.HTTPError):
            client.place_market_order(
                "SAPd_EQ", 1.0,
                current_nav=Decimal("10000"), price=Decimal("100"),
                current_position_qty=Decimal("0"), reference_price=Decimal("100"),
            )


def test_aud03_timeout_reconciles_pending_order_without_second_post(monkeypatch):
    """
    // Given: A BUY POST that times out while a matching FILLED order is visible in pending orders
    // When:  place_market_order() reconciles the ambiguous submission
    // Then:  It returns the reconciled FILLED order and never sends a second POST
    """
    client = _make_client(monkeypatch)
    client._get_instrument_currency = MagicMock(return_value="EUR")
    started = datetime.now(timezone.utc)
    calls = []

    def fake_request(method, endpoint, **kwargs):
        calls.append((method, endpoint))
        if method == "POST":
            raise requests.exceptions.Timeout("lost response")
        if endpoint == "/equity/orders":
            resp = MagicMock()
            resp.json.return_value = [{
                "id": 77,
                "ticker": "SAPd_EQ",
                "side": "BUY",
                "quantity": 2.0,
                "status": "FILLED",
                "filledQuantity": 2.0,
                "fillPrice": 101.5,
                "createdAt": datetime.now(timezone.utc).isoformat(),
            }]
            return resp
        if endpoint == "/equity/history/orders":
            resp = MagicMock()
            resp.json.return_value = {"items": [], "nextPagePath": None}
            return resp
        raise AssertionError((method, endpoint))

    client._request = MagicMock(side_effect=fake_request)
    with patch("backtest_engine.live.connection.get_redis_client", return_value=None):
        result = client.place_market_order(
            "SAPd_EQ", 2.0,
            current_nav=Decimal("10000"), price=Decimal("100"),
            current_position_qty=Decimal("0"), reference_price=Decimal("100"),
        )
    assert result["status"] == "FILLED"
    assert result["reconciled"] is True
    assert result["filled_quantity"] == 2.0
    assert sum(1 for m, _ in calls if m == "POST") == 1


def test_aud03_unresolved_timeout_is_uncertain_not_retried(monkeypatch):
    """
    // Given: A BUY POST timing out and no matching broker order in pending/history
    // When:  place_market_order() reconciles the ambiguous submission
    // Then:  Trading212OrderUncertainError is raised after exactly one POST
    """
    client = _make_client(monkeypatch)
    client._get_instrument_currency = MagicMock(return_value="EUR")
    client._request = MagicMock(side_effect=requests.exceptions.Timeout("lost"))
    with patch("backtest_engine.live.connection.get_redis_client", return_value=None):
        with pytest.raises(Trading212OrderUncertainError):
            client.place_market_order(
                "SAPd_EQ", 1.0,
                current_nav=Decimal("10000"), price=Decimal("100"),
                current_position_qty=Decimal("0"), reference_price=Decimal("100"),
            )
    post_calls = [c for c in client._request.call_args_list if c.args[0] == "POST"]
    assert len(post_calls) == 1


# ── AUD-19 / AUD-23 ────────────────────────────────────────────────────
def test_exit_rule_bar_counter_does_not_double_count_same_live_bar():
    """
    // Given: A SafetyStopExitRule evaluated twice on the same live bar id, then a new bar id
    // When:  evaluate() runs on each call
    // Then:  The bar counter increments once per closed bar and triggers on the second distinct bar
    """
    from backtest_engine.broker import BrokerConfig, BrokerSimulator, Position, SafetyStopExitRule
    broker = BrokerSimulator(BrokerConfig())
    rule = SafetyStopExitRule(broker, mode="Max bars only", max_bars=2)
    pos = Position(signed_quantity=1.0, average_price=100.0)
    bar = {"close": 100.0, "timestamp": datetime.now(timezone.utc), "bar_id": "closed-1"}
    assert rule.evaluate(bar, pos) is None
    assert rule.evaluate(bar, pos) is None  # same closed bar -> still 1, not 2
    assert rule.bars_in_trade == 1
    bar2 = dict(bar, bar_id="closed-2")
    assert rule.evaluate(bar2, pos) is not None
    assert rule.bars_in_trade == 2


# ── AUD-29 ─────────────────────────────────────────────────────────────
def test_aud29_reducing_exit_exempt_from_price_collar():
    """
    // Given: A strictly position-reducing SELL at 90 against a 100 reference (10% gap)
    // When:  PreTradeController.check_limits() runs
    // Then:  The reducing exit is exempt from the 3% price collar and passes
    """
    ptc = PreTradeController(max_trade_pct_nav=Decimal("0.10"), max_asset_pct_nav=Decimal("0.30"), price_collar_pct=Decimal("0.03"))
    ptc.check_limits(
        ticker="SAP", quantity=Decimal("-10"), price=Decimal("90"),
        current_nav=Decimal("5000"), current_position_qty=Decimal("10"),
        reference_price=Decimal("100"),
    )


# ── AUD-30 ─────────────────────────────────────────────────────────────
def test_aud30_targeted_bootstrap_only_when_routing_enabled_and_runs_off_thread(monkeypatch):
    """
    // Given: A SignalExecutor with a bootstrapper and T212 routing disabled, then enabled
    // When:  _schedule_targeted_bootstrap() is called for one asset
    // Then:  No bootstrap runs when routing is off; when on, it runs in a thread for that asset only
    """
    monkeypatch.setenv("T212_PAPER_ROUTING_ENABLED", "false")
    executor = SignalExecutor(t212_client=MagicMock(), is_market_open_func=lambda _: True)
    bootstrapper = MagicMock()
    executor._t212_bootstrapper = bootstrapper
    executor._schedule_targeted_bootstrap("SAP")
    bootstrapper.bootstrap.assert_not_called()

    monkeypatch.setenv("T212_PAPER_ROUTING_ENABLED", "true")

    class InlineThread:
        def __init__(self, target, **kwargs):
            self.target = target
        def start(self):
            self.target()

    with patch("backtest_engine.live.paper_trading.signal_executor.threading.Thread", InlineThread):
        executor._schedule_targeted_bootstrap("SAP")
    bootstrapper.bootstrap.assert_called_once_with(assets=["SAP"])


# ── AUD-04 ─────────────────────────────────────────────────────────────
def test_aud04_fast_cycle_skips_when_cycle_lock_is_held():
    """
    // Given: A PaperTradingEngine whose _cycle_lock is already acquired
    // When:  _run_fast_cycle() runs concurrently
    // Then:  It returns immediately without opening a DB connection
    """
    from backtest_engine.live.paper_trading.engine import PaperTradingEngine
    engine = PaperTradingEngine(db_url="sqlite:///:memory:")
    engine._clients_warmed_up = True
    assert engine._cycle_lock.acquire(blocking=False)
    try:
        with patch("backtest_engine.live.connection.get_db_connection") as mock_db:
            engine._run_fast_cycle()
        mock_db.assert_not_called()
    finally:
        engine._cycle_lock.release()


# ── AUD-18 ─────────────────────────────────────────────────────────────
def test_aud18_panic_reports_failure_and_keeps_unfilled_positions():
    """
    // Given: One paper position whose panic SELL remains PENDING on the broker
    // When:  execute_panic_liquidation() runs
    // Then:  It returns partial_failure with zero closed positions and reports the unfilled position
    """
    client = MagicMock()
    client.cancel_pending_orders.return_value = {"cancelled_ids": [1], "failures": []}
    resolver = MagicMock()
    resolver.resolve.return_value = "SAPd_EQ"
    now = datetime.now(timezone.utc)
    conn = MagicMock()
    conn.__enter__.return_value = conn
    cur = conn.cursor.return_value.__enter__.return_value
    cur.fetchall.side_effect = [
        [(10, "SAP", "strat", "5m", Decimal("2"), Decimal("100"), Decimal("110"))],
        [("sap", Decimal("110"), now)],
    ]
    cur.fetchone.return_value = (Decimal("10000"),)

    with patch("backtest_engine.live.connection.get_db_connection", return_value=conn), \
         patch.object(OrderExecutionService, "submit_order", return_value=OrderOutcome(
             intent_id="i1", status="PENDING", requested_qty=Decimal("2"),
             filled_qty=Decimal("0"), applied_qty=Decimal("0"),
             position_id=10, position_qty=Decimal("2"),
         )):
        result = execute_panic_liquidation(client, resolver)

    assert result["status"] == "partial_failure"
    assert result["closed_positions_count"] == 0
    client.cancel_pending_orders.assert_called_once()


# ── AUD-20 ─────────────────────────────────────────────────────────────
def test_aud20_rounding_never_increases_quantity():
    """
    // Given: A positive quantity with more decimals than the allowed precision
    // When:  _round_qty_down() quantizes it
    // Then:  The quantity is rounded toward zero and never increases
    """
    assert SignalExecutor._round_qty_down(Decimal("13.256789"), 3) == Decimal("13.256")


# ── AUD-21 ─────────────────────────────────────────────────────────────
def test_aud21_rate_limit_ignores_forged_xff_and_bounds_key_space():
    """
    // Given: Two /api/login requests with forged X-Forwarded-For headers from the same peer
    // When:  RedisRateLimiterMiddleware computes the rate-limit key
    // Then:  The key is based on request.client.host and both requests share rate_limit:login:testclient
    """
    mock_redis = MagicMock()
    mock_redis.eval = AsyncMock(return_value=1)
    client = TestClient(app)
    with patch("backtest_engine.live.connection.get_async_redis_client", return_value=mock_redis):
        client.get("/api/login", headers={"X-Forwarded-For": "1.2.3.4"})
        first_key = mock_redis.eval.await_args.args[2]
        client.get("/api/login", headers={"X-Forwarded-For": "9.9.9.9"})
    assert first_key == "rate_limit:login:testclient"
    assert mock_redis.eval.await_args.args[2] == first_key


def test_aud21_429_includes_security_headers():
    """
    // Given: A Redis rate-limit counter already above the /api/login threshold
    // When:  The middleware returns a 429 response
    // Then:  SecurityHeadersMiddleware still adds X-Content-Type-Options and X-Frame-Options
    """
    mock_redis = MagicMock()
    mock_redis.eval = AsyncMock(return_value=999)
    client = TestClient(app)
    with patch("backtest_engine.live.connection.get_async_redis_client", return_value=mock_redis):
        response = client.get("/api/login")
    assert response.status_code == 429
    assert response.headers["X-Content-Type-Options"] == "nosniff"
    assert response.headers["X-Frame-Options"] == "DENY"


# ── AUD-19 ─────────────────────────────────────────────────────────────
def test_aud19_exit_rules_still_evaluated_when_closed_bar_already_processed():
    """
    // Given: An open position whose closed-bar strategy signal was already consumed and a live price drop
    // When:  evaluate_and_execute_strategies() runs on the next cycle
    // Then:  The intrabar ExitRule still triggers and closes the paper position
    """
    import pandas as pd

    mock_conn = MagicMock()
    cur = mock_conn.cursor.return_value.__enter__.return_value
    cur.fetchall.side_effect = [
        [(101, "hma_crossover", "AAPL", "5m", Decimal("0.10"), Decimal("100000"),
          Decimal("5000"), Decimal("10000"), Decimal("200"),
          {"enable_stop_loss": True, "stop_loss_pct": 1.0})],
        [(401, "AAPL", "hma_crossover", Decimal("10.0"), Decimal("150.0"), "5m",
          datetime.now(timezone.utc) - timedelta(minutes=10))],
        [("trading212", Decimal("100000"), Decimal("100000"))],
        [
            (datetime.now(), 150.0, 151.0, 149.0, 150.5),
            (datetime.now(), 150.5, 152.0, 150.0, 151.0),
            (datetime.now(), 151.0, 153.0, 151.0, 152.0),
            (datetime.now(), 152.0, 154.0, 152.0, 153.0),
            (datetime.now(), 153.0, 155.0, 153.0, 154.0),
            (datetime.now(), 154.0, 156.0, 154.0, 155.0),
            (datetime.now(), 155.0, 157.0, 155.0, 156.0),
            (datetime.now(), 156.0, 158.0, 156.0, 157.0),
            (datetime.now(), 157.0, 159.0, 157.0, 158.0),
            (datetime.now(), 158.0, 160.0, 158.0, 159.0),
            (datetime.now(), 159.0, 161.0, 159.0, 160.0),
        ],
    ]
    cur.fetchone.side_effect = [
        (Decimal("100.0"), datetime.now(timezone.utc)),  # live price drops >1%
        (Decimal("100000.0"),),  # locked cash for paper SELL
        (401,),  # DELETE RETURNING id
    ]
    idx = pd.date_range("2023-10-04 12:00:00", periods=3, freq="5min", tz="UTC")
    last_closed_time = idx[1]
    resampled = pd.DataFrame(
        {"open": [150.0, 155.0, 160.0], "high": [151.0, 156.0, 161.0],
         "low": [149.0, 154.0, 159.0], "close": [150.5, 162.0, 165.0]},
        index=idx,
    )
    executor = SignalExecutor(is_market_open_func=lambda _: True)
    # The strategy signal for this closed bar was ALREADY consumed previously.
    executor._last_eval_timestamps[101] = last_closed_time

    with patch("pandas.DataFrame.resample") as mock_resample, \
         patch.object(SignalExecutor, "_compute_min_bars_needed", return_value=2):
        mock_resample.return_value.agg.return_value.dropna.return_value = resampled
        executor.evaluate_and_execute_strategies(mock_conn)

    delete_calls = [
        c for c in cur.execute.call_args_list
        if "DELETE FROM paper_positions" in c.args[0]
    ]
    assert len(delete_calls) == 1


# ── AUD-20 / AUD-03 durable order service ───────────────────────────────
class _FakeCursor:
    def __init__(self, db):
        self.db = db
        self._one = None
        self._many = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def fetchone(self):
        return self._one

    def fetchall(self):
        return list(self._many)

    def _pos_by_id(self, pos_id):
        for key, pos in self.db.state["positions"].items():
            if pos["id"] == pos_id:
                return key, pos
        return None, None

    def execute(self, sql, params=()):
        s = " ".join(sql.split())
        params = tuple(params or ())
        st = self.db.state
        self._one = None
        self._many = []

        if s.startswith("SELECT id::text FROM paper_order_intents WHERE source"):
            for intent in st["intents"].values():
                if intent["status"] in ("RESERVED", "SUBMITTED", "UNKNOWN"):
                    self._one = (intent["id"],)
                    return
            return
        if s.startswith("SELECT paper_cash_balance, total_nav FROM paper_portfolio_balance"):
            self._one = (st["cash"], st["nav"])
            return
        if s.startswith("SELECT COALESCE(SUM(qty), 0) FROM paper_positions"):
            asset = params[0].lower()
            total = sum(
                (p["qty"] for (a, _s, _t), p in st["positions"].items() if a == asset),
                Decimal("0"),
            )
            self._one = (total,)
            return
        if s.startswith("SELECT COALESCE(SUM(reserved_cash), 0) FROM paper_order_intents"):
            total = sum(
                (i["reserved_cash"] for i in st["intents"].values()
                 if i["side"] == "BUY" and i["status"] in ("RESERVED", "SUBMITTED")),
                Decimal("0"),
            )
            self._one = (total,)
            return
        if s.startswith("SELECT id, qty FROM paper_positions"):
            key = (params[0].lower(), params[1], params[2])
            pos = st["positions"].get(key)
            self._one = (pos["id"], pos["qty"]) if pos else None
            return
        if s.startswith("INSERT INTO paper_order_intents"):
            intent_id, source, asset, broker_ticker, strategy_name, timeframe, side, requested, reserved, exit_reason = params
            now = datetime.now(timezone.utc)
            st["intents"][str(intent_id)] = {
                "id": str(intent_id), "source": source, "asset": asset,
                "broker_ticker": broker_ticker, "strategy_name": strategy_name,
                "timeframe": timeframe, "side": side,
                "requested_qty": Decimal(str(requested)),
                "reserved_cash": Decimal(str(reserved)),
                "status": "RESERVED", "broker_order_id": None,
                "filled_qty": Decimal("0"), "applied_qty": Decimal("0"),
                "fill_price": None, "exit_reason": exit_reason, "error": None,
                "created_at": now, "updated_at": now,
            }
            return
        if s.startswith("UPDATE paper_order_intents SET status = 'SUBMITTED'"):
            st["intents"][str(params[0])]["status"] = "SUBMITTED"
            return
        if s.startswith("UPDATE paper_order_intents SET status = %s, error = %s"):
            status, error, _status2, intent_id = params
            intent = st["intents"][str(intent_id)]
            intent["status"] = status
            intent["error"] = error
            if status == "FAILED":
                intent["reserved_cash"] = Decimal("0")
            return
        if "FROM paper_order_intents WHERE id = %s::uuid FOR UPDATE" in s:
            intent = st["intents"].get(str(params[0]))
            if intent is None:
                self._one = None
                return
            self._one = tuple(intent[col] for col in (
                "id", "asset", "broker_ticker", "strategy_name", "timeframe", "side",
                "requested_qty", "reserved_cash", "status", "broker_order_id",
                "filled_qty", "applied_qty", "fill_price", "exit_reason", "error",
                "created_at", "updated_at",
            ))
            return
        if s.startswith("UPDATE paper_order_intents SET status = %s, broker_order_id = COALESCE(%s, broker_order_id), filled_qty = %s, error = %s"):
            status, broker_order_id, filled, error, intent_id = params
            intent = st["intents"][str(intent_id)]
            intent["status"] = status
            if broker_order_id is not None:
                intent["broker_order_id"] = broker_order_id
            intent["filled_qty"] = Decimal(str(filled))
            intent["error"] = error
            return
        if s.startswith("UPDATE paper_order_intents SET status = %s, broker_order_id = COALESCE(%s, broker_order_id), filled_qty = %s, fill_price = %s, error = %s"):
            status, broker_order_id, filled, fill_price, error, intent_id = params
            intent = st["intents"][str(intent_id)]
            intent["status"] = status
            if broker_order_id is not None:
                intent["broker_order_id"] = broker_order_id
            intent["filled_qty"] = Decimal(str(filled))
            if fill_price is not None:
                intent["fill_price"] = Decimal(str(fill_price))
            intent["error"] = error
            return
        if s.startswith("UPDATE paper_order_intents SET status = %s, broker_order_id = COALESCE(%s, broker_order_id), filled_qty = %s, applied_qty = %s, fill_price = COALESCE(%s, fill_price), reserved_cash = %s, error = %s"):
            status, broker_order_id, filled, applied, fill_price, reserved, error, intent_id = params
            intent = st["intents"][str(intent_id)]
            intent["status"] = status
            if broker_order_id is not None:
                intent["broker_order_id"] = broker_order_id
            intent["filled_qty"] = Decimal(str(filled))
            intent["applied_qty"] = Decimal(str(applied))
            if fill_price is not None:
                intent["fill_price"] = Decimal(str(fill_price))
            intent["reserved_cash"] = Decimal(str(reserved))
            intent["error"] = error
            return
        if s.startswith("SELECT id, qty, entry_price FROM paper_positions"):
            key = (params[0].lower(), params[1], params[2])
            pos = st["positions"].get(key)
            self._one = (pos["id"], pos["qty"], pos["entry_price"]) if pos else None
            return
        if s.startswith("UPDATE paper_positions SET qty = %s, entry_price = %s"):
            new_qty, new_entry, fill_price, pos_id = params
            _key, pos = self._pos_by_id(pos_id)
            pos["qty"] = Decimal(str(new_qty))
            pos["entry_price"] = Decimal(str(new_entry))
            pos["current_price"] = Decimal(str(fill_price))
            return
        if s.startswith("UPDATE paper_positions SET qty = %s, current_price = %s"):
            remaining, fill_price, pos_id = params
            _key, pos = self._pos_by_id(pos_id)
            pos["qty"] = Decimal(str(remaining))
            pos["current_price"] = Decimal(str(fill_price))
            return
        if s.startswith("INSERT INTO paper_positions"):
            asset, strategy_name, timeframe, delta, fill_price, current_price = params
            pos_id = st["next_pos_id"]
            st["next_pos_id"] += 1
            st["positions"][(asset.lower(), strategy_name, timeframe)] = {
                "id": pos_id, "qty": Decimal(str(delta)),
                "entry_price": Decimal(str(fill_price)),
                "current_price": Decimal(str(current_price)),
            }
            self._one = (pos_id,)
            return
        if s.startswith("UPDATE paper_portfolio_balance SET paper_cash_balance = GREATEST(0, paper_cash_balance - %s)"):
            actual_cost = Decimal(str(params[0]))
            st["cash"] = max(Decimal("0"), st["cash"] - actual_cost)
            return
        if s.startswith("UPDATE paper_portfolio_balance SET paper_cash_balance = paper_cash_balance + %s"):
            revenue = Decimal(str(params[0]))
            st["cash"] = st["cash"] + revenue
            return
        if s.startswith("INSERT INTO paper_transactions"):
            if "exit_reason" in s:
                asset, strategy_name, qty, price, total_value, exit_reason = params
                st["transactions"].append({
                    "asset": asset, "strategy_name": strategy_name, "action": "SELL",
                    "qty": Decimal(str(qty)), "price": Decimal(str(price)),
                    "total_value": Decimal(str(total_value)), "exit_reason": exit_reason,
                })
            else:
                asset, strategy_name, qty, price, total_value = params
                st["transactions"].append({
                    "asset": asset, "strategy_name": strategy_name, "action": "BUY",
                    "qty": Decimal(str(qty)), "price": Decimal(str(price)),
                    "total_value": Decimal(str(total_value)),
                })
            return
        if s.startswith("DELETE FROM paper_positions WHERE id = %s"):
            key, _pos = self._pos_by_id(params[0])
            if key is not None:
                st["positions"].pop(key, None)
            return
        if s.startswith("SELECT id::text, side, broker_ticker, requested_qty, status, broker_order_id, created_at, updated_at FROM paper_order_intents"):
            rows = []
            for intent in sorted(st["intents"].values(), key=lambda i: i["created_at"]):
                if intent["status"] in ("RESERVED", "SUBMITTED", "UNKNOWN"):
                    rows.append((
                        intent["id"], intent["side"], intent["broker_ticker"],
                        intent["requested_qty"], intent["status"],
                        intent["broker_order_id"], intent["created_at"],
                        intent["updated_at"],
                    ))
            self._many = rows
            return
        if s.startswith("UPDATE paper_order_intents SET status='FAILED', reserved_cash=0"):
            intent = st["intents"][str(params[0])]
            intent["status"] = "FAILED"
            intent["reserved_cash"] = Decimal("0")
            intent["error"] = "Abandoned reservation before broker submission"
            return
        if s.startswith("UPDATE paper_order_intents SET status='UNKNOWN'"):
            intent = st["intents"][str(params[0])]
            intent["status"] = "UNKNOWN"
            intent["error"] = "Broker outcome unresolved; blocking instrument until manual reconciliation"
            return
        if s.startswith("SELECT id, asset, strategy_name, timeframe, qty, entry_price, current_price FROM paper_positions ORDER BY id"):
            rows = []
            for (asset, strategy, timeframe), pos in sorted(st["positions"].items(), key=lambda kv: kv[1]["id"]):
                rows.append((
                    pos["id"], pos.get("asset", asset), strategy, timeframe, pos["qty"],
                    pos["entry_price"], pos["current_price"],
                ))
            self._many = rows
            return
        if s.startswith("SELECT LOWER(ticker), price, updated_at FROM live_prices"):
            self._many = list(st["prices"])
            return
        if s.startswith("SELECT total_nav FROM paper_portfolio_balance"):
            self._one = (st["nav"],)
            return
        if s.startswith("UPDATE paper_portfolio_balance b SET total_nav"):
            exposure = sum(
                (p["qty"] * p["current_price"] for p in st["positions"].values()),
                Decimal("0"),
            )
            st["nav"] = st["cash"] + exposure
            return
        raise AssertionError(f"Unhandled SQL in FakeDB: {s}")


class _FakeDB:
    def __init__(self, *, cash=Decimal("10000"), nav=Decimal("10000"), positions=None, prices=None):
        self.state = {
            "cash": Decimal(str(cash)),
            "nav": Decimal(str(nav)),
            "positions": copy.deepcopy(positions or {}),
            "intents": {},
            "transactions": [],
            "next_pos_id": 100,
            "prices": list(prices or []),
        }
        self._committed = copy.deepcopy(self.state)

    def cursor(self):
        return _FakeCursor(self)

    def commit(self):
        self._committed = copy.deepcopy(self.state)

    def rollback(self):
        self.state.clear()
        self.state.update(copy.deepcopy(self._committed))

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def test_p0_order_service_buy_partial_fill_applies_broker_delta_only():
    """
    // Given: A routed BUY intent for 10 units @100 with 10000 cash and a broker partial fill of 4 @99
    // When:  OrderExecutionService.submit_order reserves, submits and finalizes the intent
    // Then:  Only the broker-confirmed 4 units are booked at 99, reservation is released and intent is PARTIAL
    """
    client = MagicMock()
    client.place_market_order.return_value = {
        "id": "55", "status": "FILLED", "broker_status": "FILLED",
        "filled_quantity": 4.0, "fill_price": 99.0,
    }
    db = _FakeDB()
    service = OrderExecutionService(client)

    outcome = service.submit_order(
        db, side="BUY", asset="SAP", broker_ticker="SAPd_EQ",
        strategy_name="s", timeframe="5m", quantity=Decimal("10"),
        price=Decimal("100"), reference_price=Decimal("100"),
    )

    assert outcome.status == "PARTIAL"
    assert outcome.applied_qty == Decimal("4.0")
    assert outcome.filled_qty == Decimal("4.0")
    assert outcome.cash_balance == Decimal("9604.0")
    assert outcome.position_qty == Decimal("4.0")
    assert db.state["cash"] == Decimal("9604.0")
    intent = next(iter(db.state["intents"].values()))
    assert intent["status"] == "PARTIAL"
    assert intent["reserved_cash"] == Decimal("0")
    assert intent["applied_qty"] == Decimal("4.0")
    assert db.state["transactions"][0]["action"] == "BUY"
    assert db.state["transactions"][0]["qty"] == Decimal("4.0")
    client.place_market_order.assert_called_once()
    assert client.place_market_order.call_args.kwargs["require_lock"] is True
    assert client.place_market_order.call_args.kwargs["quantity"] == 10.0


def test_p0_order_service_unknown_blocks_new_orders_and_reconciles_fill(monkeypatch):
    """
    // Given: A BUY submission raising Trading212OrderUncertainError, then a broker FILLED order found later
    // When:  A second order is attempted on the same asset, then reconcile_pending_intents runs
    // Then:  The asset is blocked while UNKNOWN and the confirmed fill is applied exactly once
    """
    client = _make_client(monkeypatch)
    client.place_market_order = MagicMock(side_effect=Trading212OrderUncertainError("timeout"))
    db = _FakeDB()
    service = OrderExecutionService(client)

    first = service.submit_order(
        db, side="BUY", asset="SAP", broker_ticker="SAPd_EQ",
        strategy_name="s", timeframe="5m", quantity=Decimal("10"),
        price=Decimal("100"), reference_price=Decimal("100"),
    )
    assert first.status == "UNCERTAIN"
    intent = next(iter(db.state["intents"].values()))
    assert intent["status"] == "UNKNOWN"
    assert intent["reserved_cash"] == Decimal("1000")
    assert db.state["cash"] == Decimal("10000")

    client.place_market_order.reset_mock()
    second = service.submit_order(
        db, side="BUY", asset="SAP", broker_ticker="SAPd_EQ",
        strategy_name="s", timeframe="5m", quantity=Decimal("1"),
        price=Decimal("100"), reference_price=Decimal("100"),
    )
    assert second.status == "FAILED"
    assert "already open" in (second.error or "")
    client.place_market_order.assert_not_called()

    intent = next(iter(db.state["intents"].values()))
    intent["broker_order_id"] = "77"
    intent["created_at"] = datetime.now(timezone.utc) - timedelta(seconds=120)
    intent["updated_at"] = datetime.now(timezone.utc) - timedelta(seconds=120)
    client.get_order = MagicMock(return_value={
        "id": "77", "status": "FILLED", "filledQuantity": "10", "fillPrice": "100",
    })

    outcomes = service.reconcile_pending_intents(db)
    assert len(outcomes) == 1
    assert outcomes[0].status == "FILLED"
    assert db.state["cash"] == Decimal("9000")
    assert intent["status"] == "FILLED"
    assert intent["applied_qty"] == Decimal("10")
    assert intent["reserved_cash"] == Decimal("0")
    assert db.state["positions"][("sap", "s", "5m")]["qty"] == Decimal("10")


def test_p0_order_service_failed_submission_releases_reserved_cash():
    """
    // Given: A routed BUY intent for 1000 notional that the broker rejects with an exception
    // When:  OrderExecutionService.submit_order finalizes the failure
    // Then:  The intent is FAILED, the reservation is zeroed and paper cash is unchanged
    """
    client = MagicMock()
    client.place_market_order.side_effect = RuntimeError("400 rejected")
    db = _FakeDB()
    service = OrderExecutionService(client)

    outcome = service.submit_order(
        db, side="BUY", asset="SAP", broker_ticker="SAPd_EQ",
        strategy_name="s", timeframe="5m", quantity=Decimal("10"),
        price=Decimal("100"), reference_price=Decimal("100"),
    )

    assert outcome.status == "FAILED"
    intent = next(iter(db.state["intents"].values()))
    assert intent["status"] == "FAILED"
    assert intent["reserved_cash"] == Decimal("0")
    assert db.state["cash"] == Decimal("10000")
    assert db.state["positions"] == {}


def test_p0_order_service_sell_applies_broker_partial_and_keeps_residual_position():
    """
    // Given: A paper position of 10 units and a broker SELL that fills only 4 units @95
    // When:  OrderExecutionService.submit_order finalizes the SELL intent
    // Then:  Cash is credited with the real fill, the residual position is 6 and status is PARTIAL
    """
    position = {
        ("sap", "s", "5m"): {
            "id": 7, "qty": Decimal("10"), "entry_price": Decimal("80"),
            "current_price": Decimal("100"),
        }
    }
    db = _FakeDB(cash=Decimal("5000"), nav=Decimal("5800"), positions=position)
    client = MagicMock()
    client.place_market_order.return_value = {
        "id": "88", "status": "FILLED", "broker_status": "FILLED",
        "filled_quantity": 4.0, "fill_price": 95.0,
    }
    service = OrderExecutionService(client)

    outcome = service.submit_order(
        db, side="SELL", asset="SAP", broker_ticker="SAPd_EQ",
        strategy_name="s", timeframe="5m", quantity=Decimal("10"),
        price=Decimal("100"), reference_price=Decimal("100"),
        exit_reason="STOP_LOSS",
    )

    assert outcome.status == "PARTIAL"
    assert outcome.applied_qty == Decimal("4.0")
    assert outcome.position_qty == Decimal("6.0")
    assert db.state["cash"] == Decimal("5380.0")
    assert db.state["positions"][("sap", "s", "5m")]["qty"] == Decimal("6.0")
    sell_tx = db.state["transactions"][0]
    assert sell_tx["action"] == "SELL"
    assert sell_tx["qty"] == Decimal("4.0")
    assert sell_tx["exit_reason"] == "STOP_LOSS"
    assert client.place_market_order.call_args.kwargs["quantity"] == -10.0


def test_aud03_lock_is_per_instrument_and_fails_closed_without_redis(monkeypatch):
    """
    // Given: Two T212 clients and a routed order requiring the distributed lock
    // When:  Lock keys are derived and place_market_order runs without Redis
    // Then:  Lock keys isolate env/account/instrument, TTL is 120s and missing Redis refuses the order
    """
    client = _make_client(monkeypatch)
    key_a = client._order_lock_key("SAPd_EQ")
    key_b = client._order_lock_key("MSFTd_EQ")
    assert key_a != key_b
    assert key_a.endswith(":demo:" + hashlib.sha256(b"demo_key").hexdigest()[:12] + ":sapd_eq")
    assert Trading212Client.LOCK_TTL_SECONDS == 120
    client._get_instrument_currency = MagicMock(return_value="EUR")
    client._request = MagicMock()
    with patch("backtest_engine.live.connection.get_redis_client", return_value=None):
        with pytest.raises(Trading212ExecutionError):
            client.place_market_order(
                "SAPd_EQ", 1.0,
                current_nav=Decimal("10000"), price=Decimal("100"),
                current_position_qty=Decimal("0"), reference_price=Decimal("100"),
                require_lock=True,
            )
    client._request.assert_not_called()


def test_aud03_duplicate_concurrent_order_is_blocked_by_asset_lock(monkeypatch):
    """
    // Given: A Redis asset lock already held by another execution and no matching pending order
    // When:  place_market_order tries to submit on the same instrument
    // Then:  Trading212DuplicateOrderError is raised before any POST
    """
    client = _make_client(monkeypatch)
    client._get_instrument_currency = MagicMock(return_value="EUR")
    client.get_pending_orders = MagicMock(return_value=[])
    client._request = MagicMock()
    fake_redis = MagicMock()
    fake_redis.set.return_value = False
    with patch("backtest_engine.live.connection.get_redis_client", return_value=fake_redis):
        with pytest.raises(Trading212DuplicateOrderError):
            client.place_market_order(
                "SAPd_EQ", 1.0,
                current_nav=Decimal("10000"), price=Decimal("100"),
                current_position_qty=Decimal("0"), reference_price=Decimal("100"),
                require_lock=True,
            )
    fake_redis.set.assert_called_once()
    assert fake_redis.set.call_args.kwargs["ex"] == 120
    assert fake_redis.set.call_args.kwargs["nx"] is True
    client._request.assert_not_called()


def test_aud18_panic_success_reports_closed_position():
    """
    // Given: One paper position with a fresh live price, pending orders cancelled and a confirmed SELL fill
    // When:  execute_panic_liquidation runs
    // Then:  It returns success with one closed position and recalculates total_nav
    """
    client = MagicMock()
    client.cancel_pending_orders.return_value = {"cancelled_ids": [1], "failures": []}
    resolver = MagicMock()
    resolver.resolve.return_value = "SAPd_EQ"
    now = datetime.now(timezone.utc)
    db = _FakeDB(
        cash=Decimal("9000"), nav=Decimal("9220"),
        positions={("sap", "s", "5m"): {
            "id": 10, "asset": "SAP", "qty": Decimal("2"),
            "entry_price": Decimal("100"), "current_price": Decimal("110"),
        }},
        prices=[("sap", Decimal("110"), now)],
    )

    with patch("backtest_engine.live.connection.get_db_connection", return_value=db), \
         patch.object(OrderExecutionService, "submit_order", return_value=OrderOutcome(
             intent_id="i1", status="FILLED", requested_qty=Decimal("2"),
             filled_qty=Decimal("2"), applied_qty=Decimal("2"),
             fill_price=Decimal("110"), position_id=None, position_qty=Decimal("0"),
         )):
        result = execute_panic_liquidation(client, resolver)

    assert result["status"] == "success"
    assert result["closed_positions_count"] == 1
    assert result["closed_assets"] == ["SAP"]
    assert result["failed_positions"] == []
