"""Tests unitaires et limites pour le lot P0 d'optimisation mémoire Paper Trading.

Couvre :
- ``resolve_eval_workers`` (défaut séquentiel ``1``, override env, bornes ``0`` / ``-1`` / non-entier).
- ``_strategy_result_cache`` (stockage léger booléen sans ``BacktestRunResult``,
  remplacement sur place par barre, clé sans collision, éviction FIFO à ``_STRATEGY_CACHE_MAX_ENTRIES``).
- Exécution séquentielle vs ``ThreadPoolExecutor`` selon ``PAPER_TRADER_EVAL_WORKERS``.
- Partage multi-timeframe de ``_df_1m_cache``, libération mémoire et résilience aux erreurs
  (``run_result`` invalide, future en échec, erreur ``psycopg2.Error``).
- Invariants de configuration P0 dans ``Dockerfile`` et ``.env.template``.

Table de perspectives de test :

| Case ID | Input / Precondition | Perspective (Equivalence / Boundary) | Expected Result | Notes |
|---|---|---|---|---|
| TC-N-01 | `PAPER_TRADER_EVAL_WORKERS` absent / vide / espaces | Équivalence – défaut & Limite – empty | Retourne `1` | Défaut séquentiel 512 MiB |
| TC-N-02 | `PAPER_TRADER_EVAL_WORKERS="2"` ou `"4"` | Équivalence – nominale | Retourne l'entier configuré | Mode parallèle opt-in |
| TC-E-01 | `PAPER_TRADER_EVAL_WORKERS="0"` | Limite – `0` / Erreur | `ValueError` avec message explicite | Borne basse invalide |
| TC-E-02 | `PAPER_TRADER_EVAL_WORKERS="-1"` | Limite – `-1` / Erreur | `ValueError` avec message explicite | Valeur négative interdite |
| TC-E-03 | `PAPER_TRADER_EVAL_WORKERS="abc"` / `"1.5"` | Limite – format invalide / Erreur | `ValueError` avec message explicite | Fail-fast parse entier |
| TC-N-03 | Clés stratégie/params différents sur même actif/TF, `params=None` (`NULL`) | Équivalence – clé & Limite – `NULL` | Clés distinctes, asset minuscule, `None == {}` | Sans collision |
| TC-N-04 | Résultat complet + barre suivante `t+1` + hit config sœur | Équivalence – cache léger & GC | `(ts, (bool, bool))` seul gardé ; `run_result` GC ; hit saute `run_function` | `len == 1` après `t+1` |
| TC-B-01 | Insertion de `_STRATEGY_CACHE_MAX_ENTRIES + 1` clés | Limite – `max + 1` (`128 + 1`) | Taille plafonnée à `128`, plus ancienne évincée | Éviction FIFO |
| TC-N-05 | 2 configs actives avec défaut (`1`) vs `PAPER_TRADER_EVAL_WORKERS=2` | Équivalence – séquentiel vs parallèle | Défaut sans `ThreadPoolExecutor` ; env `2` avec `max_workers=2` | Zéro arène thread par défaut |
| TC-N-06 | Même actif `BTCUSDT` sur `15m` et `1h` | Équivalence – partage `_df_1m_cache` | Deux TF évalués malgré suppression de `candles_by_ticker` | Réutilisation `df_1m` |
| TC-E-04 | `run_result` sans `.bars` ou sans `last_closed_time` | Erreur – contrat retour invalide | Exception capturée dans `_parallel_results`, cache intact | Résilience extraction |
| TC-E-05 | `run_result=None` (`NULL`) ou `strat_err=RuntimeError` | Limite – `NULL` / Erreur worker | `(None, err)` enregistré, aucun cache écrit, pas de crash | Fail-safe cycle |
| TC-E-06 | `future.result()` lève `RuntimeError("pool broken")` ou `run_function` lève `ValueError` | Erreur – panne worker / pool | Config 1 en `'error'` (`ERROR`), config 2 reste `'active'` ; `_run_strategy_worker` retourne `(None, exc)` | Isolation par stratégie |
| TC-E-07 | `psycopg2.Error("connection lost")` sur `live_candles_1m` | Erreur – panne BDD | Erreur loggée, configs passent en `'waiting_data'`, cache vide | Cycle non bloqué |
"""

