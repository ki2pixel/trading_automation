"""Rapport de performance du Paper Trading (lecture seule).

Extrait l'historique de ``paper_transactions``, l'apparie en FIFO par couple
(asset, stratégie) et restitue un bilan Markdown/JSON prêt à intégrer au suivi
de progression (`docs/live_and_paper_trading/paper_trading_progression.md`).

La connexion est ouverte en mode ``readonly`` : ce script ne peut pas muter la
base. Il n'écrit jamais l'URL de connexion dans ses sorties (seul le host est
journalisé, conformément au §2.2 d'AGENTS.md).

Exemples:
    python3 scripts/paper_trading_report.py
    python3 scripts/paper_trading_report.py --since 2026-07-26T00:00:00+02:00
    python3 scripts/paper_trading_report.py --asset NVO --json /tmp/bilan.json
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple
from urllib.parse import urlparse

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

try:
    from dotenv import load_dotenv
    load_dotenv(REPO_ROOT / ".env")
except ImportError:
    pass

import psycopg2  # noqa: E402

from backtest_engine.live.paper_trading.reporting import (  # noqa: E402
    BYBIT_FEE_RATE,
    T212_FEE_RATE,
    ClosedTrade,
    Transaction,
    build_realized_equity_curve,
    compute_kpis,
    group_by_setup,
    holding_distribution,
    max_drawdown,
    pair_trades_fifo,
    Drawdown,
)

PHASE_2_START = "2026-07-26T00:00:00+02:00"

CHAMPION_SETUPS: Dict[Tuple[str, str], Dict[str, str]] = {
    ("ZEAL.CO", "cybernetic_hilbert"): {"timeframe": "45m", "expected_monthly_eur": "56.73"},
    ("NVO", "momentum_based_zigzag"): {"timeframe": "45m", "expected_monthly_eur": "18.18"},
    ("GMAB", "3commas_bot"): {"timeframe": "60m", "expected_monthly_eur": "8.78"},
    ("dpwdeeur", "adaptive_volatility_trend"): {"timeframe": "45m", "expected_monthly_eur": "6.88"},
    ("teniteur", "3commas_bot"): {"timeframe": "30m", "expected_monthly_eur": "6.83"},
    ("akzanleur", "adaptive_volatility_trend"): {"timeframe": "30m", "expected_monthly_eur": "5.65"},
    ("SAP", "momentum_based_zigzag"): {"timeframe": "30m", "expected_monthly_eur": "2.29"},
    ("randnleur", "momentum_based_zigzag"): {"timeframe": "10m", "expected_monthly_eur": "0.84"},
}


def _parse_iso(value: str) -> datetime:
    """Parse une date ISO 8601 en exigeant un fuseau explicite."""
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise argparse.ArgumentTypeError(
            f"Le fuseau horaire est obligatoire (ex: {PHASE_2_START}), reçu: {value}"
        )
    return parsed


def _connect_readonly() -> Any:
    """Ouvre une connexion PostgreSQL en transaction en lecture seule."""
    db_url = os.getenv("DATABASE_URL")
    if not db_url:
        print("[Report] ERROR: DATABASE_URL absent de l'environnement ou de .env.")
        sys.exit(1)

    host = urlparse(db_url).hostname or "unknown"
    print(f"[Report] Connexion (read-only) à la base: host={host}")
    conn = psycopg2.connect(db_url, connect_timeout=15)
    conn.set_session(readonly=True)
    with conn.cursor() as cur:
        cur.execute("SET statement_timeout = '300s'")
    return conn


def _fetch_transactions(
    conn: Any,
    since: datetime,
    until: Optional[datetime],
    asset: Optional[str],
) -> List[Transaction]:
    """Charge les transactions de la fenêtre, avec motif de sortie si encore tracé."""
    sql = """
        SELECT t.timestamp, t.asset, t.strategy_name, t.action, t.qty, t.price, t.total_value,
               e.exit_reason
        FROM paper_transactions t
        LEFT JOIN LATERAL (
            SELECT ev.details->>'exit_reason' AS exit_reason
            FROM paper_evaluations ev
            WHERE ev.asset = t.asset
              AND ev.signal_type = 'EXIT'
              AND ev.status = 'EXECUTED'
              AND ev.timestamp BETWEEN t.timestamp - INTERVAL '3 minutes'
                                   AND t.timestamp + INTERVAL '3 minutes'
            ORDER BY abs(extract(epoch FROM (ev.timestamp - t.timestamp)))
            LIMIT 1
        ) e ON TRUE
        WHERE t.timestamp >= %s
          AND (%s IS NULL OR t.timestamp <= %s)
          AND (%s IS NULL OR t.asset = %s)
        ORDER BY t.timestamp, t.id
    """
    with conn.cursor() as cur:
        cur.execute(sql, (since, until, until, asset, asset))
        rows = cur.fetchall()

    return [
        Transaction(
            timestamp=row[0],
            asset=row[1],
            strategy_name=row[2],
            action=row[3],
            qty=Decimal(str(row[4])),
            price=Decimal(str(row[5])),
            total_value=Decimal(str(row[6])),
            exit_reason=row[7],
        )
        for row in rows
    ]


def _fetch_sql_invariants(conn: Any, since: datetime, asset: Optional[str]) -> Dict[str, Any]:
    """Totaux de contrôle calculés par la base, indépendamment du calcul Python."""
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT action, count(*), sum(qty), sum(total_value)
            FROM paper_transactions
            WHERE timestamp >= %s AND (%s IS NULL OR asset = %s)
            GROUP BY action ORDER BY action
            """,
            (since, asset, asset),
        )
        totals = {
            row[0]: {"count": row[1], "qty": str(row[2]), "total_value": str(row[3])}
            for row in cur.fetchall()
        }
        cur.execute(
            """
            SELECT count(*), min(timestamp), max(timestamp)
            FROM paper_transactions
            WHERE timestamp >= %s AND (%s IS NULL OR asset = %s)
            """,
            (since, asset, asset),
        )
        count, first, last = cur.fetchone()
    return {
        "totals_by_action": totals,
        "transactions": count,
        "first_timestamp": first.isoformat() if first else None,
        "last_timestamp": last.isoformat() if last else None,
    }


