"""Tests Node déterministes du comportement JS frontend P2 (audit 2026-01-02).

Table de perspectives (partitionnement d'équivalence / valeurs limites, charte §5.1) :

| Case ID | Input / Precondition | Perspective (Equivalence / Boundary) | Expected Result | Notes |
| :--- | :--- | :--- | :--- | :--- |
| TC-JS-P2-10-N01 | Page 1 pleine (IDs 99..50) puis clic Next | Équivalence - curseur | Curseur page 2 enregistré (`id=50`), boutons bornés | FE-10 |
| TC-JS-P2-10-B01 | Double clic Next pendant chargement | Limite - concurrence | Une seule incrémentation, second clic ignoré | FE-10 |
| TC-JS-P2-10-B02 | Reset page 1 pendant réponse page 2 lente | Limite - réponse obsolète | Page 1 conservée, réponse page 2 ignorée | FE-10 |
| TC-JS-P2-10-N02 | Retour page 1 après nouvelles insertions | Équivalence - curseur actualisé | Curseur page 2 remplacé par le nouveau (`id=100`) | FE-10 |
| TC-JS-P2-10-N03 | `getEvaluations` avec `cursor_id` non entier | Erreur - validation | Paramètre ignoré, aucun `cursor_id` envoyé | FE-10 |
| TC-JS-P2-11-N01 | Bougies 1000..3000 et courbes 500..4000 | Équivalence - alignement | Courbes filtrées sur l'intervalle bougies | FE-11 |
| TC-JS-P2-11-N02 | BUY + SELL même minute | Limite - marqueurs | Deux marqueurs conservés, hors intervalle exclus | FE-11 |
| TC-JS-P2-11-N03 | `invalidateChartCache` puis refresh même actif | Équivalence - cycle de vie | Chart réutilisé, zoom conservé, transactions rechargées | FE-11 |
| TC-JS-P2-12-N01 | Édition JSON supprimant une clé | Équivalence - diff | `null` envoyé pour la clé supprimée, ajouts inclus | FE-12 |
| TC-JS-P2-12-E01 | JSON tableau `[1,2]` | Erreur - validation | Aucun PUT, toast d'erreur | FE-12 |
| TC-JS-P2-12-E02 | Double clic switch toggle + erreur 500 | Erreur - concurrence/rollback | Un seul PUT, switch désactivé puis restauré | FE-12 |
| TC-JS-P2-12-N02 | Refresh `fetchConfigs(true)` modale ouverte + Escape | Équivalence - focus DOM | Focus restauré sur `.btn-edit[data-config-id]` | FE-12 |
| TC-JS-P2-13-N01 | `-0.001`, `null`, `NaN`, `Infinity` | Limite - formatage | Zéro sans signe, tiret pour non fini | FE-13 |
| TC-JS-P2-13-N02 | Date Paris à cheval sur minuit UTC | Limite - fuseau | `max` reflète le jour Europe/Paris | FE-13 |
| TC-JS-P2-13-E01 | Date postérieure au jour Paris | Erreur - validation | Date rejetée, toast, valeur restaurée | FE-13 |
| TC-JS-P2-13-B01 | `fetchPortfolio` A lent puis B rapide | Limite - réponse obsolète | KPI reflètent B (`open_pnl` serveur), A ignoré | FE-13 |
| TC-JS-P2-COV05-E01 | Payloads `<img src=x onerror=window.__xss=1>` | Sécurité - XSS | Rendu en texte pur, aucun élément `IMG` créé | COV-05 |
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


def test_js_fe10_pagination_cursor_double_click_stale_and_validation(tmp_path):
    # Given: une liste paginée d'API en ordre descendant (id DESC) et un curseur lent
    # When: navigation Next, double-clic, reset page 1 avant réponse lente et cursor_id invalide
    # Then: curseurs bornés/actualisés, réponse obsolète ignorée et cursor_id non entier omis
    _run_node(
        tmp_path,
        r"""
import assert from 'node:assert/strict';

