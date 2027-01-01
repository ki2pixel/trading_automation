"""Tests unitaires du module d'analyse de performance Paper Trading.

Table de perspectives (partitionnement d'équivalence / valeurs limites, charte §5.1) :

| Case ID | Input / Precondition | Perspective | Expected Result | Notes |
| :-- | :--- | :--- | :--- | :--- |
| TC-N-01 | BUY 300 EUR puis SELL 300.80 EUR | Équivalence - nominal | 1 trade, PnL brut exact, durée exacte | Decimal |
| TC-N-02 | 45 paires (22 NVO + 22 randnleur + 1 SAP) | Équivalence - volume Phase 2 | 45 trades, 0 orphelin, 0 lot ouvert | Ancrage production |
| TC-N-03 | Deux trades clôturés, courbe de capital | Équivalence - nominal | Courbe de 3 points, PnL net booké | Frais inclus |
| TC-B-01 | 2 BUY puis 1 SELL couvrant les deux lots | Limite - FIFO multi-lots | Coût de revient pondéré exact, file vidée | Ordre FIFO |
| TC-B-02 | SELL partiel d'un lot unique | Limite - vente partielle | 1 trade, reliquat conservé dans les lots ouverts | Reste 50 % |
| TC-B-03 | PnL exactement 0 | Limite - seuil win/loss | Classé perdant, win rate 0 | Convention api.py:921 |
| TC-B-04 | Liste vide | Limite - vide | KPIs à zéro, pas d'exception | Pas de division par zéro |
| TC-B-05 | Courbe avec nouveau pic intermédiaire | Limite - pic relatif | Drawdown mesuré depuis le nouveau pic | Pas depuis le point initial |
| TC-E-01 | SELL sans BUY | Erreur - donnée incohérente | Vente orpheline signalée | Fail-closed analytique |
| TC-E-02 | Taux explicite 0.10 % sur aller-retour 300 EUR | Erreur - modèle de frais | net = brut - 0.60 EUR | Modèle de frais paramétrable |
| TC-E-03 | Courbe de capital décroissante | Limite - drawdown | Pic-à-creux exact en montant et % | Decimal |
| TC-E-04 | Transactions non triées en entrée | Erreur - robustesse d'entrée | Appariement identique au tri chronologique | Déterminisme |
| TC-E-05 | SELL de quantité nulle | Erreur - donnée corrompue | Anomalie signalée, aucune absorption silencieuse | Garde-fou analytique |
"""

from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from backtest_engine.live.paper_trading.reporting import (
    T212_FEE_RATE,
    ClosedTrade,
    Transaction,
    build_realized_equity_curve,
    compute_kpis,
    group_by_setup,
    holding_distribution,
    max_drawdown,
    pair_trades_fifo,
)

TS = datetime(2026, 7, 27, 7, 31, 34, tzinfo=timezone.utc)
MICRO = Decimal("0.000001")


def buy(offset_minutes: int = 0, qty: str = "8.174387", price: str = "36.70", asset: str = "randnleur") -> Transaction:
    return Transaction(
        timestamp=TS + timedelta(minutes=offset_minutes),
        asset=asset,
        strategy_name="momentum_based_zigzag",
        action="BUY",
        qty=Decimal(qty),
        price=Decimal(price),
        total_value=Decimal(qty) * Decimal(price),
    )


def sell(offset_minutes: int = 10, qty: str = "8.174387", price: str = "37.24", asset: str = "randnleur") -> Transaction:
    return Transaction(
        timestamp=TS + timedelta(minutes=offset_minutes),
        asset=asset,
        strategy_name="momentum_based_zigzag",
        action="SELL",
        qty=Decimal(qty),
        price=Decimal(price),
        total_value=Decimal(qty) * Decimal(price),
    )


