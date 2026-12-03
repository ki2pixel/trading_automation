"""Tests de non-regression et de validation pour les optimisations nocturnes BDD / index.

Table de perspectives de test (Partitionnement d'equivalence / Valeurs limites) :

| Case ID | Input / Precondition | Perspective (Equivalence / Boundary) | Expected Result | Notes |
|---------|----------------------|---------------------------------------|-----------------|-------|
| TC-N-01 | `PeriodicGate(3600.0)` horloge `100 -> 3700` | Equivalence - nominale | `True` initialement, `False` < 3600s, `True` a `3700.0` | Delai exact |
| TC-N-02 | `PeriodicGate` multi-cles (`btcusdc` / `ethusdc`) et `reset` | Equivalence - isolation | `record(k1)` laisse `k2` actif ; `reset(k1)` re-arme `k1` seul | Cle par actif |
| TC-N-03 | `Trading212PriceIngestor._write_cache` x2 (< 3600s) | Equivalence - throttle | 1er appel execute `DELETE FROM live_candles_1m`, 2e le saute | Upsert batch conserve |
| TC-N-04 | `BybitPriceIngestor.poll_and_cache` x2 (< 3600s) | Equivalence - throttle | 1er appel execute `DELETE FROM live_candles_1m`, 2e le saute | Gate par symbole |
| TC-N-05 | `PaperTradingEngine` cycles rapides / eval x2 (< 3600s) | Equivalence - throttle | `purge_old_evaluations` appelee 1 seule fois, commits preserves | Constante 3600s |
| TC-N-06 | `SignalExecutor.evaluate_and_execute_strategies` ferme x2 puis ouvert puis ferme | Equivalence - logs & reset | 1 log `MARKET_CLOSED` en boucle fermee, reset a l'ouverture | Cooldown 1800s |
| TC-N-07 | `SignalExecutor.update_portfolio_nav` identique puis NAV modifie puis heartbeat >= 300s | Equivalence - ecritures NAV | 2e appel identique saute `UPDATE`, changement/heartbeat ecrit | Heartbeat 300s |
| TC-N-08 | `db_setup.init_db()` avec `v5_applied=False` | Equivalence - migration v5 | `DROP INDEX IF EXISTS idx_live_candles_1m_ticker_ts_desc` + `schema_version=5` | Sans CREATE INDEX redondant |
| TC-N-09 | `GET /api/candles` et `GET /api/performance/metrics` (cache miss) | Equivalence - predicat SQL | `WHERE ticker = LOWER($1)` (aucun `LOWER(ticker)`) | Scan index PK backward |
| TC-B-01 | `PeriodicGate(0)` avant et apres `record()` | Limite - 0 | `is_due()` retourne toujours `True` | Throttle desactive |
| TC-B-02 | `PeriodicGate(3600.0)` a `t + 3599.999` | Limite - juste sous seuil | `is_due()` retourne `False` | Evite purge prematuree |
| TC-B-03 | `PeriodicGate` avec cles `None` et `""` | Limite - NULL / vide | Cles `None` et `""` isolees sans collision | - |
| TC-B-04 | `BybitPriceIngestor.poll_and_cache` avec ticker vide `{}` | Limite - entree vide | Gate non enregistree (`is_due` reste `True`), 0 `DELETE` | Fail-safe |
| TC-E-01 | `PeriodicGate(-1.0)` | Erreur - valeur negative (-1) | Leve `ValueError` avec message explicite | Validation constructeur |
| TC-E-02 | `Trading212PriceIngestor._write_cache` avec echec `conn.commit()` | Erreur - rollback DB | Gate non marquee (`is_due()` reste `True`) pour reessai | Pas de perte de purge |
| TC-E-03 | `BybitPriceIngestor.poll_and_cache` avec echec `conn.commit()` | Erreur - rollback DB | Gate par symbole reste `True` pour reessai au prochain poll | Pas de perte de purge |
| TC-E-04 | `PaperTradingEngine._commit_with_periodic_eval_purge` sur `OperationalError` au commit | Erreur - panne DB | Propage `OperationalError` avec message et laisse la gate due | Reessai cycle suivant |
| TC-E-05 | `SignalExecutor._maybe_persist_nav_totals` sur `OperationalError` lors de `execute` | Erreur - panne DB | Propage `OperationalError` et ne corrompt pas `_last_nav_snapshot` | Snapshot intact |
| TC-E-06 | `db_setup.init_db()` avec `v5_applied=True` puis `DATABASE_URL=""` | Limite - idempotence & vide | Ignore `DROP INDEX` / `INSERT v5` si deja applique ; noop si URL vide | Secu demarrage |
"""

