"""Tests de couverture de branches pour run_paper_trader.py.

Table de perspectives (partitionnement d'équivalence / valeurs limites, charte §5.1) :

| Case ID | Input / Precondition | Perspective (Equivalence / Boundary) | Expected Result | Notes |
| :--- | :--- | :--- | :--- | :--- |
| TC-RPT-P3-01 | `setup_siem_logging` fallback `PermissionError` puis réutilisation handler | Erreur/Équivalence | Fallback `./trading_audit.log` dans `tmp_path`, handler réutilisé | run_paper_trader.py:50-66 |
| TC-RPT-P3-02 | `CookieSessionAuthMiddleware` `SessionStoreUnavailable` en vérification et rotation | Erreur - fail-closed | HTTP `503` `"Authentication service unavailable"` | run_paper_trader.py:154-156,195-197 |
| TC-RPT-P3-03 | `CSRFMiddleware` chemin avec `/` final | Équivalence - normalisation | Chemin exempté reconnu même avec trailing slash | run_paper_trader.py:238 |
| TC-RPT-P3-04 | `RedisRateLimiterMiddleware` erreur init client Redis | Erreur - fail-open | Requête laissée passer (`200`) | run_paper_trader.py:435-438 |
| TC-RPT-P3-05 | `_stop_background_task` tâche terminée avec exception | Erreur - shutdown | Exception loggée sans propagation | run_paper_trader.py:481-483 |
| TC-RPT-P3-06 | `lifespan` avec et sans `DATABASE_URL` | Équivalence - cycle de vie | Démarrage/arrêt complet ordonné | run_paper_trader.py:495-551 |
| TC-RPT-P3-07 | `GET /status` moteur initialisé + `main()` nominal et `FORWARDED_ALLOW_IPS='*'` prod | Équivalence/Erreur | JSON status complet, `uvicorn.run` mocké, `ValueError` prod | run_paper_trader.py:617-646 |
"""

from __future__ import annotations

import asyncio
import logging
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import run_paper_trader
from backtest_engine.live.paper_trading.api import (
    SessionStoreUnavailable,
    create_session_token,
    get_hmac_secret,
)
from run_paper_trader import (
    CSRFMiddleware,
    CookieSessionAuthMiddleware,
    RedisRateLimiterMiddleware,
    _stop_background_task,
    lifespan,
    main,
    setup_siem_logging,
)


def test_setup_siem_logging_fallback_and_reuse(tmp_path, monkeypatch):
    # Given: un logger trading_audit vierge et un répertoire inaccessible
    audit_logger = logging.getLogger("trading_audit")
    old_handlers = list(audit_logger.handlers)
    for h in old_handlers:
        audit_logger.removeHandler(h)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("TRADING_AUDIT_LOG_PATH", "/nonexistent/audit.log")

    try:
        with patch("run_paper_trader.os.makedirs", side_effect=PermissionError("denied")):
            # When: premier appel (fallback) puis second appel (réutilisation)
            first = setup_siem_logging()
            count_after_first = len(first.handlers)
            second = setup_siem_logging()
        # Then: fallback créé dans tmp_path et handler réutilisé
        assert count_after_first == 1
        assert len(second.handlers) == 1
        assert (tmp_path / "trading_audit.log").exists()
    finally:
        for h in list(audit_logger.handlers):
            audit_logger.removeHandler(h)
            h.close()
        for h in old_handlers:
            audit_logger.addHandler(h)


def test_cookie_auth_middleware_returns_503_on_session_store_errors():
    # Given: une app protégée et des tokens HMAC v2 valides
    app = FastAPI()
    app.add_middleware(CookieSessionAuthMiddleware)

    @app.get("/api/check")
    async def check():
        return {"ok": True}

    secret = get_hmac_secret()
    fresh_token, _ = create_session_token("admin", int(time.time()) + 10 * 3600, secret)
    rotating_token, _ = create_session_token("admin", int(time.time()) + 600, secret)
    client = TestClient(app)

    # When: SessionStoreUnavailable pendant la vérification de révocation
    client.cookies.set("paper_trader_session", fresh_token)
    with patch(
        "run_paper_trader._is_session_revoked",
        new_callable=AsyncMock,
        side_effect=SessionStoreUnavailable("down"),
    ):
        res_rev = client.get("/api/check")
    # Then: HTTP 503 fail-closed
    assert res_rev.status_code == 503
    assert res_rev.json() == {"detail": "Authentication service unavailable"}

    # When: SessionStoreUnavailable pendant la rotation glissante
    client.cookies.set("paper_trader_session", rotating_token)
    with patch("run_paper_trader._is_session_revoked", new_callable=AsyncMock, return_value=False), \
         patch(
             "run_paper_trader._rotate_session",
             new_callable=AsyncMock,
             side_effect=SessionStoreUnavailable("rotate down"),
         ):
        res_rot = client.get("/api/check")
    # Then: HTTP 503 fail-closed
    assert res_rot.status_code == 503
    assert res_rot.json() == {"detail": "Authentication service unavailable"}


