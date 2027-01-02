"""Tests Node déterministes des finitions UX frontend P3 (audit 2026-01-02).

Table de perspectives (partitionnement d'équivalence / valeurs limites, charte §5.1) :

| Case ID | Input / Precondition | Perspective (Equivalence / Boundary) | Expected Result | Notes |
| :--- | :--- | :--- | :--- | :--- |
| TC-JS-P3-17-N01 | Événement SSE `level: "CRITICAL"` et `level: "critical"` | Équivalence - normalisation casse | Ligne rendue avec classe `error` (pas `critical`), stylée rouge/gras | FE-17 |
| TC-JS-P3-17-B01 | Filtre `ERROR` décoché/recorché sur lignes CRITICAL existantes et nouvelles | Limite - filtrage groupe | CRITICAL masqué avec `ERROR` décoché, visible sinon | FE-17 |
| TC-JS-P3-17-N02 | Niveaux `INFO`/`WARNING` voisins | Équivalence - non-régression | Classes `info`/`warning` inchangées | FE-17 |
| TC-JS-P3-18-N01 | Login `503` avec `{detail}` | Erreur - service indisponible | Message `detail` affiché, mot de passe vidé, bouton réactivé | FE-18 |
| TC-JS-P3-18-E01 | Login `500` avec `{error}` masqué | Erreur - erreur interne | Message `error` avec référence affiché, pas d'erreur d'identifiants | FE-18 |
| TC-JS-P3-18-E02 | Login `503` réponse non JSON | Erreur - parsing | Fallback « Authentication service unavailable », mot de passe vidé | FE-18 |
| TC-JS-P3-18-E03 | Login `401` sans message serveur | Erreur - identifiants | « Invalid username or password. », mot de passe vidé | FE-18 |
| TC-JS-P3-18-E04 | Login `429` puis erreur réseau | Limite - quota / transport | Message quota puis « Server connection error », mot de passe vidé | FE-18 |
| TC-JS-P3-18-B01 | Toggle config `500` déjà notifié par `api.js` | Erreur - anti-double toast | Un seul toast d'erreur, switch restauré et réactivé | FE-18 |
| TC-JS-P3-18-B02 | Update config `422` déjà notifié par `api.js` | Erreur - anti-double toast | Un seul toast d'erreur, modale ouverte, bouton réactivé | FE-18 |
| TC-JS-P3-18-N02 | Update config `404` non notifié par `api.js` | Équivalence - fallback local | Un seul toast local « Failed to update configuration » | FE-18 |
| TC-JS-P3-18-E05 | Update config erreur réseau | Erreur - anti-double toast | Un seul toast réseau, aucun toast local redondant | FE-18 |
| TC-JS-P3-18-N03 | Panic `503` et Resume `503` avec `{detail}` | Erreur - Kill Switch UI | Erreur dans la modale uniquement, zéro toast d'erreur global | FE-18 / FE-04 |
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
STATIC_DIR = REPO_ROOT / "backtest_engine" / "live" / "paper_trading" / "static"
HELPER_PATH = REPO_ROOT / "tests" / "js" / "dom_stub.mjs"


def _run_node(tmp_path: Path, script: str) -> None:
    prelude = (
        f"import {{ createDom, fakeResponse, installWindow, FakeElement }} from {json.dumps(HELPER_PATH.as_uri())};\n"
        f"const STATIC = {json.dumps(STATIC_DIR.as_uri())};\n"
    )
    case_file = tmp_path / "case.mjs"
    case_file.write_text(prelude + script, encoding="utf-8")
    result = subprocess.run(
        ["node", str(case_file)],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, (
        "Node frontend test failed:\n"
        f"STDOUT:\n{result.stdout}\n"
        f"STDERR:\n{result.stderr}"
    )


def test_js_p3_fe17_critical_log_level_maps_to_error_filter_and_style(tmp_path):
    # Given: la console SSE, ses filtres et le CSS des lignes de log
    # When: réception de logs CRITICAL/critical/INFO/WARNING puis bascule du filtre ERROR
    # Then: CRITICAL est rendu dans le groupe error (rouge/gras), filtré par filter-error et rien d'autre ne régresse
    _run_node(
        tmp_path,
        r"""
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';

const dom = createDom({
    'console-output': { tag: 'div' },
    'filter-info': { tag: 'input', checked: true },
    'filter-warn': { tag: 'input', checked: true },
    'filter-error': { tag: 'input', checked: true },
    'autoscroll-logs': { tag: 'input', checked: false },
    'clear-console-btn': { tag: 'button' },
    'toast-container': { tag: 'div' },
});
globalThis.document = dom.document;
globalThis.setTimeout = () => 1;
globalThis.clearTimeout = () => {};