import inspect
from datetime import datetime, timezone
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch

import psycopg2
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backtest_engine.live.bybit.config import BybitConfig
from backtest_engine.live.bybit.ingestor import BybitPriceIngestor
from backtest_engine.live.ingestion.base import CANDLES_PURGE_INTERVAL_SECONDS
from backtest_engine.live.paper_trading import db_setup
from backtest_engine.live.paper_trading.api import router as paper_api_router
from backtest_engine.live.paper_trading.engine import (
    EVAL_PURGE_INTERVAL_SECONDS,
    PaperTradingEngine,
)
from backtest_engine.live.paper_trading.signal_executor import SignalExecutor
from backtest_engine.live.trading212.ingestor import Trading212PriceIngestor
from backtest_engine.live.utils import PeriodicGate


# =====================================================================
# 1. PeriodicGate (TC-N-01, TC-N-02, TC-B-01..B-03, TC-E-01)
# =====================================================================


def test_periodic_gate_nominal_interval_keys_and_reset():
    # Given: Une gate horaire avec une horloge monotone controlee
    now = [100.0]
    gate = PeriodicGate(3600.0, clock=lambda: now[0])

    # When: Premier controle, enregistrement, attente inferieure puis egale au delai
    due_initial = gate.is_due("btcusdc")
    gate.record("btcusdc")
    due_other_key = gate.is_due("ethusdc")
    now[0] = 3700.0
    due_exact = gate.is_due("btcusdc")

    # Then: Chaque cle est isolee et l'echeance exacte est respectee
    assert due_initial is True
    assert due_other_key is True
    assert due_exact is True

    # When: Re-enregistrement suivi d'un reset explicite sur une seule cle
    gate.record("btcusdc")
    gate.record("ethusdc")
    assert gate.is_due("btcusdc") is False
    gate.reset("btcusdc")

    # Then: Seule la cle reinitialisee redevient due immediatement
    assert gate.is_due("btcusdc") is True
    assert gate.is_due("ethusdc") is False


def test_periodic_gate_boundary_zero_epsilon_and_none_empty_keys():
    # Given: Une gate a intervalle nul et une gate horaire pour tester les limites
    now = [500.0]
    zero_gate = PeriodicGate(0.0, clock=lambda: now[0])
    hourly_gate = PeriodicGate(3600.0, clock=lambda: now[0])

    # When: Enregistrement immediat sur delai nul et lecture juste avant 3600s sur cles None/""
    zero_gate.record()
    hourly_gate.record(None)
    now[0] = 500.0 + 3599.999

    # Then: Le delai nul reste toujours actif, le sous-seuil reste bloque, None et "" restent distincts
    assert zero_gate.is_due() is True
    assert hourly_gate.is_due(None) is False
    assert hourly_gate.is_due("") is True

    hourly_gate.record("")
    hourly_gate.reset(None)
    assert hourly_gate.is_due(None) is True
    assert hourly_gate.is_due("") is False


def test_periodic_gate_negative_interval_raises_value_error():
    # Given: Un intervalle strictement negatif
    invalid_interval = -1.0

    # When: Construction de PeriodicGate avec un intervalle invalide
    with pytest.raises(ValueError) as exc_info:
        PeriodicGate(invalid_interval)

    # Then: Le type ValueError et le message exact sont leves
    assert type(exc_info.value) is ValueError
    assert str(exc_info.value) == "interval_seconds must be >= 0, got -1.0"


