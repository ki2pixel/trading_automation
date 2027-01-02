# Architecture du Moteur de Paper Trading et Ingestion Live

**TL;DR**: Le système d'exécution s'appuie sur une séparation stricte entre l'ingestion temps réel des prix (écrite dans Redis/PostgreSQL) et une double boucle asynchrone découplée dans le moteur de trading (NAV/nettoyage toutes les 30 s, évaluation des stratégies toutes les 60 s) ; cela permet de simuler avec précision et résilience un portefeuille Trading 212 unique.

Vous développez des stratégies quantitatives complexes en local. Vos backtests affichent des performances exceptionnelles sur l'historique de données. Vous décidez alors de sauter le pas vers le marché réel. Vous configurez un script simple qui boucle sur des requêtes HTTP pour acheter ou vendre en direct, et vous vous heurtez immédiatement à de multiples murs: latences d'API, coupures de réseau, ordres rejetés pour fractionnement non géré ou capital insuffisant; c'est le "baptême du feu" de la production.

Notre architecture de Paper Trading a été conçue pour éliminer ces frictions en agissant comme un véritable simulateur de vol financier avant tout déploiement de capital réel.

---

## Le simulateur de vol financier

Pour comprendre comment le système réagit sans risquer un seul centime, nous utilisons l'analogie d'un **simulateur de vol de pilotage**:

- Le cockpit et les commandes du pilote correspondent à l'interface de notre tableau de bord FastAPI/Web.
- Le moteur physique du simulateur (vent, gravité, aérodynamique) est représenté par notre base de données locale (PostgreSQL/Redis) et les vraies données de marché.
- Les pistes d'atterrissage et les connexions avec les marchés réels sont modélisées par le connecteur résilient Trading 212.

Le code exécuté dans le simulateur de vol est le même que celui qui volera en conditions réelles; seules les sorties d'ordres vers les brokers sont redirigées vers des comptes de démonstration (Demo/Paper) ou simulées localement.

---

## Le flux d'exécution mono-portefeuille Trading 212

Le système d'exécution gère un portefeuille unique alimenté par les flux de marché Trading 212:

```
                          +-----------------------------------+
                          |  Live Market Data Feed (T212)     |
                          +-----------------------------------+
                                            |
                                            v
                          +-----------------------------------+
                          |      run_ingestor.py (Web/Worker) |
                          +-----------------------------------+
                                     |             |
                         (Push)      v             v   (Upsert)
                        +-----------------+   +---------------------+
                        | Redis Cache     |   | PostgreSQL DB       |
                        | (Upstash Cloud) |   | (live_prices/       |
                        |                 |   |  live_candles_1m)   |
                        +-----------------+   +---------------------+
                                 |                       |
                       (Read)    +-----------+-----------+
                                             |
                                             v
                          +-----------------------------------+
                          |    run_paper_trader.py (Engine)   |
                          |  - Boucle rapide 30 s (NAV, etc.) |
                          |  - Boucle évaluation 60 s         |
                          |  - Runners de stratégies (sans    |
                          |    vectorbt en live)              |
                          +-----------------------------------+
                                             |
                                             v
                          +-----------------------------------+
                          |     paper_portfolio_balance       |
                          |     paper_positions               |
                          |     paper_transactions            |
                          +-----------------------------------+
```

### 1. Ingestion des données de marché (`run_ingestor.py`)
Ce processus indépendant est chargé de collecter la donnée brute. Il tourne en tâche de fond et met à jour en continu:
- La table `live_prices` et le cache Redis pour les derniers prix observés (Ticks).
- La table `live_candles_1m` qui stocke les bougies historiques consolidées de 1 minute.

