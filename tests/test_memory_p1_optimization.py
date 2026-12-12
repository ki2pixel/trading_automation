"""Tests unitaires, de parité et d'isolation pour le lot P1 d'optimisation mémoire.

Couvre :
- Chargement paresseux thread-safe de ``StrategyRegistry`` et de ``backtest_engine.strategies``.
- Isolation complète du runtime live sans ``vectorbt`` ni ``plotly`` (``SEED_CONFIGS``,
  ``run_ingestor``, ``run_paper_trader`` et tous les adaptateurs Pine).
- Parité numérique stricte des 7 adaptateurs Pine refactorés face aux ``IndicatorFactory``.
- Séparation des dépendances dans ``requirements-live.txt`` vs ``requirements-backtest.txt``.
- Purge des caches de features chargés et ``gc.collect()`` conditionnel post-évaluation.

Table de perspectives de test :

| Case ID | Input / Precondition | Perspective (Equivalence / Boundary) | Expected Result | Notes |
|---|---|---|---|---|
| TC-N-01 | Sous-processus propre : `list_strategies()` puis `get("cybernetic_hilbert")` | Équivalence – lazy loading | `loaded_strategies()` vide avant `get`, égal à `["cybernetic_hilbert"]` après | 15 autres stratégies non importées |
| TC-N-02 | `StrategyRegistry.register(custom)` puis `all()` | Équivalence – dynamique & `all()` | Custom résolue dans `get` et `all()` avec les 16 stratégies | Rétrocompatibilité |
| TC-N-03 | `vectorbt=None` et `plotly=None` en sous-processus froid avec `run_ingestor`, `run_paper_trader` et 6 `SEED_CONFIGS` | Équivalence – isolation runtime | Tout démarre et évalue les 6 stratégies sans `vectorbt`/`plotly` | Prouve absence VBT en prod |
| TC-N-04 | Données OHLCV synthétiques sur les 7 adaptateurs refactorés | Équivalence – parité vs `IndicatorFactory.run` | Tableaux/séries de signaux et indicateurs identiques | 0 régression de signal |
| TC-N-05 | Cycle `SignalExecutor` avec évaluation active | Équivalence – purge caches & GC | `clear_loaded_feature_caches()` et `gc.collect()` appelés une fois | Libération RAM post-cycle |
| TC-N-06 | `requirements-live.txt`, `requirements-backtest.txt`, `backtest_engine.strategies` | Équivalence – packaging & lazy pkg | `vectorbt`/`plotly` absents de live, présents en backtest ; export lazy OK | Séparation image Docker |
| TC-E-01 | `StrategyRegistry.get("")`, `get(None)` (`NULL`), `get("unknown")` | Limite – empty / `NULL` / Erreur | Lève `ValueError` avec `"is not registered in StrategyRegistry"` | Fail-fast nom inconnu |
| TC-E-02 | `backtest_engine.strategies.__getattr__("missing_symbol")` | Erreur – attribut inexistant PEP 562 | Lève `AttributeError` avec message explicite | Respect PEP 562 |
| TC-E-03 | Accès aux 7 `IndicatorFactory` quand `vectorbt=None` | Erreur – lib optionnelle absente | Lève `ImportError` avec `"vectorbt is required for ..."` | Échec explicite hors backtest |
| TC-E-04 | Attribut inconnu sur module indicateur (`HMMRegimeFilter` module, etc.) | Erreur – attribut inconnu PEP 562 | Lève `AttributeError` avec `"has no attribute"` | Contrat `_vbt_lazy` |
| TC-E-05 | `_safe_pkgutil_get_data` avec ressource `None` (`NULL`) vs template mapbox JSON | Limite – `NULL` & patching | `None` propagé sans `AttributeError` ; JSON mapbox migré en maplibre | Défensif compatibility.py |
| TC-E-06 | Cycle `SignalExecutor` avec `configs=[]` (ou marché fermé) | Limite – `0` tâche / nuit | Ni `clear_loaded_feature_caches()` ni `gc.collect()` appelés | 0 surcharge nocturne |
| TC-E-07 | `clear_loaded_feature_caches()` sur registre vide (`0`), avec cache callable et sans charger le reste | Limite – `0` cache & sélectivité | Ne compte/appelle que les chargées et n'importe rien d'autre | Préserve isolation lazy |
| TC-B-01 | 8 threads concurrents appelant `StrategyRegistry.get("trend_type")` après reset local | Limite – concurrence RLock | Toutes reçoivent la même instance sans erreur | Thread-safety `RLock` |
"""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
import os
from pathlib import Path
import subprocess
import sys
from typing import Any, List, Optional
from unittest.mock import MagicMock, patch

