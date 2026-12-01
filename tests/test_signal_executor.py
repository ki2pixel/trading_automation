import os
import json
import pytest
from unittest.mock import MagicMock, patch
from decimal import Decimal
from datetime import datetime, timezone, timedelta
import numpy as np
import pandas as pd

from backtest_engine.live.paper_trading.signal_executor import SignalExecutor
from backtest_engine.live.paper_trading.engine import get_eurusd_rate
from backtest_engine.live.paper_trading.execution_guards import (
    _prev_close_cache,
    is_entry_blocked_by_atr_gate,
)
from backtest_engine.broker import ExitOrchestrator, TrailingStopExitRule, BrokerSimulator
from backtest_engine.strategy_registry import StrategyRegistry
import backtest_engine.live.utils as utils


@pytest.fixture(autouse=True)
def reset_kill_switch_global():
    from backtest_engine.live.kill_switch import set_trading_suspended
    set_trading_suspended(False)

class TestGetEurUsdRate:
    @pytest.fixture(autouse=True)
    def reset_eurusd_cache(self):
        # Reset global cache to avoid test pollution
        utils._eurusd_cache_rate = None
    @patch('backtest_engine.live.paper_trading.engine.logger')
    def test_eurusd_rate_db_success(self, mock_logger):
        mock_conn = MagicMock()
        mock_cursor = mock_conn.cursor.return_value.__enter__.return_value
        mock_cursor.fetchone.return_value = (Decimal("1.10"),)

        rate = get_eurusd_rate(mock_conn)
        assert rate == Decimal("1.10")
        mock_cursor.execute.assert_called_once_with("SELECT price FROM live_prices WHERE ticker = 'eurusd'")

    @patch('urllib.request.urlopen')
    def test_eurusd_rate_api_fallback(self, mock_urlopen):
        mock_conn = MagicMock()
        mock_cursor = mock_conn.cursor.return_value.__enter__.return_value
        mock_cursor.fetchone.side_effect = Exception("DB error")

        mock_response = MagicMock()
        mock_response.status = 200
        mock_response.read.return_value = b'{"rates": {"USD": 1.09}}'
        mock_urlopen.return_value.__enter__.return_value = mock_response

        rate = get_eurusd_rate(mock_conn)
        assert rate == Decimal("1.09")

    @patch('urllib.request.urlopen')
    def test_eurusd_rate_static_fallback(self, mock_urlopen):
        mock_conn = MagicMock()
        mock_cursor = mock_conn.cursor.return_value.__enter__.return_value
        mock_cursor.fetchone.side_effect = Exception("DB error")
        mock_urlopen.side_effect = Exception("Network error")

        rate = get_eurusd_rate(mock_conn)
        assert rate == Decimal("1.08")


