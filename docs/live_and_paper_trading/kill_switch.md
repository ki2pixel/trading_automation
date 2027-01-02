# Kill Switch — Circuit Breaker Distribué

**TL;DR**: Un système de coupe-circuit distribué basé sur Redis Pub/Sub qui suspend instantanément tout le trading sur tous les workers en cas d'anomalie ou de décision opérateur (API `POST /api/control/panic`, `POST /api/control/resume`, ou `PUBLISH ... KILL`), annule les ordres en attente et persiste l'état dans Redis. Les messages `SUSPEND`/`RESUME` sont des notifications internes de synchronisation, pas des commandes opérateur.

---

Vous avez déployé votre Paper Trader sur plusieurs workers en parallèle. Tout fonctionne depuis des semaines. Puis, un vendredi à 15h52, une anomalie silencieuse commence à générer des ordres erronés — un bug de parsing de signal qui envoie des BUY au lieu de SELL, ou un dépassement du drawdown maximum autorisé. Sans mécanisme de coupe-circuit global, chaque worker continue d'exécuter ses propres ordres, aggravant les pertes minute après minute. Vous ne découvrez le problème qu'en consultant vos logs le soir.

Le **Kill Switch** est le fusible général de l'infrastructure. Il arrête TOUT, partout, immédiatement.

---

## Architecture

```
┌──────────────────────────────────────────────────────┐
│                  Redis Pub/Sub                        │
│     channel: "<namespace>:kill_switch:urgency"        │
│       Commandes: SUSPEND / RESUME / KILL              │
└──────────┬──────────────────────────┬────────────────┘
           │                          │
    ┌──────▼──────┐            ┌──────▼──────┐
    │ Worker A    │            │ Worker B    │
    │ KillSwitch  │            │ KillSwitch  │
    │ Listener    │            │ Listener    │
    └──────┬──────┘            └──────┬──────┘
           │                          │
    ┌──────▼──────────────────────────▼──────┐
    │       KillSwitchManager (per worker)    │
    │  - suspend_trading()                    │
    │  - cancel_all_pending_orders()          │
    │  - snapshot_positions()                 │
    │  - enter_close_only_mode()              │
    └─────────────────────────────────────────┘
```

---

## Composants

### 1. KillSwitchListener — Écoute Redis Pub/Sub

Le `KillSwitchListener` maintient une connexion persistante au canal `<namespace>:kill_switch:urgency` (namespace par défaut `paper_trader:paper`, surchargeable via `KILL_SWITCH_NAMESPACE`, `PAPER_TRADER_ENV` ou `ENVIRONMENT`). Il se connecte au Redis primaire et, si configuré, au secondaire `REDIS_URL_2`. Au démarrage, chaque client est sondé (`ping`) ; si le Kill Switch distribué est requis et qu'aucun Redis n'est joignable, le listener lève `KillSwitchStateError` (fail-closed). Les commandes `SUSPEND` sont dédupliquées par `event_id` afin qu'un écho Pub/Sub ne déclenche pas une double annulation. Configuration de résilience réseau imposée par §2.8 du référentiel technique :

```python
# TCP keepalive OS-level + health check Redis
listener = KillSwitchListener(
    redis_url=...,
    socket_keepalive=True,       # §2.8: contrer les déconnexions silencieuses
    health_check_interval=30,     # Ping Redis toutes les 30s
)
await listener.start()
```

**Cycle de vie** :
- **Connexion** → Probe `ping` puis Subscribe au canal `<namespace>:kill_switch:urgency`
- **Message `SUSPEND`** → Notification interne : **lit** `<namespace>:kill_switch:state` via `get_kill_switch_status_async()` et synchronise le flag local (lecture seule, aucune écriture), déduplique par `event_id`, annule les ordres Trading 212 en attente
- **Message `KILL`** → Seule commande Pub/Sub qui persiste l'état : déclenche `trigger_kill()` (écriture `status="suspended"`, publication `SUSPEND`, annulation des ordres broker, clé de confirmation ; sans double annulation sur l'écho `SUSPEND`)
- **Message `RESUME`** → Notification interne : réinitialise la déduplication (`_last_suspend_event_id`) et **relit** l'état distribué sans l'écrire
- **Déconnexion** → Reconnecte automatiquement et silencieusement (`logger.info`, pas de traceback — §2.3)
- **Timeout Redis** → Logué comme warning, reconnexion automatique

