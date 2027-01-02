"""Tests de remédiation des constats P1 (audit paper trading 2026-01-01).

Table de perspectives (partitionnement d'équivalence / valeurs limites, charte §5.1) :

| Case ID | Input / Precondition | Perspective (Equivalence / Boundary) | Expected Result | Notes |
| :--- | :--- | :--- | :--- | :--- |
| TC-AUD05-N01 | Actifs `nvo`, `NVO`, `Sap` | Équivalence - casse mixte | Mapping statique résolu sans API | AUD-05 |
| TC-AUD05-N02 | Instruments USD + EUR pour un actif dynamique | Équivalence - priorité devise | Ticker EUR sélectionné | AUD-05 |
| TC-AUD05-E01 | Instruments uniquement USD | Erreur - devise incompatible | `ValueError` avec tickers rejetés | AUD-05 |
| TC-AUD06-N01 | Config demo valide + hash correct | Équivalence - nominale | `validate()` passe | AUD-06 |
| TC-AUD06-E01 | `T212_ENV=liv` | Limite - valeur invalide | `Trading212FailsafeError` immédiate | AUD-06 |
| TC-AUD06-E02 | Hash SHA256 incorrect | Erreur - faille secret | `Trading212FailsafeError` | AUD-06 |
| TC-AUD06-E03 | Moteur paper avec failsafe | Erreur - ne pas avaler | Exception propagée, client non init | AUD-06 |
| TC-AUD07-N01 | Bootstrap micro avec plafonds respectés | Équivalence - nominale | Ordre accepté sans PTC/DB | AUD-07 |
| TC-AUD07-N02 | Cache de prix canonique présent | Équivalence - plafond notionnel | `reference_price` transmis | AUD-07 |
| TC-AUD07-E01 | Quantité > `max_quantity` | Limite - borne dépassée | `Trading212ExecutionError` | AUD-07 |
| TC-AUD07-E02 | Notionnel > `max_notional` | Limite - borne dépassée | `Trading212ExecutionError` | AUD-07 |
| TC-AUD07-E03 | Devise instrument indisponible | Erreur - fail-closed | `Trading212ExecutionError` | AUD-07 |
| TC-AUD08-N01 | `/prices` Bearer valide, Redis JSON | Équivalence - nominale | `mget` unique, JSON désérialisé | AUD-08 |
| TC-AUD08-N02 | Redis absent/invalide, DB asyncpg dispo | Erreur - fallback résilient | Prix DB en minuscules | AUD-08 |
| TC-AUD08-E01 | Header Bearer absent ou incorrect | Erreur - authentification | HTTP 401 | AUD-08 |
| TC-AUD08-E02 | `INGESTOR_API_KEY` vide | Erreur - configuration | HTTP 503 fail-closed | AUD-08 |
| TC-AUD09-N01 | Marché ouvert, DB configurée | Équivalence - batch SQL | `executemany` x2, commit unique | AUD-09 |
| TC-AUD09-N02 | `DATABASE_URL` vide | Équivalence - Redis-only | Publication Redis + cache JSON | AUD-09 |
| TC-AUD09-E01 | Marché fermé | Limite - hors séance | Aucune écriture DB/Redis/cache | AUD-09 |
| TC-AUD09-E02 | Commit PostgreSQL en échec | Erreur - ordre de commit | Aucune publication Redis | AUD-09 |
| TC-AUD10-N01 | Ordre réducteur au-dessus du plafond | Limite - exemption exposition | PTC accepte, collar exempté | AUD-10 |
| TC-AUD10-N02 | Contexte DB multi-positions | Équivalence - agrégation | `SUM(qty)` retourne le total | AUD-10 |
| TC-AUD10-E01 | Exposition non réductrice > 30 % | Limite - borne exposition | `PreTradeControlError` | AUD-10 |
| TC-AUD10-E02 | Écart prix/référence > 3 % | Limite - collar | `PreTradeControlError` | AUD-10 |
| TC-AUD10-E03 | `reference_price=None` | Limite - NULL | `PreTradeControlError` | AUD-10 |
| TC-AUD10-E04 | `max_trade_pct_nav=Decimal("0")` explicite | Limite - zéro | Zéro respecté, ordre rejeté | AUD-10 |
| TC-AUD12-N01 | BUY 6 / SELL 10 même timestamp | Limite - orphelin partiel | Trade 6, orphelin 4, BUY trié avant SELL | AUD-12 |
| TC-AUD12-E01 | Action inconnue | Erreur - validation | `ValueError` explicite | AUD-12 |
| TC-AUD12-E02 | SELL sans BUY | Erreur - donnée incohérente | Orphelin complet, aucun trade | AUD-12 |
| TC-AUD13-N01 | 2 threads subissent panne primaire | Équivalence - concurrence | Failover unique, 2 succès secondaire | AUD-13 |
| TC-AUD13-N02 | Client async + stratégie secondaire | Équivalence - failover async | Bascule secondaire et retour OK | AUD-13 |
| TC-AUD13-N03 | `rediss://` primaire/secondaire | Équivalence - mTLS | Certs/CA par instance transmis | AUD-13 |
| TC-AUD13-N04 | `sslmode=verify-full` + mTLS | Limite - vérification hôte | `check_hostname=True` | AUD-13 |
| TC-AUD13-E01 | Ping secondaire sync en échec | Erreur - secondaire mort | Primaire conservé, non failed-over | AUD-13 |
| TC-AUD13-E02 | Ping secondaire async en échec | Erreur - secondaire mort | Primaire conservé | AUD-13 |
| TC-AUD16-N01 | Deux endpoints throttlés | Équivalence - isolation | Sleep hors verrou, par endpoint | AUD-16 |
| TC-AUD16-N02 | Écriture cache exchanges + URL sensible | Équivalence - atomicité/redaction | Fichier atomique, secret masqué | AUD-16 |
| TC-AUD16-E01 | Devise instrument absente | Erreur - fail-closed | Rejet sans `get_instruments()` | AUD-16 |
| TC-AUD16-E02 | Devise instrument USD (compte EUR) | Erreur - devise croisée | `Trading212ExecutionError` | AUD-16 |
| TC-AUD16-E03 | Conteneur Docker | Configuration - hardening | Utilisateur non-root | AUD-16 |
| TC-AUD22-N01 | Routage off + client T212 actif | Limite - mode paper pur | Cash paper non écrasé | AUD-22 |
| TC-AUD22-N02 | Routage on + solde broker | Équivalence - nominale | Cash synchronisé, ligne verrouillée | AUD-22 |
| TC-AUD22-E01 | Routage on + erreur API T212 | Erreur - transport | Cash paper conservé | AUD-22 |
| TC-AUD23-N01 | Paramètres SL/TP modifiés | Équivalence - cache key | Clés différentes, ordre indifférent | AUD-23 |
| TC-AUD23-N02 | Prix live > high ou < low clôture | Limite - OHLC cohérent | High/low élargis, open inchangé | AUD-23 |
| TC-AUD23-N03 | Même position / nouvelle position | Limite - reset règles | Reset unique par `position_id` | AUD-23 |
| TC-AUD24-N01 | Positions multi-stratégies même actif | Équivalence - agrégation | Qtés additionnées par actif | AUD-24 |
| TC-AUD24-N02 | Kill Switch actif/inactif | Équivalence - pré-ordre | Blocage si suspendu, sinon None | AUD-24 |
| TC-AUD24-N03 | Service d'ordre avec Kill Switch suspendu | Limite - pré-ordre broker | Aucun `place_market_order`, intent FAILED | AUD-24 |
| TC-AUD24-E01 | Statut Kill Switch indisponible | Erreur - fail-closed | Raison de blocage retournée | AUD-24 |
| TC-AUD26-N01 | 2 stratégies + vente partiellement orpheline | Équivalence - FIFO/Decimal | 2 trades, net 150, orphelin 1 | AUD-26 |
| TC-AUD26-N02 | BUY avant fenêtre + 2 bougies | Limite - alignement fenêtre | Courbe 1010→1021, buy-hold 1000→1100 | AUD-26 |
| TC-AUD26-N03 | `PUT /api/configs` | Équivalence - invalidation | `perf_metrics:<asset>` supprimé | AUD-26 |
| TC-AUD26-E01 | Vente orpheline seule | Erreur - profit fantôme | Net 0, trades 0, orphelin 1 | AUD-26 |
| TC-AUD31-N01 | POST rempli partiellement (1/2) | Limite - fill partiel | `PARTIALLY_FILLED`, reste 1, 1 POST | AUD-31 |
| TC-AUD31-N02 | Timeout + ordre pending partiel | Erreur - réconciliation | Quantité 1, reste 1, 1 POST | AUD-31 |
| TC-AUD31-N03 | Historique T212 complète le fill | Équivalence - enrichissement | Quantité/prix remplis depuis historique | AUD-31 |
| TC-AUD31-E01 | Timeout sans ordre correspondant | Erreur - résultat inconnu | `Trading212OrderUncertainError` | AUD-31 |
| TC-AUD31-E02 | Deux ordres candidats | Erreur - ambiguïté | `Trading212OrderUncertainError` | AUD-31 |
| TC-AUD32-N01 | `T212_ENV` = `T212_INGESTOR_ENV` = demo | Équivalence - nominale | Résolution `demo` | AUD-32 |
| TC-AUD32-E01 | `T212_INGESTOR_ENV` diverge | Erreur - split-brain | `Trading212FailsafeError` | AUD-32 |
| TC-AUD32-E02 | `T212_ENV` invalide | Limite - valeur hors domaine | `Trading212FailsafeError` | AUD-32 |
| TC-AUD33-N01 | `SUSPEND` reçu deux fois | Équivalence - déduplication | Annulation unique par `event_id` | AUD-33 |
| TC-AUD33-N02 | `trigger_kill` + écho `SUSPEND` | Limite - écho Pub/Sub | Pas de double annulation | AUD-33 |
| TC-AUD33-E01 | Redis requis mais injoignable au start | Erreur - fail-closed | `KillSwitchStateError` | AUD-33 |
| TC-AUD33-E02 | `REDIS_URL` absent si requis | Erreur - configuration | `KillSwitchStateError` | AUD-33 |
| TC-AUD33-E03 | Lecture état Redis impossible | Erreur - fail-closed | Statut suspendu `healthy=False` | AUD-33 |
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pandas as pd
import pytest
import redis
import requests
from fastapi import FastAPI
from fastapi.testclient import TestClient
from redis.exceptions import ConnectionError as RedisConnectionError
from starlette.requests import Request

from backtest_engine.live.connection import (
    AsyncFailoverRedisClient,
    FailoverRedisClient,
    _build_asyncpg_ssl,
    _redis_connection_kwargs,
)
from backtest_engine.live.controls import PreTradeControlError, PreTradeController
from backtest_engine.live.kill_switch import (
    KillSwitchListener,
    KillSwitchStateError,
    KillSwitchStatus,
    get_kill_switch_status,
    is_trading_suspended,
    set_trading_suspended,
)
from backtest_engine.live.paper_trading.api import (
    _compute_performance_metrics_sync,
    router as paper_router,
)
from backtest_engine.live.paper_trading.order_execution import OrderExecutionService
from backtest_engine.live.paper_trading.reporting import (
    Transaction,
    group_by_setup,
    pair_trades_fifo,
)
from backtest_engine.live.paper_trading.signal_executor import SignalExecutor
from backtest_engine.live.trading212.bootstrapper import Trading212Bootstrapper
from backtest_engine.live.trading212.client import (
    Trading212Client,
    Trading212ExecutionError,
    Trading212OrderUncertainError,
)
from backtest_engine.live.trading212.config import (
    Trading212Config,
    Trading212FailsafeError,
    resolve_t212_env,
)
from backtest_engine.live.trading212.ingestor import Trading212PriceIngestor
from backtest_engine.live.trading212.resolver import Trading212TickerResolver
from backtest_engine.live.utils import redact_url, save_exchanges_cache


@pytest.fixture(autouse=True)
def _reset_kill_switch_local_state():
    set_trading_suspended(False)
    yield
    set_trading_suspended(False)


def _make_t212_client(monkeypatch) -> Trading212Client:
    config = MagicMock()
    config.api_key_id = "key-id"
    config.api_secret = "secret"
    config.env = "demo"
    config.base_url = "https://demo.trading212.com"
    config.validate.return_value = None
    monkeypatch.setenv("T212_ACCOUNT_CURRENCY", "EUR")
    client = Trading212Client(config)
    client._get_instrument_currency = MagicMock(return_value="EUR")
    return client


def _mock_response(payload) -> MagicMock:
    response = MagicMock()
    response.status_code = 200
    response.content = b"payload"
    response.json.return_value = payload
    response.raise_for_status.return_value = None
    return response


class _FakeDBConn:
    def __init__(self, log: list, commit_error: Exception | None = None):
        self.log = log
        self.commit_error = commit_error

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def cursor(self):
        return _FakeDBCursor(self.log)

    def commit(self):
        if self.commit_error is not None:
            raise self.commit_error
        self.log.append(("commit",))


class _FakeDBCursor:
    def __init__(self, log: list):
        self.log = log

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def execute(self, sql, params=None):
        self.log.append(("execute", sql, params))

    def executemany(self, sql, params):
        self.log.append(("executemany", sql, params))


class _AsyncAcquireContext:
    def __init__(self, conn):
        self.conn = conn

    async def __aenter__(self):
        return self.conn

    async def __aexit__(self, *args):
        return False


def _request_with_auth(token: str | None) -> Request:
    headers = []
    if token is not None:
        headers.append((b"authorization", f"Bearer {token}".encode()))
    return Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/prices",
            "headers": headers,
        }
    )


def _candle(ts: datetime, close: Decimal) -> dict:
    return {
        "time": int(ts.timestamp()),
        "open": close,
        "high": close,
        "low": close,
        "close": close,
    }


# ── AUD-05 ─────────────────────────────────────────────────────────────
def test_aud05_static_mapping_is_case_insensitive():
    # Given: un resolver et un client sans métadonnées chargées
    client = MagicMock()
    resolver = Trading212TickerResolver(client)

    # When: les actifs sont fournis en casse mixte
    # Then: le mapping statique est trouvé sans appel API
    assert resolver.resolve("nvo") == "NOVCd_EQ"
    assert resolver.resolve("NVO") == "NOVCd_EQ"
    assert resolver.resolve("Sap") == "SAPd_EQ"
    client.get_instruments.assert_not_called()


def test_aud05_dynamic_fallback_prefers_eur(tmp_path):
    # Given: deux instruments homonymes USD et EUR
    client = MagicMock()
    client.get_instruments.return_value = [
        {"ticker": "NVO_US_EQ", "name": "Novo Nordisk", "currencyCode": "USD"},
        {"ticker": "NOVCd_EQ", "name": "Novo Nordisk", "currencyCode": "EUR"},
    ]
    resolver = Trading212TickerResolver(
        client, cache_paths=[str(tmp_path / "instruments.json")]
    )

    # When: la résolution dynamique est utilisée
    resolved = resolver.resolve("novo nordisk")

    # Then: l'instrument EUR est priorisé
    assert resolved == "NOVCd_EQ"


def test_aud05_dynamic_fallback_rejects_non_eur(tmp_path):
    # Given: seul un instrument USD correspond
    client = MagicMock()
    client.get_instruments.return_value = [
        {
            "ticker": "ONLY_US_EQ",
            "name": "Only US Corp",
            "shortName": "onlyus",
            "currencyCode": "USD",
        }
    ]
    resolver = Trading212TickerResolver(
        client, cache_paths=[str(tmp_path / "instruments.json")]
    )

    # When/Then: la résolution échoue explicitement sur la devise
    with pytest.raises(ValueError, match="rejected currency mismatches"):
        resolver.resolve("onlyus")


# ── AUD-06 ─────────────────────────────────────────────────────────────
def test_aud06_valid_demo_config_passes(monkeypatch):
    # Given: une configuration demo cohérente avec le hash attendu
    import hashlib

    secret = "demo-test-secret"
    monkeypatch.setenv("T212_ENV", "demo")
    monkeypatch.setenv("T212_INGESTOR_ENV", "demo")
    monkeypatch.setenv("T212_DEMO_API_KEY_ID", "key")
    monkeypatch.setenv("T212_DEMO_API_SECRET", secret)
    monkeypatch.delenv("T212_API_KEY_ID", raising=False)
    monkeypatch.delenv("T212_API_SECRET", raising=False)
    monkeypatch.setenv(
        "EXPECTED_T212_DEMO_KEY_HASH",
        hashlib.sha256(secret.encode()).hexdigest(),
    )

    # When: la configuration est construite puis validée
    config = Trading212Config(dotenv_path="/nonexistent_env", env="demo")
    config.validate()

    # Then: elle est valide
    assert config.env == "demo"


def test_aud06_invalid_environment_raises_failsafe(monkeypatch):
    # Given: une faute de frappe dans T212_ENV
    monkeypatch.setenv("T212_ENV", "liv")
    monkeypatch.setenv("T212_INGESTOR_ENV", "liv")

    # When/Then: le démarrage échoue immédiatement
    with pytest.raises(Trading212FailsafeError, match="invalid Trading 212 environment"):
        Trading212Config(dotenv_path="/nonexistent_env")


def test_aud06_hash_mismatch_raises_dedicated_error(monkeypatch):
    # Given: un hashSHA256 attendu erroné
    import hashlib

    secret = "demo-secret"
    monkeypatch.setenv("T212_ENV", "demo")
    monkeypatch.setenv("T212_INGESTOR_ENV", "demo")
    monkeypatch.setenv("T212_DEMO_API_KEY_ID", "key")
    monkeypatch.setenv("T212_DEMO_API_SECRET", secret)
    monkeypatch.setenv(
        "EXPECTED_T212_DEMO_KEY_HASH",
        hashlib.sha256(b"wrong").hexdigest(),
    )

    # When: validation
    config = Trading212Config(dotenv_path="/nonexistent_env", env="demo")

    # Then: exception dédiée non ambiguë
    with pytest.raises(Trading212FailsafeError, match="does not match"):
        config.validate()


def test_aud06_engine_propagates_failsafe_error():
    # Given: un moteur paper et une config qui lève le failsafe
    from backtest_engine.live.paper_trading.engine import PaperTradingEngine

    engine = PaperTradingEngine(db_url="sqlite:///:memory:")
    with patch(
        "backtest_engine.live.trading212.config.Trading212Config"
    ) as mock_config_cls:
        mock_config_cls.return_value.validate.side_effect = Trading212FailsafeError(
            "failsafe hash mismatch"
        )

        # When: l'initialisation du client T212 s'exécute
        # Then: l'erreur n'est pas avalée en warning
        with pytest.raises(Trading212FailsafeError):
            engine._init_t212_client()
    assert engine._t212_warmed_up is False


# ── AUD-07 ─────────────────────────────────────────────────────────────
def test_aud07_bootstrap_order_succeeds_without_ptc_or_db(monkeypatch):
    # Given: un client T212 avec devise EUR et cache local valide
    client = _make_t212_client(monkeypatch)
    client._lookup_risk_context_from_db = MagicMock()
    client._request = MagicMock(
        return_value=_mock_response(
            {
                "id": 42,
                "ticker": "SAPd_EQ",
                "status": "FILLED",
                "filledQuantity": "0.01",
                "fillPrice": "100",
            }
        )
    )

    # When: un micro-ordre de bootstrap est soumis avec plafonds
    with patch("backtest_engine.live.connection.get_redis_client", return_value=None):
        result = client.place_bootstrap_market_order(
            "SAPd_EQ",
            Decimal("0.01"),
            max_quantity=Decimal("1"),
            reference_price=Decimal("100"),
            max_notional=Decimal("5"),
        )

    # Then: l'ordre passe sans PTC ni base de données
    assert result["status"] == "FILLED"
    assert result["filled_quantity"] == Decimal("0.01")
    assert result["quantity"] == Decimal("0.01")
    client._lookup_risk_context_from_db.assert_not_called()
    post_calls = [
        call
        for call in client._request.call_args_list
        if call.args[0] == "POST" and call.args[1] == "/equity/orders/market"
    ]
    assert len(post_calls) == 1


def test_aud07_bootstrapper_loads_cached_reference_price(monkeypatch, tmp_path):
    # Given: un cache de prix canonique contenant SAP et aucun ordre existant
    price_cache = tmp_path / "prices.json"
    price_cache.write_text(json.dumps({"SAP": 250.5}), encoding="utf-8")
    monkeypatch.setenv("DATABASE_URL", "")
    monkeypatch.setenv("T212_PRICE_CACHE_PATH", str(price_cache))

    client = MagicMock()
    client.get_positions.return_value = []
    client.get_pending_orders.return_value = []
    client.get_instruments.return_value = [{"ticker": "SAPd_EQ", "currencyCode": "EUR"}]
    client.place_bootstrap_market_order.return_value = {"id": 1, "status": "PENDING"}
    resolver = Trading212TickerResolver(
        client, cache_paths=[str(tmp_path / "instruments.json")]
    )
    bootstrapper = Trading212Bootstrapper(client, resolver)

    # When: le bootstrap cible SAP
    placed = bootstrapper.bootstrap(assets=["SAP"])

    # Then: le prix de référence canonique est transmis pour le plafond notionnel
    assert placed == ["SAPd_EQ"]
    kwargs = client.place_bootstrap_market_order.call_args.kwargs
    assert kwargs["reference_price"] == Decimal("250.5")
    assert kwargs["max_quantity"] == bootstrapper.max_qty
    assert kwargs["max_notional"] == bootstrapper.max_notional


def test_aud07_bootstrap_rejects_quantity_and_notional_caps(monkeypatch):
    # Given: un client T212 configuré
    client = _make_t212_client(monkeypatch)
    client._request = MagicMock()

    # When/Then: la quantité dépasse le plafond
    with patch("backtest_engine.live.connection.get_redis_client", return_value=None):
        with pytest.raises(Trading212ExecutionError, match="exceeds configured cap"):
            client.place_bootstrap_market_order(
                "SAPd_EQ",
                Decimal("2"),
                max_quantity=Decimal("1"),
                reference_price=Decimal("100"),
                max_notional=Decimal("500"),
            )

        # When/Then: le notionnel dépasse le plafond
        with pytest.raises(Trading212ExecutionError, match="exceeds configured cap"):
            client.place_bootstrap_market_order(
                "SAPd_EQ",
                Decimal("0.1"),
                max_quantity=Decimal("1"),
                reference_price=Decimal("100"),
                max_notional=Decimal("5"),
            )
    client._request.assert_not_called()


def test_aud07_bootstrap_fails_closed_without_currency(monkeypatch):
    # Given: devise instrument introuvable dans le cache
    client = _make_t212_client(monkeypatch)
    client._get_instrument_currency = MagicMock(return_value=None)
    client._request = MagicMock()

    # When/Then: l'ordre de bootstrap est refusé
    with patch("backtest_engine.live.connection.get_redis_client", return_value=None):
        with pytest.raises(Trading212ExecutionError, match="Unable to verify instrument currency"):
            client.place_bootstrap_market_order(
                "SAPd_EQ",
                Decimal("0.01"),
                max_quantity=Decimal("1"),
                reference_price=Decimal("100"),
                max_notional=Decimal("5"),
            )
    client._request.assert_not_called()


# ── AUD-08 ─────────────────────────────────────────────────────────────
@pytest.mark.asyncio
async def test_aud08_prices_uses_single_mget_and_bearer(monkeypatch):
    # Given: un cache Redis contenant un prix JSON et une clé API ingestor
    import run_ingestor

    tickers = run_ingestor._PRICE_KEY_TICKERS
    expected_keys = [f"price:{ticker}" for ticker in tickers]
    values = [
        json.dumps({"price": "185.5", "timestamp": "2026-01-01T00:00:00+00:00"})
        if key == "price:sap"
        else None
        for key in expected_keys
    ]
    fake_redis = MagicMock()
    fake_redis.mget.return_value = values
    monkeypatch.setenv("INGESTOR_API_KEY", "ingestor-secret")

    # When: l'endpoint authentifié lit les prix
    with patch("run_ingestor.get_redis_client", return_value=fake_redis):
        result = await run_ingestor.get_prices(_request_with_auth("ingestor-secret"))

    # Then: un seul MGET, JSON désérialisé, aucune commande KEYS/GET
    assert result == {"sap": 185.5}
    fake_redis.mget.assert_called_once()
    passed_keys = fake_redis.mget.call_args.args[0]
    assert passed_keys == expected_keys
    assert all(key.startswith("price:") for key in passed_keys)
    fake_redis.keys.assert_not_called()
    fake_redis.get.assert_not_called()


@pytest.mark.asyncio
async def test_aud08_prices_falls_back_to_asyncpg_on_invalid_redis_json(monkeypatch):
    # Given: Redis renvoie des valeurs non JSON et PostgreSQL contient le prix
    import run_ingestor

    fake_redis = MagicMock()
    fake_redis.mget.return_value = ["not-json"] * len(run_ingestor._PRICE_KEY_TICKERS)
    conn = MagicMock()
    conn.fetch = AsyncMock(return_value=[("SAP", Decimal("185.5"))])
    pool = MagicMock()
    pool.acquire = MagicMock(return_value=_AsyncAcquireContext(conn))
    monkeypatch.setenv("INGESTOR_API_KEY", "ingestor-secret")
    monkeypatch.setenv("DATABASE_URL", "postgresql://mock")

    # When: l'endpoint bascule sur asyncpg
    with (
        patch("run_ingestor.get_redis_client", return_value=fake_redis),
        patch("run_ingestor.get_async_pool", AsyncMock(return_value=pool)),
    ):
        result = await run_ingestor.get_prices(_request_with_auth("ingestor-secret"))

    # Then: les tickers DB sont normalisés en minuscules
    assert result == {"sap": 185.5}
    conn.fetch.assert_awaited_once_with("SELECT ticker, price FROM live_prices")


@pytest.mark.asyncio
@pytest.mark.parametrize("token,expected_status", [(None, 401), ("wrong", 401)])
async def test_aud08_prices_rejects_unauthorized_access(monkeypatch, token, expected_status):
    # Given: la clé API est configurée
    import run_ingestor
    from fastapi import HTTPException

    monkeypatch.setenv("INGESTOR_API_KEY", "ingestor-secret")

    # When/Then: requête sans jeton ou avec mauvais jeton rejetée
    with pytest.raises(HTTPException) as exc_info:
        await run_ingestor.get_prices(_request_with_auth(token))
    assert exc_info.value.status_code == expected_status


@pytest.mark.asyncio
async def test_aud08_prices_fails_closed_without_ingestor_key(monkeypatch):
    # Given: aucune clé API ingestor configurée
    import run_ingestor
    from fastapi import HTTPException

    monkeypatch.setenv("INGESTOR_API_KEY", "")

    # When/Then: l'endpoint refuse de servir les prix
    with pytest.raises(HTTPException) as exc_info:
        await run_ingestor.get_prices(_request_with_auth("anything"))
    assert exc_info.value.status_code == 503


# ── AUD-09 ─────────────────────────────────────────────────────────────
def test_aud09_ingestor_batches_sql_and_commits_before_redis(monkeypatch, tmp_path):
    # Given: une base configurée, un marché ouvert et deux prix
    monkeypatch.setenv("DATABASE_URL", "")
    cache_path = tmp_path / "prices.json"
    ingestor = Trading212PriceIngestor(MagicMock(), cache_path=str(cache_path))
    ingestor._is_market_open = MagicMock(return_value=True)

    log: list = []
    conn = _FakeDBConn(log)
    fake_redis = MagicMock()
    fake_pipeline = MagicMock()
    fake_redis.pipeline.return_value = fake_pipeline
    monkeypatch.setenv("DATABASE_URL", "postgresql://mock")

    # When: le cache est écrit
    with (
        patch(
            "backtest_engine.live.trading212.ingestor.get_db_connection",
            return_value=conn,
        ),
        patch(
            "backtest_engine.live.trading212.ingestor.get_redis_client",
            return_value=fake_redis,
        ),
    ):
        ingestor._write_cache({"SAP": "185.5", "ZEAL.CO": "25.2"})

    # Then: deux executemany, un commit, puis publication Redis canonique
    executemany_calls = [entry for entry in log if entry[0] == "executemany"]
    assert len(executemany_calls) == 2
    assert [entry[0] for entry in log].count("commit") == 1
    prices_params = executemany_calls[0][2]
    assert prices_params == [
        ("sap", Decimal("185.5")),
        ("zeal.co", Decimal("25.2")),
    ]
    fake_redis.pipeline.assert_called_once()
    assert fake_pipeline.set.call_count == 2
    published_keys = [call.args[0] for call in fake_pipeline.set.call_args_list]
    assert published_keys == ["price:sap", "price:zeal.co"]
    payload = json.loads(fake_pipeline.set.call_args_list[0].args[1])
    assert Decimal(payload["price"]) == Decimal("185.5")
    assert json.loads(cache_path.read_text(encoding="utf-8")) == {
        "sap": 185.5,
        "zeal.co": 25.2,
    }


def test_aud09_ingestor_redis_only_mode_publishes_without_db(monkeypatch, tmp_path):
    # Given: DATABASE_URL vide et marché ouvert
    monkeypatch.setenv("DATABASE_URL", "")
    ingestor = Trading212PriceIngestor(
        MagicMock(), cache_path=str(tmp_path / "prices.json")
    )
    ingestor._is_market_open = MagicMock(return_value=True)
    fake_redis = MagicMock()
    fake_pipeline = MagicMock()
    fake_redis.pipeline.return_value = fake_pipeline

    # When: le cache est écrit
    with (
        patch(
            "backtest_engine.live.trading212.ingestor.get_db_connection"
        ) as mock_db,
        patch(
            "backtest_engine.live.trading212.ingestor.get_redis_client",
            return_value=fake_redis,
        ),
    ):
        ingestor._write_cache({"SAP": Decimal("185.5")})

    # Then: aucune DB ouverte, Redis publié
    mock_db.assert_not_called()
    fake_pipeline.set.assert_called_once_with(
        "price:sap",
        json.dumps(
            {
                "price": "185.5",
                "timestamp": fake_pipeline.set.call_args.args[1]
                and json.loads(fake_pipeline.set.call_args.args[1])["timestamp"],
            }
        ),
        ex=180,
    )


def test_aud09_ingestor_market_closed_skips_all_writes(monkeypatch, tmp_path):
    # Given: marché fermé et base/Redis disponibles
    monkeypatch.setenv("DATABASE_URL", "")
    cache_path = tmp_path / "prices.json"
    ingestor = Trading212PriceIngestor(MagicMock(), cache_path=str(cache_path))
    ingestor._is_market_open = MagicMock(return_value=False)
    fake_redis = MagicMock()
    monkeypatch.setenv("DATABASE_URL", "postgresql://mock")

    # When: un prix est reçu hors séance
    with (
        patch(
            "backtest_engine.live.trading212.ingestor.get_db_connection"
        ) as mock_db,
        patch(
            "backtest_engine.live.trading212.ingestor.get_redis_client",
            return_value=fake_redis,
        ),
    ):
        ingestor._write_cache({"SAP": Decimal("185.5")})

    # Then: aucune écriture DB, Redis ou disque
    mock_db.assert_not_called()
    fake_redis.pipeline.assert_not_called()
    assert not cache_path.exists()


def test_aud09_ingestor_db_failure_does_not_publish_redis(monkeypatch, tmp_path):
    # Given: le commit PostgreSQL échoue
    monkeypatch.setenv("DATABASE_URL", "")
    ingestor = Trading212PriceIngestor(
        MagicMock(), cache_path=str(tmp_path / "prices.json")
    )
    ingestor._is_market_open = MagicMock(return_value=True)
    conn = _FakeDBConn([], commit_error=RuntimeError("commit failed"))
    fake_redis = MagicMock()
    monkeypatch.setenv("DATABASE_URL", "postgresql://mock")

    # When: le cache est écrit
    with (
        patch(
            "backtest_engine.live.trading212.ingestor.get_db_connection",
            return_value=conn,
        ),
        patch(
            "backtest_engine.live.trading212.ingestor.get_redis_client",
            return_value=fake_redis,
        ),
    ):
        ingestor._write_cache({"SAP": Decimal("185.5")})

    # Then: le staging Redis est strictement évité
    fake_redis.pipeline.assert_not_called()


# ── AUD-10 ─────────────────────────────────────────────────────────────
def test_aud10_ptc_exempts_reducing_exposure_and_enforces_collar(monkeypatch):
    # Given: une position représentant 40 % du NAV et un PTC standard
    ptc = PreTradeController(
        max_trade_pct_nav=Decimal("0.10"),
        max_asset_pct_nav=Decimal("0.30"),
        price_collar_pct=Decimal("0.03"),
    )

    # When/Then: un ordre strictement réducteur passe même avec une exposition initiale > 30 %
    ptc.check_limits(
        ticker="SAP",
        quantity=Decimal("-10"),
        price=Decimal("90"),
        current_nav=Decimal("10000"),
        current_position_qty=Decimal("40"),
        reference_price=Decimal("100"),
    )

    # When/Then: un ordre non réducteur qui dépasse 30 % d'exposition est rejeté
    with pytest.raises(PreTradeControlError, match="Notional Exposure Limit Violated"):
        ptc.check_limits(
            ticker="SAP",
            quantity=Decimal("5"),
            price=Decimal("90"),
            current_nav=Decimal("10000"),
            current_position_qty=Decimal("30"),
            reference_price=Decimal("90"),
        )

    # When/Then: un écart de prix > 3 % est rejeté par le collar
    with pytest.raises(PreTradeControlError, match="Price Collar Violated"):
        ptc.check_limits(
            ticker="SAP",
            quantity=Decimal("1"),
            price=Decimal("104"),
            current_nav=Decimal("100000"),
            current_position_qty=Decimal("0"),
            reference_price=Decimal("100"),
        )

    # When/Then: l'absence de prix de référence indépendant est refusée
    with pytest.raises(PreTradeControlError, match="Fresh independent reference price"):
        ptc.check_limits(
            ticker="SAP",
            quantity=Decimal("1"),
            price=Decimal("100"),
            current_nav=Decimal("100000"),
            current_position_qty=Decimal("0"),
            reference_price=None,
        )

    # When/Then: Decimal("0") explicite n'est pas remplacé par la valeur d'environnement
    monkeypatch.setenv("PTC_MAX_TRADE_PCT_NAV", "0.5")
    ptc_zero = PreTradeController(
        max_trade_pct_nav=Decimal("0"),
        max_asset_pct_nav=Decimal("1"),
        price_collar_pct=Decimal("1"),
    )
    with pytest.raises(PreTradeControlError, match="Volumetric Limit Violated"):
        ptc_zero.check_limits(
            ticker="SAP",
            quantity=Decimal("1"),
            price=Decimal("100"),
            current_nav=Decimal("10000"),
            current_position_qty=Decimal("0"),
            reference_price=Decimal("100"),
        )


def test_aud10_client_risk_context_aggregates_positions(monkeypatch):
    # Given: trois requêtes DB séquentielles NAV/prix/somme qty
    client = _make_t212_client(monkeypatch)
    executed: list[str] = []
    fetch_values = iter(
        [
            (Decimal("10000"),),
            (Decimal("100"),),
            (Decimal("15"),),
        ]
    )

    class _Cursor:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def execute(self, sql, params=None):
            executed.append(sql)

        def fetchone(self):
            return next(fetch_values)

    class _Conn:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def cursor(self):
            return _Cursor()

    # When: le contexte de risque est relu depuis la DB
    with patch(
        "backtest_engine.live.connection.get_db_connection", return_value=_Conn()
    ):
        nav, price, qty = client._lookup_risk_context_from_db("SAPd_EQ")

    # Then: la quantité est agrégée par SUM et le prix de référence manquant est refusé
    assert (nav, price, qty) == (Decimal("10000"), Decimal("100"), Decimal("15"))
    assert any("COALESCE(SUM(qty), 0)" in sql for sql in executed)

    client._request = MagicMock()
    with patch("backtest_engine.live.connection.get_redis_client", return_value=None):
        with pytest.raises(PreTradeControlError, match="Fresh independent reference price"):
            client.place_market_order(
                "SAPd_EQ",
                Decimal("1"),
                current_nav=Decimal("10000"),
                price=Decimal("100"),
                current_position_qty=Decimal("0"),
                reference_price=None,
            )
    client._request.assert_not_called()


# ── AUD-12 ─────────────────────────────────────────────────────────────
def test_aud12_partial_orphan_buy_first_sort_and_group_case():
    # Given: un SELL 10 et un BUY 6 au même timestamp, saisis dans le désordre
    t0 = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
    transactions = [
        Transaction(t0, "NVO", "strat", "SELL", Decimal("10"), Decimal("120"), Decimal("1200")),
        Transaction(t0, "nvo", "strat", "BUY", Decimal("6"), Decimal("100"), Decimal("600")),
    ]

    # When: l'appariement FIFO est exécuté
    pairing = pair_trades_fifo(transactions)

    # Then: BUY est traité avant SELL, le trade porte sur 6 et l'orphelin sur 4
    assert len(pairing.trades) == 1
    trade = pairing.trades[0]
    assert trade.qty == Decimal("6")
    assert trade.gross_pnl == Decimal("120.000000")
    assert len(pairing.orphans) == 1
    orphan = pairing.orphans[0]
    assert orphan.qty == Decimal("4")
    assert orphan.price == Decimal("120")
    grouped = group_by_setup(pairing.trades)
    assert ("nvo", "strat") in grouped


def test_aud12_unsupported_action_raises_value_error():
    # Given: une transaction avec une action inconnue
    t0 = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
    tx = Transaction(t0, "NVO", "strat", "DIVIDEND", Decimal("1"), Decimal("1"), Decimal("1"))

    # When/Then: la validation rejette explicitement l'action
    with pytest.raises(ValueError, match="Unsupported transaction action"):
        pair_trades_fifo([tx])


def test_aud12_sell_without_buy_is_full_orphan():
    # Given: une vente sans aucun lot acheteur
    t0 = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
    tx = Transaction(t0, "NVO", "strat", "SELL", Decimal("3"), Decimal("10"), Decimal("30"))

    # When: l'appariement FIFO est exécuté
    pairing = pair_trades_fifo([tx])

    # Then: aucun trade n'est fabriqué et l'orphelin est signalé
    assert pairing.trades == []
    assert len(pairing.orphans) == 1
    assert pairing.orphans[0].qty == Decimal("3")


# ── AUD-13 ─────────────────────────────────────────────────────────────
def test_aud13_sync_failover_is_idempotent_under_concurrency():
    # Given: primaire en panne et secondaire sain
    primary = MagicMock()
    secondary = MagicMock()
    barrier = threading.Barrier(2)

    def failing_get(*args, **kwargs):
        barrier.wait(timeout=2)
        raise redis.exceptions.ConnectionError("primary down")

    primary.get.side_effect = failing_get
    secondary.ping.return_value = True
    secondary.get.return_value = "ok"

    # When: deux threads échouent simultanément sur le primaire
    with patch("redis.Redis.from_url", side_effect=[primary, secondary]):
        client = FailoverRedisClient("redis://primary", "redis://secondary")
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: client.get("key"), range(2)))

    # Then: un seul failover, les deux appels réussissent sur le secondaire
    assert results == ["ok", "ok"]
    assert client._is_failed_over is True
    assert client._active_client is secondary
    assert secondary.ping.call_count == 1


def test_aud13_sync_secondary_ping_failure_keeps_primary():
    # Given: primaire en panne et secondaire également mort
    primary = MagicMock()
    primary.get.side_effect = redis.exceptions.ConnectionError("primary down")
    secondary = MagicMock()
    secondary.ping.side_effect = redis.exceptions.ConnectionError("secondary down")

    # When/Then: l'appel échoue sans basculer l'état
    with patch("redis.Redis.from_url", side_effect=[primary, secondary]):
        client = FailoverRedisClient("redis://primary", "redis://secondary")
        with pytest.raises(redis.exceptions.ConnectionError):
            client.get("key")
    assert client._is_failed_over is False
    assert client._active_client is primary
    secondary.get.assert_not_called()


@pytest.mark.asyncio
async def test_aud13_async_failover_uses_secondary():
    # Given: un client async primaire en panne et secondaire sain
    primary = MagicMock()
    primary.get = AsyncMock(side_effect=RedisConnectionError("primary down"))
    secondary = MagicMock()
    secondary.ping = AsyncMock(return_value=True)
    secondary.get = AsyncMock(return_value="ok")
    secondary.aclose = AsyncMock()
    primary.aclose = AsyncMock()

    with patch(
        "backtest_engine.live.connection._build_async_redis_client",
        side_effect=[primary, secondary],
    ):
        client = AsyncFailoverRedisClient("redis://primary", "redis://secondary")

    # When: get déclenche le failover
    result = await client.get("key")

    # Then: la bascule est persistée et l'appel rejoué sur le secondaire
    assert result == "ok"
    assert client._is_failed_over is True
    assert client._active_client is secondary


@pytest.mark.asyncio
async def test_aud13_async_secondary_ping_failure_keeps_primary():
    # Given: primaire et secondaire async en panne
    primary = MagicMock()
    primary.get = AsyncMock(side_effect=RedisConnectionError("primary down"))
    secondary = MagicMock()
    secondary.ping = AsyncMock(side_effect=RedisConnectionError("secondary down"))
    secondary.get = AsyncMock()
    primary.aclose = AsyncMock()
    secondary.aclose = AsyncMock()

    with patch(
        "backtest_engine.live.connection._build_async_redis_client",
        side_effect=[primary, secondary],
    ):
        client = AsyncFailoverRedisClient("redis://primary", "redis://secondary")

    # When/Then: l'erreur remonte sans marquer une bascule invalide
    with pytest.raises(RedisConnectionError):
        await client.get("key")
    assert client._is_failed_over is False
    assert client._active_client is primary
    secondary.get.assert_not_awaited()


def test_aud13_redis_mtls_kwargs_support_secondary_credentials(monkeypatch):
    # Given: des certificats et identifiants distincts pour le secondaire
    monkeypatch.setenv("REDIS_USER", "primary-user")
    monkeypatch.setenv("REDIS_PASSWORD", "primary-pass")
    monkeypatch.setenv("REDIS_SSL_CERT", "primary.crt")
    monkeypatch.setenv("REDIS_SSL_KEY", "primary.key")
    monkeypatch.setenv("REDIS_SSL_CA", "primary.ca")
    monkeypatch.setenv("REDIS_USER_2", "secondary-user")
    monkeypatch.setenv("REDIS_PASSWORD_2", "secondary-pass")
    monkeypatch.setenv("REDIS_SSL_CERT_2", "secondary.crt")
    monkeypatch.setenv("REDIS_SSL_KEY_2", "secondary.key")
    monkeypatch.setenv("REDIS_SSL_CA_2", "secondary.ca")

    # When: les kwargs des deux clients sont construits
    primary_kwargs = _redis_connection_kwargs("rediss://primary", async_client=True)
    secondary_kwargs = _redis_connection_kwargs(
        "rediss://secondary", secondary=True, async_client=True
    )

    # Then: chaque instance reçoit ses propres secrets et certificats
    assert primary_kwargs["username"] == "primary-user"
    assert primary_kwargs["ssl_certfile"] == "primary.crt"
    assert primary_kwargs["ssl_ca_certs"] == "primary.ca"
    assert secondary_kwargs["username"] == "secondary-user"
    assert secondary_kwargs["password"] == "secondary-pass"
    assert secondary_kwargs["ssl_certfile"] == "secondary.crt"
    assert secondary_kwargs["ssl_keyfile"] == "secondary.key"
    assert secondary_kwargs["ssl_ca_certs"] == "secondary.ca"
    assert secondary_kwargs["ssl_cert_reqs"] == "required"


def test_aud13_asyncpg_verify_full_preserves_hostname_check(monkeypatch):
    # Given: mTLS configuré et sslmode=verify-full
    monkeypatch.setenv("DB_SSL_CERT", "client.crt")
    monkeypatch.setenv("DB_SSL_KEY", "client.key")
    monkeypatch.setenv("DB_SSL_CA", "ca.crt")

    # When: le contexte SSL asyncpg est construit
    with (
        patch("ssl.SSLContext.load_cert_chain"),
        patch("ssl.SSLContext.load_verify_locations"),
    ):
        ctx = _build_asyncpg_ssl(
            "postgresql://host/db?sslmode=verify-full"
        )

    # Then: la vérification du nom d'hôte reste active
    assert ctx.check_hostname is True


# ── AUD-16 ─────────────────────────────────────────────────────────────
def test_aud16_throttle_is_per_endpoint_and_sleeps_outside_lock(monkeypatch):
    # Given: une horloge monotone figée et un client T212
    client = _make_t212_client(monkeypatch)
    client._endpoint_delays = {
        "/equity/orders/market": 2.0,
        "/equity/positions": 1.0,
    }
    sleeps: list[tuple[float, bool]] = []
    monkeypatch.setattr(
        "backtest_engine.live.trading212.client.time.monotonic", lambda: 100.0
    )

    def fake_sleep(seconds: float) -> None:
        lock_was_free = client._throttle_lock.acquire(blocking=False)
        if lock_was_free:
            client._throttle_lock.release()
        sleeps.append((seconds, not lock_was_free))

    monkeypatch.setattr("backtest_engine.live.trading212.client.time.sleep", fake_sleep)

    # When: le même endpoint est appelé deux fois puis un autre endpoint
    client._throttle("/equity/orders/market")
    client._throttle("/equity/orders/market")
    client._throttle("/equity/positions")

    # Then: seul le second appel attend, et le verrou est libre pendant le sleep
    assert sleeps == [(2.0, False)]


def test_aud16_currency_guard_is_fail_closed_without_metadata_fetch(monkeypatch):
    # Given: cache devise absent puis devise USD
    client = _make_t212_client(monkeypatch)
    client._get_instrument_currency = MagicMock(return_value=None)
    client.get_instruments = MagicMock()

    # When/Then: le chemin d'ordre refuse sans appeler get_instruments
    with patch("backtest_engine.live.connection.get_redis_client", return_value=None):
        with pytest.raises(Trading212ExecutionError, match="Unable to verify instrument currency"):
            client.place_market_order(
                "SAPd_EQ",
                Decimal("1"),
                current_nav=Decimal("10000"),
                price=Decimal("100"),
                current_position_qty=Decimal("0"),
                reference_price=Decimal("100"),
            )
    client.get_instruments.assert_not_called()

    # When/Then: une devise différente du compte est rejetée
    client._get_instrument_currency.return_value = "USD"
    with patch("backtest_engine.live.connection.get_redis_client", return_value=None):
        with pytest.raises(Trading212ExecutionError, match="Currency mismatch"):
            client.place_market_order(
                "SAPd_EQ",
                Decimal("1"),
                current_nav=Decimal("10000"),
                price=Decimal("100"),
                current_position_qty=Decimal("0"),
                reference_price=Decimal("100"),
            )


def test_aud16_atomic_cache_and_redacted_logs(tmp_path, caplog):
    # Given: un cache exchanges et des URLs Redis contenant des secrets
    cache_path = tmp_path / "exchanges.json"

    # When: le cache est écrit atomiquement
    saved_path = save_exchanges_cache([{"id": 1}], cache_path=str(cache_path))

    # Then: aucun fichier temporaire fixe ne subsiste et l'URL est expurgée
    assert saved_path == str(cache_path)
    assert cache_path.exists()
    assert list(tmp_path.glob("*.tmp")) == []
    assert redact_url("redis://user:secret@host:6379/0?token=abc") == "redis://host:6379"

    primary = MagicMock()
    primary.get.side_effect = redis.exceptions.ConnectionError("down")
    secondary = MagicMock()
    secondary.ping.return_value = True
    secondary.get.return_value = "ok"
    with caplog.at_level(logging.WARNING):
        with patch("redis.Redis.from_url", side_effect=[primary, secondary]):
            failover = FailoverRedisClient(
                "redis://user:primary-secret@primary:6379/0",
                "rediss://user:secondary-secret@secondary:6379/0",
            )
            failover.get("key")
    assert "primary-secret" not in caplog.text
    assert "secondary-secret" not in caplog.text
    assert "primary:6379" in caplog.text


def test_aud16_dockerfile_runs_as_non_root():
    # Given: le Dockerfile du dépôt
    text = Path("Dockerfile").read_text(encoding="utf-8")

    # When/Then: un utilisateur applicatif non-root est créé et activé
    assert "useradd" in text
    assert "USER appuser" in text


# ── AUD-22 ─────────────────────────────────────────────────────────────
def test_aud22_routing_disabled_never_overwrites_paper_cash(monkeypatch):
    # Given: routage désactivé et client T212 actif
    monkeypatch.setenv("T212_PAPER_ROUTING_ENABLED", "false")
    conn = MagicMock()
    cursor = conn.cursor.return_value.__enter__.return_value
    cursor.fetchone.return_value = (Decimal("1234.56"),)
    cursor.fetchall.return_value = []
    mock_t212 = MagicMock()
    mock_t212.get_account_summary.return_value = {
        "cash": {"availableToTrade": 99999.0},
        "totalValue": 99999.0,
    }
    executor = SignalExecutor(t212_client=mock_t212)

    # When: la NAV est recalculée
    with patch("backtest_engine.live.connection.get_redis_client", return_value=None):
        executor.update_portfolio_nav(conn)

    # Then: le solde broker n'est ni lu ni écrit, la NAV reste le cash paper
    mock_t212.get_account_summary.assert_not_called()
    assert not any(
        "UPDATE paper_portfolio_balance SET paper_cash_balance" in call.args[0]
        for call in cursor.execute.call_args_list
    )
    nav_calls = [
        call
        for call in cursor.execute.call_args_list
        if "UPDATE paper_portfolio_balance SET total_nav" in call.args[0]
    ]
    assert len(nav_calls) == 1
    assert nav_calls[0].args[1][0] == Decimal("1234.56")


def test_aud22_routing_enabled_syncs_broker_cash_with_lock(monkeypatch):
    # Given: routage activé et solde broker disponible
    monkeypatch.setenv("T212_PAPER_ROUTING_ENABLED", "true")
    conn = MagicMock()
    cursor = conn.cursor.return_value.__enter__.return_value
    cursor.fetchone.return_value = (Decimal("100"),)
    cursor.fetchall.return_value = []
    mock_t212 = MagicMock()
    mock_t212.get_account_summary.return_value = {
        "cash": {"availableToTrade": 500.0},
        "totalValue": 500.0,
    }
    executor = SignalExecutor(t212_client=mock_t212)

    # When: la NAV est recalculée
    with patch("backtest_engine.live.connection.get_redis_client", return_value=None):
        executor.update_portfolio_nav(conn)

    # Then: lecture verrouillée puis écriture du solde broker
    select_sqls = [call.args[0] for call in cursor.execute.call_args_list]
    assert any("FOR UPDATE" in sql and "paper_cash_balance" in sql for sql in select_sqls)
    cash_calls = [
        call
        for call in cursor.execute.call_args_list
        if "UPDATE paper_portfolio_balance SET paper_cash_balance" in call.args[0]
    ]
    assert len(cash_calls) == 1
    assert cash_calls[0].args[1][0] == Decimal("500.0")


def test_aud22_routing_api_failure_keeps_paper_cash(monkeypatch):
    # Given: routage activé mais API T212 en erreur réseau
    monkeypatch.setenv("T212_PAPER_ROUTING_ENABLED", "true")
    conn = MagicMock()
    cursor = conn.cursor.return_value.__enter__.return_value
    cursor.fetchone.return_value = (Decimal("777"),)
    cursor.fetchall.return_value = []
    mock_t212 = MagicMock()
    mock_t212.get_account_summary.side_effect = requests.exceptions.RequestException(
        "down"
    )
    executor = SignalExecutor(t212_client=mock_t212)

    # When: la NAV est recalculée
    with patch("backtest_engine.live.connection.get_redis_client", return_value=None):
        executor.update_portfolio_nav(conn)

    # Then: le cash paper n'est pas écrasé
    assert not any(
        "UPDATE paper_portfolio_balance SET paper_cash_balance" in call.args[0]
        for call in cursor.execute.call_args_list
    )
    nav_calls = [
        call
        for call in cursor.execute.call_args_list
        if "UPDATE paper_portfolio_balance SET total_nav" in call.args[0]
    ]
    assert len(nav_calls) == 1
    assert nav_calls[0].args[1][0] == Decimal("777")


# ── AUD-23 ─────────────────────────────────────────────────────────────
def test_aud23_strategy_cache_key_depends_on_params():
    # Given: un exécuteur et des paramètres SL/TP
    executor = SignalExecutor()
    params = {"stop_loss_pct": 0.02, "take_profit_pct": 0.04}
    reordered = {"take_profit_pct": 0.04, "stop_loss_pct": 0.02}
    changed = {"stop_loss_pct": 0.05, "take_profit_pct": 0.04}

    # When: les clés de cache sont construites
    key_initial = executor._build_strategy_cache_key("strat", "SAP", "5m", params)
    key_reordered = executor._build_strategy_cache_key("strat", "sap", "5m", reordered)
    key_changed = executor._build_strategy_cache_key("strat", "SAP", "5m", changed)

    # Then: même signature normalisée, clé différente dès qu'un paramètre change
    assert key_initial == key_reordered
    assert key_initial != key_changed
    assert key_initial[1] == "sap"


def test_aud23_live_bar_is_coherent_and_exit_rules_reset_per_position():
    # Given: une bougie clôturée et deux prix live extrêmes
    bar = pd.Series({"open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0})

    # When: les barres live sont construites
    live_up = SignalExecutor._build_live_bar(bar, Decimal("105"))
    live_down = SignalExecutor._build_live_bar(bar, Decimal("90"))

    # Then: high/low englobent le close live sans incohérence OHLC
    assert live_up["close"] == 105.0
    assert live_up["high"] >= max(live_up["open"], live_up["close"])
    assert live_up["low"] <= min(live_up["open"], live_up["close"])
    assert live_down["close"] == 90.0
    assert live_down["low"] == 90.0
    assert live_down["high"] >= max(live_down["open"], live_down["close"])

    # When: les règles sont évaluées deux fois pour la même position puis une nouvelle
    executor = SignalExecutor()
    broker = MagicMock()
    orchestrator = MagicMock()
    broker.exit_orchestrator = orchestrator
    key = ("strat", "sap", "5m", "sig")
    first = executor._maybe_reset_exit_rules(key, 10, broker)
    second = executor._maybe_reset_exit_rules(key, 10, broker)
    third = executor._maybe_reset_exit_rules(key, 11, broker)

    # Then: reset unique par identifiant de position
    assert (first, second, third) == (True, False, True)
    assert orchestrator.reset.call_count == 2


# ── AUD-24 ─────────────────────────────────────────────────────────────
def test_aud24_aggregate_positions_across_strategies():
    # Given: plusieurs positions sur le même actif et une autre sur un autre actif
    executor = SignalExecutor()
    active_positions = {
        ("sap", "strat-a", "5m"): (1, Decimal("2"), Decimal("100")),
        ("sap", "strat-b", "15m"): (2, Decimal("3"), Decimal("110")),
        ("nvo", "strat-a", "5m"): (3, Decimal("7"), Decimal("50")),
    }

    # When: la quantité est agrégée par actif
    sap_qty = executor._aggregate_asset_qty(active_positions, "SAP")

    # Then: seules les positions SAP sont additionnées
    assert sap_qty == Decimal("5")


def test_aud24_kill_switch_pre_order_block_reason_fails_closed():
    # Given: un Kill Switch actif, inactif, puis indisponible
    active = KillSwitchStatus(
        suspended=True,
        source="redis",
        reason="panic",
        event_id="e1",
        updated_at=None,
        distributed=True,
        healthy=True,
    )
    inactive = KillSwitchStatus(
        suspended=False,
        source="redis",
        reason=None,
        event_id="e2",
        updated_at=None,
        distributed=True,
        healthy=True,
    )

    # When/Then: actif bloque avec la raison
    with patch(
        "backtest_engine.live.kill_switch.get_kill_switch_status",
        return_value=active,
    ):
        assert "panic" in (SignalExecutor._kill_switch_block_reason() or "")

    # When/Then: inactif laisse passer
    with patch(
        "backtest_engine.live.kill_switch.get_kill_switch_status",
        return_value=inactive,
    ):
        assert SignalExecutor._kill_switch_block_reason() is None

    # When/Then: erreur de lecture => fail-closed
    with patch(
        "backtest_engine.live.kill_switch.get_kill_switch_status",
        side_effect=RuntimeError("redis error"),
    ):
        reason = SignalExecutor._kill_switch_block_reason()
    assert reason is not None
    assert "unavailable" in reason


def test_aud24_order_service_blocks_submission_when_kill_switch_suspended():
    # Given: un Kill Switch suspendu et un service d'ordre prêt à réserver
    client = MagicMock()
    service = OrderExecutionService(client)
    conn = MagicMock()
    cursor = conn.cursor.return_value.__enter__.return_value
    cursor.fetchone.side_effect = [
        None,  # open intent
        (Decimal("10000"), Decimal("10000")),  # balance
        (Decimal("0"),),  # aggregate qty
        (Decimal("0"),),  # reserved cash
    ]
    suspended = KillSwitchStatus(
        suspended=True,
        source="redis",
        reason="manual",
        event_id="e1",
        updated_at=None,
        distributed=True,
        healthy=True,
    )

    # When: l'ordre est soumis
    with patch(
        "backtest_engine.live.kill_switch.get_kill_switch_status",
        return_value=suspended,
    ):
        outcome = service.submit_order(
            conn,
            side="BUY",
            asset="SAP",
            broker_ticker="SAPd_EQ",
            strategy_name="strat",
            timeframe="5m",
            quantity=Decimal("1"),
            price=Decimal("100"),
            reference_price=Decimal("100"),
        )

    # Then: aucun appel broker et intent marqué FAILED
    assert outcome.status == "FAILED"
    assert "Kill Switch" in (outcome.error or "")
    client.place_market_order.assert_not_called()


# ── AUD-26 ─────────────────────────────────────────────────────────────
def test_aud26_metrics_separate_strategies_and_partial_orphan():
    # Given: deux stratégies sur le même actif et une vente partiellement orpheline
    t0 = datetime(2026, 1, 1, 1, 0, tzinfo=timezone.utc)
    tpre = t0 - timedelta(hours=1)
    txs = [
        {
            "id": 1, "asset": "nvo", "strategy_name": "s1", "timestamp": tpre,
            "action": "BUY", "qty": Decimal("6"), "price": Decimal("100"),
            "total_value": Decimal("600"),
        },
        {
            "id": 2, "asset": "nvo", "strategy_name": "s1",
            "timestamp": t0 + timedelta(minutes=10), "action": "SELL",
            "qty": Decimal("10"), "price": Decimal("120"),
            "total_value": Decimal("1200"),
        },
        {
            "id": 3, "asset": "nvo", "strategy_name": "s2",
            "timestamp": t0 + timedelta(minutes=20), "action": "BUY",
            "qty": Decimal("3"), "price": Decimal("50"), "total_value": Decimal("150"),
        },
        {
            "id": 4, "asset": "nvo", "strategy_name": "s2",
            "timestamp": t0 + timedelta(minutes=30), "action": "SELL",
            "qty": Decimal("3"), "price": Decimal("60"), "total_value": Decimal("180"),
        },
    ]
    candles = [
        _candle(t0, Decimal("110")),
        _candle(t0 + timedelta(minutes=40), Decimal("115")),
    ]

    # When: les métriques sont calculées hors thread
    result = _compute_performance_metrics_sync(Decimal("1000"), candles, txs)

    # Then: le FIFO sépare les stratégies et les orphelins ne créent pas de profit
    assert result["total_trades"] == 2
    assert result["orphan_sells_count"] == 1
    assert result["net_profit"] == 150.0


def test_aud26_equity_curve_aligns_window_opening_balance_and_buy_hold():
    # Given: un achat antérieur à la fenêtre et deux bougies
    t0 = datetime(2026, 1, 1, 1, 0, tzinfo=timezone.utc)
    tpre = t0 - timedelta(hours=1)
    txs = [
        {
            "id": 1, "asset": "nvo", "strategy_name": "s1", "timestamp": tpre,
            "action": "BUY", "qty": Decimal("1"), "price": Decimal("100"),
            "total_value": Decimal("100"),
        }
    ]
    candles = [
        _candle(t0, Decimal("110")),
        _candle(t0 + timedelta(minutes=1), Decimal("121")),
    ]

    # When: les métriques sont calculées
    result = _compute_performance_metrics_sync(Decimal("1000"), candles, txs)

    # Then: la courbe démarre avec cash 900 + 1*110 et buy-hold est ancré au 1er close
    assert [point["value"] for point in result["strategy_curve"]] == [1010.0, 1021.0]
    assert [point["value"] for point in result["buy_hold_curve"]] == [1000.0, 1100.0]


@pytest.mark.asyncio
async def test_aud26_update_config_invalidates_performance_cache():
    # Given: un config à mettre à jour et un cache Redis disponible
    app = FastAPI()
    app.include_router(paper_router)
    client = TestClient(app)

    mock_conn = AsyncMock()
    mock_conn.fetchrow = AsyncMock(return_value={"asset": "NVO", "indicator_params": {}})
    mock_conn.execute = AsyncMock(return_value="UPDATE 1")
    mock_conn.__aenter__ = AsyncMock(return_value=mock_conn)
    mock_conn.__aexit__ = AsyncMock(return_value=False)
    mock_tx = AsyncMock()
    mock_tx.__aenter__ = AsyncMock(return_value=None)
    mock_tx.__aexit__ = AsyncMock(return_value=False)
    mock_conn.transaction = MagicMock(return_value=mock_tx)
    mock_pool = AsyncMock()
    mock_pool.acquire = MagicMock(return_value=mock_conn)
    mock_redis = AsyncMock()

    payload = {
        "initial_capital": 2000,
        "initial_capital_bucket": 500,
        "max_capital_bucket": 1500,
        "max_entry_price": 50,
        "is_active": True,
    }

    # When: la configuration est modifiée
    with (
        patch("backtest_engine.live.paper_trading.api._get_pool", AsyncMock(return_value=mock_pool)),
        patch(
            "backtest_engine.live.connection.get_async_redis_client",
            return_value=mock_redis,
        ),
    ):
        response = client.put("/api/configs/1", json=payload)

    # Then: la clé de métriques de l'actif est invalidée
    assert response.status_code == 200
    mock_redis.delete.assert_awaited_once_with("perf_metrics:nvo")


def test_aud26_orphan_sell_never_creates_profit():
    # Given: une unique vente sans achat
    t0 = datetime(2026, 1, 1, 1, 0, tzinfo=timezone.utc)
    txs = [
        {
            "id": 1, "asset": "nvo", "strategy_name": "s1", "timestamp": t0,
            "action": "SELL", "qty": Decimal("10"), "price": Decimal("120"),
            "total_value": Decimal("1200"),
        }
    ]

    # When: les métriques sont calculées
    result = _compute_performance_metrics_sync(
        Decimal("1000"), [_candle(t0, Decimal("100"))], txs
    )

    # Then: profit nul et anomalie comptée
    assert result["total_trades"] == 0
    assert result["net_profit"] == 0.0
    assert result["orphan_sells_count"] == 1


# ── AUD-31 ─────────────────────────────────────────────────────────────
def test_aud31_partial_fill_is_normalized_without_second_post(monkeypatch):
    # Given: le broker renvoie FILLED avec seulement 1 action sur 2 exécutée
    client = _make_t212_client(monkeypatch)
    client._request = MagicMock(
        return_value=_mock_response(
            {
                "id": 12,
                "ticker": "SAPd_EQ",
                "status": "FILLED",
                "quantity": 2,
                "filledQuantity": 1,
                "fillPrice": 101,
            }
        )
    )

    # When: l'ordre est passé
    with patch("backtest_engine.live.connection.get_redis_client", return_value=None):
        result = client.place_market_order(
            "SAPd_EQ",
            Decimal("2"),
            current_nav=Decimal("10000"),
            price=Decimal("101"),
            current_position_qty=Decimal("0"),
            reference_price=Decimal("100"),
        )

    # Then: la quantité exécutée est 1, le reste 1, un seul POST
    assert result["status"] == "PARTIALLY_FILLED"
    assert result["filled_quantity"] == Decimal("1")
    assert result["quantity"] == Decimal("1")
    assert result["remaining_quantity"] == Decimal("1")
    post_calls = [
        call for call in client._request.call_args_list if call.args[0] == "POST"
    ]
    assert len(post_calls) == 1


def test_aud31_timeout_reconciles_partial_pending_order_without_retry(monkeypatch):
    # Given: un POST qui timeout mais un ordre partiellement rempli visible
    client = _make_t212_client(monkeypatch)
    started = datetime.now(timezone.utc).isoformat()
    calls = []

    def fake_request(method, endpoint, **kwargs):
        calls.append((method, endpoint))
        if method == "POST":
            raise requests.exceptions.Timeout("lost response")
        if endpoint == "/equity/orders":
            return _mock_response(
                [
                    {
                        "id": 77,
                        "ticker": "SAPd_EQ",
                        "side": "BUY",
                        "quantity": 2.0,
                        "status": "PARTIALLY_FILLED",
                        "filledQuantity": 1.0,
                        "fillPrice": 100.5,
                        "createdAt": started,
                    }
                ]
            )
        if endpoint == "/equity/history/orders":
            return _mock_response({"items": [], "nextPagePath": None})
        raise AssertionError((method, endpoint))

    client._request = MagicMock(side_effect=fake_request)

    # When: l'ordre est réconcilié
    with patch("backtest_engine.live.connection.get_redis_client", return_value=None):
        result = client.place_market_order(
            "SAPd_EQ",
            Decimal("2"),
            current_nav=Decimal("10000"),
            price=Decimal("100"),
            current_position_qty=Decimal("0"),
            reference_price=Decimal("99"),
        )

    # Then: statut partiel, reste 1, aucun second POST
    assert result["status"] == "PARTIALLY_FILLED"
    assert result["reconciled"] is True
    assert result["filled_quantity"] == Decimal("1.0")
    assert result["remaining_quantity"] == Decimal("1.0")
    assert sum(1 for method, _ in calls if method == "POST") == 1


def test_aud31_history_enrichment_fills_quantity_and_price(monkeypatch):
    # Given: une réponse partielle sans quantité ni prix exécuté
    client = _make_t212_client(monkeypatch)
    normalized = client._normalize_order_result(
        {"id": 9, "ticker": "SAPd_EQ", "status": "PARTIALLY_FILLED"},
        Decimal("2"),
        fallback_price=Decimal("100"),
    )
    client.find_order_by_id_history = MagicMock(
        return_value={"_fill_price": "99", "_fill_quantity": "1.5"}
    )

    # When: l'historique de l'ordre est interrogé
    enriched = client._enrich_fill_price(normalized)

    # Then: la quantité exécutée et le prix réel sont réconciliés
    assert enriched["filled_quantity"] == Decimal("1.5")
    assert enriched["remaining_quantity"] == Decimal("0.5")
    assert enriched["fill_price"] == Decimal("99")
    assert enriched["fill_price_is_estimate"] is False


def test_aud31_unresolved_timeout_is_uncertain_with_single_post(monkeypatch):
    # Given: un timeout sans aucun ordre correspondant côté broker
    client = _make_t212_client(monkeypatch)
    client._request = MagicMock(side_effect=requests.exceptions.Timeout("lost"))

    # When/Then: l'issue reste inconnue, jamais rejouée
    with patch("backtest_engine.live.connection.get_redis_client", return_value=None):
        with pytest.raises(Trading212OrderUncertainError):
            client.place_market_order(
                "SAPd_EQ",
                Decimal("1"),
                current_nav=Decimal("10000"),
                price=Decimal("100"),
                current_position_qty=Decimal("0"),
                reference_price=Decimal("100"),
            )
    post_calls = [call for call in client._request.call_args_list if call.args[0] == "POST"]
    assert len(post_calls) == 1


def test_aud31_multiple_matching_orders_are_ambiguous_and_uncertain(monkeypatch):
    # Given: un timeout et deux ordres brokers identiques candidats
    client = _make_t212_client(monkeypatch)
    started = datetime.now(timezone.utc).isoformat()

    def fake_request(method, endpoint, **kwargs):
        if method == "POST":
            raise requests.exceptions.Timeout("lost response")
        if endpoint == "/equity/orders":
            return _mock_response(
                [
                    {
                        "id": 1,
                        "ticker": "SAPd_EQ",
                        "side": "BUY",
                        "quantity": 1.0,
                        "status": "NEW",
                        "createdAt": started,
                    },
                    {
                        "id": 2,
                        "ticker": "SAPd_EQ",
                        "side": "BUY",
                        "quantity": 1.0,
                        "status": "NEW",
                        "createdAt": started,
                    },
                ]
            )
        if endpoint == "/equity/history/orders":
            return _mock_response({"items": [], "nextPagePath": None})
        raise AssertionError((method, endpoint))

    client._request = MagicMock(side_effect=fake_request)

    # When/Then: l'ambiguïté lève une erreur sans second POST
    with patch("backtest_engine.live.connection.get_redis_client", return_value=None):
        with pytest.raises(Trading212OrderUncertainError, match="Multiple broker orders"):
            client.place_market_order(
                "SAPd_EQ",
                Decimal("1"),
                current_nav=Decimal("10000"),
                price=Decimal("100"),
                current_position_qty=Decimal("0"),
                reference_price=Decimal("100"),
            )
    post_calls = [
        call
        for call in client._request.call_args_list
        if call.args[0] == "POST"
    ]
    assert len(post_calls) == 1


# ── AUD-32 ─────────────────────────────────────────────────────────────
def test_aud32_matching_environments_are_accepted(monkeypatch):
    # Given: T212_ENV et la variable legacy alignées
    monkeypatch.setenv("T212_ENV", "demo")
    monkeypatch.setenv("T212_INGESTOR_ENV", "demo")

    # When/Then: la résolution accepte l'environnement
    assert resolve_t212_env(enforce_ingestor_match=True) == "demo"


def test_aud32_divergent_environments_are_rejected(monkeypatch):
    # Given: un ingestor live face à un moteur demo
    monkeypatch.setenv("T212_ENV", "demo")
    monkeypatch.setenv("T212_INGESTOR_ENV", "live")

    # When/Then: le split-brain d'environnement est refusé
    with pytest.raises(Trading212FailsafeError, match="diverge"):
        resolve_t212_env(enforce_ingestor_match=True)

    # Given: une valeur T212_ENV hors domaine
    monkeypatch.setenv("T212_ENV", "liv")
    monkeypatch.setenv("T212_INGESTOR_ENV", "liv")

    # When/Then: la valeur invalide est refusée
    with pytest.raises(Trading212FailsafeError, match="invalid Trading 212 environment"):
        resolve_t212_env(enforce_ingestor_match=True)


# ── AUD-33 ─────────────────────────────────────────────────────────────
@pytest.mark.asyncio
async def test_aud33_suspend_cancels_orders_once_per_event_id():
    # Given: un listener armé d'un client T212 avec deux ordres pendants
    mock_t212 = MagicMock()
    mock_t212.get_pending_orders.return_value = [{"id": "1"}, {"orderId": "2"}]
    engine = MagicMock()
    engine.t212_client = mock_t212
    listener = KillSwitchListener(engine, redis_url="redis://primary")
    status = KillSwitchStatus(
        suspended=True,
        source="redis",
        reason="panic",
        event_id="evt-1",
        updated_at="2026-01-01T00:00:00+00:00",
        distributed=True,
        healthy=True,
    )

    # When: deux messages SUSPEND du même événement arrivent
    with patch(
        "backtest_engine.live.kill_switch.get_kill_switch_status_async",
        AsyncMock(return_value=status),
    ):
        await listener._handle_command("SUSPEND")
        await listener._handle_command("SUSPEND")

    # Then: les ordres sont annulés une seule fois
    mock_t212.get_pending_orders.assert_called_once()
    assert [call.args[0] for call in mock_t212.cancel_order.call_args_list] == ["1", "2"]

    # When: un nouvel événement SUSPEND arrive
    newer = KillSwitchStatus(
        suspended=True,
        source="redis",
        reason="panic",
        event_id="evt-2",
        updated_at="2026-01-01T00:01:00+00:00",
        distributed=True,
        healthy=True,
    )
    with patch(
        "backtest_engine.live.kill_switch.get_kill_switch_status_async",
        AsyncMock(return_value=newer),
    ):
        await listener._handle_command("SUSPEND")

    # Then: le nouvel événement déclenche une nouvelle annulation
    assert mock_t212.get_pending_orders.call_count == 2
    assert mock_t212.cancel_order.call_count == 4


@pytest.mark.asyncio
async def test_aud33_trigger_kill_echo_suspend_is_not_double_cancelled():
    # Given: un listener et un client T212 avec un ordre pendant
    mock_t212 = MagicMock()
    mock_t212.get_pending_orders.return_value = [{"id": "9"}]
    engine = MagicMock()
    engine.t212_client = mock_t212
    listener = KillSwitchListener(engine, redis_url="redis://primary")
    kill_status = KillSwitchStatus(
        suspended=True,
        source="redis_command",
        reason="Emergency KILL command",
        event_id="evt-kill",
        updated_at="2026-01-01T00:00:00+00:00",
        distributed=True,
        healthy=True,
    )

    # When: trigger_kill persiste l'état puis l'écho SUSPEND est reçu
    with (
        patch(
            "backtest_engine.live.kill_switch.suspend_trading",
            AsyncMock(return_value=kill_status),
        ),
        patch("backtest_engine.live.kill_switch._write_confirmation"),
    ):
        await listener.trigger_kill()
    with patch(
        "backtest_engine.live.kill_switch.get_kill_switch_status_async",
        AsyncMock(return_value=kill_status),
    ):
        await listener._handle_command("SUSPEND")

    # Then: une seule annulation a été émise
    mock_t212.get_pending_orders.assert_called_once()
    mock_t212.cancel_order.assert_called_once_with("9")


@pytest.mark.asyncio
async def test_aud33_listener_start_fails_closed_when_redis_unreachable(monkeypatch):
    # Given: Kill Switch distribué requis et aucun Redis joignable
    monkeypatch.setenv("REDIS_URL", "redis://primary")
    monkeypatch.setenv("KILL_SWITCH_REQUIRED", "true")
    engine = MagicMock()
    engine.t212_client = None
    listener = KillSwitchListener(engine, redis_url="redis://primary")

    # When/Then: le démarrage échoue
    with patch.object(listener, "_probe_redis", AsyncMock(return_value=False)):
        with pytest.raises(KillSwitchStateError, match="no Redis instance is reachable"):
            await listener.start()
    assert listener._listener_tasks == []


@pytest.mark.asyncio
async def test_aud33_listener_start_fails_closed_without_redis_url(monkeypatch):
    # Given: Kill Switch requis mais aucune URL configurée
    monkeypatch.delenv("REDIS_URL", raising=False)
    monkeypatch.delenv("REDIS_URL_2", raising=False)
    monkeypatch.setenv("KILL_SWITCH_REQUIRED", "true")
    listener = KillSwitchListener(MagicMock(), redis_url="")

    # When/Then: le démarrage échoue explicitement
    with pytest.raises(KillSwitchStateError, match="REDIS_URL is not configured"):
        await listener.start()


def test_aud33_status_fails_closed_when_redis_unavailable(monkeypatch):
    # Given: état distribué requis mais client Redis indisponible
    monkeypatch.setenv("REDIS_URL", "redis://primary")
    monkeypatch.setenv("KILL_SWITCH_REQUIRED", "true")

    # When: le statut est lu
    with patch(
        "backtest_engine.live.connection.get_redis_client", return_value=None
    ):
        status = get_kill_switch_status()

    # Then: trading suspendu et unhealthy
    assert status.suspended is True
    assert status.source == "redis_unavailable"
    assert status.healthy is False
    assert is_trading_suspended() is True


@pytest.mark.asyncio
async def test_aud33_cancel_failure_is_logged_and_other_orders_still_cancelled(caplog):
    # Given: deux ordres, le premier échoue à l'annulation
    mock_t212 = MagicMock()
    mock_t212.get_pending_orders.return_value = [{"id": "1"}, {"id": "2"}]
    mock_t212.cancel_order.side_effect = [RuntimeError("broker timeout"), None]
    engine = MagicMock()
    engine.t212_client = mock_t212
    listener = KillSwitchListener(engine, redis_url="redis://primary")
    status = KillSwitchStatus(
        suspended=True,
        source="redis",
        reason="panic",
        event_id="evt-err",
        updated_at=None,
        distributed=True,
        healthy=True,
    )

    # When: SUSPEND est traité
    with caplog.at_level(logging.CRITICAL):
        with patch(
            "backtest_engine.live.kill_switch.get_kill_switch_status_async",
            AsyncMock(return_value=status),
        ):
            await listener._handle_command("SUSPEND")

    # Then: l'échec est loggé et le second ordre est tout de même annulé
    assert mock_t212.cancel_order.call_count == 2
    assert "cancellation failure" in caplog.text


# ── Complément d'erreur AUD-24: statut Kill Switch indisponible côté service ──
def test_aud24_order_service_fails_closed_when_kill_switch_lookup_errors():
    # Given: le service d'ordre et une lecture Kill Switch qui explose
    client = MagicMock()
    service = OrderExecutionService(client)
    conn = MagicMock()
    cursor = conn.cursor.return_value.__enter__.return_value
    cursor.fetchone.side_effect = [
        None,
        (Decimal("10000"), Decimal("10000")),
        (Decimal("0"),),
        (Decimal("0"),),
    ]

    # When: l'ordre est soumis
    with patch(
        "backtest_engine.live.kill_switch.get_kill_switch_status",
        side_effect=RuntimeError("redis down"),
    ):
        outcome = service.submit_order(
            conn,
            side="BUY",
            asset="SAP",
            broker_ticker="SAPd_EQ",
            strategy_name="strat",
            timeframe="5m",
            quantity=Decimal("1"),
            price=Decimal("100"),
            reference_price=Decimal("100"),
        )

    # Then: fail-closed, aucun ordre broker
    assert outcome.status == "FAILED"
    assert "Kill Switch" in (outcome.error or "")
    client.place_market_order.assert_not_called()