import numpy as np
import pandas as pd
import pytest

import backtest_engine.compatibility as compat_mod
import backtest_engine.strategies as strategies_pkg
from backtest_engine.live.paper_trading.signal_executor import EVAL_WORKERS_ENV, SignalExecutor
from backtest_engine.strategy_registry import StrategyInfo, StrategyRegistry


def _make_sample_ohlcv(periods: int = 240) -> pd.DataFrame:
    """Construit un DataFrame OHLCV déterministe pour tester les indicateurs/stratégies."""
    rng = np.random.default_rng(42)
    idx = pd.date_range("2026-01-01", periods=periods, freq="15min", tz="UTC")
    close = pd.Series(np.linspace(100.0, 125.0, periods) + rng.normal(0.0, 1.5, periods), index=idx)
    return pd.DataFrame(
        {
            "open": close - 0.1,
            "high": close + 1.2,
            "low": close - 1.2,
            "close": close,
            "volume": np.full(periods, 1000.0),
        },
        index=idx,
    )


class _DummyRunResult:
    def __init__(self, bars: pd.DataFrame) -> None:
        self.bars = bars


class _MiniCursor:
    def __init__(self, configs: List[tuple], candle_rows: List[tuple]) -> None:
        self._configs = configs
        self._candle_rows = candle_rows
        self._mode: Optional[str] = None

    def __enter__(self) -> "_MiniCursor":
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        return None

    def execute(self, query: str, params: Any = None) -> None:
        if "FROM paper_strategy_configs" in query:
            self._mode = "configs"
        elif "FROM paper_positions" in query:
            self._mode = "positions"
        elif "FROM paper_portfolio_balance" in query:
            self._mode = "balances"
        elif "FROM live_candles_1m" in query:
            self._mode = "candles"
        elif "FROM live_prices" in query:
            self._mode = "live_price"
        else:
            self._mode = "other"

    def fetchall(self) -> List[tuple]:
        if self._mode == "configs":
            return list(self._configs)
        if self._mode == "positions":
            return []
        if self._mode == "balances":
            return [("bybit", Decimal("5000"), Decimal("5000"))]
        if self._mode == "candles":
            return list(self._candle_rows)
        return []

    def fetchone(self) -> Optional[tuple]:
        if self._mode == "live_price":
            return (Decimal("100.5"), datetime.now(timezone.utc))
        return None

    def executemany(self, query: str, seq: List[tuple]) -> None:
        return None


class _MiniConn:
    def __init__(self, configs: List[tuple], candle_rows: List[tuple]) -> None:
        self._configs = configs
        self._candle_rows = candle_rows

    def cursor(self) -> _MiniCursor:
        return _MiniCursor(self._configs, self._candle_rows)

    def commit(self) -> None:
        return None

    def rollback(self) -> None:
        return None