### 2. Évaluation et décision (`run_paper_trader.py`)
Le moteur principal (`PaperTradingEngine`) exécute une **double boucle asynchrone découplée** via `start_loop_async(fast_interval=30, eval_interval=60)`. Chaque cycle métier bloquant est délégué à `asyncio.to_thread` :
- **Boucle rapide (30 s)** : calcul du NAV et opérations d'entretien (nettoyage/purge périodique).
- **Boucle d'évaluation (60 s par défaut)** : évaluation des stratégies et des règles de sortie. `run_paper_trader.py` transmet `PAPER_TRADER_POLLING_INTERVAL` via `interval_seconds`, ce qui pilote uniquement `eval_interval` ; `fast_interval` reste à 30 s.
- **Calcul du NAV**: Il calcule la valeur liquidative totale du portefeuille en sommant le solde disponible (cash) et la valorisation des positions ouvertes (basée sur les prix du cache Redis, avec repli sur Postgres).
- **Consolidation temporelle**: `SignalExecutor._build_candle_fetch_query()` charge en une requête SQL groupée la fenêtre dynamique de bougies 1m propre à chaque actif (`NOW() - make_interval(mins => ...)`, via `ANY(%s)` ou CTE `unnest` si les fenêtres diffèrent), les rééchantillonne au timeframe cible et exécute la logique de détection de signaux.
- **Vérification des sorties**: en parallèle des signaux bruts des indicateurs, le moteur maintient un cache `_broker_simulators` d'instances `BrokerSimulator` pour évaluer les règles de sortie avancées (brackets nets, trailing stops, safety stops).
- **Warm-up MarketFlow sans écrasement** : [marketflow_warmup.py](file:///home/kidpixel/trading_automation_v2/backtest_engine/live/paper_trading/marketflow_warmup.py) normalise les tickers en minuscules, vérifie la finitude, la positivité et la cohérence OHLC (`low <= min(open, close) <= max(open, close) <= high`) en `Decimal`, et insère via `ON CONFLICT (ticker, timestamp_minute) DO NOTHING` afin de ne jamais écraser les bougies live.

---

## Le pipeline de prix résilient

Pour éviter d'interrompre l'exécution à cause d'un incident réseau ou d'une API indisponible, le moteur de Paper Trading implémente une stratégie de repli à trois niveaux (fallbacks) lors de l'évaluation du prix d'un actif:

```
+-------------------------------------------------------------+
| Taper dans le Cache Redis (Upstash)                         |
| (Latence minimale, frais d'infrastructure réduits)         |
+-------------------------------------------------------------+
                               |
                        [Échec ou vide]
                               v
+-------------------------------------------------------------+
| Consulter la table PostgreSQL `live_prices`                |
| (Vérification de la fraîcheur; alerte si âge > 3 minutes)   |
+-------------------------------------------------------------+
                               |
                        [Échec ou vide]
                               v
+-------------------------------------------------------------+
| Utiliser le dernier prix connu enregistré dans la position |
| (paper_positions.current_price)                             |
+-------------------------------------------------------------+
```

---

## Idées reçues vs Réalité technique

### Environnements Trading 212 Demo vs Live
Le Paper Trading cible par défaut l'API de démonstration Trading 212 (`T212_ENV=demo`). Le routage réel des ordres vers ce compte est contrôlé par `T212_PAPER_ROUTING_ENABLED`. Les clés Demo et Live ne doivent jamais être mélangées: le failsafe SHA256 (`EXPECTED_T212_DEMO_KEY_HASH`, `EXPECTED_T212_LIVE_KEY_HASH`) refuse le démarrage en cas de correspondance croisée.

### REST API Polling vs WebSocket Streaming
Interroger périodiquement un endpoint HTTP pour obtenir les prix en continu est inefficace:

| Approche | REST API Polling | WebSocket Streaming |
|---|---|---|
| **Consommation de requêtes** | Élevée; risque d'erreurs 429 (Rate Limit) | Minimale; tunnel persistant asynchrone |
| **Fréquence** | Limitée par des intervalles (ex: 5s ou 60s) | Instantanée à chaque mise à jour du carnet |
| **Cas d'usage optimal** | Passage d'ordres; réconciliation comptable | Ingestion des flux de prix à haute fréquence |

---

## La configuration des exécutions

Voici comment structurer l'instanciation de l'authentification et des environnements pour éviter les erreurs d'incompatibilité de clé (Shard Mismatch):

### ❌ Mauvaise configuration: Mélanger les clés de production et de démo
```python
# Clé live utilisée alors que T212_ENV=demo
T212_ENV=demo
T212_API_SECRET=<clé_live>  # Provoque un refus du failsafe SHA256
```

### ✅ Bonne configuration: Initialisation robuste Trading 212
```python
# Variables d'environnement cohérentes avec l'environnement cible
T212_ENV=demo
T212_API_KEY_ID=<clé_demo>
T212_API_SECRET=<secret_demo>
EXPECTED_T212_DEMO_KEY_HASH=<sha256_du_secret_demo>
```

---

## Architecture Logicielle et Optimisations

### 1. Séparation Infrastructure vs Logique Métier (Single Responsibility)
Pour garantir la robustesse et la testabilité du moteur, la logique d'exécution a été scindée en deux modules distincts :
*   **Orchestration de boucle (`engine.py`)** : Il gère les aspects d'infrastructure via `start_loop_async()` (boucle rapide NAV/nettoyage à 30 s et boucle d'évaluation à 60 s par défaut, chaque cycle via `asyncio.to_thread`), les configurations de connexion à Redis et PostgreSQL, et le démarrage des clients brokers. `PAPER_TRADER_POLLING_INTERVAL` (passé en `interval_seconds`) ne modifie que l'intervalle d'évaluation ; la boucle rapide reste à 30 s.
*   **Exécuteur Métier (`signal_executor.py`)** : Il contient la logique pure de trading. Il effectue l'évaluation des signaux, le calcul du NAV, la mise à jour des positions en mémoire, et l'orchestration des fermetures de positions. Les stratégies live sont exécutées par les runners Python dédiés, **sans import de `vectorbt`** (les imports vectorbt sont paresseux et réservés au backtest, cf. `_vbt_lazy.py`). Cette séparation permet de tester la logique de trading de manière isolée avec des objets simulés (mocks). Guide technique détaillé: **[SignalExecutor](signal_executor.md)**.