from concurrent.futures import Future
import gc
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from unittest.mock import MagicMock, patch
import weakref

import pandas as pd
import psycopg2
import pytest

from backtest_engine.live.paper_trading.signal_executor import (
    DEFAULT_EVAL_WORKERS,
    EVAL_WORKERS_ENV,
    SignalExecutor,
    _STRATEGY_CACHE_MAX_ENTRIES,
    resolve_eval_workers,
)


class _DummyRunResult:
    """Résultat minimal compatible avec ``weakref.ref`` pour vérifier le GC."""

    def __init__(self, bars: pd.DataFrame) -> None:
        self.bars = bars
        self.heavy_payload = bytearray(1024)


def _make_bars_df(timestamps: List[pd.Timestamp], long_entry: bool = False, long_exit: bool = False) -> pd.DataFrame:
    """Construit un DataFrame ``bars`` minimal avec colonnes de signaux."""
    index = pd.DatetimeIndex(timestamps)
    return pd.DataFrame(
        {
            "long_entry": [long_entry] * len(index),
            "long_exit": [long_exit] * len(index),
        },
        index=index,
    )


def _make_1m_candle_rows(ticker: str, count: int = 3200) -> List[Tuple[str, datetime, float, float, float, float]]:
    """Génère ``count`` bougies 1m UTC sur une fenêtre suffisante pour ``15m`` et ``1h``."""
    base = datetime(2026, 12, 10, 0, 0, tzinfo=timezone.utc)
    return [
        (ticker, base + timedelta(minutes=idx), 100.0, 101.0, 99.0, 100.5)
        for idx in range(count)
    ]


class _FakeCursor:
    """Curseur SQL en mémoire simulant le contrat psycopg2 pour ``evaluate_and_execute_strategies``."""

    def __init__(
        self,
        configs: List[tuple],
        candle_rows: List[tuple],
        candle_error: Optional[Exception] = None,
    ) -> None:
        self._configs = configs
        self._candle_rows = candle_rows
        self._candle_error = candle_error
        self._mode: Optional[str] = None
        self.executemany_calls: List[Tuple[str, List[tuple]]] = []

    def __enter__(self) -> "_FakeCursor":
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
            if self._candle_error is not None:
                raise self._candle_error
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
                ("bybit", Decimal("5000"), Decimal("5000")),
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
        self.executemany_calls.append((query, list(seq)))


class _FakeConn:
    """Connexion PostgreSQL factice collectant les mises à jour de statut et commits."""

    def __init__(
        self,
        configs: List[tuple],
        candle_rows: List[tuple],
        candle_error: Optional[Exception] = None,
    ) -> None:
        self._configs = configs
        self._candle_rows = candle_rows
        self._candle_error = candle_error
        self.cursors: List[_FakeCursor] = []
        self.commits: int = 0
        self.rollbacks: int = 0

    def cursor(self) -> _FakeCursor:
        cur = _FakeCursor(self._configs, self._candle_rows, candle_error=self._candle_error)
        self.cursors.append(cur)
        return cur

    def commit(self) -> None:
        self.commits += 1

    def rollback(self) -> None:
        self.rollbacks += 1

    def collected_status_updates(self) -> List[tuple]:
        updates: List[tuple] = []
        for cur in self.cursors:
            for query, seq in cur.executemany_calls:
                if "UPDATE paper_strategy_configs" in query:
                    updates.extend(seq)
        return updates

    def collected_eval_inserts(self) -> List[tuple]:
        inserts: List[tuple] = []
        for cur in self.cursors:
            for query, seq in cur.executemany_calls:
                if "INSERT INTO paper_evaluations" in query:
                    inserts.extend(seq)
        return inserts


