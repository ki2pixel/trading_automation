# Contexte Actif

*Note: Les entrées antérieures sont archivées dans [activeContext_archive_202608.md](file:///home/kidpixel/trading_automation_v2/memory-bank/archives/activeContext_archive_202608.md)*

## Focus Actuel
- [2026-09-20 22:00:00] - **Phase 3-A livrée : sorties à une bougie corrigées et traçabilité rétablie** :
  - **Effet immédiat en base** : trailing stops désactivés sur `NVO`, `randnleur`, `SAP` ; plafond statique `GMAB` à 400.00 €. Aucune position ouverte au moment du changement.
  - **Correctifs de code en attente de déploiement** : `broker.py` (contrat `reset()`), `signal_executor.py` (`_maybe_reset_exit_rules`, clé de cache incluant le timeframe, `exit_reason` persisté), `execution_guards.py` (cache `None` supprimé), `engine.py` (rétention 168 h via `PAPER_EVAL_RETENTION_HOURS`), `api.py` + dashboard (exposition du motif de sortie).
  - **Migration V4 déjà appliquée en production** : `paper_transactions.exit_reason` et ligne `schema_version` 4 ; le redéploiement n'aura donc aucune étape de schéma à rattraper.
  - **Vérification à 48 h** : rejouer `python3 scripts/paper_trading_report.py` et vérifier l'effondrement de la tranche « ≤ 15 min », des durées ≥ 3 bougies hors SL/TP, et des `exit_reason` renseignés.
  - **Vigilance ouverte** : la même fuite d'état (`SafetyStopExitRule.bars_in_trade`) existait dans le moteur vectoriel ; les setups certifiés en mode « max bars » (`pivot_retest`, `msl_trend`) méritent une re-validation WFA.
- [2026-09-20 20:30:00] - **Point de Progression Phase 2 du Paper Trading Live (26/07/2026 au 19/09/2026)** :
  - **Verdict** : 45 trades clôturés, PnL brut +3.28 €, PnL net simulé Bybit -23.72 €, Payoff 0.84 (contre 2.72 en Phase 1), en dépit d'un Win Rate en hausse à 57.78 %. Le couple rendement/risque s'est inversé.
  - **Cause racine n°1 (sorties à une bougie, 18/45 trades ≤ 15 min)** : trailing stop armé en configuration vivante (`enable_trailing_stop: true`, paramètres par défaut 0.5 %/0.5 %), dont le plus-haut historique survit à la clôture de position. Chemin emprunté : `broker.py:296-330` appelé depuis `signal_executor.py:1223-1300` avec une position toujours ouverte.
  - **Cause racine n°2 (5 setups silencieux)** : non attribuable faute de rétention (`paper_evaluations` purgée à 48 h). Deux mécanismes candidats documentés : plafond d'entrée statique figé par le cache `_prev_close_cache` (`GMAB` à 101.9 % de son plafond) et filtre ATR Gate actif par défaut.
  - **Outillage de suivi créé** : `backtest_engine/live/paper_trading/reporting.py` (FIFO + KPIs en `Decimal`, 100 % couverture branche), `scripts/paper_trading_report.py` (rapport Markdown/JSON en lecture seule), `tests/test_paper_trading_reporting.py`.
  - **Documentation** : `docs/live_and_paper_trading/paper_trading_progression.md` §3 (bilan, diagnostics C et D, économie des frais E, remédiations R-1 à R-6).
- [2026-08-27 13:15:00] - **Fix VectorBT / Plotly 7 Incompatibilité `scattermapbox` (`momentum_based_zigzag`)** :
  - **Cause racine** : Sur Render, `requirements-live.txt` ne verrouillait pas `plotly`. Pip a résolu `plotly==7.0.0` (nouvelle release majeure) qui a supprimé les traces Mapbox (`scattermapbox`) au profit de Maplibre (`scattermap`). À l'import de `vectorbt` (déclenché par `momentum_based_zigzag`), `settings.register_templates()` chargeait `templates/dark.json` contenant `"scattermapbox"`, levant `Invalid property specified for object of type plotly.graph_objs.layout.template.Data: 'scattermapbox'`.
  - **Pinning Dépendances** : Verrouillage explicite `plotly>=6.0,<7` dans `requirements-live.txt` (aligné sur `requirements-backtest.txt`).
  - **Patch de Compatibilité Runtime** : Création de `backtest_engine/compatibility.py` (importé dans `backtest_engine/__init__.py`) interceptant `pkgutil.get_data` pour migrer dynamiquement les clés obsolètes Mapbox (`scattermapbox` -> `scattermap`, etc.) de vectorbt afin de garantir l'absence de crash même si Plotly 7 est présent.
  - **Tests** : 28/28 tests verts (`tests/test_vectorbt_plotly_compat.py`, `tests/test_transactions_api.py`, `tests/test_paper_trading_engine.py`, etc.).
- [2026-08-26 20:00:00] - **Fix Bug 422 `cursor_id`, TypeError `txData` & Faux Positif Métriques (Frontend Chart)** :
  - **Alignement d'Arité** : Correction de l'appel `getTransactions(5000, 0, null, null, normalizedTicker)` dans `chart.js` (l'actif était erronément passé en 4ᵉ position au lieu de la 5ᵉ, alimentant `cursor_id` avec un ticker alphabétique).
  - **Défense en Profondeur** : Assainissement de `cursorId` via `Number.isInteger(Number(cursorId))` dans `api.js` pour empêcher toute 422 FastAPI en amont.
  - **Cache Étanche par Actif** : Remplacement de `cachedTransactions` (scalaire global) par `const cachedTransactionsByAsset = new Map()`, invalidé proprement lors de `invalidateChartCache()`.
  - **Résilience & Isolation d'Erreurs** : Encapsulation `try/catch` de `getTransactions` avec validation `Array.isArray(rawTx)` et fallback `[]` pour éviter `TypeError: txData is not iterable` et garantir le rendu graphique même si les transactions échouent.
  - **Élimination du Faux Positif UI** : Suivi de l'étape (`loadStage`) dans `loadChart` pour dissocier les erreurs de bougies des erreurs de métriques financières.
  - **Tests & Validation** : 28/28 tests verts (`tests/test_transactions_api.py`, `tests/test_paper_trading_engine.py`, `tests/test_paper_trading_auth.py`, `tests/test_api_caching.py`).
- [2026-08-03 16:40:00] - **Fix T212 SELL 400 "must have opened position at least 1.00" (NVO/NOVCd_EQ)** : Cause racine — l'API T212 interprète une quantité négative comme la quantité **totale** de position à vendre et exige une position restante ≥ 1.00. Le code vendait `real_qty - micro_qty` (micro ≈ 0.0001), laissant une position résiduelle < 1.00 → 400. Correctif : `max_sellable = real_qty - max(1.00, micro_qty)` dans `signal_executor.py`, cap SELL `initial_qty - 1.00` avec skip si < 1.00 dans `trading212/client.py`. Tests mis à jour (`-9.0001` / skip), + fix du test flaky `test_stale_redis_price_resolution` (copie `list(args)` du spy `executemany`). 27/27 tests verts. Prochaine étape : suivi production SELL NVO sur compte demo.
- [2026-07-28 09:59:00] - **Optimisation du Cycle d'Évaluation PaperTrader (88.6s → <60s)** : Optimisation complète en 6 phases de `evaluate_and_execute_strategies()` :
  - **Phase 1 — SQL Index & Timestamp Range Scan** : Index descendant `idx_live_candles_1m_ticker_ts_desc` sur `live_candles_1m(ticker, timestamp_minute DESC)` dans `db_setup.py`. Remplacement de `ROW_NUMBER() OVER (PARTITION BY ticker ORDER BY timestamp_minute DESC)` par un filtrage direct indexé `WHERE timestamp_minute >= NOW() - interval` dans `signal_executor.py`.
  - **Phase 2 — Cache de Resampling (ticker, timeframe)** : Cache per-cycle `_resampling_cache` évitant la reconstruction de DataFrames et le ré-échantillonnage Pandas redondants pour les stratégies partageant actif + timeframe (ex: 3 configs sur 45m).
  - **Phase 3 — Batch Updates Statuts** : Remplacement des commits SQL individuels par un accumulateur `_status_updates` et un unique `executemany()` + `conn.commit()` en fin de cycle.
  - **Phase 4 — Évaluation Parallèle des Stratégies** : Exécution concurrente de `run_function()` via `ThreadPoolExecutor(max_workers=2)` (dimensionné pour le quota Render 0.5 CPU). Post-traitement et exécution des ordres conservés en séquentiel pour la sécurité des transactions.
  - **Phase 5 — Micro-optimisations** : Remplacement des appels redondants à `is_market_open()` par des recherches O(1) dans le dictionnaire pré-calculé `market_open_status`.
  - **Phase 6 — Instrumentation Monotonique** : Ajout du logger `[EvalCycle]` mesurant les phases `Prefetch`, `SQL candles`, `Redis prices`, `Preprocess`, `Strategy eval (parallel)`, `Trade exec+DB`.
  - **Fichiers** : `signal_executor.py`, `db_setup.py`, `test_paper_trading_engine.py`, `test_signal_executor.py`. **Tests** : 40/41 verts (1 échec pré-existant sur `test_stale_redis_price_resolution`).
- [2026-07-27 03:00:00] - **Garde-Fous d'Exécution SignalExecutor intégrés** : Max Entry Price dynamique, ATR Gate (P25 Wilder), MHP (3 bougies, signaux inverses uniquement). Module `execution_guards.py`, migration `opened_at` V3, SQL cap 10000, tests 20+11 verts, doc §3 mise à jour. Prochaine étape : validation comportement réel en Phase 2 (logs `paper_evaluations`).
- [2026-07-27 18:44:00] - **Fix Warmup Progress (SQL Goulot + Métriques + Frontend)** : Résolution du blocage structurel `rn <= 2000` qui étranglait le resampling 45m (49 bougies max au lieu de 50).
  - **Fix 1 — SQL Dynamique** : Extraction des helpers `_parse_timeframe_minutes()` et `_compute_min_bars_needed()` dans `SignalExecutor`. Calcul de `max_rn = max(2000, min_bars_needed * tf_minutes)` avant la requête batch pour adapter dynamiquement la fenêtre de lecture des bougies 1m.
  - **Fix 2 — Métriques Warmup** : Nouvelle colonne `warmup_progress JSONB` dans `paper_strategy_configs` avec migration `ADD COLUMN IF NOT EXISTS`. Persistance de `{current_bars, required_bars, progress_pct, timeframe_minutes}` dans les deux chemins WAITING_DATA. Nettoyage à NULL lors du passage à `active` ou `error`. Exposition via `GET /api/configs`.
  - **Fix 3 — Frontend** : Remplacement du badge statique "Waiting" par une barre de progression `████░░ 49/50 (98.0%)` avec fallback sur l'ancien badge. CSS `.warmup-progress`, `.warmup-bar`, `.warmup-fill`, `.warmup-text`.
  - **Fichiers** : `signal_executor.py`, `db_setup.py`, `api.py`, `configs.js`, `style.css`. Tests : 10/11 + 13/14 passent (2 échecs pré-existants, zéro régression).

## Prochaines Étapes
- Redéployer le moteur de Paper Trading pour activer R-1, R-4 et R-5 (la migration V4 est déjà en base).
- Contrôle à 48 h : rejouer `python3 scripts/paper_trading_report.py` (durées de rétention, motifs de sortie renseignés).
- Attribuer le silence des 5 setups champions sur une fenêtre de marché ouvert, désormais que la rétention des évaluations atteint 7 jours.
- Arbitrer R-6 (plancher d'espérance) et la re-validation WFA des setups à base de safety stop.

## Bloquants / Problèmes Actuels
- Correctifs R-1 / R-4 / R-5 non encore actifs en production tant que le redéploiement n'est pas effectué.
- Aucun bloquant sur la base : configurations alignées et migration V4 appliquée.

## Résolutions Récentes
- [2026-07-12 09:37:00] - Clôture des remédiations de l'audit Paper Trading (Phase 2 à Phase 4) :
  1. Validation de l'idempotence et des pre-trade controls de la Phase 2 (34/34 tests verts).
  2. Optimisation asynchrone non-bloquante FIFO/drawdown de l'API /performance/metrics avec cache-through Redis (Phase 3).
  3. Implémentation du reset de suspension /api/control/resume et compatibilité USDC crypto (Phase 3).
  4. Optimisations d'infrastructure (Phase 4) : insertions groupées SQL, cache de BrokerSimulator, DRY de source, résolutions d'imports circulaires et nettoyage debug.
  5. Rerun et correction des 61 tests unitaires et d'intégration du moteur Paper Trading et de sécurité du Job Store (`test_paper_trading_engine.py` et `test_job_store_security.py`) au vert à 100%.

## Historique Archivé
- [activeContext_archive_202608.md](file:///home/kidpixel/trading_automation_v2/memory-bank/archives/activeContext_archive_202608.md)
- [activeContext_history.md](file:///home/kidpixel/trading_automation_v2/memory-bank/archives/activeContext_history.md)
