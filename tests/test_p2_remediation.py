"""Tests de remédiation des constats P2 (audit paper trading 2026-01-01).

Table de perspectives (partitionnement d'équivalence / valeurs limites, charte §5.1) :

| Case ID | Input / Precondition | Perspective (Equivalence / Boundary) | Expected Result | Notes |
| :--- | :--- | :--- | :--- | :--- |
| TC-AUD11-N01 | buffer_pct=0.1, close veille=100 | Équivalence - Decimal exact | Cap=110.0 sans artefact float | AUD-11 |
| TC-AUD11-N02 | asset vide | Limite - clé vide | Aucune entrée de cache partagée | AUD-11 |
| TC-AUD11-N03 | index naïf, opened_at aware | Limite - fuseaux mixtes | Comptage sans TypeError | AUD-11 |
| TC-AUD11-E01 | buffer_pct NaN/Inf/négatif | Erreur - valeur invalide | ValueError | AUD-11 |
| TC-AUD14-N01 | Schéma v7 sans doublon | Équivalence - migration | DDL conditionnel, index uniques, version 7 | AUD-14 |
| TC-AUD14-E01 | NVO et nvo en positions | Erreur - collision casse | RuntimeError, rollback, aucune mise à jour | AUD-14 |
| TC-AUD14-N02 | Seed après migration | Équivalence - batch | executemany avec actifs minuscules | AUD-14 |
| TC-AUD15-N01 | Bougie valide + bougies invalides | Équivalence - OHLC | Seule la valide est insérée, DO NOTHING | AUD-15 |
| TC-AUD15-E01 | Erreur SQL batch | Erreur - transaction | rollback appelé, pas de commit | AUD-15 |
| TC-AUD15-E02 | Erreur commit | Erreur - commit | rollback appelé | AUD-15 |
| TC-AUD27-N01 | Exception dans le cycle | Erreur - flush final | Buffer flushé, exception propagée | AUD-27 |
| TC-AUD27-E01 | Échec flush | Erreur - BDD | Buffer conservé et borné | AUD-27 |
| TC-AUD27-N02 | Tâche de fond active | Équivalence - shutdown | Tâche annulée avant timeout | AUD-27 |
| TC-AUD27-E02 | Tâche ignorant l'annulation | Limite - timeout | Retour borné, tâche encore pending | AUD-27 |
| TC-AUD28-N01 | Login JSON avec username entier | Limite - type invalide | HTTP 400, pas de 500 | AUD-28 |
| TC-AUD28-E01 | Erreur config credentials | Erreur - secret | HTTP 500 générique sans message interne | AUD-28 |
| TC-AUD28-E02 | Jeton legacy sans jti | Erreur - format obsolète | Rejeté | AUD-28 |
| TC-AUD28-N02 | Username contenant ':' | Limite - parsing | Jeton valide et jti extrait | AUD-28 |
| TC-AUD28-E03 | Redis configuré indisponible | Erreur - fail-closed | SessionStoreUnavailable | AUD-28 |
| TC-AUD28-E04 | NaN/Inf/négatif/custom infini | Erreur - validation | ValidationError | AUD-28 |
| TC-AUD28-N03 | PUT partiel indicator_params | Équivalence - fusion | Clés existantes conservées | AUD-28 |
| TC-AUD28-N04 | Filtre asset minuscule | Équivalence - casse | Requête LOWER(asset)=LOWER($1) | AUD-28 |
| TC-AUD28-N05 | Heartbeat 60s d'ingestion | Limite - seuils | fresh=90s, stale=180s | AUD-28 |
| TC-AUD28-E05 | Plafond SSE atteint | Limite - capacité | Rejet 429 | AUD-28 |
| TC-AUD34-N01 | Rotation de jeton | Équivalence - révocation | Ancien jti révoqué, nouveau cookie accepté | AUD-34 |
| TC-AUD34-N02 | Deux rotations concurrentes | Concurrence - NX | Un seul gagnant | AUD-34 |
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import time
from decimal import Decimal
from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pandas as pd
import psycopg2
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from pydantic import ValidationError

from backtest_engine.live.paper_trading import db_setup, execution_guards, marketflow_warmup
from backtest_engine.live.paper_trading.api import (
    IndicatorParamsModel,
    ConfigUpdate,
    SessionStoreUnavailable,
    _heartbeat_thresholds,
    _is_session_revoked,
    _revoke_session,
    _sse_active_connections,
    _try_acquire_sse_slot,
    _release_sse_slot,
    create_session_token,
    get_hmac_secret,
    router as paper_router,
    stream_logs,
    verify_session_token,
    verify_session_token_with_jti,
)
from backtest_engine.live.paper_trading.marketflow_warmup import parse_and_insert
from backtest_engine.live.paper_trading.signal_executor import SignalExecutor
import backtest_engine.live.paper_trading.signal_executor as signal_executor_module
from backtest_engine.strategy_registry import StrategyRegistry
from run_paper_trader import CookieSessionAuthMiddleware, _stop_background_task


# ---------------------------------------------------------------------------
# AUD-11 — execution guards
# ---------------------------------------------------------------------------

def _guard_df(prev_close: float = 100.0) -> pd.DataFrame:
    idx = pd.date_range("2026-01-01 00:00", periods=2, freq="D", tz="UTC")
    return pd.DataFrame({"close": [prev_close, prev_close]}, index=idx)


def test_aud11_decimal_cap_exact_and_negative_static_fallback():
    df = _guard_df(100.0)
    now = pd.Timestamp("2026-01-03 12:00", tz="UTC").to_pydatetime()
    cap, mode = execution_guards.resolve_max_entry_price(
        df_1m=df,
        static_max=Decimal("150"),
        buffer_pct=0.1,
        now_utc=now,
        asset="TEST",
    )
    assert mode == "dynamic"
    assert cap == Decimal("110.0")


@pytest.mark.parametrize("bad_buffer", [float("nan"), float("inf"), -0.01])
def test_aud11_invalid_buffer_rejected(bad_buffer):
    with pytest.raises(ValueError):
        execution_guards.resolve_max_entry_price(
            df_1m=_guard_df(),
            static_max=Decimal("150"),
            buffer_pct=bad_buffer,
            now_utc=pd.Timestamp("2026-01-03 12:00", tz="UTC").to_pydatetime(),
        )


def test_aud11_empty_asset_not_cached():
    execution_guards._prev_close_cache.clear()
    now = pd.Timestamp("2026-01-03 12:00", tz="UTC").to_pydatetime()
    execution_guards.compute_previous_day_close(_guard_df(), now, asset="")
    assert all(key[0] != "" for key in execution_guards._prev_close_cache)


def test_aud11_mixed_timezone_count_bars_does_not_raise():
    idx = pd.date_range("2026-01-03 06:00", periods=8, freq="45min")  # naïf
    opened_at = pd.Timestamp("2026-01-03 07:30", tz="UTC").to_pydatetime()
    last_closed = idx[5]
    assert execution_guards.count_bars_since_entry(idx, opened_at, last_closed) == 3


# ---------------------------------------------------------------------------
# AUD-15 — MarketFlow warmup
# ---------------------------------------------------------------------------

def _warmup_conn():
    conn = MagicMock()
    cursor = conn.cursor.return_value.__enter__.return_value
    cursor.rowcount = 1
    return conn, cursor


def test_aud15_invalid_ohlc_skipped_and_never_overwrites_live():
    conn, cursor = _warmup_conn()
    candles = [
        {"timestamp": 1700000000, "open": "100", "high": "110", "low": "95", "close": "105"},
        {"timestamp": 1700000060, "open": "100", "high": "90", "low": "95", "close": "105"},
        {"timestamp": 1700000120, "open": "0", "high": "10", "low": "5", "close": "7"},
        {"timestamp": 1700000180, "open": "NaN", "high": "10", "low": "5", "close": "7"},
    ]
    with patch.object(marketflow_warmup, "get_t212_current_price", return_value=Decimal("105")):
        parse_and_insert("NVO", candles, conn)

    sql, rows = cursor.executemany.call_args[0]
    assert "ON CONFLICT (ticker, timestamp_minute)" in sql
    assert "DO NOTHING" in sql
    assert "DO UPDATE" not in sql
    assert len(rows) == 1
    assert rows[0][0] == "nvo"
    conn.commit.assert_called_once()


def test_aud15_insert_error_rolls_back_without_commit():
    conn, cursor = _warmup_conn()
    cursor.executemany.side_effect = psycopg2.OperationalError("insert failed")
    candles = [{"timestamp": 1700000000, "open": "100", "high": "110", "low": "95", "close": "105"}]
    with patch.object(marketflow_warmup, "get_t212_current_price", return_value=Decimal("105")):
        parse_and_insert("NVO", candles, conn)
    conn.rollback.assert_called_once()
    conn.commit.assert_not_called()


def test_aud15_commit_error_rolls_back():
    conn, cursor = _warmup_conn()
    conn.commit.side_effect = psycopg2.OperationalError("commit failed")
    candles = [{"timestamp": 1700000000, "open": "100", "high": "110", "low": "95", "close": "105"}]
    with patch.object(marketflow_warmup, "get_t212_current_price", return_value=Decimal("105")):
        parse_and_insert("NVO", candles, conn)
    conn.rollback.assert_called_once()


# ---------------------------------------------------------------------------
# AUD-14 — schema v7
# ---------------------------------------------------------------------------

def test_aud14_schema_v7_applies_once_and_creates_canonical_guards():
    conn = MagicMock()
    cur = MagicMock()
    cur.fetchall.side_effect = [[], []]
    db_setup._apply_schema_v7(cur, conn)

    conn.rollback.assert_not_called()
    executed = [call[0][0] for call in cur.execute.call_args_list]
    assert any("data_type <> 'timestamp with time zone'" in sql for sql in executed)
    assert any("CREATE UNIQUE INDEX IF NOT EXISTS uq_paper_positions_lower_asset_strategy_tf" in sql for sql in executed)
    assert any("CREATE UNIQUE INDEX IF NOT EXISTS uq_paper_strategy_configs_lower_asset_strategy_tf" in sql for sql in executed)
    assert any("SET asset = LOWER(asset)" in sql for sql in executed)
    version_calls = [
        call for call in cur.execute.call_args_list
        if "INSERT INTO schema_version" in call[0][0]
    ]
    assert version_calls and version_calls[0][0][1][0] == 7


def test_aud14_schema_v7_collision_aborts_without_updates():
    conn = MagicMock()
    cur = MagicMock()
    cur.fetchall.side_effect = [[("nvo", "strat", "1h", 2)], []]
    with pytest.raises(RuntimeError, match="asset duplicates"):
        db_setup._apply_schema_v7(cur, conn)
    conn.rollback.assert_called_once()
    executed = [call[0][0] for call in cur.execute.call_args_list]
    assert not any(sql.startswith("UPDATE ") for sql in executed)


def test_aud14_init_db_uses_env_and_batches_lowercase_seed():
    conn = MagicMock()
    cur = MagicMock()
    cm = MagicMock()
    cm.__enter__.return_value = conn
    cursor_cm = MagicMock()
    cursor_cm.__enter__.return_value = cur
    conn.cursor.return_value = cursor_cm
    cur.fetchone.side_effect = [
        (True,),  # v2
        (True,),  # table exists
        (True,),  # timeframe exists
        (True,),  # v3
        (True,),  # v4
        (True,),  # v5
        (True,),  # v7
    ]
    seed = [{
        "strategy": "test_strategy",
        "asset": "NVO",
        "timeframe": "1h",
        "kelly_weight": 0.1,
        "indicator_params": {},
    }]
    with (
        patch.dict(os.environ, {"DATABASE_URL": "postgresql://example/db"}),
        patch("backtest_engine.live.connection.get_sync_connection", return_value=cm),
        patch.object(db_setup, "SEED_CONFIGS", seed),
    ):
        db_setup.init_db()

    seed_calls = [
        call for call in cur.executemany.call_args_list
        if "INSERT INTO paper_strategy_configs" in call[0][0]
    ]
    assert len(seed_calls) == 1
    assert seed_calls[0][0][1][0][1] == "nvo"
    executed = [call[0][0] for call in cur.execute.call_args_list]
    assert any("connamespace = current_schema()::regnamespace" in sql for sql in executed)
    assert not any("CREATE UNIQUE INDEX IF NOT EXISTS uq_paper_positions" in sql for sql in executed)


# ---------------------------------------------------------------------------
# AUD-27 — buffer lifecycle and shutdown
# ---------------------------------------------------------------------------

def _buffered_executor():
    executor = SignalExecutor(is_market_open_func=lambda _asset: True)
    executor._eval_buffer.extend(
        [("s", "a", "1m", 1.0, "ENTRY", False, "WAITING_DATA", None, "{}")]
    )
    return executor


def test_aud27_exception_still_flushes_evaluations_and_propagates():
    executor = _buffered_executor()
    conn = MagicMock()
    with patch.object(executor, "_evaluate_and_execute_strategies_impl", side_effect=RuntimeError("cycle boom")):
        with pytest.raises(RuntimeError, match="cycle boom"):
            executor.evaluate_and_execute_strategies(conn)
    cur = conn.cursor.return_value.__enter__.return_value
    cur.executemany.assert_called_once()
    conn.rollback.assert_called()
    conn.commit.assert_called_once()
    assert executor._eval_buffer == []


def test_aud27_failed_flush_preserves_and_caps_buffer():
    executor = _buffered_executor()
    executor._eval_buffer.append(
        ("s", "a", "1m", 2.0, "ENTRY", False, "WAITING_DATA", None, "{}")
    )
    conn = MagicMock()
    cur = conn.cursor.return_value.__enter__.return_value
    cur.executemany.side_effect = psycopg2.OperationalError("db down")
    with patch.object(signal_executor_module, "EVAL_BUFFER_MAX_SIZE", 1):
        with patch.object(executor, "_evaluate_and_execute_strategies_impl", return_value=None):
            executor.evaluate_and_execute_strategies(conn)
    assert len(executor._eval_buffer) == 1


def test_aud27_missing_updated_at_logs_waiting_data_without_crash():
    executor = SignalExecutor(is_market_open_func=lambda _asset: True)
    conn = MagicMock()
    cur = conn.cursor.return_value.__enter__.return_value
    cur.fetchone.return_value = (Decimal("149.00"), None)

    base_time = pd.Timestamp("2026-07-11 00:00:00", tz="UTC")
    mock_candles = [
        (base_time + timedelta(minutes=i), 100.0, 101.0, 99.0, 100.0)
        for i in range(100)
    ]
    mock_strat_info = MagicMock()
    mock_run_result = MagicMock()
    mock_run_result.bars = pd.DataFrame(
        {"long_entry": [True], "long_exit": [False]},
        index=[base_time + timedelta(minutes=98)],
    )
    mock_strat_info.run_function.return_value = mock_run_result
    mock_strat_info.overrides_from_mapping_function.return_value = {}

    def mock_fetchall():
        last_query = cur.execute.call_args[0][0]
        if "SELECT id, strategy_name, asset, timeframe" in last_query:
            return [(1, "RSI", "SAP", "1m", 0.1, 1000, 1000, 5000, 10000, {})]
        if "FROM paper_positions" in last_query:
            return []
        if "live_candles_1m" in last_query:
            return mock_candles
        if "live_prices" in last_query:
            return [("sap", Decimal("149.0"), None)]
        return []

    cur.fetchall = MagicMock(side_effect=mock_fetchall)
    flush_args = []
    cur.executemany.side_effect = lambda sql, args: flush_args.append((sql, list(args)))

    with (
        patch("backtest_engine.live.connection.get_redis_client", return_value=None),
        patch.object(StrategyRegistry, "get", return_value=mock_strat_info),
    ):
        executor.evaluate_and_execute_strategies(conn)

    assert any(
        "paper_evaluations" in str(sql)
        and any("updated_at missing" in str(arg) for arg in args)
        for sql, args in flush_args
    )


@pytest.mark.asyncio
async def test_aud27_stop_background_task_cancels_normally():
    async def sleeper():
        await asyncio.sleep(60)

    task = asyncio.create_task(sleeper())
    await asyncio.sleep(0)
    await _stop_background_task(task, "test task", 1.0)
    assert task.cancelled()


@pytest.mark.asyncio
async def test_aud27_stop_background_task_is_bounded_when_cancel_ignored():
    release = asyncio.Event()
    started = asyncio.Event()

    async def stubborn():
        started.set()
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            await release.wait()

    task = asyncio.create_task(stubborn())
    await started.wait()
    await _stop_background_task(task, "stubborn task", 0.01)
    assert not task.done()
    release.set()
    await task


# ---------------------------------------------------------------------------
# AUD-28 — login, validation, filters, heartbeat, SSE
# ---------------------------------------------------------------------------

def _router_client() -> TestClient:
    app = FastAPI()
    app.include_router(paper_router)
    return TestClient(app)


def test_aud28_login_rejects_non_string_fields_without_500():
    client = _router_client()
    response = client.post("/api/login", json={"username": 123, "password": ["x"]})
    assert response.status_code == 400


def test_aud28_login_config_error_is_masked():
    client = _router_client()
    with patch(
        "backtest_engine.live.paper_trading.api.get_paper_trader_credentials",
        side_effect=ValueError("top-secret-config-detail"),
    ):
        response = client.post("/api/login", json={"username": "u", "password": "p"})
    assert response.status_code == 500
    assert "top-secret" not in response.text


def test_aud28_legacy_token_rejected_and_colon_username_supported():
    secret = "unit-secret"
    expires = int(time.time()) + 3600
    legacy_sig = hmac.new(
        secret.encode(), f"admin:{expires}".encode(), hashlib.sha256
    ).hexdigest()
    legacy = f"admin:{expires}:{legacy_sig}"
    assert verify_session_token(legacy, secret)[0] is False

    token, jti = create_session_token("ops:admin", expires, secret)
    valid, username, parsed_expires, parsed_jti = verify_session_token_with_jti(token, secret)
    assert valid is True
    assert username == "ops:admin"
    assert parsed_expires == expires
    assert parsed_jti == jti


def test_aud28_revocation_fails_closed_when_redis_configured_and_down():
    with patch.dict(os.environ, {"REDIS_URL": "redis://cache.invalid:6379"}):
        with patch(
            "backtest_engine.live.connection.get_async_redis_client",
            side_effect=RuntimeError("redis unavailable"),
        ):
            with pytest.raises(SessionStoreUnavailable):
                asyncio.run(_is_session_revoked("jti-1"))


@pytest.mark.parametrize(
    "params",
    [
        {"stop_loss_pct": float("nan")},
        {"stop_loss_pct": float("inf")},
        {"stop_loss_pct": -1},
        {"custom_metric": float("nan")},
        {"custom_metric": 1e13},
        {"custom_metric": {"nested": 1}},
    ],
)
def test_aud28_indicator_params_rejects_invalid_values(params):
    with pytest.raises(ValidationError):
        IndicatorParamsModel(**params)


def test_aud28_config_update_rejects_infinite_root_values():
    with pytest.raises(ValidationError):
        ConfigUpdate(
            initial_capital=float("inf"),
            initial_capital_bucket=100,
            max_capital_bucket=500,
            max_entry_price=10,
            is_active=True,
        )


def test_aud28_partial_config_update_merges_indicator_params():
    mock_conn = AsyncMock()
    mock_conn.fetchrow = AsyncMock(return_value={
        "asset": "nvo",
        "indicator_params": {"ma_length": 10, "trail_stop": True},
    })
    mock_conn.execute = AsyncMock(return_value="UPDATE 1")
    mock_conn.__aenter__ = AsyncMock(return_value=mock_conn)
    mock_conn.__aexit__ = AsyncMock(return_value=False)
    mock_tx = AsyncMock()
    mock_tx.__aenter__ = AsyncMock(return_value=None)
    mock_tx.__aexit__ = AsyncMock(return_value=False)
    mock_conn.transaction = MagicMock(return_value=mock_tx)
    mock_pool = AsyncMock()
    mock_pool.acquire = MagicMock(return_value=mock_conn)

    client = _router_client()
    payload = {
        "initial_capital": 2000,
        "initial_capital_bucket": 500,
        "max_capital_bucket": 1500,
        "max_entry_price": 50,
        "is_active": True,
        "indicator_params": {"ma_length": 20},
    }
    with patch("backtest_engine.live.paper_trading.api._get_pool", AsyncMock(return_value=mock_pool)):
        response = client.put("/api/configs/1", json=payload)
    assert response.status_code == 200
    params_json = mock_conn.execute.call_args[0][6]
    merged = json.loads(params_json)
    assert merged == {"ma_length": 20, "trail_stop": True}


def test_aud28_evaluations_filter_is_case_insensitive():
    mock_conn = AsyncMock()
    mock_conn.fetch = AsyncMock(return_value=[])
    mock_conn.__aenter__ = AsyncMock(return_value=mock_conn)
    mock_conn.__aexit__ = AsyncMock(return_value=False)
    mock_pool = AsyncMock()
    mock_pool.acquire = MagicMock(return_value=mock_conn)
    client = _router_client()
    with patch("backtest_engine.live.paper_trading.api._get_pool", AsyncMock(return_value=mock_pool)):
        response = client.get("/api/evaluations?asset=nvo")
    assert response.status_code == 200
    sql = mock_conn.fetch.call_args[0][0]
    assert "LOWER(asset) = LOWER($1)" in sql


def test_aud28_heartbeat_thresholds_follow_ingestion_interval():
    with patch.dict(os.environ, {"T212_POLLING_INTERVAL": "60"}):
        assert _heartbeat_thresholds() == (90.0, 180.0)
    with patch.dict(os.environ, {"T212_POLLING_INTERVAL": "invalid"}):
        assert _heartbeat_thresholds() == (90.0, 180.0)


def test_aud28_sse_slot_cap_returns_429_and_releases():
    import backtest_engine.live.paper_trading.api as api_module
    api_module._sse_active_connections = 0
    with patch.dict(os.environ, {"SSE_MAX_CONNECTIONS": "1"}):
        assert _try_acquire_sse_slot() is True
        assert _try_acquire_sse_slot() is False
        with pytest.raises(HTTPException) as exc:
            asyncio.run(stream_logs(MagicMock()))
        assert exc.value.status_code == 429
        _release_sse_slot()
        assert api_module._sse_active_connections == 0


# ---------------------------------------------------------------------------
# AUD-34 — sliding rotation revokes old jti
# ---------------------------------------------------------------------------

class _FakeRedis:
    def __init__(self):
        self.keys: set[str] = set()

    async def exists(self, key):
        return 1 if key in self.keys else 0

    async def set(self, key, value, nx=False, ex=None):
        if nx and key in self.keys:
            return None
        self.keys.add(key)
        return True

    async def setex(self, key, ttl, value):
        self.keys.add(key)
        return True


def test_aud34_sliding_rotation_revokes_old_jti_and_accepts_only_new_token():
    fake_redis = _FakeRedis()
    app = FastAPI()
    app.add_middleware(CookieSessionAuthMiddleware)

    @app.get("/api/protected")
    async def protected():
        return {"ok": True}

    secret = get_hmac_secret()
    old_token, old_jti = create_session_token("admin", int(time.time()) + 3600, secret)
    with patch(
        "backtest_engine.live.connection.get_async_redis_client",
        return_value=fake_redis,
    ):
        response = TestClient(app).get(
            "/api/protected", cookies={"paper_trader_session": old_token}
        )
        assert response.status_code == 200
        new_token = response.cookies.get("paper_trader_session")
        assert new_token and new_token != old_token
        assert f"session_revoked:{old_jti}" in fake_redis.keys
        assert f"session_rotated:{old_jti}" in fake_redis.keys

        # Concurrent request using the old jti is accepted during the grace window
        old_grace = TestClient(app).get(
            "/api/protected", cookies={"paper_trader_session": old_token}
        )
        assert old_grace.status_code == 200

        # Once the grace window expires, the revoked jti is rejected immediately
        fake_redis.keys.discard(f"session_rotated:{old_jti}")
        old_retry = TestClient(app).get(
            "/api/protected", cookies={"paper_trader_session": old_token}
        )
        assert old_retry.status_code == 401

        new_retry = TestClient(app).get(
            "/api/protected", cookies={"paper_trader_session": new_token}
        )
        assert new_retry.status_code == 200


def test_aud34_concurrent_rotation_has_single_winner():
    fake_redis = _FakeRedis()
    with patch(
        "backtest_engine.live.connection.get_async_redis_client",
        return_value=fake_redis,
    ):
        first = asyncio.run(_revoke_session("same-jti", 60, only_if_new=True))
        second = asyncio.run(_revoke_session("same-jti", 60, only_if_new=True))
    assert first is True
    assert second is False
