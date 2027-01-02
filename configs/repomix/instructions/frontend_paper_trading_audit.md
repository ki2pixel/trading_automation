# Instructions d'audit indépendant — Frontend Paper Trading (`trading_automation_v2`)

Tu réalises un audit technique indépendant du **frontend Paper Trading** (`backtest_engine/live/paper_trading/static/`) et de son contrat API/sécurité/base de données, à partir de bundles XML générés par Repomix `1.20.0`.

Cet export fait partie d'un découpage modulaire en **3 bundles** (`fe_01` à `fe_03`), sans `memory-bank/`, sans `.agents/` et sans anciens rapports d'audit (`docs/audit/`) afin d'éviter tout biais de confirmation :
- **`fe_01_paper_frontend_ui.xml`** : les 11 fichiers source UI complets (HTML, CSS, JS ES modules).
- **`fe_02_paper_api_and_security_contract.xml`** : la surface backend directement exposée à l'UI en mode complet (`run_paper_trader.py`, `api.py`, `reporting.py`, `db_setup.py`, `exceptions.py`, `runtime.py`, `utils.py`, `kill_switch.py`, `configs/market_hours.json`, `AGENTS.md`, `Dockerfile`), plus les contrats Tree-sitter de `order_execution.py` et `engine.py`.
- **`fe_03_paper_frontend_tests_and_docs.xml`** *(passe 2 optionnelle)* : les tests UI/API/auth/SSE/reporting/résilience/remédiations P0–P2 ainsi que `docs/live_and_paper_trading/README.md` et `kill_switch.md`.

## Lecture des fichiers
- Les fichiers **complets** incluent leurs numéros de ligne d'origine : cite toujours `chemin/fichier:Lx-Ly`.
- Les deux fichiers marqués **compressés via Tree-sitter** (`order_execution.py`, `engine.py`) ne fournissent que les signatures de classes/fonctions afin de documenter les contrats inter-modules : ne signale pas de « corps de fonction manquant » sur ces deux fichiers.
- Les dépendances tierces minifiées (`**/vendor/`, `*.min.js`) et binaires (`favicon.ico`) sont volontairement exclues. La bibliothèque graphique embarquée est **TradingView Lightweight Charts™ v4.1.3** (`backtest_engine/live/paper_trading/static/vendor/lightweight-charts.standalone.production.js`).
- Si une vérification nécessite un fichier absent du/des bundle(s) chargé(s), indique-le explicitement plutôt que de spéculer.

## Axes prioritaires d'audit
1. **Sécurité client & transport** :
   - XSS / sinks DOM (`innerHTML`, `outerHTML`, `insertAdjacentHTML`, interpolation dans des SVG de `chart.js`, URLs non validées, `href`/`src` dynamiques).
   - CSRF (`csrftoken` cookie `HttpOnly`, `/api/csrf-token`, interception `window.fetch` dans `js/api.js`, `isSameOrigin`, cas de retry ou requêtes hors interception).
   - Authentification & sessions : jetons HMAC v2 à `jti` obligatoire (`username:expires:jti:sig`), révocation fail-closed Redis, redirections `/login.html` (`open redirect`, perte d'état ou boucles), déconnexion.
   - Headers HTTP de sécurité (`CSP`, `X-Frame-Options`, `X-Content-Type-Options`, `Referrer-Policy`, `Cache-Control`, `HSTS`) et configuration CORS/cookies (`Secure`, `HttpOnly`, `SameSite`).
2. **Contrats API ↔ UI** :
   - Alignement exact des 18 routes `@router.*` de `api.py` (méthode, chemin, paramètres query/body, pagination `limit`/`offset`, filtre `since`, encodage `encodeURIComponent`).
   - Cohérence des schémas JSON de réponse et d'erreur (`build_safe_error_response`, UUID de corrélation, `401`/`403`/`429`/`503` + `Retry-After`).
   - Payloads et transitions d'état du Kill Switch (`SUSPEND`/`RESUME`, Panic Close, double confirmation UI, idempotence des clics).
   - Validation et cohérence des bornes Pydantic vs attributs HTML (`min`/`max`/`step`) pour les configurations de stratégies.
3. **Flux temps réel SSE & concurrence client** :
   - Cycle de vie `EventSource` sur `/api/logs/stream` (`js/modules/logs.js`), reconnexion, déduplication `seq`, plafond serveur `SSE_MAX_CONNECTIONS`, libération des connexions à la fermeture/navigation/changement d'onglet.
   - Courses asynchrones (`AbortController` ou garde de version), affichage de données périmées lors d'un changement rapide de ticker/période, chevauchement de polls `setInterval`, fuites mémoire (écouteurs, observers, timers, instances graphiques).
4. **Précision financière, fuseaux horaires & calendrier marché** :
   - Cohérence `decimal.Decimal` (backend) ↔ strings/nombres JS (arrondis, comparaisons, `parseFloat`, `NaN`/`Infinity`/`null`/`-0`, commission Trading 212 `0.0000%`, devise EUR).
   - Normalisation canonique `ticker.lower()` entre UI, appels API, schéma v7 (`LOWER(asset)`) et données affichées.
   - Parsing et affichage des horodatages `TIMESTAMPTZ` UTC et des plages d'ouverture avec DST (`configs/market_hours.json` + overlay Trading 212).
5. **Robustesse UI, graphique & accessibilité** :
   - Usage correct de **Lightweight Charts v4.1.3** (timestamps Unix en secondes strictement croissants, déduplication, séries vides/NaN, redimensionnement `ResizeObserver`, nettoyage `chart.remove()`).
   - Comportement en mode dégradé (DB/Redis KO, heartbeat frais/stale `90s`/`180s`, `429`, perte de session en cours de navigation, réponses JSON malformées).
   - Accessibilité (clavier, `aria-*`, labels de formulaire, focus modal, contraste), lisibilité et bugs CSS/layout responsive (`z-index`, débordements, `pointer-events`, états cachés) dans `style.css`.
6. **Couverture de tests & dérive documentaire** *(uniquement lorsque `fe_03` est chargé)* :
   - Parcours critiques non couverts (DOM/JS, CSRF, XSS, SSE, pagination, filtres, erreurs réseau, états dégradés).
   - Écarts éventuels entre la documentation live (`README.md`, `kill_switch.md`) et le comportement réel UI/API.

## Format de restitution attendu
Présente chaque constat exploitable dans un tableau Markdown :

| ID | Sévérité (Critique/Haute/Moyenne/Basse) | Catégorie | Fichier:Ligne | Constat factuel | Scénario d'échec concret | Correction recommandée |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |

Concentre-toi sur les défauts réels, vérifiables dans le code fourni, sans remarques cosmétiques.
