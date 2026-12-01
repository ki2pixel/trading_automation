# Suivi de Progression & Historique des Phases - Paper Trading

Ce document consigne l'historique des phases d'évaluation du moteur de Paper Trading, les métriques auditées, les diagnostics comportementaux et la feuille de route des ajustements de configuration.

---

## 📅 Chronologie des Phases

- **Phase 1 (30/06/2026 au 24/07/2026)** : Évaluation initiale multi-stratégies (87 trades clôturés, 9 actifs).
- **Phase 2 (À partir du 25/07/2026)** : Réajustement et basculement sur le portefeuille certifié des **53 setups d'Optuna** (8 actifs/stratégies champions, fermeture des positions Phase 1 pour remise à zéro du benchmark).
- **Phase 2, point d'étape (26/07/2026 au 19/09/2026)** : 45 trades clôturés, PnL brut **+3.28 €**, PnL net simulé Bybit **-23.72 €** ; 5 des 8 setups champions n'ont généré aucun trade et les positions se referment à la première bougie suivant l'entrée. Diagnostic complet en section 3.
- **Phase 3-A - Remédiation (20/09/2026)** : sorties à une bougie corrigées à la racine et traçabilité des sorties rétablie. **Point de bascule comportemental** : les configurations ont été alignées en cours de session, sans aucune position ouverte au moment du changement ; les correctifs de code (R-1, R-4, R-5) prennent effet au redéploiement du moteur. Toute statistique postérieure au 20/09/2026 relève d'un régime différent de celui analysé en section 3.
- **Phase 3-B, bilan post-remédiation (21/09/2026 au 01/12/2026)** : 37 trades clôturés (+ 1 position ouverte sur `NVO`), PnL brut **+22.61 €**, PnL net simulé Bybit **+0.39 €**. Les sorties à une bougie sont totalement éradiquées (`0` trade ≤ 15 min), le payoff ratio remonte de **0.84** à **2.60**, et 100 % des sorties portent un motif tracé ; en revanche, les 5 setups non-`momentum_based_zigzag` restent à **0 trade** depuis 129 jours en raison d'un défaut de contrat `result.bars['long_entry']` dans le code des stratégies. Bilan complet en section 4.

---

## 1. Phase 1 : Bilan Quantitative & Diagnostic Comportemental (30/06/2026 - 24/07/2026)

### A. Synthèse des Performances Globale (87 Trades Appariés FIFO)

| Métrique Financière / Quantitative | Valeur Reconstituée |
| :--- | :--- |
| **Période d'Évaluation** | **30 Juin 2026 au 24 Juillet 2026** |
| **Total Transactions DB** | **178 transactions** (174 clôturées + 4 ouvertes) |
| **Paires Achat/Vente Clôturées** | **87 trades complets** |
| **Win Rate (Taux de Réussite)** | **36.78 %** (32 Gagnants / 55 Perdants) |
| **PnL Brut / Net Trading 212 (€)** | **+71.52 €** (+23.84 % sur capital engagé par bucket) |
| **PnL Net Simulé (Bybit 0.10%)** | **+21.91 €** (Coût total des commissions : **49.61 €**) |
| **Gain Moyen (Average Win)** | **+6.06 €** (+2.25 %) |
| **Perte Moyenne (Average Loss)** | **-2.22 €** (-0.75 %) |
| **Payoff Ratio (Gain/Perte)** | **2.72** (Excellente asymétrie > 2.0) |
| **Profit Factor** | **1.58** (Gross Wins 194.02 € / Gross Losses 122.50 €) |
| **Espérance par Trade** | **+0.82 € / trade** (+0.35 %) |
| **Max Drawdown (Peak-to-Trough)** | **-38.76 €** |
| **Durée Moyenne de Rétention** | **21.07 heures** (1264.2 minutes) |

---

### B. Diagnostic d'Anomalie : Sur-Trading & Outlier SAP

1. **Impact d'un Outlier Positif Majeur** :
   - Un trade unique sur **SAP** le 06/07/2026 a généré **+91.76 € (+30.58 %)** en 34.76 minutes suite à un mouvement de prix brutal.
   - Hors cet outlier, les 86 autres trades cumulent un PnL de **-20.24 €**.
2. **Détection du Whipsawing (< 2 Heures)** :
   - **32 trades sur 87 (36.8 %)** ont été clôturés en moins de 2 heures.
   - En dehors de SAP, **31 de ces 32 trades ultra-courts sont perdants**, générant **-16.22 €** d'érosion sur faux signaux et mèches intraday.
3. **Fragilité des Stop-Loss Ultra-Serrés (0.5%)** :
   - Les Stop-Loss fixes de 0.5% (ex: `AMS.MC` 10m avec 0/7 wins) déclenchent des sorties prématurées sur le simple bruit du spread bid-ask ou des mèches sub-barres intraday.
   - À l'inverse, les setups possédant des Stop-Loss plus larges ou des timeframes plus mûrs (`randnleur` 10m avec SL 5.0% -> **+13.95 €**, `NVO` 45m -> **+8.45 €**) ont montré une excellente résilience.

---

## 2. Phase 2 : Plan d'Ajustement & Protocoles (À partir du 25/07/2026)

### A. Règle d'Ingénierie Quantique

Pour préserver l'avantage statistique sans dégrader les garanties de backtest :
- **Règle** : Aucune modification manuelle "au feeling" des hyperparamètres d'indicateurs.
- **Solution** : Basculer exclusivement sur les setups **déjà certifiés et consignés dans `docs/portfolio_deploiement_immediat.md`** (53 setups validés par Optuna & Walk-Forward Analysis).

---

### B. Sélection du Portefeuille Rectifié Phase 2 (8 Setups Champions)