def _fetch_configs(conn: Any) -> List[Dict[str, Any]]:
    """État des configurations de stratégies (actives et inactives)."""
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT id, strategy_name, asset, timeframe, is_active, run_status,
                   kelly_weight, initial_capital_bucket, max_entry_price,
                   last_error, indicator_params
            FROM paper_strategy_configs
            ORDER BY is_active DESC, asset, timeframe
            """
        )
        rows = cur.fetchall()
    return [
        {
            "id": row[0],
            "strategy_name": row[1],
            "asset": row[2],
            "timeframe": row[3],
            "is_active": row[4],
            "run_status": row[5],
            "kelly_weight": str(row[6]),
            "initial_capital_bucket": str(row[7]),
            "max_entry_price": str(row[8]),
            "last_error": row[9],
            "indicator_params": row[10],
        }
        for row in rows
    ]


def _fetch_runtime_state(conn: Any) -> Dict[str, Any]:
    """Positions ouvertes, soldes, et volumétrie des évaluations conservées."""
    with conn.cursor() as cur:
        cur.execute(
            "SELECT asset, strategy_name, timeframe, qty, entry_price, opened_at FROM paper_positions"
        )
        positions = [
            {
                "asset": r[0],
                "strategy_name": r[1],
                "timeframe": r[2],
                "qty": str(r[3]),
                "entry_price": str(r[4]),
                "opened_at": r[5].isoformat() if r[5] else None,
            }
            for r in cur.fetchall()
        ]
        cur.execute(
            """
            SELECT source, paper_cash_balance, allocated_balance, total_nav, secured_balance
            FROM paper_portfolio_balance ORDER BY source
            """
        )
        balances = [
            {
                "source": r[0],
                "cash": str(r[1]),
                "allocated": str(r[2]),
                "nav": str(r[3]),
                "secured": str(r[4]),
            }
            for r in cur.fetchall()
        ]
        cur.execute("SELECT min(timestamp), max(timestamp) FROM paper_evaluations")
        eval_first, eval_last = cur.fetchone()
        cur.execute(
            """
            SELECT status, count(*) FROM paper_evaluations
            WHERE timestamp >= NOW() - INTERVAL '24 hours'
            GROUP BY status ORDER BY 2 DESC
            """
        )
        eval_status = {r[0]: r[1] for r in cur.fetchall()}
        cur.execute(
            """
            SELECT count(*) FROM paper_evaluations
            WHERE timestamp >= NOW() - INTERVAL '48 hours'
              AND fail_reason LIKE 'Minimum holding period%'
            """
        )
        mhp_blocks = cur.fetchone()[0]
    return {
        "positions": positions,
        "balances": balances,
        "evaluations_retained": {
            "first": eval_first.isoformat() if eval_first else None,
            "last": eval_last.isoformat() if eval_last else None,
            "by_status_24h": eval_status,
            "mhp_blocks_48h": mhp_blocks,
        },
    }


def _money(value: Decimal) -> str:
    return f"{value:.2f}"


def _duration(delta: timedelta) -> str:
    total_minutes = delta.total_seconds() / 60
    if total_minutes < 60:
        return f"{total_minutes:.1f} min"
    if total_minutes < 1440:
        return f"{total_minutes / 60:.2f} h"
    return f"{total_minutes / 1440:.2f} j"


def _render_markdown(
    report: Dict[str, Any],
    trades: Sequence[ClosedTrade],
    orphans: Sequence[Any],
    open_lots: Sequence[Any],
) -> str:
    """Restitue le bilan au format Markdown (tableaux prêts à coller)."""
    lines: List[str] = []
    period = report["period"]
    kpis = report["kpis"]
    lines.append(f"### Période analysée: {period['since']} -> {period['until']}")
    lines.append("")
    lines.append(f"- Transactions: **{report['sql_invariants']['transactions']}**")
    lines.append(f"- Trades appariés FIFO: **{kpis['trades_count']}**")
    lines.append(f"- Lots ouverts en fin de fenêtre: **{len(open_lots)}** | ventes orphelines: **{len(orphans)}**")
    lines.append("")
    lines.append("| Métrique | Valeur |")
    lines.append("| :--- | ---: |")
    lines.append(f"| PnL brut (T212, 0.00%) | {_money(Decimal(kpis['gross_pnl']))} EUR |")
    lines.append(f"| Frais simulés Bybit (0.10%) | {_money(Decimal(kpis['total_fees']))} EUR |")
    lines.append(f"| PnL net simulé | {_money(Decimal(kpis['net_pnl']))} EUR |")
    lines.append(f"| Win rate | {kpis['win_rate']} % ({kpis['wins']} G / {kpis['losses']} P) |")
    lines.append(f"| Gain moyen | {_money(Decimal(kpis['avg_win']))} EUR ({kpis['avg_win_pct']} %) |")
    lines.append(f"| Perte moyenne | {_money(Decimal(kpis['avg_loss']))} EUR ({kpis['avg_loss_pct']} %) |")
    lines.append(f"| Profit factor | {kpis['profit_factor']} |")
    lines.append(f"| Payoff ratio | {kpis['payoff_ratio']} |")
    lines.append(f"| Espérance / trade | {_money(Decimal(kpis['expectancy']))} EUR ({kpis['expectancy_pct']} %) |")
    lines.append(f"| Turnover cumulé | {_money(Decimal(kpis['turnover']))} EUR |")
    lines.append(f"| Durée moyenne de rétention | {kpis['avg_holding']} |")
    lines.append(f"| Rétention minimale / maximale | {kpis['min_holding']} / {kpis['max_holding']} |")
    lines.append(f"| Trades < 2 h | {kpis['trades_under_2h']} |")
    lines.append(f"| Trades < 1 j | {kpis['trades_under_1day']} |")
    portfolio_dd = report["drawdown"]["portfolio"]
    lines.append(
        f"| Max drawdown portefeuille ({report['drawdown']['method']}, base {portfolio_dd['base_capital']} EUR) | "
        f"-{_money(Decimal(portfolio_dd['max_amount']))} EUR ({portfolio_dd['max_pct']} %) |"
    )
    worst = report["drawdown"]["worst_setup"]
    if worst is not None:
        lines.append(
            f"| Max drawdown setup le plus volatile (base 300 EUR) | "
            f"-{_money(Decimal(worst['max_amount']))} EUR ({worst['max_pct']} %) sur "
            f"{worst['asset']} |"
        )
    lines.append("")
    lines.append("| Setup | Tf | Trades | Win rate | PnL brut | PnL net | PF | Payoff | Rétention moy. | Théorique / mois |")
    lines.append("| :--- | :---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |")
    for setup in report["setups"]:
        lines.append(
            f"| {setup['asset']} / {setup['strategy_name']} | {setup['timeframe']} | "
            f"{setup['trades_count']} | {setup['win_rate']} % | {_money(Decimal(setup['gross_pnl']))} EUR | "
            f"{_money(Decimal(setup['net_pnl']))} EUR | {setup['profit_factor']} | {setup['payoff_ratio']} | "
            f"{setup['avg_holding']} | {setup['expected_monthly_eur']} EUR |"
        )
    silent = [s for s in report["setups"] if s["trades_count"] == 0]
    if silent:
        lines.append("")
        lines.append("Setups sans aucune transaction sur la période:")
        for setup in silent:
            lines.append(
                f"- {setup['asset']} / {setup['strategy_name']} ({setup['timeframe']}): "
                f"attendu {setup['expected_monthly_eur']} EUR/mois, 0 trade"
            )
    lines.append("")
    lines.append("Répartition des durées de rétention:")
    lines.append("")
    lines.append("| Tranche | Trades |")
    lines.append("| :--- | ---: |")
    for bucket, count in report["holding_distribution"].items():
        lines.append(f"| {bucket} | {count} |")
    return "\n".join(lines)


def build_report(
    conn: Any,
    since: datetime,
    until: Optional[datetime],
    asset: Optional[str],
    fee_rate: Decimal,
) -> Tuple[Dict[str, Any], List[ClosedTrade], List[Any], List[Any]]:
    """Construit le rapport complet (structure sérialisable + objets trades)."""
    transactions = _fetch_transactions(conn, since, until, asset)
    pairing = pair_trades_fifo(transactions, fee_rate=fee_rate)
    trades = pairing.trades
    kpis = compute_kpis(trades, fee_rate=fee_rate)

    by_setup = group_by_setup(trades)
    ordered_keys: List[Tuple[str, str]] = list(CHAMPION_SETUPS.keys())
    for key in sorted(by_setup):
        if key not in ordered_keys:
            ordered_keys.append(key)

    setups: List[Dict[str, Any]] = []
    for key in ordered_keys:
        asset_name, strategy_name = key
        if asset is not None and asset_name != asset:
            continue
        setup_trades = by_setup.get(key, [])
        setup_kpis = compute_kpis(setup_trades, fee_rate=fee_rate)
        meta = CHAMPION_SETUPS.get(key, {})
        setups.append(
            {
                "asset": asset_name,
                "strategy_name": strategy_name,
                "timeframe": meta.get("timeframe", "?"),
                "expected_monthly_eur": meta.get("expected_monthly_eur", "n/a"),
                "trades_count": setup_kpis.trades_count,
                "win_rate": str(setup_kpis.win_rate),
                "gross_pnl": str(setup_kpis.gross_pnl),
                "net_pnl": str(setup_kpis.net_pnl),
                "profit_factor": None if setup_kpis.profit_factor is None else str(setup_kpis.profit_factor),
                "payoff_ratio": None if setup_kpis.payoff_ratio is None else str(setup_kpis.payoff_ratio),
                "avg_holding": _duration(setup_kpis.avg_holding),
                "exit_reasons": sorted({t.exit_reason for t in setup_trades if t.exit_reason}),
            }
        )

    engaged_capital = Decimal(str(len(CHAMPION_SETUPS) * 300))
    portfolio_curve = build_realized_equity_curve(
        trades, initial_capital=engaged_capital, fee_rate=fee_rate
    )
    portfolio_drawdown = max_drawdown(portfolio_curve)

    setup_drawdowns = {
        key: max_drawdown(build_realized_equity_curve(value, fee_rate=fee_rate))
        for key, value in by_setup.items()
    }
    worst_setup_key, worst_setup_drawdown = (
        max(setup_drawdowns.items(), key=lambda item: item[1].max_amount)
        if setup_drawdowns
        else (None, Drawdown(Decimal("0"), Decimal("0"), Decimal("0"), Decimal("0")))
    )

    report: Dict[str, Any] = {
        "period": {
            "since": since.isoformat(),
            "until": (until or datetime.now(timezone.utc)).isoformat(),
        },
        "fee_rate": str(fee_rate),
        "sql_invariants": _fetch_sql_invariants(conn, since, asset),
        "kpis": {
            "trades_count": kpis.trades_count,
            "wins": kpis.wins,
            "losses": kpis.losses,
            "win_rate": str(kpis.win_rate),
            "gross_profit": str(kpis.gross_profit),
            "gross_loss": str(kpis.gross_loss),
            "profit_factor": None if kpis.profit_factor is None else str(kpis.profit_factor),
            "payoff_ratio": None if kpis.payoff_ratio is None else str(kpis.payoff_ratio),
            "avg_win": str(kpis.avg_win),
            "avg_loss": str(kpis.avg_loss),
            "avg_win_pct": str(kpis.avg_win_pct),
            "avg_loss_pct": str(kpis.avg_loss_pct),
            "expectancy": str(kpis.expectancy),
            "expectancy_pct": str(kpis.expectancy_pct),
            "gross_pnl": str(kpis.gross_pnl),
            "total_fees": str(kpis.total_fees),
            "net_pnl": str(kpis.net_pnl),
            "avg_holding": _duration(kpis.avg_holding),
            "min_holding": _duration(kpis.min_holding),
            "max_holding": _duration(kpis.max_holding),
            "trades_under_2h": kpis.trades_under_2h,
            "trades_under_1day": kpis.trades_under_1day,
            "turnover": str(kpis.turnover),
        },
        "drawdown": {
            "method": "courbe de capital réalisée",
            "portfolio": {
                "base_capital": str(engaged_capital),
                "max_amount": str(portfolio_drawdown.max_amount),
                "max_pct": str(portfolio_drawdown.max_pct),
                "peak": str(portfolio_drawdown.peak),
                "trough": str(portfolio_drawdown.trough),
            },
            "worst_setup": None if worst_setup_key is None else {
                "asset": worst_setup_key[0],
                "strategy_name": worst_setup_key[1],
                "base_capital": "300",
                "max_amount": str(worst_setup_drawdown.max_amount),
                "max_pct": str(worst_setup_drawdown.max_pct),
            },
        },
        "setups": setups,
        "holding_distribution": holding_distribution(trades),
        "orphan_sells": [
            {
                "timestamp": o.timestamp.isoformat(),
                "asset": o.asset,
                "strategy_name": o.strategy_name,
                "qty": str(o.qty),
            }
            for o in pairing.orphans
        ],
        "open_lots": [
            {
                "timestamp": lot.timestamp.isoformat(),
                "asset": lot.asset,
                "strategy_name": lot.strategy_name,
                "qty": str(lot.qty),
                "price": str(lot.price),
            }
            for lot in pairing.open_lots
        ],
        "configs": _fetch_configs(conn),
        "runtime_state": _fetch_runtime_state(conn),
    }
    return report, trades, pairing.orphans, pairing.open_lots


def main() -> int:
    parser = argparse.ArgumentParser(description="Rapport de performance du Paper Trading (lecture seule).")
    parser.add_argument("--since", type=_parse_iso, default=_parse_iso(PHASE_2_START),
                        help=f"Début de fenêtre ISO 8601 avec fuseau (défaut: {PHASE_2_START})")
    parser.add_argument("--until", type=_parse_iso, default=None, help="Fin de fenêtre ISO 8601 avec fuseau")
    parser.add_argument("--asset", default=None, help="Filtre sur un actif unique")
    parser.add_argument("--fee-mode", choices=("bybit", "t212"), default="bybit",
                        help="Modèle de frais du stress test (défaut: bybit 0.10%%)")
    parser.add_argument("--json", dest="json_path", default=None, help="Chemin d'export JSON")
    args = parser.parse_args()

    fee_rate = BYBIT_FEE_RATE if args.fee_mode == "bybit" else T212_FEE_RATE
    conn = _connect_readonly()
    try:
        report, trades, orphans, open_lots = build_report(conn, args.since, args.until, args.asset, fee_rate)
    finally:
        conn.close()

    print(_render_markdown(report, trades, orphans, open_lots))
    if report["orphan_sells"]:
        print()
        print("ANOMALIE: ventes orphelines détectées (aucun lot acheteur correspondant):")
        for orphan in report["orphan_sells"]:
            print(f"  - {orphan['timestamp']} {orphan['asset']} qty={orphan['qty']}")
    if report["open_lots"]:
        print()
        print("Lots encore ouverts en fin de fenêtre:")
        for lot in report["open_lots"]:
            print(f"  - {lot['timestamp']} {lot['asset']} qty={lot['qty']} @ {lot['price']}")

    if args.json_path:
        Path(args.json_path).write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
        print(f"\n[JSON] Rapport exporté: {args.json_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
