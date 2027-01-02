"""Tests Node déterministes du comportement JS frontend P1.

Table de perspectives (partitionnement d'équivalence / valeurs limites, charte §5.1) :

| Case ID | Input / Precondition | Perspective (Equivalence / Boundary) | Expected Result | Notes |
| :--- | :--- | :--- | :--- | :--- |
| TC-JS01-N01 | `ensureCsrfToken` en parallèle (2 appels) | Équivalence - mémoïsation | 1 seul GET `/api/csrf-token`, même token | FE-02 / COV-02 |
| TC-JS01-N02 | Mutation 403 puis retry avec nouveau token | Équivalence - retry unique | 2 POST, header tok2, aucun `"null"` | FE-02 / COV-02 |
| TC-JS01-E01 | `/api/csrf-token` renvoie `{}` | Erreur - token vide | Rejet avant requête métier, aucun header `"null"` | FE-02 |
| TC-JS01-E02 | `/api/csrf-token` renvoie 401 | Erreur - session expirée | Redirection `/login.html`, token `''` | FE-02 |
| TC-JS01-N03 | POST `/api/login` sans session | Équivalence - exemption login | Aucun GET csrf, requête login envoyée | FE-02 |
| TC-JS01-N04 | `executePanic` timeout/suppression toast | Équivalence - options dédiées | Timeout 90 s appliqué, aucun toast global | FE-04 |
| TC-JS02-N01 | `loadChart` nominal avec Lightweight Charts v4 | Équivalence - options v4 | `layout.background`, `leftPriceScale`, `priceScaleId:'left'` | FE-05 |
| TC-JS02-E01 | `/api/candles` 503 après rendu | Erreur - résilience | Placeholder erreur, chart détruit, un seul toast | FE-06 |
| TC-JS02-B01 | `/api/candles` renvoie `[]` | Limite - vide | Placeholder `Stale Market Data`, aucun toast | FE-06 |
| TC-JS02-E02 | payload metrics invalide | Erreur - validation | Placeholder erreur + toast contextuel unique | FE-06 |
| TC-JS03-N01 | SSE boot_id change + dédup seq + CRITICAL | Équivalence - reprise | Seq réinitialisée, doublon rejeté, CRITICAL filtré ERROR | FE-07 / FE-17 |
| TC-JS03-E01 | 5 erreurs SSE consécutives | Erreur - backoff | Source fermée, un seul timer 30 s | FE-07 / COV-03 |
| TC-JS03-B01 | Masquage/affichage et `pagehide` | Limite - cycle de vie | Timer annulé, source fermée/null, pas de double source | FE-07 / COV-03 |
| TC-JS04-N01 | Échec heartbeat 503 avec Retry-After | Équivalence - mode dégradé | Flags false, aucune invalidation/cascade | FE-08 |
| TC-JS04-E01 | Panic 502 partial_failure + double-clic | Erreur - liquidation partielle | 1 POST, detail + failed_positions affichés, refresh critique | FE-04 / COV-04 |
| TC-JS04-E02 | Panic 409 puis AbortError | Erreur - timeout/état | Message timeout, refresh critique, bouton réactivé | FE-04 |
| TC-JS04-N02 | Resume 503 puis 200 | Équivalence - Kill Switch UI | Détail affiché puis modale fermée + toast succès | FE-04 / COV-04 |
| TC-JS05-N01 | Polling : 2 échecs heartbeat puis succès | Équivalence - backoff | 2 requêtes/échec, délais 30 s puis 20 s, reset 10 s | FE-08 |
| TC-JS05-N02 | Onglet actif évaluations/configs/dashboard | Équivalence - polling ciblé | Aucune requête des vues inactives | FE-08 |
| TC-JS06-N01 | Login 500 avec `{detail}` puis erreur réseau | Erreur - messages serveur | Message détail affiché, mot de passe vidé | FE-18 / COV-02 |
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


def test_js_fe02_csrf_memo_retry_no_null_and_login_exemption(tmp_path):
    _run_node(
        tmp_path,
        r"""
import assert from 'node:assert/strict';

const dom = createDom({ 'toast-container': { tag: 'div' } });
globalThis.document = dom.document;