const dom = createDom({
    'transactions-body': { tag: 'tbody' },
    'btn-tx-prev': { tag: 'button' },
    'btn-tx-next': { tag: 'button' },
    'txt-tx-page': { tag: 'span' },
    'evaluations-body': { tag: 'tbody' },
    'btn-eval-prev': { tag: 'button' },
    'btn-eval-next': { tag: 'button' },
    'txt-eval-page': { tag: 'span' },
    'toast-container': { tag: 'div' },
});
globalThis.document = dom.document;
globalThis.setTimeout = () => 1;
globalThis.clearTimeout = () => {};

const makeRows = (count, startId) => Array.from({ length: count }, (_, index) => {
    const id = Number(startId) - index;
    return {
        id,
        timestamp: '2027-01-01T10:00:00+00:00',
        asset: `ASSET_${id}`,
        strategy_name: 'momentum',
        action: 'BUY',
        qty: 1,
        price: 100,
        total_value: 100,
        exit_reason: null,
    };
});

let page1Calls = 0;
let resolveSlowPage2 = null;
const requests = [];
const originalFetch = async (url, options = {}) => {
    requests.push(url);
    if (url.startsWith('/api/evaluations')) return fakeResponse([]);
    if (url.startsWith('/api/transactions')) {
        const parsed = new URL(url, 'http://localhost');
        const cursorId = parsed.searchParams.get('cursor_id');
        if (cursorId === '100') {
            return fakeResponse(makeRows(1, 99));
        }
        if (cursorId === '50') {
            return await new Promise((resolve) => {
                resolveSlowPage2 = () => resolve(fakeResponse(makeRows(50, 49)));
            });
        }
        page1Calls += 1;
        if (page1Calls === 1) return fakeResponse(makeRows(50, 99));
        return fakeResponse(makeRows(50, 149));
    }
    return fakeResponse({});
};
installWindow(originalFetch, '/');

const api = await import(`${STATIC}/js/api.js`);
const logs = await import(`${STATIC}/js/modules/logs.js`);

// Page 1 initiale: curseur page 2 connu, boutons corrects
await logs.fetchTransactions();
assert.equal(logs.currentPageIndex, 0);
assert.equal(logs.cursorStack[1].id, 50);
assert.equal(dom.ensure('btn-tx-prev').disabled, true);
assert.equal(dom.ensure('btn-tx-next').disabled, false);
assert.equal(dom.ensure('txt-tx-page').textContent, 'Page 1');

// Next: chargement page 2, double clic bloqué par l'état de chargement
assert.equal(logs.goNextTxPage(), true);
const slowFetch = logs.fetchTransactions();
assert.equal(dom.ensure('btn-tx-next').disabled, true);
assert.equal(logs.goNextTxPage(), false);
assert.equal(logs.currentPageIndex, 1);
assert.equal(dom.ensure('txt-tx-page').textContent, 'Page 2');

// Reset page 1 pendant la réponse lente: la réponse page 2 devient obsolète
logs.resetTxPagination();
assert.equal(logs.currentPageIndex, 0);
await logs.fetchTransactions();
assert.equal(logs.cursorStack[1].id, 100);
assert.ok(dom.ensure('transactions-body').textContent.includes('ASSET_100'));
resolveSlowPage2();
await slowFetch;
assert.equal(logs.currentPageIndex, 0);
assert.ok(!dom.ensure('transactions-body').textContent.includes('ASSET_49'));

// Le nouveau curseur page 2 (100) est utilisé, pas l'ancien (50)
assert.equal(logs.goNextTxPage(), true);
await logs.fetchTransactions();
assert.equal(logs.goNextTxPage(), false);
assert.equal(
    requests.filter((url) => url.includes('cursor_id=100')).length >= 1,
    true
);

// FE-10: cursor_id non entier ignoré côté client évaluations
await api.getEvaluations(100, 0, '2027-01-01T10:00:00+00:00', 'abc');
const evalUrl = requests.filter((url) => url.startsWith('/api/evaluations?')).at(-1);
assert.equal(evalUrl.includes('cursor_id'), false);
"""
    )


def test_js_fe11_chart_window_alignment_markers_and_cache_invalidation(tmp_path):
    _run_node(
        tmp_path,
        r"""