class TestLazyStrategyRegistry:
    """Tests unitaires, de concurrence et d'erreurs sur ``StrategyRegistry`` paresseux."""

    def test_subprocess_lazy_import_only_loads_requested_strategy(self) -> None:
        # Given: Un processus Python neuf sans aucune stratégie chargée au préalable
        code = (
            "import json, sys\n"
            "from backtest_engine.strategy_registry import StrategyRegistry\n"
            "names = StrategyRegistry.list_strategies()\n"
            "before = StrategyRegistry.loaded_strategies()\n"
            "info = StrategyRegistry.get('cybernetic_hilbert')\n"
            "after = StrategyRegistry.loaded_strategies()\n"
            "unloaded_imported = [m for m in ('backtest_engine.strategies.pmax_explorer', 'backtest_engine.strategies.lorentzian_classification') if m in sys.modules]\n"
            "print(json.dumps({'count': len(names), 'before': before, 'after': after, 'name': info.name, 'unloaded_imported': unloaded_imported}))\n"
        )

        # When: Interrogation de list_strategies() puis get('cybernetic_hilbert')
        proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
        payload = json.loads(proc.stdout.strip())

        # Then: list_strategies() n'importe aucune stratégie, et get() n'importe que cybernetic_hilbert
        assert payload["count"] == 16
        assert payload["before"] == []
        assert payload["after"] == ["cybernetic_hilbert"]
        assert payload["name"] == "cybernetic_hilbert"
        assert payload["unloaded_imported"] == []

    def test_custom_register_and_all_preserve_compatibility(self) -> None:
        # Given: Une stratégie factice enregistrée dynamiquement dans StrategyRegistry
        custom_name = "_tmp_test_custom_strategy"
        custom_info = StrategyInfo(
            name=custom_name,
            config_override_class=dict,
            run_function=lambda **kwargs: None,
            load_overrides_function=lambda path: ({}, {}),
            overrides_from_mapping_function=lambda mapping: {},
            indicators=["ind_x"],
        )

        try:
            # When: Enregistrement puis appel à all() et list_strategies()
            StrategyRegistry.register(custom_info)
            listed = StrategyRegistry.list_strategies()
            resolved_all = StrategyRegistry.all()

            # Then: La stratégie custom et les 16 built-ins sont accessibles
            assert custom_name in listed
            assert StrategyRegistry.get(custom_name) is custom_info
            assert len(resolved_all) >= 17
        finally:
            with StrategyRegistry._lock:
                StrategyRegistry._registry.pop(custom_name, None)

    @pytest.mark.parametrize("bad_name", ["", None, "unknown_strategy"])
    def test_get_unknown_or_empty_strategy_raises_value_error(self, bad_name: Any) -> None:
        # Given: Nom vide, None (NULL) ou inconnu
        # When / Then: ValueError explicite avec message attendu
        with pytest.raises(ValueError) as exc_info:
            StrategyRegistry.get(bad_name)
        assert str(exc_info.value) == f"Strategy {bad_name!r} is not registered in StrategyRegistry"

    def test_concurrent_lazy_get_is_thread_safe(self) -> None:
        # Given: L'entrée 'trend_type' retirée du cache matérialisé pour simuler un premier accès concurrent
        with StrategyRegistry._lock:
            saved = StrategyRegistry._registry.pop("trend_type", None)
        try:
            # When: 8 threads appellent StrategyRegistry.get('trend_type') simultanément
            with ThreadPoolExecutor(max_workers=8) as pool:
                results = list(pool.map(lambda _: StrategyRegistry.get("trend_type"), range(8)))

            # Then: Toutes les threads obtiennent la même instance valide sans erreur
            assert all(res.name == "trend_type" for res in results)
            assert len({id(res) for res in results}) == 1
        finally:
            if saved is not None:
                with StrategyRegistry._lock:
                    StrategyRegistry._registry["trend_type"] = saved

    def test_clear_loaded_feature_caches_targets_only_loaded_entries(self) -> None:
        # Given: Un registre isolé contenant uniquement une entrée factice avec et sans callback
        clear_calls: List[str] = []
        with StrategyRegistry._lock:
            snapshot = dict(StrategyRegistry._registry)
            StrategyRegistry._registry.clear()
        try:
            assert StrategyRegistry.clear_loaded_feature_caches() == 0

            StrategyRegistry.register(
                StrategyInfo(
                    name="_loaded_with_cache",
                    config_override_class=dict,
                    run_function=lambda **kwargs: None,
                    load_overrides_function=lambda p: ({}, {}),
                    overrides_from_mapping_function=lambda m: {},
                    indicators=["a"],
                    clear_feature_cache=lambda: clear_calls.append("cleared"),
                )
            )
            StrategyRegistry.register(
                StrategyInfo(
                    name="_loaded_no_cache",
                    config_override_class=dict,
                    run_function=lambda **kwargs: None,
                    load_overrides_function=lambda p: ({}, {}),
                    overrides_from_mapping_function=lambda m: {},
                    indicators=["b"],
                    clear_feature_cache=None,
                )
            )

            # When: Purge des caches chargés
            cleared_count = StrategyRegistry.clear_loaded_feature_caches()

            # Then: Seul le callback enregistré sur l'entrée chargée est invoqué sans charger d'autres stratégies
            assert cleared_count == 1
            assert clear_calls == ["cleared"]
            assert sorted(StrategyRegistry.loaded_strategies()) == ["_loaded_no_cache", "_loaded_with_cache"]
        finally:
            with StrategyRegistry._lock:
                StrategyRegistry._registry.clear()
                StrategyRegistry._registry.update(snapshot)

    def test_strategies_package_lazy_export_and_unknown_attr_error(self) -> None:
        # Given: Package backtest_engine.strategies utilisant PEP 562 __getattr__
        # When: Accès à un symbole exporté et à un attribut inexistant
        fn = strategies_pkg.__getattr__("run_pmax_explorer")

        # Then: Symbole résolu et ValueError/AttributeError explicite pour nom inconnu
        assert callable(fn)
        with pytest.raises(AttributeError) as exc_info:
            strategies_pkg.__getattr__("missing_symbol")
        assert str(exc_info.value) == "module 'backtest_engine.strategies' has no attribute 'missing_symbol'"


