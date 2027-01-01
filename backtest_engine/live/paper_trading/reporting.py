"""Analyse de performance pure (sans I/O) du Paper Trading.

Ce module fournit l'appariement FIFO des transactions et le calcul des
indicateurs de performance utilisés par le suivi de progression du paper
trading. Tous les calculs financiers utilisent ``Decimal`` (§2.2 AGENTS.md) :
aucun ``float`` n'intervient dans les montants, les prix ou les pourcentages.

Contraintes de conception :
    - Fonctions pures : aucune connexion, aucun état mutable global.
    - Les transactions sont appariées par couple ``(asset, strategy_name)``
      afin qu'une stratégie ne puisse jamais consommer le lot d'une autre.
    - Une vente non couverte par un lot existant est signalée comme orpheline
      (jamais ignorée silencieusement).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

ACTION_BUY = "BUY"
ACTION_SELL = "SELL"

T212_FEE_RATE = Decimal("0.0000")

# Référence de performance du paper trading actuel : remise à zéro Phase 2
# (8 buckets actifs × 300 €). La date par défaut est aussi la borne minimale
# (dépôt T212 du 25/07/2026) ; l'utilisateur peut choisir une date postérieure
# depuis le dashboard sans réécrire l'historique.
PERFORMANCE_MIN_SINCE = datetime.fromisoformat("2026-07-26T00:00:00+02:00")
PERFORMANCE_REFERENCE_SINCE = PERFORMANCE_MIN_SINCE
PERFORMANCE_REFERENCE_CAPITAL = Decimal("2400")

_PCT_QUANT = Decimal("0.0001")
_PRICE_QUANT = Decimal("0.000001")


def _q(value: Decimal, quant: Decimal = _PRICE_QUANT) -> Decimal:
    """Arrondit un Decimal au nombre de décimales porté par ``quant``."""
    return value.quantize(quant)


@dataclass(frozen=True)
class Transaction:
    """Ligne de ``paper_transactions`` enrichie d'un motif de sortie optionnel."""

    timestamp: datetime
    asset: str
    strategy_name: str
    action: str
    qty: Decimal
    price: Decimal
    total_value: Decimal
    exit_reason: Optional[str] = None


@dataclass(frozen=True)
class ClosedTrade:
    """Trade complet reconstitué par appariement FIFO d'un BUY et d'un SELL."""

    asset: str
    strategy_name: str
    qty: Decimal
    entry_timestamp: datetime
    exit_timestamp: datetime
    entry_price: Decimal
    exit_price: Decimal
    cost_basis: Decimal
    proceeds: Decimal
    gross_pnl: Decimal
    fees: Decimal
    net_pnl: Decimal
    pnl_pct: Decimal
    holding: timedelta
    exit_reason: Optional[str] = None

    @property
    def is_win(self) -> bool:
        """True si le PnL brut est strictement positif (convention api.py:921)."""
        return self.gross_pnl > 0

    @property
    def holding_minutes(self) -> Decimal:
        """Durée de rétention exprimée en minutes décimales."""
        return Decimal(self.holding.total_seconds()) / Decimal("60")


@dataclass(frozen=True)
class OrphanSell:
    """Vente sans lot acheteur correspondant (donnée incohérente à tracer)."""

    timestamp: datetime
    asset: str
    strategy_name: str
    qty: Decimal
    price: Decimal


@dataclass(frozen=True)
class OpenLot:
    """Lot acheteur restant ouvert en fin de fenêtre d'analyse."""

    timestamp: datetime
    asset: str
    strategy_name: str
    qty: Decimal
    price: Decimal


@dataclass(frozen=True)
class PairingResult:
    trades: List[ClosedTrade] = field(default_factory=list)
    orphans: List[OrphanSell] = field(default_factory=list)
    open_lots: List[OpenLot] = field(default_factory=list)


@dataclass(frozen=True)
class Kpis:
    trades_count: int
    wins: int
    losses: int
    win_rate: Decimal
    gross_profit: Decimal
    gross_loss: Decimal
    profit_factor: Optional[Decimal]
    payoff_ratio: Optional[Decimal]
    avg_win: Decimal
    avg_loss: Decimal
    avg_win_pct: Decimal
    avg_loss_pct: Decimal
    expectancy: Decimal
    expectancy_pct: Decimal
    gross_pnl: Decimal
    total_fees: Decimal
    net_pnl: Decimal
    avg_holding: timedelta
    min_holding: timedelta
    max_holding: timedelta
    trades_under_2h: int
    trades_under_1day: int
    turnover: Decimal