# =====================================================================
# 2. Ingesteurs Trading 212 & Bybit (TC-N-03, TC-N-04, TC-B-04, TC-E-02, TC-E-03)
# =====================================================================


def _build_mock_sync_db_cm():
    mock_conn = MagicMock()
    mock_cursor = MagicMock()
    mock_conn.cursor.return_value.__enter__.return_value = mock_cursor
    mock_cm = MagicMock()
    mock_cm.__enter__.return_value = mock_conn
    return mock_cm, mock_conn, mock_cursor


def test_t212_write_cache_throttles_candles_delete_within_hour(tmp_path):
    # Given: Un ingesteur Trading 212 isole avec cache local temporaire et DB mockee
    mock_cm, mock_conn, mock_cur = _build_mock_sync_db_cm()
    with patch.object(Trading212PriceIngestor, "_init_db"):
        ingestor = Trading212PriceIngestor(
            client=MagicMock(),
            cache_path=str(tmp_path / "t212_prices.json"),
        )

    assert CANDLES_PURGE_INTERVAL_SECONDS == 3600.0

    with (
        patch("backtest_engine.live.trading212.ingestor.get_db_connection", return_value=mock_cm),
        patch("backtest_engine.live.trading212.ingestor.get_redis_client", return_value=None),
    ):
        # When: Deux appels consecutifs a _write_cache dans la meme heure
        ingestor._write_cache({"SAP": 201.5})
        ingestor._write_cache({"SAP": 202.0})

    # Then: DELETE live_candles_1m n'est execute qu'une seule fois tandis que les commits se produisent deux fois
    delete_calls = [
        call for call in mock_cur.execute.call_args_list
        if "DELETE FROM live_candles_1m" in call[0][0]
    ]
    assert len(delete_calls) == 1
    assert mock_conn.commit.call_count == 2


def test_t212_write_cache_commit_failure_does_not_mark_purge_gate(tmp_path):
    # Given: Un ingesteur Trading 212 dont le commit DB echoue au premier ecrit
    mock_cm, mock_conn, mock_cur = _build_mock_sync_db_cm()
    mock_conn.commit.side_effect = psycopg2.OperationalError("connection lost during commit")

    with patch.object(Trading212PriceIngestor, "_init_db"):
        ingestor = Trading212PriceIngestor(
            client=MagicMock(),
            cache_path=str(tmp_path / "t212_err.json"),
        )

    # When: _write_cache tente de purger mais le commit echoue
    with (
        patch("backtest_engine.live.trading212.ingestor.get_db_connection", return_value=mock_cm),
        patch("backtest_engine.live.trading212.ingestor.get_redis_client", return_value=None),
    ):
        ingestor._write_cache({"SAP": 201.5})

    # Then: La gate reste due afin que l'ecriture suivante retente la purge
    assert ingestor._should_purge_candles() is True
    assert any("DELETE FROM live_candles_1m" in c[0][0] for c in mock_cur.execute.call_args_list)