import assert from 'node:assert/strict';

const dom = createDom({
    'price-chart': { tag: 'div' },
    'chart-placeholder': { tag: 'div' },
    'analytics-grid': { tag: 'div' },
    'asset-selector': { tag: 'select' },
    'analytic-winrate': { tag: 'div' },
    'analytic-profitfactor': { tag: 'div' },
    'analytic-maxdd': { tag: 'div' },
    'analytic-currentdd': { tag: 'div' },
    'analytic-totalprofit': { tag: 'div' },
    'analytic-tradescount': { tag: 'div' },
    'toast-container': { tag: 'div' },
});
globalThis.document = dom.document;
globalThis.setTimeout = () => 1;
globalThis.clearTimeout = () => {};

const base = 1700000040; // aligné sur une minute
const candles = [
    { time: base, open: 100, high: 102, low: 99, close: 101 },
    { time: base + 60, open: 101, high: 103, low: 100, close: 102 },
    { time: base + 120, open: 102, high: 104, low: 101, close: 103 },
];
const metrics = {
    win_rate: 0.5,
    profit_factor: 1.5,
    max_drawdown: 2.5,
    current_drawdown: 1.0,
    net_profit: 10.0,
    total_trades: 2,
    strategy_curve: [
        { time: base - 60, value: 900 },
        { time: base, value: 1000 },
        { time: base + 120, value: 1010 },
        { time: base + 180, value: 1100 },
    ],
    buy_hold_curve: [
        { time: base - 60, value: 900 },
        { time: base + 60, value: 1000 },
        { time: base + 180, value: 1100 },
    ],
};
const transactions = [
    { id: 1, timestamp: new Date(base * 1000).toISOString(), action: 'BUY' },
    { id: 2, timestamp: new Date((base + 10) * 1000).toISOString(), action: 'SELL' },
    { id: 3, timestamp: new Date((base + 600) * 1000).toISOString(), action: 'BUY' },
];

let chartCreates = 0;
let txCalls = 0;
const requests = [];
const originalFetch = async (url) => {
    requests.push(url);
    if (url.startsWith('/api/candles')) return fakeResponse(candles);
    if (url.startsWith('/api/transactions')) {
        txCalls += 1;
        return fakeResponse(transactions);
    }
    if (url.startsWith('/api/performance/metrics')) return fakeResponse(metrics);
    return fakeResponse({});
};
installWindow(originalFetch, '/');

const captured = { candleSeries: null, lineSeries: [], chartOptions: [] };
const makeSeries = () => ({
    data: null,
    markers: null,
    setData(data) { this.data = data; },
    setMarkers(markers) { this.markers = markers; },
});
const makeChart = () => ({
    addCandlestickSeries() {
        captured.candleSeries = makeSeries();
        return captured.candleSeries;
    },
    addLineSeries() {
        const series = makeSeries();
        captured.lineSeries.push(series);
        return series;
    },
    remove() {},
});
globalThis.LightweightCharts = {
    ColorType: { Solid: 'solid' },
    CrosshairMode: { Normal: 0 },
    createChart(container, options) {
        chartCreates += 1;
        captured.chartOptions.push(options);
        return makeChart();
    },
};

const chart = await import(`${STATIC}/js/chart.js`);
await chart.loadChart('SAP');

assert.ok(requests.some((url) => url.includes('/api/candles?') && url.includes('limit=5000')));
assert.equal(chartCreates, 1);
assert.deepEqual(
    captured.lineSeries[0].data.map((point) => point.time),
    [base, base + 120]
);
assert.deepEqual(
    captured.lineSeries[1].data.map((point) => point.time),
    [base + 60]
);
assert.equal(captured.candleSeries.markers.length, 2);
assert.deepEqual(captured.candleSeries.markers.map((m) => m.text), ['BUY', 'SELL']);
assert.equal(captured.candleSeries.markers.every((m) => m.time === base), true);

