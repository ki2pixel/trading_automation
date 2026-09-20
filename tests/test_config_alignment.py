"""Tests unitaires du plan d'alignement des configurations Paper Trading.

Table de perspectives (charte §5.1) :

| Case ID | Input / Precondition | Perspective | Expected Result | Notes |
| :-- | :--- | :--- | :--- | :--- |
| TC-R2-N-01 | 3 configs cibles avec `enable_trailing_stop: true` + GMAB à 300 EUR | Équivalence – nominal | 4 actions, JSONB cible conforme | Cas de production |
| TC-R2-N-02 | Casse de l'actif différente de la cible (`randnleur` vs `RandnLEUR`) | Équivalence – normalisation | Action détectée | §2.7 tickers minuscules |
| TC-R2-N-03 | Configuration hors cible avec trailing activé | Équivalence – périmètre | Aucune action produite | Ne pas toucher aux autres setups |
| TC-R2-B-01 | Configurations déjà conformes | Limite – idempotence | Liste d'actions vide | Rejeu sans effet |
| TC-R2-B-02 | GMAB exactement au plafond cible (400 EUR) | Limite – borne | Aucune action | Comparaison stricte |
| TC-R2-E-01 | JSONB sans clé `enable_trailing_stop` | Erreur – donnée absente | Aucune action de désactivation | Ne pas inventer la clé |
| TC-R2-E-02 | `indicator_params` à `None` | Erreur – donnée absente | Aucune action, pas d'exception | Robustesse de lecture |
"""

from decimal import Decimal

from backtest_engine.live.paper_trading.config_alignment import (
    ACTION_DISABLE_TRAILING,
    ACTION_RAISE_MAX_ENTRY,
    format_action,
    plan_config_actions,
)


def config_row(
    config_id: int,
    asset: str,
    strategy_name: str,
    timeframe: str,
    max_entry_price: str = "100.00",
    indicator_params=None,
):
    return {
        "id": config_id,
        "asset": asset,
        "strategy_name": strategy_name,
        "timeframe": timeframe,
        "is_active": True,
        "max_entry_price": Decimal(max_entry_price),
        "indicator_params": indicator_params,
    }


def test_tc_r2_n_01_plan_targets_production_configs():
    # Given: les 3 configs Phase 2 au trailing activé et GMAB sous son plafond cible
    rows = [
        config_row(2, "NVO", "momentum_based_zigzag", "45m",
                   indicator_params={"enable_trailing_stop": True, "stop_loss_pct": 0.5}),
        config_row(16, "randnleur", "momentum_based_zigzag", "10m",
                   indicator_params={"enable_trailing_stop": True, "stop_loss_pct": 5.0}),
        config_row(10, "SAP", "momentum_based_zigzag", "30m",
                   indicator_params={"enable_trailing_stop": True, "stop_loss_pct": 4.8}),
        config_row(4, "GMAB", "3commas_bot", "60m", max_entry_price="300.00",
                   indicator_params={"rnr": 0.5}),
    ]

    # When: planification de l'alignement
    actions = plan_config_actions(rows)

    # Then: 4 actions attendues, JSONB cible avec le trailing désactivé et cap aligné
    assert len(actions) == 4
    trailing_actions = [a for a in actions if a.kind == ACTION_DISABLE_TRAILING]
    cap_actions = [a for a in actions if a.kind == ACTION_RAISE_MAX_ENTRY]
    assert {a.config_id for a in trailing_actions} == {2, 16, 10}
    assert all(a.target is False for a in trailing_actions)
    assert all(a.indicator_params["enable_trailing_stop"] is False for a in trailing_actions)
    # Les autres clés du JSONB sont préservées
    assert trailing_actions[0].indicator_params["stop_loss_pct"] == 0.5
    assert len(cap_actions) == 1
    assert cap_actions[0].config_id == 4
    assert cap_actions[0].current == Decimal("300.00")
    assert cap_actions[0].target == Decimal("400.00")


def test_tc_r2_n_02_asset_matching_is_case_insensitive():
    # Given: une configuration cible dont le ticker est stocké en casse mixte
    rows = [config_row(1, "RandnLEUR", "momentum_based_zigzag", "10m",
                       indicator_params={"enable_trailing_stop": True})]

    # When: planification
    actions = plan_config_actions(rows)

    # Then: la cible est reconnue malgré la casse
    assert len(actions) == 1
    assert actions[0].kind == ACTION_DISABLE_TRAILING


def test_tc_r2_n_03_non_target_config_is_untouched():
    # Given: un setup hors périmètre avec trailing activé
    rows = [config_row(7, "teniteur", "3commas_bot", "30m",
                       indicator_params={"enable_trailing_stop": True, "trail_loss_pct": 1.0})]

    # When: planification
    actions = plan_config_actions(rows)

    # Then: aucune action, le paramètre certifié reste intact
    assert actions == []


def test_tc_r2_b_01_plan_is_idempotent_on_aligned_configs():
    # Given: des configurations déjà alignées (trailing désactivé, cap au-dessus de la cible)
    rows = [
        config_row(2, "NVO", "momentum_based_zigzag", "45m",
                   indicator_params={"enable_trailing_stop": False}),
        config_row(4, "GMAB", "3commas_bot", "60m", max_entry_price="400.00"),
    ]

    # When: planification
    actions = plan_config_actions(rows)

    # Then: aucune action, le rejeu est sans effet
    assert actions == []


def test_tc_r2_b_02_cap_equal_to_target_produces_no_action():
    # Given: GMAB exactement au plafond cible
    rows = [config_row(4, "GMAB", "3commas_bot", "60m", max_entry_price="400.00")]

    # When: planification
    actions = plan_config_actions(rows)

    # Then: la comparaison est stricte, aucune action
    assert actions == []


def test_tc_r2_e_01_missing_trailing_key_is_not_invented():
    # Given: un JSONB qui ne déclare pas la clé de trailing (défaut exécuteur: False)
    rows = [config_row(2, "NVO", "momentum_based_zigzag", "45m",
                       indicator_params={"stop_loss_pct": 0.5})]

    # When: planification
    actions = plan_config_actions(rows)

    # Then: aucune écriture, la clé absente n'est pas créée
    assert actions == []


def test_tc_r2_e_02_none_indicator_params_is_tolerated():
    # Given: une configuration sans paramètres d'indicateur
    rows = [config_row(2, "NVO", "momentum_based_zigzag", "45m", indicator_params=None)]

    # When: planification
    actions = plan_config_actions(rows)

    # Then: aucune exception et aucune action
    assert actions == []


def test_format_action_is_human_readable():
    # Given: une action de relèvement de plafond et une action de désactivation
    cap_rows = [config_row(4, "GMAB", "3commas_bot", "60m", max_entry_price="300.00")]
    trailing_rows = [config_row(2, "NVO", "momentum_based_zigzag", "45m",
                                indicator_params={"enable_trailing_stop": True})]

    # When: formatage pour la revue opérateur
    cap_label = format_action(plan_config_actions(cap_rows)[0])
    trailing_label = format_action(plan_config_actions(trailing_rows)[0])

    # Then: chaque ligne identifie la configuration et la transition
    assert "[4]" in cap_label
    assert "GMAB / 3commas_bot (60m)" in cap_label
    assert "300.00 -> 400.00" in cap_label
    assert "enable_trailing_stop True -> False" in trailing_label