Les 8 configurations suivantes ont été sélectionnées dans `docs/portfolio_deploiement_immediat.md` pour constituer le portefeuille certifié Phase 2 :

| Actif | Stratégie | Timeframe | Presets & Paramètres d'Indicateurs Certifiés | Rendement Mensuel Théorique | Role dans le Portefeuille |
| :--- | :--- | :---: | :--- | ---: | :--- |
| **`ZEAL.CO`** | `cybernetic_hilbert` | **45m** | `hilbert_smooth_period: 12, SL: 1.0%, TP: 12.0%` | **56.73 € / mois** | Fer de lance performance (Sharpe 3.36) |
| **`NVO`** | `momentum_based_zigzag` | **45m** | `rsi_period: 8, qqe_factor: 2.0, SL: 0.5%, TP: 11.9%` | **18.18 € / mois** | Swing trend-following mûr |
| **`GMAB`** | `3commas_bot` | **60m** | `ma_type1: DEMA, ma_type2: HMA, ma1: 8, ma2: 10` | **8.78 € / mois** | Croisement de moyennes mobiles lissées |
| **`dpwdeeur`** | `adaptive_volatility_trend` | **45m** | `length: 45, atr_len: 10, rsi_len: 10, atr_mult: 3.9` | **6.88 € / mois** | Filtre de volatilité adaptatif (Sharpe 1.22) |
| **`teniteur`** | `3commas_bot` | **30m** | `ma_type1: HEMA, ma_type2: SMA, ma1: 5, ma2: 38` | **6.83 € / mois** | Suivi de tendance moyen terme |
| **`akzanleur`** | `adaptive_volatility_trend` | **30m** | `length: 25, atr_len: 12, rsi_len: 7, atr_mult: 3.5` | **5.65 € / mois** | Régime de volatilité régulier (Sharpe 1.24) |
| **`SAP`** | `momentum_based_zigzag` | **30m** | `rsi_period: 25, qqe_factor: 5.6, SL: 4.8%, TP: 13.4%` | **2.29 € / mois** | Validation terrain Phase 1 confirmée |
| **`randnleur`** | `momentum_based_zigzag` | **10m** | `rsi_period: 18, qqe_factor: 6.0, SL: 5.0%, TP: 13.4%` | **0.84 € / mois** | Resilient sur 10m grâce au SL large 5% |

---

### C. Protocole de Clôture des Positions & Remise à Zéro (Clean Slate)

Afin d'étalonner la Phase 2 sur une base 100% vierge et mesurable :

1. **Clôture au Prix du Marché** : Clôturer les 4 positions ouvertes (`daideeur`, `AMS.MC`, `belgbeeur`, `randnleur`) au prix du marché actuel et insérer les transactions `SELL` d'achèvement de la Phase 1.
2. **Nettoyage de `paper_positions`** : Vider la table des positions actives.
3. **Mise à Jour de `paper_strategy_configs`** :
   - Désactiver toutes les anciennes configurations Phase 1 (`is_active = False`).
   - Activer et insérer les 8 configurations certifiées ci-dessus (`is_active = True`).
4. **Initialisation des Buckets de Capital** : Réinitialiser chaque bucket de capital par stratégie à **300.00 €**.

---

## 3. Phase 2 : Bilan Quantitative & Diagnostic (26/07/2026 au 19/09/2026)

Le présent bilan couvre les transactions strictement postérieures à la remise à zéro du 25/07/2026 19:47 UTC. Les clôtures de Phase 1 (`AMS.MC`, `belgbeeur`, `daideeur`, `randnleur` de la veille) restent rattachées à la section 1. Source de vérité : table `paper_transactions` interrogée en lecture seule, appariement FIFO par couple `(asset, strategy_name)`, calculs reproductibles via `scripts/paper_trading_report.py` et couverts par `tests/test_paper_trading_reporting.py`.

### A. Synthèse des Performances Globale (45 Trades Appariés FIFO)

| Métrique Financière / Quantitative | Valeur Constatée | Rappel Phase 1 |
| :--- | :--- | :--- |
| **Période d'Évaluation** | **26 Juillet 2026 au 19 Septembre 2026** (56 jours) | 30/06 au 24/07 (25 jours) |
| **Total Transactions DB** | **90 transactions** (45 BUY / 45 SELL) | 178 transactions |
| **Paires Achat/Vente Clôturées** | **45 trades complets** (0 vente orpheline, 0 position résiduelle) | 87 trades complets |
| **Win Rate (Taux de Réussite)** | **57.78 %** (26 Gagnants / 19 Perdants) | 36.78 % (32 / 55) |
| **PnL Brut / Net Trading 212 (€)** | **+3.28 €** sur **27 003.28 €** de turnover | +71.52 € |
| **PnL Net Simulé (Bybit 0.10%)** | **-23.72 €** (Coût total des commissions : **27.00 €**) | +21.91 € |
| **Gain Moyen (Average Win)** | **+0.96 €** (+0.32 %) | +6.06 € (+2.25 %) |
| **Perte Moyenne (Average Loss)** | **-1.14 €** (-0.38 %) | -2.22 € (-0.75 %) |
| **Payoff Ratio (Gain/Perte)** | **0.84** (asymétrie inversée, < 1.0) | 2.72 |
| **Profit Factor** | **1.15** (Gross Wins 24.96 € / Gross Losses 21.68 €) | 1.58 (194.02 € / 122.50 €) |
| **Espérance par Trade** | **+0.07 € / trade** (+0.024 %) | +0.82 € / trade (+0.35 %) |
| **Durée Moyenne de Rétention** | **3.12 heures** (minimum 9.0 min, maximum 23.98 h) | 21.07 heures |
| **Trades clôturés en moins de 2 h** | **34 / 45 (75.6 %)** | 32 / 87 (36.8 %) |
| **Trades clôturés en moins de 1 jour** | **45 / 45 (100 %)** | non mesuré |
| **Max Drawdown (courbe de capital réalisée)** | **-27.87 €** sur une base de 2 400 € engagés (-1.16 %) ; pire bucket isolé : **-13.22 € (-4.40 %)** sur `NVO` | -38.76 € |