// Invalidation du cache: même chart réutilisé (pas de perte de zoom), transactions rechargées
const txCallsBefore = txCalls;
chart.invalidateChartCache();
await chart.loadChart('SAP');
assert.equal(chartCreates, 1);
assert.equal(txCalls, txCallsBefore + 1);
assert.equal(captured.candleSeries.markers.length, 2);
"""
    )


def test_js_fe12_config_diff_rejects_array_and_keeps_merge_contract(tmp_path):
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
globalThis.document = dom.document;
globalThis.setTimeout = () => 1;
globalThis.clearTimeout = () => {};

const calls = [];
const originalFetch = async (url, options = {}) => {
    calls.push({ url, options });
    if (url === '/api/csrf-token') return fakeResponse({ csrf_token: 'tok-config' });
    if (url === '/api/configs/7' && options.method === 'PUT') {
        return fakeResponse({ status: 'success' });
    }
    if (url === '/api/configs') return fakeResponse([]);
    return fakeResponse({});
};
installWindow(originalFetch, '/');

const configs = await import(`${STATIC}/js/modules/configs.js`);
configs.initConfigsModule();
const modal = dom.ensure('edit-modal');
const form = dom.ensure('config-form');
const conf = {
    id: 7,
    strategy_name: 'momentum',
    asset: 'SAP',
    initial_capital: 1000,
    initial_capital_bucket: 300,
    max_capital_bucket: 1000,
    max_entry_price: 200,
    is_active: true,
    indicator_params: { rsi_period: 14, trail_stop: true },
};
configs.openEditModal(conf, null);
dom.ensure('edit-initial-cap').value = '1200';
dom.ensure('edit-initial-bucket').value = '400';
dom.ensure('edit-max-bucket').value = '1200';
dom.ensure('edit-max-entry').value = '250';
dom.ensure('edit-indicator-params').value = '{"rsi_period":21,"new_key":"x"}';

await form.onsubmit({ preventDefault() {} });
const put = calls.find((call) => call.url === '/api/configs/7' && call.options.method === 'PUT');
assert.ok(put);
const payload = JSON.parse(put.options.body);
assert.deepEqual(payload.indicator_params, {
    trail_stop: null,
    rsi_period: 21,
    new_key: 'x',
});
assert.equal(payload.initial_capital, 1200);

// JSON tableau refusé avant tout PUT
const putsBefore = calls.filter((c) => c.options.method === 'PUT').length;
configs.openEditModal(conf, null);
dom.ensure('edit-initial-cap').value = '1200';
dom.ensure('edit-initial-bucket').value = '400';
dom.ensure('edit-max-bucket').value = '1200';
dom.ensure('edit-max-entry').value = '250';
dom.ensure('edit-indicator-params').value = '[1,2]';
await form.onsubmit({ preventDefault() {} });
assert.equal(calls.filter((c) => c.options.method === 'PUT').length, putsBefore);
assert.ok(dom.ensure('toast-container').children.some(
    (toast) => toast.textContent.includes('valid JSON object')
));
"""
    )


