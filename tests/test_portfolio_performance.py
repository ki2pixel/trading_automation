"""Tests de la performance stratégie paper (réalisé + latent, base 2 400 €).

Table de perspectives (partitionnement d'équivalence / valeurs limites, charte §5.1) :

| Case ID | Input / Precondition | Perspective | Expected Result | Notes |
| :-- | :--- | :--- | :--- | :--- |
| TC-N-01 | BUY 300 EUR puis SELL 306 EUR, open PnL +2,50 EUR | Équivalence - nominal | Réalisé +6 EUR, total +8,50 EUR, perf 0,3542 % | Base 2 400 EUR |
| TC-N-02 | Transactions avant `reference_since` + transactions après | Équivalence - filtrage période | Seules les transactions >= seuil comptent | Seuil 26/07/2026 |
| TC-B-01 | Transaction exactement à `reference_since` | Limite - borne inclusive | Transaction incluse | Comparaison >= |
| TC-B-02 | Transaction 1 seconde avant `reference_since` | Limite - borne exclusive | Transaction exclue | Pas de fuite Phase 1 |
| TC-B-03 | Aucune transaction, open PnL 0 | Limite - vide | Tous les montants à 0, perf 0 | Pas de division par zéro |
| TC-B-04 | BUY sans SELL, open PnL négatif | Limite - position ouverte | Réalisé 0, total = open PnL | Aucun trade clôturé |
| TC-B-05 | Vente partielle FIFO sur deux lots | Limite - FIFO partiel | Réalisé exact, reliquat non compté | Decimal |
| TC-E-01 | SELL sans BUY | Erreur - donnée incohérente | Réalisé 0, `orphan_sells_count = 1` | Signalement explicite |
| TC-E-02 | `reference_capital` = 0 ou négatif | Erreur - configuration invalide | `ValueError` explicite | Fail-closed |
| TC-E-03 | Frais explicites 0,10 % | Erreur - modèle de frais | Réalisé net = brut - frais | Paramétrable |
| TC-API-N-01 | Endpoint avec transactions + open PnL | Équivalence - API nominale | HTTP 200, JSON complet, seuil SQL exact | Pool asyncpg mocké |
| TC-API-N-02 | Tables vides, `open_pnl` NULL | Limite - vide/NULL | HTTP 200, montants à 0 | Fallback NULL |
| TC-API-E-01 | Erreur PostgreSQL | Erreur - DB indisponible | HTTP 500 | Aucun détail interne |
| TC-API-E-02 | Endpoint sans session | Erreur - auth | HTTP 401 JSON | Middleware existant |
"""

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import asyncpg
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backtest_engine.live.paper_trading.api import router
from backtest_engine.live.paper_trading.reporting import (
    PERFORMANCE_REFERENCE_CAPITAL,
    PERFORMANCE_REFERENCE_SINCE,
    T212_FEE_RATE,
    Transaction,
    compute_portfolio_performance,
)

api_app = FastAPI()
api_app.include_router(router)
client = TestClient(api_app)


def _tx(
    timestamp: datetime,
    action: str,
    qty: str,
    price: str,
    *,
    asset: str = "NVO",
    strategy_name: str = "momentum_based_zigzag",
    total_value: str | None = None,
) -> Transaction:
    qty_d = Decimal(qty)
    price_d = Decimal(price)
    value = Decimal(total_value) if total_value is not None else qty_d * price_d
    return Transaction(
        timestamp=timestamp,
        asset=asset,
        strategy_name=strategy_name,
        action=action,
        qty=qty_d,
        price=price_d,
        total_value=value,
    )


def test_reference_constants_match_validated_phase_two_reset():
    # Given/When: constantes de référence validées pour la période paper actuelle
    # Then: date et base correspondent au reset du 25/07/2026 et aux 8 buckets de 300 EUR
    assert PERFORMANCE_REFERENCE_SINCE == datetime(
        2026, 7, 26, 0, 0, tzinfo=timezone(timedelta(hours=2))
    )
    assert PERFORMANCE_REFERENCE_CAPITAL == Decimal("2400")


