# Guide de Déploiement : Ingesteur de Prix & Moteur de Paper Trading

**TL;DR**: Ce guide fournit la procédure pas-à-pas pour configurer et déployer les modules temps réel (`run_ingestor.py` et `run_paper_trader.py`) sur Render; il explique également la gestion du double stockage Redis (Upstash) et PostgreSQL.

Vous avez validé vos stratégies quantitatives en local. Vos fichiers Parquet de données historiques sont à jour et vos indicateurs calculés sont prêts. Vous souhaitez maintenant faire tourner vos algorithmes en continu sur un serveur distant (Render); mais vous vous heurtez aux configurations complexes: clés d'API Trading 212 déclarées invalides (erreur 401), rate limiting (429) ou quotas Redis Upstash épuisés au bout de quelques heures de fonctionnement.

Ce document décrit comment déployer l'infrastructure live Trading 212 de manière stable et résiliente.

---

## 1. Topologie de Déploiement Render

Pour exploiter le système en production, vous devez déployer deux services distincts:

1. **Le Service Ingesteur** (`run_ingestor.py`):
   - **Type**: Web Service (si vous exposez l'API FastAPI des prix via `/prices`) ou Background Worker (si vous écrivez uniquement dans Redis/PostgreSQL sans port ouvert).
   - **Rôle**: Récupère les ticks de prix toutes les minutes auprès de Trading 212, consolidant les prix réels.
2. **Le Service Paper Trader** (`run_paper_trader.py`):
   - **Type**: Web Service.
   - **Rôle**: Maintient le tableau de bord HTML/JS interactif pour piloter les setups, exécute le cycle périodique d'évaluation des stratégies, et enregistre les ordres virtuels dans la base de données PostgreSQL.

---

## 2. Variables d'Environnement

Configurez les variables suivantes dans l'onglet **Environment** de vos services Render:

### Base de données et Cache
- `DATABASE_URL`: URL de connexion PostgreSQL (ex: Supabase); stocke les configurations de stratégies, le solde des portefeuilles, l'historique des transactions et les évaluations.
- `REDIS_URL`: URL du serveur Redis principal (ex: Upstash).
- `REDIS_URL_2` (Optionnel): URL du serveur Redis secondaire utilisé pour le basculement automatique (failover).
- `REDIS_API` / `REDIS_2_API` (Optionnel): Clés d'API développeur Upstash pour vérifier l'épuisement des quotas mensuels.
- `UPSTASH_EMAIL` / `UPSTASH_2_EMAIL` (Optionnel): Adresses email rattachées aux bases de données Upstash.

### Ingesteur de Prix (`run_ingestor.py`)
- `INGESTOR_API_KEY`: jeton Bearer obligatoire pour `GET /prices` (HTTP 503 si absent de la configuration, HTTP 401 si le header `Authorization: Bearer <clé>` est absent ou incorrect). Le Paper Trader et tout appelant doivent fournir ce jeton.
- `T212_INGESTOR_MODE`: `web` (pour exposer l'endpoint `/prices` sur FastAPI) ou `worker` (mode tâche de fond).
- `T212_POLLING_INTERVAL`: `60` (intervalle d'ingestion en secondes).
- `T212_BOOTSTRAP`: `true` ou `false` (activer le bootstrap des micro-positions sur Trading 212 au lancement).
- `T212_BOOTSTRAP_QTY`: `0.0001` (ajuster si des erreurs 400 surviennent à cause d'une valeur d'ordre inférieure à la devise minimale).
- `T212_BOOTSTRAP_MAX_QTY`: plafond de quantité par ordre de bootstrap (défaut `1`).
- `T212_BOOTSTRAP_MAX_NOTIONAL_EUR`: plafond notionnel en EUR par ordre de bootstrap (défaut `5`). Il est appliqué dès qu'un prix de référence est disponible (cache de prix local ou `live_prices`); sinon le plafond quantité s'applique et un avertissement est journalisé.
- `T212_INGESTOR_ENV` (legacy, optionnel): doit être strictement identique à `T212_ENV`; toute divergence bloque le démarrage (`Trading212FailsafeError`).

### Moteur de Paper Trading (`run_paper_trader.py`)
- `PAPER_TRADER_POLLING_INTERVAL`: `60` (fréquence de boucle du moteur en secondes).
- `PORT`: `8081` (port d'écoute par défaut).
- `PAPER_TRADER_PASSWORD`: Le mot de passe utilisateur requis pour se connecter à l'interface d'administration.
- `HMAC_SECRET`: Le secret de signature des jetons HMAC (déclarez une clé hexadécimale forte d'au moins 32 octets).
- `T212_PAPER_ROUTING_ENABLED`: `true` ou `false` (activer le routage réel des ordres sur le compte de démonstration Trading 212).

### Identifiants API Trading 212
- `T212_API_KEY_ID`: Votre identifiant de clé d'API Trading 212.
- `T212_API_SECRET`: Votre clé secrète Trading 212.
- `T212_ENV`: `demo` ou `live` (environnement Trading 212 canonique unique, partagé par l'ingesteur et le moteur).
- `T212_INGESTOR_ENV` (legacy, optionnel): alias historique accepté uniquement s'il correspond exactement à `T212_ENV`; ne plus l'utiliser pour découpler les environnements.
- `EXPECTED_T212_DEMO_KEY_HASH` / `EXPECTED_T212_LIVE_KEY_HASH`: Empreintes SHA256 attendues des secrets pour le failsafe anti-mélange d'environnements.

---

## 3. Bonnes Pratiques API Trading 212

- **Failsafe d'environnement**: les hashes SHA256 des clés Trading 212 sont validés au démarrage; un secret de démo en `live` (ou inversement) ou une divergence `T212_ENV` / `T212_INGESTOR_ENV` provoque un arrêt immédiat (`Trading212FailsafeError`, sous-classe de `ValueError`, jamais avalée par les handlers génériques).
- **Rate limiting**: la limite officielle est de 50 requêtes/minute. Le client applique un throttling par endpoint (réservation sous verrou, attente hors verrou) et un backoff exponentiel sur les codes 429 et 5xx.
- **Timeouts**: tous les appels HTTP utilisent `NETWORK_TIMEOUT_DEFAULT = 10` secondes.
- **Périmètre**: seul le courtier Trading 212 est déployé pour l'ingestion et le Paper Trading.

---

## 4. Pipeline de Cache et Résilience Upstash

Le fichier [connection.py](file:///home/kidpixel/trading_automation_v2/backtest_engine/live/connection.py) intègre un client personnalisé `FailoverRedisClient` pour contourner la limitation des plans Upstash gratuits (10 000 requêtes journalières):

```
+------------------------------------------+
| Requête de lecture/écriture de prix      |
+------------------------------------------+
                     |
                     v
+------------------------------------------+
| Le client vérifie le quota restant       |
| via l'API développeur Upstash            |
+------------------------------------------+
        |                          |
   [Quota épuisé]            [Quota saphir OK]
        |                          |
        v                          v
+------------------+       +------------------+
| Basculement sur  |       | Exécution sur    |
| `REDIS_URL_2`    |       | `REDIS_URL`      |
+------------------+       +------------------+
```

Ce basculement transparent évite l'interruption de la boucle de Paper Trading et prévient le crash des exécutions lors des pics de volatilité.

---

## 5. Gestion des Dépendances et Images Docker

Pour optimiser les ressources lors du déploiement en production et réduire la taille de l'image Docker finale, le fichier global unique des dépendances a été partitionné en trois profils distincts :
*   **[requirements-base.txt](file:///home/kidpixel/trading_automation_v2/requirements-base.txt)** : Contient les paquets d'infrastructure et d'accès aux données partagés (Pandas, Numpy, Ruff, Pydantic v2).
*   **[requirements-backtest.txt](file:///home/kidpixel/trading_automation_v2/requirements-backtest.txt)** : Regroupe les bibliothèques lourdes requises pour la simulation locale et l'optimisation (Optuna, Scikit-learn, Scipy, Matplotlib, VectorBT).
*   **[requirements-live.txt](file:///home/kidpixel/trading_automation_v2/requirements-live.txt)** : Cible exclusivement l'exécution en temps réel (FastAPI, Uvicorn, asyncpg, Redis).

### Choix de déploiement Render
Lors du déploiement sur Render, configurez le script d'installation (`Build Command`) pour installer uniquement les dépendances nécessaires au moteur d'exécution en direct, ce qui réduit de plus de 60% la taille de l'environnement virtuel installé :
```bash
pip install -r requirements-base.txt -r requirements-live.txt
```
Cette isolation évite de charger les paquets de calcul scientifique (VectorBT, Optuna) inutilisés en production, accélérant le temps de démarrage et de déploiement de l'instance.

---

## 6. Monitoring UptimeRobot & Disponibilité Render

Consultez le [Runbook d'Observabilité et Disponibilité : Render & UptimeRobot](./render_monitoring_runbook.md) pour la configuration des sondes Keyword (`GET /health`), les limites du quota 750 h/mois sur Render Free et la procédure d'investigation des erreurs `X-Render-Routing: hibernate-wake-error`.
