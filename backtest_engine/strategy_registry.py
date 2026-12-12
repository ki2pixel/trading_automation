"""Factory registry for backtest and live strategy adapters (lazy-loaded)."""

from __future__ import annotations

from dataclasses import dataclass
from importlib import import_module
import threading
from typing import Any, Callable, Type


@dataclass
class StrategyInfo:
    name: str
    config_override_class: Type[Any]
    run_function: Callable[..., Any]
    load_overrides_function: Callable[[Any], tuple[Any, dict[str, Any]]]
    overrides_from_mapping_function: Callable[[dict[str, Any] | None], Any]
    indicators: list[str]
    vectorbt_prescan: Callable[..., list[Any]] | None = None
    clear_feature_cache: Callable[[], None] | None = None


@dataclass(frozen=True)
class _LazyStrategySpec:
    name: str
    module_name: str
    config_override_class: str
    run_function: str
    load_overrides_function: str
    overrides_from_mapping_function: str
    indicators: tuple[str, ...]
    vectorbt_prescan: str | None = "vectorbt_prescan"
    clear_feature_cache: str | None = None


_STRATEGY_SPECS: dict[str, _LazyStrategySpec] = {
    spec.name: spec
    for spec in (
        _LazyStrategySpec(
            name="hma_crossover",
            module_name="hma_crossover",
            config_override_class="HMAConfigOverrides",
            run_function="run_hma_crossover",
            load_overrides_function="load_hma_overrides_from_config",
            overrides_from_mapping_function="hma_overrides_from_mapping",
            indicators=("hma_fast", "hma_slow"),
            clear_feature_cache="clear_hma_feature_cache",
        ),
        _LazyStrategySpec(
            name="pmax_explorer",
            module_name="pmax_explorer",
            config_override_class="PMaxExplorerConfigOverrides",
            run_function="run_pmax_explorer",
            load_overrides_function="load_pmax_overrides_from_config",
            overrides_from_mapping_function="pmax_overrides_from_mapping",
            indicators=("mavg", "pmax"),
            clear_feature_cache="clear_pmax_explorer_feature_cache",
        ),
        _LazyStrategySpec(
            name="adaptive_volatility_trend",
            module_name="adaptive_volatility_trend",
            config_override_class="AVTConfigOverrides",
            run_function="run_adaptive_volatility_trend",
            load_overrides_function="load_avt_overrides_from_config",
            overrides_from_mapping_function="avt_overrides_from_mapping",
            indicators=("avt_adaptive_trend", "avt_upper_band", "avt_lower_band"),
        ),
        _LazyStrategySpec(
            name="range_filter",
            module_name="range_filter",
            config_override_class="RangeFilterConfigOverrides",
            run_function="run_range_filter",
            load_overrides_function="load_rf_overrides_from_config",
            overrides_from_mapping_function="rf_overrides_from_mapping",
            indicators=("rf_high", "rf_low", "rf_avg"),
            clear_feature_cache="clear_range_filter_feature_cache",
        ),
        _LazyStrategySpec(
            name="3commas_bot",
            module_name="commas_bot",
            config_override_class="CommasBotConfigOverrides",
            run_function="run_3commas_bot",
            load_overrides_function="load_commas_bot_overrides_from_config",
            overrides_from_mapping_function="commas_bot_overrides_from_mapping",
            indicators=("ma1", "ma2", "atr"),
        ),
        _LazyStrategySpec(
            name="bjorgum_double_tap",
            module_name="bjorgum_double_tap",
            config_override_class="BjorgumDoubleTapConfigOverrides",
            run_function="run_bjorgum_double_tap",
            load_overrides_function="load_bjorgum_double_tap_overrides_from_config",
            overrides_from_mapping_function="bjorgum_double_tap_overrides_from_mapping",
            indicators=("sLow", "sHigh", "atr", "pattern_tp", "pattern_sl"),
            clear_feature_cache="clear_bjorgum_double_tap_feature_cache",
        ),
        _LazyStrategySpec(
            name="noise_boundary_intraday",
            module_name="noise_boundary_intraday",
            config_override_class="NoiseBoundaryConfigOverrides",
            run_function="run_noise_boundary_intraday",
            load_overrides_function="load_noise_boundary_overrides_from_config",
            overrides_from_mapping_function="noise_boundary_overrides_from_mapping",
            indicators=("upper_enter", "lower_enter", "upper_exit", "lower_exit", "daily_open"),
        ),
        _LazyStrategySpec(
            name="cybernetic_hilbert",
            module_name="cybernetic_hilbert",
            config_override_class="CyberneticHilbertConfigOverrides",
            run_function="run_cybernetic_hilbert",
            load_overrides_function="load_cybernetic_hilbert_overrides_from_config",
            overrides_from_mapping_function="cybernetic_hilbert_overrides_from_mapping",
            indicators=("sine_wave", "lead_wave", "phase_mode", "dominant_cycle"),
        ),
        _LazyStrategySpec(
            name="smart_trader_geometric",
            module_name="smart_trader_geometric",
            config_override_class="SmartTraderGeometricConfigOverrides",
            run_function="run_smart_trader_geometric",
            load_overrides_function="load_smart_trader_geometric_overrides_from_config",
            overrides_from_mapping_function="smart_trader_geometric_overrides_from_mapping",
            indicators=("Ceil distance", "Ctr distance", "Flr distance", "PnU distance", "PnD distance"),
        ),
        _LazyStrategySpec(
            name="trend_type",
            module_name="trend_type",
            config_override_class="TrendTypeConfigOverrides",
            run_function="run_trend_type",
            load_overrides_function="load_trend_type_overrides_from_config",
            overrides_from_mapping_function="trend_type_overrides_from_mapping",
            indicators=("state",),
        ),
        _LazyStrategySpec(
            name="msl_trend",
            module_name="msl_trend",
            config_override_class="MSLTrendConfigOverrides",
            run_function="run_msl_trend",
            load_overrides_function="load_msl_trend_overrides_from_config",
            overrides_from_mapping_function="msl_trend_overrides_from_mapping",
            indicators=("state",),
        ),
        _LazyStrategySpec(
            name="pivot_retest",
            module_name="pivot_retest",
            config_override_class="PivotRetestConfigOverrides",
            run_function="run_pivot_retest",
            load_overrides_function="load_pivot_retest_overrides_from_config",
            overrides_from_mapping_function="pivot_retest_overrides_from_mapping",
            indicators=("bullish_signal", "bearish_signal"),
        ),
        _LazyStrategySpec(
            name="adaptive_trend_classification",
            module_name="adaptive_trend_classification",
            config_override_class="AdaptiveTrendClassificationConfigOverrides",
            run_function="run_adaptive_trend_classification",
            load_overrides_function="load_adaptive_trend_classification_overrides_from_config",
            overrides_from_mapping_function="adaptive_trend_classification_overrides_from_mapping",
            indicators=("average_signal", "direction"),
        ),
        _LazyStrategySpec(
            name="momentum_based_zigzag",
            module_name="momentum_based_zigzag",
            config_override_class="MomentumBasedZigZagConfigOverrides",
            run_function="run_momentum_based_zigzag",
            load_overrides_function="load_momentum_based_zigzag_overrides_from_config",
            overrides_from_mapping_function="momentum_based_zigzag_overrides_from_mapping",
            indicators=("bullish_signal", "bearish_signal", "zigzag", "stoploss_long", "stoploss_short"),
        ),
        _LazyStrategySpec(
            name="hmm_regime_filter",
            module_name="hmm_regime_filter",
            config_override_class="HMMRegimeFilterConfigOverrides",
            run_function="run_hmm_regime_filter",
            load_overrides_function="load_hmm_regime_filter_overrides_from_config",
            overrides_from_mapping_function="hmm_regime_filter_overrides_from_mapping",
            indicators=("official_state", "prob_up", "prob_range", "prob_down"),
        ),
        _LazyStrategySpec(
            name="lorentzian_classification",
            module_name="lorentzian_classification",
            config_override_class="LorentzianClassificationConfigOverrides",
            run_function="run_lorentzian_classification",
            load_overrides_function="load_lorentzian_classification_overrides_from_config",
            overrides_from_mapping_function="lorentzian_classification_overrides_from_mapping",
            indicators=("prediction", "signal", "start_long", "start_short", "end_long", "end_short"),
        ),
    )
}