def test_nominal_round_trip_uses_decimal_and_exact_holding():
    # Given: un achat et une vente du même lot, 10 minutes plus tard
    transactions = [buy(), sell()]

    # When: appariement FIFO puis calcul des KPIs
    result = pair_trades_fifo(transactions, fee_rate=T212_FEE_RATE)
    kpis = compute_kpis(result.trades, fee_rate=T212_FEE_RATE)

    # Then: un trade clôturé, PnL brut exact, durée exacte, aucun orphelin
    expected_gross = (Decimal("8.174387") * Decimal("37.24")) - (Decimal("8.174387") * Decimal("36.70"))
    assert len(result.trades) == 1
    trade = result.trades[0]
    assert trade.holding == timedelta(minutes=10)
    assert trade.holding_minutes == Decimal("10")
    assert trade.gross_pnl == expected_gross.quantize(MICRO)
    assert trade.gross_pnl > 0
    assert result.orphans == []
    assert kpis.trades_count == 1
    assert kpis.wins == 1
    assert kpis.win_rate == Decimal("100.0000")


def test_phase_2_volume_pairs_all_trades_without_orphan():
    # Given: 22 paires NVO, 22 randnleur et 1 SAP (volumétrie réelle Phase 2)
    transactions = []
    for index in range(22):
        transactions.append(buy(index * 100, asset="NVO"))
        transactions.append(sell(index * 100 + 45, asset="NVO"))
    for index in range(22):
        transactions.append(buy(index * 100 + 1000, asset="randnleur"))
        transactions.append(sell(index * 100 + 1010, asset="randnleur"))
    transactions.append(buy(5000, qty="1.756646", price="170.78", asset="SAP"))
    transactions.append(sell(5239, qty="1.756646", price="168.71", asset="SAP"))

    # When: appariement FIFO complet
    result = pair_trades_fifo(transactions, fee_rate=T212_FEE_RATE)

    # Then: 45 trades clôturés, aucune vente orpheline, aucun lot résiduel
    assert len(result.trades) == 45
    assert result.orphans == []
    assert result.open_lots == []
    assert len([t for t in result.trades if t.asset == "NVO"]) == 22
    assert len([t for t in result.trades if t.asset == "randnleur"]) == 22
    assert len([t for t in result.trades if t.asset == "SAP"]) == 1


def test_realized_equity_curve_books_net_pnl_per_trade():
    # Given: deux allers-retours gagnants sur le même setup
    transactions = [buy(0), sell(10), buy(20), sell(30, price="38.00", qty="8.174387")]

    # When: appariement puis construction de la courbe de capital
    result = pair_trades_fifo(transactions, fee_rate=T212_FEE_RATE)
    curve = build_realized_equity_curve(result.trades, initial_capital=Decimal("300"), fee_rate=T212_FEE_RATE)

    # Then: un point d'origine plus un point par clôture, capital net des frais
    assert len(curve) == 3
    expected_equity = Decimal("300")
    for trade in sorted(result.trades, key=lambda t: t.exit_timestamp):
        expected_equity += trade.gross_pnl - (trade.cost_basis + trade.proceeds) * T212_FEE_RATE
    assert curve[-1][1] == expected_equity
    assert curve[0][1] == Decimal("300")
    assert curve[-1][0] == result.trades[-1].exit_timestamp


def test_fifo_partial_consumes_oldest_lot_first():
    # Given: deux achats à des prix différents puis une vente couvrant les deux lots
    transactions = [
        buy(0, qty="10", price="100"),
        buy(10, qty="10", price="110"),
        sell(20, qty="15", price="120"),
    ]

    # When: appariement FIFO
    result = pair_trades_fifo(transactions, fee_rate=T212_FEE_RATE)

    # Then: le coût de revient pondéré suit l'ordre FIFO (10 @ 100 + 5 @ 110)
    assert len(result.trades) == 1
    trade = result.trades[0]
    assert trade.qty == Decimal("15")
    assert trade.cost_basis == Decimal("1550")
    assert trade.proceeds == Decimal("1800")
    assert trade.gross_pnl == Decimal("250")
    assert result.open_lots[0].qty == Decimal("5")
    assert result.open_lots[0].price == Decimal("110")


def test_partial_sell_keeps_remaining_lot_open():
    # Given: un achat de 10 unités et une vente de 4 unités
    transactions = [buy(0, qty="10", price="100"), sell(5, qty="4", price="105")]

    # When: appariement FIFO
    result = pair_trades_fifo(transactions, fee_rate=T212_FEE_RATE)

    # Then: un trade de 4 unités et un reliquat de 6 unités
    assert len(result.trades) == 1
    assert result.trades[0].qty == Decimal("4")
    assert len(result.open_lots) == 1
    assert result.open_lots[0].qty == Decimal("6")