@dataclass(frozen=True)
class Drawdown:
    max_amount: Decimal
    max_pct: Decimal
    peak: Decimal
    trough: Decimal


@dataclass(frozen=True)
class PortfolioPerformance:
    """Performance stratégie paper sur la période de référence courante.

    Le PnL réalisé provient exclusivement de l'appariement FIFO des transactions
    paper ; le PnL latent est la somme des ``paper_positions.pnl``. Le cash T212
    synchronisé n'entre pas dans ce calcul afin de ne pas polluer la performance
    avec les positions de suivi/micro-positions du broker.
    """

    reference_since: datetime
    reference_capital: Decimal
    realized_pnl: Decimal
    open_pnl: Decimal
    total_pnl: Decimal
    performance_pct: Decimal
    closed_trades_count: int
    orphan_sells_count: int


def pair_trades_fifo(
    transactions: Sequence[Transaction],
    fee_rate: Decimal = T212_FEE_RATE,
) -> PairingResult:
    """Apparie les BUY/SELL en FIFO par ``(asset, strategy_name)``.

    Une vente consomme les lots les plus anciens. Un SELL couvrant plusieurs
    lots produit un trade unique portant le prix d'entrée moyen pondéré et
    l'horodatage d'entrée du lot le plus ancien (convention FIFO). Une vente
    non couverte (totalement ou partiellement) est signalée comme orpheline.

    Args:
        transactions: transactions brutes, dans n'importe quel ordre.
        fee_rate: taux de commission appliqué aux deux jambes (0.0000 Trading 212).

    Returns:
        Les trades clôturés, les ventes orphelines et les lots restés ouverts.
    """
    def _sort_key(tx: Transaction) -> Tuple[Any, ...]:
        action = getattr(tx, "action", "")
        action_upper = str(action).upper() if isinstance(action, str) else ""
        return (
            tx.timestamp,
            0 if action_upper == ACTION_BUY else 1,
            tx.asset.lower(),
            tx.strategy_name,
        )

    ordered = sorted(transactions, key=_sort_key)
    queues: Dict[Tuple[str, str], List[OpenLot]] = {}
    trades: List[ClosedTrade] = []
    orphans: List[OrphanSell] = []

    for tx in ordered:
        action = tx.action.upper() if isinstance(tx.action, str) else ""
        if action not in (ACTION_BUY, ACTION_SELL):
            raise ValueError(f"Unsupported transaction action: {tx.action!r}")
        key = (tx.asset.lower(), tx.strategy_name)
        if action == ACTION_BUY:
            queues.setdefault(key, []).append(
                OpenLot(tx.timestamp, tx.asset, tx.strategy_name, tx.qty, tx.price)
            )
            continue

        remaining = tx.qty
        cost_basis = Decimal("0")
        consumed_qty = Decimal("0")
        entry_timestamp: Optional[datetime] = None
        queue = queues.setdefault(key, [])

        while remaining > 0 and queue:
            lot = queue[0]
            take = lot.qty if lot.qty <= remaining else remaining
            cost_basis += take * lot.price
            consumed_qty += take
            if entry_timestamp is None:
                entry_timestamp = lot.timestamp
            remaining -= take
            if lot.qty > take:
                queue[0] = OpenLot(lot.timestamp, lot.asset, lot.strategy_name, lot.qty - take, lot.price)
            else:
                queue.pop(0)

        if consumed_qty <= 0:
            orphans.append(OrphanSell(tx.timestamp, tx.asset, tx.strategy_name, tx.qty, tx.price))
            continue
        if remaining > 0:
            orphans.append(OrphanSell(tx.timestamp, tx.asset, tx.strategy_name, remaining, tx.price))

        unit_exit_price = tx.total_value / tx.qty
        proceeds = unit_exit_price * consumed_qty
        gross_pnl = proceeds - cost_basis
        pnl_pct = (gross_pnl / cost_basis * Decimal("100")) if cost_basis else Decimal("0")
        exit_timestamp = tx.timestamp
        entry_ts = entry_timestamp or exit_timestamp

        trades.append(
            ClosedTrade(
                asset=tx.asset,
                strategy_name=tx.strategy_name,
                qty=consumed_qty,
                entry_timestamp=entry_ts,
                exit_timestamp=exit_timestamp,
                entry_price=_q(cost_basis / consumed_qty),
                exit_price=_q(unit_exit_price),
                cost_basis=_q(cost_basis),
                proceeds=_q(proceeds),
                gross_pnl=_q(gross_pnl),
                fees=_q((cost_basis + proceeds) * fee_rate),
                net_pnl=_q(gross_pnl - (cost_basis + proceeds) * fee_rate),
                pnl_pct=_q(pnl_pct, _PCT_QUANT),
                holding=exit_timestamp - entry_ts,
                exit_reason=tx.exit_reason,
            )
        )

    open_lots = [lot for queue in queues.values() for lot in queue if lot.qty > 0]
    return PairingResult(trades=trades, orphans=orphans, open_lots=open_lots)


