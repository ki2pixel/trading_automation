"""Tests unitaires, limites et d'intégration pour le lot P2 d'optimisation mémoire.

Couvre :
- Fenêtrage SQL par actif (``_build_candle_fetch_query`` : requête ``ANY`` vs ``unnest`` multi-fenêtres).
- Construction directe NumPy ``float64`` UTC (``_candles_to_1m_dataframe``) et normalisation Pandas ``'h'``
  (``_normalize_resample_rule``) sans ``FutureWarning``.
- Libération heap glibc (``trim_process_heap``) et directive ``MALLOC_MMAP_THRESHOLD_=131072`` dans ``Dockerfile``.
- Résilience aux entrées nulles, vides, corrompues ou erreurs C runtime.

Table de perspectives de test :

| Case ID | Input / Precondition | Perspective (Equivalence / Boundary) | Expected Result | Notes |
|---|---|---|---|---|
| TC-N-01 | `lookback_by_asset` à fenêtre unique (`{"aapl": 2000, "msft": 2000}`) | Équivalence – chemin uniforme | Requête `ticker = ANY(%s)` avec `(['aapl', 'msft'], 2000)` | Rétrocompatibilité exacte |
| TC-N-02 | `lookback_by_asset` multi-fenêtres (`{"aapl": 17280, "dpwdeeur": 21600}`) | Équivalence – multi-fenêtres | Requête unique `WITH asset_windows AS ... unnest(%s::text[], %s::int[])` | Anti-N+1, économie lignes |
| TC-N-03 | Cycle `SignalExecutor` sur action Nasdaq 45m + action Xetra 45m | Équivalence – intégration cycle | Envoie 1 requête `unnest` `[17280, 21600]` + `trim_process_heap()` après `gc.collect()` | Réduction SQL & RAM |
| TC-N-04 | Bougies `Decimal` naïves puis `timezone.utc` | Équivalence – conversion `float64` | DataFrame contigu `float64` index UTC nommé `timestamp_minute` | Zéro Block `object` |
| TC-N-05 | `"15m"`, `"1h"`, `"1H"`, `"1d"`, `"30min"` | Équivalence – normalisation offset | `"15min"`, `"1h"`, `"1h"`, `"1d"`, `"30min"` sans `FutureWarning` | Compatibilité Pandas 3 |
| TC-N-06 | `trim_process_heap()` (`malloc_trim` -> `1`/`0`) + `Dockerfile` | Équivalence – trim heap & env | Retourne `True`/`False` + `Dockerfile` contient `MALLOC_MMAP_THRESHOLD_=131072` | Restitution OS |
| TC-E-01 | `_build_candle_fetch_query({})` (`empty`) | Limite – dict vide / Erreur | Lève `ValueError` (`"lookback_by_asset must not be empty"`) | Garde défensive |
| TC-E-02 | `_candles_to_1m_dataframe([])` (`0` ligne / empty) | Limite – `0` ligne | Retourne DataFrame vide 4 colonnes `float64` + index UTC vide | Zéro crash shape |
| TC-E-03 | `_candles_to_1m_dataframe([(dt, "bad_price", 1, 1, 1)])` | Erreur – prix corrompu | Lève `ValueError` lors de conversion `float()` | Fail-closed |
| TC-E-04 | `_normalize_resample_rule` avec `""`, `"   "`, `None` (`NULL`) | Limite – empty / `NULL` / Erreur | Lève `ValueError` (`"timeframe must be a non-empty string, got ..."`) | Fail-fast |
| TC-E-05 | `trim_process_heap()` quand `find_library("c")` est `None` ou sans `malloc_trim` | Limite – `NULL` / non-glibc | Retourne `False` proprement sans exception | Portabilité Alpine/macOS |
| TC-E-06 | `trim_process_heap()` quand `CDLL` ou `malloc_trim(0)` lève `OSError` | Erreur – panne C runtime | Retourne `False` sans propager d'exception | Résilience système |
| TC-E-07 | Cycle `SignalExecutor` avec `configs=[]` (repos nocturne) | Limite – `0` tâche évaluée | Ni `gc.collect()` ni `trim_process_heap()` appelés | Zéro surcharge off-session |
"""

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, List, Optional, Tuple
from unittest.mock import MagicMock, patch
import warnings

import numpy as np
import pandas as pd
import pytest

import backtest_engine.live.utils as live_utils
from backtest_engine.live.paper_trading.signal_executor import EVAL_WORKERS_ENV, SignalExecutor


class _DummyRunResult:
    def __init__(self, bars: pd.DataFrame) -> None:
        self.bars = bars