let csrfCalls = 0;
const calls = [];
const originalFetch = async (url, options = {}) => {
    calls.push({ url, options });
    if (url === '/api/csrf-token') {
        csrfCalls += 1;
        return fakeResponse({ csrf_token: `tok${csrfCalls}` });
    }
    if (url === '/api/control/panic') {
        const token = options.headers && options.headers['X-CSRFToken'];
        const panicCalls = calls.filter((c) => c.url === '/api/control/panic').length;
        if (panicCalls === 1) return fakeResponse({ detail: 'csrf' }, { status: 403 });
        if (token === 'tok2') return fakeResponse({ status: 'success' });
        return fakeResponse({ detail: 'bad token' }, { status: 403 });
    }
    if (url === '/api/login') return fakeResponse({ status: 'success' });
    return fakeResponse({}, { status: 404 });
};
installWindow(originalFetch, '/');
const api = await import(`${STATIC}/js/api.js`);

const [first, second] = await Promise.all([api.ensureCsrfToken(), api.ensureCsrfToken()]);
assert.equal(first, 'tok1');
assert.equal(second, 'tok1');
assert.equal(csrfCalls, 1);

const panicResponse = await api.executePanic();
assert.equal(panicResponse.status, 200);
assert.equal(csrfCalls, 2);
const panicCalls = calls.filter((c) => c.url === '/api/control/panic');
assert.equal(panicCalls.length, 2);
assert.equal(panicCalls[0].options.headers['X-CSRFToken'], 'tok1');
assert.equal(panicCalls[1].options.headers['X-CSRFToken'], 'tok2');
for (const call of panicCalls) {
    assert.notEqual(call.options.headers['X-CSRFToken'], 'null');
    assert.notEqual(call.options.headers['X-CSRFToken'], '');
}

// /api/login must not request a CSRF token (unauthenticated page)
const loginCallsBefore = calls.length;
const loginResponse = await window.fetch('/api/login', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: '{}',
});
assert.equal(loginResponse.status, 200);
const loginCalls = calls.slice(loginCallsBefore);
assert.equal(loginCalls.some((c) => c.url === '/api/csrf-token'), false);
assert.equal(loginCalls.some((c) => c.url === '/api/login'), true);
"""
    )


def test_js_fe02_empty_csrf_aborts_and_401_redirects(tmp_path):
    _run_node(
        tmp_path,
        r"""
import assert from 'node:assert/strict';

const dom = createDom({ 'toast-container': { tag: 'div' } });
globalThis.document = dom.document;

let mode = 'empty';
const calls = [];
const originalFetch = async (url, options = {}) => {
    calls.push({ url, options });
    if (url === '/api/csrf-token') {
        if (mode === 'empty') return fakeResponse({});
        if (mode === '401') return fakeResponse({ detail: 'Unauthorized' }, { status: 401 });
    }
    return fakeResponse({});
};
const win = installWindow(originalFetch, '/');
const api = await import(`${STATIC}/js/api.js`);

let rejected = false;
try {
    await api.executePanic();
} catch (err) {
    rejected = true;
    assert.equal(err.message, 'CSRF token unavailable');
}
assert.equal(rejected, true);
assert.equal(calls.some((c) => c.url === '/api/control/panic'), false);
for (const call of calls) {
    if (call.options && call.options.headers) {
        assert.notEqual(call.options.headers['X-CSRFToken'], 'null');
    }
}

mode = '401';
const token = await api.ensureCsrfToken();
assert.equal(token, '');
assert.equal(win.location.href, '/login.html');
"""
    )


def test_js_fe04_panic_uses_dedicated_timeout_and_suppresses_global_toast(tmp_path):
    _run_node(
        tmp_path,
        r"""
import assert from 'node:assert/strict';

const dom = createDom({ 'toast-container': { tag: 'div' } });
globalThis.document = dom.document;

const serverDelays = [];
const originalSetTimeout = globalThis.setTimeout;
const originalClearTimeout = globalThis.clearTimeout;
globalThis.setTimeout = (fn, ms) => {
    serverDelays.push(ms);
    return 1;
};
globalThis.clearTimeout = () => {};

const originalFetch = async (url, options = {}) => {
    if (url === '/api/csrf-token') return fakeResponse({ csrf_token: 'tok' });
    if (url === '/api/control/panic') {
        return fakeResponse({ detail: 'stale price' }, { status: 409 });
    }
    return fakeResponse({});
};
installWindow(originalFetch, '/');
const api = await import(`${STATIC}/js/api.js`);