def test_zero_pnl_is_counted_as_loss():
    # Given: une vente au prix d'achat (PnL exactement nul)
    transactions = [buy(0, qty="10", price="100"), sell(5, qty="10", price="100")]

    # When: appariement puis KPIs
    result = pair_trades_fifo(transactions, fee_rate=T212_FEE_RATE)
    kpis = compute_kpis(result.trades, fee_rate=T212_FEE_RATE)

    # Then: le trade est classé perdant et le profit factor reste indéfini
    assert result.trades[0].gross_pnl == Decimal("0")
    assert kpis.wins == 0
    assert kpis.losses == 1
    assert kpis.win_rate == Decimal("0.0000")
    assert kpis.profit_factor is None
    assert kpis.payoff_ratio is None
    assert kpis.avg_win == Decimal("0")


def test_empty_input_returns_zeroed_kpis():
    # Given: aucune transaction
    result = pair_trades_fifo([], fee_rate=T212_FEE_RATE)

    # When: calcul des KPIs et de la courbe
    kpis = compute_kpis(result.trades)
    curve = build_realized_equity_curve(result.trades)
    drawdown = max_drawdown(curve)

    # Then: tous les indicateurs sont à zéro, sans exception
    assert kpis.trades_count == 0
    assert kpis.win_rate == Decimal("0")
    assert kpis.profit_factor is None
    assert kpis.payoff_ratio is None
    assert kpis.net_pnl == Decimal("0")
    assert curve == []
    assert drawdown.max_amount == Decimal("0")


def test_sell_without_buy_is_reported_as_orphan():
    # Given: une vente sans achat préalable
    transactions = [sell(10, qty="5", price="100")]

    # When: appariement FIFO
    result = pair_trades_fifo(transactions, fee_rate=T212_FEE_RATE)

    # Then: aucune exception, la vente est signalée orpheline
    assert result.trades == []
    assert len(result.orphans) == 1
    assert result.orphans[0].qty == Decimal("5")
    assert result.orphans[0].asset == "randnleur"


def test_zero_quantity_sell_is_surfaced_as_anomaly():
    # Given: une vente de quantité nulle (donnée corrompue, impossible en base)
    transactions = [buy(0, qty="10", price="100"), sell(5, qty="0", price="100")]

    # When: appariement FIFO
    result = pair_trades_fifo(transactions, fee_rate=T212_FEE_RATE)

    # Then: l'anomalie est signalée, jamais absorbée silencieusement
    assert result.trades == []
    assert len(result.orphans) == 1
    assert result.open_lots[0].qty == Decimal("10")


def test_fee_model_uses_explicit_decimal_rate():
    # Given: un aller-retour de 300 EUR (entrée 300, sortie 300) et un taux explicite 0.10 %
    transactions = [buy(0, qty="300", price="1"), sell(10, qty="300", price="1")]
    fee_rate = Decimal("0.001")

    # When: frais de 0.10 % appliqués aux deux jambes
    result = pair_trades_fifo(transactions, fee_rate=fee_rate)
    kpis = compute_kpis(result.trades, fee_rate=fee_rate)

    # Then: 0.60 EUR de frais et un PnL net négatif malgré un PnL brut nul
    assert kpis.gross_pnl == Decimal("0")
    assert kpis.total_fees == Decimal("0.6")
    assert kpis.net_pnl == Decimal("-0.6")


def test_max_drawdown_on_monotonic_declining_curve():
    # Given: une courbe de capital strictement décroissante de 300 à 280
    curve = [
        (TS, Decimal("300")),
        (TS + timedelta(minutes=10), Decimal("295")),
        (TS + timedelta(minutes=20), Decimal("280")),
    ]

    # When: calcul du drawdown pic-à-creux
    drawdown = max_drawdown(curve)

    # Then: montant et pourcentage exacts depuis le pic initial
    assert drawdown.max_amount == Decimal("20")
    assert drawdown.max_pct == Decimal("6.6667")
    assert drawdown.peak == Decimal("300")
    assert drawdown.trough == Decimal("280")


