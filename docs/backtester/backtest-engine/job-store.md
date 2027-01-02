# Gérer les longs calculs sans stress : Le Job Store SQLite

**TL;DR** : Un système de file d'attente persistant basé sur SQLite avec chiffrement AES-256 (SQLCipher) et signatures cryptographiques HMAC-SHA256. Il sépare le serveur web des calculs lourds pour garantir qu'aucun crash ou redémarrage de l'interface n'interrompe tes optimisations en cours.

---

Tu as configuré une optimisation massive sur 10 000 combinaisons pour ta stratégie Range Filter. Le calcul va durer 4 heures. Au bout de 3 heures et demie, tu fermes accidentellement ton navigateur, ou ton serveur API Web FastAPI subit un micro-redémarrage à cause d'une mise à jour système.

Dans un système classique non persistant, tout est perdu. Tu dois tout relancer depuis le début et tu viens de gaspiller 3 heures de calcul.

Le **Job Store SQLite** est là pour t'éviter ce cauchemar. En isolant la gestion des tâches dans une base de données locale persistante, il protège ton travail contre les coupures de courant, les crashs d'interface et les manques de mémoire.

---

## Architecture

```
┌──────────────────────────────────────────────────────┐
│                   FastAPI Server                      │
│  POST /jobs → enqueue → SQLite                       │
│  GET  /jobs/{id} → read status → SQLite              │
└──────────────────────┬───────────────────────────────┘
                       │
┌──────────────────────▼───────────────────────────────┐
│                 Worker Process (SQLite local)         │
│  Poll SQLite → pick PENDING job → execute → update   │
└──────────────────────────────────────────────────────┘
```

---

## Sécurité du Job Store

### Chiffrement SQLCipher (AES-256)

Depuis la Phase 1 du plan de remédiation sécurité (2026-07-04), la base SQLite est chiffrée avec SQLCipher (AES-256) lorsque `SQLITE_ENCRYPTION_KEY` est définie et que `sqlcipher3` est installé. En production (`ENVIRONMENT=production` ou variable `RENDER` présente), l'absence de `sqlcipher3` alors que `SQLITE_ENCRYPTION_KEY` est configurée provoque un `ImportError` immédiat; en développement local, un avertissement est journalisé et le repli s'effectue sur `sqlite3` non chiffré.

```python
# Configuration réelle dans backtest_engine/job_store.py
encryption_key = os.getenv("SQLITE_ENCRYPTION_KEY")
```

### Signatures HMAC-SHA256

Chaque job est signé cryptographiquement avec `JOB_STORE_HMAC_SECRET` pour prévenir l'altération des données :

```python
def calculate_job_signature(
    job_id: str,
    created_at: float,
    request_json: str,
    status: str,
    output_dir: str | None,
    secret: str,
) -> str:
    output_dir_str = output_dir or ""
    message = f"{job_id}|{created_at}|{request_json}|{status}|{output_dir_str}".encode("utf-8")
    return hmac.new(secret.encode("utf-8"), message, hashlib.sha256).hexdigest()
```

La signature est vérifiée à chaque lecture (`_verify_job_signature`). Une signature absente en production ou invalide lève `JobIntegrityError` (sous-classe de `ValueError`).

### Fail-Fast en production

Dans [job_store.py](file:///home/kidpixel/trading_automation_v2/backtest_engine/job_store.py), la détection `is_prod = os.getenv("ENVIRONMENT", "").lower() == "production" or os.getenv("RENDER") is not None` impose :
- `JOB_STORE_HMAC_SECRET` obligatoire (`ValueError` si absent en production);
- `sqlcipher3` obligatoire dès que `SQLITE_ENCRYPTION_KEY` est renseignée (`ImportError` sinon);
- présence de la colonne `signature` vérifiée sur chaque ligne lue (`JobIntegrityError` si nulle ou altérée).

---

## États des jobs

```
PENDING ──[worker picks]──▶ RUNNING ──[success]──▶ COMPLETED
    │                           │
    │                           ├──[error]──▶ FAILED
    │                           ├──[crash]──▶ CRASHED
    │                           └──[cancel]──▶ CANCELED
    │
    └──[cancel requested]──▶ CANCEL_REQUESTED
```

---

## Utilisation

### Lancer le worker

```bash
python3 -m backtest_engine worker \
  --job-store ./storage/jobs.sqlite \
  --poll-interval 1.0 \
  --max-concurrent 2
```

### Nettoyer la base après un crash brutal

```bash
python3 -m backtest_engine mark-crashed \
  --job-store ./storage/jobs.sqlite \
  --exit-code 137
```

Le moteur interprète automatiquement les codes de sortie système courants pour écrire un rapport d'erreur utile dans tes logs (ex: le code `137` sera traduit en clair par *"Worker crashed : OOM / SIGKILL"*, et le code `139` par *"Worker crashed : Segfault / SIGSEGV"*).

---

## Rétention et hygiène de la base de données

Pour éviter une croissance illimitée du fichier SQLite, [job_store.py](file:///home/kidpixel/trading_automation_v2/backtest_engine/job_store.py) applique deux mécanismes natifs :

- **Plafond de rétention (`_enforce_limit_locked`)** : dès que le nombre total de jobs dépasse `_max_jobs`, les plus anciens jobs dont le statut n'est pas dans `ACTIVE_STATUSES` sont supprimés par ordre de `created_at` croissant.
- **Effacement sécurisé (`PRAGMA secure_delete=ON`)** : les pages libérées sont écrasées lors des suppressions, en complément de `PRAGMA busy_timeout=30000`.

*Note : aucune purge calendaire à 30 jours ni `VACUUM` automatique n'est exécuté par `job_store.py`; ces opérations relèvent d'une maintenance externe si nécessaire.*

---

## Thread-safety

Le Job Store utilise `threading.RLock` pour protéger les accès concurrents entre le serveur FastAPI (qui enqueue) et le worker (qui déqueue). L'ordre d'acquisition est strict pour éviter les deadlocks (§2.5).

---

## The Golden Rule

> **Règle d'or** : Chaque job doit pouvoir être repris après un crash sans perte de progression. Le Job Store est la mémoire du système — s'il est corrompu, tout le pipeline d'optimisation s'effondre. C'est pourquoi chaque octet est chiffré et chaque ligne est signée.

---

*Guidé par documentation/SKILL.md — sections: TL;DR, Problem-First, Comparaison/Architecture, Golden Rule, Validation ponctuation.*