const response = await api.executePanic();
assert.equal(response.status, 409);
assert.equal(serverDelays.includes(90000), true);
assert.equal(dom.ensure('toast-container').children.length, 0);
globalThis.setTimeout = originalSetTimeout;
globalThis.clearTimeout = originalClearTimeout;
"""
    )


def test_js_fe05_fe06_chart_v4_options_and_resilience(tmp_path):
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

const candles = [
    { time: 1700000000, open: 100, high: 102, low: 99, close: 101 },
];
const validMetrics = {
    win_rate: 0.5,
    profit_factor: 1.5,
    max_drawdown: 2.5,
    current_drawdown: 1.0,
    net_profit: 10.0,
    total_trades: 2,
    strategy_curve: [{ time: 1700000000, value: 1000 }],
    buy_hold_curve: [{ time: 1700000000, value: 1000 }],
};

let candlesResponse = () => fakeResponse(candles);
let metricsResponse = () => fakeResponse(validMetrics);
const originalFetch = async (url) => {
    if (url.startsWith('/api/candles')) return candlesResponse();
    if (url.startsWith('/api/transactions')) return fakeResponse([]);
    if (url.startsWith('/api/performance/metrics')) return metricsResponse();
    return fakeResponse({});
};
installWindow(originalFetch, '/');

const captured = {
    chartOptions: null,
    lineOptions: [],
    priceScaleCalls: [],
    removed: 0,
    candleSeries: null,
    lineSeries: [],
};
const makeSeries = (bucket) => ({
    data: null,
    markers: null,
    setData(data) { this.data = data; },
    setMarkers(markers) { this.markers = markers; },
});
const fakeChart = {
    addCandlestickSeries() {
        captured.candleSeries = makeSeries();
        return captured.candleSeries;
    },
    addLineSeries(options) {
        captured.lineOptions.push(options);
        const series = makeSeries();
        captured.lineSeries.push(series);
        return series;
    },
    remove() { captured.removed += 1; },
    priceScale(id) {
        captured.priceScaleCalls.push(id);
        return { applyOptions() {} };
    },
};
globalThis.LightweightCharts = {
    ColorType: { Solid: 'solid' },
    CrosshairMode: { Normal: 0 },
    createChart(container, options) {
        captured.chartOptions = options;
        return fakeChart;
    },
};

const chart = await import(`${STATIC}/js/chart.js`);
await chart.loadChart('SAP');

assert.equal(captured.chartOptions.layout.background.type, 'solid');
assert.equal(captured.chartOptions.layout.background.color, '#070a13');
assert.equal('backgroundColor' in captured.chartOptions.layout, false);
assert.equal(captured.chartOptions.leftPriceScale.visible, true);
assert.equal(captured.chartOptions.leftPriceScale.autoScale, true);
assert.equal(captured.lineOptions.length, 2);
for (const options of captured.lineOptions) {
    assert.equal(options.priceScaleId, 'left');
}
assert.deepEqual(captured.priceScaleCalls, []);
assert.equal(captured.candleSeries.data.length, 1);
assert.equal(dom.ensure('price-chart').style.display, 'block');
assert.equal(dom.ensure('chart-placeholder').style.display, 'none');
assert.equal(dom.ensure('analytics-grid').style.display, 'grid');
assert.equal(dom.ensure('toast-container').children.length, 0);

// Error after a valid render: 503 already notified by interceptor, single toast
candlesResponse = () => fakeResponse({ detail: 'service unavailable' }, { status: 503 });
await chart.loadChart('SAP', true);
assert.equal(captured.removed, 1);
assert.equal(dom.ensure('price-chart').style.display, 'none');
assert.equal(dom.ensure('chart-placeholder').style.display, 'flex');
const errorTitle = dom.ensure('chart-placeholder').children.find(
    (c) => c.tagName === 'P' && c.textContent === 'Error Loading Data'
);
assert.ok(errorTitle);
assert.equal(dom.ensure('toast-container').children.length, 1);

// Empty candles: stale placeholder, no extra toast
candlesResponse = () => fakeResponse([]);
await chart.loadChart('MSFT');
const staleTitle = dom.ensure('chart-placeholder').children.find(
    (c) => c.tagName === 'P' && c.textContent === 'Stale Market Data'
);
assert.ok(staleTitle);
assert.equal(dom.ensure('toast-container').children.length, 1);

// Invalid metrics payload: validation error -> contextual toast, error placeholder
candlesResponse = () => fakeResponse(candles);
metricsResponse = () => fakeResponse({
    win_rate: 0.5,
    strategy_curve: [],
    buy_hold_curve: [],
});
await chart.loadChart('SAP');
assert.equal(dom.ensure('chart-placeholder').display, undefined);
assert.equal(dom.ensure('chart-placeholder').style.display, 'flex');
const invalidTitle = dom.ensure('chart-placeholder').children.find(
    (c) => c.tagName === 'P' && c.textContent === 'Error Loading Data'
);
assert.ok(invalidTitle);
assert.equal(dom.ensure('toast-container').children.length, 2);
"""
    )