### 2. Gestion Concurrente et Pool Asynchrone (Performance DB)
La base de données PostgreSQL subit des accès concurrents importants de la part des API FastAPI et des workers synchrones :
*   **Accès API Asynchrone** : Les points d'accès FastAPI dans [api.py](file:///home/kidpixel/trading_automation_v2/backtest_engine/live/paper_trading/api.py) exploitent un pool de connexions asynchrones via `asyncpg`. Le client récupère les connexions via `get_async_pool()` dans [connection.py](file:///home/kidpixel/trading_automation_v2/backtest_engine/live/connection.py), évitant tout blocage I/O.
*   **Workers Synchrones** : Les tâches de fond (backtest, ingestion) conservent le pilote `psycopg2` via `get_sync_connection()`.
*   **Résolution du pattern N+1** : la mise à jour du NAV (`update_portfolio_nav`) n'interroge plus la base de données position par position; elle utilise des requêtes groupées (`ticker = ANY(%s)`) et `executemany`, et s'exécute avec verrouillage `SELECT ... FOR UPDATE` sur le solde.
*   **Schéma PostgreSQL versionné (`db_setup.py`, v1→v7)** : la migration v6 crée le journal durable write-ahead `paper_order_intents` pour la réconciliation des ordres routés; la migration v7 (`SCHEMA_VERSION_ASSET_NORMALIZATION`) impose `TIMESTAMP WITH TIME ZONE` (y compris `paper_portfolio_balance.last_updated`), normalise les actifs en minuscules, échoue fail-closed (`RuntimeError` + rollback) en cas de collision insensible à la casse, et crée les index uniques canoniques `uq_paper_positions_lower_asset_strategy_tf` et `uq_paper_strategy_configs_lower_asset_strategy_tf`.