class TestSignalExecutor:
    def test_is_market_open_with_custom_func(self):
        custom_func = MagicMock(return_value=True)
        executor = SignalExecutor(is_market_open_func=custom_func)
        assert executor.is_market_open("AAPL") is True
        custom_func.assert_called_once_with("AAPL")

    @patch('backtest_engine.live.paper_trading.signal_executor.datetime')
    @patch('backtest_engine.live.paper_trading.signal_executor.is_market_open')
    def test_is_market_open_delegation(self, mock_is_market_open, mock_datetime):
        mock_now = datetime(2023, 10, 4, 12, 0, tzinfo=timezone.utc)
        mock_datetime.now.return_value = mock_now

        market_hours = {"AAPL": {"open": "09:00", "close": "17:30", "tz_offset": "+01:00"}}
        executor = SignalExecutor(market_hours=market_hours)

        mock_is_market_open.return_value = True
        assert executor.is_market_open("AAPL") is True
        mock_is_market_open.assert_called_once_with("AAPL", market_hours, current_time=mock_now)

    def test_log_evaluation(self):
        # Given: A fresh SignalExecutor instance
        executor = SignalExecutor()

        # When: log_evaluation is called (A-02: accumulator pattern, no conn arg)
        executor.log_evaluation(
            "hma_crossover", "AAPL", "5m", Decimal("150.0"),
            "ENTRY", True, "EXECUTED", None, {"details_key": Decimal("42.0")}
        )

        # Then: The entry should be accumulated in _eval_buffer
        assert len(executor._eval_buffer) == 1
        entry = executor._eval_buffer[0]
        assert entry[0] == "hma_crossover"
        assert entry[1] == "AAPL"
        assert entry[2] == "5m"
        assert entry[3] == 150.0
        assert entry[4] == "ENTRY"
        assert entry[5] is True
        assert entry[6] == "EXECUTED"
        assert entry[7] is None
        assert "42.0" in entry[8]  # serialized details

    @patch('backtest_engine.live.connection.get_redis_client')
    @patch('backtest_engine.live.utils.get_eurusd_rate')
    def test_update_portfolio_nav_empty(self, mock_get_rate, mock_get_redis):
        mock_conn = MagicMock()
        mock_cursor = mock_conn.cursor.return_value.__enter__.return_value

        # Mock database portfolio balances (cash, secured)
        mock_cursor.fetchall.side_effect = [
            [("trading212", Decimal("100000"), Decimal("0")), ("bybit", Decimal("10000"), Decimal("1000"))], # balance row query
            [] # position query
        ]
        mock_get_rate.return_value = Decimal("1.10")

        # Clients are active
        mock_t212 = MagicMock()
        mock_t212.get_account_summary.return_value = {
            "cash": {"availableToTrade": 105000.0},
            "totalValue": 105000.0
        }

        mock_bybit = MagicMock()
        mock_bybit.config.base_currency = "USDT"
        mock_bybit.get_account_summary.return_value = {
            "result": {"list": [{"coin": [{"coin": "USDT", "walletBalance": "12000.0"}]}]}
        }

        executor = SignalExecutor(t212_client=mock_t212, bybit_client=mock_bybit)
        executor.update_portfolio_nav(mock_conn)

        # check that cash balances were updated from APIs
        update_calls = [
            call for call in mock_cursor.execute.call_args_list
            if "UPDATE paper_portfolio_balance SET paper_cash_balance" in call[0][0]
        ]
        assert len(update_calls) == 2
        # verify total_nav was updated:
        # trading212 = 105000 (from API)
        # bybit = 12000 (from API) + 1000 * 1.10 = 13100
        nav_calls = [
            call for call in mock_cursor.execute.call_args_list
            if "UPDATE paper_portfolio_balance SET total_nav" in call[0][0]
        ]
        assert len(nav_calls) == 2

    @patch('backtest_engine.live.connection.get_redis_client')
    @patch('backtest_engine.live.utils.get_eurusd_rate')
    def test_update_portfolio_nav_with_positions(self, mock_get_rate, mock_get_redis):
        mock_conn = MagicMock()
        mock_cursor = mock_conn.cursor.return_value.__enter__.return_value

        # Mock database query results
        mock_cursor.fetchall.side_effect = [
            [("trading212", Decimal("100000"), Decimal("0")), ("bybit", Decimal("10000"), Decimal("0"))], # balance query
            [(1, "BTCUSDT", Decimal("0.5"), Decimal("30000"), Decimal("31000")), (2, "AAPL", Decimal("10"), Decimal("150"), Decimal("155"))] # positions query
        ]
        mock_get_rate.return_value = Decimal("1.08")

        mock_redis = MagicMock()
        now_str = datetime.now(timezone.utc).isoformat()
        mock_redis.mget.return_value = [
            json.dumps({"price": "32000.0", "timestamp": now_str}),
            json.dumps({"price": "160.0", "timestamp": now_str})
        ]
        mock_get_redis.return_value = mock_redis

        # Mock is_market_open to return True
        custom_is_open = MagicMock(return_value=True)
        executor = SignalExecutor(is_market_open_func=custom_is_open)

        executor.update_portfolio_nav(mock_conn)

        # Assert Redis mget was called with correct keys
        mock_redis.mget.assert_called_once_with(["price:btcusdt", "price:aapl"])

        # Check executemany for positions updates:
        # BTCUSDT: price=32000, pnl=(32000-30000)*0.5 = 1000
        # AAPL: price=160, pnl=(160-150)*10 = 100
        mock_cursor.executemany.assert_called_once()
        updates = mock_cursor.executemany.call_args[0][1]
        assert len(updates) == 2
        assert updates[0] == (Decimal("32000.0"), Decimal("1000.0"), 1)
        assert updates[1] == (Decimal("160.0"), Decimal("100.0"), 2)

        # Verify final total nav update calls
        # T212 NAV = 100000 (cash) + 160 * 10 = 101600
        # Bybit NAV = 10000 (cash) + 32000 * 0.5 = 26000
        nav_calls = [
            call for call in mock_cursor.execute.call_args_list
            if "UPDATE paper_portfolio_balance SET total_nav = %s" in call[0][0]
        ]
        assert len(nav_calls) == 2
        # Assert values
        assert float(nav_calls[0][0][1][0]) == 101600.0
        assert float(nav_calls[1][0][1][0]) == 26000.0

    @patch.dict('os.environ', {"T212_PAPER_ROUTING_ENABLED": "false"})
    @patch('backtest_engine.live.connection.get_redis_client', return_value=None)
    @patch('backtest_engine.strategy_registry.StrategyRegistry.get')
    def test_evaluate_and_execute_strategies_buy_order(self, mock_registry_get, mock_get_redis):
        mock_conn = MagicMock()
        mock_cursor = mock_conn.cursor.return_value.__enter__.return_value

        # Mock active configs: id, strategy_name, asset, timeframe, kelly_weight, initial_capital, initial_capital_bucket, max_capital_bucket, max_entry_price, indicator_params
        mock_cursor.fetchall.side_effect = [
            [(101, "hma_crossover", "AAPL", "5m", Decimal("0.10"), Decimal("100000"), Decimal("5000"), Decimal("10000"), Decimal("200"), None)], # config query
            [], # positions batch query (no active positions)
            [("trading212", Decimal("100000"), Decimal("100000")), ("bybit", Decimal("100000"), Decimal("100000"))], # balances query
            [
                (datetime.now(), 150.0, 151.0, 149.0, 150.5), # 1m candles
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
            ]
        ]

        # Mock live price query + RETURNING id for intra-cycle dedup (P1-FIX)
        mock_cursor.fetchone.side_effect = [
            (Decimal("160.0"), datetime.now(timezone.utc)), # price query with updated_at
            (101,),  # RETURNING id from INSERT
        ]

        # Mock strategy registry run results
        mock_run_result = MagicMock()
        # Create a pandas Index of datetimes
        idx = pd.date_range("2023-10-04 12:00:00", periods=3, freq="5min", tz="UTC")
        mock_run_result.bars = pd.DataFrame(
            {"long_entry": [False, True, False], "long_exit": [False, False, False]},
            index=idx
        )

        mock_strat_info = MagicMock()
        mock_strat_info.overrides_from_mapping_function.return_value = {}
        mock_strat_info.run_function.return_value = mock_run_result
        mock_registry_get.return_value = mock_strat_info

        # Market is open
        executor = SignalExecutor(is_market_open_func=lambda x: True)

        # We need to mock the index aggregation timestamp for the df resample to work
        # To avoid actual pandas resampling logic issues with mock candle rows, let's patch pd.DataFrame or mock the Aggregation
        with patch('pandas.DataFrame.resample') as mock_resample:
            mock_resample.return_value.agg.return_value.dropna.return_value = pd.DataFrame(
                {"open": [150.0, 155.0, 160.0], "high": [151.0, 156.0, 161.0], "low": [149.0, 154.0, 159.0], "close": [150.5, 162.0, 165.0]},
                index=idx
            )
            executor.evaluate_and_execute_strategies(mock_conn)

        print("--- BUY TEST EXECUTE CALLS ---")
        for call in mock_cursor.execute.call_args_list:
            print("SQL:", call[0][0])
            if len(call[0]) > 1:
                print("PARAMS:", call[0][1])

        # Verify BUY was executed because long_entry_signal is True for idx[1] (last closed bar is index -2, i.e. idx[1])
        insert_calls = [
            call for call in mock_cursor.execute.call_args_list
            if "INSERT INTO paper_positions" in call[0][0]
        ]
        assert len(insert_calls) == 1
        params = insert_calls[0][0][1]
        assert params[0] == "AAPL"
        assert params[1] == "hma_crossover"
        assert params[2] == "5m"
        # Allocated = min(kelly_size=100000*0.1=10000, cash=100000, initial_capital_bucket=5000) = 5000
        # Qty = 5000 / 160.0 = 31.25. Quantity precision = 6 by default -> 31.25
        assert float(params[3]) == 31.25
        assert params[4] == Decimal("160.0")

        # Balance was updated: cash deducted = 31.25 * 160.0 = 5000 (fee is 0.0 for trading212)
        balance_calls = [
            call for call in mock_cursor.execute.call_args_list
            if "UPDATE paper_portfolio_balance" in call[0][0]
        ]
        assert len(balance_calls) == 1
        assert float(balance_calls[0][0][1][0]) == 5000.0 # cash deducted
        assert float(balance_calls[0][0][1][1]) == 5000.0 # allocated added
        assert balance_calls[0][0][1][2] == "trading212"

    def test_maybe_reset_exit_rules_is_idempotent_per_position(self):
        # Given: un exécuteur et un broker portant une règle de sortie à état
        executor = SignalExecutor(is_market_open_func=lambda x: True)
        broker = BrokerSimulator()
        rule = TrailingStopExitRule(broker, trail_profit_pct=0.5, trail_loss_pct=0.5)
        broker.exit_orchestrator = ExitOrchestrator([rule])
        rule.high_water_mark = 1.25
        sim_key = ("momentum_based_zigzag", "nvo", "45m")

        # When: deux appels pour la même position puis un appel pour une nouvelle position
        first = executor._maybe_reset_exit_rules(sim_key, 101, broker)
        second = executor._maybe_reset_exit_rules(sim_key, 101, broker)
        third = executor._maybe_reset_exit_rules(sim_key, 102, broker)

        # Then: une seule réinitialisation par changement de position
        assert (first, second, third) == (True, False, True)
        assert rule.high_water_mark is None

    def test_maybe_reset_exit_rules_tolerates_broker_without_orchestrator(self):
        # Given: un broker sans orchestrateur de sortie
        executor = SignalExecutor(is_market_open_func=lambda x: True)
        broker = MagicMock()
        broker.exit_orchestrator = None

        # When: détection d'une nouvelle position
        reset_done = executor._maybe_reset_exit_rules(("s", "a", "1m"), 7, broker)

        # Then: aucune exception et l'identifiant est mémorisé
        assert reset_done is True
        assert executor._exit_rule_position_ids[("s", "a", "1m")] == 7

    @patch.dict('os.environ', {"T212_PAPER_ROUTING_ENABLED": "false"})
    @patch('backtest_engine.live.connection.get_redis_client', return_value=None)
    @patch('backtest_engine.strategy_registry.StrategyRegistry.get')
    def test_evaluate_and_execute_strategies_sell_order(self, mock_registry_get, mock_get_redis):
        mock_conn = MagicMock()
        mock_cursor = mock_conn.cursor.return_value.__enter__.return_value

        # Mock active configs and positions batch
        mock_cursor.fetchall.side_effect = [
            [(101, "hma_crossover", "AAPL", "5m", Decimal("0.10"), Decimal("100000"), Decimal("5000"), Decimal("10000"), Decimal("200"), {})], # config query (empty → min_bars_needed=2)
            [(401, "AAPL", "hma_crossover", Decimal("10.0"), Decimal("150.0"), "5m", None)], # positions batch (opened_at=None → MHP fail-open)
            [("trading212", Decimal("100000"), Decimal("100000")), ("bybit", Decimal("100000"), Decimal("100000"))], # balances query
            [
                (datetime.now(), 150.0, 151.0, 149.0, 150.5), # 1m candles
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
            ]
        ]

        # Mock live price query and DELETE RETURNING
        mock_cursor.fetchone.side_effect = [
            (Decimal("165.0"), datetime.now(timezone.utc)), # price query with updated_at
            (401,), # DELETE ... RETURNING id
        ]

        # Mock strategy registry run results (long_exit is True)
        mock_run_result = MagicMock()
        idx = pd.date_range("2023-10-04 12:00:00", periods=3, freq="5min", tz="UTC")
        mock_run_result.bars = pd.DataFrame(
            {"long_entry": [False, False, False], "long_exit": [False, True, False]},
            index=idx
        )

        mock_strat_info = MagicMock()
        mock_strat_info.overrides_from_mapping_function.return_value = {}
        mock_strat_info.run_function.return_value = mock_run_result
        mock_registry_get.return_value = mock_strat_info

        # Market is open
        executor = SignalExecutor(is_market_open_func=lambda x: True)

        with patch('pandas.DataFrame.resample') as mock_resample:
            mock_resample.return_value.agg.return_value.dropna.return_value = pd.DataFrame(
                {"open": [150.0, 155.0, 160.0], "high": [151.0, 156.0, 161.0], "low": [149.0, 154.0, 159.0], "close": [150.5, 162.0, 165.0]},
                index=idx
            )
            executor.evaluate_and_execute_strategies(mock_conn)

        print("--- SELL TEST EXECUTE CALLS ---")
        for call in mock_cursor.execute.call_args_list:
            print("SQL:", call[0][0])
            if len(call[0]) > 1:
                print("PARAMS:", call[0][1])

        # Verify position was deleted (SELL executed)
        delete_calls = [
            call for call in mock_cursor.execute.call_args_list
            if "DELETE FROM paper_positions WHERE id = %s" in call[0][0]
        ]
        assert len(delete_calls) == 1
        assert delete_calls[0][0][1] == (401,)

        # Verify cash balance updated:
        # net revenue = 10 * 165.0 = 1650 (fee is 0.0 for trading212)
        # entry cost = 10 * 150 = 1500
        # cash balance increased by net_revenue (1650), allocated balance decreased by entry cost (1500)
        balance_calls = [
            call for call in mock_cursor.execute.call_args_list
            if "UPDATE paper_portfolio_balance" in call[0][0]
        ]
        assert len(balance_calls) == 1
        assert float(balance_calls[0][0][1][0]) == 1650.0 # net revenue added
        assert float(balance_calls[0][0][1][1]) == 1500.0 # entry cost deducted
        assert balance_calls[0][0][1][2] == "trading212"

        # Verify the SELL transaction carries the exit motive (R-4)
        sell_tx_calls = [
            call for call in mock_cursor.execute.call_args_list
            if "INSERT INTO paper_transactions" in call[0][0] and "'SELL'" in call[0][0]
        ]
        assert len(sell_tx_calls) == 1
        assert sell_tx_calls[0][0][1][5] == "Strategy Exit Signal"


    @patch.dict('os.environ', {"T212_PAPER_ROUTING_ENABLED": "true"})
    @patch('backtest_engine.live.connection.get_redis_client', return_value=None)
    @patch('backtest_engine.strategy_registry.StrategyRegistry.get')
    def test_evaluate_and_execute_strategies_sell_order_with_routing_and_protection(self, mock_registry_get, mock_get_redis):
        # Given: A setup with paper routing enabled and a position to be sold
        mock_conn = MagicMock()
        mock_cursor = mock_conn.cursor.return_value.__enter__.return_value

        # Mock active configs and positions batch
        mock_cursor.fetchall.side_effect = [
            [(101, "hma_crossover", "AAPL", "5m", Decimal("0.10"), Decimal("100000"), Decimal("5000"), Decimal("10000"), Decimal("200"), {})],
            [(401, "AAPL", "hma_crossover", Decimal("10.0001"), Decimal("150.0"), "5m", None)], # positions batch query
            [("trading212", Decimal("100000"), Decimal("100000")), ("bybit", Decimal("100000"), Decimal("100000"))], # balances query
            [
                (datetime.now(), 150.0, 151.0, 149.0, 150.5), # 1m candles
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
            ]
        ]

        # Mock live price query and DELETE RETURNING
        mock_cursor.fetchone.side_effect = [
            (Decimal("165.0"), datetime.now(timezone.utc)), # price query with updated_at
            (401,), # DELETE ... RETURNING id
        ]

        # Mock strategy registry run results (long_exit is True)
        mock_run_result = MagicMock()
        idx = pd.date_range("2023-10-04 12:00:00", periods=3, freq="5min", tz="UTC")
        mock_run_result.bars = pd.DataFrame(
            {"long_entry": [False, False, False], "long_exit": [False, True, False]},
            index=idx
        )

        mock_strat_info = MagicMock()
        mock_strat_info.overrides_from_mapping_function.return_value = {}
        mock_strat_info.run_function.return_value = mock_run_result
        mock_registry_get.return_value = mock_strat_info

        # Mock Trading 212 Client and Bootstrapper
        mock_t212_client = MagicMock()
        mock_t212_client.get_positions.return_value = [
            {"instrument": {"ticker": "SAPd_EQ"}, "quantity": 0.0001},
            {"instrument": {"ticker": "AAPL_T212_TICKER"}, "quantity": 10.0001}  # real qty is 10.0001
        ]
        mock_t212_client.place_market_order.return_value = {"id": "order-123", "status": "FILLED"}

        # Mock Resolver
        mock_resolver = MagicMock()
        mock_resolver.resolve.return_value = "AAPL_T212_TICKER"

        # Mock Bootstrapper
        mock_bootstrapper = MagicMock()
        mock_bootstrapper.micro_qty = 0.0001
        mock_bootstrapper.bootstrap.return_value = []

        # Instancier le SignalExecutor avec nos mocks
        executor = SignalExecutor(
            t212_client=mock_t212_client,
            is_market_open_func=lambda x: True
        )

        # Injecter manuellement le resolver et le bootstrapper pour éviter le chargement réel
        executor._t212_resolver = mock_resolver
        executor._t212_bootstrapper = mock_bootstrapper

        with patch('pandas.DataFrame.resample') as mock_resample:
            mock_resample.return_value.agg.return_value.dropna.return_value = pd.DataFrame(
                {"open": [150.0, 155.0, 160.0], "high": [151.0, 156.0, 161.0], "low": [149.0, 154.0, 159.0], "close": [150.5, 162.0, 165.0]},
                index=idx
            )
            executor.evaluate_and_execute_strategies(mock_conn)

        # Then:
        # 1. Resolver was called to find the ticker
        mock_resolver.resolve.assert_called_once_with("AAPL")

        # 2. Trading 212 Client was called with a quantity protecting the T212 1.00 minimum:
        # paper qty = 10.0001, real qty = 10.0001, micro_qty = 0.0001
        # T212-FIX: max_sellable = 10.0001 - max(1.00, 0.0001) = 9.0001
        # sell_qty = min(10.0001, 9.0001) = 9.0001
        from unittest.mock import ANY
        mock_t212_client.place_market_order.assert_called_once_with(
            ticker="AAPL_T212_TICKER",
            quantity=-9.0001,
            client_order_id=ANY
        )

        # 3. Bootstrapper bootstrap was triggered right after exit commit
        mock_bootstrapper.bootstrap.assert_called_once()