class TestResolveEvalWorkers:
    """Tests de validation fail-fast de ``PAPER_TRADER_EVAL_WORKERS``."""

    @pytest.mark.parametrize("raw_val", [None, "", "   "])
    def test_default_and_blank_env_returns_one(
        self, monkeypatch: pytest.MonkeyPatch, raw_val: Optional[str]
    ) -> None:
        # Given: PAPER_TRADER_EVAL_WORKERS absent ou chaîne vide/espaces
        if raw_val is None:
            monkeypatch.delenv(EVAL_WORKERS_ENV, raising=False)
        else:
            monkeypatch.setenv(EVAL_WORKERS_ENV, raw_val)

        # When: Résolution du nombre de workers
        result = resolve_eval_workers()

        # Then: Valeur par défaut séquentielle (1) retournée
        assert result == DEFAULT_EVAL_WORKERS == 1

    @pytest.mark.parametrize("raw_val,expected", [("1", 1), ("2", 2), ("4", 4)])
    def test_valid_positive_integer_env_returns_count(
        self, monkeypatch: pytest.MonkeyPatch, raw_val: str, expected: int
    ) -> None:
        # Given: Variable d'environnement entière positive valide
        monkeypatch.setenv(EVAL_WORKERS_ENV, raw_val)

        # When: Résolution du nombre de workers
        result = resolve_eval_workers()

        # Then: Entier configuré retourné à l'identique
        assert result == expected

    @pytest.mark.parametrize("raw_val", ["0", "-1"])
    def test_boundary_zero_and_negative_raise_value_error(
        self, monkeypatch: pytest.MonkeyPatch, raw_val: str
    ) -> None:
        # Given: Borne invalide 0 ou négative -1
        monkeypatch.setenv(EVAL_WORKERS_ENV, raw_val)

        # When / Then: ValueError explicite levée avec type et message exacts
        with pytest.raises(ValueError) as exc_info:
            resolve_eval_workers()
        assert str(exc_info.value) == f"{EVAL_WORKERS_ENV} must be >= 1, got {int(raw_val)}"

    @pytest.mark.parametrize("raw_val", ["abc", "1.5"])
    def test_non_integer_env_raises_value_error(
        self, monkeypatch: pytest.MonkeyPatch, raw_val: str
    ) -> None:
        # Given: Valeur non entière fournie via l'environnement
        monkeypatch.setenv(EVAL_WORKERS_ENV, raw_val)

        # When / Then: ValueError explicite levée avant exécution
        with pytest.raises(ValueError) as exc_info:
            resolve_eval_workers()
        assert str(exc_info.value) == f"{EVAL_WORKERS_ENV} must be an integer, got {raw_val!r}"


