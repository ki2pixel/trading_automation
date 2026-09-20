# Suivi de Progression & Historique des Phases - Paper Trading

Ce document consigne l'historique des phases d'évaluation du moteur de Paper Trading, les métriques auditées, les diagnostics comportementaux et la feuille de route des ajustements de configuration.

---

## 📅 Chronologie des Phases

- **Phase 1 (30/06/2026 au 24/07/2026)** : Évaluation initiale multi-stratégies (87 trades clôturés, 9 actifs).
- **Phase 2 (À partir du 25/07/2026)** : Réajustement et basculement sur le portefeuille certifié des **53 setups d'Optuna** (8 actifs/stratégies champions, fermeture des positions Phase 1 pour remise à zéro du benchmark).
- **Phase 2, point d'étape (26/07/2026 au 19/09/2026)** : 45 trades clôturés, PnL brut **+3.28 €**, PnL net simulé Bybit **-23.72 €** ; 5 des 8 setups champions n'ont généré aucun trade et les positions se referment à la première bougie suivant l'entrée. Diagnostic complet en section 3.
- **Phase 3-A - Remédiation (20/09/2026)** : sorties à une bougie corrigées à la racine et traçabilité des sorties rétablie. **Point de bascule comportemental** : les configurations ont été alignées en cours de session, sans aucune position ouverte au moment du changement ; les correctifs de code (R-1, R-4, R-5) prennent effet au redéploiement du moteur. Toute statistique postérieure au 20/09/2026 relève d'un régime différent de celui analysé en section 3.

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
| **R-3** | Étendre le Minimum Holding Period aux règles de sortie broker | `signal_executor.py:1216-1300` | Reformulé puis abandonné : bloquer un trailing stop ou un stop de sécurité par un MHP reviendrait à retarder une sortie de protection. Le MHP reste limité aux signaux de stratégie, son périmètre réel est désormais documenté au §4.B | 📋 **Abandonné** |
| **R-4** | Persister `exit_reason` sur les transactions, porter la rétention des évaluations à 7 jours (variable `PAPER_EVAL_RETENTION_HOURS`) et exposer le motif dans l'API et le dashboard | Migration V4 (`db_setup.py`), `signal_executor.py`, `api.py`, `engine.py`, `static/index.html`, `static/js/modules/logs.js` | Sans traçabilité, aucun post-mortem n'était possible au-delà de 48 h | **✅ Appliqué** (historique antérieur non rétroactif) |
| **R-5** | Ne plus mémoriser la valeur `None` dans le cache du close de veille | `execution_guards.py:44-74` | Empêche le repli statique de figer le plafond d'entrée pour 24 h (exposition `GMAB`) | **✅ Appliqué** |
| **R-6** | Introduire un plancher d'espérance : ne router un signal que si l'amplitude attendue excède les frais aller-retour | Pre-trade checks `signal_executor.py` | Contredit la règle d'ingénierie quantique du §2.A : à traiter comme un chantier de re-validation, avec WFA sur les actifs de référence | 📋 **Proposé** |

Effets attendus, à contrôler lors du prochain point d'étape : effondrement de la tranche des trades de moins de 15 minutes, durées de rétention supérieures ou égales à 3 bougies en dehors des déclenchements de Stop-Loss et de Take-Profit, et apparition de motifs de sortie renseignés sur les nouvelles transactions.

---

## 4. Pistes d'Amélioration & Automatisation Future (Feuille de Route)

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
