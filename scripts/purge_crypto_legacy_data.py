#!/usr/bin/env python3
"""Purge one-shot des données crypto et Bybit de la base Paper Trading.

Retrait définitif du portefeuille Crypto (Bybit EU USDC) : supprime les lignes
historiques crypto (tickers suffixés usdt/usdc, source bybit), les configurations
et positions crypto, et les tables/colonnes dédiées au pipeline de conversion.

Le script est transactionnel, idempotent et fail-closed : il refuse de s'exécuter
si une position crypto ouverte ou une configuration crypto active est détectée,
sauf passage explicite de ``--force``. Aucune suppression n'a lieu sans ``--confirm``.
"""
from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path
from typing import Any, Dict

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

try:
    from dotenv import load_dotenv

    load_dotenv(REPO_ROOT / ".env")
except ImportError:
    pass

from backtest_engine.live.connection import get_db_connection  # noqa: E402

CRYPTO_TICKER_PATTERN = r"(usdt|usdc)$"
SCHEMA_VERSION = 6
SCHEMA_DESCRIPTION = "Retrait Bybit/crypto : purge des donnees crypto et suppression des tables de conversion."

logger = logging.getLogger("purge_crypto_legacy_data")


def _table_exists(cur: Any, table_name: str) -> bool:
    cur.execute("SELECT to_regclass(%s) IS NOT NULL", (f"public.{table_name}",))
    return bool(cur.fetchone()[0])


def _collect_counts(cur: Any) -> Dict[str, int]:
    counts: Dict[str, int] = {}

    cur.execute("SELECT COUNT(*) FROM paper_positions WHERE lower(asset) ~ %s", (CRYPTO_TICKER_PATTERN,))
    counts["paper_positions"] = cur.fetchone()[0]

    cur.execute("SELECT COUNT(*) FROM paper_strategy_configs WHERE lower(asset) ~ %s", (CRYPTO_TICKER_PATTERN,))
    counts["paper_strategy_configs"] = cur.fetchone()[0]

    cur.execute("SELECT COUNT(*) FROM paper_transactions WHERE lower(asset) ~ %s", (CRYPTO_TICKER_PATTERN,))
    counts["paper_transactions"] = cur.fetchone()[0]

    cur.execute("SELECT COUNT(*) FROM paper_evaluations WHERE lower(asset) ~ %s", (CRYPTO_TICKER_PATTERN,))
    counts["paper_evaluations"] = cur.fetchone()[0]

    cur.execute("SELECT COUNT(*) FROM live_prices WHERE lower(ticker) ~ %s OR source = 'bybit'", (CRYPTO_TICKER_PATTERN,))
    counts["live_prices"] = cur.fetchone()[0]

    cur.execute("SELECT COUNT(*) FROM live_candles_1m WHERE lower(ticker) ~ %s", (CRYPTO_TICKER_PATTERN,))
    counts["live_candles_1m"] = cur.fetchone()[0]

    cur.execute("SELECT COUNT(*) FROM paper_portfolio_balance WHERE source = 'bybit'")
    counts["paper_portfolio_balance"] = cur.fetchone()[0]

    for table in ("conversion_accumulator", "conversion_audit_log"):
        if _table_exists(cur, table):
            cur.execute(f"SELECT COUNT(*) FROM {table}")
            counts[table] = cur.fetchone()[0]
        else:
            counts[table] = 0

    return counts


def _collect_blockers(cur: Any) -> Dict[str, int]:
    cur.execute(
        "SELECT COUNT(*) FROM paper_positions WHERE lower(asset) ~ %s",
        (CRYPTO_TICKER_PATTERN,),
    )
    open_positions = cur.fetchone()[0]

    cur.execute(
        "SELECT COUNT(*) FROM paper_strategy_configs WHERE lower(asset) ~ %s AND is_active IS TRUE",
        (CRYPTO_TICKER_PATTERN,),
    )
    active_configs = cur.fetchone()[0]

    cur.execute(
        "SELECT COUNT(*) FROM paper_portfolio_balance WHERE source = 'bybit' "
        "AND (paper_cash_balance <> 0 OR allocated_balance <> 0)"
    )
    funded_balance = cur.fetchone()[0]

    return {
        "open_crypto_positions": open_positions,
        "active_crypto_configs": active_configs,
        "funded_bybit_balance_rows": funded_balance,
    }


