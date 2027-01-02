# Suivi de Progression

*Note: Les entrées antérieures sont archivées dans [progress_archive_202608.md](file:///home/kidpixel/trading_automation_v2/memory-bank/archives/progress_archive_202608.md)*

## Tâches Terminées

- [x] [2027-01-02 12:07:00] - **Remédiation P1 frontend Paper Trading (13 constats + FE-17/FE-18)** : CSRF/rotation session avec grâce Redis, logout CSRF JSON, Cache-Control `no-store`, `Retry-After` 429, SSE `boot_id`/keep-alive, polling backoff `setTimeout` + `Retry-After` sans cascade, panic/resume durcis (timeout 90 s, anti-rejeu, refresh critique), graphique Lightweight Charts v4.1.3, login/messages d'erreur et doubles toasts. Tests : `tests/test_frontend_p1_remediation.py` (15), `tests/test_frontend_p1_js.py` (8 Node), `tests/test_frontend_remediation.py` (18 Playwright, fixture réversible pool/Redis async + assertions `pageerror`/5xx). Suite isolée complète : `1112 passed, 1 skipped` ; couverture ciblée `api.py` 71%, `run_paper_trader.py` 79% (`pytest --cov`).

- [x] [2027-01-02 12:35:33] - **Révision audit frontend Paper Trading** : intégration de la contre-analyse directement dans `docs/audit/audit_paper_trading_frontend_2026-01-02.md` (`FE-03` réfuté faux positif `asyncpg` ; 27 constats actifs : 1 Critique `DOC-01`, 5 Haute, 19 Moyenne, 2 Basse ; 7 constats rétrogradés `FE-02`/`FE-06`/`COV-01`–`COV-04`/`DOC-02` ; corrections de preuves et plan P0–P3 réordonné), suppression de `docs/audit/audit_paper_trading_frontend_2026-01-02_contre_analyse.md`. Vérifications : bundle Lightweight Charts v4.1.3, codecs `asyncpg 0.32.0`, sondes Starlette/Node ; aucun code applicatif modifié, pas de suite pytest relancée.
- [x] [2027-01-02 12:39:43] - **Remédiation P0 audit frontend Paper Trading (DOC-01)** : runbook `docs/live_and_paper_trading/kill_switch.md` corrigé — `SUSPEND`/`RESUME` Pub/Sub documentés comme notifications internes de synchronisation en lecture seule (aucune persistance d'état), procédures opérateur réelles documentées (`POST /api/control/panic`, `POST /api/control/resume`, `PUBLISH ... KILL`), prérequis auth/CSRF/`Content-Type`, schéma JSON exact de `<namespace>:kill_switch:state` pour écriture manuelle Redis CLI. Aucun code applicatif modifié.

- [x] [2027-01-02 01:06:24] - **Remédiation P2 audit Paper Trading (6 constats AUD-11/14/15/27/28/34)** : `execution_guards.py` (cache `RLock`, Decimal exact, fuseaux UTC), `db_setup.py` (schéma v7 transactionnel, typage TIMESTAMPTZ conditionnel, normalisation minuscule avec blocage sur collision, index uniques fonctionnels, seed `executemany`), `marketflow_warmup.py` (OHLC validé, `ON CONFLICT DO NOTHING`, rollback), `signal_executor.py`/`run_paper_trader.py` (flush `finally`, buffer borné, arrêt borné des tâches), `api.py` (login strict, jetons sans `jti` rejetés, révocation Redis fail-closed, rotation atomique `SET NX EX`, bornes/finitude des paramètres, fusion verrouillée `indicator_params`, filtre casse, heartbeat 90/180 s, plafond SSE). Nouveau `tests/test_p2_remediation.py` (34 tests). Vérification : `env DATABASE_URL="" REDIS_URL="" REDIS_URL_2="" SQLITE_ENCRYPTION_KEY="" .venv/bin/python -m pytest tests --ignore=tests/test_db_setup.py --ignore=tests/test_frontend_remediation.py -q` → `1065 passed, 1 skipped` ; `test_db_setup.py` collecté (`4 skipped`, pas de PostgreSQL de test).
- [x] [2026-12-31 14:31:00] - **Horaires Trading 212, DST, fériés et alignement MarketFlow vérifiés/corrigés** :
  - Vérification API T212 Demo (`/equity/metadata/exchanges` & `/equity/metadata/instruments`, 17 324 instruments) : 21/21 actions EUR non éligibles 24/5 (`extendedHours: false`) ; `ZEAL.CO` (`ws=54`) -> `XETRA` `09:00–17:30`, `teniteur` (`ws=172`) -> `GETTEX` `07:30–23:00` ; `holidays`/`early_closes` `2026-12-14 → 2027-01-22` intégrés dans `configs/market_hours.json`.
  - Correctifs code : `lookup_market_hours_config` + `is_market_open` (casse, DST `ZoneInfo`, `[open, close)`, fériés/clôtures anticipées) et synchro auto quotidienne cachée `/equity/metadata/exchanges` (`utils.py`, `client.py`, `engine.py`, `api.py`), `filter_market_hours` DST dans `backtest_engine/data.py`, délégation DRY dans `signal_executor.py`.
  - Alignement mappings : `rifreur` (`RUIp_EQ` / `EURONEXT:RUI`) et `EVD.DE` (`EVDd_EQ` / `FWB:EVD`) dans `map_tickers.py`, `t212_assets_mapping.{json,csv}`, `evaluation_api_trading212.md`, `test_multi_tickers.py`.
  - Clé RapidAPI régénérée (console Nokia PublicHub) et `TICKER_MAPPING` aligné en direct sur bougies 1m (`NVO -> XETR:NOV`, `GMAB -> XETR:GE9`, `NVS -> XETR:NOT`, `teniteur -> GETTEX:TW10`, `rifreur -> EURONEXT:RUI`).
  - Tests : `tests/test_market_hours.py` enrichi (dont 18 cas de synchro/cache) + `test_calendar_lookback_gettex_teniteur` (`177 passed, 1 warning in 16.07s`, couverture `utils.py` 86 %). Modifications non commitées.
- [x] [2027-01-01 23:57:00] - **Remédiation P0 audit Paper Trading (11 constats AUD-01/02/03/04/17/18/19/20/21/29/30)** : journal durable `paper_order_intents` (schéma v6), exécution broker-first réconciliée (`OrderExecutionService`), verrou par actif TTL 120s, fail-closed positions/devise, Price Collar exempté sur sorties réductrices, ExitRules intrabar, liquidation réelle panic, rate limiter/IP durcis ; nouveau `tests/test_p0_remediation.py` (23 tests). Vérification : `env DATABASE_URL="" REDIS_URL="" REDIS_URL_2="" SQLITE_ENCRYPTION_KEY="" .venv/bin/python -m pytest tests --ignore=tests/test_db_setup.py --ignore=tests/test_frontend_remediation.py -q` → `970 passed, 1 skipped`. Seuls les 3 tests Playwright échouent par absence de navigateur Chromium dans l'environnement.
- [x] [2026-12-30 23:30:00] - **Sélecteur de date de référence Performance Paper Trading** : `GET /api/portfolio/performance?since=YYYY-MM-DD` (validation ≥ 2026-07-26 et ≤ aujourd'hui, heure Europe/Paris), FIFO recalculé sur l'historique complet depuis la borne minimale avec filtrage des trades clôturés `exit_timestamp >= since`, champ `<input type="date">` persisté en `localStorage`. Suite de tests : `877 passed, 1 skipped`.
- [x] [2026-12-30 23:00:00] - **Cartes performance Paper Trading (Réalisé / Total / Performance) ajoutées** : endpoint `GET /api/portfolio/performance` (FIFO Decimal sur `paper_transactions` depuis `2026-07-26T00:00:00+02:00`, + `SUM(paper_positions.pnl)`, base figée 2 400 €), 3 cartes dashboard, tests `tests/test_portfolio_performance.py` (`44 passed` ciblé, `869 passed, 1 skipped` suite hors DB/frontend).

- [x] [2026-12-30 15:05:00] - **Purge DB prod Crypto/Bybit exécutée et vérifiée après déploiement du commit `3445bf4`** :
  - `scripts/purge_crypto_legacy_data.py --confirm --force` : 2 configs crypto, 2 `live_prices`, 86 389 `live_candles_1m`, 1 ligne `paper_portfolio_balance` bybit supprimées ; `schema_version=6`.
  - Vérification post-purge OK : aucune ligne crypto/Bybit, portefeuille `trading212` unique intact, 21 configs actions, tables conversion et `secured_balance` supprimées ; `git status` propre.


- [x] [2026-12-30 14:45:00] - **Retrait définitif Crypto/Bybit et bascule mono-Trading 212** :
  - Suppression du code/connecteur Bybit, des tests/scripts/pipeline de conversion, des baselines et docs crypto ; `run_ingestor`, `engine.py`, `signal_executor.py`, `api.py`, `db_setup.py`, `reporting.py` et dashboard alignés Trading 212 uniquement (frais 0 %).
  - Purge locale effectuée (161 Parquet, 84 dossiers optimizer crypto, `screening_report_crypto.md`) ; archives historiques déplacées sous `docs/audit/old/` ; `portfolio_deploiement_immediat.md` nettoyé.
  - Script `scripts/purge_crypto_legacy_data.py` créé (dry-run, `--confirm`, `--force`, blockers, `schema_version=6`) et couvert par `tests/test_purge_crypto_legacy_data.py` (10 tests).
  - Validation : `pytest tests --ignore=tests/test_db_setup.py` (853 passed, 1 skipped, 3 tests Playwright bloqués par l'absence de Chromium local) ; `py_compile` OK.
  - À faire en prod : déployer le code T212-only, exécuter la purge DB `--confirm`, supprimer les variables Render `BYBIT_*`/`BYBIT_CONVERSION_*` et nettoyer le `.env` local.


- [x] [2026-12-29 14:15:50] - **Résilience DB/API/frontend suite à la coupure TLS Render ↔ Aiven (commit `2c48b4d`)** :
  - Diagnostic complet de la coupure `12:04:16` → `12:08:45 UTC` (`SSL SYSCALL EOF` + `start_tls TimeoutError`, pas de redémarrage PostgreSQL, trou T212 `12:01` et `12:05–12:09`, backfill Bybit `limit=5` klines) et du vidage des tableaux frontend (`api.js` sans check `res.ok`, `logs.js` effaçant `tbody` avant validation).
  - Correctifs appliqués et poussés : `connection.py` (timeouts `asyncpg` + `connect_timeout`/`statement_timeout`/keepalives `psycopg2`), `utils.py` (`is_transient_db_error()` → HTTP `503`), `api.js` (`fetchJsonOk()`), `logs.js` (validation `Array.isArray(data)` + statuts `FAILED`/`BLOCKED_MHP`/`MARKET_CLOSED`), `tests/test_db_resilience.py`.
  - Validation : `64 passed` (100 % des lignes/branches modifiées couvertes) + checks syntaxe/comportement Node ESM.
- [x] [2026-12-24 10:30:24] - **Correctifs warmup T212, exemption PTC sur EXIT, logs JSON stdout & nettoyage Redis (commit `5a800c9`)** :
  - Diagnostic de l'arrêt des exécutions T212 depuis le `18/12` (18 `FAILED` `"T212 client is uninitialized"` par race condition `_warmup_clients()`/`429` au déploiement du `19/12` + 1 `REJECTED` PTC sur `EXIT` `teniteur` à `10,1 %` NAV).
  - Correctifs appliqués, poussés et vérifiés dans les logs Render (`09:29:17Z`, trades repris du `28/12` au `29/12`) : `engine.py`, `controls.py`, `run_paper_trader.py`, `tests/test_paper_trader_warmup_and_ptc.py` (`83 passed` + `46 passed` caplog).
  - Suppression de la clé Redis héritée `trading:suspended` (`EXISTS=0`, clé prod `paper_trader:production:kill_switch:state` vérifiée `active`).
- [x] [2026-12-19 21:31:09] - **Validation locale post-upgrade Ubuntu 22.04 → 24.04.5 LTS (`noble`), `.venv` Python 3.11.14 & correctifs `sqlcipher3`** :
  - Installation `sqlcipher` / `libsqlcipher-dev` (`4.5.6-1build2`), création de `.venv/` (`uv`, CPython `3.11.14`, 107 paquets) et installation de Playwright Chromium (`161.0.8219.4`).
  - Mise à jour de `requirements-base.txt` (`psutil>=7.0,<8`), `requirements-backtest.txt` (`pytest-asyncio>=1.0,<2`, `pytest-cov>=7.0,<8`, `httpx>=0.28,<1`), `AGENTS.md` et `.agents/rules/codingstandards.md` (règle `.venv/` + isolement des tests).
  - Correctifs ciblés : `backtest_engine/job_store.py` (`sqlcipher_db.Row` + `PRAGMA table_info(optimizer_jobs)`), `tests/test_job_store_security.py` (`patch.dict("sys.modules", ...)`), `tests/test_phase2_security.py` (`mock_request` sur `resume_endpoint`), et recréation chiffrée SQLCipher de `reports/local_optimizer/jobs.sqlite3` (ancien fichier vide non chiffré supprimé).
  - Validation : `855 passed, 1 skipped, 63 warnings` (`63.44s`), backtest CLI `run` GMAB OK, `./start_backtest_engine.sh` `start`/`status`/`stop` OK (`GET /`, `/docs`, `/api/jobs` → `200`, port `8765` libre, DB vérifiée chiffrée).

- [x] [2026-12-12 19:31:12] - **Lot P2 optimisation mémoire `live_paper_trading` (`perf/paper-trader-memory-p0`, en attente de validation avant commit/push)** :
  - Fenêtrage SQL par actif (`_build_candle_fetch_query` via `unnest` multi-fenêtres ou `ANY` uniforme), construction directe NumPy `float64` UTC (`_candles_to_1m_dataframe`), normalisation `'h'` sans `FutureWarning` (`_normalize_resample_rule`), suppression de `iloc[-2]` mort, `trim_process_heap()` (`malloc_trim(0)` dans `backtest_engine/live/utils.py`) et `ENV MALLOC_MMAP_THRESHOLD_=131072` (`Dockerfile`).
- [x] [2026-12-12 19:20:55] - **Lot P1 optimisation mémoire `live_paper_trading` (`perf/paper-trader-memory-p0`, en attente de validation avant commit/push)** :
  - `requirements-live.txt` allégé (retrait `vectorbt` et `plotly`), `StrategyRegistry` & `backtest_engine/strategies/__init__.py` paresseux thread-safe, chargement paresseux PEP 562 des `IndicatorFactory` (`backtest_engine/indicators/_vbt_lazy.py` + 7 indicateurs), bascule des 7 adaptateurs Pine vers `apply_*` / `momentum_based_zigzag_apply`, et purge sélective `clear_loaded_feature_caches()` + `gc.collect()` conditionnel dans `SignalExecutor`.
  - Tests : `tests/test_memory_p1_optimization.py` (`20 passed`, isolation zéro `vectorbt`/`plotly`, parité numérique des 7 adaptateurs).
- [x] [2026-12-12 19:10:09] - **Lot P0 optimisation mémoire `live_paper_trading` (`perf/paper-trader-memory-p0`, en attente de validation utilisateur avant commit/push)** :
  - `_strategy_result_cache` réduit à `(last_closed_time, (long_entry, long_exit))` avec clé `(strategy, asset.lower(), timeframe, params_sig)`, remplacement sur place, éviction FIFO à `128`, suppression immédiate de `run_result`, partage `_df_1m_cache`, exécution séquentielle par défaut (`PAPER_TRADER_EVAL_WORKERS=1`) et `MALLOC_ARENA_MAX=2` (`Dockerfile` + `.env.template`).
  - Tests : `tests/test_memory_p0_optimization.py` + suite ciblée (`124 passed`, 100 % couverture lignes/branches P0).
- [x] [2026-12-12 18:36:00] - **Diagnostic SRE 503 UptimeRobot & durcissement health/keep-alive (`fix/health-keepalive-hardening`)** :
  - Cause racine confirmée : recyclages de conteneurs Render Free (`SIGTERM`, `11/12 17:19Z` et `12/12 01:16Z`) suivis d'échecs de réveil sur sondes `HEAD` (`X-Render-Routing: hibernate-wake-error`) ; reprise sur `GET /keep-alive`. 4 OOMKills `512Mi` distincts relevés sur `live_paper_trading` en séance actions (`08–11/12`).
  - Correctifs : `build_safe_error_response` / `handle_http_or_internal_exception` dans `backtest_engine/live/utils.py`, `Cache-Control: no-store` et `@app.api_route(GET, HEAD)` sur `/health` et `/keep-alive`, Redis timeout 2 s non-bloquant + `proxy_headers=True` sur `run_ingestor.py`, routes `async def` sur `run_paper_trader.py`, runbook `docs/live_and_paper_trading/render_monitoring_runbook.md` et tests `tests/test_keep_alive.py` (`111 passed`).

- [x] [2026-12-01 20:53:50] - **Correctifs Phase 4 R-7 / R-8 / R-9** :
  - **R-7 (16/16)** : `_signal_contract.attach_canonical_signals()` normalise les 4 colonnes booléennes sur `BacktestRunResult.bars` en modes lean et full. Corrigées : `cybernetic_hilbert`, `3commas_bot`, `adaptive_volatility_trend`, `hmm_regime_filter`, `lorentzian_classification`, `smart_trader_geometric`, `bjorgum_double_tap`, `hma_crossover`, `pmax_explorer`, `range_filter`, `noise_boundary_intraday`. Tests : `tests/test_strategy_bars_contract.py` (46 cas, 16 stratégies × 2 modes, dtype/index/NaN/non-mutation + cas d'erreur).
  - **Alias AVT** : traduction `use_rsi`→`use_rsi_filter`, `rsi_OB`→`rsi_overbought`, `rsi_OS`→`rsi_oversold`, `use_vol`→`use_volume_filter` (clé canonique prioritaire) ; `SEED_CONFIGS` dpwdeeur/akzanleur migrés (76/40/False et 80/34/True).
  - **R-8** : rétention `live_candles_1m` 30 j via `resolve_candles_retention_days()` (fail-fast sur valeur invalide) dans les deux ingesteurs ; `_compute_calendar_lookback_minutes()` (sessions Xetra/GETTEX, week-ends, fallback 480 min, crypto 24/7) ; warmup AVT `max(length*2, 50) + 2` (92 barres dpwdeeur, 52 akzanleur, 62 Conservative).
  - **R-9** : `scripts/wfa_audit_phase4.py` en lecture seule (sweep SL NVO/NVS/AMS.MC, audit SAP, impact plancher de frais 0,20 %) ; rapport JSON/Markdown sous `reports/phase4_wfa_audit/`.
  - **Validation** : 380 tests ciblés verts (0 régression) ; suite complète 753 passed / 1 skipped ; les 5 échecs et 2 erreurs restants sont pré-existants (REDIS_URL du `.env` local sans Redis ; tests API externes `ressources/trading212`).

- [x] [2026-12-01 20:15:00] - **Point de Progression Phase 3-B du Paper Trading Live (21/09/2026 au 01/12/2026)** :
  - **Bilan quantitatif** (export UI 75 transactions, appariement FIFO via `reporting.py` sur base nominale `300.00 €` / BUY) : 37 trades clôturés (+ 1 lot ouvert `NVO` du 01/12 15:16), Win Rate **32.43 %** (12G/25P), PnL brut **+22.61 €** (T212, turnover `22 222.61 €`), PnL net simulé Bybit **+0.39 €** (`22.22 €` frais), Payoff **2.60**, Profit Factor **1.25**, Espérance **+0.61 €/trade (+0.204 %)**, rétention moyenne **67.51 h (2.81 j)**, Max Drawdown **-38.57 €** (-1.59 % sur base `2 400 €`). Cumul depuis le 25/07 (82 trades) : **+25.89 €** brut / **-23.33 €** net simulé Bybit.
  - **Contrôle des effets Phase 3-A** : tranche `≤ 15 min` tombée à **0/37** (vs 18/45 en Phase 2), MHP `≥ 3` bougies respecté sur 100 % des `Strategy Exit Signal`, et `exit_reason` renseigné sur 37/37 `SELL` (`Strategy Exit Signal` 25, `Net SL 0.5%` `NVO` 10, `Net TP 13.4%` `randnleur` 1, `Net SL 4.8%` `SAP` 1).
  - **Audit structurel des 5 setups silencieux** : défaut de contrat vérifié — `SignalExecutor` lit `result.bars['long_entry']` / `'long_exit'` (`signal_executor.py:874-875`), absents de `BacktestRunResult.bars` dans `cybernetic_hilbert.py`, `commas_bot.py` et `adaptive_volatility_trend.py`. Bloqueur secondaire identifié : purge `live_candles_1m` à 7 j (`ingestor.py:122`) vs `_compute_min_bars_needed` ≥ 50 et warmup AVT = 90. Remédiations **R-7**, **R-8** et **R-9** consignées.
  - **Documentation** : `docs/live_and_paper_trading/paper_trading_progression.md` §4 créé, Chronologie mise à jour, Feuille de Route renumérotée en §5 (et renvoi §3.F ajusté vers `§5.B`).

- [x] [2026-09-20 22:00:00] - **Phase 3-A : Remédiation des sorties à une bougie et de la traçabilité (R-1, R-2, R-4, R-5)** :
  - **R-2 (appliqué en base, effet immédiat)** : trailing stops non certifiés désactivés sur `NVO`, `randnleur` et `SAP` (`enable_trailing_stop: true` → `false`), plafond statique de `GMAB` porté de 300.00 € à 400.00 €. Nouveau module pur `config_alignment.py` (planification idempotente) et CLI `scripts/align_paper_configs.py` (simulation par défaut, `--apply` pour committer, avertissement si position ouverte).
  - **R-1 (code)** : contrat `reset()` ajouté sur `ExitRule` et `ExitOrchestrator` (`broker.py`), surchargé par `TrailingStopExitRule` (pic), `SafetyStopExitRule` (compteur de bougies), `LadderExitRule` et `SequentialLadderExitRule`. `SignalExecutor._maybe_reset_exit_rules()` détecte le changement de position via `paper_positions.id` ; la clé de cache des simulateurs intègre désormais le timeframe.
  - **R-5 (code)** : `compute_previous_day_close()` ne mémorise plus la valeur `None`, ce qui interdit le figeage du repli statique du plafond d'entrée pour la journée ; cache isolé entre tests (fixture autouse) et 3 branches défensives désormais couvertes.
  - **R-4 (code + migration)** : migration V4 appliquée en production (colonne `exit_reason VARCHAR(255)` sur `paper_transactions`, ligne `schema_version` 4). Le SELL persiste le motif, `GET /transactions` l'expose, le dashboard affiche la colonne « Exit Reason ». Rétention des évaluations portée de 48 h à 168 h via `PAPER_EVAL_RETENTION_HOURS` (fail-fast si valeur invalide) et purge factorisée (`purge_old_evaluations`).
  - **R-3 abandonné** sur argument technique (bloquer une sortie de protection par un MHP retarderait un stop) ; **R-6** laissé en chantier de recherche (contredit la règle d'ingénierie quantique §2.A).
  - **Tests** : 122/122 verts sur les suites impactées, dont 3 tests de non-régression du trailing (fuite reproduite puis corrigée), 2 tests du contrat de réinitialisation, 2 tests de rétention, 1 test de migration V4 rejouée sur schéma réel, 1 test d'exposition API du motif de sortie. `node --check` vert sur `logs.js`.
  - **Documentation** : `docs/live_and_paper_trading/paper_trading_progression.md` §3.F (statut des remédiations, point de bascule du 20/09/2026) et §4.B (périmètre réel du MHP).

- [x] [2026-09-20 20:30:00] - **Point de Progression Phase 2 du Paper Trading Live (26/07/2026 au 19/09/2026)** :
  - **Bilan quantitatif** (source `paper_transactions` en lecture seule, appariement FIFO par couple `(asset, strategy_name)`) : 90 transactions, 45 trades clôturés, Win Rate 57.78 %, PnL brut +3.28 € sur 27 003.28 € de turnover, PnL net simulé Bybit -23.72 € (frais 27.00 €), Payoff 0.84, Profit Factor 1.15, espérance +0.07 €/trade, rétention moyenne 3.12 h (18 trades ≤ 15 min), Max Drawdown -27.87 € sur base 2 400 €.
  - **Cause racine n°1 (sorties systématiques à une bougie)** : `enable_trailing_stop: true` dans les configurations vivantes (`NVO`, `randnleur`, `SAP`) alors que `trail_profit_pct` / `trail_loss_pct` sont absents du JSONB → défauts 0.5 %/0.5 % (`signal_executor.py:1239-1245`). Le plus-haut historique de `TrailingStopExitRule` n'est réinitialisé que sur position à plat (`broker.py:304-305`), or l'exécuteur n'évalue les règles qu'avec une position ouverte (`signal_executor.py:1294-1295`) : le pic survit à la clôture et la position suivante sort à sa première évaluation. Comportement reproduit en environnement isolé.
  - **Cause racine n°2 (5 setups champions silencieux sur 8)** : configurations `is_active = true`, `last_error = NULL`, hyperparamètres conformes, tickers mappés et calendriers présents ; l'attribution est impossible car `paper_evaluations` est purgée à 48 h (`engine.py:154, 232`). Expositions relevées : `GMAB` cote 305.70 € pour un plafond statique de 300.00 €, et `_prev_close_cache` (`execution_guards.py:44-70`) mémorise la valeur `None`, figeant le repli statique pour la journée entière.
  - **Livrables** : `backtest_engine/live/paper_trading/reporting.py` (logique pure en `Decimal`, 100 % de couverture branche), `scripts/paper_trading_report.py` (CLI d'extraction en lecture seule), `tests/test_paper_trading_reporting.py` (15 tests), mise à jour de `docs/live_and_paper_trading/paper_trading_progression.md` (nouvelle section 3 et remédiations R-1 à R-6).
  - **Tests** : 15/15 verts sur la nouvelle suite ; 2 échecs pré-existants et sans lien dans `tests/test_execution_guards.py` (dépendance à l'ordre d'exécution provoquée par le cache `_prev_close_cache`).

- [x] [2026-08-27 13:15:00] - **Fix VectorBT / Plotly 7 Incompatibilité `scattermapbox` (`momentum_based_zigzag`)** :
  - **`requirements-live.txt`** : Pinning `plotly>=6.0,<7` pour aligner les dépendances de production sur `requirements-backtest.txt` et empêcher pip d'installer Plotly 7.0+ sur Render.
  - **`backtest_engine/compatibility.py` & `__init__.py`** : Patch automatique runtime interceptant `pkgutil.get_data` pour transformer les traces obsolètes Mapbox (`scattermapbox` etc.) en Maplibre (`scattermap`) dans les thèmes vectorbt.
  - **`tests/test_vectorbt_plotly_compat.py`** : Tests unitaires de non-régression validant le chargement des templates vectorbt et l'exécution sans erreur de `momentum_based_zigzag`.
  - **Tests** : 28/28 tests verts.

- [x] [2026-08-26 20:00:00] - **Fix Bug 422 `cursor_id`, TypeError `txData` & Faux Positif Métriques (Frontend Chart)** :
  - **`chart.js`** : Réalignement des arguments `getTransactions(5000, 0, null, null, normalizedTicker)`. Migration de `cachedTransactions` vers `const cachedTransactionsByAsset = new Map()` étanche par ticker normalisé. Encapsulation `try/catch` de la récupération des transactions avec validation `Array.isArray()` et fallback `[]` prévenant `TypeError: txData is not iterable`. Suivi d'état `loadStage` pour éliminer le faux positif `Failed to load financial metrics`.
  - **`api.js`** : Validation stricte `Number.isInteger(Number(cursorId))` empêchant toute transmission d'une valeur non numérique comme `cursor_id` vers FastAPI. Normalisation `asset.toLowerCase()`.
  - **`tests/test_transactions_api.py`** : Création de la suite de tests unitaires et d'intégration validant le comportement nominal (200), les cas limites, les rejets de validation (422) et la non-régression de la pagination logs.
  - **Tests** : 28/28 tests verts (100% de succès sur `test_transactions_api.py`, `test_paper_trading_engine.py`, `test_paper_trading_auth.py`, `test_api_caching.py`). Syntax checks `node --check` validés.

- [x] [2026-08-03 16:40:00] - **Fix T212 SELL 400 "must have opened position at least 1.00" (NVO/NOVCd_EQ)** : Cause racine identifiée — l'API T212 interprète une quantité négative comme la quantité **totale** de position à vendre et exige une position restante ≥ 1.00. Le code vendait `real_qty - micro_qty` (micro ≈ 0.0001), laissant une position résiduelle < 1.00 → rejet 400.
  - **`signal_executor.py`** : `max_sellable = real_qty - max(1.00, micro_qty)` au lieu de `real_qty - micro_qty`.
  - **`trading212/client.py`** : Cap SELL `max_sellable = initial_qty - 1.00`, skip silencieux si `initial_qty < 1.00` (au lieu de vendre la position entière).
  - **Tests mis à jour** : `test_signal_executor.py` (`-9.0001` au lieu de `-10.0`), `test_robustness.py` (skip au lieu de `-0.1`).
  - **Fix du test flaky `test_stale_redis_price_resolution`** : le spy `executemany` copie maintenant `list(args)` au moment de la capture (le buffer `_eval_buffer` était vidé par `_flush_evaluations()` avant l'assertion).
  - **Tests** : 27/27 verts sur `test_robustness.py` + `test_signal_executor.py`. Fichiers modifiés : `signal_executor.py`, `trading212/client.py`, `tests/test_robustness.py`, `tests/test_signal_executor.py`.

- [x] [2026-07-28 09:59:00] - **Optimisation du Cycle d'Évaluation PaperTrader (88.6s → <60s)** : Optimisation complète en 6 phases de `evaluate_and_execute_strategies()` :
  - **Phase 1 — SQL Index & Timestamp Range Scan** : Index descendant `idx_live_candles_1m_ticker_ts_desc` sur `live_candles_1m(ticker, timestamp_minute DESC)` (`db_setup.py`). Requête SQL modifiée pour un filtre direct indexé `WHERE timestamp_minute >= NOW() - make_interval(mins => %s)`.
  - **Phase 2 — Cache de Resampling `(ticker, timeframe)`** : Cache per-cycle `_resampling_cache` évitant la régénération répétée des DataFrames Pandas et du resampling 45m/30m/60m pour les configurations partageant la même paire/timeframe.
  - **Phase 3 — Batch Updates Statuts** : Accumulation des transitions d'état dans `_status_updates` et flush en un seul `executemany()` + `conn.commit()`.
  - **Phase 4 — Évaluation Parallèle des Stratégies** : Exécution concurrente des calculs d'indicateurs via `ThreadPoolExecutor(max_workers=2)` (limite 0.5 CPU Render). Boucle d'exécution d'ordres séquentielle inchangée pour la sécurité financière.
  - **Phase 5 — Micro-optimisations** : Remplacement des ré-évaluations `is_market_open()` par le dictionnaire `market_open_status`.
  - **Phase 6 — Instrumentation Log** : Logger `[EvalCycle]` mesurant les durées par étape.
  - **Fichiers** : `signal_executor.py`, `db_setup.py`, `tests/test_paper_trading_engine.py`, `tests/test_signal_executor.py`. **Tests** : 40/41 verts (1 échec pré-existant `test_stale_redis_price_resolution`).

- [x] [2026-07-27 18:44:00] - **Fix Warmup Progress (SQL Goulot + Métriques + Frontend)** — 3 fixes pour le statut WAITING_DATA :
  - **Fix 1 — SQL Dynamique** : Extraction `_parse_timeframe_minutes(tf_str)` et `_compute_min_bars_needed(indicator_params)` comme `@staticmethod` dans `SignalExecutor`. Clause SQL `rn <= max(2000, min_bars * tf_minutes)` calculée avant le batch fetch → débloque `cybernetic_hilbert` ZEAL.CO 45m (49→50 bougies).
  - **Fix 2 — Métriques Warmup** : Colonne `warmup_progress JSONB DEFAULT NULL` ajoutée à `paper_strategy_configs`. Persistance `{current_bars, required_bars, progress_pct, timeframe_minutes}` dans les 2 chemins WAITING_DATA. Nettoyage à NULL sur transition `active`/`error`. Exposition dans `GET /api/configs`.
  - **Fix 3 — Frontend** : Badge "Waiting" remplacé par barre de progression `warmup-progress` (fill CSS gradient + fraction `49/50 (98.0%)`). Fallback badge si métriques absentes.
  - **Fichiers** : `signal_executor.py`, `db_setup.py`, `api.py`, `configs.js`, `style.css`. **Tests** : 10/11 `test_signal_executor.py`, 13/14 `test_paper_trading_engine.py` (2 échecs pré-existants, zéro régression).

- [x] [2026-07-27 12:00:00] - **Refactorisation de la boucle principale Paper Trader** : Élimination du dépassement de cycle 122.2s → cible < 60s.
  - **Phase 1 (Critique)** : A-01 parallélisation `ThreadPoolExecutor` T212+Bybit, A-02 accumulateur `_eval_buffer` + `executemany` batch.
  - **Phase 2 (Haute)** : A-03/A-04 cache `_strategy_result_cache` par `(asset, tf, bar_ts)`, A-08 cache intraday `compute_previous_day_close`.
  - **Phase 3 (Structurelle)** : Découplage `start_loop_async` en deux boucles `asyncio.gather` (NAV 30s + évaluation 60s), A-05 réutilisation `BrokerSimulator` + `exit_rules` pré-instanciés, A-06 fetch bougies 10K→2K.
  - **Phase 4 (Micro)** : A-07 pré-calcul `market_open_status` par asset.
  - **Tests** : 26/27 passent. 1 échec préexistant (`test_bybit_secured_profit_routing`).

- [x] [2026-07-27 03:00:00] - **Garde-Fous d'Exécution SignalExecutor (Feuille de Route §3)**
  - Module `execution_guards.py` créé (fonctions pures, typage Decimal/float selon charte §2.2).
  - **Max Entry Price dynamique** : cap = close_veille × (1+buffer), buffer +30 % défaut, repli statique BDD.
  - **ATR Gate** : ATR Wilder P25, lookback 100 bougies, fail-open < 20 bougies fermées.
  - **MHP** : 3 bougies min pour signaux inverses uniquement (SL/TP/trailing prioritaires). Migration `opened_at` V3 sur `paper_positions` avec backfill best-effort.
  - **SQL** : cap `rn <= 5000` → `rn <= 10000` (compatibilité ATR lookback 100+).
  - **API Pydantic** : 7 nouvelles clés typées dans `IndicatorParamsModel` (`extra='allow'`).
  - **Tests** : 20/20 `test_execution_guards.py`, 11/11 `test_signal_executor.py`. Régression : 630/636 (6 échecs pré-existants).

- [x] [2026-07-27 09:18:00] - Résolution des blocages "Postgres price is stale" et "Waiting Data" pour ZEAL.CO et NVO en 45m (`cybernetic_hilbert` et `momentum_based_zigzag`) :
  - **Script de backfill (`scripts/backfill_candles.py`)** : Ingestion de 3 000 bougies 1m historiques via l'API MarketFlow (`live_candles_1m`).
  - **Gestion de marché fermé & tolérance `signal_executor.py`** : Prise en compte du calendrier boursier (`configs/market_hours.json`), statut `MARKET_CLOSED` hors-heures, correction du dead code sur les checks de position, et transmission de l'âge exact du prix en secondes dans `WAITING_DATA`.

- [x] [2026-07-27 01:35:00] - Élaboration du plan d'implémentation et validation finale de la remédiation globale Paper Trading (`docs/audit/paper-trading-frontend-2026-07-26.md` / `implementation_plan.md`) :
  **Phase 1 (Sécurité & Intégrité)** : F-01 (Pagination curseur composite `(timestamp, id)`), F-02 (Extraction IP cliente réelle `X-Forwarded-For` et `forwarded_allow_ips`).
  **Phase 2 (Robustesse UI & Transport)** : F-03 (Déduplication SSE `seq`), F-04 (Révocation de session `jti` + liste noire Redis), F-05 (Protection XSS `textContent` chart), F-06 (Validation Pydantic server-side `ConfigUpdate`), F-07 (Gestion centralisée HTTP 429 & UX login).
  **Phase 3 (Conformité & Cosmétique)** : F-08 (Harmonisation `lang="en"` & UI), F-09 (Logout HTTP 303), F-10 (Sélecteur actif dynamique), F-11 (Deduplication promesse CSRF), F-12 (CSP & `defer`), F-13 (Evaluations composite cursor), F-14 (Accessibilité ARIA), F-15 (Favicon & nettoyages).

- [x] [2026-07-27 01:14:19] - Audit frontend complet du Paper Trading (`backtest_engine/live/paper_trading/static/`, ~3 900 lignes + contrat API/middlewares) : vérification de l'audit frontend du 2026-07-17 (22/23 anomalies confirmées corrigées, A-08 partielle) ; 15 nouvelles anomalies consignées F-01 à F-15 (2 hautes : pagination curseur perdant des transactions aux timestamps identiques du panic close, rate limit par IP mutualisé derrière le LB Render ; 5 moyennes : doublons SSE, session 30 jours non révocable, innerHTML ticker, validation serveur ConfigUpdate absente, 429 non géré ; 8 basses). Statut : REQUEST CHANGES. Rapport : `docs/audit/paper-trading-frontend-2026-07-26.md`.

- [x] [2026-07-26 22:40:00] - Exécution et validation finale de la remédiation backend Paper Trading (`docs/audit/paper-trading-backend-2026-07-26.md` / `implementation_plan.md`) :
  **Phase 1 (Critiques/Hautes)** : PT-01 (`dry_run` dans `ConversionOrder` + Step 0 fail-closed `spot_router.py`), PT-02 ( normalisation `.lower()` tickers warm-up), PT-03 (masquage hostname credentials Redis URL), PT-04 (staging Redis post-commit PG ingestor Bybit).
  **Phase 2 (Hautes/Moyennes)** : PT-05 (`continue` post-rejet `qty <= 0`), PT-06 (isolation exceptions par broker dans `update_portfolio_nav`), PT-07 (`deposit()` câblé sur SELL Bybit profitable), PT-08 (prix de référence indépendant pour PTC price collar), PT-09 (curseur `seq` monotone flux SSE logs), PT-10 (batch SQL `ANY()` + alignement `secured_balance` Panic Close).
  **Phase 3 (Moyennes/Basses)** : PT-11 (idempotence T212 via `get_pending_orders()`), PT-12 (logging contextuel exceptions), PT-13 (`Decimal` calculs de sortie `BrokerSimulator`), PT-14 (keep-alive PG `asyncio.to_thread`), PT-15 (suppression branche morte `len(row) == 5`), PT-16 à PT-26 (mTLS CA strict, persistance reconciliation, locks throttle, index DDL, auto-reconnexion brokers).
  **Phase 4 (Validation & Tests)** : 92/92 tests unitaires et d'intégration validés, 0 régression.

- [x] [2026-07-25 19:25:00] - Analyse quantitative, financière et comportementale approfondie des transactions de Paper Trading (30/06/2026 au 24/07/2026) :
  **Journal de Trading** : Reconstitution FIFO de 178 transactions (87 trades complets clôturés, 4 positions ouvertes).
  **Métriques Globale** : Win Rate 36.78%, PnL Brut/Net T212 +71.52 € (+23.84%), PnL Net Bybit +21.91 € (Friction com. 49.61 €), Payoff Ratio 2.72, Profit Factor 1.58, Expectancy +0.82 €/trade (+0.35%), Max Drawdown -38.76 €.
  **Diagnostic Anomalies** : Identification du whipsawing sur timeframes ultra-courts 10m/15m (36.8% de trades < 2h causant des pertes d'érosion), stop-loss fixes à 0.5% trop serrés (`AMS.MC` 0% win rate), dépendance à un outlier SAP (+91.76 €).
  **Plan d'Ajustement** : Rehaussement timeframes 10m→30m/45m, Stop-Loss dynamiques ATR (2.0x ATR / min 2.5%), activation du Trailing Stop, filtrage de volatilité ATR et période minimale de rétention.
  **Rapport** : Rédaction du rapport complet dans `paper_trading_analysis_report.md`.

## Tâches en Cours
- Aucune tâche active.

## Tâches Futures

- [ ] Suivi post-déploiement commit `2c48b4d` : vérifier les logs Render d'init des pools (`timeout=10.0s`, `statement_timeout=30000ms`, `keepalives=30/10x3`), recharger en forcé le navigateur pour les JS, et surveiller la marge Aiven `max_connections=20` (`17/20` observées).
- [ ] Suivi production : vérifier sur le compte T212 demo que le SELL NVO (NOVCd_EQ) passe sans 400 après déploiement du fix 1.00 (position résiduelle ≥ 1.00).

### [2026-07-15 14:50:00] - Validation finale de la Phase 3 (Audit)
- **VV-01 à VV-05** entièrement résolus et vérifiés.
- Régression `Trading212Client` dans `test_paper_trading_engine.py` fixée via un patch `autouse` de classe.
- Régression `test_evaluate_and_execute_strategies_buy_order` fixée par index d'assertion et modification de requête mockée (`timeframe`).
- Régression `is_trading_suspended()` (Kill Switch persistant) fixée par l'ajout d'un fixture global `autouse=True` (`reset_kill_switch_global`) dans `test_signal_executor.py`.
- **Statut final** : La commande `pytest -q tests/` s'est exécutée avec un taux de réussite de **100% (603 passed, 1 skipped)** sans crash (0 segfault Numba). 
- Le Moteur de Paper Trading est prêt pour le déploiement. Un rapport de validation finale a été produit.

## Historique Archivé
- [progress_archive_202608.md](file:///home/kidpixel/trading_automation_v2/memory-bank/archives/progress_archive_202608.md)
- [progress_history.md](file:///home/kidpixel/trading_automation_v2/memory-bank/archives/progress_history.md)