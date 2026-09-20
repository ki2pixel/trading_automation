"""Alignement des configurations Paper Trading sur les setups certifiés.

Ce module planifie les écarts entre l'état vivant de ``paper_strategy_configs``
et le portefeuille certifié documenté dans
``docs/live_and_paper_trading/paper_trading_progression.md`` (§2.B) :

    - désactivation d'un trailing stop activé sans paramètres certifiés, dont les
      défauts implicites (0.5 % / 0.5 %) plafonnent les gains bien en deçà des
      objectifs de Take-Profit ;
    - relèvement d'un plafond d'entrée statique devenu inférieur au prix de marché,
      ce qui exposerait la configuration au repli statique du garde-fou MEP.

La planification est pure (aucune I/O) afin d'être vérifiable avant toute écriture
en base : le script ``scripts/align_paper_configs.py`` se contente d'exécuter les
actions produites ici.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

ACTION_DISABLE_TRAILING = "disable_trailing"
ACTION_RAISE_MAX_ENTRY = "raise_max_entry"

#: Configurations dont le trailing stop doit être désactivé (état certifié §2.B).
TRAILING_DISABLE_TARGETS: frozenset = frozenset({
    ("nvo", "momentum_based_zigzag", "45m"),
    ("randnleur", "momentum_based_zigzag", "10m"),
    ("sap", "momentum_based_zigzag", "30m"),
})

#: Plafonds d'entrée statiques à relever, exprimés en devise du compte.
STATIC_CAP_TARGETS: Dict[Tuple[str, str, str], Decimal] = {
    ("gmab", "3commas_bot", "60m"): Decimal("400.00"),
}


@dataclass(frozen=True)
class ConfigAction:
    """Action unitaire à appliquer sur une configuration de stratégie."""

    config_id: int
    asset: str
    strategy_name: str
    timeframe: str
    kind: str
    current: Any
    target: Any
    indicator_params: Optional[Dict[str, Any]] = None


def _normalized_key(asset: str, strategy_name: str, timeframe: str) -> Tuple[str, str, str]:
    """Clé de rapprochement canonique (tickers en minuscules, §2.7)."""
    return (str(asset).lower(), str(strategy_name), str(timeframe))


def plan_config_actions(rows: Sequence[Mapping[str, Any]]) -> List[ConfigAction]:
    """Détermine les actions d'alignement à appliquer aux configurations fournies.

    Args:
        rows: lignes de ``paper_strategy_configs`` exposant au minimum ``id``,
            ``asset``, ``strategy_name``, ``timeframe``, ``max_entry_price`` et
            ``indicator_params``.

    Returns:
        La liste des actions nécessaires, vide si l'alignement est déjà conforme.
        Une configuration déjà alignée ne produit jamais d'action (idempotence).
    """
    actions: List[ConfigAction] = []

    for row in rows:
        key = _normalized_key(row["asset"], row["strategy_name"], row["timeframe"])
        params = dict(row.get("indicator_params") or {})

        if key in TRAILING_DISABLE_TARGETS and params.get("enable_trailing_stop") is True:
            aligned_params = dict(params)
            aligned_params["enable_trailing_stop"] = False
            actions.append(
                ConfigAction(
                    config_id=int(row["id"]),
                    asset=row["asset"],
                    strategy_name=row["strategy_name"],
                    timeframe=row["timeframe"],
                    kind=ACTION_DISABLE_TRAILING,
                    current=True,
                    target=False,
                    indicator_params=aligned_params,
                )
            )

        if key in STATIC_CAP_TARGETS:
            target_cap = STATIC_CAP_TARGETS[key]
            current_cap = Decimal(str(row["max_entry_price"]))
            if current_cap < target_cap:
                actions.append(
                    ConfigAction(
                        config_id=int(row["id"]),
                        asset=row["asset"],
                        strategy_name=row["strategy_name"],
                        timeframe=row["timeframe"],
                        kind=ACTION_RAISE_MAX_ENTRY,
                        current=current_cap,
                        target=target_cap,
                    )
                )

    return actions


def format_action(action: ConfigAction) -> str:
    """Restitue une action sous forme lisible pour la revue opérateur."""
    label = f"[{action.config_id}] {action.asset} / {action.strategy_name} ({action.timeframe})"
    if action.kind == ACTION_DISABLE_TRAILING:
        return f"{label}: enable_trailing_stop {action.current} -> {action.target}"
    return f"{label}: max_entry_price {action.current} -> {action.target}"