def test_nominal_round_trip_computes_realized_open_total_and_performance():
    # Given: un aller-retour à +6 EUR après la référence et un latent de +2,50 EUR
    t0 = PERFORMANCE_REFERENCE_SINCE + timedelta(days=1)
    transactions = [
        _tx(t0, "BUY", "3", "100"),
        _tx(t0 + timedelta(minutes=10), "SELL", "3", "102"),
    ]

    # When: calcul de la performance stratégie paper
    result = compute_portfolio_performance(transactions, Decimal("2.50"))

    # Then: réalisé, latent, total et pourcentage exacts sur la base de 2 400 EUR
    assert result.realized_pnl == Decimal("6.000000")
    assert result.open_pnl == Decimal("2.500000")
    assert result.total_pnl == Decimal("8.500000")
    assert result.performance_pct == Decimal("0.3542")
    assert result.closed_trades_count == 1
    assert result.orphan_sells_count == 0
    assert result.reference_since == PERFORMANCE_REFERENCE_SINCE
    assert result.reference_capital == Decimal("2400")


def test_transactions_before_reference_are_excluded():
    # Given: un trade clôturé avant la référence et un autre après
    before = PERFORMANCE_REFERENCE_SINCE - timedelta(days=2)
    after = PERFORMANCE_REFERENCE_SINCE + timedelta(days=2)
    transactions = [
        _tx(before, "BUY", "3", "100"),
        _tx(before + timedelta(minutes=5), "SELL", "3", "200"),
        _tx(after, "BUY", "3", "100"),
        _tx(after + timedelta(minutes=5), "SELL", "3", "103"),
    ]

    # When: calcul filtré sur la période de référence
    result = compute_portfolio_performance(transactions, Decimal("0"))

    # Then: seul le trade postérieur (+9 EUR) est compté
    assert result.realized_pnl == Decimal("9.000000")
    assert result.total_pnl == Decimal("9.000000")
    assert result.closed_trades_count == 1
    assert result.orphan_sells_count == 0


def test_transaction_exactly_at_reference_boundary_is_included():
    # Given: BUY exactement à la borne de référence, SELL après
    transactions = [
        _tx(PERFORMANCE_REFERENCE_SINCE, "BUY", "3", "100"),
        _tx(PERFORMANCE_REFERENCE_SINCE + timedelta(minutes=1), "SELL", "3", "101"),
    ]

    # When: calcul de performance
    result = compute_portfolio_performance(transactions, Decimal("0"))

    # Then: le BUY à la borne est inclus et le trade est clôturé à +3 EUR
    assert result.realized_pnl == Decimal("3.000000")
    assert result.closed_trades_count == 1


def test_transaction_one_second_before_reference_is_excluded():
    # Given: BUY une seconde avant la référence, SELL après (devient orphelin)
    transactions = [
        _tx(PERFORMANCE_REFERENCE_SINCE - timedelta(seconds=1), "BUY", "3", "100"),
        _tx(PERFORMANCE_REFERENCE_SINCE + timedelta(minutes=1), "SELL", "3", "101"),
    ]

    # When: calcul de performance
    result = compute_portfolio_performance(transactions, Decimal("0"))

    # Then: le BUY est exclu, le SELL est signalé orphelin, aucun PnL inventé
    assert result.realized_pnl == Decimal("0.000000")
    assert result.closed_trades_count == 0
    assert result.orphan_sells_count == 1


def test_empty_input_returns_zero_metrics_without_division_error():
    # Given: aucune transaction et aucun latent
    # When: calcul de performance
    result = compute_portfolio_performance([], Decimal("0"))

    # Then: tous les indicateurs sont nuls et la performance vaut 0
    assert result.realized_pnl == Decimal("0")
    assert result.open_pnl == Decimal("0")
    assert result.total_pnl == Decimal("0")
    assert result.performance_pct == Decimal("0.0000")
    assert result.closed_trades_count == 0
    assert result.orphan_sells_count == 0


