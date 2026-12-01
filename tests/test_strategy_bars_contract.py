"""R-7 contract tests: every ``StrategyRegistry`` producer must expose the
canonical signal columns read by ``SignalExecutor``.

Test perspective table
----------------------

| Case ID | Input / Precondition | Perspective | Expected Result |
| --- | --- | --- | --- |
| TC-N-01 | 16 registered strategies, `compute_full_metrics=False` | Equivalence – lean mode | 4 bool columns, aligned index, no NaN |
| TC-N-02 | 16 registered strategies, `compute_full_metrics=True` | Equivalence – full mode | Same contract as TC-N-01 |
| TC-N-03 | `cybernetic_hilbert` on `ZEAL.CO` sine series | Equivalence – real signals | Non-zero entries and exits |
| TC-N-04 | `3commas_bot` on `GMAB` priced > 300 € | Boundary – above internal `max_entry_price` | Signals present, not capped by simulator |
| TC-N-05 | `adaptive_volatility_trend` on `dpwdeeur` legacy JSONB keys | Equivalence – alias normalisation | 76/40/False applied, 92 bars warmup |
| TC-N-06 | `adaptive_volatility_trend` on `akzanleur` canonical keys | Equivalence – canonical keys | 80/34/True applied |
| TC-A-01 | Empty bars frame | Boundary – empty | 4 empty bool columns, no exception |
| TC-A-02 | Missing `close` column | Error – invalid input | `ValueError` "Missing required column: close" |
| TC-A-03 | Signal array shorter than bars | Error – shape mismatch | `ValueError` with both lengths |
| TC-A-04 | `NaN` inside a signal series | Boundary – NULL | Normalised to `False` |
| TC-A-05 | Unknown AVT parameter with `ignore_unknown=False` | Error – invalid parameter | `ValueError` naming the parameter |
| TC-A-06 | Canonical key already present next to a legacy alias | Boundary – precedence | Canonical value wins |
| TC-A-07 | Explicit `None` canonical key alongside a legacy alias | Boundary – NULL | Legacy value recovers `None` |
"""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from backtest_engine.strategies._signal_contract import (
    CANONICAL_SIGNAL_COLUMNS,
    attach_canonical_signals,
)
from backtest_engine.strategies.adaptive_volatility_trend import (
    avt_overrides_from_mapping,
)
from backtest_engine.strategies.cybernetic_hilbert import (
    CyberneticHilbertConfigOverrides,
)
from backtest_engine.live.paper_trading.signal_executor import SignalExecutor
from backtest_engine.strategy_registry import StrategyRegistry

STRATEGY_NAMES = sorted(StrategyRegistry.list_strategies())


@pytest.fixture
def synthetic_ohlcv() -> pd.DataFrame:
    np.random.seed(7)
    n = 600
    t = np.arange(n, dtype=float)
    close = 100.0 + 8.0 * np.sin(t / 18.0) + 0.02 * t + np.random.randn(n) * 0.4
    open_ = close + np.random.randn(n) * 0.1
    high = np.maximum(open_, close) + np.abs(np.random.randn(n) * 0.3)
    low = np.minimum(open_, close) - np.abs(np.random.randn(n) * 0.3)
    index = pd.date_range("2024-01-01", periods=n, freq="5min")
    return pd.DataFrame(
        {
            "open": open_,
            "high": high,
            "low": low,
            "close": close,
            "volume": np.random.randint(100, 10_000, n).astype(float),
        },
        index=index,
    )


def _oscillating_frame(n: int, base: float, freq: str = "60min") -> pd.DataFrame:
    t = np.arange(n, dtype=float)
    close = base + 20.0 * np.sin(t / 17.0) + 0.05 * t + np.random.randn(n) * 0.5
    open_ = close + np.random.randn(n) * 0.2
    high = np.maximum(open_, close) + 1.0
    low = np.minimum(open_, close) - 1.0
    index = pd.date_range("2024-01-01", periods=n, freq=freq)
    return pd.DataFrame(
        {
            "open": open_,
            "high": high,
            "low": low,
            "close": close,
            "volume": np.random.randint(500, 5_000, n).astype(float),
        },
        index=index,
    )