def compute_kpis(
    trades: Iterable[ClosedTrade],
    fee_rate: Decimal = T212_FEE_RATE,
    initial_bucket: Decimal = Decimal("300"),
) -> Kpis:
    """Calcule les indicateurs de performance d'une séquence de trades clôturés.

    ``fee_rate`` est appliqué sur le turnover total (achat + vente) afin de
    chiffrer le coût de transaction sur une base homogène (0.00 % Trading 212),
    indépendamment du taux retenu lors de l'appariement.
    """
    trade_list = list(trades)
    zero = Decimal("0")
    if not trade_list:
        return Kpis(
            trades_count=0, wins=0, losses=0, win_rate=zero,
            gross_profit=zero, gross_loss=zero, profit_factor=None,
            payoff_ratio=None, avg_win=zero, avg_loss=zero,
            avg_win_pct=zero, avg_loss_pct=zero,
            expectancy=zero, expectancy_pct=zero, gross_pnl=zero,
            total_fees=zero, net_pnl=zero, avg_holding=timedelta(0),
            min_holding=timedelta(0), max_holding=timedelta(0),
            trades_under_2h=0, trades_under_1day=0, turnover=zero,
        )

    wins = [t for t in trade_list if t.is_win]
    losses = [t for t in trade_list if not t.is_win]
    gross_profit = sum((t.gross_pnl for t in wins), zero)
    gross_loss = sum((-t.gross_pnl for t in losses), zero)
    gross_pnl = sum((t.gross_pnl for t in trade_list), zero)
    turnover = sum((t.cost_basis + t.proceeds for t in trade_list), zero)
    total_fees = _q(turnover * fee_rate)
    count = len(trade_list)

    avg_win = gross_profit / len(wins) if wins else zero
    avg_loss = gross_loss / len(losses) if losses else zero
    holdings = [t.holding for t in trade_list]

    return Kpis(
        trades_count=count,
        wins=len(wins),
        losses=len(losses),
        win_rate=_q(Decimal(len(wins)) / Decimal(count) * Decimal("100"), _PCT_QUANT),
        gross_profit=_q(gross_profit),
        gross_loss=_q(gross_loss),
        profit_factor=None if gross_loss == 0 else _q(gross_profit / gross_loss, _PCT_QUANT),
        payoff_ratio=None if (not wins or not losses or avg_loss == 0) else _q(avg_win / avg_loss, _PCT_QUANT),
        avg_win=_q(avg_win),
        avg_loss=_q(avg_loss),
        avg_win_pct=_q(sum((t.pnl_pct for t in wins), zero) / len(wins), _PCT_QUANT) if wins else zero,
        avg_loss_pct=_q(sum((t.pnl_pct for t in losses), zero) / len(losses), _PCT_QUANT) if losses else zero,
        expectancy=_q(gross_pnl / count),
        expectancy_pct=_q(sum((t.pnl_pct for t in trade_list), zero) / count, _PCT_QUANT),
        gross_pnl=_q(gross_pnl),
        total_fees=total_fees,
        net_pnl=_q(gross_pnl - total_fees),
        avg_holding=sum(holdings, timedelta(0)) / count,
        min_holding=min(holdings),
        max_holding=max(holdings),
        trades_under_2h=sum(1 for h in holdings if h < timedelta(hours=2)),
        trades_under_1day=sum(1 for h in holdings if h < timedelta(days=1)),
        turnover=_q(turnover),
    )


