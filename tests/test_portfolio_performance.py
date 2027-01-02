"""Tests de la performance stratégie paper (réalisé + latent, base 2 400 €).

Table de perspectives (partitionnement d'équivalence / valeurs limites, charte §5.1) :

| Case ID | Input / Precondition | Perspective | Expected Result | Notes |
| :-- | :--- | :--- | :--- | :--- |
| TC-N-01 | BUY 300 EUR puis SELL 306 EUR, open PnL +2,50 EUR | Équivalence - nominal | Réalisé +6 EUR, total +8,50 EUR, perf 0,3542 % | Base 2 400 EUR |
| TC-N-02 | Trades clôturés avant `reference_since` + trades après | Équivalence - filtrage clôture | Seuls les trades clôturés >= seuil comptent | FIFO complet conservé |
| TC-N-03 | Date `since` postérieure (ex: 01/10/2026) | Équivalence - date manuelle | Seuls les trades clôturés depuis cette date comptent | Paramètre API |
| TC-B-01 | Trade clôturé exactement à `reference_since` | Limite - borne inclusive | Trade inclus | Comparaison >= |
| TC-B-02 | Trade clôturé 1 seconde avant `reference_since` | Limite - borne exclusive | Trade exclu | Pas de fuite |
| TC-B-03 | Aucune transaction, open PnL 0 | Limite - vide | Tous les montants à 0, perf 0 | Pas de division par zéro |
| TC-B-04 | BUY sans SELL, open PnL négatif | Limite - position ouverte | Réalisé 0, total = open PnL | Aucun trade clôturé |
| TC-B-05 | Vente partielle FIFO sur deux lots | Limite - FIFO partiel | Réalisé exact, reliquat non compté | Decimal |
| TC-B-06 | BUY avant `reference_since`, SELL après | Limite - coût de revient historique | Trade clôturé retenu avec coût FIFO complet | Pas d'orphelin artificiel |
| TC-E-01 | SELL sans BUY | Erreur - donnée incohérente | Réalisé 0, `orphan_sells_count = 1` | Signalement explicite |
| TC-E-02 | `reference_capital` = 0 ou négatif | Erreur - configuration invalide | `ValueError` explicite | Fail-closed |
| TC-E-03 | Frais explicites 0,10 % | Erreur - modèle de frais | Réalisé net = brut - frais | Paramétrable |
| TC-API-N-01 | Endpoint avec transactions + open PnL | Équivalence - API nominale | HTTP 200, JSON complet, historique chargé depuis la borne min | Pool asyncpg mocké |
| TC-API-N-02 | Tables vides, `open_pnl` NULL | Limite - vide/NULL | HTTP 200, montants à 0 | Fallback NULL |
| TC-API-N-03 | `?since=2026-10-01` | Équivalence - date manuelle | `reference_since` = 01/10/2026 00:00 +02:00 | Offset été Paris |
| TC-API-N-04 | `?since=2026-12-01` | Limite - offset hiver | `reference_since` = 01/12/2026 00:00 +01:00 | DST Paris |
| TC-API-E-01 | `?since=2026-07-25` | Erreur - date antérieure au dépôt | HTTP 400 explicite | Borne min |
| TC-API-E-02 | `?since=2099-01-01` | Erreur - date future | HTTP 400 explicite | Validation |
| TC-API-E-03 | `?since=26-07-2026` | Erreur - format invalide | HTTP 422 | Validation FastAPI |
| TC-API-E-04 | Erreur PostgreSQL | Erreur - DB indisponible | HTTP 500 | Aucun détail interne |
| TC-API-E-05 | Endpoint sans session | Erreur - auth | HTTP 401 JSON | Middleware existant |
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
    PERFORMANCE_MIN_SINCE,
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
    assert PERFORMANCE_MIN_SINCE == PERFORMANCE_REFERENCE_SINCE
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


def test_trade_closed_one_second_before_reference_is_excluded():
    # Given: un trade clôturé une seconde avant la référence
    transactions = [
        _tx(PERFORMANCE_REFERENCE_SINCE - timedelta(minutes=2), "BUY", "3", "100"),
        _tx(PERFORMANCE_REFERENCE_SINCE - timedelta(seconds=1), "SELL", "3", "101"),
    ]

    # When: calcul de performance
    result = compute_portfolio_performance(transactions, Decimal("0"))

    # Then: le trade clôturé avant la borne est exclu, sans orphelin artificiel
    assert result.realized_pnl == Decimal("0.000000")
    assert result.closed_trades_count == 0
    assert result.orphan_sells_count == 0


def test_trade_opened_before_reference_and_closed_after_keeps_full_fifo_cost_basis():
    # Given: un BUY la veille de la référence et un SELL après la référence
    transactions = [
        _tx(PERFORMANCE_REFERENCE_SINCE - timedelta(days=1), "BUY", "3", "100"),
        _tx(PERFORMANCE_REFERENCE_SINCE + timedelta(minutes=1), "SELL", "3", "101"),
    ]

    # When: calcul de performance
    result = compute_portfolio_performance(transactions, Decimal("0"))

    # Then: le trade est retenu à sa clôture avec son coût de revient complet
    assert result.realized_pnl == Decimal("3.000000")
    assert result.closed_trades_count == 1
    assert result.orphan_sells_count == 0


def test_later_reference_date_filters_closed_trades_before_and_includes_after():
    # Given: un trade clôturé avant octobre et un trade clôturé après octobre
    october = datetime(2026, 10, 1, 0, 0, tzinfo=timezone(timedelta(hours=2)))
    transactions = [
        _tx(datetime(2026, 9, 1, 9, 0, tzinfo=timezone.utc), "BUY", "3", "100"),
        _tx(datetime(2026, 9, 2, 9, 0, tzinfo=timezone.utc), "SELL", "3", "110"),
        _tx(datetime(2026, 10, 1, 9, 0, tzinfo=timezone.utc), "BUY", "3", "100"),
        _tx(datetime(2026, 10, 2, 9, 0, tzinfo=timezone.utc), "SELL", "3", "105"),
    ]

    # When: calcul avec une date de référence postérieure
    result = compute_portfolio_performance(
        transactions, Decimal("0"), reference_since=october
    )

    # Then: seul le trade clôturé en octobre (+15 EUR) est retenu
    assert result.realized_pnl == Decimal("15.000000")
    assert result.closed_trades_count == 1
    assert result.reference_since == october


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


def test_orphan_before_reference_is_not_counted_in_selected_period():
    # Given: une vente orpheline antérieure à la date choisie
    october = datetime(2026, 10, 1, 0, 0, tzinfo=timezone(timedelta(hours=2)))
    transactions = [
        _tx(datetime(2026, 9, 1, 9, 0, tzinfo=timezone.utc), "SELL", "5", "100"),
    ]

    # When: calcul avec une date de référence postérieure
    result = compute_portfolio_performance(
        transactions, Decimal("0"), reference_since=october
    )

    # Then: l'orphelin hors période n'est pas imputé à la période sélectionnée
    assert result.orphan_sells_count == 0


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

    # L'historique est chargé depuis la borne minimale, pas depuis la date choisie
    fetch_args = mock_conn.fetch.await_args.args
    assert "WHERE timestamp >= $1" in fetch_args[0]
    assert fetch_args[1] == PERFORMANCE_MIN_SINCE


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
def test_api_since_manual_date_sets_reference_and_keeps_full_history(mock_get_pool):
    # Given: un BUY avant octobre et son SELL après octobre
    buy_ts = datetime(2026, 9, 15, 9, 0, tzinfo=timezone.utc)
    sell_ts = datetime(2026, 10, 5, 9, 0, tzinfo=timezone.utc)
    tx_rows = [
        {
            "timestamp": buy_ts,
            "asset": "nvo",
            "strategy_name": "momentum_based_zigzag",
            "action": "BUY",
            "qty": Decimal("3"),
            "price": Decimal("100"),
            "total_value": Decimal("300"),
        },
        {
            "timestamp": sell_ts,
            "asset": "nvo",
            "strategy_name": "momentum_based_zigzag",
            "action": "SELL",
            "qty": Decimal("3"),
            "price": Decimal("105"),
            "total_value": Decimal("315"),
        },
    ]
    mock_pool, mock_conn = _mock_pool_returning(tx_rows, {"open_pnl": Decimal("0")})
    mock_get_pool.return_value = mock_pool

    # When: l'utilisateur sélectionne le 01/10/2026
    response = client.get("/api/portfolio/performance?since=2026-10-01")

    # Then: le trade clôturé en octobre est valorisé avec son coût FIFO de septembre
    assert response.status_code == 200
    data = response.json()
    assert data["reference_since"] == "2026-10-01T00:00:00+02:00"
    assert data["realized_pnl"] == 15.0
    assert data["total_pnl"] == 15.0
    assert data["closed_trades_count"] == 1
    assert mock_conn.fetch.await_args.args[1] == PERFORMANCE_MIN_SINCE


@patch("backtest_engine.live.paper_trading.api._get_pool")
def test_api_since_winter_date_uses_paris_standard_offset(mock_get_pool):
    # Given: une date d'hiver (Europe/Paris en UTC+1)
    mock_pool, _ = _mock_pool_returning([], {"open_pnl": Decimal("0")})
    mock_get_pool.return_value = mock_pool

    # When: appel avec le 01/12/2026
    response = client.get("/api/portfolio/performance?since=2026-12-01")

    # Then: la borne est bien minuit heure de Paris en hiver
    assert response.status_code == 200
    assert response.json()["reference_since"] == "2026-12-01T00:00:00+01:00"


def test_api_since_before_deposit_date_returns_400():
    # Given: une date antérieure au dépôt du 25/07/2026
    # When: appel avec le 25/07/2026
    response = client.get("/api/portfolio/performance?since=2026-07-25")

    # Then: HTTP 400 avec message explicite, sans accès DB
    assert response.status_code == 400
    assert response.json()["detail"] == "since must be on or after 2026-07-26"


def test_api_since_future_date_returns_400():
    # Given: une date future
    # When: appel avec une date en 2099
    response = client.get("/api/portfolio/performance?since=2099-01-01")

    # Then: HTTP 400 explicite
    assert response.status_code == 400
    assert response.json()["detail"] == "since must not be in the future"


def test_api_since_invalid_format_returns_422():
    # Given: un format de date invalide
    # When: appel avec une chaîne non ISO
    response = client.get("/api/portfolio/performance?since=26-07-2026")

    # Then: FastAPI rejette la query en 422
    assert response.status_code == 422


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


def test_frontend_performance_cards_and_since_picker_behavior(tmp_path):
    # Given: le vrai module dashboard.js monté sur un DOM simulé (remplace le contrôle statique de sous-chaînes)
    import json
    import subprocess

    repo_root = Path(__file__).resolve().parents[1]
    static_dir = repo_root / "backtest_engine/live/paper_trading/static"
    helper_path = repo_root / "tests/js/dom_stub.mjs"
    html = (static_dir / "index.html").read_text(encoding="utf-8")
    for element_id in (
        "kpi-t212-pnl",
        "kpi-t212-realized-pnl",
        "kpi-t212-total-pnl",
        "kpi-t212-performance",
        "performance-since",
    ):
        assert f'id="{element_id}"' in html

    script = (
        f"import {{ createDom, fakeResponse, installWindow }} from {json.dumps(helper_path.as_uri())};\n"
        f"const STATIC = {json.dumps(static_dir.as_uri())};\n"
        r"""