def test_csrf_trailing_slash_and_rate_limiter_init_fail_open():
    # Given: middlewares montés sur une app de test
    app = FastAPI()
    app.add_middleware(CSRFMiddleware)
    app.add_middleware(RedisRateLimiterMiddleware)

    @app.post("/api/login/")
    async def login_slash():
        return {"ok": True}

    @app.get("/api/ping")
    async def ping():
        return {"pong": True}

    client = TestClient(app)
    with patch(
        "backtest_engine.live.connection.get_async_redis_client",
        side_effect=RuntimeError("redis init boom"),
    ):
        # When: appel POST /api/login/ (normalisé vers /api/login exempté) et GET /api/ping
        res_login = client.post("/api/login/", json={"u": "a"})
        res_ping = client.get("/api/ping")
    # Then: normalisation CSRF OK et rate limiter fail-open
    assert res_login.status_code == 200
    assert res_ping.status_code == 200


@pytest.mark.asyncio
async def test_stop_background_task_logs_exception(caplog):
    # Given: une tâche de fond qui échoue immédiatement
    async def _boom():
        raise RuntimeError("task exploded")

    task = asyncio.create_task(_boom())
    await asyncio.sleep(0.01)

    # When: _stop_background_task est appelée
    with caplog.at_level(logging.ERROR):
        await _stop_background_task(task, "Test task", 1.0)

    # Then: l'exception est journalisée sans être propagée
    assert "Test task failed during shutdown" in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("db_url", ["postgresql://u:p@localhost:5432/db", ""])
async def test_lifespan_startup_and_shutdown(monkeypatch, db_url):
    # Given: dépendances runtime mockées avec ou sans DATABASE_URL
    if db_url:
        monkeypatch.setenv("DATABASE_URL", db_url)
    else:
        monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("PAPER_TRADER_POLLING_INTERVAL", "15")
    monkeypatch.setattr(run_paper_trader, "engine", None)

    fake_engine = MagicMock()
    fake_engine.start_loop_async = AsyncMock(return_value=None)
    fake_listener = MagicMock()
    fake_listener.start = AsyncMock(return_value=None)
    fake_listener.stop = AsyncMock(return_value=None)

    with patch("backtest_engine.live.trading212.config.ensure_t212_startup_safe") as mock_safe, \
         patch("run_paper_trader.init_db") as mock_init_db, \
         patch("backtest_engine.live.connection.init_async_pool", new_callable=AsyncMock) as mock_init_pool, \
         patch("backtest_engine.live.connection.close_async_pool", new_callable=AsyncMock) as mock_close_pool, \
         patch("run_paper_trader.PaperTradingEngine", return_value=fake_engine), \
         patch("backtest_engine.live.kill_switch.KillSwitchListener", return_value=fake_listener), \
         patch("backtest_engine.live.connection.run_postgres_keep_alive_task", new_callable=AsyncMock):
        # When: entrée et sortie du lifespan FastAPI
        async with lifespan(run_paper_trader.app):
            await asyncio.sleep(0.01)

    # Then: initialisation et arrêt propres
    mock_safe.assert_called_once()
    mock_init_db.assert_called_once()
    if db_url:
        mock_init_pool.assert_awaited_once_with(db_url)
    else:
        mock_init_pool.assert_not_awaited()
    fake_listener.start.assert_awaited_once()
    fake_engine.stop.assert_called_once()
    fake_listener.stop.assert_awaited_once()
    mock_close_pool.assert_awaited_once()
    monkeypatch.setattr(run_paper_trader, "engine", None)


def test_status_endpoint_and_main_branches(monkeypatch):
    # Given: moteur initialisé pour /status (route protégée par session)
    fake_engine = SimpleNamespace(t212_client=object(), t212_init_error=None, db_url="postgresql://x")
    monkeypatch.setattr(run_paper_trader, "engine", fake_engine)
    tok, _ = create_session_token("admin", int(time.time()) + 3600, get_hmac_secret())
    client = TestClient(run_paper_trader.app)
    client.cookies.set("paper_trader_session", tok)
    with patch("run_paper_trader._is_session_revoked", new_callable=AsyncMock, return_value=False):
        res_status = client.get("/status")
    assert res_status.status_code == 200
    assert res_status.json() == {
        "status": "online",
        "t212_client_active": True,
        "t212_init_error": None,
        "database_url_configured": True,
    }

    # Given: main() en production avec FORWARDED_ALLOW_IPS='*' -> ValueError
    monkeypatch.setattr(run_paper_trader, "is_production", True)
    monkeypatch.setenv("FORWARDED_ALLOW_IPS", "*")
    with patch("run_paper_trader.PaperTradingEngine", return_value=fake_engine):
        with pytest.raises(ValueError, match="FORWARDED_ALLOW_IPS='\\*' is forbidden in production"):
            main()

    # Given: main() nominal avec proxy IP restreinte -> uvicorn.run appelé
    monkeypatch.setattr(run_paper_trader, "is_production", False)
    monkeypatch.setenv("FORWARDED_ALLOW_IPS", "127.0.0.1")
    monkeypatch.setenv("PORT", "9090")
    monkeypatch.setenv("HOST", "127.0.0.1")
    with patch("run_paper_trader.PaperTradingEngine", return_value=fake_engine), \
         patch("run_paper_trader.uvicorn.run") as mock_uvicorn:
        main()
    mock_uvicorn.assert_called_once()
    assert mock_uvicorn.call_args.kwargs["port"] == 9090
    assert mock_uvicorn.call_args.kwargs["forwarded_allow_ips"] == "127.0.0.1"
    monkeypatch.setattr(run_paper_trader, "engine", None)