const originalFetch = async () => fakeResponse({});
installWindow(originalFetch, '/');

let sseSource = null;
globalThis.EventSource = class FakeEventSource {
    constructor(url) {
        this.url = url;
        this.closed = false;
        this.onerror = null;
        this.onopen = null;
        this.onmessage = null;
        sseSource = this;
    }
    close() {
        this.closed = true;
    }
};

const logs = await import(`${STATIC}/js/modules/logs.js`);
logs.initLogsSSE();
assert.ok(sseSource);
const output = dom.ensure('console-output');
output.querySelectorAll = (selector) => {
    if (selector === '.log-line') {
        return output.children.filter((child) => child.classList && child.classList.contains('log-line'));
    }
    return [];
};
const filterError = dom.ensure('filter-error');
const timestamp = '2027-01-02T10:00:00Z';
const send = (payload) => sseSource.onmessage({ data: JSON.stringify(payload) });

// Given: des niveaux standards et critiques (casse mixte)
// When: les événements SSE sont ingérés
// Then: seuls les critiques prennent la classe error, les autres gardent leur groupe
send({ seq: 1, boot_id: 'b1', timestamp, level: 'INFO', message: 'info-line' });
send({ seq: 2, boot_id: 'b1', timestamp, level: 'WARNING', message: 'warn-line' });
send({ seq: 3, boot_id: 'b1', timestamp, level: 'CRITICAL', message: 'critical-upper' });
send({ seq: 4, boot_id: 'b1', timestamp, level: 'critical', message: 'critical-lower' });

assert.equal(output.children.length, 4);
const [infoLine, warnLine, criticalUpper, criticalLower] = output.children;
assert.equal(infoLine.classList.contains('info'), true);
assert.equal(warnLine.classList.contains('warning'), true);
for (const line of [criticalUpper, criticalLower]) {
    assert.equal(line.classList.contains('error'), true);
    assert.equal(line.classList.contains('critical'), false);
    assert.equal(line.style.display, undefined);
}
assert.match(criticalUpper.textContent, /critical-upper/);
assert.match(criticalLower.textContent, /critical-lower/);

// Given: filtre ERROR décoché
// When: applyFilters s'exécute via un changement du filtre
// Then: les lignes CRITICAL existantes sont masquées, INFO/WARNING restent visibles
filterError.checked = false;
filterError.dispatchEvent('change');
assert.equal(criticalUpper.style.display, 'none');
assert.equal(criticalLower.style.display, 'none');
assert.equal(infoLine.style.display, 'block');
assert.equal(warnLine.style.display, 'block');

// Given: filtre ERROR décoché
// When: un nouveau CRITICAL arrive
// Then: il est inséré masqué
send({ seq: 5, boot_id: 'b1', timestamp, level: 'CRITICAL', message: 'critical-hidden' });
assert.equal(output.children[4].style.display, 'none');

// When: le filtre ERROR est réactivé
// Then: tous les CRITICAL redeviennent visibles
filterError.checked = true;
filterError.dispatchEvent('change');
assert.equal(criticalUpper.style.display, 'block');
assert.equal(criticalLower.style.display, 'block');
assert.equal(output.children[4].style.display, 'block');

// Then: le CSS error partagé (rouge/gras) couvre bien le groupe CRITICAL mappé
const css = readFileSync(new URL(`${STATIC}/style.css`), 'utf8');
assert.match(css, /\.log-line\.error\s*\{[^}]*color:\s*var\(--log-error\)[^}]*font-weight:\s*600/);
"""
    )


def test_js_p3_fe18_login_error_messages_and_password_clear(tmp_path):
    # Given: le formulaire de login et différentes réponses d'erreur serveur/réseau
    # When: soumission avec identifiants saisis pour chaque branche
    # Then: 5xx affiche le message serveur/fallback, 401/429 leurs messages dédiés, et le mot de passe est toujours vidé
    _run_node(
        tmp_path,
        r"""
import assert from 'node:assert/strict';

const dom = createDom({
    'errorAlert': { tag: 'div' },
    'loginForm': { tag: 'form' },
    'submitBtn': { tag: 'button' },
    'username': { tag: 'input' },
    'password': { tag: 'input' },
});
globalThis.document = dom.document;
globalThis.setTimeout = () => 1;
globalThis.clearTimeout = () => {};