import assert from 'node:assert/strict';

const dom = createDom({
    'performance-since': { tag: 'input' },
    'kpi-t212-nav': { tag: 'div' },
    'kpi-t212-cash': { tag: 'div' },
    'kpi-t212-allocated': { tag: 'div' },
    'kpi-t212-pnl': { tag: 'div' },
    'kpi-t212-realized-pnl': { tag: 'div' },
    'kpi-t212-total-pnl': { tag: 'div' },
    'kpi-t212-performance': { tag: 'div' },
    'kpi-t212-total-pnl-detail': { tag: 'div' },
    'kpi-t212-performance-detail': { tag: 'div' },
    'toast-container': { tag: 'div' },
});
globalThis.document = dom.document;
globalThis.setTimeout = () => 1;
globalThis.clearTimeout = () => {};

const requestedUrls = [];
const stored = new Map();
const win = installWindow(async (url) => {
    requestedUrls.push(url);
    if (url === '/api/portfolio') {
        return fakeResponse({ trading212: { total_nav: 1100, cash_balance: 500, allocated_balance: 600 } });
    }
    if (url.startsWith('/api/portfolio/performance')) {
        return fakeResponse({
            realized_pnl: 25.5,
            open_pnl: 74.5,
            total_pnl: 100,
            performance_pct: 10,
            reference_since: '2026-09-15',
            reference_capital: 1000,
        });
    }
    return fakeResponse({});
}, '/');
win.localStorage = {
    getItem(k) { return stored.has(k) ? stored.get(k) : null; },
    setItem(k, v) { stored.set(k, String(v)); },
    removeItem(k) { stored.delete(k); },
};

const dashboard = await import(`${STATIC}/js/modules/dashboard.js`);
dashboard.initPerformanceDatePicker();
await dashboard.fetchPortfolio();
assert.equal(dom.ensure('kpi-t212-realized-pnl').textContent, '€25.50');
assert.equal(dom.ensure('kpi-t212-pnl').textContent, '€74.50');
assert.equal(dom.ensure('kpi-t212-total-pnl').textContent, '€100.00');
assert.equal(dom.ensure('kpi-t212-performance').textContent, '+10.00%');

const input = dom.ensure('performance-since');
input.value = '2026-09-15';
await input.dispatchEvent('change');
assert.equal(stored.get('paperTraderPerformanceSince'), '2026-09-15');
assert.ok(requestedUrls.some((url) => url.includes('/api/portfolio/performance?since=2026-09-15')));
"""
    )
    case_file = tmp_path / "perf_case.mjs"
    case_file.write_text(script, encoding="utf-8")
    result = subprocess.run(["node", str(case_file)], capture_output=True, text=True, timeout=30)
    # When/Then: le câblage réel met à jour les 4 KPI, localStorage et la query since=
    assert result.returncode == 0, f"STDOUT:\n{result.stdout}\nSTDERR:\n{result.stderr}"