### 3. Sécurisation Critique de l'Interface
L'API exposée est renforcée contre les menaces d'intrusion web :
*   **Protection CSRF (Double Submit Cookie)** : Un middleware intercepte toutes les requêtes modificatives (`POST`, `PUT`, `DELETE`, `PATCH`). Il génère un cookie sécurisé et valide la correspondance avec le header personnalisé `X-CSRFToken` envoyé par le frontend. Exemptions limitées à `/api/login` et `/api/csrf-token` ; `/api/logout` est protégé par CSRF et exige `Content-Type: application/json`.
*   **Durcissement du Type de Contenu (Content-Type Enforcement)** : Pour bloquer les contournements CSRF via des objets Blob, FormData ou text/plain, l'API exige strictement un en-tête `Content-Type: application/json` pour toute requête modificative sous `/api/*` (hors chemins exemptés).
*   **Limiteur de Débit Redis (Rate Limiter)** : Le middleware applique un compteur à **fenêtre fixe** (`INCR` + `EXPIRE` via script Lua atomique), segmenté par IP et par route : `/api/csrf-token` exempté, `/api/login` 5 requêtes / 300 s, `/api/control/panic` et `/api/control/resume` 3 / 60 s, autres routes `/api/*` 60 / 60 s. En cas d'erreur Redis, le middleware est **fail-open**. Les réponses `429` incluent `Retry-After` (TTL restant). Un burst en bordure de fenêtre fixe peut atteindre jusqu'à 2× le quota.
*   **Headers CORS et CSP Stricts** : Le middleware CORS restreint explicitement les requêtes aux domaines autorisés. Les en-têtes de sécurité bloquent le détournement d'iframe (`X-Frame-Options: DENY`), le reniflage de type MIME (`X-Content-Type-Options: nosniff`), forcent `Referrer-Policy: strict-origin-when-cross-origin`, `frame-ancestors 'none'` et `form-action 'self'` dans la CSP, et forcent l'utilisation de canaux chiffrés (HSTS en production). La CSP autorise le chargement de Lightweight Charts en mode local hors-ligne. Les réponses `/api/*` (hors SSE) portent `Cache-Control: no-store`.
*   **Sessions HMAC v2 à `jti` obligatoire et révocation Redis** : les jetons de session adoptent le format `username:expires:jti:sig` (`SESSION_TTL_SECONDS = 12h`, `SESSION_REFRESH_WINDOW = 4h`). Les anciens jetons sans `jti` sont rejetés. Lors d'un rafraîchissement, l'ancien `jti` bénéficie d'une courte fenêtre de grâce Redis (`session_rotated:{jti}`, TTL 30 s) pour absorber les requêtes concurrentes ; la déconnexion révoque immédiatement (`session_revoked:{jti}` avec `nx=True, ex=ttl`). Si Redis est configuré mais indisponible, `_is_session_revoked()` échoue fail-closed.
*   **Observabilité temps réel bornée** : `/api/status/heartbeat` calcule ses seuils dynamiquement à partir de `T212_POLLING_INTERVAL` (`1.5×` frais / `3.0×` stale, soit `90 s` / `180 s` par défaut), et `/api/logs/stream` limite le nombre de connexions SSE simultanées via `SSE_MAX_CONNECTIONS` (défaut `5`, HTTP `429` avec `Retry-After: 5`) et émet un keep-alive toutes les 15 s.
*   **Validation Pydantic** : `IndicatorParamsModel` autorise des clés supplémentaires (`extra='allow'`) mais uniquement des valeurs primitives finies et bornées (nombres ≤ `1e12`, chaînes ≤ 256 caractères, aucun dict/liste). Il ne bloque donc pas les clés arbitraires : il en encadre les types et bornes. Les montants de `ConfigUpdate` sont typés `Decimal` pour une persistance exacte en `NUMERIC`.