### 2. KillSwitchManager — Orchestrateur de suspension

Point d'entrée unique par worker. Actions déclenchées à la réception d'un ordre `suspend` :

| Étape | Action | Timeout |
|:---|:---|:---|
| 1 | Marquer `_trading_suspended = True` (flag global) | Immédiat |
| 2 | Snapshot des positions ouvertes (PostgreSQL) | 10s |
| 3 | Cancel ALL pending orders (Trading 212) | 10s |
| 4 | Lire et synchroniser `<namespace>:kill_switch:state` dans Redis (lecture seule à la réception de `SUSPEND` ; persistance assurée en amont par `suspend_trading` / `resume_trading` / `trigger_kill`) | 5s |
| 5 | Écrire confirmation JSON dans `trading_audit.log` | - |
| 6 | Basculer en mode Close-Only (sorties autorisées, entrées bloquées) | Immédiat |

En cas d'échec d'annulation d'un broker, le message d'erreur est loggé mais ne bloque pas l'annulation de l'autre broker (§2.3 — isolation des erreurs par connecteur).

### 3. PersistentKillSwitchStateEnforcer — Persistance Redis

Garantit que l'état du Kill Switch survit aux redémarrages des workers. Utilise la clé Redis `<namespace>:kill_switch:state` (état JSON avec `event_id`, `source`, `reason`, `updated_at`). En mode distribué requis, une lecture Redis impossible retourne un statut suspendu non sain (`healthy=False`) plutôt que d'autoriser le trading.

```
❌ Sans persistance Redis :
   Worker crash → redémarrage → le flag in-memory est perdu → trading reprend
   comme si de rien n'était.

✅ Avec PersistentKillSwitchStateEnforcer :
   Worker crash → redémarrage → lecture de Redis → Kill Switch toujours actif
   → le worker refuse toute nouvelle entrée.
```

---

## États et transitions

```
  NORMAL ──[suspend]──▶ SUSPENDED ──[resume]──▶ NORMAL
    │                      │
    │                      ├─ cancel_all_orders()
    │                      ├─ snapshot_positions()
    │                      └─ enter_close_only_mode()
    │
    └── [drawdown_limit / error_rate] ──▶ (déclenchement automatique)
```

### Déclencheurs automatiques

Le Kill Switch peut être activé automatiquement par :
- **Max Drawdown journalier** : défini dans `configs/risk_limits.json`
- **Taux d'erreur API** : si > N% des requêtes échouent sur une fenêtre glissante
- **Anomalie de fréquence** : si le nombre d'ordres/seconde dépasse le seuil configuré (§2.9)

### Déclenchement manuel

> **⚠️ Ne pas utiliser `PUBLISH ... SUSPEND` ni `PUBLISH ... RESUME` comme commandes opérateur.**
> `SUSPEND` et `RESUME` sont des **notifications internes de synchronisation** publiées par `suspend_trading()` / `resume_trading()` après l'écriture de la clé d'état `<namespace>:kill_switch:state`. Les handlers `_handle_command("SUSPEND")` et `_handle_command("RESUME")` (`kill_switch.py:511-545`) **lisent uniquement** cette clé via `get_kill_switch_status_async()` et synchronisent le flag local ; ils n'écrivent jamais l'état.
> - `PUBLISH ... SUSPEND` seul annule les ordres broker pendants (dédupliqué par `event_id`) mais laisse le trading **actif** si la clé d'état vaut `active` ou est absente.
> - `PUBLISH ... RESUME` seul ne reprend rien si la clé d'état reste `suspended` ; il réinitialise seulement la déduplication et relit l'état.