def test_open_position_only_keeps_realized_zero_and_total_equal_open_pnl():
    # Given: un BUY non vendu et un latent négatif
    transactions = [
        _tx(PERFORMANCE_REFERENCE_SINCE + timedelta(days=1), "BUY", "3", "100"),
    ]

    # When: calcul de performance
    result = compute_portfolio_performance(transactions, Decimal("-3.25"))

    # Then: aucun réalisé, total = latent, performance négative
    assert result.realized_pnl == Decimal("0")
    assert result.open_pnl == Decimal("-3.250000")
    assert result.total_pnl == Decimal("-3.250000")
    assert result.performance_pct == Decimal("-0.1354")
    assert result.closed_trades_count == 0


def test_partial_sell_fifo_uses_weighted_cost_and_keeps_remainder_out_of_realized():
    # Given: deux lots (10 @ 100, 10 @ 110) puis vente partielle de 15 @ 120
    t0 = PERFORMANCE_REFERENCE_SINCE + timedelta(days=1)
    transactions = [
        _tx(t0, "BUY", "10", "100"),
        _tx(t0 + timedelta(minutes=1), "BUY", "10", "110"),
        _tx(t0 + timedelta(minutes=2), "SELL", "15", "120"),
    ]

    # When: calcul de performance
    result = compute_portfolio_performance(transactions, Decimal("0"))

    # Then: coût FIFO = 10*100 + 5*110 = 1 550 ; produit = 1 800 ; réalisé = +250
    assert result.realized_pnl == Decimal("250.000000")
    assert result.closed_trades_count == 1
    assert result.performance_pct == Decimal("10.4167")


def test_orphan_sell_is_reported_explicitly():
    # Given: une vente sans achat correspondant
    transactions = [
        _tx(PERFORMANCE_REFERENCE_SINCE + timedelta(days=1), "SELL", "5", "100"),
    ]

    # When: calcul de performance
    result = compute_portfolio_performance(transactions, Decimal("0"))

    # Then: aucun PnL silencieux et compteur d'orphelins à 1
    assert result.realized_pnl == Decimal("0.000000")
    assert result.orphan_sells_count == 1
    assert result.closed_trades_count == 0


@pytest.mark.parametrize("bad_capital", [Decimal("0"), Decimal("-1")])
def test_non_positive_reference_capital_fails_closed(bad_capital: Decimal):
    # Given: un capital de référence nul ou négatif
    # When/Then: le calcul lève une ValueError explicite
    with pytest.raises(ValueError, match="reference_capital must be strictly positive"):
        compute_portfolio_performance([], Decimal("0"), reference_capital=bad_capital)


def test_explicit_fee_rate_is_subtracted_from_realized_pnl():
    # Given: aller-retour 300 -> 306 EUR avec frais explicites 0,10 % par jambe
    t0 = PERFORMANCE_REFERENCE_SINCE + timedelta(days=1)
    transactions = [
        _tx(t0, "BUY", "300", "1"),
        _tx(t0 + timedelta(minutes=1), "SELL", "300", "1.02"),
    ]

    # When: calcul avec un taux de frais non nul
    result = compute_portfolio_performance(
        transactions, Decimal("0"), fee_rate=Decimal("0.001")
    )

    # Then: net = 6 - (300 + 306) * 0.001 = 5.394 EUR
    assert result.realized_pnl == Decimal("5.394000")
    assert result.total_pnl == Decimal("5.394000")
    # T212 par défaut reste sans frais
    assert T212_FEE_RATE == Decimal("0.0000")


def _mock_pool_returning(tx_rows, open_row):
    mock_conn = AsyncMock()
    mock_conn.fetch.return_value = tx_rows
    mock_conn.fetchrow.return_value = open_row
    mock_conn.__aenter__ = AsyncMock(return_value=mock_conn)
    mock_conn.__aexit__ = AsyncMock(return_value=False)
    mock_pool = AsyncMock()
    mock_pool.acquire = MagicMock(return_value=mock_conn)
    return mock_pool, mock_conn