def test_bybit_poll_and_cache_throttles_per_symbol_and_handles_empty_or_commit_error(tmp_path):
    # Given: Un ingesteur Bybit sans acces reseau/DB reel
    with (
        patch("dotenv.load_dotenv"),
        patch.object(BybitConfig, "_load_dotenv", lambda self: None),
        patch.dict(
            "os.environ",
            {
                "BYBIT_ENV": "testnet",
                "BYBIT_PRICE_CACHE_PATH": str(tmp_path / "bybit_prices.json"),
            },
        ),
        patch.object(BybitPriceIngestor, "_init_db"),
    ):
        BybitConfig()
        mock_client = MagicMock()
        mock_client.get_ticker_price.return_value = {
            "result": {"list": [{"symbol": "BTCUSDC", "lastPrice": "95000.0"}]}
        }
        mock_client.get_klines.return_value = {
            "result": {"list": [["1700000000000", "94900", "95100", "94800", "95000", "10"]]}
        }
        ingestor = BybitPriceIngestor(client=mock_client, symbols=["BTCUSDC"], cache_path=str(tmp_path / "bybit.json"))

    mock_cm, mock_conn, mock_cur = _build_mock_sync_db_cm()

    with (
        patch("backtest_engine.live.bybit.ingestor.get_db_connection", return_value=mock_cm),
        patch("backtest_engine.live.bybit.ingestor.get_redis_client", return_value=None),
    ):
        # When (TC-N-04): Deux polls consecutifs pour BTCUSDC dans la meme heure
        ingestor.poll_and_cache()
        ingestor.poll_and_cache()

    # Then: Un seul DELETE live_candles_1m est execute pour btcusdc
    delete_calls = [
        call for call in mock_cur.execute.call_args_list
        if "DELETE FROM live_candles_1m" in call[0][0]
    ]
    assert len(delete_calls) == 1
    assert mock_conn.commit.call_count == 2

    # Given (TC-B-04): Nouvelle gate + reponse ticker vide
    ingestor._get_candles_purge_gate().reset("btcusdc")
    mock_cur.execute.reset_mock()
    mock_client.get_ticker_price.return_value = {"result": {"list": []}}
    mock_client.get_klines.return_value = {"result": {"list": []}}

    with (
        patch("backtest_engine.live.bybit.ingestor.get_db_connection", return_value=mock_cm),
        patch("backtest_engine.live.bybit.ingestor.get_redis_client", return_value=None),
    ):
        result = ingestor.poll_and_cache()

    # Then: Aucun DELETE et la gate reste non enregistree
    assert result == {}
    assert ingestor._should_purge_candles("btcusdc") is True

    # Given (TC-E-03): Ticker valide mais commit DB en erreur
    mock_client.get_ticker_price.return_value = {
        "result": {"list": [{"symbol": "BTCUSDC", "lastPrice": "95100.0"}]}
    }
    mock_client.get_klines.return_value = {
        "result": {"list": [["1700000060000", "95000", "95200", "94950", "95100", "12"]]}
    }
    mock_conn.commit.side_effect = psycopg2.OperationalError("bybit commit failed")

    with (
        patch("backtest_engine.live.bybit.ingestor.get_db_connection", return_value=mock_cm),
        patch("backtest_engine.live.bybit.ingestor.get_redis_client", return_value=None),
    ):
        ingestor.poll_and_cache()

    # Then: La gate par symbole reste due apres echec de commit
    assert ingestor._should_purge_candles("btcusdc") is True


# =====================================================================
# 3. PaperTradingEngine eval purge throttling (TC-N-05, TC-E-04)
# =====================================================================


def test_engine_throttles_eval_purge_across_fast_and_full_cycles_and_retries_on_error():
    # Given: Un moteur PaperTradingEngine sans appel API externe
    with (
        patch.object(PaperTradingEngine, "_warmup_clients"),
        patch.object(PaperTradingEngine, "_load_market_hours", return_value={}),
    ):
        engine = PaperTradingEngine(db_url=None)
        assert EVAL_PURGE_INTERVAL_SECONDS == 3600.0
        engine.executor = MagicMock()

        mock_cm, mock_conn, _ = _build_mock_sync_db_cm()

        with (
            patch("backtest_engine.live.connection.get_db_connection", return_value=mock_cm),
            patch("backtest_engine.live.paper_trading.engine.purge_old_evaluations") as mock_purge,
        ):
            # When (TC-N-05): Cycle rapide suivi immediatement d'un cycle complet
            engine._run_fast_cycle()
            engine.run_cycle()

    # Then: purge_old_evaluations est appelee une seule fois, commit reste execute deux fois
    mock_purge.assert_called_once_with(mock_conn)
    assert mock_conn.commit.call_count == 2

    # Given (TC-E-04): Gate reinitialisee et panne DB lors du commit
    engine._eval_purge_gate.reset()
    mock_conn.commit.side_effect = psycopg2.OperationalError("db write timeout")

    with patch("backtest_engine.live.paper_trading.engine.purge_old_evaluations") as mock_purge_err:
        # When: _commit_with_periodic_eval_purge rencontre une erreur de commit
        with pytest.raises(psycopg2.OperationalError) as exc_info:
            engine._commit_with_periodic_eval_purge(mock_conn)

    # Then: OperationalError propage avec message et la gate reste due pour reessai
    assert type(exc_info.value) is psycopg2.OperationalError
    assert "db write timeout" in str(exc_info.value)
    mock_purge_err.assert_called_once_with(mock_conn)
    assert engine._eval_purge_gate.is_due() is True