#### Procédures opérateur (avec persistance de l'état)

| Besoin | Procédure | Effet réel |
|:---|:---|:---|
| **Suspendre et liquider** (urgence complète) | Dashboard **PANIC CLOSE ALL** ou `POST /api/control/panic` | Persiste `status="suspended"` (`source="dashboard"`), publie `SUSPEND`, puis liquide. Mode routé T212 : `execute_panic_liquidation` annule les ordres pendants, exige des prix frais (< 180 s) et vend les positions chez le broker ; réponse `502` + `failed_positions` si liquidation incomplète, `503` si l'état Kill Switch ne peut être persisté ou si client/résolveur T212 indisponible. Mode paper : clôture atomique en base avec prix frais < 3 min requis, sinon `409`. |
| **Suspendre sans liquider** (arrêt d'urgence minimal) | `redis-cli PUBLISH <namespace>:kill_switch:urgency KILL` | Seule commande Pub/Sub qui persiste l'état : `trigger_kill()` écrit `status="suspended"` avec `source="redis_command"` et un `event_id`, publie `SUSPEND`, annule les ordres broker pendants et pose `<namespace>:kill_switch:confirmed` (TTL 60 s). **Ne liquide aucune position.** |
| **Reprendre le trading** | Dashboard **RESUME TRADING** ou `POST /api/control/resume` | Persiste `status="active"` (`source="dashboard"`, `reason="Operator-confirmed resume"`) et publie `RESUME` ; chaque worker resynchronise son état local à la réception. Si la persistance Redis échoue (`KillSwitchStateError`), la route renvoie `503` et le trading reste suspendu. |
| **Vérifier l'état** | `GET /api/status/kill-switch` ou `redis-cli GET <namespace>:kill_switch:state` | Renvoie `status` (`active` ou `suspended`), `source`, `reason`, `event_id`, `updated_at`, `distributed`, `healthy`. En cas de lecture Redis impossible, le statut est suspendu non sain (`healthy=false`). |

Le namespace par défaut est `paper_trader:paper` (ou `paper_trader:<PAPER_TRADER_ENV|ENVIRONMENT>`) ; il est surchargeable via `KILL_SWITCH_NAMESPACE` (normalisé en minuscules). Remplacer `<namespace>` par la valeur de l'environnement ciblé dans les commandes ci-dessus.

**Appels API** : `POST /api/control/panic` et `POST /api/control/resume` exigent le cookie de session `paper_trader_session` (obtenu via `POST /api/login`), le double-submit CSRF (cookie `csrftoken` + header `X-CSRFToken` identique) et `Content-Type: application/json` (sinon `403`/`415`). Ils sont limités à 3 requêtes / 60 s par IP (`429` au-delà).

```bash
# 1. Session opérateur (cookie paper_trader_session)
curl -sS -c cookies.txt -H 'Content-Type: application/json' \
  -d '{"username":"admin","password":"<PAPER_TRADER_PASSWORD>"}' \
  https://<host>/api/login

# 2. Jeton CSRF (cookie csrftoken posé au login + champ JSON)
CSRF=$(curl -sS -b cookies.txt -c cookies.txt https://<host>/api/csrf-token \
  | python3 -c 'import json,sys; print(json.load(sys.stdin)["csrf_token"])')

# 3. Panic close (suspend + liquidation)
curl -sS -b cookies.txt -X POST \
  -H 'Content-Type: application/json' -H "X-CSRFToken: $CSRF" \
  https://<host>/api/control/panic

# 4. Reprise explicite après vérification
curl -sS -b cookies.txt -X POST \
  -H 'Content-Type: application/json' -H "X-CSRFToken: $CSRF" \
  https://<host>/api/control/resume
```

**Écriture manuelle de l'état via Redis CLI** (uniquement si l'API est indisponible) : l'état doit respecter exactement le schéma JSON sérialisé par `_serialize_status` et `status` doit valoir `"active"` ou `"suspended"` (toute autre valeur ou un JSON invalide est décodé en état suspendu non sain). La notification Pub/Sub associée reste nécessaire pour que les workers resynchronisent immédiatement leur flag local. Une écriture directe contourne l'API et n'exécute ni liquidation ni validation ; pour suspendre avec annulation des ordres pendants, préférer `PUBLISH ... KILL`.

