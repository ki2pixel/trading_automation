"""Tests de couverture de branches pour backtest_engine/live/paper_trading/api.py.

Table de perspectives (partitionnement d'équivalence / valeurs limites, charte §5.1) :

| Case ID | Input / Precondition | Perspective (Equivalence / Boundary) | Expected Result | Notes |
| :--- | :--- | :--- | :--- | :--- |
| TC-API-P3-01 | Env SSE/heartbeat invalide (`abc`, `0`, `-5`, `inf`, `nan`) | Limite - invalide | Valeurs par défaut sûres | api.py:73-74,98 |
| TC-API-P3-02 | Chaîne indicator > 256 car. & `initial_capital_bucket > max_capital_bucket` | Limite - validation | `ValidationError` avec message explicite | api.py:217,236 |
| TC-API-P3-03 | `load_market_hours` absent / JSON invalide | Erreur - I/O | `{}` retourné | api.py:252-254 |
| TC-API-P3-04 | `PostgresError` sur endpoints DB / `get_portfolio` vide | Erreur - BDD | Fallback vide ou propagation `PostgresError` | api.py:288-983 |
| TC-API-P3-05 | `get_transactions` curseur+asset, `get_evaluations` date invalide, `get_configs` str/`None` | Équivalence/Erreur | SQL filtré, `400`, params normalisés | api.py:416,471-472,549-551 |
| TC-API-P3-06 | `update_config` 404/str/cache fail ; `toggle_config` OK/404 | Équivalence/Erreur | `404`, fusion JSON, toggle `200`/`404` | api.py:590-643,966-983 |
| TC-API-P3-07 | `get_candles` Redis init/hit/read/write errors | Erreur/Équivalence | Cache hit direct ou dégradation silencieuse | api.py:652-691 |
| TC-API-P3-08 | `get_heartbeat` `None`/`stale`/`offline`/sans `trading212`/sans prix | Limite/Équivalence | Statuts exacts | api.py:719-769 |
| TC-API-P3-09 | `panic_close_all` `KillSwitchStateError` | Erreur - Kill Switch | HTTP `503` | api.py:788-793 |
| TC-API-P3-10 | `panic_close_all` routé T212 (sans client, sans resolver, lock refusé, 502, 200, sans lock, Redis fail) | Équivalence/Erreur | Codes `503`/`502`/`200` et invalidation cache | api.py:798-848 |
| TC-API-P3-11 | `panic_close_all` paper (vide, prix invalide/périmé `409`, frais `200`, concurrence `deleted_pos=None`, `PostgresError`) | Équivalence/Erreur/Concurrence | Crédit unique, `409` sans prix frais | api.py:855-961 |
| TC-API-P3-12 | `stream_logs` déconnexion, keepalive, échec `StreamingResponse` | Limite/Erreur - SSE | Break, keepalive, slot libéré | api.py:1010-1040 |
| TC-API-P3-13 | `get_performance_metrics` Redis init/hit/read/write, `initial_capital` invalide, bougies vides | Erreur/Limite | Fallback défaut et cache hit | api.py:1049-1163 |
| TC-API-P3-14 | `_compute_performance_metrics_sync` cas limites `Decimal`/dates/`id`/`close=0`/drawdown | Limite/Erreur | KPI valides sans exception | api.py:1179-1314 |
| TC-API-P3-15 | `resume_trading` succès et `KillSwitchStateError` | Équivalence/Erreur | `200` / `503` | api.py:1337-1350 |
| TC-API-P3-16 | HMAC secret, verify token v2, credentials, session Redis fail-closed | Erreur/Sécurité | `ValueError` / `SessionStoreUnavailable` | api.py:1364-1544 |
| TC-API-P3-17 | `POST /api/login` (form + JSON) & `POST /api/logout` store indisponible | Équivalence/Erreur | `400`/`401`/`303`/`200` et cookies stricts | api.py:1580-1666 |
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import sys
import threading
import time
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import asyncpg
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from pydantic import ValidationError

import backtest_engine.live.paper_trading.api as api_module
from backtest_engine.live.kill_switch import KillSwitchStateError
from backtest_engine.live.paper_trading.api import (
    ConfigUpdate,
    IndicatorParamsModel,
    SessionStoreUnavailable,
    _compute_performance_metrics_sync,
    _heartbeat_thresholds,
    _get_session_redis_client,
    _sse_max_connections,
    _is_session_in_rotation_grace,
    _is_session_revoked,
    _revoke_session,
    _rotate_session,
    create_session_token,
    get_hmac_secret,
    get_paper_trader_credentials,
    load_market_hours,
    router as api_router,
    stream_logs,
    verify_session_token_with_jti,
)


def _build_client() -> TestClient:
    app = FastAPI()
    app.include_router(api_router)
    return TestClient(app, raise_server_exceptions=False)


def _make_pool(
    *,
    fetch_side_effect=None,
    fetch_return=None,
    fetchrow_side_effect=None,
    fetchrow_return=None,
    execute_side_effect=None,
    execute_return="UPDATE 1",
):
    conn = AsyncMock()
    if fetch_side_effect is not None:
        conn.fetch = AsyncMock(side_effect=fetch_side_effect)
    else:
        conn.fetch = AsyncMock(return_value=fetch_return if fetch_return is not None else [])
    if fetchrow_side_effect is not None:
        conn.fetchrow = AsyncMock(side_effect=fetchrow_side_effect)
    else:
        conn.fetchrow = AsyncMock(return_value=fetchrow_return)
    if execute_side_effect is not None:
        conn.execute = AsyncMock(side_effect=execute_side_effect)
    else:
        conn.execute = AsyncMock(return_value=execute_return)
    tx = AsyncMock()
    tx.__aenter__ = AsyncMock(return_value=tx)
    tx.__aexit__ = AsyncMock(return_value=False)
    conn.transaction = MagicMock(return_value=tx)
    acquire = AsyncMock()
    acquire.__aenter__ = AsyncMock(return_value=conn)
    acquire.__aexit__ = AsyncMock(return_value=False)
    pool = MagicMock()
    pool.acquire = MagicMock(return_value=acquire)
    return pool, conn


def _fake_ks_status(status: str = "suspended"):
    return SimpleNamespace(
        status=status,
        as_dict=lambda: {"status": status, "healthy": True, "source": "dashboard"},
    )


# ---------------------------------------------------------------------------
# Helpers, validators, market hours
# ---------------------------------------------------------------------------


def test_sse_max_connections_and_heartbeat_thresholds_invalid_env(monkeypatch):
    # Given: variables d'environnement invalides ou non finies
    monkeypatch.setenv("SSE_MAX_CONNECTIONS", "not-an-int")
    # When/Then: retour aux valeurs par défaut
    assert _sse_max_connections() == api_module.DEFAULT_SSE_MAX_CONNECTIONS

    for bad_interval in ("0", "-10", "inf", "nan"):
        monkeypatch.setenv("T212_POLLING_INTERVAL", bad_interval)
        fresh, stale = _heartbeat_thresholds()
        assert fresh == api_module.HEARTBEAT_DEFAULT_INGEST_INTERVAL_SECONDS * api_module.HEARTBEAT_FRESH_MULTIPLIER
        assert stale == api_module.HEARTBEAT_DEFAULT_INGEST_INTERVAL_SECONDS * api_module.HEARTBEAT_STALE_MULTIPLIER


def test_validators_reject_overlong_string_and_inverted_buckets():
    # Given: chaîne trop longue et buckets inversés
    # When/Then: ValidationError avec message explicite
    with pytest.raises(ValidationError, match="exceeds 256 characters"):
        IndicatorParamsModel(label="x" * 257)

    with pytest.raises(ValidationError, match="initial_capital_bucket must not exceed max_capital_bucket"):
        ConfigUpdate(
            initial_capital=Decimal("100"),
            initial_capital_bucket=Decimal("500"),
            max_capital_bucket=Decimal("200"),
            max_entry_price=Decimal("50"),
            is_active=True,
        )


def test_load_market_hours_handles_missing_and_invalid_json():
    # Given: fichier absent puis JSON corrompu
    with patch("builtins.open", side_effect=FileNotFoundError("missing")):
        assert load_market_hours() == {}
    with patch("builtins.open", side_effect=json.JSONDecodeError("bad", "{", 0)):
        assert load_market_hours() == {}


# ---------------------------------------------------------------------------
# Database error propagation & edge cases across GET/PUT routes
# ---------------------------------------------------------------------------


@patch("backtest_engine.live.paper_trading.api._get_pool")
def test_get_portfolio_empty_and_postgres_error(mock_get_pool):
    # Given: aucune ligne puis PostgresError
    pool_empty, _ = _make_pool(fetch_return=[])
    mock_get_pool.return_value = pool_empty
    client = _build_client()
    # When: GET /api/portfolio sans lignes
    res = client.get("/api/portfolio")
    # Then: trading212 par défaut à 0
    assert res.status_code == 200
    assert res.json()["trading212"] == {
        "cash_balance": 0.0,
        "allocated_balance": 0.0,
        "total_nav": 0.0,
        "last_updated": None,
    }

    pool_err, _ = _make_pool(fetch_side_effect=asyncpg.PostgresError("pg fail"))
    mock_get_pool.return_value = pool_err
    with pytest.raises(asyncpg.PostgresError, match="pg fail"):
        asyncio.run(api_module.get_portfolio())


@pytest.mark.asyncio
@patch("backtest_engine.live.paper_trading.api._get_pool")
async def test_routes_propagate_http_and_postgres_errors(mock_get_pool):
    # Given: erreurs HTTP et PostgresError injectées sur les routes DB
    pool_http, _ = _make_pool(fetch_side_effect=HTTPException(status_code=418, detail="teapot"))
    mock_get_pool.return_value = pool_http
    for coro in (
        api_module.get_portfolio(),
        api_module.get_portfolio_performance(since=date(2026, 7, 26)),
        api_module.get_positions(),
        api_module.get_configs(),
        api_module.get_candles("sap"),
        api_module.get_heartbeat(),
    ):
        with pytest.raises(HTTPException) as exc_info:
            await coro
        assert exc_info.value.status_code == 418

    pool_pg, _ = _make_pool(
        fetch_side_effect=asyncpg.PostgresError("db down"),
        fetchrow_side_effect=asyncpg.PostgresError("db down"),
        execute_side_effect=asyncpg.PostgresError("db down"),
    )
    mock_get_pool.return_value = pool_pg
    for coro in (
        api_module.get_positions(),
        api_module.get_transactions(),
        api_module.get_evaluations(),
        api_module.get_configs(),
        api_module.update_config(
            1,
            ConfigUpdate(
                initial_capital=Decimal("10"),
                initial_capital_bucket=Decimal("5"),
                max_capital_bucket=Decimal("10"),
                max_entry_price=Decimal("5"),
                is_active=True,
            ),
        ),
        api_module.get_candles("sap"),
        api_module.get_heartbeat(),
        api_module.toggle_config(1, api_module.ConfigToggle(is_active=True)),
    ):
        with pytest.raises(asyncpg.PostgresError, match="db down"):
            await coro


@patch("backtest_engine.live.paper_trading.api._get_pool")
def test_transactions_cursor_asset_evaluations_bad_cursor_and_configs_params(mock_get_pool):
    # Given: pool mocké pour transactions, évaluations et configs
    pool, conn = _make_pool(
        fetch_return=[
            {
                "id": 1,
                "strategy_name": "s",
                "asset": "sap",
                "timeframe": "M1",
                "kelly_weight": Decimal("0.5"),
                "initial_capital": Decimal("100"),
                "initial_capital_bucket": Decimal("50"),
                "max_capital_bucket": Decimal("100"),
                "max_entry_price": Decimal("50"),
                "is_active": True,
                "indicator_params": '{"rsi": 14}',
                "run_status": "active",
                "last_error": None,
                "warmup_progress": None,
            },
            {
                "id": 2,
                "strategy_name": "s2",
                "asset": "nvo",
                "timeframe": "M1",
                "kelly_weight": Decimal("0.5"),
                "initial_capital": Decimal("100"),
                "initial_capital_bucket": Decimal("50"),
                "max_capital_bucket": Decimal("100"),
                "max_entry_price": Decimal("50"),
                "is_active": False,
                "indicator_params": None,
                "run_status": "inactive",
                "last_error": None,
                "warmup_progress": None,
            },
        ]
    )
    mock_get_pool.return_value = pool
    client = _build_client()

    # When: get_evaluations avec cursor_timestamp invalide
    res_bad = client.get("/api/evaluations?cursor_timestamp=not-a-date&cursor_id=1")
    # Then: HTTP 400
    assert res_bad.status_code == 400
    assert "Invalid cursor_timestamp format" in res_bad.json()["detail"]

    # When: get_configs avec params JSON str et None
    res_cfg = client.get("/api/configs")
    # Then: conversion en dict
    assert res_cfg.status_code == 200
    assert res_cfg.json()[0]["indicator_params"] == {"rsi": 14}
    assert res_cfg.json()[1]["indicator_params"] == {}

    # When: get_transactions avec curseur composite et filtre actif
    conn.fetch = AsyncMock(return_value=[])
    res_tx = client.get(
        "/api/transactions?limit=10&cursor_timestamp=2027-01-01T10:00:00Z&cursor_id=5&asset=SAP"
    )
    # Then: requête filtrée par LOWER(asset) et curseur
    assert res_tx.status_code == 200
    sql = conn.fetch.call_args.args[0]
    assert "WHERE (timestamp, id) < ($1, $2) AND LOWER(asset) = LOWER($3)" in sql


@patch("backtest_engine.live.paper_trading.api._get_pool")
def test_update_config_404_str_params_cache_fail_and_toggle_config(mock_get_pool):
    # Given: config absente (404), puis présente avec indicator_params JSON string
    payload = {
        "initial_capital": "100",
        "initial_capital_bucket": "50",
        "max_capital_bucket": "100",
        "max_entry_price": "20",
        "is_active": True,
        "indicator_params": {"added": 1},
    }
    pool_404, _ = _make_pool(fetchrow_return=None, execute_return="UPDATE 0")
    mock_get_pool.return_value = pool_404
    client = _build_client()
    assert client.put("/api/configs/99", json=payload).status_code == 404
    assert client.put("/api/configs/99/toggle", json={"is_active": False}).status_code == 404

    # When: config existante avec params JSON string et échec suppression cache Redis
    pool_ok, conn_ok = _make_pool(
        fetchrow_return={"asset": "SAP", "indicator_params": '{"old": 2}'},
        execute_return="UPDATE 1",
    )
    mock_get_pool.return_value = pool_ok
    bad_redis = MagicMock()
    bad_redis.delete = AsyncMock(side_effect=RuntimeError("redis down"))
    with patch("backtest_engine.live.connection.get_async_redis_client", return_value=bad_redis):
        res_upd = client.put("/api/configs/1", json=payload)
    # Then: succès malgré erreur Redis et fusion correcte
    assert res_upd.status_code == 200
    assert json.loads(conn_ok.execute.call_args.args[6]) == {"old": 2, "added": 1}

    res_tog = client.put("/api/configs/1/toggle", json={"is_active": False})
    assert res_tog.status_code == 200
    assert "False" in res_tog.json()["message"]


# ---------------------------------------------------------------------------
# get_candles & get_heartbeat Redis/threshold branches
# ---------------------------------------------------------------------------


@patch("backtest_engine.live.paper_trading.api._get_pool")
def test_get_candles_redis_init_hit_read_and_write_errors(mock_get_pool):
    # Given: cache hit Redis
    cached_data = [{"time": 100, "open": 1, "high": 2, "low": 1, "close": 2}]
    redis_hit = MagicMock()
    redis_hit.get = AsyncMock(return_value=json.dumps(cached_data))
    client = _build_client()
    with patch("backtest_engine.live.connection.get_async_redis_client", return_value=redis_hit):
        assert client.get("/api/candles?ticker=SAP").json() == cached_data

    # Given: init Redis en erreur + DB valide
    pool, _ = _make_pool(
        fetch_return=[
            {
                "timestamp_minute": datetime(2027, 1, 2, 10, 0, tzinfo=timezone.utc),
                "open": Decimal("1"),
                "high": Decimal("2"),
                "low": Decimal("1"),
                "close": Decimal("2"),
            }
        ]
    )
    mock_get_pool.return_value = pool
    with patch("backtest_engine.live.connection.get_async_redis_client", side_effect=RuntimeError("init fail")):
        res_init_err = client.get("/api/candles?ticker=SAP")
    assert res_init_err.status_code == 200
    assert len(res_init_err.json()) == 1

    # Given: lecture et écriture Redis en erreur
    redis_rw_err = MagicMock()
    redis_rw_err.get = AsyncMock(side_effect=RuntimeError("read fail"))
    redis_rw_err.setex = AsyncMock(side_effect=RuntimeError("write fail"))
    with patch("backtest_engine.live.connection.get_async_redis_client", return_value=redis_rw_err):
        res_rw_err = client.get("/api/candles?ticker=SAP")
    assert res_rw_err.status_code == 200
    assert len(res_rw_err.json()) == 1


@patch("backtest_engine.live.paper_trading.api._get_pool")
def test_get_heartbeat_none_stale_offline_and_missing_trading212(mock_get_pool):
    # Given: sources None, stale (120s) et offline (600s), sans source trading212
    now = datetime.now(timezone.utc)
    pool, _ = _make_pool(
        fetch_return=[
            {"source": "none_src", "max_updated": None},
            {"source": "stale_src", "max_updated": now - timedelta(seconds=120)},
            {"source": "offline_src", "max_updated": now - timedelta(seconds=600)},
        ],
        fetchrow_return=[None],
    )
    mock_get_pool.return_value = pool
    client = _build_client()

    # When: appel /api/status/heartbeat
    res = client.get("/api/status/heartbeat")

    # Then: statuts exacts et last_price_time=None
    assert res.status_code == 200
    body = res.json()
    assert body["none_src"]["status"] == "offline"
    assert body["stale_src"]["status"] == "stale"
    assert body["offline_src"]["status"] == "offline"
    assert body["trading212"]["status"] == "offline"
    assert body["last_price_time"] is not None

    # Cas sans aucune source fraîche -> last_price_time=None (ligne 758)
    pool_none, _ = _make_pool(
        fetch_return=[{"source": "none_src", "max_updated": None}],
        fetchrow_return=[None],
    )
    mock_get_pool.return_value = pool_none
    res_none = client.get("/api/status/heartbeat")
    assert res_none.status_code == 200
    assert res_none.json()["last_price_time"] is None


# ---------------------------------------------------------------------------
# panic_close_all: Kill Switch, routed T212, and paper-only atomic mode
# ---------------------------------------------------------------------------


def test_panic_close_all_kill_switch_state_error_returns_503():
    # Given: suspend_trading lève KillSwitchStateError
    client = _build_client()
    with patch(
        "backtest_engine.live.kill_switch.suspend_trading",
        new_callable=AsyncMock,
        side_effect=KillSwitchStateError("redis down"),
    ):
        # When: POST /api/control/panic
        res = client.post("/api/control/panic")

    # Then: 503 fail-closed
    assert res.status_code == 503
    assert "Trading remains suspended" in res.json()["detail"]


def test_panic_close_all_routed_t212_branches(monkeypatch):
    # Given: mode routé activé
    monkeypatch.setenv("T212_PAPER_ROUTING_ENABLED", "true")
    client = _build_client()

    with patch(
        "backtest_engine.live.kill_switch.suspend_trading",
        new_callable=AsyncMock,
        return_value=_fake_ks_status("suspended"),
    ):
        # 1. Client T212 manquant -> 503
        with patch("backtest_engine.live.paper_trading.runtime.get_runtime_engine", return_value=None):
            res_no_client = client.post("/api/control/panic")
        assert res_no_client.status_code == 503
        assert "Trading 212 client" in res_no_client.json()["detail"]

        # 2. Resolver manquant -> 503
        engine_no_res = SimpleNamespace(t212_client=object(), executor=SimpleNamespace(t212_resolver=None))
        with patch("backtest_engine.live.paper_trading.runtime.get_runtime_engine", return_value=engine_no_res):
            res_no_resolver = client.post("/api/control/panic")
        assert res_no_resolver.status_code == 503
        assert "resolver is unavailable" in res_no_resolver.json()["detail"]

        # 3. Verrou de cycle non acquis -> 502 stage=cycle_lock
        busy_lock = MagicMock()
        busy_lock.acquire.return_value = False
        engine_busy = SimpleNamespace(
            t212_client=object(),
            executor=SimpleNamespace(t212_resolver=object()),
            _cycle_lock=busy_lock,
        )
        with patch("backtest_engine.live.paper_trading.runtime.get_runtime_engine", return_value=engine_busy):
            res_busy = client.post("/api/control/panic")
        assert res_busy.status_code == 502
        assert res_busy.json()["stage"] == "cycle_lock"

        # 4. Verrou acquis + échec partiel -> 502 + libération du verrou + erreur Redis invalidation ignorée
        ok_lock = threading.Lock()
        engine_ok = SimpleNamespace(
            t212_client=object(),
            executor=SimpleNamespace(t212_resolver=object()),
            _cycle_lock=ok_lock,
        )
        bad_redis = MagicMock()
        bad_redis.delete = AsyncMock(side_effect=RuntimeError("redis delete fail"))
        with patch("backtest_engine.live.paper_trading.runtime.get_runtime_engine", return_value=engine_ok), \
             patch(
                 "backtest_engine.live.paper_trading.order_execution.execute_panic_liquidation",
                 return_value={"status": "partial_failure", "closed_assets": ["SAP"], "failed_positions": ["NVO"]},
             ), \
             patch("backtest_engine.live.connection.get_async_redis_client", return_value=bad_redis):
            res_partial = client.post("/api/control/panic")
        assert res_partial.status_code == 502
        assert res_partial.json()["failed_positions"] == ["NVO"]
        assert not ok_lock.locked()

        # 5. Sans _cycle_lock + succès -> 200
        engine_nolock = SimpleNamespace(
            t212_client=object(),
            executor=SimpleNamespace(t212_resolver=object()),
        )
        with patch("backtest_engine.live.paper_trading.runtime.get_runtime_engine", return_value=engine_nolock), \
             patch(
                 "backtest_engine.live.paper_trading.order_execution.execute_panic_liquidation",
                 return_value={"status": "success", "closed_positions_count": 1, "closed_assets": []},
             ):
            res_ok = client.post("/api/control/panic")
        assert res_ok.status_code == 200
        assert res_ok.json()["status"] == "success"


@patch("backtest_engine.live.paper_trading.api._get_pool")
def test_panic_close_all_paper_mode_branches(mock_get_pool, monkeypatch):
    # Given: mode paper uniquement
    monkeypatch.setenv("T212_PAPER_ROUTING_ENABLED", "false")
    client = _build_client()
    now = datetime.now(timezone.utc)
    sample_pos = [
        {"id": 1, "asset": "SAP", "strategy_name": "m1", "timeframe": "M1", "qty": Decimal("2"), "entry_price": Decimal("100"), "current_price": Decimal("110")},
        {"id": 2, "asset": "NVO", "strategy_name": "m2", "timeframe": "M1", "qty": Decimal("1"), "entry_price": Decimal("50"), "current_price": Decimal("55")},
    ]

    with patch(
        "backtest_engine.live.kill_switch.suspend_trading",
        new_callable=AsyncMock,
        return_value=_fake_ks_status("suspended"),
    ):
        # 1. Aucune position ouverte -> 200 (0)
        pool_empty, _ = _make_pool(fetch_return=[])
        mock_get_pool.return_value = pool_empty
        res_empty = client.post("/api/control/panic")
        assert res_empty.status_code == 200
        assert res_empty.json()["closed_positions_count"] == 0

        # 2. Prix None / sans updated_at / périmé -> 409
        pool_stale, _ = _make_pool(
            fetch_side_effect=[
                sample_pos,
                [
                    {"ticker": "sap", "price": None, "updated_at": now},
                    {"ticker": "nvo", "price": Decimal("55"), "updated_at": None},
                    {"ticker": "nvo", "price": Decimal("55"), "updated_at": now - timedelta(minutes=5)},
                ],
            ]
        )
        mock_get_pool.return_value = pool_stale
        res_stale = client.post("/api/control/panic")
        assert res_stale.status_code == 409
        assert "NVO" in res_stale.json()["detail"] and "SAP" in res_stale.json()["detail"]

        # 3. Prix frais + une position déjà supprimée par tâche concurrente -> closed_count == 1
        pool_ok, conn_ok = _make_pool(
            fetch_side_effect=[
                sample_pos,
                [
                    {"ticker": "sap", "price": Decimal("110"), "updated_at": now},
                    {"ticker": "nvo", "price": Decimal("55"), "updated_at": now},
                ],
            ],
            fetchrow_side_effect=[{"id": 1}, None],
        )
        mock_get_pool.return_value = pool_ok
        with patch("backtest_engine.live.connection.get_async_redis_client", return_value=None):
            res_ok = client.post("/api/control/panic")
        assert res_ok.status_code == 200
        assert res_ok.json()["closed_positions_count"] == 1
        # Vérifie que la balance est créditée une seule fois (1 UPDATE pour pos 1 + 1 final total_nav)
        sql_calls = [call.args[0] for call in conn_ok.execute.call_args_list]
        assert sum("SET paper_cash_balance" in sql for sql in sql_calls) == 1

        # 4. PostgresError propagée
        pool_pg, _ = _make_pool(fetch_side_effect=asyncpg.PostgresError("panic db fail"))
        mock_get_pool.return_value = pool_pg
        with pytest.raises(asyncpg.PostgresError, match="panic db fail"):
            asyncio.run(api_module.panic_close_all(MagicMock()))


# ---------------------------------------------------------------------------
# SSE stream_logs error & disconnect paths
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_stream_logs_disconnect_keepalive_and_response_failure(monkeypatch):
    # Given: compteur SSE remis à zéro et keepalive très court
    monkeypatch.setattr(api_module, "_sse_active_connections", 0)
    monkeypatch.setattr(api_module, "SSE_POLL_INTERVAL_SECONDS", 0.001)
    monkeypatch.setattr(api_module, "SSE_KEEPALIVE_INTERVAL_SECONDS", 0.001)

    calls = {"n": 0}

    class _DisconnectRequest:
        async def is_disconnected(self) -> bool:
            calls["n"] += 1
            return calls["n"] >= 3

    # When: appel direct au flux SSE et consommation des chunks
    response = await stream_logs(_DisconnectRequest())
    chunks = []
    async for chunk in response.body_iterator:
        chunks.append(chunk)
    # Then: keepalive émis et sortie propre sur déconnexion
    assert any(": keepalive" in str(c) for c in chunks)

    # Given: construction _SseStreamingResponse en erreur
    monkeypatch.setattr(api_module, "_sse_active_connections", 0)
    with patch.object(api_module, "_SseStreamingResponse", side_effect=RuntimeError("sse boom")):
        with pytest.raises(RuntimeError, match="sse boom"):
            await stream_logs(_DisconnectRequest())
    # Then: slot libéré
    assert api_module._sse_active_connections == 0


# ---------------------------------------------------------------------------
# get_performance_metrics & _compute_performance_metrics_sync
# ---------------------------------------------------------------------------


@patch("backtest_engine.live.paper_trading.api._get_pool")
def test_get_performance_metrics_redis_and_empty_branches(mock_get_pool):
    # Given: cache hit Redis
    cached = {"win_rate": 0.5, "total_trades": 2}
    redis_hit = MagicMock()
    redis_hit.get = AsyncMock(return_value=json.dumps(cached))
    client = _build_client()
    with patch("backtest_engine.live.connection.get_async_redis_client", return_value=redis_hit):
        assert client.get("/api/performance/metrics?ticker=SAP").json() == cached

    # Given: Redis init fail, initial_capital invalide, aucune bougie
    pool_empty, _ = _make_pool(
        fetchrow_return={"initial_capital": "not-a-decimal"},
        fetch_return=[],
    )
    mock_get_pool.return_value = pool_empty
    with patch("backtest_engine.live.connection.get_async_redis_client", side_effect=RuntimeError("redis init")):
        res_empty = client.get("/api/performance/metrics?ticker=SAP")
    assert res_empty.status_code == 200
    assert res_empty.json()["total_trades"] == 0

    # Given: Redis read & write en erreur avec une bougie valide
    pool_one, _ = _make_pool(
        fetchrow_return={"initial_capital": Decimal("1000")},
        fetch_side_effect=[
            [{"timestamp_minute": datetime(2027, 1, 2, 10, 0, tzinfo=timezone.utc), "open": Decimal("10"), "high": Decimal("10"), "low": Decimal("10"), "close": Decimal("10")}],
            [],
        ],
    )
    mock_get_pool.return_value = pool_one
    redis_err = MagicMock()
    redis_err.get = AsyncMock(side_effect=RuntimeError("read fail"))
    redis_err.setex = AsyncMock(side_effect=RuntimeError("write fail"))
    with patch("backtest_engine.live.connection.get_async_redis_client", return_value=redis_err):
        res_rw = client.get("/api/performance/metrics?ticker=SAP")
    assert res_rw.status_code == 200
    assert res_rw.json()["profit_factor"] == 1.0


def test_compute_performance_metrics_sync_edge_cases():
    # Given: bougies avec close=0 initial, transactions avec formats de dates et IDs variés
    candles = [
        {"time": 100, "open": Decimal("0"), "high": Decimal("0"), "low": Decimal("0"), "close": Decimal("0")},
        {"time": 200, "open": "10", "high": "10", "low": "10", "close": "10"},
        {"time": 300, "open": "8", "high": "8", "low": "8", "close": "8"},
    ]
    txs = [
        {"id": "bad", "timestamp": "2027-01-01T00:00:00Z", "action": "BUY", "qty": None, "price": "bad", "total_value": 0},
        {"id": 1, "timestamp": "invalid-iso", "timestamp_ms": 1000, "action": "BUY", "qty": 1, "price": 10, "total_value": 10},
        {"id": 2, "timestamp": "", "timestamp_ms": "bad-ms", "action": "SELL", "qty": 1, "price": 12, "total_value": 12},
        {"id": 3, "timestamp": datetime(1970, 1, 1, 0, 3, 20, tzinfo=timezone.utc), "action": "BUY", "qty": 1, "price": 10, "total_value": 10},
        {"id": 4, "timestamp": datetime(1970, 1, 1, 0, 5, 0, tzinfo=timezone.utc), "action": "SELL", "qty": 1, "price": 8, "total_value": 8},
    ]

    # When: calcul synchrone des métriques
    metrics = _compute_performance_metrics_sync(Decimal("100"), candles, txs)

    # Then: profit_factor fini calculé et aucun crash sur valeurs aberrantes
    assert metrics["total_trades"] == 2
    assert metrics["profit_factor"] == 1.0
    assert metrics["buy_hold_curve"][0]["value"] == 100.0
    assert metrics["max_drawdown"] >= 0.0

    # Cas peak == 0 (capital initial nul -> current_drawdown = 0, ligne 1314)
    metrics_zero = _compute_performance_metrics_sync(Decimal("0"), candles[:1], [])
    assert metrics_zero["current_drawdown"] == 0.0


# ---------------------------------------------------------------------------
# resume_trading
# ---------------------------------------------------------------------------


def test_resume_trading_success_and_error():
    # Given: resume_trading OK puis KillSwitchStateError
    client = _build_client()
    with patch(
        "backtest_engine.live.kill_switch.resume_trading",
        new_callable=AsyncMock,
        return_value=_fake_ks_status("active"),
    ):
        res_ok = client.post("/api/control/resume")
    assert res_ok.status_code == 200
    assert res_ok.json()["message"] == "Trading resumed"

    with patch(
        "backtest_engine.live.kill_switch.resume_trading",
        new_callable=AsyncMock,
        side_effect=KillSwitchStateError("redis down"),
    ):
        res_err = client.post("/api/control/resume")
    assert res_err.status_code == 503
    assert "Trading remains suspended" in res_err.json()["detail"]


# ---------------------------------------------------------------------------
# HMAC, session store fail-closed, credentials, login & logout
# ---------------------------------------------------------------------------


def test_hmac_secret_and_credentials_branches(monkeypatch):
    # Given: secret absent en prod hors pytest -> ValueError
    monkeypatch.setattr(api_module, "_hmac_secret", None)
    monkeypatch.delenv("HMAC_SECRET", raising=False)
    monkeypatch.setenv("ENVIRONMENT", "production")
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    with patch.dict(sys.modules):
        sys.modules.pop("pytest", None)
        sys.modules.pop("unittest", None)
        with pytest.raises(ValueError, match="HMAC_SECRET environment variable is missing"):
            get_hmac_secret()

    # Given: secret absent en dev -> généré et mémorisé
    monkeypatch.setattr(api_module, "_hmac_secret", None)
    monkeypatch.delenv("HMAC_SECRET", raising=False)
    monkeypatch.setenv("ENVIRONMENT", "development")
    generated = get_hmac_secret()
    assert len(generated) == 64

    # Given: mot de passe absent en test -> test_password ; hors test -> ValueError
    monkeypatch.delenv("PAPER_TRADER_PASSWORD", raising=False)
    monkeypatch.setenv("PAPER_TRADER_USER", "u")
    assert get_paper_trader_credentials() == ("u", "test_password")
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    with patch.dict(sys.modules):
        sys.modules.pop("pytest", None)
        sys.modules.pop("unittest", None)
        with pytest.raises(ValueError, match="PAPER_TRADER_PASSWORD environment variable is missing"):
            get_paper_trader_credentials()


def test_verify_session_token_with_jti_edge_cases():
    secret = "super-secret"
    # Given: jeton avec champ vide, expiré, mauvaise signature et exception parsing
    assert verify_session_token_with_jti(":1000:jti:sig", secret) == (False, None, None, None)
    expired_tok, _ = create_session_token("admin", int(time.time()) - 10, secret)
    assert verify_session_token_with_jti(expired_tok, secret) == (False, None, None, None)
    valid_tok, jti = create_session_token("admin", int(time.time()) + 60, secret)
    assert verify_session_token_with_jti(valid_tok[:-1] + ("0" if valid_tok[-1] != "0" else "1"), secret) == (False, None, None, None)
    assert verify_session_token_with_jti("admin:notint:jti:sig", secret) == (False, None, None, None)
    assert verify_session_token_with_jti(valid_tok, secret)[0] is True
    assert verify_session_token_with_jti(valid_tok, secret)[3] == jti


@pytest.mark.asyncio
async def test_session_store_helpers_fail_closed_and_edge_cases(monkeypatch):
    # Given: Redis optionnel en erreur d'init -> None
    monkeypatch.setenv("REDIS_URL", "")
    monkeypatch.setenv("REDIS_URL_2", "")
    monkeypatch.setenv("ENVIRONMENT", "")
    with patch("backtest_engine.live.connection.get_async_redis_client", side_effect=RuntimeError("boom")):
        assert await _get_session_redis_client() is None

    # Given: Redis requis mais client absent -> SessionStoreUnavailable
    monkeypatch.setenv("REDIS_URL", "redis://localhost:6379")
    with patch("backtest_engine.live.connection.get_async_redis_client", return_value=None):
        with pytest.raises(SessionStoreUnavailable, match="store unavailable"):
            await _get_session_redis_client()

    # Given: jti vide ou ttl <= 0 -> False
    assert await _is_session_revoked("") is False
    assert await _is_session_in_rotation_grace("") is False
    assert await _revoke_session("", 10) is False
    assert await _revoke_session("j1", 0) is False
    assert await _rotate_session("j1", 0) is False

    # Given: client Redis absent -> False sur vérifications
    monkeypatch.setenv("REDIS_URL", "")
    with patch("backtest_engine.live.connection.get_async_redis_client", return_value=None):
        assert await _is_session_revoked("j1") is False
        assert await _is_session_in_rotation_grace("j1") is False

    # Given: client Redis qui échoue -> SessionStoreUnavailable sur chaque helper
    broken = MagicMock()
    broken.exists = AsyncMock(side_effect=RuntimeError("read err"))
    broken.set = AsyncMock(side_effect=RuntimeError("write err"))
    broken.setex = AsyncMock(side_effect=RuntimeError("setex err"))
    with patch("backtest_engine.live.connection.get_async_redis_client", return_value=broken):
        with pytest.raises(SessionStoreUnavailable, match="revocation check failed"):
            await _is_session_revoked("j1")
        with pytest.raises(SessionStoreUnavailable, match="grace check failed"):
            await _is_session_in_rotation_grace("j1")
        with pytest.raises(SessionStoreUnavailable, match="revocation write failed"):
            await _revoke_session("j1", 30)
        with pytest.raises(SessionStoreUnavailable, match="rotation write failed"):
            await _rotate_session("j1", 30)


def test_login_form_json_and_logout_branches(monkeypatch):
    # Given: identifiants configurés
    monkeypatch.setenv("PAPER_TRADER_USER", "alice")
    monkeypatch.setenv("PAPER_TRADER_PASSWORD", "secret123")
    monkeypatch.setenv("ENVIRONMENT", "")
    client = _build_client()

    # Form UTF-8 invalide -> 400
    res_bad_form = client.post(
        "/api/login",
        content=b"\xff\xfe",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    assert res_bad_form.status_code == 400

    # Form mauvais identifiants -> 303 redirect ?error=true
    res_form_ko = client.post(
        "/api/login",
        content="username=alice&password=wrong",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        follow_redirects=False,
    )
    assert res_form_ko.status_code == 303
    assert res_form_ko.headers["location"] == "/login.html?error=true"

    # Form valides -> 303 redirect / avec cookie session
    res_form_ok = client.post(
        "/api/login",
        content="username=alice&password=secret123",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        follow_redirects=False,
    )
    assert res_form_ok.status_code == 303
    assert res_form_ok.headers["location"] == "/"
    assert "paper_trader_session" in res_form_ok.cookies

    # JSON malformé / non-dict -> 400
    assert client.post("/api/login", content="{bad", headers={"Content-Type": "application/json"}).status_code == 400
    assert client.post("/api/login", json=["a", "b"]).status_code == 400

    # JSON mauvais identifiants -> 401
    assert client.post("/api/login", json={"username": "alice", "password": "no"}).status_code == 401

    # JSON valides -> 200
    res_json_ok = client.post("/api/login", json={"username": "alice", "password": "secret123"})
    assert res_json_ok.status_code == 200
    tok = res_json_ok.cookies["paper_trader_session"]

    # Logout quand _revoke_session lève SessionStoreUnavailable -> redirect 303 propre
    client.cookies.set("paper_trader_session", tok)
    with patch(
        "backtest_engine.live.paper_trading.api._revoke_session",
        new_callable=AsyncMock,
        side_effect=SessionStoreUnavailable("redis down"),
    ):
        res_logout = client.post("/api/logout", follow_redirects=False)
    assert res_logout.status_code == 303
    assert res_logout.headers["location"] == "/login.html"
