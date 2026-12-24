import io
import json
import logging
import threading
import time
from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest
import requests

from backtest_engine.live.controls import PreTradeControlError, PreTradeController
from backtest_engine.live.paper_trading.engine import (
    CLIENT_RETRY_INTERVAL_SECONDS,
    PaperTradingEngine,
)
from backtest_engine.live.utils import PeriodicGate
from run_paper_trader import JSONFormatter, setup_papertrader_console_logging


class _FakeClock:
    def __init__(self, start: float = 100.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _make_engine(clock: _FakeClock | None = None) -> PaperTradingEngine:
    eng = PaperTradingEngine(db_url="postgresql://invalid/test")
    if clock is not None:
        eng._t212_retry_gate = PeriodicGate(CLIENT_RETRY_INTERVAL_SECONDS, clock=clock)
        eng._bybit_retry_gate = PeriodicGate(CLIENT_RETRY_INTERVAL_SECONDS, clock=clock)
    return eng


# ---------------------------------------------------------------------------
# 1. PaperTradingEngine._warmup_clients (thread-safety & per-broker retries)
# ---------------------------------------------------------------------------

def test_warmup_concurrent_calls_initialize_t212_once():
    """
    // Given: A fresh PaperTradingEngine with slow T212 get_pending_orders()
    // When:  Two threads call _warmup_clients() simultaneously (fast + eval loops)
    // Then:  T212 and Bybit are initialized exactly once and t212_client stays active
    """
    eng = _make_engine()
    barrier = threading.Barrier(2)
    t212_calls = 0
    bybit_calls = 0
    calls_lock = threading.Lock()
    mock_t212 = MagicMock()
    mock_bybit = MagicMock()

    def fake_get_pending_orders():
        time.sleep(0.05)
        return []

    def fake_t212_client(cfg):
        nonlocal t212_calls
        with calls_lock:
            t212_calls += 1
        mock_t212.get_pending_orders.side_effect = fake_get_pending_orders
        return mock_t212

    def fake_bybit_client(cfg):
        nonlocal bybit_calls
        with calls_lock:
            bybit_calls += 1
        return mock_bybit

    def worker():
        barrier.wait()
        eng._warmup_clients()

    with (
        patch("backtest_engine.live.trading212.config.Trading212Config") as m_t212_cfg,
        patch("backtest_engine.live.trading212.client.Trading212Client", side_effect=fake_t212_client),
        patch("backtest_engine.live.bybit.config.BybitConfig") as m_bybit_cfg,
        patch("backtest_engine.live.bybit.client.BybitClient", side_effect=fake_bybit_client),
    ):
        m_t212_cfg.return_value.validate.return_value = None
        m_bybit_cfg.return_value.validate.return_value = None
        t1 = threading.Thread(target=worker)
        t2 = threading.Thread(target=worker)
        t1.start()
        t2.start()
        t1.join(timeout=5)
        t2.join(timeout=5)

    assert t212_calls == 1
    assert bybit_calls == 1
    assert eng.t212_client is mock_t212
    assert eng.executor.t212_client is mock_t212
    assert eng.bybit_client is mock_bybit
    assert eng._t212_warmed_up is True
    assert eng._bybit_warmed_up is True
    assert eng._clients_warmed_up is True
    assert eng.t212_init_error is None


def test_warmup_retries_only_t212_after_429_respecting_gate_boundaries():
    """
    // Given: T212 fails with HTTP 429 on first warmup while Bybit succeeds
    // When:  Warmup is called again at +59s (before gate) and at +60s (at gate)
    // Then:  +59s does not retry T212; +60s retries only T212 and completes warmup
    """
    clock = _FakeClock()
    eng = _make_engine(clock)
    mock_t212 = MagicMock()
    mock_t212.get_pending_orders.side_effect = [
        requests.exceptions.HTTPError("Temporary error 429"),
        [],
    ]
    mock_bybit = MagicMock()

    with (
        patch("backtest_engine.live.trading212.config.Trading212Config") as m_t212_cfg,
        patch("backtest_engine.live.trading212.client.Trading212Client", return_value=mock_t212) as m_t212_cls,
        patch("backtest_engine.live.bybit.config.BybitConfig") as m_bybit_cfg,
        patch("backtest_engine.live.bybit.client.BybitClient", return_value=mock_bybit) as m_bybit_cls,
    ):
        m_t212_cfg.return_value.validate.return_value = None
        m_bybit_cfg.return_value.validate.return_value = None

        eng._warmup_clients()
        assert eng.t212_client is None
        assert eng.t212_init_error == "Temporary error 429"
        assert eng._t212_warmed_up is False
        assert eng.bybit_client is mock_bybit
        assert eng._bybit_warmed_up is True
        assert eng._clients_warmed_up is False
        assert m_t212_cls.call_count == 1
        assert m_bybit_cls.call_count == 1

        # Boundary -1s: throttled
        clock.advance(CLIENT_RETRY_INTERVAL_SECONDS - 1.0)
        eng._warmup_clients()
        assert m_t212_cls.call_count == 1
        assert m_bybit_cls.call_count == 1

        # Boundary 0s: retries ONLY T212
        clock.advance(1.0)
        eng._warmup_clients()
        assert m_t212_cls.call_count == 2
        assert m_bybit_cls.call_count == 1
        assert eng.t212_client is mock_t212
        assert eng.executor.t212_client is mock_t212
        assert eng.t212_init_error is None
        assert eng._t212_warmed_up is True
        assert eng._clients_warmed_up is True


def test_warmup_skips_when_already_warmed_up():
    """
    // Given: Engine with _clients_warmed_up set to True
    // When:  _warmup_clients() is called
    // Then:  No broker configs or clients are invoked
    """
    eng = _make_engine()
    eng._clients_warmed_up = True

    with patch("backtest_engine.live.trading212.config.Trading212Config") as m_t212_cfg:
        eng._warmup_clients()
        m_t212_cfg.assert_not_called()


def test_warmup_concurrent_429_does_not_trigger_second_call():
    """
    // Given: Two threads enter _warmup_clients() concurrently and T212 fails with 429
    // When:  First thread records retry gate after failure and second thread acquires lock
    // Then:  Second thread skips T212 retry instead of issuing a concurrent duplicate call
    """
    clock = _FakeClock()
    eng = _make_engine(clock)
    barrier = threading.Barrier(2)
    mock_t212 = MagicMock()

    def slow_429():
        time.sleep(0.05)
        raise requests.exceptions.HTTPError("Temporary error 429")

    mock_t212.get_pending_orders.side_effect = slow_429

    def worker():
        barrier.wait()
        eng._warmup_clients()

    with (
        patch("backtest_engine.live.trading212.config.Trading212Config") as m_t212_cfg,
        patch("backtest_engine.live.trading212.client.Trading212Client", return_value=mock_t212) as m_t212_cls,
        patch("backtest_engine.live.bybit.config.BybitConfig") as m_bybit_cfg,
        patch("backtest_engine.live.bybit.client.BybitClient", return_value=MagicMock()),
    ):
        m_t212_cfg.return_value.validate.return_value = None
        m_bybit_cfg.return_value.validate.return_value = None
        t1 = threading.Thread(target=worker)
        t2 = threading.Thread(target=worker)
        t1.start()
        t2.start()
        t1.join(timeout=5)
        t2.join(timeout=5)

    assert m_t212_cls.call_count == 1
    assert eng.t212_client is None
    assert eng.t212_init_error == "Temporary error 429"
    assert eng._clients_warmed_up is False


def test_warmup_t212_value_error_isolates_bybit():
    """
    // Given: Trading212Config.validate() raises ValueError while Bybit succeeds
    // When:  _warmup_clients() runs
    // Then:  T212 remains None with error recorded, Bybit succeeds, global flag stays False
    """
    eng = _make_engine(_FakeClock())
    mock_bybit = MagicMock()

    with (
        patch("backtest_engine.live.trading212.config.Trading212Config") as m_t212_cfg,
        patch("backtest_engine.live.bybit.config.BybitConfig") as m_bybit_cfg,
        patch("backtest_engine.live.bybit.client.BybitClient", return_value=mock_bybit),
    ):
        m_t212_cfg.return_value.validate.side_effect = ValueError("Missing T212 credentials")
        m_bybit_cfg.return_value.validate.return_value = None
        eng._warmup_clients()

    assert eng.t212_client is None
    assert eng.t212_init_error == "Missing T212 credentials"
    assert eng._t212_warmed_up is False
    assert eng.bybit_client is mock_bybit
    assert eng._bybit_warmed_up is True
    assert eng._clients_warmed_up is False


def test_warmup_t212_unexpected_error_never_exposes_client(caplog):
    """
    // Given: T212 get_pending_orders() raises an unexpected RuntimeError
    // When:  _warmup_clients() runs
    // Then:  t212_client is never assigned, error is logged with traceback, retry stays armed
    """
    eng = _make_engine(_FakeClock())
    mock_t212 = MagicMock()
    mock_t212.get_pending_orders.side_effect = RuntimeError("boom")

    with (
        caplog.at_level(logging.ERROR, logger="papertrader"),
        patch("backtest_engine.live.trading212.config.Trading212Config") as m_t212_cfg,
        patch("backtest_engine.live.trading212.client.Trading212Client", return_value=mock_t212),
        patch("backtest_engine.live.bybit.config.BybitConfig") as m_bybit_cfg,
        patch("backtest_engine.live.bybit.client.BybitClient", return_value=MagicMock()),
    ):
        m_t212_cfg.return_value.validate.return_value = None
        m_bybit_cfg.return_value.validate.return_value = None
        eng._warmup_clients()

    assert eng.t212_client is None
    assert eng.executor.t212_client is None
    assert eng.t212_init_error == "boom"
    assert eng._t212_warmed_up is False
    assert eng._clients_warmed_up is False
    assert "Unexpected error initializing Trading 212 Client" in caplog.text


def test_warmup_bybit_value_error_retries_only_bybit():
    """
    // Given: T212 succeeds while Bybit fails with ValueError on attempt 1
    // When:  Warmup is retried after 60s when Bybit validation succeeds
    // Then:  T212 stays active without re-init; only Bybit is retried and succeeds
    """
    clock = _FakeClock()
    eng = _make_engine(clock)
    mock_t212 = MagicMock()
    mock_t212.get_pending_orders.return_value = []
    mock_bybit = MagicMock()

    with (
        patch("backtest_engine.live.trading212.config.Trading212Config") as m_t212_cfg,
        patch("backtest_engine.live.trading212.client.Trading212Client", return_value=mock_t212) as m_t212_cls,
        patch("backtest_engine.live.bybit.config.BybitConfig") as m_bybit_cfg,
        patch("backtest_engine.live.bybit.client.BybitClient", return_value=mock_bybit) as m_bybit_cls,
    ):
        m_t212_cfg.return_value.validate.return_value = None
        m_bybit_cfg.return_value.validate.side_effect = [
            ValueError("EXPECTED_BYBIT_DEMO_KEY_HASH missing"),
            None,
        ]

        eng._warmup_clients()
        assert eng.t212_client is mock_t212
        assert eng._t212_warmed_up is True
        assert eng.bybit_client is None
        assert eng._bybit_warmed_up is False
        assert eng.bybit_init_error == "EXPECTED_BYBIT_DEMO_KEY_HASH missing"
        assert eng._clients_warmed_up is False

        clock.advance(CLIENT_RETRY_INTERVAL_SECONDS)
        eng._warmup_clients()
        assert m_t212_cls.call_count == 1
        assert m_bybit_cls.call_count == 1
        assert eng.bybit_client is mock_bybit
        assert eng._bybit_warmed_up is True
        assert eng._clients_warmed_up is True
        assert eng.bybit_init_error is None


def test_warmup_bybit_request_exception_records_error():
    """
    // Given: Bybit initialization raises requests.exceptions.ConnectionError
    // When:  _warmup_clients() runs
    // Then:  bybit_client remains None and bybit_init_error records the transport error
    """
    eng = _make_engine(_FakeClock())
    mock_t212 = MagicMock()
    mock_t212.get_pending_orders.return_value = []

    with (
        patch("backtest_engine.live.trading212.config.Trading212Config") as m_t212_cfg,
        patch("backtest_engine.live.trading212.client.Trading212Client", return_value=mock_t212),
        patch("backtest_engine.live.bybit.config.BybitConfig") as m_bybit_cfg,
        patch(
            "backtest_engine.live.bybit.client.BybitClient",
            side_effect=requests.exceptions.ConnectionError("Bybit unreachable"),
        ),
    ):
        m_t212_cfg.return_value.validate.return_value = None
        m_bybit_cfg.return_value.validate.return_value = None
        eng._warmup_clients()

    assert eng.bybit_client is None
    assert eng.bybit_init_error == "Bybit unreachable"
    assert eng._bybit_warmed_up is False
    assert eng._clients_warmed_up is False


def test_warmup_lock_timeout_skips_without_mutating_state(caplog):
    """
    // Given: _warmup_lock is already held beyond WARMUP_LOCK_TIMEOUT_SECONDS
    // When:  _warmup_clients() is called
    // Then:  It logs a warning and returns without calling broker configs or mutating state
    """
    eng = _make_engine()
    eng._warmup_lock.acquire()
    try:
        with (
            caplog.at_level(logging.WARNING, logger="papertrader"),
            patch("backtest_engine.live.paper_trading.engine.WARMUP_LOCK_TIMEOUT_SECONDS", 0.01),
            patch("backtest_engine.live.trading212.config.Trading212Config") as m_t212_cfg,
        ):
            eng._warmup_clients()
            m_t212_cfg.assert_not_called()
    finally:
        eng._warmup_lock.release()

    assert eng.t212_client is None
    assert eng._clients_warmed_up is False
    assert "Timed out waiting for broker client warmup lock" in caplog.text


# ---------------------------------------------------------------------------
# 2. PreTradeController.check_limits (volumetric exemption on reducing orders)
# ---------------------------------------------------------------------------

def test_ptc_exempts_full_long_exit_over_volumetric_limit():
    """
    // Given: A winning long position (teniteur scenario) worth 10.1% of NAV (> 10% max)
    // When:  Closing the full long position with quantity = -current_position_qty
    // Then:  Volumetric limit is exempted and check_limits passes
    """
    ptc = PreTradeController(
        max_trade_pct_nav=Decimal("0.10"),
        max_asset_pct_nav=Decimal("0.30"),
        price_collar_pct=Decimal("0.03"),
    )
    ptc.check_limits(
        ticker="teniteur",
        quantity=Decimal("-11.372252"),
        price=Decimal("28.82"),
        current_nav=Decimal("3243.80"),
        current_position_qty=Decimal("11.372252"),
        reference_price=Decimal("28.80"),
    )


def test_ptc_exempts_partial_long_exit_and_short_cover_over_volumetric_limit():
    """
    // Given: Open long or short positions exceeding 10% of NAV
    // When:  Reducing the long partially or covering the full short without flipping sign
    // Then:  Volumetric limit is exempted and check_limits passes
    """
    ptc = PreTradeController(max_trade_pct_nav=Decimal("0.10"))
    ptc.check_limits(
        ticker="AAA",
        quantity=Decimal("-60"),
        price=Decimal("100"),
        current_nav=Decimal("50000"),
        current_position_qty=Decimal("100"),
        reference_price=Decimal("100"),
    )
    ptc.check_limits(
        ticker="BBB",
        quantity=Decimal("100"),
        price=Decimal("100"),
        current_nav=Decimal("50000"),
        current_position_qty=Decimal("-100"),
        reference_price=Decimal("100"),
    )


def test_ptc_entry_volumetric_boundary_exact_and_plus_epsilon():
    """
    // Given: PreTradeController with 10% max_trade_pct_nav on NAV=10000
    // When:  Opening at exact 10.0% and at 10.01%
    // Then:  Exact 10.0% succeeds; 10.01% raises PreTradeControlError Volumetric Limit Violated
    """
    ptc = PreTradeController(max_trade_pct_nav=Decimal("0.10"))
    ptc.check_limits(
        ticker="AAA",
        quantity=Decimal("10"),
        price=Decimal("100"),
        current_nav=Decimal("10000"),
        current_position_qty=Decimal("0"),
        reference_price=Decimal("100"),
    )
    with pytest.raises(PreTradeControlError) as exc_info:
        ptc.check_limits(
            ticker="AAA",
            quantity=Decimal("10.01"),
            price=Decimal("100"),
            current_nav=Decimal("10000"),
            current_position_qty=Decimal("0"),
            reference_price=Decimal("100"),
        )
    assert "Volumetric Limit Violated" in str(exc_info.value)


@pytest.mark.parametrize(
    "current_qty,order_qty",
    [
        (Decimal("10"), Decimal("-15")),   # Flip long -> short
        (Decimal("-10"), Decimal("15")),   # Flip short -> long
        (Decimal("10"), Decimal("15")),    # Scale-in long
    ],
)
def test_ptc_does_not_exempt_flips_or_scale_ins(current_qty: Decimal, order_qty: Decimal):
    """
    // Given: An order that flips position sign or increases exposure above 10% of NAV
    // When:  check_limits is called
    // Then:  Volumetric limit is enforced and PreTradeControlError is raised
    """
    ptc = PreTradeController(max_trade_pct_nav=Decimal("0.10"))
    with pytest.raises(PreTradeControlError) as exc_info:
        ptc.check_limits(
            ticker="AAA",
            quantity=order_qty,
            price=Decimal("100"),
            current_nav=Decimal("10000"),
            current_position_qty=current_qty,
            reference_price=Decimal("100"),
        )
    assert "Volumetric Limit Violated" in str(exc_info.value)


def test_ptc_reducing_order_still_enforces_collar_nav_ref_and_exposure():
    """
    // Given: A position-reducing EXIT order
    // When:  Price collar, NAV, reference_price, or remaining exposure limit is violated
    // Then:  PreTradeControlError is still raised with the exact expected message
    """
    ptc = PreTradeController(
        max_trade_pct_nav=Decimal("0.10"),
        max_asset_pct_nav=Decimal("0.30"),
        price_collar_pct=Decimal("0.03"),
    )
    with pytest.raises(PreTradeControlError) as collar_exc:
        ptc.check_limits(
            ticker="teniteur",
            quantity=Decimal("-10"),
            price=Decimal("105"),
            current_nav=Decimal("5000"),
            current_position_qty=Decimal("10"),
            reference_price=Decimal("100"),
        )
    assert "Price Collar Violated" in str(collar_exc.value)

    with pytest.raises(PreTradeControlError) as nav_exc:
        ptc.check_limits(
            ticker="teniteur",
            quantity=Decimal("-10"),
            price=Decimal("100"),
            current_nav=Decimal("0"),
            current_position_qty=Decimal("10"),
            reference_price=Decimal("100"),
        )
    assert "Fresh positive NAV and reference price are required" in str(nav_exc.value)

    with pytest.raises(PreTradeControlError) as ref_exc:
        ptc.check_limits(
            ticker="teniteur",
            quantity=Decimal("-10"),
            price=Decimal("100"),
            current_nav=Decimal("5000"),
            current_position_qty=Decimal("10"),
            reference_price=None,
        )
    assert "Fresh independent reference price is required" in str(ref_exc.value)

    with pytest.raises(PreTradeControlError) as exp_exc:
        ptc.check_limits(
            ticker="teniteur",
            quantity=Decimal("-10"),
            price=Decimal("100"),
            current_nav=Decimal("20000"),
            current_position_qty=Decimal("100"),
            reference_price=Decimal("100"),
        )
    assert "Notional Exposure Limit Violated" in str(exp_exc.value)


# ---------------------------------------------------------------------------
# 3. setup_papertrader_console_logging (structured JSON stdout, idempotent)
# ---------------------------------------------------------------------------

def test_setup_papertrader_console_logging_attaches_single_json_stream_handler(tmp_path):
    """
    // Given: A papertrader logger with a FileHandler subclass attached
    // When:  setup_papertrader_console_logging() is called twice
    // Then:  Exactly one StreamHandler (non-FileHandler) with JSONFormatter is attached
    //        and emits valid JSON including exception tracebacks
    """
    pt_logger = logging.getLogger("papertrader")
    original_handlers = list(pt_logger.handlers)
    original_level = pt_logger.level
    buf = io.StringIO()
    file_handler = logging.FileHandler(tmp_path / "dummy.log", encoding="utf-8")
    try:
        pt_logger.handlers = [file_handler]
        with patch("run_paper_trader.sys.stdout", buf):
            setup_papertrader_console_logging()
            setup_papertrader_console_logging()
            try:
                raise RuntimeError("sample failure")
            except RuntimeError:
                pt_logger.exception("[PaperTrader] Test error")

        stream_handlers = [h for h in pt_logger.handlers if type(h) is logging.StreamHandler]
        assert len(stream_handlers) == 1
        assert isinstance(stream_handlers[0].formatter, JSONFormatter)

        payload = json.loads(buf.getvalue().strip())
        assert payload["level"] == "ERROR"
        assert payload["logger"] == "papertrader"
        assert "[PaperTrader] Test error" in payload["message"]
        assert "RuntimeError: sample failure" in payload["exception"]
    finally:
        file_handler.close()
        pt_logger.handlers = original_handlers
        pt_logger.setLevel(original_level)