# =====================================================================
# 4. SignalExecutor MARKET_CLOSED logs & NAV writes (TC-N-06, TC-N-07, TC-E-05)
# =====================================================================


def test_signal_executor_throttles_market_closed_logs_and_resets_on_open():
    # Given: Un SignalExecutor dont le marche est d'abord ferme (x2), puis ouvert, puis de nouveau ferme
    is_open_state = [False]
    executor = SignalExecutor(is_market_open_func=lambda _asset: is_open_state[0])

    def _make_closed_conn():
        conn = MagicMock()
        cur = conn.cursor.return_value.__enter__.return_value
        cur.fetchall.side_effect = [
            [(
                42,
                "adaptive_volatility_trend",
                "SAP",
                "60m",
                Decimal("0.03"),
                Decimal("1000"),
                Decimal("300"),
                Decimal("300"),
                Decimal("400"),
                {"length": 45},
            )],
            [],  # paper_positions
            [],  # paper_portfolio_balance
        ]
        return conn

    with patch.object(executor, "log_evaluation") as mock_log:
        # When: Deux cycles consecutifs en marche ferme
        executor.evaluate_and_execute_strategies(_make_closed_conn())
        executor.evaluate_and_execute_strategies(_make_closed_conn())

        # Then: Un seul log MARKET_CLOSED emis pendant la periode fermee
        closed_calls_step1 = [
            c for c in mock_log.call_args_list if c.kwargs.get("status") == "MARKET_CLOSED"
        ]
        assert len(closed_calls_step1) == 1

        # When: Le marche s'ouvre puis se referme ensuite
        is_open_state[0] = True
        open_conn = MagicMock()
        open_cur = open_conn.cursor.return_value.__enter__.return_value
        open_cur.fetchall.side_effect = [
            [(
                42,
                "adaptive_volatility_trend",
                "SAP",
                "60m",
                Decimal("0.03"),
                Decimal("1000"),
                Decimal("300"),
                Decimal("300"),
                Decimal("400"),
                {"length": 45},
            )],
            [],
            [],
            [],  # live_candles_1m vide -> statut WAITING_DATA mais reset la gate fermee
        ]
        executor.evaluate_and_execute_strategies(open_conn)

        is_open_state[0] = False
        executor.evaluate_and_execute_strategies(_make_closed_conn())

        # Then: L'ouverture a reinitialise le verrou et la nouvelle fermeture logue immediatement
        closed_calls_final = [
            c for c in mock_log.call_args_list if c.kwargs.get("status") == "MARKET_CLOSED"
        ]
        assert len(closed_calls_final) == 2