class TestStrategyResultCache:
    """Tests unitaires et limites du cache booléen léger ``_strategy_result_cache``."""

    def test_cache_key_isolates_strategies_params_and_normalizes_asset_case(self) -> None:
        # Given: Stratégies/paramètres différents et variantes None/{} et casse ticker
        # When: Construction des clés canoniques
        key_none = SignalExecutor._build_strategy_cache_key("strat_a", "BTCUSDT", "15m", None)
        key_empty = SignalExecutor._build_strategy_cache_key("strat_a", "btcusdt", "15m", {})
        key_other_strat = SignalExecutor._build_strategy_cache_key("strat_b", "btcusdt", "15m", {})
        key_other_params = SignalExecutor._build_strategy_cache_key("strat_a", "btcusdt", "15m", {"len": 20})

        # Then: Normalisation minuscule et absence de collision
        assert key_none == key_empty
        assert key_none[1] == "btcusdt"
        assert len({key_none, key_other_strat, key_other_params}) == 3

    def test_record_outcome_stores_booleans_replaces_inplace_and_releases_run_result(self) -> None:
        # Given: Un executor et deux résultats complets pour barre t0 puis barre t1
        executor = SignalExecutor(is_market_open_func=lambda _: True)
        cache_key = executor._build_strategy_cache_key("strat_a", "BTCUSDT", "15m", {"k": 1})
        ts0 = pd.Timestamp("2026-12-12T10:00:00Z")
        ts1 = pd.Timestamp("2026-12-12T10:15:00Z")

        run_result_0 = _DummyRunResult(_make_bars_df([ts0], long_entry=True, long_exit=False))
        weak_0 = weakref.ref(run_result_0)
        parallel_results: Dict[int, Tuple[Optional[Tuple[bool, bool]], Optional[Exception]]] = {}

        # When: Enregistrement de t0 puis suppression de la référence locale et enregistrement de t1
        executor._record_strategy_outcome(1, cache_key, ts0, run_result_0, None, parallel_results)
        del run_result_0
        gc.collect()

        # Then: run_result_0 n'est pas retenu en RAM et le cache ne contient que des booléens
        assert weak_0() is None
        assert parallel_results[1] == ((True, False), None)
        assert executor._strategy_result_cache[cache_key] == (ts0, (True, False))

        run_result_1 = _DummyRunResult(_make_bars_df([ts1], long_entry=False, long_exit=True))
        executor._record_strategy_outcome(1, cache_key, ts1, run_result_1, None, parallel_results)

        assert len(executor._strategy_result_cache) == 1
        assert executor._strategy_result_cache[cache_key] == (ts1, (False, True))

    def test_record_outcome_evicts_oldest_when_exceeding_max_entries(self) -> None:
        # Given: Un executor prêt à recevoir _STRATEGY_CACHE_MAX_ENTRIES + 1 clés distinctes
        executor = SignalExecutor(is_market_open_func=lambda _: True)
        ts = pd.Timestamp("2026-12-12T10:00:00Z")
        parallel_results: Dict[int, Tuple[Optional[Tuple[bool, bool]], Optional[Exception]]] = {}
        keys = [
            executor._build_strategy_cache_key("strat_a", f"ASSET{idx}", "15m", {})
            for idx in range(_STRATEGY_CACHE_MAX_ENTRIES + 1)
        ]

        # When: Insertion de 129 résultats valides
        for idx, key in enumerate(keys):
            res = _DummyRunResult(_make_bars_df([ts], long_entry=False, long_exit=False))
            executor._record_strategy_outcome(idx, key, ts, res, None, parallel_results)

        # Then: Capacité bornée à _STRATEGY_CACHE_MAX_ENTRIES avec éviction FIFO du plus ancien
        assert len(executor._strategy_result_cache) == _STRATEGY_CACHE_MAX_ENTRIES
        assert keys[0] not in executor._strategy_result_cache
        assert keys[-1] in executor._strategy_result_cache

    def test_run_strategy_worker_captures_strategy_exception(self) -> None:
        # Given: Une fonction run_function qui lève ValueError("bad series")
        strat_info = MagicMock()
        strat_info.run_function.side_effect = ValueError("bad series")
        df_dummy = pd.DataFrame({"close": [100.0]})

        # When: Appel direct du worker thread-safe
        res, err = SignalExecutor._run_strategy_worker(strat_info, df_dummy, {}, "BTCUSDT", 1000.0, "15m")

        # Then: Exception capturée et retournée sans propagation
        assert res is None
        assert isinstance(err, ValueError)
        assert str(err) == "bad series"

    def test_extract_bar_signals_raises_on_invalid_contract(self) -> None:
        # Given: Un résultat sans attribut .bars ou sans timestamp attendu
        ts = pd.Timestamp("2026-12-12T10:00:00Z")
        missing_bars_obj = object()
        missing_ts_obj = _DummyRunResult(_make_bars_df([pd.Timestamp("2026-12-12T09:45:00Z")]))

        # When / Then: AttributeError puis KeyError levées explicitement
        with pytest.raises(AttributeError):
            SignalExecutor._extract_bar_signals(missing_bars_obj, ts)

        with pytest.raises(KeyError):
            SignalExecutor._extract_bar_signals(missing_ts_obj, ts)

    def test_record_outcome_error_or_null_run_result_does_not_cache(self) -> None:
        # Given: Trois cas d'échec (run_result=None, worker en erreur, extraction .bars invalide)
        executor = SignalExecutor(is_market_open_func=lambda _: True)
        ts = pd.Timestamp("2026-12-12T10:00:00Z")
        key = executor._build_strategy_cache_key("strat_a", "BTCUSDT", "15m", {})
        parallel_results: Dict[int, Tuple[Optional[Tuple[bool, bool]], Optional[Exception]]] = {}
        worker_err = RuntimeError("worker failure")

        # When: Enregistrement des trois résultats invalides
        executor._record_strategy_outcome(1, key, ts, None, None, parallel_results)
        executor._record_strategy_outcome(2, key, ts, None, worker_err, parallel_results)
        executor._record_strategy_outcome(3, key, ts, object(), None, parallel_results)

        # Then: Aucun résultat mis en cache et erreurs propagées dans parallel_results
        assert executor._strategy_result_cache == {}
        assert parallel_results[1] == (None, None)
        assert parallel_results[2] == (None, worker_err)
        assert parallel_results[3][0] is None
        assert isinstance(parallel_results[3][1], AttributeError)