Méthodologie du drawdown : la courbe de capital est reconstruite sur les clôtures réelles (PnL net booké, frais déduits). La reconstitution mark-to-market bougie par bougie est impossible sur la période, `live_candles_1m` étant purgée à 7 jours (`backtest_engine/live/trading212/ingestor.py:122`). Le drawdown publié est donc une borne basse.

Répartition des durées de rétention : **18 trades ≤ 15 min** (une bougie), 16 de 15 min à 2 h, 11 de 2 h à 1 jour, **0 au-delà d'un jour**.

---

### B. Décomposition par Setup Champion (Base 300 € par Bucket)

| Setup | Tf | Trades | Win Rate | PnL Brut | PnL Net Simulé | Profit Factor | Payoff | Rétention Moy. | Théorique / mois |
| :--- | :---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| **`NVO`** / `momentum_based_zigzag` | 45m | 22 | 63.64 % | +0.32 € | **-12.88 €** | 1.02 | 0.59 | 3.77 h | 18.18 € |
| **`randnleur`** / `momentum_based_zigzag` | 10m | 22 | 54.55 % | +6.60 € | **-6.61 €** | 2.40 | 2.00 | 2.43 h | 0.84 € |
| **`SAP`** / `momentum_based_zigzag` | 30m | 1 | 0.00 % | -3.64 € | **-4.23 €** | 0.00 | n/a | 3.98 h | 2.29 € |
| **`ZEAL.CO`** / `cybernetic_hilbert` | 45m | **0** | n/a | 0.00 € | 0.00 € | n/a | n/a | n/a | 56.73 € |
| **`GMAB`** / `3commas_bot` | 60m | **0** | n/a | 0.00 € | 0.00 € | n/a | n/a | n/a | 8.78 € |
| **`dpwdeeur`** / `adaptive_volatility_trend` | 45m | **0** | n/a | 0.00 € | 0.00 € | n/a | n/a | n/a | 6.88 € |
| **`teniteur`** / `3commas_bot` | 30m | **0** | n/a | 0.00 € | 0.00 € | n/a | n/a | n/a | 6.83 € |
| **`akzanleur`** / `adaptive_volatility_trend` | 30m | **0** | n/a | 0.00 € | 0.00 € | n/a | n/a | n/a | 5.65 € |

Trois constats structurent la suite du diagnostic :

1. **Le portefeuille certifié n'a jamais été réellement déployé** : les 5 setups sur 8 restés silencieux totalisent **84.87 €/mois** de rendement théorique cumulé et n'ont exécuté aucune transaction en 56 jours.
2. **La concentration est totale** : 45 trades répartis sur 3 setups seulement, tous en `momentum_based_zigzag` et sur 3 timeframes courts (10m, 30m, 45m).
3. **Le win rate progresse (57.78 % contre 36.78 %) mais le gain moyen s'effondre** (+0.96 € contre +6.06 € en Phase 1) : les positions gagnantes sont coupées à ~0.3 % au lieu des objectifs TP de 11.9 % à 13.4 %.

---

### C. Diagnostic d'Anomalie n°1 : Sorties Systématiques à la Première Bougie

**Constat quantitatif** : sur les 45 trades, 18 durent moins de 15 minutes et 34 moins de deux heures. Les durées se concentrent exactement sur une bougie du timeframe (`randnleur` 10m : 10 à 11 minutes ; `NVO` 45m : 44 à 46 minutes). Les amplitudes réalisées vont de -1.03 % à +0.65 %, très inférieures aux brackets configurés.

**Démonstration par élimination** :

- Le Stop-Loss dur (`NVO` 0.5 %, `randnleur` 5.0 %, `SAP` 4.8 %) exige des pertes qu'aucune sortie observée n'atteint, sauf les trois plus fortes (-4.38 €, -2.82 €, -3.64 €).
- Le Take-Profit (11.9 % à 13.4 %) n'a jamais été approché.
- Le signal de sortie de stratégie est neutralisé à cette échéance : `count_bars_since_entry()` retourne **0 bougie** à la première évaluation suivant l'entrée (vérifié sur données de production : entrée 08/09/2026 07:51:08 UTC, dernière bougie clôturée 07:50, soit 0 bougie ; MHP à 3 bougies bloquant), et le Minimum Holding Period implémenté au 27/07 ne couvre que ce chemin (`signal_executor.py:1204-1214`).

**Cause racine identifiée : réarmement du trailing stop sur un plus-haut historique hérité de la position précédente.**

1. Les configurations vivantes des trois setups tradants portent `enable_trailing_stop: true` (absente des configurations de référence `db_setup.py:172-181, 283-289, 337-342`, et absente de la table du §2.B ci-dessus).
2. Les clés `trail_profit_pct` / `trail_loss_pct` étant absentes du JSONB, l'instanciation retombe sur les valeurs par défaut **0.5 % / 0.5 %** (`signal_executor.py:1239-1245`).
3. L'instance de règle est mise en cache par couple `(strategy, asset)` pour toute la durée de vie du processus (`signal_executor.py:1221, 1263`) et son plus-haut historique n'est réinitialisé que si `evaluate()` reçoit une position à plat (`broker.py:304-305`). Or l'exécuteur n'évalue les règles que lorsqu'une position est ouverte (`signal_executor.py:1294-1295`) : le plus-haut historique **survit donc à la clôture**.
4. Conséquence reproduite en environnement isolé : une position fraîche, affichée à 0.00 % de PnL, déclenche immédiatement `Trailing SL hit (DD=0.5%)` parce qu'elle est comparée au pic de la position précédente.
5. La cadence d'évaluation verrouille le timing : une configuration n'est évaluée qu'à la clôture d'une nouvelle bougie (`signal_executor.py:735`), d'où une sortie à exactement une bougie après chaque entrée.