let mode = '503-detail';
const originalFetch = async (url) => {
    if (url !== '/api/login') return fakeResponse({});
    if (mode === '503-detail') {
        return fakeResponse({ detail: 'Authentication service unavailable' }, { status: 503 });
    }
    if (mode === '500-error') {
        return fakeResponse({ error: 'An internal error occurred. Reference: abc-123' }, { status: 500 });
    }
    if (mode === '503-non-json') {
        return fakeResponse(() => { throw new SyntaxError('Unexpected token'); }, { status: 503 });
    }
    if (mode === '401-empty') {
        return fakeResponse({}, { status: 401 });
    }
    if (mode === '429') {
        return fakeResponse({ message: 'Too many requests' }, { status: 429 });
    }
    if (mode === 'network') {
        throw new TypeError('Failed to fetch');
    }
    return fakeResponse({});
};
installWindow(originalFetch, '/login.html');
await import(`${STATIC}/js/login.js`);

const form = dom.ensure('loginForm');
const username = dom.ensure('username');
const password = dom.ensure('password');
const errorAlert = dom.ensure('errorAlert');
const submitBtn = dom.ensure('submitBtn');
const submitHandler = form.listeners.submit[0];
assert.ok(submitHandler);

const submitAs = async (nextMode, secret = 'secret') => {
    mode = nextMode;
    username.value = 'admin';
    password.value = secret;
    await submitHandler({ preventDefault() {} });
};

// Given/When: 503 avec detail — Then: message serveur, password vidé, bouton réactivé
await submitAs('503-detail');
assert.equal(errorAlert.style.display, 'block');
assert.match(errorAlert.textContent, /Authentication service unavailable/);
assert.doesNotMatch(errorAlert.textContent, /Invalid username or password/);
assert.equal(password.value, '');
assert.equal(submitBtn.disabled, false);
assert.equal(submitBtn.textContent, 'Log In');

// Given/When: 500 masqué avec error — Then: référence affichée sans retomber sur identifiants invalides
await submitAs('500-error');
assert.match(errorAlert.textContent, /An internal error occurred\. Reference: abc-123/);
assert.equal(password.value, '');

// Given/When: 503 non JSON — Then: fallback 5xx explicite
await submitAs('503-non-json');
assert.match(errorAlert.textContent, /Authentication service unavailable\. Please try again later\./);
assert.equal(password.value, '');

// Given/When: 401 sans message — Then: message d'identifiants génériques
await submitAs('401-empty');
assert.equal(errorAlert.textContent, 'Invalid username or password.');
assert.equal(password.value, '');

// Given/When: 429 — Then: message quota dédié, mot de passe vidé
await submitAs('429');
assert.match(errorAlert.textContent, /Too many login attempts/);
assert.equal(password.value, '');

// Given/When: erreur réseau — Then: message connexion et mot de passe vidé
await submitAs('network');
assert.match(errorAlert.textContent, /Server connection error/);
assert.equal(password.value, '');
assert.equal(submitBtn.disabled, false);
"""
    )


def test_js_p3_fe18_configs_no_duplicate_toasts(tmp_path):
    # Given: des configs rendues avec toggle switch et modale d'édition
    # When: échecs toggle 500, update 422, update 404 et erreur réseau
    # Then: un seul toast par échec (intercepteur api.js ou fallback local), jamais deux
    _run_node(
        tmp_path,
        r"""
import assert from 'node:assert/strict';

const dom = createDom({
    'edit-modal': { tag: 'div' },
    'config-form': { tag: 'form' },
    'edit-id': { tag: 'input' },
    'edit-initial-cap': { tag: 'input' },
    'edit-initial-bucket': { tag: 'input' },
    'edit-max-bucket': { tag: 'input' },
    'edit-max-entry': { tag: 'input' },
    'edit-is-active': { tag: 'input', checked: true },
    'edit-indicator-params': { tag: 'textarea' },
    'toast-container': { tag: 'div' },
    'configs-body': { tag: 'tbody' },
    'asset-selector': { tag: 'select' },
});

const collectByClass = (root, cls, out = []) => {
    for (const child of root.children || []) {
        if (child && typeof child === 'object') {
            if (child.classList && child.classList.contains(cls)) out.push(child);
            collectByClass(child, cls, out);
        }
    }
    return out;
};
dom.document.querySelectorAll = (selector) => {
    if (selector.startsWith('.')) {
        return collectByClass(dom.ensure('configs-body'), selector.slice(1));
    }
    return [];
};
const origInnerHTMLSetter = Object.getOwnPropertyDescriptor(FakeElement.prototype, 'innerHTML').set;
Object.defineProperty(FakeElement.prototype, 'innerHTML', {
    get() { return this._innerHTML; },
    set(value) {
        origInnerHTMLSetter.call(this, value);
        if (value === '') this.children = [];
    },
    configurable: true,
});