def test_js_fe07_fe17_logs_sse_boot_visibility_and_backoff(tmp_path):
    _run_node(
        tmp_path,
        r"""
import assert from 'node:assert/strict';

const dom = createDom({
    'console-output': { tag: 'div' },
    'filter-info': { tag: 'input', checked: true },
    'filter-warn': { tag: 'input', checked: true },
    'filter-error': { tag: 'input', checked: true },
    'autoscroll-logs': { tag: 'input', checked: true },
    'clear-console-btn': { tag: 'button' },
    'toast-container': { tag: 'div' },
});
globalThis.document = dom.document;

const timers = new Map();
const clearedTimers = [];
let timerSeq = 0;
globalThis.setTimeout = (fn, ms) => {
    const id = ++timerSeq;
    timers.set(id, { fn, ms });
    return id;
};
globalThis.clearTimeout = (id) => {
    clearedTimers.push(id);
    timers.delete(id);
};

const fetchCalls = [];
const originalFetch = async (url, options = {}) => {
    fetchCalls.push({ url, options });
    if (url === '/api/status/heartbeat') return fakeResponse({ status: 'ok' });
    return fakeResponse({});
};
installWindow(originalFetch, '/');

class FakeEventSource {
    static instances = [];
    constructor(url) {
        this.url = url;
        this.closed = false;
        this.onerror = null;
        this.onopen = null;
        this.onmessage = null;
        FakeEventSource.instances.push(this);
    }
    close() {
        this.closed = true;
    }
}
globalThis.EventSource = FakeEventSource;

const logs = await import(`${STATIC}/js/modules/logs.js`);
logs.initLogsSSE();
assert.equal(FakeEventSource.instances.length, 1);
const source1 = FakeEventSource.instances[0];
const output = dom.ensure('console-output');
const send = (obj) => source1.onmessage({ data: JSON.stringify(obj) });
const now = new Date().toISOString();

send({ seq: 1, boot_id: 'boot-a', timestamp: now, level: 'INFO', message: 'one' });
send({ seq: 1, boot_id: 'boot-a', timestamp: now, level: 'INFO', message: 'dup' });
assert.equal(output.children.length, 1);
send({ seq: 2, boot_id: 'boot-a', timestamp: now, level: 'WARNING', message: 'warn' });
send({ seq: 1, boot_id: 'boot-b', timestamp: now, level: 'CRITICAL', message: 'crit' });
assert.equal(output.children.length, 3);
const criticalLine = output.children[2];
assert.equal(criticalLine.classList.contains('error'), true);
assert.equal(criticalLine.classList.contains('critical'), false);

// CRITICAL follows the ERROR filter
dom.ensure('filter-error').checked = false;
send({ seq: 2, boot_id: 'boot-b', timestamp: now, level: 'CRITICAL', message: 'crit-hidden' });
assert.equal(output.children[3].style.display, 'none');
dom.ensure('filter-error').checked = true;

// Visibility hidden closes and nulls the source; visible restarts once
document.hidden = true;
document.dispatchEvent('visibilitychange');
assert.equal(source1.closed, true);
document.hidden = false;
document.dispatchEvent('visibilitychange');
assert.equal(FakeEventSource.instances.length, 2);
const source2 = FakeEventSource.instances[1];

// 5 consecutive errors: close, auth probe, one retry timer 30 s
for (let i = 0; i < 5; i += 1) {
    await source2.onerror();
}
assert.equal(source2.closed, true);
const retryTimers = [...timers.entries()].filter(([, t]) => t.ms === 30000);
assert.equal(retryTimers.length, 1);
const [retryTimerId] = retryTimers[0];

// Hiding the tab cancels the pending retry timer and does not start a new source
document.hidden = true;
document.dispatchEvent('visibilitychange');
assert.equal(clearedTimers.includes(retryTimerId), true);
assert.equal(timers.has(retryTimerId), false);
assert.equal(FakeEventSource.instances.length, 2);

// Showing the tab immediately starts a single source; pagehide closes it
document.hidden = false;
document.dispatchEvent('visibilitychange');
assert.equal(FakeEventSource.instances.length, 3);
const source3 = FakeEventSource.instances[2];
window.dispatchEvent('pagehide');
assert.equal(source3.closed, true);
assert.equal(source3.onmessage, null);
"""
    )