Ce défaut explique également la dégradation du payoff ratio (0.84) : le mécanisme coupe indifféremment les positions gagnantes et perdantes au premier souffle de volatilité.

---

### D. Diagnostic d'Anomalie n°2 : Cinq Setups Champions Sans Aucune Transaction

**État vérifié en base** (`paper_strategy_configs`) : `ZEAL.CO`, `GMAB`, `dpwdeeur`, `teniteur` et `akzanleur` sont tous `is_active = true`, `run_status = 'active'`, `last_error = NULL`, avec les hyperparamètres conformes au §2.B et une couverture complète (mapping tickers `backtest_engine/live/utils.py:30-66`, calendrier `configs/market_hours.json`). Leurs prix vivants et leur historique 1 minute sont disponibles. L'absence de transaction ne provient donc ni d'une configuration désactivée, ni d'un instrument non mappé, ni d'un calendrier de place erroné.

**Traces exploitables** : la table `paper_evaluations` ne conserve que les 48 dernières heures (`engine.py:154, 232`), soit une fenêtre intégralement tombée sur un week-end de marché fermé (18/09 18:19 UTC au 20/09 18:18 UTC). Une seule trace utile subsiste : `ZEAL.CO` a produit 2 évaluations `NO_SIGNAL` en marché ouvert, ce qui démontre que sa chaîne d'évaluation fonctionne et que l'absence vient du signal d'entrée lui-même, non d'une erreur technique. Pour les quatre autres, l'attribution définitive est impossible en l'état.

**Deux mécanismes candidats restent ouverts, et l'un d'eux est documenté par l'observation suivante** :

1. **Plafond d'entrée statique** : le `Max Entry Price` dynamique (close de veille × 1.30) retombe sur la limite fixe de la base lorsque le close précédent est indisponible. Or `compute_previous_day_close()` met en cache la valeur par couple `(asset, date)` **y compris la valeur `None`** (`execution_guards.py:25, 44-46, 65-70`) : un premier appel sans close de veille fige le repli statique pour toute la journée. Cette mécanique a été mise en évidence par deux cas d'échec dépendants de l'ordre d'exécution dans `tests/test_execution_guards.py`, désormais corrigés (R-5). Expositions constatées au 20/09/2026 : **`GMAB` cote 305.70 € pour un plafond statique de 300.00 € (101.9 %)**, `SAP` 183.12 € / 200.00 € (91.6 %), `ZEAL.CO` 42.20 € / 50.00 € (84.4 %).
2. **Filtre de régime de volatilité (ATR Gate)** : actif par défaut (`signal_executor.py:942`, seuil P25 sur 100 bougies). Il peut légitimement bloquer une majorité de signaux sur des actifs en volatilité comprimée, sans qu'aucune trace ne survive au-delà de 48 heures.

---

### E. Économie de l'Edge et Concentration du Portefeuille

**Le coût de transaction annule l'espérance brute.** L'espérance mesurée est de **+0.0243 % par trade**, pour un coût aller-retour de **0.20 %** sous le modèle Bybit (0.10 % par jambe). Sur les 27 003.28 € de turnover, les frais simulés atteignent **27.00 €, soit 8.2 fois l'espérance brute cumulée (3.28 €)**. Le seuil d'espérance minimal viable est de fait supérieur à 0.20 %, ce qu'aucun des trois setups tradants n'atteint. À noter que le moteur n'applique aucune commission aux actifs Trading 212 (`signal_executor.py:1033`) : le PnL brut de +3.28 € reste positif, mais il représente +0.14 % de capital engagé sur 56 jours, sans marge de sécurité pour un déploiement réel.

**La diversification attendue est inexistante.** Le portefeuille Phase 2 devait répartir le risque sur 8 actifs, 5 stratégies et 7 timeframes ; il a concentré 100 % de son activité sur `momentum_based_zigzag`, 3 actifs et 3 timeframes, avec 97.8 % du volume sur deux paires (`NVO`, `randnleur`). Toute conclusion statistique tirée de cette période porte donc sur un seul modèle de signal.

---

### F. Plan d'Ajustement Phase 3 (Statut au 20/09/2026)

Toutes les remédiations ci-dessous ont été exécutées le 20/09/2026, hors R-3 (abandonné sur argument technique) et R-6 (chantier de recherche).

