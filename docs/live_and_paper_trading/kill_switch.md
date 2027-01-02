# Kill Switch — Circuit Breaker Distribué

**TL;DR**: Un système de coupe-circuit distribué basé sur Redis Pub/Sub qui suspend instantanément tout le trading sur tous les workers en cas d'anomalie (max drawdown journalier, taux d'erreur API, commande manuelle), annule les ordres en attente et bascule le mode en "Close-Only".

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
- **Message `SUSPEND`** → Synchronise l'état distribué, déduplique par `event_id`, annule les ordres Trading 212 en attente
- **Message `KILL`** → Déclenche `trigger_kill()` (suspension persistée + annulation, sans double annulation sur l'écho `SUSPEND`)
- **Message `RESUME`** → Réinitialise la déduplication et synchronise l'état actif
- **Déconnexion** → Reconnecte automatiquement et silencieusement (`logger.info`, pas de traceback — §2.3)
- **Timeout Redis** → Logué comme warning, reconnexion automatique

### 2. KillSwitchManager — Orchestrateur de suspension

Point d'entrée unique par worker. Actions déclenchées à la réception d'un ordre `suspend` :

| Étape | Action | Timeout |
|:---|:---|:---|
| 1 | Marquer `_trading_suspended = True` (flag global) | Immédiat |
| 2 | Snapshot des positions ouvertes (PostgreSQL) | 10s |
| 3 | Cancel ALL pending orders (Trading 212) | 10s |
| 4 | Persister l'état `KILL_SWITCH_ACTIVE` dans Redis | 5s |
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

```bash
# Via Redis CLI — le listener attend des commandes brutes
redis-cli PUBLISH paper_trader:paper:kill_switch:urgency SUSPEND

# Reprise
redis-cli PUBLISH paper_trader:paper:kill_switch:urgency RESUME

# Arrêt d'urgence
redis-cli PUBLISH paper_trader:paper:kill_switch:urgency KILL
```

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