@patch("backtest_engine.live.connection.get_redis_client", return_value=None)
@patch("backtest_engine.live.utils.get_eurusd_rate", return_value=Decimal("1.10"))
def test_signal_executor_skips_redundant_nav_writes_until_change_or_heartbeat(
    _mock_rate, _mock_redis
):
    # Given: Un SignalExecutor sans positions ouvertes et soldes identiques (marche ferme / idle)
    fake_now = [1000.0]
    executor = SignalExecutor()
    executor._nav_heartbeat_gate = PeriodicGate(executor._NAV_HEARTBEAT_INTERVAL_SECONDS, clock=lambda: fake_now[0])
    executor._fetch_t212_summary = MagicMock(return_value=None)
    executor._fetch_bybit_summary = MagicMock(return_value=Decimal("0"))

    def _run_nav(t212_cash: str = "100000", bybit_cash: str = "100000"):
        conn = MagicMock()
        cur = conn.cursor.return_value.__enter__.return_value
        cur.fetchall.side_effect = [
            [("trading212", Decimal(t212_cash), Decimal("0")), ("bybit", Decimal(bybit_cash), Decimal("0"))],
            [],  # aucune position ouverte
        ]
        executor.update_portfolio_nav(conn)
        nav_updates = [
            c for c in cur.execute.call_args_list
            if "UPDATE paper_portfolio_balance SET total_nav" in c[0][0]
        ]
        return nav_updates, conn

    # When (appel 1 puis appel 2 identique 30s plus tard)
    nav_updates_1, conn1 = _run_nav()
    fake_now[0] = 1030.0
    nav_updates_2, conn2 = _run_nav()

    # Then: Seul le 1er appel execute UPDATE paper_portfolio_balance SET total_nav
    assert len(nav_updates_1) == 2
    assert conn1.commit.call_count == 1
    assert len(nav_updates_2) == 0
    assert conn2.commit.call_count == 1

    # When (appel 3 a +300s exact -> heartbeat atteint malgre soldes inchanges)
    fake_now[0] = 1300.0
    nav_updates_3, conn3 = _run_nav()
    assert len(nav_updates_3) == 2
    assert conn3.commit.call_count == 1

    # When (appel 4 immediat avec changement de NAV)
    fake_now[0] = 1305.0
    nav_updates_4, conn4 = _run_nav(t212_cash="99500")
    assert len(nav_updates_4) == 2
    assert conn4.commit.call_count == 1


def test_signal_executor_nav_persist_error_preserves_previous_snapshot():
    # Given: Un snapshot precedent connu et une erreur DB lors de cur.execute
    executor = SignalExecutor()
    previous_snapshot = (Decimal("1000.00"), Decimal("500.00"))
    executor._last_nav_snapshot = previous_snapshot
    executor._nav_heartbeat_gate.record()

    mock_conn = MagicMock()
    mock_cur = MagicMock()
    mock_cur.execute.side_effect = psycopg2.OperationalError("nav update failed")

    # When: _maybe_persist_nav_totals echoue durant l'ecriture DB
    with pytest.raises(psycopg2.OperationalError) as exc_info:
        executor._maybe_persist_nav_totals(
            mock_cur,
            mock_conn,
            Decimal("1200.00"),
            Decimal("500.00"),
            force_write=False,
        )

    # Then: OperationalError propage et le snapshot precedent reste intact (rollback safe)
    assert type(exc_info.value) is psycopg2.OperationalError
    assert "nav update failed" in str(exc_info.value)
    assert executor._last_nav_snapshot == previous_snapshot
    mock_conn.commit.assert_not_called()


# =====================================================================
# 5. Schema v5 (db_setup.py) & Index-friendly Queries (api.py) (TC-N-08, TC-N-09, TC-E-06)
# =====================================================================