def _assert_contract(result, data: pd.DataFrame) -> None:
    bars = result.bars
    assert isinstance(bars, pd.DataFrame)
    assert bars.index.equals(data.index)
    for column in CANONICAL_SIGNAL_COLUMNS:
        assert column in bars.columns, f"missing {column}"
        assert bars[column].dtype == bool, f"{column} dtype is {bars[column].dtype}"
        assert not bars[column].isna().any(), f"{column} contains NaN"


@pytest.mark.parametrize("strategy_name", STRATEGY_NAMES)
@pytest.mark.parametrize("compute_full_metrics", [False, True])
def test_registry_bars_expose_canonical_signals(
    strategy_name: str,
    compute_full_metrics: bool,
    synthetic_ohlcv: pd.DataFrame,
) -> None:
    # Given: a registered strategy and a reference copy of the input frame
    info = StrategyRegistry.get(strategy_name)
    reference = synthetic_ohlcv.copy(deep=True)

    # When: the strategy runs through the registry contract
    result = info.run_function(
        data=synthetic_ohlcv,
        symbol="TEST",
        overrides=info.overrides_from_mapping_function(None),
        initial_capital=1000.0,
        timeframe_minutes=5,
        compute_full_metrics=compute_full_metrics,
    )

    # Then: the canonical columns are present, boolean, aligned and the input
    # frame was not mutated by the strategy.
    _assert_contract(result, synthetic_ohlcv)
    assert synthetic_ohlcv.equals(reference)
    assert CANONICAL_SIGNAL_COLUMNS[0] not in synthetic_ohlcv.columns


def test_cybernetic_hilbert_emits_signals_on_zeal(synthetic_ohlcv: pd.DataFrame) -> None:
    # Given: an oscillating series that forces Hilbert phase crossings
    info = StrategyRegistry.get("cybernetic_hilbert")

    # When: the strategy runs in lean mode
    result = info.run_function(
        data=synthetic_ohlcv,
        symbol="ZEAL.CO",
        overrides=info.overrides_from_mapping_function(None),
        initial_capital=1000.0,
        timeframe_minutes=5,
        compute_full_metrics=False,
    )

    # Then: real signals are exposed, not a silent all-False column
    _assert_contract(result, synthetic_ohlcv)
    assert int(result.bars["long_entry"].sum()) > 0
    assert int(result.bars["long_exit"].sum()) > 0


def test_cybernetic_hilbert_contract_survives_direction_filter(
    synthetic_ohlcv: pd.DataFrame,
) -> None:
    # Given: a short-only simulation mode
    info = StrategyRegistry.get("cybernetic_hilbert")
    overrides = CyberneticHilbertConfigOverrides(trade_direction_mode="Short only")

    # When: the strategy runs
    result = info.run_function(
        data=synthetic_ohlcv,
        symbol="ZEAL.CO",
        overrides=overrides,
        initial_capital=1000.0,
        timeframe_minutes=5,
        compute_full_metrics=False,
    )

    # Then: the contract exposes the raw signal, not the simulation mask
    _assert_contract(result, synthetic_ohlcv)
    assert int(result.bars["long_entry"].sum()) > 0
    assert int(result.bars["short_entry"].sum()) > 0


def test_3commas_bot_signals_ignore_internal_max_entry_price() -> None:
    # Given: GMAB quotes above the CommasBotConfig default max_entry_price=300
    np.random.seed(3)
    data = _oscillating_frame(300, base=350.0)
    assert float(data["close"].min()) > 300.0
    info = StrategyRegistry.get("3commas_bot")
    params = {
        "ma_type1": "DEMA",
        "ma_length1": 8,
        "ma_type2": "HMA",
        "ma_length2": 10,
        "rnr": 0.5,
        "risk_m": 2.5,
        "swing_lookback": 5,
        "trail_stop": False,
    }

    # When: the strategy runs in the lean mode used by SignalExecutor
    result = info.run_function(
        data=data,
        symbol="GMAB",
        overrides=info.overrides_from_mapping_function(params),
        initial_capital=1000.0,
        timeframe_minutes=60,
        compute_full_metrics=False,
    )

    # Then: indicator signals exist even though the simulator caps entries at 300 €
    _assert_contract(result, data)
    assert int(result.bars["long_entry"].sum()) > 0
    assert int(result.bars["short_entry"].sum()) > 0
    # The opposite cross is the only clean exit signal (no uncertified bracket)
    assert result.bars["long_exit"].equals(result.bars["short_entry"])
    assert result.bars["short_exit"].equals(result.bars["long_entry"])


