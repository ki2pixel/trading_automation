"""Alignement opérationnel des configurations du Paper Trading.

Applique les actions planifiées par
``backtest_engine.live.paper_trading.config_alignment`` : désactivation des
trailing stops non certifiés et relèvement des plafonds d'entrée statiques
incohérents avec le prix de marché.

Sécurité :
    - lecture seule par défaut ; toute écriture exige ``--apply`` ;
    - avertissement (non bloquant) si une position est ouverte sur une
      configuration cible, afin que le changement soit tracé dans le journal ;
    - l'URL de connexion n'est jamais journalisée, seul le host l'est (§2.2).

Exemples:
    python3 scripts/align_paper_configs.py
    python3 scripts/align_paper_configs.py --apply
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any, Dict, List, Sequence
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

from backtest_engine.live.paper_trading.config_alignment import (  # noqa: E402
    ACTION_DISABLE_TRAILING,
    ACTION_RAISE_MAX_ENTRY,
    ConfigAction,
    format_action,
    plan_config_actions,
)


def _connect(readonly: bool) -> Any:
    """Ouvre la connexion PostgreSQL (lecture seule sauf en mode ``--apply``)."""
    db_url = os.getenv("DATABASE_URL")
    if not db_url:
        print("[Align] ERROR: DATABASE_URL absent de l'environnement ou de .env.")
        sys.exit(1)

    host = urlparse(db_url).hostname or "unknown"
    mode = "read-only" if readonly else "read-write"
    print(f"[Align] Connexion ({mode}) à la base: host={host}")
    conn = psycopg2.connect(db_url, connect_timeout=15)
    conn.set_session(readonly=readonly)
    with conn.cursor() as cur:
        cur.execute("SET statement_timeout = '120s'")
    return conn


def _fetch_configs(conn: Any) -> List[Dict[str, Any]]:
    """Charge les configurations de stratégies (actives et inactives)."""
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT id, asset, strategy_name, timeframe, is_active,
                   max_entry_price, indicator_params
            FROM paper_strategy_configs
            ORDER BY asset, timeframe
            """
        )
        rows = cur.fetchall()

    return [
        {
            "id": row[0],
            "asset": row[1],
            "strategy_name": row[2],
            "timeframe": row[3],
            "is_active": row[4],
            "max_entry_price": row[5],
            "indicator_params": row[6],
        }
        for row in rows
    ]


def _fetch_open_positions(conn: Any) -> List[tuple]:
    """Positions ouvertes au moment de l'exécution."""
    with conn.cursor() as cur:
        cur.execute("SELECT asset, strategy_name, timeframe FROM paper_positions ORDER BY asset")
        return cur.fetchall()


def _apply_actions(conn: Any, actions: Sequence[ConfigAction]) -> None:
    """Exécute les actions planifiées dans une transaction unique."""
    with conn.cursor() as cur:
        for action in actions:
            if action.kind == ACTION_DISABLE_TRAILING:
                cur.execute(
                    "UPDATE paper_strategy_configs SET indicator_params = %s::jsonb WHERE id = %s",
                    (json.dumps(action.indicator_params), action.config_id),
                )
            elif action.kind == ACTION_RAISE_MAX_ENTRY:
                cur.execute(
                    "UPDATE paper_strategy_configs SET max_entry_price = %s WHERE id = %s",
                    (action.target, action.config_id),
                )
            else:
                raise ValueError(f"Action inconnue: {action.kind}")
    conn.commit()


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Aligne les configurations Paper Trading sur les setups certifiés."
    )
    parser.add_argument("--apply", action="store_true",
                        help="Applique les changements (par défaut: simulation en lecture seule)")
    args = parser.parse_args()

    conn = _connect(readonly=not args.apply)
    try:
        configs = _fetch_configs(conn)
        actions = plan_config_actions(configs)
        open_positions = _fetch_open_positions(conn)
    except Exception:
        conn.close()
        raise

    print()
    print(f"Configurations examinées: {len(configs)}")
    if not actions:
        print("Alignement déjà conforme: aucune action requise.")
        conn.close()
        return 0

    print(f"Actions planifiées: {len(actions)}")
    for action in actions:
        print(f"  - {format_action(action)}")

    targets = {(str(a.asset).lower(), a.strategy_name, a.timeframe) for a in actions}
    impacted = [
        position for position in open_positions
        if (str(position[0]).lower(), position[1], position[2]) in targets
    ]
    if impacted:
        print()
        print("AVERTISSEMENT: positions ouvertes sur les configurations modifiées:")
        for asset, strategy_name, timeframe in impacted:
            print(f"  - {asset} / {strategy_name} ({timeframe}) : le changement de paramètres "
                  f"s'appliquera dès la prochaine évaluation")

    if not args.apply:
        print()
        print("Mode simulation: aucune écriture effectuée. Relancer avec --apply pour appliquer.")
        conn.close()
        return 0

    try:
        _apply_actions(conn, actions)
    finally:
        conn.close()

    print()
    print(f"[Align] {len(actions)} action(s) appliquée(s) et commitée(s).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
