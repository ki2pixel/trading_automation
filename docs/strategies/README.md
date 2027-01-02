# Stratégies de Trading

Ce répertoire regroupe l'ensemble des stratégies du moteur de backtest : **16 stratégies enregistrées** dans [strategy_registry.py](file:///home/kidpixel/trading_automation_v2/backtest_engine/strategy_registry.py) (chargées paresseusement), plus 1 module présent sur disque non enregistré (`noise_boundary_kernel.py`), traduites ou inspirées de Pine Script et optimisées en Python/Numba.

## Indicateurs Techniques

Les indicateurs sous-jacents (bibliothèque `backtest_engine/indicators/`) sont documentés dans le guide dédié : **[Indicateurs Techniques](../indicators/README.md)**.

---

## Organisation et Régimes de Marché

Les stratégies sont classées selon leur logique d'exécution et le régime de marché pour lequel elles ont été conçues.

### 1. Suivi de Tendance (Trend Following)
Ces stratégies visent à capturer des mouvements directionnels longs. Elles souffrent de faux signaux lors des phases de consolidation mais surperforment dans les marchés directionnels.
*   **HMA Crossover** : Croisement simple de deux moyennes mobiles de Hull. [Fiche technique](./hma_crossover.md)
*   **PMax Explorer** : Croisement d'une moyenne mobile avec un stop suiveur dynamique basé sur l'ATR. [Fiche technique](./pmax_explorer.md)
*   **Adaptive Volatility Trend (AVT)** : Mesure de tendance avec adaptation automatique à la volatilité via le ratio d'efficience de Kaufman. [Fiche technique](./adaptive_volatility_trend.md)
*   **Range Filter** : Filtre de bruit identifiant les débuts de tendances majeures. [Fiche technique](./range_filter.md)
*   **MSL Friendly Trend** : Suivi de tendance calé sur les cassures de structures de marché (Market Structure Levels). [Fiche technique](./msl_trend.md)
*   **Trend Type Indicator** : Filtre macro combinant l'ADX, le DMI et l'ATR pour définir la force directionnelle. [Fiche technique](./trend_type.md)
*   **Adaptive Trend Classification** : Classification des tendances par pondération adaptative de six types de moyennes mobiles. [Fiche technique](./adaptive_trend_classification.md)

### 2. Retour à la Moyenne & Intraday (Mean Reversion)
Stratégies cherchant à exploiter les extrêmes de prix et les épuisements de momentum.
*   **Noise Boundary Intraday** : Bandes de volatilité ancrées à l'ouverture quotidienne et au close de la veille; intègre des sorties complexes en escalier (ladder exits). Guide technique : [noise_boundary_intraday.md](./noise_boundary_intraday.md).
*   **Noise Boundary Kernel** : version expérimentale avec noyaux mathématiques (KDE) pour une estimation de densité du bruit plus précise; **module présent dans `backtest_engine/strategies/noise_boundary_kernel.py` mais non enregistré dans `StrategyRegistry`**. [Fiche technique](./noise_boundary_kernel.md)
*   **Cybernetic Trading (Transformée de Hilbert)** : Traitement de signal par quadrature et phase pour identifier le cycle dominant sans lag. Guide technique : [cybernetic_hilbert.md](./cybernetic_hilbert.md).
*   **Smart Trader Geometric** : Analyse géométrique isotrope mesurant l'aire et les distances par rapport aux pivots sans aucun lissage temporel. [Fiche technique](./smart_trader_geometric.md)

### 3. Modèles Statistiques & Machine Learning
Stratégies prédictives non-paramétriques et bayésiennes s'adaptant dynamiquement à l'historique récent.
*   **Lorentzian Classification (KNN)** : Classifieur de plus proches voisins mesurant la distance dans un espace de Lorentz déformé à multi-dimensions. Guide technique : [lorentzian_classification.md](./lorentzian_classification.md).
*   **HMM Regime Filter** : Modèle de Markov Caché (HMM) probabiliste à transitions d'état stabilisées par inertie. Guide technique : [hmm_regime_filter.md](./hmm_regime_filter.md).

### 4. Swing Trading & Exécutions Complexes
Stratégies axées sur la détection de structures de chandeliers ou la gestion avancée de positions (DCA/Grid).
*   **3Commas-Bot** : Simulateur de bot DCA classique avec croisement de moyennes et stops ATR. [Fiche technique](./3commas_bot.md)
*   **Bjorgum Double Tap** : Détection de patterns Double Top et Double Bottom avec sorties de cibles Fibonacci. [Fiche technique](./bjorgum_double_tap.md)
*   **Pivot Breakout Retest Signals** : Détection des cassures de pivots majeurs suivies d'une validation temporelle sur le retest. [Fiche technique](./pivot_retest.md)
*   **Momentum-based ZigZag** : Swing trading basé sur un oscillateur QQE lissé et un tracé de ZigZag stateful anti-lookahead. [Fiche technique](./momentum_based_zigzag.md)

---

## Configuration et Intégration

### Classes de Base (Héritage)
Pour réduire la duplication de code et standardiser le traitement des états, toutes les stratégies s'appuient sur le patron défini dans `BaseStrategyRunner` ou `BaseBrokerStrategyRunner`. Pour en savoir plus sur l'intégration et l'architecture de ces classes de base, consultez le guide technique dédié : **[Le Patron BaseStrategyRunner](strategy_base_runner.md)**.

### Fichiers de Configuration
Chaque stratégie possède un fichier de configuration par défaut au format JSON dans le dossier `configs/strategies/` (ex : `hma_crossover.default.json`). Ce fichier définit :
1.  **Les paramètres spécifiques** de l'indicateur (périodes, multiplicateurs, sources).
2.  **Les paramètres du broker** associés (commissions, slippage, direction autorisée, bracket exits, safety stops).

### Enregistrement des Stratégies
L'intégration d'une stratégie au moteur de backtest s'effectue dans [strategy_registry.py](../../backtest_engine/strategy_registry.py) :
```python
StrategyRegistry.register(
    StrategyInfo(
        name="nom_strategie",
        config_override_class=ConfigOverridesClass,
        run_function=run_function,
        load_overrides_function=load_overrides,
        overrides_from_mapping_function=overrides_from_mapping,
        indicators=["liste", "indicateurs"],
        vectorbt_prescan=vectorbt_prescan_function_or_none,
    )
)
```

Pour comprendre comment paramétrer au mieux les optimisations de chaque stratégie et éviter le sur-ajustement (curve-fitting), consultez la [Feuille de Route d'Optimisation](../../configs/strategies/README_OPTIMIZATION_ROADMAP.md).

*Guidé par documentation/SKILL.md — sections: Focus on Why, Validation ponctuation.*