class TestWarmupAndCalendarLookback:
    """R-8: warmup floors and calendar-aware history window."""

    def test_min_bars_empty_params_returns_two(self):
        # Given / When: no indicator parameters at all
        required = SignalExecutor._compute_min_bars_needed({})

        # Then: legacy default is preserved for existing callers
        assert required == 2

    def test_min_bars_generic_lookback_uses_fifty_bar_floor(self):
        # Given / When: a generic indicator with length 45
        required = SignalExecutor._compute_min_bars_needed({"length": 45})

        # Then: non-AVT strategies keep the 50-bar floor
        assert required == 50

    @pytest.mark.parametrize(
        ("params", "expected"),
        [
            ({"length": 45}, 92),
            ({"length": 25}, 52),
            ({"preset": "Conservative"}, 62),
            ({"preset": "Aggressive"}, 52),
            ({"preset": "Scalping"}, 52),
            ({"length": 25, "preset": "Conservative"}, 62),
        ],
    )
    def test_min_bars_adaptive_volatility_trend_warmup(self, params, expected):
        # Given / When: AVT internal warmup max(length * 2, 50) + 2 bars
        required = SignalExecutor._compute_min_bars_needed(
            params, strategy_name="adaptive_volatility_trend"
        )

        # Then: the floor arithmetic matches the converted module
        assert required == expected

    def test_min_bars_ignores_avt_floor_for_other_strategies(self):
        # Given / When: the same params routed to another strategy
        required = SignalExecutor._compute_min_bars_needed(
            {"length": 45}, strategy_name="momentum_based_zigzag"
        )

        # Then: no AVT-specific floor is added
        assert required == 50

    def test_calendar_lookback_crypto_is_continuous(self):
        # Given / When: a 24/7 market with 50 bars at 5 minutes
        lookback = SignalExecutor()._compute_calendar_lookback_minutes(
            5, 50, "btcusdt", {}
        )

        # Then: no session/week-end padding is added
        assert lookback == (50 + 2) * 5

    def test_calendar_lookback_crypto_flag_from_market_hours(self):
        # Given / When: the crypto flag lives in market_hours
        lookback = SignalExecutor()._compute_calendar_lookback_minutes(
            60, 50, "XYZ", {"XYZ": {"exchange": "CRYPTO", "open": "00:00", "close": "23:59"}}
        )

        # Then: continuous formula is used
        assert lookback == (50 + 2) * 60

    def test_calendar_lookback_xetra_gmab(self):
        # Given: Xetra 09:00-17:30 session, 50 bars at 60 minutes
        market_hours = {"GMAB": {"open": "09:00", "close": "17:30"}}

        # When: converting to calendar minutes
        lookback = SignalExecutor()._compute_calendar_lookback_minutes(
            60, 50, "GMAB", market_hours
        )

        # Then: 6 trading days -> 12 calendar days
        assert lookback == 12 * 1440

    def test_calendar_lookback_xetra_dpwdeeur_avt(self):
        # Given: AVT requires 92 bars at 45 minutes
        market_hours = {"dpwdeeur": {"open": "09:00", "close": "17:30"}}

        # When: converting to calendar minutes
        lookback = SignalExecutor()._compute_calendar_lookback_minutes(
            45, 92, "dpwdeeur", market_hours
        )

        # Then: 9 trading days -> 15 calendar days
        assert lookback == 15 * 1440

    def test_calendar_lookback_gettex_zeal(self):
        # Given: GETTEX trades 08:00-22:00 (840 minutes)
        market_hours = {"ZEAL.CO": {"open": "08:00", "close": "22:00"}}

        # When: converting 50 hours of bars
        lookback = SignalExecutor()._compute_calendar_lookback_minutes(
            60, 50, "ZEAL.CO", market_hours
        )

        # Then: 4 trading days -> 8 calendar days
        assert lookback == 8 * 1440

    def test_calendar_lookback_unknown_asset_uses_480_fallback(self):
        # Given / When: the asset has no market-hours entry
        lookback = SignalExecutor()._compute_calendar_lookback_minutes(
            60, 50, "UNKNOWN", {}
        )

        # Then: the 480-minute fallback drives the same padding arithmetic
        assert lookback == 13 * 1440

    def test_calendar_lookback_malformed_hours_uses_480_fallback(self):
        # Given / When: open/close values cannot be parsed
        lookback = SignalExecutor()._compute_calendar_lookback_minutes(
            60, 50, "BROKEN", {"BROKEN": {"open": "not-a-time", "close": "later"}}
        )

        # Then: the fallback is applied instead of raising
        assert lookback == 13 * 1440

    def test_calendar_lookback_is_case_insensitive(self):
        # Given: lower-case lookup for an upper-case key
        market_hours = {"GMAB": {"open": "09:00", "close": "17:30"}}

        # When / Then: both spellings resolve to the same window
        assert (
            SignalExecutor()._compute_calendar_lookback_minutes(
                60, 50, "gmab", market_hours
            )
            == 12 * 1440
        )

    @pytest.mark.parametrize(
        ("tf_minutes", "min_bars"),
        [(0, 50), (60, 0), (-5, 10)],
    )
    def test_calendar_lookback_rejects_non_positive_inputs(self, tf_minutes, min_bars):
        # Given / When: invalid timeframe or bar count
        with pytest.raises(ValueError) as excinfo:
            SignalExecutor()._compute_calendar_lookback_minutes(
                tf_minutes, min_bars, "GMAB", {}
            )

        # Then: explicit validation error
        assert "must be positive" in str(excinfo.value)

    @pytest.mark.parametrize(
        ("strategy_name", "asset", "timeframe", "indicator_params", "market_hours", "expected_minutes"),
        [
            (
                "adaptive_volatility_trend",
                "dpwdeeur",
                "45m",
                {
                    "length": 45,
                    "atr_len": 10,
                    "atr_mult": 3.9,
                    "use_rsi": True,
                    "rsi_len": 10,
                    "rsi_OB": 76.0,
                    "rsi_OS": 40.0,
                    "use_vol": False,
                },
                {"dpwdeeur": {"open": "09:00", "close": "17:30"}},
                15 * 1440,
            ),
            (
                # Xetra 510-min session -> 12d (17 280m), distinct from 480-min fallback -> 13d (18 720m)
                "3commas_bot",
                "GMAB",
                "60m",
                {"ma_length2": 50},
                {"GMAB": {"open": "09:00", "close": "17:30"}},
                12 * 1440,
            ),
        ],
    )
    @patch.dict("os.environ", {"T212_PAPER_ROUTING_ENABLED": "false"})
    @patch("backtest_engine.live.connection.get_redis_client", return_value=None)
    @patch("backtest_engine.strategy_registry.StrategyRegistry.get")
    def test_evaluate_uses_calendar_lookback_for_open_equity(
        self,
        mock_registry_get,
        mock_get_redis,
        strategy_name,
        asset,
        timeframe,
        indicator_params,
        market_hours,
        expected_minutes,
    ):
        # Given: an open Xetra config evaluated with its configured market_hours
        mock_conn = MagicMock()
        mock_cursor = mock_conn.cursor.return_value.__enter__.return_value
        mock_cursor.fetchall.side_effect = [
            [(
                101,
                strategy_name,
                asset,
                timeframe,
                Decimal("0.03"),
                Decimal("1000"),
                Decimal("300"),
                Decimal("300"),
                Decimal("400"),
                indicator_params,
            )],
            [],
            [],
            [],
        ]
        executor = SignalExecutor(
            market_hours=market_hours,
            is_market_open_func=lambda candidate_asset: True,
        )

        # When: the evaluation cycle runs
        executor.evaluate_and_execute_strategies(mock_conn)

        # Then: the candle query receives the widened session-aware calendar window
        candle_calls = [
            call for call in mock_cursor.execute.call_args_list
            if "FROM live_candles_1m" in call[0][0]
        ]
        assert len(candle_calls) == 1
        assert candle_calls[0][0][1][1] == expected_minutes
        mock_registry_get.assert_not_called()

    @patch.dict("os.environ", {"T212_PAPER_ROUTING_ENABLED": "false"})
    @patch("backtest_engine.live.connection.get_redis_client", return_value=None)
    def test_evaluate_keeps_crypto_weekend_lookback_bounded(self, mock_get_redis):
        # Given: a single crypto config with no indicator parameters
        mock_conn = MagicMock()
        mock_cursor = mock_conn.cursor.return_value.__enter__.return_value
        mock_cursor.fetchall.side_effect = [
            [(
                202,
                "momentum_based_zigzag",
                "btcusdt",
                "5m",
                Decimal("0.05"),
                Decimal("1000"),
                Decimal("300"),
                Decimal("300"),
                Decimal("400"),
                None,
            )],
            [],
            [],
            [],
        ]
        executor = SignalExecutor(is_market_open_func=lambda asset: True)

        # When: the evaluation cycle runs
        executor.evaluate_and_execute_strategies(mock_conn)

        # Then: the 2000-minute floor prevents loading unnecessary history
        candle_calls = [
            call for call in mock_cursor.execute.call_args_list
            if "FROM live_candles_1m" in call[0][0]
        ]
        assert len(candle_calls) == 1
        assert candle_calls[0][0][1][1] == 2000