def test_js_fe13_formatting_and_paris_date_picker(tmp_path):
    _run_node(
        tmp_path,
        r"""
import assert from 'node:assert/strict';

const dom = createDom({
    'performance-since': { tag: 'input' },
    'toast-container': { tag: 'div' },
    'kpi-t212-nav': { tag: 'div' },
    'kpi-t212-cash': { tag: 'div' },
    'kpi-t212-allocated': { tag: 'div' },
    'kpi-t212-pnl': { tag: 'div' },
    'kpi-t212-realized-pnl': { tag: 'div' },
    'kpi-t212-total-pnl': { tag: 'div' },
    'kpi-t212-performance': { tag: 'div' },
    'kpi-t212-total-pnl-detail': { tag: 'div' },
    'kpi-t212-performance-detail': { tag: 'div' },
});
globalThis.document = dom.document;
globalThis.setTimeout = () => 1;
globalThis.clearTimeout = () => {};

const RealDate = Date;
let nowMs = RealDate.parse('2027-01-01T23:30:00Z'); // 2027-01-02 00:30 Paris
class MockDate extends RealDate {
    constructor(...args) {
        super(...(args.length === 0 ? [nowMs] : args));
    }
    static now() { return nowMs; }
}
globalThis.Date = MockDate;

const originalFetch = async () => fakeResponse({});
const win = installWindow(originalFetch, '/');
const stored = new Map();
win.localStorage = {
    getItem(key) { return stored.has(key) ? stored.get(key) : null; },
    setItem(key, value) { stored.set(key, String(value)); },
    removeItem(key) { stored.delete(key); },
};

const ui = await import(`${STATIC}/js/ui.js`);
assert.equal(ui.formatCurrency(-0.001), '€0.00');
assert.equal(ui.formatCurrency(null), '—');
assert.equal(ui.formatCurrency(NaN), '—');
assert.equal(ui.formatCurrency(Infinity), '—');
assert.deepEqual(ui.formatSignedPercentValue(-0.001), { text: '0.00%', normalized: 0 });
assert.deepEqual(ui.formatSignedPercentValue(1.234), { text: '+1.23%', normalized: 1.234 });
assert.deepEqual(ui.formatSignedPercentValue(NaN), { text: '—', normalized: null });

const dashboard = await import(`${STATIC}/js/modules/dashboard.js`);
dashboard.initPerformanceDatePicker();
const input = dom.ensure('performance-since');
assert.equal(input.max, '2027-01-02');
assert.equal(input.value, '2026-07-26');

nowMs = RealDate.parse('2027-01-02T23:30:00Z'); // 2027-01-03 00:30 Paris
input.dispatchEvent('focus');
assert.equal(input.max, '2027-01-03');

input.value = '2027-01-04';
await input.dispatchEvent('change');
assert.equal(input.value, '2026-07-26');
assert.equal(dom.ensure('toast-container').children.length, 1);
assert.match(dom.ensure('toast-container').children[0].textContent, /Invalid performance date/);
"""
    )


def test_js_fe12_toggle_lock_rollback_and_focus_restoration(tmp_path):
    # Given: une configuration rendue dans le DOM, un PUT toggle lent qui échoue (500) et un refresh DOM
    # When: double clic sur le switch puis fermeture de la modale après rafraîchissement de la table
    # Then: un seul PUT, switch désactivé puis rollback checked=true, focus restauré sur le nouveau bouton Edit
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

let toggleCalls = 0;
let resolveToggle = null;
const originalFetch = async (url, options = {}) => {
    if (url === '/api/csrf-token') return fakeResponse({ csrf_token: 'tok-toggle' });
    if (url === '/api/configs') return fakeResponse([conf]);
    if (url === '/api/configs/7/toggle' && options.method === 'PUT') {
        toggleCalls += 1;
        return await new Promise((resolve) => {
            resolveToggle = () => resolve(fakeResponse({ detail: 'boom' }, { status: 500 }));
        });
    }
    return fakeResponse({});
};
installWindow(originalFetch, '/');

const configs = await import(`${STATIC}/js/modules/configs.js`);
await configs.fetchConfigs(true);
const checkbox = dom.document.querySelectorAll('.toggle-strategy-active')[0];
assert.ok(checkbox);
assert.equal(checkbox.checked, true);

// Double changement pendant l'appel en vol
checkbox.checked = false;
checkbox.dispatchEvent('change');
await new Promise((r) => setImmediate(r));
assert.equal(checkbox.disabled, true);
checkbox.checked = true;
checkbox.dispatchEvent('change');
await new Promise((r) => setImmediate(r));
assert.equal(toggleCalls, 1);

resolveToggle();
await new Promise((r) => setImmediate(r));
await new Promise((r) => setImmediate(r));
assert.equal(checkbox.disabled, false);
assert.equal(checkbox.checked, true);