### 4. Robustesse et Traçabilité des Erreurs
Le traitement des exceptions est conçu pour simplifier le diagnostic tout en protégeant les informations sensibles :
*   **Exceptions Métier Spécifiques** : Les exceptions génériques ont été remplacées par des filtres précis (`ConnectionError`, `asyncpg.PostgresError`, `ValueError`).
*   **Masquage des Erreurs en Production** : Lorsqu'une défaillance serveur non transitoire survient, l'utilisateur reçoit une réponse sécurisée : `"An internal error occurred. Reference: {uuid}"`.
*   **Panne DB transitoire** : Les endpoints DB renvoient `503` avec `Retry-After: 5` et `Cache-Control: no-store` ; un pool non initialisé renvoie un message sûr avec ces mêmes en-têtes (aucun détail interne brut).
*   **UUID de Corrélation et SIEM** : L'erreur complète est enregistrée dans les logs système accompagnée d'un UUID unique. Les événements d'audit (`trading_audit`) sont structurés en JSON pour l'ingestion SIEM ; les logs applicatifs du moteur utilisent le logger `papertrader` (stdout + buffer SSE de la console) et ne sont pas écrits dans `trading_audit.log`.
*   **Timeouts Réseau Explicites** : Tous les appels HTTP vers des APIs tierces intègrent un timeout explicite de 10 secondes pour éviter le blocage indéfini des threads d'exécution.

### 5. Protection contre l'Évaporation des Micro-Positions (Trading 212)
Lors de l'activation du routage des ordres réels sur compte démo (`T212_PAPER_ROUTING_ENABLED=true`), les signaux de sortie de stratégie (`EXIT`) présentent un risque majeur : liquider l'intégralité de la position réelle d'un actif, détruisant ainsi la micro-position minimale de tracking (0.0001 actions) indispensable au fonctionnement de l'API.

Le système résout ce problème via une double ligne de défense :
*   **Écrêtage Préventif (Solution A)** : Avant de transmettre un ordre de vente réel au courtier, `SignalExecutor` interroge les positions actives. Il calcule la quantité maximale vendable en soustrayant le reliquat minimum de tracking (`micro_qty`) de la quantité réelle détenue. La vente virtuelle de Paper Trading est ainsi écrêtée à ce plafond.
*   **Auto-Cicatrisation Réactive (Solution B)** : Si la micro-position disparaît malgré l'écrêtage (due à une réconciliation manuelle ou à une erreur de traitement), le moteur déclenche immédiatement après le commit de transaction un cycle réactif de bootstrap pour racheter instantanément la micro-position manquante.

#### ❌ Logique de vente non protégée
```python
# Risque de liquider la totalité des parts réelles (ex: 10.0001)
# détruisant la micro-position de 0.0001
client.place_market_order(ticker=ticker, quantity=-10.0001)
```

#### ✅ Logique protégée avec écrêtage et auto-cicatrisation
```python
# 1. Calcul de la quantité maximale vendable
max_sellable = real_qty - micro_qty  # 10.0001 - 0.0001 = 10.0
sell_qty = min(paper_qty, max_sellable)  # Vente limitée à 10.0

# 2. Transmission de l'ordre écrêté
client.place_market_order(ticker=ticker, quantity=-float(sell_qty))

# 3. Post-transaction : déclenchement du bootstrap de secours si nécessaire
if micro_position_missing:
    bootstrapper.bootstrap()
```

---

## The Golden Rule

> **Règle d'or** : Ne laissez jamais un système de trading décider d'une taille de transaction sans une validation active de ses contraintes de liquidité; la gestion du risque doit valider chaque quantité calculée avant la transmission de l'ordre.

---

## Audits de Sécurité et Remédiations

Le moteur de Paper Trading a fait l'objet d'audits de sécurité systématiques documentés:

- **Audits historiques** : documents archivés dans `docs/audit/old/` conservés à titre de traçabilité.
- **[Guide de Déploiement](deployment_guide.md)** : procédure Render, variables d'environnement, configuration Trading 212.
- **[SignalExecutor](signal_executor.md)** : cycle d'évaluation, garde-fous, batching I/O et exécution partielle.
- **[Execution Guards](execution_guards.md)** : MEP, ATR Gate et MHP.
- **[Kill Switch](kill_switch.md)** : coupe-circuit distribué Redis Pub/Sub fail-closed.
- **[Runbook Monitoring Render](render_monitoring_runbook.md)** : sondes UptimeRobot Keyword et diagnostic `hibernate-wake-error`.

*Guidé par documentation/SKILL.md — sections: TL;DR, Problem-First, Comparaison, Trade-offs, Golden Rule, Validation ponctuation.*