class TestRealStrategySignalExecutorE2E:
    """R-7 / R-8 end-to-end integration tests with unmocked resampling and StrategyRegistry.

    Test perspective table
    ----------------------
    | Case ID | Input / Precondition | Perspective | Expected Result |
    | --- | --- | --- | --- |
    | TC-N-10 | `cybernetic_hilbert` on `ZEAL.CO` (`60m`), unmocked `1m -> resample` | Equivalence – E2E real strategy | `BUY` inserted (`paper_positions`), `run_status='active'`, zero `'ERROR'` |
    | TC-N-11 | `3commas_bot` on `GMAB` (`60m`, price > 300 €), unmocked | Boundary – quote above internal cap 300 € | `BUY` inserted, opposite exit ignored at entry, zero `'ERROR'` |
    | TC-N-12 | `adaptive_volatility_trend` on `dpwdeeur` (`45m`, legacy JSONB), unmocked | Equivalence – legacy keys + 92-bar warmup | `BUY` inserted, `run_status='active'`, zero `'ERROR'` |
    | TC-A-07 | `dpwdeeur` (`45m`, `length=45`) fed `89` resampled bars (< `92`) | Boundary – warmup shortfall | `waiting_data` (`current_bars=89`, `required_bars=92`), zero `BUY`/`ERROR` |
    | TC-A-08 | Unknown strategy `"non_existent_strategy"` with sufficient candles | Error – invalid registry key | `run_status='error'`, `status='ERROR'`, zero `BUY` |
    """

    @staticmethod
    def _build_ohlcv_bars(
        *,
        periods: int,
        freq: str,
        base_price: float,
    ) -> pd.DataFrame:
        rng = np.random.default_rng(17)
        t = np.arange(periods, dtype=float)
        close = (
            base_price
            + (base_price * 0.18) * np.sin(t / 15.0) * (1.0 + 0.001 * t)
            + (base_price * 0.001) * t
            + rng.normal(0.0, base_price * 0.002, periods)
        )
        open_ = np.concatenate(([close[0]], close[:-1]))
        spread = base_price * (0.004 + 0.00005 * t) + np.abs(close - open_)
        high = np.maximum(open_, close) + spread
        low = np.minimum(open_, close) - spread
        end_bin = pd.Timestamp.now(tz="UTC").floor("3h")
        index = pd.date_range(end=end_bin, periods=periods, freq=freq)
        return pd.DataFrame(
            {
                "open": open_,
                "high": high,
                "low": low,
                "close": close,
                "volume": np.full(periods, 1000.0, dtype=float),
            },
            index=index,
        )

    @staticmethod
    def _find_unblocked_long_entry_1m_rows(
        *,
        strategy_name: str,
        asset: str,
        timeframe: str,
        indicator_params: dict,
        base_price: float,
    ) -> tuple[list[tuple], float]:
        rule = timeframe.replace("m", "min").replace("h", "H")
        min_bars = SignalExecutor._compute_min_bars_needed(
            indicator_params, strategy_name=strategy_name
        )
        bars_full = TestRealStrategySignalExecutorE2E._build_ohlcv_bars(
            periods=320, freq=rule, base_price=base_price
        )
        info = StrategyRegistry.get(strategy_name)
        overrides = info.overrides_from_mapping_function(indicator_params)
        run_result = info.run_function(
            data=bars_full,
            symbol=asset,
            overrides=overrides,
            initial_capital=1000.0,
            timeframe_minutes=timeframe,
            compute_full_metrics=False,
        )
        entry_mask = run_result.bars["long_entry"].to_numpy(dtype=bool)
        today = datetime.now(timezone.utc).date()
        candidate_idx = None
        for idx_pos in range(max(min_bars + 20, 40), len(bars_full) - 1):
            if not entry_mask[idx_pos]:
                continue
            if is_entry_blocked_by_atr_gate(bars_full.iloc[: idx_pos + 1]) is True:
                continue
            daily_close = bars_full["close"].iloc[: idx_pos + 2].resample("D").last().dropna()
            prev_days = daily_close[daily_close.index.date < today]
            if not prev_days.empty and float(bars_full["close"].iloc[idx_pos]) > float(prev_days.iloc[-1]) * 1.25:
                continue
            candidate_idx = idx_pos
        assert candidate_idx is not None, f"No unblocked long_entry found for {strategy_name}/{asset}"

        bars_window = bars_full.iloc[: candidate_idx + 2]
        trigger_close = float(bars_window["close"].iloc[-2])
        rows_1m: list[tuple] = []
        asset_lower = asset.lower()
        for ts, row in bars_window.iterrows():
            ts_py = ts.to_pydatetime()
            rows_1m.append(
                (asset_lower, ts_py, float(row["open"]), float(row["high"]), float(row["low"]), float(row["open"]))
            )
            rows_1m.append(
                (asset_lower, ts_py + timedelta(minutes=1), float(row["open"]), float(row["high"]), float(row["low"]), float(row["close"]))
            )
        return rows_1m, trigger_close

    @pytest.mark.parametrize(
        ("strategy_name", "asset", "timeframe", "market_hours", "indicator_params", "base_price"),
        [
            (
                "cybernetic_hilbert",
                "ZEAL.CO",
                "60m",
                {"ZEAL.CO": {"exchange": "GETTEX", "open": "08:00", "close": "22:00"}},
                {"amplitude": 1.0},
                100.0,
            ),
            (
                "3commas_bot",
                "GMAB",
                "60m",
                {"GMAB": {"exchange": "XETRA", "open": "09:00", "close": "17:30"}},
                {
                    "ma_type1": "DEMA",
                    "ma_length1": 8,
                    "ma_type2": "HMA",
                    "ma_length2": 10,
                    "rnr": 0.5,
                    "risk_m": 2.5,
                    "swing_lookback": 5,
                    "trail_stop": False,
                },
                350.0,
            ),
            (
                "adaptive_volatility_trend",
                "dpwdeeur",
                "45m",
                {"dpwdeeur": {"exchange": "XETRA", "open": "09:00", "close": "17:30"}},
                {
                    "length": 45,
                    "atr_len": 10,
                    "atr_mult": 3.9,
                    "use_rsi": True,
                    "rsi_len": 10,
                    "rsi_OB": 76.0,
                    "rsi_OS": 40.0,
                    "use_vol": False,
                },
                40.0,
            ),
        ],
    )
    @patch.dict("os.environ", {"T212_PAPER_ROUTING_ENABLED": "false"})
    @patch("backtest_engine.live.connection.get_redis_client", return_value=None)
    def test_evaluate_real_strategy_resample_triggers_buy(
        self,
        mock_get_redis,
        strategy_name,
        asset,
        timeframe,
        market_hours,
        indicator_params,
        base_price,
    ):
        # Given: real 1m candles resampled without mocks up to a verified long_entry closed bar
        _prev_close_cache.clear()
        candle_rows, trigger_close = self._find_unblocked_long_entry_1m_rows(
            strategy_name=strategy_name,
            asset=asset,
            timeframe=timeframe,
            indicator_params=indicator_params,
            base_price=base_price,
        )
        mock_conn = MagicMock()
        mock_cursor = mock_conn.cursor.return_value.__enter__.return_value
        mock_cursor.fetchall.side_effect = [
            [(
                101,
                strategy_name,
                asset,
                timeframe,
                Decimal("0.05"),
                Decimal("100000"),
                Decimal("5000"),
                Decimal("10000"),
                Decimal("5000"),
                indicator_params,
            )],
            [],
            [("trading212", Decimal("100000"), Decimal("100000"))],
            candle_rows,
        ]
        live_price = Decimal(str(round(trigger_close, 4)))
        mock_cursor.fetchone.side_effect = [
            (live_price, datetime.now(timezone.utc)),
            (901,),
        ]
        executor = SignalExecutor(
            market_hours=market_hours,
            is_market_open_func=lambda candidate_asset: True,
        )

        # When: the real strategy registry and pandas resampler execute end-to-end
        executor.evaluate_and_execute_strategies(mock_conn)

        # Then: a virtual BUY is persisted and config status stays active without errors
        insert_calls = [
            call for call in mock_cursor.execute.call_args_list
            if "INSERT INTO paper_positions" in call[0][0]
        ]
        assert len(insert_calls) == 1
        assert insert_calls[0][0][1][0] == asset
        assert insert_calls[0][0][1][1] == strategy_name
        assert insert_calls[0][0][1][2] == timeframe

        status_batches = [
            call[0][1] for call in mock_cursor.executemany.call_args_list
            if "UPDATE paper_strategy_configs" in call[0][0]
        ]
        assert len(status_batches) == 1
        assert status_batches[0] == [("active", None, None, 101)]

    @patch.dict("os.environ", {"T212_PAPER_ROUTING_ENABLED": "false"})
    @patch("backtest_engine.live.connection.get_redis_client", return_value=None)
    def test_evaluate_real_avt_below_92_bars_waits_without_error(self, mock_get_redis):
        # Given: dpwdeeur AVT requiring 92 bars but receiving 89 resampled 45m bars
        legacy_params = {
            "length": 45,
            "atr_len": 10,
            "atr_mult": 3.9,
            "use_rsi": True,
            "rsi_len": 10,
            "rsi_OB": 76.0,
            "rsi_OS": 40.0,
            "use_vol": False,
        }
        bars = self._build_ohlcv_bars(periods=89, freq="45min", base_price=40.0)
        candle_rows = []
        for ts, row in bars.iterrows():
            ts_py = ts.to_pydatetime()
            candle_rows.append(("dpwdeeur", ts_py, float(row["open"]), float(row["high"]), float(row["low"]), float(row["open"])))
            candle_rows.append(("dpwdeeur", ts_py + timedelta(minutes=1), float(row["open"]), float(row["high"]), float(row["low"]), float(row["close"])))

        mock_conn = MagicMock()
        mock_cursor = mock_conn.cursor.return_value.__enter__.return_value
        mock_cursor.fetchall.side_effect = [
            [(
                101,
                "adaptive_volatility_trend",
                "dpwdeeur",
                "45m",
                Decimal("0.05"),
                Decimal("100000"),
                Decimal("5000"),
                Decimal("10000"),
                Decimal("5000"),
                legacy_params,
            )],
            [],
            [("trading212", Decimal("100000"), Decimal("100000"))],
            candle_rows,
        ]
        executor = SignalExecutor(
            market_hours={"dpwdeeur": {"exchange": "XETRA", "open": "09:00", "close": "17:30"}},
            is_market_open_func=lambda candidate_asset: True,
        )

        # When: evaluation runs with unmocked resampling
        executor.evaluate_and_execute_strategies(mock_conn)

        # Then: config enters waiting_data (89/92) cleanly and opens no position
        insert_calls = [
            call for call in mock_cursor.execute.call_args_list
            if "INSERT INTO paper_positions" in call[0][0]
        ]
        assert insert_calls == []

        status_batches = [
            call[0][1] for call in mock_cursor.executemany.call_args_list
            if "UPDATE paper_strategy_configs" in call[0][0]
        ]
        assert len(status_batches) == 1
        run_status, warmup_json, last_error, config_id = status_batches[0][0]
        assert run_status == "waiting_data"
        assert last_error is None
        assert config_id == 101
        warmup = json.loads(warmup_json)
        assert warmup["current_bars"] == 89
        assert warmup["required_bars"] == 92

    @patch.dict("os.environ", {"T212_PAPER_ROUTING_ENABLED": "false"})
    @patch("backtest_engine.live.connection.get_redis_client", return_value=None)
    def test_evaluate_unknown_strategy_records_error_status(self, mock_get_redis):
        # Given: an active config pointing to an unregistered strategy name
        bars = self._build_ohlcv_bars(periods=60, freq="60min", base_price=100.0)
        candle_rows = [
            ("zeal.co", ts.to_pydatetime(), float(row["open"]), float(row["high"]), float(row["low"]), float(row["close"]))
            for ts, row in bars.iterrows()
        ]
        mock_conn = MagicMock()
        mock_cursor = mock_conn.cursor.return_value.__enter__.return_value
        mock_cursor.fetchall.side_effect = [
            [(
                101,
                "non_existent_strategy",
                "ZEAL.CO",
                "60m",
                Decimal("0.05"),
                Decimal("100000"),
                Decimal("5000"),
                Decimal("10000"),
                Decimal("5000"),
                {"length": 14},
            )],
            [],
            [("trading212", Decimal("100000"), Decimal("100000"))],
            candle_rows,
        ]
        executor = SignalExecutor(
            market_hours={"ZEAL.CO": {"exchange": "GETTEX", "open": "08:00", "close": "22:00"}},
            is_market_open_func=lambda candidate_asset: True,
        )

        # When: evaluation attempts registry resolution
        executor.evaluate_and_execute_strategies(mock_conn)

        # Then: the error is recorded per config without raising or inserting a trade
        insert_calls = [
            call for call in mock_cursor.execute.call_args_list
            if "INSERT INTO paper_positions" in call[0][0]
        ]
        assert insert_calls == []

        status_batches = [
            call[0][1] for call in mock_cursor.executemany.call_args_list
            if "UPDATE paper_strategy_configs" in call[0][0]
        ]
        assert len(status_batches) == 1
        run_status, _, last_error, config_id = status_batches[0][0]
        assert run_status == "error"
        assert "non_existent_strategy" in (last_error or "")
        assert config_id == 101