def compute_portfolio_performance(
    transactions: Sequence[Transaction],
    open_pnl: Decimal,
    reference_capital: Decimal = PERFORMANCE_REFERENCE_CAPITAL,
    reference_since: datetime = PERFORMANCE_REFERENCE_SINCE,
    fee_rate: Decimal = T212_FEE_RATE,
) -> PortfolioPerformance:
    """Calcule réalisé, latent, total et performance depuis la date choisie.

    Le FIFO est exécuté sur tout l'historique fourni afin de conserver le coût
    de revient des lots ouverts avant ``reference_since``. Le réalisé retenu est
    celui des trades **clôturés** à partir de ``reference_since`` ; le latent est
    la somme actuelle des ``paper_positions.pnl`` (pas de mark-to-market
    historique à une date passée sans snapshot de NAV).

    Args:
        transactions: transactions brutes ``paper_transactions`` (historique
            complet depuis la remise à zéro, pas seulement depuis la date choisie).
        open_pnl: somme des ``paper_positions.pnl``.
        reference_capital: capital de référence strictement positif.
        reference_since: borne inclusive de clôture des trades retenus.
        fee_rate: taux de commission appliqué aux deux jambes.

    Raises:
        ValueError: si ``reference_capital`` est nul ou négatif.

    Returns:
        Les montants arrondis et la performance en points de pourcentage.
    """
    if not isinstance(reference_capital, Decimal):
        reference_capital = Decimal(str(reference_capital))
    if reference_capital <= Decimal("0"):
        raise ValueError("reference_capital must be strictly positive")
    if not isinstance(open_pnl, Decimal):
        open_pnl = Decimal(str(open_pnl))

    pairing = pair_trades_fifo(transactions, fee_rate=fee_rate)
    selected_trades = [
        trade for trade in pairing.trades
        if trade.exit_timestamp >= reference_since
    ]
    selected_orphans = [
        orphan for orphan in pairing.orphans
        if orphan.timestamp >= reference_since
    ]
    kpis = compute_kpis(selected_trades, fee_rate=fee_rate)

    realized = kpis.net_pnl
    open_pnl_q = _q(open_pnl)
    total = _q(realized + open_pnl_q)
    performance_pct = _q(
        (total / reference_capital) * Decimal("100"),
        _PCT_QUANT,
    )
    return PortfolioPerformance(
        reference_since=reference_since,
        reference_capital=reference_capital,
        realized_pnl=realized,
        open_pnl=open_pnl_q,
        total_pnl=total,
        performance_pct=performance_pct,
        closed_trades_count=kpis.trades_count,
        orphan_sells_count=len(selected_orphans),
    )


def build_realized_equity_curve(
    trades: Sequence[ClosedTrade],
    initial_capital: Decimal = Decimal("300"),
    fee_rate: Decimal = T212_FEE_RATE,
) -> List[Tuple[datetime, Decimal]]:
    """Courbe de capital réalisée : le PnL net est booké à chaque clôture."""
    if not trades:
        return []
    ordered = sorted(trades, key=lambda t: t.exit_timestamp)
    equity = initial_capital
    curve: List[Tuple[datetime, Decimal]] = [(ordered[0].entry_timestamp, initial_capital)]
    for trade in ordered:
        equity += trade.gross_pnl - (trade.cost_basis + trade.proceeds) * fee_rate
        curve.append((trade.exit_timestamp, equity))
    return curve


def max_drawdown(curve: Sequence[Tuple[datetime, Decimal]]) -> Drawdown:
    """Drawdown pic-à-creux (montant absolu et pourcentage) d'une courbe."""
    zero = Decimal("0")
    if not curve:
        return Drawdown(zero, zero, zero, zero)

    peak = curve[0][1]
    worst_amount = zero
    worst_pct = zero
    worst_peak = peak
    worst_trough = peak
    for _, value in curve:
        if value > peak:
            peak = value
        drop = peak - value
        drop_pct = (drop / peak * Decimal("100")) if peak > 0 else zero
        if drop > worst_amount:
            worst_amount = drop
            worst_pct = drop_pct
            worst_peak = peak
            worst_trough = value
    return Drawdown(
        max_amount=_q(worst_amount),
        max_pct=_q(worst_pct, _PCT_QUANT),
        peak=_q(worst_peak),
        trough=_q(worst_trough),
    )


def group_by_setup(trades: Iterable[ClosedTrade]) -> Dict[Tuple[str, str], List[ClosedTrade]]:
    """Regroupe les trades par couple ``(asset, strategy_name)``."""
    grouped: Dict[Tuple[str, str], List[ClosedTrade]] = {}
    for trade in trades:
        grouped.setdefault((trade.asset.lower(), trade.strategy_name), []).append(trade)
    return grouped


def holding_distribution(trades: Iterable[ClosedTrade]) -> Dict[str, int]:
    """Répartition des durées de rétention par tranches."""
    buckets = {"<= 15 min": 0, "15 min a 2 h": 0, "2 h a 1 j": 0, "> 1 j": 0}
    for trade in trades:
        minutes = trade.holding.total_seconds() / 60
        if minutes <= 15:
            buckets["<= 15 min"] += 1
        elif minutes < 120:
            buckets["15 min a 2 h"] += 1
        elif minutes < 1440:
            buckets["2 h a 1 j"] += 1
        else:
            buckets["> 1 j"] += 1
    return buckets