// Focus restauré sur le bouton Edit recréé après refresh DOM
const oldEditBtn = dom.document.querySelectorAll('.btn-edit')[0];
configs.openEditModal(conf, oldEditBtn);
await configs.fetchConfigs(true);
const refreshedEditBtn = dom.document.querySelectorAll('.btn-edit')[0];
assert.notEqual(refreshedEditBtn, oldEditBtn);
const modal = dom.ensure('edit-modal');
modal.restoreFocus();
assert.equal(refreshedEditBtn._focused, true);
assert.equal(oldEditBtn._focused, undefined);
"""
    )


def test_js_fe13_fetch_portfolio_ignores_stale_response(tmp_path):
    # Given: deux appels fetchPortfolio concurrents où A est lent et B rapide
    # When: B résout puis A résout ensuite
    # Then: les KPI (dont kpi-t212-pnl issu de open_pnl) conservent B
    _run_node(
        tmp_path,
        r"""
import assert from 'node:assert/strict';

const dom = createDom({
    'kpi-t212-nav': { tag: 'div' },
    'kpi-t212-cash': { tag: 'div' },
    'kpi-t212-allocated': { tag: 'div' },
    'kpi-t212-pnl': { tag: 'div' },
    'kpi-t212-realized-pnl': { tag: 'div' },
    'kpi-t212-total-pnl': { tag: 'div' },
    'kpi-t212-performance': { tag: 'div' },
    'kpi-t212-total-pnl-detail': { tag: 'div' },
    'kpi-t212-performance-detail': { tag: 'div' },
    'toast-container': { tag: 'div' },
});
globalThis.document = dom.document;
globalThis.setTimeout = () => 1;
globalThis.clearTimeout = () => {};

let callIdx = 0;
let resolveSlow = null;
const originalFetch = async (url) => {
    if (url.startsWith('/api/portfolio/performance')) {
        const current = callIdx;
        if (current === 1) {
            return await new Promise((resolve) => {
                resolveSlow = () => resolve(fakeResponse({
                    realized_pnl: 10, open_pnl: 11, total_pnl: 21, performance_pct: 2.1,
                    reference_since: '2026-07-26', reference_capital: 1000,
                }));
            });
        }
        return fakeResponse({
            realized_pnl: 50, open_pnl: 25, total_pnl: 75, performance_pct: 7.5,
            reference_since: '2026-08-01', reference_capital: 1000,
        });
    }
    if (url === '/api/portfolio') {
        callIdx += 1;
        const nav = callIdx === 1 ? 1021 : 1075;
        return fakeResponse({
            trading212: { total_nav: nav, cash_balance: 500, allocated_balance: nav - 500 },
        });
    }
    return fakeResponse({});
};
installWindow(originalFetch, '/');

const dashboard = await import(`${STATIC}/js/modules/dashboard.js`);
const slowCall = dashboard.fetchPortfolio();
await dashboard.fetchPortfolio();
assert.equal(dom.ensure('kpi-t212-nav').textContent, '€1,075.00');
assert.equal(dom.ensure('kpi-t212-pnl').textContent, '€25.00');
resolveSlow();
await slowCall;
assert.equal(dom.ensure('kpi-t212-nav').textContent, '€1,075.00');
assert.equal(dom.ensure('kpi-t212-pnl').textContent, '€25.00');
"""
    )


def test_js_cov05_xss_payloads_rendered_as_text(tmp_path):
    # Given: des payloads XSS <img src=x onerror=window.__xss=1> dans toutes les réponses API/SSE
    # When: rendu des configs, positions, transactions, évaluations et logs SSE
    # Then: aucun nœud IMG ni innerHTML brut injecté, payload affiché en texte pur
    _run_node(
        tmp_path,
        r"""
import assert from 'node:assert/strict';

