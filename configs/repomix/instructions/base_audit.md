# Instructions d'audit indépendant (`trading_automation_v2`)

Tu réalises un audit technique indépendant de ce bundle XML généré par Repomix 1.20.0.
Cet export fait partie d'un découpage modulaire en 8 bundles (`00` à `07`) couvrant l'intégralité du cœur applicatif, sans `memory-bank/` ni anciens rapports d'audit afin d'éviter tout biais de confirmation.

## Lecture des fichiers
- Les fichiers **complets** incluent leurs numéros de ligne d'origine : cite toujours `chemin/fichier.py:Lx-Ly`.
- Certains fichiers voisins sont inclus **compressés via Tree-sitter** (signatures de classes et fonctions uniquement) pour fournir les contrats inter-modules sans saturer le contexte : ne signale pas de « corps de fonction manquant » sur ces fichiers compressés.
- L'arborescence complète filtrée du dépôt est fournie dans chaque bundle pour t'orienter. Si une vérification nécessite un autre bundle (`00`–`07`), indique-le explicitement plutôt que de spéculer.

## Axes prioritaires & invariants du projet (`AGENTS.md`)
1. **Précision financière** : `decimal.Decimal` obligatoire en Live / Paper Trading (PnL, frais, soldes, commission Trading 212 = `0.0000%`) ; `np.float64` en backtest vectorisé.
2. **Normalisation canonique des tickers** : `.lower()` cohérent entre warm-up, SQL (`live_candles_1m`, `live_prices`), clés Redis (`price:{symbol}`) et exécution.
3. **Trading 212 & devises** : devise unique du compte (EUR), validation SHA256 fail-fast des clés API LIVE vs DEMO au démarrage, timeouts HTTP explicites (`NETWORK_TIMEOUT_DEFAULT = 10`).
4. **Résilience & erreurs** : interdiction des `except Exception: pass` silencieux ; exceptions typées ; isolation par courtier ; `safe_error_response` en production ; aucun secret/credential dans les logs (URLs Redis/DB masquées).
5. **Base de données & Redis** : `asyncpg` exclusif côté FastAPI (pas de I/O bloquant dans la boucle asyncio, `psycopg2` dans `asyncio.to_thread()` si nécessaire) ; anti-N+1 SQL (`ANY($1)`, `executemany`) ; pipeline Redis exécuté strictement **après** le commit PostgreSQL.
6. **Concurrence & idempotence** : verrous avec timeouts, `client_order_id` UUID v4 et récupération d'état `_recover_order_state()` après timeout, keepalive TCP / `health_check_interval=30` sur Redis Pub/Sub.
7. **Backtest & performance** : parité avec les stratégies converties (`pine_scripts_convert_to_python/`), absence de look-ahead bias, gestion des `NaN`/`inf`, libération de la mémoire partagée (`SharedIndicatorVolume`), absence de boucles natives lentes sur DataFrames.
8. **Sécurité & frontend** : auth/autorisation API, CSRF/XSS/injection SQL, validation d'entrées, cohérence contrats API ↔ UI.

## Format de restitution attendu
Présente chaque constat exploitable dans un tableau Markdown :

| ID | Sévérité (Critique/Haute/Moyenne/Basse) | Catégorie | Fichier:Ligne | Constat factuel | Scénario d'échec concret | Correction recommandée |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |

Privilégie les défauts réels, vérifiables dans le code fourni, sans remarques cosmétiques.