def test_3commas_bot_teniteur_lean_contract() -> None:
    # Given: the certified teniteur configuration
    np.random.seed(11)
    data = _oscillating_frame(240, base=85.0, freq="30min")
    info = StrategyRegistry.get("3commas_bot")
    params = {
        "ma_type1": "HEMA",
        "ma_length1": 5,
        "ma_type2": "SMA",
        "ma_length2": 38,
        "rnr": 0.5,
        "risk_m": 0.8,
        "swing_lookback": 5,
        "trail_stop": False,
    }

    # When: evaluating in lean mode
    result = info.run_function(
        data=data,
        symbol="teniteur",
        overrides=info.overrides_from_mapping_function(params),
        initial_capital=1000.0,
        timeframe_minutes=30,
        compute_full_metrics=False,
    )

    # Then: the canonical contract is respected
    _assert_contract(result, data)


def test_adaptive_volatility_trend_dpwdeeur_legacy_aliases() -> None:
    # Given: the historical JSONB keys still stored for dpwdeeur
    np.random.seed(5)
    data = _oscillating_frame(300, base=40.0, freq="45min")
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

    # When: legacy keys are translated and the strategy runs in lean mode
    overrides = avt_overrides_from_mapping(legacy_params)
    info = StrategyRegistry.get("adaptive_volatility_trend")
    result = info.run_function(
        data=data,
        symbol="dpwdeeur",
        overrides=overrides,
        initial_capital=1000.0,
        timeframe_minutes=45,
        compute_full_metrics=False,
    )

    # Then: certified thresholds survive and the 92-bar warmup is required
    assert overrides.use_rsi_filter is True
    assert overrides.rsi_overbought == 76
    assert overrides.rsi_oversold == 40
    assert overrides.use_volume_filter is False
    assert SignalExecutor._compute_min_bars_needed(
        legacy_params, strategy_name="adaptive_volatility_trend"
    ) == 92
    _assert_contract(result, data)
    assert int(result.bars["long_entry"].sum()) > 0


def test_adaptive_volatility_trend_akzanleur_canonical_keys() -> None:
    # Given: the certified akzanleur configuration with canonical keys
    np.random.seed(9)
    data = _oscillating_frame(300, base=25.0, freq="30min")
    params = {
        "length": 25,
        "atr_len": 12,
        "atr_mult": 3.5,
        "use_rsi_filter": True,
        "rsi_len": 7,
        "rsi_overbought": 80,
        "rsi_oversold": 34,
        "use_volume_filter": True,
    }

    # When: running the strategy
    overrides = avt_overrides_from_mapping(params)
    info = StrategyRegistry.get("adaptive_volatility_trend")
    result = info.run_function(
        data=data,
        symbol="akzanleur",
        overrides=overrides,
        initial_capital=1000.0,
        timeframe_minutes=30,
        compute_full_metrics=False,
    )

    # Then: values are preserved and the contract holds
    assert overrides.rsi_overbought == 80
    assert overrides.rsi_oversold == 34
    assert overrides.use_volume_filter is True
    assert SignalExecutor._compute_min_bars_needed(
        params, strategy_name="adaptive_volatility_trend"
    ) == 52
    _assert_contract(result, data)


def test_attach_canonical_signals_empty_frame() -> None:
    # Given: a bars frame with an empty index
    bars = pd.DataFrame({"close": pd.Series(dtype=float)})
    empty = pd.Series(dtype=float)

    # When: attaching signals
    attach_canonical_signals(
        bars,
        long_entry=empty,
        long_exit=empty,
        short_entry=empty,
        short_exit=empty,
    )

    # Then: the four columns exist with strict bool dtype and no rows
    for column in CANONICAL_SIGNAL_COLUMNS:
        assert column in bars.columns
        assert bars[column].dtype == bool
        assert bars[column].empty


def test_attach_canonical_signals_rejects_multidimensional_signal() -> None:
    # Given: a 2-D signal array
    bars = pd.DataFrame({"close": [1.0, 2.0]})

    # When / Then: the shape is rejected explicitly
    with pytest.raises(ValueError) as excinfo:
        attach_canonical_signals(
            bars,
            long_entry=np.array([[True], [False]]),
            long_exit=[False, False],
            short_entry=[False, False],
            short_exit=[False, False],
        )
    assert "one-dimensional" in str(excinfo.value)