| Réf. | Correctif | Localisation | Justification | Statut |
| :--- | :--- | :--- | :--- | :--- |
| **R-1** | Réinitialiser l'état des règles de sortie à chaque nouvelle position (contrat `reset()` porté par `ExitRule` et `ExitOrchestrator`, détection du changement de position par `paper_positions.id`) | `backtest_engine/broker.py`, `signal_executor.py:_maybe_reset_exit_rules` | Supprime la sortie systématique à une bougie, cause n°1 de l'effondrement du payoff | **✅ Appliqué** |
| **R-2** | Désactiver les trailing stops non certifiés (`NVO`, `randnleur`, `SAP`) et porter le plafond statique de `GMAB` de 300.00 € à 400.00 € | `backtest_engine/live/paper_trading/config_alignment.py`, `scripts/align_paper_configs.py` | Élimine la dérive entre le portefeuille documenté et le portefeuille exécuté | **✅ Appliqué** |
| **R-3** | Étendre le Minimum Holding Period aux règles de sortie broker | `signal_executor.py:1216-1300` | Reformulé puis abandonné : bloquer un trailing stop ou un stop de sécurité par un MHP reviendrait à retarder une sortie de protection. Le MHP reste limité aux signaux de stratégie, son périmètre réel est désormais documenté au §5.B | 📋 **Abandonné** |
| **R-4** | Persister `exit_reason` sur les transactions, porter la rétention des évaluations à 7 jours (variable `PAPER_EVAL_RETENTION_HOURS`) et exposer le motif dans l'API et le dashboard | Migration V4 (`db_setup.py`), `signal_executor.py`, `api.py`, `engine.py`, `static/index.html`, `static/js/modules/logs.js` | Sans traçabilité, aucun post-mortem n'était possible au-delà de 48 h | **✅ Appliqué** (historique antérieur non rétroactif) |
| **R-5** | Ne plus mémoriser la valeur `None` dans le cache du close de veille | `execution_guards.py:44-74` | Empêche le repli statique de figer le plafond d'entrée pour 24 h (exposition `GMAB`) | **✅ Appliqué** |
| **R-6** | Introduire un plancher d'espérance : ne router un signal que si l'amplitude attendue excède les frais aller-retour | Pre-trade checks `signal_executor.py` | Contredit la règle d'ingénierie quantique du §2.A : à traiter comme un chantier de re-validation, avec WFA sur les actifs de référence | 📋 **Proposé** |

Effets attendus, à contrôler lors du prochain point d'étape : effondrement de la tranche des trades de moins de 15 minutes, durées de rétention supérieures ou égales à 3 bougies en dehors des déclenchements de Stop-Loss et de Take-Profit, et apparition de motifs de sortie renseignés sur les nouvelles transactions.

---

## 4. Phase 3 : Bilan Post-Remédiation & Audit Structurel (21/09/2026 au 01/12/2026)

Le présent bilan couvre les transactions postérieures aux remédiations du 20/09/2026 (§3.F), depuis la première entrée du `21/09/2026 10:21:13` (`randnleur`) jusqu'au `01/12/2026 15:16:38` (fuseau `Europe/Paris` issu de l'export dashboard `static/js/modules/logs.js`). La présence systématique de `exit_reason` dès la première clôture (`23/09/2026`) et la disparition immédiate des sorties à une bougie confirment le déploiement effectif de R-1, R-2 et R-4 en production dès l'ouverture de cette fenêtre.