@patch("backtest_engine.live.paper_trading.api._get_pool")
def test_api_nominal_returns_complete_portfolio_performance(mock_get_pool):
    # Given: une transaction postérieure à la référence et un latent +2,50 EUR
    t0 = PERFORMANCE_REFERENCE_SINCE + timedelta(days=10)
    tx_rows = [
        {
            "timestamp": t0,
            "asset": "nvo",
            "strategy_name": "momentum_based_zigzag",
            "action": "BUY",
            "qty": Decimal("3"),
            "price": Decimal("100"),
            "total_value": Decimal("300"),
        },
        {
            "timestamp": t0 + timedelta(minutes=10),
            "asset": "nvo",
            "strategy_name": "momentum_based_zigzag",
            "action": "SELL",
            "qty": Decimal("3"),
            "price": Decimal("102"),
            "total_value": Decimal("306"),
        },
    ]
    mock_pool, mock_conn = _mock_pool_returning(tx_rows, {"open_pnl": Decimal("2.50")})
    mock_get_pool.return_value = mock_pool

    # When: appel de l'endpoint
    response = client.get("/api/portfolio/performance")

    # Then: HTTP 200 avec les 3 cartes et métadonnées de référence
    assert response.status_code == 200
    data = response.json()
    assert data["reference_since"] == "2026-07-26T00:00:00+02:00"
    assert data["reference_capital"] == 2400.0
    assert data["realized_pnl"] == 6.0
    assert data["open_pnl"] == 2.5
    assert data["total_pnl"] == 8.5
    assert data["performance_pct"] == 0.3542
    assert data["closed_trades_count"] == 1
    assert data["orphan_sells_count"] == 0

    # Le seuil de référence est poussé dans la requête SQL
    fetch_args = mock_conn.fetch.await_args.args
    assert "WHERE timestamp >= $1" in fetch_args[0]
    assert fetch_args[1] == PERFORMANCE_REFERENCE_SINCE


@patch("backtest_engine.live.paper_trading.api._get_pool")
def test_api_empty_tables_and_null_open_pnl_return_zeros(mock_get_pool):
    # Given: aucune transaction et SUM(pnl) NULL
    mock_pool, _ = _mock_pool_returning([], {"open_pnl": None})
    mock_get_pool.return_value = mock_pool

    # When: appel de l'endpoint
    response = client.get("/api/portfolio/performance")

    # Then: réponse nominale à zéro sans division par zéro
    assert response.status_code == 200
    data = response.json()
    assert data["realized_pnl"] == 0.0
    assert data["open_pnl"] == 0.0
    assert data["total_pnl"] == 0.0
    assert data["performance_pct"] == 0.0
    assert data["closed_trades_count"] == 0
    assert data["orphan_sells_count"] == 0


@patch("backtest_engine.live.paper_trading.api._get_pool")
def test_api_database_error_returns_500(mock_get_pool):
    # Given: une erreur PostgreSQL sur la requête transactions
    mock_conn = AsyncMock()
    mock_conn.fetch.side_effect = asyncpg.PostgresError("db down")
    mock_conn.__aenter__ = AsyncMock(return_value=mock_conn)
    mock_conn.__aexit__ = AsyncMock(return_value=False)
    mock_pool = AsyncMock()
    mock_pool.acquire = MagicMock(return_value=mock_conn)
    mock_get_pool.return_value = mock_pool
    error_client = TestClient(api_app, raise_server_exceptions=False)

    # When: appel de l'endpoint
    response = error_client.get("/api/portfolio/performance")

    # Then: HTTP 500 et aucun détail interne ne fuit
    assert response.status_code == 500
    assert "db down" not in response.text


def test_frontend_declares_three_performance_cards_and_api_wiring():
    # Given: les fichiers statiques du dashboard paper trading
    static_dir = Path(__file__).resolve().parents[1] / "backtest_engine/live/paper_trading/static"
    html = (static_dir / "index.html").read_text(encoding="utf-8")
    api_js = (static_dir / "js/api.js").read_text(encoding="utf-8")
    dashboard_js = (static_dir / "js/modules/dashboard.js").read_text(encoding="utf-8")

    # When/Then: les 3 cartes et le nouvel endpoint sont câblés
    for element_id in (
        "kpi-t212-realized-pnl",
        "kpi-t212-total-pnl",
        "kpi-t212-performance",
    ):
        assert f'id="{element_id}"' in html
    assert "/api/portfolio/performance" in api_js
    assert "getPortfolioPerformance" in dashboard_js