class _P2RecordingCursor:
    """Curseur SQL factice capturant la requête exacte ``live_candles_1m`` et ses paramètres."""

    def __init__(self, configs: List[tuple], candle_rows: List[tuple]) -> None:
        self._configs = configs
        self._candle_rows = candle_rows
        self._mode: Optional[str] = None
        self.executed_queries: List[Tuple[str, Any]] = []

    def __enter__(self) -> "_P2RecordingCursor":
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        return None

    def execute(self, query: str, params: Any = None) -> None:
        self.executed_queries.append((query, params))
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
            return [
                ("trading212", Decimal("5000"), Decimal("5000")),
            ]
        if self._mode == "candles":
            return list(self._candle_rows)
        return []

    def fetchone(self) -> Optional[tuple]:
        if self._mode == "live_price":
            return (Decimal("100.5"), datetime.now(timezone.utc))
        return None

    def executemany(self, query: str, seq: List[tuple]) -> None:
        return None


class _P2RecordingConn:
    def __init__(self, configs: List[tuple], candle_rows: List[tuple]) -> None:
        self._configs = configs
        self._candle_rows = candle_rows
        self.cursors: List[_P2RecordingCursor] = []

    def cursor(self) -> _P2RecordingCursor:
        cur = _P2RecordingCursor(self._configs, self._candle_rows)
        self.cursors.append(cur)
        return cur

    def commit(self) -> None:
        return None

    def rollback(self) -> None:
        return None

    def candle_queries(self) -> List[Tuple[str, Any]]:
        out: List[Tuple[str, Any]] = []
        for cur in self.cursors:
            for query, params in cur.executed_queries:
                if "FROM live_candles_1m" in query:
                    out.append((query, params))
        return out