**Note méthodologique sur la reconstitution depuis l'export UI** : l'appariement suit le protocole FIFO par couple `(asset, strategy_name)` de `backtest_engine/live/paper_trading/reporting.py`. L'interface (`logs.js:94-98`) arrondissant l'affichage des prix unitaires et des totaux à 2 décimales alors que `SignalExecutor` (`signal_executor.py:1037-1058, 1170`) alloue exactement **300.00 €** par `BUY` (avec des prix bruts à 3 décimales sur `NVO`, par ex. `34.571 €`), les calculs ci-dessous utilisent la base nominale `300.00 €` (`total_value` de l'achat) comme `cost_basis` et le `total_value` affiché à la vente comme `proceeds`. *(À titre de contrôle, un recalcul strict sur les prix unitaires arrondis à 2 décimales donne `+22.48 €` brut et `+0.25 €` net simulé Bybit, soit un écart résiduel de `0.13 €` concentré sur `NVO`.)*

### A. Synthèse des Performances Globale (37 Trades Appariés FIFO)

| Métrique Financière / Quantitative | Valeur Constatée (Phase 3-B) | Rappel Phase 2 (26/07 - 19/09) | Rappel Phase 1 (30/06 - 24/07) |
| :--- | :--- | :--- | :--- |
| **Période d'Évaluation** | **21 Septembre 2026 au 01 Décembre 2026** (72 jours) | 26/07 au 19/09 (56 jours) | 30/06 au 24/07 (25 jours) |
| **Total Transactions** | **75 transactions** (38 BUY / 37 SELL) | 90 transactions (45 / 45) | 178 transactions |
| **Paires Achat/Vente Clôturées** | **37 trades complets** (0 vente orpheline, **1 lot ouvert** `NVO` au 01/12 15:16 : `7.942391` u. à `37.77 €` / `300.00 €`) | 45 trades complets (0 ouvert) | 87 trades complets (4 ouverts) |
| **Win Rate (Taux de Réussite)** | **32.43 %** (12 Gagnants / 25 Perdants) | 57.78 % (26 / 19) | 36.78 % (32 / 55) |
| **PnL Brut / Net Trading 212 (€)** | **+22.61 €** sur **22 222.61 €** de turnover (+0.94 % sur 2 400 € ; +2.51 % sur 900 € actifs) | +3.28 € sur 27 003.28 € | +71.52 € |
| **PnL Net Simulé (Bybit 0.10 %)** | **+0.39 €** (Coût total des commissions : **22.22 €**) | -23.72 € (frais : 27.00 €) | +21.91 € (frais : 49.61 €) |
| **Gain Moyen (Average Win)** | **+9.49 €** (+3.16 %) | +0.96 € (+0.32 %) | +6.06 € (+2.25 %) |
| **Perte Moyenne (Average Loss)** | **-3.65 €** (-1.22 %) | -1.14 € (-0.38 %) | -2.22 € (-0.75 %) |
| **Payoff Ratio (Gain/Perte)** | **2.60** (asymétrie positive restaurée, > 2.0) | 0.84 (< 1.0) | 2.72 |
| **Profit Factor** | **1.25** (Gross Wins 113.87 € / Gross Losses 91.26 €) | 1.15 (24.96 € / 21.68 €) | 1.58 (194.02 € / 122.50 €) |
| **Espérance par Trade** | **+0.61 € / trade** (+0.204 %) | +0.07 € / trade (+0.024 %) | +0.82 € / trade (+0.35 %) |
| **Durée Moyenne de Rétention** | **67.51 heures** (2.81 jours ; min 44.0 min, max 12.99 j) | 3.12 heures (9.0 min - 23.98 h) | 21.07 heures |
| **Trades clôturés ≤ 15 min (1 bougie)** | **0 / 37 (0.0 %)** | 18 / 45 (40.0 %) | non isolé |
| **Trades clôturés en moins de 2 h** | **3 / 37 (8.1 %)** (tous sur SL dur 0.5 % `NVO`) | 34 / 45 (75.6 %) | 32 / 87 (36.8 %) |
| **Trades clôturés en moins de 1 jour** | **16 / 37 (43.2 %)** | 45 / 45 (100 %) | non mesuré |
| **Trades clôturés au-delà d'un jour** | **21 / 37 (56.8 %)** | 0 / 45 (0.0 %) | non mesuré |
| **Max Drawdown (courbe réalisée)** | **-38.57 €** sur base 2 400 € (-1.59 %, pic 21/10 → creux 03/11) ; pire bucket en € : **-28.60 € (-8.50 %)** sur `randnleur` (`SAP` : -27.34 € / -9.11 %) | -27.87 € (-1.16 %) | -38.76 € |

**Validation des trois effets attendus (§3.F)** :

1. **Éradication des sorties à une bougie** : la tranche `≤ 15 min` passe de **18/45 (40.0 %)** à **0/37 (0.0 %)** ; les durées `> 1 j` passent de **0 %** à **56.8 %**, portant la rétention moyenne à **67.51 h** (`× 21.6`).
2. **Respect du MHP (≥ 3 bougies)** : hors déclenchements de `NetBracketExitRule`, le trade le plus court clôturé sur `Strategy Exit Signal` dure **260 min** (`4.33 h` sur `randnleur` 10m), et les sorties nocturnes sur `NVO` 45m (`22/09 16:16 → 23/09 09:31`) et `SAP` 30m (`30/11 16:30 → 01/12 09:30`) comptent exactement **3 bougies clôturées** en séance.
3. **Traçabilité rétablie à 100 %** : les **37 transactions `SELL`** comportent toutes un `exit_reason` explicite.

Répartition des durées de rétention : **0 trade ≤ 15 min**, 3 de 15 min à 2 h, 13 de 2 h à 1 j, **21 au-delà d'un jour**.

**Bilan mensuel et cumulé Phase 2 + Phase 3 (26/07 au 01/12/2026)** :

- **Par mois de clôture (Phase 3-B)** : Septembre (21–30/09) : 7 trades (2G/5P), **-16.57 €** brut / **-20.75 €** net ; Octobre : 15 trades (5G/10P), **+28.69 €** brut / **+19.66 €** net ; Novembre : 14 trades (5G/9P), **+12.64 €** brut / **+4.23 €** net ; Décembre (01/12) : 1 trade (0G/1P), **-2.15 €** brut / **-2.75 €** net.
- **Cumul depuis la remise à zéro du 25/07 (129 jours)** : **82 trades clôturés** (38G / 44P, Win Rate **46.34 %**), **49 225.89 €** de turnover, **+25.89 €** de PnL brut Trading 212 et **-23.33 €** de PnL net simulé Bybit (`49.22 €` de frais simulés). Les `+0.39 €` nets de la Phase 3 compensent tout juste les frais courants sans absorber la perte nette de `-23.72 €` héritée de la Phase 2.

---

### B. Décomposition par Setup Champion & Motifs de Sortie

| Setup | Tf | Trades | Win Rate | PnL Brut | PnL Net Simulé | Profit Factor | Payoff | Rétention Moy. | Max DD Bucket | Théorique / mois |
| :--- | :---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| **`NVO`** / `momentum_based_zigzag` | 45m | 18 | 33.33 % | +30.82 € | **+19.99 €** | 2.40 | 4.81 | 53.72 h | -17.51 € (-5.84 %) | 18.18 € |
| **`randnleur`** / `momentum_based_zigzag` | 10m | 11 | 27.27 % | +14.25 € | **+7.64 €** | 1.47 | 3.92 | 67.48 h | -28.60 € (-8.50 %) | 0.84 € |
| **`SAP`** / `momentum_based_zigzag` | 30m | 8 | 37.50 % | -22.46 € | **-27.24 €** | 0.42 | 0.70 | 98.57 h | -27.34 € (-9.11 %) | 2.29 € |
| **`ZEAL.CO`** / `cybernetic_hilbert` | 45m | **0** | n/a | 0.00 € | 0.00 € | n/a | n/a | n/a | 0.00 € | 56.73 € |
| **`GMAB`** / `3commas_bot` | 60m | **0** | n/a | 0.00 € | 0.00 € | n/a | n/a | n/a | 0.00 € | 8.78 € |
| **`dpwdeeur`** / `adaptive_volatility_trend` | 45m | **0** | n/a | 0.00 € | 0.00 € | n/a | n/a | n/a | 0.00 € | 6.88 € |
| **`teniteur`** / `3commas_bot` | 30m | **0** | n/a | 0.00 € | 0.00 € | n/a | n/a | n/a | 0.00 € | 6.83 € |
| **`akzanleur`** / `adaptive_volatility_trend` | 30m | **0** | n/a | 0.00 € | 0.00 € | n/a | n/a | n/a | 0.00 € | 5.65 € |

**Ventilation par `exit_reason` (37 clôtures)** :

| Motif de Sortie (`exit_reason`) | Trades | Actifs | Win / Loss (WR) | PnL Brut | PnL Net Simulé | Rétention Moy. | Plage PnL (%) |
| :--- | ---: | :--- | :--- | ---: | ---: | ---: | :--- |
| **`Strategy Exit Signal`** | 25 | `NVO` (8), `randnleur` (10), `SAP` (7) | 11 / 14 (44.00 %) | +14.88 € | -0.13 € | 75.36 h (3.14 j) | -4.56 % à +9.72 % |
| **`NetBracketExitRule: Net SL reached (0.5%)`** | 10 | `NVO` (10) | 0 / 10 (0.00 %) | -21.14 € | -27.12 € | 28.14 h (1.17 j) | -0.97 % à -0.53 % |
| **`NetBracketExitRule: Net TP reached (13.4%)`** | 1 | `randnleur` (1) | 1 / 0 (100.0 %) | +43.55 € | +42.91 € | 311.82 h (12.99 j) | +14.52 % |
| **`NetBracketExitRule: Net SL reached (4.8%)`** | 1 | `SAP` (1) | 0 / 1 (0.00 %) | -14.68 € | -15.27 € | 20.52 h (0.85 j) | -4.89 % |

Trois enseignements ressortent de ces ventilations :

1. **Asymétrie restaurée, mais portée par deux captures de tendance** : l'espérance brute progresse d'un facteur **8.4** (+0.204 % par trade contre +0.024 % en Phase 2), franchissant tout juste le seuil des frais aller-retour Bybit (0.20 %). Toutefois, un seul trade (`randnleur` le 21/10 sur `Net TP reached (13.4%)` à **+43.55 € / +14.52 %**) explique l'intégralité du résultat positif : hors ce TP, les 36 autres trades cumulent **-20.94 €** brut (**-42.52 €** net simulé).
2. **Bifurcation comportementale sur `NVO`** : les 8 sorties sur `Strategy Exit Signal` affichent **6G / 2P (75.0 % WR)** pour **+51.96 €** brut (**+47.11 €** net, dont +29.15 € le 04/11 et +12.09 € le 30/11). À l'opposé, **10 trades sur 18 (55.6 %)** ont été stoppés par `Net SL reached (0.5%)` pour **-21.14 €** brut (**-27.12 €** net), avec un dépassement systématique du seuil nominal (`-0.53 %` à `-0.97 %`, moyenne `-0.70 %`) dû aux gaps d'ouverture et à l'intervalle d'évaluation (`signal_executor.py:1309-1320`).
3. **Sous-performance persistante de `SAP` et fragilité de `randnleur` hors TP** : `SAP` enchaîne **-22.46 €** brut (PF 0.42), plombé par trois pertes de -2.98 % à -4.89 % (-8.93 €, -9.73 € et -14.68 € sur SL 4.8 %) ; sur `randnleur`, hors le TP du 21/10, les 10 autres trades perdent **-29.30 €** brut (2G / 8P).

---

### C. Cause Racine Vérifiée des Cinq Setups Silencieux (0 Trade en 129 Jours)

Malgré la hausse du plafond statique de `GMAB` à 400.00 € (R-2) et la correction du cache `_prev_close_cache` (R-5), les cinq setups qui totalisent **84.87 €/mois théoriques** (`ZEAL.CO`, `GMAB`, `dpwdeeur`, `teniteur`, `akzanleur`) n'ont exécuté **aucune transaction** sur l'ensemble des Phases 2 et 3 (129 jours).

L'audit du code source met en évidence un **défaut de contrat déterministe** entre `SignalExecutor` et les trois stratégies concernées :

- `SignalExecutor.evaluate_and_execute_strategies` (`signal_executor.py:869-875`) extrait exclusivement les colonnes **`long_entry`** et **`long_exit`** de `run_result.bars` via `last_closed_result.get('long_entry', False)`. Toute colonne absente retombe silencieusement à `False` (`NO_SIGNAL`), sans lever d'exception ni erreur de statut.
- Seule `momentum_based_zigzag` (`backtest_engine/strategies/momentum_based_zigzag.py:138-143`) écrit `long_entry` et `long_exit` dans `bars` avant de retourner `BacktestRunResult`. Les trois autres stratégies actives omettent toutes ce contrat :
  1. **`cybernetic_hilbert` (`ZEAL.CO`)** — `backtest_engine/strategies/cybernetic_hilbert.py:378-392, 603-612` : les signaux `entries_long` et `exits_long` restent dans des tableaux NumPy locaux et ne sont jamais recopiés dans `bars` (qui ne contient que `open, high, low, close, volume`). Ce défaut explique directement les évaluations `NO_SIGNAL` observées en marché ouvert dès le §3.D.
  2. **`3commas_bot` (`GMAB`, `teniteur`)** — `backtest_engine/strategies/commas_bot.py:188-193, 223-232` et `pine_scripts_convert_to_python/strategy/3Commas-Bot.py:377, 421, 943-985` : `run_3commas_bot_strategy` travaille sur une copie `out = df.copy()` (où le signal s'appelle `valid_long_entry`, et non `long_entry`) et retourne `BacktestRunResult(..., bars=bars)` avec le DataFrame OHLCV brut intact.
  3. **`adaptive_volatility_trend` (`dpwdeeur`, `akzanleur`)** — `backtest_engine/strategies/adaptive_volatility_trend.py:190-196, 229-238` et `pine_scripts_convert_to_python/strategy/Adaptive-Volatility-Trend-Strategy-V3-Capped-Bucket-by-WillyAlgoTrader.py:351, 514-515, 1074-1113` : `backtest_avt_strategy` travaille également sur `out = df.copy()` (sous le nom `avt_long_signal`, même omis lorsque `SignalExecutor` passe `compute_full_metrics=False` à `signal_executor.py:491`) et restitue un `bars` dépourvu de toute colonne de signal.

**Bloqueur secondaire de fenêtre d'historique identifié dans le code** :

- `ingestor.py:122` purge `live_candles_1m` à **7 jours calendaires** (soit 5 jours de bourse, ≈ **45 bougies de 60m** sur Xetra `09:00-17:30` pour `GMAB` et ≈ **60 bougies de 45m** pour `dpwdeeur`), tandis que `_compute_min_bars_needed` (`signal_executor.py:145-156`) impose un plancher de **50 bougies** et que `max_lookback_minutes` (`signal_executor.py:580-603`) est exprimé en minutes calendaires (`min_bars * tf_minutes`, soit `3 000 min = 50 h` pour `60m`) sans compenser les nuits ni les week-ends. De plus, `adaptive_volatility_trend` applique un warmup interne `max(effective_length * 2, 50) = 90` bougies pour `dpwdeeur` (`length=45`). Une fois le contrat `long_entry` réparé, les setups `60m` et `45m` resteraient donc exposés à un blocage `WAITING_DATA` ou à des signaux non amorcés si la rétention 1m et la fenêtre de lookback ne sont pas élargies.

---

### D. Plan d'Ajustement Phase 4 (Statut au 01/12/2026)

| Réf. | Correctif | Localisation | Justification | Statut |
| :--- | :--- | :--- | :--- | :--- |
| **R-7** | Exposer les colonnes canoniques `long_entry` / `long_exit` (et `short_entry` / `short_exit`) sur `BacktestRunResult.bars` pour `cybernetic_hilbert`, `3commas_bot` et `adaptive_volatility_trend`, et couvrir tout `StrategyRegistry` par un test de contrat | `cybernetic_hilbert.py`, `commas_bot.py`, `adaptive_volatility_trend.py`, `tests/` | Débloque les **5 setups silencieux** (84.87 €/mois théoriques) bloqués à 0 trade depuis 129 jours sur `NO_SIGNAL` | 📋 **Proposé (Critique)** |
| **R-8** | Étendre la rétention `live_candles_1m` (ex. 21 à 30 jours) et ajuster `max_lookback_minutes` aux heures d'ouverture / week-ends | `ingestor.py:122`, `signal_executor.py:580-603` | Prévient le blocage `WAITING_DATA` sur `GMAB` (60m, < 50 bougies sur 7 j) et le défaut de warmup sur `dpwdeeur` (90 bougies requises) | 📋 **Proposé (Haute)** |
| **R-9** | Auditer en re-validation WFA la sensibilité du SL `0.5 %` sur `NVO` (10/18 sorties à perte moyenne `-0.70 %`) et la pertinence du maintien de `SAP` (PF 0.42) | Étude WFA (en coordination avec **R-6**) | Respecte la règle d'ingénierie quantique (§2.A : aucune retouche manuelle) tout en ciblant la principale source d'érosion constatée | 📋 **À arbitrer** |

---

## 5. Pistes d'Amélioration & Automatisation Future (Feuille de Route)

### A. Garde-Fou Dynamique de Prix (`Max Entry Price` Automatique)
**✅ Intégré — 2026-07-27**

- **Problématique** : Actuellement, le paramètre `max_entry_price` est un nombre fixe en BDD (ex: 50.00 €, 100.00 €, 200.00 €, 300.00 €) servant de filtre anti-anomalie de cours (*bad data spike*). En cas de bull-run prolongé sur plusieurs mois, un ajustement manuel peut être nécessaire si le cours réel dépasse ce plafond.
- **Solution implémentée** :
  - Cap dynamique = `close_veille × (1 + buffer_pct)` avec buffer par défaut `+30 %` (`max_entry_price_buffer_pct`).
  - Repli automatique sur la limite statique BDD si la clôture de veille est incalculable.
  - Module : `backtest_engine/live/paper_trading/execution_guards.py:resolve_max_entry_price()`.
  - Surcharge via `indicator_params.max_entry_price_buffer_pct` (API Pydantic).

### B. Contrôles d'Exécution Génériques au Niveau `SignalExecutor`
**✅ Intégré — 2026-07-27**

1. **Minimum Holding Period (MHP)** : Intégrer un garde-fou universel interdisant la clôture d'une position par signal inverse si moins de 3 bougies consécutives se sont écoulées depuis l'ouverture (hors déclenchement du Stop-Loss dur).
   - **Implémenté** : `is_exit_blocked_by_mhp()` + `count_bars_since_entry()`. MHP=3 par défaut (`min_holding_bars`). Portée limitée aux signaux inverses (SL/TP/trailing prioritaires). `opened_at` ajouté à `paper_positions` (migration V3). Colonne `opened_at` renseignée à l'INSERT BUY (`CURRENT_TIMESTAMP`).
   - **Constat Phase 2 (19/09/2026)** : la portée réelle du garde-fou est plus étroite que prévu. Les sorties à une bougie observées en Phase 2 empruntent le chemin des règles broker (`TrailingStopExitRule`), qui n'est pas couvert par le MHP. Voir §3.C et la remédiation R-3 au §3.F.
2. **Filtre de Régime de Volatilité (ATR Gate)** : Bloquer les déclenchements de signaux lorsque le marché évolue dans un canal de volatilité extrêmement resserré (ATR < 25e percentile).
   - **Implémenté** : `is_entry_blocked_by_atr_gate()` — ATR Wilder, lookback 100 bougies, percentile P25 par défaut. Fail-open si < 20 bougies fermées. Surcharge via `indicator_params.atr_gate_*`.