```bash
# Suspendre manuellement (état + notification de synchronisation)
redis-cli SET paper_trader:paper:kill_switch:state \
  '{"status":"suspended","source":"operator","reason":"Manual emergency stop","event_id":"manual-2027-01-02-01","updated_at":"2027-01-02T12:00:00+00:00"}'
redis-cli PUBLISH paper_trader:paper:kill_switch:urgency SUSPEND

# Reprendre manuellement (état + notification de synchronisation)
redis-cli SET paper_trader:paper:kill_switch:state \
  '{"status":"active","source":"operator","reason":"Manual resume","event_id":"manual-2027-01-02-02","updated_at":"2027-01-02T12:05:00+00:00"}'
redis-cli PUBLISH paper_trader:paper:kill_switch:urgency RESUME
```

Chaque nouveau `SUSPEND` manuel doit porter un `event_id` distinct : un `event_id` déjà reçu est dédupliqué et n'entraîne pas une nouvelle annulation des ordres pendants. L'absence des deux clés d'état (`<namespace>:kill_switch:state` et clé héritée `trading:suspended`) est interprétée comme `active`.

Les services d'exécution (`OrderExecutionService` et `SignalExecutor`) revérifient le Kill Switch avant chaque ordre broker ; la garde est également appliquée dans le client d'ordres pour les panic liquider.

---

## Sécurité et invariants

| Règle | Implémentation |
|:---|:---|
| **§2.8 — TCP keepalive** | `socket_keepalive=True` + `health_check_interval=30` |
| **§2.3 — Isolation des erreurs** | Exception broker A n'annule pas broker B |
| **§2.3 — Pas de traceback sur déconnexion** | `logger.info` pour les timeouts Redis prévisibles |
| **§2.8 — Reconnexion automatique** | Boucle `while True` avec backoff exponentiel |
| **§2.9 — Close-Only après suspension** | Entrées bloquées, sorties autorisées via `allow_when_suspended=True` pour les panic liquider |
| **Fail-closed distribué** | `KillSwitchStateError` si Redis requis indisponible; statut suspendu `healthy=False` si lecture impossible |
| **Déduplication `SUSPEND`** | Un seul ensemble d'annulations par `event_id`; l'écho après `KILL` est ignoré |
| **Audit trail** | Chaque transition loggée en JSON structuré dans `trading_audit.log` |

---

## The Golden Rule

> **Règle d'or** : Un système de trading sans coupe-circuit distribué n'est pas un système de trading — c'est un pari. Le Kill Switch doit pouvoir arrêter TOUS les workers en moins d'une seconde, même si Redis est le seul point de coordination survivant.

---

## Références

- **Code source** : [kill_switch.py](file:///home/kidpixel/trading_automation_v2/backtest_engine/live/kill_switch.py) (608 lignes, 505 LOC de code)
- **Audit sécurité** : [paper-trading-backend-2026-07-26.md](file:///home/kidpixel/trading_automation_v2/docs/audit/old/paper-trading-backend-2026-07-26.md)
- **Skill associé** : `execution-order-routing` : FSM d'ordre et idempotence
- **Skill associé** : `risk-money-management` : circuit breakers et drawdown limits

*Guidé par documentation/SKILL.md — sections: TL;DR, Problem-First, Comparaison, Golden Rule, Validation ponctuation.*