class TestPerAssetCandleLookback:
    """Tests du fenêtrage SQL par actif ``_build_candle_fetch_query``."""

    def test_single_distinct_window_uses_any_query_for_backward_compat(self) -> None:
        # Given: Deux actifs partageant la même fenêtre de 2000 minutes
        lookbacks = {"msft": 2000, "aapl": 2000}

        # When: Construction de la requête SQL
        query, params = SignalExecutor._build_candle_fetch_query(lookbacks)

        # Then: Chemin uniforme ticker = ANY(%s) avec paramètres triés
        assert "WHERE ticker = ANY(%s)" in query
        assert "unnest" not in query
        assert params == (["aapl", "msft"], 2000)

    def test_multiple_distinct_windows_uses_batched_unnest_query(self) -> None:
        # Given: Une action Nasdaq (17280 min) et une action Xetra (21600 min)
        lookbacks = {"dpwdeeur": 21600, "aapl": 17280}

        # When: Construction de la requête SQL
        query, params = SignalExecutor._build_candle_fetch_query(lookbacks)

        # Then: Requête groupée unique avec unnest(%s::text[], %s::int[])
        assert "WITH asset_windows AS" in query
        assert "unnest(%s::text[], %s::int[])" in query
        assert "WHERE c.timestamp_minute >= w.cutoff_ts" in query
        assert params == (["aapl", "dpwdeeur"], [17280, 21600])

    def test_empty_lookback_map_raises_value_error(self) -> None:
        # Given: Dictionnaire vide
        # When / Then: ValueError explicite avec message exact
        with pytest.raises(ValueError) as exc_info:
            SignalExecutor._build_candle_fetch_query({})
        assert str(exc_info.value) == "lookback_by_asset must not be empty"

    def test_eval_cycle_uses_per_asset_lookback_and_calls_heap_trim(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Given: Une action Nasdaq 45m (aapl -> 17280m) et une action Xetra 45m AVT (dpwdeeur -> 21600m)
        monkeypatch.delenv(EVAL_WORKERS_ENV, raising=False)
        avt_params = {
            "length": 45,
            "atr_len": 10,
            "atr_mult": 3.9,
            "use_rsi": True,
            "rsi_len": 10,
            "rsi_OB": 76.0,
            "rsi_OS": 40.0,
            "use_vol": False,
        }
        configs = [
            (1, "cybernetic_hilbert", "aapl", "45m", 0.5, Decimal("1000"), Decimal("1000"), Decimal("1000"), None, {"hilbert_smooth_period": 12}),
            (2, "adaptive_volatility_trend", "dpwdeeur", "45m", 0.5, Decimal("1000"), Decimal("1000"), Decimal("1000"), None, avt_params),
        ]
        base = datetime(2026, 12, 10, 9, 0, tzinfo=timezone.utc)
        candle_rows = [
            ("aapl", base + timedelta(minutes=i), Decimal("180.0"), Decimal("181.0"), Decimal("179.0"), Decimal("180.5"))
            for i in range(2600)
        ] + [
            ("dpwdeeur", base + timedelta(minutes=i), Decimal("40.0"), Decimal("41.0"), Decimal("39.0"), Decimal("40.5"))
            for i in range(4400)
        ]
        conn = _P2RecordingConn(configs, candle_rows)
        executor = SignalExecutor(
            market_hours={
                "aapl": {"exchange": "NASDAQ", "open": "09:30", "close": "16:00"},
                "dpwdeeur": {"exchange": "XETRA", "open": "09:00", "close": "17:30"},
            },
            is_market_open_func=lambda _: True,
        )

        def _fake_run(**kwargs: Any) -> _DummyRunResult:
            return _DummyRunResult(pd.DataFrame({"long_entry": False, "long_exit": False}, index=kwargs["data"].index))

        strat_info = MagicMock()
        strat_info.overrides_from_mapping_function.return_value = {}
        strat_info.run_function = _fake_run

        # When: Exécution du cycle d'évaluation complet
        with patch("backtest_engine.live.connection.get_redis_client", return_value=None), patch(
            "backtest_engine.live.kill_switch.get_kill_switch_status",
            return_value=MagicMock(suspended=False),
        ), patch("backtest_engine.strategy_registry.StrategyRegistry.get", return_value=strat_info), patch(
            "backtest_engine.live.paper_trading.signal_executor.gc.collect"
        ) as mock_gc, patch(
            "backtest_engine.live.paper_trading.signal_executor.trim_process_heap", return_value=True
        ) as mock_trim:
            executor.evaluate_and_execute_strategies(conn)

        # Then: Une seule requête unnest par actif [17280, 21600] et trim_process_heap appelé après gc.collect
        candle_queries = conn.candle_queries()
        assert len(candle_queries) == 1
        assert "unnest(%s::text[], %s::int[])" in candle_queries[0][0]
        assert candle_queries[0][1] == (["aapl", "dpwdeeur"], [17280, 21600])
        mock_gc.assert_called_once()
        mock_trim.assert_called_once()

    def test_idle_cycle_skips_gc_and_heap_trim(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # Given: Un cycle vide (aucune configuration active)
        monkeypatch.delenv(EVAL_WORKERS_ENV, raising=False)
        conn = _P2RecordingConn([], [])
        executor = SignalExecutor(is_market_open_func=lambda _: True)

        # When: Évaluation sans tâche active
        with patch("backtest_engine.live.connection.get_redis_client", return_value=None), patch(
            "backtest_engine.live.kill_switch.get_kill_switch_status",
            return_value=MagicMock(suspended=False),
        ), patch(
            "backtest_engine.live.paper_trading.signal_executor.gc.collect"
        ) as mock_gc, patch(
            "backtest_engine.live.paper_trading.signal_executor.trim_process_heap"
        ) as mock_trim:
            executor.evaluate_and_execute_strategies(conn)

        # Then: Ni requête bougies, ni gc.collect(), ni trim_process_heap()
        assert conn.candle_queries() == []
        mock_gc.assert_not_called()
        mock_trim.assert_not_called()


class TestLightweightDataFrameAndResample:
    """Tests de conversion ``float64`` directe et normalisation Pandas sans warning."""

    @pytest.mark.parametrize("tz_aware", [False, True])
    def test_candles_to_1m_dataframe_produces_contiguous_float64_utc(self, tz_aware: bool) -> None:
        # Given: Des tuples bougies avec prix Decimal et timestamps naïfs puis UTC
        tz = timezone.utc if tz_aware else None
        rows = [
            (datetime(2026, 12, 10, 9, idx, tzinfo=tz), Decimal("100.1"), Decimal("101.2"), Decimal("99.3"), Decimal("100.4"))
            for idx in range(5)
        ]

        # When: Conversion directe NumPy float64
        df_1m = SignalExecutor._candles_to_1m_dataframe(rows)

        # Then: DataFrame 4 colonnes float64, index UTC nommé timestamp_minute
        assert list(df_1m.columns) == ["open", "high", "low", "close"]
        assert all(df_1m[col].dtype == np.float64 for col in df_1m.columns)
        assert df_1m.index.name == "timestamp_minute"
        assert str(df_1m.index.tz) == "UTC"
        assert len(df_1m) == 5

    def test_candles_to_1m_dataframe_empty_boundary_returns_empty_typed_frame(self) -> None:
        # Given: Liste de bougies vide (0 ligne)
        # When: Conversion
        df_1m = SignalExecutor._candles_to_1m_dataframe([])

        # Then: DataFrame vide correctement typé float64 / UTC sans exception
        assert df_1m.empty
        assert list(df_1m.columns) == ["open", "high", "low", "close"]
        assert all(df_1m[col].dtype == np.float64 for col in df_1m.columns)
        assert str(df_1m.index.tz) == "UTC"

    def test_candles_to_1m_dataframe_invalid_price_raises_value_error(self) -> None:
        # Given: Une ligne contenant un prix non convertible en float
        bad_rows = [(datetime(2026, 12, 10, 9, 0, tzinfo=timezone.utc), "bad_price", 1.0, 1.0, 1.0)]

        # When / Then: ValueError explicite levée
        with pytest.raises(ValueError) as exc_info:
            SignalExecutor._candles_to_1m_dataframe(bad_rows)
        assert "could not convert string to float" in str(exc_info.value)

    @pytest.mark.parametrize(
        "raw_tf,expected",
        [("15m", "15min"), ("1h", "1h"), ("1H", "1h"), ("1d", "1d"), ("30min", "30min")],
    )
    def test_normalize_resample_rule_and_no_future_warning(self, raw_tf: str, expected: str) -> None:
        # Given: Des chaînes de timeframe variées y compris '1H'
        # When: Normalisation et exécution d'un resample réel sans warnings
        rule = SignalExecutor._normalize_resample_rule(raw_tf)
        idx = pd.date_range("2026-12-10 09:00", periods=120, freq="1min", tz="UTC")
        df_1m = pd.DataFrame(
            {"open": 100.0, "high": 101.0, "low": 99.0, "close": 100.5},
            index=idx,
            dtype=np.float64,
        )
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            df_agg = df_1m.resample(rule).agg({"open": "first", "high": "max", "low": "min", "close": "last"})

        # Then: Règle attendue, aucun FutureWarning émis et résultat valide
        assert rule == expected
        assert not [w for w in caught if issubclass(w.category, FutureWarning)]
        assert not df_agg.empty

    @pytest.mark.parametrize("bad_tf", ["", "   ", None])
    def test_normalize_resample_rule_rejects_empty_or_null(self, bad_tf: Any) -> None:
        # Given: Chaîne vide, espaces ou None (NULL)
        # When / Then: ValueError explicite avec message attendu
        with pytest.raises(ValueError) as exc_info:
            SignalExecutor._normalize_resample_rule(bad_tf)
        assert str(exc_info.value) == f"timeframe must be a non-empty string, got {bad_tf!r}"


class TestHeapTrimAndDockerConfig:
    """Tests unitaires et limites de ``trim_process_heap`` et des directives heap Docker."""

    def test_trim_process_heap_nominal_and_docker_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # Given: Un malloc_trim mocké renvoyant 1 puis 0, et le Dockerfile du dépôt
        monkeypatch.setattr(live_utils, "_malloc_trim_fn", lambda pad: 1)
        assert live_utils.trim_process_heap() is True

        monkeypatch.setattr(live_utils, "_malloc_trim_fn", lambda pad: 0)
        assert live_utils.trim_process_heap() is False

        repo_root = Path(__file__).resolve().parent.parent
        dockerfile_text = (repo_root / "Dockerfile").read_text(encoding="utf-8")
        assert "ENV MALLOC_MMAP_THRESHOLD_=131072" in dockerfile_text

    def test_trim_process_heap_unavailable_libc_or_symbol_returns_false(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Given: find_library retourne None (NULL), puis CDLL dépourvu de malloc_trim
        monkeypatch.setattr(live_utils, "_malloc_trim_fn", live_utils._MALLOC_TRIM_UNRESOLVED)
        with patch("backtest_engine.live.utils.ctypes.util.find_library", return_value=None):
            assert live_utils.trim_process_heap() is False

        monkeypatch.setattr(live_utils, "_malloc_trim_fn", live_utils._MALLOC_TRIM_UNRESOLVED)
        with patch("backtest_engine.live.utils.ctypes.util.find_library", return_value="libc.so.6"), patch(
            "backtest_engine.live.utils.ctypes.CDLL", return_value=object()
        ):
            assert live_utils.trim_process_heap() is False

    def test_trim_process_heap_os_error_fails_safe(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # Given: CDLL lève OSError puis la fonction résolue lève OSError
        monkeypatch.setattr(live_utils, "_malloc_trim_fn", live_utils._MALLOC_TRIM_UNRESOLVED)
        with patch("backtest_engine.live.utils.ctypes.util.find_library", return_value="libc.so.6"), patch(
            "backtest_engine.live.utils.ctypes.CDLL", side_effect=OSError("missing libc")
        ):
            assert live_utils.trim_process_heap() is False

        def _failing_trim(_pad: int) -> int:
            raise OSError("trim failed")

        monkeypatch.setattr(live_utils, "_malloc_trim_fn", _failing_trim)
        assert live_utils.trim_process_heap() is False