class TestZeroVectorBTIsolationAndParity:
    """Prouve l'exécution live sans ``vectorbt``/``plotly`` et la parité numérique exacte."""

    def test_live_entrypoints_and_all_seed_strategies_run_without_vectorbt_or_plotly(self) -> None:
        # Given: Un processus Python isolé bloquant explicitement 'vectorbt' et 'plotly' via sys.modules
        code = (
            "import sys, numpy as np, pandas as pd\n"
            "sys.modules['vectorbt'] = None\n"
            "sys.modules['plotly'] = None\n"
            "import run_ingestor\n"
            "import run_paper_trader\n"
            "from backtest_engine.live.paper_trading.db_setup import SEED_CONFIGS\n"
            "from backtest_engine.strategy_registry import StrategyRegistry\n"
            "idx = pd.date_range('2026-01-01', periods=150, freq='15min', tz='UTC')\n"
            "close = pd.Series(np.linspace(100, 115, 150) + np.sin(np.arange(150)) * 2.0, index=idx)\n"
            "df = pd.DataFrame({'open': close, 'high': close + 1.0, 'low': close - 1.0, 'close': close, 'volume': 100.0}, index=idx)\n"
            "for name in sorted({c['strategy'] for c in SEED_CONFIGS}):\n"
            "    info = StrategyRegistry.get(name)\n"
            "    ov = info.overrides_from_mapping_function({})\n"
            "    res = info.run_function(data=df, symbol='NVO', overrides=ov, initial_capital=1000.0, timeframe_minutes='45m', compute_full_metrics=False)\n"
            "    assert 'long_entry' in res.bars.columns\n"
            "assert sys.modules['vectorbt'] is None and sys.modules['plotly'] is None\n"
            "print('OK')\n"
        )
        env = dict(os.environ, PAPER_TRADER_PASSWORD="test_password", REDIS_URL="")

        # When: Import des entrypoints live + exécution des 6 stratégies SEED_CONFIGS
        proc = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, check=True)

        # Then: Sortie OK sans aucun import de vectorbt ni plotly
        assert proc.stdout.strip() == "OK"

    def test_refactored_pine_adapters_match_vectorbt_indicator_factories(self) -> None:
        # Given: Un jeu de barres OHLCV partagé et les wrappers IndicatorFactory VectorBT de référence
        df = _make_sample_ohlcv(240)
        from backtest_engine.indicators.adaptive_trend_classification import AdaptiveTrend
        from backtest_engine.indicators.hmm_regime_filter import HMMRegimeFilter
        from backtest_engine.indicators.lorentzian_classification import LorentzianClassification
        from backtest_engine.indicators.momentum_based_zigzag import MomentumBasedZigZagIndicator
        from backtest_engine.indicators.msl_trend import MSLTrend
        from backtest_engine.indicators.pivot_retest import PivotRetest
        from backtest_engine.indicators.trend_type import TrendType
        from pine_scripts_convert_to_python.strategy.adaptive_trend_classification_strategy import (
            AdaptiveTrendClassificationStrategyConfig,
            run_adaptive_trend_classification_strategy,
        )
        from pine_scripts_convert_to_python.strategy.hmm_regime_filter_strategy import (
            HMMRegimeFilterStrategyConfig,
            run_hmm_regime_filter_strategy,
        )
        from pine_scripts_convert_to_python.strategy.lorentzian_classification import (
            LorentzianClassificationStrategyConfig,
            run_lorentzian_classification_strategy,
        )
        from pine_scripts_convert_to_python.strategy.momentum_based_zigzag_strategy import (
            MomentumBasedZigZagStrategyConfig,
            run_momentum_based_zigzag_strategy,
        )
        from pine_scripts_convert_to_python.strategy.msl_trend_strategy import (
            MSLTrendStrategyConfig,
            run_msl_trend_strategy,
        )
        from pine_scripts_convert_to_python.strategy.pivot_retest_strategy import (
            PivotRetestStrategyConfig,
            run_pivot_retest_strategy,
        )
        from pine_scripts_convert_to_python.strategy.trend_type_strategy import (
            TrendTypeStrategyConfig,
            run_trend_type_strategy,
        )

        # When / Then (1): HMM Regime Filter
        le, se, lx, sx, _ = run_hmm_regime_filter_strategy(df.copy(), HMMRegimeFilterStrategyConfig())
        vbt_hmm = HMMRegimeFilter.run(df["high"], df["low"], df["close"])
        prev = vbt_hmm.official_state.shift(1).fillna(1)
        pd.testing.assert_series_equal(le, (vbt_hmm.official_state == 0) & (prev != 0))
        pd.testing.assert_series_equal(lx, (vbt_hmm.official_state != 0) & (prev == 0))

        # When / Then (2): Momentum Based ZigZag
        df_mb = df.copy()
        run_momentum_based_zigzag_strategy(df_mb, MomentumBasedZigZagStrategyConfig())
        vbt_mb = MomentumBasedZigZagIndicator.run(df["high"], df["low"], df["close"])
        np.testing.assert_array_equal(df_mb["long_entry"].to_numpy(), vbt_mb.bullish_signal.to_numpy())
        np.testing.assert_array_equal(df_mb["short_entry"].to_numpy(), vbt_mb.bearish_signal.to_numpy())

        # When / Then (3): Trend Type
        df_tt = df.copy()
        run_trend_type_strategy(df_tt, TrendTypeStrategyConfig())
        st_tt = TrendType.run(df["high"], df["low"], df["close"]).state.to_numpy()
        expected_le = np.zeros(len(df), dtype=bool)
        expected_le[1:] = (st_tt[1:] == 2.0) & (st_tt[:-1] != 2.0)
        np.testing.assert_array_equal(df_tt["long_entry"].to_numpy(), expected_le)

        # When / Then (4): MSL Trend
        df_msl = df.copy()
        run_msl_trend_strategy(df_msl, MSLTrendStrategyConfig())
        st_msl = MSLTrend.run(df["high"], df["low"], df["close"]).state.to_numpy()
        expected_msl_le = np.zeros(len(df), dtype=bool)
        expected_msl_le[1:] = (st_msl[1:] == 1.0) & (st_msl[:-1] != 1.0)
        np.testing.assert_array_equal(df_msl["long_entry"].to_numpy(), expected_msl_le)

        # When / Then (5): Pivot Retest
        df_pr = df.copy()
        run_pivot_retest_strategy(df_pr, PivotRetestStrategyConfig())
        vbt_pr = PivotRetest.run(df["high"], df["low"], df["close"])
        np.testing.assert_array_equal(df_pr["long_entry"].to_numpy(), vbt_pr.bullish_signal.to_numpy())
        np.testing.assert_array_equal(df_pr["long_exit"].to_numpy(), vbt_pr.bearish_signal.to_numpy())

        # When / Then (6): Adaptive Trend Classification
        df_atc = df.copy()
        run_adaptive_trend_classification_strategy(df_atc, AdaptiveTrendClassificationStrategyConfig())
        dir_atc = AdaptiveTrend.run(df["close"]).direction.to_numpy()
        dir_shift = np.roll(dir_atc, 1)
        dir_shift[0] = 0
        np.testing.assert_array_equal(df_atc["long_entry"].to_numpy(), (dir_atc == 1) & (dir_shift != 1))

        # When / Then (7): Lorentzian Classification
        le_l, se_l, lx_l, sx_l, _ = run_lorentzian_classification_strategy(
            df.copy(), LorentzianClassificationStrategyConfig()
        )
        vbt_lc = LorentzianClassification.run(df["high"], df["low"], df["close"])
        pd.testing.assert_series_equal(le_l, vbt_lc.start_long.astype(bool))
        pd.testing.assert_series_equal(se_l, vbt_lc.start_short.astype(bool))
        pd.testing.assert_series_equal(lx_l, vbt_lc.end_long.astype(bool))
        pd.testing.assert_series_equal(sx_l, vbt_lc.end_short.astype(bool))

    @pytest.mark.parametrize(
        "module_name,factory_attr",
        [
            ("backtest_engine.indicators.hmm_regime_filter", "HMMRegimeFilter"),
            ("backtest_engine.indicators.momentum_based_zigzag", "MomentumBasedZigZagIndicator"),
            ("backtest_engine.indicators.trend_type", "TrendType"),
            ("backtest_engine.indicators.msl_trend", "MSLTrend"),
            ("backtest_engine.indicators.pivot_retest", "PivotRetest"),
            ("backtest_engine.indicators.adaptive_trend_classification", "AdaptiveTrend"),
            ("backtest_engine.indicators.lorentzian_classification", "LorentzianClassification"),
        ],
    )
    def test_accessing_indicator_factory_without_vectorbt_raises_import_error(
        self, module_name: str, factory_attr: str
    ) -> None:
        # Given: Module indicateur déjà chargé mais sans VectorBT accessible
        code = (
            "import importlib, sys\n"
            "sys.modules['vectorbt'] = None\n"
            f"mod = importlib.import_module({module_name!r})\n"
            "try:\n"
            f"    getattr(mod, {factory_attr!r})\n"
            "except ImportError as exc:\n"
            "    assert 'vectorbt is required' in str(exc), str(exc)\n"
            "    try:\n"
            "        getattr(mod, 'UnknownAttr')\n"
            "    except AttributeError as aexc:\n"
            "        assert 'has no attribute' in str(aexc), str(aexc)\n"
            "        print('OK')\n"
        )

        # When: Accès à IndicatorFactory puis à un attribut inexistant sous vectorbt=None
        proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)

        # Then: ImportError explicite pour la factory et AttributeError pour attribut inconnu
        assert proc.stdout.strip() == "OK"

    def test_compatibility_safe_pkgutil_get_data_handles_none_and_mapbox_json(self) -> None:
        # Given: _orig_pkgutil_get_data renvoyant None (NULL) puis un JSON Mapbox
        with patch.object(compat_mod, "_orig_pkgutil_get_data", return_value=None):
            # When / Then: Retourne None sans AttributeError
            assert compat_mod._safe_pkgutil_get_data("pkg", "templates/x.json") is None

        raw_json = b'{"type":"scattermapbox","b":"densitymapbox","c":"choroplethmapbox"}'
        with patch.object(compat_mod, "_orig_pkgutil_get_data", return_value=raw_json):
            # When / Then: Trace types migrés vers maplibre
            patched = compat_mod._safe_pkgutil_get_data("pkg", "templates/plotly.json")
            assert patched == b'{"type":"scattermap","b":"densitymap","c":"choroplethmap"}'