def _purge(cur: Any) -> Dict[str, int]:
    deleted: Dict[str, int] = {}

    cur.execute("DELETE FROM paper_transactions WHERE lower(asset) ~ %s", (CRYPTO_TICKER_PATTERN,))
    deleted["paper_transactions"] = cur.rowcount

    cur.execute("DELETE FROM paper_evaluations WHERE lower(asset) ~ %s", (CRYPTO_TICKER_PATTERN,))
    deleted["paper_evaluations"] = cur.rowcount

    cur.execute("DELETE FROM paper_positions WHERE lower(asset) ~ %s", (CRYPTO_TICKER_PATTERN,))
    deleted["paper_positions"] = cur.rowcount

    cur.execute("DELETE FROM paper_strategy_configs WHERE lower(asset) ~ %s", (CRYPTO_TICKER_PATTERN,))
    deleted["paper_strategy_configs"] = cur.rowcount

    cur.execute("DELETE FROM live_prices WHERE lower(ticker) ~ %s OR source = 'bybit'", (CRYPTO_TICKER_PATTERN,))
    deleted["live_prices"] = cur.rowcount

    cur.execute("DELETE FROM live_candles_1m WHERE lower(ticker) ~ %s", (CRYPTO_TICKER_PATTERN,))
    deleted["live_candles_1m"] = cur.rowcount

    cur.execute("DELETE FROM paper_portfolio_balance WHERE source = 'bybit'")
    deleted["paper_portfolio_balance"] = cur.rowcount

    cur.execute("DROP TABLE IF EXISTS conversion_accumulator")
    cur.execute("DROP TABLE IF EXISTS conversion_audit_log")
    cur.execute("ALTER TABLE paper_portfolio_balance DROP COLUMN IF EXISTS secured_balance")

    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS schema_version (
            version INT PRIMARY KEY,
            applied_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
            description VARCHAR(255)
        )
        """
    )
    cur.execute(
        "INSERT INTO schema_version (version, description) VALUES (%s, %s) ON CONFLICT (version) DO NOTHING",
        (SCHEMA_VERSION, SCHEMA_DESCRIPTION),
    )
    return deleted


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Purge des données crypto/Bybit du Paper Trading (one-shot, transactionnel)."
    )
    parser.add_argument("--confirm", action="store_true", help="Exécute réellement la purge (sinon dry-run).")
    parser.add_argument(
        "--force",
        action="store_true",
        help="Autorise la purge malgré des positions ouvertes, configs actives ou solde Bybit non nul.",
    )
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(message)s")

    with get_db_connection() as conn:
        with conn.cursor() as cur:
            counts_before = _collect_counts(cur)
            blockers = _collect_blockers(cur)

            logger.info("[Purge] État avant purge (lignes ciblées):")
            for key, value in counts_before.items():
                logger.info("  - %s: %d", key, value)
            logger.info("[Purge] Blocages détectés: %s", blockers)

            blocking = any(value > 0 for value in blockers.values())
            if blocking and not args.force:
                logger.error(
                    "[Purge] ABORT: position crypto ouverte, configuration crypto active ou solde Bybit non nul. "
                    "Utilisez --force après inspection manuelle si ce blocage est attendu."
                )
                conn.rollback()
                return 2

            if not args.confirm:
                logger.info("[Purge] Dry-run terminé. Relancez avec --confirm pour exécuter la purge.")
                conn.rollback()
                return 0

            deleted = _purge(cur)
            conn.commit()
            logger.info("[Purge] Suppressions effectuées:")
            for key, value in deleted.items():
                logger.info("  - %s: %d", key, value)
            logger.info("[Purge] schema_version=%d enregistrée. Purge terminée.", SCHEMA_VERSION)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
