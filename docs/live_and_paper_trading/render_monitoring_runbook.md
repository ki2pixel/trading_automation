# Runbook d'Observabilité et Disponibilité : Render & UptimeRobot

**TL;DR**: Sur Render Free, un `HTTP 503` portant l'en-tête `X-Render-Routing: hibernate-wake-error` sans log applicatif provient de la couche d'hibernation Render après recyclage ou mise en veille du conteneur; un monitor UptimeRobot **Keyword** (`GET /health`) ou une migration vers le plan **Starter** est indispensable.

Vous recevez une alerte `503 Service Unavailable` sur UptimeRobot alors que vos logs applicatifs ne montrent aucune requête ni exception à l'heure de l'incident, puis le service répond de nouveau lorsque vous ouvrez l'URL dans un navigateur. Ce runbook décrit le diagnostic exact, la configuration de monitoring requise et les limites d'infrastructure à respecter.

---

## 1. Signature d'un incident `hibernate-wake-error`

Avant de chercher un bug dans FastAPI, vérifiez les en-têtes de la réponse 503 capturée par UptimeRobot et corrélez l'horodatage UTC avec les logs Render :

| Indicateur | Couche Edge Render (Hibernation) | Erreur Applicative (FastAPI / Uvicorn) |
|---|---|---|
| **En-tête `X-Render-Routing`** | `hibernate-wake-error` (ou `dynamic-hibernate-error-503`) | Absent |
| **En-tête `X-Render-Origin-Server`** | Absent | `uvicorn` |
| **En-tête `Content-Type`** | Absent | `application/json` |
| **Logs applicatifs à l'heure T (UTC)** | Aucune requête reçue (souvent précédé d'un `INFO: Shutting down` / `SIGTERM`) | Requête journalisée ou traceback Python |

**Règle d'or** : si la réponse contient `X-Render-Routing: hibernate-wake-error` sans `X-Render-Origin-Server: uvicorn`, aucun correctif applicatif ne peut prévenir l'erreur. La cause relève du cycle de vie Render Free et de la méthode de sonde.

---

## 2. Configuration UptimeRobot & Contrainte Quota Free

### Configuration recommandée (si le plan Free est conservé)

| Paramètre | Service Ingestor (`run_ingestor.py`) | Service Paper Trader (`run_paper_trader.py`) |
|---|---|---|
| **Type de monitor** | **Keyword** (`GET` garanti) | **Keyword** (`GET` garanti) |
| **URL** | `https://<ingestor-host>/health` | `https://<paper-trader-host>/health` |
| **Mot-clé attendu** | `healthy` | `healthy` |
| **Intervalle** | 5 min | 5 min |
| **En-tête serveur attendu** | `Cache-Control: no-store`, `HTTP 200` | `Cache-Control: no-store`, `HTTP 200` |

* **Pourquoi `/health` et non `/keep-alive` pour la sonde principale** : `/health` est purement statique et sans dépendance externe. Sur `run_ingestor.py`, `/keep-alive` déclenche en plus une écriture Redis (`ping:keepalive`) utile pour maintenir Aiven/Valkey actif, mais soumise aux quotas Upstash si sollicitée par plusieurs pingers.
* **Pourquoi `Keyword (GET)` et non `HTTP(S) (HEAD)`** : sur le plan gratuit UptimeRobot, les monitors `HTTP(S)` émettent `HEAD` par défaut; lorsqu'un conteneur Free est recyclé ou hiberné par Render, les requêtes `HEAD` peuvent recevoir `hibernate-wake-error` en boucle sans relancer l'instance, là où un `GET` déclenche le provisionnement d'un nouveau conteneur.
* **Monitor de contrôle applicatif (Priorité 2)** : ajouter un monitor `GET` distinct sur `/status` pour `run_paper_trader.py` (vérifie l'état du moteur sans dépendre du seul liveness `/health`).

### Avertissement critique : Quota de 750 h/mois (Render Free)

* Un service Free maintenu éveillé 24/7 consomme **720 à 744 heures/mois** (soit **99,2 %** des 750 h gratuites sur un mois de 31 jours comme décembre).
* **Chaque workspace Render partage un unique compteur de 750 h/mois**. Isoler `price_ingestor` et `live_paper_trading` sur deux workspaces distincts évite le dépassement immédiat tant qu'un seul service actif y réside, mais l'ajout de tout autre service dans l'un de ces workspaces entraînera la **suspension complète du workspace jusqu'au 1er du mois suivant**.
* Le keep-alive 24/7 n'est pas un usage garanti par Render; Render conserve la possibilité de recycler périodiquement les conteneurs Free (envoi de `SIGTERM` suivi d'un redémarrage à la demande), ce qui expose ponctuellement le service à un cold start (~35 s) ou à un `503` transitoire.
* **Seule solution garantie sans hibernation** : migrer vers le plan **Starter** (7 USD/mois par service).

---

## 3. Procédure d'intervention si `hibernate-wake-error` revient

1. **Tester immédiatement en `GET`** : exécuter `curl -i https://<service>.onrender.com/health` (ou ouvrir l'URL dans un navigateur) et vérifier le temps de réponse ainsi que `x-render-origin-server: uvicorn` et `Cache-Control: no-store`.
2. **Vérifier l'état du service et des quotas sur Render** :
   - Confirmer `suspended == "not_suspended"` et inspecter les derniers `events` et `deploy` (un `deploy.updatedAt` récent sans nouveau déploiement indique le provisionnement d'une nouvelle instance).
   - Consulter `status.render.com/api/v2/summary.json` pour écarter un incident plateforme.
3. **Distinguer recyclage Free et OOMKill `512Mi`** :
   - **Recyclage plateforme** : `INFO: Shutting down` propre dans les logs, mémoire sous le plafond, aucun événement `server_failed`.
   - **OOMKill (`512Mi`)** : événement `server_failed` avec `oomKilled: { memoryLimit: "512Mi" }` et log `==> Instance ... restarted`. Sur `live_paper_trading`, `StrategyRegistry` est désormais paresseux et [_vbt_lazy.py](file:///home/kidpixel/trading_automation_v2/backtest_engine/indicators/_vbt_lazy.py) découple `vectorbt` du démarrage live; seul `numba` (inclus dans `requirements-base.txt`) reste chargé à la matérialisation des stratégies compilées `@njit` (6 indicateurs), ce qui peut encore approcher `512Mi` en séance. Si des OOMKills persistent malgré `PAPER_TRADER_EVAL_WORKERS=1`, passer l'instance sur un plan supérieur.
4. **Alerter sur `X-Render-Routing`** : si l'outil de monitoring permet l'inspection d'en-têtes HTTP en échec, créer une règle dédiée sur la présence de `X-Render-Routing` afin de router ces incidents directement vers la catégorie infrastructure plutôt que bug applicatif.

---

## 4. Protocole de vérification post-déploiement

Après déploiement de modifications sur `run_ingestor.py` ou `run_paper_trader.py` :

1. Vérifier que `GET /health` et `HEAD /health` retournent `200 OK` avec `Cache-Control: no-store` et `x-render-origin-server: uvicorn`.
2. Vérifier que les routes invalides retournent `404` et les méthodes interdites (`POST /health`) retournent `405` (jamais `500`).
3. Surveiller le prochain cycle UptimeRobot Keyword (`GET /health`) et confirmer l'absence de `503` après une période de plus de 15 minutes sans trafic humain externe.