class TestEvalCycleMemoryAndExecution:
    """Tests d'intégration du cycle ``evaluate_and_execute_strategies`` (séquentiel, cache, erreurs)."""

    @staticmethod
    def _mock_strategy(run_func: Any) -> MagicMock:
        strat_info = MagicMock()
        strat_info.overrides_from_mapping_function.return_value = {}
        strat_info.run_function = run_func
        return strat_info

    @staticmethod
    def _run_ok(
        data: pd.DataFrame,
        symbol: str,
        overrides: Any,
        initial_capital: float,
        timeframe_minutes: str,
        compute_full_metrics: bool = False,
    ) -> _DummyRunResult:
        return _DummyRunResult(_make_bars_df(list(data.index), long_entry=False, long_exit=False))

    def test_sequential_execution_default_skips_thread_pool_and_parallel_uses_env(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Given: Deux configurations actives sur BTCUSDT et aucune variable env (défaut = 1)
        monkeypatch.delenv(EVAL_WORKERS_ENV, raising=False)
        configs = [
            (1, "strat_a", "BTCUSDT", "15m", 0.5, Decimal("1000"), Decimal("1000"), Decimal("1000"), None, {}),
            (2, "strat_b", "BTCUSDT", "15m", 0.5, Decimal("1000"), Decimal("1000"), Decimal("1000"), None, {"p": 2}),
        ]
        candle_rows = _make_1m_candle_rows("BTCUSDT", count=1500)
        run_calls: List[str] = []

        def _counting_run(**kwargs: Any) -> _DummyRunResult:
            run_calls.append(str(kwargs["timeframe_minutes"]))
            return self._run_ok(**kwargs)

        strat_info = self._mock_strategy(_counting_run)

        with patch("backtest_engine.live.connection.get_redis_client", return_value=None), patch(
            "backtest_engine.live.kill_switch.get_kill_switch_status",
            return_value=MagicMock(suspended=False),
        ), patch("backtest_engine.strategy_registry.StrategyRegistry.get", return_value=strat_info):
            # When (1): Cycle exécuté avec défaut séquentiel (1)
            conn_seq = _FakeConn(configs, candle_rows)
            executor_seq = SignalExecutor(is_market_open_func=lambda _: True)
            with patch(
                "backtest_engine.live.paper_trading.signal_executor.ThreadPoolExecutor",
                side_effect=AssertionError("ThreadPoolExecutor must not be invoked when workers=1"),
            ):
                executor_seq.evaluate_and_execute_strategies(conn_seq)

            # Then (1): Les deux stratégies s'exécutent séquentiellement sans pool de threads
            assert len(run_calls) == 2
            assert sorted(u[3] for u in conn_seq.collected_status_updates() if u[0] == "active") == [1, 2]

            # When (2): PAPER_TRADER_EVAL_WORKERS=2 activé explicitement
            run_calls.clear()
            monkeypatch.setenv(EVAL_WORKERS_ENV, "2")
            conn_par = _FakeConn(configs, candle_rows)
            executor_par = SignalExecutor(is_market_open_func=lambda _: True)
            from concurrent.futures import ThreadPoolExecutor as RealThreadPoolExecutor

            pool_max_workers: List[int] = []

            def _spy_pool(*args: Any, **kwargs: Any) -> RealThreadPoolExecutor:
                max_w = kwargs.get("max_workers") if "max_workers" in kwargs else args[0]
                pool_max_workers.append(max_w)
                return RealThreadPoolExecutor(max_workers=max_w)

            with patch(
                "backtest_engine.live.paper_trading.signal_executor.ThreadPoolExecutor",
                side_effect=_spy_pool,
            ):
                executor_par.evaluate_and_execute_strategies(conn_par)

            # Then (2): ThreadPoolExecutor invoqué avec max_workers=2
            assert pool_max_workers == [2]
            assert len(run_calls) == 2

    def test_cache_hit_skips_run_function_and_multi_tf_reuses_df_1m(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Given: Deux configs sur BTCUSDT en 15m et 1h (partageant _df_1m_cache après pop),
        # puis une 3e config sœur partageant (strat_a, BTCUSDT, 15m, params) pour valider le cache hit
        monkeypatch.delenv(EVAL_WORKERS_ENV, raising=False)
        configs_pass_1 = [
            (1, "strat_a", "BTCUSDT", "15m", 0.5, Decimal("1000"), Decimal("1000"), Decimal("1000"), None, {}),
            (2, "strat_b", "BTCUSDT", "1h", 0.5, Decimal("1000"), Decimal("1000"), Decimal("1000"), None, {}),
        ]
        configs_pass_2 = [
            (1, "strat_a", "BTCUSDT", "15m", 0.5, Decimal("1000"), Decimal("1000"), Decimal("1000"), None, {}),
            (3, "strat_a", "BTCUSDT", "15m", 0.5, Decimal("1000"), Decimal("1000"), Decimal("1000"), None, {}),
        ]
        candle_rows = _make_1m_candle_rows("BTCUSDT", count=3200)
        run_calls: List[str] = []

        def _tracking_run(**kwargs: Any) -> _DummyRunResult:
            run_calls.append(str(kwargs["timeframe_minutes"]))
            return self._run_ok(**kwargs)

        strat_info = self._mock_strategy(_tracking_run)
        executor = SignalExecutor(is_market_open_func=lambda _: True)

        with patch("backtest_engine.live.connection.get_redis_client", return_value=None), patch(
            "backtest_engine.live.kill_switch.get_kill_switch_status",
            return_value=MagicMock(suspended=False),
        ), patch("backtest_engine.strategy_registry.StrategyRegistry.get", return_value=strat_info):
            # When: Cycle 1 (15m + 1h sur même actif) puis Cycle 2 (config sœur 3 en 15m)
            conn1 = _FakeConn(configs_pass_1, candle_rows)
            executor.evaluate_and_execute_strategies(conn1)

            assert run_calls == ["15m", "1h"]
            assert sorted(u[3] for u in conn1.collected_status_updates() if u[0] == "active") == [1, 2]
            # Vérifier que details JSON reste léger sans dictionnaire indicateurs complet
            inserts = conn1.collected_eval_inserts()
            assert any(json.loads(row[8]) == {"indicator_values": {}} for row in inserts if row[8])

            run_calls.clear()
            conn2 = _FakeConn(configs_pass_2, candle_rows)
            executor.evaluate_and_execute_strategies(conn2)

        # Then: Config 1 ignorée (_last_eval_timestamps), Config 3 servie depuis _strategy_result_cache sans run_function
        assert run_calls == []
        assert conn2.collected_status_updates() == [("active", None, None, 3)]
        assert len(executor._strategy_result_cache) == 2

    def test_parallel_future_exception_is_isolated_and_logged_as_error(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Given: PAPER_TRADER_EVAL_WORKERS=2 avec une future en exception et une future saine
        monkeypatch.setenv(EVAL_WORKERS_ENV, "2")
        configs = [
            (1, "strat_fail", "BTCUSDT", "15m", 0.5, Decimal("1000"), Decimal("1000"), Decimal("1000"), None, {}),
            (2, "strat_ok", "BTCUSDT", "15m", 0.5, Decimal("1000"), Decimal("1000"), Decimal("1000"), None, {"v": 2}),
        ]
        candle_rows = _make_1m_candle_rows("BTCUSDT", count=1500)
        strat_info = self._mock_strategy(self._run_ok)
        executor = SignalExecutor(is_market_open_func=lambda _: True)

        class _BrokenAndOkPool:
            def __init__(self, max_workers: int = 2) -> None:
                self.max_workers = max_workers

            def __enter__(self) -> "_BrokenAndOkPool":
                return self

            def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
                return None

            def submit(self, fn: Any, *args: Any, **kwargs: Any) -> Future:
                fut: Future = Future()
                strat_name_arg = args[0]
                if strat_name_arg is strat_info_fail:
                    fut.set_exception(RuntimeError("pool broken"))
                else:
                    fut.set_result(fn(*args, **kwargs))
                return fut

        strat_info_fail = self._mock_strategy(self._run_ok)

        def _get_strat(name: str) -> MagicMock:
            return strat_info_fail if name == "strat_fail" else strat_info

        conn = _FakeConn(configs, candle_rows)

        # When: Évaluation avec pool levant RuntimeError sur la 1re future
        with patch("backtest_engine.live.connection.get_redis_client", return_value=None), patch(
            "backtest_engine.live.kill_switch.get_kill_switch_status",
            return_value=MagicMock(suspended=False),
        ), patch("backtest_engine.strategy_registry.StrategyRegistry.get", side_effect=_get_strat), patch(
            "backtest_engine.live.paper_trading.signal_executor.ThreadPoolExecutor",
            side_effect=_BrokenAndOkPool,
        ):
            executor.evaluate_and_execute_strategies(conn)

        # Then: Config 1 marquée en erreur + évaluation ERROR, Config 2 reste active
        updates = {u[3]: u for u in conn.collected_status_updates()}
        assert updates[1] == ("error", None, "pool broken", 1)
        assert updates[2] == ("active", None, None, 2)
        error_evals = [row for row in conn.collected_eval_inserts() if row[6] == "ERROR"]
        assert len(error_evals) == 1
        assert error_evals[0][7] == "pool broken"

    def test_candle_fetch_db_error_is_handled_without_crashing_cycle(
        self, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Given: Une base qui échoue avec psycopg2.Error lors du chargement des bougies 1m
        monkeypatch.delenv(EVAL_WORKERS_ENV, raising=False)
        configs = [
            (1, "strat_a", "BTCUSDT", "15m", 0.5, Decimal("1000"), Decimal("1000"), Decimal("1000"), None, {}),
        ]
        conn = _FakeConn(configs, candle_rows=[], candle_error=psycopg2.OperationalError("connection lost"))
        executor = SignalExecutor(is_market_open_func=lambda _: True)

        # When: Exécution du cycle d'évaluation malgré la panne SQL
        with patch("backtest_engine.live.connection.get_redis_client", return_value=None), patch(
            "backtest_engine.live.kill_switch.get_kill_switch_status",
            return_value=MagicMock(suspended=False),
        ), caplog.at_level("ERROR"):
            executor.evaluate_and_execute_strategies(conn)

        # Then: Exception loggée proprement, statut waiting_data posé, aucun crash ni cache corrompu
        assert "Database error batch fetching live_candles_1m" in caplog.text
        updates = conn.collected_status_updates()
        assert len(updates) == 1
        assert updates[0][0] == "waiting_data"
        assert executor._strategy_result_cache == {}


class TestP0ConfigInvariants:
    """Vérifie la présence des directives P0 dans ``Dockerfile`` et ``.env.template``."""

    def test_dockerfile_and_env_template_define_p0_memory_defaults(self) -> None:
        # Given: Les fichiers Dockerfile et .env.template du dépôt
        repo_root = Path(__file__).resolve().parent.parent
        dockerfile_text = (repo_root / "Dockerfile").read_text(encoding="utf-8")
        env_template_text = (repo_root / ".env.template").read_text(encoding="utf-8")

        # When / Then: Les variables P0 anti-fragmentation et séquentielle sont présentes
        assert "ENV MALLOC_ARENA_MAX=2" in dockerfile_text
        assert "ENV PAPER_TRADER_EVAL_WORKERS=1" in dockerfile_text
        assert "PAPER_TRADER_EVAL_WORKERS=1" in env_template_text