globalThis.document = dom.document;
globalThis.setTimeout = () => 1;
globalThis.clearTimeout = () => {};

const conf = {
    id: 7,
    strategy_name: 'momentum',
    asset: 'SAP',
    timeframe: 'M1',
    initial_capital: 1000,
    initial_capital_bucket: 300,
    max_capital_bucket: 1000,
    max_entry_price: 200,
    is_active: true,
    status: 'active',
    market_open: true,
    indicator_params: { rsi_period: 14 },
};

let updateHandler = () => fakeResponse({ detail: 'validation error' }, { status: 422 });
const originalFetch = async (url, options = {}) => {
    if (url === '/api/csrf-token') return fakeResponse({ csrf_token: 'tok-config' });
    if (url === '/api/configs') return fakeResponse([conf]);
    if (url === '/api/configs/7/toggle' && options.method === 'PUT') {
        return fakeResponse({ detail: 'boom' }, { status: 500 });
    }
    if (url === '/api/configs/7' && options.method === 'PUT') {
        return await updateHandler();
    }
    return fakeResponse({});
};
installWindow(originalFetch, '/');

const configs = await import(`${STATIC}/js/modules/configs.js`);
await configs.fetchConfigs(true);
const toasts = () => dom.ensure('toast-container').children;
const resetToasts = () => dom.ensure('toast-container').replaceChildren();

// Given: toggle renvoie 500 (déjà notifié par l'intercepteur api.js)
// When: l'utilisateur bascule le switch
// Then: un seul toast, pas de second toast local, switch restauré et réactivé
const checkbox = dom.document.querySelectorAll('.toggle-strategy-active')[0];
assert.ok(checkbox);
checkbox.checked = false;
checkbox.dispatchEvent('change');
await new Promise((r) => setImmediate(r));
await new Promise((r) => setImmediate(r));
assert.equal(toasts().length, 1);
assert.match(toasts()[0].textContent, /internal server error occurred \(500\)/);
assert.equal(checkbox.checked, true);
assert.equal(checkbox.disabled, false);

// Given: update config renvoie 422 (déjà notifié par l'intercepteur api.js)
// When: soumission du formulaire d'édition
// Then: un seul toast, modale encore ouverte
resetToasts();
configs.initConfigsModule();
configs.openEditModal(conf, null);
dom.ensure('edit-initial-cap').value = '1000';
dom.ensure('edit-initial-bucket').value = '300';
dom.ensure('edit-max-bucket').value = '1000';
dom.ensure('edit-max-entry').value = '200';
dom.ensure('edit-indicator-params').value = '{"rsi_period":21}';
const form = dom.ensure('config-form');
await form.onsubmit({ preventDefault() {} });
assert.equal(toasts().length, 1);
assert.match(toasts()[0].textContent, /Data validation error \(422\)/);
assert.equal(dom.ensure('edit-modal').style.display, 'flex');

// Given: update config renvoie 404 (non notifié par l'intercepteur api.js)
// When: soumission du formulaire
// Then: un seul toast local de fallback
resetToasts();
updateHandler = () => fakeResponse({ detail: 'not found' }, { status: 404 });
await form.onsubmit({ preventDefault() {} });
assert.equal(toasts().length, 1);
assert.match(toasts()[0].textContent, /Failed to update configuration/);

// Given: update config échoue au niveau réseau (toast intercepteur + userNotified)
// When: soumission du formulaire
// Then: un seul toast réseau, aucun toast local redondant
resetToasts();
updateHandler = () => { throw new TypeError('Failed to fetch'); };
await form.onsubmit({ preventDefault() {} });
assert.equal(toasts().length, 1);
assert.match(toasts()[0].textContent, /Unable to contact the server/);
"""
    )


def test_js_p3_fe18_dashboard_panic_resume_inline_errors_without_duplicate_toasts(tmp_path):
    # Given: les modales Panic et Resume et un backend répondant 503 avec detail
    # When: soumission des deux actions en échec puis en succès
    # Then: les échecs s'affichent uniquement dans les modales (zéro toast erreur), chaque succès émet un seul toast
    _run_node(
        tmp_path,
        r"""
import assert from 'node:assert/strict';