def test_attach_canonical_signals_rejects_length_mismatch() -> None:
    # Given: two bars but three signal values
    bars = pd.DataFrame({"close": [1.0, 2.0]})

    # When / Then: the shape mismatch is rejected with an explicit message
    with pytest.raises(ValueError) as excinfo:
        attach_canonical_signals(
            bars,
            long_entry=[True, False, True],
            long_exit=[False, False, False],
            short_entry=[False, False, False],
            short_exit=[False, False, False],
        )
    assert "length 3" in str(excinfo.value)
    assert "length 2" in str(excinfo.value)


def test_attach_canonical_signals_fills_nan_and_aligns_index() -> None:
    # Given: a sparse signal series indexed on only part of the bars
    index = pd.date_range("2024-01-01", periods=4, freq="5min")
    bars = pd.DataFrame({"close": [1.0, 2.0, 3.0, 4.0]}, index=index)
    sparse = pd.Series([True, np.nan], index=index[:2])

    # When: attaching the sparse series
    attach_canonical_signals(
        bars,
        long_entry=sparse,
        long_exit=sparse,
        short_entry=sparse,
        short_exit=sparse,
    )

    # Then: NaN and missing rows become False, dtype is bool
    assert bars["long_entry"].tolist() == [True, False, False, False]
    assert bars["long_entry"].dtype == bool


def test_strategy_rejects_missing_close_column(synthetic_ohlcv: pd.DataFrame) -> None:
    # Given: an input frame without the required close column
    data = synthetic_ohlcv.drop(columns=["close"])
    info = StrategyRegistry.get("cybernetic_hilbert")

    # When / Then: the contract fails loudly instead of returning empty signals
    with pytest.raises(ValueError) as excinfo:
        info.run_function(
            data=data,
            symbol="ZEAL.CO",
            overrides=info.overrides_from_mapping_function(None),
            initial_capital=1000.0,
            timeframe_minutes=5,
            compute_full_metrics=False,
        )
    assert "Missing required column: close" in str(excinfo.value)


def test_avt_unknown_parameter_raises_when_asked() -> None:
    # Given: an unknown parameter and strict coercion
    # When / Then: the translation layer does not swallow the typo
    with pytest.raises(ValueError) as excinfo:
        avt_overrides_from_mapping({"use_rsi_typo": True}, ignore_unknown=False)
    assert "Unsupported parameter for adaptive_volatility_trend: use_rsi_typo" in str(
        excinfo.value
    )


def test_avt_canonical_key_wins_over_legacy_alias() -> None:
    # Given: both the legacy and the canonical key
    values = {"rsi_OB": 60, "rsi_overbought": 76, "use_vol": False}

    # When: building the overrides
    overrides = avt_overrides_from_mapping(values)

    # Then: the canonical value is preserved
    assert overrides.rsi_overbought == 76
    assert overrides.use_volume_filter is False


def test_seed_configs_use_canonical_avt_keys() -> None:
    # Given: the certified paper-trading seed configurations
    from backtest_engine.live.paper_trading.db_setup import SEED_CONFIGS

    by_asset = {
        config["asset"]: config
        for config in SEED_CONFIGS
        if config["strategy"] == "adaptive_volatility_trend"
    }

    # Then: dpwdeeur stores the certified 76/40/False thresholds canonically
    dpw = by_asset["dpwdeeur"]["indicator_params"]
    assert "use_rsi" not in dpw
    assert "rsi_OB" not in dpw
    assert "rsi_OS" not in dpw
    assert "use_vol" not in dpw
    assert dpw["use_rsi_filter"] is True
    assert dpw["rsi_overbought"] == 76
    assert dpw["rsi_oversold"] == 40
    assert dpw["use_volume_filter"] is False

    # And: akzanleur stores 80/34/True
    akz = by_asset["akzanleur"]["indicator_params"]
    assert akz["use_rsi_filter"] is True
    assert akz["rsi_overbought"] == 80
    assert akz["rsi_oversold"] == 34
    assert akz["use_volume_filter"] is True


def test_avt_legacy_alias_recovers_explicit_none_canonical_value() -> None:
    # Given: a legacy key paired with an explicit None canonical placeholder
    values = {"use_rsi": False, "use_rsi_filter": None}

    # When: building the overrides
    overrides = avt_overrides_from_mapping(values)

    # Then: the legacy value fills the None canonical placeholder
    assert overrides.use_rsi_filter is False