def test_db_setup_v5_drops_redundant_index_and_handles_idempotency_and_empty_url():
    # Given (TC-N-08): Schema v2..v4 deja en place et v5 non appliquee
    mock_cm, mock_conn, mock_cur = _build_mock_sync_db_cm()
    mock_cur.fetchone.side_effect = [
        (True,),   # v2_applied
        (True,),   # table_exists (paper_positions)
        (True,),   # timeframe_column_exists
        (True,),   # v3_applied
        (True,),   # v4_applied
        (False,),  # v5_applied -> declenche DROP INDEX v5
    ]

    with (
        patch.object(db_setup, "DATABASE_URL", "postgresql://user:pass@localhost:5432/db"),
        patch("backtest_engine.live.connection.get_sync_connection", return_value=mock_cm),
    ):
        # When: Execution d'init_db
        db_setup.init_db()

    executed_sql = [call[0][0] for call in mock_cur.execute.call_args_list]
    # Then: Aucun CREATE INDEX redondant, v5 drop l'index et enregistre schema_version 5
    assert not any("CREATE INDEX IF NOT EXISTS idx_live_candles_1m_ticker_ts_desc" in s for s in executed_sql)
    assert any("DROP INDEX IF EXISTS idx_live_candles_1m_ticker_ts_desc" in s for s in executed_sql)
    v5_inserts = [
        call for call in mock_cur.execute.call_args_list
        if "INSERT INTO schema_version" in call[0][0] and "VALUES (5," in call[0][0]
    ]
    assert len(v5_inserts) == 1
    assert mock_conn.commit.call_count == 1

    # Given (TC-E-06 partie 1): Schema v5 deja appliquee -> re-execution idempotente
    mock_cur.execute.reset_mock()
    mock_conn.commit.reset_mock()
    mock_cur.fetchone.side_effect = [
        (True,),  # v2
        (True,),  # table_exists
        (True,),  # timeframe_column_exists
        (True,),  # v3
        (True,),  # v4
        (True,),  # v5_applied = True
    ]

    with (
        patch.object(db_setup, "DATABASE_URL", "postgresql://user:pass@localhost:5432/db"),
        patch("backtest_engine.live.connection.get_sync_connection", return_value=mock_cm),
    ):
        db_setup.init_db()

    executed_sql_idempotent = [call[0][0] for call in mock_cur.execute.call_args_list]
    assert not any("DROP INDEX IF EXISTS idx_live_candles_1m_ticker_ts_desc" in s for s in executed_sql_idempotent)

    # Given (TC-E-06 partie 2): DATABASE_URL vide
    with (
        patch.object(db_setup, "DATABASE_URL", ""),
        patch("backtest_engine.live.connection.get_sync_connection") as mock_sync_conn,
    ):
        db_setup.init_db()

    # Then: Aucune connexion DB tentee et aucun CREATE INDEX redondant dans db_setup
    mock_sync_conn.assert_not_called()
    ddl_section = inspect.getsource(db_setup).split("schema_version WHERE version = 5")[0]
    assert "idx_live_candles_1m_ticker_ts_desc" not in ddl_section


@patch("backtest_engine.live.paper_trading.api._get_pool")
@patch("backtest_engine.live.connection.get_async_redis_client", return_value=None)
def test_api_candles_and_performance_metrics_use_sargable_ticker_predicate(_mock_redis, mock_get_pool):
    # Given: Un TestClient FastAPI sur le routeur live et un pool asyncpg mocke
    app = FastAPI()
    app.include_router(paper_api_router)
    client = TestClient(app)

    mock_conn = AsyncMock()
    mock_conn.fetchrow = AsyncMock(return_value={"initial_capital": 1000.0})
    mock_conn.fetch = AsyncMock(
        side_effect=[
            [{
                "timestamp_minute": datetime(2026, 12, 2, 12, 0, tzinfo=timezone.utc),
                "open": 100.0,
                "high": 101.0,
                "low": 99.0,
                "close": 100.5,
            }],
            [{
                "timestamp_minute": datetime(2026, 12, 2, 12, 0, tzinfo=timezone.utc),
                "open": 100.0,
                "high": 101.0,
                "low": 99.0,
                "close": 100.5,
            }],
            [],
        ]
    )
    mock_conn.__aenter__ = AsyncMock(return_value=mock_conn)
    mock_conn.__aexit__ = AsyncMock(return_value=False)

    mock_pool = AsyncMock()
    mock_pool.acquire = MagicMock(return_value=mock_conn)
    mock_get_pool.return_value = mock_pool

    # When: Requetes sur /api/candles et /api/performance/metrics sans cache Redis
    resp_candles = client.get("/api/candles?ticker=ZEAL.CO&limit=100")
    resp_metrics = client.get("/api/performance/metrics?ticker=ZEAL.CO")

    # Then: Les requetes SQL utilisent WHERE ticker = LOWER($1) et non LOWER(ticker)
    assert resp_candles.status_code == 200
    assert resp_metrics.status_code == 200
    assert mock_conn.fetch.call_count == 3

    candles_sql = mock_conn.fetch.call_args_list[0][0][0]
    metrics_sql = mock_conn.fetch.call_args_list[1][0][0]
    for query in (candles_sql, metrics_sql):
        assert "WHERE ticker = LOWER($1)" in query
        assert "LOWER(ticker)" not in query