const payload = '<img src=x onerror=window.__xss=1>';
const dom = createDom({
    'configs-body': { tag: 'tbody' },
    'positions-body': { tag: 'tbody' },
    'transactions-body': { tag: 'tbody' },
    'evaluations-body': { tag: 'tbody' },
    'asset-selector': { tag: 'select' },
    'btn-tx-prev': { tag: 'button' },
    'btn-tx-next': { tag: 'button' },
    'txt-tx-page': { tag: 'span' },
    'btn-eval-prev': { tag: 'button' },
    'btn-eval-next': { tag: 'button' },
    'txt-eval-page': { tag: 'span' },
    'console-output': { tag: 'div' },
    'filter-info': { tag: 'input', checked: true },
    'filter-warn': { tag: 'input', checked: true },
    'filter-error': { tag: 'input', checked: true },
    'autoscroll-logs': { tag: 'input', checked: false },
    'toast-container': { tag: 'div' },
});
globalThis.document = dom.document;
globalThis.setTimeout = () => 1;
globalThis.clearTimeout = () => {};

const origInnerHTMLSetter = Object.getOwnPropertyDescriptor(FakeElement.prototype, 'innerHTML').set;
Object.defineProperty(FakeElement.prototype, 'innerHTML', {
    get() { return this._innerHTML; },
    set(value) {
        if (String(value || '').includes('<img')) {
            throw new Error(`Unsafe innerHTML injection: ${value}`);
        }
        origInnerHTMLSetter.call(this, value);
        if (value === '') this.children = [];
    },
    configurable: true,
});

const originalFetch = async (url) => {
    if (url === '/api/configs') {
        return fakeResponse([{
            id: 1, strategy_name: payload, asset: payload, timeframe: 'M1',
            initial_capital: 1000, initial_capital_bucket: 300,
            max_capital_bucket: 1000, max_entry_price: 200,
            is_active: true, status: 'error', last_error: payload, market_open: false,
        }]);
    }
    if (url === '/api/positions') {
        return fakeResponse([{
            id: 1, asset: payload, strategy_name: payload,
            qty: 1, entry_price: 100, current_price: 110, pnl: 10,
        }]);
    }
    if (url.startsWith('/api/transactions')) {
        return fakeResponse([{
            id: 1, timestamp: '2027-01-01T10:00:00+00:00',
            asset: payload, strategy_name: payload, action: 'SELL',
            qty: 1, price: 100, total_value: 100, exit_reason: payload,
        }]);
    }
    if (url.startsWith('/api/evaluations')) {
        return fakeResponse([{
            id: 1, timestamp: '2027-01-01T10:00:00+00:00',
            strategy_name: payload, asset: payload, timeframe: 'M1',
            price: 100, signal_type: 'ENTRY', signal_triggered: false,
            status: 'REJECTED', fail_reason: payload, details: { msg: payload },
        }]);
    }
    return fakeResponse({});
};
installWindow(originalFetch, '/');

let sseInstance = null;
globalThis.EventSource = class FakeEventSource {
    constructor(url) { this.url = url; sseInstance = this; }
    close() {}
};

const configs = await import(`${STATIC}/js/modules/configs.js`);
const dashboard = await import(`${STATIC}/js/modules/dashboard.js`);
const logs = await import(`${STATIC}/js/modules/logs.js`);

await configs.fetchConfigs(true);
await dashboard.fetchPositions();
await logs.fetchTransactions();
await logs.fetchEvaluations();
logs.initLogsSSE();
sseInstance.onmessage({
    data: JSON.stringify({ boot_id: 'b1', seq: 1, level: 'CRITICAL', timestamp: '2027-01-01T10:00:00Z', message: payload }),
});

const hasImgTag = (node) => {
    if (!node || typeof node !== 'object') return false;
    if (node.tagName === 'IMG') return true;
    return (node.children || []).some(hasImgTag);
};
for (const id of ['configs-body', 'positions-body', 'transactions-body', 'evaluations-body', 'console-output']) {
    const el = dom.ensure(id);
    assert.equal(hasImgTag(el), false, `Unexpected IMG tag inside #${id}`);
    assert.ok(el.textContent.includes(payload), `Missing literal text in #${id}`);
}
assert.equal(globalThis.window.__xss, undefined);
"""
    )