class StrategyRegistry:
    """Thread-safe lazy registry mapping canonical strategy names to ``StrategyInfo``."""

    _registry: dict[str, StrategyInfo] = {}
    _lock = threading.RLock()

    @classmethod
    def register(cls, info: StrategyInfo) -> None:
        """Register or override a ``StrategyInfo`` descriptor immediately."""
        with cls._lock:
            cls._registry[info.name] = info

    @classmethod
    def _resolve_spec(cls, spec: _LazyStrategySpec) -> StrategyInfo:
        module = import_module(f".strategies.{spec.module_name}", package=__package__)
        prescan_fn = getattr(module, spec.vectorbt_prescan) if spec.vectorbt_prescan else None
        clear_fn = getattr(module, spec.clear_feature_cache) if spec.clear_feature_cache else None
        return StrategyInfo(
            name=spec.name,
            config_override_class=getattr(module, spec.config_override_class),
            run_function=getattr(module, spec.run_function),
            load_overrides_function=getattr(module, spec.load_overrides_function),
            overrides_from_mapping_function=getattr(module, spec.overrides_from_mapping_function),
            indicators=list(spec.indicators),
            vectorbt_prescan=prescan_fn,
            clear_feature_cache=clear_fn,
        )

    @classmethod
    def get(cls, name: str) -> StrategyInfo:
        """Return ``StrategyInfo`` for ``name``, lazily importing only that strategy module."""
        info = cls._registry.get(name)
        if info is not None:
            return info

        spec = _STRATEGY_SPECS.get(name)
        if spec is None:
            raise ValueError(f"Strategy {name!r} is not registered in StrategyRegistry")

        with cls._lock:
            info = cls._registry.get(name)
            if info is not None:
                return info
            info = cls._resolve_spec(spec)
            cls._registry[name] = info
            return info

    @classmethod
    def all(cls) -> dict[str, StrategyInfo]:
        """Resolve and return all registered strategies."""
        for name in cls.list_strategies():
            cls.get(name)
        with cls._lock:
            return dict(cls._registry)

    @classmethod
    def list_strategies(cls) -> list[str]:
        """Return registered strategy names without eagerly importing strategy modules."""
        with cls._lock:
            return list(dict.fromkeys([*_STRATEGY_SPECS.keys(), *cls._registry.keys()]))

    @classmethod
    def loaded_strategies(cls) -> list[str]:
        """Return the names of strategy modules currently materialized in RAM."""
        with cls._lock:
            return list(cls._registry.keys())

    @classmethod
    def clear_loaded_feature_caches(cls) -> int:
        """Clear feature caches only for strategies already materialized in memory."""
        with cls._lock:
            loaded = list(cls._registry.values())
        cleared = 0
        for info in loaded:
            if info.clear_feature_cache is not None:
                info.clear_feature_cache()
                cleared += 1
        return cleared