const dom = createDom({
    'panic-btn': { tag: 'button' },
    'panic-modal': { tag: 'div' },
    'cancel-panic-btn': { tag: 'button' },
    'execute-panic-btn': { tag: 'button' },
    'panic-confirm-1': { tag: 'input' },
    'panic-confirm-2': { tag: 'input' },
    'panic-error': { tag: 'p' },
    'resume-btn': { tag: 'button' },
    'resume-modal': { tag: 'div' },
    'cancel-resume-btn': { tag: 'button' },
    'execute-resume-btn': { tag: 'button' },
    'resume-confirm': { tag: 'input' },
    'resume-error': { tag: 'p' },
    'kill-switch-status': { tag: 'div' },
    'kill-switch-status-text': { tag: 'span' },
    'toast-container': { tag: 'div' },
});
globalThis.document = dom.document;
globalThis.setTimeout = () => 1;
globalThis.clearTimeout = () => {};

let panicHandler = () => fakeResponse(
    { detail: 'Kill Switch is degraded.' },
    { status: 503 }
);
let resumeHandler = () => fakeResponse(
    { detail: 'Unable to synchronize the Kill Switch state.' },
    { status: 503 }
);
const originalFetch = async (url) => {
    if (url === '/api/csrf-token') return fakeResponse({ csrf_token: 'tok-p3' });
    if (url === '/api/control/panic') return panicHandler();
    if (url === '/api/control/resume') return resumeHandler();
    if (url === '/api/status/kill-switch') {
        return fakeResponse({ status: 'suspended', healthy: true, reason: 'panic' });
    }
    if (url === '/api/positions') return fakeResponse([]);
    if (url === '/api/portfolio') {
        return fakeResponse({ trading212: { total_nav: 0, cash_balance: 0, allocated_balance: 0 } });
    }
    if (url.startsWith('/api/portfolio/performance')) {
        return fakeResponse({
            reference_since: '2026-07-26T00:00:00+00:00',
            reference_capital: 2400,
            realized_pnl: 0,
            open_pnl: 0,
            total_pnl: 0,
            performance_pct: 0,
        });
    }
    return fakeResponse({});
};
installWindow(originalFetch, '/');

const dashboard = await import(`${STATIC}/js/modules/dashboard.js`);
dashboard.initPanicButton();
dashboard.initResumeButton();
const toasts = () => dom.ensure('toast-container').children;
const flush = async () => {
    for (let i = 0; i < 20; i += 1) {
        await new Promise((resolve) => setImmediate(resolve));
    }
};

// Given: Panic 503 avec detail
// When: double confirmation puis clic exécuter
// Then: erreur dans #panic-error, zéro toast, bouton réactivé
dom.ensure('panic-btn').click();
dom.ensure('panic-confirm-1').checked = true;
dom.ensure('panic-confirm-2').checked = true;
dom.ensure('panic-confirm-1').dispatchEvent('change');
dom.ensure('panic-confirm-2').dispatchEvent('change');
dom.ensure('execute-panic-btn').click();
await flush();
assert.match(dom.ensure('panic-error').textContent, /Kill Switch is degraded\./);
assert.equal(dom.ensure('panic-modal').style.display, 'flex');
assert.equal(dom.ensure('execute-panic-btn').disabled, false);
assert.equal(toasts().length, 0);

// Given: Resume 503 avec detail
// When: confirmation puis clic exécuter
// Then: erreur dans #resume-error, zéro toast
dom.ensure('resume-btn').click();
dom.ensure('resume-confirm').checked = true;
dom.ensure('resume-confirm').dispatchEvent('change');
dom.ensure('execute-resume-btn').click();
await flush();
assert.match(
    dom.ensure('resume-error').textContent,
    /Unable to synchronize the Kill Switch state\./
);
assert.equal(dom.ensure('resume-modal').style.display, 'flex');
assert.equal(toasts().length, 0);

// Given: succès des deux opérations
// When: Panic puis Resume réussissent
// Then: exactement un toast de succès par opération
panicHandler = () => fakeResponse({ status: 'success', closed_positions_count: 1 });
dom.ensure('execute-panic-btn').click();
await flush();
assert.equal(toasts().length, 1);
assert.match(toasts()[0].textContent, /Emergency liquidation successful/);

resumeHandler = () => fakeResponse({ status: 'success', message: 'Trading resumed' });
dom.ensure('execute-resume-btn').click();
await flush();
assert.equal(toasts().length, 2);
assert.match(toasts()[1].textContent, /Trading resumed after Kill Switch reconciliation/);
"""
    )