def test_js_fe04_fe08_dashboard_heartbeat_panic_resume(tmp_path):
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

let heartbeatStatus = 503;
let heartbeatRetryAfter = '7';
let panicHandler = () => fakeResponse({
    detail: 'Panic liquidation incomplete',
    status: 'partial_failure',
    failed_positions: [
        { asset: 'SAP', strategy_name: 'momentum', status: 'PENDING', error: 'Broker timeout' },
    ],
}, { status: 502 });
let resumeHandler = () => fakeResponse({ detail: 'Unable to synchronize the Kill Switch state.' }, { status: 503 });
const calls = [];

const originalFetch = async (url, options = {}) => {
    calls.push({ url, options });
    if (url === '/api/csrf-token') {
        return fakeResponse({ csrf_token: 'tok-dashboard' });
    }
    if (url === '/api/status/heartbeat') {
        if (heartbeatStatus !== 200) {
            return fakeResponse({ detail: 'unavailable' }, {
                status: heartbeatStatus,
                headers: { 'Retry-After': heartbeatRetryAfter },
            });
        }
        return fakeResponse({
            trading212: { status: 'fresh', last_update: new Date().toISOString(), seconds_ago: 1 },
            last_transaction_time: null,
            last_evaluation_time: null,
            last_price_time: null,
        });
    }
    if (url === '/api/control/panic') return panicHandler();
    if (url === '/api/control/resume') return resumeHandler();
    if (url === '/api/status/kill-switch') return fakeResponse({ status: 'suspended', healthy: true, reason: 'panic' });
    if (url === '/api/positions') return fakeResponse([]);
    if (url === '/api/portfolio') return fakeResponse({ trading212: { total_nav: 0, cash_balance: 0, allocated_balance: 0 } });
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

// FE-08: heartbeat failure returns false flags and Retry-After, without toast
const failedHeartbeat = await dashboard.fetchHeartbeat();
assert.equal(failedHeartbeat.ok, false);
assert.equal(failedHeartbeat.transactions, false);
assert.equal(failedHeartbeat.evaluations, false);
assert.equal(failedHeartbeat.price, false);
assert.equal(failedHeartbeat.retryAfterSeconds, 7);
assert.equal(dom.ensure('toast-container').children.length, 0);

// FE-04: panic 502 partial failure, anti double-submit and critical refresh
let callbackCount = 0;
dashboard.initPanicButton(async () => { callbackCount += 1; });
dashboard.initResumeButton();
const panicBtn = dom.ensure('panic-btn');
const executePanicBtn = dom.ensure('execute-panic-btn');
const confirm1 = dom.ensure('panic-confirm-1');
const confirm2 = dom.ensure('panic-confirm-2');
panicBtn.click();
confirm1.checked = true;
confirm2.checked = true;
confirm1.dispatchEvent('change');
confirm2.dispatchEvent('change');
assert.equal(executePanicBtn.disabled, false);

const flush = async () => {
    for (let i = 0; i < 20; i += 1) {
        await new Promise((resolve) => setImmediate(resolve));
    }
};

const panicCountBefore = calls.filter((c) => c.url === '/api/control/panic').length;
executePanicBtn.click();
executePanicBtn.click();
await flush();
assert.equal(calls.filter((c) => c.url === '/api/control/panic').length, panicCountBefore + 1);
const panicError = dom.ensure('panic-error');
assert.equal(panicError.style.display, 'block');
assert.match(panicError.textContent, /Panic liquidation incomplete/);
assert.match(panicError.textContent, /SAP \(momentum\): Broker timeout/);
assert.equal(dom.ensure('panic-modal').style.display, 'flex');
assert.equal(executePanicBtn.disabled, false);
assert.equal(callbackCount, 0);
const afterFailureUrls = calls.map((c) => c.url);
assert.equal(afterFailureUrls.filter((u) => u === '/api/status/kill-switch').length, 1);
assert.ok(afterFailureUrls.includes('/api/positions'));
assert.ok(afterFailureUrls.includes('/api/portfolio'));
assert.equal(dom.ensure('toast-container').children.length, 0);

// Panic success path closes modal, refreshes critical state and calls callback
panicHandler = () => fakeResponse({ status: 'success', closed_positions_count: 2 });
executePanicBtn.click();
await flush();
assert.equal(dom.ensure('panic-modal').style.display, 'none');
assert.equal(callbackCount, 1);
assert.equal(dom.ensure('toast-container').children.length, 1);

// FE-04 / COV-04: Resume 503 displays server detail, refreshes KS, then 200 succeeds
const resumeBtn = dom.ensure('resume-btn');
const resumeExecuteBtn = dom.ensure('execute-resume-btn');
const resumeConfirm = dom.ensure('resume-confirm');
resumeBtn.click();
resumeConfirm.checked = true;
resumeConfirm.dispatchEvent('change');
const ksCallsBeforeResume = calls.filter((c) => c.url === '/api/status/kill-switch').length;
resumeExecuteBtn.click();
await flush();
assert.equal(dom.ensure('resume-modal').style.display, 'flex');
assert.match(dom.ensure('resume-error').textContent, /Unable to synchronize the Kill Switch state/);
assert.ok(calls.filter((c) => c.url === '/api/status/kill-switch').length >= ksCallsBeforeResume + 1);

resumeHandler = () => fakeResponse({ status: 'success', message: 'Trading resumed' });
resumeExecuteBtn.click();
await flush();
assert.equal(dom.ensure('resume-modal').style.display, 'none');
assert.equal(dom.ensure('toast-container').children.length, 2);
"""
    )


def test_js_fe08_app_polling_backoff_and_active_tab(tmp_path):
    _run_node(
        tmp_path,
        r"""
import assert from 'node:assert/strict';

const dom = createDom({
    'dashboard': { tag: 'section', className: 'view-section active' },
    'configs': { tag: 'section', className: 'view-section' },
    'transactions': { tag: 'section', className: 'view-section' },
    'evaluations': { tag: 'section', className: 'view-section' },
    'toast-container': { tag: 'div' },
});
globalThis.document = dom.document;

const timers = new Map();
let timerSeq = 0;
globalThis.setTimeout = (fn, ms) => {
    const id = ++timerSeq;
    timers.set(id, { fn, ms });
    return id;
};
globalThis.clearTimeout = (id) => {
    timers.delete(id);
};

let heartbeatMode = 'initial';
const calls = [];
const originalFetch = async (url) => {
    calls.push(url);
    if (url === '/api/status/heartbeat') {
        if (heartbeatMode === 'fail30') {
            return fakeResponse({ detail: 'db unavailable' }, { status: 503, headers: { 'Retry-After': '30' } });
        }
        if (heartbeatMode === 'fail1') {
            return fakeResponse({ detail: 'db unavailable' }, { status: 503, headers: { 'Retry-After': '1' } });
        }
        if (heartbeatMode === 'price') {
            return fakeResponse({
                trading212: { status: 'fresh', last_update: new Date().toISOString(), seconds_ago: 1 },
                last_transaction_time: 't0',
                last_evaluation_time: 'e0',
                last_price_time: 'p1',
            });
        }
        if (heartbeatMode === 'eval') {
            return fakeResponse({
                trading212: { status: 'fresh', last_update: new Date().toISOString(), seconds_ago: 1 },
                last_transaction_time: 't0',
                last_evaluation_time: 'e1',
                last_price_time: 'p1',
            });
        }
        return fakeResponse({
            trading212: { status: 'fresh', last_update: new Date().toISOString(), seconds_ago: 1 },
            last_transaction_time: 't0',
            last_evaluation_time: 'e0',
            last_price_time: 'p0',
        });
    }
    if (url === '/api/status/kill-switch') {
        return fakeResponse({ status: 'active', healthy: true, reason: null });
    }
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
    if (url === '/api/positions') return fakeResponse([]);
    if (url === '/api/configs') return fakeResponse([]);
    if (url.startsWith('/api/transactions')) return fakeResponse([]);
    if (url.startsWith('/api/evaluations')) return fakeResponse([]);
    return fakeResponse({});
};
installWindow(originalFetch, '/');

const flush = async () => {
    for (let i = 0; i < 30; i += 1) {
        await new Promise((resolve) => setImmediate(resolve));
    }
};

function takeTimerByDelay(delay) {
    for (const [id, timer] of timers.entries()) {
        if (timer.ms === delay) {
            timers.delete(id);
            return timer.fn;
        }
    }
    return null;
}

function hasTimerByDelay(delay) {
    return [...timers.values()].some((timer) => timer.ms === delay);
}

await import(`${STATIC}/app.js`);
document.dispatchEvent('DOMContentLoaded');
await flush();
const initialApiCalls = calls.filter((u) => u.startsWith('/api/'));
assert.equal(initialApiCalls.length, 8);
calls.length = 0;

// First heartbeat failure: only heartbeat + kill-switch, backoff 30 s from Retry-After
heartbeatMode = 'fail30';
let nextPoll = takeTimerByDelay(10000);
assert.ok(nextPoll);
nextPoll();
await flush();
assert.deepEqual(calls, ['/api/status/heartbeat', '/api/status/kill-switch']);
assert.equal(hasTimerByDelay(30000), true);

// Second failure: exponential backoff 20 s exceeds Retry-After 1 s
calls.length = 0;
heartbeatMode = 'fail1';
nextPoll = takeTimerByDelay(30000);
assert.ok(nextPoll);
nextPoll();
await flush();
assert.deepEqual(calls, ['/api/status/heartbeat', '/api/status/kill-switch']);
assert.equal(hasTimerByDelay(20000), true);

// Recovery: dashboard active, price change refreshes portfolio/perf/positions only
calls.length = 0;
heartbeatMode = 'price';
nextPoll = takeTimerByDelay(20000);
assert.ok(nextPoll);
nextPoll();
await flush();
assert.deepEqual(calls, [
    '/api/status/heartbeat',
    '/api/status/kill-switch',
    '/api/portfolio',
    '/api/portfolio/performance',
    '/api/positions',
]);
assert.equal(hasTimerByDelay(10000), true);
assert.equal(calls.includes('/api/configs'), false);
assert.equal(calls.includes('/api/transactions'), false);
assert.equal(calls.includes('/api/evaluations'), false);

// Evaluations tab active: no dashboard requests, only evaluations
calls.length = 0;
dom.ensure('dashboard').classList.remove('active');
dom.ensure('evaluations').classList.add('active');
heartbeatMode = 'eval';
nextPoll = takeTimerByDelay(10000);
assert.ok(nextPoll);
nextPoll();
await flush();
assert.deepEqual(calls, [
    '/api/status/heartbeat',
    '/api/status/kill-switch',
    '/api/evaluations?limit=100&offset=0',
]);
assert.equal(hasTimerByDelay(10000), true);
"""
    )


def test_js_fe18_login_error_messages_and_password_clear(tmp_path):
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

let mode = '500-detail';
const originalFetch = async (url) => {
    if (url === '/api/login') {
        if (mode === '500-detail') {
            return fakeResponse({ detail: 'Authentication service unavailable' }, { status: 503 });
        }
        if (mode === 'network') {
            throw new TypeError('Failed to fetch');
        }
        if (mode === '429') {
            return fakeResponse({ message: 'Too many requests' }, { status: 429 });
        }
    }
    return fakeResponse({});
};
const win = installWindow(originalFetch, '/login.html');
const api = await import(`${STATIC}/js/api.js`);
// login.js uses global fetch; api.js interceptor is installed by import above.
// We exercise login.js with originalFetch bypassed for /api/login exemptions.
await import(`${STATIC}/js/login.js`);

const form = dom.ensure('loginForm');
const username = dom.ensure('username');
const password = dom.ensure('password');
const errorAlert = dom.ensure('errorAlert');
const submitHandler = form.listeners.submit[0];
assert.ok(submitHandler);

const submit = async () => {
    await submitHandler({ preventDefault() {} });
};

username.value = 'admin';
password.value = 'secret';
await submit();
assert.equal(errorAlert.style.display, 'block');
assert.match(errorAlert.textContent, /Authentication service unavailable/);
assert.equal(password.value, '');

mode = 'network';
username.value = 'admin';
password.value = 'secret2';
await submit();
assert.match(errorAlert.textContent, /Server connection error/);
assert.equal(password.value, '');

mode = '429';
username.value = 'admin';
password.value = 'secret3';
await submit();
assert.match(errorAlert.textContent, /Too many login attempts/);
assert.equal(password.value, '');
"""
    )