def test_max_drawdown_tracks_new_intermediate_peak():
    # Given: une courbe qui atteint un nouveau pic avant de retomber
    curve = [
        (TS, Decimal("300")),
        (TS + timedelta(minutes=10), Decimal("320")),
        (TS + timedelta(minutes=20), Decimal("310")),
    ]

    # When: calcul du drawdown pic-à-creux
    drawdown = max_drawdown(curve)

    # Then: le drawdown est mesuré depuis le nouveau pic de 320 (3.125 %)
    assert drawdown.max_amount == Decimal("10")
    assert drawdown.max_pct == Decimal("3.1250")
    assert drawdown.peak == Decimal("320")
    assert drawdown.trough == Decimal("310")


def test_pairing_is_order_independent():
    # Given: les mêmes transactions fournies dans le désordre
    ordered = [buy(0), buy(60, qty="2", price="37.00"), sell(70, qty="10.174387", price="38.00")]
    shuffled = [ordered[2], ordered[0], ordered[1]]

    # When: appariement des deux séquences
    result_ordered = pair_trades_fifo(ordered, fee_rate=T212_FEE_RATE)
    result_shuffled = pair_trades_fifo(shuffled, fee_rate=T212_FEE_RATE)

    # Then: résultats identiques (coût de revient et PnL)
    assert len(result_ordered.trades) == len(result_shuffled.trades) == 1
    assert result_ordered.trades[0].cost_basis == result_shuffled.trades[0].cost_basis
    assert result_ordered.trades[0].gross_pnl == result_shuffled.trades[0].gross_pnl


def test_grouping_and_holding_distribution():
    # Given: quatre trades clôturés sur deux setups, durées différentes
    trades = [
        ClosedTrade("NVO", "momentum_based_zigzag", Decimal("7"), TS, TS + timedelta(minutes=45),
                    Decimal("40"), Decimal("40.5"), Decimal("280"), Decimal("283.5"), Decimal("3.5"),
                    Decimal("0.28"), Decimal("3.22"), Decimal("1.25"), timedelta(minutes=45)),
        ClosedTrade("NVO", "momentum_based_zigzag", Decimal("7"), TS, TS + timedelta(days=2),
                    Decimal("40"), Decimal("41"), Decimal("280"), Decimal("287"), Decimal("7"),
                    Decimal("0.57"), Decimal("6.43"), Decimal("2.5"), timedelta(days=2)),
        ClosedTrade("SAP", "momentum_based_zigzag", Decimal("1.7"), TS, TS + timedelta(minutes=10),
                    Decimal("170"), Decimal("168"), Decimal("289"), Decimal("285.6"), Decimal("-3.4"),
                    Decimal("-0.58"), Decimal("-3.98"), Decimal("-1.21"), timedelta(minutes=10)),
        ClosedTrade("SAP", "momentum_based_zigzag", Decimal("1.7"), TS, TS + timedelta(hours=4),
                    Decimal("170"), Decimal("171"), Decimal("289"), Decimal("290.7"), Decimal("1.7"),
                    Decimal("0.27"), Decimal("1.43"), Decimal("0.59"), timedelta(hours=4)),
    ]

    # When: regroupement par setup et distribution des durées
    grouped = group_by_setup(trades)
    buckets = holding_distribution(trades)

    # Then: deux setups de deux trades normalisés en minuscules, durées rangées par tranche
    assert len(grouped[("nvo", "momentum_based_zigzag")]) == 2
    assert len(grouped[("sap", "momentum_based_zigzag")]) == 2
    assert buckets["<= 15 min"] == 1
    assert buckets["15 min a 2 h"] == 1
    assert buckets["2 h a 1 j"] == 1
    assert buckets["> 1 j"] == 1


def test_round_trip_net_pnl_subtracts_legs_fees():
    # Given: un aller-retour de 300 EUR avec un taux explicite 0.10 %
    transactions = [buy(0, qty="300", price="1"), sell(10, qty="300", price="1.02")]
    fee_rate = Decimal("0.001")

    # When: appariement avec frais
    result = pair_trades_fifo(transactions, fee_rate=fee_rate)
    trade = result.trades[0]

    # Then: net = brut - frais des deux jambes (0.10 % du turnover)
    expected_fees = (Decimal("300") + Decimal("306")) * fee_rate
    assert trade.gross_pnl == Decimal("6.000000")
    assert trade.net_pnl == (Decimal("6") - expected_fees).quantize(MICRO)


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))