class TestLiveDependenciesAndCycleGC:
    """Vérifie ``requirements-live.txt`` et la purge GC/caches post-évaluation."""

    def test_requirements_live_excludes_vectorbt_and_plotly_while_backtest_keeps_them(self) -> None:
        # Given: Les fichiers requirements-live.txt et requirements-backtest.txt
        repo_root = Path(__file__).resolve().parent.parent
        live_reqs = (repo_root / "requirements-live.txt").read_text(encoding="utf-8")
        backtest_reqs = (repo_root / "requirements-backtest.txt").read_text(encoding="utf-8")

        # When / Then: Séparation stricte live vs backtest
        assert "vectorbt" not in live_reqs
        assert "plotly" not in live_reqs
        assert "vectorbt" in backtest_reqs
        assert "plotly" in backtest_reqs

    def test_signal_executor_runs_feature_cache_clear_and_gc_only_when_evals_ran(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Given: Un executor avec 0 config (repos nocturne) puis 1 config active sur BTCUSDT
        monkeypatch.delenv(EVAL_WORKERS_ENV, raising=False)
        executor = SignalExecutor(is_market_open_func=lambda _: True)

        with patch("backtest_engine.live.connection.get_redis_client", return_value=None), patch(
            "backtest_engine.live.kill_switch.get_kill_switch_status",
            return_value=MagicMock(suspended=False),
        ):
            # When (1): Cycle vide (configs=[])
            with patch(
                "backtest_engine.strategy_registry.StrategyRegistry.clear_loaded_feature_caches"
            ) as mock_clear, patch("backtest_engine.live.paper_trading.signal_executor.gc.collect") as mock_gc:
                executor.evaluate_and_execute_strategies(_MiniConn([], []))

            # Then (1): Zéro purge ni gc.collect() sur cycle oisif
            mock_clear.assert_not_called()
            mock_gc.assert_not_called()

            # When (2): Cycle avec 1 stratégie évaluée
            base = datetime(2026, 12, 10, 0, 0, tzinfo=timezone.utc)
            candles = [
                ("BTCUSDT", base + timedelta(minutes=i), 100.0, 101.0, 99.0, 100.5)
                for i in range(1500)
            ]
            configs = [
                (1, "strat_a", "BTCUSDT", "15m", 0.5, Decimal("1000"), Decimal("1000"), Decimal("1000"), None, {}),
            ]

            def _run_strat(**kwargs: Any) -> _DummyRunResult:
                bars = pd.DataFrame(
                    {"long_entry": False, "long_exit": False},
                    index=kwargs["data"].index,
                )
                return _DummyRunResult(bars)

            strat_info = MagicMock()
            strat_info.overrides_from_mapping_function.return_value = {}
            strat_info.run_function = _run_strat

            with patch.object(StrategyRegistry, "get", return_value=strat_info), patch.object(
                StrategyRegistry, "clear_loaded_feature_caches", return_value=1
            ) as mock_clear_active, patch(
                "backtest_engine.live.paper_trading.signal_executor.gc.collect"
            ) as mock_gc_active:
                executor.evaluate_and_execute_strategies(_MiniConn(configs, candles))

            # Then (2): Purge des caches chargés et gc.collect() invoqués une fois
            mock_clear_active.assert_called_once()
            mock_gc_active.assert_called_once()
